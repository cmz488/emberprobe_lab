"""脚本与临时片段提交、不可变运行快照固化及离线只读查询（T15 / A4 / A6 / A7）。"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shutil
import tempfile
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
import pyarrow.parquet as pq

from emberlab._run_runtime import CUSTOM_RESULT_FILENAME, FIGURE_META_FILENAME
from emberlab.data import RecordedDataset, load_recording
from emberlab.doctor import REQUIRED_DEPENDENCIES
from emberlab.kernel_backend import (
    DEFAULT_EXECUTE_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    BackendOperationError,
    KernelExecutionError,
    ProjectAuthorizationError,
    _request_backend,
    _require_live_record,
    canonical_workspace_path,
    runtime_dir_path,
    start_backend,
    validate_authorized_project,
)
from emberlab.project import PROJECT_DIR_NAME
from emberlab.window import DataStream

RUN_RECORD_SCHEMA_VERSION = 1
INTEGRITY_MANIFEST_FILENAME = "integrity.json"
MAX_SCRIPT_BYTES = 2 * 1024 * 1024
MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

RunMode = Literal["snippet", "script"]
RunStatus = Literal["running", "completed", "failed", "interrupted", "timeout"]

PARQUET_SCHEMA = pa.schema(
    [
        ("batch_seq", pa.int64()),
        ("channel_id", pa.string()),
        ("timestamp", pa.float64()),
        ("value_float", pa.float64()),
        ("value_raw_json", pa.string()),
        ("value_type", pa.string()),
        ("unit", pa.string()),
        ("valid", pa.bool_()),
        ("missing", pa.bool_()),
        ("host_received_at", pa.float64()),
        ("probe_read_at", pa.float64()),
    ]
)


class RunPreparationFailedError(RuntimeError):
    """运行目录分配后快照准备失败，但已成功落盘可追溯 failed 运行记录时抛出。"""

    def __init__(self, message: str, *, solidified_result: SolidifiedRunResult) -> None:
        super().__init__(message)
        self.solidified_result = solidified_result


def _is_path_within(path: Path, root: Path) -> bool:
    """跨平台判断已解析路径是否位于根目录内（Windows 下忽略大小写）。"""
    norm_path = Path(os.path.normcase(str(path.resolve())))
    norm_root = Path(os.path.normcase(str(root.resolve())))
    return norm_path.is_relative_to(norm_root)


def _resolve_safe_run_subpath(
    run_dir: Path,
    rel_path: str,
    label: str,
    *,
    require_exists: bool = False,
) -> Path:
    """校验运行目录内相对产物路径不越界且不含符号链接，返回解析后的安全路径。"""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError(f"运行记录路径为空（{label}）。")
    cleaned = rel_path.strip()
    if cleaned.startswith(("/", "\\")) or ":" in cleaned or Path(cleaned).is_absolute():
        raise ValueError(f"运行记录路径禁止绝对路径或盘符（{label}）：{rel_path!r}")

    parts = Path(cleaned.replace("\\", "/")).parts
    if not parts or any(part in ("..", ".", "") for part in parts):
        raise ValueError(f"运行记录路径包含非法相对段（{label}）：{rel_path!r}")

    run_root = run_dir.resolve()
    current = run_root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"运行记录路径禁止符号链接（{label}）：{rel_path!r}")

    resolved = current.resolve()
    if not _is_path_within(resolved, run_root) or resolved == run_root:
        raise ValueError(f"运行记录路径越界（{label}）：{rel_path!r}")
    if require_exists and not resolved.is_file():
        raise ValueError(f"运行记录产物文件不存在（{label}）：{rel_path!r}")
    return resolved


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _sha256_bytes(data: bytes) -> str:
    """计算字节序列的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    """流式计算文件的 SHA-256 十六进制摘要。"""
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """通过同目录临时文件原子写入并替换目标文件。"""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _atomic_write_json(path: Path, payload: object) -> str:
    """将对象编码为严格 UTF-8 JSON 并原子落盘，返回文件内容 SHA-256。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    encoded = text.encode("utf-8")
    _atomic_write_bytes(path, encoded)
    return _sha256_bytes(encoded)


def _emberlab_version() -> str:
    """读取当前运行环境已安装的 emberprobe-lab 版本号。"""
    try:
        return importlib.metadata.version("emberprobe-lab")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


@dataclass(frozen=True)
class CodeSnapshotInfo:
    """提交代码内容的不可变快照描述。"""

    mode: RunMode
    source_path: str | None
    snapshot_file: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "mode": self.mode,
            "source_path": self.source_path,
            "snapshot_file": self.snapshot_file,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class ConfigSnapshotInfo:
    """提交配置与工程 TOML 文件快照描述。"""

    user_config: dict[str, object]
    config_file: str
    config_sha256: str
    lab_toml_snapshot: str
    lab_toml_sha256: str
    channels_toml_snapshot: str
    channels_toml_sha256: str
    experiment_toml_snapshot: str | None = None
    experiment_toml_sha256: str | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "user_config": dict(self.user_config),
            "config_file": self.config_file,
            "config_sha256": self.config_sha256,
            "lab_toml_snapshot": self.lab_toml_snapshot,
            "lab_toml_sha256": self.lab_toml_sha256,
            "channels_toml_snapshot": self.channels_toml_snapshot,
            "channels_toml_sha256": self.channels_toml_sha256,
            "experiment_toml_snapshot": self.experiment_toml_snapshot,
            "experiment_toml_sha256": self.experiment_toml_sha256,
        }


@dataclass(frozen=True)
class DependencySnapshotInfo:
    """提交时刻运行环境与依赖锁文件版本快照描述。"""

    snapshot_file: str
    sha256: str
    python_version: str
    platform: str
    emberprobe_lab_version: str
    core_packages: dict[str, str | None]
    installed_package_count: int
    lockfile_snapshot: str | None = None
    lockfile_sha256: str | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "snapshot_file": self.snapshot_file,
            "sha256": self.sha256,
            "python_version": self.python_version,
            "platform": self.platform,
            "emberprobe_lab_version": self.emberprobe_lab_version,
            "core_packages": dict(self.core_packages),
            "installed_package_count": self.installed_package_count,
            "lockfile_snapshot": self.lockfile_snapshot,
            "lockfile_sha256": self.lockfile_sha256,
        }


@dataclass(frozen=True)
class InputSnapshotInfo:
    """录制数据输入的固化副本、Parquet 数值存档及会话边界描述。"""

    present: bool
    manifest_file: str | None = None
    recording_file: str | None = None
    parquet_file: str | None = None
    recording_sha256: str | None = None
    parquet_sha256: str | None = None
    dataset_id: str | None = None
    source_ref: str | None = None
    session_id: str | None = None
    firmware: str | None = None
    clock_source: str | None = None
    time_unit: str | None = None
    channels: tuple[str, ...] = ()
    time_range: tuple[float, float] | None = None
    sample_count: int = 0
    valid_count: int = 0
    missing_count: int = 0
    boundaries: tuple[dict[str, object], ...] = ()
    selection: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "present": self.present,
            "manifest_file": self.manifest_file,
            "recording_file": self.recording_file,
            "parquet_file": self.parquet_file,
            "recording_sha256": self.recording_sha256,
            "parquet_sha256": self.parquet_sha256,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "channels": list(self.channels),
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "boundaries": list(self.boundaries),
            "selection": dict(self.selection),
        }


@dataclass(frozen=True)
class FigureArtifact:
    """单张固化静态图表产物的路径与校验信息。"""

    path: str
    sha256: str
    size_bytes: int
    title: str | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "title": self.title,
        }


@dataclass(frozen=True)
class RunEvent:
    """运行生命周期时间戳事件条目。"""

    timestamp: str
    kind: str
    message: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "message": self.message,
        }


@dataclass(frozen=True)
class RunSummary:
    """用于列表展示的轻量级固化运行摘要。"""

    run_id: str
    execution_id: str | None
    mode: RunMode
    status: RunStatus
    experiment_name: str
    source_path: str | None
    code_sha256: str
    dataset_id: str | None
    created_at: str
    finished_at: str | None
    duration_ms: float | None
    has_error: bool
    summary: str
    parent_run_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "run_id": self.run_id,
            "parent_run_id": self.parent_run_id,
            "execution_id": self.execution_id,
            "mode": self.mode,
            "status": self.status,
            "experiment_name": self.experiment_name,
            "source_path": self.source_path,
            "code_sha256": self.code_sha256,
            "dataset_id": self.dataset_id,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "has_error": self.has_error,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class SolidifiedRunResult:
    """单次脚本或临时代码固化运行的完整可追溯记录。"""

    schema_version: int
    run_id: str
    execution_id: str | None
    mode: RunMode
    status: RunStatus
    workspace: Path
    project_name: str
    experiment_name: str
    run_dir: Path
    backend_id: str
    kernel_id: str
    kernel_generation: int
    execution_count: int | None
    created_at: str
    started_at: str
    finished_at: str | None
    duration_ms: float | None
    stdout: str
    stderr: str
    result_text: str | None
    custom_result: dict[str, object] | None
    error: KernelExecutionError | None
    truncated: bool
    code: CodeSnapshotInfo
    config: ConfigSnapshotInfo
    dependencies: DependencySnapshotInfo
    input: InputSnapshotInfo
    figures: tuple[FigureArtifact, ...]
    events: tuple[RunEvent, ...]
    summary: str
    parent_run_id: str | None = None
    replay_metadata: dict[str, object] | None = None

    def read_code_snapshot(self) -> str:
        """只读读取本次运行固化的代码副本内容（绝不执行代码并校验路径边界）。"""
        target = _resolve_safe_run_subpath(
            self.run_dir,
            self.code.snapshot_file,
            "code.snapshot_file",
            require_exists=True,
        )
        return target.read_text(encoding="utf-8")

    def read_dependencies(self) -> dict[str, object]:
        """只读读取本次运行固化的完整依赖版本清单（校验路径边界）。"""
        target = _resolve_safe_run_subpath(
            self.run_dir,
            self.dependencies.snapshot_file,
            "dependencies.snapshot_file",
            require_exists=True,
        )
        return json.loads(target.read_text(encoding="utf-8"))

    def read_input_manifest(self) -> dict[str, object] | None:
        """只读读取本次运行固化的输入数据清单，无输入时返回 None（校验路径边界）。"""
        if not self.input.present or not self.input.manifest_file:
            return None
        target = _resolve_safe_run_subpath(
            self.run_dir,
            self.input.manifest_file,
            "input.manifest_file",
            require_exists=True,
        )
        return json.loads(target.read_text(encoding="utf-8"))

    def to_dict(self) -> dict[str, object]:
        """转换为严格可 JSON 序列化的完整运行字典。"""
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "parent_run_id": self.parent_run_id,
            "execution_id": self.execution_id,
            "mode": self.mode,
            "status": self.status,
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "experiment_name": self.experiment_name,
            "run_dir": str(self.run_dir),
            "backend_id": self.backend_id,
            "kernel_id": self.kernel_id,
            "kernel_generation": self.kernel_generation,
            "execution_count": self.execution_count,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "result_text": self.result_text,
            "custom_result": dict(self.custom_result) if self.custom_result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
            "truncated": self.truncated,
            "code": self.code.to_dict(),
            "config": self.config.to_dict(),
            "dependencies": self.dependencies.to_dict(),
            "input": self.input.to_dict(),
            "figures": [item.to_dict() for item in self.figures],
            "events": [ev.to_dict() for ev in self.events],
            "replay": (
                dict(self.replay_metadata) if self.replay_metadata is not None else None
            ),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ValidatedSubmission:
    """校验完成且已抓取提交时刻代码与输入字节的待执行提交单。"""

    workspace: Path
    project_name: str
    runs_dir: Path
    mode: RunMode
    experiment_name: str
    code_text: str
    code_bytes: bytes
    source_rel_path: str | None
    script_abs_path: Path | None
    experiment_toml_path: Path | None
    user_config: dict[str, object]
    selection: dict[str, object]
    input_source_path: Path | None
    input_raw_bytes: bytes | None
    input_dataset: RecordedDataset | None


@dataclass(frozen=True)
class PreparedRun:
    """已在磁盘完成执行前快照固化的运行句柄。"""

    run_id: str
    run_dir: Path
    workspace: Path
    project_name: str
    experiment_name: str
    mode: RunMode
    code_text: str
    script_abs_path: Path | None
    backend_id: str
    kernel_id: str
    kernel_generation: int
    created_at: str
    started_at: str
    code_info: CodeSnapshotInfo
    config_info: ConfigSnapshotInfo
    dep_info: DependencySnapshotInfo
    input_info: InputSnapshotInfo
    events: tuple[RunEvent, ...]
    parent_run_id: str | None = None
    replay_metadata: dict[str, object] | None = None


def validate_run_id(run_id: str) -> str:
    """校验 run_id 格式安全，防止路径穿越。"""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"非法的 run_id：{run_id!r}")
    return run_id


def resolve_runs_dir(workspace: Path) -> Path:
    """读取 lab.toml 中的 runs_dir 并强制限制在工程 emberlab 目录内。"""
    project_dir = (workspace / PROJECT_DIR_NAME).resolve()
    lab_toml = project_dir / "lab.toml"
    data = tomllib.loads(lab_toml.read_text(encoding="utf-8"))
    raw_runs = data.get("paths", {}).get("runs_dir", "runs")
    if not isinstance(raw_runs, str) or not raw_runs.strip():
        raise ProjectAuthorizationError(
            "lab.toml 中的 paths.runs_dir 无效。",
            code="INVALID_RUNS_DIR",
        )
    candidate = project_dir / raw_runs
    if candidate.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝使用符号链接作为运行记录目录：{candidate}",
            code="RUNS_DIR_SYMLINK_REJECTED",
        )
    resolved = candidate.resolve()
    runtime_resolved = runtime_dir_path(workspace).resolve()
    if not _is_path_within(resolved, project_dir) or _is_path_within(resolved, runtime_resolved):
        raise ProjectAuthorizationError(
            f"运行记录目录越界或指向运行态目录：{raw_runs}",
            code="RUNS_DIR_OUT_OF_PROJECT",
        )
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def validate_script_path(workspace: Path, script_path: Path | str) -> tuple[Path, str]:
    """校验正式脚本归属当前授权工程且不触碰 .runtime 或逃逸符号链接。"""
    ws_resolved = canonical_workspace_path(workspace)
    raw = Path(script_path).expanduser()
    candidate = raw if raw.is_absolute() else (ws_resolved / raw)
    resolved = candidate.resolve()

    if not _is_path_within(resolved, ws_resolved):
        raise ProjectAuthorizationError(
            f"拒绝执行工程工作区之外的脚本：{script_path}",
            code="SCRIPT_OUT_OF_WORKSPACE",
            details={"workspace": str(ws_resolved), "script_path": str(script_path)},
        )
    runtime_resolved = runtime_dir_path(ws_resolved).resolve()
    if _is_path_within(resolved, runtime_resolved):
        raise ProjectAuthorizationError(
            f"禁止读取或执行工程运行态目录内的文件：{script_path}",
            code="SCRIPT_PATH_FORBIDDEN",
        )
    if not resolved.exists() or not resolved.is_file():
        raise ValueError(f"脚本文件不存在或不是普通文件：{script_path}")
    if resolved.stat().st_size > MAX_SCRIPT_BYTES:
        raise ValueError(f"脚本文件体积超过上限（{MAX_SCRIPT_BYTES} 字节）：{script_path}")

    rel_posix = resolved.relative_to(ws_resolved).as_posix()
    return (resolved, rel_posix)


def validate_input_recording_path(
    workspace: Path,
    input_path: Path | str,
) -> tuple[Path, bytes, RecordedDataset]:
    """校验录制输入归属当前授权工程、非运行态目录且通过 schema 校验。"""
    ws_resolved = canonical_workspace_path(workspace)
    raw = Path(input_path).expanduser()
    candidate = raw if raw.is_absolute() else (ws_resolved / raw)
    resolved = candidate.resolve()

    if not _is_path_within(resolved, ws_resolved):
        raise ProjectAuthorizationError(
            f"拒绝读取工程工作区之外的输入录制文件：{input_path}",
            code="INPUT_OUT_OF_WORKSPACE",
            details={"workspace": str(ws_resolved), "input_path": str(input_path)},
        )
    runtime_resolved = runtime_dir_path(ws_resolved).resolve()
    if _is_path_within(resolved, runtime_resolved) or ".runtime" in resolved.parts:
        raise ProjectAuthorizationError(
            f"禁止将运行态目录文件作为输入数据：{input_path}",
            code="INPUT_PATH_FORBIDDEN",
        )
    if not resolved.exists() or not resolved.is_file():
        raise ValueError(f"输入录制文件不存在或不是普通文件：{input_path}")
    if resolved.stat().st_size > MAX_INPUT_FILE_BYTES:
        raise ValueError(f"输入录制文件体积超过上限（{MAX_INPUT_FILE_BYTES} 字节）：{input_path}")
    raw_bytes = resolved.read_bytes()
    dataset = load_recording(resolved)
    return (resolved, raw_bytes, dataset)


def _validate_json_mapping(mapping: Mapping[str, object] | None, label: str) -> dict[str, object]:
    """校验字典可严格序列化为 JSON（禁止 NaN/Inf）。"""
    if mapping is None:
        return {}
    if not isinstance(mapping, Mapping):
        raise ValueError(f"{label} 必须为字典对象")
    copied = dict(mapping)
    try:
        json.dumps(copied, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 包含非 JSON 兼容或非有限数值：{exc}") from exc
    return copied


def _find_experiment_toml(workspace: Path, script_abs_path: Path | None) -> Path | None:
    """若正式脚本同目录下存在位于工作区内的 experiment.toml，则返回其路径。"""
    if script_abs_path is None:
        return None
    candidate = script_abs_path.parent / "experiment.toml"
    if not candidate.is_file() or candidate.is_symlink():
        return None
    resolved = candidate.resolve()
    return resolved if _is_path_within(resolved, workspace) else None


def _load_submission_source(
    ws_resolved: Path,
    *,
    mode: RunMode,
    code: str | None,
    script_path: Path | str | None,
) -> tuple[str, bytes, str | None, Path | None, str]:
    """按模式校验并一次性锁定代码内容，返回 (文本, 字节, 相对路径, 绝对路径, 默认实验名)。"""
    if mode == "snippet":
        if not isinstance(code, str) or not code.strip():
            raise ValueError("临时代码片段不能为空。")
        code_bytes = code.encode("utf-8")
        if len(code_bytes) > MAX_SCRIPT_BYTES:
            raise ValueError(f"代码片段体积超过上限（{MAX_SCRIPT_BYTES} 字节）。")
        return (code, code_bytes, None, None, "ad-hoc-snippet")
    if mode != "script":
        raise ValueError(f"不支持的执行模式：{mode!r}")
    if script_path is None or not str(script_path).strip():
        raise ValueError("正式脚本模式必须提供 script_path。")
    script_abs, source_rel = validate_script_path(ws_resolved, script_path)
    code_bytes = script_abs.read_bytes()
    try:
        code_text = code_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"脚本文件不是有效的 UTF-8 文本：{script_path}") from exc
    return (code_text, code_bytes, source_rel, script_abs, script_abs.stem)


def validate_submission(
    workspace: Path | str,
    *,
    mode: RunMode,
    code: str | None = None,
    script_path: Path | str | None = None,
    experiment_name: str | None = None,
    input_path: Path | str | None = None,
    config: Mapping[str, object] | None = None,
    selection: Mapping[str, object] | None = None,
) -> ValidatedSubmission:
    """校验授权边界、代码来源、配置与输入录制数据，并一次性锁定提交字节。"""
    ws_resolved, project_name = validate_authorized_project(workspace)
    runs_dir = resolve_runs_dir(ws_resolved)
    user_config = _validate_json_mapping(config, "config")
    user_selection = _validate_json_mapping(selection, "selection")
    code_text, code_bytes, source_rel, script_abs, default_name = _load_submission_source(
        ws_resolved,
        mode=mode,
        code=code,
        script_path=script_path,
    )

    exp_name = (
        experiment_name.strip()
        if isinstance(experiment_name, str) and experiment_name.strip()
        else default_name
    )

    in_path: Path | None = None
    in_bytes: bytes | None = None
    in_dataset: RecordedDataset | None = None
    if input_path is not None and str(input_path).strip():
        in_path, in_bytes, in_dataset = validate_input_recording_path(ws_resolved, input_path)

    return ValidatedSubmission(
        workspace=ws_resolved,
        project_name=project_name,
        runs_dir=runs_dir,
        mode=mode,
        experiment_name=exp_name,
        code_text=code_text,
        code_bytes=code_bytes,
        source_rel_path=source_rel,
        script_abs_path=script_abs,
        experiment_toml_path=_find_experiment_toml(ws_resolved, script_abs),
        user_config=user_config,
        selection=user_selection,
        input_source_path=in_path,
        input_raw_bytes=in_bytes,
        input_dataset=in_dataset,
    )


def _snapshot_dependencies(workspace: Path, snapshot_dir: Path) -> DependencySnapshotInfo:
    """采集当前 Python 与全部已安装包版本并按需复制工作区 uv.lock。"""
    core_pkgs: dict[str, str | None] = {}
    for dist_name, _desc in REQUIRED_DEPENDENCIES:
        try:
            core_pkgs[dist_name] = importlib.metadata.version(dist_name)
        except importlib.metadata.PackageNotFoundError:
            core_pkgs[dist_name] = None

    installed: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            installed[name.lower()] = dist.version
    sorted_installed = dict(sorted(installed.items()))

    lock_snapshot: str | None = None
    lock_sha: str | None = None
    lock_source: str | None = None
    for candidate in (workspace / PROJECT_DIR_NAME / "uv.lock", workspace / "uv.lock"):
        if candidate.is_file() and not candidate.is_symlink():
            dest = snapshot_dir / "uv.lock"
            shutil.copyfile(candidate, dest)
            lock_snapshot = "snapshot/uv.lock"
            lock_sha = _sha256_file(dest)
            lock_source = candidate.relative_to(workspace).as_posix()
            break

    py_ver = platform.python_version()
    plat_label = f"{platform.system()} {platform.release()} ({platform.machine()})"
    lab_ver = _emberlab_version()
    dep_payload = {
        "python_version": py_ver,
        "python_implementation": platform.python_implementation(),
        "platform": plat_label,
        "emberprobe_lab_version": lab_ver,
        "core_packages": core_pkgs,
        "installed_package_count": len(sorted_installed),
        "installed_packages": sorted_installed,
        "lockfile_present": lock_snapshot is not None,
        "lockfile_source": lock_source,
        "lockfile_snapshot": lock_snapshot,
        "lockfile_sha256": lock_sha,
    }
    dep_sha = _atomic_write_json(snapshot_dir / "dependencies.json", dep_payload)
    return DependencySnapshotInfo(
        snapshot_file="snapshot/dependencies.json",
        sha256=dep_sha,
        python_version=py_ver,
        platform=plat_label,
        emberprobe_lab_version=lab_ver,
        core_packages=core_pkgs,
        installed_package_count=len(sorted_installed),
        lockfile_snapshot=lock_snapshot,
        lockfile_sha256=lock_sha,
    )


def _sample_to_float(value: object) -> float | None:
    """将样本值安全转为有限 float64，不可转换时返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _append_series_parquet_rows(
    cols: dict[str, list[Any]],
    cid: str,
    series: Any,
) -> None:
    """将单个通道只读序列展开并追加到 Parquet 列缓冲。"""
    ch = series.channel
    ts_list = series.timestamps.tolist()
    valid_list = series.valid_mask.tolist()
    missing_list = series.missing_mask.tolist()
    seq_list = series.batch_seqs.tolist()
    host_list = series.host_received_at.tolist()
    probe_list = series.probe_read_at.tolist()

    for idx, raw_val in enumerate(series.raw_values):
        cols["batch_seq"].append(int(seq_list[idx]))
        cols["channel_id"].append(cid)
        cols["timestamp"].append(float(ts_list[idx]))
        cols["value_float"].append(_sample_to_float(raw_val))
        cols["value_raw_json"].append(json.dumps(raw_val, ensure_ascii=False))
        cols["value_type"].append(ch.value_type)
        cols["unit"].append(ch.unit)
        cols["valid"].append(bool(valid_list[idx]))
        cols["missing"].append(bool(missing_list[idx]))
        h_ts = float(host_list[idx])
        p_ts = float(probe_list[idx])
        cols["host_received_at"].append(None if math.isnan(h_ts) else h_ts)
        cols["probe_read_at"].append(None if math.isnan(p_ts) else p_ts)


