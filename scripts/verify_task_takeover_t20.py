"""EmberProbe Lab v0.1 T20 本地无设备回环与人工接管验证脚本（对应 Issue #21 / A3、A4 软件项）。

全程仅在系统临时目录（Linux 为 /tmp）使用隔离测试工程与本地 127.0.0.1 回环 HTTP Bridge，
复用已合入 main 的 T16/T18 统一进程隔离任务管理、权限守卫与 T19 真实 MCP 计算工具；
可选通过 --dev-dir 只读联调本地上游 T11+T19 开发副本。
明确声明 hardware_executed = False、hardware_verified = False，模拟与回环绝不等于真机实测。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import emberlab
from emberlab.bridge import CURRENT_POINTER_REL
from emberlab.kernel_backend import stop_backend

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_T20_PATH = REPO_ROOT / "scripts" / "upstream_t20_takeover_harness.cjs"

PENDING_REAL_HARDWARE_ITEMS: tuple[str, ...] = (
    (
        "真实 MCU + 普通传感器持续采样下，经真实 EmberProbe MCP 查验变量并提交滚动脚本，"
        "完成 A3 实机签收。"
    ),
    (
        "真实 VS Code + 兼容 EmberProbe 扩展关闭波形图表与退出外部 AI 对话后，"
        "核对后台任务持续更新与上游采样零阻塞。"
    ),
    (
        "真实设备会话中断/重刷固件场景下，验证人工无 AI 接管、"
        "跨会话核对确认分段恢复与离线导出全链路实机签收（留待 T23）。"
    ),
)


def _emberlab_exe() -> Path:
    """定位当前虚拟环境内的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """以独立子进程执行 emberlab CLI。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=45.0,
        check=False,
    )


def _run_cli_json(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """执行 emberlab CLI 并断言返回码为 0，解析 JSON 输出。"""
    proc = _run_cli(*args, cwd=cwd, extra_env=extra_env)
    if proc.returncode != 0:
        raise RuntimeError(f"CLI 命令失败（rc={proc.returncode}）：{args}\n{proc.stderr}")
    return dict(json.loads(proc.stdout))


def _wait_until(predicate: Any, *, timeout_s: float = 12.0, desc: str) -> Any:
    """短间隔轮询等待条件满足，超时抛出 RuntimeError。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.05)
    raise RuntimeError(f"等待超时（{timeout_s:.1f}s）：{desc}")


