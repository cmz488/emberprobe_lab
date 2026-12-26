"""数据流缓存、幂等批次去重与深度不可变冻结窗口。"""

from __future__ import annotations

import heapq
import math
import tomllib
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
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


DEFAULT_MAX_CACHE_BYTES = 256 * 1024 * 1024
MIN_CACHE_BYTES = 2048
DEFAULT_MAX_DEDUP_ENTRIES = 100_000
DEFAULT_MAX_BOUNDARIES = 4_096
DEFAULT_MAX_BATCH_META = 100_000
ESTIMATED_SAMPLE_BASE_BYTES = 128
ESTIMATED_BATCH_META_BASE_BYTES = 96
ESTIMATED_BOUNDARY_BASE_BYTES = 96
ESTIMATED_DEDUP_ENTRY_BYTES = 160
ESTIMATED_COMBINED_HISTORY_SLOT_BYTES = 512
ESTIMATED_COMBINED_BOUNDARY_SLOT_BYTES = 256


class CacheBudgetExceededError(ValueError):
    """单次提交所需的最小不可淘汰状态已超出总字节预算时抛出的异常。"""


def _validate_positive_int(value: object, label: str) -> int:
    """校验并返回非布尔正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数：{value}")
    return value


@dataclass(frozen=True)
class CacheBudget:
    """数据流总内存与元数据缓存预算配置（任何参数组合均保证有限上界）。"""

    max_bytes: int | None = DEFAULT_MAX_CACHE_BYTES
    max_samples: int | None = None
    max_dedup_entries: int | None = None
    max_boundaries: int | None = None

    def __post_init__(self) -> None:
        """校验预算下界与最小可用字节门槛，禁止低于最小保留开销或无界配置。"""
        if self.max_bytes is not None:
            resolved_bytes = _validate_positive_int(self.max_bytes, "max_bytes")
            if resolved_bytes < MIN_CACHE_BYTES:
                raise ValueError(
                    f"max_bytes ({resolved_bytes}) 低于最小可用缓存预算 {MIN_CACHE_BYTES} 字节，"
                    "无法容纳最小游标/去重状态与样本缓存"
                )
        if self.max_samples is not None:
            _validate_positive_int(self.max_samples, "max_samples")
        if self.max_bytes is None and self.max_samples is None:
            raise ValueError("CacheBudget 至少需要指定 max_bytes 或 max_samples 之一")
        if self.max_dedup_entries is not None:
            _validate_positive_int(self.max_dedup_entries, "max_dedup_entries")
        if self.max_boundaries is not None:
            _validate_positive_int(self.max_boundaries, "max_boundaries")

    @classmethod
    def from_mb(
        cls,
        max_memory_mb: int,
        *,
        max_samples: int | None = None,
        max_dedup_entries: int | None = None,
        max_boundaries: int | None = None,
    ) -> CacheBudget:
        """按 MiB 单位构造总内存缓存预算。"""
        mb = _validate_positive_int(max_memory_mb, "max_memory_mb")
        return cls(
            max_bytes=mb * 1024 * 1024,
            max_samples=max_samples,
            max_dedup_entries=max_dedup_entries,
            max_boundaries=max_boundaries,
        )

    @classmethod
    def from_workspace(
        cls,
        workspace: Path | str,
        *,
        max_samples: int | None = None,
        max_dedup_entries: int | None = None,
        max_boundaries: int | None = None,
    ) -> CacheBudget:
        """从工程目录 emberlab/lab.toml 的 [cache].max_memory_mb 加载总预算。"""
        lab_toml = Path(workspace).expanduser().resolve() / "emberlab" / "lab.toml"
        try:
            data = tomllib.loads(lab_toml.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"无法读取工程缓存配置 {lab_toml}：{exc}") from exc
        cache_sec = data.get("cache")
        if not isinstance(cache_sec, dict) or "max_memory_mb" not in cache_sec:
            raise ValueError(f"{lab_toml} 缺少 [cache].max_memory_mb 配置")
        return cls.from_mb(
            cache_sec["max_memory_mb"],
            max_samples=max_samples,
            max_dedup_entries=max_dedup_entries,
            max_boundaries=max_boundaries,
        )

    def effective_dedup_limit(self) -> int:
        """结合字节/样本预算计算始终有限的去重与游标历史条数上限。"""
        if self.max_bytes is None:
            assert self.max_samples is not None
            derived = max(4, min(DEFAULT_MAX_DEDUP_ENTRIES, self.max_samples * 4))
            return derived if self.max_dedup_entries is None else self.max_dedup_entries
        byte_cap = max(1, self.max_bytes // (4 * ESTIMATED_COMBINED_HISTORY_SLOT_BYTES))
        target = (
            DEFAULT_MAX_DEDUP_ENTRIES
            if self.max_dedup_entries is None
            else self.max_dedup_entries
        )
        return min(target, byte_cap)

    def effective_boundary_limit(self) -> int:
        """结合字节/样本预算计算始终有限的动态边界事件上限。"""
        if self.max_bytes is None:
            assert self.max_samples is not None
            derived = max(4, min(DEFAULT_MAX_BOUNDARIES, self.max_samples * 2))
            return derived if self.max_boundaries is None else self.max_boundaries
        byte_cap = max(1, self.max_bytes // (8 * ESTIMATED_COMBINED_BOUNDARY_SLOT_BYTES))
        target = DEFAULT_MAX_BOUNDARIES if self.max_boundaries is None else self.max_boundaries
        return min(target, byte_cap)

    def effective_batch_meta_limit(self) -> int:
        """结合样本、边界与字节预算计算始终有限的批次元数据上限。"""
        boundary_cap = self.effective_boundary_limit()
        sample_cap = (
            None
            if self.max_samples is None
            else min(DEFAULT_MAX_BATCH_META, max(1, self.max_samples + boundary_cap))
        )
        byte_cap = (
            None
            if self.max_bytes is None
            else min(
                DEFAULT_MAX_BATCH_META,
                max(1, self.max_bytes // (4 * ESTIMATED_BATCH_META_BASE_BYTES)),
            )
        )
        if sample_cap is not None and byte_cap is not None:
            return min(sample_cap, byte_cap)
        if sample_cap is not None:
            return sample_cap
        assert byte_cap is not None
        return byte_cap


@dataclass(frozen=True)
class CacheUsage:
    """数据流当前缓存占用、跟踪器元数据计费、总预算与淘汰计数快照。"""

    sample_count: int
    retained_batch_count: int
    dedup_entry_count: int
    boundary_count: int
    estimated_bytes: int
    max_bytes: int | None
    max_samples: int | None
    max_dedup_entries: int
    max_boundaries: int
    evicted_sample_count: int
    evicted_batch_count: int
    evicted_dedup_count: int
    evicted_boundary_count: int
    total_accepted_batch_count: int
    total_accepted_sample_count: int
    retransmit_count: int
    tracker_metadata_bytes: int = 0

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的缓存统计字典。"""
        return {
            "sample_count": self.sample_count,
            "retained_batch_count": self.retained_batch_count,
            "dedup_entry_count": self.dedup_entry_count,
            "boundary_count": self.boundary_count,
            "estimated_bytes": self.estimated_bytes,
            "tracker_metadata_bytes": self.tracker_metadata_bytes,
            "max_bytes": self.max_bytes,
            "max_samples": self.max_samples,
            "max_dedup_entries": self.max_dedup_entries,
            "max_boundaries": self.max_boundaries,
            "evicted_sample_count": self.evicted_sample_count,
            "evicted_batch_count": self.evicted_batch_count,
            "evicted_dedup_count": self.evicted_dedup_count,
            "evicted_boundary_count": self.evicted_boundary_count,
            "total_accepted_batch_count": self.total_accepted_batch_count,
            "total_accepted_sample_count": self.total_accepted_sample_count,
            "retransmit_count": self.retransmit_count,
        }


