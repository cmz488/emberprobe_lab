"""数据流缓存、幂等批次去重与深度不可变冻结窗口。"""

from __future__ import annotations

import heapq
import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np

from emberlab.data import (
    Batch,
    Channel,
    QualityFlag,
    Sample,
    SampleValue,
    Session,
    SessionBoundary,
    Source,
    batch_payload_signature,
)

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
INTEGER_VALUE_TYPES = frozenset(
    {"int", "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64"}
)


DEFAULT_MAX_DEDUP_ENTRIES = 100_000


@dataclass(frozen=True)
class ChannelQualitySummary:
    """单通道有效比例、采样覆盖率与质量标记评估结果。"""

    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    expected_sample_count: int | None
    covered_sample_count: int | None
    quality_flags: tuple[QualityFlag, ...]
@dataclass(frozen=True)
class _StoredEntry:
    """内部样本索引条目，关联原始样本与所属批次到达序号。"""

    sample: Sample
    batch_index: int
    batch_seq: int


@dataclass(frozen=True)
class _BatchMeta:
    """记录已接收批次的断点与时间范围元数据。"""

    batch_index: int
    batch_seq: int
    received_at: float | None
    discontinuous: bool
    boundary_reason: str | None
    first_timestamp: float | None


def freeze_value(value: object) -> object:
    """将嵌套字典与列表递归转换为只读映射与元组。"""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_value(item) for item in value)
    return value


def thaw_value(value: object) -> object:
    """将冻结的嵌套映射与元组深拷贝为可 JSON 序列化的普通字典与列表。"""
    if isinstance(value, Mapping):
        return {k: thaw_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_value(item) for item in value]
    return value


def _readonly_array(data: object, dtype: object | None = None) -> np.ndarray:
    """构造不可写 NumPy 数组，保障冻结窗口不被外部就地篡改。"""
    arr = np.asarray(data, dtype=dtype) if dtype is not None else np.asarray(data)
    arr.flags.writeable = False
    return arr


def _is_finite_sample_value(value: object) -> bool:
    """判断样本值是否为非空且有限的数值或布尔值。"""
    if value is None:
        return False
    if isinstance(value, (bool, np.bool_, int, np.integer)):
        return True
    if isinstance(value, (float, np.floating)):
        return math.isfinite(float(value))
    return False


def _build_values_array(
    channel: Channel,
    raw_values: Sequence[SampleValue | None],
) -> np.ndarray:
    """根据通道类型与样本值选择无损 NumPy 数组类型。"""
    if not raw_values:
        if channel.value_type == "bool":
            return _readonly_array([], np.bool_)
        if channel.value_type in INTEGER_VALUE_TYPES:
            return _readonly_array([], np.int64)
        return _readonly_array([], np.float64)

    has_none = any(v is None for v in raw_values)
    non_none = [v for v in raw_values if v is not None]
    all_bool = bool(non_none) and all(isinstance(v, bool) for v in non_none)
    all_strict_int = bool(non_none) and all(
        isinstance(v, int) and not isinstance(v, bool) for v in non_none
    )

    if channel.value_type == "bool" or all_bool:
        if not has_none and all_bool:
            return _readonly_array(raw_values, np.bool_)
        return _readonly_array(list(raw_values), object)

    if channel.value_type in INTEGER_VALUE_TYPES or all_strict_int:
        fits_int64 = all(
            isinstance(v, int) and not isinstance(v, bool) and INT64_MIN <= v <= INT64_MAX
            for v in non_none
        )
        if not has_none and fits_int64:
            return _readonly_array(raw_values, np.int64)
        return _readonly_array(list(raw_values), object)

    floats: list[float] = []
    for v in raw_values:
        if v is None:
            floats.append(np.nan)
            continue
        try:
            floats.append(float(v))
        except OverflowError:
            return _readonly_array(list(raw_values), object)
    return _readonly_array(floats, np.float64)