def _write_dataset_parquet(
    dataset: RecordedDataset,
    parquet_path: Path,
) -> tuple[str, int, int, int, tuple[float, float] | None]:
    """将录制数据集去重后的全部样本写入 Parquet 数值存档并返回校验摘要。"""
    # 使用 DataStream 幂等去重重传批次，与公开实验运行接口保持一致语义。
    from emberlab.data import RecordingSource

    stream = DataStream(RecordingSource(dataset))
    window = stream.freeze_window()

    cols: dict[str, list[Any]] = {name: [] for name in PARQUET_SCHEMA.names}
    t_mins: list[float] = []
    t_maxs: list[float] = []
    sample_count = 0
    valid_count = 0
    missing_count = 0

    for cid, series in window.series.items():
        if series.time_range is not None:
            t_mins.append(series.time_range[0])
            t_maxs.append(series.time_range[1])
        sample_count += series.sample_count
        valid_count += series.valid_count
        missing_count += series.missing_count
        _append_series_parquet_rows(cols, cid, series)

    table = pa.table(cols, schema=PARQUET_SCHEMA)
    pq.write_table(table, parquet_path)
    time_range = (min(t_mins), max(t_maxs)) if t_mins else None
    return (_sha256_file(parquet_path), sample_count, valid_count, missing_count, time_range)


