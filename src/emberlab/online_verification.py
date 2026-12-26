"""A3/A5 实机在线分析时间线、故障隔离与三态性能对照只读核对模块（v0.1 T23 / Issue #24）。

本模块严格执行只读分析与核对，不调用任何真实设备、不修改采样配置、不注入或自定实测性能验收阈值。
缺少真实 MCU 与普通传感器实测资料、或来源为本地开发副本回环/离线夹具时，一律标明
`hardware_verified = False` 与 `hardware_status = "unverified"`，严禁将模拟或回环冒充实测。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from emberlab.raw_verification import (
    EvidenceOrigin,
    HardwareAcceptanceStatus,
    HardwareCaptureProfile,
    OverallAcceptanceStatus,
    _clean_optional_str,
    _parse_capture_profile,
    _require_strict_bool,
    _require_strict_float,
    _require_strict_int,
    _utc_now_iso,
)

ONLINE_VERIFICATION_SCHEMA_VERSION = 1
DEFAULT_THRESHOLD_POLICY = "deferred_until_real_hardware_baseline"

UpdatePhase = Literal[
    "initial_online",
    "foreground_busy",
    "panel_closed",
    "after_dialog_exit",
]
FaultScenarioId = Literal[
    "backlog_gap",
    "disconnect_recovery",
    "task_exception",
    "lab_exit",
]
LoadStateName = Literal[
    "lab_disabled",
    "subscribe_only",
    "analysis_running",
]

ALLOWED_MCP_LAB_TOOLS: frozenset[str] = frozenset(
    {
        "lab_status",
        "lab_start",
        "lab_execute",
        "lab_results",
        "lab_interrupt",
        "lab_restart",
        "lab_stop",
    }
)
REQUIRED_FAULT_SCENARIOS: tuple[FaultScenarioId, ...] = (
    "backlog_gap",
    "disconnect_recovery",
    "task_exception",
    "lab_exit",
)
REQUIRED_LOAD_STATES: tuple[LoadStateName, ...] = (
    "lab_disabled",
    "subscribe_only",
    "analysis_running",
)
VALID_GAP_POLICY_VALUES: frozenset[str] = frozenset({"latest", "complete", "stop"})
_UNKNOWN_CLOCK_MARKERS: frozenset[str] = frozenset({"", "unknown", "none", "null", "n/a", "tbd"})
_PHASE_TO_UPDATE_PHASE: Mapping[str, UpdatePhase] = MappingProxyType(
    {
        "foreground_busy": "foreground_busy",
        "panel_closed": "panel_closed",
        "dialog_exit": "after_dialog_exit",
    }
)
_REQUIRED_LOAD_STATE_KEYS: tuple[str, ...] = (
    "firmware",
    "channels",
    "configured_interval_ms",
    "configured_rate_hz",
    "duration_s",
    "upstream_emitted_frames",
    "upstream_emitted_samples",
    "upstream_effective_throughput_sps",
    "upstream_archive_rows_written",
    "upstream_sampling_blocked",
    "upstream_backpressured",
    "lab_received_batches",
    "lab_received_samples",
    "lab_effective_throughput_sps",
    "lab_processed_windows",
    "latency_segments",
    "gap_count",
    "missing_sample_count",
    "duplicate_batch_count",
    "duplicate_sample_count",
    "backlog_max_depth",
    "backlog_evicted_batches",
    "backlog_evicted_samples",
    "upstream_rss_mb_peak",
    "lab_backend_rss_mb_peak",
    "lab_worker_rss_mb_peak",
    "total_lab_rss_mb_peak",
    "upstream_cpu_time_s",
    "upstream_cpu_percent",
    "lab_total_cpu_time_s",
    "lab_total_cpu_percent",
)
_SPOOF_SUBSTRING_MARKERS: tuple[str, ...] = (
    "mock",
    "fake",
    "synthetic",
    "fixture",
    "placeholder",
    "dummy",
    "loopback",
    "simulat",
    "模拟",
    "虚构",
    "虚拟",
)

A3_A5_PENDING_REAL_HARDWARE_ITEMS: tuple[str, ...] = (
    (
        "尚未在真实 MCU + 普通传感器持续采样下，经真实 VS Code EmberProbe MCP "
        "在采样结束前观察至少两个不同窗口更新（含前台忙、关闭波形面板与退出外部 AI 对话）。"
    ),
    (
        "尚未在真实 MCU 物理断连重连、重新刷写固件（真实 ELF 变更）、注入脚本异常与 "
        "Lab 退出条件下完成上游原采样零阻塞的 A5 实机签收。"
    ),
    (
        "尚未在真实台架相同固件、通道与采样配置下完成未启用 Lab、仅订阅与运行分析三态"
        "实机性能基线采集；实测性能验收阈值须待真实台架基线完成后再行确定。"
    ),
)


def _parse_iso_datetime(value: object, label: str) -> datetime:
    """解析 ISO-8601 时间戳为带时区的 UTC datetime 对象。"""
    text = _clean_optional_str(value)
    if text is None:
        raise ValueError(f"{label} 必须为非空 ISO-8601 时间戳字符串。")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{label} 不是合法的 ISO-8601 时间戳：{text!r}") from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _require_present(raw: Mapping[str, object], key: str, label: str) -> object:
    """严格要求映射中显式存在目标键，禁止静默缺省。"""
    if key not in raw:
        raise ValueError(f"{label} 缺少必填字段：{key}")
    return raw[key]


def _require_nonempty_str(raw: Mapping[str, object], key: str, label: str) -> str:
    """要求字段显式存在且为非空字符串。"""
    val = _clean_optional_str(_require_present(raw, key, label))
    if val is None:
        raise ValueError(f"{label}.{key} 必须为非空字符串。")
    return val


def _require_clock_token(value: str, label: str) -> str:
    """要求时钟来源或角色字段非空且不为 unknown/占位标识。"""
    cleaned = value.strip()
    if cleaned.lower() in _UNKNOWN_CLOCK_MARKERS:
        raise ValueError(f"{label} 不能为未知或空时钟标识：{value!r}")
    return cleaned


def _require_optional_float(value: object, label: str) -> float | None:
    """校验可选有限浮点数值。"""
    if value is None:
        return None
    return _require_strict_float(value, label)


def _require_optional_int(value: object, label: str) -> int | None:
    """校验可选非布尔整数。"""
    if value is None:
        return None
    return _require_strict_int(value, label)


def _require_optional_bool(value: object, label: str) -> bool | None:
    """校验可选严格布尔值。"""
    if value is None:
        return None
    return _require_strict_bool(value, label)


def _require_nonneg_float(value: object, label: str) -> float:
    """校验非负有限浮点数。"""
    numeric = _require_strict_float(value, label)
    if numeric < 0.0:
        raise ValueError(f"{label} 不能为负数：{numeric}")
    return numeric


def _require_nonneg_int(value: object, label: str) -> int:
    """校验非负整数。"""
    numeric = _require_strict_int(value, label)
    if numeric < 0:
        raise ValueError(f"{label} 不能为负数：{numeric}")
    return numeric


def _format_opt_float(value: float | None, digits: int = 4) -> str:
    """将可选浮点值格式化为简洁文本。"""
    if value is None:
        return "—"
    return f"{value:.{digits}g}"


@dataclass(frozen=True)
class ClockDomainRecord:
    """显式记录单个时钟域来源、角色、单位及是否已与设备时钟校准。"""

    clock_source: str
    time_source_role: str
    time_unit: str
    calibrated_against_device: bool = False
    notes: str = ""

    def __post_init__(self) -> None:
        """校验时钟来源与布尔校准标记。"""
        _require_clock_token(self.clock_source, "clock_domain.clock_source")
        _require_clock_token(self.time_source_role, "clock_domain.time_source_role")
        if not self.time_unit.strip():
            raise ValueError("clock_domain.time_unit 不能为空。")
        _require_strict_bool(self.calibrated_against_device, "calibrated_against_device")

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的时钟域字典。"""
        return {
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "time_unit": self.time_unit,
            "calibrated_against_device": self.calibrated_against_device,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class McpWindowUpdateRecord:
    """经现有 EmberProbe MCP 观察到的单次窗口更新记录。"""

    update_index: int
    observed_at: str
    observed_mono_s: float | None
    observation_clock_source: str
    via_mcp_tool: str
    mcp_run_id: str | None
    task_id: str
    window_snapshot_id: str
    result_sequence: int
    sample_time_range: tuple[float, float]
    sample_clock_source: str
    sample_time_unit: str
    sample_count: int
    quality_flags: tuple[str, ...]
    sampling_active_at_observation: bool
    phase: UpdatePhase = "initial_online"
    produced_at: str | None = None

    def __post_init__(self) -> None:
        """校验窗口更新必填标识、时间范围与布尔状态。"""
        _require_strict_int(self.update_index, "update_index")
        _parse_iso_datetime(self.observed_at, "observed_at")
        if self.produced_at is not None:
            _parse_iso_datetime(self.produced_at, "produced_at")
        if self.observed_mono_s is not None:
            _require_strict_float(self.observed_mono_s, "observed_mono_s")
        _require_strict_int(self.result_sequence, "result_sequence")
        _require_nonneg_int(self.sample_count, "sample_count")
        _require_strict_bool(
            self.sampling_active_at_observation,
            "sampling_active_at_observation",
        )
        t0 = _require_strict_float(self.sample_time_range[0], "sample_time_range[0]")
        t1 = _require_strict_float(self.sample_time_range[1], "sample_time_range[1]")
        if t0 > t1:
            raise ValueError("sample_time_range 起始时间不能大于结束时间。")
        object.__setattr__(self, "sample_time_range", (t0, t1))
        object.__setattr__(self, "quality_flags", tuple(str(f) for f in self.quality_flags))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的窗口更新记录。"""
        return {
            "update_index": self.update_index,
            "observed_at": self.observed_at,
            "observed_mono_s": self.observed_mono_s,
            "produced_at": self.produced_at,
            "observation_clock_source": self.observation_clock_source,
            "via_mcp_tool": self.via_mcp_tool,
            "mcp_run_id": self.mcp_run_id,
            "task_id": self.task_id,
            "window_snapshot_id": self.window_snapshot_id,
            "result_sequence": self.result_sequence,
            "sample_time_range": list(self.sample_time_range),
            "sample_clock_source": self.sample_clock_source,
            "sample_time_unit": self.sample_time_unit,
            "sample_count": self.sample_count,
            "quality_flags": list(self.quality_flags),
            "sampling_active_at_observation": self.sampling_active_at_observation,
            "phase": self.phase,
        }


@dataclass(frozen=True)
class ContinuityPhaseRecord:
    """A3 持续运行验证阶段记录（前台忙、面板关闭或对话结束重连）。"""

    phase: Literal["foreground_busy", "panel_closed", "dialog_exit"]
    started_at: str
    ended_at: str
    started_mono_s: float | None = None
    ended_mono_s: float | None = None
    updates_during_phase: int = 0
    observed_window_ids: tuple[str, ...] = ()
    independent_of_chart_ui: bool | None = None
    reconnected_at: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        """校验阶段起止时间与更新计数。"""
        _parse_iso_datetime(self.started_at, f"{self.phase}.started_at")
        _parse_iso_datetime(self.ended_at, f"{self.phase}.ended_at")
        if self.reconnected_at is not None:
            _parse_iso_datetime(self.reconnected_at, f"{self.phase}.reconnected_at")
        _require_nonneg_int(self.updates_during_phase, f"{self.phase}.updates_during_phase")
        object.__setattr__(self, "observed_window_ids", tuple(self.observed_window_ids))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的阶段持续性记录。"""
        return {
            "phase": self.phase,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "started_mono_s": self.started_mono_s,
            "ended_mono_s": self.ended_mono_s,
            "updates_during_phase": self.updates_during_phase,
            "observed_window_ids": list(self.observed_window_ids),
            "independent_of_chart_ui": self.independent_of_chart_ui,
            "reconnected_at": self.reconnected_at,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class OnlineTimelineEvidence:
    """A3 端到端在线分析时间线与持续性证据集合。"""

    sampling_started_at: str
    sampling_ended_at: str
    sampling_started_mono_s: float | None
    sampling_ended_mono_s: float | None
    timeline_clock_source: str
    sample_clock_source: str
    sample_time_source_role: str
    sample_time_unit: str
    live_subscription_used: bool
    csv_polling_masquerade: bool
    mcp_window_updates: tuple[McpWindowUpdateRecord, ...]
    foreground_busy: ContinuityPhaseRecord
    panel_closed: ContinuityPhaseRecord
    dialog_exit: ContinuityPhaseRecord
    events: tuple[Mapping[str, object], ...] = ()

    def __post_init__(self) -> None:
        """校验时间线基础字段并冻结事件序列。"""
        _parse_iso_datetime(self.sampling_started_at, "sampling_started_at")
        _parse_iso_datetime(self.sampling_ended_at, "sampling_ended_at")
        _require_strict_bool(self.live_subscription_used, "live_subscription_used")
        _require_strict_bool(self.csv_polling_masquerade, "csv_polling_masquerade")
        object.__setattr__(self, "mcp_window_updates", tuple(self.mcp_window_updates))
        object.__setattr__(
            self,
            "events",
            tuple(MappingProxyType(dict(item)) for item in self.events),
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的时间线证据字典。"""
        return {
            "sampling_started_at": self.sampling_started_at,
            "sampling_ended_at": self.sampling_ended_at,
            "sampling_started_mono_s": self.sampling_started_mono_s,
            "sampling_ended_mono_s": self.sampling_ended_mono_s,
            "timeline_clock_source": self.timeline_clock_source,
            "sample_clock_source": self.sample_clock_source,
            "sample_time_source_role": self.sample_time_source_role,
            "sample_time_unit": self.sample_time_unit,
            "live_subscription_used": self.live_subscription_used,
            "csv_polling_masquerade": self.csv_polling_masquerade,
            "mcp_window_updates": [item.to_dict() for item in self.mcp_window_updates],
            "foreground_busy": self.foreground_busy.to_dict(),
            "panel_closed": self.panel_closed.to_dict(),
            "dialog_exit": self.dialog_exit.to_dict(),
            "events": [dict(item) for item in self.events],
        }


@dataclass(frozen=True)
class FaultScenarioEvidence:
    """A5 单项故障注入与上游采样非阻塞核对证据。"""

    scenario_id: FaultScenarioId
    injected: bool
    fault_located: bool
    stale_marked: bool
    upstream_sampling_blocked: bool
    upstream_sampling_continued: bool
    upstream_samples_during_or_after_fault: int
    last_valid_sample_time_preserved: bool = True
    silent_stitching_occurred: bool = False
    unconfirmed_resume_rejected: bool | None = None
    previous_segment: str | None = None
    confirmed_recovery_new_segment: str | None = None
    new_segment_result_count: int | None = None
    sibling_task_unaffected: bool | None = None
    subscription_released: bool | None = None
    orphan_workers_remaining: int | None = None
    sampling_stopped_by_lab: bool | None = None
    gap_policy: str | None = None
    missing_sample_count: int | None = None
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验必填故障隔离布尔字段并冻结附加详情。"""
        _require_strict_bool(self.injected, f"{self.scenario_id}.injected")
        _require_strict_bool(self.fault_located, f"{self.scenario_id}.fault_located")
        _require_strict_bool(self.stale_marked, f"{self.scenario_id}.stale_marked")
        _require_strict_bool(
            self.upstream_sampling_blocked,
            f"{self.scenario_id}.upstream_sampling_blocked",
        )
        _require_strict_bool(
            self.upstream_sampling_continued,
            f"{self.scenario_id}.upstream_sampling_continued",
        )
        _require_nonneg_int(
            self.upstream_samples_during_or_after_fault,
            f"{self.scenario_id}.upstream_samples_during_or_after_fault",
        )
        _require_strict_bool(
            self.last_valid_sample_time_preserved,
            f"{self.scenario_id}.last_valid_sample_time_preserved",
        )
        _require_strict_bool(
            self.silent_stitching_occurred,
            f"{self.scenario_id}.silent_stitching_occurred",
        )
        if self.new_segment_result_count is not None:
            _require_nonneg_int(
                self.new_segment_result_count,
                f"{self.scenario_id}.new_segment_result_count",
            )
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的故障场景证据字典。"""
        return {
            "scenario_id": self.scenario_id,
            "injected": self.injected,
            "fault_located": self.fault_located,
            "stale_marked": self.stale_marked,
            "upstream_sampling_blocked": self.upstream_sampling_blocked,
            "upstream_sampling_continued": self.upstream_sampling_continued,
            "upstream_samples_during_or_after_fault": self.upstream_samples_during_or_after_fault,
            "last_valid_sample_time_preserved": self.last_valid_sample_time_preserved,
            "silent_stitching_occurred": self.silent_stitching_occurred,
            "unconfirmed_resume_rejected": self.unconfirmed_resume_rejected,
            "previous_segment": self.previous_segment,
            "confirmed_recovery_new_segment": self.confirmed_recovery_new_segment,
            "new_segment_result_count": self.new_segment_result_count,
            "sibling_task_unaffected": self.sibling_task_unaffected,
            "subscription_released": self.subscription_released,
            "orphan_workers_remaining": self.orphan_workers_remaining,
            "sampling_stopped_by_lab": self.sampling_stopped_by_lab,
            "gap_policy": self.gap_policy,
            "missing_sample_count": self.missing_sample_count,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class LatencySegmentMetrics:
    """单分段延迟分布指标，显式绑定时钟来源并禁止未校准跨时钟数值混算。"""

    segment_name: str
    clock_source: str
    time_source_role: str
    clock_calibrated: bool
    cross_clock_domain: bool
    sample_count: int
    min_ms: float | None
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None
    notes: str = ""

    def __post_init__(self) -> None:
        """校验延迟分段统计字段类型与非空时钟元数据。"""
        if not self.segment_name.strip():
            raise ValueError("latency_segment.segment_name 不能为空。")
        _require_clock_token(self.clock_source, f"{self.segment_name}.clock_source")
        _require_clock_token(self.time_source_role, f"{self.segment_name}.time_source_role")
        _require_strict_bool(self.clock_calibrated, f"{self.segment_name}.clock_calibrated")
        _require_strict_bool(self.cross_clock_domain, f"{self.segment_name}.cross_clock_domain")
        _require_nonneg_int(self.sample_count, f"{self.segment_name}.sample_count")
        for key in ("min_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms"):
            val = getattr(self, key)
            if val is not None:
                _require_nonneg_float(val, f"{self.segment_name}.{key}")

    def has_numeric_stats(self) -> bool:
        """判断该分段是否给出了任何数值型延迟统计。"""
        return any(
            getattr(self, key) is not None
            for key in ("min_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms")
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的分段延迟字典。"""
        return {
            "segment_name": self.segment_name,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "clock_calibrated": self.clock_calibrated,
            "cross_clock_domain": self.cross_clock_domain,
            "sample_count": self.sample_count,
            "min_ms": self.min_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "max_ms": self.max_ms,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class LoadStateMetrics:
    """三态性能对照中单一负载状态下的吞吐、分段延迟、缺口、积压、内存与 CPU 指标。"""

    state_name: LoadStateName
    firmware: str
    channels: tuple[str, ...]
    configured_interval_ms: float
    configured_rate_hz: float
    duration_s: float
    upstream_emitted_frames: int
    upstream_emitted_samples: int
    upstream_effective_throughput_sps: float
    upstream_archive_rows_written: int
    upstream_sampling_blocked: bool
    upstream_backpressured: bool
    lab_received_batches: int
    lab_received_samples: int
    lab_effective_throughput_sps: float
    lab_processed_windows: int
    latency_segments: tuple[LatencySegmentMetrics, ...]
    gap_count: int
    missing_sample_count: int | None
    duplicate_batch_count: int
    duplicate_sample_count: int
    backlog_max_depth: int
    backlog_evicted_batches: int
    backlog_evicted_samples: int
    upstream_rss_mb_peak: float
    lab_backend_rss_mb_peak: float
    lab_worker_rss_mb_peak: float
    total_lab_rss_mb_peak: float
    upstream_cpu_time_s: float
    upstream_cpu_percent: float
    lab_total_cpu_time_s: float
    lab_total_cpu_percent: float
    notes: str = ""

    def __post_init__(self) -> None:
        """校验负载状态数值合法性并冻结通道与延迟列表。"""
        object.__setattr__(self, "channels", tuple(str(ch) for ch in self.channels))
        object.__setattr__(self, "latency_segments", tuple(self.latency_segments))
        _require_nonneg_float(
            self.configured_interval_ms,
            f"{self.state_name}.configured_interval_ms",
        )
        _require_nonneg_float(self.configured_rate_hz, f"{self.state_name}.configured_rate_hz")
        _require_nonneg_float(self.duration_s, f"{self.state_name}.duration_s")
        _require_strict_bool(
            self.upstream_sampling_blocked,
            f"{self.state_name}.upstream_sampling_blocked",
        )
        _require_strict_bool(
            self.upstream_backpressured,
            f"{self.state_name}.upstream_backpressured",
        )
        if self.missing_sample_count is not None:
            _require_nonneg_int(
                self.missing_sample_count,
                f"{self.state_name}.missing_sample_count",
            )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的单状态性能指标字典。"""
        return {
            "state_name": self.state_name,
            "firmware": self.firmware,
            "channels": list(self.channels),
            "configured_interval_ms": self.configured_interval_ms,
            "configured_rate_hz": self.configured_rate_hz,
            "duration_s": self.duration_s,
            "upstream_emitted_frames": self.upstream_emitted_frames,
            "upstream_emitted_samples": self.upstream_emitted_samples,
            "upstream_effective_throughput_sps": self.upstream_effective_throughput_sps,
            "upstream_archive_rows_written": self.upstream_archive_rows_written,
            "upstream_sampling_blocked": self.upstream_sampling_blocked,
            "upstream_backpressured": self.upstream_backpressured,
            "lab_received_batches": self.lab_received_batches,
            "lab_received_samples": self.lab_received_samples,
            "lab_effective_throughput_sps": self.lab_effective_throughput_sps,
            "lab_processed_windows": self.lab_processed_windows,
            "latency_segments": [seg.to_dict() for seg in self.latency_segments],
            "gap_count": self.gap_count,
            "missing_sample_count": self.missing_sample_count,
            "duplicate_batch_count": self.duplicate_batch_count,
            "duplicate_sample_count": self.duplicate_sample_count,
            "backlog_max_depth": self.backlog_max_depth,
            "backlog_evicted_batches": self.backlog_evicted_batches,
            "backlog_evicted_samples": self.backlog_evicted_samples,
            "upstream_rss_mb_peak": self.upstream_rss_mb_peak,
            "lab_backend_rss_mb_peak": self.lab_backend_rss_mb_peak,
            "lab_worker_rss_mb_peak": self.lab_worker_rss_mb_peak,
            "total_lab_rss_mb_peak": self.total_lab_rss_mb_peak,
            "upstream_cpu_time_s": self.upstream_cpu_time_s,
            "upstream_cpu_percent": self.upstream_cpu_percent,
            "lab_total_cpu_time_s": self.lab_total_cpu_time_s,
            "lab_total_cpu_percent": self.lab_total_cpu_percent,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ThreeStateBenchmarkEvidence:
    """未启用 Lab、仅订阅与运行分析三态性能对照完整证据。"""

    lab_disabled: LoadStateMetrics
    subscribe_only: LoadStateMetrics
    analysis_running: LoadStateMetrics
    threshold_policy: str = DEFAULT_THRESHOLD_POLICY
    enforced_thresholds: Mapping[str, object] = field(default_factory=dict)
    clock_domains: tuple[ClockDomainRecord, ...] = ()

    def __post_init__(self) -> None:
        """冻结阈值映射与时钟域说明元组。"""
        object.__setattr__(
            self,
            "enforced_thresholds",
            MappingProxyType(dict(self.enforced_thresholds)),
        )
        object.__setattr__(self, "clock_domains", tuple(self.clock_domains))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的三态性能证据字典。"""
        return {
            "lab_disabled": self.lab_disabled.to_dict(),
            "subscribe_only": self.subscribe_only.to_dict(),
            "analysis_running": self.analysis_running.to_dict(),
            "threshold_policy": self.threshold_policy,
            "enforced_thresholds": dict(self.enforced_thresholds),
            "clock_domains": [item.to_dict() for item in self.clock_domains],
        }


@dataclass(frozen=True)
class OnlineVerificationBundle:
    """可复用的 T23 实机/回环在线分析与三态性能对照只读资料包。"""

    bundle_id: str
    bundle_path: Path | None
    capture_profile: HardwareCaptureProfile
    timeline: OnlineTimelineEvidence
    fault_scenarios: tuple[FaultScenarioEvidence, ...]
    benchmark: ThreeStateBenchmarkEvidence

    def to_dict(self) -> dict[str, object]:
        """导出与 online_verification_bundle.json 一致的可序列化资料包。"""
        return {
            "schema_version": ONLINE_VERIFICATION_SCHEMA_VERSION,
            "bundle_id": self.bundle_id,
            "capture_profile": self.capture_profile.to_dict(),
            "timeline": self.timeline.to_dict(),
            "fault_scenarios": [item.to_dict() for item in self.fault_scenarios],
            "benchmark": self.benchmark.to_dict(),
        }


@dataclass(frozen=True)
class A3TimelineVerificationResult:
    """A3 端到端在线计算时间线核对结果。"""

    passed: bool
    hardware_status: HardwareAcceptanceStatus
    updates_before_sampling_end: int
    distinct_window_ids_before_end: int
    foreground_busy_continued: bool
    panel_closed_continued: bool
    dialog_exit_continued: bool
    clock_sources_separated: bool
    live_subscription_verified: bool
    missing_metadata_fields: tuple[str, ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的 A3 核对字典。"""
        return {
            "passed": self.passed,
            "hardware_status": self.hardware_status,
            "updates_before_sampling_end": self.updates_before_sampling_end,
            "distinct_window_ids_before_end": self.distinct_window_ids_before_end,
            "foreground_busy_continued": self.foreground_busy_continued,
            "panel_closed_continued": self.panel_closed_continued,
            "dialog_exit_continued": self.dialog_exit_continued,
            "clock_sources_separated": self.clock_sources_separated,
            "live_subscription_verified": self.live_subscription_verified,
            "missing_metadata_fields": list(self.missing_metadata_fields),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class A5FaultVerificationResult:
    """A5 故障注入、断连恢复与上游采样隔离核对结果。"""

    passed: bool
    hardware_status: HardwareAcceptanceStatus
    scenarios_checked: tuple[str, ...]
    missing_scenarios: tuple[str, ...]
    upstream_blocked_anywhere: bool
    silent_stitching_detected: bool
    scenario_results: Mapping[str, Mapping[str, object]]
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        """冻结场景核对结果映射。"""
        frozen = {k: MappingProxyType(dict(v)) for k, v in self.scenario_results.items()}
        object.__setattr__(self, "scenario_results", MappingProxyType(frozen))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的 A5 核对字典。"""
        return {
            "passed": self.passed,
            "hardware_status": self.hardware_status,
            "scenarios_checked": list(self.scenarios_checked),
            "missing_scenarios": list(self.missing_scenarios),
            "upstream_blocked_anywhere": self.upstream_blocked_anywhere,
            "silent_stitching_detected": self.silent_stitching_detected,
            "scenario_results": {k: dict(v) for k, v in self.scenario_results.items()},
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class ThreeStateBenchmarkResult:
    """三态性能对照核对结果（仅记录事实与相对变化，不自定实测性能门槛）。"""

    passed: bool
    condition_parity_verified: bool
    clock_discipline_verified: bool
    upstream_unblocked_all_states: bool
    thresholds_enforced: bool
    custom_thresholds_rejected: bool
    threshold_policy: str
    comparisons: Mapping[str, Mapping[str, object]]
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        """冻结相对变化对照映射。"""
        frozen = {k: MappingProxyType(dict(v)) for k, v in self.comparisons.items()}
        object.__setattr__(self, "comparisons", MappingProxyType(frozen))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的三态性能对照核对字典。"""
        return {
            "passed": self.passed,
            "condition_parity_verified": self.condition_parity_verified,
            "clock_discipline_verified": self.clock_discipline_verified,
            "upstream_unblocked_all_states": self.upstream_unblocked_all_states,
            "thresholds_enforced": self.thresholds_enforced,
            "custom_thresholds_rejected": self.custom_thresholds_rejected,
            "threshold_policy": self.threshold_policy,
            "comparisons": {k: dict(v) for k, v in self.comparisons.items()},
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class OnlineAcceptanceReport:
    """T23 在线分析、故障隔离与三态性能对照综合核对报告。"""

    schema_version: int
    ticket: str
    issue: str
    bundle_id: str
    verified_at: str
    evidence_origin: EvidenceOrigin
    hardware_executed: bool
    hardware_verified: bool
    software_verification_passed: bool
    overall_status: OverallAcceptanceStatus
    a3: A3TimelineVerificationResult
    a5: A5FaultVerificationResult
    benchmark: ThreeStateBenchmarkResult
    capture_profile: HardwareCaptureProfile
    timeline: OnlineTimelineEvidence
    fault_scenarios: tuple[FaultScenarioEvidence, ...]
    benchmark_evidence: ThreeStateBenchmarkEvidence
    pending_real_hardware_items: tuple[str, ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的 T23 综合核对报告。"""
        return {
            "schema_version": self.schema_version,
            "ticket": self.ticket,
            "issue": self.issue,
            "bundle_id": self.bundle_id,
            "verified_at": self.verified_at,
            "evidence_origin": self.evidence_origin,
            "hardware_executed": self.hardware_executed,
            "hardware_verified": self.hardware_verified,
            "software_verification_passed": self.software_verification_passed,
            "overall_status": self.overall_status,
            "a3": self.a3.to_dict(),
            "a5": self.a5.to_dict(),
            "benchmark": self.benchmark.to_dict(),
            "capture_profile": self.capture_profile.to_dict(),
            "timeline": self.timeline.to_dict(),
            "fault_scenarios": [item.to_dict() for item in self.fault_scenarios],
            "benchmark_evidence": self.benchmark_evidence.to_dict(),
            "pending_real_hardware_items": list(self.pending_real_hardware_items),
            "issues": list(self.issues),
        }


def _missing_or_spoofed_real_hardware_fields(profile: HardwareCaptureProfile) -> tuple[str, ...]:
    """合并基础 14 项实机档案校验与防伪造子串拦截（如 mock-mcu / fake / loopback）。"""
    missing = list(profile.missing_real_hardware_fields())
    hw_fields = (
        ("mcu", profile.mcu),
        ("sensor", profile.sensor),
        ("probe", profile.probe),
        ("firmware", profile.firmware),
    )
    for name, val in hw_fields:
        if val is None or name in missing:
            continue
        low = val.lower()
        if any(tag in low for tag in _SPOOF_SUBSTRING_MARKERS):
            missing.append(name)
    return tuple(missing)


def _resolve_hardware_status(
    *,
    software_passed: bool,
    evidence_origin: EvidenceOrigin,
    missing_hw_fields: Sequence[str],
) -> HardwareAcceptanceStatus:
    """依据证据来源与 14 项实机档案完整性计算硬件验收状态，杜绝伪造实机。"""
    if evidence_origin != "real_hardware_paired":
        return "unverified"
    if missing_hw_fields or not software_passed:
        return "failed"
    return "passed"


def _check_update_before_end(
    update: McpWindowUpdateRecord,
    *,
    start_dt: datetime,
    end_dt: datetime,
    start_mono: float | None,
    end_mono: float | None,
) -> bool:
    """判断单次 MCP 窗口观察是否严格发生在采样启动之后且采样结束之前。"""
    obs_dt = _parse_iso_datetime(update.observed_at, "observed_at")
    wall_ok = start_dt <= obs_dt < end_dt
    mono_ok = True
    if start_mono is not None and end_mono is not None and update.observed_mono_s is not None:
        mono_ok = start_mono <= update.observed_mono_s < end_mono
    return wall_ok and mono_ok and update.sampling_active_at_observation


def _check_single_update_entry(
    upd: McpWindowUpdateRecord,
    *,
    start_dt: datetime,
    end_dt: datetime,
    seen_wids: set[str],
    seen_seqs: set[tuple[str, int]],
) -> list[str]:
    """核验单条 MCP 窗口更新的工具白名单、窗口唯一性与产出/观察时间顺序。"""
    issues: list[str] = []
    if upd.via_mcp_tool not in ALLOWED_MCP_LAB_TOOLS:
        issues.append(
            f"窗口更新 #{upd.update_index} 使用了非法的 MCP 工具：{upd.via_mcp_tool!r}。"
        )
    if not upd.window_snapshot_id.strip():
        issues.append(f"窗口更新 #{upd.update_index} 缺少 window_snapshot_id。")
    if upd.window_snapshot_id in seen_wids:
        issues.append(f"窗口更新存在重复 window_snapshot_id：{upd.window_snapshot_id}。")
    seen_wids.add(upd.window_snapshot_id)

    seq_key = (upd.task_id, upd.result_sequence)
    if seq_key in seen_seqs:
        issues.append(f"窗口更新存在重复结果序号：{upd.task_id}#{upd.result_sequence}。")
    seen_seqs.add(seq_key)

    obs_dt = _parse_iso_datetime(upd.observed_at, "observed_at")
    if upd.produced_at is not None:
        prod_dt = _parse_iso_datetime(upd.produced_at, "produced_at")
        if prod_dt < start_dt or prod_dt > obs_dt or prod_dt > end_dt:
            issues.append(
                f"窗口更新 #{upd.update_index} 的 produced_at "
                "超出 [sampling_started_at, observed_at]。"
            )
    return issues


def _check_phase_mono_bounds(
    record: ContinuityPhaseRecord,
    sampling_start_mono: float | None,
    sampling_end_mono: float | None,
) -> list[str]:
    """核验阶段单调时钟起止时刻单调递增且位于采样单调窗口内。"""
    if record.started_mono_s is None and record.ended_mono_s is None:
        return []
    if record.started_mono_s is None or record.ended_mono_s is None:
        return [f"阶段 {record.phase} 单调时钟起止字段不完整。"]
    issues: list[str] = []
    if record.started_mono_s > record.ended_mono_s:
        issues.append(f"阶段 {record.phase} 单调时钟起止倒挂。")
    if sampling_start_mono is not None and record.started_mono_s < sampling_start_mono:
        issues.append(f"阶段 {record.phase} 单调开始时间早于采样开始时间。")
    if sampling_end_mono is not None and record.ended_mono_s > sampling_end_mono:
        issues.append(f"阶段 {record.phase} 单调结束时间晚于采样结束时间。")
    return issues


def _check_reconnect_timing(
    record: ContinuityPhaseRecord,
    start_dt: datetime,
    end_dt: datetime,
    sampling_end_dt: datetime,
) -> list[str]:
    """核验对话结束阶段的重连时间戳位于退出之后且不晚于阶段与采样结束时刻。"""
    if record.reconnected_at is None:
        return ["对话结束阶段缺少重连时间戳 reconnected_at。"]
    rec_dt = _parse_iso_datetime(record.reconnected_at, "dialog_exit.reconnected_at")
    if rec_dt < start_dt or rec_dt > end_dt or rec_dt > sampling_end_dt:
        return ["对话结束阶段重连时间必须位于 [dialog_exit.started_at, sampling_ended_at] 内。"]
    return []


def _check_phase_window_match(
    record: ContinuityPhaseRecord,
    *,
    phase_start_dt: datetime,
    phase_end_dt: datetime,
    updates_by_wid: Mapping[str, McpWindowUpdateRecord],
) -> list[str]:
    """交叉核对阶段声明的窗口 ID 与时间线真实 MCP 窗口更新及其阶段时间窗。"""
    issues: list[str] = []
    expected_upd_phase = _PHASE_TO_UPDATE_PHASE[record.phase]
    if len(set(record.observed_window_ids)) != len(record.observed_window_ids):
        issues.append(f"阶段 {record.phase} 存在重复的 observed_window_ids。")
    if record.updates_during_phase != len(record.observed_window_ids):
        issues.append(
            f"阶段 {record.phase} 的 updates_during_phase ({record.updates_during_phase}) "
            f"与 observed_window_ids 数量 ({len(record.observed_window_ids)}) 不一致。"
        )
    matched_count = 0
    for wid in record.observed_window_ids:
        upd = updates_by_wid.get(wid)
        if upd is None:
            issues.append(f"阶段 {record.phase} 引用了不存在的窗口标识：{wid}。")
            continue
        if upd.phase != expected_upd_phase:
            issues.append(
                f"阶段 {record.phase} 引用的窗口 {wid} 阶段标签为 {upd.phase}，"
                f"预期 {expected_upd_phase}。"
            )
            continue
        anchor_ts = upd.produced_at or upd.observed_at
        anchor_dt = _parse_iso_datetime(anchor_ts, f"{record.phase}.{wid}.anchor")
        if anchor_dt < phase_start_dt or anchor_dt > phase_end_dt:
            issues.append(f"阶段 {record.phase} 窗口 {wid} 的产出时间不在该阶段时间窗内。")
            continue
        matched_count += 1
    if matched_count < 1:
        issues.append(f"阶段 {record.phase} 缺少在时间线中可交叉核验的真实更新窗口。")
    return issues


def _check_continuity_phase(
    record: ContinuityPhaseRecord,
    *,
    sampling_start_dt: datetime,
    sampling_end_dt: datetime,
    sampling_start_mono: float | None,
    sampling_end_mono: float | None,
    updates_by_wid: Mapping[str, McpWindowUpdateRecord],
    require_chart_independent: bool = False,
    require_reconnect: bool = False,
) -> tuple[bool, list[str]]:
    """核验单个持续性阶段（前台忙/面板关闭/对话结束）的边界、重连与真实更新交叉一致性。"""
    issues: list[str] = []
    start_dt = _parse_iso_datetime(record.started_at, f"{record.phase}.started_at")
    end_dt = _parse_iso_datetime(record.ended_at, f"{record.phase}.ended_at")
    if start_dt > end_dt:
        issues.append(f"阶段 {record.phase} 起止时间倒挂。")
    if start_dt < sampling_start_dt or end_dt > sampling_end_dt:
        issues.append(
            f"阶段 {record.phase} 时间区间越出采样窗口 [sampling_started_at, sampling_ended_at]。"
        )
    issues.extend(_check_phase_mono_bounds(record, sampling_start_mono, sampling_end_mono))
    if record.updates_during_phase < 1 or not record.observed_window_ids:
        issues.append(f"阶段 {record.phase} 缺少持续更新窗口证据（需至少 1 个新窗口）。")
    if require_chart_independent and record.independent_of_chart_ui is not True:
        issues.append("面板关闭阶段未确认 independent_of_chart_ui = true。")
    if require_reconnect:
        issues.extend(_check_reconnect_timing(record, start_dt, end_dt, sampling_end_dt))
    issues.extend(
        _check_phase_window_match(
            record,
            phase_start_dt=start_dt,
            phase_end_dt=end_dt,
            updates_by_wid=updates_by_wid,
        )
    )
    return (len(issues) == 0, issues)


def verify_a3_online_timeline(
    timeline: OnlineTimelineEvidence,
    capture_profile: HardwareCaptureProfile,
) -> A3TimelineVerificationResult:
    """只读核对 A3 在线分析时间线：采样结束前 >=2 个 MCP 窗口更新与三类持续运行条件。"""
    issues: list[str] = []
    start_dt = _parse_iso_datetime(timeline.sampling_started_at, "sampling_started_at")
    end_dt = _parse_iso_datetime(timeline.sampling_ended_at, "sampling_ended_at")
    if start_dt >= end_dt:
        issues.append("采样结束时间必须晚于采样开始时间。")
    if (
        timeline.sampling_started_mono_s is not None
        and timeline.sampling_ended_mono_s is not None
        and timeline.sampling_started_mono_s >= timeline.sampling_ended_mono_s
    ):
        issues.append("采样单调时钟结束时刻必须晚于开始时刻。")

    live_ok = timeline.live_subscription_used and not timeline.csv_polling_masquerade
    if not live_ok:
        issues.append("必须使用独立实时订阅拉取，禁止使用 CSV/有限采样轮询伪装在线分析。")

    clock_sep = (
        timeline.timeline_clock_source.strip().lower() not in _UNKNOWN_CLOCK_MARKERS
        and timeline.sample_clock_source.strip().lower() not in _UNKNOWN_CLOCK_MARKERS
        and timeline.sample_time_source_role.strip().lower() not in _UNKNOWN_CLOCK_MARKERS
    )
    if not clock_sep:
        issues.append("时间线未完整标注宿主观察时钟来源与样本时钟来源。")

    valid_before: list[McpWindowUpdateRecord] = []
    distinct_win_ids: set[str] = set()
    distinct_ranges: set[tuple[float, float]] = set()
    seen_wids: set[str] = set()
    seen_seqs: set[tuple[str, int]] = set()
    updates_by_wid: dict[str, McpWindowUpdateRecord] = {}

    for upd in timeline.mcp_window_updates:
        entry_issues = _check_single_update_entry(
            upd,
            start_dt=start_dt,
            end_dt=end_dt,
            seen_wids=seen_wids,
            seen_seqs=seen_seqs,
        )
        issues.extend(entry_issues)
        updates_by_wid[upd.window_snapshot_id] = upd
        if entry_issues:
            continue
        is_before = _check_update_before_end(
            upd,
            start_dt=start_dt,
            end_dt=end_dt,
            start_mono=timeline.sampling_started_mono_s,
            end_mono=timeline.sampling_ended_mono_s,
        )
        if not is_before:
            continue
        valid_before.append(upd)
        distinct_win_ids.add(upd.window_snapshot_id)
        distinct_ranges.add(upd.sample_time_range)

    if len(valid_before) < 2 or len(distinct_win_ids) < 2:
        issues.append(
            f"采样结束前经 MCP 观察到的不同窗口更新不足 2 次"
            f"（当前有效={len(valid_before)}，不同窗口={len(distinct_win_ids)}）。"
        )
    if len(distinct_ranges) < 2 and len(valid_before) >= 2:
        seq_set = {u.result_sequence for u in valid_before}
        if len(seq_set) < 2:
            issues.append("采样结束前的多次窗口更新未体现窗口推进（时间范围与序号均未前进）。")

    fg_ok, fg_issues = _check_continuity_phase(
        timeline.foreground_busy,
        sampling_start_dt=start_dt,
        sampling_end_dt=end_dt,
        sampling_start_mono=timeline.sampling_started_mono_s,
        sampling_end_mono=timeline.sampling_ended_mono_s,
        updates_by_wid=updates_by_wid,
    )
    panel_ok, panel_issues = _check_continuity_phase(
        timeline.panel_closed,
        sampling_start_dt=start_dt,
        sampling_end_dt=end_dt,
        sampling_start_mono=timeline.sampling_started_mono_s,
        sampling_end_mono=timeline.sampling_ended_mono_s,
        updates_by_wid=updates_by_wid,
        require_chart_independent=True,
    )
    dialog_ok, dialog_issues = _check_continuity_phase(
        timeline.dialog_exit,
        sampling_start_dt=start_dt,
        sampling_end_dt=end_dt,
        sampling_start_mono=timeline.sampling_started_mono_s,
        sampling_end_mono=timeline.sampling_ended_mono_s,
        updates_by_wid=updates_by_wid,
        require_reconnect=True,
    )
    issues.extend(fg_issues)
    issues.extend(panel_issues)
    issues.extend(dialog_issues)

    missing_hw = (
        _missing_or_spoofed_real_hardware_fields(capture_profile)
        if capture_profile.evidence_origin == "real_hardware_paired"
        else ()
    )
    if missing_hw:
        issues.append(f"声称实机证据但缺少或含占位必填档案：{', '.join(missing_hw)}")

    software_passed = len(issues) == 0
    hw_status = _resolve_hardware_status(
        software_passed=software_passed,
        evidence_origin=capture_profile.evidence_origin,
        missing_hw_fields=missing_hw,
    )
    return A3TimelineVerificationResult(
        passed=software_passed,
        hardware_status=hw_status,
        updates_before_sampling_end=len(valid_before),
        distinct_window_ids_before_end=len(distinct_win_ids),
        foreground_busy_continued=fg_ok,
        panel_closed_continued=panel_ok,
        dialog_exit_continued=dialog_ok,
        clock_sources_separated=clock_sep,
        live_subscription_verified=live_ok,
        missing_metadata_fields=missing_hw,
        issues=tuple(issues),
    )


def _evaluate_backlog_fault(ev: FaultScenarioEvidence) -> list[str]:
    """核验积压/缺口故障场景的策略声明与持续上游采样量。"""
    issues: list[str] = []
    if ev.gap_policy not in VALID_GAP_POLICY_VALUES:
        issues.append(
            f"backlog_gap 必须声明合法的 gap_policy（latest/complete/stop）：{ev.gap_policy!r}。"
        )
    if ev.upstream_samples_during_or_after_fault < 2:
        issues.append("backlog_gap 故障期间或之后的上游持续采样样本数至少须为 2。")
    return issues


def _evaluate_disconnect_fault(ev: FaultScenarioEvidence) -> list[str]:
    """核验断连/会话与固件切换恢复场景的新旧分段隔离、结果计数与拒绝盲恢复。"""
    issues: list[str] = []
    if not ev.stale_marked or not ev.last_valid_sample_time_preserved:
        issues.append("disconnect_recovery 必须标记过期并保留最后有效时间。")
    if ev.unconfirmed_resume_rejected is not True:
        issues.append("disconnect_recovery 必须验证未确认恢复被拒绝。")
    if not ev.previous_segment or not ev.previous_segment.strip():
        issues.append("disconnect_recovery 必须声明故障前分段标识 previous_segment。")
    if not ev.confirmed_recovery_new_segment or not ev.confirmed_recovery_new_segment.strip():
        issues.append("disconnect_recovery 必须记录人工确认开启的新分段标识。")
    if (
        ev.previous_segment
        and ev.confirmed_recovery_new_segment
        and ev.confirmed_recovery_new_segment.strip() == ev.previous_segment.strip()
    ):
        issues.append(
            f"disconnect_recovery 确认恢复的新分段 ({ev.confirmed_recovery_new_segment}) "
            f"不得与故障前分段 ({ev.previous_segment}) 相同。"
        )
    if ev.new_segment_result_count is None or ev.new_segment_result_count < 1:
        issues.append("disconnect_recovery 必须证明新分段至少产出 1 条独立分析结果。")
    return issues


def _evaluate_exception_fault(ev: FaultScenarioEvidence) -> list[str]:
    """核验脚本异常隔离场景的特有必检项。"""
    issues: list[str] = []
    if not ev.stale_marked or not ev.last_valid_sample_time_preserved:
        issues.append("task_exception 必须保留最后有效时间并标记过期。")
    if ev.sibling_task_unaffected is not True:
        issues.append("task_exception 必须验证健康兄弟任务不受异常任务影响。")
    return issues


def _evaluate_lab_exit_fault(ev: FaultScenarioEvidence) -> list[str]:
    """核验 Lab 退出与强杀场景的特有必检项。"""
    issues: list[str] = []
    if ev.subscription_released is not True:
        issues.append("lab_exit 必须验证 Lab 退出后独立订阅已释放或清理。")
    if ev.orphan_workers_remaining != 0:
        issues.append("lab_exit 退出后存在孤儿工作子进程残留。")
    if ev.sampling_stopped_by_lab is not False:
        issues.append("lab_exit 不得停止上游原有采样会话。")
    return issues


def _evaluate_single_fault(ev: FaultScenarioEvidence) -> tuple[bool, list[str]]:
    """逐项核验单个 A5 故障注入场景的定位、过期标记、恢复与上游零阻塞条件。"""
    issues: list[str] = []
    if not ev.injected:
        issues.append(f"{ev.scenario_id} 未实际注入故障。")
    if not ev.fault_located:
        issues.append(f"{ev.scenario_id} 未能定位异常或断点原因。")
    if ev.upstream_sampling_blocked or not ev.upstream_sampling_continued:
        issues.append(f"{ev.scenario_id} 期间上游原采样被阻塞或中断。")
    if ev.upstream_samples_during_or_after_fault <= 0:
        issues.append(f"{ev.scenario_id} 缺少故障期间或退出后的上游连续采样样本数证据。")
    if ev.silent_stitching_occurred:
        issues.append(f"{ev.scenario_id} 发生了禁止的跨会话静默拼接。")

    if ev.scenario_id == "backlog_gap":
        issues.extend(_evaluate_backlog_fault(ev))
    if ev.scenario_id == "disconnect_recovery":
        issues.extend(_evaluate_disconnect_fault(ev))
    if ev.scenario_id == "task_exception":
        issues.extend(_evaluate_exception_fault(ev))
    if ev.scenario_id == "lab_exit":
        issues.extend(_evaluate_lab_exit_fault(ev))
    return (len(issues) == 0, issues)


def verify_a5_fault_isolation(
    scenarios: Sequence[FaultScenarioEvidence],
    capture_profile: HardwareCaptureProfile,
) -> A5FaultVerificationResult:
    """只读核对 A5 全部四类故障注入场景与上游采样非阻塞证据。"""
    issues: list[str] = []
    by_id: dict[str, FaultScenarioEvidence] = {}
    for item in scenarios:
        if item.scenario_id in by_id:
            issues.append(f"故障场景重复声明：{item.scenario_id}")
        by_id[item.scenario_id] = item

    missing = tuple(sid for sid in REQUIRED_FAULT_SCENARIOS if sid not in by_id)
    if missing:
        issues.append(f"缺少必填故障注入场景：{', '.join(missing)}")

    scenario_results: dict[str, dict[str, object]] = {}
    upstream_blocked_any = False
    silent_stitch_any = False
    for sid, ev in by_id.items():
        ok, sc_issues = _evaluate_single_fault(ev)
        upstream_blocked_any = upstream_blocked_any or ev.upstream_sampling_blocked
        silent_stitch_any = silent_stitch_any or ev.silent_stitching_occurred
        issues.extend(sc_issues)
        scenario_results[sid] = {
            "passed": ok,
            "upstream_sampling_blocked": ev.upstream_sampling_blocked,
            "upstream_samples_during_or_after_fault": ev.upstream_samples_during_or_after_fault,
            "silent_stitching_occurred": ev.silent_stitching_occurred,
            "issues": sc_issues,
        }

    missing_hw = (
        _missing_or_spoofed_real_hardware_fields(capture_profile)
        if capture_profile.evidence_origin == "real_hardware_paired"
        else ()
    )
    if missing_hw:
        issues.append(f"声称实机证据但缺少或含占位必填档案：{', '.join(missing_hw)}")

    software_passed = len(issues) == 0
    hw_status = _resolve_hardware_status(
        software_passed=software_passed,
        evidence_origin=capture_profile.evidence_origin,
        missing_hw_fields=missing_hw,
    )
    return A5FaultVerificationResult(
        passed=software_passed,
        hardware_status=hw_status,
        scenarios_checked=tuple(by_id.keys()),
        missing_scenarios=missing,
        upstream_blocked_anywhere=upstream_blocked_any,
        silent_stitching_detected=silent_stitch_any,
        scenario_results=scenario_results,
        issues=tuple(issues),
    )


def _check_segment_quantiles(seg: LatencySegmentMetrics, prefix: str) -> list[str]:
    """核验同源延迟分段的五分位完整且满足 min <= p50 <= p95 <= p99 <= max。"""
    vals = (seg.min_ms, seg.p50_ms, seg.p95_ms, seg.p99_ms, seg.max_ms)
    if seg.sample_count > 0 and any(v is None for v in vals):
        return [f"{prefix} 同源分段缺少完整延迟分位数（min/p50/p95/p99/max）。"]
    if any(v is None for v in vals):
        return []
    nums = [float(v) for v in vals if v is not None]
    if any(nums[i] > nums[i + 1] for i in range(len(nums) - 1)):
        return [f"{prefix} 延迟分位数不满足单调顺序 min <= p50 <= p95 <= p99 <= max。"]
    return []


def _check_single_latency_segment(
    state_name: str,
    seg: LatencySegmentMetrics,
    declared_domains: Mapping[str, str],
) -> list[str]:
    """核验单条延迟分段的时钟来源一致性与跨时钟纪律。"""
    prefix = f"{state_name}.{seg.segment_name}"
    issues: list[str] = []
    if seg.cross_clock_domain and not seg.clock_calibrated and seg.has_numeric_stats():
        issues.append(
            f"{prefix} 跨越未校准时钟域却输出了数值延迟，"
            "违反时钟未校准时仅比较可验证分段延迟的规则。"
        )
        return issues
    if seg.cross_clock_domain:
        return issues
    expected_role = declared_domains.get(seg.clock_source)
    if expected_role is None:
        issues.append(
            f"{prefix} 使用的时钟来源 {seg.clock_source!r} 未在 benchmark.clock_domains 中声明。"
        )
    elif expected_role != seg.time_source_role:
        issues.append(
            f"{prefix} 时钟角色 {seg.time_source_role!r} "
            f"与 clock_domains 声明 {expected_role!r} 不一致。"
        )
    issues.extend(_check_segment_quantiles(seg, prefix))
    return issues


def _check_latency_clock_discipline(
    state: LoadStateMetrics,
    declared_domains: Mapping[str, str],
) -> list[str]:
    """核验单负载状态下的分段延迟严格遵守时钟来源纪律，拒收未校准跨时钟延迟。"""
    if not state.latency_segments:
        return [f"负载状态 {state.state_name} 缺少分段延迟记录。"]
    issues: list[str] = []
    for seg in state.latency_segments:
        issues.extend(_check_single_latency_segment(state.state_name, seg, declared_domains))
    return issues


def _state_delta_summary(
    target: LoadStateMetrics,
    baseline: LoadStateMetrics,
) -> dict[str, object]:
    """计算目标负载状态相对基准状态的纯事实指标变化，不做任何阈值合格判定。"""
    base_tp = baseline.upstream_effective_throughput_sps
    tp_ratio = round(target.upstream_effective_throughput_sps / base_tp, 4) if base_tp > 0 else None
    return {
        "upstream_throughput_ratio": tp_ratio,
        "upstream_throughput_delta_sps": round(
            target.upstream_effective_throughput_sps - baseline.upstream_effective_throughput_sps,
            4,
        ),
        "upstream_rss_delta_mb": round(
            target.upstream_rss_mb_peak - baseline.upstream_rss_mb_peak,
            4,
        ),
        "total_lab_rss_mb_peak": round(target.total_lab_rss_mb_peak, 4),
        "upstream_cpu_time_delta_s": round(
            target.upstream_cpu_time_s - baseline.upstream_cpu_time_s,
            6,
        ),
        "lab_total_cpu_time_s": round(target.lab_total_cpu_time_s, 6),
        "gap_count_delta": target.gap_count - baseline.gap_count,
        "backlog_max_depth_delta": target.backlog_max_depth - baseline.backlog_max_depth,
    }


def _check_three_state_parity(
    states: tuple[LoadStateMetrics, LoadStateMetrics, LoadStateMetrics],
) -> tuple[bool, list[str]]:
    """核验三态对照是否在完全一致的固件、通道集合与采样配置下执行。"""
    issues: list[str] = []
    ref = states[0]
    for st in states[1:]:
        if st.firmware != ref.firmware:
            issues.append(f"三态固件不一致：{ref.firmware} vs {st.firmware}。")
        if st.channels != ref.channels:
            issues.append(f"三态通道集合不一致：{ref.channels} vs {st.channels}。")
        if not math.isclose(st.configured_interval_ms, ref.configured_interval_ms, rel_tol=1e-9):
            issues.append(
                f"三态目标采样间隔不一致：{ref.configured_interval_ms} vs "
                f"{st.configured_interval_ms}。"
            )
    return (len(issues) == 0, issues)


def _check_load_state_consistency(st: LoadStateMetrics) -> list[str]:
    """核验单负载状态内部字段的基本数值一致性（不含任何自定性能门槛）。"""
    issues: list[str] = []
    if not st.firmware.strip():
        issues.append(f"负载状态 {st.state_name} 缺少非空 firmware 标识。")
    if st.configured_interval_ms <= 0.0 or st.configured_rate_hz <= 0.0:
        issues.append(f"负载状态 {st.state_name} 配置间隔与配置频率必须为正数。")
    if st.duration_s <= 0.0 or st.upstream_emitted_frames <= 0 or st.upstream_emitted_samples <= 0:
        issues.append(f"负载状态 {st.state_name} 缺少有效的持续时间或上游发射样本数。")
        return issues

    expected_up_tp = st.upstream_emitted_samples / st.duration_s
    up_ok = math.isclose(
        st.upstream_effective_throughput_sps,
        expected_up_tp,
        rel_tol=0.05,
        abs_tol=2.0,
    )
    if not up_ok:
        issues.append(
            f"{st.state_name} upstream_effective_throughput_sps "
            f"({st.upstream_effective_throughput_sps}) "
            f"与 samples/duration ({expected_up_tp:.2f}) 不一致。"
        )
    if st.lab_received_samples > st.upstream_emitted_samples + st.duplicate_sample_count:
        issues.append(
            f"{st.state_name} lab_received_samples ({st.lab_received_samples}) 超过上游发射样本数。"
        )
    expected_lab_tp = st.lab_received_samples / st.duration_s
    lab_ok = math.isclose(
        st.lab_effective_throughput_sps,
        expected_lab_tp,
        rel_tol=0.05,
        abs_tol=2.0,
    )
    if not lab_ok:
        issues.append(
            f"{st.state_name} lab_effective_throughput_sps "
            f"({st.lab_effective_throughput_sps}) 与 lab_received_samples/duration 不一致。"
        )
    rss_sum = st.lab_backend_rss_mb_peak + st.lab_worker_rss_mb_peak
    if abs(st.total_lab_rss_mb_peak - rss_sum) > 1.0:
        issues.append(
            f"{st.state_name} total_lab_rss_mb_peak ({st.total_lab_rss_mb_peak}) "
            f"与 backend+worker 分量之和 ({rss_sum:.2f}) 不一致。"
        )
    return issues


def _check_state_functional_invariants(
    st_off: LoadStateMetrics,
    st_sub: LoadStateMetrics,
    st_ana: LoadStateMetrics,
) -> list[str]:
    """核验三态基本功能不变量与内部数值一致性（不含任何自定性能验收阈值）。"""
    issues: list[str] = []
    for st in (st_off, st_sub, st_ana):
        issues.extend(_check_load_state_consistency(st))
        if st.upstream_sampling_blocked:
            issues.append(f"负载状态 {st.state_name} 出现上游采样阻塞。")
    if st_off.lab_received_samples != 0 or st_off.lab_processed_windows != 0:
        issues.append("lab_disabled 状态下 Lab 接收样本数与处理窗口数必须为 0。")
    if st_sub.lab_received_samples <= 0 or st_sub.lab_processed_windows != 0:
        issues.append(
            "subscribe_only 状态必须收到样本且不运行分析窗口（lab_processed_windows=0）。"
        )
    if st_ana.lab_received_samples <= 0 or st_ana.lab_processed_windows < 2:
        issues.append("analysis_running 状态必须收到样本并至少产出 2 个分析窗口。")
    return issues


def verify_three_state_benchmark(
    benchmark: ThreeStateBenchmarkEvidence,
    capture_profile: HardwareCaptureProfile,
) -> ThreeStateBenchmarkResult:
    """只读核对三态性能对照：验证条件一致性、时钟纪律与上游零阻塞，拒绝自定实测阈值。"""
    st_off = benchmark.lab_disabled
    st_sub = benchmark.subscribe_only
    st_ana = benchmark.analysis_running
    all_states = (st_off, st_sub, st_ana)

    parity_ok, issues = _check_three_state_parity(all_states)
    issues.extend(_check_state_functional_invariants(st_off, st_sub, st_ana))

    clock_issues: list[str] = []
    if not benchmark.clock_domains:
        clock_issues.append("benchmark.clock_domains 不能为空，必须显式声明三态使用的时钟来源。")
    declared_domains = {cd.clock_source: cd.time_source_role for cd in benchmark.clock_domains}
    for st in all_states:
        clock_issues.extend(_check_latency_clock_discipline(st, declared_domains))
    issues.extend(clock_issues)

    custom_thresholds_rejected = False
    if benchmark.enforced_thresholds:
        custom_thresholds_rejected = True
        issues.append(
            "检测到未经真实台架基准确定的自定性能验收阈值（enforced_thresholds 非空）；"
            "规格要求性能阈值须待真机基准实测后确定。"
        )
    if (
        capture_profile.evidence_origin != "real_hardware_paired"
        and benchmark.threshold_policy != DEFAULT_THRESHOLD_POLICY
    ):
        custom_thresholds_rejected = True
        issues.append(
            f"非真机证据必须声明 threshold_policy={DEFAULT_THRESHOLD_POLICY!r}，禁止自定阈值。"
        )

    upstream_unblocked = not any(st.upstream_sampling_blocked for st in all_states)
    comparisons = {
        "subscribe_only_vs_lab_disabled": _state_delta_summary(st_sub, st_off),
        "analysis_running_vs_lab_disabled": _state_delta_summary(st_ana, st_off),
        "analysis_running_vs_subscribe_only": _state_delta_summary(st_ana, st_sub),
    }
    return ThreeStateBenchmarkResult(
        passed=len(issues) == 0,
        condition_parity_verified=parity_ok,
        clock_discipline_verified=len(clock_issues) == 0,
        upstream_unblocked_all_states=upstream_unblocked,
        thresholds_enforced=False,
        custom_thresholds_rejected=custom_thresholds_rejected,
        threshold_policy=benchmark.threshold_policy,
        comparisons=comparisons,
        issues=tuple(issues),
    )


def verify_online_acceptance(
    *,
    bundle_id: str,
    capture_profile: HardwareCaptureProfile,
    timeline: OnlineTimelineEvidence,
    fault_scenarios: Sequence[FaultScenarioEvidence],
    benchmark: ThreeStateBenchmarkEvidence,
) -> OnlineAcceptanceReport:
    """汇总核对 A3 在线分析时间线、A5 故障隔离与三态性能对照，输出结构化验收报告。"""
    a3 = verify_a3_online_timeline(timeline, capture_profile)
    a5 = verify_a5_fault_isolation(fault_scenarios, capture_profile)
    bench = verify_three_state_benchmark(benchmark, capture_profile)

    all_issues = tuple(dict.fromkeys((*a3.issues, *a5.issues, *bench.issues)))
    sw_passed = a3.passed and a5.passed and bench.passed
    is_real_hw = capture_profile.evidence_origin == "real_hardware_paired"
    hw_verified = (
        is_real_hw
        and sw_passed
        and a3.hardware_status == "passed"
        and a5.hardware_status == "passed"
    )
    if hw_verified:
        overall: OverallAcceptanceStatus = "hardware_verified"
    elif sw_passed and not is_real_hw:
        overall = "software_verified_hardware_unverified"
    else:
        overall = "failed"

    pending = () if hw_verified else A3_A5_PENDING_REAL_HARDWARE_ITEMS
    return OnlineAcceptanceReport(
        schema_version=ONLINE_VERIFICATION_SCHEMA_VERSION,
        ticket="v0.1-T23",
        issue="#24",
        bundle_id=bundle_id,
        verified_at=_utc_now_iso(),
        evidence_origin=capture_profile.evidence_origin,
        hardware_executed=is_real_hw,
        hardware_verified=hw_verified,
        software_verification_passed=sw_passed,
        overall_status=overall,
        a3=a3,
        a5=a5,
        benchmark=bench,
        capture_profile=capture_profile,
        timeline=timeline,
        fault_scenarios=tuple(fault_scenarios),
        benchmark_evidence=benchmark,
        pending_real_hardware_items=pending,
        issues=all_issues,
    )


def verify_online_bundle(bundle: OnlineVerificationBundle) -> OnlineAcceptanceReport:
    """对已加载的 T23 只读资料包执行完整核对并返回综合报告。"""
    return verify_online_acceptance(
        bundle_id=bundle.bundle_id,
        capture_profile=bundle.capture_profile,
        timeline=bundle.timeline,
        fault_scenarios=bundle.fault_scenarios,
        benchmark=bundle.benchmark,
    )


def _parse_mcp_update(raw: object, idx: int) -> McpWindowUpdateRecord:
    """严格解析单条 MCP 窗口更新记录。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"mcp_window_updates[{idx}] 必须为对象。")
    label = f"mcp_window_updates[{idx}]"
    tr = _require_present(raw, "sample_time_range", label)
    if not isinstance(tr, list) or len(tr) != 2:
        raise ValueError(f"{label}.sample_time_range 必须为长度 2 的数组。")
    flags = _require_present(raw, "quality_flags", label)
    if not isinstance(flags, list):
        raise ValueError(f"{label}.quality_flags 必须为数组。")
    phase = _require_nonempty_str(raw, "phase", label)
    if phase not in ("initial_online", "foreground_busy", "panel_closed", "after_dialog_exit"):
        raise ValueError(f"不支持的窗口更新阶段：{phase!r}")
    return McpWindowUpdateRecord(
        update_index=_require_strict_int(
            _require_present(raw, "update_index", label),
            "update_index",
        ),
        observed_at=_require_nonempty_str(raw, "observed_at", label),
        observed_mono_s=_require_optional_float(raw.get("observed_mono_s"), "observed_mono_s"),
        observation_clock_source=_require_nonempty_str(raw, "observation_clock_source", label),
        via_mcp_tool=_require_nonempty_str(raw, "via_mcp_tool", label),
        mcp_run_id=_clean_optional_str(raw.get("mcp_run_id")),
        task_id=_require_nonempty_str(raw, "task_id", label),
        window_snapshot_id=_require_nonempty_str(raw, "window_snapshot_id", label),
        result_sequence=_require_strict_int(
            _require_present(raw, "result_sequence", label),
            "result_sequence",
        ),
        sample_time_range=(float(tr[0]), float(tr[1])),
        sample_clock_source=_require_nonempty_str(raw, "sample_clock_source", label),
        sample_time_unit=_require_nonempty_str(raw, "sample_time_unit", label),
        sample_count=_require_nonneg_int(
            _require_present(raw, "sample_count", label),
            "sample_count",
        ),
        quality_flags=tuple(str(f) for f in flags),
        sampling_active_at_observation=_require_strict_bool(
            _require_present(raw, "sampling_active_at_observation", label),
            "sampling_active_at_observation",
        ),
        phase=phase,  # type: ignore[arg-type]
        produced_at=_clean_optional_str(raw.get("produced_at")),
    )


def _parse_continuity_phase(
    raw: object,
    phase: Literal["foreground_busy", "panel_closed", "dialog_exit"],
) -> ContinuityPhaseRecord:
    """严格解析单个持续性验证阶段对象。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"timeline.{phase} 必须为对象。")
    label = f"timeline.{phase}"
    win_ids = _require_present(raw, "observed_window_ids", label)
    if not isinstance(win_ids, list):
        raise ValueError(f"{label}.observed_window_ids 必须为数组。")
    return ContinuityPhaseRecord(
        phase=phase,
        started_at=_require_nonempty_str(raw, "started_at", label),
        ended_at=_require_nonempty_str(raw, "ended_at", label),
        started_mono_s=_require_optional_float(
            raw.get("started_mono_s"),
            f"{phase}.started_mono_s",
        ),
        ended_mono_s=_require_optional_float(raw.get("ended_mono_s"), f"{phase}.ended_mono_s"),
        updates_during_phase=_require_nonneg_int(
            _require_present(raw, "updates_during_phase", label),
            f"{phase}.updates_during_phase",
        ),
        observed_window_ids=tuple(str(item) for item in win_ids),
        independent_of_chart_ui=_require_optional_bool(
            raw.get("independent_of_chart_ui"),
            f"{phase}.independent_of_chart_ui",
        ),
        reconnected_at=_clean_optional_str(raw.get("reconnected_at")),
        notes=str(raw.get("notes") or ""),
    )


def _parse_timeline(raw: object) -> OnlineTimelineEvidence:
    """解析资料包中的 A3 时间线证据。"""
    if not isinstance(raw, Mapping):
        raise ValueError("资料包缺少 timeline 对象。")
    raw_updates = _require_present(raw, "mcp_window_updates", "timeline")
    if not isinstance(raw_updates, list):
        raise ValueError("timeline.mcp_window_updates 必须为数组。")
    raw_events = raw.get("events", [])
    if not isinstance(raw_events, list):
        raise ValueError("timeline.events 必须为数组。")
    return OnlineTimelineEvidence(
        sampling_started_at=_require_nonempty_str(raw, "sampling_started_at", "timeline"),
        sampling_ended_at=_require_nonempty_str(raw, "sampling_ended_at", "timeline"),
        sampling_started_mono_s=_require_optional_float(
            raw.get("sampling_started_mono_s"),
            "timeline.sampling_started_mono_s",
        ),
        sampling_ended_mono_s=_require_optional_float(
            raw.get("sampling_ended_mono_s"),
            "timeline.sampling_ended_mono_s",
        ),
        timeline_clock_source=_require_nonempty_str(raw, "timeline_clock_source", "timeline"),
        sample_clock_source=_require_nonempty_str(raw, "sample_clock_source", "timeline"),
        sample_time_source_role=_require_nonempty_str(raw, "sample_time_source_role", "timeline"),
        sample_time_unit=_require_nonempty_str(raw, "sample_time_unit", "timeline"),
        live_subscription_used=_require_strict_bool(
            _require_present(raw, "live_subscription_used", "timeline"),
            "timeline.live_subscription_used",
        ),
        csv_polling_masquerade=_require_strict_bool(
            _require_present(raw, "csv_polling_masquerade", "timeline"),
            "timeline.csv_polling_masquerade",
        ),
        mcp_window_updates=tuple(
            _parse_mcp_update(item, idx) for idx, item in enumerate(raw_updates)
        ),
        foreground_busy=_parse_continuity_phase(raw.get("foreground_busy"), "foreground_busy"),
        panel_closed=_parse_continuity_phase(raw.get("panel_closed"), "panel_closed"),
        dialog_exit=_parse_continuity_phase(raw.get("dialog_exit"), "dialog_exit"),
        events=tuple(dict(ev) for ev in raw_events if isinstance(ev, Mapping)),
    )


def _parse_fault_scenario(raw: object, idx: int) -> FaultScenarioEvidence:
    """严格解析单条 A5 故障注入场景记录，禁止缺失关键字段静默兜底。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"fault_scenarios[{idx}] 必须为对象。")
    sid = str(raw.get("scenario_id") or "")
    if sid not in REQUIRED_FAULT_SCENARIOS:
        raise ValueError(f"不支持的故障场景标识：{sid!r}")
    label = f"fault_scenarios[{sid}]"
    details = raw.get("details", {})
    if not isinstance(details, Mapping):
        raise ValueError(f"{label}.details 必须为对象。")
    if sid == "backlog_gap":
        _require_present(raw, "gap_policy", label)
        _require_present(raw, "missing_sample_count", label)
    return FaultScenarioEvidence(
        scenario_id=sid,  # type: ignore[arg-type]
        injected=_require_strict_bool(_require_present(raw, "injected", label), f"{sid}.injected"),
        fault_located=_require_strict_bool(
            _require_present(raw, "fault_located", label),
            f"{sid}.fault_located",
        ),
        stale_marked=_require_strict_bool(
            _require_present(raw, "stale_marked", label),
            f"{sid}.stale_marked",
        ),
        upstream_sampling_blocked=_require_strict_bool(
            _require_present(raw, "upstream_sampling_blocked", label),
            f"{sid}.upstream_sampling_blocked",
        ),
        upstream_sampling_continued=_require_strict_bool(
            _require_present(raw, "upstream_sampling_continued", label),
            f"{sid}.upstream_sampling_continued",
        ),
        upstream_samples_during_or_after_fault=_require_nonneg_int(
            _require_present(raw, "upstream_samples_during_or_after_fault", label),
            f"{sid}.upstream_samples_during_or_after_fault",
        ),
        last_valid_sample_time_preserved=_require_strict_bool(
            _require_present(raw, "last_valid_sample_time_preserved", label),
            f"{sid}.last_valid_sample_time_preserved",
        ),
        silent_stitching_occurred=_require_strict_bool(
            _require_present(raw, "silent_stitching_occurred", label),
            f"{sid}.silent_stitching_occurred",
        ),
        unconfirmed_resume_rejected=_require_optional_bool(
            raw.get("unconfirmed_resume_rejected"),
            f"{sid}.unconfirmed_resume_rejected",
        ),
        previous_segment=_clean_optional_str(raw.get("previous_segment")),
        confirmed_recovery_new_segment=_clean_optional_str(
            raw.get("confirmed_recovery_new_segment")
        ),
        new_segment_result_count=_require_optional_int(
            raw.get("new_segment_result_count"),
            f"{sid}.new_segment_result_count",
        ),
        sibling_task_unaffected=_require_optional_bool(
            raw.get("sibling_task_unaffected"),
            f"{sid}.sibling_task_unaffected",
        ),
        subscription_released=_require_optional_bool(
            raw.get("subscription_released"),
            f"{sid}.subscription_released",
        ),
        orphan_workers_remaining=_require_optional_int(
            raw.get("orphan_workers_remaining"),
            f"{sid}.orphan_workers_remaining",
        ),
        sampling_stopped_by_lab=_require_optional_bool(
            raw.get("sampling_stopped_by_lab"),
            f"{sid}.sampling_stopped_by_lab",
        ),
        gap_policy=_clean_optional_str(raw.get("gap_policy")),
        missing_sample_count=_require_optional_int(
            raw.get("missing_sample_count"),
            f"{sid}.missing_sample_count",
        ),
        details=dict(details),
    )


def _parse_latency_segment(raw: object, label: str) -> LatencySegmentMetrics:
    """严格解析单条分段延迟指标，拒绝缺失布尔开关或空时钟来源的静默放行。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} 必须为对象。")
    seg_name = _require_nonempty_str(raw, "segment_name", label)
    clock_src = _require_clock_token(
        _require_nonempty_str(raw, "clock_source", label),
        f"{label}.clock_source",
    )
    time_role = _require_clock_token(
        _require_nonempty_str(raw, "time_source_role", label),
        f"{label}.time_source_role",
    )
    return LatencySegmentMetrics(
        segment_name=seg_name,
        clock_source=clock_src,
        time_source_role=time_role,
        clock_calibrated=_require_strict_bool(
            _require_present(raw, "clock_calibrated", label),
            f"{label}.clock_calibrated",
        ),
        cross_clock_domain=_require_strict_bool(
            _require_present(raw, "cross_clock_domain", label),
            f"{label}.cross_clock_domain",
        ),
        sample_count=_require_nonneg_int(
            _require_present(raw, "sample_count", label),
            f"{label}.sample_count",
        ),
        min_ms=_require_optional_float(_require_present(raw, "min_ms", label), f"{label}.min_ms"),
        p50_ms=_require_optional_float(_require_present(raw, "p50_ms", label), f"{label}.p50_ms"),
        p95_ms=_require_optional_float(_require_present(raw, "p95_ms", label), f"{label}.p95_ms"),
        p99_ms=_require_optional_float(_require_present(raw, "p99_ms", label), f"{label}.p99_ms"),
        max_ms=_require_optional_float(_require_present(raw, "max_ms", label), f"{label}.max_ms"),
        notes=str(raw.get("notes") or ""),
    )


def _parse_load_state(raw: object, expected_name: LoadStateName) -> LoadStateMetrics:
    """严格解析三态对照中单个负载状态的全部必填指标，禁止静默用 0/False/空串兜底。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"benchmark.{expected_name} 必须为对象。")
    label = f"benchmark.{expected_name}"
    for key in _REQUIRED_LOAD_STATE_KEYS:
        _require_present(raw, key, label)
    firmware = _require_nonempty_str(raw, "firmware", label)
    channels = raw["channels"]
    if not isinstance(channels, list) or not channels:
        raise ValueError(f"{label}.channels 必须为非空数组。")
    raw_segs = raw["latency_segments"]
    if not isinstance(raw_segs, list) or not raw_segs:
        raise ValueError(f"{label}.latency_segments 必须为非空数组。")
    return LoadStateMetrics(
        state_name=expected_name,
        firmware=firmware,
        channels=tuple(str(c) for c in channels),
        configured_interval_ms=_require_nonneg_float(
            raw["configured_interval_ms"],
            f"{label}.configured_interval_ms",
        ),
        configured_rate_hz=_require_nonneg_float(
            raw["configured_rate_hz"],
            f"{label}.configured_rate_hz",
        ),
        duration_s=_require_nonneg_float(raw["duration_s"], f"{label}.duration_s"),
        upstream_emitted_frames=_require_nonneg_int(
            raw["upstream_emitted_frames"],
            f"{label}.upstream_emitted_frames",
        ),
        upstream_emitted_samples=_require_nonneg_int(
            raw["upstream_emitted_samples"],
            f"{label}.upstream_emitted_samples",
        ),
        upstream_effective_throughput_sps=_require_nonneg_float(
            raw["upstream_effective_throughput_sps"],
            f"{label}.upstream_effective_throughput_sps",
        ),
        upstream_archive_rows_written=_require_nonneg_int(
            raw["upstream_archive_rows_written"],
            f"{label}.upstream_archive_rows_written",
        ),
        upstream_sampling_blocked=_require_strict_bool(
            raw["upstream_sampling_blocked"],
            f"{label}.upstream_sampling_blocked",
        ),
        upstream_backpressured=_require_strict_bool(
            raw["upstream_backpressured"],
            f"{label}.upstream_backpressured",
        ),
        lab_received_batches=_require_nonneg_int(
            raw["lab_received_batches"],
            f"{label}.lab_received_batches",
        ),
        lab_received_samples=_require_nonneg_int(
            raw["lab_received_samples"],
            f"{label}.lab_received_samples",
        ),
        lab_effective_throughput_sps=_require_nonneg_float(
            raw["lab_effective_throughput_sps"],
            f"{label}.lab_effective_throughput_sps",
        ),
        lab_processed_windows=_require_nonneg_int(
            raw["lab_processed_windows"],
            f"{label}.lab_processed_windows",
        ),
        latency_segments=tuple(
            _parse_latency_segment(seg, f"{label}.latency_segments[{idx}]")
            for idx, seg in enumerate(raw_segs)
        ),
        gap_count=_require_nonneg_int(raw["gap_count"], f"{label}.gap_count"),
        missing_sample_count=_require_optional_int(
            raw["missing_sample_count"],
            f"{label}.missing_sample_count",
        ),
        duplicate_batch_count=_require_nonneg_int(
            raw["duplicate_batch_count"],
            f"{label}.duplicate_batch_count",
        ),
        duplicate_sample_count=_require_nonneg_int(
            raw["duplicate_sample_count"],
            f"{label}.duplicate_sample_count",
        ),
        backlog_max_depth=_require_nonneg_int(
            raw["backlog_max_depth"],
            f"{label}.backlog_max_depth",
        ),
        backlog_evicted_batches=_require_nonneg_int(
            raw["backlog_evicted_batches"],
            f"{label}.backlog_evicted_batches",
        ),
        backlog_evicted_samples=_require_nonneg_int(
            raw["backlog_evicted_samples"],
            f"{label}.backlog_evicted_samples",
        ),
        upstream_rss_mb_peak=_require_nonneg_float(
            raw["upstream_rss_mb_peak"],
            f"{label}.upstream_rss_mb_peak",
        ),
        lab_backend_rss_mb_peak=_require_nonneg_float(
            raw["lab_backend_rss_mb_peak"],
            f"{label}.lab_backend_rss_mb_peak",
        ),
        lab_worker_rss_mb_peak=_require_nonneg_float(
            raw["lab_worker_rss_mb_peak"],
            f"{label}.lab_worker_rss_mb_peak",
        ),
        total_lab_rss_mb_peak=_require_nonneg_float(
            raw["total_lab_rss_mb_peak"],
            f"{label}.total_lab_rss_mb_peak",
        ),
        upstream_cpu_time_s=_require_nonneg_float(
            raw["upstream_cpu_time_s"],
            f"{label}.upstream_cpu_time_s",
        ),
        upstream_cpu_percent=_require_nonneg_float(
            raw["upstream_cpu_percent"],
            f"{label}.upstream_cpu_percent",
        ),
        lab_total_cpu_time_s=_require_nonneg_float(
            raw["lab_total_cpu_time_s"],
            f"{label}.lab_total_cpu_time_s",
        ),
        lab_total_cpu_percent=_require_nonneg_float(
            raw["lab_total_cpu_percent"],
            f"{label}.lab_total_cpu_percent",
        ),
        notes=str(raw.get("notes") or ""),
    )


def _parse_clock_domains(raw: object) -> tuple[ClockDomainRecord, ...]:
    """严格解析非空时钟域声明数组。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError("benchmark.clock_domains 必须为非空数组。")
    out: list[ClockDomainRecord] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValueError(f"benchmark.clock_domains[{idx}] 必须为对象。")
        label = f"clock_domains[{idx}]"
        out.append(
            ClockDomainRecord(
                clock_source=_require_nonempty_str(item, "clock_source", label),
                time_source_role=_require_nonempty_str(item, "time_source_role", label),
                time_unit=_require_nonempty_str(item, "time_unit", label),
                calibrated_against_device=_require_strict_bool(
                    _require_present(item, "calibrated_against_device", label),
                    f"{label}.calibrated_against_device",
                ),
                notes=str(item.get("notes") or ""),
            )
        )
    return tuple(out)


def _parse_benchmark(raw: object) -> ThreeStateBenchmarkEvidence:
    """严格解析资料包中的三态性能对照对象。"""
    if not isinstance(raw, Mapping):
        raise ValueError("资料包缺少 benchmark 对象。")
    enforced = raw.get("enforced_thresholds", {})
    if not isinstance(enforced, Mapping):
        raise ValueError("benchmark.enforced_thresholds 必须为对象。")
    return ThreeStateBenchmarkEvidence(
        lab_disabled=_parse_load_state(raw.get("lab_disabled"), "lab_disabled"),
        subscribe_only=_parse_load_state(raw.get("subscribe_only"), "subscribe_only"),
        analysis_running=_parse_load_state(raw.get("analysis_running"), "analysis_running"),
        threshold_policy=_require_nonempty_str(raw, "threshold_policy", "benchmark"),
        enforced_thresholds=dict(enforced),
        clock_domains=_parse_clock_domains(raw.get("clock_domains")),
    )


def load_online_verification_bundle(path: Path | str) -> OnlineVerificationBundle:
    """只读加载 T23 实测资料包 JSON（online_verification_bundle.json）并严格校验。"""
    bundle_path = Path(path).expanduser().resolve()
    try:
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取在线验收资料包（{bundle_path}）：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("在线验收资料包顶层必须为 JSON 对象。")

    schema_ver = payload.get("schema_version")
    if schema_ver != ONLINE_VERIFICATION_SCHEMA_VERSION or isinstance(schema_ver, bool):
        raise ValueError(
            f"不支持的资料包版本：{schema_ver!r}（仅支持 {ONLINE_VERIFICATION_SCHEMA_VERSION}）。"
        )
    bundle_id = _clean_optional_str(payload.get("bundle_id"))
    if bundle_id is None:
        raise ValueError("资料包缺少非空 bundle_id。")

    profile = _parse_capture_profile(payload.get("capture_profile"))
    timeline = _parse_timeline(payload.get("timeline"))
    raw_faults = payload.get("fault_scenarios")
    if not isinstance(raw_faults, list):
        raise ValueError("资料包缺少 fault_scenarios 数组。")
    faults = tuple(_parse_fault_scenario(item, idx) for idx, item in enumerate(raw_faults))
    benchmark = _parse_benchmark(payload.get("benchmark"))

    return OnlineVerificationBundle(
        bundle_id=bundle_id,
        bundle_path=bundle_path,
        capture_profile=profile,
        timeline=timeline,
        fault_scenarios=faults,
        benchmark=benchmark,
    )


def _render_benchmark_rows(benchmark: ThreeStateBenchmarkEvidence) -> list[str]:
    """将三态性能指标渲染为紧凑 Markdown 对比表格行。"""
    rows: list[str] = [
        "| 负载状态 | 上游有效吞吐 (samples/s) | Lab 有效吞吐 (samples/s) | 分析窗口数 "
        "| 缺口 / 积压最大深度 / 淘汰 | 上游 RSS 峰值 (MB) | Lab 总 RSS 峰值 (MB) "
        "| 上游 CPU (s / %) | Lab 总 CPU (s / %) | 上游阻塞 |",
        "| --- | ---: | ---: | ---: | --- | ---: | ---: | --- | --- | --- |",
    ]
    for st in (benchmark.lab_disabled, benchmark.subscribe_only, benchmark.analysis_running):
        rows.append(
            f"| `{st.state_name}` | {_format_opt_float(st.upstream_effective_throughput_sps, 5)} "
            f"| {_format_opt_float(st.lab_effective_throughput_sps, 5)} "
            f"| {st.lab_processed_windows} "
            f"| {st.gap_count} / {st.backlog_max_depth} / {st.backlog_evicted_batches} "
            f"| {_format_opt_float(st.upstream_rss_mb_peak, 4)} "
            f"| {_format_opt_float(st.total_lab_rss_mb_peak, 4)} "
            f"| {_format_opt_float(st.upstream_cpu_time_s, 4)} / "
            f"{_format_opt_float(st.upstream_cpu_percent, 4)}% "
            f"| {_format_opt_float(st.lab_total_cpu_time_s, 4)} / "
            f"{_format_opt_float(st.lab_total_cpu_percent, 4)}% "
            f"| `{str(st.upstream_sampling_blocked).lower()}` |"
        )
    return rows


def _render_latency_rows(benchmark: ThreeStateBenchmarkEvidence) -> list[str]:
    """将三态下各分段延迟及其时钟域渲染为 Markdown 表格行。"""
    rows: list[str] = [
        "| 负载状态 | 延迟分段 | 时钟来源 | 角色 | 跨时钟 / 已校准 | 样本数 "
        "| p50 (ms) | p95 (ms) | max (ms) |",
        "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for st in (benchmark.lab_disabled, benchmark.subscribe_only, benchmark.analysis_running):
        for seg in st.latency_segments:
            cross_str = str(seg.cross_clock_domain).lower()
            cal_str = str(seg.clock_calibrated).lower()
            cross_txt = f"{cross_str} / {cal_str}"
            rows.append(
                f"| `{st.state_name}` | `{seg.segment_name}` | `{seg.clock_source}` "
                f"| `{seg.time_source_role}` | `{cross_txt}` | {seg.sample_count} "
                f"| {_format_opt_float(seg.p50_ms, 4)} | {_format_opt_float(seg.p95_ms, 4)} "
                f"| {_format_opt_float(seg.max_ms, 4)} |"
            )
    return rows


def render_online_verification_markdown(report: OnlineAcceptanceReport) -> str:
    """渲染结构化中文 Markdown 核对报告，明确区分软件验证与真机验收状态。"""
    build = report.capture_profile.upstream_build
    a3 = report.a3
    a5 = report.a5
    bench = report.benchmark
    lines: list[str] = [
        f"# EmberProbe Lab 在线分析与三态性能对照核对报告（{report.ticket} / {report.issue}）",
        "",
        f"- **综合结论**：`{report.overall_status}`",
        f"- **资料包标识**：`{report.bundle_id}`",
        f"- **证据来源**：`{report.evidence_origin}`",
        (
            f"- **真实硬件执行 / 真机签收**："
            f"`hardware_executed = {str(report.hardware_executed).lower()}`"
            f" / `hardware_verified = {str(report.hardware_verified).lower()}`"
        ),
        f"- **软件逻辑核对**：`{str(report.software_verification_passed).lower()}`",
        f"- **上游构建**：`{build.repo}` @ `{build.baseline_commit}`（`{build.version_label}`）",
        f"- **性能阈值策略**：`{bench.threshold_policy}`"
        f"（`thresholds_enforced = {str(bench.thresholds_enforced).lower()}`，不自定实测门槛）",
        "",
        "## 1. A3 端到端时间线核对",
        "",
        f"- 状态：`passed = {str(a3.passed).lower()}` / `hardware_status = {a3.hardware_status}`",
        f"- 采样结束前经 MCP 观察更新次数：{a3.updates_before_sampling_end}"
        f"（不同窗口数：{a3.distinct_window_ids_before_end}）",
        f"- 前台忙持续更新：`{str(a3.foreground_busy_continued).lower()}`"
        f" | 面板关闭持续更新：`{str(a3.panel_closed_continued).lower()}`"
        f" | 对话结束重连持续更新：`{str(a3.dialog_exit_continued).lower()}`",
        f"- 时钟来源区分：`{str(a3.clock_sources_separated).lower()}`"
        f"（宿主观察：`{report.timeline.timeline_clock_source}`；"
        f"样本：`{report.timeline.sample_clock_source}` / "
        f"`{report.timeline.sample_time_source_role}`）",
        "",
        "## 2. A5 故障注入与上游采样隔离核对",
        "",
        f"- 状态：`passed = {str(a5.passed).lower()}` / `hardware_status = {a5.hardware_status}`",
        f"- 上游采样是否被阻塞：`{str(a5.upstream_blocked_anywhere).lower()}`"
        f" | 是否发生静默拼接：`{str(a5.silent_stitching_detected).lower()}`",
        "",
        "| 故障场景 | 核对通过 | 上游阻塞 | 故障期间/退出后上游样本数 | 静默拼接 |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for sid, res in a5.scenario_results.items():
        lines.append(
            f"| `{sid}` | `{str(res['passed']).lower()}` "
            f"| `{str(res['upstream_sampling_blocked']).lower()}` "
            f"| {res['upstream_samples_during_or_after_fault']} "
            f"| `{str(res['silent_stitching_occurred']).lower()}` |"
        )

    lines.extend(["", "## 3. 三态性能对照（未启用 Lab / 仅订阅 / 运行分析）", ""])
    lines.extend(_render_benchmark_rows(report.benchmark_evidence))
    lines.extend(["", "### 分段延迟与时钟来源明细", ""])
    lines.extend(_render_latency_rows(report.benchmark_evidence))

    if report.issues:
        lines.extend(["", "## 4. 检出问题", ""])
        for item in report.issues:
            lines.append(f"- {item}")

    if report.pending_real_hardware_items:
        lines.extend(["", "## 待补齐未验证实机证据", ""])
        for item in report.pending_real_hardware_items:
            lines.append(f"- {item}")
    return "\n".join(lines) + "\n"


__all__ = [
    "A3_A5_PENDING_REAL_HARDWARE_ITEMS",
    "ALLOWED_MCP_LAB_TOOLS",
    "DEFAULT_THRESHOLD_POLICY",
    "ONLINE_VERIFICATION_SCHEMA_VERSION",
    "REQUIRED_FAULT_SCENARIOS",
    "REQUIRED_LOAD_STATES",
    "A3TimelineVerificationResult",
    "A5FaultVerificationResult",
    "ClockDomainRecord",
    "ContinuityPhaseRecord",
    "FaultScenarioEvidence",
    "FaultScenarioId",
    "LatencySegmentMetrics",
    "LoadStateMetrics",
    "LoadStateName",
    "McpWindowUpdateRecord",
    "OnlineAcceptanceReport",
    "OnlineTimelineEvidence",
    "OnlineVerificationBundle",
    "ThreeStateBenchmarkEvidence",
    "ThreeStateBenchmarkResult",
    "UpdatePhase",
    "load_online_verification_bundle",
    "render_online_verification_markdown",
    "verify_a3_online_timeline",
    "verify_a5_fault_isolation",
    "verify_online_acceptance",
    "verify_online_bundle",
    "verify_three_state_benchmark",
]