class _LocalLoopbackBridge:
    """隔离在本地 127.0.0.1 的无硬件回环 Bridge，对齐真实上游响应形状。"""

    def __init__(self, workspace: Path, registry_dir: Path) -> None:
        self.workspace = workspace
        self.registry_dir = registry_dir
        self.token = f"t20-loopback-{secrets.token_hex(8)}"
        self.instance_id = secrets.token_hex(16)
        self.lock = threading.Lock()
        self.session_id = "lab-stream-t20-verify-01"
        self.debug_session_id: str | None = "dbg-sess-t20-verify-01"
        self.firmware = "loopback-fw@1.0.0"
        self.write_methods_called: list[str] = []
        self.unsubscribed_ids: list[str] = []
        self._batch_seq = 9
        self._sub_seq = 0
        self._subs: dict[str, dict[str, Any]] = {}
        self._batches: dict[str, list[dict[str, Any]]] = {self.session_id: []}
        self._changed_subs: set[str] = set()
        self._server = self._build_server()
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_server(self) -> ThreadingHTTPServer:
        """构造仅监听 127.0.0.1 临时端口的回环 HTTP 服务。"""
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                if self.headers.get("Authorization", "") != f"Bearer {owner.token}":
                    err = {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad"}}
                    self._send(401, err)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                method_name = str(body.get("method") or "")
                resp = owner._dispatch(method_name, dict(body.get("params") or {}))
                self._send(200, resp)

            def _send(self, code: int, payload: dict[str, object]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return ThreadingHTTPServer(("127.0.0.1", 0), _Handler)

    def start(self) -> None:
        """启动本地回环监听并写入隔离注册表与测试工程内指针。"""
        self._thread.start()
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "protocol": 2,
            "minClientProtocol": 1,
            "instanceId": self.instance_id,
            "hostApp": "T20-Loopback-Verifier",
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.token,
            "primaryWorkspace": str(self.workspace),
            "workspaceFolders": [str(self.workspace)],
        }
        (self.registry_dir / f"{self.instance_id}.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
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

    def stop(self) -> None:
        """关闭本地回环监听并清理测试工作区指针。"""
        self._server.shutdown()
        self._server.server_close()
        pointer = self.workspace / CURRENT_POINTER_REL
        with contextlib.suppress(OSError):
            if pointer.is_file():
                pointer.unlink()

    def push_sample(self, *, timestamp: float, value: float, session_id: str | None = None) -> int:
        """向目标会话注入单条有效测试样本。"""
        with self.lock:
            sid = session_id or self.session_id
            self._batch_seq += 1
            seq = self._batch_seq
            self._batches.setdefault(sid, []).append(
                {"batch_seq": seq, "timestamp": timestamp, "value": value}
            )
            return seq

    def switch_session(self, *, new_session_id: str, new_firmware: str) -> None:
        """触发会话与固件切换事件。"""
        with self.lock:
            self._changed_subs.update(self._subs.keys())
            self.session_id = new_session_id
            self.firmware = new_firmware
            self._batches.setdefault(new_session_id, [])

    def _variables_list_response(self, params: dict[str, Any]) -> dict[str, object]:
        """按上游真实 {start, count, nextStart, symbols} 形状分页返回符号表。"""
        symbols: list[dict[str, object]] = [
            {
                "name": "motor.speed",
                "displayName": "电机转速",
                "sourceFile": "src/motor.c",
                "address": "0x20000100",
                "size": 8,
                "type": "float64",
                "composite": False,
            },
            {
                "name": "sensor.raw",
                "sourceFile": "src/sensor.c",
                "address": "0x20000108",
                "size": 2,
                "type": "uint16",
                "composite": False,
            },
        ]
        for idx in range(205):
            symbols.append(
                {
                    "name": f"diag.reg_{idx:03d}",
                    "sourceFile": "src/diag.c",
                    "address": f"0x{0x20001000 + idx * 4:08X}",
                    "size": 4,
                    "type": "uint32",
                    "composite": False,
                }
            )
        start = int(params.get("start") or 0)
        count = int(params.get("count") or 50)
        page = symbols[start : start + count]
        res: dict[str, object] = {
            "elf": "/tmp/t20-verify.elf",
            "query": str(params.get("query") or ""),
            "total": len(symbols),
            "start": start,
            "count": len(page),
            "symbols": page,
        }
        if start + len(page) < len(symbols):
            res["nextStart"] = start + len(page)
        return {"ok": True, "result": res}

    def _variables_read_response(self, params: dict[str, Any]) -> dict[str, object]:
        """按上游真实 values/partial/variableErrors/warnings 形状返回只读变量值。"""
        known: dict[str, tuple[object, str, str]] = {
            "motor.speed": (100.0, "float64", "0x20000100"),
            "sensor.raw": (1024, "uint16", "0x20000108"),
        }
        raw_req = params.get("variables")
        requested = raw_req if isinstance(raw_req, list) else ["motor.speed", "sensor.raw"]
        values: dict[str, dict[str, object]] = {}
        var_errors: list[dict[str, object]] = []
        for item in requested:
            name = item if isinstance(item, str) else str(item.get("name") or "")
            if name in known:
                val, vtype, addr = known[name]
                values[name] = {
                    "requestedName": name,
                    "value": val,
                    "valueText": str(val),
                    "type": vtype,
                    "address": addr,
                }
                continue
            if name.startswith("diag.reg_"):
                values[name] = {
                    "requestedName": name,
                    "value": 0,
                    "valueText": "0",
                    "type": "uint32",
                    "address": "0x20001000",
                }
                continue
            var_errors.append(
                {
                    "requestedName": name,
                    "error": {
                        "code": "VARIABLE_NOT_FOUND",
                        "message": f"Variable {name} not found",
                    },
                }
            )
        res: dict[str, object] = {
            "source": "openocd",
            "elf": "/tmp/t20-verify.elf",
            "firmwareConsistency": "unchecked",
            "timestamp": 1700000000000,
            "values": values,
        }
        if var_errors:
            res["warnings"] = ["部分变量读取失败，请检查符号路径"]
            res["partial"] = True
            res["variableErrors"] = var_errors
        return {"ok": True, "result": res}

    def _readonly_response(self, method: str, params: dict[str, Any]) -> dict[str, object] | None:
        """按真实上游响应形状响应基线只读方法。"""
        if method == "capabilities":
            return {
                "ok": True,
                "result": {
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "methods": [
                        "capabilities",
                        "config.get",
                        "variables.list",
                        "variables.read",
                        "watch.list",
                        "chart.panels.list",
                        "chart.history.status",
                        "sampling.status",
                        "debug.status",
                        "lab.subscribe",
                        "lab.pull",
                        "lab.history.query",
                        "lab.unsubscribe",
                    ],
                },
            }
        if method == "config.get":
            return {"ok": True, "result": {"workspaceTrusted": True}}
        if method == "variables.list":
            return self._variables_list_response(params)
        if method == "variables.read":
            return self._variables_read_response(params)
        if method == "watch.list":
            return {
                "ok": True,
                "result": {
                    "sidebar": [
                        {"name": "motor.speed", "displayName": "电机转速", "type": "float64"},
                        {"name": "sensor.raw", "type": "uint16"},
                    ],
                    "chart": {"panelId": "panel-1", "variables": ["motor.speed"]},
                },
            }
        if method == "chart.panels.list":
            return {
                "ok": True,
                "result": {
                    "focusedPanelId": "panel-1",
                    "panels": [
                        {
                            "panelId": "panel-1",
                            "title": "Live Watch",
                            "visible": True,
                            "ready": True,
                        }
                    ],
                },
            }
        if method == "chart.history.status":
            return {
                "ok": True,
                "result": {
                    "panelId": "panel-1",
                    "historyRevision": 0,
                    "active": True,
                    "rows": 42,
                    "bytes": 4096,
                    "variables": ["motor.speed"],
                    "firstTimestampMs": 1000.0,
                    "lastTimestampMs": 5000.0,
                    "error": None,
                    "limitReached": False,
                },
            }
        if method == "sampling.status":
            return {
                "ok": True,
                "result": {
                    "running": True,
                    "mode": "standalone-sampling",
                    "intentEnabled": True,
                    "canRead": True,
                    "canWrite": False,
                    "snapshotReady": True,
                    "source": "openocd",
                    "key": "sb.sampling",
                    "starting": False,
                    "intervalMs": 50,
                },
            }
        if method == "debug.status":
            return {
                "ok": True,
                "result": {
                    "state": "running" if self.debug_session_id else "none",
                    "paused": False,
                    "session": (
                        {
                            "id": self.debug_session_id,
                            "name": "T20-Verify-Debugger",
                            "workspace": str(self.workspace),
                        }
                        if self.debug_session_id
                        else None
                    ),
                    "capabilities": {"read": True, "write": False},
                    "sessions": [],
                },
            }
        return None

    def _subscribe(self, params: dict[str, Any]) -> dict[str, object]:
        """响应 lab.subscribe 建立独立订阅。"""
        with self.lock:
            self._sub_seq += 1
            sub_id = f"sub-t20-v-{self._sub_seq:02d}"
            sid = self.session_id
            existing = self._batches.get(sid, [])
            init_seq = existing[-1]["batch_seq"] if existing else self._batch_seq
            init_cur = f"cur:{sid}:rev0:seq{init_seq}"
            self._subs[sub_id] = {"session_id": sid, "cursor": init_cur, "idx": len(existing)}
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "consumer_id": str(params.get("consumer_id") or "emberlab"),
                    "history_revision": 0,
                    "initial_cursor": init_cur,
                    "independent_of_chart_ui": True,
                    "session": {
                        "session_id": sid,
                        "source_id": "emberprobe://loopback/t20-verify",
                        "source_kind": "bridge_live",
                        "version": "1",
                        "clock_source": "device_monotonic",
                        "time_source_role": "device_sampling",
                        "time_unit": "s",
                        "status": "active",
                        "firmware": self.firmware,
                        "boundaries": [],
                    },
                    "channels": [
                        {
                            "channel_id": "speed",
                            "name": "转速",
                            "variable": "motor.speed",
                            "value_type": "float64",
                            "unit": "rpm",
                            "quantity": "angular_velocity",
                            "observed_since": 0.0,
                            "expected_interval": 1.0,
                            "chart_visible": True,
                            "available": True,
                        }
                    ],
                    "rejected_channels": [],
                },
            }

    def _pull(self, params: dict[str, Any]) -> dict[str, object]:
        """响应 lab.pull 增量拉取。"""
        sub_id = str(params.get("subscription_id") or "")
        with self.lock:
            sub = self._subs.get(sub_id)
            if sub is None:
                return {"ok": False, "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "gone"}}
            if sub_id in self._changed_subs:
                return {
                    "ok": False,
                    "error": {
                        "code": "SESSION_CHANGED",
                        "message": "会话与固件已变更",
                        "details": {
                            "session_id": sub["session_id"],
                            "subscription_id": sub_id,
                            "current_session_id": self.session_id,
                            "current_firmware": self.firmware,
                        },
                    },
                }
            sid = sub["session_id"]
            bucket = self._batches.get(sid, [])
            idx = int(sub["idx"])
            cur = str(params.get("cursor") or sub["cursor"])
            if idx >= len(bucket):
                return {
                    "ok": True,
                    "result": {
                        "interface_status": "proposed",
                        "session_id": sid,
                        "subscription_id": sub_id,
                        "history_revision": 0,
                        "cursor": cur,
                        "next_cursor": cur,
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
            item = bucket[idx]
            sub["idx"] = idx + 1
            seq = int(item["batch_seq"])
            ts = float(item["timestamp"])
            next_cur = f"cur:{sid}:rev0:seq{seq}"
            sub["cursor"] = next_cur
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sid,
                    "subscription_id": sub_id,
                    "history_revision": 0,
                    "cursor": cur,
                    "next_cursor": next_cur,
                    "poll_status": "batches",
                    "timed_out": False,
                    "has_more": sub["idx"] < len(bucket),
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "atomic_sync_guaranteed": False,
                    "missing_sample_count": None,
                    "batches": [
                        {
                            "batch_seq": seq,
                            "session_id": sid,
                            "subscription_id": sub_id,
                            "cursor": next_cur,
                            "clock_source": "device_monotonic",
                            "time_source_role": "device_sampling",
                            "time_unit": "s",
                            "received_at": 1000.0 + seq,
                            "discontinuous": False,
                            "boundary_reason": None,
                            "atomic_sync_guaranteed": False,
                            "samples": [
                                {
                                    "channel_id": "speed",
                                    "timestamp": ts,
                                    "value": float(item["value"]),
                                    "valid": True,
                                    "missing": False,
                                    "probe_read_at": ts - 0.001,
                                    "host_received_at": ts + 0.002,
                                }
                            ],
                        }
                    ],
                },
            }

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, object]:
        """分发本地回环 RPC 方法。"""
        if method in ("variables.write", "sampling.start", "sampling.stop", "chart.history.clear"):
            with self.lock:
                self.write_methods_called.append(method)
        readonly = self._readonly_response(method, params)
        if readonly is not None:
            return readonly
        if method == "lab.subscribe":
            return self._subscribe(params)
        if method == "lab.pull":
            return self._pull(params)
        if method == "lab.unsubscribe":
            sub_id = str(params.get("subscription_id") or "")
            with self.lock:
                self._subs.pop(sub_id, None)
                self.unsubscribed_ids.append(sub_id)
            return {"ok": True, "result": {"released": True, "sampling_stopped": False}}
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": method}}


