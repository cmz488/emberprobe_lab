"""并行后台分析任务公开模型、受控快照持久化只读加载与统一任务客户端（T16 / A3 / A4）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import numpy as np

from emberlab.data import Channel, QualityFlag, Session, SessionBoundary
from emberlab.isolation import (
    BoundaryViolationError,
    ProjectAuthorizationError,
    load_execution_policy,
    redact_external_path,
    validate_project_file_path,
    validate_script_path,
)
from emberlab.kernel_backend import (
    DEFAULT_REQUEST_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    BackendNotRunningError,
    BackendOperationError,
    KernelBackendError,
    _probe_live_backend,
    _read_backend_record,
    _request_backend,
    _require_live_record,
    start_backend,
    validate_authorized_project,
)
from emberlab.run_store import (
    _atomic_write_bytes,
    _atomic_write_json,
    _is_path_within,
    _resolve_safe_run_subpath,
)
from emberlab.stream_resilience import GapPolicy
from emberlab.window import ChannelSeries, Window, _build_values_array, _readonly_array

BACKGROUND_TASK_SCHEMA_VERSION = 1
TASKS_SUBDIR_NAME = "tasks"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_TASK_POLL_INTERVAL_S = 0.05
DEFAULT_TASK_PULL_TIMEOUT_MS = 100
DEFAULT_TASK_MAX_RESULTS = 256

BackgroundTaskMode = Literal["snapshot", "rolling", "cumulative"]
BackgroundTaskSourceKind = Literal["bridge_live", "recording"]
BackgroundTaskState = Literal[
    "running",
    "paused",
    "awaiting_reconfirm",
    "stopped",
    "completed",
    "failed",
]
BackgroundTaskControlAction = Literal["pause", "resume", "confirm_recovery", "stop"]

VALID_TASK_MODES = frozenset({"snapshot", "rolling", "cumulative"})
VALID_TASK_SOURCE_KINDS = frozenset({"bridge_live", "recording"})
VALID_TASK_STATES = frozenset(
    {"running", "paused", "awaiting_reconfirm", "stopped", "completed", "failed"}
)
VALID_GAP_POLICIES = frozenset({"latest", "complete", "stop"})
TERMINAL_BACKGROUND_STATES = frozenset({"stopped", "completed", "failed"})


def utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def sha256_bytes(data: bytes) -> str:
    """计算字节序列的十六进制 SHA-256 摘要。"""
    return hashlib.sha256(data).hexdigest()


def new_task_id() -> str:
    """生成工程内统一格式的后台任务标识（复用 T18 task_id 空间）。"""
    return f"task-{uuid.uuid4().hex[:12]}"


def validate_task_id(task_id: str) -> str:
    """校验 task_id 合法性并拒绝路径穿越与空白字符。"""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id.strip()):
        raise ValueError(f"非法的 task_id：{task_id!r}")
    return task_id.strip()


def resolve_tasks_dir(workspace: Path) -> Path:
    """定位并校验工程受控任务持久化目录位于 runs_dir/tasks 内且非符号链接。"""
    policy = load_execution_policy(workspace)
    runs_dir = policy.paths.runs_dir
    if runs_dir.is_symlink():
        raise BoundaryViolationError(
            "拒绝使用符号链接作为工程 runs 目录。",
            code="SYMLINK_ESCAPE_REJECTED",
        )
    tasks_dir = runs_dir / TASKS_SUBDIR_NAME
    if tasks_dir.is_symlink():
        raise BoundaryViolationError(
            f"拒绝访问符号链接任务目录：{redact_external_path(tasks_dir, policy.workspace)}",
            code="SYMLINK_ESCAPE_REJECTED",
        )
    resolved = tasks_dir.resolve(strict=False)
    if not _is_path_within(resolved, runs_dir.resolve(strict=False)):
        raise BoundaryViolationError(
            "任务持久化目录越出工程 runs_dir 边界。",
            code="ARTIFACT_OUTSIDE_RUNS_DIR",
        )
    return resolved


def ensure_tasks_dir(workspace: Path) -> Path:
    """确保授权工程受控任务持久化目录存在并返回其规范路径。"""
    tasks_dir = resolve_tasks_dir(workspace)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    return tasks_dir


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """在同一目录内使用临时文件原子写入目标字节文件。"""
    _atomic_write_bytes(path, data)


def atomic_write_json(path: Path, payload: object) -> None:
    """将 JSON 对象原子落盘为 UTF-8 文件。"""
    _atomic_write_json(path, payload)


def _float_or_none(val: float) -> float | None:
    """将有限浮点保留为 float，NaN 转为 None 便于严格 JSON 序列化。"""
    return None if math.isnan(val) else float(val)


def _serialize_series_for_worker(series: ChannelSeries) -> dict[str, object]:
    """将单通道只读序列编码为严格可 JSON 序列化的传输载荷。"""
    return {
        "channel": series.channel.to_dict(),
        "timestamps": [float(v) for v in series.timestamps.tolist()],
        "raw_values": list(series.raw_values),
        "valid_mask": [bool(v) for v in series.valid_mask.tolist()],
        "missing_mask": [bool(v) for v in series.missing_mask.tolist()],
        "batch_seqs": [int(v) for v in series.batch_seqs.tolist()],
        "probe_read_at": [_float_or_none(float(v)) for v in series.probe_read_at.tolist()],
        "host_received_at": [_float_or_none(float(v)) for v in series.host_received_at.tolist()],
    }


def serialize_window_for_worker(window: Window) -> dict[str, object]:
    """将不可变 Window 无损序列化为发往隔离任务子进程的 JSON 载荷。"""
    return {
        "snapshot_id": window.snapshot_id,
        "dataset_id": window.dataset_id,
        "source_ref": window.source_ref,
        "session": window.session.to_dict(),
        "channels": {cid: ch.to_dict() for cid, ch in window.channels.items()},
        "series": {cid: _serialize_series_for_worker(s) for cid, s in window.series.items()},
        "time_range": (
            None if window.time_range is None else [window.time_range[0], window.time_range[1]]
        ),
        "sample_count": window.sample_count,
        "valid_count": window.valid_count,
        "missing_count": window.missing_count,
        "valid_fraction": window.valid_fraction,
        "coverage": window.coverage,
        "coverage_computable": window.coverage_computable,
        "quality_flags": list(window.quality_flags),
        "boundaries": [b.to_dict() for b in window.boundaries],
        "batch_seqs": list(window.batch_seqs),
        "spanned_batch_seqs": list(window.spanned_batch_seqs),
        "selection": dict(window.selection),
        "run_id": window.run_id,
        "frozen": window.frozen,
    }


def _deserialize_boundary(raw: Mapping[str, Any]) -> SessionBoundary:
    """从字典反序列化 SessionBoundary。"""
    ts = raw.get("timestamp")
    rec = raw.get("received_at")
    seq = raw.get("batch_seq")
    return SessionBoundary(
        kind=str(raw.get("kind") or "discontinuous"),
        timestamp=float(ts) if isinstance(ts, (int, float)) else None,
        received_at=float(rec) if isinstance(rec, (int, float)) else None,
        reason=str(raw.get("reason") or ""),
        batch_seq=int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None,
    )


def _deserialize_channel(raw: Mapping[str, Any]) -> Channel:
    """从字典反序列化 Channel 元数据。"""
    obs = raw.get("observed_since")
    exp_int = raw.get("expected_interval")
    return Channel(
        channel_id=str(raw["channel_id"]),
        name=str(raw.get("name") or raw["channel_id"]),
        variable=str(raw["variable"]),
        value_type=str(raw.get("value_type") or "float64"),
        unit=str(raw["unit"]) if raw.get("unit") is not None else None,
        quantity=str(raw["quantity"]) if raw.get("quantity") is not None else None,
        observed_since=float(obs) if isinstance(obs, (int, float)) else None,
        expected_interval=float(exp_int) if isinstance(exp_int, (int, float)) else None,
    )


def _deserialize_session(raw: Mapping[str, Any]) -> Session:
    """从字典反序列化 Session 元数据。"""
    raw_bounds = raw.get("boundaries", [])
    bounds = tuple(_deserialize_boundary(item) for item in raw_bounds if isinstance(item, Mapping))
    return Session(
        session_id=str(raw["session_id"]),
        source_id=str(raw.get("source_id") or "emberprobe://unknown"),
        source_kind=str(raw.get("source_kind") or "bridge_live"),
        version=str(raw.get("version") or "1"),
        clock_source=str(raw.get("clock_source") or "unknown"),
        time_unit=str(raw.get("time_unit") or "s"),
        status=str(raw.get("status") or "active"),
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        boundaries=bounds,
    )


def _deserialize_series_for_worker(raw: Mapping[str, Any]) -> ChannelSeries:
    """从传输载荷重构只读 NumPy ChannelSeries。"""
    channel = _deserialize_channel(raw["channel"])
    raw_values = tuple(raw.get("raw_values", ()))
    timestamps = _readonly_array([float(v) for v in raw.get("timestamps", ())], np.float64)
    values = _build_values_array(channel, raw_values)
    valid_mask = _readonly_array([bool(v) for v in raw.get("valid_mask", ())], np.bool_)
    missing_mask = _readonly_array([bool(v) for v in raw.get("missing_mask", ())], np.bool_)
    batch_seqs = _readonly_array([int(v) for v in raw.get("batch_seqs", ())], np.int64)
    probe_read = _readonly_array(
        [np.nan if v is None else float(v) for v in raw.get("probe_read_at", ())],
        np.float64,
    )
    host_recv = _readonly_array(
        [np.nan if v is None else float(v) for v in raw.get("host_received_at", ())],
        np.float64,
    )
    return ChannelSeries(
        channel=channel,
        timestamps=timestamps,
        values=values,
        raw_values=raw_values,
        valid_mask=valid_mask,
        missing_mask=missing_mask,
        batch_seqs=batch_seqs,
        host_received_at=host_recv,
        probe_read_at=probe_read,
    )


def deserialize_window_for_worker(payload: Mapping[str, Any]) -> Window:
    """在隔离任务子进程内将 JSON 载荷还原为等价的不可变 Window 对象。"""
    session = _deserialize_session(payload["session"])
    raw_channels = payload.get("channels", {})
    channels = {
        str(cid): _deserialize_channel(ch)
        for cid, ch in raw_channels.items()
        if isinstance(ch, Mapping)
    }
    raw_series = payload.get("series", {})
    series = {
        str(cid): _deserialize_series_for_worker(item)
        for cid, item in raw_series.items()
        if isinstance(item, Mapping)
    }
    raw_tr = payload.get("time_range")
    time_range = (
        (float(raw_tr[0]), float(raw_tr[1]))
        if isinstance(raw_tr, list) and len(raw_tr) == 2
        else None
    )
    raw_bounds = payload.get("boundaries", [])
    boundaries = tuple(
        _deserialize_boundary(item) for item in raw_bounds if isinstance(item, Mapping)
    )
    raw_vf = payload.get("valid_fraction")
    raw_cov = payload.get("coverage")
    flags: tuple[QualityFlag, ...] = tuple(payload.get("quality_flags", ()))
    return Window(
        snapshot_id=str(payload["snapshot_id"]),
        dataset_id=str(payload["dataset_id"]) if payload.get("dataset_id") is not None else None,
        source_ref=str(payload.get("source_ref") or ""),
        session=session,
        channels=channels,
        series=series,
        time_range=time_range,
        sample_count=int(payload.get("sample_count") or 0),
        valid_count=int(payload.get("valid_count") or 0),
        missing_count=int(payload.get("missing_count") or 0),
        valid_fraction=float(raw_vf) if isinstance(raw_vf, (int, float)) else None,
        coverage=float(raw_cov) if isinstance(raw_cov, (int, float)) else None,
        coverage_computable=bool(payload.get("coverage_computable", False)),
        quality_flags=flags,
        boundaries=boundaries,
        batch_seqs=tuple(int(s) for s in payload.get("batch_seqs", ())),
        selection=dict(payload.get("selection") or {}),
        run_id=str(payload["run_id"]) if payload.get("run_id") is not None else None,
        frozen=bool(payload.get("frozen", True)),
        spanned_batch_seqs=tuple(int(s) for s in payload.get("spanned_batch_seqs", ())),
    )


@dataclass(frozen=True)
class BackgroundTaskError:
    """后台任务执行过程中捕获的脱敏结构化异常信息。"""

    ename: str
    evalue: str
    traceback: tuple[str, ...] = ()
    occurred_at: str = ""

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "ename": self.ename,
            "evalue": self.evalue,
            "traceback": list(self.traceback),
            "occurred_at": self.occurred_at,
        }


@dataclass(frozen=True)
class BackgroundTaskEvent:
    """后台任务生命周期与状态变更审计事件。"""

    timestamp: str
    kind: str
    message: str
    actor: str = "system"

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "message": self.message,
            "actor": self.actor,
        }


@dataclass(frozen=True)
class BackgroundTaskResult:
    """后台任务产出的单次窗口/快照/累积分析结果，包含输入范围、质量与脱敏输出。"""

    result_id: str
    task_id: str
    sequence: int
    mode: BackgroundTaskMode
    segment_id: str
    session_id: str
    firmware: str | None
    clock_source: str
    time_unit: str
    window_snapshot_id: str
    batch_seqs: tuple[int, ...] = ()
    time_range: tuple[float, float] | None = None
    step_time_range: tuple[float, float] | None = None
    cumulative_time_range: tuple[float, float] | None = None
    sample_count: int = 0
    valid_count: int = 0
    missing_count: int = 0
    cumulative_sample_count: int | None = None
    cumulative_valid_count: int | None = None
    cumulative_batch_count: int | None = None
    coverage: float | None = None
    coverage_computable: bool = False
    quality_flags: tuple[str, ...] = ()
    is_stale: bool = False
    last_valid_sample_time: float | None = None
    last_valid_result_at: str | None = None
    statistics: Mapping[str, object] = field(default_factory=dict)
    custom_output: Mapping[str, object] | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    diagnostics: tuple[str, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的单次任务结果字典。"""
        return {
            "result_id": self.result_id,
            "task_id": self.task_id,
            "sequence": self.sequence,
            "mode": self.mode,
            "segment_id": self.segment_id,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "window_snapshot_id": self.window_snapshot_id,
            "batch_seqs": list(self.batch_seqs),
            "time_range": None if self.time_range is None else list(self.time_range),
            "step_time_range": (
                None if self.step_time_range is None else list(self.step_time_range)
            ),
            "cumulative_time_range": (
                None if self.cumulative_time_range is None else list(self.cumulative_time_range)
            ),
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "cumulative_sample_count": self.cumulative_sample_count,
            "cumulative_valid_count": self.cumulative_valid_count,
            "cumulative_batch_count": self.cumulative_batch_count,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "is_stale": self.is_stale,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "statistics": dict(self.statistics),
            "custom_output": None if self.custom_output is None else dict(self.custom_output),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "truncated": self.truncated,
            "diagnostics": list(self.diagnostics),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class BackgroundTaskSummary:
    """统一任务列表中的轻量状态摘要（兼容 T18 隔离任务与 T16 三模式任务）。"""

    task_id: str
    name: str
    kind: str
    mode: BackgroundTaskMode | None
    source_kind: BackgroundTaskSourceKind | None
    state: BackgroundTaskState
    pause_reason: str | None
    gap_policy: GapPolicy | None
    batch_size: int | None
    window_size: int | None
    source_script_path: str | None
    artifact_path: str
    code_sha256: str
    pid: int
    result_count: int
    is_stale: bool
    stale_reason: str | None
    has_error: bool
    last_error: str | None
    last_valid_sample_time: float | None
    last_valid_result_at: str | None
    created_at: str
    updated_at: str
    finished_at: str | None = None
    session_id: str | None = None
    firmware: str | None = None
    pending_reconfirm: bool = False
    summary: str = ""

    @property
    def status(self) -> BackgroundTaskState:
        """提供与 T18 IsolatedTaskInfo.status 对齐的只读别名。"""
        return self.state

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的摘要字典。"""
        return {
            "task_id": self.task_id,
            "name": self.name,
            "kind": self.kind,
            "mode": self.mode,
            "source_kind": self.source_kind,
            "status": self.state,
            "state": self.state,
            "pause_reason": self.pause_reason,
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "window_size": self.window_size,
            "script_path": self.source_script_path,
            "source_script_path": self.source_script_path,
            "artifact_path": self.artifact_path,
            "code_sha256": self.code_sha256,
            "pid": self.pid,
            "result_count": self.result_count,
            "is_stale": self.is_stale,
            "stale_reason": self.stale_reason,
            "has_error": self.has_error,
            "last_error": self.last_error,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "pending_reconfirm": self.pending_reconfirm,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class BackgroundTaskDetail:
    """工程后台任务完整详情（同时兼容 T16 流式分析任务与 T18 通用隔离任务）。"""

    schema_version: int
    task_id: str
    name: str
    kind: str
    mode: BackgroundTaskMode | None
    source_kind: BackgroundTaskSourceKind | None
    state: BackgroundTaskState
    pause_reason: str | None
    workspace: Path
    project_name: str
    task_dir: Path
    artifact_path: str
    backend_id: str
    pid: int
    gap_policy: GapPolicy | None
    batch_size: int | None
    window_size: int | None
    stale_after_s: float | None
    channels: tuple[str, ...]
    source_script_path: str | None
    code_snapshot_file: str
    code_sha256: str
    config_snapshot_file: str
    user_config: Mapping[str, object]
    input_path: str | None
    created_at: str
    updated_at: str
    finished_at: str | None
    session_id: str | None
    firmware: str | None
    segment_id: str | None
    segment_count: int
    result_count: int
    quality_flags: tuple[str, ...]
    is_stale: bool
    stale_reason: str | None
    coverage: float | None
    coverage_computable: bool
    last_valid_sample_time: float | None
    last_valid_result_at: str | None
    last_valid_result_id: str | None
    backlog: Mapping[str, object] | None
    skipped_ranges: tuple[Mapping[str, object], ...]
    backfill_attempts: tuple[Mapping[str, object], ...]
    gap_events: tuple[Mapping[str, object], ...]
    segments: tuple[Mapping[str, object], ...]
    confirmations: tuple[Mapping[str, object], ...]
    pending_confirmation: Mapping[str, object] | None
    error: BackgroundTaskError | None
    last_error: str | None
    latest_result: BackgroundTaskResult | None
    events: tuple[BackgroundTaskEvent, ...]
    summary: str
    raw_result: Mapping[str, object] | None = None
    exit_code: int | None = None
    pause_mode: str = "stream_coordinator"

    @property
    def status(self) -> BackgroundTaskState:
        """提供与 T18 status 字段一致的只读别名。"""
        return self.state

    def read_code_snapshot(self) -> str:
        """只读读取固化在任务目录内的提交时脚本源码快照（校验路径边界且不执行代码）。"""
        if self.mode is None:
            raise ValueError(f"通用隔离任务 {self.task_id} 不包含 T16 快照目录。")
        snap = _resolve_safe_run_subpath(
            self.task_dir,
            self.code_snapshot_file,
            "code_snapshot",
            require_exists=True,
        )
        return snap.read_text(encoding="utf-8")

    def to_summary(self) -> BackgroundTaskSummary:
        """投影为统一任务列表中的轻量任务摘要。"""
        return BackgroundTaskSummary(
            task_id=self.task_id,
            name=self.name,
            kind=self.kind,
            mode=self.mode,
            source_kind=self.source_kind,
            state=self.state,
            pause_reason=self.pause_reason,
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            window_size=self.window_size,
            source_script_path=self.source_script_path,
            artifact_path=self.artifact_path,
            code_sha256=self.code_sha256,
            pid=self.pid,
            result_count=self.result_count,
            is_stale=self.is_stale,
            stale_reason=self.stale_reason,
            has_error=self.error is not None or self.last_error is not None,
            last_error=self.last_error,
            last_valid_sample_time=self.last_valid_sample_time,
            last_valid_result_at=self.last_valid_result_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
            finished_at=self.finished_at,
            session_id=self.session_id,
            firmware=self.firmware,
            pending_reconfirm=self.pending_confirmation is not None,
            summary=self.summary,
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的完整任务详情字典（同时保留 T18 与 T16/T20 字段）。"""
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "name": self.name,
            "kind": self.kind,
            "mode": self.mode,
            "source_kind": self.source_kind,
            "status": self.state,
            "state": self.state,
            "pause_reason": self.pause_reason,
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "task_dir": str(self.task_dir),
            "artifact_path": self.artifact_path,
            "backend_id": self.backend_id,
            "pid": self.pid,
            "pause_mode": self.pause_mode,
            "exit_code": self.exit_code,
            "result": (
                dict(self.raw_result)
                if self.raw_result is not None
                else (None if self.latest_result is None else self.latest_result.to_dict())
            ),
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "window_size": self.window_size,
            "stale_after_s": self.stale_after_s,
            "channels": list(self.channels),
            "script_path": self.source_script_path,
            "source_script_path": self.source_script_path,
            "code_snapshot_file": self.code_snapshot_file,
            "code_sha256": self.code_sha256,
            "config_snapshot_file": self.config_snapshot_file,
            "user_config": dict(self.user_config),
            "input_path": self.input_path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "segment_id": self.segment_id,
            "segment_count": self.segment_count,
            "result_count": self.result_count,
            "quality_flags": list(self.quality_flags),
            "is_stale": self.is_stale,
            "stale_reason": self.stale_reason,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "last_valid_result_id": self.last_valid_result_id,
            "backlog": None if self.backlog is None else dict(self.backlog),
            "skipped_ranges": [dict(item) for item in self.skipped_ranges],
            "backfill_attempts": [dict(item) for item in self.backfill_attempts],
            "gap_events": [dict(item) for item in self.gap_events],
            "segments": [dict(item) for item in self.segments],
            "confirmations": [dict(item) for item in self.confirmations],
            "pending_confirmation": (
                None if self.pending_confirmation is None else dict(self.pending_confirmation)
            ),
            "error": None if self.error is None else self.error.to_dict(),
            "last_error": self.last_error,
            "latest_result": None if self.latest_result is None else self.latest_result.to_dict(),
            "events": [ev.to_dict() for ev in self.events],
            "summary": self.summary,
        }


