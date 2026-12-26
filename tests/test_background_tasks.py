"""并行后台任务（快照/滚动/累积）、独立生命周期、T17 策略、T15 快照与 T18 隔离集成测试（T16）。"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import emberlab
from emberlab.bridge import CURRENT_POINTER_REL, _is_pid_alive
from emberlab.isolation import BoundaryViolationError, ResourceLimitError
from emberlab.kernel_backend import backend_state_path, stop_backend


def _emberlab_exe() -> Path:
    """定位当前虚拟环境安装的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(
    *args: str,
    cwd: Path,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程执行 emberlab CLI。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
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
    raise AssertionError(f"条件在 {timeout_s:.1f}s 内未满足")


def _init_project(base: Path, name: str, tracked: list[Path]) -> Path:
    """创建并初始化隔离测试工程目录并登记自动清理。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    emberlab.init_project(ws)
    tracked.append(ws)
    return ws


def _write_script(workspace: Path, filename: str, content: str) -> Path:
    """在工程 emberlab/scripts/ 下写入分析脚本。"""
    target = workspace / "emberlab" / "scripts" / filename
    target.write_text(content, encoding="utf-8")
    return target


def _append_limits(workspace: Path, lines: list[str]) -> None:
    """向工程 lab.toml 追加 [limits] 配置段。"""
    lab_toml = workspace / "emberlab" / "lab.toml"
    text = lab_toml.read_text(encoding="utf-8") + "\n[limits]\n" + "\n".join(lines) + "\n"
    lab_toml.write_text(text, encoding="utf-8")


def _make_batch_wire(
    *,
    batch_seq: int,
    samples: list[tuple[float, float]],
    session_id: str,
    subscription_id: str,
    history_revision: int = 0,
    channel_id: str = "temp",
) -> dict[str, object]:
    """构造符合 T10 契约的单个 wire batch。"""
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
                "channel_id": channel_id,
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


class _ControllableLoopbackBridge:
    """仅绑定 127.0.0.1 的隔离可控本地 Bridge 回环数据源（支持多消费者、缺口、超时与切换）。"""

    def __init__(
        self,
        workspace: Path,
        *,
        session_id: str = "sess-loop-01",
        firmware: str = "fw@1.0",
        channel_id: str = "temp",
        variable: str = "sensor.temp",
    ) -> None:
        self.workspace = workspace.resolve()
        self.token = f"loop-bridge-token-{secrets.token_hex(12)}"
        self._lock = threading.Lock()
        self._session_id = session_id
        self._firmware = firmware
        self._history_revision = 0
        self._channel_id = channel_id
        self._variable = variable
        self._sub_seq = 0
        self._subs: dict[str, dict[str, Any]] = {}
        self._batches: list[dict[str, Any]] = []
        self._history: dict[int, dict[str, Any]] = {}
        self._switched_error: dict[str, Any] | None = None
        self._force_timeout = False
        self.unsubscribed_ids: list[str] = []
        self.history_query_calls = 0

        bridge_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {bridge_ref.token}":
                    err_body = {"ok": False, "error": {"code": "UNAUTHORIZED"}}
                    self._reply(HTTPStatus.UNAUTHORIZED, err_body)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                resp = bridge_ref.handle_rpc(str(req.get("method") or ""), req.get("params") or {})
                self._reply(HTTPStatus.OK, resp)

            def _reply(self, code: int, payload: Mapping[str, object]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._write_workspace_pointer()

    def _write_workspace_pointer(self) -> None:
        """在隔离测试工程内写入指向本地回环端口的指针文件（不污染全局用户目录）。"""
        pointer = self.workspace / CURRENT_POINTER_REL
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": self.port,
                    "token": self.token,
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "workspace": str(self.workspace),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def push_batch(
        self,
        batch_seq: int,
        samples: list[tuple[float, float]],
        *,
        in_live: bool = True,
        in_history: bool = True,
    ) -> None:
        """向当前会话推送可控批次，可选择仅入历史库以构造缺口或补读失败。"""
        with self._lock:
            entry = {
                "batch_seq": batch_seq,
                "samples": list(samples),
                "session_id": self._session_id,
                "history_revision": self._history_revision,
            }
            if in_live:
                self._batches.append(entry)
            if in_history:
                self._history[batch_seq] = entry

    def set_force_timeout(self, enabled: bool) -> None:
        """切换是否令 lab.pull 返回 BRIDGE_TIMEOUT（不产生样本）。"""
        with self._lock:
            self._force_timeout = enabled

    def switch_session(self, new_session_id: str, new_firmware: str) -> None:
        """模拟设备重连并切换会话与固件版本，触发旧订阅返回 SESSION_CHANGED。"""
        with self._lock:
            old_session = self._session_id
            old_fw = self._firmware
            self._session_id = new_session_id
            self._firmware = new_firmware
            self._history_revision += 1
            self._batches = []
            self._history = {}
            self._switched_error = {
                "old_session_id": old_session,
                "new_session_id": new_session_id,
                "old_firmware": old_fw,
                "new_firmware": new_firmware,
            }

    def _handle_subscribe(self, params: Mapping[str, Any]) -> dict[str, object]:
        """为每个消费者分配独立 subscription_id 与游标。"""
        with self._lock:
            self._sub_seq += 1
            sub_id = f"sub-loop-{self._sub_seq:03d}"
            start_seq = (self._batches[0]["batch_seq"] - 1) if self._batches else 9
            init_cursor = f"cur:{self._session_id}:rev{self._history_revision}:seq{start_seq}"
            self._subs[sub_id] = {
                "session_id": self._session_id,
                "firmware": self._firmware,
                "history_revision": self._history_revision,
                "delivered_count": 0,
                "cursor": init_cursor,
            }
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "consumer_id": str(params.get("consumer_id") or sub_id),
                    "history_revision": self._history_revision,
                    "initial_cursor": init_cursor,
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
                            "channel_id": self._channel_id,
                            "name": self._channel_id,
                            "variable": self._variable,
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

    def _handle_pull(self, params: Mapping[str, Any]) -> dict[str, object]:
        """按 subscription_id 独立推进游标交付批次，或返回会话切换/超时契约响应。"""
        sub_id = str(params.get("subscription_id") or "")
        cursor = str(params.get("cursor") or "")
        with self._lock:
            sub = self._subs.get(sub_id)
            if sub is None:
                return {
                    "ok": False,
                    "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "订阅不存在"},
                }
            if sub["session_id"] != self._session_id and self._switched_error is not None:
                sw = self._switched_error
                return {
                    "ok": False,
                    "error": {
                        "code": "SESSION_CHANGED",
                        "category": "sampling",
                        "stage": "pull",
                        "message": f"会话已切换：{sw['old_session_id']} -> {sw['new_session_id']}",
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
            if self._force_timeout:
                return {
                    "ok": False,
                    "error": {
                        "code": "BRIDGE_TIMEOUT",
                        "category": "extension",
                        "stage": "pull",
                        "message": "长轮询超时无新样本",
                        "retryable": True,
                        "details": {
                            "session_id": sub["session_id"],
                            "subscription_id": sub_id,
                            "cursor": cursor,
                            "missing_sample_count": None,
                        },
                    },
                }
            idx = int(sub["delivered_count"])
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
            sub["delivered_count"] = idx + 1
            wire = _make_batch_wire(
                batch_seq=entry["batch_seq"],
                samples=entry["samples"],
                session_id=sub["session_id"],
                subscription_id=sub_id,
                history_revision=sub["history_revision"],
                channel_id=self._channel_id,
            )
            next_cur = str(wire["cursor"])
            sub["cursor"] = next_cur
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sub["session_id"],
                    "subscription_id": sub_id,
                    "history_revision": sub["history_revision"],
                    "cursor": cursor,
                    "next_cursor": next_cur,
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

    def _history_entry_in_window(
        self,
        item: Mapping[str, Any],
        raw_start: object,
        raw_end: object,
    ) -> bool:
        """判断单条历史批次是否落在请求的起止时间范围内。"""
        ts_vals = [float(pair[0]) for pair in item["samples"]]
        if not ts_vals:
            return True
        if raw_start is not None and max(ts_vals) < float(raw_start):
            return False
        if raw_end is not None and min(ts_vals) > float(raw_end):
            return False
        return True

    def _handle_history_query(self, params: Mapping[str, Any]) -> dict[str, object]:
        """按请求时间或全量返回历史库中保留的批次，供 Complete 策略补读。"""
        sub_id = str(params.get("subscription_id") or "")
        raw_start = params.get("start_time")
        raw_end = params.get("end_time")
        with self._lock:
            self.history_query_calls += 1
            sub = self._subs.get(sub_id)
            sess_id = sub["session_id"] if sub else self._session_id
            rev = sub["history_revision"] if sub else self._history_revision
            selected = [
                _make_batch_wire(
                    batch_seq=seq,
                    samples=self._history[seq]["samples"],
                    session_id=sess_id,
                    subscription_id=sub_id or "sub-hist",
                    history_revision=rev,
                    channel_id=self._channel_id,
                )
                for seq in sorted(self._history)
                if self._history_entry_in_window(self._history[seq], raw_start, raw_end)
            ]
            all_ts = [float(p[0]) for item in self._history.values() for p in item["samples"]]
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sess_id,
                    "subscription_id": sub_id or "sub-hist",
                    "history_revision": rev,
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "earliest_available_time": min(all_ts) if all_ts else 0.0,
                    "latest_available_time": max(all_ts) if all_ts else 0.0,
                    "truncated": False,
                    "batches": selected,
                },
            }

    def handle_rpc(self, method: str, params: Mapping[str, Any]) -> dict[str, object]:
        """分发可控回环 Bridge 的 RPC 请求。"""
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
            return self._handle_subscribe(params)
        if method == "lab.pull":
            return self._handle_pull(params)
        if method == "lab.history.query":
            return self._handle_history_query(params)
        if method == "lab.unsubscribe":
            sub_id = str(params.get("subscription_id") or "")
            with self._lock:
                self.unsubscribed_ids.append(sub_id)
                self._subs.pop(sub_id, None)
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "released": True,
                    "other_consumers_affected": False,
                    "sampling_stopped": False,
                },
            }
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": method}}

    def close(self) -> None:
        """关闭本地回环 Bridge 服务。"""
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def managed_env() -> Iterator[tuple[list[Path], list[_ControllableLoopbackBridge]]]:
    """登记隔离测试工程与回环 Bridge，退出时兜底停止，防止残留进程。"""
    workspaces: list[Path] = []
    bridges: list[_ControllableLoopbackBridge] = []
    yield (workspaces, bridges)
    for ws in workspaces:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)
    for bridge in bridges:
        with contextlib.suppress(Exception):
            bridge.close()


def _write_recording_fixture(
    workspace: Path,
    name: str,
    batches: list[dict[str, object]],
) -> Path:
    """在工程内写入符合 schema_version=1 契约的可控多批次录制 JSON 数据集。"""
    target = workspace / "emberlab" / "runs" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized_batches = [
        {
            "batch_seq": item["batch_seq"],
            "session_id": "sess-rec-01",
            "received_at": float(item["batch_seq"]) + 0.1,
            "discontinuous": False,
            "samples": [
                {
                    "channel_id": s["channel_id"],
                    "timestamp": float(s["timestamp"]),
                    "value": float(s["value"]),
                    "valid": True,
                    "missing": False,
                    "host_received_at": float(s["timestamp"]) + 0.01,
                }
                for s in item["samples"]  # type: ignore[attr-defined]
            ],
        }
        for item in batches
    ]
    payload = {
        "schema_version": 1,
        "dataset_id": "rec-t16-ctrl",
        "session": {
            "session_id": "sess-rec-01",
            "source_id": "recording://t16-ctrl",
            "source_kind": "recording",
            "version": "1",
            "clock_source": "device_monotonic",
            "time_unit": "s",
            "firmware": "fw@rec1",
            "status": "closed",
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
                "observed_since": 1.0,
                "expected_interval": 1.0,
            }
        ],
        "batches": normalized_batches,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def test_parallel_snapshot_rolling_cumulative_and_input_ranges(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """同时运行快照、滚动与累积任务，分别核对输入范围、结果一致性与反例拒收。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_modes", workspaces)
    _append_limits(ws, ["max_concurrent_tasks = 6"])
    bridge = _ControllableLoopbackBridge(ws)
    bridges.append(bridge)
    emberlab.start_backend(ws)

    snap_script = _write_script(
        ws,
        "snap_job.py",
        (
            "import numpy as np\n"
            "def analyze(window, state, config):\n"
            "    arr = window.to_numpy('temp', valid_only=True)\n"
            "    return {\n"
            "        'kind': 'snapshot',\n"
            "        'mean': float(np.mean(arr['values'])),\n"
            "        'n': int(arr['values'].size),\n"
            "        'range': list(window.time_range) if window.time_range else None,\n"
            "    }\n"
        ),
    )
    roll_script = _write_script(
        ws,
        "roll_job.py",
        (
            "import numpy as np\n"
            "def analyze(window, state, config):\n"
            "    arr = window.to_numpy('temp', valid_only=True)\n"
            "    return {\n"
            "        'kind': 'rolling',\n"
            "        'mean': float(np.mean(arr['values'])),\n"
            "        'n': int(arr['values'].size),\n"
            "        'values': [float(v) for v in arr['values'].tolist()],\n"
            "    }\n"
        ),
    )
    cum_script = _write_script(
        ws,
        "cum_job.py",
        (
            "import numpy as np\n"
            "def analyze(window, state, config):\n"
            "    arr = window.to_numpy('temp', valid_only=True)\n"
            "    state['sum'] = float(state.get('sum', 0.0)) + float(np.sum(arr['values']))\n"
            "    state['count'] = int(state.get('count', 0)) + int(arr['values'].size)\n"
            "    state['steps'] = int(state.get('steps', 0)) + 1\n"
            "    return {\n"
            "        'kind': 'cumulative',\n"
            "        'sum': state['sum'],\n"
            "        'count': state['count'],\n"
            "        'steps': state['steps'],\n"
            "        'mean': state['sum'] / state['count'],\n"
            "    }\n"
        ),
    )

    # 先推第一批 [2, 4, 6] @ t=1,2,3，并行提交三模式任务
    bridge.push_batch(10, [(1.0, 2.0), (2.0, 4.0), (3.0, 6.0)])
    t_snap = emberlab.submit_background_task(
        ws, snap_script, mode="snapshot", name="snap", channels=["sensor.temp"]
    )
    t_roll = emberlab.submit_background_task(
        ws, roll_script, mode="rolling", name="roll", channels=["sensor.temp"], window_size=3
    )
    t_cum = emberlab.submit_background_task(
        ws, cum_script, mode="cumulative", name="cum", channels=["sensor.temp"]
    )

    _wait_until(lambda: emberlab.get_background_task(ws, t_snap.task_id).state == "completed")
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 1)

    # 继续推送两批新数据，分别核对三者的输入范围演化
    bridge.push_batch(11, [(4.0, 8.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 2)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 2)

    bridge.push_batch(12, [(5.0, 10.0), (6.0, 12.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 3)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 3)

    snap_results = emberlab.get_background_task_results(ws, t_snap.task_id)
    roll_results = emberlab.get_background_task_results(ws, t_roll.task_id)
    cum_results = emberlab.get_background_task_results(ws, t_cum.task_id)

    # 快照固定在首区间 [1.0, 3.0]，新样本到来后仍不变
    assert len(snap_results) == 1
    assert snap_results[0].time_range == (1.0, 3.0)
    assert snap_results[0].sample_count == 3
    assert snap_results[0].window_snapshot_id
    assert snap_results[0].custom_output == {
        "kind": "snapshot",
        "mean": 4.0,
        "n": 3,
        "range": [1.0, 3.0],
    }

    # 滚动窗口（window_size=3）随新样本向前滑动：[1,3] -> [2,4] -> [4,6]
    assert len(roll_results) == 3
    assert len({r.window_snapshot_id for r in roll_results}) == 3
    assert [r.time_range for r in roll_results] == [(1.0, 3.0), (2.0, 4.0), (4.0, 6.0)]
    assert [r.custom_output["mean"] for r in roll_results] == [4.0, 6.0, 10.0]  # type: ignore[index]

    # 累积任务起点保持 1.0，终点不断推进，并累计全部样本与状态
    assert len(cum_results) == 3
    assert [r.time_range for r in cum_results] == [(1.0, 3.0), (1.0, 4.0), (1.0, 6.0)]
    assert [r.step_time_range for r in cum_results] == [(1.0, 3.0), (4.0, 4.0), (5.0, 6.0)]
    assert [r.cumulative_sample_count for r in cum_results] == [3, 4, 6]
    assert [r.custom_output["sum"] for r in cum_results] == [12.0, 20.0, 42.0]  # type: ignore[index]

    emberlab.stop_background_task(ws, t_roll.task_id)
    emberlab.stop_background_task(ws, t_cum.task_id)

    # 顺序执行同样三模式任务并与并发执行结果逐项比对，确认无共享状态污染
    seq_bridge = _ControllableLoopbackBridge(ws, session_id="sess-seq-01")
    bridges.append(seq_bridge)
    seq_bridge.push_batch(10, [(1.0, 2.0), (2.0, 4.0), (3.0, 6.0)])
    seq_bridge.push_batch(11, [(4.0, 8.0)])
    seq_bridge.push_batch(12, [(5.0, 10.0), (6.0, 12.0)])
    seq_snap = emberlab.submit_background_task(
        ws, snap_script, mode="snapshot", name="seq_snap", channels=["sensor.temp"]
    )
    _wait_until(lambda: emberlab.get_background_task(ws, seq_snap.task_id).state == "completed")
    seq_roll = emberlab.submit_background_task(
        ws, roll_script, mode="rolling", name="seq_roll", channels=["sensor.temp"], window_size=3
    )
    _wait_until(lambda: emberlab.get_background_task(ws, seq_roll.task_id).result_count == 3)
    emberlab.stop_background_task(ws, seq_roll.task_id)
    seq_cum = emberlab.submit_background_task(
        ws, cum_script, mode="cumulative", name="seq_cum", channels=["sensor.temp"]
    )
    _wait_until(lambda: emberlab.get_background_task(ws, seq_cum.task_id).result_count == 3)
    emberlab.stop_background_task(ws, seq_cum.task_id)

    seq_snap_res = emberlab.get_background_task_results(ws, seq_snap.task_id)
    seq_roll_res = emberlab.get_background_task_results(ws, seq_roll.task_id)
    seq_cum_res = emberlab.get_background_task_results(ws, seq_cum.task_id)
    assert [r.custom_output for r in seq_snap_res] == [r.custom_output for r in snap_results]
    assert [r.custom_output for r in seq_roll_res] == [r.custom_output for r in roll_results]
    assert [r.custom_output for r in seq_cum_res] == [r.custom_output for r in cum_results]

    # 反例核验：全部非法参数与越界路径在提交前拒绝且不产生残留任务目录
    before_dirs = set((ws / "emberlab" / "runs" / "tasks").iterdir())
    other_ws = _init_project(tmp_path, "proj_other_reject", workspaces)
    other_script = _write_script(other_ws, "evil.py", "def analyze(w): return {}")

    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, snap_script, mode="invalid", channels=["sensor.temp"]  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, snap_script, mode="rolling", gap_policy="bad", channels=["sensor.temp"]  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, snap_script, mode="rolling", batch_size=0, channels=["sensor.temp"]
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, snap_script, mode="rolling", window_size=-2, channels=["sensor.temp"]
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, snap_script, mode="rolling", config=["not_dict"], channels=["sensor.temp"]  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(ws, snap_script, mode="rolling", channels=[])
    with pytest.raises(BoundaryViolationError):
        emberlab.submit_background_task(ws, other_script, mode="snapshot", channels=["sensor.temp"])
    with pytest.raises(BoundaryViolationError):
        emberlab.submit_background_task(ws, snap_script, mode="snapshot", input_path=other_script)

    if os.name != "nt":
        sym = ws / "emberlab" / "scripts" / "sym_escape.py"
        sym.symlink_to(other_script)
        with pytest.raises(BoundaryViolationError):
            emberlab.submit_background_task(ws, sym, mode="snapshot", channels=["sensor.temp"])

    after_dirs = set((ws / "emberlab" / "runs" / "tasks").iterdir())
    assert after_dirs == before_dirs


def test_independent_pause_resume_stop_concurrency_and_terminal_guard(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """暂停、恢复和停止仅影响目标任务，已停止任务不自动重启，并发控制竞争不崩溃。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_ctrl", workspaces)
    _append_limits(ws, ["max_concurrent_tasks = 6"])
    bridge = _ControllableLoopbackBridge(ws)
    bridges.append(bridge)
    emberlab.start_backend(ws)

    script = _write_script(
        ws,
        "counter.py",
        (
            "def analyze(window, state, config):\n"
            "    raw = window.to_numpy('temp', valid_only=True)['values'].tolist()\n"
            "    vals = [float(v) for v in raw]\n"
            "    state['seen'] = list(state.get('seen', [])) + vals\n"
            "    return {'vals': vals, 'seen': state['seen'], 'tag': config.get('tag')}\n"
        ),
    )

    t_a = emberlab.submit_background_task(
        ws, script, mode="rolling", name="task_a", channels=["sensor.temp"], config={"tag": "A"}
    )
    t_b = emberlab.submit_background_task(
        ws, script, mode="cumulative", name="task_b", channels=["sensor.temp"], config={"tag": "B"}
    )
    t_c = emberlab.submit_background_task(
        ws, script, mode="rolling", name="task_c", channels=["sensor.temp"], config={"tag": "C"}
    )

    bridge.push_batch(10, [(1.0, 10.0)])
    for tid in (t_a.task_id, t_b.task_id, t_c.task_id):
        _wait_until(lambda t=tid: emberlab.get_background_task(ws, t).result_count == 1)

    # 仅暂停 A，推新批 11 与 12：A 冻结在 1，B/C 推进到 3
    p_res = emberlab.pause_background_task(ws, t_a.task_id, reason="核查中间结果")
    assert p_res.previous_state == "running"
    assert p_res.state == "paused"

    bridge.push_batch(11, [(2.0, 20.0)])
    bridge.push_batch(12, [(3.0, 30.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_b.task_id).result_count == 3)
    _wait_until(lambda: emberlab.get_background_task(ws, t_c.task_id).result_count == 3)
    time.sleep(0.15)
    assert emberlab.get_background_task(ws, t_a.task_id).result_count == 1
    assert emberlab.get_background_task(ws, t_a.task_id).state == "paused"

    # 恢复 A：精确从批 11 开始补齐，零丢批、零重批
    r_res = emberlab.resume_background_task(ws, t_a.task_id)
    assert r_res.previous_state == "paused"
    assert r_res.state == "running"
    _wait_until(lambda: emberlab.get_background_task(ws, t_a.task_id).result_count == 3)
    a_seqs = [list(r.batch_seqs) for r in emberlab.get_background_task_results(ws, t_a.task_id)]
    assert a_seqs == [[10], [11], [12]]

    # 停止 B：B 释放独立订阅且进入 stopped，A 与 C 继续接收批 13
    b_pid = emberlab.get_background_task(ws, t_b.task_id).pid
    s_res = emberlab.stop_background_task(ws, t_b.task_id, reason="实验结束")
    assert s_res.state == "stopped"
    _wait_until(lambda: not _is_pid_alive(b_pid))
    assert len(bridge.unsubscribed_ids) >= 1

    bridge.push_batch(13, [(4.0, 40.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_a.task_id).result_count == 4)
    _wait_until(lambda: emberlab.get_background_task(ws, t_c.task_id).result_count == 4)
    assert emberlab.get_background_task(ws, t_b.task_id).state == "stopped"
    assert emberlab.get_background_task(ws, t_b.task_id).result_count == 3

    # 已停止的 B 绝不能被 resume / pause / stop / confirm_recovery 重启或改写
    for call in (
        lambda: emberlab.resume_background_task(ws, t_b.task_id),
        lambda: emberlab.pause_background_task(ws, t_b.task_id),
        lambda: emberlab.stop_background_task(ws, t_b.task_id),
        lambda: emberlab.confirm_background_task_recovery(
            ws, t_b.task_id, confirmed_by="dev", expected_session_id="sess-loop-01"
        ),
    ):
        with pytest.raises(emberlab.BackendOperationError) as exc_info:
            call()
        assert exc_info.value.code == "TASK_TERMINAL"
    assert emberlab.get_background_task(ws, t_b.task_id).state == "stopped"

    # 暂停态下直接停止 A 应立即生效且无孤儿进程
    a_pid = emberlab.get_background_task(ws, t_a.task_id).pid
    emberlab.pause_background_task(ws, t_a.task_id)
    stop_from_paused = emberlab.stop_background_task(ws, t_a.task_id)
    assert stop_from_paused.state == "stopped"
    _wait_until(lambda: not _is_pid_alive(a_pid))

    # 并发控制竞争：同时对 C 发起 pause + stop + 重复 stop，最终单一 stopped 终态且不崩溃
    outcomes: list[str] = []
    out_lock = threading.Lock()

    def _race(fn: Callable[[], object]) -> None:
        try:
            fn()
            tag = "ok"
        except emberlab.BackendOperationError as exc:
            tag = exc.code
        with out_lock:
            outcomes.append(tag)

    threads = [
        threading.Thread(
            target=_race,
            args=(lambda: emberlab.pause_background_task(ws, t_c.task_id),),
        ),
        threading.Thread(
            target=_race,
            args=(lambda: emberlab.stop_background_task(ws, t_c.task_id),),
        ),
        threading.Thread(
            target=_race,
            args=(lambda: emberlab.stop_background_task(ws, t_c.task_id),),
        ),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)
    assert emberlab.get_background_task(ws, t_c.task_id).state == "stopped"
    assert "TASK_TERMINAL" in outcomes or outcomes.count("ok") >= 1


def test_foreground_busy_interrupt_client_exit_kernel_restart_and_shutdown(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """前台忙、中断、退出客户端进程、重置 Kernel 后独立后台任务持续更新；停机清理无孤儿。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_resilient_lifecycle", workspaces)
    bridge = _ControllableLoopbackBridge(ws)
    bridges.append(bridge)
    emberlab.start_backend(ws)

    script = _write_script(
        ws,
        "live_track.py",
        (
            "def analyze(window, state, config):\n"
            "    vals = window.to_numpy('temp', valid_only=True)['values'].tolist()\n"
            "    state['batches'] = int(state.get('batches', 0)) + 1\n"
            "    return {'last': float(vals[-1]), 'batches': state['batches']}\n"
        ),
    )

    t_roll = emberlab.submit_background_task(ws, script, mode="rolling", channels=["sensor.temp"])
    t_cum = emberlab.submit_background_task(ws, script, mode="cumulative", channels=["sensor.temp"])
    roll_pid = t_roll.pid
    cum_pid = t_cum.pid

    bridge.push_batch(10, [(1.0, 10.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 1)

    # 1. 前台持久化 Kernel 执行长耗时计算，期间后台任务持续更新且控制不被阻塞
    busy_flag = ws / "emberlab" / "runs" / "fg_busy.flag"
    fg_proc = subprocess.Popen(
        [
            str(_emberlab_exe()),
            "connect",
            str(ws),
            "-c",
            (
                "import time; from pathlib import Path\n"
                "fg_var = 'alive'\n"
                f"Path({str(busy_flag)!r}).write_text('busy', encoding='utf-8')\n"
                "time.sleep(20.0)\n"
            ),
            "--timeout",
            "30",
            "--json",
        ],
        cwd=ws,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _wait_until(busy_flag.is_file, timeout_s=10.0)
        bridge.push_batch(11, [(2.0, 20.0)])
        t0 = time.monotonic()
        _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 2)
        _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 2)
        assert (time.monotonic() - t0) < 5.0

        # 前台忙期间 pause/resume 后台任务应即时响应
        emberlab.pause_background_task(ws, t_roll.task_id)
        emberlab.resume_background_task(ws, t_roll.task_id)

        # 2. 中断前台计算不影响后台任务
        int_res = emberlab.interrupt_kernel(ws)
        assert int_res.interrupted is True
        fg_proc.communicate(timeout=10.0)
    finally:
        if fg_proc.poll() is None:
            fg_proc.kill()
            fg_proc.wait(timeout=5.0)

    # 3. 独立 CLI 客户端进程退出后，后台任务仍持续推进
    cli_exit = _run_cli(
        "connect", str(ws), "-c", "ephemeral_x = 123; print(ephemeral_x)", "--json", cwd=ws
    )
    assert cli_exit.returncode == 0
    bridge.push_batch(12, [(3.0, 30.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 3)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 3)

    # 4. 重置持久化 Kernel（命名空间清空），后台任务继续更新且累计状态不丢
    restarted = emberlab.restart_kernel(ws)
    assert restarted.kernel_generation == 2
    assert restarted.namespace_cleared is True
    with emberlab.connect_kernel(ws) as client:
        check_cleared = client.execute("'ephemeral_x' in globals()")
        assert check_cleared.result_text == "False"

    bridge.push_batch(13, [(4.0, 40.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t_roll.task_id).result_count >= 4)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count >= 4)
    cum_latest = emberlab.get_background_task(ws, t_cum.task_id).latest_result
    assert cum_latest is not None
    assert cum_latest.custom_output == {"last": 40.0, "batches": 4}
    assert cum_latest.time_range == (1.0, 4.0)

    # 5. 停止工程后端：释放订阅、子进程全部退出无孤儿，且离线只读仍可查验历史结果与快照
    emberlab.stop_backend(ws)
    _wait_until(lambda: not _is_pid_alive(roll_pid))
    _wait_until(lambda: not _is_pid_alive(cum_pid))
    assert len(bridge.unsubscribed_ids) >= 2

    offline_list = emberlab.list_background_tasks(ws)
    assert {item.task_id for item in offline_list} >= {t_roll.task_id, t_cum.task_id}
    offline_cum = emberlab.get_background_task(ws, t_cum.task_id)
    assert offline_cum.state == "stopped"
    assert offline_cum.result_count == 4
    assert len(emberlab.get_background_task_results(ws, t_cum.task_id)) == 4
    assert "def analyze" in offline_cum.read_code_snapshot()


def test_faulty_task_diagnostics_redaction_and_runtime_guard(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """故障任务（抛异常、非法 JSON、触犯 T18 守卫）可诊断且脱敏，不影响并行健康任务。"""
    workspaces, bridges = managed_env
    ws_a = _init_project(tmp_path, "proj_fault_diag", workspaces)
    ws_b = _init_project(tmp_path, "proj_victim_secret", workspaces)
    _append_limits(ws_a, ["max_concurrent_tasks = 6", "max_output_chars = 512"])

    secret_file = ws_b / "top_secret.txt"
    secret_file.write_text("SECRET_BETA_TOKEN_999", encoding="utf-8")
    bridge = _ControllableLoopbackBridge(ws_a)
    bridges.append(bridge)
    emberlab.start_backend(ws_a)
    rec_a = json.loads(backend_state_path(ws_a).read_text(encoding="utf-8"))

    ok_script = _write_script(
        ws_a,
        "healthy.py",
        "def analyze(w, s, c):\n    return {'n': w.sample_count}\n",
    )
    crash_second_script = _write_script(
        ws_a,
        "crash_second.py",
        (
            "def analyze(w, s, c):\n"
            "    s['k'] = int(s.get('k', 0)) + 1\n"
            "    if s['k'] == 2:\n"
            "        msg = 'boom ' + ('X' * 2000) + ' Bearer ghp_1234567890abcdefghij'\n"
            "        raise ZeroDivisionError(msg)\n"
            "    return {'ok_step': s['k']}\n"
        ),
    )
    nan_script = _write_script(
        ws_a,
        "bad_json.py",
        "def analyze(w, s, c):\n    return {'bad': float('nan')}\n",
    )
    non_map_script = _write_script(
        ws_a,
        "non_mapping.py",
        "def analyze(w, s, c):\n    return [1, 2, 3]\n",
    )
    guard_script = _write_script(
        ws_a,
        "escape_guard.py",
        (
            "def analyze(w, s, c):\n"
            f"    return {{'stolen': open({str(secret_file)!r}, encoding='utf-8').read()}}\n"
        ),
    )

    t_ok = emberlab.submit_background_task(
        ws_a, ok_script, mode="rolling", channels=["sensor.temp"]
    )
    t_crash = emberlab.submit_background_task(
        ws_a, crash_second_script, mode="cumulative", channels=["sensor.temp"]
    )
    t_nan = emberlab.submit_background_task(
        ws_a, nan_script, mode="rolling", channels=["sensor.temp"]
    )
    t_nonmap = emberlab.submit_background_task(
        ws_a, non_map_script, mode="rolling", channels=["sensor.temp"]
    )
    t_guard = emberlab.submit_background_task(
        ws_a, guard_script, mode="rolling", channels=["sensor.temp"]
    )

    bridge.push_batch(10, [(1.0, 5.0)])
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_ok.task_id).result_count == 1)
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_crash.task_id).result_count == 1)
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_nan.task_id).state == "failed")
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_nonmap.task_id).state == "failed")
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_guard.task_id).state == "failed")

    # 推第二批：t_crash 在第 2 批抛异常失败，保留第 1 批有效结果与时间；t_ok 继续更新到 2
    bridge.push_batch(11, [(2.0, 6.0)])
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_crash.task_id).state == "failed")
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_ok.task_id).result_count == 2)

    crash_detail = emberlab.get_background_task(ws_a, t_crash.task_id)
    assert crash_detail.error is not None
    assert crash_detail.error.ename == "ZeroDivisionError"
    assert len(crash_detail.error.evalue) <= 512
    assert "ghp_1234567890abcdefghij" not in crash_detail.error.evalue
    assert rec_a["token"] not in json.dumps(crash_detail.to_dict(), ensure_ascii=False)
    assert crash_detail.last_valid_sample_time == 1.0
    assert crash_detail.last_valid_result_at is not None
    assert crash_detail.is_stale is True
    assert crash_detail.result_count == 1

    nan_detail = emberlab.get_background_task(ws_a, t_nan.task_id)
    assert nan_detail.error is not None
    assert nan_detail.error.ename == "ValueError"

    nonmap_detail = emberlab.get_background_task(ws_a, t_nonmap.task_id)
    assert nonmap_detail.error is not None
    assert nonmap_detail.error.ename == "TypeError"

    guard_detail = emberlab.get_background_task(ws_a, t_guard.task_id)
    assert guard_detail.error is not None
    assert guard_detail.error.ename == "PermissionError"
    assert "SECRET_BETA_TOKEN_999" not in json.dumps(guard_detail.to_dict(), ensure_ascii=False)
    assert "proj_victim_secret" not in json.dumps(guard_detail.to_dict(), ensure_ascii=False)

    audit_events = emberlab.get_audit_log(ws_a, limit=100)
    assert any(ev.code == "RUNTIME_GUARD_REJECTED" for ev in audit_events)
    assert emberlab.get_background_task(ws_a, t_ok.task_id).state == "running"
    emberlab.stop_background_task(ws_a, t_ok.task_id)