def _prepare_isolated_workspace(root: Path, name: str = "isolated_t20_project") -> Path:
    """在临时目录下初始化隔离测试工程并写入 channels.toml。"""
    ws = root / name
    ws.mkdir(parents=True, exist_ok=True)
    _run_cli_json("init", str(ws), "--json", cwd=ws)
    (ws / "emberlab" / "channels.toml").write_text(
        'schema_version = 1\n\n'
        '[channels.speed]\n'
        'variable = "motor.speed"\n'
        'name = "电机转速"\n'
        'quantity = "angular_velocity"\n'
        'unit = "rpm"\n'
        'scale = 1.0\n'
        'offset = 0.0\n'
        'role = "measured_output"\n'
        'confirmation_status = "confirmed"\n',
        encoding="utf-8",
    )
    return ws


def _cleanup_loopback(ws: Path, bridge: _LocalLoopbackBridge) -> None:
    """停机清理隔离工程后端并关闭本地回环监听。"""
    with contextlib.suppress(Exception):
        stop_backend(ws, timeout_s=8.0)
    bridge.stop()


def _send_harness_cmd(proc: subprocess.Popen[str], payload: dict[str, object]) -> dict[str, Any]:
    """向上游联调 Node.js 宿主发送单条 JSON 命令并读取结果。"""
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError("上游开发副本联调宿主意外退出")
    parsed = json.loads(line)
    if not parsed.get("ok"):
        raise RuntimeError(f"上游联调指令失败：{parsed}")
    return dict(parsed["result"])