def _snapshot_input_dataset(
    run_dir: Path,
    submission: ValidatedSubmission,
) -> InputSnapshotInfo:
    """固化录制输入 JSON 副本、Parquet 数值文件及输入溯源清单。"""
    if submission.input_dataset is None or submission.input_raw_bytes is None:
        return InputSnapshotInfo(present=False, selection=dict(submission.selection))

    input_dir = run_dir / "input"
    input_dir.mkdir(parents=True, exist_ok=True)

    rec_path = input_dir / "recording.json"
    _atomic_write_bytes(rec_path, submission.input_raw_bytes)
    rec_sha = _sha256_bytes(submission.input_raw_bytes)

    parquet_path = input_dir / "data.parquet"
    dataset = submission.input_dataset
    pq_sha, sample_cnt, valid_cnt, missing_cnt, time_range = _write_dataset_parquet(
        dataset,
        parquet_path,
    )

    boundaries = tuple(b.to_dict() for b in dataset.session.boundaries)
    channels = tuple(dataset.channels.keys())
    source_ref = (
        str(submission.input_source_path)
        if submission.input_source_path
        else dataset.source_ref
    )
    manifest = {
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "dataset_id": dataset.dataset_id,
        "source_ref": source_ref,
        "recording_file": "input/recording.json",
        "recording_sha256": rec_sha,
        "parquet_file": "input/data.parquet",
        "parquet_sha256": pq_sha,
        "session": dataset.session.to_dict(),
        "channels": {cid: ch.to_dict() for cid, ch in dataset.channels.items()},
        "time_range": list(time_range) if time_range is not None else None,
        "sample_count": sample_cnt,
        "valid_count": valid_cnt,
        "missing_count": missing_cnt,
        "boundaries": list(boundaries),
        "selection": dict(submission.selection),
    }
    _atomic_write_json(input_dir / "input_manifest.json", manifest)

    return InputSnapshotInfo(
        present=True,
        manifest_file="input/input_manifest.json",
        recording_file="input/recording.json",
        parquet_file="input/data.parquet",
        recording_sha256=rec_sha,
        parquet_sha256=pq_sha,
        dataset_id=dataset.dataset_id,
        source_ref=dataset.source_ref,
        session_id=dataset.session.session_id,
        firmware=dataset.session.firmware,
        clock_source=dataset.session.clock_source,
        time_unit=dataset.session.time_unit,
        channels=channels,
        time_range=time_range,
        sample_count=sample_cnt,
        valid_count=valid_cnt,
        missing_count=missing_cnt,
        boundaries=boundaries,
        selection=dict(submission.selection),
    )


