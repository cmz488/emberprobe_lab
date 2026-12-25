"""实际输入与测量输出校验、单位换算、时间对齐与降级诊断。"""

from __future__ import annotations

import bisect
import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import numpy as np

from emberlab.channels import ChannelDeclaration, ChannelMap
from emberlab.data import Channel, QualityFlag, SampleValue, Session
from emberlab.window import (
    ChannelSeries,
    Window,
    evaluate_series_coverage_and_quality,
    freeze_value,
    thaw_value,
)

AlignmentMethod = Literal["exact", "nearest", "linear"]
AnchorRole = Literal["output", "input"]
LoopMode = Literal["open_loop", "closed_loop", "unknown"]
IOStatus = Literal["ready", "degraded"]
DeclarationSource = Literal["channel_map_alias", "channel_map_variable", "window_metadata"]

VALID_ALIGNMENT_METHODS = frozenset({"exact", "nearest", "linear"})
VALID_ANCHORS = frozenset({"output", "input"})
VALID_LOOP_MODES = frozenset({"open_loop", "closed_loop", "unknown"})


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _readonly_array(data: object, dtype: object) -> np.ndarray:
    """构造不可写 NumPy 数组，保持校验结果深度只读。"""
    arr = np.asarray(data, dtype=dtype)
    arr.flags.writeable = False
    return arr


def _json_float_list(arr: np.ndarray) -> list[float | None]:
    """将浮点数组转为严格 JSON 兼容列表，NaN/Inf 映射为 None。"""
    result: list[float | None] = []
    for item in arr.tolist():
        val = float(item)
        result.append(val if math.isfinite(val) else None)
    return result


@dataclass(frozen=True)
class MissingInterval:
    """记录显式缺失、无效样本、时间戳缺口、断点或对齐失配区间。"""

    start_time: float | None
    end_time: float | None
    reason: str
    channel_ids: tuple[str, ...]
    missing_count_known: bool = False
    missing_count: int | None = None

    def __post_init__(self) -> None:
        """规整受影响通道序列为不可变元组。"""
        object.__setattr__(self, "channel_ids", tuple(self.channel_ids))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "start_time": self.start_time,
            "end_time": self.end_time,
            "reason": self.reason,
            "channel_ids": list(self.channel_ids),
            "missing_count_known": self.missing_count_known,
            "missing_count": self.missing_count,
        }


@dataclass(frozen=True)
class AlignmentReport:
    """记录跨通道时间对齐方式、参数及匹配/丢弃/插值统计。"""

    method: AlignmentMethod
    anchor_channel: str
    tolerance: float | None
    max_gap: float | None
    matched_count: int
    dropped_count: int
    interpolated_count: int

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "method": self.method,
            "anchor_channel": self.anchor_channel,
            "tolerance": self.tolerance,
            "max_gap": self.max_gap,
            "matched_count": self.matched_count,
            "dropped_count": self.dropped_count,
            "interpolated_count": self.interpolated_count,
        }


@dataclass(frozen=True)
class ValidatedSignal:
    """单个对齐并换算后的信号，保留无损原始值、来源时间戳、插值掩码及 TOML 声明快照。"""

    channel_id: str
    declaration: ChannelDeclaration
    declaration_source: DeclarationSource
    unit: str | None
    quantity: str | None
    raw_values: tuple[SampleValue | None, ...]
    physical_values: np.ndarray
    source_timestamps: np.ndarray
    interpolated_mask: np.ndarray
    valid_mask: np.ndarray

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "channel_id": self.channel_id,
            "declaration": self.declaration.to_dict(),
            "declaration_source": self.declaration_source,
            "unit": self.unit,
            "quantity": self.quantity,
            "raw_values": list(self.raw_values),
            "physical_values": _json_float_list(self.physical_values),
            "source_timestamps": _json_float_list(self.source_timestamps),
            "interpolated_mask": [bool(v) for v in self.interpolated_mask.tolist()],
            "valid_mask": [bool(v) for v in self.valid_mask.tolist()],
        }