def _verify_upstream_dev_copy(dev_dir: Path, tmp_dir: Path) -> dict[str, object]:
    """只读加载本地上游 T11+T19 开发副本验证真实 MCP 工具与 T16/T20 接管闭环。"""
    ws = _prepare_isolated_workspace(tmp_dir, "isolated_t20_upstream_dev")
    reg_dir = tmp_dir / "upstream_dev_registry"
    script_path = ws / "emberlab" / "scripts" / "up_rolling.py"
    script_path.write_text(
        "def analyze(window, state, config):\n"
        "    vals = window.series['speed'].to_numpy(valid_only=True)['values']\n"
        "    return {'mean_speed': round(float(vals.mean()), 4), 'n': int(vals.size)}\n",
        encoding="utf-8",
        newline="\n",
    )
    proc = subprocess.Popen(
        [
            "node",
            str(HARNESS_T20_PATH),
            str(dev_dir),
            str(reg_dir),
            str(ws),
            str(_emberlab_exe()),
            json.dumps(["mcp-dispatch"]),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        ready = json.loads(proc.stdout.readline())
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}
        vlist = _send_harness_cmd(proc, {"action": "call_tool", "tool": "variables_list"})
        inspect_data = _run_cli_json("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        exec_res = _send_harness_cmd(
            proc,
            {
                "action": "call_tool",
                "tool": "lab_execute",
                "args": {
                    "code": (
                        "upstream_agent_note = 'from_real_mcp_lab_execute'\n"
                        "emberlab_ctx.record_result({'note': upstream_agent_note})\n"
                    ),
                    "autoStart": True,
                },
            },
        )
        run_id = str(exec_res["structuredContent"]["run_id"])
        res_query = _send_harness_cmd(
            proc,
            {"action": "call_tool", "tool": "lab_results", "args": {"runId": run_id}},
        )
        task_detail = _run_cli_json(
            "tasks", str(ws), "--submit-script", "emberlab/scripts/up_rolling.py",
            "--mode", "rolling", "--channels", "motor.speed",
            "--json", cwd=ws, extra_env=env,
        )
        task_id = str(task_detail["task_id"])
        _send_harness_cmd(proc, {"action": "push_sample", "timestamp": 1.0, "value": 80.0})
        _send_harness_cmd(proc, {"action": "push_sample", "timestamp": 2.0, "value": 100.0})
        _wait_until(
            lambda: len(emberlab.get_background_task_results(ws, task_id)) >= 2,
            desc="上游开发副本联调任务产出 2 个窗口结果",
        )
        conn = _run_cli_json(
            "connect", str(ws), "-c", "print(upstream_agent_note)", "--json",
            cwd=ws, extra_env=env,
        )
        _run_cli_json(
            "tasks", str(ws), "--task-id", task_id, "--action", "stop", "--json",
            cwd=ws, extra_env=env,
        )
        _run_cli_json("stop", str(ws), "--json", cwd=ws)
        exp_out = _run_cli_json(
            "export", str(ws), "--task-id", task_id, "--format", "markdown",
            "-o", str(tmp_dir / "exports" / "upstream_dev.md"), "--json", cwd=ws,
        )
        stats = _send_harness_cmd(proc, {"action": "stats"})
        _send_harness_cmd(proc, {"action": "shutdown"})
        return {
            "verified": True,
            "mode": "real_routes_and_mcp_tools_with_real_shape_host_loopback",
            "package_version": ready.get("package_version"),
            "build_version_label": ready.get("build_version_label"),
            "variables_list_ok": not vlist.get("isError"),
            "variables_list_total": vlist["structuredContent"]["total"],
            "variables_list_pages_fetched": inspect_data["details"]["variables_list"][
                "pages_fetched"
            ],
            "debug_session_id": inspect_data["active_session_id"],
            "lab_stream_session_id": ready.get("lab_stream_session_id"),
            "session_ids_distinct": (
                inspect_data["active_session_id"] != ready.get("lab_stream_session_id")
            ),
            "mcp_lab_execute_status": exec_res["structuredContent"]["status"],
            "mcp_lab_results_note": res_query["structuredContent"]["custom_result"]["note"],
            "human_read_mcp_kernel_context": conn["stdout"].strip() == "from_real_mcp_lab_execute",
            "offline_export_ai_used": exp_out["ai_used"],
            "unsubscribed_count": len(stats.get("unsubscribed_ids", [])),
        }
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=5)


