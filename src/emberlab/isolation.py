"""EmberProbe Lab 工程执行权限、路径/资源边界校验、运行期文件守卫与日志脱敏。"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import threading
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from emberlab.project import PROJECT_DIR_NAME

REDACTED_MARKER = "[REDACTED]"
EXTERNAL_PATH_PREFIX = "<EXTERNAL_PATH>"
AUDIT_LOG_FILENAME = "audit.jsonl"

DEFAULT_MAX_EXECUTE_TIMEOUT_S = 300.0
DEFAULT_MAX_CODE_BYTES = 256 * 1024
DEFAULT_MAX_SCRIPT_BYTES = 1024 * 1024
DEFAULT_MAX_OUTPUT_CHARS = 1_048_576
DEFAULT_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_TASKS = 4
DEFAULT_AUDIT_MAX_BYTES = 512 * 1024
DEFAULT_AUDIT_MAX_EVENTS = 1000
MIN_MEMORY_LIMIT_MB = 32

RESTRICTED_DIR_NAMES = frozenset({".runtime", ".git", ".emberprobe", ".agents"})
PROTECTED_RUNTIME_FILES = frozenset(
    {"backend.json", "audit.jsonl", "start.lock", "agent-bridge.json"}
)
PROTECTED_RUNTIME_PREFIXES = ("kernel-", "interrupt-")
SENSITIVE_MAPPING_KEYS = frozenset(
    {
        "token",
        "secret",
        "password",
        "passwd",
        "authorization",
        "api_key",
        "apikey",
        "access_key",
        "private_key",
        "credential",
        "credentials",
        "bearer",
        "cookie",
        "session_key",
        "hmac_key",
        "zmq_key",
    }
)
SENSITIVE_ENV_FRAGMENTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "AUTH",
    "BEARER",
    "COOKIE",
    "SESSION_KEY",
)
SENSITIVE_ENV_PREFIXES = (
    "EMBERPROBE_BRIDGE_",
    "EMBERLAB_TOKEN",
    "AWS_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GH_",
    "GITHUB_",
    "PYPI_",
    "HF_",
    "SSH_",
    "GPG_",
    "DOCKER_",
    "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL",
)
SENSITIVE_ENV_EXACT = frozenset(
    {
        "GNUPGHOME",
        "DBUS_SESSION_BUS_ADDRESS",
        "KUBECONFIG",
        "NETRC",
        "NPM_CONFIG_USERCONFIG",
        "PIP_CONFIG_FILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
)
ALLOWED_SCRIPT_SUFFIXES = frozenset({".py"})

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"authorization|credential)\b(\s*[:=]\s*)([\"']?)([^\s,'\";}\]]+)\3"
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_URL_USERINFO_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

AuditOutcome = Literal["allowed", "rejected", "error", "lifecycle"]

_WRITE_OPEN_MODES = frozenset({"w", "a", "x", "+"})
_READ_AUDIT_EVENTS = frozenset({"os.listdir", "os.scandir"})
_WRITE_PATH_AUDIT_EVENTS = frozenset(
    {
        "os.mkdir",
        "os.remove",
        "os.rmdir",
        "os.chmod",
        "os.truncate",
        "shutil.rmtree",
    }
)
_PAIR_WRITE_AUDIT_EVENTS = frozenset(
    {
        "os.rename",
        "os.replace",
        "os.symlink",
        "os.link",
        "shutil.copyfile",
        "shutil.move",
    }
)
_BLOCKED_EXEC_AUDIT_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.fork",
        "os.forkpty",
        "os.spawn",
        "os.startfile",
        "os.killpg",
        "signal.pthread_kill",
        "pty.spawn",
        "_winapi.CreateProcess",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.dlsym/handle",
        "ctypes.call_function",
        "ctypes.cdata",
        "ctypes.cdata/buffer",
        "ctypes.string_at",
        "ctypes.wstring_at",
        "ctypes.memoryview_at",
        "ctypes.set_errno",
        "ctypes.set_last_error",
    }
)
_BLOCKED_IMPORT_MODULES = frozenset({"_posixsubprocess"})


class KernelBackendError(RuntimeError):
    """工程后端与持久化 Kernel 操作异常基类。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "BACKEND_ERROR",
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, object] = dict(details) if details is not None else {}


class ProjectAuthorizationError(KernelBackendError):
    """目标目录未初始化、配置非法或存在跨工程越界时抛出。"""


class BoundaryViolationError(ProjectAuthorizationError):
    """脚本归属、文件访问或产物路径越界时抛出。"""


class ResourceLimitError(ProjectAuthorizationError):
    """请求体、代码体积、超时上限、任务并发或资源配额超限时抛出。"""


@dataclass(frozen=True)
class ExecutionLimits:
    """单个授权工程的执行与资源边界配额。"""

    max_execute_timeout_s: float = DEFAULT_MAX_EXECUTE_TIMEOUT_S
    max_code_bytes: int = DEFAULT_MAX_CODE_BYTES
    max_script_bytes: int = DEFAULT_MAX_SCRIPT_BYTES
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS
    max_memory_mb: int | None = None
    max_cpu_time_s: int | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的无凭据配额字典。"""
        return {
            "max_execute_timeout_s": self.max_execute_timeout_s,
            "max_code_bytes": self.max_code_bytes,
            "max_script_bytes": self.max_script_bytes,
            "max_output_chars": self.max_output_chars,
            "max_artifact_bytes": self.max_artifact_bytes,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "max_memory_mb": self.max_memory_mb,
            "max_cpu_time_s": self.max_cpu_time_s,
        }


@dataclass(frozen=True)
class ProjectPaths:
    """已校验位于工程边界内的目录集合。"""

    scripts_dir: Path
    algorithms_dir: Path
    experiments_dir: Path
    runs_dir: Path

    @property
    def allowed_script_roots(self) -> tuple[Path, ...]:
        """返回允许提交执行脚本的工程目录列表。"""
        return (self.scripts_dir, self.experiments_dir, self.algorithms_dir)


@dataclass(frozen=True)
class ExecutionPolicy:
    """授权工程的完整执行权限、路径边界与资源配额策略。"""

    workspace: Path
    project_name: str
    project_dir: Path
    runtime_dir: Path
    paths: ProjectPaths
    limits: ExecutionLimits

    def to_summary_dict(self) -> dict[str, object]:
        """导出脱敏的策略摘要字典。"""
        return {
            "project_name": self.project_name,
            "allowed_script_roots": [
                _rel_posix(root, self.workspace) for root in self.paths.allowed_script_roots
            ],
            "runs_dir": _rel_posix(self.paths.runs_dir, self.workspace),
            "limits": self.limits.to_dict(),
        }


@dataclass(frozen=True)
class AuditEvent:
    """单条脱敏后的工程安全与生命周期审计事件。"""

    timestamp: str
    event_type: str
    outcome: AuditOutcome
    code: str
    backend_id: str
    project_name: str
    target: str
    summary: str
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的审计字典。"""
        return {
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "outcome": self.outcome,
            "code": self.code,
            "backend_id": self.backend_id,
            "project_name": self.project_name,
            "target": self.target,
            "summary": self.summary,
            "details": dict(self.details),
        }


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔类型的整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _norm_key(path: Path) -> str:
    """生成跨平台一致的路径比对键，Windows 下忽略大小写。"""
    text = str(path)
    return text.lower() if sys.platform == "win32" else text