@dataclass(frozen=True)
class BackgroundTaskControlResult:
    """对单个后台任务执行暂停、恢复、确认分段恢复或停止后的状态变化结果。"""

    task_id: str
    action: BackgroundTaskControlAction
    previous_state: BackgroundTaskState
    state: BackgroundTaskState
    impact_summary: str
    task: BackgroundTaskDetail
    confirmation: Mapping[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的控制结果字典。"""
        return {
            "task_id": self.task_id,
            "action": self.action,
            "previous_state": self.previous_state,
            "state": self.state,
            "status": self.state,
            "impact_summary": self.impact_summary,
            "task": self.task.to_dict(),
            "confirmation": None if self.confirmation is None else dict(self.confirmation),
        }


def _parse_optional_pair(raw: object) -> tuple[float, float] | None:
    """解析可选二元浮点时间区间。"""
    if isinstance(raw, list) and len(raw) == 2:
        return (float(raw[0]), float(raw[1]))
    return None


def _parse_optional_int(raw: object) -> int | None:
    """解析可选非布尔整数。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return int(raw)
    return None


def _parse_task_error(raw: Any) -> BackgroundTaskError | None:
    """解析落盘或响应中的结构化异常字段。"""
    if not isinstance(raw, Mapping):
        return None
    tb_raw = raw.get("traceback")
    tb_tuple = tuple(str(line) for line in tb_raw) if isinstance(tb_raw, list) else ()
    return BackgroundTaskError(
        ename=str(raw.get("ename") or "Exception"),
        evalue=str(raw.get("evalue") or ""),
        traceback=tb_tuple,
        occurred_at=str(raw.get("occurred_at") or ""),
    )


def _parse_task_event(raw: Any) -> BackgroundTaskEvent:
    """解析单条任务审计事件。"""
    if not isinstance(raw, Mapping):
        raise ValueError("任务事件条目必须为对象。")
    return BackgroundTaskEvent(
        timestamp=str(raw.get("timestamp") or ""),
        kind=str(raw.get("kind") or "event"),
        message=str(raw.get("message") or ""),
        actor=str(raw.get("actor") or "system"),
    )


def deserialize_task_result(raw: Mapping[str, Any]) -> BackgroundTaskResult:
    """将字典反序列化为 BackgroundTaskResult。"""
    raw_cov = raw.get("coverage")
    raw_lvst = raw.get("last_valid_sample_time")
    raw_custom = raw.get("custom_output")
    raw_stats = raw.get("statistics")
    mode = raw.get("mode", "rolling")
    if mode not in VALID_TASK_MODES:
        mode = "rolling"
    return BackgroundTaskResult(
        result_id=str(raw["result_id"]),
        task_id=str(raw["task_id"]),
        sequence=int(raw.get("sequence") or 0),
        mode=mode,  # type: ignore[arg-type]
        segment_id=str(raw.get("segment_id") or ""),
        session_id=str(raw.get("session_id") or ""),
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        clock_source=str(raw.get("clock_source") or "unknown"),
        time_unit=str(raw.get("time_unit") or "s"),
        window_snapshot_id=str(raw.get("window_snapshot_id") or ""),
        batch_seqs=tuple(int(seq) for seq in raw.get("batch_seqs", [])),
        time_range=_parse_optional_pair(raw.get("time_range")),
        step_time_range=_parse_optional_pair(raw.get("step_time_range")),
        cumulative_time_range=_parse_optional_pair(raw.get("cumulative_time_range")),
        sample_count=int(raw.get("sample_count") or 0),
        valid_count=int(raw.get("valid_count") or 0),
        missing_count=int(raw.get("missing_count") or 0),
        cumulative_sample_count=_parse_optional_int(raw.get("cumulative_sample_count")),
        cumulative_valid_count=_parse_optional_int(raw.get("cumulative_valid_count")),
        cumulative_batch_count=_parse_optional_int(raw.get("cumulative_batch_count")),
        coverage=float(raw_cov) if isinstance(raw_cov, (int, float)) else None,
        coverage_computable=bool(raw.get("coverage_computable", False)),
        quality_flags=tuple(str(flag) for flag in raw.get("quality_flags", [])),
        is_stale=bool(raw.get("is_stale", False)),
        last_valid_sample_time=float(raw_lvst) if isinstance(raw_lvst, (int, float)) else None,
        last_valid_result_at=(
            str(raw["last_valid_result_at"]) if raw.get("last_valid_result_at") else None
        ),
        statistics=dict(raw_stats) if isinstance(raw_stats, Mapping) else {},
        custom_output=dict(raw_custom) if isinstance(raw_custom, Mapping) else None,
        stdout=str(raw.get("stdout") or ""),
        stderr=str(raw.get("stderr") or ""),
        truncated=bool(raw.get("truncated", False)),
        diagnostics=tuple(str(item) for item in raw.get("diagnostics", [])),
        created_at=str(raw.get("created_at") or ""),
    )


def _dict_tuple(raw: Any) -> tuple[Mapping[str, object], ...]:
    """将列表中的映射条目规整为不可变元组。"""
    if not isinstance(raw, list):
        return ()
    return tuple(dict(item) for item in raw if isinstance(item, Mapping))


def _parse_task_mode_and_policy(
    raw: Mapping[str, Any],
) -> tuple[
    str,
    BackgroundTaskMode | None,
    BackgroundTaskSourceKind | None,
    GapPolicy | None,
    int | None,
]:
    """区分 T16 流式分析任务与 T18 通用隔离任务并严格校验 T16 必填枚举字段。"""
    kind = str(raw.get("kind") or "background_analysis")
    mode = raw.get("mode")
    source_kind = raw.get("source_kind")
    is_stream = kind == "background_analysis" or mode is not None
    if not is_stream:
        return (kind, None, None, None, None)
    gap_policy = raw.get("gap_policy", "latest")
    if mode not in VALID_TASK_MODES:
        raise ValueError(f"非法的后台任务模式：{mode!r}")
    if source_kind not in VALID_TASK_SOURCE_KINDS:
        raise ValueError(f"非法的后台任务数据源类型：{source_kind!r}")
    if gap_policy not in VALID_GAP_POLICIES:
        raise ValueError(f"非法的缺失策略：{gap_policy!r}")
    return (
        kind,
        mode,  # type: ignore[return-value]
        source_kind,  # type: ignore[return-value]
        gap_policy,  # type: ignore[return-value]
        int(raw.get("batch_size") or 1),
    )


def deserialize_task_detail(raw: Mapping[str, Any]) -> BackgroundTaskDetail:
    """将后端响应或落盘字典反序列化为 BackgroundTaskDetail（兼容 T16 与 T18 通用任务）。"""
    state = raw.get("state") or raw.get("status")
    if state not in VALID_TASK_STATES:
        raise ValueError(f"非法的后台任务状态：{state!r}")
    kind, mode, source_kind, gap_policy, batch_size = _parse_task_mode_and_policy(raw)

    raw_latest = raw.get("latest_result")
    latest_res = deserialize_task_result(raw_latest) if isinstance(raw_latest, Mapping) else None
    raw_res = raw.get("result")
    raw_exec_result = raw_res if mode is None and isinstance(raw_res, Mapping) else None
    raw_err = raw.get("error")
    if raw_err is None and raw_exec_result is not None:
        raw_err = raw_exec_result.get("error")
    parsed_error = _parse_task_error(raw_err)
    last_error = str(raw["last_error"]) if raw.get("last_error") else None
    if last_error is None and parsed_error is not None:
        last_error = f"{parsed_error.ename}: {parsed_error.evalue}"

    raw_cov = raw.get("coverage")
    raw_lvst = raw.get("last_valid_sample_time")
    raw_stale_after = raw.get("stale_after_s")
    raw_backlog = raw.get("backlog")
    raw_pending = raw.get("pending_confirmation")
    raw_events = raw.get("events", [])
    events = (
        tuple(_parse_task_event(item) for item in raw_events)
        if isinstance(raw_events, list)
        else ()
    )
    script_src = raw.get("source_script_path")
    if script_src is None:
        script_src = raw.get("script_path")
    ws_str = str(raw.get("workspace") or ".")
    tdir_str = str(raw.get("task_dir") or ws_str)

    return BackgroundTaskDetail(
        schema_version=int(raw.get("schema_version", BACKGROUND_TASK_SCHEMA_VERSION)),
        task_id=validate_task_id(str(raw["task_id"])),
        name=str(raw.get("name") or raw["task_id"]),
        kind=kind,
        mode=mode,
        source_kind=source_kind,
        state=state,  # type: ignore[arg-type]
        pause_reason=str(raw["pause_reason"]) if raw.get("pause_reason") is not None else None,
        workspace=Path(ws_str),
        project_name=str(raw.get("project_name") or ""),
        task_dir=Path(tdir_str),
        artifact_path=str(raw.get("artifact_path") or ""),
        backend_id=str(raw.get("backend_id") or ""),
        pid=int(raw.get("pid") or 0),
        gap_policy=gap_policy,
        batch_size=batch_size,
        window_size=_parse_optional_int(raw.get("window_size")),
        stale_after_s=(
            float(raw_stale_after) if isinstance(raw_stale_after, (int, float)) else None
        ),
        channels=tuple(str(c) for c in raw.get("channels", [])),
        source_script_path=str(script_src) if script_src is not None else None,
        code_snapshot_file=str(raw.get("code_snapshot_file") or "snapshot/code.py"),
        code_sha256=str(raw.get("code_sha256") or ""),
        config_snapshot_file=str(raw.get("config_snapshot_file") or "snapshot/config.json"),
        user_config=dict(raw.get("user_config") or {}),
        input_path=str(raw["input_path"]) if raw.get("input_path") is not None else None,
        created_at=str(raw.get("created_at") or ""),
        updated_at=str(raw.get("updated_at") or ""),
        finished_at=str(raw["finished_at"]) if raw.get("finished_at") else None,
        session_id=str(raw["session_id"]) if raw.get("session_id") else None,
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        segment_id=str(raw["segment_id"]) if raw.get("segment_id") else None,
        segment_count=int(raw.get("segment_count") or 0),
        result_count=int(raw.get("result_count") or 0),
        quality_flags=tuple(str(f) for f in raw.get("quality_flags", [])),
        is_stale=bool(raw.get("is_stale", False)),
        stale_reason=str(raw["stale_reason"]) if raw.get("stale_reason") else None,
        coverage=float(raw_cov) if isinstance(raw_cov, (int, float)) else None,
        coverage_computable=bool(raw.get("coverage_computable", False)),
        last_valid_sample_time=float(raw_lvst) if isinstance(raw_lvst, (int, float)) else None,
        last_valid_result_at=(
            str(raw["last_valid_result_at"]) if raw.get("last_valid_result_at") else None
        ),
        last_valid_result_id=(
            str(raw["last_valid_result_id"]) if raw.get("last_valid_result_id") else None
        ),
        backlog=dict(raw_backlog) if isinstance(raw_backlog, Mapping) else None,
        skipped_ranges=_dict_tuple(raw.get("skipped_ranges")),
        backfill_attempts=_dict_tuple(raw.get("backfill_attempts")),
        gap_events=_dict_tuple(raw.get("gap_events")),
        segments=_dict_tuple(raw.get("segments")),
        confirmations=_dict_tuple(raw.get("confirmations")),
        pending_confirmation=dict(raw_pending) if isinstance(raw_pending, Mapping) else None,
        error=parsed_error,
        last_error=last_error,
        latest_result=latest_res,
        events=events,
        summary=str(raw.get("summary") or ""),
        raw_result=dict(raw_exec_result) if raw_exec_result is not None else None,
        exit_code=_parse_optional_int(raw.get("exit_code")),
        pause_mode=str(
            raw.get("pause_mode")
            or ("stream_coordinator" if mode is not None else "cooperative_checkpoint")
        ),
    )


def deserialize_task_summary(raw: Mapping[str, Any]) -> BackgroundTaskSummary:
    """将统一任务列表项反序列化为 BackgroundTaskSummary（兼容 T18 与 T16 任务）。"""
    raw_lvst = raw.get("last_valid_sample_time")
    raw_state = raw.get("state") or raw.get("status") or "failed"
    state = raw_state if raw_state in VALID_TASK_STATES else "failed"
    raw_mode = raw.get("mode")
    mode = raw_mode if raw_mode in VALID_TASK_MODES else None
    raw_source = raw.get("source_kind")
    source_kind = raw_source if raw_source in VALID_TASK_SOURCE_KINDS else None
    raw_gp = raw.get("gap_policy")
    gap_policy = raw_gp if raw_gp in VALID_GAP_POLICIES else None
    script_src = raw.get("source_script_path")
    if script_src is None:
        script_src = raw.get("script_path")
    return BackgroundTaskSummary(
        task_id=validate_task_id(str(raw["task_id"])),
        name=str(raw.get("name") or raw["task_id"]),
        kind=str(raw.get("kind") or "script"),
        mode=mode,  # type: ignore[arg-type]
        source_kind=source_kind,  # type: ignore[arg-type]
        state=state,  # type: ignore[arg-type]
        pause_reason=str(raw["pause_reason"]) if raw.get("pause_reason") is not None else None,
        gap_policy=gap_policy,  # type: ignore[arg-type]
        batch_size=_parse_optional_int(raw.get("batch_size")),
        window_size=_parse_optional_int(raw.get("window_size")),
        source_script_path=str(script_src) if script_src is not None else None,
        artifact_path=str(raw.get("artifact_path") or ""),
        code_sha256=str(raw.get("code_sha256") or ""),
        pid=int(raw.get("pid") or 0),
        result_count=int(raw.get("result_count") or 0),
        is_stale=bool(raw.get("is_stale", False)),
        stale_reason=str(raw["stale_reason"]) if raw.get("stale_reason") else None,
        has_error=bool(raw.get("has_error", False) or raw.get("last_error")),
        last_error=str(raw["last_error"]) if raw.get("last_error") else None,
        last_valid_sample_time=float(raw_lvst) if isinstance(raw_lvst, (int, float)) else None,
        last_valid_result_at=(
            str(raw["last_valid_result_at"]) if raw.get("last_valid_result_at") else None
        ),
        created_at=str(raw.get("created_at") or ""),
        updated_at=str(raw.get("updated_at") or ""),
        finished_at=str(raw["finished_at"]) if raw.get("finished_at") else None,
        session_id=str(raw["session_id"]) if raw.get("session_id") else None,
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        pending_reconfirm=bool(raw.get("pending_reconfirm", False)),
        summary=str(raw.get("summary") or ""),
    )


def _load_json_dict_readonly(path: Path, label: str) -> dict[str, Any]:
    """严格只读加载普通 JSON 文件，拒绝符号链接或畸形顶层结构。"""
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"任务持久化文件缺失或非法：{label}（{path.name}）")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"任务持久化文件读取失败：{label}（{exc}）") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"任务持久化文件顶层必须为 JSON 对象：{label}")
    return parsed