@dataclass(frozen=True)
class IOValidationResult:
    """实际输入与测量输出的校验、换算、对齐与降级诊断结果。"""

    validation_id: str
    run_id: str
    experiment_name: str
    dataset_id: str | None
    source_ref: str
    session: Session
    window_snapshot_id: str
    channel_map_ref: str | None
    loop_mode: LoopMode
    operating_condition: Mapping[str, object]
    status: IOStatus
    plant_io_ready: bool
    degraded: bool
    reference_only: bool
    timestamps: np.ndarray
    output: ValidatedSignal
    actual_input: ValidatedSignal | None
    reference: ValidatedSignal | None
    alignment: AlignmentReport
    missing_intervals: tuple[MissingInterval, ...]
    quality_flags: tuple[QualityFlag, ...]
    degradation_reasons: tuple[str, ...]
    limitations: tuple[str, ...]
    created_at: str

    def __post_init__(self) -> None:
        """深度冻结工况映射与序列字段。"""
        object.__setattr__(
            self,
            "operating_condition",
            freeze_value(dict(self.operating_condition)),
        )
        object.__setattr__(self, "missing_intervals", tuple(self.missing_intervals))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "degradation_reasons", tuple(self.degradation_reasons))
        object.__setattr__(self, "limitations", tuple(self.limitations))

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、可 JSON 序列化的完整可追溯字典。"""
        return {
            "validation_id": self.validation_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session": self.session.to_dict(),
            "window_snapshot_id": self.window_snapshot_id,
            "channel_map_ref": self.channel_map_ref,
            "loop_mode": self.loop_mode,
            "operating_condition": thaw_value(self.operating_condition),
            "status": self.status,
            "plant_io_ready": self.plant_io_ready,
            "degraded": self.degraded,
            "reference_only": self.reference_only,
            "timestamps": _json_float_list(self.timestamps),
            "output": self.output.to_dict(),
            "actual_input": (
                self.actual_input.to_dict() if self.actual_input is not None else None
            ),
            "reference": self.reference.to_dict() if self.reference is not None else None,
            "alignment": self.alignment.to_dict(),
            "missing_intervals": [item.to_dict() for item in self.missing_intervals],
            "quality_flags": list(self.quality_flags),
            "degradation_reasons": list(self.degradation_reasons),
            "limitations": list(self.limitations),
            "created_at": self.created_at,
        }


def _resolve_declaration(
    channel: Channel,
    channel_map: ChannelMap | None,
) -> tuple[ChannelDeclaration, DeclarationSource]:
    """按别名优先、变量路径次之匹配 TOML 声明，别名命中但路径冲突时报错。"""
    if channel_map is not None:
        by_alias = channel_map.channels.get(channel.channel_id)
        if by_alias is not None:
            if by_alias.variable != channel.variable:
                raise ValueError(
                    f"通道 {channel.channel_id} 的变量路径与 TOML 声明冲突："
                    f"窗口为 {channel.variable}，TOML 为 {by_alias.variable}"
                )
            return (by_alias, "channel_map_alias")

        by_var = [
            decl for decl in channel_map.channels.values() if decl.variable == channel.variable
        ]
        if len(by_var) > 1:
            raise ValueError(
                f"变量路径 {channel.variable} 在 channels.toml 中存在多条匹配声明，"
                f"无法唯一绑定通道 {channel.channel_id}"
            )
        if len(by_var) == 1:
            return (by_var[0], "channel_map_variable")

    fallback = ChannelDeclaration(
        alias=channel.channel_id,
        variable=channel.variable,
        name=channel.name,
        quantity=channel.quantity,
        unit=channel.unit,
        scale=1.0,
        offset=0.0,
        confirmation_status="unconfirmed",
        role="unknown",
    )
    return (fallback, "window_metadata")


@dataclass(frozen=True)
class _ValidPoint:
    """单条已排序的有效样本点，携带所属连续段编号。"""

    timestamp: float
    raw_value: SampleValue
    segment_id: int


@dataclass(frozen=True)
class _AlignedPick:
    """对齐到单个基准时间戳后的采样或插值结果。"""

    raw_value: SampleValue | None
    physical_value: float
    source_timestamp: float
    interpolated: bool


def _validate_optional_non_negative(
    value: float | None,
    name: str,
    *,
    strictly_positive: bool = False,
) -> float | None:
    """校验可选数值参数为有限非负（或正）浮点数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    if strictly_positive and numeric <= 0.0:
        raise ValueError(f"{name} 必须为正数：{value}")
    if not strictly_positive and numeric < 0.0:
        raise ValueError(f"{name} 不能为负数：{value}")
    return numeric