def _is_within_path(root: Path, target: Path) -> bool:
    """判断已规范化的 target 是否等于 root 或位于其子路径内。"""
    root_key = _norm_key(root)
    target_key = _norm_key(target)
    try:
        rel = os.path.relpath(target_key, root_key)
    except ValueError:
        return False
    return rel == "." or (rel != ".." and not rel.startswith(f"..{os.sep}"))


def _rel_posix(target: Path, base: Path) -> str:
    """返回 target 相对 base 的 POSIX 路径文本。"""
    return Path(os.path.relpath(str(target), str(base))).as_posix()


def _has_restricted_segment(rel_parts: Sequence[str]) -> bool:
    """检查相对路径分量中是否包含受限目录名。"""
    lowered = {part.lower() for part in rel_parts}
    return any(name in lowered for name in RESTRICTED_DIR_NAMES)


def redact_external_path(raw_path: Path | str, workspace: Path) -> str:
    """将工作区外路径脱敏为 `<EXTERNAL_PATH>/<basename>`，工作区内返回相对路径。"""
    ws_resolved = workspace.expanduser().resolve()
    raw_text = str(raw_path).strip()
    if not raw_text:
        return ""
    candidate = Path(raw_text).expanduser()
    if not candidate.is_absolute():
        candidate = ws_resolved / candidate
    with contextlib.suppress(OSError):
        resolved = candidate.resolve(strict=False)
        if _is_within_path(ws_resolved, resolved):
            return _rel_posix(resolved, ws_resolved)
    name = Path(raw_text).name
    return f"{EXTERNAL_PATH_PREFIX}/{name}" if name else EXTERNAL_PATH_PREFIX


def redact_text(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
    workspace: Path | None = None,
) -> str:
    """对日志、错误与输出文本执行凭据与敏感令牌脱敏。"""
    cleaned = text
    for secret in extra_secrets:
        if isinstance(secret, str) and len(secret) >= 6:
            cleaned = cleaned.replace(secret, REDACTED_MARKER)
    cleaned = _BEARER_RE.sub(f"Bearer {REDACTED_MARKER}", cleaned)
    cleaned = _KV_SECRET_RE.sub(rf"\1\2\3{REDACTED_MARKER}\3", cleaned)
    cleaned = _KNOWN_TOKEN_RE.sub(REDACTED_MARKER, cleaned)
    cleaned = _URL_USERINFO_RE.sub(rf"\1{REDACTED_MARKER}:{REDACTED_MARKER}@", cleaned)
    if workspace is not None:
        ws_str = str(workspace.expanduser().resolve())
        cleaned = cleaned.replace(ws_str, "<WORKSPACE>")
    return cleaned


def _redact_value(
    value: object,
    *,
    extra_secrets: Sequence[str],
    workspace: Path | None,
) -> object:
    """递归脱敏字典与列表中的标量与嵌套结构。"""
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets, workspace=workspace)
    if isinstance(value, Path):
        if workspace is not None:
            return redact_external_path(value, workspace)
        return value.name
    if isinstance(value, Mapping):
        return redact_mapping(value, extra_secrets=extra_secrets, workspace=workspace)
    if isinstance(value, (list, tuple)):
        return [
            _redact_value(item, extra_secrets=extra_secrets, workspace=workspace)
            for item in value
        ]
    return value


def redact_mapping(
    payload: Mapping[str, object],
    *,
    extra_secrets: Sequence[str] = (),
    workspace: Path | None = None,
) -> dict[str, object]:
    """脱敏键值映射：敏感键直接覆写为 `[REDACTED]`，其余值递归清理。"""
    result: dict[str, object] = {}
    for key, val in payload.items():
        key_str = str(key)
        key_lower = key_str.lower()
        is_sensitive_key = key_lower in SENSITIVE_MAPPING_KEYS or any(
            frag in key_lower for frag in ("token", "secret", "password", "passwd", "credential")
        )
        if is_sensitive_key:
            result[key_str] = REDACTED_MARKER
            continue
        result[key_str] = _redact_value(val, extra_secrets=extra_secrets, workspace=workspace)
    return result


def is_sensitive_env_key(name: str) -> bool:
    """判断环境变量名是否属于应从受控子进程剥离的凭据、代理或跨工程路由变量。"""
    upper = name.upper()
    if upper in SENSITIVE_ENV_EXACT or upper.startswith(SENSITIVE_ENV_PREFIXES):
        return True
    return any(fragment in upper for fragment in SENSITIVE_ENV_FRAGMENTS)