def load_task_detail_offline(workspace: Path | str, task_id: str) -> BackgroundTaskDetail:
    """离线严格只读加载单个持久化后台任务详情（绝不自动执行代码）。"""
    safe_id = validate_task_id(task_id)
    ws_resolved, _project_name = validate_authorized_project(workspace)
    tasks_dir = resolve_tasks_dir(ws_resolved)
    candidate = tasks_dir / safe_id
    if candidate.is_symlink():
        raise BoundaryViolationError(
            f"拒绝访问符号链接任务目录：{safe_id}",
            code="SYMLINK_ESCAPE_REJECTED",
        )
    task_dir = candidate.resolve(strict=False)
    if task_dir.parent != tasks_dir.resolve(strict=False) or not task_dir.is_dir():
        raise ValueError(f"后台任务记录不存在：{safe_id}")

    meta = _load_json_dict_readonly(task_dir / "metadata.json", "metadata.json")
    meta["task_dir"] = str(task_dir)
    meta["workspace"] = str(ws_resolved)
    detail = deserialize_task_detail(meta)
    _resolve_safe_run_subpath(task_dir, detail.code_snapshot_file, "code_snapshot_file")
    _resolve_safe_run_subpath(task_dir, detail.config_snapshot_file, "config_snapshot_file")
    return detail


