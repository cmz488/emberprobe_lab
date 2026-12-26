"""A1/A2 真机原始样本核对、冻结共同区间逐点对照与实测资料包入口（v0.1 T13）。

仅执行只读分析与核对，不调用任何硬件设备、不配置采样、不修改图表布局或写入 MCU。
缺少真实 MCU 与普通传感器成对证据时明确标记 hardware_verified = False 与未验证项，
绝不以无硬件回环或离线夹具冒充真机验收通过。
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from emberlab.bridge_contract import CLOCK_SOURCE_ROLES
from emberlab.data import (
    BOOL_VALUE_TYPES,
    FLOAT_VALUE_TYPES,
    INTEGER_VALUE_TYPES,
    QualityFlag,
    RecordingSource,
    SampleValue,
    SessionBoundary,
    load_recording,
)
from emberlab.raw_archive import (
    ArchiveChannelSeries,
    ArchiveSourceKind,
    UpstreamRawArchive,
    load_upstream_csv_archive,
    load_upstream_history_query_archive,
    load_upstream_recorded_archive,
)
from emberlab.window import ChannelSeries, DataStream, Window, merge_quality_flags

VERIFICATION_BUNDLE_SCHEMA_VERSION = 1

EvidenceOrigin = Literal[
    "real_hardware_paired",
    "local_dev_copy_loopback",
    "offline_fixture",
]
HardwareAcceptanceStatus = Literal["passed", "failed", "unverified"]
OverallAcceptanceStatus = Literal[
    "hardware_verified",
    "software_verified_hardware_unverified",
    "failed",
]
DiscrepancyKind = Literal[
    "unexplained_drop",
    "explained_boundary_drop",
    "unexplained_extra",
    "archive_truncated_extra",
    "value_mismatch",
    "time_precision_exceeded",
    "validity_mismatch",
    "same_timestamp_count_mismatch",
    "non_monotonic_timestamp",
]

_TIME_UNIT_TO_SECONDS = {"s": 1.0, "ms": 1e-3, "us": 1e-6}
_PLACEHOLDER_MARKERS = frozenset(
    {
        "unknown",
        "tbd",
        "todo",
        "none",
        "null",
        "n/a",
        "na",
        "mock",
        "fake",
        "synthetic",
        "fixture",
        "placeholder",
        "dummy",
        "未核实",
        "待填",
        "待补充",
        "无",
        "模拟",
        "虚构",
    }
)
_EXPLAINABLE_BOUNDARY_KINDS = frozenset(
    {"discontinuous", "cursor_expired", "history_cleared", "transport_disconnected"}
)
DEFAULT_PENDING_HARDWARE_ITEMS: tuple[str, ...] = (
    "尚未取得真实 MCU 与普通传感器（如温度/编码器/电流等）的成对实机采样与上游独立归档导出。",
    "尚未在真实 VS Code + 兼容 EmberProbe 构建下完成 A1"
    "（显示/隐藏通道持续更新且图表布局不变）实机留证。",
    "尚未在真实硬件连续采样会话下完成 A2"
    "（冻结共同区间与上游原始归档逐点一致、零未解释丢样）实机签收。",
)


def _utc_now_iso() -> str:
    """返回当前 UTC ISO-8601 时间戳。"""
    return datetime.now(UTC).isoformat()


def _clean_optional_str(value: object) -> str | None:
    """将可选文本去空白；空串或 None 返回 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"期望字符串或 None，实际为：{value!r}")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _is_placeholder_text(value: str | None) -> bool:
    """检测元数据文本是否为空或明显占位/合成标识。"""
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lower = cleaned.lower()
    if lower in _PLACEHOLDER_MARKERS:
        return True
    return any(tag in lower for tag in ("synthetic", "fixture", "placeholder", "dummy"))


