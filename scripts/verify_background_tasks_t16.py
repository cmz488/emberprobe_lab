"""EmberProbe Lab v0.1 T16 并行后台任务多进程与可控回环数据源独立验证脚本（Issue #17）。

全程仅在 /tmp 下新建隔离测试工程并绑定本地 127.0.0.1 回环数据源，不操作真实 MCU 设备、
不使用真实凭据、不修改外部工程或现有用户服务。明确区分软件多进程验证与 A3 实机联调，
模拟与回环绝不等于实测。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import emberlab
from emberlab.bridge import CURRENT_POINTER_REL, _is_pid_alive
from emberlab.isolation import ResourceLimitError
from emberlab.kernel_backend import stop_backend

PENDING_REAL_HARDWARE_ITEMS: tuple[str, ...] = (
    "A3 实机联调：真实 MCU + 普通传感器持续采样下，经 EmberProbe MCP 提交滚动脚本并连续观察"
    "采样结束前至少两个不同窗口更新（前台忙、等待输入、关闭图表、退出对话后仍持续更新）。",
    "Windows 平台真实宿主与实机硬件联合验证（本轮本地仅在 Linux 验证，Windows 以 CI 为准）。",
    "真实 EmberProbe 生产构建与真实设备多通道负载下的吞吐、延迟与性能基准对照（T23/T24）。",
)


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 15.0,
    interval_s: float = 0.05,
) -> None:
    """轮询等待指定条件在超时前成立。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise RuntimeError(f"验证条件在 {timeout_s:.1f}s 内未满足。")