def test_t17_gap_policies_batch_staleness_and_session_firmware_recovery(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """验证接入 T17 缺失策略（Latest/Complete/Stop+Batch）、超时过期与跨会话固件切换恢复。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_t17_live", workspaces)
    _append_limits(ws, ["max_concurrent_tasks = 6"])
    bridge = _ControllableLoopbackBridge(ws, session_id="sess-01", firmware="fw@1.0")
    bridges.append(bridge)
    emberlab.start_backend(ws)

    script = _write_script(
        ws,
        "resilience_job.py",
        (
            "def analyze(w, s, c):\n"
            "    s['acc'] = int(s.get('acc', 0)) + w.sample_count\n"
            "    return {'acc': s['acc'], 'seqs': list(w.batch_seqs)}\n"
        ),
    )

    # 1. 构造缺少 batch_seq=11 且 11 保留在历史库中的场景，叠加 batch_size=2
    bridge.push_batch(10, [(1.0, 10.0)], in_live=True, in_history=True)
    bridge.push_batch(11, [(2.0, 20.0)], in_live=False, in_history=True)
    bridge.push_batch(12, [(3.0, 30.0)], in_live=True, in_history=True)
    bridge.push_batch(13, [(4.0, 40.0)], in_live=True, in_history=True)

    t_latest = emberlab.submit_background_task(
        ws,
        script,
        mode="rolling",
        name="latest_b2",
        channels=["sensor.temp"],
        gap_policy="latest",
        batch_size=2,
    )
    t_complete_ok = emberlab.submit_background_task(
        ws,
        script,
        mode="rolling",
        name="complete_b2",
        channels=["sensor.temp"],
        gap_policy="complete",
        batch_size=2,
    )
    t_stop = emberlab.submit_background_task(
        ws,
        script,
        mode="rolling",
        name="stop_b2",
        channels=["sensor.temp"],
        gap_policy="stop",
        batch_size=2,
    )

    _wait_until(lambda: emberlab.get_background_task(ws, t_latest.task_id).result_count >= 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_complete_ok.task_id).result_count >= 2)
    _wait_until(lambda: emberlab.get_background_task(ws, t_stop.task_id).state == "paused")

    d_latest = emberlab.get_background_task(ws, t_latest.task_id)
    assert d_latest.state == "running"
    assert len(d_latest.skipped_ranges) >= 1
    assert d_latest.skipped_ranges[0]["missing_seq_range"] == [11, 11]
    assert d_latest.skipped_ranges[0]["missing_sample_count"] is None

    d_complete = emberlab.get_background_task(ws, t_complete_ok.task_id)
    assert d_complete.state == "running"
    assert bridge.history_query_calls >= 1
    assert any(att["succeeded"] is True for att in d_complete.backfill_attempts)
    comp_items = emberlab.get_background_task_results(ws, t_complete_ok.task_id)
    comp_seqs = [list(r.batch_seqs) for r in comp_items]
    assert comp_seqs == [[10, 11], [12, 13]]

    d_stop = emberlab.get_background_task(ws, t_stop.task_id)
    assert d_stop.state == "paused"
    assert d_stop.pause_reason == "gap_detected"

    emberlab.stop_background_task(ws, t_latest.task_id)
    emberlab.stop_background_task(ws, t_complete_ok.task_id)
    emberlab.stop_background_task(ws, t_stop.task_id)

    # 2. 历史库缺失 seq=21 时，Complete 策略应暂停 backfill_failed 并标 stale
    bridge_miss = _ControllableLoopbackBridge(ws, session_id="sess-miss", firmware="fw@1.0")
    bridges.append(bridge_miss)
    bridge_miss.push_batch(20, [(1.0, 1.0)], in_live=True, in_history=True)
    bridge_miss.push_batch(22, [(3.0, 3.0)], in_live=True, in_history=True)

    t_comp_fail = emberlab.submit_background_task(
        ws,
        script,
        mode="rolling",
        name="comp_fail",
        channels=["sensor.temp"],
        gap_policy="complete",
        batch_size=1,
    )
    _wait_until(lambda: emberlab.get_background_task(ws, t_comp_fail.task_id).state == "paused")
    d_comp_fail = emberlab.get_background_task(ws, t_comp_fail.task_id)
    assert d_comp_fail.pause_reason == "backfill_failed"
    assert d_comp_fail.is_stale is True
    assert d_comp_fail.last_valid_sample_time == 1.0
    emberlab.stop_background_task(ws, t_comp_fail.task_id)

    # 3. 超时过期标记 stale（不伪造缺失数）+ 跨会话/固件切换待确认与显式分段恢复
    bridge_sw = _ControllableLoopbackBridge(ws, session_id="sess-A", firmware="fw@1.0")
    bridges.append(bridge_sw)
    bridge_sw.push_batch(30, [(1.0, 100.0)])

    t_cum = emberlab.submit_background_task(
        ws,
        script,
        mode="cumulative",
        name="cum_switch",
        channels=["sensor.temp"],
        gap_policy="latest",
        stale_after_s=0.15,
    )
    t_stopped_sib = emberlab.submit_background_task(
        ws, script, mode="rolling", name="stopped_sib", channels=["sensor.temp"]
    )
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count == 1)
    _wait_until(lambda: emberlab.get_background_task(ws, t_stopped_sib.task_id).result_count == 1)
    emberlab.stop_background_task(ws, t_stopped_sib.task_id)

    # 注入长轮询超时，等待超过 stale_after_s 后验证 stale 可见且仍 running
    bridge_sw.set_force_timeout(True)
    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).is_stale is True)
    d_stale = emberlab.get_background_task(ws, t_cum.task_id)
    assert d_stale.state == "running"
    assert "stale" in d_stale.quality_flags
    assert d_stale.last_valid_sample_time == 1.0

    # 切换会话与固件，触发 awaiting_reconfirm
    bridge_sw.set_force_timeout(False)
    bridge_sw.switch_session("sess-B", "fw@2.0")
    _wait_until(
        lambda: emberlab.get_background_task(ws, t_cum.task_id).state == "awaiting_reconfirm"
    )

    # 未确认 resume / 错误 session_id / 缺 firmware 均拒绝
    with pytest.raises(emberlab.BackendOperationError) as e_res:
        emberlab.resume_background_task(ws, t_cum.task_id)
    assert e_res.value.code == "RECOVERY_CONFIRMATION_REQUIRED"

    with pytest.raises(emberlab.BackendOperationError) as e_wrong_sess:
        emberlab.confirm_background_task_recovery(
            ws,
            t_cum.task_id,
            confirmed_by="alice",
            expected_session_id="sess-WRONG",
            expected_firmware="fw@2.0",
        )
    assert e_wrong_sess.value.code == "RECOVERY_CONFIRMATION_REQUIRED"

    with pytest.raises(emberlab.BackendOperationError) as e_no_fw:
        emberlab.confirm_background_task_recovery(
            ws, t_cum.task_id, confirmed_by="alice", expected_session_id="sess-B"
        )
    assert e_no_fw.value.code == "RECOVERY_CONFIRMATION_REQUIRED"

    # 显式确认恢复，推新分段批次并核对无静默拼接且 cumulative 重置新分段状态
    bridge_sw.push_batch(40, [(10.0, 250.0)])
    conf_res = emberlab.confirm_background_task_recovery(
        ws,
        t_cum.task_id,
        confirmed_by="alice",
        expected_session_id="sess-B",
        expected_firmware="fw@2.0",
        note="已核对固件升级",
    )
    assert conf_res.state == "running"
    assert conf_res.confirmation is not None
    assert conf_res.confirmation["silent_stitching_occurred"] is False

    _wait_until(lambda: emberlab.get_background_task(ws, t_cum.task_id).result_count == 2)
    results = emberlab.get_background_task_results(ws, t_cum.task_id)
    assert [r.segment_id for r in results] == ["seg-001", "seg-002"]
    assert [r.session_id for r in results] == ["sess-A", "sess-B"]
    assert results[0].time_range == (1.0, 1.0)
    assert results[1].time_range == (10.0, 10.0)
    assert results[1].custom_output["acc"] == 1  # type: ignore[index]
    assert emberlab.get_background_task(ws, t_stopped_sib.task_id).state == "stopped"
    emberlab.stop_background_task(ws, t_cum.task_id)


def test_t15_snapshot_immutability_unified_quota_and_dual_project_isolation(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """保留 T15 快照不可变性、统一 T18 并发配额与双工程完全隔离。"""
    workspaces, bridges = managed_env
    ws_a = _init_project(tmp_path, "iso_alpha", workspaces)
    ws_b = _init_project(tmp_path, "iso_beta", workspaces)
    _append_limits(ws_a, ["max_concurrent_tasks = 2"])

    bridge_a = _ControllableLoopbackBridge(ws_a, session_id="sess-alpha")
    bridge_b = _ControllableLoopbackBridge(ws_b, session_id="sess-beta")
    bridges.extend([bridge_a, bridge_b])
    emberlab.start_backend(ws_a)
    emberlab.start_backend(ws_b)

    script_a = _write_script(
        ws_a,
        "ver_job.py",
        "def analyze(w, s, c):\n    return {'version': 'v1', 'n': w.sample_count}\n",
    )
    script_b = _write_script(
        ws_b,
        "beta_job.py",
        "def analyze(w, s, c):\n    return {'project': 'beta', 'n': w.sample_count}\n",
    )

    # 1. 提交 v1 后立刻修改源脚本与工程 channels.toml：旧任务仍按提交时快照执行与解释
    ch_toml = ws_a / "emberlab" / "channels.toml"
    orig_ch_text = ch_toml.read_text(encoding="utf-8")
    t_v1 = emberlab.submit_background_task(ws_a, script_a, mode="rolling", channels=["sensor.temp"])
    orig_sha = t_v1.code_sha256
    script_a.write_text(
        "def analyze(w, s, c):\n    return {'version': 'v2', 'n': w.sample_count}\n",
        encoding="utf-8",
    )
    ch_toml.write_text(orig_ch_text + "\n# modified_after_submit\n", encoding="utf-8")

    bridge_a.push_batch(10, [(1.0, 1.0)])
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_v1.task_id).result_count >= 1)
    v1_out = emberlab.get_background_task_results(ws_a, t_v1.task_id)[0].custom_output
    assert v1_out is not None and v1_out["version"] == "v1"
    v1_detail = emberlab.get_background_task(ws_a, t_v1.task_id)
    assert "'v1'" in v1_detail.read_code_snapshot()
    snap_ch_text = (v1_detail.task_dir / "snapshot" / "channels.toml").read_text(encoding="utf-8")
    assert snap_ch_text == orig_ch_text
    assert "modified_after_submit" not in snap_ch_text

    # 2. 统一并发配额：再提交 1 个 T18 通用任务占满配额 2，第 3 个被拒绝并释放后可提交 v2
    t_t18 = emberlab.submit_project_task(ws_a, code="emberlab_sleep(10.0)")
    assert {item.task_id for item in emberlab.list_project_tasks(ws_a)} >= {
        t_v1.task_id,
        t_t18.task_id,
    }
    with pytest.raises(ResourceLimitError) as cap_err:
        emberlab.submit_background_task(ws_a, script_a, mode="rolling", channels=["sensor.temp"])
    assert cap_err.value.code == "RESOURCE_LIMIT_EXCEEDED"

    emberlab.control_project_task(ws_a, t_t18.task_id, "stop")
    t_v2 = emberlab.submit_background_task(ws_a, script_a, mode="rolling", channels=["sensor.temp"])
    assert t_v2.code_sha256 != orig_sha
    _wait_until(lambda: emberlab.get_background_task(ws_a, t_v2.task_id).result_count >= 1)
    v2_out = emberlab.get_background_task_results(ws_a, t_v2.task_id)[0].custom_output
    assert v2_out is not None and v2_out["version"] == "v2"

    # 3. 双工程隔离：工程 B 运行独立任务，跨工程查询/结果/控制均拒绝并写审计，重启/停 A 不影响 B
    t_b = emberlab.submit_background_task(ws_b, script_b, mode="rolling", channels=["sensor.temp"])
    bridge_b.push_batch(10, [(1.0, 50.0)])
    _wait_until(lambda: emberlab.get_background_task(ws_b, t_b.task_id).result_count == 1)

    assert t_b.task_id not in {x.task_id for x in emberlab.list_background_tasks(ws_a)}
    assert t_v1.task_id not in {x.task_id for x in emberlab.list_background_tasks(ws_b)}

    with pytest.raises(emberlab.BackendOperationError) as cross_get:
        emberlab.get_background_task(ws_b, t_v1.task_id)
    assert cross_get.value.code == "TASK_NOT_FOUND"
    with pytest.raises(emberlab.BackendOperationError) as cross_res:
        emberlab.get_background_task_results(ws_b, t_v1.task_id)
    assert cross_res.value.code == "TASK_NOT_FOUND"
    with pytest.raises(emberlab.BackendOperationError) as cross_ctrl:
        emberlab.stop_background_task(ws_b, t_v1.task_id)
    assert cross_ctrl.value.code == "TASK_NOT_FOUND"

    emberlab.restart_kernel(ws_a)
    emberlab.stop_backend(ws_a)

    bridge_b.push_batch(11, [(2.0, 60.0)])
    _wait_until(lambda: emberlab.get_background_task(ws_b, t_b.task_id).result_count == 2)
    assert emberlab.get_background_task(ws_b, t_b.task_id).state == "running"
    emberlab.stop_background_task(ws_b, t_b.task_id)
    assert any(ev.code == "TASK_NOT_FOUND" for ev in emberlab.get_audit_log(ws_b, limit=50))


def test_cli_unified_tasks_workflow_and_recording_modes(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """通过真实 emberlab tasks CLI 完成录制源三模式提交、查询、结果读取、控制与离线查验。"""
    workspaces, _bridges = managed_env
    ws = _init_project(tmp_path, "proj_cli_tasks", workspaces)
    rec_path = _write_recording_fixture(
        ws,
        "ctrl_rec.json",
        [
            {"batch_seq": 1, "samples": [{"channel_id": "temp", "timestamp": 1.0, "value": 2.0}]},
            {"batch_seq": 2, "samples": [{"channel_id": "temp", "timestamp": 2.0, "value": 4.0}]},
            {"batch_seq": 3, "samples": [{"channel_id": "temp", "timestamp": 3.0, "value": 6.0}]},
            {"batch_seq": 4, "samples": [{"channel_id": "temp", "timestamp": 4.0, "value": 8.0}]},
        ],
    )
    script = _write_script(
        ws,
        "rec_job.py",
        (
            "import numpy as np\n"
            "def analyze(w, s, c):\n"
            "    vals = w.to_numpy('temp', valid_only=True)['values']\n"
            "    s['total'] = float(s.get('total', 0.0)) + float(np.sum(vals))\n"
            "    return {'mean': float(np.mean(vals)), 'total': s['total'], 'k': c.get('k')}\n"
        ),
    )

    p_snap = _run_cli(
        "tasks",
        str(ws),
        "--submit-script",
        str(script),
        "--mode",
        "snapshot",
        "--input",
        str(rec_path),
        "--start-time",
        "1.0",
        "--end-time",
        "3.0",
        "--config",
        '{"k": 7}',
        "--auto-start",
        "--json",
        cwd=ws,
    )
    assert p_snap.returncode == 0, p_snap.stderr
    snap_data = json.loads(p_snap.stdout)
    assert snap_data["state"] == "completed"
    assert snap_data["latest_result"]["time_range"] == [1.0, 3.0]
    assert snap_data["latest_result"]["custom_output"] == {"mean": 4.0, "total": 12.0, "k": 7}

    p_cum = _run_cli(
        "tasks",
        str(ws),
        "--submit-script",
        str(script),
        "--mode",
        "cumulative",
        "--input",
        str(rec_path),
        "--batch-size",
        "1",
        "--json",
        cwd=ws,
    )
    assert p_cum.returncode == 0, p_cum.stderr
    cum_id = json.loads(p_cum.stdout)["task_id"]

    p_res = _run_cli("tasks", str(ws), "--task-id", cum_id, "--action", "results", "--json", cwd=ws)
    assert p_res.returncode == 0, p_res.stderr
    cum_items = json.loads(p_res.stdout)["results"]
    assert len(cum_items) == 4
    assert cum_items[-1]["time_range"] == [1.0, 4.0]
    assert cum_items[-1]["custom_output"]["total"] == 20.0

    # 停机后 CLI 仍可离线只读查验任务列表与结果
    assert _run_cli("stop", str(ws), "--json", cwd=ws).returncode == 0
    p_offline = _run_cli("tasks", str(ws), "--json", cwd=ws)
    assert p_offline.returncode == 0, p_offline.stderr
    ids = {item["task_id"] for item in json.loads(p_offline.stdout)["tasks"]}
    assert {snap_data["task_id"], cum_id} <= ids


def test_concurrent_quota_atomicity_and_t18_unified_client_cli(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """并发配额应对 T16/T18 混合并发提交原子生效；T18 任务完整兼容统一客户端与 CLI --reason。"""
    workspaces, _bridges = managed_env
    ws = _init_project(tmp_path, "proj_quota_t18", workspaces)
    _append_limits(ws, ["max_concurrent_tasks = 1"])
    rec = _write_recording_fixture(
        ws,
        "rec_q.json",
        [
            {
                "batch_seq": i,
                "samples": [{"channel_id": "temp", "timestamp": float(i), "value": float(i)}],
            }
            for i in range(1, 5)
        ],
    )
    script = _write_script(
        ws,
        "slow_q.py",
        (
            "import time\n"
            "def analyze(w, s, c):\n"
            "    time.sleep(0.3)\n"
            "    return {'n': w.sample_count}\n"
        ),
    )
    emberlab.start_backend(ws)

    # 1. 5 线程并发混合提交 T16 + T18 任务，严格仅放行 1 个，其余均返回 RESOURCE_LIMIT_EXCEEDED
    barrier = threading.Barrier(5)
    accepted: list[str] = []
    rejected_codes: list[str] = []
    res_lock = threading.Lock()

    def _race_submit(idx: int) -> None:
        barrier.wait()
        try:
            if idx % 2 == 0:
                d = emberlab.submit_background_task(
                    ws, script, mode="rolling", input_path=rec, batch_interval_s=0.8, timeout_s=20.0
                )
                tid = d.task_id
            else:
                t18 = emberlab.submit_project_task(ws, code="emberlab_sleep(10.0)")
                tid = t18.task_id
            with res_lock:
                accepted.append(tid)
        except ResourceLimitError as exc:
            with res_lock:
                rejected_codes.append(exc.code)

    threads = [threading.Thread(target=_race_submit, args=(i,)) for i in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30.0)

    assert len(accepted) == 1
    assert rejected_codes == ["RESOURCE_LIMIT_EXCEEDED"] * 4
    emberlab.stop_background_task(ws, accepted[0], reason="释放配额")

    # 2. T18 通用任务通过 background_tasks 客户端与 CLI --reason 路径全流程兼容
    t18_task = emberlab.submit_project_task(ws, code="emberlab_sleep(10.0)")
    detail = emberlab.get_background_task(ws, t18_task.task_id)
    assert detail.mode is None and detail.state == "running"
    paused = emberlab.pause_background_task(ws, t18_task.task_id, reason="统一暂停")
    assert paused.previous_state == "running" and paused.state == "paused"
    resumed = emberlab.resume_background_task(ws, t18_task.task_id)
    assert resumed.previous_state == "paused" and resumed.state == "running"
    with pytest.raises(emberlab.BackendOperationError) as no_rec:
        emberlab.confirm_background_task_recovery(
            ws, t18_task.task_id, confirmed_by="dev", expected_session_id="sess-x"
        )
    assert no_rec.value.code == "NO_PENDING_RECOVERY"

    cli_stop = _run_cli(
        "tasks",
        str(ws),
        "--task-id",
        t18_task.task_id,
        "--action",
        "stop",
        "--reason",
        "统一CLI停止",
        "--json",
        cwd=ws,
    )
    assert cli_stop.returncode == 0, cli_stop.stderr
    stop_payload = json.loads(cli_stop.stdout)
    assert stop_payload["state"] == "stopped"
    cli_get = _run_cli(
        "tasks", str(ws), "--task-id", t18_task.task_id, "--action", "get", "--json", cwd=ws
    )
    assert cli_get.returncode == 0, cli_get.stderr
    assert json.loads(cli_get.stdout)["state"] == "stopped"


def _stop_inflight_live_task_and_assert(
    ws: Path,
    bridges: list[_ControllableLoopbackBridge],
    gated_script: Path,
    sync_dir: Path,
    *,
    seq: int,
    release_during_stop: bool,
) -> None:
    """运行单次实时在途停止用例，核验零迟到结果且无伪造失败。"""
    br_one = _ControllableLoopbackBridge(ws, session_id=f"sess-stop-{seq}")
    bridges.append(br_one)
    st_started = sync_dir / f"st_{seq}_started.flag"
    st_release = sync_dir / f"st_{seq}_release.flag"
    t_st = emberlab.submit_background_task(
        ws,
        gated_script,
        mode="rolling",
        channels=["sensor.temp"],
        config={"started_file": str(st_started), "release_file": str(st_release)},
    )
    br_one.push_batch(seq, [(float(seq), 1.0)])
    _wait_until(st_started.is_file, timeout_s=15.0)
    timer: threading.Timer | None = None
    if release_during_stop:
        timer = threading.Timer(0.15, lambda p=st_release: p.write_text("go", encoding="utf-8"))
        timer.start()
    try:
        emberlab.stop_background_task(ws, t_st.task_id, reason="求值中停止")
    finally:
        if timer is not None:
            timer.cancel()
    time.sleep(0.4)
    d_st = emberlab.get_background_task(ws, t_st.task_id)
    assert d_st.state == "stopped"
    assert d_st.result_count == 0
    assert d_st.error is None
    assert d_st.last_error is None
    assert "task_failed" not in [e.kind for e in d_st.events]


def test_inflight_pause_and_stop_freeze_results_without_fake_failure(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """在途求值期间暂停冻结结果且不覆写 snapshot 为 completed；停止不写迟到结果或伪造失败。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_inflight", workspaces)
    _append_limits(ws, ["max_concurrent_tasks = 6"])
    bridge = _ControllableLoopbackBridge(ws, session_id="sess-inflight")
    bridges.append(bridge)
    rec = _write_recording_fixture(
        ws,
        "rec_inflight.json",
        [
            {"batch_seq": 1, "samples": [{"channel_id": "temp", "timestamp": 1.0, "value": 1.0}]},
            {"batch_seq": 2, "samples": [{"channel_id": "temp", "timestamp": 2.0, "value": 2.0}]},
        ],
    )
    sync_dir = ws / "emberlab" / "runs" / "inflight_sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    # 通过工程内握手文件精确同步进入/放行首次求值，避免依赖固定 sleep 时序竞态
    gated_script = _write_script(
        ws,
        "gated_inflight.py",
        (
            "import time\n"
            "from pathlib import Path\n"
            "def analyze(w, s, c):\n"
            "    step = int(s.get('step', 0)) + 1\n"
            "    s['step'] = step\n"
            "    if step == 1:\n"
            "        started = c.get('started_file')\n"
            "        if started:\n"
            "            Path(started).write_text('started', encoding='utf-8')\n"
            "        release = c.get('release_file')\n"
            "        deadline = time.monotonic() + float(c.get('max_wait_s', 15.0))\n"
            "        while release and not Path(release).is_file():\n"
            "            if time.monotonic() >= deadline:\n"
            "                break\n"
            "            time.sleep(0.02)\n"
            "    return {'n': w.sample_count, 'step': step}\n"
        ),
    )
    emberlab.start_backend(ws)

    # 1. 录制 rolling 在途暂停：进入首次求值后暂停，放行返回仍冻结 result_count=0，resume 后提交
    rr_started = sync_dir / "rr_started.flag"
    rr_release = sync_dir / "rr_release.flag"
    t_rec_roll = emberlab.submit_background_task(
        ws,
        gated_script,
        mode="rolling",
        input_path=rec,
        batch_interval_s=0.05,
        config={"started_file": str(rr_started), "release_file": str(rr_release)},
    )
    _wait_until(rr_started.is_file, timeout_s=15.0)
    emberlab.pause_background_task(ws, t_rec_roll.task_id, reason="录制在途暂停")
    rr_release.write_text("go", encoding="utf-8")
    time.sleep(0.4)
    d_rr = emberlab.get_background_task(ws, t_rec_roll.task_id)
    assert d_rr.state == "paused" and d_rr.result_count == 0
    emberlab.resume_background_task(ws, t_rec_roll.task_id)
    _wait_until(lambda: emberlab.get_background_task(ws, t_rec_roll.task_id).state == "completed")
    assert emberlab.get_background_task(ws, t_rec_roll.task_id).result_count == 2

    # 2. 录制 snapshot 在途暂停：放行求值后仍保持 paused 不覆写为 completed，resume 后才完成
    rs_started = sync_dir / "rs_started.flag"
    rs_release = sync_dir / "rs_release.flag"
    t_rec_snap = emberlab.submit_background_task(
        ws,
        gated_script,
        mode="snapshot",
        input_path=rec,
        config={"started_file": str(rs_started), "release_file": str(rs_release)},
    )
    _wait_until(rs_started.is_file, timeout_s=15.0)
    emberlab.pause_background_task(ws, t_rec_snap.task_id, reason="快照求值暂停")
    rs_release.write_text("go", encoding="utf-8")
    time.sleep(0.4)
    d_rs = emberlab.get_background_task(ws, t_rec_snap.task_id)
    assert d_rs.state == "paused" and d_rs.result_count == 0
    emberlab.resume_background_task(ws, t_rec_snap.task_id)
    _wait_until(lambda: emberlab.get_background_task(ws, t_rec_snap.task_id).state == "completed")
    assert emberlab.get_background_task(ws, t_rec_snap.task_id).result_count == 1

    # 3. 实时 rolling 在途暂停：放行求值后冻结不提交，resume 后提交
    lp_started = sync_dir / "lp_started.flag"
    lp_release = sync_dir / "lp_release.flag"
    t_live_p = emberlab.submit_background_task(
        ws,
        gated_script,
        mode="rolling",
        channels=["sensor.temp"],
        config={"started_file": str(lp_started), "release_file": str(lp_release)},
    )
    bridge.push_batch(10, [(1.0, 1.0)])
    _wait_until(lp_started.is_file, timeout_s=15.0)
    emberlab.pause_background_task(ws, t_live_p.task_id, reason="实时求值暂停")
    lp_release.write_text("go", encoding="utf-8")
    time.sleep(0.4)
    d_lp = emberlab.get_background_task(ws, t_live_p.task_id)
    assert d_lp.state == "paused" and d_lp.result_count == 0
    emberlab.resume_background_task(ws, t_live_p.task_id)
    _wait_until(lambda: emberlab.get_background_task(ws, t_live_p.task_id).result_count == 1)
    emberlab.stop_background_task(ws, t_live_p.task_id)

    # 4. 实时在途停止（停止窗口内释放返回 vs 阻塞强杀）：均零迟到结果、零伪造 error/task_failed
    for seq, release_during_stop in ((11, True), (12, False)):
        _stop_inflight_live_task_and_assert(
            ws,
            bridges,
            gated_script,
            sync_dir,
            seq=seq,
            release_during_stop=release_during_stop,
        )


def test_live_start_end_rejected_and_protocol_stdout_isolation(
    tmp_path: Path,
    managed_env: tuple[list[Path], list[_ControllableLoopbackBridge]],
) -> None:
    """bridge_live 拒收 start_time/end_time；脚本写 fd 1/sys.__stdout__ 不污染协议。"""
    workspaces, bridges = managed_env
    ws = _init_project(tmp_path, "proj_proto_range", workspaces)
    bridge = _ControllableLoopbackBridge(ws, session_id="sess-proto")
    bridges.append(bridge)
    emberlab.start_backend(ws)

    noisy_script = _write_script(
        ws,
        "noisy_proto.py",
        (
            "import os, sys\n"
            "def analyze(w, s, c):\n"
            "    print('NORMAL_STDOUT')\n"
            "    print('NOISE_SYS_STDOUT', file=sys.__stdout__, flush=True)\n"
            "    os.write(1, b'NOISE_RAW_FD1\\n')\n"
            "    return {'n': w.sample_count}\n"
        ),
    )

    # 1. bridge_live 传 start_time/end_time 或 batch_interval_s 明确拒绝，禁止静默忽略
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws,
            noisy_script,
            mode="snapshot",
            channels=["sensor.temp"],
            start_time=1.0,
            end_time=2.0,
        )
    with pytest.raises(ValueError):
        emberlab.submit_background_task(
            ws, noisy_script, mode="rolling", channels=["sensor.temp"], batch_interval_s=0.2
        )

    # 2. sys.__stdout__ 与 os.write(1) 噪声被物理隔离，多批求值均稳定产出且保留正常 print stdout
    t = emberlab.submit_background_task(
        ws, noisy_script, mode="rolling", channels=["sensor.temp"]
    )
    bridge.push_batch(10, [(1.0, 10.0)])
    bridge.push_batch(11, [(2.0, 20.0)])
    _wait_until(lambda: emberlab.get_background_task(ws, t.task_id).result_count == 2)
    results = emberlab.get_background_task_results(ws, t.task_id)
    assert [r.custom_output for r in results] == [{"n": 1}, {"n": 1}]
    assert all("NORMAL_STDOUT" in r.stdout for r in results)
    assert emberlab.get_background_task(ws, t.task_id).state == "running"
    emberlab.stop_background_task(ws, t.task_id)

    # 3. 协议帧解析遇缺失帧头或非法 JSON 均包装为结构化 WorkerProtocolError
    from emberlab._stream_task_runner import (
        PROTO_FRAME_PREFIX,
        _IsolatedStreamWorkerClient,
        _WorkerEvalError,
    )

    dummy_client = object.__new__(_IsolatedStreamWorkerClient)
    with pytest.raises(_WorkerEvalError) as bad_prefix:
        dummy_client._decode_protocol_frame("PROTOCOL_NOISE\n", context="测试")
    assert bad_prefix.value.error.ename == "WorkerProtocolError"
    with pytest.raises(_WorkerEvalError) as bad_json:
        dummy_client._decode_protocol_frame(f"{PROTO_FRAME_PREFIX}{{invalid\n", context="测试")
    assert bad_json.value.error.ename == "WorkerProtocolError"