def _build_segment_map(window: Window) -> tuple[dict[int, int], tuple[float, ...]]:
    """根据窗口断点构建 batch_seq 到连续段编号的映射及独立断点时间戳列表。"""
    discont_seqs = {
        b.batch_seq
        for b in window.boundaries
        if b.kind == "discontinuous" and b.batch_seq is not None
    }
    discont_ts = tuple(
        sorted(
            b.timestamp
            for b in window.boundaries
            if b.kind == "discontinuous" and b.batch_seq is None and b.timestamp is not None
        )
    )
    seq_to_seg: dict[int, int] = {}
    seg_id = 0
    for seq in window.batch_seqs:
        if seq in discont_seqs:
            seg_id += 1
        seq_to_seg[seq] = seg_id
    return (seq_to_seg, discont_ts)


def _crosses_discontinuity(
    t1: float,
    seg1: int,
    t2: float,
    seg2: int,
    discont_ts: tuple[float, ...],
) -> bool:
    """判断两个时间点之间是否跨越采样断点。"""
    if seg1 != seg2:
        return True
    low, high = (t1, t2) if t1 <= t2 else (t2, t1)
    return any(low < b_ts <= high for b_ts in discont_ts)


def _extract_valid_points(
    series: ChannelSeries,
    seq_to_seg: Mapping[int, int],
) -> tuple[list[_ValidPoint], list[float]]:
    """提取按时间排序的有效样本点，以及所有显式缺失/无效样本的时间戳列表。"""
    valid_np = series.to_numpy(valid_only=True)
    valid_ts = [float(ts) for ts in valid_np["timestamps"].tolist()]
    valid_seqs = [int(seq) for seq in valid_np["batch_seqs"].tolist()]
    valid_raw = list(series.valid_raw_values())

    points = [
        _ValidPoint(timestamp=ts, raw_value=val, segment_id=seq_to_seg.get(seq, 0))
        for ts, val, seq in zip(valid_ts, valid_raw, valid_seqs, strict=True)
    ]
    points.sort(key=lambda item: item.timestamp)

    all_np = series.to_numpy(valid_only=False)
    all_ts = all_np["timestamps"].tolist()
    valid_mask = all_np["valid"].tolist()
    missing_mask = all_np["missing"].tolist()
    bad_ts = sorted(
        float(ts)
        for ts, is_valid, is_missing in zip(all_ts, valid_mask, missing_mask, strict=True)
        if is_missing or not is_valid
    )
    return (points, bad_ts)


def _scale_raw_value(raw: SampleValue, declaration: ChannelDeclaration) -> float:
    """按物理换算公式 physical = raw * scale + offset 计算物理值。"""
    return float(raw) * declaration.scale + declaration.offset


def _pick_exact(
    target_ts: float,
    target_seg: int,
    points: Sequence[_ValidPoint],
    timestamps: Sequence[float],
    decl: ChannelDeclaration,
    discont_ts: tuple[float, ...],
) -> _AlignedPick | None:
    """精确匹配相同时间戳且同连续段的原始样本。"""
    idx = bisect.bisect_left(timestamps, target_ts)
    while idx < len(points) and points[idx].timestamp == target_ts:
        pt = points[idx]
        crossed = _crosses_discontinuity(
            target_ts, target_seg, pt.timestamp, pt.segment_id, discont_ts
        )
        if not crossed:
            return _AlignedPick(
                raw_value=pt.raw_value,
                physical_value=_scale_raw_value(pt.raw_value, decl),
                source_timestamp=pt.timestamp,
                interpolated=False,
            )
        idx += 1
    return None