def run_loopback_verification(*, dev_dir: Path | None = None) -> dict[str, object]:
    """在系统临时目录（Linux 为 /tmp）执行完整 T20 本地回环任务接管与无 AI 导出验证。"""
    temp_root = tempfile.gettempdir()
    with tempfile.TemporaryDirectory(prefix="emberlab-t20-verify-", dir=temp_root) as tmp_raw:
        tmp_dir = Path(tmp_raw)
        ws = _prepare_isolated_workspace(tmp_dir)
        reg_dir = tmp_dir / "registry"
        bridge = _LocalLoopbackBridge(ws, reg_dir)
        bridge.start()
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}
        try:
            report = _execute_takeover_scenario(ws, tmp_dir, bridge, env)
        finally:
            _cleanup_loopback(ws, bridge)
        if dev_dir is not None:
            report["upstream_t19_dev_copy_check"] = _verify_upstream_dev_copy(dev_dir, tmp_dir)
        return report


def _execute_takeover_scenario(
    ws: Path,
    tmp_dir: Path,
    bridge: _LocalLoopbackBridge,
    env: dict[str, str],
) -> dict[str, object]:
    """依次验证变量只读查验、T19 MCP + T16/T18 统一任务提交、人工接管与离线无 AI 导出。"""
    inspect_data = _run_cli_json("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
    partial_inspect = _run_cli_json(
        "inspect-vars", str(ws), "--variables", "motor.speed", "mystery.var",
        "--json", cwd=ws, extra_env=env,
    )
    partial_mystery = next(
        v for v in partial_inspect["variables"] if v["variable"] == "mystery.var"
    )

    script_path = ws / "emberlab" / "scripts" / "rolling_speed.py"
    v1_code = (
        "def analyze(window, state, config):\n"
        "    vals = window.series['speed'].to_numpy(valid_only=True)['values']\n"
        "    return {'version': 'v1', 'mean_speed': round(float(vals.mean()), 4)}\n"
    )
    script_path.write_text(v1_code, encoding="utf-8", newline="\n")
    v1_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()

    fail_script = ws / "emberlab" / "scripts" / "fail_task.py"
    fail_script.write_text(
        "def analyze(window, state, config):\n"
        "    step = int(state.get('step', 0)) + 1\n"
        "    state['step'] = step\n"
        "    if step >= 2:\n"
        "        raise RuntimeError('回环注入异常：第2窗校验失败')\n"
        "    vals = window.series['speed'].to_numpy(valid_only=True)['values']\n"
        "    return {'step': step, 'last': float(vals[-1])}\n",
        encoding="utf-8",
    )

    # T19 lab.status + lab.execute 建立持久化 Kernel 上下文
    st0 = emberlab.dispatch_lab_bridge_call(ws, "lab.status", {})
    mcp_exec = emberlab.dispatch_lab_bridge_call(
        ws,
        "lab.execute",
        {
            "code": (
                "handoff_note = 'agent_context_ok'\n"
                "emberlab_ctx.record_result({'handoff': handoff_note})\n"
            ),
            "experimentName": "t20-agent-setup",
            "autoStart": True,
        },
    )
    assert st0.ok and st0.result is not None
    assert mcp_exec.ok and mcp_exec.result is not None
    setup_run_id = str(mcp_exec.result["run_id"])
    mcp_res = emberlab.dispatch_lab_bridge_call(ws, "lab.results", {"runId": setup_run_id})
    assert mcp_res.ok and mcp_res.result is not None

    # 通过统一 T16/T18 emberlab tasks 提交后台任务
    roll_detail = _run_cli_json(
        "tasks", str(ws), "--submit-script", "emberlab/scripts/rolling_speed.py",
        "--mode", "rolling", "--channels", "motor.speed",
        "--stale-after", "0.25", "--json", cwd=ws, extra_env=env,
    )
    roll_id = str(roll_detail["task_id"])

    fail_detail = _run_cli_json(
        "tasks", str(ws), "--submit-script", "emberlab/scripts/fail_task.py",
        "--mode", "cumulative", "--channels", "motor.speed",
        "--json", cwd=ws, extra_env=env,
    )
    fail_id = str(fail_detail["task_id"])

    bridge.push_sample(timestamp=1.0, value=100.0)
    bridge.push_sample(timestamp=2.0, value=120.0)
    _wait_until(
        lambda: (
            len(emberlab.get_background_task_results(ws, roll_id)) >= 2
            and emberlab.get_background_task(ws, fail_id).state == "failed"
        ),
        desc="初始两窗结果与报错任务失败状态落地",
    )

    # 人工无 AI 接管：读取 Kernel 上下文、重置 Kernel、编辑脚本提交 V2、独立控制与跨会话确认
    ctx_stdout = _run_cli_json(
        "connect", str(ws), "-c", "print(handoff_note)", "--json", cwd=ws, extra_env=env
    )["stdout"].strip()
    _run_cli_json("restart", str(ws), "--json", cwd=ws, extra_env=env)

    script_path.write_text(v1_code.replace("'v1'", "'v2'"), encoding="utf-8", newline="\n")
    v2_id = str(
        _run_cli_json(
            "tasks", str(ws), "--submit-script", "emberlab/scripts/rolling_speed.py",
            "--mode", "rolling", "--channels", "motor.speed",
            "--json", cwd=ws, extra_env=env,
        )["task_id"]
    )

    bridge.push_sample(timestamp=3.0, value=140.0)
    _wait_until(
        lambda: (
            len(emberlab.get_background_task_results(ws, roll_id)) >= 3
            and len(emberlab.get_background_task_results(ws, v2_id)) >= 1
        ),
        desc="Kernel 重置与脚本编辑后旧任务保持 v1、新任务产出 v2",
    )
    old_latest = emberlab.get_background_task(ws, roll_id).latest_result
    new_latest = emberlab.get_background_task(ws, v2_id).latest_result
    assert old_latest is not None and old_latest.custom_output is not None
    assert new_latest is not None and new_latest.custom_output is not None
    old_latest_ver = old_latest.custom_output["version"]
    new_latest_ver = new_latest.custom_output["version"]

    _run_cli_json(
        "tasks", str(ws), "--task-id", v2_id, "--action", "pause", "--json", cwd=ws, extra_env=env
    )
    _run_cli_json(
        "tasks", str(ws), "--task-id", v2_id, "--action", "resume", "--json", cwd=ws, extra_env=env
    )
    _run_cli_json(
        "tasks", str(ws), "--task-id", v2_id, "--action", "stop", "--json", cwd=ws, extra_env=env
    )

    _wait_until(
        lambda: emberlab.get_background_task(ws, roll_id).is_stale is True,
        timeout_s=5.0,
        desc="roll 任务超时进入过期状态",
    )
    bridge.switch_session(new_session_id="sess-t20-verify-02", new_firmware="loopback-fw@2.0.0")
    _wait_until(
        lambda: emberlab.get_background_task(ws, roll_id).state == "awaiting_reconfirm",
        timeout_s=5.0,
        desc="会话切换进入 awaiting_reconfirm",
    )
    confirm_out = _run_cli_json(
        "tasks", str(ws), "--task-id", roll_id, "--action", "confirm-recovery",
        "--confirmed-by", "engineer_human",
        "--expected-session-id", "sess-t20-verify-02",
        "--expected-firmware", "loopback-fw@2.0.0",
        "--json", cwd=ws, extra_env=env,
    )
    bridge.push_sample(timestamp=1.0, value=250.0, session_id="sess-t20-verify-02")
    _wait_until(
        lambda: any(
            r.segment_id == "seg-002"
            for r in emberlab.get_background_task_results(ws, roll_id)
        ),
        desc="确认恢复后独立 seg-002 产出结果",
    )
    _wait_until(
        lambda: emberlab.get_background_task(ws, roll_id).is_stale is True,
        timeout_s=5.0,
        desc="新段再次超时以便离线导出检验过期提示",
    )

    # 在线提交 T18 通用隔离任务并验证其停机后离线不可导出边界
    gen_submit = _run_cli_json(
        "tasks", str(ws), "--submit-code", "print('generic-ok')", "--json", cwd=ws, extra_env=env
    )
    gen_id = str(gen_submit["task_id"])
    _wait_until(
        lambda: _run_cli_json(
            "tasks", str(ws), "--task-id", gen_id, "--action", "get", "--json",
            cwd=ws, extra_env=env,
        ).get("state")
        == "completed",
        desc="T18 通用隔离任务在线完成",
    )

    # 停机后完全离线无 AI 导出（Markdown / JSON / CSV）并核实通用任务离线边界
    _run_cli_json("stop", str(ws), "--json", cwd=ws)
    gen_offline_exp = _run_cli(
        "export", str(ws), "--task-id", gen_id, "--format", "json",
        "-o", str(tmp_dir / "exports" / "generic_offline.json"), "--json", cwd=ws,
    )
    gen_offline_code = json.loads(gen_offline_exp.stderr)["error"]["code"]
    out_dir = tmp_dir / "exports"
    roll_exp = _run_cli_json(
        "export", str(ws), "--task-id", roll_id, "--format", "markdown",
        "-o", str(out_dir / "roll.md"), "--json", cwd=ws,
    )
    fail_exp = _run_cli_json(
        "export", str(ws), "--task-id", fail_id, "--format", "json",
        "-o", str(out_dir / "fail.json"), "--json", cwd=ws,
    )
    fail_csv_exp = _run_cli_json(
        "export", str(ws), "--task-id", fail_id, "--format", "csv",
        "-o", str(out_dir / "fail.csv"), "--json", cwd=ws,
    )

    return {
        "ticket": "T20",
        "issue": "#21",
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "unified_with_main_t16_t18_t19": True,
        "hardware_executed": False,
        "hardware_verified": False,
        "a3_hardware_status": "unverified",
        "a4_hardware_status": "unverified",
        "real_credentials_used": False,
        "permissions_modified": False,
        "bridge_write_methods_called": list(bridge.write_methods_called),
        "t19_mcp_compute_bridge": {
            "initial_status_running": st0.result["running"],
            "lab_execute_auto_started": mcp_exec.result["auto_started"],
            "lab_execute_status": mcp_exec.result["status"],
            "lab_results_handoff": mcp_res.result["custom_result"],
        },
        "variable_inspection": {
            "bridge_connected": inspect_data["bridge_connected"],
            "realtime_capable": inspect_data["realtime_capable"],
            "sampling_active": inspect_data["sampling_active"],
            "active_session_id": inspect_data["active_session_id"],
            "active_session_from_debug_status_distinct_from_lab_stream": (
                inspect_data["active_session_id"] == "dbg-sess-t20-verify-01"
                and inspect_data["active_session_id"] != bridge.session_id
            ),
            "firmware_not_fabricated": inspect_data["firmware"] is None,
            "invoked_readonly_methods": inspect_data["invoked_readonly_methods"],
            "variables_list_pagination": inspect_data["details"].get("variables_list"),
            "variable_count": len(inspect_data["variables"]),
            "partial_read_error_detected": (
                partial_mystery["read_ok"] is False
                and "VARIABLE_NOT_FOUND" in str(partial_mystery["read_error"] or "")
            ),
            "motor_speed": next(
                (v for v in inspect_data["variables"] if v["variable"] == "motor.speed"),
                None,
            ),
        },
        "takeover_checks": {
            "human_read_agent_kernel_context": ctx_stdout == "agent_context_ok",
            "old_task_snapshot_sha_preserved": (
                emberlab.get_background_task(ws, roll_id).code_sha256 == v1_sha
            ),
            "old_task_version_after_edit_and_restart": old_latest_ver,
            "new_task_version_after_edit": new_latest_ver,
            "recovery_new_segment_id": confirm_out["confirmation"]["new_segment_id"],
            "silent_stitching_occurred": confirm_out["confirmation"]["silent_stitching_occurred"],
            "unsubscribed_count": len(bridge.unsubscribed_ids),
        },
        "offline_no_ai_exports": {
            "stale_task_export": {
                "ai_used": roll_exp["ai_used"],
                "has_stale_data": roll_exp["has_stale_data"],
                "alert_codes": [a["code"] for a in roll_exp["alerts"]],
            },
            "failed_task_export": {
                "ai_used": fail_exp["ai_used"],
                "has_error": fail_exp["has_error"],
                "alert_codes": [a["code"] for a in fail_exp["alerts"]],
            },
            "failed_task_csv_export": {
                "ai_used": fail_csv_exp["ai_used"],
                "has_error": fail_csv_exp["has_error"],
                "alert_codes": [a["code"] for a in fail_csv_exp["alerts"]],
            },
            "t18_generic_task_offline_boundary": {
                "online_completed": True,
                "offline_export_returncode": gen_offline_exp.returncode,
                "offline_export_error_code": gen_offline_code,
            },
        },
        "pending_real_hardware_items": list(PENDING_REAL_HARDWARE_ITEMS),
    }


def main(argv: list[str] | None = None) -> int:
    """运行 T20 本地无设备回环验证并可选写入 JSON 证据文件。"""
    parser = argparse.ArgumentParser(description="T20 本地无设备回环任务接管验证脚本")
    parser.add_argument("--output", default="", help="可选：写入结构化 JSON 证据文件路径")
    parser.add_argument(
        "--dev-dir",
        default="",
        help="可选：只读联调本地上游 T11+T19 开发副本路径（不修改源目录）",
    )
    args = parser.parse_args(argv)

    dev_dir = Path(args.dev_dir).expanduser().resolve() if args.dev_dir else None
    report = run_loopback_verification(dev_dir=dev_dir)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