def load_task_results_offline(
    workspace: Path | str,
    task_id: str,
    *,
    limit: int | None = None,
) -> tuple[BackgroundTaskResult, ...]:
    """离线严格只读加载单个持久化后台任务的历史窗口结果列表。"""
    detail = load_task_detail_offline(workspace, task_id)
    res_path = detail.task_dir / "results.json"
    if not res_path.exists():
        return ()
    data = _load_json_dict_readonly(res_path, "results.json")
    raw_items = data.get("results", [])
    if not isinstance(raw_items, list):
        raise ValueError("results.json 中的 results 必须为列表。")
    parsed = [deserialize_task_result(item) for item in raw_items if isinstance(item, Mapping)]
    if limit is not None and limit >= 0:
        parsed = parsed[-limit:] if limit > 0 else []
    return tuple(parsed)


def _corrupted_task_summary(child: Path, reason: str) -> BackgroundTaskSummary:
    """为损坏或缺失 metadata.json 的任务目录构造显式错误告警摘要，禁止静默隐藏。"""
    raw_name = child.name
    safe_id = raw_name if TASK_ID_RE.fullmatch(raw_name) else f"corrupted-{uuid.uuid4().hex[:8]}"
    return BackgroundTaskSummary(
        task_id=safe_id,
        name=f"<corrupted:{raw_name}>",
        kind="background_analysis",
        mode="snapshot",
        source_kind="recording",
        state="failed",
        pause_reason=None,
        gap_policy="stop",
        batch_size=1,
        window_size=None,
        source_script_path="<corrupted>",
        artifact_path="",
        code_sha256="",
        pid=0,
        result_count=0,
        is_stale=False,
        stale_reason=None,
        has_error=True,
        last_error=f"持久化任务记录损坏（目录 {raw_name}）：{reason}",
        last_valid_sample_time=None,
        last_valid_result_at=None,
        created_at="",
        updated_at="",
        session_id=None,
        firmware=None,
        pending_reconfirm=False,
        summary=f"持久化任务记录损坏：{reason}",
    )


