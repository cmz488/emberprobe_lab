"""EmberProbe Agent Bridge 工作区发现与只读探活适配器。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from emberlab.doctor import CheckResult

CURRENT_POINTER_REL = Path(".agents") / "skills" / "_emberprobe" / "agent-bridge.json"
LEGACY_POINTER_REL = Path(".emberprobe") / "agent-bridge.json"
DEFAULT_PROBE_TIMEOUT_S = 1.5
HEALTH_CHECK_METHOD = "config.get"


@dataclass(frozen=True)
class BridgeDescriptor:
    """已校验的 EmberProbe Agent Bridge 本地端点描述信息。"""

    host: str
    port: int
    token: str
    descriptor_path: Path
    pointer_path: Path

    @property
    def endpoint(self) -> str:
        """返回本地 Bridge RPC 接口地址。"""
        return f"http://{self.host}:{self.port}/v1/call"


def _unavailable_result(
    pointer_path: Path,
    reason: str,
    code: str = "BRIDGE_UNAVAILABLE",
) -> CheckResult:
    """构造工作区未连接或连接不可达时的降级诊断结果。"""
    return CheckResult(
        name="workspace_bridge",
        status="warn",
        summary=reason,
        missing=("emberprobe-agent-bridge",),
        remediation=(
            "若需连接真实 MCU 采样，请在 VS Code 中打开当前工作区并启用 EmberProbe 扩展。",
            "如仅进行离线录制回放与参数整定，可忽略在线连接提示直接运行。",
        ),
        details={"pointer_path": str(pointer_path), "code": code},
    )


def _invalid_descriptor_result(descriptor_path: Path, reason: str) -> CheckResult:
    """构造描述文件格式无效或归属不匹配时的诊断结果。"""
    return CheckResult(
        name="workspace_bridge",
        status="warn",
        summary=reason,
        missing=("valid-bridge-descriptor",),
        remediation=(
            "重新加载 VS Code 窗口，让 EmberProbe 重建当前工作区的 Agent Bridge。",
            "若刚升级过 EmberProbe，请在侧边栏重新安装 Agent Skills。",
        ),
        details={"descriptor_path": str(descriptor_path), "code": "BRIDGE_DESCRIPTOR_INVALID"},
    )


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """读取并解析 JSON 对象文件，失败或非对象返回 None。"""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _resolve_descriptor(workspace: Path) -> BridgeDescriptor | CheckResult:
    """按上游两层描述文件约定定位并校验工作区 Bridge 配置。"""
    current_pointer = workspace / CURRENT_POINTER_REL
    legacy_pointer = workspace / LEGACY_POINTER_REL
    pointer_path = current_pointer if current_pointer.is_file() else legacy_pointer

    if not pointer_path.is_file():
        return _unavailable_result(
            current_pointer,
            "未检测到 EmberProbe 工作区连接，当前可仅使用离线分析与回放能力。",
        )

    pointer = _read_json_object(pointer_path)
    if pointer is None:
        return _invalid_descriptor_result(
            pointer_path,
            "Agent Bridge 指针文件无法解析为 JSON 对象。",
        )

    descriptor_raw = pointer.get("descriptorPath")
    descriptor_path = (
        Path(descriptor_raw).expanduser()
        if isinstance(descriptor_raw, str) and descriptor_raw.strip()
        else pointer_path
    )
    data = pointer if descriptor_path == pointer_path else _read_json_object(descriptor_path)
    if data is None:
        return _invalid_descriptor_result(
            descriptor_path,
            "Agent Bridge 真实描述文件缺失或无法解析。",
        )

    return _validate_descriptor_fields(workspace, data, descriptor_path, pointer_path)


def _validate_descriptor_fields(
    workspace: Path,
    data: dict[str, Any],
    descriptor_path: Path,
    pointer_path: Path,
) -> BridgeDescriptor | CheckResult:
    """校验 Bridge 描述文件的主机、端口、token 与工作区归属。"""
    host = data.get("host")
    port = data.get("port")
    token = data.get("token")

    valid_port = isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535
    if host != "127.0.0.1" or not valid_port or not isinstance(token, str) or not token.strip():
        return _invalid_descriptor_result(
            descriptor_path,
            "Agent Bridge 描述文件字段无效（要求 host 为 127.0.0.1、有效端口及非空 token）。",
        )

    declared_workspace = data.get("workspace")
    if isinstance(declared_workspace, str) and declared_workspace.strip():
        if Path(declared_workspace).expanduser().resolve() != workspace.resolve():
            return _invalid_descriptor_result(
                descriptor_path,
                "Agent Bridge 描述文件所属工作区与当前目录不匹配。",
            )

    return BridgeDescriptor(
        host=host,
        port=port,
        token=token,
        descriptor_path=descriptor_path,
        pointer_path=pointer_path,
    )


class EmberProbeBridgeProbe:
    """通过本地 loopback HTTP 只读方法检查 EmberProbe Agent Bridge 连接。"""

    def __init__(self, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s

    def check(self, workspace: Path) -> CheckResult:
        """发现工作区 Bridge 描述文件并发起只读 config.get 探活。"""
        resolved = _resolve_descriptor(workspace)
        if isinstance(resolved, CheckResult):
            return resolved
        return self._probe_endpoint(resolved)

    def _probe_endpoint(self, info: BridgeDescriptor) -> CheckResult:
        """向本地 Bridge 发送只读探活请求并映射结果为结构化诊断。"""
        headers = {
            "Authorization": f"Bearer {info.token}",
            "Content-Type": "application/json",
        }
        body = {"method": HEALTH_CHECK_METHOD, "params": {}}
        try:
            with httpx.Client(timeout=self._timeout_s, trust_env=False) as client:
                response = client.post(info.endpoint, headers=headers, json=body)
        except httpx.TimeoutException:
            return CheckResult(
                name="workspace_bridge",
                status="warn",
                summary=f"连接 EmberProbe Agent Bridge 超时（>{self._timeout_s:.1f}s）。",
                missing=("emberprobe-agent-bridge-response",),
                remediation=(
                    "检查 VS Code 与 EmberProbe 扩展是否响应正常，必要时重新加载窗口。",
                    "离线分析与历史回放不受在线超时影响，可直接继续使用。",
                ),
                details={"endpoint": info.endpoint, "code": "BRIDGE_TIMEOUT"},
            )
        except httpx.HTTPError:
            return _unavailable_result(
                info.pointer_path,
                "已发现 Agent Bridge 描述文件，但本地端口未响应（EmberProbe 可能未运行）。",
            )

        return self._interpret_response(info, response)

    def _interpret_response(
        self,
        info: BridgeDescriptor,
        response: httpx.Response,
    ) -> CheckResult:
        """解析 Bridge HTTP 响应体，屏蔽鉴权凭据。"""
        try:
            payload = response.json()
        except ValueError:
            return _invalid_descriptor_result(
                info.descriptor_path,
                f"Agent Bridge 返回了非 JSON 响应（HTTP {response.status_code}）。",
            )

        if response.status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
            return CheckResult(
                name="workspace_bridge",
                status="ok",
                summary="已连接到当前工作区的 EmberProbe Agent Bridge。",
                details={
                    "endpoint": info.endpoint,
                    "method": HEALTH_CHECK_METHOD,
                    "pointer_path": str(info.pointer_path),
                },
            )

        error_obj = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error_obj, dict):
            error_code = error_obj.get("code", f"HTTP_{response.status_code}")
            error_msg = error_obj.get("message", "Bridge 返回错误响应")
        else:
            error_code = f"HTTP_{response.status_code}"
            error_msg = "Bridge 返回错误响应"
        return CheckResult(
            name="workspace_bridge",
            status="warn",
            summary=f"EmberProbe Agent Bridge 探活未通过：{error_code}（{error_msg}）。",
            missing=("emberprobe-agent-bridge-ready",),
            remediation=(
                "在 VS Code 中重新加载工作区以刷新 Bridge 凭据与状态。",
                "如仅需离线复现实验，可不依赖在线 Bridge 继续操作。",
            ),
            details={"endpoint": info.endpoint, "code": str(error_code)},
        )