def _allocate_run_dir(runs_dir: Path) -> tuple[str, Path]:
    """分配全局唯一的 run_id 并以排他模式创建运行目录。"""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for _ in range(16):
        run_id = f"run-{stamp}-{uuid.uuid4().hex[:8]}"
        candidate = runs_dir / run_id
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return (run_id, candidate)
        except FileExistsError:
            continue
    raise BackendOperationError("无法分配唯一的运行目录标识。", code="RUN_ID_ALLOCATION_FAILED")


def _snapshot_configs(
    submission: ValidatedSubmission,
    snapshot_dir: Path,
) -> ConfigSnapshotInfo:
    """固化用户配置 JSON 及工程 lab.toml、channels.toml 与可选 experiment.toml。"""
    cfg_sha = _atomic_write_json(snapshot_dir / "config.json", submission.user_config)

    project_dir = submission.workspace / PROJECT_DIR_NAME
    lab_dest = snapshot_dir / "lab.toml"
    shutil.copyfile(project_dir / "lab.toml", lab_dest)
    lab_sha = _sha256_file(lab_dest)

    ch_dest = snapshot_dir / "channels.toml"
    shutil.copyfile(project_dir / "channels.toml", ch_dest)
    ch_sha = _sha256_file(ch_dest)

    exp_snapshot: str | None = None
    exp_sha: str | None = None
    if submission.experiment_toml_path is not None:
        exp_dest = snapshot_dir / "experiment.toml"
        shutil.copyfile(submission.experiment_toml_path, exp_dest)
        exp_snapshot = "snapshot/experiment.toml"
        exp_sha = _sha256_file(exp_dest)

    return ConfigSnapshotInfo(
        user_config=dict(submission.user_config),
        config_file="snapshot/config.json",
        config_sha256=cfg_sha,
        lab_toml_snapshot="snapshot/lab.toml",
        lab_toml_sha256=lab_sha,
        channels_toml_snapshot="snapshot/channels.toml",
        channels_toml_sha256=ch_sha,
        experiment_toml_snapshot=exp_snapshot,
        experiment_toml_sha256=exp_sha,
    )