def _try_load_offline_summary(child: Path, workspace: Path) -> BackgroundTaskSummary | None:
    """从单个持久化任务目录只读解析摘要，损坏目录显式返回错误告警条目。"""
    if child.name.startswith("."):
        return None
    if child.is_symlink():
        return _corrupted_task_summary(child, "检测到符号链接任务目录，已拒绝读取")
    if not child.is_dir():
        return None
    meta_path = child / "metadata.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return _corrupted_task_summary(child, "缺少合法的 metadata.json")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["task_dir"] = str(child.resolve())
        meta["workspace"] = str(workspace)
        return deserialize_task_detail(meta).to_summary()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError) as exc:
        return _corrupted_task_summary(child, str(exc))


def list_tasks_offline(workspace: Path | str) -> tuple[BackgroundTaskSummary, ...]:
    """按创建时间倒序离线只读列出工程内全部持久化后台任务摘要。"""
    ws_resolved, _project_name = validate_authorized_project(workspace)
    tasks_dir = resolve_tasks_dir(ws_resolved)
    if not tasks_dir.is_dir():
        return ()
    items: list[BackgroundTaskSummary] = []
    for child in tasks_dir.iterdir():
        summary = _try_load_offline_summary(child, ws_resolved)
        if summary is not None:
            items.append(summary)
    items.sort(key=lambda item: (item.created_at, item.task_id), reverse=True)
    return tuple(items)


