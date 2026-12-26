"""面向实时数据流的积压、丢样策略（Latest/Complete/Stop + Batch）与跨会话分段恢复确认。"""

from __future__ import annotations

import math
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

from emberlab.bridge_contract import (
    BridgeHistoryQueryPage,
    ClockSourceRole,
)
from emberlab.data import Batch, Channel, QualityFlag, Sample, Session, SessionBoundary
from emberlab.experiment import ChannelStatistics, _compute_channel_statistics
from emberlab.live_stream import (
    DEFAULT_PULL_MAX_BATCHES,
    DEFAULT_PULL_MAX_SAMPLES,
    DEFAULT_PULL_TIMEOUT_MS,
    LiveDataStream,
    LiveHistoryQueryResult,
    LivePullStepResult,
    RealtimeCapabilityError,
)
from emberlab.window import (
    DataStream,
    Window,
    evaluate_channel_coverage_and_quality,
    freeze_value,
    merge_quality_flags,
    thaw_value,
)

STREAM_RESILIENCE_SCHEMA_VERSION = 1
DEFAULT_MAX_EVENT_HISTORY = 256
DEFAULT_HISTORY_QUERY_MAX_BATCHES = 64
MAX_STORED_ERROR_LEN = 240
CURSOR_SEQ_RE = re.compile(r":seq(\d+)$")

A5_PENDING_REAL_HARDWARE_ITEMS: tuple[str, ...] = (
    "真实 MCU + 普通传感器在线持续采样条件下注入慢消费者积压，核对上游采样与图表不被 Lab 阻塞。",
    "真实 MCU 物理断连重连、重新刷写固件（ELF 变更）与重启采样会话下的暂停与分段恢复实机签收。",
    "真实 VS Code + 兼容 EmberProbe 构建下注入 Lab 脚本异常与 Lab 后端退出，验证上游原采样零中断。",
)

GapPolicy = Literal["latest", "complete", "stop"]
TaskExecutionState = Literal["running", "paused", "awaiting_reconfirm", "stopped", "failed"]
PauseReason = Literal[
    "manual",
    "gap_detected",
    "backfill_failed",
    "transport_disconnected",
    "session_changed",
    "firmware_changed",
    "history_cleared",
    "session_ended",
    "clock_contract_changed",
    "channel_contract_changed",
    "task_error",
]
GapKind = Literal["cursor_expired", "batch_seq_gap", "discontinuous_batch", "missing_samples"]
GapResolution = Literal["skipped", "backfilled", "paused_stop_policy", "paused_backfill_failed"]
TransitionTrigger = Literal[
    "transport_disconnected",
    "session_changed",
    "firmware_changed",
    "history_cleared",
    "session_ended",
    "clock_contract_changed",
    "channel_contract_changed",
]
AnalyzerCallback = Callable[[Window], Mapping[str, object]]

_UNSET_FIRMWARE = object()


class RecoveryConfirmationRequiredError(RuntimeError):
    """在断连、固件/会话变化或历史清空后未经明确确认即尝试继续或恢复时抛出的异常。"""


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _truncate_text(text: str, max_len: int = MAX_STORED_ERROR_LEN) -> str:
    """截断过长异常或原因文本，防止常驻状态无限增长。"""
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _validate_positive_int(value: object, label: str) -> int:
    """校验并返回非布尔正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数：{value}")
    return value


def _validate_positive_float(value: object, label: str) -> float:
    """校验并返回有限正浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为正有限数值：{value}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{label} 必须为正有限数值：{value}")
    return numeric


def _parse_cursor_seq(cursor: str | None) -> int | None:
    """从规范游标尾部提取序号（如 cur:...:seq12 -> 12），无法解析时返回 None。"""
    if not cursor:
        return None
    match = CURSOR_SEQ_RE.search(cursor.strip())
    if match is None:
        return None
    return int(match.group(1))


def _batch_time_bounds(batch: Batch) -> tuple[float | None, float | None]:
    """提取单个批次内样本的起止时间戳，空批次返回 (None, None)。"""
    if not batch.samples:
        return (None, None)
    times = [sample.timestamp for sample in batch.samples]
    return (min(times), max(times))


def _latest_valid_time_in_window(window: Window) -> float | None:
    """返回冻结窗口内所有有效且非缺失样本的最大时间戳，无有效样本返回 None。"""
    latest: float | None = None
    for series in window.series.values():
        valid_ts = series.to_numpy(valid_only=True)["timestamps"]
        if valid_ts.size == 0:
            continue
        cand = float(valid_ts.max())
        latest = cand if latest is None else max(latest, cand)
    return latest


def _first_time_in_window(window: Window) -> float | None:
    """返回冻结窗口内最早样本时间戳，空窗口返回 None。"""
    if window.time_range is None:
        return None
    return window.time_range[0]


@dataclass(frozen=True)
class StreamPolicyConfig:
    """实时任务的缺失处理策略、批处理组合粒度与新鲜度配置。"""

    gap_policy: GapPolicy
    batch_size: int = 1
    window_size: int | None = None
    stale_after_s: float | None = None
    channels: tuple[str, ...] | None = None
    history_query_max_batches: int = DEFAULT_HISTORY_QUERY_MAX_BATCHES
    max_event_history: int = DEFAULT_MAX_EVENT_HISTORY

    def __post_init__(self) -> None:
        """校验策略枚举、正整数批大小、窗口长度、新鲜度阈值与通道序列。"""
        if self.gap_policy not in ("latest", "complete", "stop"):
            raise ValueError(f"gap_policy 必须为 latest、complete 或 stop：{self.gap_policy}")
        _validate_positive_int(self.batch_size, "batch_size")
        if self.window_size is not None:
            _validate_positive_int(self.window_size, "window_size")
        if self.stale_after_s is not None:
            resolved_stale = _validate_positive_float(self.stale_after_s, "stale_after_s")
            object.__setattr__(self, "stale_after_s", resolved_stale)
        _validate_positive_int(self.history_query_max_batches, "history_query_max_batches")
        _validate_positive_int(self.max_event_history, "max_event_history")
        if self.channels is not None:
            if isinstance(self.channels, str):
                raise ValueError("channels 必须为通道标识序列而非单个字符串")
            normalized = tuple(dict.fromkeys(self.channels))
            if not normalized:
                raise ValueError("channels 不能为空序列")
            object.__setattr__(self, "channels", normalized)

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的策略配置字典。"""
        return {
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "window_size": self.window_size,
            "stale_after_s": self.stale_after_s,
            "channels": None if self.channels is None else list(self.channels),
            "history_query_max_batches": self.history_query_max_batches,
            "max_event_history": self.max_event_history,
        }


@dataclass(frozen=True)
class SkippedRangeRecord:
    """Latest 策略显式跳过缺口或过期窗口时留存的跳过范围记录。"""

    gap_id: str
    segment_id: str
    gap_kind: GapKind
    from_cursor: str | None = None
    to_cursor: str | None = None
    missing_seq_range: tuple[int, int] | None = None
    discarded_pending_seqs: tuple[int, ...] = ()
    time_range: tuple[float, float] | None = None
    missing_sample_count: int | None = None
    reason: str = ""
    detected_at: str = ""

    def __post_init__(self) -> None:
        """规整序号元组并保持未知缺失数不被伪造。"""
        object.__setattr__(self, "discarded_pending_seqs", tuple(self.discarded_pending_seqs))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的跳过范围记录。"""
        return {
            "gap_id": self.gap_id,
            "segment_id": self.segment_id,
            "gap_kind": self.gap_kind,
            "from_cursor": self.from_cursor,
            "to_cursor": self.to_cursor,
            "missing_seq_range": (
                None if self.missing_seq_range is None else list(self.missing_seq_range)
            ),
            "discarded_pending_seqs": list(self.discarded_pending_seqs),
            "time_range": None if self.time_range is None else list(self.time_range),
            "missing_sample_count": self.missing_sample_count,
            "reason": self.reason,
            "detected_at": self.detected_at,
        }