def _populate_prepared_run(
    run_id: str,
    run_dir: Path,
    submission: ValidatedSubmission,
    *,
    backend_id: str,
    kernel_id: str,
    kernel_generation: int,
    created_at: str,
) -> PreparedRun:
    """在已分配的 run_dir 内依次固化代码、配置、依赖、输入与初始 metadata.json。"""
    snapshot_dir = run_dir / "snapshot"
    logs_dir = run_dir / "logs"
    figures_dir = run_dir / "figures"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    figures_dir.mkdir(parents=True, exist_ok=True)

    events: list[RunEvent] = [
        RunEvent(timestamp=created_at, kind="run_created", message=f"已分配运行标识 {run_id}。")
    ]

    code_path = snapshot_dir / "code.py"
    _atomic_write_bytes(code_path, submission.code_bytes)
    code_info = CodeSnapshotInfo(
        mode=submission.mode,
        source_path=submission.source_rel_path,
        snapshot_file="snapshot/code.py",
        sha256=_sha256_bytes(submission.code_bytes),
        size_bytes=len(submission.code_bytes),
    )
    config_info = _snapshot_configs(submission, snapshot_dir)
    dep_info = _snapshot_dependencies(submission.workspace, snapshot_dir)
    events.append(
        RunEvent(
            timestamp=_utc_now_iso(),
            kind="snapshot_written",
            message="已固化代码快照、工程与实验配置及运行环境依赖版本。",
        )
    )

    input_info = _snapshot_input_dataset(run_dir, submission)
    if input_info.present:
        events.append(
            RunEvent(
                timestamp=_utc_now_iso(),
                kind="input_solidified",
                message=f"已固化录制输入 {input_info.dataset_id} 的 JSON 副本与 Parquet 存档。",
            )
        )

    started_at = _utc_now_iso()
    events.append(
        RunEvent(
            timestamp=started_at,
            kind="execution_started",
            message=f"开始在持久化 Kernel {kernel_id}（代次 {kernel_generation}）中执行。",
        )
    )

    initial_meta = {
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "run_id": run_id,
        "execution_id": None,
        "mode": submission.mode,
        "status": "running",
        "workspace": str(submission.workspace),
        "project_name": submission.project_name,
        "experiment_name": submission.experiment_name,
        "backend_id": backend_id,
        "kernel_id": kernel_id,
        "kernel_generation": kernel_generation,
        "execution_count": None,
        "created_at": created_at,
        "started_at": started_at,
        "finished_at": None,
        "duration_ms": None,
        "code": code_info.to_dict(),
        "config": config_info.to_dict(),
        "dependencies": dep_info.to_dict(),
        "input": input_info.to_dict(),
        "artifacts": {
            "results_file": "results.json",
            "stdout_file": "logs/stdout.txt",
            "stderr_file": "logs/stderr.txt",
            "execution_log_file": "logs/execution.json",
            "figures": [],
        },
        "events": [ev.to_dict() for ev in events],
        "error": None,
        "summary": "正在持久化 Kernel 中执行。",
    }
    _atomic_write_json(run_dir / "metadata.json", initial_meta)

    return PreparedRun(
        run_id=run_id,
        run_dir=run_dir,
        workspace=submission.workspace,
        project_name=submission.project_name,
        experiment_name=submission.experiment_name,
        mode=submission.mode,
        code_text=submission.code_text,
        script_abs_path=submission.script_abs_path,
        backend_id=backend_id,
        kernel_id=kernel_id,
        kernel_generation=kernel_generation,
        created_at=created_at,
        started_at=started_at,
        code_info=code_info,
        config_info=config_info,
        dep_info=dep_info,
        input_info=input_info,
        events=tuple(events),
    )


def _try_solidify_prepare_failure(
    run_id: str,
    run_dir: Path,
    submission: ValidatedSubmission,
    *,
    backend_id: str,
    kernel_id: str,
    kernel_generation: int,
    created_at: str,
    exc: Exception,
) -> SolidifiedRunResult | None:
    """运行目录已分配后准备异常时，尽力落盘 failed 记录；无法落盘则清理半成品目录。"""
    try:
        snapshot_dir = run_dir / "snapshot"
        logs_dir = run_dir / "logs"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        code_path = snapshot_dir / "code.py"
        if not code_path.is_file():
            _atomic_write_bytes(code_path, submission.code_bytes)
        code_info = CodeSnapshotInfo(
            mode=submission.mode,
            source_path=submission.source_rel_path,
            snapshot_file="snapshot/code.py",
            sha256=_sha256_bytes(submission.code_bytes),
            size_bytes=len(submission.code_bytes),
        )
        config_info = _snapshot_configs(submission, snapshot_dir)
        dep_info = _snapshot_dependencies(submission.workspace, snapshot_dir)
        input_info = InputSnapshotInfo(present=False, selection=dict(submission.selection))
        prep = PreparedRun(
            run_id=run_id,
            run_dir=run_dir,
            workspace=submission.workspace,
            project_name=submission.project_name,
            experiment_name=submission.experiment_name,
            mode=submission.mode,
            code_text=submission.code_text,
            script_abs_path=submission.script_abs_path,
            backend_id=backend_id,
            kernel_id=kernel_id,
            kernel_generation=kernel_generation,
            created_at=created_at,
            started_at=created_at,
            code_info=code_info,
            config_info=config_info,
            dep_info=dep_info,
            input_info=input_info,
            events=(
                RunEvent(
                    timestamp=created_at,
                    kind="run_created",
                    message=f"已分配运行标识 {run_id}。",
                ),
            ),
        )
        exec_dict: dict[str, object] = {
            "execution_id": None,
            "status": "error",
            "execution_count": None,
            "stdout": "",
            "stderr": "",
            "result_text": None,
            "error": {
                "ename": type(exc).__name__,
                "evalue": str(exc),
                "traceback": [],
            },
            "kernel_id": kernel_id,
            "kernel_generation": kernel_generation,
            "duration_ms": 0.0,
            "truncated": False,
            "summary": f"运行快照准备失败：{type(exc).__name__}: {exc}",
        }
        return finalize_solidified_run(prep, exec_dict)
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        return None


def prepare_solidified_run(
    submission: ValidatedSubmission,
    *,
    backend_id: str,
    kernel_id: str,
    kernel_generation: int,
) -> PreparedRun:
    """在执行前固化代码、配置、依赖与录制输入，失败时尽力落盘 failed 或清理半成品。"""
    run_id, run_dir = _allocate_run_dir(submission.runs_dir)
    created_at = _utc_now_iso()
    try:
        return _populate_prepared_run(
            run_id,
            run_dir,
            submission,
            backend_id=backend_id,
            kernel_id=kernel_id,
            kernel_generation=kernel_generation,
            created_at=created_at,
        )
    except Exception as exc:
        failed_record = _try_solidify_prepare_failure(
            run_id,
            run_dir,
            submission,
            backend_id=backend_id,
            kernel_id=kernel_id,
            kernel_generation=kernel_generation,
            created_at=created_at,
            exc=exc,
        )
        if failed_record is not None:
            raise RunPreparationFailedError(
                f"运行快照准备失败：{exc}",
                solidified_result=failed_record,
            ) from exc
        raise


def _map_exec_status(exec_status: str) -> RunStatus:
    """将 Kernel 执行状态映射为固化运行终态。"""
    mapping: dict[str, RunStatus] = {
        "ok": "completed",
        "error": "failed",
        "interrupted": "interrupted",
        "timeout": "timeout",
    }
    return mapping.get(exec_status, "failed")


def _consume_custom_result(run_dir: Path) -> dict[str, object] | None:
    """读取并清理脚本通过 emberlab_ctx.record_result 写入的临时结果文件。"""
    path = run_dir / CUSTOM_RESULT_FILENAME
    if not path.is_file() or path.is_symlink():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def _consume_figure_titles(run_dir: Path) -> dict[str, str | None]:
    """读取并清理图表标题临时元信息文件，返回文件名到标题映射。"""
    meta_path = run_dir / FIGURE_META_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        return {}
    try:
        raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raw_meta = None
    finally:
        with contextlib.suppress(OSError):
            meta_path.unlink()
    if not isinstance(raw_meta, dict):
        return {}
    return {
        str(fname): entry["title"]
        for fname, entry in raw_meta.items()
        if isinstance(entry, dict) and isinstance(entry.get("title"), str)
    }