def build_sanitized_kernel_env(
    runtime_dir: Path,
    *,
    limits: ExecutionLimits | None = None,
    base_env: Mapping[str, str] | None = None,
    sync_current_process: bool = False,
) -> dict[str, str]:
    """构造剥离宿主凭据并按工程隔离缓存与临时目录的子进程环境变量。"""
    source_env = os.environ if base_env is None else base_env
    env = {
        key: val
        for key, val in source_env.items()
        if not is_sensitive_env_key(key)
    }

    subdirs = {
        "JUPYTER_RUNTIME_DIR": runtime_dir / "jupyter_runtime",
        "JUPYTER_DATA_DIR": runtime_dir / "jupyter_data",
        "JUPYTER_CONFIG_DIR": runtime_dir / "jupyter_config",
        "IPYTHONDIR": runtime_dir / "ipython",
        "MPLCONFIGDIR": runtime_dir / "matplotlib",
        "XDG_CACHE_HOME": runtime_dir / "xdg_cache",
        "XDG_CONFIG_HOME": runtime_dir / "xdg_config",
        "XDG_DATA_HOME": runtime_dir / "xdg_data",
        "TMPDIR": runtime_dir / "tmp",
        "TEMP": runtime_dir / "tmp",
        "TMP": runtime_dir / "tmp",
    }
    for key, path in subdirs.items():
        path.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(path, 0o700)
        env[key] = str(path)
        if sync_current_process and key.startswith(("JUPYTER_", "IPYTHON")):
            os.environ[key] = str(path)

    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["MPLBACKEND"] = "Agg"
    if limits is not None and limits.max_memory_mb is not None:
        env["OPENBLAS_NUM_THREADS"] = "1"
        env["OMP_NUM_THREADS"] = "1"
        env["MKL_NUM_THREADS"] = "1"
        env["NUMEXPR_NUM_THREADS"] = "1"
        env["MALLOC_ARENA_MAX"] = "2"
    return env


def _check_no_symlink_escape(start_dir: Path, candidate: Path, boundary_root: Path) -> None:
    """沿路径分量逐级检查符号链接，拒绝任何逃逸 boundary_root 的链接跳转。"""
    current = start_dir
    try:
        rel_parts = candidate.relative_to(start_dir).parts
    except ValueError:
        return
    for part in rel_parts:
        current = current / part
        if not current.is_symlink():
            continue
        target = current.resolve(strict=False)
        if not _is_within_path(boundary_root, target):
            raise BoundaryViolationError(
                f"拒绝符号链接越界访问：{redact_external_path(candidate, boundary_root)}",
                code="SYMLINK_ESCAPE_REJECTED",
                details={"target": redact_external_path(candidate, boundary_root)},
            )


def _validate_single_configured_dir(
    workspace: Path,
    project_dir: Path,
    key: str,
    raw_value: object,
) -> Path:
    """校验 lab.toml [paths] 中的单个目录配置不越界、不使用符号链接逃逸且不触及受限目录。"""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 必须为非空相对路径。",
            code="INVALID_PATH_CONFIG",
        )
    text = raw_value.strip()
    raw_path = Path(text)
    if raw_path.is_absolute() or _WINDOWS_DRIVE_RE.match(text):
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 禁止使用绝对路径：{key}。",
            code="PATH_CONFIG_OUTSIDE_PROJECT",
        )
    parts = Path(text.replace("\\", "/")).parts
    if ".." in parts:
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 禁止包含父级目录穿越（..）。",
            code="PATH_CONFIG_OUTSIDE_PROJECT",
        )
    if _has_restricted_segment(parts):
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 禁止指向受限运行态或控制目录。",
            code="RESTRICTED_PATH_REJECTED",
        )
    candidate = project_dir / raw_path
    _check_no_symlink_escape(project_dir, candidate, project_dir)
    resolved = candidate.resolve(strict=False)
    if not _is_within_path(project_dir, resolved) or resolved == project_dir:
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 超出工程配置目录边界。",
            code="PATH_CONFIG_OUTSIDE_PROJECT",
        )
    if resolved.exists() and not resolved.is_dir():
        raise BoundaryViolationError(
            f"lab.toml 的 paths.{key} 指向的不是目录。",
            code="INVALID_PATH_CONFIG",
        )
    return resolved


def validate_project_paths(workspace: Path, paths_sec: object) -> ProjectPaths:
    """校验 lab.toml 的 [paths] 全部条目位于 <workspace>/emberlab 内且无越界符号链接。"""
    ws = workspace.expanduser().resolve()
    project_dir = ws / PROJECT_DIR_NAME
    if project_dir.is_symlink():
        raise BoundaryViolationError(
            "拒绝使用符号链接作为工程配置目录。",
            code="PROJECT_SYMLINK_REJECTED",
        )
    if not isinstance(paths_sec, Mapping):
        raise BoundaryViolationError(
            "lab.toml 缺少或类型错误的 [paths] 配置段。",
            code="INVALID_PATH_CONFIG",
        )
    return ProjectPaths(
        scripts_dir=_validate_single_configured_dir(
            ws,
            project_dir,
            "scripts_dir",
            paths_sec.get("scripts_dir"),
        ),
        algorithms_dir=_validate_single_configured_dir(
            ws,
            project_dir,
            "algorithms_dir",
            paths_sec.get("algorithms_dir"),
        ),
        experiments_dir=_validate_single_configured_dir(
            ws,
            project_dir,
            "experiments_dir",
            paths_sec.get("experiments_dir"),
        ),
        runs_dir=_validate_single_configured_dir(
            ws,
            project_dir,
            "runs_dir",
            paths_sec.get("runs_dir"),
        ),
    )


def _parse_positive_int_limit(
    sec: Mapping[str, object],
    key: str,
    default: int,
    *,
    min_val: int = 1,
) -> int:
    """解析正整数资源配额字段。"""
    if key not in sec:
        return default
    raw = sec[key]
    if not _is_strict_int(raw) or int(raw) < min_val:
        raise ResourceLimitError(
            f"lab.toml 的 limits.{key} 必须为 >= {min_val} 的整数。",
            code="INVALID_LIMIT_CONFIG",
        )
    return int(raw)


def _parse_optional_int_limit(
    sec: Mapping[str, object],
    key: str,
    *,
    min_val: int = 1,
) -> int | None:
    """解析可选正整数系统级资源上限字段。"""
    if key not in sec or sec[key] is None:
        return None
    raw = sec[key]
    if not _is_strict_int(raw) or int(raw) < min_val:
        raise ResourceLimitError(
            f"lab.toml 的 limits.{key} 必须为 >= {min_val} 的整数。",
            code="INVALID_LIMIT_CONFIG",
        )
    return int(raw)


