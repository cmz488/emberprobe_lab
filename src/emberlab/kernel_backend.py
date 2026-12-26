"""EmberProbe Lab 工程后端与持久化 Jupyter Kernel 客户端及生命周期管理。"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from emberlab.bridge import _is_pid_alive
from emberlab.doctor import _check_project
from emberlab.isolation import (
    AuditEvent,
    BoundaryViolationError,
    KernelBackendError,
    ProjectAuthorizationError,
    ResourceLimitError,
    build_sanitized_kernel_env,
    load_execution_policy,
    read_audit_events,
)
from emberlab.project import PROJECT_DIR_NAME

BACKEND_STATE_SCHEMA_VERSION = 1
RUNTIME_DIR_NAME = ".runtime"
BACKEND_STATE_FILENAME = "backend.json"
START_LOCK_FILENAME = "start.lock"
BACKEND_LOG_FILENAME = "backend.log"
KERNEL_LOG_FILENAME = "kernel.log"

DEFAULT_START_TIMEOUT_S = 30.0
DEFAULT_STOP_TIMEOUT_S = 10.0
DEFAULT_EXECUTE_TIMEOUT_S = 60.0
DEFAULT_REQUEST_TIMEOUT_S = 10.0
MAX_STATE_FILE_BYTES = 64 * 1024
MAX_OUTPUT_CHARS = 1_048_576
POLL_INTERVAL_S = 0.05
LOCK_STALE_SECONDS = 30.0

WORKSPACE_HEADER = "X-EmberLab-Workspace"
BACKEND_ID_HEADER = "X-EmberLab-Backend-Id"

BackendState = Literal["running", "stopped", "stale"]
KernelState = Literal["idle", "busy", "restarting", "stopped", "dead"]
ExecutionStatus = Literal["ok", "error", "interrupted", "timeout"]
TaskAction = Literal["pause", "resume", "stop"]

_BOUNDARY_ERROR_CODES = frozenset(
    {
        "SCRIPT_OUTSIDE_WORKSPACE",
        "SCRIPT_OUTSIDE_ALLOWED_DIR",
        "SCRIPT_INVALID_TARGET",
        "SYMLINK_ESCAPE_REJECTED",
        "RESTRICTED_PATH_REJECTED",
        "ARTIFACT_OUTSIDE_RUNS_DIR",
        "ARTIFACT_NOT_FOUND",
        "PATH_OUTSIDE_WORKSPACE",
        "PATH_CONFIG_OUTSIDE_PROJECT",
        "INVALID_PATH",
        "INVALID_PATH_CONFIG",
        "PROJECT_SYMLINK_REJECTED",
        "FILE_NOT_FOUND",
    }
)
_RESOURCE_ERROR_CODES = frozenset(
    {
        "RESOURCE_LIMIT_EXCEEDED",
        "BODY_TOO_LARGE",
        "INVALID_LIMIT_CONFIG",
    }
)


class BackendNotRunningError(KernelBackendError):
    """目标工程后端未运行或状态已失效时抛出。"""


class BackendOperationError(KernelBackendError):
    """后端启动、请求、中断、重置或停止失败时抛出。"""


@dataclass(frozen=True)
class BackendRecord:
    """落盘在工程私有运行目录中的后端端点与凭据记录（仅限内部使用）。"""

    schema_version: int
    backend_id: str
    workspace: str
    project_name: str
    pid: int
    host: str
    port: int
    token: str
    kernel_id: str
    kernel_pid: int | None
    kernel_generation: int
    connection_file: str
    started_at: str
    kernel_started_at: str

    @property
    def base_url(self) -> str:
        """返回本地回环 HTTP 根地址。"""
        return f"http://{self.host}:{self.port}"


@dataclass(frozen=True)
class BackendStatus:
    """不含凭据的工程后端与持久化 Kernel 状态快照。"""

    workspace: Path
    project_name: str
    state: BackendState
    running: bool
    kernel_state: KernelState
    backend_id: str | None = None
    pid: int | None = None
    kernel_id: str | None = None
    kernel_pid: int | None = None
    kernel_generation: int = 0
    execution_count: int = 0
    active_execution_id: str | None = None
    active_task_count: int = 0
    policy_summary: dict[str, object] = field(default_factory=dict)
    started_at: str | None = None
    kernel_started_at: str | None = None
    already_running: bool = False
    recovered_stale_state: bool = False
    last_state_change: str = ""
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的无凭据字典。"""
        return {
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "state": self.state,
            "running": self.running,
            "kernel_state": self.kernel_state,
            "backend_id": self.backend_id,
            "pid": self.pid,
            "kernel_id": self.kernel_id,
            "kernel_pid": self.kernel_pid,
            "kernel_generation": self.kernel_generation,
            "execution_count": self.execution_count,
            "active_execution_id": self.active_execution_id,
            "active_task_count": self.active_task_count,
            "policy_summary": dict(self.policy_summary),
            "started_at": self.started_at,
            "kernel_started_at": self.kernel_started_at,
            "already_running": self.already_running,
            "recovered_stale_state": self.recovered_stale_state,
            "last_state_change": self.last_state_change,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class KernelExecutionError:
    """Kernel 代码执行抛出的结构化异常信息。"""

    ename: str
    evalue: str
    traceback: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "ename": self.ename,
            "evalue": self.evalue,
            "traceback": list(self.traceback),
        }


@dataclass(frozen=True)
class KernelExecutionResult:
    """单次持久化 Kernel 代码片段的执行结果。"""

    execution_id: str
    status: ExecutionStatus
    execution_count: int | None
    stdout: str
    stderr: str
    result_text: str | None
    error: KernelExecutionError | None
    kernel_id: str
    kernel_generation: int
    duration_ms: float
    truncated: bool = False
    script_path: str | None = None
    artifact_path: str | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "execution_id": self.execution_id,
            "status": self.status,
            "execution_count": self.execution_count,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "result_text": self.result_text,
            "error": self.error.to_dict() if self.error is not None else None,
            "kernel_id": self.kernel_id,
            "kernel_generation": self.kernel_generation,
            "duration_ms": self.duration_ms,
            "truncated": self.truncated,
            "script_path": self.script_path,
            "artifact_path": self.artifact_path,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class IsolatedTaskInfo:
    """归属单个授权工程的隔离后台任务状态与脱敏结果快照。"""

    task_id: str
    backend_id: str
    workspace: Path
    project_name: str
    kind: str
    script_path: str | None
    artifact_path: str
    pid: int
    status: str
    created_at: str
    updated_at: str
    pause_mode: str = "cooperative_checkpoint"
    finished_at: str | None = None
    exit_code: int | None = None
    result: dict[str, object] | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "task_id": self.task_id,
            "backend_id": self.backend_id,
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "kind": self.kind,
            "script_path": self.script_path,
            "artifact_path": self.artifact_path,
            "pid": self.pid,
            "status": self.status,
            "pause_mode": self.pause_mode,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "result": dict(self.result) if self.result is not None else None,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ArtifactReadResult:
    """只读获取的工程受控产物内容。"""

    workspace: Path
    backend_id: str
    artifact_path: str
    size_bytes: int
    content: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "workspace": str(self.workspace),
            "backend_id": self.backend_id,
            "artifact_path": self.artifact_path,
            "size_bytes": self.size_bytes,
            "content": self.content,
        }