def _emberlab_exe() -> Path:
    """定位当前虚拟环境安装的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _wire_batch(
    *,
    batch_seq: int,
    samples: list[tuple[float, float]],
    session_id: str,
    subscription_id: str,
    history_revision: int,
) -> dict[str, object]:
    """构造单条标准契约批次。"""
    return {
        "batch_seq": batch_seq,
        "session_id": session_id,
        "subscription_id": subscription_id,
        "cursor": f"cur:{session_id}:rev{history_revision}:seq{batch_seq}",
        "clock_source": "device_monotonic",
        "time_source_role": "device_sampling",
        "time_unit": "s",
        "received_at": 1000.0 + batch_seq,
        "discontinuous": False,
        "boundary_reason": None,
        "atomic_sync_guaranteed": False,
        "samples": [
            {
                "channel_id": "temp",
                "timestamp": float(ts),
                "value": float(val),
                "valid": True,
                "missing": False,
                "probe_read_at": float(ts) - 0.001,
                "host_received_at": float(ts) + 0.001,
            }
            for ts, val in samples
        ],
    }


class _LoopbackBridge:
    """仅监听 127.0.0.1 的隔离可控回环数据源（支持多消费者、缺口与会话切换）。"""

    def __init__(self, workspace: Path, *, session_id: str = "sess-v16-01") -> None:
        self.workspace = workspace.resolve()
        self.token = f"verify-t16-token-{secrets.token_hex(12)}"
        self._lock = threading.Lock()
        self._session_id = session_id
        self._firmware = "fw@1.0"
        self._history_revision = 0
        self._sub_seq = 0
        self._subs: dict[str, dict[str, Any]] = {}
        self._batches: list[dict[str, Any]] = []
        self._history: dict[int, dict[str, Any]] = {}
        self._switched: dict[str, str] | None = None
        self.unsubscribed: list[str] = []

        bridge_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                if self.headers.get("Authorization", "") != f"Bearer {bridge_ref.token}":
                    err = {"ok": False, "error": {"code": "UNAUTHORIZED"}}
                    self._send(HTTPStatus.UNAUTHORIZED, err)
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                req = json.loads(raw.decode("utf-8"))
                self._send(
                    HTTPStatus.OK,
                    bridge_ref.handle(str(req.get("method") or ""), req.get("params") or {}),
                )

            def _send(self, status: int, body: Mapping[str, object]) -> None:
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        ptr = self.workspace / CURRENT_POINTER_REL
        ptr.parent.mkdir(parents=True, exist_ok=True)
        ptr.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": self.port,
                    "token": self.token,
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "workspace": str(self.workspace),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def push(
        self,
        seq: int,
        samples: list[tuple[float, float]],
        *,
        in_live: bool = True,
        in_history: bool = True,
    ) -> None:
        """推送可控批次。"""
        with self._lock:
            entry = {"batch_seq": seq, "samples": list(samples)}
            if in_live:
                self._batches.append(entry)
            if in_history:
                self._history[seq] = entry

    def switch_session(self, new_session_id: str, new_firmware: str) -> None:
        """模拟会话与固件切换。"""
        with self._lock:
            self._switched = {
                "old_session_id": self._session_id,
                "new_session_id": new_session_id,
                "old_firmware": self._firmware,
                "new_firmware": new_firmware,
            }
            self._session_id = new_session_id
            self._firmware = new_firmware
            self._history_revision += 1
            self._batches = []
            self._history = {}

    def _subscribe(self, params: Mapping[str, Any]) -> dict[str, object]:
        """创建独立订阅游标。"""
        with self._lock:
            self._sub_seq += 1
            sub_id = f"sub-v16-{self._sub_seq:03d}"
            start_seq = (self._batches[0]["batch_seq"] - 1) if self._batches else 9
            cur = f"cur:{self._session_id}:rev{self._history_revision}:seq{start_seq}"
            self._subs[sub_id] = {
                "session_id": self._session_id,
                "history_revision": self._history_revision,
                "delivered": 0,
                "cursor": cur,
            }
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "consumer_id": str(params.get("consumer_id") or sub_id),
                    "history_revision": self._history_revision,
                    "initial_cursor": cur,
                    "independent_of_chart_ui": True,
                    "session": {
                        "session_id": self._session_id,
                        "source_id": f"emberprobe://loopback/{self.port}",
                        "source_kind": "bridge_live",
                        "version": "1",
                        "clock_source": "device_monotonic",
                        "time_source_role": "device_sampling",
                        "time_unit": "s",
                        "status": "active",
                        "firmware": self._firmware,
                        "boundaries": [],
                    },
                    "channels": [
                        {
                            "channel_id": "temp",
                            "name": "温度",
                            "variable": "sensor.temp",
                            "value_type": "float64",
                            "unit": "degC",
                            "quantity": "temperature",
                            "observed_since": 0.0,
                            "expected_interval": 1.0,
                            "chart_visible": True,
                            "available": True,
                        }
                    ],
                    "rejected_channels": [],
                },
            }

    def _pull(self, params: Mapping[str, Any]) -> dict[str, object]:
        """按订阅独立游标交付批次或返回会话切换错误。"""
        sub_id = str(params.get("subscription_id") or "")
        cursor = str(params.get("cursor") or "")
        with self._lock:
            sub = self._subs.get(sub_id)
            if sub is None:
                return {
                    "ok": False,
                    "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "无订阅"},
                }
            if sub["session_id"] != self._session_id and self._switched is not None:
                sw = self._switched
                return {
                    "ok": False,
                    "error": {
                        "code": "SESSION_CHANGED",
                        "category": "sampling",
                        "stage": "pull",
                        "message": f"会话切换：{sw['old_session_id']} -> {sw['new_session_id']}",
                        "retryable": False,
                        "details": {
                            "session_id": sw["old_session_id"],
                            "current_session_id": sw["new_session_id"],
                            "firmware": sw["old_firmware"],
                            "current_firmware": sw["new_firmware"],
                            "missing_sample_count": None,
                        },
                    },
                }
            idx = int(sub["delivered"])
            if idx >= len(self._batches):
                return {
                    "ok": True,
                    "result": {
                        "interface_status": "proposed",
                        "session_id": sub["session_id"],
                        "subscription_id": sub_id,
                        "history_revision": sub["history_revision"],
                        "cursor": cursor,
                        "next_cursor": cursor,
                        "poll_status": "timeout",
                        "timed_out": True,
                        "has_more": False,
                        "clock_source": "device_monotonic",
                        "time_source_role": "device_sampling",
                        "time_unit": "s",
                        "atomic_sync_guaranteed": False,
                        "missing_sample_count": None,
                        "batches": [],
                    },
                }
            entry = self._batches[idx]
            sub["delivered"] = idx + 1
            wire = _wire_batch(
                batch_seq=entry["batch_seq"],
                samples=entry["samples"],
                session_id=sub["session_id"],
                subscription_id=sub_id,
                history_revision=sub["history_revision"],
            )
            sub["cursor"] = str(wire["cursor"])
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sub["session_id"],
                    "subscription_id": sub_id,
                    "history_revision": sub["history_revision"],
                    "cursor": cursor,
                    "next_cursor": sub["cursor"],
                    "poll_status": "batches",
                    "timed_out": False,
                    "has_more": (idx + 1) < len(self._batches),
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "atomic_sync_guaranteed": False,
                    "missing_sample_count": None,
                    "batches": [wire],
                },
            }

    def _history_query(self, params: Mapping[str, Any]) -> dict[str, object]:
        """响应 lab.history.query 供 Complete 策略补读。"""
        sub_id = str(params.get("subscription_id") or "")
        with self._lock:
            sub = self._subs.get(sub_id)
            sess = sub["session_id"] if sub else self._session_id
            rev = sub["history_revision"] if sub else self._history_revision
            batches = [
                _wire_batch(
                    batch_seq=seq,
                    samples=self._history[seq]["samples"],
                    session_id=sess,
                    subscription_id=sub_id or "sub-h",
                    history_revision=rev,
                )
                for seq in sorted(self._history)
            ]
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sess,
                    "subscription_id": sub_id or "sub-h",
                    "history_revision": rev,
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "earliest_available_time": 1.0,
                    "latest_available_time": 10.0,
                    "truncated": False,
                    "batches": batches,
                },
            }

    def handle(self, method: str, params: Mapping[str, Any]) -> dict[str, object]:
        """分发回环 Bridge RPC 方法。"""
        if method == "config.get":
            return {"ok": True, "result": {"workspace": str(self.workspace)}}
        if method == "capabilities":
            return {
                "ok": True,
                "result": {
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "methods": [
                        "capabilities",
                        "config.get",
                        "lab.subscribe",
                        "lab.pull",
                        "lab.history.query",
                        "lab.unsubscribe",
                    ],
                },
            }
        if method == "lab.subscribe":
            return self._subscribe(params)
        if method == "lab.pull":
            return self._pull(params)
        if method == "lab.history.query":
            return self._history_query(params)
        if method == "lab.unsubscribe":
            sid = str(params.get("subscription_id") or "")
            with self._lock:
                self.unsubscribed.append(sid)
                self._subs.pop(sid, None)
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sid,
                    "released": True,
                    "other_consumers_affected": False,
                    "sampling_stopped": False,
                },
            }
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": method}}

    def close(self) -> None:
        """关闭本地回环服务器。"""
        self._server.shutdown()
        self._server.server_close()


def _verify_modes_and_lifecycle(ws: Path, bridge: _LoopbackBridge) -> dict[str, object]:
    """验证三模式并发、输入范围、暂停/恢复/停止、前台忙/重置生存与故障诊断。"""
    scripts_dir = ws / "emberlab" / "scripts"
    snap_sc = scripts_dir / "v_snap.py"
    roll_sc = scripts_dir / "v_roll.py"
    cum_sc = scripts_dir / "v_cum.py"
    fault_sc = scripts_dir / "v_fault.py"

    snap_sc.write_text(
        "import numpy as np\n"
        "def analyze(w, s, c):\n"
        "    v = w.to_numpy('temp', valid_only=True)['values']\n"
        "    return {'mean': float(np.mean(v)), 'n': int(v.size)}\n",
        encoding="utf-8",
    )
    roll_sc.write_text(
        "import numpy as np\n"
        "def analyze(w, s, c):\n"
        "    v = w.to_numpy('temp', valid_only=True)['values']\n"
        "    return {'mean': float(np.mean(v)), 'n': int(v.size)}\n",
        encoding="utf-8",
    )
    cum_sc.write_text(
        "import numpy as np\n"
        "def analyze(w, s, c):\n"
        "    v = w.to_numpy('temp', valid_only=True)['values']\n"
        "    s['sum'] = float(s.get('sum', 0.0)) + float(np.sum(v))\n"
        "    s['steps'] = int(s.get('steps', 0)) + 1\n"
        "    return {'sum': s['sum'], 'steps': s['steps']}\n",
        encoding="utf-8",
    )
    fault_sc.write_text(
        "def analyze(w, s, c):\n"
        "    s['k'] = int(s.get('k', 0)) + 1\n"
        "    if s['k'] == 2:\n"
        "        raise ZeroDivisionError('injected_step2_fault')\n"
        "    return {'ok_step': s['k']}\n",
        encoding="utf-8",
    )

    bridge.push(10, [(1.0, 2.0), (2.0, 4.0), (3.0, 6.0)])
    t_snap = emberlab.submit_background_task(
        ws, snap_sc, mode="snapshot", name="snap", channels=["sensor.temp"]
    )
    t_roll = emberlab.submit_background_task(
        ws, roll_sc, mode="rolling", name="roll", channels=["sensor.temp"], window_size=3
    )
    t_cum = emberlab.submit_background_task(
        ws, cum_sc, mode="cumulative", name="cum", channels=["sensor.temp"]
    )
    t_fault = emberlab.submit_background_task(
        ws, fault_sc, mode="cumulative", name="fault", channels=["sensor.temp"]
    )

    _wait_until(lambda: emberlab.get_background_task(ws, t_snap.task_id).state == "completed")
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_fault.task_id).result_count >= 1)

    # 暂停滚动任务，推送批 11（同时触发 fault 第 2 步异常），再恢复滚动任务
    emberlab.pause_background_task(ws, t_roll.task_id)
    bridge.push(11, [(4.0, 8.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 2)
    _wait_until(lambda: emberlab.get_background_task(ws, t_fault.task_id).state == "failed")
    time.sleep(0.15)
    roll_paused_count = emberlab.get_background_task(ws, t_roll.task_id).result_count
    assert roll_paused_count == 1

    emberlab.resume_background_task(ws, t_roll.task_id)
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 2)

    # 前台忙 + Kernel 重置后独立任务继续推进
    busy_flag = ws / "emberlab" / "runs" / "v16_fg_busy.flag"
    busy_code = (
        "import time; from pathlib import Path; "
        f"Path({str(busy_flag)!r}).write_text('1'); time.sleep(15)"
    )
    fg_proc = subprocess.Popen(
        [
            str(_emberlab_exe()),
            "connect",
            str(ws),
            "-c",
            busy_code,
            "--timeout",
            "20",
            "--json",
        ],
        cwd=ws,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(busy_flag.is_file, timeout_s=10.0)
        bridge.push(12, [(5.0, 10.0), (6.0, 12.0)])
        _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 3)
        _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 3)
        emberlab.interrupt_kernel(ws)
        fg_proc.communicate(timeout=10.0)
    finally:
        if fg_proc.poll() is None:
            fg_proc.kill()

    restarted = emberlab.restart_kernel(ws)
    assert restarted.kernel_generation == 2
    bridge.push(13, [(7.0, 14.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 4)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 4)

    snap_res = emberlab.get_background_task_results(ws, t_snap.task_id)
    roll_res = emberlab.get_background_task_results(ws, t_roll.task_id)
    cum_res = emberlab.get_background_task_results(ws, t_cum.task_id)
    fault_detail = emberlab.get_background_task(ws, t_fault.task_id)

    assert len(snap_res) == 1 and snap_res[0].time_range == (1.0, 3.0)
    assert [r.time_range for r in roll_res] == [(1.0, 3.0), (2.0, 4.0), (4.0, 6.0), (5.0, 7.0)]
    assert [r.time_range for r in cum_res] == [(1.0, 3.0), (1.0, 4.0), (1.0, 6.0), (1.0, 7.0)]
    assert fault_detail.error is not None and fault_detail.error.ename == "ZeroDivisionError"
    assert fault_detail.last_valid_sample_time == 3.0

    # 停止滚动任务并确认终态拒绝重启
    roll_pid = emberlab.get_background_task(ws, t_roll.task_id).pid
    emberlab.stop_background_task(ws, t_roll.task_id)
    _wait_until(lambda: not _is_pid_alive(roll_pid))
    terminal_code = ""
    try:
        emberlab.resume_background_task(ws, t_roll.task_id)
    except emberlab.BackendOperationError as exc:
        terminal_code = exc.code
    assert terminal_code == "TASK_TERMINAL"

    # 触发会话与固件切换并完成确认分段恢复
    bridge.switch_session("sess-v16-02", "fw@2.0")
    _wait_until(
        lambda: emberlab.get_background_task(ws, t_cum.task_id).state == "awaiting_reconfirm"
    )
    bridge.push(20, [(100.0, 200.0)])
    conf = emberlab.confirm_background_task_recovery(
        ws,
        t_cum.task_id,
        confirmed_by="verifier",
        expected_session_id="sess-v16-02",
        expected_firmware="fw@2.0",
        note="核对会话与固件升级后分段恢复",
    )
    assert conf.confirmation is not None
    assert conf.confirmation["silent_stitching_occurred"] is False
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 5)
    cum_after = emberlab.get_background_task_results(ws, t_cum.task_id)
    assert cum_after[-1].segment_id == "seg-002"
    assert cum_after[-1].time_range == (100.0, 100.0)

    cum_pid = emberlab.get_background_task(ws, t_cum.task_id).pid
    emberlab.stop_background_task(ws, t_cum.task_id)
    _wait_until(lambda: not _is_pid_alive(cum_pid))

    return {
        "snapshot_time_range": list(snap_res[0].time_range or ()),
        "rolling_time_ranges": [list(r.time_range or ()) for r in roll_res],
        "cumulative_seg1_time_ranges": [list(r.time_range or ()) for r in cum_res],
        "cumulative_seg2_time_range": list(cum_after[-1].time_range or ()),
        "paused_target_frozen_count": roll_paused_count,
        "terminal_resume_rejected_code": terminal_code,
        "fault_error_name": fault_detail.error.ename,
        "fault_last_valid_sample_time": fault_detail.last_valid_sample_time,
        "kernel_generation_after_restart": restarted.kernel_generation,
        "silent_stitching_occurred": False,
        "unsubscribed_count": len(bridge.unsubscribed),
    }


def _verify_quota_and_dual_isolation(ws_a: Path, ws_b: Path) -> dict[str, object]:
    """验证 T18 统一配额与双工程任务跨工程拒绝隔离。"""
    t18_job = emberlab.submit_project_task(ws_b, code="emberlab_sleep(10.0)")
    cross_code = ""
    try:
        emberlab.get_background_task(ws_a, t18_job.task_id)
    except emberlab.BackendOperationError as exc:
        cross_code = exc.code
    assert cross_code == "TASK_NOT_FOUND"

    # 验证工程 B 并发配额（max_concurrent_tasks=1）同时约束 T18 与 T16
    sc_b = ws_b / "emberlab" / "scripts" / "cap_b.py"
    sc_b.write_text("def analyze(w, s, c): return {'n': w.sample_count}\n", encoding="utf-8")
    cap_code = ""
    try:
        emberlab.submit_background_task(ws_b, sc_b, mode="rolling", channels=["sensor.temp"])
    except ResourceLimitError as exc:
        cap_code = exc.code
    assert cap_code == "RESOURCE_LIMIT_EXCEEDED"
    emberlab.control_project_task(ws_b, t18_job.task_id, "stop")
    return {
        "cross_project_task_rejected_code": cross_code,
        "unified_quota_rejected_code": cap_code,
    }


def _stop_workspaces_safe(workspaces: list[Path]) -> None:
    """安全停止所有验证用隔离工程后端，忽略已停止异常。"""
    for ws in workspaces:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def run_verification() -> dict[str, object]:
    """在 /tmp 隔离工程内执行 T16 全部软件多进程验证并返回脱敏报告。"""
    with tempfile.TemporaryDirectory(prefix="emberlab-t16-verify-") as tmp:
        root = Path(tmp)
        ws_a = root / "proj_alpha"
        ws_b = root / "proj_beta"
        ws_a.mkdir()
        ws_b.mkdir()
        emberlab.init_project(ws_a)
        emberlab.init_project(ws_b)
        (ws_a / "emberlab" / "lab.toml").write_text(
            (ws_a / "emberlab" / "lab.toml").read_text(encoding="utf-8")
            + "\n[limits]\nmax_concurrent_tasks = 6\n",
            encoding="utf-8",
        )
        (ws_b / "emberlab" / "lab.toml").write_text(
            (ws_b / "emberlab" / "lab.toml").read_text(encoding="utf-8")
            + "\n[limits]\nmax_concurrent_tasks = 1\n",
            encoding="utf-8",
        )

        bridge_a = _LoopbackBridge(ws_a)
        bridge_b = _LoopbackBridge(ws_b, session_id="sess-v16-beta")
        try:
            emberlab.start_backend(ws_a)
            emberlab.start_backend(ws_b)
            lifecycle = _verify_modes_and_lifecycle(ws_a, bridge_a)
            isolation = _verify_quota_and_dual_isolation(ws_a, ws_b)
        finally:
            _stop_workspaces_safe([ws_a, ws_b])
            bridge_a.close()
            bridge_b.close()

    return {
        "ticket": "v0.1 T16",
        "issue": "#17",
        "verified_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "hardware_executed": False,
        "hardware_verified": False,
        "a3_hardware_status": "unverified",
        "real_credentials_used": False,
        "isolated_temp_projects_only": True,
        "software_verification_passed": True,
        "modes_and_lifecycle": lifecycle,
        "unified_quota_and_isolation": isolation,
        "pending_real_hardware_items": list(PENDING_REAL_HARDWARE_ITEMS),
    }


def main(argv: list[str] | None = None) -> int:
    """命令行入口：执行验证并可选输出结构化脱敏 JSON 报告。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab v0.1 T16 并行后台任务验证脚本")
    parser.add_argument("--output", default="", help="可选：输出 JSON 证据文件路径")
    args = parser.parse_args(argv)

    report = run_verification()
    encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