def _parse_positive_float_limit(sec: Mapping[str, object], key: str, default: float) -> float:
    """解析正有限浮点资源配额字段。"""
    if key not in sec:
        return default
    raw = sec[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ResourceLimitError(
            f"lab.toml 的 limits.{key} 必须为有限正数。",
            code="INVALID_LIMIT_CONFIG",
        )
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ResourceLimitError(
            f"lab.toml 的 limits.{key} 必须为有限正数。",
            code="INVALID_LIMIT_CONFIG",
        )
    return val


def validate_limits_config(limits_sec: object) -> ExecutionLimits:
    """校验 lab.toml 可选 [limits] 资源配额段并返回不可变配额对象。"""
    if limits_sec is None:
        return ExecutionLimits()
    if not isinstance(limits_sec, Mapping):
        raise ResourceLimitError("lab.toml 的 [limits] 必须为配置表。", code="INVALID_LIMIT_CONFIG")
    return ExecutionLimits(
        max_execute_timeout_s=_parse_positive_float_limit(
            limits_sec,
            "max_execute_timeout_s",
            DEFAULT_MAX_EXECUTE_TIMEOUT_S,
        ),
        max_code_bytes=_parse_positive_int_limit(
            limits_sec,
            "max_code_bytes",
            DEFAULT_MAX_CODE_BYTES,
            min_val=64,
        ),
        max_script_bytes=_parse_positive_int_limit(
            limits_sec,
            "max_script_bytes",
            DEFAULT_MAX_SCRIPT_BYTES,
            min_val=64,
        ),
        max_output_chars=_parse_positive_int_limit(
            limits_sec,
            "max_output_chars",
            DEFAULT_MAX_OUTPUT_CHARS,
            min_val=256,
        ),
        max_artifact_bytes=_parse_positive_int_limit(
            limits_sec,
            "max_artifact_bytes",
            DEFAULT_MAX_ARTIFACT_BYTES,
            min_val=256,
        ),
        max_concurrent_tasks=_parse_positive_int_limit(
            limits_sec,
            "max_concurrent_tasks",
            DEFAULT_MAX_CONCURRENT_TASKS,
            min_val=1,
        ),
        max_memory_mb=_parse_optional_int_limit(
            limits_sec,
            "max_memory_mb",
            min_val=MIN_MEMORY_LIMIT_MB,
        ),
        max_cpu_time_s=_parse_optional_int_limit(limits_sec, "max_cpu_time_s", min_val=1),
    )


def load_execution_policy(workspace: Path | str) -> ExecutionPolicy:
    """加载并校验授权工程的 lab.toml 路径边界与资源配额策略。"""
    ws = Path(workspace).expanduser().resolve()
    project_dir = ws / PROJECT_DIR_NAME
    if project_dir.is_symlink():
        raise BoundaryViolationError(
            "拒绝使用符号链接作为工程配置目录。",
            code="PROJECT_SYMLINK_REJECTED",
        )
    lab_toml = project_dir / "lab.toml"
    if not lab_toml.is_file() or lab_toml.is_symlink():
        raise ProjectAuthorizationError(
            "工程缺少有效的 lab.toml 配置文件。",
            code="PROJECT_NOT_AUTHORIZED",
        )
    try:
        data = tomllib.loads(lab_toml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProjectAuthorizationError(
            f"工程 lab.toml 无法解析：{exc}",
            code="PROJECT_NOT_AUTHORIZED",
        ) from exc

    project_sec = data.get("project")
    name = str(project_sec.get("name") or ws.name) if isinstance(project_sec, Mapping) else ws.name
    paths = validate_project_paths(ws, data.get("paths"))
    limits = validate_limits_config(data.get("limits"))
    return ExecutionPolicy(
        workspace=ws,
        project_name=name,
        project_dir=project_dir,
        runtime_dir=project_dir / ".runtime",
        paths=paths,
        limits=limits,
    )


def _resolve_candidate_in_workspace(workspace: Path, raw_path: Path | str) -> tuple[Path, Path]:
    """构造相对于工作区的未解链候选路径，并检查原始符号链接与父级穿越。"""
    raw_text = str(raw_path).strip()
    if not raw_text:
        raise BoundaryViolationError("路径参数不能为空。", code="INVALID_PATH")
    raw = Path(raw_text).expanduser()
    joined = raw if raw.is_absolute() else (workspace / raw)
    lexical = Path(os.path.normpath(str(joined)))
    return (joined, lexical)


def _assert_no_symlink_in_path(workspace: Path, raw_joined: Path, boundary_root: Path) -> None:
    """检查候选路径本身及其工作区内祖先是否包含指向边界外的符号链接。"""
    if raw_joined.is_symlink():
        target = raw_joined.resolve(strict=False)
        if not _is_within_path(boundary_root, target):
            raise BoundaryViolationError(
                f"拒绝符号链接越界访问：{redact_external_path(raw_joined, workspace)}",
                code="SYMLINK_ESCAPE_REJECTED",
                details={"target": redact_external_path(raw_joined, workspace)},
            )
    if _is_within_path(workspace, Path(os.path.normpath(str(raw_joined)))):
        _check_no_symlink_escape(workspace, Path(os.path.normpath(str(raw_joined))), boundary_root)


def _check_restricted_in_workspace(workspace: Path, resolved: Path) -> None:
    """拒绝指向工程内 .runtime、.git、.emberprobe 或 .agents 的访问。"""
    rel_parts = Path(os.path.relpath(str(resolved), str(workspace))).parts
    if _has_restricted_segment(rel_parts):
        raise BoundaryViolationError(
            f"拒绝访问工程受限目录：{redact_external_path(resolved, workspace)}",
            code="RESTRICTED_PATH_REJECTED",
            details={"target": redact_external_path(resolved, workspace)},
        )


def validate_project_file_path(
    policy: ExecutionPolicy,
    file_path: Path | str,
    *,
    allow_missing: bool = False,
) -> Path:
    """校验文件路径严格归属当前授权工程、无符号链接逃逸且不触及受限目录。"""
    joined, lexical = _resolve_candidate_in_workspace(policy.workspace, file_path)
    _assert_no_symlink_in_path(policy.workspace, joined, policy.workspace)
    resolved = lexical.resolve(strict=False)
    if not _is_within_path(policy.workspace, resolved):
        raise BoundaryViolationError(
            f"拒绝越界文件访问：{redact_external_path(file_path, policy.workspace)}",
            code="PATH_OUTSIDE_WORKSPACE",
            details={"target": redact_external_path(file_path, policy.workspace)},
        )
    _check_restricted_in_workspace(policy.workspace, resolved)
    if not allow_missing and not resolved.exists():
        raise BoundaryViolationError(
            f"目标文件不存在：{redact_external_path(resolved, policy.workspace)}",
            code="FILE_NOT_FOUND",
        )
    return resolved


def validate_script_path(policy: ExecutionPolicy, script_path: Path | str) -> Path:
    """校验待执行脚本归属当前工程受控脚本目录、无越界符号链接且体积合法。"""
    joined, lexical = _resolve_candidate_in_workspace(policy.workspace, script_path)
    _assert_no_symlink_in_path(policy.workspace, joined, policy.workspace)
    resolved = lexical.resolve(strict=False)
    redacted_target = redact_external_path(script_path, policy.workspace)

    if not _is_within_path(policy.workspace, resolved):
        raise BoundaryViolationError(
            f"拒绝执行工程外脚本：{redacted_target}",
            code="SCRIPT_OUTSIDE_WORKSPACE",
            details={"target": redacted_target},
        )
    _check_restricted_in_workspace(policy.workspace, resolved)

    in_allowed_root = any(
        _is_within_path(root, resolved) and resolved != root
        for root in policy.paths.allowed_script_roots
    )
    if not in_allowed_root:
        raise BoundaryViolationError(
            f"拒绝执行受控脚本目录之外的文件：{redacted_target}",
            code="SCRIPT_OUTSIDE_ALLOWED_DIR",
            details={"target": redacted_target},
        )

    for root in policy.paths.allowed_script_roots:
        if _is_within_path(root, lexical):
            _assert_no_symlink_in_path(policy.workspace, joined, root)

    if not resolved.exists() or not resolved.is_file():
        raise BoundaryViolationError(
            f"目标脚本不存在或不是普通文件：{redacted_target}",
            code="SCRIPT_INVALID_TARGET",
            details={"target": redacted_target},
        )
    if resolved.suffix.lower() not in ALLOWED_SCRIPT_SUFFIXES:
        raise BoundaryViolationError(
            f"仅允许执行 .py 脚本文件：{redacted_target}",
            code="SCRIPT_INVALID_TARGET",
            details={"target": redacted_target},
        )
    size = resolved.stat().st_size
    if size > policy.limits.max_script_bytes:
        raise ResourceLimitError(
            f"脚本体积 {size} 字节超出上限 "
            f"{policy.limits.max_script_bytes} 字节：{redacted_target}",
            code="RESOURCE_LIMIT_EXCEEDED",
            details={
                "limit_name": "max_script_bytes",
                "observed": size,
                "limit": policy.limits.max_script_bytes,
                "target": redacted_target,
            },
        )
    return resolved


def validate_artifact_path(
    policy: ExecutionPolicy,
    artifact_path: Path | str,
    *,
    must_exist: bool = False,
) -> Path:
    """校验产物路径严格位于当前工程 runs_dir 内、无符号链接逃逸且不触及受限目录。"""
    raw_text = str(artifact_path).strip()
    if not raw_text:
        raise BoundaryViolationError("产物路径不能为空。", code="ARTIFACT_OUTSIDE_RUNS_DIR")
    raw = Path(raw_text).expanduser()
    if raw.is_absolute():
        joined = raw
    else:
        rel_ws = policy.workspace / raw
        joined = (
            rel_ws
            if _is_within_path(policy.paths.runs_dir, Path(os.path.normpath(str(rel_ws))))
            else (policy.paths.runs_dir / raw)
        )
    lexical = Path(os.path.normpath(str(joined)))
    redacted_target = redact_external_path(artifact_path, policy.workspace)

    _assert_no_symlink_in_path(policy.workspace, joined, policy.paths.runs_dir)
    resolved = lexical.resolve(strict=False)
    if not _is_within_path(policy.workspace, resolved):
        raise BoundaryViolationError(
            f"拒绝越界产物路径：{redacted_target}",
            code="ARTIFACT_OUTSIDE_RUNS_DIR",
            details={"target": redacted_target},
        )
    _check_restricted_in_workspace(policy.workspace, resolved)
    if not _is_within_path(policy.paths.runs_dir, resolved) or resolved == policy.paths.runs_dir:
        raise BoundaryViolationError(
            f"产物路径必须位于当前工程 runs 目录内：{redacted_target}",
            code="ARTIFACT_OUTSIDE_RUNS_DIR",
            details={"target": redacted_target},
        )
    if must_exist and not resolved.is_file():
        raise BoundaryViolationError(
            f"指定产物文件不存在：{redacted_target}",
            code="ARTIFACT_NOT_FOUND",
            details={"target": redacted_target},
        )
    return resolved


class SanitizedAuditLogger:
    """线程安全的单工程脱敏 JSONL 审计日志记录器（权限收紧且容量有界）。"""

    def __init__(
        self,
        *,
        runtime_dir: Path,
        workspace: Path,
        backend_id: str,
        project_name: str,
        extra_secrets: Sequence[str] = (),
        max_bytes: int = DEFAULT_AUDIT_MAX_BYTES,
        max_events: int = DEFAULT_AUDIT_MAX_EVENTS,
    ) -> None:
        self._path = runtime_dir / AUDIT_LOG_FILENAME
        self._workspace = workspace.expanduser().resolve()
        self._backend_id = backend_id
        self._project_name = project_name
        self._extra_secrets = tuple(s for s in extra_secrets if isinstance(s, str) and len(s) >= 6)
        self._max_bytes = max_bytes
        self._max_events = max_events
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """返回审计日志文件路径。"""
        return self._path

    def _trim_if_oversized_unlocked(self) -> None:
        """当审计日志超出容量预算时仅保留最近半数记录，避免日志无限膨胀。"""
        if not self._path.is_file() or self._path.is_symlink():
            return
        if self._path.stat().st_size <= self._max_bytes:
            return
        lines = self._path.read_text(encoding="utf-8", errors="replace").splitlines()
        keep = lines[-(self._max_events // 2) :]
        self._path.write_text("\n".join(keep) + "\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(self._path, 0o600)

    def record(
        self,
        event_type: str,
        *,
        outcome: AuditOutcome,
        code: str,
        target: str = "",
        summary: str = "",
        details: Mapping[str, object] | None = None,
    ) -> AuditEvent:
        """记录一条经脱敏处理的审计事件并原子追加到工程 audit.jsonl。"""
        safe_target = redact_text(
            target,
            extra_secrets=self._extra_secrets,
            workspace=self._workspace,
        )
        safe_summary = redact_text(
            summary,
            extra_secrets=self._extra_secrets,
            workspace=self._workspace,
        )
        safe_details = redact_mapping(
            details or {},
            extra_secrets=self._extra_secrets,
            workspace=self._workspace,
        )
        event = AuditEvent(
            timestamp=_utc_now_iso(),
            event_type=event_type,
            outcome=outcome,
            code=code,
            backend_id=self._backend_id,
            project_name=self._project_name,
            target=safe_target,
            summary=safe_summary,
            details=safe_details,
        )
        line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        with self._lock:
            if self._path.is_symlink():
                return event
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line)
            if os.name != "nt":
                os.chmod(self._path, 0o600)
            self._trim_if_oversized_unlocked()
        return event

    def read_recent(self, *, limit: int = 100) -> list[dict[str, object]]:
        """读取最近 limit 条脱敏审计事件。"""
        with self._lock:
            return [ev.to_dict() for ev in _read_audit_file(self._path, limit=limit)]


def _parse_audit_line(line: str) -> AuditEvent | None:
    """解析单行 JSONL 审计记录，损坏行安全跳过。"""
    if not line.strip():
        return None
    try:
        raw = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    raw_outcome = str(raw.get("outcome") or "lifecycle")
    outcome: AuditOutcome = (
        raw_outcome if raw_outcome in ("allowed", "rejected", "error", "lifecycle") else "lifecycle"
    )
    raw_details = raw.get("details")
    return AuditEvent(
        timestamp=str(raw.get("timestamp") or ""),
        event_type=str(raw.get("event_type") or ""),
        outcome=outcome,
        code=str(raw.get("code") or ""),
        backend_id=str(raw.get("backend_id") or ""),
        project_name=str(raw.get("project_name") or ""),
        target=str(raw.get("target") or ""),
        summary=str(raw.get("summary") or ""),
        details=dict(raw_details) if isinstance(raw_details, dict) else {},
    )


def _read_audit_file(path: Path, *, limit: int = 100) -> tuple[AuditEvent, ...]:
    """从工程 audit.jsonl 读取最近 limit 条有效记录。"""
    if limit <= 0 or not path.is_file() or path.is_symlink():
        return ()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    events = [ev for line in lines[-limit:] if (ev := _parse_audit_line(line)) is not None]
    return tuple(events)


def read_audit_events(workspace: Path | str, *, limit: int = 100) -> tuple[AuditEvent, ...]:
    """只读加载指定授权工程的脱敏审计事件记录。"""
    policy = load_execution_policy(workspace)
    return _read_audit_file(policy.runtime_dir / AUDIT_LOG_FILENAME, limit=limit)


def _resolve_optional_root(raw: str) -> Path | None:
    """安全解析单个只读系统根目录，不可解析时返回 None。"""
    if not raw:
        return None
    with contextlib.suppress(OSError):
        return Path(raw).expanduser().resolve()
    return None


def _platform_readonly_candidates() -> list[str]:
    """按操作系统收集只读系统库与运行时路径列表。"""
    if os.name == "nt":
        return [
            val
            for var in ("SYSTEMROOT", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)")
            if (val := os.environ.get(var))
        ]
    return [
        "/usr",
        "/lib",
        "/lib64",
        "/etc/localtime",
        "/etc/ssl",
        "/etc/ca-certificates",
        "/etc/fonts",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/var/cache/fontconfig",
        "/proc/self",
        "/proc/cpuinfo",
        "/proc/meminfo",
        "/dev/null",
        "/dev/urandom",
        "/dev/zero",
    ]


def _collect_readonly_system_roots() -> tuple[Path, ...]:
    """收集 Python 解释器与操作系统只读系统库根目录，用于运行期文件守卫放行标准库加载。"""
    candidates: list[str] = [
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        *sys.path,
        *_platform_readonly_candidates(),
    ]
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        resolved = _resolve_optional_root(raw)
        if resolved is None:
            continue
        key = _norm_key(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return tuple(roots)


def _coerce_audit_path(raw: object) -> Path | None:
    """将审计事件中的路径参数转换为 Path；文件描述符整数返回 None 表示跳过路径检查。"""
    if raw is None or isinstance(raw, int):
        return None
    if isinstance(raw, bytes):
        text = os.fsdecode(raw)
    elif isinstance(raw, (str, os.PathLike)):
        text = os.fspath(raw)
    else:
        return None
    if not text or text.startswith(("<", ":")):
        return None
    return Path(text)


def _is_protected_runtime_target(resolved: Path, runtime_dir: Path) -> bool:
    """判断路径是否指向工程受保护的凭据、连接、审计或锁文件。"""
    name = resolved.name.lower()
    if name in PROTECTED_RUNTIME_FILES:
        return True
    if name.endswith(".json") and name.startswith(PROTECTED_RUNTIME_PREFIXES):
        return True
    if _is_within_path(runtime_dir, resolved):
        rel = Path(os.path.relpath(str(resolved), str(runtime_dir))).parts
        if rel and rel[0].lower() == "tasks":
            return True
    return False


def _is_write_open(mode: object, flags: object) -> bool:
    """依据 open 审计事件的 mode 与 flags 判断是否为写入操作。"""
    if isinstance(mode, str) and any(ch in mode for ch in _WRITE_OPEN_MODES):
        return True
    if _is_strict_int(flags):
        write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        return bool(int(flags) & write_mask)
    return False


class _WorkspaceAuditGuard:
    """基于 PEP 578 sys.addaudithook 的工程文件边界运行期守卫。"""

    def __init__(
        self,
        workspace: Path,
        runtime_dir: Path,
        *,
        allow_parent_probe_pid: int | None = None,
    ) -> None:
        self._workspace = workspace.expanduser().resolve()
        self._runtime_dir = runtime_dir.expanduser().resolve()
        self._allow_parent_probe_pid = (
            allow_parent_probe_pid
            if allow_parent_probe_pid is not None and allow_parent_probe_pid > 0
            else None
        )
        self._allowed_runtime_rw = tuple(
            (self._runtime_dir / sub).resolve()
            for sub in (
                "jupyter_runtime",
                "jupyter_data",
                "jupyter_config",
                "ipython",
                "matplotlib",
                "xdg_cache",
                "xdg_config",
                "xdg_data",
                "tmp",
            )
        )
        self._readonly_roots = _collect_readonly_system_roots()

    def _resolve_target(self, raw_path: Path) -> Path:
        """按当前工作目录解析目标绝对路径。"""
        expanded = raw_path.expanduser()
        joined = expanded if expanded.is_absolute() else (Path.cwd() / expanded)
        return joined.resolve(strict=False)

    def _deny(self, raw_path: Path, action: str) -> None:
        """抛出脱敏的越界权限异常，不暴露工作区外目录结构。"""
        safe = redact_external_path(raw_path, self._workspace)
        raise PermissionError(f"越界文件{action}被拒绝（已脱敏）：{safe}")

    def _check_access(self, raw_obj: object, *, is_write: bool) -> None:
        """校验单个文件路径是否落在工程授权范围或允许的只读系统库范围内。"""
        raw_path = _coerce_audit_path(raw_obj)
        if raw_path is None:
            return
        resolved = self._resolve_target(raw_path)

        if _is_protected_runtime_target(resolved, self._runtime_dir):
            self._deny(raw_path, "访问")

        if _is_within_path(self._workspace, resolved):
            self._check_inside_workspace(raw_path, resolved, is_write=is_write)
            return

        if is_write:
            self._deny(raw_path, "写入")
        if any(_is_within_path(root, resolved) for root in self._readonly_roots):
            return
        self._deny(raw_path, "读取")

    def _check_inside_workspace(self, raw_path: Path, resolved: Path, *, is_write: bool) -> None:
        """校验工程内部路径访问：放行正常工程目录与隔离缓存，拦截受限目录。"""
        rel_parts = Path(os.path.relpath(str(resolved), str(self._workspace))).parts
        if not _has_restricted_segment(rel_parts):
            return
        if any(_is_within_path(sub, resolved) for sub in self._allowed_runtime_rw):
            return
        self._deny(raw_path, "写入" if is_write else "读取")

    def _check_os_kill(self, args: tuple[Any, ...]) -> None:
        """拦截跨进程与进程组信号发送，仅允许任务工作进程对自身父进程执行信号 0 存活探测。"""
        if len(args) >= 2:
            pid, sig = args[0], args[1]
            is_parent_probe = (
                self._allow_parent_probe_pid is not None
                and _is_strict_int(pid)
                and _is_strict_int(sig)
                and int(pid) == self._allow_parent_probe_pid
                and int(sig) == 0
            )
            if is_parent_probe:
                return
        raise PermissionError("禁止在受控工程执行环境内向其他进程发送信号：os.kill")

    def handle_event(self, event: str, args: tuple[Any, ...]) -> None:
        """PEP 578 审计回调入口：拦截进程创建、跨进程信号、高危 ctypes 调用与越界文件操作。"""
        if event in _BLOCKED_EXEC_AUDIT_EVENTS:
            raise PermissionError(f"禁止在受控工程执行环境内调用高风险操作：{event}")
        if event == "os.kill":
            self._check_os_kill(args)
            return
        if event == "import" and args and str(args[0]) in _BLOCKED_IMPORT_MODULES:
            raise PermissionError(f"禁止在受控工程执行环境内导入底层进程模块：{args[0]}")
        if event == "open" and len(args) >= 3:
            self._check_access(args[0], is_write=_is_write_open(args[1], args[2]))
            return
        if event == "os.chdir" and args:
            self._check_access(args[0], is_write=True)
            return
        if event in _READ_AUDIT_EVENTS and args:
            self._check_access(args[0], is_write=False)
            return
        if event in _WRITE_PATH_AUDIT_EVENTS and args:
            self._check_access(args[0], is_write=True)
            return
        if event in _PAIR_WRITE_AUDIT_EVENTS and len(args) >= 2:
            src_write = event in ("os.rename", "os.replace", "shutil.move")
            self._check_access(args[0], is_write=src_write)
            self._check_access(args[1], is_write=True)


def _make_blocked_exec_stub(label: str) -> Any:
    """构造拒绝调用的底层进程派生替代函数，统一抛出 PermissionError。"""

    def _blocked(*_args: object, **_kwargs: object) -> Any:
        raise PermissionError(f"禁止在受控工程执行环境内调用底层进程派生接口：{label}")

    return _blocked


def _scrub_subprocess_aliases() -> None:
    """清理已加载 subprocess 模块中缓存的 _fork_exec 与底层进程派生别名。"""
    subproc_mod = sys.modules.get("subprocess")
    if subproc_mod is None:
        return
    deny_fork = _make_blocked_exec_stub("subprocess._fork_exec")
    for attr_name, attr_val in list(vars(subproc_mod).items()):
        mod_name = getattr(attr_val, "__module__", "")
        fn_name = getattr(attr_val, "__name__", "")
        is_lowlevel = (
            attr_name in ("_fork_exec", "_posixsubprocess")
            or mod_name == "_posixsubprocess"
            or fn_name == "fork_exec"
        )
        if is_lowlevel:
            setattr(subproc_mod, attr_name, deny_fork)


def _scrub_winapi_create_process() -> None:
    """在 Windows 下将已加载 _winapi.CreateProcess 替换为拒绝函数。"""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import _winapi

        _winapi.CreateProcess = _make_blocked_exec_stub("_winapi.CreateProcess")  # type: ignore[attr-defined]


def _prewarm_windows_runtime_ctypes() -> None:
    """在 Windows 启用 ctypes.* 审计拦截前预解析内核轮询与父进程探活所需的 kernel32 符号。"""
    if sys.platform != "win32":
        return
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    for sym in (
        "WaitForMultipleObjects",
        "ResetEvent",
        "OpenProcess",
        "GetExitCodeProcess",
        "CloseHandle",
    ):
        with contextlib.suppress(AttributeError):
            getattr(kernel32, sym)


def _scrub_lowlevel_process_modules() -> None:
    """移除已缓存的 _posixsubprocess 句柄并封堵 subprocess._fork_exec 与 _winapi.CreateProcess。"""
    sys.modules.pop("_posixsubprocess", None)
    _scrub_subprocess_aliases()
    _scrub_winapi_create_process()


def install_workspace_audit_guard(
    workspace: Path,
    runtime_dir: Path,
    *,
    allow_parent_probe_pid: int | None = None,
) -> None:
    """预加载基础 ctypes 后安装不可移除的工程文件、进程派生、信号与原生调用审计钩子。"""
    with contextlib.suppress(Exception):
        import ctypes  # noqa: F401

        _prewarm_windows_runtime_ctypes()
    _scrub_lowlevel_process_modules()
    guard = _WorkspaceAuditGuard(
        workspace,
        runtime_dir,
        allow_parent_probe_pid=allow_parent_probe_pid,
    )
    sys.addaudithook(guard.handle_event)


def _read_current_vmsize_bytes() -> int:
    """在 Linux 下读取当前进程已映射虚拟地址空间大小，供 RLIMIT_AS 增量上限基准使用。"""
    status_file = Path("/proc/self/status")
    if not status_file.is_file():
        return 0
    try:
        lines = status_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for line in lines:
        if line.startswith("VmSize:"):
            parts = line.split()
            return int(parts[1]) * 1024 if len(parts) >= 2 and parts[1].isdigit() else 0
    return 0


_ACTIVE_WINDOWS_JOBS: list[Any] = []


def apply_process_resource_limits(limits: ExecutionLimits) -> dict[str, object]:
    """在当前子进程内施加配置的系统级内存与 CPU 时间上限，并如实返回生效状态。"""
    status: dict[str, object] = {
        "platform": sys.platform,
        "memory_limit_mb": limits.max_memory_mb,
        "memory_enforced": False,
        "cpu_limit_s": limits.max_cpu_time_s,
        "cpu_enforced": False,
        "mechanism": "none",
    }
    if os.name == "nt":
        job, enforced = apply_windows_job_memory_limit(None, limits.max_memory_mb)
        if enforced and job is not None:
            _ACTIVE_WINDOWS_JOBS.append(job)
            status["memory_enforced"] = True
            status["mechanism"] = "windows_job_object"
        return status

    import resource

    applied: list[str] = []
    if limits.max_memory_mb is not None:
        base_vm = _read_current_vmsize_bytes()
        limit_bytes = base_vm + int(limits.max_memory_mb) * 1024 * 1024
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        effective = limit_bytes if hard == resource.RLIM_INFINITY else min(limit_bytes, hard)
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_AS, (effective, effective))
            status["memory_enforced"] = True
            applied.append("RLIMIT_AS")
    if limits.max_cpu_time_s is not None:
        cpu_s = int(limits.max_cpu_time_s)
        _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        effective = cpu_s if hard == resource.RLIM_INFINITY else min(cpu_s, hard)
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_CPU, (effective, effective))
            status["cpu_enforced"] = True
            applied.append("RLIMIT_CPU")
    status["mechanism"] = "+".join(applied) if applied else "none"
    return status


def _configure_win32_job_api(kernel32: Any) -> None:
    """为 64 位 Windows 配置 Job Object 相关 Win32 API 的精确参数与返回句柄类型。"""
    import ctypes
    from ctypes import wintypes

    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        wintypes.INT,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL


def apply_windows_job_memory_limit(
    pid: int | None,
    max_memory_mb: int | None,
) -> tuple[Any | None, bool]:
    """在 Windows 下通过 Job Object 施加进程提交内存上限，返回 (句柄, 是否生效)。"""
    if os.name != "nt" or max_memory_mb is None:
        return (None, False)
    if pid is not None and pid <= 0:
        return (None, False)
    import ctypes
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _BASIC_LIMIT_INFO(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT_INFO(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT_INFO),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    _configure_win32_job_api(kernel32)
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return (None, False)

    info = _EXTENDED_LIMIT_INFO()
    info.BasicLimitInformation.LimitFlags = 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.ProcessMemoryLimit = int(max_memory_mb) * 1024 * 1024
    ok_set = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    need_close_proc = pid is not None
    proc_handle = (
        kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if pid is not None
        else kernel32.GetCurrentProcess()
    )
    if not ok_set or not proc_handle:
        err_code = ctypes.get_last_error()
        print(f"[emberlab] Win32 Job Object 配置失败（err={err_code}）", file=sys.stderr)
        if need_close_proc and proc_handle:
            kernel32.CloseHandle(proc_handle)
        kernel32.CloseHandle(job)
        return (None, False)
    try:
        assigned = bool(kernel32.AssignProcessToJobObject(job, proc_handle))
    finally:
        if need_close_proc:
            kernel32.CloseHandle(proc_handle)
    if not assigned:
        err_code = ctypes.get_last_error()
        print(f"[emberlab] Win32 AssignProcessToJobObject 失败（err={err_code}）", file=sys.stderr)
        kernel32.CloseHandle(job)
        return (None, False)
    return (job, True)


def create_windows_kill_on_close_job(pid: int) -> Any | None:
    """在 Windows 下为子进程绑定 KILL_ON_JOB_CLOSE Job，后端意外退出时自动终止子进程。"""
    if os.name != "nt" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _BASIC_LIMIT_INFO(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT_INFO(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT_INFO),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    _configure_win32_job_api(kernel32)
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _EXTENDED_LIMIT_INFO()
    info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok_set = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    proc_handle = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
    if not ok_set or not proc_handle:
        if proc_handle:
            kernel32.CloseHandle(proc_handle)
        kernel32.CloseHandle(job)
        return None
    try:
        assigned = bool(kernel32.AssignProcessToJobObject(job, proc_handle))
    finally:
        kernel32.CloseHandle(proc_handle)
    if not assigned:
        kernel32.CloseHandle(job)
        return None
    return job