def _estimate_sample_bytes(sample: Sample) -> int:
    """估算单条样本及索引条目占用的确定性内存字节数。"""
    value = sample.value
    value_bytes = 8
    if isinstance(value, int) and not isinstance(value, bool):
        value_bytes = max(8, (value.bit_length() + 7) // 8 + 28)
    return ESTIMATED_SAMPLE_BASE_BYTES + len(sample.channel_id.encode("utf-8")) + value_bytes


def _estimate_batch_meta_bytes(boundary_reason: str | None) -> int:
    """估算单条批次元数据占用的确定性内存字节数。"""
    reason_bytes = 0 if boundary_reason is None else len(boundary_reason.encode("utf-8"))
    return ESTIMATED_BATCH_META_BASE_BYTES + reason_bytes


def _estimate_boundary_bytes(boundary: SessionBoundary) -> int:
    """估算单条动态会话边界记录占用的确定性内存字节数。"""
    return (
        ESTIMATED_BOUNDARY_BASE_BYTES
        + len(boundary.kind.encode("utf-8"))
        + len(boundary.reason.encode("utf-8"))
    )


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
    """内部样本索引条目，关联原始样本、批次到达序号与字节估算。"""

    sample: Sample
    batch_index: int
    batch_seq: int
    estimated_bytes: int


@dataclass
class _BatchMeta:
    """记录已接收批次的断点、残留样本数与时间范围元数据。"""

    batch_index: int
    batch_seq: int
    received_at: float | None
    discontinuous: bool
    boundary_reason: str | None
    first_timestamp: float | None
    remaining_samples: int
    estimated_bytes: int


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


def _nullable_float_list(arr: np.ndarray) -> list[float | None]:
    """将含 NaN 缺失标记的浮点数组转换为严格兼容 JSON（allow_nan=False）的列表。"""
    return [None if math.isnan(v) else float(v) for v in arr.tolist()]


@dataclass(frozen=True)
class ChannelSeries:
    """冻结窗口内单个通道的只读 NumPy 序列、多时间来源数组与无损原始值。"""

    channel: Channel
    timestamps: np.ndarray
    values: np.ndarray
    raw_values: tuple[SampleValue | None, ...]
    valid_mask: np.ndarray
    missing_mask: np.ndarray
    batch_seqs: np.ndarray
    host_received_at: np.ndarray
    probe_read_at: np.ndarray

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

    def time_records_dict(self) -> dict[str, object]:
        """导出该通道全部时间来源（主时间戳、探针读取时间、宿主接收时间）的深拷贝列表。"""
        return {
            "timestamps": [float(v) for v in self.timestamps.tolist()],
            "probe_read_at": _nullable_float_list(self.probe_read_at),
            "host_received_at": _nullable_float_list(self.host_received_at),
        }

    def to_numpy(self, *, valid_only: bool = False) -> dict[str, np.ndarray]:
        """导出只读 NumPy 数组视图，区分主时间戳、探针读取时间与宿主接收时间。"""
        if not valid_only:
            return {
                "timestamps": self.timestamps,
                "values": self.values,
                "valid": self.valid_mask,
                "missing": self.missing_mask,
                "batch_seqs": self.batch_seqs,
                "probe_read_at": self.probe_read_at,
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
            "probe_read_at": _readonly_array(self.probe_read_at[mask], np.float64),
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
            "time_sources": {
                "clock_source": self.session.clock_source,
                "time_unit": self.session.time_unit,
                "channels": {cid: s.time_records_dict() for cid, s in self.series.items()},
            },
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
    probe_read = _readonly_array(
        [
            np.nan if e.sample.probe_read_at is None else e.sample.probe_read_at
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
        probe_read_at=probe_read,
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
    min_seq: int | None,
    max_seq: int | None,
) -> bool:
    """判断会话级边界是否应纳入当前冻结窗口（支持设备时间戳或逻辑序号闭区间关联）。"""
    if unbounded:
        return True
    if (
        item.batch_seq is not None
        and min_seq is not None
        and max_seq is not None
        and min_seq <= item.batch_seq <= max_seq
    ):
        return True
    if item.timestamp is not None:
        return _timestamp_in_span(item.timestamp, low, high)
    return False


def _collect_window_boundaries(
    session_boundaries: Sequence[SessionBoundary],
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

    boundaries: list[SessionBoundary] = [
        item
        for item in session_boundaries
        if _session_boundary_matches(
            item,
            unbounded=unbounded,
            low=low,
            high=high,
            min_seq=min_seq,
            max_seq=max_seq,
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
    *,
    cache_evicted: bool = False,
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
        use_observed_start = observed_since is not None and not cache_evicted
        default_start = observed_since if use_observed_start else series.time_range[0]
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
    cache_evicted: bool = False,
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
        grid = sampling_grid_bounds(
            series, start_bound, end_bound, last_n, cache_evicted=cache_evicted
        )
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
    cache_evicted: bool = False,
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
            cache_evicted=cache_evicted,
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
    """维护单个观测会话的数据批次序列，支持总缓存预算、有界去重与深度不可变冻结快照。"""

    def __init__(
        self,
        source: Source,
        *,
        max_dedup_entries: int | None = DEFAULT_MAX_DEDUP_ENTRIES,
        cache_budget: CacheBudget | None = None,
    ) -> None:
        if cache_budget is None:
            invalid_cap = max_dedup_entries is not None and (
                isinstance(max_dedup_entries, bool)
                or not isinstance(max_dedup_entries, int)
                or max_dedup_entries <= 0
            )
            if invalid_cap:
                raise ValueError(f"max_dedup_entries 必须为正整数或 None：{max_dedup_entries}")
            resolved_budget = CacheBudget(max_dedup_entries=max_dedup_entries)
        else:
            if not isinstance(cache_budget, CacheBudget):
                raise ValueError("cache_budget 必须为 CacheBudget 实例或 None")
            resolved_budget = cache_budget

        self._budget = resolved_budget
        self._effective_max_dedup = resolved_budget.effective_dedup_limit()
        self._effective_max_boundaries = resolved_budget.effective_boundary_limit()
        self._effective_max_batch_meta = resolved_budget.effective_batch_meta_limit()
        self._dataset_id = source.dataset_id
        self._source_ref = source.source_ref
        self._session = source.session
        self._channels: Mapping[str, Channel] = MappingProxyType(dict(source.channels))
        self._entries_by_channel: dict[str, deque[_StoredEntry]] = {
            cid: deque() for cid in self._channels
        }
        self._global_sample_order: deque[str] = deque()
        self._batches_meta: deque[_BatchMeta] = deque()
        self._batches_meta_by_index: dict[int, _BatchMeta] = {}
        self._next_batch_index = 0
        self._extra_boundaries: deque[SessionBoundary] = deque()
        self._batch_digests_by_seq: dict[int, str] = {}
        self._active_seq_heap: list[int] = []
        self._evicted_seq_watermark: int | None = None
        self._sample_bytes = 0
        self._batch_meta_bytes = 0
        self._boundary_bytes = 0
        self._evicted_sample_count = 0
        self._evicted_batch_count = 0
        self._evicted_dedup_count = 0
        self._evicted_boundary_count = 0
        self._total_accepted_batches = 0
        self._total_accepted_samples = 0
        self._retransmit_count = 0

        for batch in source.read_batches():
            self._append_batch_impl(batch)

    @property
    def cache_budget(self) -> CacheBudget:
        """返回数据流生效的总缓存预算配置。"""
        return self._budget

    def _external_metadata_bytes(self) -> int:
        """返回关联外部跟踪器保留元数据的估算字节数（子类可覆盖）。"""
        return 0

    @property
    def estimated_bytes(self) -> int:
        """返回当前缓存样本、批次元数据、动态边界、去重摘要与外部跟踪器的估算总字节数。"""
        dedup_bytes = len(self._batch_digests_by_seq) * ESTIMATED_DEDUP_ENTRY_BYTES
        return (
            self._sample_bytes
            + self._batch_meta_bytes
            + self._boundary_bytes
            + dedup_bytes
            + self._external_metadata_bytes()
        )

    @property
    def sample_count(self) -> int:
        """返回当前缓存中保留的样本总数。"""
        return len(self._global_sample_order)

    @property
    def dedup_entry_count(self) -> int:
        """返回当前保留在去重窗口内的批次摘要条数。"""
        return len(self._batch_digests_by_seq)

    @property
    def retransmit_count(self) -> int:
        """返回累计识别的幂等重传批次数。"""
        return self._retransmit_count

    @property
    def evicted_seq_watermark(self) -> int | None:
        """返回已被去重窗口淘汰的最大批次序号水位线，未发生淘汰时为 None。"""
        return self._evicted_seq_watermark

    @property
    def boundaries(self) -> tuple[SessionBoundary, ...]:
        """返回会话自带边界与当前保留的动态边界元组。"""
        return self._session.boundaries + tuple(self._extra_boundaries)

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

    def cache_usage(self) -> CacheUsage:
        """返回当前总缓存占用、跟踪器元数据计费与淘汰统计快照。"""
        tracker_bytes = self._external_metadata_bytes()
        return CacheUsage(
            sample_count=len(self._global_sample_order),
            retained_batch_count=len(self._batches_meta),
            dedup_entry_count=len(self._batch_digests_by_seq),
            boundary_count=len(self._extra_boundaries),
            estimated_bytes=self.estimated_bytes,
            tracker_metadata_bytes=tracker_bytes,
            max_bytes=self._budget.max_bytes,
            max_samples=self._budget.max_samples,
            max_dedup_entries=self._effective_max_dedup,
            max_boundaries=self._effective_max_boundaries,
            evicted_sample_count=self._evicted_sample_count,
            evicted_batch_count=self._evicted_batch_count,
            evicted_dedup_count=self._evicted_dedup_count,
            evicted_boundary_count=self._evicted_boundary_count,
            total_accepted_batch_count=self._total_accepted_batches,
            total_accepted_sample_count=self._total_accepted_samples,
            retransmit_count=self.retransmit_count,
        )

    def _oldest_retained_batch_index(self) -> int | None:
        """返回当前缓存中最旧残留样本所属批次索引，无样本时返回 None。"""
        if not self._global_sample_order:
            return None
        oldest_cid = self._global_sample_order[0]
        return self._entries_by_channel[oldest_cid][0].batch_index

    def _pop_oldest_batch_meta(self) -> bool:
        """弹出最旧的一条批次元数据并扣减估算字节数。"""
        if not self._batches_meta:
            return False
        evicted = self._batches_meta.popleft()
        self._batches_meta_by_index.pop(evicted.batch_index, None)
        self._batch_meta_bytes -= evicted.estimated_bytes
        self._evicted_batch_count += 1
        return True

    def _pop_oldest_dedup_entry(self) -> bool:
        """弹出最小批次序号的去重摘要并推进淘汰水位线。"""
        if not self._active_seq_heap:
            return False
        evicted_seq = heapq.heappop(self._active_seq_heap)
        self._batch_digests_by_seq.pop(evicted_seq, None)
        self._evicted_seq_watermark = evicted_seq
        self._evicted_dedup_count += 1
        return True

    def _pop_oldest_boundary(self) -> bool:
        """弹出最旧的一条动态边界记录并扣减估算字节数。"""
        if not self._extra_boundaries:
            return False
        evicted = self._extra_boundaries.popleft()
        self._boundary_bytes -= _estimate_boundary_bytes(evicted)
        self._evicted_boundary_count += 1
        return True

    def _prune_evicted_leading_batches(self) -> None:
        """清理早于当前最旧样本的已清空批次元数据，防止元信息累积。"""
        oldest_idx = self._oldest_retained_batch_index()
        while self._batches_meta:
            head = self._batches_meta[0]
            if head.remaining_samples > 0:
                break
            is_older_than_samples = oldest_idx is not None and head.batch_index < oldest_idx
            if not is_older_than_samples and head.discontinuous:
                break
            self._pop_oldest_batch_meta()

    def _evict_oldest_sample(self) -> bool:
        """按全局到达顺序淘汰最旧的一条样本并同步批次元数据。"""
        if not self._global_sample_order:
            return False
        cid = self._global_sample_order.popleft()
        entry = self._entries_by_channel[cid].popleft()
        self._sample_bytes -= entry.estimated_bytes
        self._evicted_sample_count += 1
        meta = self._batches_meta_by_index.get(entry.batch_index)
        if meta is not None and meta.remaining_samples > 0:
            meta.remaining_samples -= 1
        self._prune_evicted_leading_batches()
        return True

    def _over_budget(self) -> bool:
        """判断当前样本数或总估算字节数是否超出缓存预算。"""
        over_samples = (
            self._budget.max_samples is not None
            and len(self._global_sample_order) > self._budget.max_samples
        )
        over_bytes = (
            self._budget.max_bytes is not None
            and self.estimated_bytes > self._budget.max_bytes
        )
        return over_samples or over_bytes

    def _evict_one_unit(self) -> bool:
        """优先淘汰最旧样本，无样本时依次淘汰最旧批次元数据、边界与去重摘要。"""
        if self._evict_oldest_sample():
            return True
        if self._pop_oldest_batch_meta():
            return True
        if self._pop_oldest_boundary():
            return True
        if len(self._batch_digests_by_seq) > 1:
            return self._pop_oldest_dedup_entry()
        return False

    def _enforce_budget(self) -> None:
        """执行样本、批次元数据、动态边界与去重记录的有界淘汰。"""
        while len(self._batch_digests_by_seq) > self._effective_max_dedup:
            self._pop_oldest_dedup_entry()

        while len(self._extra_boundaries) > self._effective_max_boundaries:
            self._pop_oldest_boundary()

        while len(self._batches_meta) > self._effective_max_batch_meta:
            if self._batches_meta[0].remaining_samples > 0 and self._evict_oldest_sample():
                continue
            if not self._pop_oldest_batch_meta():
                break

        while self._over_budget():
            if not self._evict_one_unit():
                break

    def _clear_buffers(self) -> None:
        """释放当前数据流持有的全部样本、批次元数据、边界与去重结构（不影响已冻结窗口）。"""
        for entries in self._entries_by_channel.values():
            entries.clear()
        self._global_sample_order.clear()
        self._batches_meta.clear()
        self._batches_meta_by_index.clear()
        self._extra_boundaries.clear()
        self._batch_digests_by_seq.clear()
        self._active_seq_heap.clear()
        self._sample_bytes = 0
        self._batch_meta_bytes = 0
        self._boundary_bytes = 0

    def record_boundary(self, boundary: SessionBoundary) -> None:
        """记录运行期动态边界事件（如游标过期、历史清空或会话切换）并维持预算有界。"""
        self._extra_boundaries.append(boundary)
        self._boundary_bytes += _estimate_boundary_bytes(boundary)
        self._enforce_budget()

    def _validate_single_batch(
        self,
        batch: Batch,
        staged_digests: dict[int, str],
    ) -> str | None:
        """校验单条批次是否可安全提交；若为幂等重传返回 None，否则返回摘要。"""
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

        digest = batch_payload_signature(batch, self._channels)
        existing_digest = staged_digests.get(batch.batch_seq)
        if existing_digest is None:
            existing_digest = self._batch_digests_by_seq.get(batch.batch_seq)
        if existing_digest is not None:
            if existing_digest == digest:
                return None
            raise ValueError(
                f"重复批次序号 batch_seq={batch.batch_seq} 与已接收批次内容冲突"
            )
        staged_digests[batch.batch_seq] = digest
        return digest

    def _validate_batches_for_append(self, batches: Sequence[Batch]) -> None:
        """无副作用地预校验整批候选批次，供实时拉取提交前实现两阶段原子性。"""
        staged_digests: dict[int, str] = {}
        for batch in batches:
            self._validate_single_batch(batch, staged_digests)

    def _append_batch_impl(self, batch: Batch) -> None:
        """校验会话、通道与幂等批次序号后追加数据，按总预算滚动淘汰且不影响已冻结窗口。"""
        digest = self._validate_single_batch(batch, {})
        if digest is None:
            self._retransmit_count += 1
            return

        self._batch_digests_by_seq[batch.batch_seq] = digest
        heapq.heappush(self._active_seq_heap, batch.batch_seq)
        batch_index = self._next_batch_index
        self._next_batch_index += 1
        first_ts = batch.samples[0].timestamp if batch.samples else None
        meta_bytes = _estimate_batch_meta_bytes(batch.boundary_reason)
        meta = _BatchMeta(
            batch_index=batch_index,
            batch_seq=batch.batch_seq,
            received_at=batch.received_at,
            discontinuous=batch.discontinuous,
            boundary_reason=batch.boundary_reason,
            first_timestamp=first_ts,
            remaining_samples=len(batch.samples),
            estimated_bytes=meta_bytes,
        )
        self._batches_meta.append(meta)
        self._batches_meta_by_index[batch_index] = meta
        self._batch_meta_bytes += meta_bytes
        self._total_accepted_batches += 1

        for sample in batch.samples:
            entry_bytes = _estimate_sample_bytes(sample)
            entry = _StoredEntry(
                sample=sample,
                batch_index=batch_index,
                batch_seq=batch.batch_seq,
                estimated_bytes=entry_bytes,
            )
            self._entries_by_channel[sample.channel_id].append(entry)
            self._global_sample_order.append(sample.channel_id)
            self._sample_bytes += entry_bytes
            self._total_accepted_samples += 1

        self._enforce_budget()

    def append_batch(self, batch: Batch) -> None:
        """向数据流追加新批次（适用于离线录制或受控数据流）。"""
        self._append_batch_impl(batch)

    def _extra_window_quality_flags(self) -> tuple[QualityFlag, ...]:
        """返回需附加到冻结窗口的流级质量标记（子类可覆盖以标记 stale）。"""
        return ()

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
            self.boundaries,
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
        valid_fraction, coverage, coverage_computable, base_quality_flags = (
            evaluate_series_coverage_and_quality(
                tuple(series_map.values()),
                has_discontinuity=has_discontinuity,
                start_bound=start_bound,
                end_bound=end_bound,
                last_n=last_n,
                cache_evicted=self._evicted_sample_count > 0,
            )
        )
        quality_flags = merge_quality_flags(base_quality_flags, self._extra_window_quality_flags())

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