@dataclass(frozen=True)
class ChannelSeries:
    """冻结窗口内单个通道的只读 NumPy 序列与无损原始值。"""

    channel: Channel
    timestamps: np.ndarray
    values: np.ndarray
    raw_values: tuple[SampleValue | None, ...]
    valid_mask: np.ndarray
    missing_mask: np.ndarray
    batch_seqs: np.ndarray
    host_received_at: np.ndarray

    def _effective_valid_mask(self) -> np.ndarray:
        """返回同时满足 valid、非 missing 且值有限的布尔掩码。"""
        finite = np.asarray([_is_finite_sample_value(v) for v in self.raw_values], dtype=np.bool_)
        return self.valid_mask & (~self.missing_mask) & finite

    @property
    def sample_count(self) -> int:
        """返回通道内样本总数（含缺失与无效样本）。"""
        return int(self.timestamps.size)

    @property
    def valid_count(self) -> int:
        """返回有效且非缺失、数值有限的样本数。"""
        return int(np.count_nonzero(self._effective_valid_mask()))

    @property
    def missing_count(self) -> int:
        """返回显式缺失标记的样本数。"""
        return int(np.count_nonzero(self.missing_mask))

    @property
    def invalid_count(self) -> int:
        """返回非缺失但标记无效（或数值非有限）的样本数。"""
        finite = np.asarray([_is_finite_sample_value(v) for v in self.raw_values], dtype=np.bool_)
        invalid_mask = (~self.missing_mask) & ((~self.valid_mask) | (~finite))
        return int(np.count_nonzero(invalid_mask))

    @property
    def valid_fraction(self) -> float | None:
        """返回观测样本中的有效比例，空序列返回 None。"""
        if self.sample_count == 0:
            return None
        return self.valid_count / self.sample_count

    @property
    def time_range(self) -> tuple[float, float] | None:
        """返回该通道样本的起止时间戳，空序列返回 None。"""
        if self.timestamps.size == 0:
            return None
        return (float(np.min(self.timestamps)), float(np.max(self.timestamps)))

    def valid_raw_values(self) -> tuple[SampleValue, ...]:
        """按顺序返回全部有效、非缺失样本的无损原始值。"""
        mask = self._effective_valid_mask()
        return tuple(
            val
            for val, keep in zip(self.raw_values, mask.tolist(), strict=True)
            if keep and val is not None
        )

    def to_numpy(self, *, valid_only: bool = False) -> dict[str, np.ndarray]:
        """导出只读 NumPy 数组视图，区分设备时间戳与宿主接收时间。"""
        if not valid_only:
            return {
                "timestamps": self.timestamps,
                "values": self.values,
                "valid": self.valid_mask,
                "missing": self.missing_mask,
                "batch_seqs": self.batch_seqs,
                "host_received_at": self.host_received_at,
            }
        mask = self._effective_valid_mask()
        valid_vals = _build_values_array(
            self.channel,
            [v for v, keep in zip(self.raw_values, mask.tolist(), strict=True) if keep],
        )
        return {
            "timestamps": _readonly_array(self.timestamps[mask], np.float64),
            "values": valid_vals,
            "valid": _readonly_array(self.valid_mask[mask], np.bool_),
            "missing": _readonly_array(self.missing_mask[mask], np.bool_),
            "batch_seqs": _readonly_array(self.batch_seqs[mask], np.int64),
            "host_received_at": _readonly_array(self.host_received_at[mask], np.float64),
        }