def _pick_nearest(
    target_ts: float,
    target_seg: int,
    points: Sequence[_ValidPoint],
    timestamps: Sequence[float],
    decl: ChannelDeclaration,
    tolerance: float,
    discont_ts: tuple[float, ...],
) -> _AlignedPick | None:
    """在容差内选择不跨越断点的最近原始样本，保留其真实源时间戳与原值。"""
    pos = bisect.bisect_left(timestamps, target_ts)
    candidates: list[tuple[float, _ValidPoint]] = []
    for idx in (pos - 1, pos):
        if idx < 0 or idx >= len(points):
            continue
        pt = points[idx]
        diff = abs(pt.timestamp - target_ts)
        crossed = _crosses_discontinuity(
            target_ts, target_seg, pt.timestamp, pt.segment_id, discont_ts
        )
        if diff <= tolerance + 1e-12 and not crossed:
            candidates.append((diff, pt))
    if not candidates:
        return None
    _, best = min(candidates, key=lambda item: (item[0], item[1].timestamp))
    return _AlignedPick(
        raw_value=best.raw_value,
        physical_value=_scale_raw_value(best.raw_value, decl),
        source_timestamp=best.timestamp,
        interpolated=False,
    )


def _pick_linear(
    target_ts: float,
    target_seg: int,
    points: Sequence[_ValidPoint],
    timestamps: Sequence[float],
    bad_ts: Sequence[float],
    decl: ChannelDeclaration,
    max_gap: float | None,
    discont_ts: tuple[float, ...],
) -> _AlignedPick | None:
    """在相邻有效点间线性插值，命中原样则保留原值，绝不跨越断点或显式缺失点。"""
    exact = _pick_exact(target_ts, target_seg, points, timestamps, decl, discont_ts)
    if exact is not None:
        return exact

    pos = bisect.bisect_left(timestamps, target_ts)
    if pos <= 0 or pos >= len(points):
        return None
    left = points[pos - 1]
    right = points[pos]
    if left.timestamp >= right.timestamp:
        return None
    if max_gap is not None and (right.timestamp - left.timestamp) > max_gap + 1e-12:
        return None
    if _crosses_discontinuity(
        left.timestamp, left.segment_id, right.timestamp, right.segment_id, discont_ts
    ):
        return None
    if _crosses_discontinuity(
        target_ts, target_seg, left.timestamp, left.segment_id, discont_ts
    ):
        return None
    if any(left.timestamp < ts < right.timestamp for ts in bad_ts):
        return None

    ratio = (target_ts - left.timestamp) / (right.timestamp - left.timestamp)
    left_phys = _scale_raw_value(left.raw_value, decl)
    right_phys = _scale_raw_value(right.raw_value, decl)
    interp_phys = left_phys + ratio * (right_phys - left_phys)
    return _AlignedPick(
        raw_value=None,
        physical_value=interp_phys,
        source_timestamp=float("nan"),
        interpolated=True,
    )


def _align_row_for_anchor(
    *,
    anchor_pt: _ValidPoint,
    anchor_channel: str,
    extracted: Mapping[str, tuple[list[_ValidPoint], list[float], list[float]]],
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    method: AlignmentMethod,
    tolerance: float | None,
    max_gap: float | None,
    discont_ts: tuple[float, ...],
) -> tuple[dict[str, _AlignedPick], list[str]]:
    """为单个基准样本对齐所有通道，返回对齐结果与失配通道列表。"""
    row_picks: dict[str, _AlignedPick] = {}
    failed_cids: list[str] = []
    for cid, (pts, ts_list, bad_ts) in extracted.items():
        decl = declarations[cid][0]
        if cid == anchor_channel:
            row_picks[cid] = _AlignedPick(
                raw_value=anchor_pt.raw_value,
                physical_value=_scale_raw_value(anchor_pt.raw_value, decl),
                source_timestamp=anchor_pt.timestamp,
                interpolated=False,
            )
            continue
        pick = _select_pick(
            method=method,
            target_ts=anchor_pt.timestamp,
            target_seg=anchor_pt.segment_id,
            points=pts,
            timestamps=ts_list,
            bad_ts=bad_ts,
            decl=decl,
            tolerance=tolerance,
            max_gap=max_gap,
            discont_ts=discont_ts,
        )
        if pick is None:
            failed_cids.append(cid)
        else:
            row_picks[cid] = pick
    return (row_picks, failed_cids)