def _try_live_record(workspace: Path | str) -> tuple[Path, str, Any | None]:
    """检测授权工程后端是否在线，在线时返回内部记录，离线时返回 None。"""
    resolved, project_name = validate_authorized_project(workspace)
    record, parse_err = _read_backend_record(resolved)
    if parse_err is not None or record is None:
        return (resolved, project_name, None)
    live = _probe_live_backend(resolved, project_name, record)
    return (resolved, project_name, record if live is not None else None)


def _validate_positive_optional_float(value: float | None, label: str) -> float | None:
    """校验可选正有限浮点数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为正有限数值。")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{label} 必须为正有限数值。")
    return numeric


def _validate_nonneg_float(value: float, label: str) -> float:
    """校验非负有限浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为非负有限数值。")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{label} 必须为非负有限数值。")
    return numeric


def _validate_finite_optional_float(value: float | None, label: str) -> float | None:
    """校验可选有限浮点数（用于时间范围上下界）。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为有限数值。")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} 必须为有限数值。")
    return numeric


def _validate_positive_optional_int(value: int | None, label: str) -> int | None:
    """校验可选正整数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数。")
    return value


def _validate_submit_code_or_script(
    workspace: Path,
    script_path: Path | str | None,
    code: str | None,
) -> tuple[str | None, str | None]:
    """前置校验必须且仅提供受控脚本路径或代码片段之一，返回 (rel_script, code)。"""
    has_script = script_path is not None
    has_code = code is not None
    if has_script == has_code:
        raise ValueError("必须且仅能指定 script_path 或 code 其中之一。")
    policy = load_execution_policy(workspace)
    if script_path is not None:
        resolved = validate_script_path(policy, script_path)
        rel = Path(os.path.relpath(str(resolved), str(policy.workspace))).as_posix()
        return (rel, None)
    assert code is not None
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code 必须为非空字符串。")
    return (None, code)