def _collect_figures(run_dir: Path) -> tuple[FigureArtifact, ...]:
    """扫描 figures 目录下的普通文件并结合标题元信息生成图表清单。"""
    titles = _consume_figure_titles(run_dir)
    figures_dir = run_dir / "figures"
    if not figures_dir.is_dir():
        return ()
    artifacts: list[FigureArtifact] = []
    for item in sorted(figures_dir.iterdir()):
        if not item.is_file() or item.is_symlink():
            continue
        artifacts.append(
            FigureArtifact(
                path=f"figures/{item.name}",
                sha256=_sha256_file(item),
                size_bytes=item.stat().st_size,
                title=titles.get(item.name),
            )
        )
    return tuple(artifacts)


def _parse_exec_error(raw_err: object) -> KernelExecutionError | None:
    """将执行返回字典中的异常对象转换为 KernelExecutionError。"""
    if not isinstance(raw_err, Mapping):
        return None
    raw_tb = raw_err.get("traceback")
    tb = tuple(str(line) for line in raw_tb) if isinstance(raw_tb, list) else ()
    return KernelExecutionError(
        ename=str(raw_err.get("ename") or "Exception"),
        evalue=str(raw_err.get("evalue") or ""),
        traceback=tb,
    )


def write_run_integrity_manifest(run_dir: Path) -> dict[str, object]:
    """扫描运行目录内全部固化文件并原子写入 integrity.json 供离线重放防篡改核验。"""
    files: dict[str, dict[str, object]] = {}
    for item in sorted(run_dir.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        rel = item.relative_to(run_dir).as_posix()
        if rel == INTEGRITY_MANIFEST_FILENAME or item.name.startswith("."):
            continue
        files[rel] = {
            "sha256": _sha256_file(item),
            "size_bytes": item.stat().st_size,
        }
    manifest: dict[str, object] = {
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "files": files,
    }
    _atomic_write_json(run_dir / INTEGRITY_MANIFEST_FILENAME, manifest)
    return manifest


def finalize_solidified_run(
    prepared: PreparedRun,
    exec_result: Mapping[str, object],
    *,
    replay_metadata: Mapping[str, object] | None = None,
) -> SolidifiedRunResult:
    """在执行结束（含异常、中断或超时）后落盘日志、结果、图表、终态元数据与完整性清单。"""
    run_dir = prepared.run_dir
    finished_at = _utc_now_iso()
    status = _map_exec_status(str(exec_result.get("status") or "error"))
    exec_id = str(exec_result.get("execution_id") or "") or None
    raw_ec = exec_result.get("execution_count")
    exec_count = int(raw_ec) if isinstance(raw_ec, int) and not isinstance(raw_ec, bool) else None
    stdout_text = str(exec_result.get("stdout") or "")
    stderr_text = str(exec_result.get("stderr") or "")
    result_text = (
        str(exec_result["result_text"]) if exec_result.get("result_text") is not None else None
    )
    duration_ms = float(exec_result.get("duration_ms") or 0.0)
    truncated = bool(exec_result.get("truncated", False))
    error = _parse_exec_error(exec_result.get("error"))
    summary = str(exec_result.get("summary") or f"运行结束（状态：{status}）。")
    effective_replay = (
        dict(replay_metadata)
        if replay_metadata is not None
        else (dict(prepared.replay_metadata) if prepared.replay_metadata is not None else None)
    )

    _atomic_write_bytes(run_dir / "logs" / "stdout.txt", stdout_text.encode("utf-8"))
    _atomic_write_bytes(run_dir / "logs" / "stderr.txt", stderr_text.encode("utf-8"))

    custom_result = _consume_custom_result(run_dir)
    figures = _collect_figures(run_dir)

    finish_event = RunEvent(
        timestamp=finished_at,
        kind=f"execution_{status}",
        message=summary,
    )
    all_events = (*prepared.events, finish_event)

    exec_log_payload = {
        "run_id": prepared.run_id,
        "parent_run_id": prepared.parent_run_id,
        "execution_id": exec_id,
        "status": status,
        "kernel_id": prepared.kernel_id,
        "kernel_generation": prepared.kernel_generation,
        "execution_count": exec_count,
        "started_at": prepared.started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "truncated": truncated,
        "error": error.to_dict() if error is not None else None,
        "events": [ev.to_dict() for ev in all_events],
    }
    _atomic_write_json(run_dir / "logs" / "execution.json", exec_log_payload)

    results_payload = {
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "run_id": prepared.run_id,
        "parent_run_id": prepared.parent_run_id,
        "execution_id": exec_id,
        "status": status,
        "experiment_name": prepared.experiment_name,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "result_text": result_text,
        "custom_result": custom_result,
        "error": error.to_dict() if error is not None else None,
        "truncated": truncated,
        "figures": [item.to_dict() for item in figures],
        "summary": summary,
    }
    _atomic_write_json(run_dir / "results.json", results_payload)

    final_meta = {
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "run_id": prepared.run_id,
        "parent_run_id": prepared.parent_run_id,
        "execution_id": exec_id,
        "mode": prepared.mode,
        "status": status,
        "workspace": str(prepared.workspace),
        "project_name": prepared.project_name,
        "experiment_name": prepared.experiment_name,
        "backend_id": prepared.backend_id,
        "kernel_id": prepared.kernel_id,
        "kernel_generation": prepared.kernel_generation,
        "execution_count": exec_count,
        "created_at": prepared.created_at,
        "started_at": prepared.started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "code": prepared.code_info.to_dict(),
        "config": prepared.config_info.to_dict(),
        "dependencies": prepared.dep_info.to_dict(),
        "input": prepared.input_info.to_dict(),
        "artifacts": {
            "results_file": "results.json",
            "stdout_file": "logs/stdout.txt",
            "stderr_file": "logs/stderr.txt",
            "execution_log_file": "logs/execution.json",
            "integrity_file": INTEGRITY_MANIFEST_FILENAME,
            "figures": [item.to_dict() for item in figures],
        },
        "events": [ev.to_dict() for ev in all_events],
        "replay": effective_replay,
        "error": error.to_dict() if error is not None else None,
        "summary": summary,
    }
    _atomic_write_json(run_dir / "metadata.json", final_meta)
    write_run_integrity_manifest(run_dir)

    return SolidifiedRunResult(
        schema_version=RUN_RECORD_SCHEMA_VERSION,
        run_id=prepared.run_id,
        parent_run_id=prepared.parent_run_id,
        execution_id=exec_id,
        mode=prepared.mode,
        status=status,
        workspace=prepared.workspace,
        project_name=prepared.project_name,
        experiment_name=prepared.experiment_name,
        run_dir=run_dir,
        backend_id=prepared.backend_id,
        kernel_id=prepared.kernel_id,
        kernel_generation=prepared.kernel_generation,
        execution_count=exec_count,
        created_at=prepared.created_at,
        started_at=prepared.started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
        stdout=stdout_text,
        stderr=stderr_text,
        result_text=result_text,
        custom_result=custom_result,
        error=error,
        truncated=truncated,
        code=prepared.code_info,
        config=prepared.config_info,
        dependencies=prepared.dep_info,
        input=prepared.input_info,
        figures=figures,
        events=all_events,
        replay_metadata=effective_replay,
        summary=summary,
    )


def _require_mapping_field(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """校验顶层必需嵌套字典字段存在且类型正确。"""
    val = data.get(key)
    if not isinstance(val, Mapping):
        raise ValueError(f"缺少或类型错误的字段：{key}")
    return val


def _validate_record_artifact_paths(run_dir: Path, record: SolidifiedRunResult) -> None:
    """加载历史记录时校验所有落盘相对路径均位于 run_dir 内且不含符号链接。"""
    required_paths = (
        ("code.snapshot_file", record.code.snapshot_file),
        ("config.config_file", record.config.config_file),
        ("config.lab_toml_snapshot", record.config.lab_toml_snapshot),
        ("config.channels_toml_snapshot", record.config.channels_toml_snapshot),
        ("dependencies.snapshot_file", record.dependencies.snapshot_file),
    )
    for label, rel in required_paths:
        _resolve_safe_run_subpath(run_dir, rel, label)

    optional_paths = (
        ("config.experiment_toml_snapshot", record.config.experiment_toml_snapshot),
        ("dependencies.lockfile_snapshot", record.dependencies.lockfile_snapshot),
        ("input.manifest_file", record.input.manifest_file),
        ("input.recording_file", record.input.recording_file),
        ("input.parquet_file", record.input.parquet_file),
    )
    for label, rel in optional_paths:
        if rel is not None:
            _resolve_safe_run_subpath(run_dir, rel, label)

    for idx, fig in enumerate(record.figures):
        _resolve_safe_run_subpath(run_dir, fig.path, f"figures[{idx}].path")

    if isinstance(record.replay_metadata, Mapping):
        report_rel = record.replay_metadata.get("report_file")
        if isinstance(report_rel, str):
            _resolve_safe_run_subpath(run_dir, report_rel, "replay.report_file")


def _parse_solidified_run_fields(data: Mapping[str, Any]) -> SolidifiedRunResult:
    """按结构化契约解析并构造 SolidifiedRunResult。"""
    mode = data["mode"]
    status = data["status"]
    if mode not in ("snippet", "script"):
        raise ValueError(f"非法的运行模式：{mode!r}")
    if status not in ("running", "completed", "failed", "interrupted", "timeout"):
        raise ValueError(f"非法的运行状态：{status!r}")

    code_raw = _require_mapping_field(data, "code")
    cfg_raw = _require_mapping_field(data, "config")
    dep_raw = _require_mapping_field(data, "dependencies")
    inp_raw = _require_mapping_field(data, "input")
    raw_tr = inp_raw.get("time_range")
    time_range = (
        (float(raw_tr[0]), float(raw_tr[1]))
        if isinstance(raw_tr, list) and len(raw_tr) == 2
        else None
    )
    raw_ec = data.get("execution_count")
    exec_count = int(raw_ec) if isinstance(raw_ec, int) and not isinstance(raw_ec, bool) else None
    raw_dur = data.get("duration_ms")
    dur = float(raw_dur) if isinstance(raw_dur, (int, float)) else None

    raw_figs = data.get("figures", [])
    raw_events = data.get("events", [])
    if not isinstance(raw_figs, list) or not isinstance(raw_events, list):
        raise ValueError("figures 与 events 必须为列表")

    figures = tuple(
        FigureArtifact(
            path=str(item["path"]),
            sha256=str(item["sha256"]),
            size_bytes=int(item["size_bytes"]),
            title=str(item["title"]) if item.get("title") is not None else None,
        )
        for item in raw_figs
    )
    events = tuple(
        RunEvent(
            timestamp=str(ev["timestamp"]),
            kind=str(ev["kind"]),
            message=str(ev["message"]),
        )
        for ev in raw_events
    )
    raw_parent = data.get("parent_run_id")
    parent_run_id = validate_run_id(str(raw_parent)) if raw_parent is not None else None
    raw_replay = data.get("replay")
    replay_meta = dict(raw_replay) if isinstance(raw_replay, Mapping) else None

    return SolidifiedRunResult(
        schema_version=int(data.get("schema_version", RUN_RECORD_SCHEMA_VERSION)),
        run_id=str(data["run_id"]),
        parent_run_id=parent_run_id,
        execution_id=str(data["execution_id"]) if data.get("execution_id") else None,
        mode=mode,
        status=status,
        workspace=Path(str(data["workspace"])),
        project_name=str(data["project_name"]),
        experiment_name=str(data["experiment_name"]),
        run_dir=Path(str(data["run_dir"])),
        backend_id=str(data.get("backend_id") or ""),
        kernel_id=str(data.get("kernel_id") or ""),
        kernel_generation=int(data.get("kernel_generation") or 0),
        execution_count=exec_count,
        created_at=str(data["created_at"]),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]) if data.get("finished_at") else None,
        duration_ms=dur,
        stdout=str(data.get("stdout") or ""),
        stderr=str(data.get("stderr") or ""),
        result_text=str(data["result_text"]) if data.get("result_text") is not None else None,
        custom_result=(
            dict(data["custom_result"]) if isinstance(data.get("custom_result"), dict) else None
        ),
        error=_parse_exec_error(data.get("error")),
        truncated=bool(data.get("truncated", False)),
        code=CodeSnapshotInfo(
            mode=code_raw["mode"],
            source_path=code_raw.get("source_path"),
            snapshot_file=str(code_raw["snapshot_file"]),
            sha256=str(code_raw["sha256"]),
            size_bytes=int(code_raw["size_bytes"]),
        ),
        config=ConfigSnapshotInfo(
            user_config=dict(cfg_raw.get("user_config") or {}),
            config_file=str(cfg_raw["config_file"]),
            config_sha256=str(cfg_raw["config_sha256"]),
            lab_toml_snapshot=str(cfg_raw["lab_toml_snapshot"]),
            lab_toml_sha256=str(cfg_raw["lab_toml_sha256"]),
            channels_toml_snapshot=str(cfg_raw["channels_toml_snapshot"]),
            channels_toml_sha256=str(cfg_raw["channels_toml_sha256"]),
            experiment_toml_snapshot=cfg_raw.get("experiment_toml_snapshot"),
            experiment_toml_sha256=cfg_raw.get("experiment_toml_sha256"),
        ),
        dependencies=DependencySnapshotInfo(
            snapshot_file=str(dep_raw["snapshot_file"]),
            sha256=str(dep_raw["sha256"]),
            python_version=str(dep_raw["python_version"]),
            platform=str(dep_raw["platform"]),
            emberprobe_lab_version=str(dep_raw["emberprobe_lab_version"]),
            core_packages=dict(dep_raw.get("core_packages") or {}),
            installed_package_count=int(dep_raw.get("installed_package_count") or 0),
            lockfile_snapshot=dep_raw.get("lockfile_snapshot"),
            lockfile_sha256=dep_raw.get("lockfile_sha256"),
        ),
        input=InputSnapshotInfo(
            present=bool(inp_raw.get("present", False)),
            manifest_file=inp_raw.get("manifest_file"),
            recording_file=inp_raw.get("recording_file"),
            parquet_file=inp_raw.get("parquet_file"),
            recording_sha256=inp_raw.get("recording_sha256"),
            parquet_sha256=inp_raw.get("parquet_sha256"),
            dataset_id=inp_raw.get("dataset_id"),
            source_ref=inp_raw.get("source_ref"),
            session_id=inp_raw.get("session_id"),
            firmware=inp_raw.get("firmware"),
            clock_source=inp_raw.get("clock_source"),
            time_unit=inp_raw.get("time_unit"),
            channels=tuple(str(c) for c in inp_raw.get("channels", [])),
            time_range=time_range,
            sample_count=int(inp_raw.get("sample_count") or 0),
            valid_count=int(inp_raw.get("valid_count") or 0),
            missing_count=int(inp_raw.get("missing_count") or 0),
            boundaries=tuple(dict(b) for b in inp_raw.get("boundaries", [])),
            selection=dict(inp_raw.get("selection") or {}),
        ),
        figures=figures,
        events=events,
        replay_metadata=replay_meta,
        summary=str(data.get("summary") or ""),
    )