@dataclass(frozen=True)
class BackfillAttemptRecord:
    """Complete 策略尝试通过历史补读缺口的完整审计记录。"""

    gap_id: str
    segment_id: str
    succeeded: bool
    requested_seq_range: tuple[int, int] | None = None
    requested_time_range: tuple[float, float] | None = None
    backfilled_batch_seqs: tuple[int, ...] = ()
    backfilled_sample_count: int = 0
    truncated: bool | None = None
    error_code: str | None = None
    reason: str = ""
    attempted_at: str = ""

    def __post_init__(self) -> None:
        """冻结补读批次序号元组。"""
        object.__setattr__(self, "backfilled_batch_seqs", tuple(self.backfilled_batch_seqs))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的补读尝试记录。"""
        return {
            "gap_id": self.gap_id,
            "segment_id": self.segment_id,
            "succeeded": self.succeeded,
            "requested_seq_range": (
                None if self.requested_seq_range is None else list(self.requested_seq_range)
            ),
            "requested_time_range": (
                None if self.requested_time_range is None else list(self.requested_time_range)
            ),
            "backfilled_batch_seqs": list(self.backfilled_batch_seqs),
            "backfilled_sample_count": self.backfilled_sample_count,
            "truncated": self.truncated,
            "error_code": self.error_code,
            "reason": self.reason,
            "attempted_at": self.attempted_at,
        }


@dataclass(frozen=True)
class GapEventRecord:
    """记录单个缺口在指定策略与批大小下的完整处置结果。"""

    gap_id: str
    segment_id: str
    gap_kind: GapKind
    policy: GapPolicy
    batch_size: int
    resolution: GapResolution
    missing_seq_range: tuple[int, int] | None = None
    time_range: tuple[float, float] | None = None
    missing_sample_count: int | None = None
    skipped_range: SkippedRangeRecord | None = None
    backfill_attempt: BackfillAttemptRecord | None = None
    reason: str = ""
    recorded_at: str = ""

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的缺口事件记录。"""
        return {
            "gap_id": self.gap_id,
            "segment_id": self.segment_id,
            "gap_kind": self.gap_kind,
            "policy": self.policy,
            "batch_size": self.batch_size,
            "resolution": self.resolution,
            "missing_seq_range": (
                None if self.missing_seq_range is None else list(self.missing_seq_range)
            ),
            "time_range": None if self.time_range is None else list(self.time_range),
            "missing_sample_count": self.missing_sample_count,
            "skipped_range": (
                None if self.skipped_range is None else self.skipped_range.to_dict()
            ),
            "backfill_attempt": (
                None if self.backfill_attempt is None else self.backfill_attempt.to_dict()
            ),
            "reason": self.reason,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class BacklogSnapshot:
    """当前任务与实时流的积压、待凑批缓冲与缓存淘汰快照。"""

    pending_batch_count: int
    pending_sample_count: int
    batch_size: int
    upstream_has_more: bool
    evicted_sample_count: int
    evicted_batch_count: int
    skipped_gap_count: int
    skipped_batch_count: int | None
    total_received_batches: int
    total_processed_batches: int

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的积压快照字典。"""
        return {
            "pending_batch_count": self.pending_batch_count,
            "pending_sample_count": self.pending_sample_count,
            "batch_size": self.batch_size,
            "upstream_has_more": self.upstream_has_more,
            "evicted_sample_count": self.evicted_sample_count,
            "evicted_batch_count": self.evicted_batch_count,
            "skipped_gap_count": self.skipped_gap_count,
            "skipped_batch_count": self.skipped_batch_count,
            "total_received_batches": self.total_received_batches,
            "total_processed_batches": self.total_processed_batches,
        }


@dataclass(frozen=True)
class TaskResultRecord:
    """单个分段内由任务产出的不可变分析结果，附带覆盖率、积压与最后有效时间。"""

    result_id: str
    task_id: str
    segment_id: str
    segment_index: int
    session_id: str
    firmware: str | None
    clock_source: str
    time_unit: str
    gap_policy: GapPolicy
    batch_size: int
    window_snapshot_id: str
    batch_seqs: tuple[int, ...]
    time_range: tuple[float, float] | None
    sample_count: int
    valid_count: int
    missing_count: int
    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    quality_flags: tuple[QualityFlag, ...]
    is_stale: bool
    last_valid_sample_time: float | None
    last_valid_result_at: str | None
    backlog: BacklogSnapshot
    boundaries: tuple[SessionBoundary, ...]
    statistics: Mapping[str, ChannelStatistics]
    custom_output: Mapping[str, object] | None = None
    diagnostics: tuple[str, ...] = ()
    created_at: str = ""

    def __post_init__(self) -> None:
        """深度冻结统计字典、边界元组与自定义分析输出。"""
        object.__setattr__(self, "batch_seqs", tuple(self.batch_seqs))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "boundaries", tuple(self.boundaries))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "statistics", MappingProxyType(dict(self.statistics)))
        if self.custom_output is not None:
            object.__setattr__(self, "custom_output", freeze_value(dict(self.custom_output)))

    def to_dict(self) -> dict[str, object]:
        """导出深拷贝的可 JSON 序列化任务结果字典。"""
        return {
            "result_id": self.result_id,
            "task_id": self.task_id,
            "segment_id": self.segment_id,
            "segment_index": self.segment_index,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "window_snapshot_id": self.window_snapshot_id,
            "batch_seqs": list(self.batch_seqs),
            "time_range": None if self.time_range is None else list(self.time_range),
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "valid_fraction": self.valid_fraction,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "is_stale": self.is_stale,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "backlog": self.backlog.to_dict(),
            "boundaries": [b.to_dict() for b in self.boundaries],
            "statistics": {cid: stat.to_dict() for cid, stat in self.statistics.items()},
            "custom_output": (
                None if self.custom_output is None else thaw_value(self.custom_output)
            ),
            "diagnostics": list(self.diagnostics),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class StreamSegmentRecord:
    """独立可追溯的分段记录，确保断连或会话/固件切换前后永不静默拼接。"""

    segment_id: str
    segment_index: int
    session_id: str
    subscription_id: str
    source_ref: str
    firmware: str | None
    clock_source: str
    time_source_role: ClockSourceRole
    time_unit: str
    history_revision: int
    channel_ids: tuple[str, ...]
    status: Literal["active", "paused", "closed"]
    started_at: str
    ended_at: str | None = None
    start_boundary: SessionBoundary | None = None
    end_boundary: SessionBoundary | None = None
    first_batch_seq: int | None = None
    last_batch_seq: int | None = None
    accepted_batch_count: int = 0
    first_sample_time: float | None = None
    last_valid_sample_time: float | None = None
    last_valid_result_at: str | None = None
    result_count: int = 0
    gap_event_count: int = 0
    confirmed_from_segment_id: str | None = None

    def __post_init__(self) -> None:
        """规整通道标识元组。"""
        object.__setattr__(self, "channel_ids", tuple(self.channel_ids))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的分段元数据。"""
        return {
            "segment_id": self.segment_id,
            "segment_index": self.segment_index,
            "session_id": self.session_id,
            "subscription_id": self.subscription_id,
            "source_ref": self.source_ref,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "time_unit": self.time_unit,
            "history_revision": self.history_revision,
            "channel_ids": list(self.channel_ids),
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "start_boundary": (
                None if self.start_boundary is None else self.start_boundary.to_dict()
            ),
            "end_boundary": None if self.end_boundary is None else self.end_boundary.to_dict(),
            "first_batch_seq": self.first_batch_seq,
            "last_batch_seq": self.last_batch_seq,
            "accepted_batch_count": self.accepted_batch_count,
            "first_sample_time": self.first_sample_time,
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "result_count": self.result_count,
            "gap_event_count": self.gap_event_count,
            "confirmed_from_segment_id": self.confirmed_from_segment_id,
        }


@dataclass(frozen=True)
class RecoveryConfirmationRequest:
    """断连、固件/会话变化或历史清空后向人工/调用方展示的待确认恢复请求。"""

    confirmation_id: str
    trigger: TransitionTrigger
    reason: str
    previous_segment_id: str
    previous_session_id: str
    previous_firmware: str | None
    previous_clock_source: str
    previous_time_unit: str
    previous_history_revision: int
    boundary: SessionBoundary
    paused_task_ids: tuple[str, ...]
    detected_at: str
    expected_new_session_id: str | None = None
    expected_new_firmware: str | None = None

    def __post_init__(self) -> None:
        """规整被暂停任务标识元组。"""
        object.__setattr__(self, "paused_task_ids", tuple(self.paused_task_ids))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的待确认恢复请求字典。"""
        return {
            "confirmation_id": self.confirmation_id,
            "trigger": self.trigger,
            "reason": self.reason,
            "previous_segment_id": self.previous_segment_id,
            "previous_session_id": self.previous_session_id,
            "previous_firmware": self.previous_firmware,
            "previous_clock_source": self.previous_clock_source,
            "previous_time_unit": self.previous_time_unit,
            "previous_history_revision": self.previous_history_revision,
            "boundary": self.boundary.to_dict(),
            "paused_task_ids": list(self.paused_task_ids),
            "detected_at": self.detected_at,
            "expected_new_session_id": self.expected_new_session_id,
            "expected_new_firmware": self.expected_new_firmware,
        }


@dataclass(frozen=True)
class RecoveryConfirmationRecord:
    """人工/调用方明确确认后开启新分段的可追溯审计记录，永久标记无静默拼接。"""

    confirmation_id: str
    trigger: TransitionTrigger
    confirmed_by: str
    confirmed_at: str
    note: str
    previous_segment_id: str
    new_segment_id: str
    previous_session_id: str
    new_session_id: str
    previous_firmware: str | None
    new_firmware: str | None
    differences: tuple[str, ...]
    resumed_task_ids: tuple[str, ...]
    unchanged_paused_task_ids: tuple[str, ...] = ()
    unchanged_stopped_task_ids: tuple[str, ...] = ()
    silent_stitching_occurred: bool = False

    def __post_init__(self) -> None:
        """强制锁定严禁静默拼接红线并冻结列表字段。"""
        if self.silent_stitching_occurred:
            raise ValueError("跨会话或断连恢复严禁静默拼接旧段与新段数据")
        object.__setattr__(self, "differences", tuple(self.differences))
        object.__setattr__(self, "resumed_task_ids", tuple(self.resumed_task_ids))
        object.__setattr__(self, "unchanged_paused_task_ids", tuple(self.unchanged_paused_task_ids))
        object.__setattr__(
            self, "unchanged_stopped_task_ids", tuple(self.unchanged_stopped_task_ids)
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的分段恢复确认审计记录。"""
        return {
            "confirmation_id": self.confirmation_id,
            "trigger": self.trigger,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "note": self.note,
            "previous_segment_id": self.previous_segment_id,
            "new_segment_id": self.new_segment_id,
            "previous_session_id": self.previous_session_id,
            "new_session_id": self.new_session_id,
            "previous_firmware": self.previous_firmware,
            "new_firmware": self.new_firmware,
            "differences": list(self.differences),
            "resumed_task_ids": list(self.resumed_task_ids),
            "unchanged_paused_task_ids": list(self.unchanged_paused_task_ids),
            "unchanged_stopped_task_ids": list(self.unchanged_stopped_task_ids),
            "silent_stitching_occurred": self.silent_stitching_occurred,
        }


@dataclass(frozen=True)
class TaskStatusSnapshot:
    """单个实时任务的当前执行状态、质量标记、过期可见性、覆盖率与积压视图。"""

    task_id: str
    name: str
    task_state: TaskExecutionState
    pause_reason: PauseReason | None
    gap_policy: GapPolicy
    batch_size: int
    segment_id: str
    segment_index: int
    session_id: str
    firmware: str | None
    quality_flags: tuple[QualityFlag, ...]
    is_stale: bool
    stale_reason: str | None
    coverage: float | None
    coverage_computable: bool
    backlog: BacklogSnapshot
    last_valid_sample_time: float | None
    last_valid_result_at: str | None
    last_valid_result_id: str | None
    last_error: str | None
    pending_confirmation: RecoveryConfirmationRequest | None
    skipped_ranges: tuple[SkippedRangeRecord, ...]
    backfill_attempts: tuple[BackfillAttemptRecord, ...]
    gap_events: tuple[GapEventRecord, ...]
    segment_count: int

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的任务状态快照。"""
        return {
            "task_id": self.task_id,
            "name": self.name,
            "task_state": self.task_state,
            "pause_reason": self.pause_reason,
            "gap_policy": self.gap_policy,
            "batch_size": self.batch_size,
            "segment_id": self.segment_id,
            "segment_index": self.segment_index,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "quality_flags": list(self.quality_flags),
            "is_stale": self.is_stale,
            "stale_reason": self.stale_reason,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "backlog": self.backlog.to_dict(),
            "last_valid_sample_time": self.last_valid_sample_time,
            "last_valid_result_at": self.last_valid_result_at,
            "last_valid_result_id": self.last_valid_result_id,
            "last_error": self.last_error,
            "pending_confirmation": (
                None if self.pending_confirmation is None else self.pending_confirmation.to_dict()
            ),
            "skipped_ranges": [item.to_dict() for item in self.skipped_ranges],
            "backfill_attempts": [item.to_dict() for item in self.backfill_attempts],
            "gap_events": [item.to_dict() for item in self.gap_events],
            "segment_count": self.segment_count,
        }


@dataclass(frozen=True)
class CoordinatorStepResult:
    """协调器执行单步实时拉取后的汇总结果视图。"""

    pull_step: LivePullStepResult
    produced_results: Mapping[str, tuple[TaskResultRecord, ...]] = field(default_factory=dict)
    gap_events: Mapping[str, tuple[GapEventRecord, ...]] = field(default_factory=dict)
    triggered_confirmation: RecoveryConfirmationRequest | None = None
    resubscribed_same_session: bool = False

    def __post_init__(self) -> None:
        """冻结任务映射字段。"""
        object.__setattr__(
            self,
            "produced_results",
            MappingProxyType({k: tuple(v) for k, v in self.produced_results.items()}),
        )
        object.__setattr__(
            self,
            "gap_events",
            MappingProxyType({k: tuple(v) for k, v in self.gap_events.items()}),
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的单步拉取协调摘要。"""
        return {
            "pull_step": self.pull_step.without_batches().to_dict(),
            "produced_results": {
                tid: [res.to_dict() for res in items]
                for tid, items in self.produced_results.items()
            },
            "gap_events": {
                tid: [evt.to_dict() for evt in items] for tid, items in self.gap_events.items()
            },
            "triggered_confirmation": (
                None
                if self.triggered_confirmation is None
                else self.triggered_confirmation.to_dict()
            ),
            "resubscribed_same_session": self.resubscribed_same_session,
        }


class _SegmentSourceAdapter:
    """绑定单一分段会话与通道定义的轻量 Source，使每个任务按分段严格隔离样本缓存。"""

    def __init__(
        self,
        *,
        source_ref: str,
        session: Session,
        channels: Mapping[str, Channel],
    ) -> None:
        self._source_ref = source_ref
        self._session = session
        self._channels = MappingProxyType(dict(channels))

    @property
    def dataset_id(self) -> str | None:
        """实时分段无静态数据集标识。"""
        return None

    @property
    def source_ref(self) -> str:
        """返回所属实时订阅来源引用。"""
        return self._source_ref

    @property
    def session(self) -> Session:
        """返回本分段绑定的观测会话。"""
        return self._session

    @property
    def channels(self) -> Mapping[str, Channel]:
        """返回本分段声明的只读通道表。"""
        return self._channels

    def read_batches(self) -> tuple[Batch, ...]:
        """初始为空，批次仅由任务按策略逐批提交。"""
        return ()


@dataclass
class _SegmentRuntimeMeta:
    """单个活跃分段的可变运行期计数（关闭或查询时转换为不可变 StreamSegmentRecord）。"""

    segment_id: str
    segment_index: int
    session: Session
    subscription_id: str
    source_ref: str
    time_source_role: ClockSourceRole
    history_revision: int
    channel_ids: tuple[str, ...]
    started_at: str
    start_boundary: SessionBoundary | None = None
    confirmed_from_segment_id: str | None = None
    first_batch_seq: int | None = None
    last_batch_seq: int | None = None
    accepted_batch_count: int = 0
    first_sample_time: float | None = None
    last_valid_sample_time: float | None = None
    last_valid_result_at: str | None = None
    result_count: int = 0
    gap_event_count: int = 0

    def to_record(
        self,
        *,
        status: Literal["active", "paused", "closed"],
        ended_at: str | None = None,
        end_boundary: SessionBoundary | None = None,
    ) -> StreamSegmentRecord:
        """导出当前分段状态的不可变快照记录。"""
        return StreamSegmentRecord(
            segment_id=self.segment_id,
            segment_index=self.segment_index,
            session_id=self.session.session_id,
            subscription_id=self.subscription_id,
            source_ref=self.source_ref,
            firmware=self.session.firmware,
            clock_source=self.session.clock_source,
            time_source_role=self.time_source_role,
            time_unit=self.session.time_unit,
            history_revision=self.history_revision,
            channel_ids=self.channel_ids,
            status=status,
            started_at=self.started_at,
            ended_at=ended_at,
            start_boundary=self.start_boundary,
            end_boundary=end_boundary,
            first_batch_seq=self.first_batch_seq,
            last_batch_seq=self.last_batch_seq,
            accepted_batch_count=self.accepted_batch_count,
            first_sample_time=self.first_sample_time,
            last_valid_sample_time=self.last_valid_sample_time,
            last_valid_result_at=self.last_valid_result_at,
            result_count=self.result_count,
            gap_event_count=self.gap_event_count,
            confirmed_from_segment_id=self.confirmed_from_segment_id,
        )


def _select_channels_for_task(
    stream: LiveDataStream,
    requested: tuple[str, ...] | None,
) -> dict[str, Channel]:
    """校验并返回任务所需通道定义表。"""
    if requested is None:
        return dict(stream.channels)
    missing = [cid for cid in requested if cid not in stream.channels]
    if missing:
        raise ValueError(f"实时流缺少任务所需通道：{', '.join(missing)}")
    return {cid: stream.channels[cid] for cid in requested}


def _make_segment_stream(
    stream: LiveDataStream,
    channels: Mapping[str, Channel],
) -> DataStream:
    """为单个任务分段创建隔离的有界 DataStream，沿用实时流缓存预算。"""
    adapter = _SegmentSourceAdapter(
        source_ref=stream.source_ref,
        session=stream.session,
        channels=channels,
    )
    return DataStream(adapter, cache_budget=stream.cache_budget)


def _filter_batch_to_channels(batch: Batch, channel_ids: Mapping[str, Channel]) -> Batch:
    """按任务订阅通道裁剪批次样本，保留全部批次元数据与断点标记。"""
    kept = tuple(sample for sample in batch.samples if sample.channel_id in channel_ids)
    if len(kept) == len(batch.samples):
        return batch
    return Batch(
        batch_seq=batch.batch_seq,
        session_id=batch.session_id,
        samples=kept,
        received_at=batch.received_at,
        discontinuous=batch.discontinuous,
        boundary_reason=batch.boundary_reason,
        subscription_id=batch.subscription_id,
        cursor=batch.cursor,
        clock_source=batch.clock_source,
        time_unit=batch.time_unit,
    )


def _build_skipped_batch_count(skipped_ranges: Sequence[SkippedRangeRecord]) -> int | None:
    """汇总已知跳过的批次数；若存在未知序号范围的跳过记录则诚实返回 None。"""
    if not skipped_ranges:
        return 0
    total = 0
    for item in skipped_ranges:
        if item.missing_seq_range is None:
            return None
        start_seq, end_seq = item.missing_seq_range
        total += max(0, end_seq - start_seq + 1) + len(item.discarded_pending_seqs)
    return total


def _batch_has_missing_samples(batch: Batch) -> bool:
    """判断单个批次内是否存在显式缺失样本标记。"""
    return any(sample.missing for sample in batch.samples)


def _take_contiguous_run(
    batches: Sequence[Batch],
    start_idx: int,
    first_seq: int,
) -> tuple[tuple[Batch, ...], int, int]:
    """从 start_idx 起顺序切出连续递增批次段，返回 (run, last_seq, next_idx)。"""
    run: list[Batch] = []
    expected = first_seq
    idx = start_idx
    while idx < len(batches) and batches[idx].batch_seq == expected:
        run.append(batches[idx])
        expected += 1
        idx += 1
    return (tuple(run), expected - 1, idx)


def _split_seq_gap_candidates(
    candidates: Sequence[Batch],
    highest: int | None,
) -> tuple[tuple[Batch, ...], tuple[tuple[tuple[int, int], tuple[Batch, ...]], ...]]:
    """将含跳号的候选页拆分为跳号前连续前缀与有序 (缺口闭区间, 连续后继批次段) 列表。"""
    fresh = [b for b in candidates if highest is None or b.batch_seq > highest]
    if not fresh:
        return ((), ())

    if highest is None:
        prefix, cursor_seq, idx = _take_contiguous_run(fresh, 0, fresh[0].batch_seq)
    else:
        prefix, cursor_seq, idx = _take_contiguous_run(fresh, 0, highest + 1)

    gap_runs: list[tuple[tuple[int, int], tuple[Batch, ...]]] = []
    while idx < len(fresh):
        next_batch = fresh[idx]
        if next_batch.batch_seq <= cursor_seq:
            raise ValueError(
                f"候选页批次序号 {next_batch.batch_seq} 倒退于已推进序号 {cursor_seq}"
            )
        gap_range = (cursor_seq + 1, next_batch.batch_seq - 1)
        run, cursor_seq, idx = _take_contiguous_run(fresh, idx, next_batch.batch_seq)
        gap_runs.append((gap_range, run))
    return (prefix, tuple(gap_runs))


def _validate_seq_backfill_batches(
    page: BridgeHistoryQueryPage,
    start_seq: int,
    end_seq: int,
) -> tuple[tuple[Batch, ...], str | None]:
    """校验历史补读响应是否完整、无截断且无缺失地覆盖 [start_seq, end_seq]。"""
    if page.truncated:
        return ((), "历史补读响应 truncated=true，无法证明缺失区间完整。")
    by_seq: dict[int, Batch] = {}
    for batch in page.batches:
        if start_seq <= batch.batch_seq <= end_seq:
            by_seq[batch.batch_seq] = batch
    ordered: list[Batch] = []
    for seq in range(start_seq, end_seq + 1):
        batch = by_seq.get(seq)
        if batch is None:
            return (
                (),
                f"历史补读缺少批次序号 batch_seq={seq}，无法补齐 [{start_seq}, {end_seq}]。",
            )
        if batch.discontinuous or _batch_has_missing_samples(batch):
            return ((), f"历史补读批次 batch_seq={seq} 仍含断点或缺失样本，无法补齐。")
        ordered.append(batch)
    return (tuple(ordered), None)


def _validate_discontinuous_backfill(
    page: BridgeHistoryQueryPage,
    *,
    prev_time: float | None,
    curr_time: float | None,
    channels: Mapping[str, Channel],
) -> tuple[tuple[Batch, ...], str | None]:
    """校验针对 discontinuous 断点的历史补读是否无截断且满足连续覆盖要求。"""
    if page.truncated:
        return ((), "历史补读响应 truncated=true，无法确认断点区间已完整补齐。")
    if not page.batches:
        return ((), "历史补读未返回任何批次，无法补齐断点区间。")
    clean = [
        batch
        for batch in page.batches
        if not batch.discontinuous and not _batch_has_missing_samples(batch)
    ]
    if len(clean) != len(page.batches):
        return ((), "历史补读返回的批次仍包含断点或缺失样本，无法补齐。")

    ordered = tuple(sorted(clean, key=lambda item: item.batch_seq))
    if prev_time is None or curr_time is None:
        return (ordered, None)

    temp_session = Session(
        session_id=page.session_id,
        source_id="backfill://check",
        source_kind="bridge_history",
        version="1",
        clock_source=page.clock_source,
        time_unit=page.time_unit,
        status="active",
    )
    probe_stream = DataStream(
        _SegmentSourceAdapter(
            source_ref="backfill://check",
            session=temp_session,
            channels=channels,
        )
    )
    for batch in ordered:
        probe_stream.append_batch(_filter_batch_to_channels(batch, channels))

    win = probe_stream.freeze_window(start_time=prev_time, end_time=curr_time)
    if win.sample_count == 0 or win.missing_count > 0:
        return ((), "历史补读区间无有效样本或仍含缺失样本。")
    for series in win.series.values():
        if series.channel.expected_interval is None:
            continue
        summary = evaluate_channel_coverage_and_quality(
            series,
            has_discontinuity=False,
            start_bound=prev_time,
            end_bound=curr_time,
            last_n=None,
        )
        if not summary.coverage_computable or summary.coverage is None or summary.coverage < 1.0:
            return (
                (),
                f"通道 {series.channel.channel_id} 补读后覆盖率不足（{summary.coverage}），"
                "无法证明断点已补齐。",
            )
    return (ordered, None)


def _index_valid_history_samples(
    batches: Sequence[Batch],
) -> dict[tuple[str, float], deque[Sample]]:
    """按通道与时间戳有序索引历史补读中的全部有效样本，保留同时间戳多样本。"""
    lookup: dict[tuple[str, float], deque[Sample]] = {}
    valid_samples = (
        sample
        for hist_batch in batches
        for sample in hist_batch.samples
        if sample.valid and not sample.missing
    )
    for sample in valid_samples:
        lookup.setdefault((sample.channel_id, sample.timestamp), deque()).append(sample)
    return lookup


def _repair_missing_samples_from_history(
    batch: Batch,
    page: BridgeHistoryQueryPage,
) -> tuple[Batch | None, str | None]:
    """尝试用无截断历史补读替换批次内的显式缺失样本（按通道、时间戳与同刻次序对齐）。"""
    if page.truncated:
        return (None, "历史补读响应 truncated=true，无法确认缺失样本完整性。")
    lookup = _index_valid_history_samples(page.batches)
    repaired: list[Sample] = []
    for sample in batch.samples:
        bucket = lookup.get((sample.channel_id, sample.timestamp))
        if not sample.missing and bucket:
            bucket.popleft()
        if not sample.missing:
            repaired.append(sample)
            continue
        if not bucket:
            return (
                None,
                f"历史补读未找到缺失样本 {sample.channel_id}@{sample.timestamp} 的有效记录。",
            )
        repaired.append(bucket.popleft())

    fixed = Batch(
        batch_seq=batch.batch_seq,
        session_id=batch.session_id,
        samples=tuple(repaired),
        received_at=batch.received_at,
        discontinuous=False,
        boundary_reason=None,
        subscription_id=batch.subscription_id,
        cursor=batch.cursor,
        clock_source=batch.clock_source,
        time_unit=batch.time_unit,
    )
    return (fixed, None)


def _compute_stream_differences(
    prev: _SegmentRuntimeMeta,
    new_stream: LiveDataStream,
) -> tuple[str, ...]:
    """列举旧分段与新候选实时流之间的会话、固件、历史代次、时钟与通道差异。"""
    diffs: list[str] = []
    new_sess = new_stream.session
    if new_sess.session_id != prev.session.session_id:
        diffs.append(f"session_id: {prev.session.session_id} -> {new_sess.session_id}")
    if new_sess.firmware != prev.session.firmware:
        diffs.append(f"firmware: {prev.session.firmware} -> {new_sess.firmware}")
    if new_stream.live_source.history_revision != prev.history_revision:
        diffs.append(
            f"history_revision: {prev.history_revision} -> "
            f"{new_stream.live_source.history_revision}"
        )
    if new_sess.clock_source != prev.session.clock_source:
        diffs.append(f"clock_source: {prev.session.clock_source} -> {new_sess.clock_source}")
    if new_sess.time_unit != prev.session.time_unit:
        diffs.append(f"time_unit: {prev.session.time_unit} -> {new_sess.time_unit}")
    new_channels = tuple(new_stream.channels.keys())
    if new_channels != prev.channel_ids:
        diffs.append(f"channels: {list(prev.channel_ids)} -> {list(new_channels)}")
    return tuple(diffs)


class _ManagedTask:
    """协调器内部维护的单个实时任务状态机、分段隔离缓冲与结果/事件历史。"""

    def __init__(
        self,
        *,
        task_id: str,
        name: str,
        config: StreamPolicyConfig,
        stream: LiveDataStream,
        segment_meta: _SegmentRuntimeMeta,
        analyzer: AnalyzerCallback | None,
        now_mono: float,
    ) -> None:
        self.task_id = task_id
        self.name = name
        self.config = config
        self.analyzer = analyzer
        self.state: TaskExecutionState = "running"
        self.pause_reason: PauseReason | None = None
        self.last_error: str | None = None
        self.stale = False
        self.stale_reason: str | None = None
        self.pending_confirmation: RecoveryConfirmationRequest | None = None
        self.pending_gap_boundary_reason: str | None = None

        self.active_channels = _select_channels_for_task(stream, config.channels)
        self.active_subscription_id = stream.live_source.subscription_id
        self.segment_meta = self._clone_segment_meta(segment_meta)
        self.segment_stream = _make_segment_stream(stream, self.active_channels)
        self.closed_segments: list[StreamSegmentRecord] = []

        self.pending_batches: deque[Batch] = deque()
        self.total_received_batches = 0
        self.total_processed_batches = 0
        self.last_accepted_seq: int | None = None
        self.last_sample_time: float | None = None
        self.last_valid_sample_time: float | None = None
        self.last_valid_result_at: str | None = None
        self.last_valid_mono: float = now_mono
        self.last_valid_result: TaskResultRecord | None = None
        self.latest_result: TaskResultRecord | None = None

        cap = config.max_event_history
        self.results: deque[TaskResultRecord] = deque(maxlen=cap)
        self.windows: deque[Window] = deque(maxlen=cap)
        self.skipped_ranges: deque[SkippedRangeRecord] = deque(maxlen=cap)
        self.backfill_attempts: deque[BackfillAttemptRecord] = deque(maxlen=cap)
        self.gap_events: deque[GapEventRecord] = deque(maxlen=cap)
        self.results_by_segment: dict[str, deque[TaskResultRecord]] = {
            segment_meta.segment_id: deque(maxlen=cap)
        }
        self.windows_by_segment: dict[str, deque[Window]] = {
            segment_meta.segment_id: deque(maxlen=cap)
        }

    def _clone_segment_meta(self, meta: _SegmentRuntimeMeta) -> _SegmentRuntimeMeta:
        """为任务克隆独立计数的活跃分段元数据。"""
        return _SegmentRuntimeMeta(
            segment_id=meta.segment_id,
            segment_index=meta.segment_index,
            session=meta.session,
            subscription_id=meta.subscription_id,
            source_ref=meta.source_ref,
            time_source_role=meta.time_source_role,
            history_revision=meta.history_revision,
            channel_ids=tuple(self.active_channels.keys()),
            started_at=meta.started_at,
            start_boundary=meta.start_boundary,
            confirmed_from_segment_id=meta.confirmed_from_segment_id,
        )

    def mark_stale(self, reason: str) -> None:
        """标记当前可见结果为过期状态，保留最后有效结果与最后有效时间。"""
        self.stale = True
        self.stale_reason = _truncate_text(reason)

    def clear_stale(self, now_mono: float) -> None:
        """收到新鲜有效数据时清除过期标记并刷新单调时钟锚点。"""
        self.stale = False
        self.stale_reason = None
        self.last_valid_mono = now_mono

    def refresh_staleness(self, now_mono: float) -> None:
        """按配置的 stale_after_s 检查任务数据是否已超过新鲜度窗口。"""
        threshold = self.config.stale_after_s
        if threshold is None or self.stale or self.state != "running":
            return
        elapsed = now_mono - self.last_valid_mono
        if elapsed >= threshold:
            self.mark_stale(
                f"超过新鲜度阈值 {threshold:.3f}s 未获得新有效结果（已等待 {elapsed:.3f}s）"
            )

    def build_backlog(
        self,
        stream: LiveDataStream,
        *,
        upstream_has_more: bool,
    ) -> BacklogSnapshot:
        """构造结合任务待凑批缓冲、上游 has_more 与缓存淘汰计数的积压快照。"""
        usage = stream.cache_usage()
        pending_samples = sum(len(batch.samples) for batch in self.pending_batches)
        return BacklogSnapshot(
            pending_batch_count=len(self.pending_batches),
            pending_sample_count=pending_samples,
            batch_size=self.config.batch_size,
            upstream_has_more=upstream_has_more,
            evicted_sample_count=usage.evicted_sample_count,
            evicted_batch_count=usage.evicted_batch_count,
            skipped_gap_count=len(self.skipped_ranges),
            skipped_batch_count=_build_skipped_batch_count(self.skipped_ranges),
            total_received_batches=self.total_received_batches,
            total_processed_batches=self.total_processed_batches,
        )

    def record_gap_event(self, event: GapEventRecord) -> None:
        """按有界上限登记缺口处置事件与关联跳过/补读记录。"""
        self.gap_events.append(event)
        self.segment_meta.gap_event_count += 1
        if event.skipped_range is not None:
            self.skipped_ranges.append(event.skipped_range)
        if event.backfill_attempt is not None:
            self.backfill_attempts.append(event.backfill_attempt)

    def pause(self, reason: PauseReason, detail: str) -> None:
        """将活跃任务置为暂停态并标记旧结果过期。"""
        self.state = "paused"
        self.pause_reason = reason
        self.last_error = _truncate_text(detail)
        self.mark_stale(detail)

    def pause_for_reconfirm(self, request: RecoveryConfirmationRequest) -> None:
        """响应断连、固件/会话切换或历史清空，暂停依赖任务并挂载待确认请求。"""
        if self.state == "stopped":
            return
        self.pending_confirmation = request
        if self.state == "running":
            self.state = "awaiting_reconfirm"
            self.pause_reason = request.trigger
        self.mark_stale(request.reason)

    def switch_to_new_segment(
        self,
        *,
        new_stream: LiveDataStream,
        new_segment_meta: _SegmentRuntimeMeta,
        end_boundary: SessionBoundary,
        ended_at: str,
        resume_task: bool,
        now_mono: float,
    ) -> None:
        """封闭旧分段并开启全新隔离分段，旧分段缓冲与结果永不与新分段拼接。"""
        closed_rec = self.segment_meta.to_record(
            status="closed",
            ended_at=ended_at,
            end_boundary=end_boundary,
        )
        self.closed_segments.append(closed_rec)
        self.active_channels = _select_channels_for_task(new_stream, self.config.channels)
        self.active_subscription_id = new_stream.live_source.subscription_id
        self.segment_meta = self._clone_segment_meta(new_segment_meta)
        self.segment_stream = _make_segment_stream(new_stream, self.active_channels)
        self.pending_batches.clear()
        self.total_received_batches = 0
        self.total_processed_batches = 0
        self.last_accepted_seq = None
        self.last_sample_time = None
        self.pending_confirmation = None
        self.pending_gap_boundary_reason = None
        self.results_by_segment[new_segment_meta.segment_id] = deque(
            maxlen=self.config.max_event_history
        )
        self.windows_by_segment[new_segment_meta.segment_id] = deque(
            maxlen=self.config.max_event_history
        )
        if resume_task and self.state != "stopped":
            self.state = "running"
            self.pause_reason = None
            self.last_error = None
            self.last_valid_mono = now_mono

    def _rotate_stream_if_sub_reset(
        self,
        batch: Batch,
        stream: LiveDataStream,
        extra_boundary: SessionBoundary | None,
    ) -> None:
        """同会话重订阅后若新订阅序号重新起算，则切分本地缓冲以避免旧订阅序号冲突。"""
        if batch.subscription_id is None or batch.subscription_id == self.active_subscription_id:
            return
        self.active_subscription_id = batch.subscription_id
        if self.last_accepted_seq is None or batch.batch_seq > self.last_accepted_seq:
            return
        self.segment_stream = _make_segment_stream(stream, self.active_channels)
        boundary = extra_boundary or SessionBoundary(
            kind="discontinuous",
            timestamp=None,
            received_at=batch.received_at,
            reason="same_session_resubscribed_seq_reset",
            batch_seq=batch.batch_seq,
        )
        self.segment_stream.record_boundary(boundary)

    def _apply_pending_gap_marker(
        self,
        batch: Batch,
        extra_boundary: SessionBoundary | None,
    ) -> tuple[Batch, SessionBoundary | None]:
        """以独立边界对象记录跳缺口断点，不篡改上游原始 Batch 及其幂等重传摘要。"""
        if self.pending_gap_boundary_reason is None:
            return (batch, extra_boundary)
        reason = self.pending_gap_boundary_reason
        self.pending_gap_boundary_reason = None
        first_ts, _ = _batch_time_bounds(batch)
        boundary = extra_boundary or SessionBoundary(
            kind="discontinuous",
            timestamp=first_ts,
            received_at=batch.received_at,
            reason=reason,
            batch_seq=batch.batch_seq,
        )
        return (batch, boundary)

    def ingest_batch(
        self,
        batch: Batch,
        *,
        stream: LiveDataStream,
        upstream_has_more: bool,
        now_mono: float,
        extra_boundary: SessionBoundary | None = None,
    ) -> TaskResultRecord | None:
        """将已通过策略校验的批次写入当前分段隔离缓冲，并在凑满 batch_size 时产出结果。"""
        filtered = _filter_batch_to_channels(batch, self.active_channels)
        filtered, extra_boundary = self._apply_pending_gap_marker(filtered, extra_boundary)
        self._rotate_stream_if_sub_reset(filtered, stream, extra_boundary)
        if extra_boundary is not None:
            self.segment_stream.record_boundary(extra_boundary)
        self.segment_stream.append_batch(filtered)
        self.pending_batches.append(filtered)
        self.total_received_batches += 1
        self.last_accepted_seq = filtered.batch_seq
        self._update_segment_batch_bounds(filtered)

        if len(self.pending_batches) < self.config.batch_size:
            return None
        return self._emit_pending_group(
            stream=stream,
            upstream_has_more=upstream_has_more,
            now_mono=now_mono,
        )

    def _update_segment_batch_bounds(self, batch: Batch) -> None:
        """更新当前分段的批次序号范围与样本时间边界。"""
        if self.segment_meta.first_batch_seq is None:
            self.segment_meta.first_batch_seq = batch.batch_seq
        self.segment_meta.last_batch_seq = batch.batch_seq
        self.segment_meta.accepted_batch_count += 1
        first_ts, last_ts = _batch_time_bounds(batch)
        if first_ts is not None and self.segment_meta.first_sample_time is None:
            self.segment_meta.first_sample_time = first_ts
        if last_ts is not None:
            self.last_sample_time = last_ts

    def _freeze_group_window(self, group: Sequence[Batch]) -> Window:
        """根据配置冻结当前批处理组对应的数据窗口（仅限于当前分段内）。"""
        if self.config.window_size is not None:
            return self.segment_stream.freeze_window(
                channels=tuple(self.active_channels.keys()),
                last_n=self.config.window_size,
            )
        times = [sample.timestamp for batch in group for sample in batch.samples]
        start_t = min(times) if times else None
        end_t = max(times) if times else None
        return self.segment_stream.freeze_window(
            channels=tuple(self.active_channels.keys()),
            start_time=start_t,
            end_time=end_t,
        )

    def _run_custom_analyzer(self, window: Window) -> Mapping[str, object] | None:
        """执行可选自定义分析回调，异常向上交由调用方隔离至当前任务。"""
        if self.analyzer is None:
            return None
        output = self.analyzer(window)
        if not isinstance(output, Mapping):
            raise TypeError(f"任务分析回调必须返回 Mapping，实际返回：{type(output).__name__}")
        return output

    def _emit_pending_group(
        self,
        *,
        stream: LiveDataStream,
        upstream_has_more: bool,
        now_mono: float,
    ) -> TaskResultRecord | None:
        """消耗一个 batch_size 批次组，冻结窗口、核算统计与质量标记并隔离回调异常。"""
        group = tuple(self.pending_batches.popleft() for _ in range(self.config.batch_size))
        window = self._freeze_group_window(group)
        try:
            custom_out = self._run_custom_analyzer(window)
        except Exception as exc:
            self.state = "failed"
            self.pause_reason = "task_error"
            self.last_error = _truncate_text(f"{type(exc).__name__}: {exc}")
            self.mark_stale(f"任务分析脚本执行异常：{self.last_error}")
            return None

        self.total_processed_batches += len(group)
        has_discontinuity = any(b.kind == "discontinuous" for b in window.boundaries)
        raw_start = window.selection.get("start_time")
        raw_end = window.selection.get("end_time")
        raw_last_n = window.selection.get("last_n")
        start_bound = raw_start if isinstance(raw_start, float) else None
        end_bound = raw_end if isinstance(raw_end, float) else None
        valid_last_n = isinstance(raw_last_n, int) and not isinstance(raw_last_n, bool)
        last_n = raw_last_n if valid_last_n else None

        stats_map: dict[str, ChannelStatistics] = {}
        diagnostics: list[str] = []
        for cid, series in window.series.items():
            stat = _compute_channel_statistics(
                series,
                has_discontinuity=has_discontinuity,
                start_bound=start_bound,
                end_bound=end_bound,
                last_n=last_n,
            )
            stats_map[cid] = stat
            diagnostics.extend(f"[{cid}] {msg}" for msg in stat.diagnostics)

        now_iso = _utc_now_iso()
        latest_valid_ts = _latest_valid_time_in_window(window)
        if latest_valid_ts is not None:
            self.last_valid_sample_time = latest_valid_ts
            self.last_valid_result_at = now_iso
            self.segment_meta.last_valid_sample_time = latest_valid_ts
            self.segment_meta.last_valid_result_at = now_iso
            self.clear_stale(now_mono)
        elif _first_time_in_window(window) is None:
            self.mark_stale("本批处理窗口内无有效样本，保留最后有效结果时间。")

        flags = merge_quality_flags(
            window.quality_flags,
            ("stale",) if self.stale else (),
        )
        backlog = self.build_backlog(stream, upstream_has_more=upstream_has_more)
        result = TaskResultRecord(
            result_id=f"tres-{uuid.uuid4().hex[:12]}",
            task_id=self.task_id,
            segment_id=self.segment_meta.segment_id,
            segment_index=self.segment_meta.segment_index,
            session_id=self.segment_meta.session.session_id,
            firmware=self.segment_meta.session.firmware,
            clock_source=self.segment_meta.session.clock_source,
            time_unit=self.segment_meta.session.time_unit,
            gap_policy=self.config.gap_policy,
            batch_size=self.config.batch_size,
            window_snapshot_id=window.snapshot_id,
            batch_seqs=tuple(batch.batch_seq for batch in group),
            time_range=window.time_range,
            sample_count=window.sample_count,
            valid_count=window.valid_count,
            missing_count=window.missing_count,
            valid_fraction=window.valid_fraction,
            coverage=window.coverage,
            coverage_computable=window.coverage_computable,
            quality_flags=flags,
            is_stale=self.stale,
            last_valid_sample_time=self.last_valid_sample_time,
            last_valid_result_at=self.last_valid_result_at,
            backlog=backlog,
            boundaries=window.boundaries,
            statistics=stats_map,
            custom_output=custom_out,
            diagnostics=tuple(diagnostics),
            created_at=now_iso,
        )
        self.windows.append(window)
        self.results.append(result)
        self.windows_by_segment[self.segment_meta.segment_id].append(window)
        self.results_by_segment[self.segment_meta.segment_id].append(result)
        self.segment_meta.result_count += 1
        self.latest_result = result
        if latest_valid_ts is not None:
            self.last_valid_result = result
        return result

    def segments_snapshot(self) -> tuple[StreamSegmentRecord, ...]:
        """返回包含全部历史封闭分段与当前活跃/暂停分段的有序分段列表。"""
        active_status: Literal["active", "paused", "closed"] = (
            "active"
            if self.state == "running"
            else ("closed" if self.state == "stopped" else "paused")
        )
        return tuple(self.closed_segments) + (self.segment_meta.to_record(status=active_status),)

    def status_snapshot(
        self,
        stream: LiveDataStream,
        *,
        upstream_has_more: bool,
        now_mono: float,
    ) -> TaskStatusSnapshot:
        """导出任务当前的可观察状态快照（执行状态与数据质量严格分离）。"""
        self.refresh_staleness(now_mono)
        base_flags: tuple[QualityFlag, ...] = (
            self.latest_result.quality_flags if self.latest_result is not None else ()
        )
        extra_flags: list[QualityFlag] = []
        if self.stale:
            extra_flags.append("stale")
        if self.pause_reason in ("gap_detected", "backfill_failed"):
            extra_flags.append("missing")
        if self.pause_reason in (
            "transport_disconnected",
            "session_changed",
            "firmware_changed",
            "history_cleared",
            "session_ended",
        ):
            extra_flags.append("discontinuous")
        quality_flags = merge_quality_flags(base_flags, extra_flags)
        if not quality_flags:
            quality_flags = ("insufficient",)

        coverage = None if self.latest_result is None else self.latest_result.coverage
        coverage_computable = (
            False if self.latest_result is None else self.latest_result.coverage_computable
        )
        return TaskStatusSnapshot(
            task_id=self.task_id,
            name=self.name,
            task_state=self.state,
            pause_reason=self.pause_reason,
            gap_policy=self.config.gap_policy,
            batch_size=self.config.batch_size,
            segment_id=self.segment_meta.segment_id,
            segment_index=self.segment_meta.segment_index,
            session_id=self.segment_meta.session.session_id,
            firmware=self.segment_meta.session.firmware,
            quality_flags=quality_flags,
            is_stale=self.stale,
            stale_reason=self.stale_reason,
            coverage=coverage,
            coverage_computable=coverage_computable,
            backlog=self.build_backlog(stream, upstream_has_more=upstream_has_more),
            last_valid_sample_time=self.last_valid_sample_time,
            last_valid_result_at=self.last_valid_result_at,
            last_valid_result_id=(
                None if self.last_valid_result is None else self.last_valid_result.result_id
            ),
            last_error=self.last_error,
            pending_confirmation=self.pending_confirmation,
            skipped_ranges=tuple(self.skipped_ranges),
            backfill_attempts=tuple(self.backfill_attempts),
            gap_events=tuple(self.gap_events),
            segment_count=len(self.closed_segments) + 1,
        )


class LiveStreamTaskCoordinator:
    """基于 T12 实时数据流协调多任务缺失处理策略（Latest/Complete/Stop + Batch）与分段恢复。"""

    def __init__(
        self,
        stream: LiveDataStream,
        *,
        clock: Callable[[], float] | None = None,
        resubscribe_same_session_fn: Callable[[LiveDataStream], LiveDataStream] | None = None,
        history_query_fn: Callable[..., LiveHistoryQueryResult] | None = None,
    ) -> None:
        if not isinstance(stream, LiveDataStream):
            raise ValueError("LiveStreamTaskCoordinator 必须绑定 LiveDataStream 实例")
        self._stream = stream
        self._clock = time.monotonic if clock is None else clock
        self._resubscribe_same_session_fn = resubscribe_same_session_fn
        self._history_query_fn = history_query_fn
        self._segment_counter = 1
        self._current_segment = self._new_segment_meta(stream, segment_index=1)
        self._closed_segments: list[StreamSegmentRecord] = []
        self._tasks: dict[str, _ManagedTask] = {}
        self._upstream_has_more = False
        self._pending_confirmation: RecoveryConfirmationRequest | None = None
        self._recovery_records: list[RecoveryConfirmationRecord] = []
        self._closed = False

    def _new_segment_meta(
        self,
        stream: LiveDataStream,
        *,
        segment_index: int,
        start_boundary: SessionBoundary | None = None,
        confirmed_from_segment_id: str | None = None,
    ) -> _SegmentRuntimeMeta:
        """基于当前绑定的实时数据流创建新分段元数据。"""
        return _SegmentRuntimeMeta(
            segment_id=f"seg-{segment_index:03d}",
            segment_index=segment_index,
            session=stream.session,
            subscription_id=stream.live_source.subscription_id,
            source_ref=stream.source_ref,
            time_source_role=stream.live_source.subscription.time_source_role,
            history_revision=stream.live_source.history_revision,
            channel_ids=tuple(stream.channels.keys()),
            started_at=_utc_now_iso(),
            start_boundary=start_boundary,
            confirmed_from_segment_id=confirmed_from_segment_id,
        )

    @property
    def stream(self) -> LiveDataStream:
        """返回当前活跃分段绑定的实时数据流。"""
        return self._stream

    @property
    def current_segment_id(self) -> str:
        """返回当前活跃分段标识。"""
        return self._current_segment.segment_id

    @property
    def pending_confirmation(self) -> RecoveryConfirmationRequest | None:
        """返回当前待人工/调用方核对确认的恢复请求，无待确认时为 None。"""
        return self._pending_confirmation

    @property
    def recovery_records(self) -> tuple[RecoveryConfirmationRecord, ...]:
        """返回已完成的跨会话/断连/固件变化分段恢复确认审计历史。"""
        return tuple(self._recovery_records)

    @property
    def segments(self) -> tuple[StreamSegmentRecord, ...]:
        """返回协调器级别的完整有序分段列表。"""
        status: Literal["active", "paused", "closed"] = (
            "closed"
            if self._closed
            else ("paused" if self._pending_confirmation is not None else "active")
        )
        return tuple(self._closed_segments) + (self._current_segment.to_record(status=status),)

    def register_task(
        self,
        name: str,
        config: StreamPolicyConfig,
        *,
        task_id: str | None = None,
        analyzer: AnalyzerCallback | None = None,
    ) -> str:
        """向当前实时流注册依赖分析任务并返回稳定 task_id。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("任务名称 name 必须为非空字符串")
        if not isinstance(config, StreamPolicyConfig):
            raise ValueError("config 必须为 StreamPolicyConfig 实例")
        resolved_id = (
            f"task-{uuid.uuid4().hex[:10]}" if task_id is None else task_id.strip()
        )
        if not resolved_id or resolved_id in self._tasks:
            raise ValueError(f"无效或重复的 task_id：{task_id!r}")

        task = _ManagedTask(
            task_id=resolved_id,
            name=name.strip(),
            config=config,
            stream=self._stream,
            segment_meta=self._current_segment,
            analyzer=analyzer,
            now_mono=self._clock(),
        )
        if self._pending_confirmation is not None:
            task.pause_for_reconfirm(self._pending_confirmation)
        self._tasks[resolved_id] = task
        return resolved_id

    def _require_task(self, task_id: str) -> _ManagedTask:
        """按 task_id 获取已注册任务，不存在时抛出 KeyError。"""
        task = self._tasks.get(task_id)
        if task is None:
            raise KeyError(f"未找到任务：{task_id}")
        return task

    def pause_task(self, task_id: str, *, reason: str = "人工暂停任务") -> TaskStatusSnapshot:
        """单独暂停指定任务，不影响其他并行任务。"""
        task = self._require_task(task_id)
        if task.state == "stopped":
            raise ValueError(f"任务 {task_id} 已终止，不能改为暂停状态")
        task.pause("manual", reason)
        return self.task_status(task_id)

    def resume_task(self, task_id: str) -> TaskStatusSnapshot:
        """在未触发跨会话确认且任务未终止的前提下恢复指定任务。"""
        task = self._require_task(task_id)
        if task.state == "stopped":
            raise ValueError(f"已终止任务 {task_id} 不能重新启动")
        if task.state == "awaiting_reconfirm" or task.pending_confirmation is not None:
            raise RecoveryConfirmationRequiredError(
                f"任务 {task_id} 处于待确认恢复状态，"
                "必须通过 confirm_recovery 核对并明确确认后分段恢复。"
            )
        if self._pending_confirmation is not None:
            raise RecoveryConfirmationRequiredError(
                "当前实时流存在未确认的断连、固件或会话切换边界，必须先调用 confirm_recovery。"
            )
        task.state = "running"
        task.pause_reason = None
        task.last_error = None
        task.last_valid_mono = self._clock()
        return self.task_status(task_id)

    def stop_task(self, task_id: str) -> TaskStatusSnapshot:
        """永久终止指定任务，后续恢复确认绝不会重启该任务。"""
        task = self._require_task(task_id)
        task.state = "stopped"
        task.pending_confirmation = None
        return self.task_status(task_id)

    def task_status(self, task_id: str) -> TaskStatusSnapshot:
        """查询单个任务的实时执行状态、质量标记、覆盖率、积压与最后有效时间。"""
        task = self._require_task(task_id)
        return task.status_snapshot(
            self._stream,
            upstream_has_more=self._upstream_has_more,
            now_mono=self._clock(),
        )

    def all_task_statuses(self) -> dict[str, TaskStatusSnapshot]:
        """返回全部已注册任务的状态快照字典。"""
        return {tid: self.task_status(tid) for tid in self._tasks}

    def task_results(
        self,
        task_id: str,
        *,
        segment_id: str | None = None,
    ) -> tuple[TaskResultRecord, ...]:
        """查询指定任务的分析结果，可按 segment_id 独立追溯某一分段。"""
        task = self._require_task(task_id)
        if segment_id is None:
            return tuple(task.results)
        bucket = task.results_by_segment.get(segment_id)
        if bucket is None:
            raise KeyError(f"任务 {task_id} 不存在分段：{segment_id}")
        return tuple(bucket)

    def task_windows(
        self,
        task_id: str,
        *,
        segment_id: str | None = None,
    ) -> tuple[Window, ...]:
        """查询指定任务冻结过的不可变窗口快照，可按 segment_id 核验无跨段拼接。"""
        task = self._require_task(task_id)
        if segment_id is None:
            return tuple(task.windows)
        bucket = task.windows_by_segment.get(segment_id)
        if bucket is None:
            raise KeyError(f"任务 {task_id} 不存在分段：{segment_id}")
        return tuple(bucket)

    def task_segments(self, task_id: str) -> tuple[StreamSegmentRecord, ...]:
        """返回指定任务的完整有序分段历史。"""
        return self._require_task(task_id).segments_snapshot()

    def _trigger_transition(
        self,
        trigger: TransitionTrigger,
        *,
        reason: str,
        boundary: SessionBoundary | None = None,
        expected_new_session_id: str | None = None,
        expected_new_firmware: str | None = None,
    ) -> RecoveryConfirmationRequest:
        """统一处理断连、固件/会话变化、历史清空与会话结束：暂停全部依赖任务并签发确认请求。"""
        effective_boundary = boundary or SessionBoundary(
            kind=trigger,
            timestamp=None,
            received_at=time.time() * 1000.0,
            reason=_truncate_text(reason),
            batch_seq=self._stream.live_source.tracker.highest_accepted_seq,
        )
        paused_ids = tuple(
            tid for tid, task in self._tasks.items() if task.state != "stopped"
        )
        request = RecoveryConfirmationRequest(
            confirmation_id=f"confirm-{uuid.uuid4().hex[:10]}",
            trigger=trigger,
            reason=_truncate_text(reason),
            previous_segment_id=self._current_segment.segment_id,
            previous_session_id=self._current_segment.session.session_id,
            previous_firmware=self._current_segment.session.firmware,
            previous_clock_source=self._current_segment.session.clock_source,
            previous_time_unit=self._current_segment.session.time_unit,
            previous_history_revision=self._current_segment.history_revision,
            boundary=effective_boundary,
            paused_task_ids=paused_ids,
            detected_at=_utc_now_iso(),
            expected_new_session_id=expected_new_session_id,
            expected_new_firmware=expected_new_firmware,
        )
        self._pending_confirmation = request
        for task in self._tasks.values():
            task.pause_for_reconfirm(request)
        return request

    def report_disconnect(self, *, reason: str = "检测到设备或 Bridge 传输断连") -> (
        RecoveryConfirmationRequest
    ):
        """显式上报传输或设备断连，立即暂停依赖任务并要求确认后分段恢复。"""
        return self._trigger_transition("transport_disconnected", reason=reason)

    def report_firmware_change(
        self,
        new_firmware: str | None,
        *,
        reason: str = "检测到目标设备固件变更",
    ) -> RecoveryConfirmationRequest:
        """显式上报固件（ELF）变化，即使会话 ID 未变也暂停依赖任务并要求确认。"""
        return self._trigger_transition(
            "firmware_changed",
            reason=reason,
            expected_new_firmware=new_firmware,
        )

    def report_session_change(
        self,
        new_session_id: str | None = None,
        *,
        new_firmware: str | None = None,
        reason: str = "检测到活动采样会话切换",
    ) -> RecoveryConfirmationRequest:
        """显式上报采样会话切换，暂停依赖任务并禁止静默拼接。"""
        return self._trigger_transition(
            "session_changed",
            reason=reason,
            expected_new_session_id=new_session_id,
            expected_new_firmware=new_firmware,
        )

    def report_history_cleared(
        self,
        *,
        reason: str = "上游采样历史已清空",
    ) -> RecoveryConfirmationRequest:
        """显式上报历史清空边界，暂停依赖任务并要求核对确认。"""
        return self._trigger_transition("history_cleared", reason=reason)

    def _query_history(
        self,
        *,
        channels: Sequence[str] | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        max_batches: int = DEFAULT_HISTORY_QUERY_MAX_BATCHES,
    ) -> LiveHistoryQueryResult:
        """执行历史补读查询（支持默认 LiveDataStream.query_history 或注入回调）。"""
        if self._history_query_fn is not None:
            return self._history_query_fn(
                channels=channels,
                start_time=start_time,
                end_time=end_time,
                max_batches=max_batches,
            )
        return self._stream.query_history(
            channels=channels,
            start_time=start_time,
            end_time=end_time,
            max_batches=max_batches,
        )

    def _resubscribe_same_session(self) -> LiveDataStream:
        """在确认会话/固件/代次/时钟不变时探测同会话替代实时流（采纳后再转移客户端所有权）。"""
        if self._resubscribe_same_session_fn is not None:
            candidate = self._resubscribe_same_session_fn(self._stream)
            self._assert_same_session_replacement(candidate)
            return candidate
        return self._stream.resubscribe_same_session(
            start_position="latest",
            transfer_client_ownership=False,
        )

    def _assert_same_session_replacement(self, candidate: LiveDataStream) -> None:
        """校验自定义同会话重订阅流未发生会话、固件、历史代次或时钟变化。"""
        prev = self._current_segment
        if candidate.session.session_id != prev.session.session_id:
            raise RealtimeCapabilityError(
                self._stream.live_source._check_same_session_candidate(candidate.live_source)
                or self._build_identity_change_diag(
                    "SESSION_CHANGED",
                    f"同会话重订阅返回了新会话 {candidate.session.session_id}",
                )
            )
        err = self._stream.live_source._check_same_session_candidate(candidate.live_source)
        if err is not None:
            raise RealtimeCapabilityError(err)

    @staticmethod
    def _build_identity_change_diag(code: str, reason: str):
        """构造身份变化拒绝诊断对象。"""
        from emberlab.live_stream import RealtimeFailureDiagnostic

        return RealtimeFailureDiagnostic(
            code=code,
            outcome_kind="session_changed",
            reason=reason,
            interface_status="proposed",
        )

    def _collect_results(
        self,
        produced: dict[str, list[TaskResultRecord]],
        task_id: str,
        result: TaskResultRecord | None,
    ) -> None:
        """收集单个任务在当前步骤产出的结果。"""
        if result is not None:
            produced.setdefault(task_id, []).append(result)

    def _collect_gap(
        self,
        events: dict[str, list[GapEventRecord]],
        task_id: str,
        event: GapEventRecord,
    ) -> None:
        """收集单个任务在当前步骤记录的缺口事件。"""
        events.setdefault(task_id, []).append(event)

    def _discard_partial_pending(self, task: _ManagedTask) -> tuple[int, ...]:
        """在 Latest 显式跳缺口时清空缺口前未凑满 batch_size 的过期半批并返回其序号。"""
        if not task.pending_batches:
            return ()
        discarded = tuple(batch.batch_seq for batch in task.pending_batches)
        task.pending_batches.clear()
        return discarded

    def _handle_batch_gap_for_task(
        self,
        task: _ManagedTask,
        batch: Batch,
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """按任务策略处置单批次内的 discontinuous 断点或显式缺失样本。"""
        gap_kind: GapKind = "discontinuous_batch" if batch.discontinuous else "missing_samples"
        gap_id = f"gap-{uuid.uuid4().hex[:10]}"
        first_ts, last_ts = _batch_time_bounds(batch)
        prev_ts = task.last_sample_time
        gap_time = (prev_ts, first_ts) if (prev_ts is not None and first_ts is not None) else None
        missing_samples = sum(1 for s in batch.samples if s.missing)
        known_missing = missing_samples if gap_kind == "missing_samples" else None
        reason = batch.boundary_reason or (
            "批次包含显式缺失样本" if gap_kind == "missing_samples" else "批次标记采样断点"
        )

        if task.config.gap_policy == "stop":
            task.pause("gap_detected", f"Stop 策略遇到缺口（{gap_kind}）：{reason}")
            evt = GapEventRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind=gap_kind,
                policy="stop",
                batch_size=task.config.batch_size,
                resolution="paused_stop_policy",
                time_range=gap_time,
                missing_sample_count=known_missing,
                reason=reason,
                recorded_at=_utc_now_iso(),
            )
            task.record_gap_event(evt)
            self._collect_gap(events, task.task_id, evt)
            return None

        if task.config.gap_policy == "latest":
            discarded = (
                self._discard_partial_pending(task)
                if gap_kind == "discontinuous_batch"
                else ()
            )
            skip = SkippedRangeRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind=gap_kind,
                from_cursor=None,
                to_cursor=batch.cursor,
                missing_seq_range=None,
                discarded_pending_seqs=discarded,
                time_range=gap_time,
                missing_sample_count=known_missing,
                reason=reason,
                detected_at=_utc_now_iso(),
            )
            evt = GapEventRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind=gap_kind,
                policy="latest",
                batch_size=task.config.batch_size,
                resolution="skipped",
                time_range=gap_time,
                missing_sample_count=known_missing,
                skipped_range=skip,
                reason=reason,
                recorded_at=_utc_now_iso(),
            )
            task.record_gap_event(evt)
            self._collect_gap(events, task.task_id, evt)
            res = task.ingest_batch(
                batch,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
            return None

        return self._handle_complete_batch_gap(
            task,
            batch,
            gap_id=gap_id,
            gap_kind=gap_kind,
            gap_time=gap_time,
            known_missing=known_missing,
            reason=reason,
            produced=produced,
            events=events,
            now_mono=now_mono,
        )

    def _handle_complete_batch_gap(
        self,
        task: _ManagedTask,
        batch: Batch,
        *,
        gap_id: str,
        gap_kind: GapKind,
        gap_time: tuple[float, float] | None,
        known_missing: int | None,
        reason: str,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """Complete 策略针对 discontinuous 或 missing_samples 批次执行历史补读与校验。"""
        first_ts, last_ts = _batch_time_bounds(batch)
        req_start = gap_time[0] if gap_time is not None else first_ts
        req_end = last_ts if last_ts is not None else (gap_time[1] if gap_time else None)
        hq = self._query_history(
            channels=tuple(task.active_channels.keys()),
            start_time=req_start,
            end_time=req_end,
            max_batches=task.config.history_query_max_batches,
        )
        if not hq.ok or hq.page is None:
            return self._finalize_complete_backfill_failure(
                task,
                gap_id=gap_id,
                gap_kind=gap_kind,
                req_seq_range=None,
                req_time_range=gap_time,
                known_missing=known_missing,
                hq=hq,
                fail_reason=(
                    hq.outcome.reason if hq.outcome is not None else "历史补读查询失败"
                ),
                events=events,
            )

        if gap_kind == "missing_samples":
            fixed_batch, repair_err = _repair_missing_samples_from_history(batch, hq.page)
            if fixed_batch is None:
                return self._finalize_complete_backfill_failure(
                    task,
                    gap_id=gap_id,
                    gap_kind=gap_kind,
                    req_seq_range=None,
                    req_time_range=gap_time,
                    known_missing=known_missing,
                    hq=hq,
                    fail_reason=repair_err or "历史补读无法替换全部缺失样本",
                    events=events,
                )
            attempt = BackfillAttemptRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                succeeded=True,
                requested_time_range=gap_time,
                backfilled_batch_seqs=(fixed_batch.batch_seq,),
                backfilled_sample_count=len(fixed_batch.samples),
                truncated=hq.page.truncated,
                reason="历史补读已精确补齐批次内缺失样本。",
                attempted_at=_utc_now_iso(),
            )
            evt = GapEventRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind=gap_kind,
                policy="complete",
                batch_size=task.config.batch_size,
                resolution="backfilled",
                time_range=gap_time,
                missing_sample_count=0,
                backfill_attempt=attempt,
                reason=attempt.reason,
                recorded_at=_utc_now_iso(),
            )
            task.record_gap_event(evt)
            self._collect_gap(events, task.task_id, evt)
            res = task.ingest_batch(
                fixed_batch,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
            return None

        backfill_batches, check_err = _validate_discontinuous_backfill(
            hq.page,
            prev_time=task.last_sample_time,
            curr_time=first_ts,
            channels=task.active_channels,
        )
        if check_err is not None:
            return self._finalize_complete_backfill_failure(
                task,
                gap_id=gap_id,
                gap_kind=gap_kind,
                req_seq_range=None,
                req_time_range=gap_time,
                known_missing=known_missing,
                hq=hq,
                fail_reason=check_err,
                events=events,
            )
        return self._commit_discontinuous_backfill(
            task,
            batch,
            gap_id=gap_id,
            gap_time=gap_time,
            backfill_batches=backfill_batches,
            hq=hq,
            produced=produced,
            events=events,
            now_mono=now_mono,
        )

    def _build_repaired_post_gap_batch(
        self,
        batch: Batch,
        page: BridgeHistoryQueryPage,
    ) -> tuple[Batch | None, str | None]:
        """构造断点补齐后的当前批次，若含缺失样本则同步尝试从历史修复。"""
        if _batch_has_missing_samples(batch):
            return _repair_missing_samples_from_history(batch, page)
        cleaned = Batch(
            batch_seq=batch.batch_seq,
            session_id=batch.session_id,
            samples=batch.samples,
            received_at=batch.received_at,
            discontinuous=False,
            boundary_reason=None,
            subscription_id=batch.subscription_id,
            cursor=batch.cursor,
            clock_source=batch.clock_source,
            time_unit=batch.time_unit,
        )
        return (cleaned, None)

    def _commit_discontinuous_backfill(
        self,
        task: _ManagedTask,
        batch: Batch,
        *,
        gap_id: str,
        gap_time: tuple[float, float] | None,
        backfill_batches: Sequence[Batch],
        hq: LiveHistoryQueryResult,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """提交验证通过的断点历史补读批次与修复后的当前批次。"""
        assert hq.page is not None
        need_curr = task.last_accepted_seq is None or batch.batch_seq > task.last_accepted_seq
        clean_curr: Batch | None = None
        if need_curr:
            clean_curr, repair_err = self._build_repaired_post_gap_batch(batch, hq.page)
            if clean_curr is None:
                return self._finalize_complete_backfill_failure(
                    task,
                    gap_id=gap_id,
                    gap_kind="discontinuous_batch",
                    req_seq_range=None,
                    req_time_range=gap_time,
                    known_missing=None,
                    hq=hq,
                    fail_reason=repair_err or "断点批次同时包含未补齐的缺失样本",
                    events=events,
                )

        attempt = BackfillAttemptRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            succeeded=True,
            requested_time_range=gap_time,
            backfilled_batch_seqs=tuple(item.batch_seq for item in backfill_batches),
            backfilled_sample_count=sum(len(item.samples) for item in backfill_batches),
            truncated=hq.page.truncated,
            reason="历史补读已完整覆盖断点区间。",
            attempted_at=_utc_now_iso(),
        )
        evt = GapEventRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            gap_kind="discontinuous_batch",
            policy="complete",
            batch_size=task.config.batch_size,
            resolution="backfilled",
            time_range=gap_time,
            missing_sample_count=0,
            backfill_attempt=attempt,
            reason=attempt.reason,
            recorded_at=_utc_now_iso(),
        )
        task.record_gap_event(evt)
        self._collect_gap(events, task.task_id, evt)

        for item in backfill_batches:
            if task.last_accepted_seq is not None and item.batch_seq <= task.last_accepted_seq:
                continue
            res = task.ingest_batch(
                item,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
        if clean_curr is not None and (
            task.last_accepted_seq is None or clean_curr.batch_seq > task.last_accepted_seq
        ):
            res = task.ingest_batch(
                clean_curr,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
        return None

    def _finalize_complete_backfill_failure(
        self,
        task: _ManagedTask,
        *,
        gap_id: str,
        gap_kind: GapKind,
        req_seq_range: tuple[int, int] | None,
        req_time_range: tuple[float, float] | None,
        known_missing: int | None,
        hq: LiveHistoryQueryResult,
        fail_reason: str,
        events: dict[str, list[GapEventRecord]],
    ) -> RecoveryConfirmationRequest | None:
        """记录 Complete 补读失败、暂停任务并在发现会话或历史清空时升级为待确认边界。"""
        err_code = None if hq.outcome is None else hq.outcome.error_code
        truncated = None if hq.page is None else hq.page.truncated
        attempt = BackfillAttemptRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            succeeded=False,
            requested_seq_range=req_seq_range,
            requested_time_range=req_time_range,
            backfilled_batch_seqs=(),
            backfilled_sample_count=0,
            truncated=truncated,
            error_code=err_code,
            reason=fail_reason,
            attempted_at=_utc_now_iso(),
        )
        evt = GapEventRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            gap_kind=gap_kind,
            policy="complete",
            batch_size=task.config.batch_size,
            resolution="paused_backfill_failed",
            missing_seq_range=req_seq_range,
            time_range=req_time_range,
            missing_sample_count=known_missing,
            backfill_attempt=attempt,
            reason=fail_reason,
            recorded_at=_utc_now_iso(),
        )
        task.record_gap_event(evt)
        self._collect_gap(events, task.task_id, evt)

        if hq.outcome is not None and hq.outcome.outcome_kind == "session_changed":
            return self._trigger_transition(
                "session_changed",
                reason=hq.outcome.reason,
                boundary=hq.outcome.boundary,
                expected_new_session_id=hq.outcome.current_session_id,
            )
        if hq.outcome is not None and hq.outcome.outcome_kind == "history_cleared":
            return self._trigger_transition(
                "history_cleared",
                reason=hq.outcome.reason,
                boundary=hq.outcome.boundary,
            )

        task.pause("backfill_failed", f"Complete 策略历史补读失败：{fail_reason}")
        return None

    def _handle_batch_seq_gap(
        self,
        step: LivePullStepResult,
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """处置同页前缀与跳号段：先原子提交前缀，再按缺口段先提交底层流后更新各任务。"""
        candidates = step.gap_candidate_batches
        if not candidates:
            return None
        highest = self._stream.live_source.tracker.highest_accepted_seq
        prefix, gap_runs = _split_seq_gap_candidates(candidates, highest)

        if prefix:
            self._stream.commit_recovered_batches(prefix, allow_gap=False)
            triggered = self._deliver_batches(
                prefix,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered

        for gap_range, run in gap_runs:
            triggered = self._process_one_seq_gap_run(
                gap_range,
                run,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered
        return None

    def _plan_complete_seq_backfill(
        self,
        task: _ManagedTask,
        seq_range: tuple[int, int],
        gap_time: tuple[float, float] | None,
    ) -> tuple[
        RecoveryConfirmationRequest | None,
        LiveHistoryQueryResult,
        tuple[Batch, ...] | None,
        str | None,
    ]:
        """只读查询并校验 Complete 任务针对 seq_range 的历史补读结果，不提前修改任务状态。"""
        start_seq, end_seq = seq_range
        hq = self._query_history(
            channels=tuple(task.active_channels.keys()),
            start_time=gap_time[0] if gap_time is not None else None,
            end_time=gap_time[1] if gap_time is not None else None,
            max_batches=task.config.history_query_max_batches,
        )
        if not hq.ok or hq.page is None:
            if hq.outcome is not None and hq.outcome.outcome_kind == "session_changed":
                req = self._trigger_transition(
                    "session_changed",
                    reason=hq.outcome.reason,
                    boundary=hq.outcome.boundary,
                    expected_new_session_id=hq.outcome.current_session_id,
                )
                return (req, hq, None, hq.outcome.reason)
            if hq.outcome is not None and hq.outcome.outcome_kind == "history_cleared":
                req = self._trigger_transition(
                    "history_cleared",
                    reason=hq.outcome.reason,
                    boundary=hq.outcome.boundary,
                )
                return (req, hq, None, hq.outcome.reason)
            reason = hq.outcome.reason if hq.outcome is not None else "历史补读查询失败"
            return (None, hq, None, reason)

        backfilled, check_err = _validate_seq_backfill_batches(hq.page, start_seq, end_seq)
        if check_err is not None:
            return (None, hq, None, check_err)
        return (None, hq, backfilled, None)

    def _deliver_run_to_task(
        self,
        task: _ManagedTask,
        run: Sequence[Batch],
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """按逐批缺失与断点语义向单个任务投递恢复后的后继批次段。"""
        for batch in run:
            if task.state != "running":
                return None
            has_gap = batch.discontinuous or _batch_has_missing_samples(batch)
            triggered = self._deliver_batch_to_one_task(
                task,
                batch,
                has_gap=has_gap,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered
        return None

    def _apply_complete_seq_plan(
        self,
        task: _ManagedTask,
        *,
        gap_id: str,
        seq_range: tuple[int, int],
        gap_time: tuple[float, float] | None,
        run: Sequence[Batch],
        plan: tuple[LiveHistoryQueryResult, tuple[Batch, ...] | None, str | None],
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """应用已完成底层流提交后的 Complete 补读计划，并对后继批执行逐批缺失检查。"""
        hq, backfilled, fail_reason = plan
        if backfilled is None or hq.page is None:
            return self._finalize_complete_backfill_failure(
                task,
                gap_id=gap_id,
                gap_kind="batch_seq_gap",
                req_seq_range=seq_range,
                req_time_range=gap_time,
                known_missing=None,
                hq=hq,
                fail_reason=fail_reason or "历史补读失败",
                events=events,
            )

        start_seq, end_seq = seq_range
        attempt = BackfillAttemptRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            succeeded=True,
            requested_seq_range=seq_range,
            requested_time_range=gap_time,
            backfilled_batch_seqs=tuple(b.batch_seq for b in backfilled),
            backfilled_sample_count=sum(len(b.samples) for b in backfilled),
            truncated=hq.page.truncated,
            reason=f"历史补读成功补齐缺失批次 [{start_seq}, {end_seq}]。",
            attempted_at=_utc_now_iso(),
        )
        evt = GapEventRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            gap_kind="batch_seq_gap",
            policy="complete",
            batch_size=task.config.batch_size,
            resolution="backfilled",
            missing_seq_range=seq_range,
            time_range=gap_time,
            missing_sample_count=0,
            backfill_attempt=attempt,
            reason=attempt.reason,
            recorded_at=_utc_now_iso(),
        )
        task.record_gap_event(evt)
        self._collect_gap(events, task.task_id, evt)

        for batch in backfilled:
            res = task.ingest_batch(
                batch,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
        return self._deliver_run_to_task(
            task, run, produced=produced, events=events, now_mono=now_mono
        )

    def _commit_seq_gap_stream(
        self,
        *,
        shared_backfilled: tuple[Batch, ...] | None,
        any_latest: bool,
        run: tuple[Batch, ...],
        latest_boundary: SessionBoundary,
    ) -> None:
        """先原子提交底层实时流，确保提交失败前不修改任何任务状态或结果。"""
        if shared_backfilled is not None:
            combined = shared_backfilled + run
            self._stream.commit_recovered_batches(combined, allow_gap=False)
            for item in combined:
                self._update_coordinator_segment_bounds(item)
            return
        if not any_latest:
            return
        self._stream.commit_recovered_batches(
            run,
            allow_gap=True,
            gap_boundary=latest_boundary,
        )
        for item in run:
            self._update_coordinator_segment_bounds(item)

    def _apply_seq_gap_to_task(
        self,
        task: _ManagedTask,
        *,
        seq_range: tuple[int, int],
        run: tuple[Batch, ...],
        first_cand_ts: float | None,
        from_cursor: str,
        latest_reason: str,
        complete_plans: Mapping[
            str, tuple[LiveHistoryQueryResult, tuple[Batch, ...] | None, str | None]
        ],
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """按单个任务的缺失策略应用已完成底层提交的缺口段处置结果。"""
        start_seq, end_seq = seq_range
        gap_id = f"gap-{uuid.uuid4().hex[:10]}"
        gap_time = (
            (task.last_sample_time, first_cand_ts)
            if (task.last_sample_time is not None and first_cand_ts is not None)
            else None
        )
        if task.config.gap_policy == "stop":
            reason = f"检测到批次序号缺口 [{start_seq}, {end_seq}]，Stop 策略立即暂停。"
            task.pause("gap_detected", reason)
            evt = GapEventRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind="batch_seq_gap",
                policy="stop",
                batch_size=task.config.batch_size,
                resolution="paused_stop_policy",
                missing_seq_range=seq_range,
                time_range=gap_time,
                missing_sample_count=None,
                reason=reason,
                recorded_at=_utc_now_iso(),
            )
            task.record_gap_event(evt)
            self._collect_gap(events, task.task_id, evt)
            return None

        if task.config.gap_policy == "latest":
            discarded = self._discard_partial_pending(task)
            reason = f"Latest 策略显式跳过缺失批次 [{start_seq}, {end_seq}]。"
            skip = SkippedRangeRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind="batch_seq_gap",
                from_cursor=from_cursor,
                to_cursor=run[0].cursor,
                missing_seq_range=seq_range,
                discarded_pending_seqs=discarded,
                time_range=gap_time,
                missing_sample_count=None,
                reason=reason,
                detected_at=_utc_now_iso(),
            )
            evt = GapEventRecord(
                gap_id=gap_id,
                segment_id=task.segment_meta.segment_id,
                gap_kind="batch_seq_gap",
                policy="latest",
                batch_size=task.config.batch_size,
                resolution="skipped",
                missing_seq_range=seq_range,
                time_range=gap_time,
                missing_sample_count=None,
                skipped_range=skip,
                reason=reason,
                recorded_at=_utc_now_iso(),
            )
            task.record_gap_event(evt)
            self._collect_gap(events, task.task_id, evt)
            task.pending_gap_boundary_reason = latest_reason
            return self._deliver_run_to_task(
                task, run, produced=produced, events=events, now_mono=now_mono
            )

        return self._apply_complete_seq_plan(
            task,
            gap_id=gap_id,
            seq_range=seq_range,
            gap_time=gap_time,
            run=run,
            plan=complete_plans[task.task_id],
            produced=produced,
            events=events,
            now_mono=now_mono,
        )

    def _process_one_seq_gap_run(
        self,
        seq_range: tuple[int, int],
        run: tuple[Batch, ...],
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """对单个 (缺口区间, 连续后继段) 先规划补读、再原子提交底层流、最后更新各任务。"""
        start_seq, end_seq = seq_range
        first_cand_ts, _ = _batch_time_bounds(run[0])
        running_tasks = [task for task in self._tasks.values() if task.state == "running"]
        if not running_tasks:
            return None

        complete_plans: dict[
            str, tuple[LiveHistoryQueryResult, tuple[Batch, ...] | None, str | None]
        ] = {}
        shared_backfilled: tuple[Batch, ...] | None = None
        any_latest = any(task.config.gap_policy == "latest" for task in running_tasks)

        for task in running_tasks:
            if task.config.gap_policy != "complete":
                continue
            gap_time = (
                (task.last_sample_time, first_cand_ts)
                if (task.last_sample_time is not None and first_cand_ts is not None)
                else None
            )
            triggered, hq, backfilled, err_reason = self._plan_complete_seq_backfill(
                task, seq_range, gap_time
            )
            if triggered is not None:
                return triggered
            complete_plans[task.task_id] = (hq, backfilled, err_reason)
            if backfilled is not None and shared_backfilled is None:
                shared_backfilled = backfilled

        latest_reason = f"latest_skipped_seq_{start_seq}_{end_seq}"
        latest_boundary = SessionBoundary(
            kind="discontinuous",
            timestamp=first_cand_ts,
            received_at=run[0].received_at,
            reason=latest_reason,
            batch_seq=run[0].batch_seq,
        )
        from_cursor = self._stream.current_cursor
        self._commit_seq_gap_stream(
            shared_backfilled=shared_backfilled,
            any_latest=any_latest,
            run=run,
            latest_boundary=latest_boundary,
        )

        for task in running_tasks:
            triggered = self._apply_seq_gap_to_task(
                task,
                seq_range=seq_range,
                run=run,
                first_cand_ts=first_cand_ts,
                from_cursor=from_cursor,
                latest_reason=latest_reason,
                complete_plans=complete_plans,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered
        return None

    def _cursor_expired_seq_bounds(
        self,
        step: LivePullStepResult,
    ) -> tuple[int | None, int | None, int | None]:
        """解析游标过期时的起始缺失序号、上游最早保留序号与最新保留序号。"""
        highest = self._stream.live_source.tracker.highest_accepted_seq
        req_seq = highest if highest is not None else _parse_cursor_seq(step.outcome.cursor)
        start_seq = None if req_seq is None else req_seq + 1
        earliest_seq = _parse_cursor_seq(step.outcome.earliest_available_cursor)
        latest_seq = _parse_cursor_seq(step.outcome.latest_available_cursor) or earliest_seq
        return (start_seq, earliest_seq, latest_seq)

    @staticmethod
    def _effective_expired_range(
        start_seq: int | None,
        earliest_seq: int | None,
        latest_seq: int | None,
        replacement: LiveDataStream | None,
        outcome_earliest_cursor: str | None,
        outcome_latest_cursor: str | None,
    ) -> tuple[tuple[int, int] | None, str | None, bool]:
        """结合新订阅起始游标计算 (完整缺口闭区间, 目标末端游标, 是否独立重编号)。"""
        rep_cursor = (
            None
            if replacement is None
            else replacement.live_source.subscription.initial_cursor
        )
        rep_init_seq = _parse_cursor_seq(rep_cursor)
        if start_seq is None:
            fallback_cursor = rep_cursor or outcome_latest_cursor or outcome_earliest_cursor
            return (None, fallback_cursor, True)

        if rep_init_seq is not None and rep_init_seq >= start_seq - 1:
            end_seq = rep_init_seq
            to_cursor = (
                rep_cursor
                if (latest_seq is None or rep_init_seq >= latest_seq)
                else (outcome_earliest_cursor or rep_cursor)
            )
            seq_range = (start_seq, end_seq) if end_seq >= start_seq else None
            return (seq_range, to_cursor, False)

        end_seq = latest_seq if latest_seq is not None else earliest_seq
        to_cursor = outcome_latest_cursor or outcome_earliest_cursor or rep_cursor
        seq_range = (
            (start_seq, end_seq) if (end_seq is not None and end_seq >= start_seq) else None
        )
        return (seq_range, to_cursor, True)

    def _refresh_history_if_advanced(
        self,
        task: _ManagedTask,
        hq: LiveHistoryQueryResult,
        full_range: tuple[int, int] | None,
        latest_seq: int | None,
    ) -> tuple[RecoveryConfirmationRequest | None, LiveHistoryQueryResult]:
        """重订阅基线高于旧 latest 且初次历史未覆盖到新基线时，补充查询一次历史以防竞态漏批。"""
        if full_range is None or latest_seq is None or full_range[1] <= latest_seq:
            return (None, hq)
        if hq.ok and hq.page is not None:
            max_hist_seq = max((b.batch_seq for b in hq.page.batches), default=-1)
            if max_hist_seq >= full_range[1]:
                return (None, hq)
        refreshed = self._query_history(
            channels=tuple(task.active_channels.keys()),
            start_time=task.last_sample_time,
            end_time=None,
            max_batches=task.config.history_query_max_batches,
        )
        if refreshed.outcome is not None and refreshed.outcome.outcome_kind == "session_changed":
            req = self._trigger_transition(
                "session_changed",
                reason=refreshed.outcome.reason,
                boundary=refreshed.outcome.boundary,
                expected_new_session_id=refreshed.outcome.current_session_id,
            )
            return (req, refreshed)
        if refreshed.outcome is not None and refreshed.outcome.outcome_kind == "history_cleared":
            req = self._trigger_transition(
                "history_cleared",
                reason=refreshed.outcome.reason,
                boundary=refreshed.outcome.boundary,
            )
            return (req, refreshed)
        return (None, refreshed)

    def _validate_complete_cursor_history(
        self,
        task: _ManagedTask,
        hq: LiveHistoryQueryResult,
        target_range: tuple[int, int] | None,
    ) -> tuple[tuple[Batch, ...] | None, tuple[int, int] | None, str | None]:
        """核验游标过期场景下 Complete 的历史补读是否完整覆盖至重订阅衔接点。"""
        if not hq.ok or hq.page is None:
            reason = hq.outcome.reason if hq.outcome is not None else "历史补读查询失败"
            return (None, target_range, reason)
        if target_range is not None:
            backfilled, err = _validate_seq_backfill_batches(
                hq.page, target_range[0], target_range[1]
            )
            return ((backfilled, target_range, None) if err is None else (None, target_range, err))

        expected_start = 1 if task.last_accepted_seq is None else task.last_accepted_seq + 1
        ordered = tuple(
            sorted(
                (b for b in hq.page.batches if b.batch_seq >= expected_start),
                key=lambda item: item.batch_seq,
            )
        )
        if hq.page.truncated or not ordered or ordered[0].batch_seq != expected_start:
            reason = (
                f"历史补读无法从预期序号 batch_seq={expected_start} 连续衔接"
                f"（truncated={hq.page.truncated}）。"
            )
            return (None, None, reason)
        inferred = (ordered[0].batch_seq, ordered[-1].batch_seq)
        backfilled, err = _validate_seq_backfill_batches(hq.page, inferred[0], inferred[1])
        return ((backfilled, inferred, None) if err is None else (None, inferred, err))

    def _probe_cursor_expired_histories(
        self,
        running_tasks: Sequence[_ManagedTask],
    ) -> tuple[RecoveryConfirmationRequest | None, dict[str, LiveHistoryQueryResult], bool]:
        """在旧订阅仍开启时只读查询所有 Complete 任务的历史响应，并预判是否需要探测重订阅。"""
        queries: dict[str, LiveHistoryQueryResult] = {}
        any_viable = False
        for task in running_tasks:
            if task.config.gap_policy != "complete":
                continue
            hq = self._query_history(
                channels=tuple(task.active_channels.keys()),
                start_time=task.last_sample_time,
                end_time=None,
                max_batches=task.config.history_query_max_batches,
            )
            if hq.outcome is not None and hq.outcome.outcome_kind == "session_changed":
                req = self._trigger_transition(
                    "session_changed",
                    reason=hq.outcome.reason,
                    boundary=hq.outcome.boundary,
                    expected_new_session_id=hq.outcome.current_session_id,
                )
                return (req, queries, False)
            if hq.outcome is not None and hq.outcome.outcome_kind == "history_cleared":
                req = self._trigger_transition(
                    "history_cleared",
                    reason=hq.outcome.reason,
                    boundary=hq.outcome.boundary,
                )
                return (req, queries, False)
            queries[task.task_id] = hq
            if hq.ok and hq.page is not None and not hq.page.truncated and hq.page.batches:
                any_viable = True
        return (None, queries, any_viable)

    def _try_same_session_resubscribe(
        self,
    ) -> tuple[LiveDataStream | None, RecoveryConfirmationRequest | None]:
        """执行同会话重订阅并在检测到固件/代次/会话变化时升级为待确认请求。"""
        try:
            return (self._resubscribe_same_session(), None)
        except RealtimeCapabilityError as exc:
            trigger: TransitionTrigger = (
                "firmware_changed"
                if exc.diagnostic.code == "FIRMWARE_CHANGED"
                else (
                    "history_cleared"
                    if exc.diagnostic.outcome_kind == "history_cleared"
                    else "session_changed"
                )
            )
            req = self._trigger_transition(
                trigger,
                reason=exc.diagnostic.reason,
                expected_new_firmware=(
                    str(exc.diagnostic.details.get("new_firmware"))
                    if exc.diagnostic.details.get("new_firmware") is not None
                    else None
                ),
            )
            return (None, req)

    def _evaluate_cursor_expired_complete_tasks(
        self,
        running_tasks: Sequence[_ManagedTask],
        histories: dict[str, LiveHistoryQueryResult],
        *,
        full_range: tuple[int, int] | None,
        latest_seq: int | None,
        replacement: LiveDataStream | None,
    ) -> tuple[
        RecoveryConfirmationRequest | None,
        dict[str, tuple[tuple[Batch, ...] | None, tuple[int, int] | None, str | None]],
        bool,
    ]:
        """校验全部 Complete 任务的游标过期历史补读（必要时重查新推进的基线区间）。"""
        complete_results: dict[
            str, tuple[tuple[Batch, ...] | None, tuple[int, int] | None, str | None]
        ] = {}
        any_complete_ok = False
        for task in running_tasks:
            if task.config.gap_policy != "complete":
                continue
            ref_req, hq = self._refresh_history_if_advanced(
                task, histories[task.task_id], full_range, latest_seq
            )
            if ref_req is not None:
                return (ref_req, complete_results, False)
            histories[task.task_id] = hq
            validated = self._validate_complete_cursor_history(task, hq, full_range)
            complete_results[task.task_id] = validated
            if validated[0] is not None:
                any_complete_ok = True
        return (None, complete_results, any_complete_ok)

    def _handle_cursor_expired(
        self,
        step: LivePullStepResult,
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> tuple[RecoveryConfirmationRequest | None, bool]:
        """处置 CURSOR_EXPIRED：核对至新订阅完整基线区间，确认可恢复前不关闭旧订阅。"""
        running_tasks = [task for task in self._tasks.values() if task.state == "running"]
        if not running_tasks:
            return (None, False)

        outcome = step.outcome
        start_seq, earliest_seq, latest_seq = self._cursor_expired_seq_bounds(step)
        evicted_only = (
            (start_seq, earliest_seq - 1)
            if (start_seq is not None and earliest_seq is not None and earliest_seq > start_seq)
            else None
        )

        triggered, histories, any_complete_viable = self._probe_cursor_expired_histories(
            running_tasks
        )
        if triggered is not None:
            return (triggered, False)

        any_latest = any(task.config.gap_policy == "latest" for task in running_tasks)
        replacement: LiveDataStream | None = None
        if any_latest or any_complete_viable:
            replacement, req = self._try_same_session_resubscribe()
            if req is not None:
                return (req, False)

        full_range, to_cursor, independent_renumbering = self._effective_expired_range(
            start_seq,
            earliest_seq,
            latest_seq,
            replacement,
            outcome.earliest_available_cursor,
            outcome.latest_available_cursor,
        )

        ref_req, complete_results, any_complete_ok = (
            self._evaluate_cursor_expired_complete_tasks(
                running_tasks,
                histories,
                full_range=full_range,
                latest_seq=latest_seq,
                replacement=replacement,
            )
        )
        if ref_req is not None:
            if replacement is not None:
                replacement.close()
            return (ref_req, False)

        keep_replacement = replacement is not None and (any_latest or any_complete_ok)
        if replacement is not None and not keep_replacement:
            replacement.close()
            replacement = None

        rep_cursor = (
            None
            if replacement is None
            else replacement.live_source.subscription.initial_cursor
        )
        for task in running_tasks:
            gap_id = f"gap-{uuid.uuid4().hex[:10]}"
            if task.config.gap_policy == "stop":
                reason = f"游标过期（{outcome.cursor}），Stop 策略立即暂停。"
                task.pause("gap_detected", reason)
                evt = GapEventRecord(
                    gap_id=gap_id,
                    segment_id=task.segment_meta.segment_id,
                    gap_kind="cursor_expired",
                    policy="stop",
                    batch_size=task.config.batch_size,
                    resolution="paused_stop_policy",
                    missing_seq_range=evicted_only or full_range,
                    missing_sample_count=outcome.missing_sample_count,
                    reason=reason,
                    recorded_at=_utc_now_iso(),
                )
                task.record_gap_event(evt)
                self._collect_gap(events, task.task_id, evt)
                continue

            if task.config.gap_policy == "latest":
                discarded = self._discard_partial_pending(task)
                reason = (
                    f"Latest 策略跳过过期及未消费游标范围（{outcome.cursor} -> "
                    f"{to_cursor or 'latest'}）。"
                )
                skip = SkippedRangeRecord(
                    gap_id=gap_id,
                    segment_id=task.segment_meta.segment_id,
                    gap_kind="cursor_expired",
                    from_cursor=outcome.cursor,
                    to_cursor=to_cursor,
                    missing_seq_range=full_range,
                    discarded_pending_seqs=discarded,
                    missing_sample_count=outcome.missing_sample_count,
                    reason=reason,
                    detected_at=_utc_now_iso(),
                )
                evt = GapEventRecord(
                    gap_id=gap_id,
                    segment_id=task.segment_meta.segment_id,
                    gap_kind="cursor_expired",
                    policy="latest",
                    batch_size=task.config.batch_size,
                    resolution="skipped",
                    missing_seq_range=full_range,
                    missing_sample_count=outcome.missing_sample_count,
                    skipped_range=skip,
                    reason=reason,
                    recorded_at=_utc_now_iso(),
                )
                task.record_gap_event(evt)
                self._collect_gap(events, task.task_id, evt)
                task.pending_gap_boundary_reason = f"cursor_expired_skipped:{outcome.cursor}"
                continue

            self._apply_complete_cursor_plan(
                task,
                gap_id=gap_id,
                outcome_missing=outcome.missing_sample_count,
                hq=histories[task.task_id],
                validated=complete_results[task.task_id],
                independent_renumbering=independent_renumbering,
                replacement_cursor=rep_cursor,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )

        if not keep_replacement or replacement is None:
            return (None, False)

        old_stream = self._stream
        old_stream.live_source.transfer_client_ownership_to(replacement.live_source)
        self._stream = replacement
        self._current_segment.subscription_id = replacement.live_source.subscription_id
        self._current_segment.source_ref = replacement.source_ref
        old_stream.close()
        return (None, True)

    def _apply_complete_cursor_plan(
        self,
        task: _ManagedTask,
        *,
        gap_id: str,
        outcome_missing: int | None,
        hq: LiveHistoryQueryResult,
        validated: tuple[tuple[Batch, ...] | None, tuple[int, int] | None, str | None],
        independent_renumbering: bool,
        replacement_cursor: str | None,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> None:
        """应用游标过期场景下 Complete 任务的补读成功或失败暂停状态。"""
        backfilled, resolved_range, fail_reason = validated
        if backfilled is None or hq.page is None:
            self._finalize_complete_backfill_failure(
                task,
                gap_id=gap_id,
                gap_kind="cursor_expired",
                req_seq_range=resolved_range,
                req_time_range=None,
                known_missing=outcome_missing,
                hq=hq,
                fail_reason=fail_reason or "历史补读无法补齐全部过期与保留批次",
                events=events,
            )
            return

        range_label = list(resolved_range) if resolved_range else []
        attempt = BackfillAttemptRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            succeeded=True,
            requested_seq_range=resolved_range,
            backfilled_batch_seqs=tuple(b.batch_seq for b in backfilled),
            backfilled_sample_count=sum(len(b.samples) for b in backfilled),
            truncated=hq.page.truncated,
            reason=f"游标过期后通过历史补读完整恢复批次 {range_label}。",
            attempted_at=_utc_now_iso(),
        )
        evt = GapEventRecord(
            gap_id=gap_id,
            segment_id=task.segment_meta.segment_id,
            gap_kind="cursor_expired",
            policy="complete",
            batch_size=task.config.batch_size,
            resolution="backfilled",
            missing_seq_range=resolved_range,
            missing_sample_count=0,
            backfill_attempt=attempt,
            reason=attempt.reason,
            recorded_at=_utc_now_iso(),
        )
        task.record_gap_event(evt)
        self._collect_gap(events, task.task_id, evt)
        for batch in backfilled:
            res = task.ingest_batch(
                batch,
                stream=self._stream,
                upstream_has_more=self._upstream_has_more,
                now_mono=now_mono,
            )
            self._collect_results(produced, task.task_id, res)
        if independent_renumbering:
            # 新订阅独立重编号无法证明与旧序列末端无缝衔接，首条新批必须显式标记断点。
            task.pending_gap_boundary_reason = (
                f"cursor_expired_resubscribed_seq_reset:{replacement_cursor or 'unknown'}"
            )

    def _deliver_batch_to_one_task(
        self,
        task: _ManagedTask,
        batch: Batch,
        *,
        has_gap: bool,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """向单个活跃任务投递一条批次。"""
        if task.state != "running":
            return None
        if has_gap:
            return self._handle_batch_gap_for_task(
                task,
                batch,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
        res = task.ingest_batch(
            batch,
            stream=self._stream,
            upstream_has_more=self._upstream_has_more,
            now_mono=now_mono,
        )
        self._collect_results(produced, task.task_id, res)
        return None

    def _deliver_single_batch_to_tasks(
        self,
        batch: Batch,
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """将单条批次分发到各活跃任务，若触发跨会话确认则提前返回确认请求。"""
        has_gap = batch.discontinuous or _batch_has_missing_samples(batch)
        for task in self._tasks.values():
            triggered = self._deliver_batch_to_one_task(
                task,
                batch,
                has_gap=has_gap,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered
        return None

    def _deliver_batches(
        self,
        batches: Sequence[Batch],
        *,
        produced: dict[str, list[TaskResultRecord]],
        events: dict[str, list[GapEventRecord]],
        now_mono: float,
    ) -> RecoveryConfirmationRequest | None:
        """将已通过契约校验的新批次逐批分发至全部活跃任务。"""
        for batch in batches:
            self._update_coordinator_segment_bounds(batch)
            triggered = self._deliver_single_batch_to_tasks(
                batch,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            if triggered is not None:
                return triggered
        return None

    def _apply_timeout_staleness(self, *, is_transport_timeout: bool, now_mono: float) -> None:
        """处理超时响应的新鲜度过期标记（绝不伪造缺失样本数，执行状态仍保持 running）。"""
        for task in self._tasks.values():
            if task.state != "running":
                continue
            if is_transport_timeout:
                task.mark_stale("传输请求超时（未伪造缺失样本数），当前结果可能已过期。")
            else:
                task.refresh_staleness(now_mono)

    def _update_coordinator_segment_bounds(self, batch: Batch) -> None:
        """更新协调器当前分段的批次序号与时间范围统计。"""
        if self._current_segment.first_batch_seq is None:
            self._current_segment.first_batch_seq = batch.batch_seq
        self._current_segment.last_batch_seq = batch.batch_seq
        self._current_segment.accepted_batch_count += 1
        first_ts, last_ts = _batch_time_bounds(batch)
        if first_ts is not None and self._current_segment.first_sample_time is None:
            self._current_segment.first_sample_time = first_ts
        if last_ts is not None:
            self._current_segment.last_valid_sample_time = last_ts

    def step_pull(
        self,
        *,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = DEFAULT_PULL_TIMEOUT_MS,
        cursor: str | None = None,
        request_timeout_s: float | None = None,
    ) -> CoordinatorStepResult:
        """从绑定的实时流拉取一轮增量并按各任务策略推进，未确认切换前拒绝静默续拉。"""
        if self._closed:
            raise ValueError("实时流任务协调器已关闭，无法继续拉取。")
        if self._pending_confirmation is not None:
            raise RecoveryConfirmationRequiredError(
                "存在未确认的断连、固件或会话切换边界，请先调用 confirm_recovery 确认分段恢复。"
            )

        step = self._stream.pull_once(
            max_batches=max_batches,
            max_samples=max_samples,
            timeout_ms=timeout_ms,
            cursor=cursor,
            request_timeout_s=request_timeout_s,
        )
        now_mono = self._clock()
        produced: dict[str, list[TaskResultRecord]] = {}
        events: dict[str, list[GapEventRecord]] = {}
        outcome = step.outcome
        self._upstream_has_more = step.has_more

        if outcome.error_code in ("BRIDGE_UNAVAILABLE", "BRIDGE_RESPONSE_INVALID"):
            req = self._trigger_transition(
                "transport_disconnected",
                reason=outcome.reason,
                boundary=step.transport_boundary,
            )
            return CoordinatorStepResult(pull_step=step, triggered_confirmation=req)

        if outcome.outcome_kind in ("session_changed", "history_cleared"):
            trigger: TransitionTrigger = (
                "session_changed"
                if outcome.outcome_kind == "session_changed"
                else "history_cleared"
            )
            req = self._trigger_transition(
                trigger,
                reason=outcome.reason,
                boundary=outcome.boundary,
                expected_new_session_id=outcome.current_session_id,
            )
            return CoordinatorStepResult(pull_step=step, triggered_confirmation=req)

        if outcome.outcome_kind == "session_ended":
            if step.batches:
                self._deliver_batches(
                    step.batches,
                    produced=produced,
                    events=events,
                    now_mono=now_mono,
                )
            req = self._trigger_transition(
                "session_ended",
                reason=outcome.reason,
                boundary=SessionBoundary(
                    kind="session_ended",
                    timestamp=None,
                    received_at=time.time() * 1000.0,
                    reason=outcome.reason,
                    batch_seq=self._stream.live_source.tracker.highest_accepted_seq,
                ),
            )
            return CoordinatorStepResult(
                pull_step=step,
                produced_results=produced,
                gap_events=events,
                triggered_confirmation=req,
            )

        if outcome.outcome_kind == "timeout":
            self._apply_timeout_staleness(
                is_transport_timeout=outcome.error_code == "BRIDGE_TIMEOUT",
                now_mono=now_mono,
            )
            return CoordinatorStepResult(pull_step=step)

        if outcome.outcome_kind == "cursor_expired":
            req, resubscribed = self._handle_cursor_expired(
                step,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            return CoordinatorStepResult(
                pull_step=step,
                produced_results=produced,
                gap_events=events,
                triggered_confirmation=req,
                resubscribed_same_session=resubscribed,
            )

        if outcome.error_code == "BATCH_SEQ_GAP" and step.gap_candidate_batches:
            req = self._handle_batch_seq_gap(
                step,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            return CoordinatorStepResult(
                pull_step=step,
                produced_results=produced,
                gap_events=events,
                triggered_confirmation=req,
            )

        if outcome.ok and step.batches:
            req = self._deliver_batches(
                step.batches,
                produced=produced,
                events=events,
                now_mono=now_mono,
            )
            return CoordinatorStepResult(
                pull_step=step,
                produced_results=produced,
                gap_events=events,
                triggered_confirmation=req,
            )

        for task in self._tasks.values():
            task.refresh_staleness(now_mono)
        return CoordinatorStepResult(pull_step=step)

    def _validate_recovery_confirmation(
        self,
        new_stream: LiveDataStream,
        *,
        confirmed: bool,
        confirmed_by: str,
        expected_session_id: str,
        expected_firmware: object,
        task_ids: Sequence[str] | None,
    ) -> tuple[RecoveryConfirmationRequest, set[str]]:
        """在分段恢复前严格校验确认标记、目标会话与固件身份、新流状态及任务边界。"""
        req = self._pending_confirmation
        if req is None:
            raise RecoveryConfirmationRequiredError("当前不存在待确认的断连、固件或会话切换事件。")
        if confirmed is not True:
            raise RecoveryConfirmationRequiredError("confirmed 必须显式为 True，禁止未确认恢复。")
        if not isinstance(confirmed_by, str) or not confirmed_by.strip():
            raise ValueError("confirmed_by 必须为非空确认人标识。")
        if not isinstance(new_stream, LiveDataStream):
            raise ValueError("new_stream 必须为有效的 LiveDataStream 实例。")
        if new_stream.state != "active":
            raise RecoveryConfirmationRequiredError(
                f"候选恢复流状态为 {new_stream.state}，必须绑定 active 状态的新实时流。"
            )
        if new_stream is self._stream:
            raise RecoveryConfirmationRequiredError(
                "分段恢复必须绑定重新建立的新实时流实例，禁止复用已失效的旧流。"
            )
        if expected_session_id != new_stream.session.session_id:
            raise RecoveryConfirmationRequiredError(
                f"确认的目标会话 {expected_session_id} 与候选新流会话 "
                f"{new_stream.session.session_id} 不一致，已拒绝恢复。"
            )
        self._validate_transition_identity_change(req, new_stream)
        firmware_changed = (
            req.trigger == "firmware_changed"
            or new_stream.session.firmware != req.previous_firmware
        )
        if firmware_changed and expected_firmware is _UNSET_FIRMWARE:
            raise RecoveryConfirmationRequiredError(
                "检测到固件变更，confirm_recovery 必须显式传入 expected_firmware 进行核对。"
            )
        if (
            expected_firmware is not _UNSET_FIRMWARE
            and expected_firmware != new_stream.session.firmware
        ):
            raise RecoveryConfirmationRequiredError(
                f"确认的目标固件 {expected_firmware!r} 与候选新流固件 "
                f"{new_stream.session.firmware!r} 不一致，已拒绝恢复。"
            )

        target_resume = self._resolve_resume_task_ids(task_ids)
        for task in self._tasks.values():
            if task.state != "stopped":
                _select_channels_for_task(new_stream, task.config.channels)
        return (req, target_resume)

    @staticmethod
    def _validate_transition_identity_change(
        req: RecoveryConfirmationRequest,
        new_stream: LiveDataStream,
    ) -> None:
        """核验新流身份确实已脱离已作废的旧会话、旧固件或旧历史代次。"""
        if req.trigger == "session_changed" and (
            new_stream.session.session_id == req.previous_session_id
        ):
            raise RecoveryConfirmationRequiredError(
                f"会话已切换，候选恢复流不能仍绑定已失效的旧会话 {req.previous_session_id}。"
            )
        if req.trigger == "firmware_changed" and (
            new_stream.session.firmware == req.previous_firmware
        ):
            raise RecoveryConfirmationRequiredError(
                f"固件已变更，候选恢复流不能仍绑定旧固件 {req.previous_firmware!r}。"
            )
        stale_history_rev = (
            req.trigger == "history_cleared"
            and new_stream.session.session_id == req.previous_session_id
            and new_stream.live_source.history_revision == req.previous_history_revision
        )
        if stale_history_rev:
            raise RecoveryConfirmationRequiredError(
                f"历史已清空，候选恢复流不能仍停留在旧 history_revision="
                f"{req.previous_history_revision}。"
            )

    def _resolve_resume_task_ids(self, task_ids: Sequence[str] | None) -> set[str]:
        """解析本次确认应恢复的任务集合，永久拒绝重启已终止（stopped）任务。"""
        if task_ids is None:
            return {
                tid for tid, task in self._tasks.items() if task.state == "awaiting_reconfirm"
            }
        selected: set[str] = set()
        for tid in task_ids:
            task = self._require_task(tid)
            if task.state == "stopped":
                raise ValueError(f"已终止任务 {tid} 不能通过 confirm_recovery 重新启动。")
            selected.add(tid)
        return selected

    def confirm_recovery(
        self,
        new_stream: LiveDataStream,
        *,
        confirmed: bool,
        confirmed_by: str,
        expected_session_id: str,
        expected_firmware: str | None = _UNSET_FIRMWARE,  # type: ignore[assignment]
        note: str = "",
        task_ids: Sequence[str] | None = None,
        close_previous_stream: bool = True,
    ) -> RecoveryConfirmationRecord:
        """经明确人工/调用方确认后封闭旧分段、开启新分段并恢复依赖任务，绝不静默拼接。"""
        req, resume_set = self._validate_recovery_confirmation(
            new_stream,
            confirmed=confirmed,
            confirmed_by=confirmed_by,
            expected_session_id=expected_session_id,
            expected_firmware=expected_firmware,
            task_ids=task_ids,
        )
        now_iso = _utc_now_iso()
        now_mono = self._clock()
        diffs = _compute_stream_differences(self._current_segment, new_stream)

        prev_closed = self._current_segment.to_record(
            status="closed",
            ended_at=now_iso,
            end_boundary=req.boundary,
        )
        self._closed_segments.append(prev_closed)

        self._segment_counter += 1
        start_boundary = SessionBoundary(
            kind="recovery_confirmed",
            timestamp=None,
            received_at=time.time() * 1000.0,
            reason=f"confirmed_by={confirmed_by.strip()};{req.trigger}",
        )
        new_segment = self._new_segment_meta(
            new_stream,
            segment_index=self._segment_counter,
            start_boundary=start_boundary,
            confirmed_from_segment_id=prev_closed.segment_id,
        )

        old_stream = self._stream
        self._stream = new_stream
        self._current_segment = new_segment
        self._pending_confirmation = None
        self._upstream_has_more = False

        resumed_ids: list[str] = []
        unchanged_paused: list[str] = []
        unchanged_stopped: list[str] = []
        for tid, task in self._tasks.items():
            if task.state == "stopped":
                unchanged_stopped.append(tid)
                continue
            should_resume = tid in resume_set
            task.switch_to_new_segment(
                new_stream=new_stream,
                new_segment_meta=new_segment,
                end_boundary=req.boundary,
                ended_at=now_iso,
                resume_task=should_resume,
                now_mono=now_mono,
            )
            if should_resume:
                resumed_ids.append(tid)
            else:
                unchanged_paused.append(tid)

        if close_previous_stream:
            old_stream.close()

        record = RecoveryConfirmationRecord(
            confirmation_id=req.confirmation_id,
            trigger=req.trigger,
            confirmed_by=confirmed_by.strip(),
            confirmed_at=now_iso,
            note=note.strip(),
            previous_segment_id=prev_closed.segment_id,
            new_segment_id=new_segment.segment_id,
            previous_session_id=prev_closed.session_id,
            new_session_id=new_stream.session.session_id,
            previous_firmware=prev_closed.firmware,
            new_firmware=new_stream.session.firmware,
            differences=diffs,
            resumed_task_ids=tuple(resumed_ids),
            unchanged_paused_task_ids=tuple(unchanged_paused),
            unchanged_stopped_task_ids=tuple(unchanged_stopped),
            silent_stitching_occurred=False,
        )
        self._recovery_records.append(record)
        return record

    def close(self) -> Mapping[str, object] | None:
        """释放当前实时订阅并标记协调器关闭，不停止上游原有采样。"""
        if self._closed:
            return None
        self._closed = True
        return self._stream.close()

    def __enter__(self) -> LiveStreamTaskCoordinator:
        """支持上下文管理器自动释放订阅。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时释放独立订阅。"""
        self.close()