@dataclass(frozen=True)
class UpstreamBuildRecord:
    """上游 EmberProbe 构建版本与正式版差异记录。"""

    repo: str
    baseline_commit: str
    version_label: str
    patch_or_commit: str | None = None
    diff_from_official_release: str = ""

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的上游构建信息。"""
        return {
            "repo": self.repo,
            "baseline_commit": self.baseline_commit,
            "version_label": self.version_label,
            "patch_or_commit": self.patch_or_commit,
            "diff_from_official_release": self.diff_from_official_release,
        }


@dataclass(frozen=True)
class SamplingConditionRecord:
    """实验工况、目标采样配置与时钟来源记录。"""

    operating_condition: str | None
    clock_source: str
    time_source_role: str
    time_unit: str
    configured_interval_ms: float | None = None
    host_os: str | None = None
    vscode_version: str | None = None
    emberlab_version: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的采样条件与工况记录。"""
        return {
            "operating_condition": self.operating_condition,
            "configured_interval_ms": self.configured_interval_ms,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "time_unit": self.time_unit,
            "host_os": self.host_os,
            "vscode_version": self.vscode_version,
            "emberlab_version": self.emberlab_version,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class HardwareCaptureProfile:
    """A1 所需的 MCU、普通传感器、固件、上游构建与采样条件档案。"""

    evidence_origin: EvidenceOrigin
    mcu: str | None
    sensor: str | None
    probe: str | None
    firmware: str | None
    upstream_build: UpstreamBuildRecord
    sampling_conditions: SamplingConditionRecord

    def missing_real_hardware_fields(self) -> tuple[str, ...]:
        """核验真机验收必备元数据缺项或占位值，返回缺失字段列表。"""
        checks = (
            ("mcu", self.mcu),
            ("sensor", self.sensor),
            ("firmware", self.firmware),
            ("upstream_build.baseline_commit", self.upstream_build.baseline_commit),
            ("upstream_build.version_label", self.upstream_build.version_label),
            (
                "sampling_conditions.operating_condition",
                self.sampling_conditions.operating_condition,
            ),
        )
        return tuple(name for name, val in checks if _is_placeholder_text(val))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的采集环境与工况档案。"""
        return {
            "evidence_origin": self.evidence_origin,
            "mcu": self.mcu,
            "sensor": self.sensor,
            "probe": self.probe,
            "firmware": self.firmware,
            "upstream_build": self.upstream_build.to_dict(),
            "sampling_conditions": self.sampling_conditions.to_dict(),
        }


@dataclass(frozen=True)
class ChartLayoutSnapshot:
    """只读读取的 Live Watch 图表面板、监视列表与曲线显隐布局快照。"""

    panel_ids: tuple[int, ...]
    focused_panel_id: int | None
    chart_watch_names: tuple[str, ...]
    sidebar_watch_names: tuple[str, ...] = ()
    curve_visibility: Mapping[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """冻结面板、监视列表与曲线显隐映射。"""
        object.__setattr__(self, "panel_ids", tuple(int(pid) for pid in self.panel_ids))
        object.__setattr__(self, "chart_watch_names", tuple(self.chart_watch_names))
        object.__setattr__(self, "sidebar_watch_names", tuple(self.sidebar_watch_names))
        object.__setattr__(
            self,
            "curve_visibility",
            MappingProxyType({str(k): bool(v) for k, v in self.curve_visibility.items()}),
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的图表布局快照。"""
        return {
            "panel_ids": list(self.panel_ids),
            "focused_panel_id": self.focused_panel_id,
            "chart_watch_names": list(self.chart_watch_names),
            "sidebar_watch_names": list(self.sidebar_watch_names),
            "curve_visibility": dict(self.curve_visibility),
        }


@dataclass(frozen=True)
class LayoutDiffResult:
    """订阅前后图表布局不变性核验结果。"""

    unchanged: bool
    differences: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的布局差异报告。"""
        return {
            "unchanged": self.unchanged,
            "differences": list(self.differences),
        }


@dataclass(frozen=True)
class SubscriptionChannelMeta:
    """订阅通道的图表显隐属性描述。"""

    channel_id: str
    variable: str
    chart_visible: bool


@dataclass(frozen=True)
class RawComparisonConfig:
    """冻结共同时间区间与逐通道核对容差配置。"""

    common_channels: tuple[str, ...] | None = None
    channel_map: Mapping[str, str] = field(default_factory=dict)
    start_time: float | None = None
    end_time: float | None = None
    value_abs_tol: float = 1e-6
    value_rel_tol: float = 1e-6
    time_tol: float | None = None
    min_updates_per_channel: int = 2
    gap_multiplier: float = 3.0

    def __post_init__(self) -> None:
        """校验容差与时间边界配置并冻结集合。"""
        if self.common_channels is not None:
            object.__setattr__(self, "common_channels", tuple(dict.fromkeys(self.common_channels)))
        object.__setattr__(
            self,
            "channel_map",
            MappingProxyType({str(k): str(v) for k, v in self.channel_map.items()}),
        )
        if self.value_abs_tol < 0 or self.value_rel_tol < 0:
            raise ValueError("value_abs_tol 与 value_rel_tol 不能为负数")
        if self.time_tol is not None and self.time_tol < 0:
            raise ValueError("time_tol 不能为负数")
        if self.min_updates_per_channel < 1:
            raise ValueError("min_updates_per_channel 必须 >= 1")
        if self.start_time is not None and self.end_time is not None:
            if self.start_time > self.end_time:
                raise ValueError("start_time 不能大于 end_time")


@dataclass(frozen=True)
class ChannelContinuityMetrics:
    """单通道在 A1 核验中的持续更新统计与实际有效采样率。"""

    channel_id: str
    variable: str
    chart_visible: bool
    sample_count: int
    valid_count: int
    distinct_timestamps: int
    first_timestamp: float | None
    last_timestamp: float | None
    effective_rate_hz: float | None
    min_dt: float | None
    median_dt: float | None
    max_dt: float | None
    updated_continuously: bool

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的通道持续更新指标。"""
        return {
            "channel_id": self.channel_id,
            "variable": self.variable,
            "chart_visible": self.chart_visible,
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "distinct_timestamps": self.distinct_timestamps,
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
            "effective_rate_hz": self.effective_rate_hz,
            "min_dt": self.min_dt,
            "median_dt": self.median_dt,
            "max_dt": self.max_dt,
            "updated_continuously": self.updated_continuously,
        }


@dataclass(frozen=True)
class A1VerificationResult:
    """A1 实机接入核验结果（显示/隐藏通道持续更新、布局不变与环境档案）。"""

    passed: bool
    hardware_status: HardwareAcceptanceStatus
    independent_of_chart_ui: bool
    layout_diff: LayoutDiffResult
    visible_channels: tuple[str, ...]
    hidden_channels: tuple[str, ...]
    visible_channels_updated: bool
    hidden_channels_updated: bool
    channel_metrics: Mapping[str, ChannelContinuityMetrics]
    missing_metadata_fields: tuple[str, ...]
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        """冻结通道持续性指标字典。"""
        object.__setattr__(self, "channel_metrics", MappingProxyType(dict(self.channel_metrics)))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的 A1 核验报告。"""
        return {
            "passed": self.passed,
            "hardware_status": self.hardware_status,
            "independent_of_chart_ui": self.independent_of_chart_ui,
            "layout_diff": self.layout_diff.to_dict(),
            "visible_channels": list(self.visible_channels),
            "hidden_channels": list(self.hidden_channels),
            "visible_channels_updated": self.visible_channels_updated,
            "hidden_channels_updated": self.hidden_channels_updated,
            "channel_metrics": {cid: m.to_dict() for cid, m in self.channel_metrics.items()},
            "missing_metadata_fields": list(self.missing_metadata_fields),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class SampleDiscrepancy:
    """单条原始点核对差异明细，显式区分已解释边界差异与未解释失败差异。"""

    kind: DiscrepancyKind
    channel_id: str
    timestamp: float
    lab_value: SampleValue | None
    archive_value: SampleValue | None
    time_diff: float | None
    value_diff: float | None
    explained: bool
    explanation: str
    archive_row_index: int | None = None

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的单条差异记录。"""
        return {
            "kind": self.kind,
            "channel_id": self.channel_id,
            "timestamp": self.timestamp,
            "lab_value": self.lab_value,
            "archive_value": self.archive_value,
            "time_diff": self.time_diff,
            "value_diff": self.value_diff,
            "explained": self.explained,
            "explanation": self.explanation,
            "archive_row_index": self.archive_row_index,
        }


@dataclass(frozen=True)
class ChannelBoundaryCheck:
    """单通道断点边界与大间隔未标记缺口核验摘要。"""

    lab_discontinuous_boundaries: tuple[SessionBoundary, ...]
    archive_discontinuous_boundaries: tuple[SessionBoundary, ...]
    unmarked_gap_intervals: tuple[tuple[float, float], ...]
    preserved: bool
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的断点核验摘要。"""
        return {
            "lab_discontinuous_boundaries": [
                item.to_dict() for item in self.lab_discontinuous_boundaries
            ],
            "archive_discontinuous_boundaries": [
                item.to_dict() for item in self.archive_discontinuous_boundaries
            ],
            "unmarked_gap_intervals": [list(pair) for pair in self.unmarked_gap_intervals],
            "preserved": self.preserved,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class ChannelComparisonResult:
    """单通道冻结窗口与上游独立原始归档逐点对照结果。"""

    channel_id: str
    variable: str
    archive_column: str | None
    chart_visible: bool
    value_type: str
    passed: bool
    lab_count: int
    archive_count: int
    matched_count: int
    lab_valid_count: int
    lab_missing_count: int
    archive_valid_count: int
    archive_missing_count: int
    same_timestamp_groups_lab: int
    same_timestamp_groups_archive: int
    same_timestamp_samples_lab: int
    same_timestamp_samples_archive: int
    same_timestamp_preserved: bool
    max_abs_time_diff: float | None
    max_abs_value_diff: float | None
    max_rel_value_diff: float | None
    time_precision_passed: bool
    unexplained_drop_count: int
    explained_drop_count: int
    unexplained_extra_count: int
    value_mismatch_count: int
    validity_mismatch_count: int
    boundary_check: ChannelBoundaryCheck
    quality_flags: tuple[QualityFlag, ...]
    discrepancies: tuple[SampleDiscrepancy, ...]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的单通道对照明细。"""
        return {
            "channel_id": self.channel_id,
            "variable": self.variable,
            "archive_column": self.archive_column,
            "chart_visible": self.chart_visible,
            "value_type": self.value_type,
            "passed": self.passed,
            "lab_count": self.lab_count,
            "archive_count": self.archive_count,
            "matched_count": self.matched_count,
            "lab_valid_count": self.lab_valid_count,
            "lab_missing_count": self.lab_missing_count,
            "archive_valid_count": self.archive_valid_count,
            "archive_missing_count": self.archive_missing_count,
            "same_timestamp_groups_lab": self.same_timestamp_groups_lab,
            "same_timestamp_groups_archive": self.same_timestamp_groups_archive,
            "same_timestamp_samples_lab": self.same_timestamp_samples_lab,
            "same_timestamp_samples_archive": self.same_timestamp_samples_archive,
            "same_timestamp_preserved": self.same_timestamp_preserved,
            "max_abs_time_diff": self.max_abs_time_diff,
            "max_abs_value_diff": self.max_abs_value_diff,
            "max_rel_value_diff": self.max_rel_value_diff,
            "time_precision_passed": self.time_precision_passed,
            "unexplained_drop_count": self.unexplained_drop_count,
            "explained_drop_count": self.explained_drop_count,
            "unexplained_extra_count": self.unexplained_extra_count,
            "value_mismatch_count": self.value_mismatch_count,
            "validity_mismatch_count": self.validity_mismatch_count,
            "boundary_check": self.boundary_check.to_dict(),
            "quality_flags": list(self.quality_flags),
            "discrepancies": [item.to_dict() for item in self.discrepancies],
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class A2VerificationResult:
    """A2 原始数据逐点核对结果（共同冻结区间、时间精度、同时间戳与未解释丢样门禁）。"""

    passed: bool
    hardware_status: HardwareAcceptanceStatus
    frozen_snapshot_id: str
    common_time_range: tuple[float, float] | None
    time_source_match: bool
    lab_clock_source: str
    lab_time_source_role: str
    lab_time_unit: str
    archive_source_kind: ArchiveSourceKind
    archive_source_ref: str
    archive_clock_source: str
    archive_time_source_role: str
    archive_time_unit: str
    declared_time_precision: float | None
    observed_time_precision: float | None
    effective_time_tol: float
    history_truncated: bool
    total_unexplained_drops: int
    total_explained_drops: int
    total_unexplained_extras: int
    total_value_mismatches: int
    total_validity_mismatches: int
    all_same_timestamp_preserved: bool
    all_time_precision_passed: bool
    all_boundaries_preserved: bool
    channel_results: Mapping[str, ChannelComparisonResult]
    quality_flags: tuple[QualityFlag, ...]
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        """冻结逐通道比较结果字典。"""
        object.__setattr__(self, "channel_results", MappingProxyType(dict(self.channel_results)))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的 A2 核对报告。"""
        return {
            "passed": self.passed,
            "hardware_status": self.hardware_status,
            "frozen_snapshot_id": self.frozen_snapshot_id,
            "common_time_range": (
                list(self.common_time_range) if self.common_time_range is not None else None
            ),
            "time_source_match": self.time_source_match,
            "lab_clock_source": self.lab_clock_source,
            "lab_time_source_role": self.lab_time_source_role,
            "lab_time_unit": self.lab_time_unit,
            "archive_source_kind": self.archive_source_kind,
            "archive_source_ref": self.archive_source_ref,
            "archive_clock_source": self.archive_clock_source,
            "archive_time_source_role": self.archive_time_source_role,
            "archive_time_unit": self.archive_time_unit,
            "declared_time_precision": self.declared_time_precision,
            "observed_time_precision": self.observed_time_precision,
            "effective_time_tol": self.effective_time_tol,
            "history_truncated": self.history_truncated,
            "total_unexplained_drops": self.total_unexplained_drops,
            "total_explained_drops": self.total_explained_drops,
            "total_unexplained_extras": self.total_unexplained_extras,
            "total_value_mismatches": self.total_value_mismatches,
            "total_validity_mismatches": self.total_validity_mismatches,
            "all_same_timestamp_preserved": self.all_same_timestamp_preserved,
            "all_time_precision_passed": self.all_time_precision_passed,
            "all_boundaries_preserved": self.all_boundaries_preserved,
            "channel_results": {cid: res.to_dict() for cid, res in self.channel_results.items()},
            "quality_flags": list(self.quality_flags),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class RawAcceptanceReport:
    """A1/A2 原始样本核对综合报告，显式隔离软件核对通过与真机验收通过。"""

    ticket: str
    issue: str
    created_at: str
    evidence_origin: EvidenceOrigin
    hardware_executed: bool
    hardware_verified: bool
    software_verification_passed: bool
    overall_status: OverallAcceptanceStatus
    capture_profile: HardwareCaptureProfile
    a1: A1VerificationResult
    a2: A2VerificationResult
    pending_real_hardware_items: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的综合验收与质量报告。"""
        return {
            "ticket": self.ticket,
            "issue": self.issue,
            "created_at": self.created_at,
            "evidence_origin": self.evidence_origin,
            "hardware_executed": self.hardware_executed,
            "hardware_verified": self.hardware_verified,
            "software_verification_passed": self.software_verification_passed,
            "overall_status": self.overall_status,
            "capture_profile": self.capture_profile.to_dict(),
            "a1": self.a1.to_dict(),
            "a2": self.a2.to_dict(),
            "pending_real_hardware_items": list(self.pending_real_hardware_items),
        }


@dataclass(frozen=True)
class RawVerificationBundle:
    """可复用的实测资料包，供离线复核真实硬件导出或无硬件回环产物。"""

    bundle_id: str
    bundle_path: Path
    capture_profile: HardwareCaptureProfile
    lab_stream: DataStream
    channel_visibility: Mapping[str, bool]
    independent_of_chart_ui: bool
    lab_time_source_role: str
    upstream_archive: UpstreamRawArchive
    layout_before: ChartLayoutSnapshot
    layout_after: ChartLayoutSnapshot
    comparison_config: RawComparisonConfig


def check_chart_layout_invariance(
    before: ChartLayoutSnapshot,
    after: ChartLayoutSnapshot,
) -> LayoutDiffResult:
    """对比订阅前后的图表面板、监视列表与曲线显隐状态，确认布局零改动。"""
    diffs: list[str] = []
    if before.panel_ids != after.panel_ids:
        diffs.append(f"panel_ids 发生变化：{list(before.panel_ids)} -> {list(after.panel_ids)}")
    if before.focused_panel_id != after.focused_panel_id:
        diffs.append(
            f"focused_panel_id 发生变化：{before.focused_panel_id} -> {after.focused_panel_id}"
        )
    if before.chart_watch_names != after.chart_watch_names:
        diffs.append(
            "chart_watch_names 发生变化："
            f"{list(before.chart_watch_names)} -> {list(after.chart_watch_names)}"
        )
    if before.sidebar_watch_names != after.sidebar_watch_names:
        diffs.append(
            "sidebar_watch_names 发生变化："
            f"{list(before.sidebar_watch_names)} -> {list(after.sidebar_watch_names)}"
        )
    if dict(before.curve_visibility) != dict(after.curve_visibility):
        diffs.append(
            "curve_visibility 发生变化："
            f"{dict(before.curve_visibility)} -> {dict(after.curve_visibility)}"
        )
    return LayoutDiffResult(unchanged=not diffs, differences=tuple(diffs))


def _compute_channel_continuity(
    series: ChannelSeries,
    *,
    chart_visible: bool,
    time_unit: str,
    min_updates: int,
) -> ChannelContinuityMetrics:
    """统计单通道有效样本数、去重时间点与实际有效采样率。"""
    valid_ts = [float(t) for t in series.to_numpy(valid_only=True)["timestamps"].tolist()]
    distinct = len(set(valid_ts))
    first_ts = valid_ts[0] if valid_ts else None
    last_ts = valid_ts[-1] if valid_ts else None

    positive_dts = [
        valid_ts[idx + 1] - valid_ts[idx]
        for idx in range(len(valid_ts) - 1)
        if valid_ts[idx + 1] > valid_ts[idx]
    ]
    min_dt = min(positive_dts) if positive_dts else None
    median_dt = float(statistics.median(positive_dts)) if positive_dts else None
    max_dt = max(positive_dts) if positive_dts else None

    effective_rate_hz: float | None = None
    scale = _TIME_UNIT_TO_SECONDS.get(time_unit)
    if scale is not None and len(valid_ts) >= 2 and last_ts is not None and first_ts is not None:
        span_s = (last_ts - first_ts) * scale
        if span_s > 0.0:
            effective_rate_hz = (len(valid_ts) - 1) / span_s

    updated = len(valid_ts) >= min_updates and distinct >= min(2, min_updates)
    return ChannelContinuityMetrics(
        channel_id=series.channel.channel_id,
        variable=series.channel.variable,
        chart_visible=chart_visible,
        sample_count=series.sample_count,
        valid_count=series.valid_count,
        distinct_timestamps=distinct,
        first_timestamp=first_ts,
        last_timestamp=last_ts,
        effective_rate_hz=effective_rate_hz,
        min_dt=min_dt,
        median_dt=median_dt,
        max_dt=max_dt,
        updated_continuously=updated,
    )


def verify_a1_continuity(
    window: Window,
    *,
    capture_profile: HardwareCaptureProfile,
    channel_visibility: Mapping[str, bool],
    layout_before: ChartLayoutSnapshot,
    layout_after: ChartLayoutSnapshot,
    independent_of_chart_ui: bool = True,
    min_updates_per_channel: int = 2,
) -> A1VerificationResult:
    """核验 A1：显示与隐藏通道同时持续更新、图表布局不变、环境档案齐全。"""
    layout_diff = check_chart_layout_invariance(layout_before, layout_after)
    issues: list[str] = []
    if not independent_of_chart_ui:
        issues.append("订阅未声明 independent_of_chart_ui=true，不满足独立消费者契约。")
    if not layout_diff.unchanged:
        issues.extend(f"图表布局被修改：{diff}" for diff in layout_diff.differences)

    visible_ids: list[str] = []
    hidden_ids: list[str] = []
    metrics_map: dict[str, ChannelContinuityMetrics] = {}

    for cid, series in window.series.items():
        is_visible = bool(channel_visibility.get(cid, False))
        if is_visible:
            visible_ids.append(cid)
        else:
            hidden_ids.append(cid)
        metric = _compute_channel_continuity(
            series,
            chart_visible=is_visible,
            time_unit=window.session.time_unit,
            min_updates=min_updates_per_channel,
        )
        metrics_map[cid] = metric
        if not metric.updated_continuously:
            issues.append(
                f"通道 {cid}（{'显示' if is_visible else '隐藏'}）有效持续更新不足："
                f"valid={metric.valid_count}，distinct_ts={metric.distinct_timestamps}。"
            )

    if not visible_ids:
        issues.append("缺少至少一个图表已显示通道（chart_visible=true）。")
    if not hidden_ids:
        issues.append("缺少至少一个未显示/隐藏通道（chart_visible=false）。")

    visible_ok = bool(visible_ids) and all(
        metrics_map[cid].updated_continuously for cid in visible_ids
    )
    hidden_ok = bool(hidden_ids) and all(
        metrics_map[cid].updated_continuously for cid in hidden_ids
    )
    missing_fields = capture_profile.missing_real_hardware_fields()
    software_passed = independent_of_chart_ui and layout_diff.unchanged and visible_ok and hidden_ok

    if capture_profile.evidence_origin != "real_hardware_paired":
        hw_status: HardwareAcceptanceStatus = "unverified"
    elif missing_fields:
        issues.append(f"真机环境档案缺少必填项或含占位值：{', '.join(missing_fields)}。")
        hw_status = "failed"
        software_passed = False
    else:
        hw_status = "passed" if software_passed else "failed"

    return A1VerificationResult(
        passed=software_passed,
        hardware_status=hw_status,
        independent_of_chart_ui=independent_of_chart_ui,
        layout_diff=layout_diff,
        visible_channels=tuple(visible_ids),
        hidden_channels=tuple(hidden_ids),
        visible_channels_updated=visible_ok,
        hidden_channels_updated=hidden_ok,
        channel_metrics=metrics_map,
        missing_metadata_fields=missing_fields,
        issues=tuple(issues),
    )


@dataclass(frozen=True)
class _NormalizedPoint:
    """逐点对齐使用的轻量统一采样点视图。"""

    timestamp: float
    value: SampleValue | None
    valid: bool
    missing: bool
    row_index: int | None = None


def _extract_lab_points(series: ChannelSeries) -> list[_NormalizedPoint]:
    """将冻结窗口单通道序列提取为保序的统一采样点列表。"""
    ts_list = series.timestamps.tolist()
    valid_list = series.valid_mask.tolist()
    missing_list = series.missing_mask.tolist()
    return [
        _NormalizedPoint(
            timestamp=float(ts),
            value=val,
            valid=bool(valid),
            missing=bool(missing),
        )
        for ts, val, valid, missing in zip(
            ts_list,
            series.raw_values,
            valid_list,
            missing_list,
            strict=True,
        )
    ]


def _slice_archive_points(
    archive_series: ArchiveChannelSeries,
    start_time: float,
    end_time: float,
    boundary_tol: float,
) -> list[_NormalizedPoint]:
    """在闭区间 [start_time, end_time]（兼容端点的精度舍入容差）截取归档样本。"""
    low = start_time - boundary_tol
    high = end_time + boundary_tol
    return [
        _NormalizedPoint(
            timestamp=item.timestamp,
            value=item.value,
            valid=item.valid,
            missing=item.missing,
            row_index=item.row_index,
        )
        for item in archive_series.samples
        if low <= item.timestamp <= high
    ]


def _count_exact_same_timestamps(
    points: Sequence[_NormalizedPoint],
) -> tuple[int, int]:
    """按精确相等时间戳统计同时间戳重复组数与样本总数，不受 time_tol 宽度误合并。"""
    groups = 0
    samples = 0
    idx = 0
    while idx < len(points):
        end = idx + 1
        while end < len(points) and points[end].timestamp == points[idx].timestamp:
            end += 1
        if end - idx > 1:
            groups += 1
            samples += end - idx
        idx = end
    return groups, samples


def _find_non_monotonic(
    points: Sequence[_NormalizedPoint],
    channel_id: str,
    side_label: str,
) -> list[SampleDiscrepancy]:
    """检测时间轴倒退并生成明确差异记录。"""
    found: list[SampleDiscrepancy] = []
    for idx in range(1, len(points)):
        if points[idx].timestamp < points[idx - 1].timestamp:
            found.append(
                SampleDiscrepancy(
                    kind="non_monotonic_timestamp",
                    channel_id=channel_id,
                    timestamp=points[idx].timestamp,
                    lab_value=points[idx].value if side_label == "lab" else None,
                    archive_value=points[idx].value if side_label == "archive" else None,
                    time_diff=points[idx].timestamp - points[idx - 1].timestamp,
                    value_diff=None,
                    explained=False,
                    explanation=(
                        f"{side_label} 通道时间轴出现倒退："
                        f"{points[idx - 1].timestamp} -> {points[idx].timestamp}"
                    ),
                    archive_row_index=points[idx].row_index,
                )
            )
    return found


def _build_verified_gap_brackets(
    lab_points: Sequence[_NormalizedPoint],
    lab_boundaries: Sequence[SessionBoundary],
) -> list[tuple[float, float, SessionBoundary]]:
    """根据 Lab 显式记录的断点边界，构造被断点明确框定的时间区间。"""
    brackets: list[tuple[float, float, SessionBoundary]] = []
    lab_ts = [pt.timestamp for pt in lab_points]
    for boundary in lab_boundaries:
        if boundary.kind not in _EXPLAINABLE_BOUNDARY_KINDS or boundary.timestamp is None:
            continue
        prev_candidates = [t for t in lab_ts if t < boundary.timestamp]
        start = max(prev_candidates) if prev_candidates else boundary.timestamp
        brackets.append((start, boundary.timestamp, boundary))
    return brackets


def _explain_drop_by_boundary(
    timestamp: float,
    observed_since: float | None,
    brackets: Sequence[tuple[float, float, SessionBoundary]],
    time_tol: float,
) -> str | None:
    """仅当丢样位于通道观测起点之前或被已记录断点严格框定时，返回可核查解释。"""
    if observed_since is not None and timestamp < observed_since - time_tol:
        return f"样本时间 {timestamp} 早于通道观测起点 observed_since={observed_since}。"
    for start, end, boundary in brackets:
        if start - time_tol <= timestamp <= end + time_tol:
            return (
                f"样本落于已记录 {boundary.kind} 边界区间 [{start}, {end}]"
                f"（reason={boundary.reason or 'unspecified'}）。"
            )
    return None


def _has_matching_empty_cell(
    timestamp: float,
    empty_timestamps: Sequence[float],
    time_tol: float,
) -> bool:
    """检查 CSV 归档在指定时间点是否存在对应的空单元格记录。"""
    return any(abs(ts - timestamp) <= time_tol for ts in empty_timestamps)


def _compare_scalar_values(
    lab_val: SampleValue | None,
    arch_val: SampleValue | None,
    *,
    value_type: str,
    archive_source_kind: ArchiveSourceKind,
    abs_tol: float,
    rel_tol: float,
) -> tuple[bool, float | None, float | None, str | None]:
    """按通道原始类型比对单点值，返回 (matched, abs_diff, rel_diff, note)。"""
    if lab_val is None or arch_val is None:
        return (lab_val is None and arch_val is None, None, None, None)

    if value_type in BOOL_VALUE_TYPES:
        if isinstance(lab_val, bool) and isinstance(arch_val, bool):
            return (lab_val is arch_val, 0.0 if lab_val is arch_val else 1.0, None, None)
        is_csv_u8_bool = (
            archive_source_kind == "upstream_export_csv"
            and isinstance(lab_val, bool)
            and isinstance(arch_val, int)
            and not isinstance(arch_val, bool)
            and arch_val in (0, 1)
        )
        if is_csv_u8_bool:
            matched = lab_val is bool(arch_val)
            note = "CSV 中布尔通道按整数 0/1 编码，已按无损语义核对。"
            return (matched, 0.0 if matched else 1.0, None, note)
        return (False, None, None, None)

    if value_type in INTEGER_VALUE_TYPES:
        is_lab_int = isinstance(lab_val, int) and not isinstance(lab_val, bool)
        is_arch_int = isinstance(arch_val, int) and not isinstance(arch_val, bool)
        if is_lab_int and is_arch_int:
            diff = abs(lab_val - arch_val)
            rel = (diff / abs(arch_val)) if arch_val != 0 else (0.0 if diff == 0 else None)
            return (diff == 0, float(diff), rel, None)
        return (False, None, None, None)

    if isinstance(lab_val, bool) or isinstance(arch_val, bool):
        return (False, None, None, None)
    if value_type in FLOAT_VALUE_TYPES or isinstance(lab_val, float) or isinstance(arch_val, float):
        lv = float(lab_val)
        av = float(arch_val)
        abs_diff = abs(lv - av)
        scale = max(abs(lv), abs(av))
        rel_diff = (abs_diff / scale) if scale > 0.0 else 0.0
        ok = abs_diff <= max(abs_tol, rel_tol * scale)
        return (ok, abs_diff, rel_diff, None)

    return (lab_val == arch_val, 0.0 if lab_val == arch_val else None, None, None)


@dataclass
class _AlignmentAccumulator:
    """逐通道对齐状态累计器，集中维护计数、最大偏差与差异列表。"""

    matched_count: int = 0
    unexplained_drops: int = 0
    explained_drops: int = 0
    unexplained_extras: int = 0
    value_mismatches: int = 0
    validity_mismatches: int = 0
    same_ts_mismatch: bool = False
    time_precision_failed: bool = False
    max_abs_time_diff: float | None = None
    max_abs_value_diff: float | None = None
    max_rel_value_diff: float | None = None
    discrepancies: list[SampleDiscrepancy] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def note_time_diff(self, diff: float) -> None:
        """更新最大绝对时间差。"""
        if self.max_abs_time_diff is None or diff > self.max_abs_time_diff:
            self.max_abs_time_diff = diff

    def note_value_diff(self, abs_diff: float | None, rel_diff: float | None) -> None:
        """更新最大绝对与相对数值偏差。"""
        if abs_diff is not None:
            if self.max_abs_value_diff is None or abs_diff > self.max_abs_value_diff:
                self.max_abs_value_diff = abs_diff
        if rel_diff is not None:
            if self.max_rel_value_diff is None or rel_diff > self.max_rel_value_diff:
                self.max_rel_value_diff = rel_diff


def _record_archive_drop(
    acc: _AlignmentAccumulator,
    arch_pt: _NormalizedPoint,
    *,
    channel_id: str,
    observed_since: float | None,
    brackets: Sequence[tuple[float, float, SessionBoundary]],
    time_tol: float,
    same_ts_context: bool = False,
) -> None:
    """记录单条归档存在而 Lab 缺失的样本，核查是否存在合法边界解释。"""
    reason = _explain_drop_by_boundary(arch_pt.timestamp, observed_since, brackets, time_tol)
    if reason is not None:
        acc.explained_drops += 1
        acc.discrepancies.append(
            SampleDiscrepancy(
                kind="explained_boundary_drop",
                channel_id=channel_id,
                timestamp=arch_pt.timestamp,
                lab_value=None,
                archive_value=arch_pt.value,
                time_diff=None,
                value_diff=None,
                explained=True,
                explanation=reason,
                archive_row_index=arch_pt.row_index,
            )
        )
        return
    acc.unexplained_drops += 1
    if same_ts_context:
        acc.same_ts_mismatch = True
    detail = (
        "同时间戳重复样本在 Lab 窗口中少于上游归档（疑似按时间戳误去重或丢样）。"
        if same_ts_context
        else "上游原始归档存在该样本但 Lab 冻结窗口缺失，且无已记录断点可解释。"
    )
    acc.discrepancies.append(
        SampleDiscrepancy(
            kind="unexplained_drop",
            channel_id=channel_id,
            timestamp=arch_pt.timestamp,
            lab_value=None,
            archive_value=arch_pt.value,
            time_diff=None,
            value_diff=None,
            explained=False,
            explanation=detail,
            archive_row_index=arch_pt.row_index,
        )
    )


def _record_lab_extra(
    acc: _AlignmentAccumulator,
    lab_pt: _NormalizedPoint,
    *,
    channel_id: str,
    archive_series: ArchiveChannelSeries,
    archive_truncated: bool,
    archive_max_ts: float | None,
    time_tol: float,
    same_ts_context: bool = False,
) -> None:
    """记录 Lab 多出样本；若为显式 missing 且 CSV 同刻为空单元格，则视作缺失一致。"""
    is_csv_missing_match = (
        lab_pt.missing
        and not lab_pt.valid
        and _has_matching_empty_cell(
            lab_pt.timestamp,
            archive_series.empty_cell_timestamps,
            time_tol,
        )
    )
    if is_csv_missing_match:
        acc.matched_count += 1
        return
    is_post_truncation = (
        archive_truncated
        and archive_max_ts is not None
        and lab_pt.timestamp > archive_max_ts + time_tol
    )
    if is_post_truncation:
        acc.discrepancies.append(
            SampleDiscrepancy(
                kind="archive_truncated_extra",
                channel_id=channel_id,
                timestamp=lab_pt.timestamp,
                lab_value=lab_pt.value,
                archive_value=None,
                time_diff=None,
                value_diff=None,
                explained=True,
                explanation="上游原始归档已触达容量上限并截断，该样本晚于归档末时间点。",
            )
        )
        return
    acc.unexplained_extras += 1
    if same_ts_context:
        acc.same_ts_mismatch = True
    detail = (
        "同时间戳重复样本在 Lab 窗口中多于上游归档（疑似重传重复计数）。"
        if same_ts_context
        else "Lab 冻结窗口出现上游原始归档不存在的额外样本。"
    )
    acc.discrepancies.append(
        SampleDiscrepancy(
            kind="unexplained_extra",
            channel_id=channel_id,
            timestamp=lab_pt.timestamp,
            lab_value=lab_pt.value,
            archive_value=None,
            time_diff=None,
            value_diff=None,
            explained=False,
            explanation=detail,
        )
    )


def _compare_matched_pair(
    acc: _AlignmentAccumulator,
    lab_pt: _NormalizedPoint,
    arch_pt: _NormalizedPoint,
    *,
    channel_id: str,
    value_type: str,
    archive_source_kind: ArchiveSourceKind,
    config: RawComparisonConfig,
    time_tol: float,
    observed_since: float | None,
    brackets: Sequence[tuple[float, float, SessionBoundary]],
) -> None:
    """逐点比对已对齐的时间戳、有效性/缺失标记及数值。"""
    t_diff = abs(lab_pt.timestamp - arch_pt.timestamp)
    acc.note_time_diff(t_diff)
    if t_diff > time_tol:
        acc.time_precision_failed = True
        acc.discrepancies.append(
            SampleDiscrepancy(
                kind="time_precision_exceeded",
                channel_id=channel_id,
                timestamp=lab_pt.timestamp,
                lab_value=lab_pt.value,
                archive_value=arch_pt.value,
                time_diff=t_diff,
                value_diff=None,
                explained=False,
                explanation=f"时间差 {t_diff} 超过容差 {time_tol}。",
                archive_row_index=arch_pt.row_index,
            )
        )
        return

    if lab_pt.missing and arch_pt.missing:
        acc.matched_count += 1
        return
    if lab_pt.missing and arch_pt.valid:
        _record_archive_drop(
            acc,
            arch_pt,
            channel_id=channel_id,
            observed_since=observed_since,
            brackets=brackets,
            time_tol=time_tol,
        )
        return
    if lab_pt.valid != arch_pt.valid or lab_pt.missing != arch_pt.missing:
        acc.validity_mismatches += 1
        acc.discrepancies.append(
            SampleDiscrepancy(
                kind="validity_mismatch",
                channel_id=channel_id,
                timestamp=lab_pt.timestamp,
                lab_value=lab_pt.value,
                archive_value=arch_pt.value,
                time_diff=t_diff,
                value_diff=None,
                explained=False,
                explanation=(
                    f"样本有效/缺失状态不一致：Lab(valid={lab_pt.valid}, missing={lab_pt.missing}) "
                    f"vs Archive(valid={arch_pt.valid}, missing={arch_pt.missing})。"
                ),
                archive_row_index=arch_pt.row_index,
            )
        )
        return

    matched, abs_diff, rel_diff, note = _compare_scalar_values(
        lab_pt.value,
        arch_pt.value,
        value_type=value_type,
        archive_source_kind=archive_source_kind,
        abs_tol=config.value_abs_tol,
        rel_tol=config.value_rel_tol,
    )
    if note and note not in acc.notes:
        acc.notes.append(note)
    acc.note_value_diff(abs_diff, rel_diff)
    if matched:
        acc.matched_count += 1
        return
    acc.value_mismatches += 1
    acc.discrepancies.append(
        SampleDiscrepancy(
            kind="value_mismatch",
            channel_id=channel_id,
            timestamp=lab_pt.timestamp,
            lab_value=lab_pt.value,
            archive_value=arch_pt.value,
            time_diff=t_diff,
            value_diff=abs_diff,
            explained=False,
            explanation=f"样本数值不一致：Lab={lab_pt.value!r} vs Archive={arch_pt.value!r}。",
            archive_row_index=arch_pt.row_index,
        )
    )


def _is_same_ts_neighbor(points: Sequence[_NormalizedPoint], index: int) -> bool:
    """判断指定索引样本是否与相邻样本共享完全相同的时间戳。"""
    ts = points[index].timestamp
    prev_same = index > 0 and points[index - 1].timestamp == ts
    next_same = index + 1 < len(points) and points[index + 1].timestamp == ts
    return prev_same or next_same


def _prefer_next_archive(
    lab_points: Sequence[_NormalizedPoint],
    arch_points: Sequence[_NormalizedPoint],
    i: int,
    j: int,
) -> bool:
    """当下一归档点时间戳严格更贴近当前 Lab 点时，优先判定当前归档点在 Lab 中缺失。"""
    if j + 1 >= len(arch_points):
        return False
    if arch_points[j + 1].timestamp == arch_points[j].timestamp:
        return False
    curr_diff = abs(lab_points[i].timestamp - arch_points[j].timestamp)
    next_diff = abs(lab_points[i].timestamp - arch_points[j + 1].timestamp)
    return next_diff < curr_diff


def _prefer_next_lab(
    lab_points: Sequence[_NormalizedPoint],
    arch_points: Sequence[_NormalizedPoint],
    i: int,
    j: int,
) -> bool:
    """当下一 Lab 点时间戳严格更贴近当前归档点时，优先判定当前 Lab 点为额外样本。"""
    if i + 1 >= len(lab_points):
        return False
    if lab_points[i + 1].timestamp == lab_points[i].timestamp:
        return False
    curr_diff = abs(lab_points[i].timestamp - arch_points[j].timestamp)
    next_diff = abs(lab_points[i + 1].timestamp - arch_points[j].timestamp)
    return next_diff < curr_diff


def _detect_unmarked_gaps(
    lab_points: Sequence[_NormalizedPoint],
    expected_interval: float | None,
    gap_multiplier: float,
    lab_boundaries: Sequence[SessionBoundary],
    time_tol: float,
) -> tuple[tuple[float, float], ...]:
    """当通道声明期望采样间隔时，检出未附带断点边界的异常大间隔。"""
    if expected_interval is None or len(lab_points) < 2:
        return ()
    threshold = expected_interval * gap_multiplier
    boundary_ts = [b.timestamp for b in lab_boundaries if b.timestamp is not None]
    unmarked: list[tuple[float, float]] = []
    for idx in range(len(lab_points) - 1):
        t0 = lab_points[idx].timestamp
        t1 = lab_points[idx + 1].timestamp
        if t1 - t0 <= threshold:
            continue
        covered = any(t0 - time_tol <= bt <= t1 + time_tol for bt in boundary_ts)
        if not covered:
            unmarked.append((t0, t1))
    return tuple(unmarked)


def _check_channel_boundaries(
    lab_points: Sequence[_NormalizedPoint],
    window: Window,
    archive: UpstreamRawArchive,
    expected_interval: float | None,
    common_start: float,
    common_end: float,
    gap_multiplier: float,
    time_tol: float,
) -> ChannelBoundaryCheck:
    """核验窗口内断点边界是否完整保留，并检查是否存在未标记大缺口。"""
    lab_disc = tuple(b for b in window.boundaries if b.kind in _EXPLAINABLE_BOUNDARY_KINDS)
    arch_disc = tuple(
        b
        for b in archive.boundaries
        if b.kind in _EXPLAINABLE_BOUNDARY_KINDS
        and (
            b.timestamp is None
            or (common_start - time_tol <= b.timestamp <= common_end + time_tol)
        )
    )
    unmarked = _detect_unmarked_gaps(
        lab_points,
        expected_interval,
        gap_multiplier,
        lab_disc,
        time_tol,
    )
    notes: list[str] = []
    preserved = True

    if arch_disc and not lab_disc:
        preserved = False
        notes.append("上游原始归档记录了采样断点，但 Lab 冻结窗口缺少对应断点边界标记。")
    if unmarked:
        notes.append(
            f"检测到 {len(unmarked)} 处超过期望间隔 {gap_multiplier}x 且未标记断点的采样间隔异常。"
        )
    if lab_disc:
        notes.append(f"Lab 冻结窗口完整保留 {len(lab_disc)} 条断点/边界记录，未做静默拼接。")

    return ChannelBoundaryCheck(
        lab_discontinuous_boundaries=lab_disc,
        archive_discontinuous_boundaries=arch_disc,
        unmarked_gap_intervals=unmarked,
        preserved=preserved,
        notes=tuple(notes),
    )


def _step_aligned_window_pair(
    acc: _AlignmentAccumulator,
    lab_points: Sequence[_NormalizedPoint],
    arch_points: Sequence[_NormalizedPoint],
    i: int,
    j: int,
    *,
    channel_id: str,
    value_type: str,
    archive_series: ArchiveChannelSeries,
    archive: UpstreamRawArchive,
    archive_max_ts: float | None,
    config: RawComparisonConfig,
    time_tol: float,
    observed_since: float | None,
    brackets: Sequence[tuple[float, float, SessionBoundary]],
) -> tuple[int, int]:
    """在时间差落入容差内时执行单步前瞻消歧与逐点比对，返回更新后的 (i, j)。"""
    if _prefer_next_archive(lab_points, arch_points, i, j):
        _record_archive_drop(
            acc,
            arch_points[j],
            channel_id=channel_id,
            observed_since=observed_since,
            brackets=brackets,
            time_tol=time_tol,
            same_ts_context=_is_same_ts_neighbor(arch_points, j),
        )
        return i, j + 1
    if _prefer_next_lab(lab_points, arch_points, i, j):
        _record_lab_extra(
            acc,
            lab_points[i],
            channel_id=channel_id,
            archive_series=archive_series,
            archive_truncated=archive.history_truncated,
            archive_max_ts=archive_max_ts,
            time_tol=time_tol,
            same_ts_context=_is_same_ts_neighbor(lab_points, i),
        )
        return i + 1, j
    _compare_matched_pair(
        acc,
        lab_points[i],
        arch_points[j],
        channel_id=channel_id,
        value_type=value_type,
        archive_source_kind=archive.source_kind,
        config=config,
        time_tol=time_tol,
        observed_since=observed_since,
        brackets=brackets,
    )
    return i + 1, j + 1


def _align_points(
    acc: _AlignmentAccumulator,
    lab_points: Sequence[_NormalizedPoint],
    arch_points: Sequence[_NormalizedPoint],
    *,
    channel_id: str,
    value_type: str,
    archive_series: ArchiveChannelSeries,
    archive: UpstreamRawArchive,
    archive_max_ts: float | None,
    config: RawComparisonConfig,
    time_tol: float,
    observed_since: float | None,
    brackets: Sequence[tuple[float, float, SessionBoundary]],
) -> None:
    """双指针保序逐点比对 Lab 与上游归档序列，保留同时间戳重复样本并支持单步前瞻消歧。"""
    i = 0
    j = 0
    while i < len(lab_points) and j < len(arch_points):
        lt = lab_points[i].timestamp
        at = arch_points[j].timestamp
        if abs(lt - at) <= time_tol:
            i, j = _step_aligned_window_pair(
                acc,
                lab_points,
                arch_points,
                i,
                j,
                channel_id=channel_id,
                value_type=value_type,
                archive_series=archive_series,
                archive=archive,
                archive_max_ts=archive_max_ts,
                config=config,
                time_tol=time_tol,
                observed_since=observed_since,
                brackets=brackets,
            )
            continue
        if lt < at - time_tol:
            _record_lab_extra(
                acc,
                lab_points[i],
                channel_id=channel_id,
                archive_series=archive_series,
                archive_truncated=archive.history_truncated,
                archive_max_ts=archive_max_ts,
                time_tol=time_tol,
                same_ts_context=_is_same_ts_neighbor(lab_points, i),
            )
            i += 1
            continue
        _record_archive_drop(
            acc,
            arch_points[j],
            channel_id=channel_id,
            observed_since=observed_since,
            brackets=brackets,
            time_tol=time_tol,
            same_ts_context=_is_same_ts_neighbor(arch_points, j),
        )
        j += 1

    while i < len(lab_points):
        _record_lab_extra(
            acc,
            lab_points[i],
            channel_id=channel_id,
            archive_series=archive_series,
            archive_truncated=archive.history_truncated,
            archive_max_ts=archive_max_ts,
            time_tol=time_tol,
            same_ts_context=_is_same_ts_neighbor(lab_points, i),
        )
        i += 1

    while j < len(arch_points):
        _record_archive_drop(
            acc,
            arch_points[j],
            channel_id=channel_id,
            observed_since=observed_since,
            brackets=brackets,
            time_tol=time_tol,
            same_ts_context=_is_same_ts_neighbor(arch_points, j),
        )
        j += 1


def _compare_single_channel(
    series: ChannelSeries,
    *,
    chart_visible: bool,
    window: Window,
    archive: UpstreamRawArchive,
    archive_series: ArchiveChannelSeries | None,
    common_start: float,
    common_end: float,
    config: RawComparisonConfig,
    time_tol: float,
) -> ChannelComparisonResult:
    """对单个共同通道执行逐点数量、值、时间精度、同时间戳与断点核对。"""
    cid = series.channel.channel_id
    lab_points = _extract_lab_points(series)
    boundary_check = _check_channel_boundaries(
        lab_points,
        window,
        archive,
        series.channel.expected_interval,
        common_start,
        common_end,
        config.gap_multiplier,
        time_tol,
    )
    if archive_series is None:
        return ChannelComparisonResult(
            channel_id=cid,
            variable=series.channel.variable,
            archive_column=None,
            chart_visible=chart_visible,
            value_type=series.channel.value_type,
            passed=False,
            lab_count=len(lab_points),
            archive_count=0,
            matched_count=0,
            lab_valid_count=series.valid_count,
            lab_missing_count=series.missing_count,
            archive_valid_count=0,
            archive_missing_count=0,
            same_timestamp_groups_lab=0,
            same_timestamp_groups_archive=0,
            same_timestamp_samples_lab=0,
            same_timestamp_samples_archive=0,
            same_timestamp_preserved=False,
            max_abs_time_diff=None,
            max_abs_value_diff=None,
            max_rel_value_diff=None,
            time_precision_passed=False,
            unexplained_drop_count=0,
            explained_drop_count=0,
            unexplained_extra_count=len(lab_points),
            value_mismatch_count=0,
            validity_mismatch_count=0,
            boundary_check=boundary_check,
            quality_flags=("missing",),
            discrepancies=(),
            notes=("上游独立原始归档中未找到该通道列，无法完成逐点核对。",),
        )

    arch_points = _slice_archive_points(archive_series, common_start, common_end, time_tol)
    acc = _AlignmentAccumulator()
    acc.discrepancies.extend(_find_non_monotonic(lab_points, cid, "lab"))
    acc.discrepancies.extend(_find_non_monotonic(arch_points, cid, "archive"))

    dup_grp_lab, dup_smp_lab = _count_exact_same_timestamps(lab_points)
    dup_grp_arch, dup_smp_arch = _count_exact_same_timestamps(arch_points)
    brackets = _build_verified_gap_brackets(lab_points, boundary_check.lab_discontinuous_boundaries)
    arch_max_ts = max((pt.timestamp for pt in arch_points), default=None)

    _align_points(
        acc,
        lab_points,
        arch_points,
        channel_id=cid,
        value_type=series.channel.value_type,
        archive_series=archive_series,
        archive=archive,
        archive_max_ts=arch_max_ts,
        config=config,
        time_tol=time_tol,
        observed_since=series.channel.observed_since,
        brackets=brackets,
    )

    arch_valid = sum(1 for pt in arch_points if pt.valid and not pt.missing)
    arch_missing = sum(1 for pt in arch_points if pt.missing)
    same_ts_ok = (
        not acc.same_ts_mismatch
        and dup_grp_lab == dup_grp_arch
        and dup_smp_lab == dup_smp_arch
    )
    time_prec_ok = not acc.time_precision_failed and (
        acc.max_abs_time_diff is None or acc.max_abs_time_diff <= time_tol
    )
    has_non_monotonic = any(d.kind == "non_monotonic_timestamp" for d in acc.discrepancies)
    has_data = len(lab_points) > 0 and len(arch_points) > 0

    flags: list[QualityFlag] = []
    has_disc = bool(
        boundary_check.lab_discontinuous_boundaries
        or boundary_check.archive_discontinuous_boundaries
    )
    if has_disc:
        flags.append("discontinuous")
    if acc.unexplained_drops > 0 or acc.explained_drops > 0 or series.missing_count > 0:
        flags.append("missing")
    has_invalid = (
        acc.value_mismatches > 0
        or acc.validity_mismatches > 0
        or not time_prec_ok
        or has_non_monotonic
    )
    if has_invalid:
        flags.append("invalid")
    if not has_data:
        flags.append("insufficient")
    if not flags:
        flags.append("valid")
    if "stale" in window.quality_flags:
        flags.append("stale")

    passed = (
        has_data
        and acc.unexplained_drops == 0
        and acc.unexplained_extras == 0
        and acc.value_mismatches == 0
        and acc.validity_mismatches == 0
        and same_ts_ok
        and time_prec_ok
        and not has_non_monotonic
        and boundary_check.preserved
    )
    return ChannelComparisonResult(
        channel_id=cid,
        variable=series.channel.variable,
        archive_column=archive_series.archive_column,
        chart_visible=chart_visible,
        value_type=series.channel.value_type,
        passed=passed,
        lab_count=len(lab_points),
        archive_count=len(arch_points),
        matched_count=acc.matched_count,
        lab_valid_count=series.valid_count,
        lab_missing_count=series.missing_count,
        archive_valid_count=arch_valid,
        archive_missing_count=arch_missing,
        same_timestamp_groups_lab=dup_grp_lab,
        same_timestamp_groups_archive=dup_grp_arch,
        same_timestamp_samples_lab=dup_smp_lab,
        same_timestamp_samples_archive=dup_smp_arch,
        same_timestamp_preserved=same_ts_ok,
        max_abs_time_diff=acc.max_abs_time_diff,
        max_abs_value_diff=acc.max_abs_value_diff,
        max_rel_value_diff=acc.max_rel_value_diff,
        time_precision_passed=time_prec_ok,
        unexplained_drop_count=acc.unexplained_drops,
        explained_drop_count=acc.explained_drops,
        unexplained_extra_count=acc.unexplained_extras,
        value_mismatch_count=acc.value_mismatches,
        validity_mismatch_count=acc.validity_mismatches,
        boundary_check=boundary_check,
        quality_flags=merge_quality_flags(flags, ()),
        discrepancies=tuple(acc.discrepancies),
        notes=tuple(acc.notes),
    )


def _resolve_effective_time_tol(
    archive: UpstreamRawArchive,
    config: RawComparisonConfig,
) -> float:
    """推导时间对齐容差：优先采用显式配置，否则按公开归档声明的时间精度确定。"""
    if config.time_tol is not None:
        return float(config.time_tol)
    if archive.timestamp_precision is not None:
        return float(archive.timestamp_precision)
    return 1e-6


def _auto_select_common_channels(
    window: Window,
    archive: UpstreamRawArchive,
    channel_map: Mapping[str, str],
) -> tuple[str, ...]:
    """自动筛选窗口与归档共有通道；若均未命中则保留窗口全部通道以显式报错。"""
    matched = [
        cid
        for cid, series in window.series.items()
        if archive.resolve_channel(
            channel_id=cid,
            variable=series.channel.variable,
            explicit_column=channel_map.get(cid),
        )
        is not None
    ]
    return tuple(matched) if matched else tuple(window.series.keys())


def _resolve_common_channels(
    window: Window,
    archive: UpstreamRawArchive,
    config: RawComparisonConfig,
) -> tuple[tuple[str, ...], dict[str, ArchiveChannelSeries | None]]:
    """确定待核对的共同通道集合并解析对应归档列。"""
    if config.common_channels is not None:
        selected = config.common_channels
        unknown = [cid for cid in selected if cid not in window.series]
        if unknown:
            raise ValueError(f"冻结窗口不包含请求的共同通道：{', '.join(unknown)}")
    else:
        selected = _auto_select_common_channels(window, archive, config.channel_map)

    resolved: dict[str, ArchiveChannelSeries | None] = {}
    for cid in selected:
        series = window.series[cid]
        resolved[cid] = archive.resolve_channel(
            channel_id=cid,
            variable=series.channel.variable,
            explicit_column=config.channel_map.get(cid),
        )
    return selected, resolved


def _resolve_common_time_range(
    window: Window,
    selected_channels: Sequence[str],
    resolved_archives: Mapping[str, ArchiveChannelSeries | None],
    config: RawComparisonConfig,
    time_tol: float,
) -> tuple[float, float] | None:
    """确定共同核对时间区间（显式指定或取双方交集，兼容精度端点舍入）。"""
    if config.start_time is not None and config.end_time is not None:
        return (float(config.start_time), float(config.end_time))

    lab_ranges = [
        window.series[cid].time_range
        for cid in selected_channels
        if window.series[cid].time_range is not None
    ]
    arch_ranges = [
        resolved_archives[cid].time_range
        for cid in selected_channels
        if resolved_archives[cid] is not None and resolved_archives[cid].time_range is not None
    ]
    if not lab_ranges or not arch_ranges:
        return None

    lab_min = min(r[0] for r in lab_ranges)
    lab_max = max(r[1] for r in lab_ranges)
    arch_min = min(r[0] for r in arch_ranges)
    arch_max = max(r[1] for r in arch_ranges)

    auto_start = (
        min(lab_min, arch_min)
        if abs(lab_min - arch_min) <= time_tol
        else max(lab_min, arch_min)
    )
    auto_end = (
        max(lab_max, arch_max)
        if abs(lab_max - arch_max) <= time_tol
        else min(lab_max, arch_max)
    )
    start = float(config.start_time) if config.start_time is not None else auto_start
    end = float(config.end_time) if config.end_time is not None else auto_end
    if start > end:
        return None
    return (start, end)


def verify_a2_raw_points(
    window: Window,
    archive: UpstreamRawArchive,
    *,
    capture_profile: HardwareCaptureProfile,
    channel_visibility: Mapping[str, bool],
    lab_time_source_role: str | None = None,
    config: RawComparisonConfig | None = None,
) -> A2VerificationResult:
    """核验 A2：冻结共同区间与上游独立原始归档逐通道核对数量、值、时间精度与边界。"""
    cfg = config or RawComparisonConfig()
    time_tol = _resolve_effective_time_tol(archive, cfg)
    lab_role = lab_time_source_role or CLOCK_SOURCE_ROLES.get(
        window.session.clock_source,
        capture_profile.sampling_conditions.time_source_role,
    )
    time_source_match = (
        window.session.clock_source == archive.clock_source
        and lab_role == archive.time_source_role
        and window.session.time_unit == archive.time_unit
    )

    issues: list[str] = []
    if not time_source_match:
        issues.append(
            "时间来源/角色/单位不匹配："
            f"Lab=({window.session.clock_source}, {lab_role}, {window.session.time_unit}) vs "
            f"Archive=({archive.clock_source}, {archive.time_source_role}, {archive.time_unit})。"
        )
    if archive.history_truncated:
        issues.append("上游原始归档已发生容量截断（history_truncated=true），无法覆盖完整会话。")

    selected_channels, resolved_archives = _resolve_common_channels(window, archive, cfg)
    common_range = _resolve_common_time_range(
        window,
        selected_channels,
        resolved_archives,
        cfg,
        time_tol,
    )
    if common_range is None:
        issues.append("Lab 冻结窗口与上游独立原始归档不存在有效共同时间区间。")
        hw_status: HardwareAcceptanceStatus = (
            "unverified" if capture_profile.evidence_origin != "real_hardware_paired" else "failed"
        )
        return A2VerificationResult(
            passed=False,
            hardware_status=hw_status,
            frozen_snapshot_id=window.snapshot_id,
            common_time_range=None,
            time_source_match=time_source_match,
            lab_clock_source=window.session.clock_source,
            lab_time_source_role=lab_role,
            lab_time_unit=window.session.time_unit,
            archive_source_kind=archive.source_kind,
            archive_source_ref=archive.source_ref,
            archive_clock_source=archive.clock_source,
            archive_time_source_role=archive.time_source_role,
            archive_time_unit=archive.time_unit,
            declared_time_precision=archive.timestamp_precision,
            observed_time_precision=archive.observed_timestamp_precision,
            effective_time_tol=time_tol,
            history_truncated=archive.history_truncated,
            total_unexplained_drops=0,
            total_explained_drops=0,
            total_unexplained_extras=0,
            total_value_mismatches=0,
            total_validity_mismatches=0,
            all_same_timestamp_preserved=False,
            all_time_precision_passed=False,
            all_boundaries_preserved=False,
            channel_results={},
            quality_flags=("insufficient",),
            issues=tuple(issues),
        )

    channel_results: dict[str, ChannelComparisonResult] = {}
    for cid in selected_channels:
        res = _compare_single_channel(
            window.series[cid],
            chart_visible=bool(channel_visibility.get(cid, False)),
            window=window,
            archive=archive,
            archive_series=resolved_archives[cid],
            common_start=common_range[0],
            common_end=common_range[1],
            config=cfg,
            time_tol=time_tol,
        )
        channel_results[cid] = res
        if not res.passed:
            issues.append(
                f"通道 {cid} 核对未通过：unexplained_drops={res.unexplained_drop_count}，"
                f"extras={res.unexplained_extra_count}，value_mismatches={res.value_mismatch_count}，"
                f"same_ts_ok={res.same_timestamp_preserved}，time_prec_ok={res.time_precision_passed}。"
            )

    total_unexplained_drops = sum(r.unexplained_drop_count for r in channel_results.values())
    total_explained_drops = sum(r.explained_drop_count for r in channel_results.values())
    total_unexplained_extras = sum(r.unexplained_extra_count for r in channel_results.values())
    total_value_mismatches = sum(r.value_mismatch_count for r in channel_results.values())
    total_validity_mismatches = sum(r.validity_mismatch_count for r in channel_results.values())
    all_same_ts = bool(channel_results) and all(
        r.same_timestamp_preserved for r in channel_results.values()
    )
    all_time_prec = bool(channel_results) and all(
        r.time_precision_passed for r in channel_results.values()
    )
    all_boundaries = bool(channel_results) and all(
        r.boundary_check.preserved for r in channel_results.values()
    )
    all_flags = tuple(
        dict.fromkeys(flag for res in channel_results.values() for flag in res.quality_flags)
    )
    merged_flags = merge_quality_flags((), all_flags) if all_flags else ("insufficient",)

    software_passed = (
        time_source_match
        and bool(channel_results)
        and all(r.passed for r in channel_results.values())
        and total_unexplained_drops == 0
    )
    if capture_profile.evidence_origin != "real_hardware_paired":
        hw_status = "unverified"
    else:
        hw_status = "passed" if software_passed else "failed"

    return A2VerificationResult(
        passed=software_passed,
        hardware_status=hw_status,
        frozen_snapshot_id=window.snapshot_id,
        common_time_range=common_range,
        time_source_match=time_source_match,
        lab_clock_source=window.session.clock_source,
        lab_time_source_role=lab_role,
        lab_time_unit=window.session.time_unit,
        archive_source_kind=archive.source_kind,
        archive_source_ref=archive.source_ref,
        archive_clock_source=archive.clock_source,
        archive_time_source_role=archive.time_source_role,
        archive_time_unit=archive.time_unit,
        declared_time_precision=archive.timestamp_precision,
        observed_time_precision=archive.observed_timestamp_precision,
        effective_time_tol=time_tol,
        history_truncated=archive.history_truncated,
        total_unexplained_drops=total_unexplained_drops,
        total_explained_drops=total_explained_drops,
        total_unexplained_extras=total_unexplained_extras,
        total_value_mismatches=total_value_mismatches,
        total_validity_mismatches=total_validity_mismatches,
        all_same_timestamp_preserved=all_same_ts,
        all_time_precision_passed=all_time_prec,
        all_boundaries_preserved=all_boundaries,
        channel_results=channel_results,
        quality_flags=merged_flags,
        issues=tuple(issues),
    )


def verify_raw_acceptance(
    *,
    window: Window,
    archive: UpstreamRawArchive,
    capture_profile: HardwareCaptureProfile,
    channel_visibility: Mapping[str, bool],
    layout_before: ChartLayoutSnapshot,
    layout_after: ChartLayoutSnapshot,
    independent_of_chart_ui: bool = True,
    lab_time_source_role: str | None = None,
    config: RawComparisonConfig | None = None,
) -> RawAcceptanceReport:
    """执行完整 A1/A2 原始样本核对并生成带明确真机门禁的综合报告。"""
    cfg = config or RawComparisonConfig()
    a1 = verify_a1_continuity(
        window,
        capture_profile=capture_profile,
        channel_visibility=channel_visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        independent_of_chart_ui=independent_of_chart_ui,
        min_updates_per_channel=cfg.min_updates_per_channel,
    )
    a2 = verify_a2_raw_points(
        window,
        archive,
        capture_profile=capture_profile,
        channel_visibility=channel_visibility,
        lab_time_source_role=lab_time_source_role,
        config=cfg,
    )

    is_real_hw = capture_profile.evidence_origin == "real_hardware_paired"
    software_passed = a1.passed and a2.passed
    hardware_verified = (
        is_real_hw
        and a1.hardware_status == "passed"
        and a2.hardware_status == "passed"
    )

    if hardware_verified:
        overall: OverallAcceptanceStatus = "hardware_verified"
        pending: tuple[str, ...] = ()
    elif software_passed and not is_real_hw:
        overall = "software_verified_hardware_unverified"
        pending = DEFAULT_PENDING_HARDWARE_ITEMS
    else:
        overall = "failed"
        pending = () if is_real_hw else DEFAULT_PENDING_HARDWARE_ITEMS

    return RawAcceptanceReport(
        ticket="v0.1-T13",
        issue="#14",
        created_at=_utc_now_iso(),
        evidence_origin=capture_profile.evidence_origin,
        hardware_executed=is_real_hw,
        hardware_verified=hardware_verified,
        software_verification_passed=software_passed,
        overall_status=overall,
        capture_profile=capture_profile,
        a1=a1,
        a2=a2,
        pending_real_hardware_items=pending,
    )


def verify_bundle(bundle: RawVerificationBundle) -> RawAcceptanceReport:
    """从可复用实测资料包冻结共同时间区间并执行完整 A1/A2 核对。"""
    cfg = bundle.comparison_config
    window = bundle.lab_stream.freeze_window(
        start_time=cfg.start_time,
        end_time=cfg.end_time,
    )
    return verify_raw_acceptance(
        window=window,
        archive=bundle.upstream_archive,
        capture_profile=bundle.capture_profile,
        channel_visibility=bundle.channel_visibility,
        layout_before=bundle.layout_before,
        layout_after=bundle.layout_after,
        independent_of_chart_ui=bundle.independent_of_chart_ui,
        lab_time_source_role=bundle.lab_time_source_role,
        config=cfg,
    )


def _resolve_bundle_path(base_dir: Path, raw_path: object, label: str) -> Path:
    """按资料包所在目录解析相对或绝对路径。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"资料包缺少路径字段：{label}")
    candidate = Path(raw_path.strip()).expanduser()
    return candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()


def _parse_layout_snapshot(raw: object, label: str) -> ChartLayoutSnapshot:
    """解析资料包中的图表布局快照对象。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"资料包 {label} 必须为对象")
    panel_ids = raw.get("panel_ids", [])
    watch_names = raw.get("chart_watch_names", [])
    sidebar_names = raw.get("sidebar_watch_names", [])
    curve_vis = raw.get("curve_visibility", {})
    if not isinstance(panel_ids, list) or not isinstance(watch_names, list):
        raise ValueError(f"{label} 的 panel_ids 与 chart_watch_names 必须为数组")
    if not isinstance(sidebar_names, list) or not isinstance(curve_vis, Mapping):
        raise ValueError(f"{label} 的 sidebar_watch_names 须为数组、curve_visibility 须为对象")
    focused = raw.get("focused_panel_id")
    if focused is not None and (isinstance(focused, bool) or not isinstance(focused, int)):
        raise ValueError(f"{label}.focused_panel_id 必须为整数或 null")
    return ChartLayoutSnapshot(
        panel_ids=tuple(int(pid) for pid in panel_ids),
        focused_panel_id=focused,
        chart_watch_names=tuple(str(name) for name in watch_names),
        sidebar_watch_names=tuple(str(name) for name in sidebar_names),
        curve_visibility={str(k): bool(v) for k, v in curve_vis.items()},
    )


def _parse_capture_profile(raw: object) -> HardwareCaptureProfile:
    """解析资料包中的硬件、固件、上游构建与采样条件档案。"""
    if not isinstance(raw, Mapping):
        raise ValueError("资料包缺少 capture_profile 对象")
    origin = raw.get("evidence_origin")
    if origin not in ("real_hardware_paired", "local_dev_copy_loopback", "offline_fixture"):
        raise ValueError(f"不支持的 evidence_origin：{origin!r}")

    build_raw = raw.get("upstream_build")
    cond_raw = raw.get("sampling_conditions")
    if not isinstance(build_raw, Mapping) or not isinstance(cond_raw, Mapping):
        raise ValueError("capture_profile 必须包含 upstream_build 与 sampling_conditions 对象")

    build = UpstreamBuildRecord(
        repo=str(build_raw.get("repo") or ""),
        baseline_commit=str(build_raw.get("baseline_commit") or ""),
        version_label=str(build_raw.get("version_label") or ""),
        patch_or_commit=_clean_optional_str(build_raw.get("patch_or_commit")),
        diff_from_official_release=str(build_raw.get("diff_from_official_release") or ""),
    )
    raw_interval = cond_raw.get("configured_interval_ms")
    interval_ms = (
        float(raw_interval)
        if isinstance(raw_interval, (int, float)) and not isinstance(raw_interval, bool)
        else None
    )
    clock_source = str(cond_raw.get("clock_source") or "host_monotonic_aligned")
    time_role = str(
        cond_raw.get("time_source_role")
        or CLOCK_SOURCE_ROLES.get(clock_source, "host_received")
    )
    conditions = SamplingConditionRecord(
        operating_condition=_clean_optional_str(cond_raw.get("operating_condition")),
        configured_interval_ms=interval_ms,
        clock_source=clock_source,
        time_source_role=time_role,
        time_unit=str(cond_raw.get("time_unit") or "ms"),
        host_os=_clean_optional_str(cond_raw.get("host_os")),
        vscode_version=_clean_optional_str(cond_raw.get("vscode_version")),
        emberlab_version=_clean_optional_str(cond_raw.get("emberlab_version")),
        notes=str(cond_raw.get("notes") or ""),
    )
    return HardwareCaptureProfile(
        evidence_origin=origin,
        mcu=_clean_optional_str(raw.get("mcu")),
        sensor=_clean_optional_str(raw.get("sensor")),
        probe=_clean_optional_str(raw.get("probe")),
        firmware=_clean_optional_str(raw.get("firmware")),
        upstream_build=build,
        sampling_conditions=conditions,
    )


def _load_bundle_archive(base_dir: Path, raw_archive: object) -> UpstreamRawArchive:
    """按资料包声明的公开格式加载上游独立原始归档。"""
    if not isinstance(raw_archive, Mapping):
        raise ValueError("资料包缺少 upstream_archive 对象")
    fmt = raw_archive.get("format")
    archive_path = _resolve_bundle_path(base_dir, raw_archive.get("path"), "upstream_archive.path")
    raw_prec = raw_archive.get("timestamp_precision")
    precision = (
        float(raw_prec)
        if isinstance(raw_prec, (int, float)) and not isinstance(raw_prec, bool)
        else None
    )
    if fmt == "emberprobe_csv":
        return load_upstream_csv_archive(
            archive_path,
            clock_source=str(raw_archive.get("clock_source") or "host_monotonic_aligned"),
            time_source_role=_clean_optional_str(raw_archive.get("time_source_role")),
            time_unit=str(raw_archive.get("time_unit") or "ms"),
            timestamp_precision=precision,
            history_truncated=bool(raw_archive.get("history_truncated", False)),
            session_id=_clean_optional_str(raw_archive.get("session_id")),
        )
    if fmt == "lab_history_query":
        return load_upstream_history_query_archive(archive_path, timestamp_precision=precision)
    if fmt == "recorded_json":
        return load_upstream_recorded_archive(
            archive_path,
            time_source_role=_clean_optional_str(raw_archive.get("time_source_role")),
            timestamp_precision=precision,
            history_truncated=bool(raw_archive.get("history_truncated", False)),
        )
    raise ValueError(
        f"不支持的 upstream_archive.format：{fmt!r}"
        "（仅支持 emberprobe_csv / lab_history_query / recorded_json）"
    )


def _parse_comparison_config(raw: object) -> RawComparisonConfig:
    """解析资料包中的对比区间与容差配置。"""
    if raw is None:
        return RawComparisonConfig()
    if not isinstance(raw, Mapping):
        raise ValueError("comparison_config 必须为对象")
    common = raw.get("common_channels")
    if common is not None and not isinstance(common, list):
        raise ValueError("comparison_config.common_channels 必须为数组")
    cmap = raw.get("channel_map", {})
    if not isinstance(cmap, Mapping):
        raise ValueError("comparison_config.channel_map 必须为对象")
    return RawComparisonConfig(
        common_channels=tuple(str(c) for c in common) if common is not None else None,
        channel_map={str(k): str(v) for k, v in cmap.items()},
        start_time=float(raw["start_time"]) if raw.get("start_time") is not None else None,
        end_time=float(raw["end_time"]) if raw.get("end_time") is not None else None,
        value_abs_tol=float(raw.get("value_abs_tol", 1e-6)),
        value_rel_tol=float(raw.get("value_rel_tol", 1e-6)),
        time_tol=float(raw["time_tol"]) if raw.get("time_tol") is not None else None,
        min_updates_per_channel=int(raw.get("min_updates_per_channel", 2)),
        gap_multiplier=float(raw.get("gap_multiplier", 3.0)),
    )


def load_verification_bundle(path: Path | str) -> RawVerificationBundle:
    """加载可复用的实测资料包清单（verification_bundle.json）并准备只读核对输入。"""
    bundle_path = Path(path).expanduser().resolve()
    try:
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取实测资料包（{bundle_path}）：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("实测资料包顶层必须为 JSON 对象")

    schema_ver = payload.get("schema_version")
    if schema_ver != VERIFICATION_BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            f"不支持的资料包版本：{schema_ver!r}（仅支持 {VERIFICATION_BUNDLE_SCHEMA_VERSION}）"
        )
    bundle_id = _clean_optional_str(payload.get("bundle_id"))
    if bundle_id is None:
        raise ValueError("资料包缺少非空 bundle_id")

    base_dir = bundle_path.parent
    profile = _parse_capture_profile(payload.get("capture_profile"))

    lab_raw = payload.get("lab_source")
    if not isinstance(lab_raw, Mapping):
        raise ValueError("资料包缺少 lab_source 对象")
    rec_path = _resolve_bundle_path(
        base_dir,
        lab_raw.get("recording_path"),
        "lab_source.recording_path",
    )
    dataset = load_recording(rec_path)
    stream = DataStream(RecordingSource(dataset))

    raw_vis = lab_raw.get("channel_visibility")
    if not isinstance(raw_vis, Mapping) or not raw_vis:
        raise ValueError("lab_source 必须提供非空 channel_visibility 映射")
    channel_visibility = {str(k): bool(v) for k, v in raw_vis.items()}
    independent_ui = bool(lab_raw.get("independent_of_chart_ui", False))
    lab_role = str(
        lab_raw.get("time_source_role")
        or CLOCK_SOURCE_ROLES.get(dataset.session.clock_source, "host_received")
    )

    layout_raw = payload.get("layout_check")
    if not isinstance(layout_raw, Mapping):
        raise ValueError("资料包缺少 layout_check 对象")
    layout_before = _parse_layout_snapshot(layout_raw.get("before"), "layout_check.before")
    layout_after = _parse_layout_snapshot(layout_raw.get("after"), "layout_check.after")

    archive = _load_bundle_archive(base_dir, payload.get("upstream_archive"))
    comp_cfg = _parse_comparison_config(payload.get("comparison_config"))

    return RawVerificationBundle(
        bundle_id=bundle_id,
        bundle_path=bundle_path,
        capture_profile=profile,
        lab_stream=stream,
        channel_visibility=channel_visibility,
        independent_of_chart_ui=independent_ui,
        lab_time_source_role=lab_role,
        upstream_archive=archive,
        layout_before=layout_before,
        layout_after=layout_after,
        comparison_config=comp_cfg,
    )


