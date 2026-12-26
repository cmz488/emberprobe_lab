"""v0.1 T20 分析 Skill 变量查验、T16/T18/T19 统一任务接管与无 AI 导出测试（A3 / A4）。"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import emberlab
from emberlab.bridge import CURRENT_POINTER_REL
from emberlab.kernel_backend import runtime_dir_path, stop_backend

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_T20_PATH = REPO_ROOT / "scripts" / "upstream_t20_takeover_harness.cjs"


def _emberlab_exe() -> Path:
    """定位当前虚拟环境中的 emberlab CLI 可执行文件路径。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造强制 UTF-8 编解码且隔离外部注册表的子进程环境变量。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def _run_cli(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程执行 emberlab CLI 并采集标准输出与错误。"""
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(extra_env),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _wait_until(
    predicate: Any,
    *,
    timeout_s: float = 15.0,
    interval_s: float = 0.05,
    desc: str = "条件未达成",
) -> Any:
    """按固定短间隔等待可观察条件满足，超时抛出断言失败。"""
    deadline = time.monotonic() + timeout_s
    last_value = None
    while time.monotonic() < deadline:
        last_value = predicate()
        if last_value:
            return last_value
        time.sleep(interval_s)
    raise AssertionError(f"等待超时（{timeout_s:.1f}s）：{desc}（最后结果={last_value!r}）")


class _LoopbackBridgeState:
    """本地 127.0.0.1 无设备回环 EmberProbe Bridge 状态机（对齐上游真实响应形状）。"""

    def __init__(
        self,
        *,
        token: str,
        realtime_enabled: bool = True,
        session_id: str = "lab-stream-t20-01",
        debug_session_id: str | None = "dbg-sess-t20-01",
        firmware: str = "fw-t20@1.0.0",
        live_panel_open: bool = True,
        extra_symbol_count: int = 0,
    ) -> None:
        self.token = token
        self.realtime_enabled = realtime_enabled
        self.live_panel_open = live_panel_open
        self.lock = threading.Lock()
        self.session_id = session_id
        self.debug_session_id = debug_session_id
        self.firmware = firmware
        self.extra_symbol_count = extra_symbol_count
        self.history_revision = 0
        self.methods_called: list[str] = []
        self.write_methods_called: list[str] = []
        self.unsubscribed_ids: list[str] = []
        self.sampling_running = True
        self._sub_seq = 0
        self._batch_seq = 9
        self._subscriptions: dict[str, dict[str, Any]] = {}
        self._batches_by_session: dict[str, list[dict[str, object]]] = {session_id: []}
        self._session_changed_for: set[str] = set()

    def push_sample(self, *, timestamp: float, value: float, session_id: str | None = None) -> int:
        """向目标会话追加单条有效采样批次并返回新 batch_seq。"""
        with self.lock:
            sid = session_id or self.session_id
            self._batch_seq += 1
            seq = self._batch_seq
            bucket = self._batches_by_session.setdefault(sid, [])
            bucket.append({"batch_seq": seq, "timestamp": timestamp, "value": value})
            return seq

    def switch_session(self, *, new_session_id: str, new_firmware: str) -> None:
        """模拟 MCU 会话与固件切换，通知既有订阅触发 SESSION_CHANGED。"""
        with self.lock:
            for sub_id in list(self._subscriptions):
                self._session_changed_for.add(sub_id)
            self.session_id = new_session_id
            self.firmware = new_firmware
            self._batches_by_session.setdefault(new_session_id, [])

    def _capabilities_payload(self) -> dict[str, object]:
        """构造基线或含拟议实时方法的能力自省响应。"""
        methods = [
            "capabilities",
            "config.get",
            "variables.list",
            "variables.read",
            "variables.sample",
            "variables.exportCsv",
            "watch.list",
            "chart.panels.list",
            "chart.history.status",
            "sampling.status",
            "debug.status",
        ]
        if self.realtime_enabled:
            methods.extend(["lab.subscribe", "lab.pull", "lab.history.query", "lab.unsubscribe"])
        return {
            "ok": True,
            "result": {"protocol": 2, "minClientProtocol": 1, "methods": methods},
        }

    def _handle_subscribe(self, params: dict[str, Any]) -> dict[str, object]:
        """处理 lab.subscribe 请求，分配独立订阅与初始游标。"""
        with self.lock:
            if not self.realtime_enabled:
                return {
                    "ok": False,
                    "error": {"code": "METHOD_NOT_FOUND", "message": "旧版 Bridge 无实时订阅接口"},
                }
            self._sub_seq += 1
            sub_id = f"sub-t20-{self._sub_seq:02d}"
            sid = self.session_id
            existing = self._batches_by_session.get(sid, [])
            init_seq = existing[-1]["batch_seq"] if existing else self._batch_seq
            init_cursor = f"cur:{sid}:rev{self.history_revision}:seq{init_seq}"
            self._subscriptions[sub_id] = {
                "session_id": sid,
                "firmware": self.firmware,
                "cursor": init_cursor,
                "next_idx": len(existing),
                "consumer_id": str(params.get("consumer_id") or "emberlab"),
            }
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "consumer_id": self._subscriptions[sub_id]["consumer_id"],
                    "history_revision": self.history_revision,
                    "initial_cursor": init_cursor,
                    "independent_of_chart_ui": True,
                    "session": {
                        "session_id": sid,
                        "source_id": "emberprobe://loopback/t20-isolated",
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

    def _build_wire_batch(self, sub_id: str, sid: str, item: dict[str, Any]) -> dict[str, object]:
        """将内部样本项包装为符合 T10 契约的 wire batch。"""
        seq = int(item["batch_seq"])
        ts = float(item["timestamp"])
        val = float(item["value"])
        return {
            "batch_seq": seq,
            "session_id": sid,
            "subscription_id": sub_id,
            "cursor": f"cur:{sid}:rev{self.history_revision}:seq{seq}",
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
                    "value": val,
                    "valid": True,
                    "missing": False,
                    "probe_read_at": ts - 0.001,
                    "host_received_at": ts + 0.002,
                }
            ],
        }

    def _handle_pull(self, params: dict[str, Any]) -> dict[str, object]:
        """处理 lab.pull 请求，无新批次时返回 timeout，会话变更时返回 SESSION_CHANGED。"""
        sub_id = str(params.get("subscription_id") or "")
        with self.lock:
            sub = self._subscriptions.get(sub_id)
            if sub is None:
                return {
                    "ok": False,
                    "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "订阅不存在"},
                }
            if sub_id in self._session_changed_for:
                return {
                    "ok": False,
                    "error": {
                        "code": "SESSION_CHANGED",
                        "message": "检测到设备会话与固件切换，禁止静默拼接",
                        "details": {
                            "session_id": sub["session_id"],
                            "subscription_id": sub_id,
                            "current_session_id": self.session_id,
                            "current_firmware": self.firmware,
                        },
                    },
                }

            sid = sub["session_id"]
            bucket = self._batches_by_session.get(sid, [])
            idx = int(sub["next_idx"])
            cur = str(params.get("cursor") or sub["cursor"])
            if idx >= len(bucket):
                return {
                    "ok": True,
                    "result": {
                        "interface_status": "proposed",
                        "session_id": sid,
                        "subscription_id": sub_id,
                        "history_revision": self.history_revision,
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
            sub["next_idx"] = idx + 1
            batch = self._build_wire_batch(sub_id, sid, item)
            next_cur = str(batch["cursor"])
            sub["cursor"] = next_cur
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sid,
                    "subscription_id": sub_id,
                    "history_revision": self.history_revision,
                    "cursor": cur,
                    "next_cursor": next_cur,
                    "poll_status": "batches",
                    "timed_out": False,
                    "has_more": sub["next_idx"] < len(bucket),
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "atomic_sync_guaranteed": False,
                    "missing_sample_count": None,
                    "batches": [batch],
                },
            }

    def _all_symbols(self) -> list[dict[str, object]]:
        """构造符合真实上游 agentSymbolList.js 形状的符号清单。"""
        base: list[dict[str, object]] = [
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
                "name": "sensor.raw_adc",
                "sourceFile": "src/sensor.c",
                "address": "0x20000108",
                "size": 2,
                "type": "uint16",
                "composite": False,
            },
            {
                "name": "debug.zero_flag",
                "sourceFile": "src/debug.c",
                "address": "0x2000010C",
                "size": 4,
                "type": "int32",
                "composite": False,
            },
        ]
        for idx in range(self.extra_symbol_count):
            base.append(
                {
                    "name": f"diag.reg_{idx:03d}",
                    "sourceFile": "src/diag.c",
                    "address": f"0x{0x20001000 + idx * 4:08X}",
                    "size": 4,
                    "type": "uint32",
                    "composite": False,
                }
            )
        return base

    def _handle_variables_list(self, params: dict[str, Any]) -> dict[str, object]:
        """按上游 {start, count, nextStart, symbols} 真实形状分页返回符号列表。"""
        all_syms = self._all_symbols()
        start = int(params.get("start") or 0)
        count = int(params.get("count") or 50)
        page = all_syms[start : start + count]
        result: dict[str, object] = {
            "elf": "/tmp/t20-loopback.elf",
            "query": str(params.get("query") or ""),
            "total": len(all_syms),
            "start": start,
            "count": len(page),
            "symbols": page,
        }
        if start + len(page) < len(all_syms):
            result["nextStart"] = start + len(page)
        return {"ok": True, "result": result}

    def _handle_variables_read(self, params: dict[str, Any]) -> dict[str, object]:
        """按上游真实形状返回 values、partial、variableErrors 与顶层 warnings。"""
        known: dict[str, tuple[object, str, str]] = {
            "motor.speed": (120.5, "float64", "0x20000100"),
            "sensor.raw_adc": (2048, "uint16", "0x20000108"),
            "debug.zero_flag": (0, "int32", "0x2000010C"),
            "unlisted.fallback": (3.14, "float32", "0x20000200"),
        }
        raw_req = params.get("variables")
        requested = raw_req if isinstance(raw_req, list) else ["motor.speed"]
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
                    "value": 7,
                    "valueText": "7",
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
        result: dict[str, object] = {
            "source": "openocd",
            "elf": "/tmp/t20-loopback.elf",
            "firmwareConsistency": "unchecked",
            "timestamp": 1700000000000,
            "values": values,
        }
        if var_errors:
            result["warnings"] = ["上游检测到部分变量不可解析"]
            result["partial"] = True
            result["variableErrors"] = var_errors
        return {"ok": True, "result": result}

    def _handle_debug_status(self) -> dict[str, object]:
        """按真实上游 debugSessionBridge.agentStatus() 形状返回活动调试会话。"""
        if self.debug_session_id is None:
            return {
                "ok": True,
                "result": {
                    "state": "none",
                    "paused": False,
                    "session": None,
                    "capabilities": {"read": False, "write": False},
                    "sessions": [],
                },
            }
        return {
            "ok": True,
            "result": {
                "state": "running",
                "paused": False,
                "session": {
                    "id": self.debug_session_id,
                    "name": "T20-Loopback-Debugger",
                    "workspace": "",
                },
                "capabilities": {"read": True, "write": False},
                "sessions": [{"id": self.debug_session_id, "name": "T20-Loopback-Debugger"}],
            },
        }

    def _handle_readonly_baseline(
        self,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, object] | None:
        """按真实上游 EmberProbe 响应形状返回只读变量、观察、图表、历史、采样与调试状态。"""
        if method == "capabilities":
            return self._capabilities_payload()
        if method == "config.get":
            return {"ok": True, "result": {"workspaceTrusted": True}}
        if method == "variables.list":
            return self._handle_variables_list(params)
        if method == "variables.read":
            return self._handle_variables_read(params)
        if method == "watch.list":
            return {
                "ok": True,
                "result": {
                    "sidebar": [
                        {"name": "motor.speed", "displayName": "电机转速", "type": "float64"},
                        {"name": "sensor.raw_adc", "type": "uint16"},
                    ],
                    "chart": {"panelId": "panel-1", "variables": ["motor.speed"]},
                },
            }
        if method == "chart.panels.list":
            if not self.live_panel_open:
                return {"ok": True, "result": {"focusedPanelId": None, "panels": []}}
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
            if not self.live_panel_open:
                return {
                    "ok": False,
                    "error": {
                        "code": "LIVE_PANEL_NOT_OPEN",
                        "message": "没有就绪的焦点 Live Watch 面板",
                    },
                }
            return {
                "ok": True,
                "result": {
                    "panelId": "panel-1",
                    "historyRevision": self.history_revision,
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
                    "running": self.sampling_running,
                    "mode": "standalone-sampling",
                    "intentEnabled": self.sampling_running,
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
            return self._handle_debug_status()
        return None

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, object]:
        """分发回环 Bridge RPC 调用并记录是否出现任何写方法调用。"""
        with self.lock:
            self.methods_called.append(method)
            write_ops = (
                "variables.write",
                "sampling.start",
                "sampling.stop",
                "chart.history.clear",
            )
            if method in write_ops:
                self.write_methods_called.append(method)
        readonly = self._handle_readonly_baseline(method, params)
        if readonly is not None:
            return readonly
        if method == "lab.subscribe":
            return self._handle_subscribe(params)
        if method == "lab.pull":
            return self._handle_pull(params)
        if method == "lab.unsubscribe":
            sub_id = str(params.get("subscription_id") or "")
            with self.lock:
                self._subscriptions.pop(sub_id, None)
                self.unsubscribed_ids.append(sub_id)
            return {"ok": True, "result": {"released": True, "sampling_stopped": False}}
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": f"未知方法 {method}"}}


class _LoopbackBridgeServer:
    """运行在本地 127.0.0.1 的隔离回环 Bridge HTTP 服务器与隔离注册表写入器。"""

    def __init__(
        self,
        state: _LoopbackBridgeState,
        registry_dir: Path,
        workspaces: list[Path],
    ) -> None:
        self.state = state
        self.registry_dir = registry_dir
        self.workspaces = workspaces
        self.instance_id = secrets.token_hex(16)

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {state.token}":
                    err = {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}}
                    self._reply(401, err)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                method_name = str(body.get("method") or "")
                resp = state.dispatch(method_name, dict(body.get("params") or {}))
                self._reply(200, resp)

            def _reply(self, code: int, payload: dict[str, object]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        """启动本地回环监听并写入隔离测试注册表目录。"""
        self._thread.start()
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "protocol": 2,
            "minClientProtocol": 1,
            "instanceId": self.instance_id,
            "hostApp": "VSCode-Test-Loopback",
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.state.token,
            "primaryWorkspace": str(self.workspaces[0]),
            "workspaceFolders": [str(ws) for ws in self.workspaces],
        }
        (self.registry_dir / f"{self.instance_id}.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # 在隔离测试工程内写入本地回环指针，供经 T18 脱敏环境变量的后端进程发现
        for ws in self.workspaces:
            pointer = ws / CURRENT_POINTER_REL
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "port": self.port,
                        "token": self.state.token,
                        "protocol": 2,
                        "minClientProtocol": 1,
                        "workspace": str(ws),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

    def stop(self) -> None:
        """关闭本地回环监听服务器并清理测试工作区指针文件。"""
        self._server.shutdown()
        self._server.server_close()
        for ws in self.workspaces:
            pointer = ws / CURRENT_POINTER_REL
            with contextlib.suppress(OSError):
                pointer.unlink(missing_ok=True)


@pytest.fixture
def managed_workspaces() -> Iterator[list[Path]]:
    """记录测试期间启动的隔离工程，退出时自动停机清理后台进程。"""
    tracked: list[Path] = []
    yield tracked
    for ws in tracked:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def _init_isolated_workspace(base: Path, name: str, tracked: list[Path]) -> Path:
    """在 tmp_path 下初始化一个隔离测试工程并写入 channels.toml 示例。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    proc = _run_cli("init", str(ws), "--json", cwd=ws)
    assert proc.returncode == 0, proc.stderr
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
    tracked.append(ws)
    return ws


def test_variable_inspection_uses_readonly_bridge_tools_and_channel_map(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """变量查验严格按上游真实形状调用现有只读 Bridge 工具并核对 channels.toml。"""
    ws = _init_isolated_workspace(tmp_path, "proj_inspect", managed_workspaces)
    reg_dir = tmp_path / "isolated_registry"
    token = f"secret-loopback-{secrets.token_hex(8)}"

    state = _LoopbackBridgeState(
        token=token,
        realtime_enabled=True,
        session_id="lab-stream-t20-01",
        debug_session_id="dbg-sess-t20-01",
        extra_symbol_count=205,
    )
    srv = _LoopbackBridgeServer(state, reg_dir, [ws])
    srv.start()
    try:
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}
        proc = _run_cli("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        assert proc.returncode == 0, proc.stderr
        assert token not in proc.stdout
        assert token not in proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["bridge_connected"] is True
        assert payload["realtime_capable"] is True
        assert payload["sampling_active"] is True
        # active_session_id 来自 debug.status，与 lab 流会话 ID 明确区分
        assert payload["active_session_id"] == "dbg-sess-t20-01"
        assert payload["active_session_id"] != state.session_id
        assert payload["firmware"] is None
        assert payload["hardware_write_attempted"] is False
        assert state.write_methods_called == []
        assert "variables.list" in payload["invoked_readonly_methods"]
        assert "variables.read" in payload["invoked_readonly_methods"]
        assert "chart.history.status" in payload["invoked_readonly_methods"]
        assert "debug.status" in payload["invoked_readonly_methods"]
        assert payload["details"]["variables_list"]["pages_fetched"] == 2
        assert payload["details"]["variables_list"]["listed_count"] == 208
        assert payload["details"]["variables_list"]["truncated"] is False

        by_var = {item["variable"]: item for item in payload["variables"]}
        assert by_var["motor.speed"]["unit"] == "rpm"
        assert by_var["motor.speed"]["confirmation_status"] == "confirmed"
        assert by_var["motor.speed"]["watched"] is True
        assert by_var["motor.speed"]["chart_visible"] is True
        assert by_var["motor.speed"]["has_history"] is True
        assert by_var["motor.speed"]["earliest_available_time"] == 1000.0
        assert by_var["motor.speed"]["latest_available_time"] == 5000.0
        assert by_var["motor.speed"]["history_sample_count"] == 42
        assert by_var["diag.reg_204"]["value_type"] == "uint32"

        assert by_var["sensor.raw_adc"]["unit"] is None
        assert by_var["sensor.raw_adc"]["watched"] is True
        assert by_var["sensor.raw_adc"]["chart_visible"] is False
        assert any("严禁凭变量名猜测单位" in w for w in by_var["sensor.raw_adc"]["warnings"])

        assert by_var["debug.zero_flag"]["current_value"] == 0
        assert by_var["debug.zero_flag"]["has_history"] is False
        assert any("区分从未观测与测量值为 0" in w for w in by_var["debug.zero_flag"]["warnings"])

        # 验证 variables.read 的 partial/variableErrors/warnings 与未读取变量严格区分
        partial_proc = _run_cli(
            "inspect-vars",
            str(ws),
            "--variables",
            "motor.speed",
            "mystery.var",
            "unlisted.fallback",
            "--json",
            cwd=ws,
            extra_env=env,
        )
        assert partial_proc.returncode == 0, partial_proc.stderr
        partial_payload = json.loads(partial_proc.stdout)
        p_vars = {item["variable"]: item for item in partial_payload["variables"]}
        assert p_vars["motor.speed"]["read_ok"] is True
        assert p_vars["motor.speed"]["current_value"] == 120.5
        assert p_vars["unlisted.fallback"]["read_ok"] is True
        assert p_vars["unlisted.fallback"]["value_type"] == "float32"
        assert p_vars["unlisted.fallback"]["address"] == "0x20000200"
        assert p_vars["mystery.var"]["read_ok"] is False
        assert p_vars["mystery.var"]["current_value"] is None
        assert p_vars["mystery.var"]["read_error"] == (
            "VARIABLE_NOT_FOUND: Variable mystery.var not found"
        )
        assert any("VARIABLE_NOT_FOUND" in w for w in p_vars["mystery.var"]["warnings"])
        assert any("上游检测到部分变量不可解析" in w for w in partial_payload["warnings"])
        assert any("部分变量读取失败" in w for w in partial_payload["warnings"])
        assert partial_payload["details"].get("read_partial") is True

        # --no-read 时未读取变量的 read_ok 为 None，明确区分于读取失败（False）
        noread_proc = _run_cli(
            "inspect-vars", str(ws), "--var", "mystery.var", "--no-read", "--json",
            cwd=ws, extra_env=env,
        )
        assert noread_proc.returncode == 0, noread_proc.stderr
        nr_var = json.loads(noread_proc.stdout)["variables"][0]
        assert nr_var["read_ok"] is None
        assert nr_var["read_error"] is None

        # 无活动调试会话时 active_session_id 诚实为 None，绝不伪造
        state.debug_session_id = None
        no_dbg = _run_cli(
            "inspect-vars", str(ws), "--var", "motor.speed", "--json", cwd=ws, extra_env=env
        )
        assert no_dbg.returncode == 0, no_dbg.stderr
        assert json.loads(no_dbg.stdout)["active_session_id"] is None
        state.debug_session_id = "dbg-sess-t20-01"

        # 验证分页上限保护：超限时显式告警并标记 truncated=True，绝不静默截断
        class _EndlessPageClient:
            source_ref = "memory://endless-pages"

            def call(
                self,
                method: str,
                params: dict[str, object] | None = None,
                *,
                timeout_s: float = 1.5,
            ) -> dict[str, object]:
                if method == "variables.list":
                    start = int((params or {}).get("start") or 0)
                    return {
                        "ok": True,
                        "result": {
                            "total": 99999,
                            "start": start,
                            "count": 1,
                            "nextStart": start + 1,
                            "symbols": [{"name": f"bulk.sym_{start}", "type": "uint32"}],
                        },
                    }
                if method == "capabilities":
                    return {"ok": True, "result": {"protocol": 2, "methods": ["variables.list"]}}
                return {"ok": True, "result": {}}

            def close(self) -> None:
                return

        trunc_rep = emberlab.inspect_workspace_variables(
            ws,
            read_values=False,
            rpc_client=_EndlessPageClient(),  # type: ignore[arg-type]
        )
        assert trunc_rep.details["variables_list"]["truncated"] is True
        assert any("分页已达上限" in w for w in trunc_rep.warnings)

        other_ws = tmp_path / "other_workspace"
        other_ws.mkdir()
        foreign_desc = emberlab.BridgeDescriptor(
            host="127.0.0.1",
            port=srv.port,
            token=token,
            source="explicit",
            descriptor_path=reg_dir / f"{srv.instance_id}.json",
            matched_root=str(other_ws),
        )
        with pytest.raises(emberlab.ProjectAuthorizationError) as exc_info:
            emberlab.inspect_workspace_variables(ws, descriptor=foreign_desc)
        assert exc_info.value.code == "BRIDGE_WORKSPACE_MISMATCH"
    finally:
        srv.stop()

    closed_reg = tmp_path / "closed_panel_registry"
    closed_state = _LoopbackBridgeState(
        token=token,
        realtime_enabled=True,
        live_panel_open=False,
    )
    closed_srv = _LoopbackBridgeServer(closed_state, closed_reg, [ws])
    closed_srv.start()
    try:
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(closed_reg)}
        proc = _run_cli("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["details"].get("history_status_error") == "LIVE_PANEL_NOT_OPEN"
        assert any("LIVE_PANEL_NOT_OPEN" in w for w in payload["warnings"])
    finally:
        closed_srv.stop()

    legacy_reg = tmp_path / "legacy_registry"
    legacy_state = _LoopbackBridgeState(token=token, realtime_enabled=False)
    legacy_srv = _LoopbackBridgeServer(legacy_state, legacy_reg, [ws])
    legacy_srv.start()
    try:
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(legacy_reg)}
        proc = _run_cli("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["bridge_connected"] is True
        assert payload["realtime_capable"] is False
        assert any("严禁通过反复 CSV 导出伪装实时流" in w for w in payload["warnings"])
    finally:
        legacy_srv.stop()


def test_agent_mcp_to_human_full_takeover_with_unified_t16_tasks(
    tmp_path: Path,
    managed_workspaces: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端实测：Agent 经 T19 MCP + T16/T18 统一任务系统提交任务后退出，人工无 AI 接管。"""
    ws = _init_isolated_workspace(tmp_path, "proj_takeover", managed_workspaces)
    reg_dir = tmp_path / "takeover_registry"
    token = f"secret-takeover-{secrets.token_hex(8)}"
    state = _LoopbackBridgeState(token=token, realtime_enabled=True)
    srv = _LoopbackBridgeServer(state, reg_dir, [ws])
    srv.start()
    env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}
    monkeypatch.setenv("EMBERPROBE_BRIDGE_REGISTRY", str(reg_dir))

    try:
        # 阶段 A：Agent 查验变量、写脚本，经 T19 lab.status / lab.execute 建立上下文并提交 T16 任务
        inspect_proc = _run_cli("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        assert inspect_proc.returncode == 0, inspect_proc.stderr

        script_path = ws / "emberlab" / "scripts" / "rolling_monitor.py"
        script_v1 = (
            "def analyze(window, state, config):\n"
            "    arr = window.series['speed'].to_numpy(valid_only=True)['values']\n"
            "    count = int(state.get('seen', 0)) + 1\n"
            "    state['seen'] = count\n"
            "    return {\n"
            "        'version': 'v1',\n"
            "        'mean_speed': round(float(arr.mean()), 4),\n"
            "        'seen_windows': count,\n"
            "        'gain': config.get('gain', 1.0),\n"
            "    }\n"
        )
        script_path.write_text(script_v1, encoding="utf-8", newline="\n")
        v1_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()

        # T19 lab.status 只读返回 stopped（不自动启动）
        st0 = emberlab.dispatch_lab_bridge_call(ws, "lab.status", {})
        assert st0.ok is True and st0.result is not None
        assert st0.result["running"] is False

        # T19 lab.execute 按需启动并在持久化 Kernel 沉淀交互上下文（T18 守卫隔离 .runtime 凭据）
        mcp_code = (
            "agent_hypothesis = 'speed_step_tracking'\n"
            "target_channel = 'motor.speed'\n"
            "emberlab_ctx.record_result(\n"
            "    {'hypothesis': agent_hypothesis, 'channel': target_channel}\n"
            ")\n"
            "print('mcp_context_ready')\n"
        )
        mcp_exec = emberlab.dispatch_lab_bridge_call(
            ws,
            "lab.execute",
            {"code": mcp_code, "experimentName": "agent-takeover-setup", "autoStart": True},
        )
        assert mcp_exec.ok is True and mcp_exec.result is not None
        assert mcp_exec.result["auto_started"] is True
        assert mcp_exec.result["status"] == "completed"
        setup_run_id = str(mcp_exec.result["run_id"])
        assert mcp_exec.result["custom_result"] == {
            "hypothesis": "speed_step_tracking",
            "channel": "motor.speed",
        }

        # Agent 经宿主机统一 T16/T18 接口提交 rolling 与 cumulative 隔离后台任务
        t_roll = emberlab.submit_background_task(
            ws,
            "emberlab/scripts/rolling_monitor.py",
            mode="rolling",
            name="roll_v1",
            channels=["motor.speed"],
            window_size=3,
            poll_interval_s=0.02,
            pull_timeout_ms=40,
            config={"gain": 2.0},
        )
        t_cum = emberlab.submit_background_task(
            ws,
            "emberlab/scripts/rolling_monitor.py",
            mode="cumulative",
            name="cum_v1",
            channels=["motor.speed"],
            poll_interval_s=0.02,
            pull_timeout_ms=40,
        )
        roll_id = t_roll.task_id
        cum_id = t_cum.task_id

        # 将提交的统一任务 ID 记入持久化 Kernel 上下文，供人工 connect 直接查看
        handoff_note_exec = emberlab.dispatch_lab_bridge_call(
            ws,
            "lab.execute",
            {
                "code": (
                    f"handed_off_tasks = {{'roll': {roll_id!r}, 'cum': {cum_id!r}}}\n"
                    "emberlab_ctx.record_result(handed_off_tasks)\n"
                ),
                "experimentName": "agent-handoff-index",
            },
        )
        assert handoff_note_exec.ok is True and handoff_note_exec.result is not None
        assert handoff_note_exec.result["status"] == "completed"

        # T19 lab.results 只读可查该运行摘要
        mcp_res = emberlab.dispatch_lab_bridge_call(ws, "lab.results", {"runId": setup_run_id})
        assert mcp_res.ok is True and mcp_res.result is not None
        assert mcp_res.result["custom_result"] == {
            "hypothesis": "speed_step_tracking",
            "channel": "motor.speed",
        }

        # 推送 2 个实时批次，验证采样结束前收到 >= 2 次不同窗口更新
        state.push_sample(timestamp=1.0, value=100.0)
        state.push_sample(timestamp=2.0, value=120.0)

        def _has_two_updates() -> list[dict[str, Any]] | None:
            p = _run_cli(
                "tasks", str(ws), "--task-id", roll_id, "--action", "results", "--json",
                cwd=ws, extra_env=env,
            )
            if p.returncode != 0:
                return None
            items = json.loads(p.stdout)["results"]
            return items if len(items) >= 2 else None

        first_results = _wait_until(_has_two_updates, desc="Agent 收到至少 2 次滚动窗口更新")
        assert first_results[0]["custom_output"]["version"] == "v1"
        assert first_results[1]["custom_output"]["mean_speed"] == 110.0

        # ---- 阶段 B：模拟 Agent 退出；人工无 AI 经独立 CLI 进程接管同一工程与统一任务空间 ----
        # 1. 人工查看持久化 Kernel 中 Agent 经 lab.execute 留下的上下文变量
        human_conn = _run_cli(
            "connect",
            str(ws),
            "-c",
            "print(f'{agent_hypothesis}|{target_channel}|{handed_off_tasks[\"roll\"]}')",
            "--json",
            cwd=ws,
            extra_env=env,
        )
        assert human_conn.returncode == 0, human_conn.stderr
        expected_ctx = f"speed_step_tracking|motor.speed|{roll_id}"
        assert json.loads(human_conn.stdout)["stdout"].strip() == expected_ctx

        # 2. 人工重置持久化 Kernel（清空交互变量），验证 T16 进程隔离后台任务持续产出新结果
        human_restart = _run_cli("restart", str(ws), "--json", cwd=ws, extra_env=env)
        assert human_restart.returncode == 0, human_restart.stderr
        state.push_sample(timestamp=3.0, value=140.0)

        def _roll_reached_three() -> list[dict[str, Any]] | None:
            p = _run_cli(
                "tasks", str(ws), "--task-id", roll_id, "--action", "results", "--json",
                cwd=ws, extra_env=env,
            )
            items = json.loads(p.stdout)["results"] if p.returncode == 0 else []
            return items if len(items) >= 3 else None

        after_restart = _wait_until(
            _roll_reached_three,
            desc="重置 Kernel 后后台任务继续产出第 3 个窗口",
        )
        assert after_restart[2]["custom_output"]["mean_speed"] == 120.0

        # 3. 人工原地编辑脚本为 V2 并通过统一 emberlab tasks 提交新任务：旧任务保持 V1 快照
        script_v2 = script_v1.replace("'version': 'v1'", "'version': 'v2'")
        script_path.write_text(script_v2, encoding="utf-8", newline="\n")
        v2_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()
        assert v2_sha != v1_sha

        sub_v2 = _run_cli(
            "tasks",
            str(ws),
            "--submit-script",
            "emberlab/scripts/rolling_monitor.py",
            "--mode",
            "rolling",
            "--name",
            "roll_v2",
            "--channels",
            "motor.speed",
            "--json",
            cwd=ws,
            extra_env=env,
        )
        assert sub_v2.returncode == 0, sub_v2.stderr
        v2_data = json.loads(sub_v2.stdout)
        v2_id = v2_data["task_id"]
        assert v2_data["code_sha256"] == v2_sha

        state.push_sample(timestamp=4.0, value=160.0)

        def _both_v1_and_v2_updated() -> bool:
            r1 = emberlab.get_background_task_results(ws, roll_id)
            r2 = emberlab.get_background_task_results(ws, v2_id)
            return len(r1) >= 4 and len(r2) >= 1

        _wait_until(_both_v1_and_v2_updated, desc="编辑脚本后旧任务用 v1、新任务用 v2 产出结果")
        old_detail = emberlab.get_background_task(ws, roll_id)
        assert old_detail.code_sha256 == v1_sha
        assert old_detail.latest_result is not None
        assert old_detail.latest_result.custom_output["version"] == "v1"
        new_detail = emberlab.get_background_task(ws, v2_id)
        assert new_detail.latest_result is not None
        assert new_detail.latest_result.custom_output["version"] == "v2"

        # 4. 人工独立暂停/恢复/停止单任务，验证不影响兄弟 cumulative 任务与上游采样
        p_pause = _run_cli(
            "tasks", str(ws), "--task-id", roll_id, "--action", "pause",
            "--reason", "人工检查中间波形", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_pause.returncode == 0, p_pause.stderr
        assert json.loads(p_pause.stdout)["state"] == "paused"

        cum_before = len(emberlab.get_background_task_results(ws, cum_id))
        state.push_sample(timestamp=5.0, value=180.0)
        _wait_until(
            lambda: len(emberlab.get_background_task_results(ws, cum_id)) > cum_before,
            desc="暂停 roll_v1 后兄弟 cumulative 任务继续独立更新",
        )
        assert len(emberlab.get_background_task_results(ws, roll_id)) == 4
        cum_latest = emberlab.get_background_task(ws, cum_id).latest_result
        assert cum_latest is not None and cum_latest.custom_output["seen_windows"] >= 5

        p_resume = _run_cli(
            "tasks", str(ws), "--task-id", roll_id, "--action", "resume", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_resume.returncode == 0, p_resume.stderr
        resume_data = json.loads(p_resume.stdout)
        resume_task = resume_data.get("task") or resume_data
        assert (resume_task.get("state") or resume_task.get("status")) == "running"

        p_stop = _run_cli(
            "tasks", str(ws), "--task-id", roll_id, "--action", "stop",
            "--reason", "人工结束观察", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_stop.returncode == 0, p_stop.stderr
        assert json.loads(p_stop.stdout)["state"] == "stopped"
        assert state.sampling_running is True
        assert len(state.unsubscribed_ids) >= 1

        # 已停止任务禁止悄悄重启
        p_bad_resume = _run_cli(
            "tasks", str(ws), "--task-id", roll_id, "--action", "resume", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_bad_resume.returncode != 0
        assert "TASK_TERMINAL" in p_bad_resume.stderr
    finally:
        srv.stop()


def test_error_stale_and_cross_session_reconfirm_with_no_ai_export(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证脚本报错、过期数据、跨会话待确认与人工确认分段恢复，以及离线无 AI 导出清晰提示。"""
    ws = _init_isolated_workspace(tmp_path, "proj_alerts", managed_workspaces)
    reg_dir = tmp_path / "alerts_registry"
    token = f"secret-alerts-{secrets.token_hex(8)}"
    state = _LoopbackBridgeState(token=token, realtime_enabled=True)
    srv = _LoopbackBridgeServer(state, reg_dir, [ws])
    srv.start()
    env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}

    try:
        sentinel_file = tmp_path / "offline_read_must_not_run.txt"
        err_script = ws / "emberlab" / "scripts" / "fail_second.py"
        err_script.write_text(
            "def analyze(window, state, config):\n"
            "    n = int(state.get('n', 0)) + 1\n"
            "    state['n'] = n\n"
            "    if n >= 2:\n"
            "        raise RuntimeError('传感器校验异常：第2窗越界')\n"
            "    arr = window.series['speed'].to_numpy(valid_only=True)['values']\n"
            "    return {'n': n, 'val': float(arr[-1])}\n",
            encoding="utf-8",
        )
        ok_script = ws / "emberlab" / "scripts" / "ok_monitor.py"
        ok_script.write_text(
            "def analyze(window, state, config):\n"
            "    arr = window.series['speed'].to_numpy(valid_only=True)['values']\n"
            "    return {'latest': float(arr[-1]), 'count': int(arr.size)}\n",
            encoding="utf-8",
        )

        # 同时提交一个失败的 T15 固化运行供 export --run-id 验证
        failed_run_proc = _run_cli(
            "submit", str(ws), "-c", "raise ValueError('固化运行参数缺失')",
            "--auto-start", "--json", cwd=ws, extra_env=env,
        )
        assert failed_run_proc.returncode == 1
        failed_run_id = json.loads(failed_run_proc.stdout)["run_id"]

        # 通过统一 emberlab tasks 提交报错任务与过期/跨会话任务
        p_err = _run_cli(
            "tasks", str(ws), "--submit-script", "emberlab/scripts/fail_second.py",
            "--mode", "cumulative", "--channels", "motor.speed", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_err.returncode == 0, p_err.stderr
        err_tid = json.loads(p_err.stdout)["task_id"]

        p_stale = _run_cli(
            "tasks", str(ws), "--submit-script", "emberlab/scripts/ok_monitor.py",
            "--mode", "rolling", "--channels", "motor.speed",
            "--stale-after", "0.25", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_stale.returncode == 0, p_stale.stderr
        stale_tid = json.loads(p_stale.stdout)["task_id"]

        state.push_sample(timestamp=10.0, value=50.0)
        _wait_until(
            lambda: (
                len(emberlab.get_background_task_results(ws, err_tid)) >= 1
                and len(emberlab.get_background_task_results(ws, stale_tid)) >= 1
            ),
            desc="第 1 批有效结果落地",
        )

        state.push_sample(timestamp=11.0, value=60.0)
        _wait_until(
            lambda: emberlab.get_background_task(ws, err_tid).state == "failed",
            desc="报错任务转入 failed 状态",
        )
        err_detail = emberlab.get_background_task(ws, err_tid)
        assert err_detail.error is not None
        assert err_detail.error.ename == "RuntimeError"
        assert "传感器校验异常" in err_detail.error.evalue
        assert err_detail.last_valid_sample_time == 10.0
        assert err_detail.last_valid_result_at is not None

        _wait_until(
            lambda: emberlab.get_background_task(ws, stale_tid).is_stale is True,
            timeout_s=5.0,
            desc="无新数据超时触发 is_stale=True",
        )
        stale_detail = emberlab.get_background_task(ws, stale_tid)
        assert "stale" in stale_detail.quality_flags
        assert stale_detail.last_valid_sample_time == 11.0

        # 会话与固件切换 -> awaiting_reconfirm -> 校验 CSV 契约列、强制人工核对与 409 错误码
        state.switch_session(new_session_id="sess-t20-02", new_firmware="fw-t20@2.0.0")
        _wait_until(
            lambda: emberlab.get_background_task(ws, stale_tid).state == "awaiting_reconfirm",
            timeout_s=5.0,
            desc="会话切换触发 awaiting_reconfirm",
        )

        reconfirm_csv = tmp_path / "exports" / "awaiting_reconfirm.csv"
        ep_reconf = _run_cli(
            "export", str(ws), "--task-id", stale_tid, "--format", "csv",
            "-o", str(reconfirm_csv), "--json",
            cwd=ws, extra_env=env,
        )
        assert ep_reconf.returncode == 0, ep_reconf.stderr
        reconf_rows = list(csv.DictReader(io.StringIO(reconfirm_csv.read_text(encoding="utf-8"))))
        assert len(reconf_rows) >= 1
        assert reconf_rows[0]["pending_reconfirm"] == "True"
        assert "AWAITING_RECONFIRM" in reconf_rows[0]["task_alert_codes"]
        assert "STALE_DATA" in reconf_rows[0]["task_alert_codes"]
        assert "HARDWARE_UNVERIFIED" in reconf_rows[0]["task_alert_codes"]
        assert reconf_rows[0]["hardware_verified"] == "False"
        assert reconf_rows[0]["ai_used"] == "False"

        # 直接 resume 被拒绝
        p_deny = _run_cli(
            "tasks", str(ws), "--task-id", stale_tid, "--action", "resume", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_deny.returncode != 0
        assert "RECOVERY_CONFIRMATION_REQUIRED" in p_deny.stderr

        # 省略 --expected-session-id 必须拒绝
        p_missing_sess = _run_cli(
            "tasks", str(ws), "--task-id", stale_tid, "--action", "confirm-recovery",
            "--confirmed-by", "engineer_li", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_missing_sess.returncode != 0

        # 错误 --expected-session-id 返回 409 RECOVERY_CONFIRMATION_REQUIRED
        p_wrong_sess = _run_cli(
            "tasks", str(ws), "--task-id", stale_tid, "--action", "confirm-recovery",
            "--confirmed-by", "engineer_li", "--expected-session-id", "sess-wrong-99", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_wrong_sess.returncode != 0
        assert json.loads(p_wrong_sess.stderr)["error"]["code"] == "RECOVERY_CONFIRMATION_REQUIRED"

        # 固件变更场景省略 --expected-firmware 返回 409 RECOVERY_CONFIRMATION_REQUIRED
        p_missing_fw = _run_cli(
            "tasks", str(ws), "--task-id", stale_tid, "--action", "confirm-recovery",
            "--confirmed-by", "engineer_li", "--expected-session-id", "sess-t20-02", "--json",
            cwd=ws, extra_env=env,
        )
        assert p_missing_fw.returncode != 0
        assert json.loads(p_missing_fw.stderr)["error"]["code"] == "RECOVERY_CONFIRMATION_REQUIRED"

        # 核对一致后确认恢复开启独立 seg-002
        p_confirm = _run_cli(
            "tasks", str(ws), "--task-id", stale_tid, "--action", "confirm-recovery",
            "--confirmed-by", "engineer_li",
            "--expected-session-id", "sess-t20-02",
            "--expected-firmware", "fw-t20@2.0.0",
            "--note", "已核对新固件与新会话",
            "--json",
            cwd=ws, extra_env=env,
        )
        assert p_confirm.returncode == 0, p_confirm.stderr
        confirm_payload = json.loads(p_confirm.stdout)
        assert confirm_payload["state"] == "running"
        assert confirm_payload["confirmation"]["silent_stitching_occurred"] is False
        assert confirm_payload["confirmation"]["new_segment_id"] == "seg-002"

        state.push_sample(timestamp=1.0, value=222.0, session_id="sess-t20-02")
        _wait_until(
            lambda: any(
                r.segment_id == "seg-002"
                for r in emberlab.get_background_task_results(ws, stale_tid)
            ),
            desc="确认恢复后在独立 seg-002 产出结果",
        )
        _wait_until(
            lambda: emberlab.get_background_task(ws, stale_tid).is_stale is True,
            timeout_s=5.0,
            desc="新段再次超时进入过期状态",
        )
    finally:
        srv.stop()

    # 停止工程后端：此后完全离线、无 AI、无 Bridge
    stop_proc = _run_cli("stop", str(ws), "--json", cwd=ws)
    assert stop_proc.returncode == 0, stop_proc.stderr

    err_md = tmp_path / "exports" / "err.md"
    err_json = tmp_path / "exports" / "err.json"
    err_csv = tmp_path / "exports" / "err.csv"
    for fmt, out_file in (("markdown", err_md), ("json", err_json), ("csv", err_csv)):
        ep = _run_cli(
            "export", str(ws), "--task-id", err_tid, "--format", fmt,
            "-o", str(out_file), "--json",
            cwd=ws,
        )
        assert ep.returncode == 0, ep.stderr
        meta = json.loads(ep.stdout)
        assert meta["ai_used"] is False
        assert meta["has_error"] is True

    md_text = err_md.read_text(encoding="utf-8")
    assert "TASK_ERROR" in md_text
    assert "传感器校验异常" in md_text
    assert "hardware_verified=false" in md_text
    assert token not in md_text

    csv_rows = list(csv.DictReader(io.StringIO(err_csv.read_text(encoding="utf-8"))))
    assert len(csv_rows) == 1
    assert csv_rows[0]["has_error"] == "True"
    assert "传感器校验异常" in csv_rows[0]["error_summary"]
    assert "TASK_ERROR" in csv_rows[0]["task_alert_codes"]
    assert "HARDWARE_UNVERIFIED" in csv_rows[0]["task_alert_codes"]
    assert csv_rows[0]["hardware_verified"] == "False"
    assert csv_rows[0]["ai_used"] == "False"

    stale_md = tmp_path / "exports" / "stale.md"
    stale_json = tmp_path / "exports" / "stale.json"
    ep_stale = _run_cli(
        "export", str(ws), "--task-id", stale_tid, "--format", "markdown",
        "-o", str(stale_md), "--json",
        cwd=ws,
    )
    assert ep_stale.returncode == 0, ep_stale.stderr
    assert json.loads(ep_stale.stdout)["has_stale_data"] is True
    stale_md_text = stale_md.read_text(encoding="utf-8")
    assert "STALE_DATA" in stale_md_text
    assert "过期数据提示" in stale_md_text
    assert "seg-001" in stale_md_text and "seg-002" in stale_md_text

    ep_stale_j = _run_cli(
        "export", str(ws), "--task-id", stale_tid, "--format", "json",
        "-o", str(stale_json), "--json",
        cwd=ws,
    )
    assert ep_stale_j.returncode == 0, ep_stale_j.stderr
    sj = json.loads(stale_json.read_text(encoding="utf-8"))
    assert sj["ai_used"] is False
    assert sj["hardware_verified"] is False
    assert sj["has_stale_data"] is True
    assert any(a["code"] == "STALE_DATA" for a in sj["alerts"])

    # 离线导出失败的 T15 固化运行（Markdown + CSV 完整告警码）
    run_md = tmp_path / "exports" / "failed_run.md"
    run_csv = tmp_path / "exports" / "failed_run.csv"
    ep_run = _run_cli(
        "export", str(ws), "--run-id", failed_run_id, "--format", "markdown",
        "-o", str(run_md), "--json",
        cwd=ws,
    )
    assert ep_run.returncode == 0, ep_run.stderr
    assert json.loads(ep_run.stdout)["has_error"] is True
    assert "RUN_ERROR" in run_md.read_text(encoding="utf-8")

    ep_run_csv = _run_cli(
        "export", str(ws), "--run-id", failed_run_id, "--format", "csv",
        "-o", str(run_csv), "--json",
        cwd=ws,
    )
    assert ep_run_csv.returncode == 0, ep_run_csv.stderr
    run_csv_rows = list(csv.DictReader(io.StringIO(run_csv.read_text(encoding="utf-8"))))
    assert len(run_csv_rows) == 1
    assert run_csv_rows[0]["has_error"] == "True"
    assert "RUN_ERROR" in run_csv_rows[0]["run_alert_codes"]
    assert "HARDWARE_UNVERIFIED" in run_csv_rows[0]["run_alert_codes"]
    assert run_csv_rows[0]["hardware_verified"] == "False"
    assert run_csv_rows[0]["ai_used"] == "False"
    assert not sentinel_file.exists()


def test_cross_project_isolation_security_boundaries_and_skill_docs(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证双工程任务隔离、越界/敏感路径拦截、损坏任务告警暴露与 Skill 文档契约完整。"""
    ws_a = _init_isolated_workspace(tmp_path, "proj_iso_a", managed_workspaces)
    ws_b = _init_isolated_workspace(tmp_path, "proj_iso_b", managed_workspaces)

    rec_a = ws_a / "emberlab" / "rec_a.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_a)
    script_a = ws_a / "emberlab" / "scripts" / "snap_a.py"
    script_a.write_text(
        "def analyze(window, config):\n"
        "    cid = next(iter(window.series))\n"
        "    vals = window.series[cid].to_numpy(valid_only=True)['values']\n"
        "    return {'channel': cid, 'mean': round(float(vals.mean()), 4)}\n",
        encoding="utf-8",
    )

    detail_a = emberlab.submit_background_task(
        ws_a,
        script_a,
        mode="snapshot",
        input_path=rec_a,
        auto_start=True,
    )
    assert detail_a.state == "completed"
    assert detail_a.latest_result is not None

    emberlab.start_backend(ws_b)
    assert emberlab.list_background_tasks(ws_b) == ()
    assert len(emberlab.list_background_tasks(ws_a)) == 1

    outside = tmp_path / "outside.py"
    outside.write_text("def analyze(w): return {}\n", encoding="utf-8")
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.submit_background_task(ws_a, outside, mode="snapshot", input_path=rec_a)

    forbidden_export = runtime_dir_path(ws_a) / "bad_export.md"
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.export_task_results(ws_a, detail_a.task_id, output_path=forbidden_export)

    if os.name != "nt":
        real_target = tmp_path / "real_out.md"
        sym_target = tmp_path / "sym_out.md"
        sym_target.symlink_to(real_target)
        with pytest.raises(emberlab.ProjectAuthorizationError):
            emberlab.export_task_results(ws_a, detail_a.task_id, output_path=sym_target)

    # 无结果失败任务：CLI tasks --submit-script 返回非 0 退出码，离线 CSV 含完整告警码
    empty_fail = ws_a / "emberlab" / "scripts" / "empty_fail.py"
    empty_fail.write_text("raise ValueError('零结果直接失败')\n", encoding="utf-8")
    fail_submit_cli = _run_cli(
        "tasks", str(ws_a), "--submit-script", "emberlab/scripts/empty_fail.py",
        "--mode", "snapshot", "--input", "emberlab/rec_a.json", "--json",
        cwd=ws_a,
    )
    assert fail_submit_cli.returncode == 1
    empty_fail_payload = json.loads(fail_submit_cli.stdout)
    assert empty_fail_payload["state"] == "failed"
    assert empty_fail_payload["result_count"] == 0
    empty_csv = tmp_path / "empty_fail.csv"
    exp_empty = emberlab.export_task_results(
        ws_a,
        empty_fail_payload["task_id"],
        output_path=empty_csv,
        fmt="csv",
    )
    assert exp_empty.has_error is True
    assert any(a.code == "NO_VALID_RESULTS" for a in exp_empty.alerts)
    rows_empty = list(csv.DictReader(io.StringIO(empty_csv.read_text(encoding="utf-8"))))
    assert len(rows_empty) == 1
    assert rows_empty[0]["has_error"] == "True"
    assert "TASK_ERROR" in rows_empty[0]["task_alert_codes"]
    assert "NO_VALID_RESULTS" in rows_empty[0]["task_alert_codes"]
    assert "HARDWARE_UNVERIFIED" in rows_empty[0]["task_alert_codes"]
    assert rows_empty[0]["hardware_verified"] == "False"
    assert rows_empty[0]["ai_used"] == "False"

    # 损坏任务目录在统一 runs/tasks 下经 tasks --json 显式暴露错误告警
    corrupt_dir = ws_a / "emberlab" / "runs" / "tasks" / "task-corrupt-01"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "metadata.json").write_text("{broken json", encoding="utf-8")
    list_with_corrupt = _run_cli("tasks", str(ws_a), "--json", cwd=ws_a)
    assert list_with_corrupt.returncode == 0, list_with_corrupt.stderr
    listed_items = json.loads(list_with_corrupt.stdout)["tasks"]
    corrupt_entry = next(
        (item for item in listed_items if item["task_id"] == "task-corrupt-01"),
        None,
    )
    assert corrupt_entry is not None
    assert corrupt_entry["has_error"] is True
    assert "损坏" in (corrupt_entry["last_error"] or "")

    # T18 通用隔离任务边界：在线可查询，后端停止后离线不可查询也不可导出，明确报记录不存在
    gen_submit = _run_cli(
        "tasks", str(ws_a), "--submit-code", "print('generic-ok')", "--auto-start", "--json",
        cwd=ws_a,
    )
    assert gen_submit.returncode == 0, gen_submit.stderr
    gen_id = json.loads(gen_submit.stdout)["task_id"]
    _wait_until(
        lambda: (
            (
                p := _run_cli(
                    "tasks", str(ws_a), "--task-id", gen_id, "--action", "get", "--json",
                    cwd=ws_a,
                )
            ).returncode
            == 0
            and json.loads(p.stdout).get("state") == "completed"
        ),
        desc="T18 通用任务在线执行完成",
    )
    assert _run_cli("stop", str(ws_a), "--json", cwd=ws_a).returncode == 0
    offline_list = json.loads(_run_cli("tasks", str(ws_a), "--json", cwd=ws_a).stdout)["tasks"]
    assert all(item["task_id"] != gen_id for item in offline_list)
    gen_export_path = tmp_path / "generic_offline.json"
    gen_export_cli = _run_cli(
        "export", str(ws_a), "--task-id", gen_id, "--format", "json",
        "-o", str(gen_export_path), "--json", cwd=ws_a,
    )
    assert gen_export_cli.returncode == 1
    assert json.loads(gen_export_cli.stderr)["error"]["code"] == "INVALID_ARGUMENT"
    assert not gen_export_path.exists()

    # 核验分析 Skill 与人工交接手册对齐 T16/T18/T19 真实工具并保留全部红线与离线边界
    skill_md = (REPO_ROOT / "docs" / "design" / "emberprobe-lab" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    handover_md = (REPO_ROOT / "docs" / "design" / "emberprobe-lab" / "handover.md").read_text(
        encoding="utf-8"
    )
    for keyword in (
        "name: emberprobe-lab",
        "variables_list",
        "debug_status",
        "lab_execute",
        "lab_results",
        "inspect-vars",
        "channels.toml",
        "confirm-recovery",
        "emberlab export",
        "绝不等于真实 MCU 实机验收通过",
    ):
        assert keyword in skill_md, f"SKILL.md 缺少关键条款：{keyword}"
    for keyword in (
        "TASK_ERROR",
        "STALE_DATA",
        "AWAITING_RECONFIRM",
        "ai_used=false",
        "仅在线可查",
    ):
        assert keyword in handover_md, f"handover.md 缺少关键条款：{keyword}"


def _send_harness_cmd(proc: subprocess.Popen[str], payload: dict[str, object]) -> dict[str, Any]:
    """向真实上游 Node.js 联调宿主发送单条 JSON 指令并读取响应。"""
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "上游开发副本联调宿主提前退出"
    parsed = json.loads(line)
    assert parsed.get("ok") is True, parsed
    return dict(parsed["result"])


def test_upstream_t19_dev_copy_mcp_tool_takeover_e2e(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """使用真实上游 T11+T19 开发副本验证 MCP 工具查验、提交任务、Agent 退出与人工无 AI 接管导出。"""
    dev_dir_raw = os.environ.get("EMBERPROBE_UPSTREAM_T19_DEV_DIR", "").strip()
    if not dev_dir_raw:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR，跳过本地上游开发副本联调测试。")
    dev_dir = Path(dev_dir_raw).expanduser().resolve()
    if not (dev_dir / "src" / "services" / "labComputeService.js").is_file():
        pytest.skip(f"上游开发副本无效：{dev_dir}")

    ws = _init_isolated_workspace(tmp_path, "proj_upstream_t20", managed_workspaces)
    reg_dir = tmp_path / "up_registry"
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
        assert ready["ready"] is True
        env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}

        # 1. Agent 经真实上游 MCP 工具查验变量与调试会话 + inspect-vars 验证分页与 partial 错误
        vlist = _send_harness_cmd(proc, {"action": "call_tool", "tool": "variables_list"})
        assert not vlist.get("isError"), vlist
        assert vlist["structuredContent"]["total"] == 207
        assert vlist["structuredContent"].get("nextStart") == 50
        assert any(
            item.get("name") == "motor.speed"
            for item in vlist["structuredContent"].get("symbols", [])
        )
        inspect_cli = _run_cli("inspect-vars", str(ws), "--json", cwd=ws, extra_env=env)
        assert inspect_cli.returncode == 0, inspect_cli.stderr
        insp = json.loads(inspect_cli.stdout)
        # active_session_id 来自 debug.status，与 lab 流 session_id 明确区分
        assert insp["active_session_id"] == "dbg-sess-t20-up-01"
        assert insp["active_session_id"] != ready["lab_stream_session_id"]
        assert insp["firmware"] is None
        assert insp["details"]["variables_list"]["pages_fetched"] == 2
        assert insp["details"]["variables_list"]["listed_count"] == 207

        partial_up = _run_cli(
            "inspect-vars", str(ws), "--var", "motor.speed", "--var", "mystery.var",
            "--json", cwd=ws, extra_env=env,
        )
        assert partial_up.returncode == 0, partial_up.stderr
        p_up = json.loads(partial_up.stdout)
        p_up_by = {item["variable"]: item for item in p_up["variables"]}
        assert p_up_by["motor.speed"]["read_ok"] is True
        assert p_up_by["mystery.var"]["read_ok"] is False
        assert "VARIABLE_NOT_FOUND" in (p_up_by["mystery.var"]["read_error"] or "")

        # 2. Agent 经真实上游 MCP lab_execute 沉淀 Kernel 上下文，并用统一 tasks CLI 提交 T16 任务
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
        assert not exec_res.get("isError"), exec_res
        exec_data = exec_res["structuredContent"]
        assert exec_data["status"] == "completed"
        run_id = str(exec_data["run_id"])

        res_query = _send_harness_cmd(
            proc,
            {"action": "call_tool", "tool": "lab_results", "args": {"runId": run_id}},
        )
        assert not res_query.get("isError"), res_query
        res_note = res_query["structuredContent"]["custom_result"]["note"]
        assert res_note == "from_real_mcp_lab_execute"

        submit_cli = _run_cli(
            "tasks", str(ws), "--submit-script", "emberlab/scripts/up_rolling.py",
            "--mode", "rolling", "--channels", "motor.speed",
            "--json", cwd=ws, extra_env=env,
        )
        assert submit_cli.returncode == 0, submit_cli.stderr
        task_id = str(json.loads(submit_cli.stdout)["task_id"])

        _send_harness_cmd(proc, {"action": "push_sample", "timestamp": 1.0, "value": 80.0})
        _send_harness_cmd(proc, {"action": "push_sample", "timestamp": 2.0, "value": 100.0})
        _wait_until(
            lambda: len(emberlab.get_background_task_results(ws, task_id)) >= 2,
            desc="真实上游开发副本联调任务产出 2 个窗口结果",
        )

        # 3. 人工无 AI 接管：读取 Kernel 上下文、停止任务并离线导出
        conn = _run_cli(
            "connect", str(ws), "-c", "print(upstream_agent_note)", "--json",
            cwd=ws, extra_env=env,
        )
        assert conn.returncode == 0, conn.stderr
        assert json.loads(conn.stdout)["stdout"].strip() == "from_real_mcp_lab_execute"

        stop_task_cli = _run_cli(
            "tasks", str(ws), "--task-id", task_id, "--action", "stop", "--json",
            cwd=ws, extra_env=env,
        )
        assert stop_task_cli.returncode == 0, stop_task_cli.stderr
        assert _run_cli("stop", str(ws), "--json", cwd=ws).returncode == 0

        out_md = tmp_path / "upstream_takeover.md"
        exp_cli = _run_cli(
            "export", str(ws), "--task-id", task_id, "--format", "markdown",
            "-o", str(out_md), "--json", cwd=ws,
        )
        assert exp_cli.returncode == 0, exp_cli.stderr
        assert json.loads(exp_cli.stdout)["ai_used"] is False
        assert "hardware_verified=false" in out_md.read_text(encoding="utf-8")

        _send_harness_cmd(proc, {"action": "shutdown"})
    finally:
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=5)