@dataclass(frozen=True)
class Window:
    """按通道与区间冻结的深度不可变快照，后续写入不改变已冻结内容。"""

    snapshot_id: str
    dataset_id: str | None
    source_ref: str
    session: Session
    channels: Mapping[str, Channel]
    series: Mapping[str, ChannelSeries]
    time_range: tuple[float, float] | None
    sample_count: int
    valid_count: int
    missing_count: int
    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    quality_flags: tuple[QualityFlag, ...]
    boundaries: tuple[SessionBoundary, ...]
    batch_seqs: tuple[int, ...]
    selection: Mapping[str, object]
    run_id: str | None = None
    frozen: bool = True
    spanned_batch_seqs: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        """深度冻结所有嵌套映射与序列，防止外部修改快照元数据。"""
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))
        object.__setattr__(self, "series", MappingProxyType(dict(self.series)))
        object.__setattr__(self, "boundaries", tuple(self.boundaries))
        object.__setattr__(self, "batch_seqs", tuple(self.batch_seqs))
        object.__setattr__(self, "spanned_batch_seqs", tuple(self.spanned_batch_seqs))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "selection", freeze_value(dict(self.selection)))

    def to_numpy(self, channel_id: str, *, valid_only: bool = False) -> dict[str, np.ndarray]:
        """按通道导出只读 NumPy 字典。"""
        if channel_id not in self.series:
            raise KeyError(f"窗口不包含通道：{channel_id}")
        return self.series[channel_id].to_numpy(valid_only=valid_only)

    def to_dict(self) -> dict[str, object]:
        """导出深拷贝的可 JSON 序列化窗口元信息与质量摘要。"""
        return {
            "snapshot_id": self.snapshot_id,
            "run_id": self.run_id,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session": self.session.to_dict(),
            "channels": {cid: ch.to_dict() for cid, ch in self.channels.items()},
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "valid_fraction": self.valid_fraction,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "boundaries": [b.to_dict() for b in self.boundaries],
            "batch_seqs": list(self.batch_seqs),
            "spanned_batch_seqs": list(self.spanned_batch_seqs),
            "selection": thaw_value(self.selection),
            "frozen": self.frozen,
        }