def _align_signals(
    *,
    series_by_id: Mapping[str, ChannelSeries],
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    anchor_channel: str,
    method: AlignmentMethod,
    tolerance: float | None,
    max_gap: float | None,
    seq_to_seg: Mapping[int, int],
    discont_ts: tuple[float, ...],
) -> tuple[np.ndarray, dict[str, ValidatedSignal], AlignmentReport, list[MissingInterval]]:
    """按指定方式将所有参与通道对齐到基准时间轴，并返回未匹配区间记录。"""
    extracted: dict[str, tuple[list[_ValidPoint], list[float], list[float]]] = {}
    for cid, series in series_by_id.items():
        pts, bad_ts = _extract_valid_points(series, seq_to_seg)
        extracted[cid] = (pts, [pt.timestamp for pt in pts], bad_ts)

    anchor_points = extracted[anchor_channel][0]
    aligned_ts: list[float] = []
    picks_by_cid: dict[str, list[_AlignedPick]] = {cid: [] for cid in series_by_id}
    unmatched_intervals: list[MissingInterval] = []
    interpolated_count = 0

    for anchor_pt in anchor_points:
        row_picks, failed_cids = _align_row_for_anchor(
            anchor_pt=anchor_pt,
            anchor_channel=anchor_channel,
            extracted=extracted,
            declarations=declarations,
            method=method,
            tolerance=tolerance,
            max_gap=max_gap,
            discont_ts=discont_ts,
        )
        if failed_cids:
            unmatched_intervals.append(
                MissingInterval(
                    start_time=anchor_pt.timestamp,
                    end_time=anchor_pt.timestamp,
                    reason="unmatched_alignment",
                    channel_ids=tuple(failed_cids),
                    missing_count_known=True,
                    missing_count=1,
                )
            )
            continue

        aligned_ts.append(anchor_pt.timestamp)
        for cid, pick in row_picks.items():
            picks_by_cid[cid].append(pick)
            interpolated_count += int(pick.interpolated)

    signals: dict[str, ValidatedSignal] = {}
    for cid, picks in picks_by_cid.items():
        decl, decl_src = declarations[cid]
        signals[cid] = ValidatedSignal(
            channel_id=cid,
            declaration=decl,
            declaration_source=decl_src,
            unit=decl.unit,
            quantity=decl.quantity,
            raw_values=tuple(p.raw_value for p in picks),
            physical_values=_readonly_array([p.physical_value for p in picks], np.float64),
            source_timestamps=_readonly_array([p.source_timestamp for p in picks], np.float64),
            interpolated_mask=_readonly_array([p.interpolated for p in picks], np.bool_),
            valid_mask=_readonly_array([True] * len(picks), np.bool_),
        )

    report = AlignmentReport(
        method=method,
        anchor_channel=anchor_channel,
        tolerance=tolerance,
        max_gap=max_gap,
        matched_count=len(aligned_ts),
        dropped_count=len(unmatched_intervals),
        interpolated_count=interpolated_count,
    )
    return (_readonly_array(aligned_ts, np.float64), signals, report, unmatched_intervals)


def _select_pick(
    *,
    method: AlignmentMethod,
    target_ts: float,
    target_seg: int,
    points: Sequence[_ValidPoint],
    timestamps: Sequence[float],
    bad_ts: Sequence[float],
    decl: ChannelDeclaration,
    tolerance: float | None,
    max_gap: float | None,
    discont_ts: tuple[float, ...],
) -> _AlignedPick | None:
    """按对齐策略分发单点匹配或线性插值。"""
    if method == "exact":
        return _pick_exact(target_ts, target_seg, points, timestamps, decl, discont_ts)
    if method == "nearest":
        assert tolerance is not None
        return _pick_nearest(
            target_ts, target_seg, points, timestamps, decl, tolerance, discont_ts
        )
    return _pick_linear(
        target_ts, target_seg, points, timestamps, bad_ts, decl, max_gap, discont_ts
    )


