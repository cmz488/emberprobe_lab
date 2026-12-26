"""后台分析任务公开模型、持久化读写与工程后端控制客户端。"""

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

from emberlab.kernel_backend import (
    DEFAULT_REQUEST_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    BackendNotRunningError,
    BackendOperationError,
    KernelBackendError,
    ProjectAuthorizationError,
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
    validate_input_recording_path,
    validate_script_path,
)
from emberlab.stream_resilience import GapPolicy

BACKGROUND_TASK_SCHEMA_VERSION = 1
TASKS_DIR_NAME = "tasks"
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

VALID_TASK_MODES = frozenset({"snapshot", "rolling", "cumulative"})
VALID_TASK_SOURCE_KINDS = frozenset({"bridge_live", "recording"})
VALID_TASK_STATES = frozenset(
    {"running", "paused", "awaiting_reconfirm", "stopped", "completed", "failed"}
)
VALID_GAP_POLICIES = frozenset({"latest", "complete", "stop"})


def utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def sha256_bytes(data: bytes) -> str:
    """计算字节序列的十六进制 SHA-256 摘要。"""
    return hashlib.sha256(data).hexdigest()


def validate_task_id(task_id: str) -> str:
    """校验 task_id 合法性并拒绝路径穿越字符。"""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id.strip()):
        raise ValueError(f"非法的 task_id：{task_id!r}")
    return task_id.strip()


def resolve_tasks_dir(workspace: Path) -> Path:
    """定位并校验工程任务目录位于授权工程工作区内且非符号链接。"""
    project_dir = workspace / "emberlab"
    tasks_dir = project_dir / TASKS_DIR_NAME
    if tasks_dir.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝访问符号链接任务目录：{tasks_dir}",
            code="TASKS_DIR_SYMLINK_REJECTED",
        )
    resolved = tasks_dir.resolve()
    if not _is_path_within(resolved, workspace):
        raise ProjectAuthorizationError(
            f"任务目录越出授权工程边界：{resolved}",
            code="TASKS_DIR_OUT_OF_PROJECT",
        )
    return resolved


def ensure_tasks_dir(workspace: Path) -> Path:
    """确保授权工程任务目录存在并返回其规范路径。"""
    tasks_dir = resolve_tasks_dir(workspace)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    return tasks_dir


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """在同一目录内使用临时文件原子写入目标字节文件。"""
    _atomic_write_bytes(path, data)


def atomic_write_json(path: Path, payload: object) -> None:
    """将 JSON 对象原子落盘为 UTF-8 文件。"""
    _atomic_write_json(path, payload)


