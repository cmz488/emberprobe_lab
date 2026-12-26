"""EmberProbe Agent Bridge 工作区发现与只读探活适配器。"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from emberlab._offline_guard import assert_hardware_allowed
from emberlab.doctor import CheckResult

CLIENT_PROTOCOL = 2
MIN_BRIDGE_PROTOCOL = 1
EXTENSION_IDS = ("bakesheep.emberprobe", "BakeSheep.emberprobe")
REGISTRY_DIR_NAME = "agent-bridges"
MAX_ENTRY_BYTES = 64 * 1024
INSTANCE_FILE_RE = re.compile(r"^[0-9a-f]{32}\.json$")
REMOTE_SERVER_RE = re.compile(r"^\.[\w.-]+-server(-insiders)?$")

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
    source: str
    descriptor_path: Path
    instance_id: str = ""
    host_app: str = ""
    matched_root: str = ""

    @property
    def endpoint(self) -> str:
        """返回本地 Bridge RPC 接口地址。"""
        return f"http://{self.host}:{self.port}/v1/call"


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔类型的整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_path(value: Path | str) -> str:
    """规范化路径用于跨平台包含比较，Windows 忽略大小写。"""
    resolved = str(Path(value).expanduser().resolve())
    return resolved.lower() if sys.platform == "win32" else resolved


def _is_within(root: str, target: str) -> bool:
    """判断规范化后的 target 是否等于 root 或位于其子目录内。"""
    try:
        rel = os.path.relpath(target, root)
    except ValueError:
        return False
    return rel == "." or (rel != ".." and not rel.startswith(f"..{os.sep}"))


def _is_pid_alive_windows(pid: int) -> bool:
    """在 Windows 上通过 Win32 API 检查进程存活状态。"""
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ctypes.GetLastError() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def _is_pid_alive(pid: object) -> bool:
    """跨平台判断进程 ID 是否存活。"""
    if not _is_strict_int(pid) or pid <= 0:
        return False
    if os.name == "nt":
        return _is_pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _unavailable_result(
    reason: str,
    *,
    code: str = "BRIDGE_UNAVAILABLE",
    details: dict[str, object] | None = None,
) -> CheckResult:
    """构造工作区未连接或连接不可达时的降级诊断结果。"""
    payload: dict[str, object] = {"code": code}
    if details:
        payload.update(details)
    return CheckResult(
        name="workspace_bridge",
        status="warn",
        summary=reason,
        missing=("emberprobe-agent-bridge",),
        remediation=(
            "若需连接真实 MCU 采样，请在 VS Code 中打开当前工作区并启用 EmberProbe 扩展。",
            "如仅进行离线录制回放与参数整定，可忽略在线连接提示直接运行。",
        ),
        details=payload,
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


def _storage_candidates(user_dir: Path) -> list[Path]:
    """生成单个编辑器宿主目录下的扩展全局注册表候选路径。"""
    return [
        user_dir / "User" / "globalStorage" / ext_id / REGISTRY_DIR_NAME
        for ext_id in EXTENSION_IDS
    ]


def _safe_subdirs(base: Path) -> list[Path]:
    """列出目录下的直接子目录，不可读时返回空列表。"""
    try:
        return [entry for entry in base.iterdir() if entry.is_dir()]
    except OSError:
        return []


def _well_known_registry_dirs(env: Mapping[str, str], platform_name: str) -> list[Path]:
    """扫描主流编辑器及远程服务端的 EmberProbe 实例注册表目录。"""
    home = Path.home()
    if platform_name == "win32":
        base = Path(env.get("APPDATA") or (home / "AppData" / "Roaming"))
    elif platform_name == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or (home / ".config"))

    dirs: list[Path] = []
    for app_dir in _safe_subdirs(base):
        dirs.extend(_storage_candidates(app_dir))
    for remote_dir in _safe_subdirs(home):
        if REMOTE_SERVER_RE.match(remote_dir.name):
            dirs.extend(_storage_candidates(remote_dir / "data"))
    return dirs


def _registry_dirs(env: Mapping[str, str], registry_dir: Path | None) -> list[Path]:
    """解析并去重当前生效的全局实例注册表目录列表。"""
    env_override = env.get("EMBERPROBE_BRIDGE_REGISTRY", "")
    if env_override:
        raw_dirs = [Path(item) for item in env_override.split(os.pathsep) if item]
    else:
        raw_dirs = ([registry_dir] if registry_dir is not None else []) + _well_known_registry_dirs(
            env,
            sys.platform,
        )

    seen: set[str] = set()
    existing: list[Path] = []
    for candidate in raw_dirs:
        if not candidate.is_dir():
            continue
        key = _canonical_path(candidate)
        if key in seen:
            continue
        seen.add(key)
        existing.append(candidate)
    return existing


def _read_small_json_object(path: Path) -> dict[str, Any] | None:
    """读取受大小限制的 UTF-8 JSON 对象文件，失败返回 None。"""
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size > MAX_ENTRY_BYTES:
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_dir_registry_entries(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    """读取单个注册表目录中合法命名的实例描述记录。"""
    try:
        items = list(directory.iterdir())
    except OSError:
        return []
    found: list[tuple[Path, dict[str, Any]]] = []
    for item in items:
        if not INSTANCE_FILE_RE.match(item.name):
            continue
        data = _read_small_json_object(item)
        if data is not None and data.get("instanceId") == item.stem:
            found.append((item, data))
    return found


def _read_registry_entries(dirs: list[Path]) -> list[tuple[Path, dict[str, Any]]]:
    """读取所有注册表目录中合法命名的实例描述记录。"""
    entries: list[tuple[Path, dict[str, Any]]] = []
    for directory in dirs:
        entries.extend(_read_dir_registry_entries(directory))
    return entries


def _has_valid_endpoint(data: Mapping[str, Any]) -> bool:
    """校验记录是否包含合法的 127.0.0.1 端点、端口和非空 token。"""
    host = data.get("host")
    port = data.get("port")
    token = data.get("token")
    valid_port = _is_strict_int(port) and 1 <= port <= 65535
    return host == "127.0.0.1" and valid_port and isinstance(token, str) and bool(token.strip())


def _check_protocol(data: Mapping[str, Any], descriptor_path: Path) -> CheckResult | None:
    """校验 Bridge 协议版本与客户端兼容性，不兼容时返回诊断结果。"""
    raw_proto = data.get("protocol")
    raw_min_client = data.get("minClientProtocol")
    protocol = raw_proto if _is_strict_int(raw_proto) else 1
    min_client = raw_min_client if _is_strict_int(raw_min_client) else 1

    if min_client <= CLIENT_PROTOCOL and protocol >= MIN_BRIDGE_PROTOCOL:
        return None
    return CheckResult(
        name="workspace_bridge",
        status="warn",
        summary=(
            f"EmberProbe Agent Bridge 协议不兼容（Bridge v{protocol} 要求客户端 >=v{min_client}，"
            f"当前客户端支持 v{MIN_BRIDGE_PROTOCOL}–v{CLIENT_PROTOCOL}）。"
        ),
        missing=("compatible-bridge-protocol",),
        remediation=(
            "升级 emberprobe-lab 或对齐上游 EmberProbe 扩展版本后重试。",
            "离线分析与历史回放不受在线协议版本影响。",
        ),
        details={
            "code": "BRIDGE_PROTOCOL_MISMATCH",
            "bridgeProtocol": protocol,
            "minClientProtocol": min_client,
            "clientProtocol": CLIENT_PROTOCOL,
            "minBridgeProtocol": MIN_BRIDGE_PROTOCOL,
            "extensionVersion": str(data.get("extensionVersion") or ""),
            "descriptor_path": str(descriptor_path),
        },
    )


def _summarize_instance(data: Mapping[str, Any]) -> dict[str, object]:
    """提取不含凭据的实例摘要，用于多窗口歧义诊断。"""
    return {
        "instanceId": str(data.get("instanceId") or ""),
        "hostApp": str(data.get("hostApp") or ""),
        "pid": data.get("pid"),
        "startedAt": str(data.get("startedAt") or ""),
        "primaryWorkspace": str(data.get("primaryWorkspace") or ""),
    }


def _longest_matched_folder(folders: object, target_canonical: str) -> tuple[int, str]:
    """在 workspaceFolders 中计算匹配目标工作区的最长前缀目录。"""
    if not isinstance(folders, list):
        return (-1, "")
    best_len = -1
    matched_root = ""
    for folder in folders:
        if not isinstance(folder, str) or not folder.strip():
            continue
        root = _canonical_path(folder)
        if _is_within(root, target_canonical) and len(root) > best_len:
            best_len = len(root)
            matched_root = folder
    return (best_len, matched_root)


def _descriptor_from_registry_entry(
    entry_path: Path,
    data: Mapping[str, Any],
    *,
    source: str,
    matched_root: str,
) -> BridgeDescriptor | CheckResult:
    """将单条注册表记录校验并转换为 BridgeDescriptor。"""
    if not _has_valid_endpoint(data):
        return _invalid_descriptor_result(
            entry_path,
            "Agent Bridge 注册表记录端点字段无效。",
        )
    proto_error = _check_protocol(data, entry_path)
    if proto_error is not None:
        return proto_error
    return BridgeDescriptor(
        host=str(data["host"]),
        port=int(data["port"]),
        token=str(data["token"]),
        source=source,
        descriptor_path=entry_path,
        instance_id=str(data.get("instanceId") or ""),
        host_app=str(data.get("hostApp") or ""),
        matched_root=matched_root or str(data.get("primaryWorkspace") or ""),
    )


def _locate_explicit_instance(
    entries: list[tuple[Path, dict[str, Any]]],
    instance_id: str,
    workspace: Path,
    pid_alive: Callable[[object], bool],
) -> BridgeDescriptor | CheckResult:
    """按显式指定的 EMBERPROBE_BRIDGE_INSTANCE 解析目标注册表实例并校验工作区归属。"""
    match = next((item for item in entries if item[1].get("instanceId") == instance_id), None)
    if match is None or not pid_alive(match[1].get("pid")):
        return _unavailable_result(
            f"指定的 EmberProbe 实例 {instance_id} 未运行或不在注册表中。",
            details={
                "searchedFrom": str(workspace),
                "instance": instance_id,
                "registryEntries": len(entries),
            },
        )
    entry_path, data = match
    length, matched_root = _longest_matched_folder(
        data.get("workspaceFolders"),
        _canonical_path(workspace),
    )
    if length < 0:
        folders = data.get("workspaceFolders")
        declared_folders = (
            [folder for folder in folders if isinstance(folder, str)]
            if isinstance(folders, list)
            else []
        )
        return CheckResult(
            name="workspace_bridge",
            status="warn",
            summary=(
                f"指定的 EmberProbe 实例 {instance_id} 未打开当前工作区，"
                "已拒绝跨工程探活。"
            ),
            missing=("matching-bridge-workspace",),
            remediation=(
                "将 EMBERPROBE_BRIDGE_INSTANCE 改为已打开当前工作区的实例，"
                "或取消该环境变量以按工作区自动匹配。",
                "如仅需离线复现实验，可不依赖在线 Bridge 继续使用。",
            ),
            details={
                "code": "BRIDGE_WORKSPACE_MISMATCH",
                "instance": instance_id,
                "searchedFrom": str(workspace),
                "primaryWorkspace": str(data.get("primaryWorkspace") or ""),
                "workspaceFolders": declared_folders,
            },
        )
    if not _has_valid_endpoint(data):
        return _unavailable_result(
            "指定的 EmberProbe 窗口尚未开启 Agent Bridge 访问。",
            details={
                "searchedFrom": str(workspace),
                "instance": instance_id,
                "registryEntries": len(entries),
                "bridgeDisabledFor": str(data.get("primaryWorkspace") or ""),
                "reason": str(data.get("agentAccess") or "disabled"),
            },
        )
    return _descriptor_from_registry_entry(
        entry_path,
        data,
        source="instance",
        matched_root=matched_root,
    )


def _locate_from_registry(
    workspace: Path,
    entries: list[tuple[Path, dict[str, Any]]],
    pid_alive: Callable[[object], bool],
) -> tuple[BridgeDescriptor | CheckResult | None, dict[str, Any] | None]:
    """按最长前缀匹配当前工作区的活跃注册表实例，返回 (匹配结果, 同工作区禁用实例)。"""
    target_canonical = _canonical_path(workspace)
    best: list[tuple[Path, dict[str, Any], str]] = []
    best_len = -1
    disabled_len = -1
    disabled_entry: dict[str, Any] | None = None

    for entry_path, data in entries:
        if not pid_alive(data.get("pid")):
            continue
        length, matched_root = _longest_matched_folder(
            data.get("workspaceFolders"),
            target_canonical,
        )
        if length < 0:
            continue
        if not _has_valid_endpoint(data):
            disabled_len, disabled_entry = (
                (length, data) if length > disabled_len else (disabled_len, disabled_entry)
            )
            continue
        if length > best_len:
            best = [(entry_path, data, matched_root)]
            best_len = length
        elif length == best_len:
            best.append((entry_path, data, matched_root))

    if len(best) > 1:
        return (
            CheckResult(
                name="workspace_bridge",
                status="warn",
                summary=(
                    f"检测到 {len(best)} 个 EmberProbe 窗口同时打开当前工作区，请明确指定实例。"
                ),
                missing=("explicit-bridge-instance",),
                remediation=(
                    "设置环境变量 EMBERPROBE_BRIDGE_INSTANCE=<instanceId> 选择目标窗口。",
                    "或关闭多余的编辑器窗口后重新运行 emberlab doctor。",
                ),
                details={
                    "code": "BRIDGE_AMBIGUOUS",
                    "searchedFrom": str(workspace),
                    "instances": [_summarize_instance(item[1]) for item in best],
                },
            ),
            None,
        )
    if len(best) == 1:
        entry_path, data, matched_root = best[0]
        return (
            _descriptor_from_registry_entry(
                entry_path,
                data,
                source="registry",
                matched_root=matched_root,
            ),
            None,
        )
    return (None, disabled_entry if disabled_len >= best_len else None)


def _locate_from_workspace_pointer(workspace: Path) -> BridgeDescriptor | CheckResult | None:
    """兼容工作区内两层指针与旧版内联描述文件，不存在时返回 None。"""
    current_pointer = workspace / CURRENT_POINTER_REL
    legacy_pointer = workspace / LEGACY_POINTER_REL
    pointer_path = current_pointer if current_pointer.is_file() else legacy_pointer
    if not pointer_path.is_file():
        return None

    pointer = _read_small_json_object(pointer_path)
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
    data = pointer if descriptor_path == pointer_path else _read_small_json_object(descriptor_path)
    if data is None:
        return _invalid_descriptor_result(
            descriptor_path,
            "Agent Bridge 真实描述文件缺失或无法解析。",
        )

    if not _has_valid_endpoint(data):
        return _invalid_descriptor_result(
            descriptor_path,
            "Agent Bridge 描述文件字段无效（要求 host 为 127.0.0.1、有效端口及非空 token）。",
        )
    declared_workspace = data.get("workspace")
    has_declared = isinstance(declared_workspace, str) and bool(declared_workspace.strip())
    if has_declared and _canonical_path(str(declared_workspace)) != _canonical_path(workspace):
        return _invalid_descriptor_result(
            descriptor_path,
            "Agent Bridge 描述文件所属工作区与当前目录不匹配。",
        )
    proto_error = _check_protocol(data, descriptor_path)
    if proto_error is not None:
        return proto_error
    return BridgeDescriptor(
        host=str(data["host"]),
        port=int(data["port"]),
        token=str(data["token"]),
        source="pointer",
        descriptor_path=descriptor_path,
        matched_root=str(workspace),
    )


class EmberProbeBridgeProbe:
    """按上游全局注册表与工作区指针发现 EmberProbe Bridge 并发起只读探活。"""

    def __init__(
        self,
        *,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
        registry_dir: Path | None = None,
        instance: str | None = None,
        pid_alive: Callable[[object], bool] = _is_pid_alive,
        transport: Any = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._env = os.environ if env is None else env
        self._registry_dir = registry_dir
        self._instance = instance
        self._pid_alive = pid_alive
        self._transport = transport

    def locate(self, workspace: Path | str) -> BridgeDescriptor | CheckResult:
        """定位指定工作区对应的 EmberProbe Agent Bridge 端点或返回结构化诊断。"""
        assert_hardware_allowed("EmberProbeBridgeProbe.locate", target=str(workspace))
        resolved = Path(workspace).expanduser().resolve()
        return self._locate(resolved)

    def check(self, workspace: Path) -> CheckResult:
        """定位当前工作区对应的 EmberProbe Bridge 并执行只读 config.get 探活。"""
        assert_hardware_allowed("EmberProbeBridgeProbe.check", target=str(workspace))
        located = self._locate(workspace)
        if isinstance(located, CheckResult):
            return located
        return self._probe_endpoint(located)

    def _locate(self, workspace: Path) -> BridgeDescriptor | CheckResult:
        """依次检查显式实例、全局注册表工作区匹配与工作区指针回退。"""
        dirs = _registry_dirs(self._env, self._registry_dir)
        entries = _read_registry_entries(dirs)

        explicit_instance = (
            self._instance or self._env.get("EMBERPROBE_BRIDGE_INSTANCE", "").strip()
        )
        if explicit_instance:
            return _locate_explicit_instance(entries, explicit_instance, workspace, self._pid_alive)

        matched, disabled = _locate_from_registry(workspace, entries, self._pid_alive)
        if matched is not None:
            return matched

        pointer_match = _locate_from_workspace_pointer(workspace)
        if pointer_match is not None:
            return pointer_match

        details: dict[str, object] = {
            "searchedFrom": str(workspace),
            "registryEntries": len(entries),
        }
        if disabled is not None:
            details["bridgeDisabledFor"] = str(disabled.get("primaryWorkspace") or "")
            details["reason"] = str(disabled.get("agentAccess") or "disabled")
            return _unavailable_result(
                "检测到匹配当前工作区的 EmberProbe 窗口，但尚未启用 Agent 访问。",
                details=details,
            )
        return _unavailable_result(
            "未检测到匹配当前工作区的 EmberProbe Agent Bridge，当前可仅使用离线分析与回放能力。",
            details=details,
        )

    def _probe_endpoint(self, info: BridgeDescriptor) -> CheckResult:
        """按需导入 httpx 向本地 Bridge 发送只读探活请求。"""
        try:
            import httpx
        except ModuleNotFoundError:
            return CheckResult(
                name="workspace_bridge",
                status="warn",
                summary="缺少 httpx 依赖，已跳过 EmberProbe 工作区在线探活。",
                missing=("httpx",),
                remediation=("执行 uv sync --locked 安装缺失依赖后重新运行 emberlab doctor。",),
                details={"code": "BRIDGE_DEPENDENCY_MISSING"},
            )

        headers = {
            "Authorization": f"Bearer {info.token}",
            "Content-Type": "application/json",
        }
        body = {"method": HEALTH_CHECK_METHOD, "params": {}}
        client_kwargs: dict[str, Any] = {"timeout": self._timeout_s, "trust_env": False}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            with httpx.Client(**client_kwargs) as client:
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
                "已定位到 Agent Bridge 端点，但本地端口拒绝连接或未响应。",
                details={"endpoint": info.endpoint, "source": info.source},
            )

        return self._interpret_response(info, response)

    def _interpret_response(self, info: BridgeDescriptor, response: Any) -> CheckResult:
        """解析 Bridge HTTP 响应体，区分响应格式错误与描述文件无效且屏蔽敏感内容。"""
        try:
            payload = response.json()
        except ValueError:
            return CheckResult(
                name="workspace_bridge",
                status="warn",
                summary=(
                    f"Agent Bridge 端点返回了非 JSON 响应（HTTP {response.status_code}），"
                    "请检查本地端口或 EmberProbe 服务状态。"
                ),
                missing=("valid-bridge-response",),
                remediation=(
                    "确认 127.0.0.1 目标端口确由 EmberProbe Agent Bridge 监听且未被其他服务占用。",
                    "检查 EmberProbe 扩展日志或重新加载 VS Code 窗口后重试。",
                ),
                details={
                    "endpoint": info.endpoint,
                    "status_code": int(response.status_code),
                    "code": "BRIDGE_RESPONSE_INVALID",
                },
            )

        if response.status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
            details: dict[str, object] = {
                "endpoint": info.endpoint,
                "method": HEALTH_CHECK_METHOD,
                "source": info.source,
                "descriptor_path": str(info.descriptor_path),
            }
            if info.instance_id:
                details["instance_id"] = info.instance_id
            return CheckResult(
                name="workspace_bridge",
                status="ok",
                summary="已连接到当前工作区的 EmberProbe Agent Bridge。",
                details=details,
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