def _validate_submit_input_and_channels(
    workspace: Path,
    input_path: Path | str | None,
    channels: Sequence[str] | None,
) -> tuple[BackgroundTaskSourceKind, str | None, list[str]]:
    """前置校验输入录制文件路径归属当前工程且实时源通道非空。"""
    resolved_input: str | None = None
    if input_path is not None:
        policy = load_execution_policy(workspace)
        validated_in = validate_project_file_path(policy, input_path, allow_missing=False)
        if not validated_in.is_file():
            raise BoundaryViolationError(
                f"输入录制路径不是普通文件：{redact_external_path(input_path, policy.workspace)}",
                code="INVALID_PATH",
            )
        resolved_input = Path(os.path.relpath(str(validated_in), str(policy.workspace))).as_posix()

    if channels is not None and isinstance(channels, str):
        raise ValueError("channels 必须为通道标识序列而非单个字符串。")
    normalized_channels = [
        item.strip() for item in (channels or ()) if isinstance(item, str) and item.strip()
    ]
    source_kind: BackgroundTaskSourceKind = (
        "recording" if resolved_input is not None else "bridge_live"
    )
    if source_kind == "bridge_live" and not normalized_channels:
        raise ValueError("实时后台任务必须提供至少一个 channels 变量/通道标识。")
    return (source_kind, resolved_input, normalized_channels)


def _build_submit_body(
    workspace: Path,
    *,
    script_path: Path | str | None,
    code: str | None,
    mode: BackgroundTaskMode,
    name: str | None,
    channels: Sequence[str] | None,
    input_path: Path | str | None,
    gap_policy: GapPolicy,
    batch_size: int,
    window_size: int | None,
    start_time: float | None,
    end_time: float | None,
    batch_interval_s: float,
    stale_after_s: float | None,
    poll_interval_s: float,
    pull_timeout_ms: int,
    bridge_instance: str | None,
    expected_session_id: str | None,
    config: Mapping[str, object] | None,
    max_results: int,
) -> dict[str, object]:
    """在本地前置校验参数、脚本/输入边界并组装发往 POST /v1/tasks 的请求载荷。"""
    if mode not in VALID_TASK_MODES:
        raise ValueError(f"mode 必须为 snapshot、rolling 或 cumulative：{mode!r}")
    if gap_policy not in VALID_GAP_POLICIES:
        raise ValueError(f"gap_policy 必须为 latest、complete 或 stop：{gap_policy!r}")
    _validate_positive_optional_int(batch_size, "batch_size")
    _validate_positive_optional_int(window_size, "window_size")
    _validate_positive_optional_int(max_results, "max_results")
    _validate_positive_optional_float(stale_after_s, "stale_after_s")
    _validate_positive_optional_float(poll_interval_s, "poll_interval_s")
    _validate_nonneg_float(batch_interval_s, "batch_interval_s")
    valid_start = _validate_finite_optional_float(start_time, "start_time")
    valid_end = _validate_finite_optional_float(end_time, "end_time")
    if valid_start is not None and valid_end is not None and valid_start > valid_end:
        raise ValueError("start_time 不能大于 end_time。")
    if (
        isinstance(pull_timeout_ms, bool)
        or not isinstance(pull_timeout_ms, int)
        or pull_timeout_ms < 0
    ):
        raise ValueError("pull_timeout_ms 必须为非负整数。")

    rel_script, valid_code = _validate_submit_code_or_script(workspace, script_path, code)
    source_kind, resolved_input, normalized_channels = _validate_submit_input_and_channels(
        workspace,
        input_path,
        channels,
    )
    if (valid_start is not None or valid_end is not None) and (
        source_kind != "recording" or mode != "snapshot"
    ):
        raise ValueError(
            "start_time/end_time 仅支持 recording 录制源的 snapshot 模式，"
            "bridge_live 实时流与 rolling/cumulative 模式不支持固定起止时间参数。"
        )
    if source_kind == "bridge_live" and batch_interval_s > 0.0:
        raise ValueError("batch_interval_s 仅支持 recording 录制源控速，bridge_live 不支持该参数。")
    if config is not None and not isinstance(config, Mapping):
        raise ValueError("config 必须为字典对象（Mapping）。")
    user_cfg = dict(config) if config is not None else {}
    json.dumps(user_cfg, ensure_ascii=False, allow_nan=False)

    default_name = Path(rel_script).stem if rel_script else f"{mode}_task"
    payload: dict[str, object] = {
        "name": (name or "").strip() or default_name,
        "mode": mode,
        "source_kind": source_kind,
        "channels": normalized_channels,
        "input_path": resolved_input,
        "gap_policy": gap_policy,
        "batch_size": batch_size,
        "window_size": window_size,
        "start_time": valid_start,
        "end_time": valid_end,
        "batch_interval_s": float(batch_interval_s),
        "stale_after_s": stale_after_s,
        "poll_interval_s": float(poll_interval_s),
        "pull_timeout_ms": pull_timeout_ms,
        "bridge_instance": (
            bridge_instance.strip()
            if isinstance(bridge_instance, str) and bridge_instance.strip()
            else None
        ),
        "expected_session_id": (
            expected_session_id.strip()
            if isinstance(expected_session_id, str) and expected_session_id.strip()
            else None
        ),
        "config": user_cfg,
        "max_results": max_results,
    }
    if rel_script is not None:
        payload["script_path"] = rel_script
    else:
        payload["code"] = valid_code
    return payload