def _collect_channel_missing_intervals(
    cid: str,
    series: ChannelSeries,
    seq_to_seg: Mapping[int, int],
    discont_ts: tuple[float, ...],
) -> list[MissingInterval]:
    """收集单通道的显式缺失、无效样本以及按期望间隔推算的时间戳缺口。"""
    intervals: list[MissingInterval] = []
    data = series.to_numpy(valid_only=False)
    ts_list = [float(ts) for ts in data["timestamps"].tolist()]
    valid_list = data["valid"].tolist()
    missing_list = data["missing"].tolist()
    seq_list = [int(seq) for seq in data["batch_seqs"].tolist()]

    for ts, is_valid, is_missing in zip(ts_list, valid_list, missing_list, strict=True):
        if is_missing:
            intervals.append(
                MissingInterval(
                    start_time=ts,
                    end_time=ts,
                    reason="explicit_missing",
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=1,
                )
            )
        elif not is_valid:
            intervals.append(
                MissingInterval(
                    start_time=ts,
                    end_time=ts,
                    reason="invalid_sample",
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=1,
                )
            )

    interval = series.channel.expected_interval
    if interval is None or len(ts_list) < 2:
        return intervals

    ordered = sorted(
        zip(ts_list, [seq_to_seg.get(seq, 0) for seq in seq_list], strict=True),
        key=lambda item: item[0],
    )
    for (t_prev, seg_prev), (t_next, seg_next) in zip(ordered, ordered[1:], strict=False):
        if _crosses_discontinuity(t_prev, seg_prev, t_next, seg_next, discont_ts):
            continue
        delta = t_next - t_prev
        if delta <= interval * 1.5 + 1e-12:
            continue
        missing_slots = round(delta / interval) - 1
        if missing_slots >= 1:
            intervals.append(
                MissingInterval(
                    start_time=t_prev,
                    end_time=t_next,
                    reason="timestamp_gap",
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=missing_slots,
                )
            )
    return intervals