@dataclass(frozen=True)
class KernelInterruptResult:
    """中断持久化 Kernel 前台计算的状态变化结果。"""

    workspace: Path
    backend_id: str
    kernel_id: str
    kernel_generation: int
    previous_kernel_state: KernelState
    kernel_state: KernelState
    interrupted: bool
    active_execution_id: str | None
    namespace_preserved: bool
    impact_summary: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "workspace": str(self.workspace),
            "backend_id": self.backend_id,
            "kernel_id": self.kernel_id,
            "kernel_generation": self.kernel_generation,
            "previous_kernel_state": self.previous_kernel_state,
            "kernel_state": self.kernel_state,
            "interrupted": self.interrupted,
            "active_execution_id": self.active_execution_id,
            "namespace_preserved": self.namespace_preserved,
            "impact_summary": self.impact_summary,
        }


@dataclass(frozen=True)
class KernelRestartResult:
    """重置持久化 Kernel 后的实例代次与影响范围说明。"""

    workspace: Path
    backend_id: str
    previous_kernel_id: str
    kernel_id: str
    previous_kernel_pid: int | None
    kernel_pid: int | None
    previous_kernel_generation: int
    kernel_generation: int
    previous_kernel_state: KernelState
    kernel_state: KernelState
    namespace_cleared: bool
    backend_preserved: bool
    impact_summary: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "workspace": str(self.workspace),
            "backend_id": self.backend_id,
            "previous_kernel_id": self.previous_kernel_id,
            "kernel_id": self.kernel_id,
            "previous_kernel_pid": self.previous_kernel_pid,
            "kernel_pid": self.kernel_pid,
            "previous_kernel_generation": self.previous_kernel_generation,
            "kernel_generation": self.kernel_generation,
            "previous_kernel_state": self.previous_kernel_state,
            "kernel_state": self.kernel_state,
            "namespace_cleared": self.namespace_cleared,
            "backend_preserved": self.backend_preserved,
            "impact_summary": self.impact_summary,
        }


@dataclass(frozen=True)
class BackendStopResult:
    """停止工程后端与持久化 Kernel 的状态变化结果。"""

    workspace: Path
    previous_state: BackendState
    state: Literal["stopped"]
    already_stopped: bool
    previous_backend_id: str | None
    previous_pid: int | None
    previous_kernel_pid: int | None
    cleaned_stale_state: bool
    impact_summary: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "workspace": str(self.workspace),
            "previous_state": self.previous_state,
            "state": self.state,
            "already_stopped": self.already_stopped,
            "previous_backend_id": self.previous_backend_id,
            "previous_pid": self.previous_pid,
            "previous_kernel_pid": self.previous_kernel_pid,
            "cleaned_stale_state": self.cleaned_stale_state,
            "impact_summary": self.impact_summary,
            "warnings": list(self.warnings),
        }


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔类型的整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def canonical_workspace_path(workspace: Path | str) -> Path:
    """返回解析后的绝对工作区路径。"""
    return Path(workspace).expanduser().resolve()


def workspace_key(workspace: Path | str) -> str:
    """生成跨平台一致的工作区比对键，Windows 下忽略大小写。"""
    resolved = str(canonical_workspace_path(workspace))
    return resolved.lower() if sys.platform == "win32" else resolved


def runtime_dir_path(workspace: Path) -> Path:
    """返回工程私有运行态目录路径。"""
    return workspace / PROJECT_DIR_NAME / RUNTIME_DIR_NAME


def backend_state_path(workspace: Path) -> Path:
    """返回工程后端运行态与凭据文件路径。"""
    return runtime_dir_path(workspace) / BACKEND_STATE_FILENAME


def validate_authorized_project(workspace: Path | str) -> tuple[Path, str]:
    """校验目标目录为已初始化且配置合法的工程，返回规范路径与工程名。"""
    resolved = canonical_workspace_path(workspace)
    project_check = _check_project(resolved)
    if project_check.status != "ok":
        tips = " ".join(project_check.remediation)
        raise ProjectAuthorizationError(
            f"工程未授权或配置无效：{project_check.summary} {tips}".strip(),
            code="PROJECT_NOT_AUTHORIZED",
            details={
                "workspace": str(resolved),
                "missing": list(project_check.missing),
                "remediation": list(project_check.remediation),
            },
        )

    project_dir = resolved / PROJECT_DIR_NAME
    if project_dir.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝使用符号链接作为工程配置目录：{project_dir}",
            code="PROJECT_SYMLINK_REJECTED",
            details={"workspace": str(resolved)},
        )

    lab_toml = project_dir / "lab.toml"
    data = tomllib.loads(lab_toml.read_text(encoding="utf-8"))
    policy = load_execution_policy(resolved)
    project_sec = data.get("project", {})
    name = str(project_sec.get("name") or policy.project_name or resolved.name)
    return (resolved, name)


def ensure_runtime_dir(workspace: Path) -> Path:
    """创建并校验工程私有运行目录，拒绝符号链接并收紧 POSIX 权限。"""
    project_dir = workspace / PROJECT_DIR_NAME
    if project_dir.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝在符号链接工程目录中创建运行态：{project_dir}",
            code="PROJECT_SYMLINK_REJECTED",
            details={"workspace": str(workspace)},
        )
    rdir = runtime_dir_path(workspace)
    if rdir.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝使用符号链接作为运行态目录：{rdir}",
            code="RUNTIME_SYMLINK_REJECTED",
            details={"workspace": str(workspace)},
        )
    rdir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(rdir, 0o700)
    return rdir