def _deserialize_solidified_run(data: Mapping[str, Any]) -> SolidifiedRunResult:
    """将后端响应或落盘合并字典反序列化为 SolidifiedRunResult，损坏时抛出 ValueError。"""
    try:
        return _parse_solidified_run_fields(data)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"运行记录元数据损坏或缺少必需字段：{exc}") from exc


def _load_run_from_dir(run_dir: Path) -> SolidifiedRunResult:
    """严格只读加载单个运行目录的 metadata.json 与 results.json，校验路径并绝不执行代码。"""
    meta_path = run_dir / "metadata.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        raise ValueError(f"运行记录缺少 metadata.json：{run_dir}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"运行记录 metadata.json 读取或解析失败：{exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError("运行记录 metadata.json 顶层必须为 JSON 对象。")

    res_path = run_dir / "results.json"
    results: dict[str, Any] = {}
    if res_path.is_file() and not res_path.is_symlink():
        try:
            loaded_res = json.loads(res_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"运行记录 results.json 读取或解析失败：{exc}") from exc
        if not isinstance(loaded_res, dict):
            raise ValueError("运行记录 results.json 顶层必须为 JSON 对象。")
        results = loaded_res

    artifacts = meta.get("artifacts") if isinstance(meta.get("artifacts"), dict) else {}
    merged: dict[str, Any] = {
        **meta,
        "run_dir": str(run_dir),
        "stdout": results.get("stdout", ""),
        "stderr": results.get("stderr", ""),
        "result_text": results.get("result_text"),
        "custom_result": results.get("custom_result"),
        "truncated": results.get("truncated", False),
        "figures": results.get("figures", artifacts.get("figures", [])),
    }
    record = _deserialize_solidified_run(merged)
    _validate_record_artifact_paths(run_dir, record)
    return record


