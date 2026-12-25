"""EmberProbe Agent Bridge 发现与本地 HTTP 探活边界测试。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import emberlab


class _BridgeStubServer:
    """运行在 127.0.0.1 随机端口的最小 EmberProbe Agent Bridge 测试服务。"""

    def __init__(self, expected_token: str, response_payload: dict[str, Any]) -> None:
        self.expected_token = expected_token
        self.response_payload = response_payload
        self.received_requests: list[dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw) if raw else {}
                auth = self.headers.get("Authorization", "")
                outer.received_requests.append(
                    {"path": self.path, "authorization": auth, "body": body}
                )
                if auth != f"Bearer {outer.expected_token}":
                    self._send_json(
                        401,
                        {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}},
                    )
                    return
                self._send_json(200, outer.response_payload)

            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _BridgeStubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def test_diagnose_connects_two_layer_bridge_descriptor_and_redacts_token(tmp_path: Path) -> None:
    """两层指针描述文件有效且本地 Bridge 正常响应时应判定在线就绪且不泄露 token。"""
    workspace = tmp_path / "mcu_workspace"
    workspace.mkdir()
    emberlab.init_project(workspace)

    secret_token = "a" * 48
    descriptor_file = tmp_path / "state" / "agent-bridge-test.json"
    descriptor_file.parent.mkdir(parents=True)

    with _BridgeStubServer(
        expected_token=secret_token,
        response_payload={"ok": True, "result": {"debugger": "cmsis-dap", "mcu": "STM32H7"}},
    ) as server:
        descriptor_file.write_text(
            json.dumps(
                {
                    "protocol": 1,
                    "host": "127.0.0.1",
                    "port": server.port,
                    "token": secret_token,
                    "workspace": str(workspace.resolve()),
                }
            ),
            encoding="utf-8",
        )
        pointer_file = workspace / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
        pointer_file.parent.mkdir(parents=True)
        pointer_file.write_text(
            json.dumps({"descriptorPath": str(descriptor_file)}),
            encoding="utf-8",
        )

        report = emberlab.diagnose(workspace)

    assert report.offline_ready is True
    assert report.online_ready is True

    bridge_check = {item.name: item for item in report.checks}["workspace_bridge"]
    assert bridge_check.status == "ok"
    assert bridge_check.details["endpoint"] == f"http://127.0.0.1:{server.port}/v1/call"
    assert len(server.received_requests) == 1
    assert server.received_requests[0]["path"] == "/v1/call"
    assert server.received_requests[0]["body"] == {"method": "config.get", "params": {}}

    serialized = json.dumps(report.to_dict(), ensure_ascii=False)
    assert secret_token not in serialized


def test_diagnose_supports_legacy_inline_bridge_pointer(tmp_path: Path) -> None:
    """旧版 .emberprobe/agent-bridge.json 内联描述文件应兼容探活。"""
    emberlab.init_project(tmp_path)
    secret_token = "b" * 48

    with _BridgeStubServer(
        expected_token=secret_token,
        response_payload={"ok": True, "result": {}},
    ) as server:
        legacy_pointer = tmp_path / ".emberprobe" / "agent-bridge.json"
        legacy_pointer.parent.mkdir(parents=True)
        legacy_pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": server.port, "token": secret_token}),
            encoding="utf-8",
        )

        report = emberlab.diagnose(tmp_path)

    assert report.offline_ready is True
    assert report.online_ready is True
    assert secret_token not in json.dumps(report.to_dict(), ensure_ascii=False)


def test_diagnose_rejects_non_loopback_and_mismatched_workspace_descriptor(tmp_path: Path) -> None:
    """非 127.0.0.1 地址或工作区不匹配的描述文件应报无效而不破坏离线就绪状态。"""
    workspace = tmp_path / "proj_a"
    other_workspace = tmp_path / "proj_b"
    workspace.mkdir()
    other_workspace.mkdir()
    emberlab.init_project(workspace)

    pointer = workspace / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
    pointer.parent.mkdir(parents=True)

    # 非 loopback 主机必须被拒绝
    pointer.write_text(
        json.dumps({"host": "192.168.1.20", "port": 51234, "token": "c" * 48}),
        encoding="utf-8",
    )
    report_non_loopback = emberlab.diagnose(workspace)
    assert report_non_loopback.offline_ready is True
    assert report_non_loopback.online_ready is False
    bridge_check = {item.name: item for item in report_non_loopback.checks}["workspace_bridge"]
    assert bridge_check.details["code"] == "BRIDGE_DESCRIPTOR_INVALID"

    # 工作区路径不匹配必须被拒绝
    pointer.write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 51234,
                "token": "d" * 48,
                "workspace": str(other_workspace.resolve()),
            }
        ),
        encoding="utf-8",
    )
    report_mismatch = emberlab.diagnose(workspace)
    assert report_mismatch.offline_ready is True
    assert report_mismatch.online_ready is False
    mismatch_check = {item.name: item for item in report_mismatch.checks}["workspace_bridge"]
    assert mismatch_check.details["code"] == "BRIDGE_DESCRIPTOR_INVALID"


def test_diagnose_handles_unreachable_and_unauthorized_bridge(tmp_path: Path) -> None:
    """端口不可达或鉴权失败时应明确提示原因且保持离线能力可用。"""
    emberlab.init_project(tmp_path)
    pointer = tmp_path / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
    pointer.parent.mkdir(parents=True)

    # 先获取一个已关闭的空闲端口，确保连接必然被拒绝
    with _BridgeStubServer(expected_token="e" * 48, response_payload={"ok": True}) as closed_srv:
        closed_port = closed_srv.port

    pointer.write_text(
        json.dumps({"host": "127.0.0.1", "port": closed_port, "token": "e" * 48}),
        encoding="utf-8",
    )
    unreachable_report = emberlab.diagnose(tmp_path)
    assert unreachable_report.offline_ready is True
    assert unreachable_report.online_ready is False
    unreachable_check = {item.name: item for item in unreachable_report.checks}["workspace_bridge"]
    assert unreachable_check.details["code"] == "BRIDGE_UNAVAILABLE"

    # 鉴权失败返回上游错误码且不泄露客户端 token
    bad_token = "f" * 48
    with _BridgeStubServer(expected_token="0" * 48, response_payload={"ok": True}) as auth_srv:
        pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": auth_srv.port, "token": bad_token}),
            encoding="utf-8",
        )
        auth_report = emberlab.diagnose(tmp_path)

    assert auth_report.offline_ready is True
    assert auth_report.online_ready is False
    auth_check = {item.name: item for item in auth_report.checks}["workspace_bridge"]
    assert auth_check.details["code"] == "UNAUTHORIZED"
    assert bad_token not in json.dumps(auth_report.to_dict(), ensure_ascii=False)


def test_diagnose_reports_bridge_timeout_without_blocking_offline_ready(tmp_path: Path) -> None:
    """Bridge 响应超时应映射为 BRIDGE_TIMEOUT 且不影响离线就绪判定。"""
    import time

    from emberlab.bridge import EmberProbeBridgeProbe

    emberlab.init_project(tmp_path)
    gate = threading.Event()

    class _SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            gate.wait(timeout=2.0)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pointer = tmp_path / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "token": "9" * 48}),
            encoding="utf-8",
        )
        start = time.monotonic()
        report = emberlab.diagnose(tmp_path, bridge=EmberProbeBridgeProbe(timeout_s=0.15))
        elapsed = time.monotonic() - start
    finally:
        gate.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert elapsed < 1.5
    assert report.offline_ready is True
    assert report.online_ready is False
    bridge_check = {item.name: item for item in report.checks}["workspace_bridge"]
    assert bridge_check.details["code"] == "BRIDGE_TIMEOUT"