def write_private_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    """以 0o600 权限和临时文件原子替换写入私密 JSON 文件。"""
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _parse_backend_record(data: Mapping[str, object], expected_workspace: Path) -> BackendRecord:
    """校验后端状态 JSON 字段与工作区归属，生成不可变记录对象。"""
    schema_ver = data.get("schema_version")
    if not _is_strict_int(schema_ver) or schema_ver != BACKEND_STATE_SCHEMA_VERSION:
        raise ProjectAuthorizationError("后端状态文件版本不受支持。", code="INVALID_BACKEND_STATE")

    declared_ws = data.get("workspace")
    if not isinstance(declared_ws, str) or not declared_ws.strip():
        raise ProjectAuthorizationError(
            "后端状态文件缺少工作区声明。",
            code="INVALID_BACKEND_STATE",
        )
    if workspace_key(declared_ws) != workspace_key(expected_workspace):
        raise ProjectAuthorizationError(
            "后端状态文件声明的工作区与当前工程不匹配，已拒绝跨工程连接。",
            code="PROJECT_MISMATCH",
            details={"expected": str(expected_workspace), "declared": declared_ws},
        )

    host = data.get("host")
    port = data.get("port")
    pid = data.get("pid")
    token = data.get("token")
    backend_id = data.get("backend_id")
    kernel_id = data.get("kernel_id")
    kernel_gen = data.get("kernel_generation")
    valid_net = host == "127.0.0.1" and _is_strict_int(port) and 1 <= int(port) <= 65535
    valid_ids = (
        _is_strict_int(pid)
        and int(pid) > 0
        and isinstance(token, str)
        and bool(token.strip())
        and isinstance(backend_id, str)
        and bool(backend_id.strip())
        and isinstance(kernel_id, str)
        and bool(kernel_id.strip())
        and _is_strict_int(kernel_gen)
        and int(kernel_gen) >= 1
    )
    if not valid_net or not valid_ids:
        raise ProjectAuthorizationError(
            "后端状态文件端点或身份字段无效。",
            code="INVALID_BACKEND_STATE",
        )

    raw_kpid = data.get("kernel_pid")
    kernel_pid = int(raw_kpid) if _is_strict_int(raw_kpid) and int(raw_kpid) > 0 else None
    return BackendRecord(
        schema_version=int(schema_ver),
        backend_id=str(backend_id),
        workspace=str(canonical_workspace_path(declared_ws)),
        project_name=str(data.get("project_name") or expected_workspace.name),
        pid=int(pid),
        host=str(host),
        port=int(port),
        token=str(token),
        kernel_id=str(kernel_id),
        kernel_pid=kernel_pid,
        kernel_generation=int(kernel_gen),
        connection_file=str(data.get("connection_file") or ""),
        started_at=str(data.get("started_at") or ""),
        kernel_started_at=str(data.get("kernel_started_at") or ""),
    )


def _read_backend_record(workspace: Path) -> tuple[BackendRecord | None, str | None]:
    """安全读取并校验工程后端状态文件，返回 (记录, 错误原因)。"""
    rdir = runtime_dir_path(workspace)
    if rdir.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝读取符号链接运行态目录：{rdir}",
            code="RUNTIME_SYMLINK_REJECTED",
        )
    state_file = backend_state_path(workspace)
    if state_file.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝读取符号链接状态文件：{state_file}",
            code="STATE_SYMLINK_REJECTED",
        )
    if not state_file.exists():
        return (None, None)

    try:
        stat = state_file.stat()
        if not state_file.is_file() or stat.st_size > MAX_STATE_FILE_BYTES:
            return (None, "后端状态文件不是合法普通文件或体积超限。")
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return (None, f"后端状态文件损坏或无法解析：{exc}")

    if not isinstance(raw, dict):
        return (None, "后端状态文件根节点不是 JSON 对象。")
    return (_parse_backend_record(raw, workspace), None)


def _cleanup_stale_files(workspace: Path, record: BackendRecord | None) -> None:
    """安全删除当前工程运行目录内已失效的状态文件与内核连接文件。"""
    rdir = runtime_dir_path(workspace)
    state_file = backend_state_path(workspace)
    if state_file.exists() and not state_file.is_symlink():
        with contextlib.suppress(OSError):
            state_file.unlink()
    if record is None or not record.connection_file:
        return
    conn = Path(record.connection_file)
    try:
        resolved_conn = conn.resolve()
        resolved_rdir = rdir.resolve()
        is_inside = resolved_conn.parent == resolved_rdir
    except OSError:
        return
    if is_inside and conn.exists() and not conn.is_symlink():
        with contextlib.suppress(OSError):
            conn.unlink()


def _is_lock_stale(lock_path: Path) -> bool:
    """判断启动锁文件对应的持有者进程是否已退出或超时失效。"""
    try:
        stat = lock_path.stat()
    except OSError:
        return False
    age = time.time() - stat.st_mtime
    if age > LOCK_STALE_SECONDS:
        return True
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        # 刚创建的锁文件可能尚未刷完 JSON，仅在超过宽限期后视作损坏死锁。
        return age > 2.0
    pid = raw.get("pid") if isinstance(raw, dict) else None
    if _is_strict_int(pid) and int(pid) > 0:
        return not _is_pid_alive(int(pid))
    return age > 2.0


def _unlink_if_stale_lock(lock_path: Path) -> None:
    """若启动锁文件对应进程已退出或超时，则安全清理该死锁文件。"""
    if not _is_lock_stale(lock_path):
        return
    with contextlib.suppress(OSError):
        lock_path.unlink()


def _try_create_lock_file(lock_path: Path) -> bool:
    """尝试以独占方式创建启动锁文件，若已存在则清理陈旧锁后返回 False。"""
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        _unlink_if_stale_lock(lock_path)
        return False

    payload = json.dumps({"pid": os.getpid(), "created_at": time.time()}).encode("utf-8")
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
    return True


@contextlib.contextmanager
def _acquire_start_lock(runtime_dir: Path, timeout_s: float) -> Iterator[None]:
    """在工程运行目录内获取跨平台互斥启动锁，避免并发启动双实例。"""
    lock_path = runtime_dir / START_LOCK_FILENAME
    deadline = time.monotonic() + timeout_s
    while not _try_create_lock_file(lock_path):
        if time.monotonic() >= deadline:
            raise BackendOperationError(
                "等待同一工程的后端启动锁超时，请稍后查询状态后重试。",
                code="START_LOCK_TIMEOUT",
            )
        time.sleep(POLL_INTERVAL_S)

    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock_path.unlink()