@dataclass(frozen=True)
class BackgroundTaskError:
    """后台任务执行过程中捕获的结构化异常信息。"""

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
    """后台任务产出的单次窗口/快照分析结果，包含质量、覆盖率、过期与自定义指标。"""

    result_id: str
    task_id: str
    sequence: int
    segment_id: str
    session_id: str
    firmware: str | None
    clock_source: str
    time_unit: str
    window_snapshot_id: str
    batch_seqs: tuple[int, ...] = ()
    time_range: tuple[float, float] | None = None
    sample_count: int = 0
    valid_count: int = 0
    missing_count: int = 0
    coverage: float | None = None
    coverage_computable: bool = False
    quality_flags: tuple[str, ...] = ()
    is_stale: bool = False
    last_valid_sample_time: float | None = None
    last_valid_result_at: str | None = None
    statistics: Mapping[str, object] = field(default_factory=dict)
    custom_output: Mapping[str, object] | None = None
    diagnostics: tuple[str, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的单次任务结果字典。"""
        return {
            "result_id": self.result_id,
            "task_id": self.task_id,
            "sequence": self.sequence,
            "segment_id": self.segment_id,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "window_snapshot_id": self.window_snapshot_id,
            "batch_seqs": list(self.batch_seqs),
            "time_range": None if self.time_range is None else list(self.time_range),
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "is_stale": self.is_stale,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "statistics": dict(self.statistics),
            "custom_output": None if self.custom_output is None else dict(self.custom_output),
            "diagnostics": list(self.diagnostics),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class BackgroundTaskSummary:
    """后台任务列表中的轻量状态摘要（突出错误与过期可见性）。"""

    task_id: str
    name: str
    mode: BackgroundTaskMode
    source_kind: BackgroundTaskSourceKind
    state: BackgroundTaskState
    pause_reason: str | None
    gap_policy: GapPolicy
    batch_size: int
    source_script_path: str
    code_sha256: str
    result_count: int
    is_stale: bool
    stale_reason: str | None
    has_error: bool
    last_error: str | None
    last_valid_sample_time: float | None
    last_valid_result_at: str | None
    created_at: str
    updated_at: str
    session_id: str | None = None
    firmware: str | None = None
    pending_reconfirm: bool = False

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的摘要字典。"""
        return {
            "task_id": self.task_id,
            "name": self.name,
            "mode": self.mode,
            "source_kind": self.source_kind,
            "state": self.state,
            "pause_reason": self.pause_reason,
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "source_script_path": self.source_script_path,
            "code_sha256": self.code_sha256,
            "result_count": self.result_count,
            "is_stale": self.is_stale,
            "stale_reason": self.stale_reason,
            "has_error": self.has_error,
            "last_error": self.last_error,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "pending_reconfirm": self.pending_reconfirm,
        }


@dataclass(frozen=True)
class BackgroundTaskDetail:
    """后台任务完整详情，包含固化快照、状态、质量、过期、错误、分段与事件。"""

    schema_version: int
    task_id: str
    name: str
    mode: BackgroundTaskMode
    source_kind: BackgroundTaskSourceKind
    state: BackgroundTaskState
    pause_reason: str | None
    workspace: Path
    project_name: str
    task_dir: Path
    backend_id: str
    gap_policy: GapPolicy
    batch_size: int
    window_size: int | None
    stale_after_s: float | None
    channels: tuple[str, ...]
    source_script_path: str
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

    def read_code_snapshot(self) -> str:
        """只读读取固化在任务目录内的提交时脚本源码。"""
        snap = _resolve_safe_run_subpath(self.task_dir, self.code_snapshot_file, "code_snapshot")
        return snap.read_text(encoding="utf-8")

    def to_summary(self) -> BackgroundTaskSummary:
        """投影为轻量任务摘要。"""
        return BackgroundTaskSummary(
            task_id=self.task_id,
            name=self.name,
            mode=self.mode,
            source_kind=self.source_kind,
            state=self.state,
            pause_reason=self.pause_reason,
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            source_script_path=self.source_script_path,
            code_sha256=self.code_sha256,
            result_count=self.result_count,
            is_stale=self.is_stale,
            stale_reason=self.stale_reason,
            has_error=self.error is not None or self.last_error is not None,
            last_error=self.last_error,
            last_valid_sample_time=self.last_valid_sample_time,
            last_valid_result_at=self.last_valid_result_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
            session_id=self.session_id,
            firmware=self.firmware,
            pending_reconfirm=self.pending_confirmation is not None,
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的完整任务详情字典。"""
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "name": self.name,
            "mode": self.mode,
            "source_kind": self.source_kind,
            "state": self.state,
            "pause_reason": self.pause_reason,
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "task_dir": str(self.task_dir),
            "backend_id": self.backend_id,
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "window_size": self.window_size,
            "stale_after_s": self.stale_after_s,
            "channels": list(self.channels),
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
    action: Literal["pause", "resume", "confirm_recovery", "stop"]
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
            "impact_summary": self.impact_summary,
            "task": self.task.to_dict(),
            "confirmation": None if self.confirmation is None else dict(self.confirmation),
        }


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
        raise ValueError("任务事件条目必须为对象")
    return BackgroundTaskEvent(
        timestamp=str(raw.get("timestamp") or ""),
        kind=str(raw.get("kind") or "event"),
        message=str(raw.get("message") or ""),
        actor=str(raw.get("actor") or "system"),
    )


def deserialize_task_result(raw: Mapping[str, Any]) -> BackgroundTaskResult:
    """将字典反序列化为 BackgroundTaskResult。"""
    raw_tr = raw.get("time_range")
    time_range = (
        (float(raw_tr[0]), float(raw_tr[1]))
        if isinstance(raw_tr, list) and len(raw_tr) == 2
        else None
    )
    raw_cov = raw.get("coverage")
    raw_lvst = raw.get("last_valid_sample_time")
    raw_custom = raw.get("custom_output")
    raw_stats = raw.get("statistics")
    return BackgroundTaskResult(
        result_id=str(raw["result_id"]),
        task_id=str(raw["task_id"]),
        sequence=int(raw.get("sequence") or 0),
        segment_id=str(raw.get("segment_id") or ""),
        session_id=str(raw.get("session_id") or ""),
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        clock_source=str(raw.get("clock_source") or "unknown"),
        time_unit=str(raw.get("time_unit") or "s"),
        window_snapshot_id=str(raw.get("window_snapshot_id") or ""),
        batch_seqs=tuple(int(seq) for seq in raw.get("batch_seqs", [])),
        time_range=time_range,
        sample_count=int(raw.get("sample_count") or 0),
        valid_count=int(raw.get("valid_count") or 0),
        missing_count=int(raw.get("missing_count") or 0),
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
        diagnostics=tuple(str(item) for item in raw.get("diagnostics", [])),
        created_at=str(raw.get("created_at") or ""),
    )


def _dict_tuple(raw: Any) -> tuple[Mapping[str, object], ...]:
    """将列表中的映射条目规整为不可变元组。"""
    if not isinstance(raw, list):
        return ()
    return tuple(dict(item) for item in raw if isinstance(item, Mapping))


def deserialize_task_detail(raw: Mapping[str, Any]) -> BackgroundTaskDetail:
    """将后端响应或落盘字典反序列化为 BackgroundTaskDetail。"""
    mode = raw.get("mode")
    source_kind = raw.get("source_kind")
    state = raw.get("state")
    gap_policy = raw.get("gap_policy", "latest")
    if mode not in VALID_TASK_MODES:
        raise ValueError(f"非法的后台任务模式：{mode!r}")
    if source_kind not in VALID_TASK_SOURCE_KINDS:
        raise ValueError(f"非法的后台任务数据源类型：{source_kind!r}")
    if state not in VALID_TASK_STATES:
        raise ValueError(f"非法的后台任务状态：{state!r}")
    if gap_policy not in VALID_GAP_POLICIES:
        raise ValueError(f"非法的缺失策略：{gap_policy!r}")

    raw_latest = raw.get("latest_result")
    latest_res = deserialize_task_result(raw_latest) if isinstance(raw_latest, Mapping) else None
    raw_cov = raw.get("coverage")
    raw_lvst = raw.get("last_valid_sample_time")
    raw_stale_after = raw.get("stale_after_s")
    raw_win = raw.get("window_size")
    raw_backlog = raw.get("backlog")
    raw_pending = raw.get("pending_confirmation")
    raw_events = raw.get("events", [])
    events = (
        tuple(_parse_task_event(item) for item in raw_events)
        if isinstance(raw_events, list)
        else ()
    )
    window_size = (
        int(raw_win)
        if isinstance(raw_win, int) and not isinstance(raw_win, bool)
        else None
    )
    stale_after = float(raw_stale_after) if isinstance(raw_stale_after, (int, float)) else None

    return BackgroundTaskDetail(
        schema_version=int(raw.get("schema_version", BACKGROUND_TASK_SCHEMA_VERSION)),
        task_id=validate_task_id(str(raw["task_id"])),
        name=str(raw.get("name") or ""),
        mode=mode,  # type: ignore[arg-type]
        source_kind=source_kind,  # type: ignore[arg-type]
        state=state,  # type: ignore[arg-type]
        pause_reason=str(raw["pause_reason"]) if raw.get("pause_reason") is not None else None,
        workspace=Path(str(raw["workspace"])),
        project_name=str(raw.get("project_name") or ""),
        task_dir=Path(str(raw["task_dir"])),
        backend_id=str(raw.get("backend_id") or ""),
        gap_policy=gap_policy,  # type: ignore[arg-type]
        batch_size=int(raw.get("batch_size") or 1),
        window_size=window_size,
        stale_after_s=stale_after,
        channels=tuple(str(c) for c in raw.get("channels", [])),
        source_script_path=str(raw.get("source_script_path") or ""),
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
        error=_parse_task_error(raw.get("error")),
        last_error=str(raw["last_error"]) if raw.get("last_error") else None,
        latest_result=latest_res,
        events=events,
        summary=str(raw.get("summary") or ""),
    )


def deserialize_task_summary(raw: Mapping[str, Any]) -> BackgroundTaskSummary:
    """将响应或落盘摘要字典反序列化为 BackgroundTaskSummary。"""
    raw_lvst = raw.get("last_valid_sample_time")
    return BackgroundTaskSummary(
        task_id=validate_task_id(str(raw["task_id"])),
        name=str(raw.get("name") or ""),
        mode=raw["mode"],
        source_kind=raw["source_kind"],
        state=raw["state"],
        pause_reason=str(raw["pause_reason"]) if raw.get("pause_reason") is not None else None,
        gap_policy=raw.get("gap_policy", "latest"),
        batch_size=int(raw.get("batch_size") or 1),
        source_script_path=str(raw.get("source_script_path") or ""),
        code_sha256=str(raw.get("code_sha256") or ""),
        result_count=int(raw.get("result_count") or 0),
        is_stale=bool(raw.get("is_stale", False)),
        stale_reason=str(raw["stale_reason"]) if raw.get("stale_reason") else None,
        has_error=bool(raw.get("has_error", False)),
        last_error=str(raw["last_error"]) if raw.get("last_error") else None,
        last_valid_sample_time=float(raw_lvst) if isinstance(raw_lvst, (int, float)) else None,
        last_valid_result_at=(
            str(raw["last_valid_result_at"]) if raw.get("last_valid_result_at") else None
        ),
        created_at=str(raw.get("created_at") or ""),
        updated_at=str(raw.get("updated_at") or ""),
        session_id=str(raw["session_id"]) if raw.get("session_id") else None,
        firmware=str(raw["firmware"]) if raw.get("firmware") is not None else None,
        pending_reconfirm=bool(raw.get("pending_reconfirm", False)),
    )


def _load_json_dict_readonly(path: Path, label: str) -> dict[str, Any]:
    """严格只读加载普通 JSON 文件，拒绝符号链接或畸形顶层结构。"""
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"任务持久化文件缺失或非法：{label}（{path}）")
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
        raise ProjectAuthorizationError(
            f"拒绝访问符号链接任务目录：{safe_id}",
            code="TASK_DIR_SYMLINK_REJECTED",
        )
    task_dir = candidate.resolve()
    if task_dir.parent != tasks_dir.resolve() or not task_dir.is_dir():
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
        raise ValueError("results.json 中的 results 必须为列表")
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
        mode="snapshot",
        source_kind="recording",
        state="failed",
        pause_reason=None,
        gap_policy="stop",
        batch_size=1,
        source_script_path="<corrupted>",
        code_sha256="",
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
    )


def _try_load_offline_summary(child: Path) -> BackgroundTaskSummary | None:
    """从单个任务目录只读解析任务摘要，损坏目录显式返回错误告警条目。"""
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
        summary = _try_load_offline_summary(child)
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
        raise ValueError(f"{label} 必须为正有限数值")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{label} 必须为正有限数值")
    return numeric


def _validate_positive_optional_int(value: int | None, label: str) -> int | None:
    """校验可选正整数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数")
    return value


def _build_submit_body(
    workspace: Path,
    script_path: Path | str,
    *,
    mode: BackgroundTaskMode,
    name: str | None,
    channels: Sequence[str] | None,
    input_path: Path | str | None,
    gap_policy: GapPolicy,
    batch_size: int,
    window_size: int | None,
    stale_after_s: float | None,
    poll_interval_s: float,
    pull_timeout_ms: int,
    bridge_instance: str | None,
    expected_session_id: str | None,
    config: Mapping[str, object] | None,
    max_results: int,
) -> dict[str, object]:
    """在本地前置校验脚本/输入边界与参数合法性，并组装提交请求载荷。"""
    if mode not in VALID_TASK_MODES:
        raise ValueError(f"mode 必须为 snapshot、rolling 或 cumulative：{mode!r}")
    if gap_policy not in VALID_GAP_POLICIES:
        raise ValueError(f"gap_policy 必须为 latest、complete 或 stop：{gap_policy!r}")
    _validate_positive_optional_int(batch_size, "batch_size")
    _validate_positive_optional_int(window_size, "window_size")
    _validate_positive_optional_int(max_results, "max_results")
    _validate_positive_optional_float(stale_after_s, "stale_after_s")
    _validate_positive_optional_float(poll_interval_s, "poll_interval_s")
    if (
        isinstance(pull_timeout_ms, bool)
        or not isinstance(pull_timeout_ms, int)
        or pull_timeout_ms < 0
    ):
        raise ValueError("pull_timeout_ms 必须为非负整数")

    _abs_script, rel_script = validate_script_path(workspace, script_path)
    resolved_input: str | None = None
    if input_path is not None:
        abs_input, _raw_bytes, _dataset = validate_input_recording_path(workspace, input_path)
        resolved_input = str(abs_input)

    normalized_channels = [
        item.strip() for item in (channels or ()) if isinstance(item, str) and item.strip()
    ]
    source_kind: BackgroundTaskSourceKind = (
        "recording" if resolved_input is not None else "bridge_live"
    )
    if source_kind == "bridge_live" and not normalized_channels:
        raise ValueError("实时后台任务必须提供至少一个 channels 变量/通道标识")

    user_cfg = dict(config) if config is not None else {}
    json.dumps(user_cfg, ensure_ascii=False, allow_nan=False)

    return {
        "name": (name or "").strip() or Path(rel_script).stem,
        "mode": mode,
        "source_kind": source_kind,
        "script_path": rel_script,
        "channels": normalized_channels,
        "input_path": resolved_input,
        "gap_policy": gap_policy,
        "batch_size": batch_size,
        "window_size": window_size,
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


def submit_background_task(
    workspace: Path | str,
    script_path: Path | str,
    *,
    mode: BackgroundTaskMode = "rolling",
    name: str | None = None,
    channels: Sequence[str] | None = None,
    input_path: Path | str | None = None,
    gap_policy: GapPolicy = "latest",
    batch_size: int = 1,
    window_size: int | None = None,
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
    """在授权工程后端提交独立后台分析任务并固化代码与配置快照。"""
    resolved_ws, _project_name = validate_authorized_project(workspace)
    body = _build_submit_body(
        resolved_ws,
        script_path,
        mode=mode,
        name=name,
        channels=channels,
        input_path=input_path,
        gap_policy=gap_policy,
        batch_size=batch_size,
        window_size=window_size,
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
        "/v1/tasks/submit",
        json_body=body,
        timeout_s=max(float(timeout_s), 15.0),
    )
    return deserialize_task_detail(data)


def list_background_tasks(
    workspace: Path | str,
    *,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
) -> tuple[BackgroundTaskSummary, ...]:
    """列出授权工程的后台任务（后端在线时读取实时状态，离线时自动只读加载落盘记录）。"""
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
    """查询指定后台任务完整状态与详情（在线优先实时状态，离线自动只读加载）。"""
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
    """读取指定后台任务产出的窗口/快照结果列表（在线/离线通用）。"""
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
    action: Literal["pause", "resume", "confirm_recovery", "stop"],
    endpoint_suffix: str,
    body: Mapping[str, object] | None,
    timeout_s: float,
) -> BackgroundTaskControlResult:
    """向工程后端发送单个后台任务控制请求并解析统一响应。"""
    safe_id = validate_task_id(task_id)
    _ws, _name, record = _require_live_record(workspace)
    path = f"/v1/tasks/{quote(safe_id, safe='')}/{endpoint_suffix}"
    data = _request_backend(
        record,
        "POST",
        path,
        json_body=dict(body or {}),
        timeout_s=timeout_s,
    )
    task_detail = deserialize_task_detail(data["task"])
    raw_conf = data.get("confirmation")
    return BackgroundTaskControlResult(
        task_id=safe_id,
        action=action,
        previous_state=data["previous_state"],
        state=data["state"],
        impact_summary=str(data.get("impact_summary") or ""),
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
    """暂停指定后台任务，不影响同工程其他并行任务。"""
    return _post_task_control(
        workspace,
        task_id,
        "pause",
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
    """恢复手动暂停的后台任务；待确认跨会话恢复或已终止任务将拒绝直接恢复。"""
    return _post_task_control(
        workspace,
        task_id,
        "resume",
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
        raise ValueError("confirmed_by 必须为非空确认人标识")
    if not isinstance(expected_session_id, str) or not expected_session_id.strip():
        raise ValueError("confirm_recovery 必须由人工显式提供非空 expected_session_id 进行核对")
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
        "confirm-recovery",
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
    """停止指定后台任务并释放其订阅，不影响其他任务与上游原有采样。"""
    return _post_task_control(
        workspace,
        task_id,
        "stop",
        "stop",
        {"reason": reason, "actor": actor},
        timeout_s,
    )


def new_task_id() -> str:
    """生成工程内唯一的后台任务标识。"""
    return f"task-{uuid.uuid4().hex[:12]}"


def is_pid_env_isolated() -> bool:
    """判断当前是否处于隔离注册表环境（供诊断元信息记录）。"""
    return bool(os.environ.get("EMBERPROBE_BRIDGE_REGISTRY"))


__all__ = [
    "BACKGROUND_TASK_SCHEMA_VERSION",
    "DEFAULT_TASK_MAX_RESULTS",
    "DEFAULT_TASK_POLL_INTERVAL_S",
    "DEFAULT_TASK_PULL_TIMEOUT_MS",
    "TASKS_DIR_NAME",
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
    "sha256_bytes",
    "stop_background_task",
    "submit_background_task",
    "utc_now_iso",
    "validate_task_id",
]