def _try_read_run_summary(run_dir: Path) -> RunSummary | None:
    """尝试从单个运行目录只读解析轻量运行摘要，损坏或无效目录返回 None。"""
    if not run_dir.is_dir() or run_dir.is_symlink():
        return None
    meta_path = run_dir / "metadata.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        code_meta = meta.get("code") or {}
        inp_meta = meta.get("input") or {}
        raw_dur = meta.get("duration_ms")
        raw_parent = meta.get("parent_run_id")
        parent_id = validate_run_id(str(raw_parent)) if raw_parent is not None else None
        return RunSummary(
            run_id=str(meta["run_id"]),
            parent_run_id=parent_id,
            execution_id=str(meta["execution_id"]) if meta.get("execution_id") else None,
            mode=meta["mode"],
            status=meta["status"],
            experiment_name=str(meta.get("experiment_name") or ""),
            source_path=code_meta.get("source_path"),
            code_sha256=str(code_meta.get("sha256") or ""),
            dataset_id=inp_meta.get("dataset_id"),
            created_at=str(meta.get("created_at") or ""),
            finished_at=str(meta["finished_at"]) if meta.get("finished_at") else None,
            duration_ms=float(raw_dur) if isinstance(raw_dur, (int, float)) else None,
            has_error=meta.get("error") is not None,
            summary=str(meta.get("summary") or ""),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError):
        return None


def list_runs(workspace: Path | str) -> tuple[RunSummary, ...]:
    """按创建时间倒序只读列出授权工程的全部固化运行记录（离线可用，不执行代码）。"""
    ws_resolved, _project_name = validate_authorized_project(workspace)
    runs_dir = resolve_runs_dir(ws_resolved)
    items: list[RunSummary] = []

    for child in runs_dir.iterdir():
        summary = _try_read_run_summary(child)
        if summary is not None:
            items.append(summary)
    items.sort(key=lambda item: (item.created_at, item.run_id), reverse=True)
    return tuple(items)


def get_run_record(workspace: Path | str, run_id: str) -> SolidifiedRunResult:
    """只读读取指定 run_id 的完整固化记录（离线可用，不执行代码，拒绝路径穿越）。"""
    safe_id = validate_run_id(run_id)
    ws_resolved, _project_name = validate_authorized_project(workspace)
    runs_dir = resolve_runs_dir(ws_resolved)
    run_dir = (runs_dir / safe_id).resolve()
    if run_dir.parent != runs_dir.resolve() or not run_dir.is_dir():
        raise ValueError(f"运行记录不存在：{safe_id}")
    if (runs_dir / safe_id).is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝访问符号链接运行目录：{safe_id}",
            code="RUN_DIR_SYMLINK_REJECTED",
        )
    return _load_run_from_dir(run_dir)


def _submit_via_backend(
    workspace: Path | str,
    *,
    mode: RunMode,
    code: str | None = None,
    script_path: Path | str | None = None,
    experiment_name: str | None = None,
    input_path: Path | str | None = None,
    config: Mapping[str, object] | None = None,
    selection: Mapping[str, object] | None = None,
    auto_start: bool = False,
    timeout_s: float | None = None,
) -> SolidifiedRunResult:
    """先在本地校验边界，再向工程持久化 Kernel 后端提交并固化运行。"""
    if timeout_s is not None and (
        isinstance(timeout_s, bool) or not math.isfinite(float(timeout_s)) or float(timeout_s) <= 0
    ):
        raise ValueError("timeout_s 必须为正有限数值")

    validated = validate_submission(
        workspace,
        mode=mode,
        code=code,
        script_path=script_path,
        experiment_name=experiment_name,
        input_path=input_path,
        config=config,
        selection=selection,
    )
    if auto_start:
        start_backend(validated.workspace, timeout_s=DEFAULT_START_TIMEOUT_S)
    _ws, _name, record = _require_live_record(validated.workspace)

    body: dict[str, object] = {
        "mode": mode,
        "experiment_name": validated.experiment_name,
        "config": validated.user_config,
        "selection": validated.selection,
    }
    if timeout_s is not None:
        body["timeout_s"] = float(timeout_s)
    if mode == "snippet":
        body["code"] = validated.code_text
    else:
        body["script_path"] = validated.source_rel_path
    if validated.input_source_path is not None:
        body["input_path"] = str(validated.input_source_path)

    http_timeout = (DEFAULT_EXECUTE_TIMEOUT_S if timeout_s is None else float(timeout_s)) + 15.0
    data = _request_backend(
        record,
        "POST",
        "/v1/runs/submit",
        json_body=body,
        timeout_s=http_timeout,
    )
    return _deserialize_solidified_run(data)


def submit_snippet(
    workspace: Path | str,
    code: str,
    *,
    experiment_name: str | None = None,
    input_path: Path | str | None = None,
    config: Mapping[str, object] | None = None,
    selection: Mapping[str, object] | None = None,
    auto_start: bool = False,
    timeout_s: float | None = None,
) -> SolidifiedRunResult:
    """在授权工程的持久化 Kernel 中执行临时代码片段并固化完整运行记录。"""
    return _submit_via_backend(
        workspace,
        mode="snippet",
        code=code,
        experiment_name=experiment_name,
        input_path=input_path,
        config=config,
        selection=selection,
        auto_start=auto_start,
        timeout_s=timeout_s,
    )


def submit_script(
    workspace: Path | str,
    script_path: Path | str,
    *,
    experiment_name: str | None = None,
    input_path: Path | str | None = None,
    config: Mapping[str, object] | None = None,
    selection: Mapping[str, object] | None = None,
    auto_start: bool = False,
    timeout_s: float | None = None,
) -> SolidifiedRunResult:
    """在授权工程的持久化 Kernel 中执行正式脚本并固化独立快照与运行记录。"""
    return _submit_via_backend(
        workspace,
        mode="script",
        script_path=script_path,
        experiment_name=experiment_name,
        input_path=input_path,
        config=config,
        selection=selection,
        auto_start=auto_start,
        timeout_s=timeout_s,
    )