def _request_backend(
    record: BackendRecord,
    method: str,
    path: str,
    *,
    json_body: Mapping[str, object] | None = None,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> dict[str, Any]:
    """向工程后端本地回环端口发起带鉴权和工作区校验的 HTTP 请求。"""
    try:
        import httpx
    except ModuleNotFoundError as exc:
        raise BackendOperationError(
            "缺少 httpx 依赖，无法连接工程后端。请先执行 uv sync --locked 安装核心依赖。",
            code="DEPENDENCY_MISSING",
        ) from exc

    headers = {
        "Authorization": f"Bearer {record.token}",
        WORKSPACE_HEADER: record.workspace,
        BACKEND_ID_HEADER: record.backend_id,
    }
    url = f"{record.base_url}{path}"
    try:
        with httpx.Client(trust_env=False, timeout=timeout_s) as client:
            response = client.request(method, url, headers=headers, json=json_body)
    except httpx.TimeoutException as exc:
        raise BackendOperationError(
            f"请求工程后端超时（>{timeout_s:.1f}s）：{path}",
            code="BACKEND_TIMEOUT",
        ) from exc
    except httpx.HTTPError as exc:
        raise BackendNotRunningError(
            "无法连接到工程后端本地服务，进程可能已停止。",
            code="BACKEND_UNREACHABLE",
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise BackendOperationError(
            f"工程后端返回了非 JSON 响应（HTTP {response.status_code}）。",
            code="BACKEND_INVALID_RESPONSE",
        ) from exc

    if response.status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        data = payload.get("data")
        if isinstance(data, dict):
            return data
        raise BackendOperationError("工程后端响应缺少 data 对象。", code="BACKEND_INVALID_RESPONSE")

    err = payload.get("error") if isinstance(payload, dict) else None
    default_code = f"HTTP_{response.status_code}"
    code = str(err.get("code") or default_code) if isinstance(err, dict) else default_code
    default_msg = "工程后端返回错误"
    msg = str(err.get("message") or default_msg) if isinstance(err, dict) else default_msg
    if code in _BOUNDARY_ERROR_CODES:
        raise BoundaryViolationError(msg, code=code)
    if code in _RESOURCE_ERROR_CODES or response.status_code == 413:
        raise ResourceLimitError(msg, code=code)
    if response.status_code in (401, 403):
        raise ProjectAuthorizationError(msg, code=code)
    raise BackendOperationError(msg, code=code)


def _status_from_payload(
    workspace: Path,
    project_name: str,
    data: Mapping[str, Any],
    *,
    already_running: bool = False,
    recovered_stale_state: bool = False,
) -> BackendStatus:
    """将后端 /v1/status 响应组装为不可变 BackendStatus 对象。"""
    raw_kstate = str(data.get("kernel_state") or "idle")
    kernel_state: KernelState = (
        raw_kstate
        if raw_kstate in ("idle", "busy", "restarting", "stopped", "dead")
        else "idle"
    )
    raw_pid = data.get("pid")
    raw_kpid = data.get("kernel_pid")
    return BackendStatus(
        workspace=workspace,
        project_name=str(data.get("project_name") or project_name),
        state="running",
        running=True,
        kernel_state=kernel_state,
        backend_id=str(data.get("backend_id") or ""),
        pid=int(raw_pid) if _is_strict_int(raw_pid) else None,
        kernel_id=str(data.get("kernel_id") or ""),
        kernel_pid=int(raw_kpid) if _is_strict_int(raw_kpid) else None,
        kernel_generation=int(data.get("kernel_generation") or 0),
        execution_count=int(data.get("execution_count") or 0),
        active_execution_id=(
            str(data["active_execution_id"]) if data.get("active_execution_id") else None
        ),
        active_task_count=int(data.get("active_task_count") or 0),
        policy_summary=(
            dict(data["policy_summary"]) if isinstance(data.get("policy_summary"), dict) else {}
        ),
        started_at=str(data.get("started_at") or "") or None,
        kernel_started_at=str(data.get("kernel_started_at") or "") or None,
        already_running=already_running,
        recovered_stale_state=recovered_stale_state,
        last_state_change=str(data.get("last_state_change") or ""),
        summary=str(data.get("summary") or "工程后端与持久化 Kernel 正在运行。"),
    )


def _probe_live_backend(
    workspace: Path,
    project_name: str,
    record: BackendRecord,
    *,
    timeout_s: float = 2.0,
) -> BackendStatus | None:
    """结合 PID 存活检查与带鉴权的 /v1/status 探活验证记录是否指向真实运行中的后端。"""
    if not _is_pid_alive(record.pid):
        return None
    try:
        data = _request_backend(record, "GET", "/v1/status", timeout_s=timeout_s)
    except (BackendNotRunningError, BackendOperationError):
        return None
    if str(data.get("backend_id") or "") != record.backend_id:
        return None
    if workspace_key(str(data.get("workspace") or "")) != workspace_key(workspace):
        return None
    return _status_from_payload(workspace, project_name, data)


def _spawn_detached_backend(
    workspace: Path,
    project_name: str,
    runtime_dir: Path,
    backend_id: str,
) -> subprocess.Popen[bytes]:
    """以与当前终端完全分离的方式启动独立工程后端子进程。"""
    state_file = backend_state_path(workspace)
    log_file = runtime_dir / BACKEND_LOG_FILENAME
    cmd = [
        sys.executable,
        "-m",
        "emberlab._backend_server",
        "--workspace",
        str(workspace),
        "--project-name",
        project_name,
        "--state-file",
        str(state_file),
        "--runtime-dir",
        str(runtime_dir),
        "--backend-id",
        backend_id,
    ]
    env = build_sanitized_kernel_env(runtime_dir)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(workspace),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_file, "ab") as log_fp:
        popen_kwargs["stdout"] = log_fp
        popen_kwargs["stderr"] = log_fp
        return subprocess.Popen(cmd, **popen_kwargs)


def _read_recent_log_tail(runtime_dir: Path, max_lines: int = 12) -> str:
    """读取后端日志末尾少量诊断行，便于启动失败时定位原因。"""
    log_file = runtime_dir / BACKEND_LOG_FILENAME
    if not log_file.is_file():
        return ""
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:]).strip()


def _probe_expected_backend(
    workspace: Path,
    project_name: str,
    expected_backend_id: str,
) -> BackendStatus | None:
    """尝试读取刚写入的状态文件并探活预期的新后端实例。"""
    record, _err = _read_backend_record(workspace)
    if record is None or record.backend_id != expected_backend_id:
        return None
    return _probe_live_backend(workspace, project_name, record, timeout_s=2.0)


