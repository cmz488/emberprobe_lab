"""EmberProbe Agent Bridge 发现与本地 HTTP 探活边界测试。"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

import emberlab
from emberlab.bridge import EmberProbeBridgeProbe


class _BridgeHTTPServer(ThreadingHTTPServer):
    """承载桩响应配置与请求记录的本地回环 HTTP 服务器。"""

    def __init__(
        self,
        expected_token: str,
        response_payload: dict[str, Any] | None = None,
        *,
        status_code: int = 200,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
    ) -> None:
        self.expected_token = expected_token
        self.response_payload = response_payload
        self.status_code = status_code
        self.raw_body = raw_body
        self.content_type = content_type
        self.received_requests: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _BridgeStubHandler)


class _BridgeStubHandler(BaseHTTPRequestHandler):
    """模块级回环 HTTP 请求处理器，避免嵌套类层次。"""

    server: _BridgeHTTPServer

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw) if raw else {}
        auth = self.headers.get("Authorization", "")
        self.server.received_requests.append(
            {"path": self.path, "authorization": auth, "body": body}
        )
        if auth != f"Bearer {self.server.expected_token}":
            self._write_response(
                401,
                json.dumps(
                    {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}}
                ).encode("utf-8"),
                "application/json",
            )
            return
        if self.server.raw_body is not None:
            self._write_response(
                self.server.status_code,
                self.server.raw_body,
                self.server.content_type,
            )
            return
        payload = json.dumps(self.server.response_payload or {"ok": True}).encode("utf-8")
        self._write_response(self.server.status_code, payload, "application/json")

    def _write_response(self, status_code: int, body: bytes, content_type: str) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _BridgeStubServer:
    """带上下文管理的本地回环 Bridge 测试服务包装器。"""

    def __init__(
        self,
        expected_token: str,
        response_payload: dict[str, Any] | None = None,
        *,
        status_code: int = 200,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
    ) -> None:
        self._server = _BridgeHTTPServer(
            expected_token,
            response_payload,
            status_code=status_code,
            raw_body=raw_body,
            content_type=content_type,
        )
        self.port = self._server.server_address[1]
        self.received_requests = self._server.received_requests
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _BridgeStubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _write_registry_entry(
    registry_dir: Path,
    *,
    instance_id: str,
    workspace_folders: list[Path],
    port: int | None,
    token: str | None,
    pid: int | None = None,
    protocol: int = 2,
    min_client_protocol: int = 1,
    host_app: str = "VS Code",
    agent_access: str = "enabled",
) -> Path:
    """在测试注册表目录写入一条符合上游 48c61bce 格式的实例记录。"""
    registry_dir.mkdir(parents=True, exist_ok=True)
    primary = str(workspace_folders[0].resolve()) if workspace_folders else ""
    entry: dict[str, Any] = {
        "instanceId": instance_id,
        "protocol": protocol,
        "minClientProtocol": min_client_protocol,
        "host": "127.0.0.1",
        "pid": os.getpid() if pid is None else pid,
        "hostApp": host_app,
        "primaryWorkspace": primary,
        "workspaceFolders": [str(folder.resolve()) for folder in workspace_folders],
        "agentAccess": agent_access,
    }
    if port is not None:
        entry["port"] = port
    if token is not None:
        entry["token"] = token
    entry_file = registry_dir / f"{instance_id}.json"
    entry_file.write_text(json.dumps(entry), encoding="utf-8")
    return entry_file


def test_diagnose_discovers_bridge_from_global_registry_only(tmp_path: Path) -> None:
    """工作区内无指针文件但全局注册表命中工作区时，应能探活且不泄露 token。"""
    workspace = tmp_path / "mcu_workspace"
    sub_workspace = workspace / "sub_app"
    sub_workspace.mkdir(parents=True)
    emberlab.init_project(sub_workspace)

    registry_dir = tmp_path / "global_registry"
    secret_token = "a" * 48
    instance_id = "1" * 32

    with _BridgeStubServer(
        expected_token=secret_token,
        response_payload={"ok": True, "result": {"debugger": "cmsis-dap"}},
    ) as server:
        _write_registry_entry(
            registry_dir,
            instance_id=instance_id,
            workspace_folders=[workspace],
            port=server.port,
            token=secret_token,
        )
        probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)})
        report = emberlab.diagnose(sub_workspace, bridge=probe)

    assert report.offline_ready is True
    assert report.online_ready is True
    bridge_check = {item.name: item for item in report.checks}["workspace_bridge"]
    assert bridge_check.status == "ok"
    assert bridge_check.details["source"] == "registry"
    assert bridge_check.details["instance_id"] == instance_id
    assert server.received_requests[0]["body"] == {"method": "config.get", "params": {}}
    assert secret_token not in json.dumps(report.to_dict(), ensure_ascii=False)


def test_diagnose_reports_ambiguous_windows_and_allows_explicit_instance(tmp_path: Path) -> None:
    """多个窗口匹配同一工作区时应报 BRIDGE_AMBIGUOUS；指定实例后可准确选中。"""
    workspace = tmp_path / "shared_proj"
    workspace.mkdir()
    emberlab.init_project(workspace)
    registry_dir = tmp_path / "registry"

    token_a = "2" * 48
    token_b = "3" * 48
    inst_a = "a" * 32
    inst_b = "b" * 32

    with (
        _BridgeStubServer(expected_token=token_a, response_payload={"ok": True}) as srv_a,
        _BridgeStubServer(expected_token=token_b, response_payload={"ok": True}) as srv_b,
    ):
        _write_registry_entry(
            registry_dir,
            instance_id=inst_a,
            workspace_folders=[workspace],
            port=srv_a.port,
            token=token_a,
            host_app="VS Code",
        )
        _write_registry_entry(
            registry_dir,
            instance_id=inst_b,
            workspace_folders=[workspace],
            port=srv_b.port,
            token=token_b,
            host_app="Cursor",
        )

        ambiguous_probe = EmberProbeBridgeProbe(
            env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)}
        )
        ambiguous_report = emberlab.diagnose(workspace, bridge=ambiguous_probe)
        assert ambiguous_report.offline_ready is True
        assert ambiguous_report.online_ready is False
        ambiguous_check = {item.name: item for item in ambiguous_report.checks}["workspace_bridge"]
        assert ambiguous_check.details["code"] == "BRIDGE_AMBIGUOUS"
        candidate_ids = {item["instanceId"] for item in ambiguous_check.details["instances"]}
        assert candidate_ids == {inst_a, inst_b}
        serialized = json.dumps(ambiguous_report.to_dict(), ensure_ascii=False)
        assert token_a not in serialized and token_b not in serialized

        explicit_probe = EmberProbeBridgeProbe(
            env={
                "EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir),
                "EMBERPROBE_BRIDGE_INSTANCE": inst_b,
            }
        )
        selected_report = emberlab.diagnose(workspace, bridge=explicit_probe)

    assert selected_report.online_ready is True
    selected_check = {item.name: item for item in selected_report.checks}["workspace_bridge"]
    assert selected_check.details["instance_id"] == inst_b
    assert selected_check.details["source"] == "instance"


def test_diagnose_rejects_explicit_instance_for_other_workspace_with_zero_requests(
    tmp_path: Path,
) -> None:
    """显式 EMBERPROBE_BRIDGE_INSTANCE 指向其他工作区时应拒绝探活且零请求。"""
    workspace_a = tmp_path / "workspace_a"
    workspace_b = tmp_path / "workspace_b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    emberlab.init_project(workspace_a)

    registry_dir = tmp_path / "registry"
    secret_token = "e" * 48
    inst_b = "e" * 32

    with _BridgeStubServer(
        expected_token=secret_token,
        response_payload={"ok": True, "result": {}},
    ) as server_b:
        _write_registry_entry(
            registry_dir,
            instance_id=inst_b,
            workspace_folders=[workspace_b],
            port=server_b.port,
            token=secret_token,
            host_app="VS Code",
        )
        probe = EmberProbeBridgeProbe(
            env={
                "EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir),
                "EMBERPROBE_BRIDGE_INSTANCE": inst_b,
            }
        )
        report = emberlab.diagnose(workspace_a, bridge=probe)

    assert server_b.received_requests == []
    assert report.offline_ready is True
    assert report.online_ready is False
    bridge_check = {item.name: item for item in report.checks}["workspace_bridge"]
    assert bridge_check.status == "warn"
    assert bridge_check.details["code"] == "BRIDGE_WORKSPACE_MISMATCH"
    assert bridge_check.details["instance"] == inst_b
    assert bridge_check.remediation
    assert secret_token not in json.dumps(report.to_dict(), ensure_ascii=False)


def test_diagnose_handles_registry_workspace_mismatch_and_protocol_mismatch(tmp_path: Path) -> None:
    """注册表仅含其他工作区应报不可用；协议不兼容应报 BRIDGE_PROTOCOL_MISMATCH。"""
    workspace = tmp_path / "proj_a"
    other_workspace = tmp_path / "proj_b"
    workspace.mkdir()
    other_workspace.mkdir()
    emberlab.init_project(workspace)
    registry_dir = tmp_path / "registry"

    _write_registry_entry(
        registry_dir,
        instance_id="c" * 32,
        workspace_folders=[other_workspace],
        port=51234,
        token="4" * 48,
    )
    mismatch_probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)})
    mismatch_report = emberlab.diagnose(workspace, bridge=mismatch_probe)
    assert mismatch_report.offline_ready is True
    assert mismatch_report.online_ready is False
    mismatch_check = {item.name: item for item in mismatch_report.checks}["workspace_bridge"]
    assert mismatch_check.details["code"] == "BRIDGE_UNAVAILABLE"

    _write_registry_entry(
        registry_dir,
        instance_id="d" * 32,
        workspace_folders=[workspace],
        port=51235,
        token="5" * 48,
        protocol=3,
        min_client_protocol=99,
    )
    proto_report = emberlab.diagnose(workspace, bridge=mismatch_probe)
    assert proto_report.offline_ready is True
    assert proto_report.online_ready is False
    proto_check = {item.name: item for item in proto_report.checks}["workspace_bridge"]
    assert proto_check.details["code"] == "BRIDGE_PROTOCOL_MISMATCH"


def test_diagnose_connects_two_layer_and_legacy_pointer_fallbacks(tmp_path: Path) -> None:
    """未在全局注册表命中时，应兼容工作区两层指针与旧版内联指针文件。"""
    workspace = tmp_path / "mcu_workspace"
    workspace.mkdir()
    emberlab.init_project(workspace)
    empty_registry = tmp_path / "empty_registry"
    empty_registry.mkdir()
    secret_token = "6" * 48
    descriptor_file = tmp_path / "state" / "agent-bridge-test.json"
    descriptor_file.parent.mkdir(parents=True)

    with _BridgeStubServer(
        expected_token=secret_token,
        response_payload={"ok": True, "result": {}},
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
        probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)})
        report = emberlab.diagnose(workspace, bridge=probe)

        assert report.online_ready is True
        assert secret_token not in json.dumps(report.to_dict(), ensure_ascii=False)

        pointer_file.unlink()
        legacy_pointer = workspace / ".emberprobe" / "agent-bridge.json"
        legacy_pointer.parent.mkdir(parents=True)
        legacy_pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": server.port, "token": secret_token}),
            encoding="utf-8",
        )
        legacy_report = emberlab.diagnose(workspace, bridge=probe)
        assert legacy_report.online_ready is True


def test_diagnose_maps_connection_refused_timeout_and_non_json_response(tmp_path: Path) -> None:
    """连接拒绝、超时与非 JSON HTTP 响应应分别映射为准确错误码且不泄露敏感正文。"""
    emberlab.init_project(tmp_path)
    empty_registry = tmp_path / "empty_registry"
    empty_registry.mkdir()
    pointer = tmp_path / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
    pointer.parent.mkdir(parents=True)
    pointer.write_text(
        json.dumps({"host": "127.0.0.1", "port": 51234, "token": "7" * 48}),
        encoding="utf-8",
    )

    def _raise_refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    def _raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out", request=request)

    refused_probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)},
        transport=httpx.MockTransport(_raise_refused),
    )
    refused_report = emberlab.diagnose(tmp_path, bridge=refused_probe)
    assert refused_report.offline_ready is True
    assert refused_report.online_ready is False
    refused_check = {item.name: item for item in refused_report.checks}["workspace_bridge"]
    assert refused_check.details["code"] == "BRIDGE_UNAVAILABLE"

    timeout_probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)},
        transport=httpx.MockTransport(_raise_timeout),
    )
    timeout_report = emberlab.diagnose(tmp_path, bridge=timeout_probe)
    assert timeout_report.offline_ready is True
    assert timeout_report.online_ready is False
    timeout_check = {item.name: item for item in timeout_report.checks}["workspace_bridge"]
    assert timeout_check.details["code"] == "BRIDGE_TIMEOUT"

    # 真实回环服务返回非 JSON 响应时，归因为 BRIDGE_RESPONSE_INVALID 并隐藏响应体
    secret_body = "internal-secret-html-payload"
    with _BridgeStubServer(
        expected_token="8" * 48,
        status_code=502,
        raw_body=f"<html>{secret_body}</html>".encode(),
        content_type="text/html",
    ) as bad_srv:
        pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": bad_srv.port, "token": "8" * 48}),
            encoding="utf-8",
        )
        probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)})
        non_json_report = emberlab.diagnose(tmp_path, bridge=probe)

    assert non_json_report.offline_ready is True
    assert non_json_report.online_ready is False
    non_json_check = {item.name: item for item in non_json_report.checks}["workspace_bridge"]
    assert non_json_check.details["code"] == "BRIDGE_RESPONSE_INVALID"
    assert non_json_check.details["status_code"] == 502
    assert secret_body not in json.dumps(non_json_report.to_dict(), ensure_ascii=False)


def test_diagnose_rejects_non_loopback_pointer_and_unauthorized_bridge(tmp_path: Path) -> None:
    """非 127.0.0.1 指针与鉴权失败均应拒绝在线就绪且不泄露 token。"""
    emberlab.init_project(tmp_path)
    empty_registry = tmp_path / "empty_registry"
    empty_registry.mkdir()
    pointer = tmp_path / ".agents" / "skills" / "_emberprobe" / "agent-bridge.json"
    pointer.parent.mkdir(parents=True)
    probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)})

    pointer.write_text(
        json.dumps({"host": "192.168.1.20", "port": 51234, "token": "c" * 48}),
        encoding="utf-8",
    )
    non_loopback_report = emberlab.diagnose(tmp_path, bridge=probe)
    non_loopback_check = {item.name: item for item in non_loopback_report.checks}[
        "workspace_bridge"
    ]
    assert non_loopback_check.details["code"] == "BRIDGE_DESCRIPTOR_INVALID"

    bad_token = "f" * 48
    with _BridgeStubServer(expected_token="0" * 48, response_payload={"ok": True}) as auth_srv:
        pointer.write_text(
            json.dumps({"host": "127.0.0.1", "port": auth_srv.port, "token": bad_token}),
            encoding="utf-8",
        )
        auth_report = emberlab.diagnose(tmp_path, bridge=probe)

    assert auth_report.offline_ready is True
    assert auth_report.online_ready is False
    auth_check = {item.name: item for item in auth_report.checks}["workspace_bridge"]
    assert auth_check.details["code"] == "UNAUTHORIZED"
    assert bad_token not in json.dumps(auth_report.to_dict(), ensure_ascii=False)