def _format_float(value: float | None, digits: int = 6) -> str:
    """将可选浮点值格式化为紧凑可读文本。"""
    if value is None:
        return "—"
    return f"{value:.{digits}g}"


def render_raw_verification_markdown(report: RawAcceptanceReport) -> str:
    """生成结构化中文 Markdown 差异与质量报告，显式区分软件验证与真机验收结论。"""
    profile = report.capture_profile
    build = profile.upstream_build
    cond = profile.sampling_conditions
    a1 = report.a1
    a2 = report.a2

    hw_exec_str = str(report.hardware_executed).lower()
    hw_ver_str = str(report.hardware_verified).lower()
    vis_list_str = ", ".join(a1.visible_channels) or "无"
    hid_list_str = ", ".join(a1.hidden_channels) or "无"
    a1_vis_ok = str(a1.visible_channels_updated).lower()
    a1_hid_ok = str(a1.hidden_channels_updated).lower()

    lines: list[str] = [
        f"# EmberProbe Lab 原始样本核对与质量报告（{report.ticket} / {report.issue}）",
        "",
        f"- **综合结论**：`{report.overall_status}`",
        f"- **证据来源**：`{report.evidence_origin}`",
        f"- **软件核对结果**：`{'passed' if report.software_verification_passed else 'failed'}`",
        f"- **硬件执行 / 真机验收**：`hardware_executed = {hw_exec_str}`、"
        f"`hardware_verified = {hw_ver_str}`",
        f"- **A1 / A2 硬件验收状态**：`A1={a1.hardware_status}`、`A2={a2.hardware_status}`",
        f"- **生成时间（UTC）**：`{report.created_at}`",
        "",
        "## 1. 硬件、固件、上游构建与采样条件",
        "",
        "| 项目 | 记录值 |",
        "| --- | --- |",
        f"| MCU | {profile.mcu or '未核实（无真实硬件）'} |",
        f"| 普通传感器 | {profile.sensor or '未核实（无真实硬件）'} |",
        f"| 调试探针 | {profile.probe or '未核实（无真实硬件）'} |",
        f"| 固件身份 | {profile.firmware or '未核实'} |",
        f"| 上游仓库与基线 | `{build.repo}` @ `{build.baseline_commit}` |",
        f"| 上游构建版本 | `{build.version_label}`"
        f"（补丁/提交：`{build.patch_or_commit or '无'}`） |",
        f"| 与正式版差异 | {build.diff_from_official_release or '未说明'} |",
        f"| 工况说明 | {cond.operating_condition or '未记录'} |",
        f"| 目标采样间隔 | {_format_float(cond.configured_interval_ms)} ms |",
        f"| 时钟来源 / 角色 / 单位 | `{cond.clock_source}` / "
        f"`{cond.time_source_role}` / `{cond.time_unit}` |",
        "",
        "## 2. A1 显示/隐藏通道持续更新与图表布局核验",
        "",
        f"- **独立于图表 UI**：`{str(a1.independent_of_chart_ui).lower()}`",
        f"- **图表布局保持不变**：`{str(a1.layout_diff.unchanged).lower()}`",
        f"- **已显示通道持续更新**：`{a1_vis_ok}`（{vis_list_str}）",
        f"- **隐藏通道持续更新**：`{a1_hid_ok}`（{hid_list_str}）",
        "",
        "| 通道 | 变量 | 图表显隐 | 总样本 | 有效样本 | 不同时间点 | 有效速率 (Hz) | 持续更新 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for cid, metric in a1.channel_metrics.items():
        vis_label = "显示" if metric.chart_visible else "隐藏"
        lines.append(
            f"| `{cid}` | `{metric.variable}` | {vis_label} | {metric.sample_count} | "
            f"{metric.valid_count} | {metric.distinct_timestamps} | "
            f"{_format_float(metric.effective_rate_hz, 4)} | "
            f"{'通过' if metric.updated_continuously else '未通过'} |"
        )

    a2_header = (
        "| 通道 | 归档列 | Lab/归档数 | 匹配数 | 同时间戳样本(Lab/归档) | "
        "最大时间差 | 最大值差 | 未解释丢样 | 断点保留 | 质量标记 | 结论 |"
    )
    lines.extend(
        [
            "",
            "## 3. A2 冻结共同区间逐通道原始点核对与质量报告",
            "",
            f"- **冻结快照 ID**：`{a2.frozen_snapshot_id}`",
            f"- **共同时间区间**：`{a2.common_time_range}`（单位 `{a2.lab_time_unit}`）",
            f"- **归档来源**：`{a2.archive_source_kind}`（`{a2.archive_source_ref}`）",
            f"- **时间来源一致**：`{str(a2.time_source_match).lower()}`"
            f"（声明精度 `{a2.declared_time_precision}`，有效容差 `{a2.effective_time_tol}`）",
            f"- **未解释丢样总数**：`{a2.total_unexplained_drops}`"
            f"（已解释边界丢样：`{a2.total_explained_drops}`）",
            f"- **未解释多出 / 值偏差 / 有效性偏差**：`{a2.total_unexplained_extras}` / "
            f"`{a2.total_value_mismatches}` / `{a2.total_validity_mismatches}`",
            f"- **同时间戳重复样本保留 / 时间精度 / 断点保留**："
            f"`{str(a2.all_same_timestamp_preserved).lower()}` / "
            f"`{str(a2.all_time_precision_passed).lower()}` / "
            f"`{str(a2.all_boundaries_preserved).lower()}`",
            f"- **综合质量标记**：`{', '.join(a2.quality_flags)}`",
            "",
            a2_header,
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | --- | --- | --- |",
        ]
    )
    for cid, res in a2.channel_results.items():
        col = f"`{res.archive_column}`" if res.archive_column else "缺失"
        lines.append(
            f"| `{cid}` | {col} | {res.lab_count}/{res.archive_count} | {res.matched_count} | "
            f"{res.same_timestamp_samples_lab}/{res.same_timestamp_samples_archive} | "
            f"{_format_float(res.max_abs_time_diff)} | {_format_float(res.max_abs_value_diff)} | "
            f"{res.unexplained_drop_count} | {'是' if res.boundary_check.preserved else '否'} | "
            f"`{','.join(res.quality_flags)}` | {'通过' if res.passed else '失败'} |"
        )

    all_discrepancies = [
        item for res in a2.channel_results.values() for item in res.discrepancies
    ]
    if all_discrepancies:
        lines.extend(["", "### 差异明细", ""])
        for item in all_discrepancies[:50]:
            tag = "已解释" if item.explained else "未解释"
            lines.append(
                f"- `[{tag}]` `{item.channel_id}` @ `t={item.timestamp}` (`{item.kind}`): "
                f"{item.explanation}"
            )

    if report.pending_real_hardware_items:
        lines.extend(["", "## 4. 未验证实机项（禁止以无硬件回环或夹具代替验收）", ""])
        for item in report.pending_real_hardware_items:
            lines.append(f"- {item}")

    return "\n".join(lines) + "\n"