def _wait_for_backend_ready(
    workspace: Path,
    project_name: str,
    runtime_dir: Path,
    expected_backend_id: str,
    proc: subprocess.Popen[bytes],
    timeout_s: float,
) -> BackendStatus:
    """轮询等待新启动的工程后端写入状态文件并通过健康探活。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            tail = _read_recent_log_tail(runtime_dir)
            detail = f" 后端日志：{tail}" if tail else ""
            raise BackendOperationError(
                f"工程后端进程在就绪前退出（退出码 {exit_code}）。{detail}",
                code="BACKEND_EXITED_EARLY",
            )
        status = _probe_expected_backend(workspace, project_name, expected_backend_id)
        if status is not None:
            return status
        time.sleep(POLL_INTERVAL_S)

    with contextlib.suppress(OSError):
        proc.terminate()
    tail = _read_recent_log_tail(runtime_dir)
    detail = f" 后端日志：{tail}" if tail else ""
    raise BackendOperationError(
        f"等待工程后端与持久化 Kernel 启动就绪超时（>{timeout_s:.1f}s）。{detail}",
        code="BACKEND_START_TIMEOUT",
    )


def get_backend_status(workspace: Path | str) -> BackendStatus:
    """查询指定授权工程后端与持久化 Kernel 的当前状态。"""
    resolved, project_name = validate_authorized_project(workspace)
    record, parse_err = _read_backend_record(resolved)
    if parse_err is not None:
        return BackendStatus(
            workspace=resolved,
            project_name=project_name,
            state="stale",
            running=False,
            kernel_state="stopped",
            summary=(
                f"工程后端未运行（检测到损坏的状态文件：{parse_err}）。可执行 emberlab start 重建。"
            ),
        )
    if record is None:
        return BackendStatus(
            workspace=resolved,
            project_name=project_name,
            state="stopped",
            running=False,
            kernel_state="stopped",
            summary="工程后端未运行。可执行 emberlab start 启动持久化 Kernel。",
        )

    live = _probe_live_backend(resolved, project_name, record)
    if live is not None:
        return live
    return BackendStatus(
        workspace=resolved,
        project_name=project_name,
        state="stale",
        running=False,
        kernel_state="stopped",
        backend_id=record.backend_id,
        pid=record.pid,
        kernel_id=record.kernel_id,
        kernel_pid=record.kernel_pid,
        kernel_generation=record.kernel_generation,
        started_at=record.started_at or None,
        kernel_started_at=record.kernel_started_at or None,
        summary=(
            "工程后端进程已退出，检测到失效的运行态文件。"
            "可执行 emberlab stop 清理或 emberlab start 重启。"
        ),
    )


def _start_backend_locked(
    resolved: Path,
    project_name: str,
    runtime_dir: Path,
    timeout_s: float,
) -> BackendStatus:
    """在持有工程启动锁的前提下复用健康实例或拉起新的工程后端。"""
    record, parse_err = _read_backend_record(resolved)
    recovered_stale = False
    if record is not None:
        live = _probe_live_backend(resolved, project_name, record)
        if live is not None:
            return BackendStatus(
                **{
                    **live.__dict__,
                    "already_running": True,
                    "summary": "工程后端与持久化 Kernel 已在运行，已复用现有实例。",
                }
            )
        _cleanup_stale_files(resolved, record)
        recovered_stale = True
    elif parse_err is not None:
        _cleanup_stale_files(resolved, None)
        recovered_stale = True

    backend_id = f"backend-{uuid.uuid4().hex[:12]}"
    proc = _spawn_detached_backend(resolved, project_name, runtime_dir, backend_id)
    ready = _wait_for_backend_ready(
        resolved,
        project_name,
        runtime_dir,
        backend_id,
        proc,
        timeout_s,
    )
    summary = (
        "已清理失效运行态并启动新的工程后端与持久化 Kernel。"
        if recovered_stale
        else "已启动工程后端与持久化 Kernel，跨终端连接将共享同一交互命名空间。"
    )
    return BackendStatus(
        **{
            **ready.__dict__,
            "already_running": False,
            "recovered_stale_state": recovered_stale,
            "summary": summary,
        }
    )


def start_backend(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_START_TIMEOUT_S,
) -> BackendStatus:
    """启动或复用指定授权工程的持久化后端与唯一 Jupyter Kernel。"""
    if timeout_s <= 0:
        raise ValueError("timeout_s 必须为正数")
    resolved, project_name = validate_authorized_project(workspace)
    runtime_dir = ensure_runtime_dir(resolved)

    with _acquire_start_lock(runtime_dir, timeout_s=min(timeout_s, 15.0)):
        return _start_backend_locked(resolved, project_name, runtime_dir, timeout_s)


def _require_live_record(workspace: Path | str) -> tuple[Path, str, BackendRecord]:
    """校验工程已授权且后端正在运行，返回 (规范工作区, 工程名, 内部记录)。"""
    resolved, project_name = validate_authorized_project(workspace)
    record, parse_err = _read_backend_record(resolved)
    if parse_err is not None:
        raise BackendNotRunningError(
            f"工程后端未运行且存在损坏的状态文件：{parse_err} 请先执行 emberlab start {resolved}。",
            code="BACKEND_STATE_STALE",
        )
    if record is None:
        raise BackendNotRunningError(
            f"工程后端未运行。请先执行 emberlab start {resolved} 启动持久化 Kernel。",
            code="BACKEND_NOT_RUNNING",
        )
    live = _probe_live_backend(resolved, project_name, record)
    if live is None:
        raise BackendNotRunningError(
            f"工程后端进程已退出（失效状态文件）。请执行 emberlab start {resolved} 重新启动。",
            code="BACKEND_STATE_STALE",
        )
    return (resolved, project_name, record)


def _wait_for_pid_exit(pid: int, timeout_s: float) -> bool:
    """等待目标 PID 退出，返回是否在超时前完全退出。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(POLL_INTERVAL_S)
    return not _is_pid_alive(pid)


def stop_backend(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
) -> BackendStopResult:
    """停止指定授权工程的后端与持久化 Kernel 并清理运行态文件。"""
    if timeout_s <= 0:
        raise ValueError("timeout_s 必须为正数")
    resolved, project_name = validate_authorized_project(workspace)
    record, parse_err = _read_backend_record(resolved)

    if parse_err is not None:
        _cleanup_stale_files(resolved, None)
        return BackendStopResult(
            workspace=resolved,
            previous_state="stale",
            state="stopped",
            already_stopped=True,
            previous_backend_id=None,
            previous_pid=None,
            previous_kernel_pid=None,
            cleaned_stale_state=True,
            impact_summary="工程后端原本未运行，已清理损坏的残留状态文件。",
        )

    if record is None:
        return BackendStopResult(
            workspace=resolved,
            previous_state="stopped",
            state="stopped",
            already_stopped=True,
            previous_backend_id=None,
            previous_pid=None,
            previous_kernel_pid=None,
            cleaned_stale_state=False,
            impact_summary="工程后端已处于停止状态，无需额外操作。",
        )

    live = _probe_live_backend(resolved, project_name, record)
    if live is None:
        _cleanup_stale_files(resolved, record)
        return BackendStopResult(
            workspace=resolved,
            previous_state="stale",
            state="stopped",
            already_stopped=True,
            previous_backend_id=record.backend_id,
            previous_pid=record.pid,
            previous_kernel_pid=record.kernel_pid,
            cleaned_stale_state=True,
            impact_summary="工程后端进程此前已退出，已清理失效的运行态与连接文件。",
        )

    data = _request_backend(record, "POST", "/v1/backend/stop", timeout_s=min(timeout_s, 10.0))
    exited = _wait_for_pid_exit(record.pid, timeout_s)
    warnings: list[str] = []
    if not exited:
        warnings.append(f"后端进程 PID {record.pid} 在 {timeout_s:.1f}s 内尚未完全退出。")
    else:
        _cleanup_stale_files(resolved, record)

    return BackendStopResult(
        workspace=resolved,
        previous_state="running",
        state="stopped",
        already_stopped=False,
        previous_backend_id=record.backend_id,
        previous_pid=record.pid,
        previous_kernel_pid=live.kernel_pid,
        cleaned_stale_state=False,
        impact_summary=str(
            data.get("impact_summary")
            or "已停止工程后端与持久化 Kernel，内存交互变量不再保留，已保存的工程文件不受影响。"
        ),
        warnings=tuple(warnings),
    )