def submit_background_task(
    workspace: Path | str,
    script_path: Path | str | None = None,
    *,
    code: str | None = None,
    mode: BackgroundTaskMode = "rolling",
    name: str | None = None,
    channels: Sequence[str] | None = None,
    input_path: Path | str | None = None,
    gap_policy: GapPolicy = "latest",
    batch_size: int = 1,
    window_size: int | None = None,
    start_time: float | None = None,
    end_time: float | None = None,
    batch_interval_s: float = 0.0,
    stale_after_s: float | None = None,
    poll_interval_s: float = DEFAULT_TASK_POLL_INTERVAL_S,
    pull_timeout_ms: int = DEFAULT_TASK_PULL_TIMEOUT_MS,
    bridge_instance: str | None = None,
    expected_session_id: str | None = None,
    config: Mapping[str, object] | None = None,
    max_results: int = DEFAULT_TASK_MAX_RESULTS,
    auto_start: bool = False,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskDetail:
    """通过统一 T18 /v1/tasks 接口提交快照/滚动/累积隔离后台分析任务并固化代码与配置快照。"""
    resolved_ws, _project_name = validate_authorized_project(workspace)
    body = _build_submit_body(
        resolved_ws,
        script_path=script_path,
        code=code,
        mode=mode,
        name=name,
        channels=channels,
        input_path=input_path,
        gap_policy=gap_policy,
        batch_size=batch_size,
        window_size=window_size,
        start_time=start_time,
        end_time=end_time,
        batch_interval_s=batch_interval_s,
        stale_after_s=stale_after_s,
        poll_interval_s=poll_interval_s,
        pull_timeout_ms=pull_timeout_ms,
        bridge_instance=bridge_instance,
        expected_session_id=expected_session_id,
        config=config,
        max_results=max_results,
    )
    if auto_start:
        start_backend(resolved_ws, timeout_s=DEFAULT_START_TIMEOUT_S)
    _ws, _name, record = _require_live_record(resolved_ws)
    data = _request_backend(
        record,
        "POST",
        "/v1/tasks",
        json_body=body,
        timeout_s=max(float(timeout_s), 15.0),
    )
    return deserialize_task_detail(data)


def list_background_tasks(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> tuple[BackgroundTaskSummary, ...]:
    """列出授权工程统一任务列表（后端在线读取实时状态，离线自动只读加载持久化记录）。"""
    resolved_ws, _project_name, record = _try_live_record(workspace)
    if record is None:
        return list_tasks_offline(resolved_ws)
    data = _request_backend(record, "GET", "/v1/tasks", timeout_s=timeout_s)
    raw_items = data.get("tasks", [])
    if not isinstance(raw_items, list):
        return ()
    return tuple(deserialize_task_summary(item) for item in raw_items if isinstance(item, Mapping))


def get_background_task(
    workspace: Path | str,
    task_id: str,
    *,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskDetail:
    """查询指定后台分析任务完整状态与详情（在线优先实时状态，离线自动只读加载）。"""
    safe_id = validate_task_id(task_id)
    resolved_ws, _project_name, record = _try_live_record(workspace)
    if record is None:
        return load_task_detail_offline(resolved_ws, safe_id)
    path = f"/v1/tasks/{quote(safe_id, safe='')}"
    data = _request_backend(record, "GET", path, timeout_s=timeout_s)
    return deserialize_task_detail(data)


def get_background_task_results(
    workspace: Path | str,
    task_id: str,
    *,
    limit: int | None = None,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> tuple[BackgroundTaskResult, ...]:
    """读取指定后台任务产出的窗口/快照/累积结果列表（在线与离线均可用）。"""
    safe_id = validate_task_id(task_id)
    resolved_ws, _project_name, record = _try_live_record(workspace)
    if record is None:
        return load_task_results_offline(resolved_ws, safe_id, limit=limit)
    suffix = f"?limit={int(limit)}" if limit is not None else ""
    path = f"/v1/tasks/{quote(safe_id, safe='')}/results{suffix}"
    data = _request_backend(record, "GET", path, timeout_s=timeout_s)
    raw_items = data.get("results", [])
    if not isinstance(raw_items, list):
        return ()
    return tuple(deserialize_task_result(item) for item in raw_items if isinstance(item, Mapping))


def _post_task_control(
    workspace: Path | str,
    task_id: str,
    action: BackgroundTaskControlAction,
    extra_body: Mapping[str, object] | None,
    timeout_s: float,
) -> BackgroundTaskControlResult:
    """通过统一 T18 POST /v1/tasks/{task_id}/control 接口执行单任务控制。"""
    safe_id = validate_task_id(task_id)
    _ws, _name, record = _require_live_record(workspace)
    path = f"/v1/tasks/{quote(safe_id, safe='')}/control"
    body: dict[str, object] = {"action": action}
    if extra_body:
        body.update(extra_body)
    data = _request_backend(
        record,
        "POST",
        path,
        json_body=body,
        timeout_s=timeout_s,
    )
    raw_task = data.get("task") if isinstance(data.get("task"), Mapping) else data
    task_detail = deserialize_task_detail(raw_task)
    raw_conf = data.get("confirmation")
    prev = str(data.get("previous_state") or task_detail.state)
    prev_state: BackgroundTaskState = (
        prev if prev in VALID_TASK_STATES else task_detail.state  # type: ignore[assignment]
    )
    return BackgroundTaskControlResult(
        task_id=safe_id,
        action=action,
        previous_state=prev_state,
        state=task_detail.state,
        impact_summary=str(data.get("impact_summary") or task_detail.summary),
        task=task_detail,
        confirmation=dict(raw_conf) if isinstance(raw_conf, Mapping) else None,
    )


def pause_background_task(
    workspace: Path | str,
    task_id: str,
    *,
    reason: str = "人工或外部调用请求暂停任务",
    actor: str = "human",
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskControlResult:
    """暂停指定后台任务，不影响同工程其他并行任务与持久化 Kernel。"""
    return _post_task_control(
        workspace,
        task_id,
        "pause",
        {"reason": reason, "actor": actor},
        timeout_s,
    )


def resume_background_task(
    workspace: Path | str,
    task_id: str,
    *,
    actor: str = "human",
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskControlResult:
    """恢复手动暂停的后台任务；待确认跨会话恢复或已终结任务将被拒绝。"""
    return _post_task_control(
        workspace,
        task_id,
        "resume",
        {"actor": actor},
        timeout_s,
    )


def confirm_background_task_recovery(
    workspace: Path | str,
    task_id: str,
    *,
    confirmed_by: str,
    expected_session_id: str,
    note: str = "",
    expected_firmware: str | None = None,
    bridge_instance: str | None = None,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskControlResult:
    """人工核对断连/会话或固件变更差异后显式确认开启新分段恢复后台任务。"""
    if not isinstance(confirmed_by, str) or not confirmed_by.strip():
        raise ValueError("confirmed_by 必须为非空确认人标识。")
    if not isinstance(expected_session_id, str) or not expected_session_id.strip():
        raise ValueError("confirm_recovery 必须由人工显式提供非空 expected_session_id 进行核对。")
    payload: dict[str, object] = {
        "confirmed_by": confirmed_by.strip(),
        "expected_session_id": expected_session_id.strip(),
        "note": note.strip() if isinstance(note, str) else "",
    }
    if expected_firmware is not None:
        payload["expected_firmware"] = expected_firmware
    if bridge_instance is not None and bridge_instance.strip():
        payload["bridge_instance"] = bridge_instance.strip()
    return _post_task_control(
        workspace,
        task_id,
        "confirm_recovery",
        payload,
        max(float(timeout_s), 15.0),
    )


def stop_background_task(
    workspace: Path | str,
    task_id: str,
    *,
    reason: str = "人工或外部调用请求停止任务",
    actor: str = "human",
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> BackgroundTaskControlResult:
    """停止指定后台任务并释放订阅与子进程，已停止任务永不自动重启。"""
    return _post_task_control(
        workspace,
        task_id,
        "stop",
        {"reason": reason, "actor": actor},
        timeout_s,
    )


__all__ = [
    "BACKGROUND_TASK_SCHEMA_VERSION",
    "DEFAULT_TASK_MAX_RESULTS",
    "DEFAULT_TASK_POLL_INTERVAL_S",
    "DEFAULT_TASK_PULL_TIMEOUT_MS",
    "TASKS_SUBDIR_NAME",
    "TERMINAL_BACKGROUND_STATES",
    "VALID_GAP_POLICIES",
    "VALID_TASK_MODES",
    "VALID_TASK_SOURCE_KINDS",
    "VALID_TASK_STATES",
    "BackgroundTaskControlAction",
    "BackgroundTaskControlResult",
    "BackgroundTaskDetail",
    "BackgroundTaskError",
    "BackgroundTaskEvent",
    "BackgroundTaskMode",
    "BackgroundTaskResult",
    "BackgroundTaskSourceKind",
    "BackgroundTaskState",
    "BackgroundTaskSummary",
    "BackendNotRunningError",
    "BackendOperationError",
    "KernelBackendError",
    "ProjectAuthorizationError",
    "atomic_write_bytes",
    "atomic_write_json",
    "confirm_background_task_recovery",
    "deserialize_task_detail",
    "deserialize_task_result",
    "deserialize_task_summary",
    "deserialize_window_for_worker",
    "ensure_tasks_dir",
    "get_background_task",
    "get_background_task_results",
    "list_background_tasks",
    "list_tasks_offline",
    "load_task_detail_offline",
    "load_task_results_offline",
    "new_task_id",
    "pause_background_task",
    "resolve_tasks_dir",
    "resume_background_task",
    "serialize_window_for_worker",
    "sha256_bytes",
    "stop_background_task",
    "submit_background_task",
    "utc_now_iso",
    "validate_task_id",
]