def _collect_all_missing_intervals(
    window: Window,
    series_by_id: Mapping[str, ChannelSeries],
    selected_ids: tuple[str, ...],
    unmatched_intervals: Sequence[MissingInterval],
    seq_to_seg: Mapping[int, int],
    discont_ts: tuple[float, ...],
) -> tuple[MissingInterval, ...]:
    """汇总各通道缺失/无效/时间戳缺口、窗口断点及对齐未匹配区间。"""
    intervals: list[MissingInterval] = []
    for cid in selected_ids:
        intervals.extend(
            _collect_channel_missing_intervals(cid, series_by_id[cid], seq_to_seg, discont_ts)
        )
    for boundary in window.boundaries:
        if boundary.kind == "discontinuous":
            intervals.append(
                MissingInterval(
                    start_time=boundary.timestamp,
                    end_time=boundary.timestamp,
                    reason="discontinuous",
                    channel_ids=selected_ids,
                    missing_count_known=False,
                    missing_count=None,
                )
            )
    intervals.extend(unmatched_intervals)
    intervals.sort(key=lambda item: (item.start_time is None, item.start_time or 0.0, item.reason))
    return tuple(intervals)


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复的字符串条目。"""
    if value not in items:
        items.append(value)


def _evaluate_input_binding(
    *,
    input_channel: str | None,
    reference: ValidatedSignal | None,
    signals: Mapping[str, ValidatedSignal],
    loop_mode: LoopMode,
    reasons: list[str],
    limitations: list[str],
) -> tuple[ValidatedSignal | None, ValidatedSignal | None, bool]:
    """区分对象实际输入与参考指令，拦截缺失输入或以参考指令冒充实际输入的情形。"""
    if input_channel is None and reference is None:
        _append_unique(reasons, "missing_actual_input")
        limitations.append(
            "缺少对象实际输入通道，已降级为仅测量输出模式，不可直接用于对象输入输出辨识。"
        )
        return (None, None, False)

    if input_channel is None and reference is not None:
        _append_unique(reasons, "missing_actual_input")
        _append_unique(reasons, "reference_only_input")
        limitations.append(
            f"未提供对象实际输入，仅有参考指令通道 {reference.channel_id}，"
            "不能将其冒充对象实际输入。"
        )
        if loop_mode == "closed_loop":
            limitations.append(
                "当前为闭环模式且仅有参考指令，闭环参考到输出的响应不等同于对象开环模型。"
            )
        return (None, reference, True)

    assert input_channel is not None
    candidate = signals[input_channel]
    if candidate.declaration.role != "reference_command":
        return (candidate, reference, False)

    resolved_ref = reference if reference is not None else candidate
    _append_unique(reasons, "reference_cannot_substitute_plant_input")
    _append_unique(reasons, "reference_only_input")
    _append_unique(reasons, "missing_actual_input")
    limitations.append(
        f"通道 {candidate.channel_id} 声明为参考指令（reference_command），"
        "已拒绝冒充对象实际输入。"
    )
    return (None, resolved_ref, True)


def _evaluate_io_readiness(
    *,
    output_signal: ValidatedSignal,
    input_channel: str | None,
    reference_channel: str | None,
    signals: Mapping[str, ValidatedSignal],
    loop_mode: LoopMode,
    align_report: AlignmentReport,
    has_discontinuity: bool,
) -> tuple[
    ValidatedSignal | None,
    ValidatedSignal | None,
    bool,
    IOStatus,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
]:
    """判定实际输入有效性、显式降级原因与限制说明，禁止参考指令冒充实际输入。"""
    reasons: list[str] = []
    limitations: list[str] = []
    initial_ref = signals[reference_channel] if reference_channel is not None else None
    actual_input, reference, reference_only = _evaluate_input_binding(
        input_channel=input_channel,
        reference=initial_ref,
        signals=signals,
        loop_mode=loop_mode,
        reasons=reasons,
        limitations=limitations,
    )

    active_signals = [
        sig for sig in (output_signal, actual_input, reference) if sig is not None
    ]
    for sig in active_signals:
        if sig.unit is None:
            _append_unique(reasons, "unknown_unit")
            limitations.append(
                f"通道 {sig.channel_id} 缺少已知单位（unit=None），未凭变量名推断物理量纲。"
            )
        if sig.declaration.confirmation_status != "confirmed":
            _append_unique(reasons, "unconfirmed_channel_declaration")
            limitations.append(
                f"通道 {sig.channel_id} 的映射确认状态为 "
                f"{sig.declaration.confirmation_status}（未确认），物理换算存在限制。"
            )

    if align_report.matched_count == 0:
        _append_unique(reasons, "insufficient_aligned_samples")
        limitations.append("对齐后有效样本数为 0，无法支持对象辨识。")

    if has_discontinuity:
        limitations.append(
            "窗口包含采样断点（discontinuous），已禁止跨断点插值并在 missing_intervals 中留痕。"
        )
    if align_report.dropped_count > 0:
        limitations.append(
            f"时间对齐（{align_report.method}）丢弃了 {align_report.dropped_count} 个未匹配基准点，"
            "详见 missing_intervals。"
        )
    if align_report.interpolated_count > 0:
        limitations.append(
            f"线性对齐生成了 {align_report.interpolated_count} 个插值点，"
            "已通过 interpolated_mask 与原始测量区分。"
        )

    degraded = bool(reasons)
    status: IOStatus = "degraded" if degraded else "ready"
    plant_io_ready = not degraded and actual_input is not None
    return (
        actual_input,
        reference,
        reference_only,
        status,
        plant_io_ready,
        degraded,
        tuple(reasons),
        tuple(limitations),
    )


def validate_window_io(
    *,
    run_id: str,
    experiment_name: str,
    window: Window,
    output_channel: str,
    input_channel: str | None = None,
    reference_channel: str | None = None,
    channel_map: ChannelMap | None = None,
    alignment: AlignmentMethod = "exact",
    anchor: AnchorRole = "output",
    tolerance: float | None = None,
    max_gap: float | None = None,
    loop_mode: LoopMode = "unknown",
    operating_condition: Mapping[str, object] | None = None,
) -> IOValidationResult:
    """在冻结窗口上校验输入输出通道、应用 TOML 换算、对齐时间轴并汇总质量限制。"""
    if alignment not in VALID_ALIGNMENT_METHODS:
        raise ValueError(f"不支持的对齐方式：{alignment}")
    if anchor not in VALID_ANCHORS:
        raise ValueError(f"不支持的对齐基准角色：{anchor}")
    if loop_mode not in VALID_LOOP_MODES:
        raise ValueError(f"不支持的回路模式：{loop_mode}")

    validated_tol = _validate_optional_non_negative(tolerance, "tolerance")
    validated_gap = _validate_optional_non_negative(max_gap, "max_gap", strictly_positive=True)
    if alignment == "nearest" and validated_tol is None:
        raise ValueError("使用 nearest 对齐时必须指定非负 tolerance")

    requested = [cid for cid in (output_channel, input_channel, reference_channel) if cid]
    missing_in_window = [cid for cid in requested if cid not in window.series]
    if missing_in_window:
        raise ValueError(f"冻结窗口不包含指定通道：{', '.join(missing_in_window)}")

    selected_ids = tuple(dict.fromkeys(requested))
    series_by_id = {cid: window.series[cid] for cid in selected_ids}
    declarations = {
        cid: _resolve_declaration(window.channels[cid], channel_map) for cid in selected_ids
    }

    anchor_channel = (
        input_channel if anchor == "input" and input_channel is not None else output_channel
    )
    seq_to_seg, discont_ts = _build_segment_map(window)
    timestamps, signals, align_report, unmatched_intervals = _align_signals(
        series_by_id=series_by_id,
        declarations=declarations,
        anchor_channel=anchor_channel,
        method=alignment,
        tolerance=validated_tol,
        max_gap=validated_gap,
        seq_to_seg=seq_to_seg,
        discont_ts=discont_ts,
    )
    missing_intervals = _collect_all_missing_intervals(
        window=window,
        series_by_id=series_by_id,
        selected_ids=selected_ids,
        unmatched_intervals=unmatched_intervals,
        seq_to_seg=seq_to_seg,
        discont_ts=discont_ts,
    )

    has_discontinuity = any(b.kind == "discontinuous" for b in window.boundaries)
    raw_start = window.selection.get("start_time")
    raw_end = window.selection.get("end_time")
    raw_last_n = window.selection.get("last_n")
    start_bound = raw_start if isinstance(raw_start, float) else None
    end_bound = raw_end if isinstance(raw_end, float) else None
    is_valid_last_n = isinstance(raw_last_n, int) and not isinstance(raw_last_n, bool)
    last_n = raw_last_n if is_valid_last_n else None
    _, _, _, base_flags = evaluate_series_coverage_and_quality(
        [series_by_id[cid] for cid in selected_ids],
        has_discontinuity=has_discontinuity,
        start_bound=start_bound,
        end_bound=end_bound,
        last_n=last_n,
    )
    flags = list(base_flags)
    if align_report.dropped_count > 0 and "missing" not in flags:
        if flags == ["valid"]:
            flags = []
        flags.append("missing")
    if align_report.matched_count == 0 and "insufficient" not in flags:
        if flags == ["valid"]:
            flags = []
        flags.append("insufficient")

    output_signal = signals[output_channel]
    (
        actual_input,
        reference,
        reference_only,
        status,
        plant_io_ready,
        degraded,
        degradation_reasons,
        limitations,
    ) = _evaluate_io_readiness(
        output_signal=output_signal,
        input_channel=input_channel,
        reference_channel=reference_channel,
        signals=signals,
        loop_mode=loop_mode,
        align_report=align_report,
        has_discontinuity=has_discontinuity,
    )

    return IOValidationResult(
        validation_id=f"io-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        dataset_id=window.dataset_id,
        source_ref=window.source_ref,
        session=window.session,
        window_snapshot_id=window.snapshot_id,
        channel_map_ref=channel_map.source_ref if channel_map is not None else None,
        loop_mode=loop_mode,
        operating_condition=operating_condition or {},
        status=status,
        plant_io_ready=plant_io_ready,
        degraded=degraded,
        reference_only=reference_only,
        timestamps=timestamps,
        output=output_signal,
        actual_input=actual_input,
        reference=reference,
        alignment=align_report,
        missing_intervals=missing_intervals,
        quality_flags=tuple(flags),
        degradation_reasons=degradation_reasons,
        limitations=limitations,
        created_at=_utc_now_iso(),
    )