def interrupt_kernel(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> KernelInterruptResult:
    """中断指定授权工程持久化 Kernel 正在运行的前台计算。"""
    resolved, _project_name, record = _require_live_record(workspace)
    data = _request_backend(record, "POST", "/v1/kernel/interrupt", timeout_s=timeout_s)
    return KernelInterruptResult(
        workspace=resolved,
        backend_id=str(data["backend_id"]),
        kernel_id=str(data["kernel_id"]),
        kernel_generation=int(data["kernel_generation"]),
        previous_kernel_state=data["previous_kernel_state"],
        kernel_state=data["kernel_state"],
        interrupted=bool(data["interrupted"]),
        active_execution_id=(
            str(data["active_execution_id"]) if data.get("active_execution_id") else None
        ),
        namespace_preserved=bool(data.get("namespace_preserved", True)),
        impact_summary=str(data["impact_summary"]),
    )


def restart_kernel(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_START_TIMEOUT_S,
) -> KernelRestartResult:
    """重置指定授权工程的持久化 Kernel，清空交互命名空间并返回状态变化说明。"""
    if timeout_s <= 0:
        raise ValueError("timeout_s 必须为正数")
    resolved, _project_name, record = _require_live_record(workspace)
    data = _request_backend(
        record,
        "POST",
        "/v1/kernel/restart",
        json_body={"timeout_s": timeout_s},
        timeout_s=timeout_s + 5.0,
    )
    prev_kpid = data.get("previous_kernel_pid")
    curr_kpid = data.get("kernel_pid")
    return KernelRestartResult(
        workspace=resolved,
        backend_id=str(data["backend_id"]),
        previous_kernel_id=str(data["previous_kernel_id"]),
        kernel_id=str(data["kernel_id"]),
        previous_kernel_pid=int(prev_kpid) if _is_strict_int(prev_kpid) else None,
        kernel_pid=int(curr_kpid) if _is_strict_int(curr_kpid) else None,
        previous_kernel_generation=int(data["previous_kernel_generation"]),
        kernel_generation=int(data["kernel_generation"]),
        previous_kernel_state=data["previous_kernel_state"],
        kernel_state=data["kernel_state"],
        namespace_cleared=bool(data.get("namespace_cleared", True)),
        backend_preserved=bool(data.get("backend_preserved", True)),
        impact_summary=str(data["impact_summary"]),
    )


def _execution_result_from_payload(data: Mapping[str, Any]) -> KernelExecutionResult:
    """将后端执行响应字典组装为不可变 KernelExecutionResult 对象。"""
    raw_err = data.get("error")
    exec_error: KernelExecutionError | None = None
    if isinstance(raw_err, dict):
        tb_raw = raw_err.get("traceback")
        tb_tuple = tuple(str(line) for line in tb_raw) if isinstance(tb_raw, list) else ()
        exec_error = KernelExecutionError(
            ename=str(raw_err.get("ename") or "Exception"),
            evalue=str(raw_err.get("evalue") or ""),
            traceback=tb_tuple,
        )
    raw_ec = data.get("execution_count")
    return KernelExecutionResult(
        execution_id=str(data["execution_id"]),
        status=data["status"],
        execution_count=int(raw_ec) if _is_strict_int(raw_ec) else None,
        stdout=str(data.get("stdout") or ""),
        stderr=str(data.get("stderr") or ""),
        result_text=(str(data["result_text"]) if data.get("result_text") is not None else None),
        error=exec_error,
        kernel_id=str(data["kernel_id"]),
        kernel_generation=int(data["kernel_generation"]),
        duration_ms=float(data.get("duration_ms") or 0.0),
        truncated=bool(data.get("truncated", False)),
        script_path=str(data["script_path"]) if data.get("script_path") else None,
        artifact_path=str(data["artifact_path"]) if data.get("artifact_path") else None,
        summary=str(data.get("summary") or ""),
    )


def _task_info_from_payload(data: Mapping[str, Any]) -> IsolatedTaskInfo:
    """将后端统一任务响应或控制响应组装为不可变 IsolatedTaskInfo 对象。"""
    source = data["task"] if isinstance(data.get("task"), Mapping) else data
    raw_exit = source.get("exit_code")
    raw_res = source.get("result")
    if raw_res is None and isinstance(source.get("latest_result"), Mapping):
        raw_res = source["latest_result"]
    raw_status = source.get("status") or source.get("state") or "running"
    script_path = source.get("script_path")
    if script_path is None:
        script_path = source.get("source_script_path")
    return IsolatedTaskInfo(
        task_id=str(source["task_id"]),
        backend_id=str(source.get("backend_id") or ""),
        workspace=Path(str(source.get("workspace") or ".")),
        project_name=str(source.get("project_name") or ""),
        kind=str(source.get("kind") or "script"),
        script_path=str(script_path) if script_path else None,
        artifact_path=str(source.get("artifact_path") or ""),
        pid=int(source.get("pid") or 0),
        status=str(raw_status),
        pause_mode=str(source.get("pause_mode") or "cooperative_checkpoint"),
        created_at=str(source.get("created_at") or ""),
        updated_at=str(source.get("updated_at") or ""),
        finished_at=str(source["finished_at"]) if source.get("finished_at") else None,
        exit_code=int(raw_exit) if _is_strict_int(raw_exit) else None,
        result=dict(raw_res) if isinstance(raw_res, dict) else None,
        summary=str(source.get("summary") or ""),
    )


def _audit_event_from_payload(data: Mapping[str, Any]) -> AuditEvent:
    """将后端审计响应条目组装为不可变 AuditEvent 对象。"""
    raw_outcome = str(data.get("outcome") or "lifecycle")
    outcome = (
        raw_outcome if raw_outcome in ("allowed", "rejected", "error", "lifecycle") else "lifecycle"
    )
    raw_details = data.get("details")
    return AuditEvent(
        timestamp=str(data.get("timestamp") or ""),
        event_type=str(data.get("event_type") or ""),
        outcome=outcome,  # type: ignore[arg-type]
        code=str(data.get("code") or ""),
        backend_id=str(data.get("backend_id") or ""),
        project_name=str(data.get("project_name") or ""),
        target=str(data.get("target") or ""),
        summary=str(data.get("summary") or ""),
        details=dict(raw_details) if isinstance(raw_details, dict) else {},
    )


class PersistentKernelClient:
    """面向单个授权工程的持久化 Kernel 客户端会话（断开不影响后端与 Kernel）。"""

    def __init__(self, workspace: Path, project_name: str, record: BackendRecord) -> None:
        self._workspace = workspace
        self._project_name = project_name
        self._record = record
        self._closed = False

    @property
    def workspace(self) -> Path:
        """返回绑定的规范工作区路径。"""
        return self._workspace

    @property
    def project_name(self) -> str:
        """返回工程名称。"""
        return self._project_name

    @property
    def backend_id(self) -> str:
        """返回绑定的工程后端唯一标识。"""
        return self._record.backend_id

    @property
    def closed(self) -> bool:
        """返回当前客户端连接句柄是否已断开。"""
        return self._closed

    def _ensure_open(self) -> None:
        """确认客户端尚未调用 close()。"""
        if self._closed:
            raise BackendOperationError(
                "客户端连接已断开，请重新连接工程后端。",
                code="CLIENT_CLOSED",
            )

    def status(self, *, timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S) -> BackendStatus:
        """读取当前连接工程后端与持久化 Kernel 的实时状态。"""
        self._ensure_open()
        data = _request_backend(self._record, "GET", "/v1/status", timeout_s=timeout_s)
        return _status_from_payload(self._workspace, self._project_name, data)

    def execute(
        self,
        code: str,
        *,
        timeout_s: float | None = None,
        artifact_path: Path | str | None = None,
    ) -> KernelExecutionResult:
        """在工程持久化 Kernel 中执行 Python 代码并返回结构化输出与异常。"""
        self._ensure_open()
        if not isinstance(code, str):
            raise ValueError("code 必须为字符串")
        if timeout_s is not None and timeout_s <= 0:
            raise ValueError("timeout_s 必须为正数")

        body: dict[str, object] = {"code": code}
        if timeout_s is not None:
            body["timeout_s"] = timeout_s
        if artifact_path is not None:
            body["artifact_path"] = str(artifact_path)
        http_timeout = (timeout_s if timeout_s is not None else DEFAULT_EXECUTE_TIMEOUT_S) + 10.0
        data = _request_backend(
            self._record,
            "POST",
            "/v1/kernel/execute",
            json_body=body,
            timeout_s=http_timeout,
        )
        return _execution_result_from_payload(data)

    def execute_script(
        self,
        script_path: Path | str,
        *,
        timeout_s: float | None = None,
        artifact_path: Path | str | None = None,
    ) -> KernelExecutionResult:
        """校验脚本归属后在工程持久化 Kernel 中执行受控脚本文件。"""
        self._ensure_open()
        if timeout_s is not None and timeout_s <= 0:
            raise ValueError("timeout_s 必须为正数")
        body: dict[str, object] = {"script_path": str(script_path)}
        if timeout_s is not None:
            body["timeout_s"] = timeout_s
        if artifact_path is not None:
            body["artifact_path"] = str(artifact_path)
        http_timeout = (timeout_s if timeout_s is not None else DEFAULT_EXECUTE_TIMEOUT_S) + 10.0
        data = _request_backend(
            self._record,
            "POST",
            "/v1/kernel/execute-script",
            json_body=body,
            timeout_s=http_timeout,
        )
        return _execution_result_from_payload(data)

    def submit_task(
        self,
        *,
        code: str | None = None,
        script_path: Path | str | None = None,
        artifact_path: Path | str | None = None,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> IsolatedTaskInfo:
        """向当前工程提交独立隔离后台任务并返回任务快照。"""
        self._ensure_open()
        body: dict[str, object] = {}
        if code is not None:
            body["code"] = code
        if script_path is not None:
            body["script_path"] = str(script_path)
        if artifact_path is not None:
            body["artifact_path"] = str(artifact_path)
        data = _request_backend(
            self._record,
            "POST",
            "/v1/tasks",
            json_body=body,
            timeout_s=timeout_s,
        )
        return _task_info_from_payload(data)

    def list_tasks(
        self,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> tuple[IsolatedTaskInfo, ...]:
        """列出归属当前工程的全部隔离后台任务。"""
        self._ensure_open()
        data = _request_backend(self._record, "GET", "/v1/tasks", timeout_s=timeout_s)
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, list):
            return ()
        return tuple(_task_info_from_payload(item) for item in raw_tasks if isinstance(item, dict))

    def get_task(
        self,
        task_id: str,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> IsolatedTaskInfo:
        """查询当前工程指定隔离后台任务的最新状态与结果。"""
        self._ensure_open()
        data = _request_backend(self._record, "GET", f"/v1/tasks/{task_id}", timeout_s=timeout_s)
        return _task_info_from_payload(data)

    def control_task(
        self,
        task_id: str,
        action: TaskAction,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> IsolatedTaskInfo:
        """对当前工程指定任务执行暂停、恢复或停止控制。"""
        self._ensure_open()
        data = _request_backend(
            self._record,
            "POST",
            f"/v1/tasks/{task_id}/control",
            json_body={"action": action},
            timeout_s=timeout_s,
        )
        return _task_info_from_payload(data)

    def read_artifact(
        self,
        artifact_path: Path | str,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> ArtifactReadResult:
        """只读获取当前工程 runs_dir 内受控产物的脱敏内容。"""
        self._ensure_open()
        data = _request_backend(
            self._record,
            "POST",
            "/v1/artifacts/read",
            json_body={"artifact_path": str(artifact_path)},
            timeout_s=timeout_s,
        )
        return ArtifactReadResult(
            workspace=Path(str(data["workspace"])),
            backend_id=str(data["backend_id"]),
            artifact_path=str(data["artifact_path"]),
            size_bytes=int(data["size_bytes"]),
            content=str(data["content"]),
        )

    def audit_log(
        self,
        *,
        limit: int = 100,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> tuple[AuditEvent, ...]:
        """读取当前工程后端最近 limit 条脱敏审计事件。"""
        self._ensure_open()
        data = _request_backend(
            self._record,
            "GET",
            f"/v1/audit?limit={int(limit)}",
            timeout_s=timeout_s,
        )
        raw_events = data.get("events")
        if not isinstance(raw_events, list):
            return ()
        return tuple(
            _audit_event_from_payload(item) for item in raw_events if isinstance(item, dict)
        )

    def submit_snippet(
        self,
        code: str,
        *,
        experiment_name: str | None = None,
        input_path: Path | str | None = None,
        config: Mapping[str, object] | None = None,
        selection: Mapping[str, object] | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        """通过当前连接在持久化 Kernel 中执行临时代码片段并固化运行记录。"""
        self._ensure_open()
        from emberlab.run_store import submit_snippet

        return submit_snippet(
            self._workspace,
            code,
            experiment_name=experiment_name,
            input_path=input_path,
            config=config,
            selection=selection,
            auto_start=False,
            timeout_s=timeout_s,
        )

    def submit_script(
        self,
        script_path: Path | str,
        *,
        experiment_name: str | None = None,
        input_path: Path | str | None = None,
        config: Mapping[str, object] | None = None,
        selection: Mapping[str, object] | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        """通过当前连接在持久化 Kernel 中执行正式脚本并固化独立快照与运行记录。"""
        self._ensure_open()
        from emberlab.run_store import submit_script

        return submit_script(
            self._workspace,
            script_path,
            experiment_name=experiment_name,
            input_path=input_path,
            config=config,
            selection=selection,
            auto_start=False,
            timeout_s=timeout_s,
        )

    def list_runs(self) -> tuple[Any, ...]:
        """只读列出当前工程全部固化运行摘要。"""
        self._ensure_open()
        from emberlab.run_store import list_runs

        return list_runs(self._workspace)

    def get_run(self, run_id: str) -> Any:
        """只读读取当前工程指定 run_id 的完整固化记录。"""
        self._ensure_open()
        from emberlab.run_store import get_run_record

        return get_run_record(self._workspace, run_id)

    def replay_run(
        self,
        parent_run_id: str,
        *,
        tolerance: Any = None,
        require_input: bool = False,
        require_integrity_manifest: bool = False,
        inspect_only: bool = False,
        reexecute_incomplete: bool = False,
        experiment_name: str | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        """基于当前连接工程的持久副本离线重放指定父运行。"""
        self._ensure_open()
        from emberlab.replay import replay_run

        return replay_run(
            self._workspace,
            parent_run_id,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
            inspect_only=inspect_only,
            reexecute_incomplete=reexecute_incomplete,
            experiment_name=experiment_name,
            auto_start=False,
            timeout_s=timeout_s,
        )

    def interrupt(self, *, timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S) -> KernelInterruptResult:
        """中断当前持久化 Kernel 正在运行的前台计算。"""
        self._ensure_open()
        return interrupt_kernel(self._workspace, timeout_s=timeout_s)

    def restart(self, *, timeout_s: float = DEFAULT_START_TIMEOUT_S) -> KernelRestartResult:
        """重置当前工程的持久化 Kernel 并刷新内部记录。"""
        self._ensure_open()
        result = restart_kernel(self._workspace, timeout_s=timeout_s)
        refreshed, _err = _read_backend_record(self._workspace)
        if refreshed is not None and refreshed.backend_id == self._record.backend_id:
            self._record = refreshed
        return result

    def close(self) -> None:
        """断开当前终端/客户端连接，不停止后台工程后端与持久化 Kernel。"""
        self._closed = True

    def __enter__(self) -> PersistentKernelClient:
        """支持上下文管理器协议，退出时仅断开连接不关闭后端。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时自动断开客户端连接。"""
        self.close()


def connect_kernel(
    workspace: Path | str,
    *,
    auto_start: bool = False,
    timeout_s: float = DEFAULT_START_TIMEOUT_S,
) -> PersistentKernelClient:
    """连接到指定授权工程的持久化 Kernel，可选在未启动时按需启动后端。"""
    resolved, project_name = validate_authorized_project(workspace)
    if auto_start:
        start_backend(resolved, timeout_s=timeout_s)
    _ws, _name, record = _require_live_record(resolved)
    return PersistentKernelClient(resolved, project_name, record)


def execute_project_script(
    workspace: Path | str,
    script_path: Path | str,
    *,
    timeout_s: float | None = None,
    artifact_path: Path | str | None = None,
    auto_start: bool = False,
) -> KernelExecutionResult:
    """在指定授权工程的持久化 Kernel 中校验并执行受控脚本。"""
    with connect_kernel(workspace, auto_start=auto_start) as client:
        return client.execute_script(script_path, timeout_s=timeout_s, artifact_path=artifact_path)


def submit_project_task(
    workspace: Path | str,
    *,
    code: str | None = None,
    script_path: Path | str | None = None,
    artifact_path: Path | str | None = None,
    auto_start: bool = False,
) -> IsolatedTaskInfo:
    """在指定授权工程中提交隔离后台任务。"""
    with connect_kernel(workspace, auto_start=auto_start) as client:
        return client.submit_task(code=code, script_path=script_path, artifact_path=artifact_path)


def list_project_tasks(workspace: Path | str) -> tuple[IsolatedTaskInfo, ...]:
    """列出指定授权工程所属的隔离后台任务。"""
    with connect_kernel(workspace) as client:
        return client.list_tasks()


def get_project_task(workspace: Path | str, task_id: str) -> IsolatedTaskInfo:
    """查询指定授权工程的单个任务状态与结果。"""
    with connect_kernel(workspace) as client:
        return client.get_task(task_id)


def control_project_task(
    workspace: Path | str,
    task_id: str,
    action: TaskAction,
) -> IsolatedTaskInfo:
    """对指定授权工程的任务执行暂停、恢复或停止。"""
    with connect_kernel(workspace) as client:
        return client.control_task(task_id, action)


def read_project_artifact(
    workspace: Path | str,
    artifact_path: Path | str,
) -> ArtifactReadResult:
    """通过工程后端只读获取受控 runs_dir 内的脱敏产物。"""
    with connect_kernel(workspace) as client:
        return client.read_artifact(artifact_path)


def get_audit_log(workspace: Path | str, *, limit: int = 100) -> tuple[AuditEvent, ...]:
    """读取指定授权工程最近 limit 条脱敏审计事件（后端离线时直接只读工程 audit.jsonl）。"""
    resolved, project_name = validate_authorized_project(workspace)
    record, _err = _read_backend_record(resolved)
    if record is not None and _probe_live_backend(resolved, project_name, record) is not None:
        with PersistentKernelClient(resolved, project_name, record) as client:
            return client.audit_log(limit=limit)
    return read_audit_events(resolved, limit=limit)
