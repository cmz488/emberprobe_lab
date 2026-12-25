"""实际输入与测量输出校验、单位换算、时间对齐与降级诊断。"""

from __future__ import annotations

import bisect
import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

import numpy as np

from emberlab.channels import ChannelDeclaration, ChannelMap
from emberlab.data import Channel, QualityFlag, SampleValue, Session, SessionBoundary
from emberlab.window import (
    ChannelSeries,
    Window,
    evaluate_series_coverage_and_quality,
    freeze_value,
    merge_quality_flags,
    sampling_grid_bounds,
    thaw_value,
)

IO_VALIDATION_METHOD = "io_validation"
IO_VALIDATION_ALGORITHM_VERSION = "0.1.0"
CLOSED_LOOP_REFERENCE_ONLY_LIMITATION = (
    "当前为闭环模式且仅有参考指令，闭环参考到输出的响应不等同于对象开环模型。"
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


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复的字符串条目。"""
    if value not in items:
        items.append(value)


def _validate_json_value(value: object, path: str) -> object:
    """校验工况值树仅含 JSON 兼容标量与容器，防止不可序列化或可变对象渗入。"""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} 包含非有限浮点值：{value}")
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_validate_json_value(item, f"{path}[{idx}]") for idx, item in enumerate(value))
    if isinstance(value, Mapping):
        return _validate_json_mapping(value, path)
    raise ValueError(f"{path} 包含非 JSON 兼容类型：{type(value).__name__}")


def _validate_json_mapping(mapping: Mapping[str, object], path: str) -> dict[str, object]:
    """校验字典键为非空字符串且值满足 JSON 兼容约束。"""
    checked: dict[str, object] = {}
    for key, val in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{path} 的键必须为非空字符串：{key!r}")
        checked[key] = _validate_json_value(val, f"{path}.{key}")
    return checked


def _validate_operating_condition(raw: object) -> Mapping[str, object]:
    """校验并深度冻结 operating_condition 映射。"""
    if raw is None:
        return freeze_value({})  # type: ignore[return-value]
    if not isinstance(raw, Mapping):
        raise ValueError(f"operating_condition 必须为映射类型：{type(raw).__name__}")
    validated = _validate_json_mapping(raw, "operating_condition")
    return freeze_value(validated)  # type: ignore[return-value]


@dataclass(frozen=True)
class MissingInterval:
    """记录显式缺失、无效样本、时间戳缺口、断点、对齐失配、行丢弃或歧义区间。"""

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
    """记录跨通道时间对齐方式、有效参数与丢弃/插值统计。

    dropped_count 口径为未保留到对齐输出的主通道有效观测与因主行丢弃损失的观测总数；
    dropped_row_count 为丢失的基准行数；interpolated_count 为主通道（output/actual_input）
    插值点数；auxiliary_unmatched_count / auxiliary_interpolated_count 单独统计辅助参考通道。
    """

    method: AlignmentMethod
    anchor_channel: str
    tolerance: float | None
    max_gap: float | None
    matched_count: int
    dropped_count: int
    interpolated_count: int
    dropped_row_count: int = 0
    auxiliary_unmatched_count: int = 0
    auxiliary_interpolated_count: int = 0

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "method": self.method,
            "anchor_channel": self.anchor_channel,
            "tolerance": self.tolerance,
            "max_gap": self.max_gap,
            "matched_count": self.matched_count,
            "dropped_count": self.dropped_count,
            "dropped_row_count": self.dropped_row_count,
            "auxiliary_unmatched_count": self.auxiliary_unmatched_count,
            "interpolated_count": self.interpolated_count,
            "auxiliary_interpolated_count": self.auxiliary_interpolated_count,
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
    """实际输入与测量输出的校验、换算、对齐与降级诊断结果。

    valid_fraction 表示窗口主通道的原始观测有效率；physical_valid_fraction 表示对齐并
    完成物理换算后的主通道物理值可用率（反映换算溢出后的可用比例）。
    """

    validation_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    dataset_id: str | None
    source_ref: str
    session: Session
    window_snapshot_id: str
    window_selection: Mapping[str, object]
    window_time_range: tuple[float, float] | None
    boundaries: tuple[SessionBoundary, ...]
    channel_definitions: Mapping[str, Channel]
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
    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    quality_flags: tuple[QualityFlag, ...]
    degradation_reasons: tuple[str, ...]
    limitations: tuple[str, ...]
    created_at: str
    physical_valid_fraction: float | None = None

    def __post_init__(self) -> None:
        """深度冻结工况、窗口选择、通道定义与序列字段。"""
        object.__setattr__(
            self,
            "operating_condition",
            _validate_operating_condition(self.operating_condition),
        )
        object.__setattr__(
            self,
            "window_selection",
            freeze_value(dict(self.window_selection)),
        )
        object.__setattr__(
            self,
            "channel_definitions",
            MappingProxyType(dict(self.channel_definitions)),
        )
        object.__setattr__(self, "boundaries", tuple(self.boundaries))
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
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session": self.session.to_dict(),
            "window_snapshot_id": self.window_snapshot_id,
            "window_selection": thaw_value(self.window_selection),
            "window_time_range": (
                list(self.window_time_range) if self.window_time_range is not None else None
            ),
            "boundaries": [b.to_dict() for b in self.boundaries],
            "channel_definitions": {
                cid: ch.to_dict() for cid, ch in self.channel_definitions.items()
            },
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
            "valid_fraction": self.valid_fraction,
            "physical_valid_fraction": self.physical_valid_fraction,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "degradation_reasons": list(self.degradation_reasons),
            "limitations": list(self.limitations),
            "created_at": self.created_at,
        }


def _validate_channel_arg(value: object, name: str, *, required: bool) -> str | None:
    """校验通道参数为非空字符串或 None，避免空串或非字符串逃逸到下游索引。"""
    if value is None:
        if required:
            raise ValueError(f"{name} 必须为非空字符串")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须为非空字符串：{value!r}")
    return value.strip()


def _validate_optional_non_negative(
    value: float | None,
    name: str,
    *,
    strictly_positive: bool = False,
) -> float | None:
    """校验可选数值参数为有限非负（或正）浮点数，捕获超大整数溢出。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 超出有限浮点范围：{value}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    if strictly_positive and numeric <= 0.0:
        raise ValueError(f"{name} 必须为正数：{value}")
    if not strictly_positive and numeric < 0.0:
        raise ValueError(f"{name} 不能为负数：{value}")
    return numeric


def _fallback_declaration(channel: Channel) -> ChannelDeclaration:
    """无 TOML 声明匹配时由窗口元数据构造未确认的默认声明。"""
    return ChannelDeclaration(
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


def _resolve_declaration(
    channel: Channel,
    channel_map: ChannelMap | None,
) -> tuple[ChannelDeclaration, DeclarationSource]:
    """按别名优先、变量路径次之匹配 TOML 声明，别名命中但路径冲突时报错。"""
    if channel_map is None:
        return (_fallback_declaration(channel), "window_metadata")

    by_alias = channel_map.channels.get(channel.channel_id)
    if by_alias is not None:
        if by_alias.variable != channel.variable:
            raise ValueError(
                f"通道 {channel.channel_id} 的变量路径与 TOML 声明冲突："
                f"窗口为 {channel.variable}，TOML 为 {by_alias.variable}"
            )
        return (by_alias, "channel_map_alias")

    by_var = [decl for decl in channel_map.channels.values() if decl.variable == channel.variable]
    if len(by_var) > 1:
        raise ValueError(
            f"变量路径 {channel.variable} 在 channels.toml 中存在多条匹配声明，"
            f"无法唯一绑定通道 {channel.channel_id}"
        )
    if len(by_var) == 1:
        return (by_var[0], "channel_map_variable")
    return (_fallback_declaration(channel), "window_metadata")


def _resolve_effective_unit_quantity(
    channel: Channel,
    decl: ChannelDeclaration,
) -> tuple[str | None, str | None]:
    """TOML 声明省略 unit/quantity 时从窗口 Channel 回填，保持两条路径一致。"""
    effective_unit = decl.unit if decl.unit is not None else channel.unit
    effective_quantity = decl.quantity if decl.quantity is not None else channel.quantity
    return (effective_unit, effective_quantity)


def _check_metadata_conflict(
    channel: Channel,
    decl: ChannelDeclaration,
    decl_src: DeclarationSource,
    reasons: list[str],
    limitations: list[str],
    *,
    degrade: bool = True,
) -> None:
    """核对 TOML 声明与窗口通道的 unit/quantity 是否冲突，按主/辅角色决定是否降级。"""
    if decl_src == "window_metadata":
        return
    if channel.unit is not None and decl.unit is not None and channel.unit != decl.unit:
        if degrade:
            _append_unique(reasons, "channel_metadata_conflict")
        limitations.append(
            f"通道 {channel.channel_id} 单位冲突：窗口为 {channel.unit}，TOML 声明为 {decl.unit}。"
        )
    if (
        channel.quantity is not None
        and decl.quantity is not None
        and channel.quantity != decl.quantity
    ):
        if degrade:
            _append_unique(reasons, "channel_metadata_conflict")
        limitations.append(
            f"通道 {channel.channel_id} 量纲冲突："
            f"窗口为 {channel.quantity}，TOML 声明为 {decl.quantity}。"
        )


@dataclass(frozen=True)
class _SegmentContext:
    """封装窗口连续段编号、首末段范围、乱序标记、会话级断点时间戳与不可定位断点标记。"""

    seq_to_seg: Mapping[int, int]
    session_discont_ts: tuple[float, ...]
    has_discontinuity: bool
    unlocated_discontinuity: bool
    window_first_seg: int
    window_last_seg: int
    out_of_order_batches: bool = False


@dataclass(frozen=True)
class _ScopedInterval:
    """带连续段作用域与端点缺失标记的内部区间包装，用于按段精确去重。"""

    interval: MissingInterval
    segment_id: int | None = None
    start_is_missing: bool = False
    end_is_missing: bool = False


@dataclass(frozen=True)
class _ValidPoint:
    """单条按时间与到达顺序排列的有效样本点，记录所属段号与同时间戳序号。"""

    timestamp: float
    raw_value: SampleValue
    segment_id: int
    batch_seq: int
    point_idx: int
    occ_idx: int


@dataclass(frozen=True)
class _AlignedPick:
    """对齐到单个基准时间戳后的采样或插值结果及消费的源点索引。"""

    raw_value: SampleValue | None
    physical_value: float
    source_timestamp: float
    interpolated: bool
    valid: bool = True
    scaling_overflow: bool = False
    used_indices: tuple[int, ...] = ()


@dataclass(frozen=True)
class _ChannelPoints:
    """缓存单通道有效样本、时间戳索引与按段隔离的显式缺失/无效时间戳。"""

    points: list[_ValidPoint]
    timestamps: list[float]
    by_seg_ts: Mapping[tuple[int, float], list[_ValidPoint]]
    bad_ts_by_seg: Mapping[int, list[float]]


def _build_segment_context(window: Window) -> _SegmentContext:
    """按 batch_seq 升序与已知断点序号划分连续段，支持指向缺失批次的显式会话断点。"""
    discont_boundaries = [b for b in window.boundaries if b.kind == "discontinuous"]
    has_discontinuity = bool(discont_boundaries)
    discont_seqs = {b.batch_seq for b in discont_boundaries if b.batch_seq is not None}

    raw_timeline = window.spanned_batch_seqs if window.spanned_batch_seqs else window.batch_seqs
    out_of_order = any(
        prev > nxt for prev, nxt in zip(raw_timeline, raw_timeline[1:], strict=False)
    )
    ordered_seqs = sorted(set(raw_timeline) | set(window.batch_seqs))
    min_seq = ordered_seqs[0] if ordered_seqs else None
    max_seq = ordered_seqs[-1] if ordered_seqs else None

    located_discont_seqs = sorted(
        seq
        for seq in discont_seqs
        if min_seq is not None and max_seq is not None and min_seq <= seq <= max_seq
    )
    seq_to_seg = {
        seq: bisect.bisect_right(located_discont_seqs, seq) for seq in ordered_seqs
    }
    located_discont_set = set(located_discont_seqs)

    # 已通过逻辑序号范围定位的断点不进入全局时间屏障，避免时钟重置时阻塞其他段。
    session_discont_ts = tuple(
        sorted(
            b.timestamp
            for b in discont_boundaries
            if b.timestamp is not None
            and (b.batch_seq is None or b.batch_seq not in located_discont_set)
        )
    )
    unlocated = any(
        b.timestamp is None and (b.batch_seq is None or b.batch_seq not in located_discont_set)
        for b in discont_boundaries
    )
    seg_values = tuple(seq_to_seg.values())
    window_first_seg = min(seg_values) if seg_values else 0
    window_last_seg = max(seg_values) if seg_values else 0
    return _SegmentContext(
        seq_to_seg=seq_to_seg,
        session_discont_ts=session_discont_ts,
        has_discontinuity=has_discontinuity,
        unlocated_discontinuity=unlocated,
        window_first_seg=window_first_seg,
        window_last_seg=window_last_seg,
        out_of_order_batches=out_of_order,
    )


def _crosses_discontinuity(
    t1: float,
    seg1: int,
    t2: float,
    seg2: int,
    session_discont_ts: tuple[float, ...],
) -> bool:
    """判断两个时间点之间是否跨越采样断点。"""
    if seg1 != seg2:
        return True
    low, high = (t1, t2) if t1 <= t2 else (t2, t1)
    return any(low < b_ts <= high for b_ts in session_discont_ts)


def _extract_channel_points(
    series: ChannelSeries,
    seq_to_seg: Mapping[int, int],
) -> _ChannelPoints:
    """提取按时间与到达顺序稳定排序的有效样本，并按段隔离显式缺失/无效时间戳。"""
    valid_np = series.to_numpy(valid_only=True)
    valid_ts = [float(ts) for ts in valid_np["timestamps"].tolist()]
    valid_seqs = [int(seq) for seq in valid_np["batch_seqs"].tolist()]
    valid_raw = list(series.valid_raw_values())

    staged = [
        (ts, idx, val, seq_to_seg.get(seq, 0), seq)
        for idx, (ts, val, seq) in enumerate(
            zip(valid_ts, valid_raw, valid_seqs, strict=True)
        )
    ]
    staged.sort(key=lambda item: (item[0], item[1]))

    points: list[_ValidPoint] = []
    by_seg_ts: dict[tuple[int, float], list[_ValidPoint]] = {}
    for point_idx, (ts, _orig_idx, val, seg_id, batch_seq) in enumerate(staged):
        group = by_seg_ts.setdefault((seg_id, ts), [])
        pt = _ValidPoint(
            timestamp=ts,
            raw_value=val,
            segment_id=seg_id,
            batch_seq=batch_seq,
            point_idx=point_idx,
            occ_idx=len(group),
        )
        group.append(pt)
        points.append(pt)

    all_np = series.to_numpy(valid_only=False)
    bad_ts_by_seg: dict[int, list[float]] = {}
    for ts, is_valid, is_missing, seq in zip(
        all_np["timestamps"].tolist(),
        all_np["valid"].tolist(),
        all_np["missing"].tolist(),
        all_np["batch_seqs"].tolist(),
        strict=True,
    ):
        if is_missing or not is_valid:
            seg = seq_to_seg.get(int(seq), 0)
            bad_ts_by_seg.setdefault(seg, []).append(float(ts))
    for seg_list in bad_ts_by_seg.values():
        seg_list.sort()

    return _ChannelPoints(
        points=points,
        timestamps=[pt.timestamp for pt in points],
        by_seg_ts=by_seg_ts,
        bad_ts_by_seg=bad_ts_by_seg,
    )


def _try_scale_raw_value(raw: SampleValue, declaration: ChannelDeclaration) -> tuple[float, bool]:
    """按 physical = raw * scale + offset 换算，超大整数溢出时返回 (nan, False)。"""
    try:
        numeric = float(raw) * declaration.scale + declaration.offset
    except OverflowError:
        return (float("nan"), False)
    if not math.isfinite(numeric):
        return (float("nan"), False)
    return (numeric, True)


def _make_direct_pick(pt: _ValidPoint, decl: ChannelDeclaration) -> _AlignedPick:
    """将原始样本点换算为 _AlignedPick，溢出时保留原值并标记 valid=False。"""
    phys, ok = _try_scale_raw_value(pt.raw_value, decl)
    return _AlignedPick(
        raw_value=pt.raw_value,
        physical_value=phys,
        source_timestamp=pt.timestamp,
        interpolated=False,
        valid=ok,
        scaling_overflow=not ok,
        used_indices=(pt.point_idx,),
    )


def _pick_exact(
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
    decl: ChannelDeclaration,
    seg_ctx: _SegmentContext,
) -> tuple[_AlignedPick | None, str]:
    """在完整等时间戳组内按段号与出现序号配对，不静默复用首条。"""
    group = ch_pts.by_seg_ts.get((anchor_pt.segment_id, anchor_pt.timestamp), ())
    if not group or anchor_pt.occ_idx >= len(group):
        return (None, "unmatched_alignment")
    pt = group[anchor_pt.occ_idx]
    if seg_ctx.unlocated_discontinuity and pt.batch_seq != anchor_pt.batch_seq:
        return (None, "unmatched_alignment")
    return (_make_direct_pick(pt, decl), "")


def _collect_nearest_candidates(
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
    tolerance: float,
    seg_ctx: _SegmentContext,
) -> list[_ValidPoint]:
    """扫描容差窗口内所有同连续段且不跨越断点的候选点。"""
    lo = bisect.bisect_left(ch_pts.timestamps, anchor_pt.timestamp - tolerance - 1e-12)
    hi = bisect.bisect_right(ch_pts.timestamps, anchor_pt.timestamp + tolerance + 1e-12)
    eligible: list[_ValidPoint] = []
    for pt in ch_pts.points[lo:hi]:
        if abs(pt.timestamp - anchor_pt.timestamp) > tolerance + 1e-12:
            continue
        if _crosses_discontinuity(
            anchor_pt.timestamp,
            anchor_pt.segment_id,
            pt.timestamp,
            pt.segment_id,
            seg_ctx.session_discont_ts,
        ):
            continue
        eligible.append(pt)
    return eligible


def _pick_nearest(
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
    decl: ChannelDeclaration,
    tolerance: float,
    seg_ctx: _SegmentContext,
) -> tuple[_AlignedPick | None, str]:
    """检查完整等时间戳组与容差内全部候选，处理等距歧义与跨段重复时间戳。"""
    if seg_ctx.unlocated_discontinuity:
        return _pick_exact(anchor_pt, ch_pts, decl, seg_ctx)

    exact_group = ch_pts.by_seg_ts.get((anchor_pt.segment_id, anchor_pt.timestamp), ())
    if exact_group:
        if anchor_pt.occ_idx < len(exact_group):
            return (_make_direct_pick(exact_group[anchor_pt.occ_idx], decl), "")
        return (None, "unmatched_alignment")

    eligible = _collect_nearest_candidates(anchor_pt, ch_pts, tolerance, seg_ctx)
    if not eligible:
        return (None, "unmatched_alignment")

    min_diff = min(abs(pt.timestamp - anchor_pt.timestamp) for pt in eligible)
    best = [
        pt
        for pt in eligible
        if abs(abs(pt.timestamp - anchor_pt.timestamp) - min_diff) <= 1e-12
    ]
    if len({pt.timestamp for pt in best}) > 1:
        return (None, "ambiguous_alignment")
    if anchor_pt.occ_idx >= len(best):
        return (None, "unmatched_alignment")
    return (_make_direct_pick(best[anchor_pt.occ_idx], decl), "")


def _find_segment_brackets(
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
) -> tuple[list[_ValidPoint], list[_ValidPoint]]:
    """在同连续段内寻找严格包围 target_ts 的左右最近等时间戳组。"""
    lo = bisect.bisect_left(ch_pts.timestamps, anchor_pt.timestamp)
    hi = bisect.bisect_right(ch_pts.timestamps, anchor_pt.timestamp)

    left_ts: float | None = None
    for idx in range(lo - 1, -1, -1):
        pt = ch_pts.points[idx]
        if pt.segment_id == anchor_pt.segment_id:
            left_ts = pt.timestamp
            break

    right_ts: float | None = None
    for idx in range(hi, len(ch_pts.points)):
        pt = ch_pts.points[idx]
        if pt.segment_id == anchor_pt.segment_id:
            right_ts = pt.timestamp
            break

    left_group = (
        list(ch_pts.by_seg_ts.get((anchor_pt.segment_id, left_ts), ()))
        if left_ts is not None
        else []
    )
    right_group = (
        list(ch_pts.by_seg_ts.get((anchor_pt.segment_id, right_ts), ()))
        if right_ts is not None
        else []
    )
    return (left_group, right_group)


def _unique_scaled_group_value(
    group: Sequence[_ValidPoint],
    decl: ChannelDeclaration,
) -> tuple[float | None, str]:
    """校验等时间戳端点组的换算值唯一且有限，返回 (物理值, 失败原因)。"""
    values: set[float] = set()
    for pt in group:
        phys, ok = _try_scale_raw_value(pt.raw_value, decl)
        if not ok:
            return (None, "scaling_overflow")
        values.add(phys)
    if len(values) > 1:
        return (None, "ambiguous_alignment")
    return (next(iter(values)), "")


def _pick_linear(
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
    decl: ChannelDeclaration,
    max_gap: float | None,
    seg_ctx: _SegmentContext,
) -> tuple[_AlignedPick | None, str]:
    """优先同段等时间戳配对；插值时严格校验按段隔离的断点、显式缺失与端点唯一性。"""
    exact_group = ch_pts.by_seg_ts.get((anchor_pt.segment_id, anchor_pt.timestamp), ())
    if exact_group:
        return _pick_exact(anchor_pt, ch_pts, decl, seg_ctx)
    if seg_ctx.unlocated_discontinuity:
        return (None, "unmatched_alignment")

    left_group, right_group = _find_segment_brackets(anchor_pt, ch_pts)
    if not left_group or not right_group:
        return (None, "unmatched_alignment")

    left_ts = left_group[0].timestamp
    right_ts = right_group[0].timestamp
    if max_gap is not None and (right_ts - left_ts) > max_gap + 1e-12:
        return (None, "unmatched_alignment")
    if _crosses_discontinuity(
        left_ts, anchor_pt.segment_id, right_ts, anchor_pt.segment_id, seg_ctx.session_discont_ts
    ):
        return (None, "unmatched_alignment")
    seg_bad_ts = ch_pts.bad_ts_by_seg.get(anchor_pt.segment_id, ())
    if any(left_ts < ts < right_ts for ts in seg_bad_ts):
        return (None, "unmatched_alignment")

    left_phys, left_err = _unique_scaled_group_value(left_group, decl)
    right_phys, right_err = _unique_scaled_group_value(right_group, decl)
    if left_phys is None or right_phys is None:
        return (None, left_err or right_err)

    span = right_ts - left_ts
    if not math.isfinite(span) or span <= 0.0:
        return (None, "scaling_overflow")
    ratio = (anchor_pt.timestamp - left_ts) / span
    if not math.isfinite(ratio):
        return (None, "scaling_overflow")
    # 使用凸组合避免异号大数直接相减导致中间差值溢出。
    interp_phys = (
        left_phys
        if left_phys == right_phys
        else (1.0 - ratio) * left_phys + ratio * right_phys
    )
    if not math.isfinite(interp_phys):
        return (None, "scaling_overflow")
    used = tuple(pt.point_idx for pt in (*left_group, *right_group))
    return (
        _AlignedPick(
            raw_value=None,
            physical_value=interp_phys,
            source_timestamp=float("nan"),
            interpolated=True,
            valid=True,
            used_indices=used,
        ),
        "",
    )


def _select_pick(
    *,
    method: AlignmentMethod,
    anchor_pt: _ValidPoint,
    ch_pts: _ChannelPoints,
    decl: ChannelDeclaration,
    tolerance: float | None,
    max_gap: float | None,
    seg_ctx: _SegmentContext,
) -> tuple[_AlignedPick | None, str]:
    """按对齐方式分发单点匹配或线性插值。"""
    if method == "exact":
        return _pick_exact(anchor_pt, ch_pts, decl, seg_ctx)
    if method == "nearest":
        assert tolerance is not None
        return _pick_nearest(anchor_pt, ch_pts, decl, tolerance, seg_ctx)
    return _pick_linear(anchor_pt, ch_pts, decl, max_gap, seg_ctx)


def _align_primary_row(
    *,
    anchor_pt: _ValidPoint,
    anchor_channel: str,
    primary_cids: tuple[str, ...],
    extracted: Mapping[str, _ChannelPoints],
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    method: AlignmentMethod,
    tolerance: float | None,
    max_gap: float | None,
    seg_ctx: _SegmentContext,
) -> tuple[dict[str, _AlignedPick], list[tuple[str, str]]]:
    """为单个基准样本对齐主通道集合（output/actual_input），返回匹配与逐通道失败列表。"""
    row_picks: dict[str, _AlignedPick] = {}
    failures: list[tuple[str, str]] = []
    for cid in primary_cids:
        decl = declarations[cid][0]
        if cid == anchor_channel:
            row_picks[cid] = _make_direct_pick(anchor_pt, decl)
            continue
        pick, reason = _select_pick(
            method=method,
            anchor_pt=anchor_pt,
            ch_pts=extracted[cid],
            decl=decl,
            tolerance=tolerance,
            max_gap=max_gap,
            seg_ctx=seg_ctx,
        )
        if pick is None:
            failures.append((cid, reason))
            continue
        row_picks[cid] = pick
    return (row_picks, failures)


def _record_dropped_row(
    *,
    anchor_pt: _ValidPoint,
    row_picks: Mapping[str, _AlignedPick],
    failures: Sequence[tuple[str, str]],
    auxiliary_ref_cid: str | None,
    extracted: Mapping[str, _ChannelPoints],
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    method: AlignmentMethod,
    tolerance: float | None,
    max_gap: float | None,
    seg_ctx: _SegmentContext,
    consumed_by_cid: Mapping[str, set[int]],
    lookup_failures: list[_ScopedInterval],
    row_dropped_intervals: list[MissingInterval],
) -> int:
    """记录被丢弃主行的失败主通道（带段作用域）及同批损失的已匹配观测。"""
    ts = anchor_pt.timestamp
    for cid, reason in failures:
        lookup_failures.append(
            _ScopedInterval(
                interval=MissingInterval(
                    start_time=ts,
                    end_time=ts,
                    reason=reason,
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=1,
                ),
                segment_id=anchor_pt.segment_id,
            )
        )

    dropped_obs = 0
    for cid, pick in row_picks.items():
        consumed_by_cid[cid].update(pick.used_indices)
        row_dropped_intervals.append(
            MissingInterval(
                start_time=ts,
                end_time=ts,
                reason="row_dropped",
                channel_ids=(cid,),
                missing_count_known=True,
                missing_count=1,
            )
        )
        dropped_obs += 1

    if auxiliary_ref_cid is None:
        return dropped_obs

    ref_pick, _ = _select_pick(
        method=method,
        anchor_pt=anchor_pt,
        ch_pts=extracted[auxiliary_ref_cid],
        decl=declarations[auxiliary_ref_cid][0],
        tolerance=tolerance,
        max_gap=max_gap,
        seg_ctx=seg_ctx,
    )
    if ref_pick is not None and not ref_pick.interpolated:
        consumed_by_cid[auxiliary_ref_cid].update(ref_pick.used_indices)
        row_dropped_intervals.append(
            MissingInterval(
                start_time=ts,
                end_time=ts,
                reason="row_dropped",
                channel_ids=(auxiliary_ref_cid,),
                missing_count_known=True,
                missing_count=1,
            )
        )
        dropped_obs += 1
    return dropped_obs


def _collect_unconsumed_non_anchor(
    anchor_channel: str,
    primary_cids: tuple[str, ...],
    auxiliary_ref_cid: str | None,
    extracted: Mapping[str, _ChannelPoints],
    consumed_by_cid: Mapping[str, set[int]],
) -> tuple[list[MissingInterval], int]:
    """区分主通道未消费有效样本与辅助参考通道额外样本，避免后者污染主数据丢失口径。"""
    primary_unconsumed: list[MissingInterval] = []
    for cid in primary_cids:
        if cid == anchor_channel:
            continue
        used = consumed_by_cid[cid]
        for pt in extracted[cid].points:
            if pt.point_idx in used:
                continue
            primary_unconsumed.append(
                MissingInterval(
                    start_time=pt.timestamp,
                    end_time=pt.timestamp,
                    reason="unmatched_alignment",
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=1,
                )
            )

    aux_extra_count = 0
    if auxiliary_ref_cid is not None and auxiliary_ref_cid != anchor_channel:
        used_ref = consumed_by_cid[auxiliary_ref_cid]
        aux_extra_count = sum(
            1 for pt in extracted[auxiliary_ref_cid].points if pt.point_idx not in used_ref
        )
    return (primary_unconsumed, aux_extra_count)


@dataclass(frozen=True)
class _AlignmentBundle:
    """封装对齐结果、丢弃统计、按段查找失败/保留区间及主/辅换算溢出标记。"""

    timestamps: np.ndarray
    signals: Mapping[str, ValidatedSignal]
    report: AlignmentReport
    lookup_failures: list[_ScopedInterval]
    primary_lookup_failure_count: int
    preserved_intervals: list[MissingInterval]
    has_primary_overflow: bool
    has_auxiliary_overflow: bool


def _align_signals(
    *,
    window_channels: Mapping[str, Channel],
    series_by_id: Mapping[str, ChannelSeries],
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    primary_cids: tuple[str, ...],
    auxiliary_ref_cid: str | None,
    anchor_channel: str,
    method: AlignmentMethod,
    tolerance: float | None,
    max_gap: float | None,
    seg_ctx: _SegmentContext,
) -> _AlignmentBundle:
    """仅按主通道决定保留行，参考通道作为可选辅助对齐，溢出与插值分别统计。"""
    all_cids = tuple(
        dict.fromkeys((*primary_cids, *((auxiliary_ref_cid,) if auxiliary_ref_cid else ())))
    )
    extracted = {
        cid: _extract_channel_points(series_by_id[cid], seg_ctx.seq_to_seg) for cid in all_cids
    }
    anchor_points = extracted[anchor_channel].points
    aligned_ts: list[float] = []
    picks_by_cid: dict[str, list[_AlignedPick]] = {cid: [] for cid in all_cids}
    consumed_by_cid: dict[str, set[int]] = {cid: set() for cid in all_cids}
    lookup_failures: list[_ScopedInterval] = []
    primary_lookup_failure_count = 0
    row_dropped_intervals: list[MissingInterval] = []
    dropped_obs_count = 0
    dropped_row_count = 0
    primary_interpolated_count = 0
    auxiliary_interpolated_count = 0
    has_primary_overflow = False
    has_auxiliary_overflow = False

    for anchor_pt in anchor_points:
        row_picks, failures = _align_primary_row(
            anchor_pt=anchor_pt,
            anchor_channel=anchor_channel,
            primary_cids=primary_cids,
            extracted=extracted,
            declarations=declarations,
            method=method,
            tolerance=tolerance,
            max_gap=max_gap,
            seg_ctx=seg_ctx,
        )
        if failures:
            has_primary_overflow = has_primary_overflow or any(
                r == "scaling_overflow" for _, r in failures
            )
            primary_lookup_failure_count += len(failures)
            dropped_row_count += 1
            dropped_obs_count += _record_dropped_row(
                anchor_pt=anchor_pt,
                row_picks=row_picks,
                failures=failures,
                auxiliary_ref_cid=auxiliary_ref_cid,
                extracted=extracted,
                declarations=declarations,
                method=method,
                tolerance=tolerance,
                max_gap=max_gap,
                seg_ctx=seg_ctx,
                consumed_by_cid=consumed_by_cid,
                lookup_failures=lookup_failures,
                row_dropped_intervals=row_dropped_intervals,
            )
            continue

        aligned_ts.append(anchor_pt.timestamp)
        for cid, pick in row_picks.items():
            picks_by_cid[cid].append(pick)
            consumed_by_cid[cid].update(pick.used_indices)
            primary_interpolated_count += int(pick.interpolated)
            has_primary_overflow = has_primary_overflow or pick.scaling_overflow

        if auxiliary_ref_cid is None:
            continue
        ref_pick, ref_err = _select_pick(
            method=method,
            anchor_pt=anchor_pt,
            ch_pts=extracted[auxiliary_ref_cid],
            decl=declarations[auxiliary_ref_cid][0],
            tolerance=tolerance,
            max_gap=max_gap,
            seg_ctx=seg_ctx,
        )
        if ref_pick is not None:
            picks_by_cid[auxiliary_ref_cid].append(ref_pick)
            consumed_by_cid[auxiliary_ref_cid].update(ref_pick.used_indices)
            auxiliary_interpolated_count += int(ref_pick.interpolated)
            has_auxiliary_overflow = has_auxiliary_overflow or ref_pick.scaling_overflow
            continue
        has_auxiliary_overflow = has_auxiliary_overflow or ref_err == "scaling_overflow"
        picks_by_cid[auxiliary_ref_cid].append(
            _AlignedPick(
                raw_value=None,
                physical_value=float("nan"),
                source_timestamp=float("nan"),
                interpolated=False,
                valid=False,
            )
        )
        lookup_failures.append(
            _ScopedInterval(
                interval=MissingInterval(
                    start_time=anchor_pt.timestamp,
                    end_time=anchor_pt.timestamp,
                    reason=ref_err,
                    channel_ids=(auxiliary_ref_cid,),
                    missing_count_known=True,
                    missing_count=1,
                ),
                segment_id=anchor_pt.segment_id,
            )
        )

    primary_unconsumed, aux_extra_count = _collect_unconsumed_non_anchor(
        anchor_channel, primary_cids, auxiliary_ref_cid, extracted, consumed_by_cid
    )
    dropped_obs_count += len(primary_unconsumed)

    signals: dict[str, ValidatedSignal] = {}
    for cid, picks in picks_by_cid.items():
        decl, decl_src = declarations[cid]
        eff_unit, eff_qty = _resolve_effective_unit_quantity(window_channels[cid], decl)
        signals[cid] = ValidatedSignal(
            channel_id=cid,
            declaration=decl,
            declaration_source=decl_src,
            unit=eff_unit,
            quantity=eff_qty,
            raw_values=tuple(p.raw_value for p in picks),
            physical_values=_readonly_array([p.physical_value for p in picks], np.float64),
            source_timestamps=_readonly_array([p.source_timestamp for p in picks], np.float64),
            interpolated_mask=_readonly_array([p.interpolated for p in picks], np.bool_),
            valid_mask=_readonly_array([p.valid for p in picks], np.bool_),
        )

    report = AlignmentReport(
        method=method,
        anchor_channel=anchor_channel,
        tolerance=tolerance if method == "nearest" else None,
        max_gap=max_gap if method == "linear" else None,
        matched_count=len(aligned_ts),
        dropped_count=dropped_obs_count,
        interpolated_count=primary_interpolated_count,
        dropped_row_count=dropped_row_count,
        auxiliary_unmatched_count=aux_extra_count,
        auxiliary_interpolated_count=auxiliary_interpolated_count,
    )
    return _AlignmentBundle(
        timestamps=_readonly_array(aligned_ts, np.float64),
        signals=signals,
        report=report,
        lookup_failures=lookup_failures,
        primary_lookup_failure_count=primary_lookup_failure_count,
        preserved_intervals=[*row_dropped_intervals, *primary_unconsumed],
        has_primary_overflow=has_primary_overflow,
        has_auxiliary_overflow=has_auxiliary_overflow,
    )


def _grid_missing_intervals(
    cid: str,
    series: ChannelSeries,
    ts_list: Sequence[float],
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
    segment_id: int,
) -> list[_ScopedInterval]:
    """按窗口期望采样网格计算首/中/尾部未记录缺口，标记端点是否为缺失槽位。"""
    grid = sampling_grid_bounds(series, start_bound, end_bound, last_n)
    if grid is None:
        return []
    origin, k_min, k_max, _expected = grid
    interval = series.channel.expected_interval
    assert interval is not None

    slot_min_ts: dict[int, float] = {}
    slot_max_ts: dict[int, float] = {}
    for ts in ts_list:
        k = round((ts - origin) / interval)
        if k < k_min or k > k_max:
            continue
        slot_min_ts[k] = min(ts, slot_min_ts[k]) if k in slot_min_ts else ts
        slot_max_ts[k] = max(ts, slot_max_ts[k]) if k in slot_max_ts else ts

    gaps: list[_ScopedInterval] = []
    run_start: int | None = None
    for k in range(k_min, k_max + 2):
        present = k <= k_max and k in slot_min_ts
        if not present and k <= k_max:
            run_start = k if run_start is None else run_start
            continue
        if run_start is None:
            continue
        run_end = k - 1
        has_left_obs = (run_start - 1) in slot_max_ts
        has_right_obs = (run_end + 1) in slot_min_ts
        g_start = slot_max_ts[run_start - 1] if has_left_obs else origin + run_start * interval
        g_end = slot_min_ts[run_end + 1] if has_right_obs else origin + run_end * interval
        gaps.append(
            _ScopedInterval(
                interval=MissingInterval(
                    start_time=g_start,
                    end_time=g_end,
                    reason="timestamp_gap",
                    channel_ids=(cid,),
                    missing_count_known=True,
                    missing_count=run_end - run_start + 1,
                ),
                segment_id=segment_id,
                start_is_missing=not has_left_obs,
                end_is_missing=not has_right_obs,
            )
        )
        run_start = None
    return gaps


def _segment_leading_gap(
    cid: str,
    seg_id: int,
    first_ts: float,
    interval: float,
    observed_since: float | None,
    start_bound: float | None,
    session_discont_ts: tuple[float, ...],
) -> _ScopedInterval | None:
    """按网格相位计算窗口首段的前导缺口，跨会话级断点时抑制。"""
    if start_bound is None and observed_since is None:
        return None
    eff_start = (
        max(start_bound, observed_since)
        if start_bound is not None and observed_since is not None
        else (start_bound if start_bound is not None else observed_since)
    )
    assert eff_start is not None
    if first_ts <= eff_start:
        return None
    # 与 sampling_grid_bounds 对齐：未声明 observed_since 时以首样本时间为网格相位原点。
    origin = observed_since if observed_since is not None else first_ts
    tol = interval * 1e-6 + 1e-12
    k_min = math.ceil((eff_start - origin - tol) / interval)
    if observed_since is not None:
        k_min = max(0, k_min)
    k_first = round((first_ts - origin) / interval)
    missing_slots = k_first - k_min
    if missing_slots < 1:
        return None
    g_start = origin + k_min * interval
    if _crosses_discontinuity(g_start, seg_id, first_ts, seg_id, session_discont_ts):
        return None
    return _ScopedInterval(
        interval=MissingInterval(
            start_time=g_start,
            end_time=first_ts,
            reason="timestamp_gap",
            channel_ids=(cid,),
            missing_count_known=True,
            missing_count=missing_slots,
        ),
        segment_id=seg_id,
        start_is_missing=True,
        end_is_missing=False,
    )


def _segment_trailing_gap(
    cid: str,
    seg_id: int,
    first_ts_in_seg: float,
    last_ts: float,
    interval: float,
    observed_since: float | None,
    end_bound: float | None,
    session_discont_ts: tuple[float, ...],
) -> _ScopedInterval | None:
    """按网格相位计算窗口末段的尾部缺口，跨会话级断点时抑制。"""
    if end_bound is None or end_bound <= last_ts:
        return None
    origin = observed_since if observed_since is not None else first_ts_in_seg
    tol = interval * 1e-6 + 1e-12
    k_last = round((last_ts - origin) / interval)
    k_max = math.floor((end_bound - origin + tol) / interval)
    missing_slots = k_max - k_last
    if missing_slots < 1:
        return None
    g_end = origin + k_max * interval
    if _crosses_discontinuity(last_ts, seg_id, g_end, seg_id, session_discont_ts):
        return None
    return _ScopedInterval(
        interval=MissingInterval(
            start_time=last_ts,
            end_time=g_end,
            reason="timestamp_gap",
            channel_ids=(cid,),
            missing_count_known=True,
            missing_count=missing_slots,
        ),
        segment_id=seg_id,
        start_is_missing=False,
        end_is_missing=True,
    )


def _segment_edge_gaps(
    cid: str,
    interval: float,
    observed_since: float | None,
    ts_by_seg: Mapping[int, list[float]],
    seg_ctx: _SegmentContext,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> list[_ScopedInterval]:
    """仅在 last_n 为空且通道首/末段对齐窗口首/末段时计算首尾边界缺口，绝不跨断点。"""
    if not ts_by_seg or last_n is not None:
        return []
    gaps: list[_ScopedInterval] = []

    first_seg = min(ts_by_seg.keys())
    if first_seg == seg_ctx.window_first_seg:
        lead_gap = _segment_leading_gap(
            cid,
            first_seg,
            ts_by_seg[first_seg][0],
            interval,
            observed_since,
            start_bound,
            seg_ctx.session_discont_ts,
        )
        if lead_gap is not None:
            gaps.append(lead_gap)

    last_seg = max(ts_by_seg.keys())
    if last_seg == seg_ctx.window_last_seg:
        tail_gap = _segment_trailing_gap(
            cid,
            last_seg,
            ts_by_seg[last_seg][0],
            ts_by_seg[last_seg][-1],
            interval,
            observed_since,
            end_bound,
            seg_ctx.session_discont_ts,
        )
        if tail_gap is not None:
            gaps.append(tail_gap)
    return gaps


def _interior_gaps_for_segment(
    cid: str,
    seg_id: int,
    seg_ts: Sequence[float],
    interval: float,
    session_discont_ts: tuple[float, ...],
) -> list[_ScopedInterval]:
    """在单个连续段的已排序时间戳内推算段内相邻缺口（两端点均为已观测样本）。"""
    gaps: list[_ScopedInterval] = []
    for t_prev, t_next in zip(seg_ts, seg_ts[1:], strict=False):
        if _crosses_discontinuity(t_prev, seg_id, t_next, seg_id, session_discont_ts):
            continue
        delta = t_next - t_prev
        if delta <= interval * 1.5 + 1e-12:
            continue
        missing_slots = round(delta / interval) - 1
        if missing_slots >= 1:
            gaps.append(
                _ScopedInterval(
                    interval=MissingInterval(
                        start_time=t_prev,
                        end_time=t_next,
                        reason="timestamp_gap",
                        channel_ids=(cid,),
                        missing_count_known=True,
                        missing_count=missing_slots,
                    ),
                    segment_id=seg_id,
                    start_is_missing=False,
                    end_is_missing=False,
                )
            )
    return gaps


def _segment_interior_gaps(
    cid: str,
    series: ChannelSeries,
    ts_list: Sequence[float],
    seq_list: Sequence[int],
    seg_ctx: _SegmentContext,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> list[_ScopedInterval]:
    """存在已知断点时先按段分组再段内排序推算缺口，并按对称窗口首末段守卫补边界缺口。"""
    interval = series.channel.expected_interval
    if interval is None or seg_ctx.unlocated_discontinuity or not ts_list:
        return []

    ts_by_seg: dict[int, list[float]] = {}
    for ts, seq in zip(ts_list, seq_list, strict=True):
        seg = seg_ctx.seq_to_seg.get(seq, 0)
        ts_by_seg.setdefault(seg, []).append(ts)

    gaps: list[_ScopedInterval] = []
    for seg_id in sorted(ts_by_seg.keys()):
        seg_ts = sorted(ts_by_seg[seg_id])
        ts_by_seg[seg_id] = seg_ts
        gaps.extend(
            _interior_gaps_for_segment(
                cid, seg_id, seg_ts, interval, seg_ctx.session_discont_ts
            )
        )

    gaps.extend(
        _segment_edge_gaps(
            cid,
            interval,
            series.channel.observed_since,
            ts_by_seg,
            seg_ctx,
            start_bound,
            end_bound,
            last_n,
        )
    )
    return gaps


def _collect_channel_missing_intervals(
    cid: str,
    series: ChannelSeries,
    seg_ctx: _SegmentContext,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> list[_ScopedInterval]:
    """收集单通道带段作用域的显式缺失、无效样本以及时间戳缺口。"""
    intervals: list[_ScopedInterval] = []
    data = series.to_numpy(valid_only=False)
    ts_list = [float(ts) for ts in data["timestamps"].tolist()]
    valid_list = data["valid"].tolist()
    missing_list = data["missing"].tolist()
    seq_list = [int(seq) for seq in data["batch_seqs"].tolist()]

    for ts, is_valid, is_missing, seq in zip(
        ts_list, valid_list, missing_list, seq_list, strict=True
    ):
        seg = seg_ctx.seq_to_seg.get(seq, 0)
        if is_missing:
            intervals.append(
                _ScopedInterval(
                    interval=MissingInterval(
                        start_time=ts,
                        end_time=ts,
                        reason="explicit_missing",
                        channel_ids=(cid,),
                        missing_count_known=True,
                        missing_count=1,
                    ),
                    segment_id=seg,
                )
            )
        elif not is_valid:
            intervals.append(
                _ScopedInterval(
                    interval=MissingInterval(
                        start_time=ts,
                        end_time=ts,
                        reason="invalid_sample",
                        channel_ids=(cid,),
                        missing_count_known=True,
                        missing_count=1,
                    ),
                    segment_id=seg,
                )
            )

    if series.channel.expected_interval is None:
        return intervals
    if not seg_ctx.has_discontinuity:
        intervals.extend(
            _grid_missing_intervals(
                cid, series, ts_list, start_bound, end_bound, last_n, seg_ctx.window_first_seg
            )
        )
        return intervals
    intervals.extend(
        _segment_interior_gaps(
            cid, series, ts_list, seq_list, seg_ctx, start_bound, end_bound, last_n
        )
    )
    return intervals


def _timestamp_in_gap_missing_span(ts: float, existing: _ScopedInterval) -> bool:
    """判断时间戳是否落在缺口的缺失区间内，避免把已观测端点误判为缺口覆盖。"""
    start = existing.interval.start_time
    end = existing.interval.end_time
    if start is None or end is None:
        return False
    after_start = ts >= start - 1e-12 if existing.start_is_missing else ts > start + 1e-12
    before_end = ts <= end + 1e-12 if existing.end_is_missing else ts < end - 1e-12
    return after_start and before_end


def _is_covered_by_channel_gap(
    scoped_item: _ScopedInterval,
    channel_intervals: Sequence[_ScopedInterval],
) -> bool:
    """按连续段作用域判断查找失败是否已被同段缺失/无效/缺口覆盖，不跨段吞掉本段失配。"""
    item = scoped_item.interval
    if item.reason != "unmatched_alignment" or len(item.channel_ids) != 1:
        return False
    if item.start_time is None:
        return False
    cid = item.channel_ids[0]
    ts = item.start_time
    for existing in channel_intervals:
        if existing.segment_id != scoped_item.segment_id:
            continue
        if existing.interval.channel_ids != (cid,) or existing.interval.start_time is None:
            continue
        is_point_match = (
            existing.interval.reason in ("explicit_missing", "invalid_sample")
            and abs(existing.interval.start_time - ts) <= 1e-12
        )
        is_gap_match = (
            existing.interval.reason == "timestamp_gap"
            and _timestamp_in_gap_missing_span(ts, existing)
        )
        if is_point_match or is_gap_match:
            return True
    return False


def _collect_all_missing_intervals(
    window: Window,
    series_by_id: Mapping[str, ChannelSeries],
    selected_ids: tuple[str, ...],
    lookup_failures: Sequence[_ScopedInterval],
    preserved_intervals: Sequence[MissingInterval],
    seg_ctx: _SegmentContext,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> tuple[MissingInterval, ...]:
    """汇总各参与通道缺失/无效/缺口、窗口断点、行丢弃及按段去重后的对齐未匹配区间。"""
    channel_intervals: list[_ScopedInterval] = []
    for cid in selected_ids:
        channel_intervals.extend(
            _collect_channel_missing_intervals(
                cid, series_by_id[cid], seg_ctx, start_bound, end_bound, last_n
            )
        )

    intervals = [item.interval for item in channel_intervals]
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
    for scoped in lookup_failures:
        if not _is_covered_by_channel_gap(scoped, channel_intervals):
            intervals.append(scoped.interval)
    intervals.extend(preserved_intervals)
    intervals.sort(
        key=lambda item: (
            item.start_time is None,
            item.start_time or 0.0,
            item.reason,
            item.channel_ids,
        )
    )
    return tuple(intervals)


@dataclass(frozen=True)
class _RoleBinding:
    """通道角色白名单校验后的有效绑定结果，区分主对齐通道与可选参考通道。"""

    output_cid: str
    actual_input_cid: str | None
    reference_cid: str | None
    reference_only: bool
    primary_cids: tuple[str, ...]
    align_cids: tuple[str, ...]
    anchor_channel: str


def _bind_channel_roles(
    *,
    output_cid: str,
    input_cid: str | None,
    ref_cid: str | None,
    anchor: AnchorRole,
    loop_mode: LoopMode,
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    reasons: list[str],
    limitations: list[str],
) -> _RoleBinding:
    """在对齐前对输入、输出与参考通道做正向角色白名单校验并剔除被拒绝通道。"""
    output_decl = declarations[output_cid][0]
    if output_decl.role != "measured_output":
        _append_unique(reasons, "invalid_output_role")
        limitations.append(
            f"输出通道 {output_cid} 声明角色为 {output_decl.role}（需为 measured_output），"
            "不能确认其为对象测量输出。"
        )

    effective_ref_cid: str | None = None
    if ref_cid is not None:
        ref_decl = declarations[ref_cid][0]
        if ref_decl.role == "reference_command":
            effective_ref_cid = ref_cid
        else:
            _append_unique(reasons, "invalid_reference_role")
            limitations.append(
                f"参考通道 {ref_cid} 声明角色为 {ref_decl.role}（需为 reference_command），"
                "已拒绝作为参考指令参与对齐。"
            )

    actual_input_cid, reference_only = _bind_input_role(
        input_cid=input_cid,
        effective_ref_cid=effective_ref_cid,
        loop_mode=loop_mode,
        declarations=declarations,
        reasons=reasons,
        limitations=limitations,
    )

    anchor_channel = output_cid
    if anchor == "input":
        if actual_input_cid is not None:
            anchor_channel = actual_input_cid
        else:
            _append_unique(reasons, "anchor_fallback_to_output")
            limitations.append(
                "指定 anchor='input' 但输入通道未通过角色校验，已回退至输出通道作为对齐基准。"
            )

    primary_cids = tuple(
        dict.fromkeys(cid for cid in (output_cid, actual_input_cid) if cid is not None)
    )
    align_cids = tuple(
        dict.fromkeys(cid for cid in (*primary_cids, effective_ref_cid) if cid is not None)
    )
    return _RoleBinding(
        output_cid=output_cid,
        actual_input_cid=actual_input_cid,
        reference_cid=effective_ref_cid,
        reference_only=reference_only,
        primary_cids=primary_cids,
        align_cids=align_cids,
        anchor_channel=anchor_channel,
    )


def _bind_input_role(
    *,
    input_cid: str | None,
    effective_ref_cid: str | None,
    loop_mode: LoopMode,
    declarations: Mapping[str, tuple[ChannelDeclaration, DeclarationSource]],
    reasons: list[str],
    limitations: list[str],
) -> tuple[str | None, bool]:
    """校验对象实际输入白名单（仅 plant_input），拦截缺失、参考指令或非对象输入角色。"""
    if input_cid is None and effective_ref_cid is None:
        _append_unique(reasons, "missing_actual_input")
        limitations.append(
            "缺少对象实际输入通道，已降级为仅测量输出模式，不可直接用于对象输入输出辨识。"
        )
        return (None, False)

    if input_cid is None and effective_ref_cid is not None:
        _append_unique(reasons, "missing_actual_input")
        _append_unique(reasons, "reference_only_input")
        limitations.append(
            f"未提供对象实际输入，仅有参考指令通道 {effective_ref_cid}，不能将其冒充对象实际输入。"
        )
        if loop_mode == "closed_loop":
            limitations.append(CLOSED_LOOP_REFERENCE_ONLY_LIMITATION)
        return (None, True)

    assert input_cid is not None
    input_decl = declarations[input_cid][0]
    if input_decl.role == "plant_input":
        return (input_cid, False)

    if input_decl.role == "reference_command":
        _append_unique(reasons, "reference_cannot_substitute_plant_input")
        _append_unique(reasons, "reference_only_input")
        _append_unique(reasons, "missing_actual_input")
        limitations.append(
            f"通道 {input_cid} 声明为参考指令（reference_command），"
            "已拒绝冒充对象实际输入并从输入对齐中剔除。"
        )
        if loop_mode == "closed_loop":
            limitations.append(CLOSED_LOOP_REFERENCE_ONLY_LIMITATION)
        return (None, True)

    _append_unique(reasons, "invalid_input_role")
    _append_unique(reasons, "missing_actual_input")
    limitations.append(
        f"输入通道 {input_cid} 声明角色为 {input_decl.role}（需为 plant_input），"
        "已拒绝作为对象实际输入并从对齐中剔除。"
    )
    if effective_ref_cid is None:
        return (None, False)
    _append_unique(reasons, "reference_only_input")
    limitations.append(
        f"输入通道被拒绝后仅剩参考指令通道 {effective_ref_cid}，不能将其冒充对象实际输入。"
    )
    if loop_mode == "closed_loop":
        limitations.append(CLOSED_LOOP_REFERENCE_ONLY_LIMITATION)
    return (None, True)


def _extract_window_bounds(window: Window) -> tuple[float | None, float | None, int | None]:
    """从窗口 selection 元数据读取起止时间边界与 last_n。"""
    raw_start = window.selection.get("start_time")
    raw_end = window.selection.get("end_time")
    raw_last_n = window.selection.get("last_n")
    start_bound = raw_start if isinstance(raw_start, float) else None
    end_bound = raw_end if isinstance(raw_end, float) else None
    is_valid_last_n = isinstance(raw_last_n, int) and not isinstance(raw_last_n, bool)
    last_n = raw_last_n if is_valid_last_n else None
    return (start_bound, end_bound, last_n)


def _append_reference_metadata_limitations(
    reference_signal: ValidatedSignal | None,
    *,
    seen_cids: set[str],
    reference_only: bool,
    reasons: list[str],
    limitations: list[str],
) -> None:
    """记录参考通道的单位与确认状态诊断，仅在存在实际输入时按辅助通道提示不阻断就绪。"""
    if reference_signal is None or reference_signal.channel_id in seen_cids:
        return
    cid = reference_signal.channel_id
    if reference_signal.unit is None:
        if reference_only:
            _append_unique(reasons, "unknown_unit")
            limitations.append(f"参考通道 {cid} 缺少已知单位（unit=None），未凭变量名推断量纲。")
        else:
            limitations.append(
                f"辅助参考通道 {cid} 缺少已知单位（unit=None），未阻断主输入输出就绪判定。"
            )
    if reference_signal.declaration.confirmation_status != "confirmed":
        status_label = reference_signal.declaration.confirmation_status
        if reference_only:
            _append_unique(reasons, "unconfirmed_channel_declaration")
            limitations.append(
                f"参考通道 {cid} 的映射确认状态为 {status_label}（未确认），物理换算存在限制。"
            )
        else:
            limitations.append(
                f"辅助参考通道 {cid} 的映射确认状态为 {status_label}（未确认），"
                "未阻断主输入输出就绪判定。"
            )


def _append_signal_and_quality_limitations(
    *,
    primary_signals: Sequence[ValidatedSignal],
    reference_signal: ValidatedSignal | None,
    reference_only: bool,
    loop_mode: LoopMode,
    alignment: AlignmentMethod,
    raw_tolerance: float | None,
    raw_max_gap: float | None,
    seg_ctx: _SegmentContext,
    align_report: AlignmentReport,
    has_primary_overflow: bool,
    has_auxiliary_overflow: bool,
    valid_fraction: float | None,
    physical_valid_fraction: float | None,
    coverage: float | None,
    coverage_computable: bool,
    reasons: list[str],
    limitations: list[str],
) -> None:
    """汇总主/辅通道单位、确认状态、回路、断点、乱序、样本量、溢出与插值提示。"""
    seen_cids: set[str] = set()
    for sig in primary_signals:
        if sig.channel_id in seen_cids:
            continue
        seen_cids.add(sig.channel_id)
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

    _append_reference_metadata_limitations(
        reference_signal,
        seen_cids=seen_cids,
        reference_only=reference_only,
        reasons=reasons,
        limitations=limitations,
    )

    if loop_mode == "unknown":
        _append_unique(reasons, "unknown_loop_mode")
        limitations.append("未核对开环或闭环条件（loop_mode='unknown'），无法直接进入对象辨识。")
    if seg_ctx.has_discontinuity:
        _append_unique(reasons, "discontinuous_window")
        limitations.append(
            "窗口包含采样断点（discontinuous），已禁止跨断点插值与跨段匹配，覆盖率不可计算。"
        )
    if seg_ctx.unlocated_discontinuity:
        _append_unique(reasons, "unlocated_discontinuity")
        limitations.append("存在无法定位批次或时间戳的采样断点，已保守禁止跨点匹配与插值。")
    if seg_ctx.out_of_order_batches:
        limitations.append("批次按乱序到达，已按 batch_seq 升序划分连续段以隔离断点前后样本。")
    if has_primary_overflow:
        _append_unique(reasons, "scaling_overflow")
        physical_valid_fraction_text = (
            f"{physical_valid_fraction:.3f}" if physical_valid_fraction is not None else "未知"
        )
        limitations.append(
            "主通道部分原始样本换算超出有限浮点范围，已保留原值并在物理值中标为无效"
            f"（对齐后物理值有效率 {physical_valid_fraction_text}，quality_flags 已标记 invalid）。"
        )
    if has_auxiliary_overflow and reference_signal is not None:
        if reference_only:
            _append_unique(reasons, "scaling_overflow")
            limitations.append(
                f"仅参考输入模式下，参考通道 {reference_signal.channel_id} 存在换算溢出，"
                "已保留原值并在物理值中标为无效。"
            )
        else:
            limitations.append(
                f"辅助参考通道 {reference_signal.channel_id} 存在换算溢出，已在参考信号 "
                "valid_mask 中标为无效，未阻断主输入输出就绪判定。"
            )
    if align_report.matched_count < 2:
        _append_unique(reasons, "insufficient_aligned_samples")
        limitations.append(
            f"对齐后有效样本数仅为 {align_report.matched_count}（少于 2 条），无法支持动态辨识。"
        )
    if alignment != "nearest" and raw_tolerance is not None:
        limitations.append(f"对齐方式 {alignment} 不使用 tolerance 参数，已在报告中忽略。")
    if alignment != "linear" and raw_max_gap is not None:
        limitations.append(f"对齐方式 {alignment} 不使用 max_gap 参数，已在报告中忽略。")
    any_interp = (
        align_report.interpolated_count > 0 or align_report.auxiliary_interpolated_count > 0
    )
    if alignment == "linear" and raw_max_gap is None and any_interp:
        limitations.append("线性对齐未指定 max_gap 上限，仅受采样断点与显式缺失/无效样本隔离。")
    if not coverage_computable and not seg_ctx.has_discontinuity:
        limitations.append("部分主通道未声明期望采样间隔，无法计算主数据网格覆盖率与未记录缺口。")
    if valid_fraction is not None and valid_fraction < 1.0:
        limitations.append(f"主通道原始观测有效率为 {valid_fraction:.3f}，下游辨识须核对质量阈值。")
    if coverage is not None and coverage < 1.0:
        limitations.append(f"主通道网格采样覆盖率为 {coverage:.3f}，下游辨识须核对缺失影响。")
    if align_report.dropped_count > 0:
        limitations.append(
            f"时间对齐（{align_report.method}）丢失 {align_report.dropped_count} 条有效观测"
            f"（丢弃基准行 {align_report.dropped_row_count} 行），详见 missing_intervals。"
        )
    if align_report.auxiliary_unmatched_count > 0 and reference_signal is not None:
        limitations.append(
            f"辅助参考通道 {reference_signal.channel_id} 有 "
            f"{align_report.auxiliary_unmatched_count} 条未落在主时间轴上的额外样本，"
            "未计入主数据丢失。"
        )
    if align_report.interpolated_count > 0:
        limitations.append(
            f"线性对齐在主通道生成了 {align_report.interpolated_count} 个插值点，"
            "已通过 interpolated_mask 与原始测量区分。"
        )
    if align_report.auxiliary_interpolated_count > 0 and reference_signal is not None:
        limitations.append(
            f"线性对齐在辅助参考通道 {reference_signal.channel_id} 生成了 "
            f"{align_report.auxiliary_interpolated_count} 个插值点，"
            "已通过参考通道 interpolated_mask 与原始测量区分。"
        )


def _validate_request_args(
    *,
    window: Window,
    output_channel: object,
    input_channel: object,
    reference_channel: object,
    alignment: AlignmentMethod,
    anchor: AnchorRole,
    tolerance: float | None,
    max_gap: float | None,
    loop_mode: LoopMode,
    operating_condition: Mapping[str, object] | None,
) -> tuple[
    str,
    str | None,
    str | None,
    float | None,
    float | None,
    Mapping[str, object],
]:
    """统一校验入口通道标识、角色冲突、对齐参数与工况结构。"""
    if alignment not in VALID_ALIGNMENT_METHODS:
        raise ValueError(f"不支持的对齐方式：{alignment}")
    if anchor not in VALID_ANCHORS:
        raise ValueError(f"不支持的对齐基准角色：{anchor}")
    if loop_mode not in VALID_LOOP_MODES:
        raise ValueError(f"不支持的回路模式：{loop_mode}")

    output_cid = _validate_channel_arg(output_channel, "output_channel", required=True)
    assert output_cid is not None
    input_cid = _validate_channel_arg(input_channel, "input_channel", required=False)
    ref_cid = _validate_channel_arg(reference_channel, "reference_channel", required=False)

    provided = [cid for cid in (output_cid, input_cid, ref_cid) if cid is not None]
    if len(set(provided)) != len(provided):
        raise ValueError("同一通道不能兼任多个角色（output/input/reference 必须互不相同）")
    if anchor == "input" and input_cid is None:
        raise ValueError("指定 anchor='input' 时必须提供 input_channel")

    validated_tol = _validate_optional_non_negative(tolerance, "tolerance")
    validated_gap = _validate_optional_non_negative(max_gap, "max_gap", strictly_positive=True)
    if alignment == "nearest" and validated_tol is None:
        raise ValueError("使用 nearest 对齐时必须指定非负 tolerance")

    frozen_condition = _validate_operating_condition(operating_condition)
    missing_in_window = [cid for cid in provided if cid not in window.series]
    if missing_in_window:
        raise ValueError(f"冻结窗口不包含指定通道：{', '.join(missing_in_window)}")
    return (output_cid, input_cid, ref_cid, validated_tol, validated_gap, frozen_condition)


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
    output_cid, input_cid, ref_cid, validated_tol, validated_gap, frozen_condition = (
        _validate_request_args(
            window=window,
            output_channel=output_channel,
            input_channel=input_channel,
            reference_channel=reference_channel,
            alignment=alignment,
            anchor=anchor,
            tolerance=tolerance,
            max_gap=max_gap,
            loop_mode=loop_mode,
            operating_condition=operating_condition,
        )
    )

    requested_ids = tuple(
        dict.fromkeys(cid for cid in (output_cid, input_cid, ref_cid) if cid is not None)
    )
    declarations = {
        cid: _resolve_declaration(window.channels[cid], channel_map) for cid in requested_ids
    }

    reasons: list[str] = []
    limitations: list[str] = []
    binding = _bind_channel_roles(
        output_cid=output_cid,
        input_cid=input_cid,
        ref_cid=ref_cid,
        anchor=anchor,
        loop_mode=loop_mode,
        declarations=declarations,
        reasons=reasons,
        limitations=limitations,
    )

    for cid in binding.align_cids:
        decl, decl_src = declarations[cid]
        is_primary_or_ref_only = cid in binding.primary_cids or binding.reference_only
        _check_metadata_conflict(
            window.channels[cid],
            decl,
            decl_src,
            reasons,
            limitations,
            degrade=is_primary_or_ref_only,
        )

    seg_ctx = _build_segment_context(window)
    align_series = {cid: window.series[cid] for cid in binding.align_cids}
    align_decls = {cid: declarations[cid] for cid in binding.align_cids}
    bundle = _align_signals(
        window_channels=window.channels,
        series_by_id=align_series,
        declarations=align_decls,
        primary_cids=binding.primary_cids,
        auxiliary_ref_cid=binding.reference_cid,
        anchor_channel=binding.anchor_channel,
        method=alignment,
        tolerance=validated_tol,
        max_gap=validated_gap,
        seg_ctx=seg_ctx,
    )

    start_bound, end_bound, last_n = _extract_window_bounds(window)
    missing_intervals = _collect_all_missing_intervals(
        window=window,
        series_by_id=align_series,
        selected_ids=binding.align_cids,
        lookup_failures=bundle.lookup_failures,
        preserved_intervals=bundle.preserved_intervals,
        seg_ctx=seg_ctx,
        start_bound=start_bound,
        end_bound=end_bound,
        last_n=last_n,
    )
    # 主数据覆盖率与有效率按主通道（output + actual_input）评估，不被可选参考通道拖累。
    valid_fraction, coverage, coverage_computable, base_flags = (
        evaluate_series_coverage_and_quality(
            [align_series[cid] for cid in binding.primary_cids],
            has_discontinuity=seg_ctx.has_discontinuity,
            start_bound=start_bound,
            end_bound=end_bound,
            last_n=last_n,
        )
    )

    extra_flags: list[QualityFlag] = []
    has_primary_loss = bundle.report.dropped_count > 0 or bundle.primary_lookup_failure_count > 0
    if has_primary_loss:
        extra_flags.append("missing")
    if bundle.has_primary_overflow:
        extra_flags.append("invalid")
    if bundle.report.matched_count < 2:
        extra_flags.append("insufficient")
    quality_flags = merge_quality_flags(base_flags, extra_flags)

    output_signal = bundle.signals[binding.output_cid]
    actual_input = (
        bundle.signals[binding.actual_input_cid] if binding.actual_input_cid is not None else None
    )
    reference = bundle.signals[binding.reference_cid] if binding.reference_cid is not None else None
    primary_signals = [sig for sig in (output_signal, actual_input) if sig is not None]
    total_phys = sum(int(sig.valid_mask.size) for sig in primary_signals)
    valid_phys = sum(int(np.count_nonzero(sig.valid_mask)) for sig in primary_signals)
    physical_valid_fraction = (valid_phys / total_phys) if total_phys > 0 else None

    _append_signal_and_quality_limitations(
        primary_signals=primary_signals,
        reference_signal=reference,
        reference_only=binding.reference_only,
        loop_mode=loop_mode,
        alignment=alignment,
        raw_tolerance=validated_tol,
        raw_max_gap=validated_gap,
        seg_ctx=seg_ctx,
        align_report=bundle.report,
        has_primary_overflow=bundle.has_primary_overflow,
        has_auxiliary_overflow=bundle.has_auxiliary_overflow,
        valid_fraction=valid_fraction,
        physical_valid_fraction=physical_valid_fraction,
        coverage=coverage,
        coverage_computable=coverage_computable,
        reasons=reasons,
        limitations=limitations,
    )

    degraded = bool(reasons)
    status: IOStatus = "degraded" if degraded else "ready"
    plant_io_ready = not degraded and actual_input is not None

    return IOValidationResult(
        validation_id=f"io-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=IO_VALIDATION_METHOD,
        algorithm_version=IO_VALIDATION_ALGORITHM_VERSION,
        dataset_id=window.dataset_id,
        source_ref=window.source_ref,
        session=window.session,
        window_snapshot_id=window.snapshot_id,
        window_selection=window.selection,
        window_time_range=window.time_range,
        boundaries=window.boundaries,
        channel_definitions={cid: window.channels[cid] for cid in binding.align_cids},
        channel_map_ref=channel_map.source_ref if channel_map is not None else None,
        loop_mode=loop_mode,
        operating_condition=frozen_condition,
        status=status,
        plant_io_ready=plant_io_ready,
        degraded=degraded,
        reference_only=binding.reference_only,
        timestamps=bundle.timestamps,
        output=output_signal,
        actual_input=actual_input,
        reference=reference,
        alignment=bundle.report,
        missing_intervals=missing_intervals,
        valid_fraction=valid_fraction,
        physical_valid_fraction=physical_valid_fraction,
        coverage=coverage,
        coverage_computable=coverage_computable,
        quality_flags=quality_flags,
        degradation_reasons=tuple(reasons),
        limitations=tuple(limitations),
        created_at=_utc_now_iso(),
    )