def _validate_time_bound(value: float | None, name: str) -> float | None:
    """校验时间边界必须为有限数值或 None。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值或 None")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值")
    return numeric


def _build_channel_series(channel: Channel, entries: Sequence[_StoredEntry]) -> ChannelSeries:
    """将选定条目构建为只读 NumPy 通道序列。"""
    raw_values = tuple(e.sample.value for e in entries)
    timestamps = _readonly_array([e.sample.timestamp for e in entries], np.float64)
    values = _build_values_array(channel, raw_values)
    valid_mask = _readonly_array([e.sample.valid for e in entries], np.bool_)
    missing_mask = _readonly_array([e.sample.missing for e in entries], np.bool_)
    batch_seqs = _readonly_array([e.batch_seq for e in entries], np.int64)
    host_received = _readonly_array(
        [
            np.nan if e.sample.host_received_at is None else e.sample.host_received_at
            for e in entries
        ],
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
        host_received_at=host_received,
    )


def _select_entries(
    entries: Sequence[_StoredEntry],
    start_time: float | None,
    end_time: float | None,
    last_n: int | None,
) -> list[_StoredEntry]:
    """按时间区间与末尾条数截取样本，不改变输入顺序。"""
    filtered = [
        entry
        for entry in entries
        if (start_time is None or entry.sample.timestamp >= start_time)
        and (end_time is None or entry.sample.timestamp <= end_time)
    ]
    if last_n is not None:
        return filtered[-last_n:]
    return filtered


def _timestamp_in_span(
    timestamp: float | None,
    low: float | None,
    high: float | None,
) -> bool:
    """判断时间戳是否落在 [low, high] 闭区间（None 表示无界）。"""
    if timestamp is None:
        return low is None and high is None
    if low is not None and timestamp < low:
        return False
    if high is not None and timestamp > high:
        return False
    return True


def _effective_boundary_span(
    time_range: tuple[float, float] | None,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> tuple[float | None, float | None]:
    """计算边界过滤所依据的有效时间范围，优先尊重用户显式请求的区间。"""
    if last_n is None:
        return (start_bound, end_bound)
    if time_range is None:
        return (start_bound, end_bound)
    low = time_range[0] if start_bound is None else max(start_bound, time_range[0])
    high = time_range[1] if end_bound is None else min(end_bound, time_range[1])
    return (low, high)


def _session_boundary_matches(
    item: SessionBoundary,
    *,
    unbounded: bool,
    low: float | None,
    high: float | None,
    spanned_batch_seqs: set[int],
) -> bool:
    """判断会话级边界是否应纳入当前冻结窗口（支持设备时间戳或批次序号关联）。"""
    if unbounded:
        return True
    if item.batch_seq is not None and item.batch_seq in spanned_batch_seqs:
        return True
    if item.timestamp is not None:
        return _timestamp_in_span(item.timestamp, low, high)
    return False


def _collect_window_boundaries(
    session: Session,
    batches_meta: Sequence[_BatchMeta],
    included_batch_indices: Sequence[int],
    time_range: tuple[float, float] | None,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> tuple[SessionBoundary, ...]:
    """独立收集窗口边界，严格分离设备时间轴与宿主接收时间，保留批次关联与空断点。"""
    low, high = _effective_boundary_span(time_range, start_bound, end_bound, last_n)
    unbounded = low is None and high is None and last_n is None

    included_set = set(included_batch_indices)
    included_seqs = {
        meta.batch_seq for meta in batches_meta if meta.batch_index in included_set
    }
    min_seq = min(included_seqs) if included_seqs else None
    max_seq = max(included_seqs) if included_seqs else None
    spanned_batch_seqs = {
        meta.batch_seq
        for meta in batches_meta
        if min_seq is not None and max_seq is not None and min_seq <= meta.batch_seq <= max_seq
    }

    boundaries: list[SessionBoundary] = [
        item
        for item in session.boundaries
        if _session_boundary_matches(
            item,
            unbounded=unbounded,
            low=low,
            high=high,
            spanned_batch_seqs=spanned_batch_seqs,
        )
    ]

    for meta in batches_meta:
        if not meta.discontinuous:
            continue
        in_batch_span = (
            min_seq is not None and max_seq is not None and min_seq <= meta.batch_seq <= max_seq
        )
        # 仅在存在设备采样时间戳时才与设备时间区间比较，绝不拿宿主 received_at 混比。
        in_device_time_span = unbounded or (
            meta.first_timestamp is not None
            and _timestamp_in_span(meta.first_timestamp, low, high)
        )
        if not (in_batch_span or in_device_time_span):
            continue
        boundaries.append(
            SessionBoundary(
                kind="discontinuous",
                timestamp=meta.first_timestamp,
                received_at=meta.received_at,
                reason=meta.boundary_reason or "batch_discontinuous",
                batch_seq=meta.batch_seq,
            )
        )
    return tuple(boundaries)


def sampling_grid_bounds(
    series: ChannelSeries,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> tuple[float, int, int, int] | None:
    """按通道观测起点与期望间隔计算窗口内的网格槽区间 (origin, k_min, k_max, expected)。"""
    interval = series.channel.expected_interval
    if interval is None:
        return None

    observed_since = series.channel.observed_since
    if last_n is not None:
        if series.time_range is None:
            return None
        span_start, span_end = series.time_range
    elif series.time_range is not None:
        default_start = observed_since if observed_since is not None else series.time_range[0]
        span_start = start_bound if start_bound is not None else default_start
        span_end = end_bound if end_bound is not None else series.time_range[1]
    elif start_bound is not None and end_bound is not None:
        span_start, span_end = start_bound, end_bound
    else:
        return None

    if observed_since is not None:
        origin = observed_since
        effective_start = max(span_start, observed_since)
    else:
        origin = series.time_range[0] if series.time_range is not None else span_start
        effective_start = span_start

    if span_end < effective_start:
        return None

    tol = interval * 1e-6 + 1e-12
    k_min = math.ceil((effective_start - origin - tol) / interval)
    if observed_since is not None:
        k_min = max(0, k_min)
    k_max = math.floor((span_end - origin + tol) / interval)
    expected = max(0, k_max - k_min + 1)
    if expected <= 0:
        return None
    return (origin, k_min, k_max, expected)


def _covered_slot_count(
    series: ChannelSeries,
    origin: float,
    k_min: int,
    k_max: int,
    expected: int,
) -> int:
    """统计有效样本在相位网格 [k_min, k_max] 内覆盖的去重时间槽数量。"""
    interval = series.channel.expected_interval
    assert interval is not None
    valid_ts = series.to_numpy(valid_only=True)["timestamps"].tolist()
    slots = {
        k
        for ts in valid_ts
        if k_min <= (k := round((ts - origin) / interval)) <= k_max
    }
    return min(len(slots), expected)


def evaluate_channel_coverage_and_quality(
    series: ChannelSeries,
    *,
    has_discontinuity: bool,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> ChannelQualitySummary:
    """对单个通道评估有效比例、相位感知的采样覆盖率与质量标记。"""
    valid_fraction = series.valid_fraction
    flags: list[QualityFlag] = []

    if series.sample_count == 0:
        _append_flag(flags, "missing")
        _append_flag(flags, "insufficient")
    if series.missing_count > 0:
        _append_flag(flags, "missing")
    if series.invalid_count > 0:
        _append_flag(flags, "invalid")
    if series.valid_count == 0:
        _append_flag(flags, "insufficient")

    expected: int | None = None
    covered: int | None = None
    coverage: float | None = None
    coverage_computable = False

    if not has_discontinuity:
        grid = sampling_grid_bounds(series, start_bound, end_bound, last_n)
        if grid is not None:
            origin, k_min, k_max, expected = grid
            covered = _covered_slot_count(series, origin, k_min, k_max, expected)
            coverage = covered / expected
            coverage_computable = True
            if covered < expected:
                _append_flag(flags, "missing")

    if has_discontinuity:
        _append_flag(flags, "discontinuous")
    if not flags:
        flags.append("valid")

    return ChannelQualitySummary(
        valid_fraction=valid_fraction,
        coverage=coverage,
        coverage_computable=coverage_computable,
        expected_sample_count=expected,
        covered_sample_count=covered,
        quality_flags=tuple(flags),
    )


def evaluate_series_coverage_and_quality(
    series_list: Sequence[ChannelSeries],
    *,
    has_discontinuity: bool,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> tuple[float | None, float | None, bool, tuple[QualityFlag, ...]]:
    """逐通道评估有效比例、真实采样覆盖率与汇总质量标记。"""
    total_samples = sum(s.sample_count for s in series_list)
    total_valid = sum(s.valid_count for s in series_list)
    valid_fraction = (total_valid / total_samples) if total_samples > 0 else None

    flags: list[QualityFlag] = []
    expected_counts: list[int] = []
    covered_counts: list[int] = []
    all_expected_known = bool(series_list) and not has_discontinuity

    for series in series_list:
        summary = evaluate_channel_coverage_and_quality(
            series,
            has_discontinuity=has_discontinuity,
            start_bound=start_bound,
            end_bound=end_bound,
            last_n=last_n,
        )
        for flag in summary.quality_flags:
            if flag != "valid":
                _append_flag(flags, flag)
        if not summary.coverage_computable:
            all_expected_known = False
            continue
        assert summary.expected_sample_count is not None
        assert summary.covered_sample_count is not None
        expected_counts.append(summary.expected_sample_count)
        covered_counts.append(summary.covered_sample_count)

    if has_discontinuity:
        _append_flag(flags, "discontinuous")
    if not flags:
        flags.append("valid")

    if not all_expected_known or sum(expected_counts) <= 0:
        return (valid_fraction, None, False, tuple(flags))

    coverage = sum(covered_counts) / sum(expected_counts)
    return (valid_fraction, coverage, True, tuple(flags))


def _append_flag(flags: list[QualityFlag], flag: QualityFlag) -> None:
    """保持顺序地追加不重复的质量标记。"""
    if flag not in flags:
        flags.append(flag)


def merge_quality_flags(
    base_flags: Sequence[QualityFlag],
    extra_flags: Sequence[QualityFlag],
) -> tuple[QualityFlag, ...]:
    """合并非 valid 质量标记，存在异常标记时移除 valid 并保持顺序去重。"""
    merged: list[QualityFlag] = list(base_flags)
    for flag in extra_flags:
        if flag == "valid" or flag in merged:
            continue
        merged = [item for item in merged if item != "valid"]
        merged.append(flag)
    return tuple(merged)


class DataStream:
    """维护单个观测会话的数据批次序列，支持紧凑有界幂等去重与冻结快照。"""

    def __init__(
        self,
        source: Source,
        *,
        max_dedup_entries: int | None = DEFAULT_MAX_DEDUP_ENTRIES,
    ) -> None:
        invalid_cap = (
            max_dedup_entries is not None
            and (
                isinstance(max_dedup_entries, bool)
                or not isinstance(max_dedup_entries, int)
                or max_dedup_entries <= 0
            )
        )
        if invalid_cap:
            raise ValueError(f"max_dedup_entries 必须为正整数或 None：{max_dedup_entries}")

        self._dataset_id = source.dataset_id
        self._source_ref = source.source_ref
        self._session = source.session
        self._channels: Mapping[str, Channel] = MappingProxyType(dict(source.channels))
        self._entries_by_channel: dict[str, list[_StoredEntry]] = {
            cid: [] for cid in self._channels
        }
        self._batches_meta: list[_BatchMeta] = []
        self._max_dedup_entries = max_dedup_entries
        self._batch_digests_by_seq: dict[int, str] = {}
        self._active_seq_heap: list[int] = []
        self._evicted_seq_watermark: int | None = None

        for batch in source.read_batches():
            self.append_batch(batch)

    @property
    def dedup_entry_count(self) -> int:
        """返回当前保留在去重窗口内的批次摘要条数。"""
        return len(self._batch_digests_by_seq)

    @property
    def evicted_seq_watermark(self) -> int | None:
        """返回已被去重窗口淘汰的最大批次序号水位线，未发生淘汰时为 None。"""
        return self._evicted_seq_watermark

    @property
    def dataset_id(self) -> str | None:
        """返回底层数据集稳定标识。"""
        return self._dataset_id

    @property
    def source_ref(self) -> str:
        """返回数据源引用标识。"""
        return self._source_ref

    @property
    def session(self) -> Session:
        """返回当前数据流绑定的观测会话。"""
        return self._session

    @property
    def channels(self) -> Mapping[str, Channel]:
        """返回数据流声明的只读通道定义表。"""
        return self._channels

    def append_batch(self, batch: Batch) -> None:
        """校验会话、通道与幂等批次序号后追加数据，不影响已冻结窗口。"""
        if batch.session_id != self._session.session_id:
            raise ValueError(
                f"批次会话 {batch.session_id} 与当前数据流会话 {self._session.session_id} 不匹配"
            )
        for sample in batch.samples:
            if sample.channel_id not in self._channels:
                raise ValueError(f"批次包含未声明通道：{sample.channel_id}")

        if (
            self._evicted_seq_watermark is not None
            and batch.batch_seq <= self._evicted_seq_watermark
        ):
            raise ValueError(
                f"批次序号 batch_seq={batch.batch_seq} 低于去重窗口已淘汰水位线 "
                f"{self._evicted_seq_watermark}，无法判定重传或冲突，已拒绝重复计入"
            )

        digest = batch_payload_signature(batch)
        existing_digest = self._batch_digests_by_seq.get(batch.batch_seq)
        if existing_digest is not None:
            if existing_digest == digest:
                return
            raise ValueError(
                f"重复批次序号 batch_seq={batch.batch_seq} 与已接收批次内容冲突"
            )

        self._batch_digests_by_seq[batch.batch_seq] = digest
        heapq.heappush(self._active_seq_heap, batch.batch_seq)
        if (
            self._max_dedup_entries is not None
            and len(self._batch_digests_by_seq) > self._max_dedup_entries
        ):
            evicted_seq = heapq.heappop(self._active_seq_heap)
            del self._batch_digests_by_seq[evicted_seq]
            self._evicted_seq_watermark = evicted_seq
        batch_index = len(self._batches_meta)
        first_ts = batch.samples[0].timestamp if batch.samples else None
        self._batches_meta.append(
            _BatchMeta(
                batch_index=batch_index,
                batch_seq=batch.batch_seq,
                received_at=batch.received_at,
                discontinuous=batch.discontinuous,
                boundary_reason=batch.boundary_reason,
                first_timestamp=first_ts,
            )
        )
        for sample in batch.samples:
            self._entries_by_channel[sample.channel_id].append(
                _StoredEntry(sample=sample, batch_index=batch_index, batch_seq=batch.batch_seq)
            )

    def _resolve_channels(self, channels: Sequence[str] | None) -> tuple[str, ...]:
        """解析并校验要冻结的通道列表。"""
        if channels is None:
            return tuple(self._channels.keys())
        if isinstance(channels, str):
            raise ValueError("channels 必须为通道标识序列而非单个字符串")
        selected = tuple(dict.fromkeys(channels))
        if not selected:
            raise ValueError("必须至少选择一个通道进行冻结")
        unknown = [cid for cid in selected if cid not in self._channels]
        if unknown:
            raise ValueError(f"包含未声明通道：{', '.join(unknown)}")
        return selected

    def freeze_window(
        self,
        *,
        channels: Sequence[str] | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        last_n: int | None = None,
        run_id: str | None = None,
    ) -> Window:
        """按通道、时间区间或末尾条数冻结深度不可变数据快照。"""
        selected_ids = self._resolve_channels(channels)
        start_bound = _validate_time_bound(start_time, "start_time")
        end_bound = _validate_time_bound(end_time, "end_time")
        if start_bound is not None and end_bound is not None and start_bound > end_bound:
            raise ValueError(f"时间区间非法：start_time ({start_bound}) > end_time ({end_bound})")
        invalid_last_n = (
            isinstance(last_n, bool) or not isinstance(last_n, int) or last_n <= 0
        )
        if last_n is not None and invalid_last_n:
            raise ValueError(f"last_n 必须为正整数：{last_n}")

        series_map: dict[str, ChannelSeries] = {}
        included_indices: set[int] = set()
        time_mins: list[float] = []
        time_maxs: list[float] = []

        for cid in selected_ids:
            chosen = _select_entries(self._entries_by_channel[cid], start_bound, end_bound, last_n)
            series = _build_channel_series(self._channels[cid], chosen)
            series_map[cid] = series
            for entry in chosen:
                included_indices.add(entry.batch_index)
            if series.time_range is not None:
                time_mins.append(series.time_range[0])
                time_maxs.append(series.time_range[1])

        # 按批次到达顺序投影，保证与通道传入顺序无关。
        ordered_batch_seqs = tuple(
            meta.batch_seq for meta in self._batches_meta if meta.batch_index in included_indices
        )
        window_time_range = (min(time_mins), max(time_maxs)) if time_mins else None
        boundaries = _collect_window_boundaries(
            self._session,
            self._batches_meta,
            tuple(included_indices),
            window_time_range,
            start_bound,
            end_bound,
            last_n,
        )
        min_seq = min(ordered_batch_seqs) if ordered_batch_seqs else None
        max_seq = max(ordered_batch_seqs) if ordered_batch_seqs else None
        boundary_seqs = {b.batch_seq for b in boundaries if b.batch_seq is not None}
        spanned_batch_seqs = tuple(
            meta.batch_seq
            for meta in self._batches_meta
            if (
                min_seq is not None
                and max_seq is not None
                and min_seq <= meta.batch_seq <= max_seq
            )
            or meta.batch_seq in boundary_seqs
        )
        has_discontinuity = any(b.kind == "discontinuous" for b in boundaries)

        sample_count = sum(s.sample_count for s in series_map.values())
        valid_count = sum(s.valid_count for s in series_map.values())
        missing_count = sum(s.missing_count for s in series_map.values())
        valid_fraction, coverage, coverage_computable, quality_flags = (
            evaluate_series_coverage_and_quality(
                tuple(series_map.values()),
                has_discontinuity=has_discontinuity,
                start_bound=start_bound,
                end_bound=end_bound,
                last_n=last_n,
            )
        )

        return Window(
            snapshot_id=f"win-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            dataset_id=self._dataset_id,
            source_ref=self._source_ref,
            session=self._session,
            channels={cid: self._channels[cid] for cid in selected_ids},
            series=series_map,
            time_range=window_time_range,
            sample_count=sample_count,
            valid_count=valid_count,
            missing_count=missing_count,
            valid_fraction=valid_fraction,
            coverage=coverage,
            coverage_computable=coverage_computable,
            quality_flags=quality_flags,
            boundaries=boundaries,
            batch_seqs=ordered_batch_seqs,
            spanned_batch_seqs=spanned_batch_seqs,
            selection={
                "channels": selected_ids,
                "start_time": start_bound,
                "end_time": end_bound,
                "last_n": last_n,
            },
            frozen=True,
        )
