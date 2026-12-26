"""公开实验运行接口与可追溯基础统计分析。"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType

import numpy as np

from emberlab.channels import ChannelMap
from emberlab.damping import (
    DEFAULT_MIN_CYCLES,
    DampingEstimationResult,
    PhysicalConstraints,
    estimate_free_decay_damping,
)
from emberlab.data import Batch, Channel, QualityFlag, Session, SessionBoundary, Source
from emberlab.identification import (
    FirstOrderIdentificationResult,
    FirstOrderModel,
    identify_first_order_model,
)
from emberlab.io_validation import (
    AlignmentMethod,
    AnchorRole,
    IOValidationResult,
    LoopMode,
    validate_window_io,
)
from emberlab.live_stream import (
    DEFAULT_PULL_MAX_BATCHES,
    DEFAULT_PULL_MAX_SAMPLES,
    DEFAULT_PULL_TIMEOUT_MS,
    BridgeLiveSource,
    LiveDataStream,
    LivePullStepResult,
)
from emberlab.model_validation import (
    IdentifiableResult,
    InitialOutputMode,
    ModelValidationResult,
    ValidationThresholds,
    validate_holdout_model,
)
from emberlab.pid import (
    MetricEvaluationConfig,
    ModelGateInput,
    PIDControllerDefinition,
    PIDInitialState,
    PIDScenario,
    PIDSimulationResult,
    simulate_pid_baseline,
)
from emberlab.pid_tuning import (
    PIDHardConstraints,
    PIDObjectiveConfig,
    PIDSearchBounds,
    PIDSearchConfig,
    PIDTuningResult,
    tune_pid_candidates,
)
from emberlab.window import (
    CacheBudget,
    CacheUsage,
    ChannelSeries,
    DataStream,
    Window,
    evaluate_channel_coverage_and_quality,
    evaluate_series_coverage_and_quality,
    freeze_value,
    merge_quality_flags,
    thaw_value,
)

STATISTICS_METHOD = "basic_statistics"
STATISTICS_ALGORITHM_VERSION = "0.1.0"
FLOAT64_EXACT_INT_LIMIT = 2**53


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _normalize_optional_channels(channels: Sequence[str] | None) -> tuple[str, ...] | None:
    """规整并校验可选通道列表。"""
    if channels is None:
        return None
    if isinstance(channels, str):
        raise ValueError("channels 必须为通道标识序列而非单个字符串")
    normalized = tuple(dict.fromkeys(channels))
    if not normalized:
        raise ValueError("channels 不能为空序列")
    return normalized


@dataclass(frozen=True)
class Experiment:
    """实验定义，描述问题名称、默认通道与配置。"""

    name: str
    channels: tuple[str, ...] | None = None
    description: str = ""
    config: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验实验名称并深度冻结通道及配置字段。"""
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("实验名称必须为非空字符串")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "channels", _normalize_optional_channels(self.channels))
        object.__setattr__(self, "config", freeze_value(dict(self.config)))

    def create_run(
        self,
        source: Source,
        *,
        run_id: str | None = None,
        cache_budget: CacheBudget | None = None,
    ) -> Run:
        """基于当前实验定义与数据源创建一次可追溯运行。"""
        return Run(source=source, experiment=self, run_id=run_id, cache_budget=cache_budget)


@dataclass(frozen=True)
class ChannelStatistics:
    """单个通道在冻结窗口内的基础统计量、单通道覆盖率与质量诊断。"""

    channel_id: str
    unit: str | None
    count: int
    valid_count: int
    missing_count: int
    invalid_count: int
    mean: float | None
    std: float | None
    min: float | None
    max: float | None
    time_range: tuple[float, float] | None
    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    expected_sample_count: int | None
    covered_sample_count: int | None
    quality_flags: tuple[QualityFlag, ...]
    diagnostics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "channel_id": self.channel_id,
            "unit": self.unit,
            "count": self.count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "invalid_count": self.invalid_count,
            "mean": self.mean,
            "std": self.std,
            "min": self.min,
            "max": self.max,
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "valid_fraction": self.valid_fraction,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "expected_sample_count": self.expected_sample_count,
            "covered_sample_count": self.covered_sample_count,
            "quality_flags": list(self.quality_flags),
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class AnalysisResult:
    """记录统计结果、单位、有效数据区间、假设、诊断及完整可复现输入溯源。"""

    result_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    dataset_id: str | None
    source_ref: str
    session: Session
    window_snapshot_id: str
    channels: tuple[str, ...]
    channel_definitions: Mapping[str, Channel]
    selection: Mapping[str, object]
    window_selection: Mapping[str, object]
    boundaries: tuple[SessionBoundary, ...]
    time_range: tuple[float, float] | None
    batch_seqs: tuple[int, ...]
    sample_count: int
    valid_count: int
    missing_count: int
    valid_fraction: float | None
    coverage: float | None
    coverage_computable: bool
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    statistics: Mapping[str, ChannelStatistics]
    created_at: str

    def __post_init__(self) -> None:
        """深度冻结结果映射与序列字段。"""
        object.__setattr__(
            self,
            "channel_definitions",
            MappingProxyType(dict(self.channel_definitions)),
        )
        object.__setattr__(self, "selection", freeze_value(dict(self.selection)))
        object.__setattr__(
            self,
            "window_selection",
            freeze_value(dict(self.window_selection)),
        )
        object.__setattr__(self, "boundaries", tuple(self.boundaries))
        object.__setattr__(self, "statistics", MappingProxyType(dict(self.statistics)))

    @property
    def session_id(self) -> str:
        """便捷访问观测会话标识。"""
        return self.session.session_id

    @property
    def clock_source(self) -> str:
        """便捷访问时间戳时钟来源。"""
        return self.session.clock_source

    @property
    def time_unit(self) -> str:
        """便捷访问时间戳单位。"""
        return self.session.time_unit

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、可 JSON 序列化的完整可复现结果字典。"""
        return {
            "result_id": self.result_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session_id": self.session.session_id,
            "clock_source": self.session.clock_source,
            "time_unit": self.session.time_unit,
            "session": self.session.to_dict(),
            "window_snapshot_id": self.window_snapshot_id,
            "channels": list(self.channels),
            "channel_definitions": {
                cid: ch.to_dict() for cid, ch in self.channel_definitions.items()
            },
            "selection": thaw_value(self.selection),
            "window_selection": thaw_value(self.window_selection),
            "boundaries": [b.to_dict() for b in self.boundaries],
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "batch_seqs": list(self.batch_seqs),
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "valid_fraction": self.valid_fraction,
            "coverage": self.coverage,
            "coverage_computable": self.coverage_computable,
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "statistics": {cid: stat.to_dict() for cid, stat in self.statistics.items()},
            "created_at": self.created_at,
        }


def _split_float64_convertible(
    raw_values: Sequence[object],
) -> tuple[list[float], list[object], int]:
    """将有效原始值安全转换为有限 float64，分离超出范围的超大整数而不抛 OverflowError。"""
    floats: list[float] = []
    convertible_raw: list[object] = []
    unconvertible = 0
    for val in raw_values:
        try:
            numeric = float(val)  # type: ignore[arg-type]
        except OverflowError:
            unconvertible += 1
            continue
        if not math.isfinite(numeric):
            unconvertible += 1
            continue
        floats.append(numeric)
        convertible_raw.append(val)
    return (floats, convertible_raw, unconvertible)


def _compute_channel_statistics(
    series: ChannelSeries,
    *,
    has_discontinuity: bool,
    start_bound: float | None,
    end_bound: float | None,
    last_n: int | None,
) -> ChannelStatistics:
    """对单通道只读序列核算统计量，并收集缺失、无效、不可换算大整数与类型/单位诊断。"""
    count = series.sample_count
    missing_count = series.missing_count
    invalid_count = series.invalid_count
    diagnostics: list[str] = []

    summary = evaluate_channel_coverage_and_quality(
        series,
        has_discontinuity=has_discontinuity,
        start_bound=start_bound,
        end_bound=end_bound,
        last_n=last_n,
    )

    if missing_count > 0:
        diagnostics.append(f"存在 {missing_count} 条缺失样本，已从数值统计中排除。")
    if invalid_count > 0:
        diagnostics.append(f"存在 {invalid_count} 条无效样本，已从数值统计中排除。")
    if has_discontinuity:
        diagnostics.append("窗口包含采样断点，统计量跨断点区间仅供参考。")
    if (
        start_bound is not None
        and series.channel.observed_since is not None
        and start_bound < series.channel.observed_since
    ):
        diagnostics.append(
            "请求起点早于通道观测起点 observed_since，仅对观测起点之后区间计算采样覆盖率。"
        )
    if (
        summary.coverage_computable
        and summary.expected_sample_count is not None
        and summary.covered_sample_count is not None
        and summary.covered_sample_count < summary.expected_sample_count
    ):
        diagnostics.append(
            f"按期望采样间隔 {series.channel.expected_interval} 推算应有 "
            f"{summary.expected_sample_count} 个采样点，有效覆盖 "
            f"{summary.covered_sample_count} 个，存在未记录时间戳缺口或缺失样本。"
        )
    missing_interval = (
        not summary.coverage_computable
        and not has_discontinuity
        and series.channel.expected_interval is None
    )
    if missing_interval:
        diagnostics.append("通道未声明期望采样间隔，采样覆盖率不可计算。")
    if series.channel.unit is None:
        diagnostics.append("通道缺少已确认单位，统计量不附加物理量纲。")

    valid_raw = series.valid_raw_values()
    floats, convertible_raw, unconvertible_count = _split_float64_convertible(valid_raw)
    effective_valid_count = len(floats)
    effective_invalid_count = invalid_count + unconvertible_count
    effective_valid_fraction = (effective_valid_count / count) if count > 0 else None

    flags: list[QualityFlag] = list(summary.quality_flags)
    if unconvertible_count > 0:
        diagnostics.append(
            f"存在 {unconvertible_count} 条超出 float64 有限范围的超大整数样本，"
            "已保留原值并从浮点统计中排除。"
        )
        flags = [f for f in flags if f != "valid"]
        if "invalid" not in flags:
            flags.append("invalid")

    if effective_valid_count == 0:
        diagnostics.append("有效样本数为 0，无法计算均值、极值与标准差。")
        flags = [f for f in flags if f != "valid"]
        if "insufficient" not in flags:
            flags.append("insufficient")
        return ChannelStatistics(
            channel_id=series.channel.channel_id,
            unit=series.channel.unit,
            count=count,
            valid_count=0,
            missing_count=missing_count,
            invalid_count=effective_invalid_count,
            mean=None,
            std=None,
            min=None,
            max=None,
            time_range=series.time_range,
            valid_fraction=effective_valid_fraction,
            coverage=summary.coverage,
            coverage_computable=summary.coverage_computable,
            expected_sample_count=summary.expected_sample_count,
            covered_sample_count=summary.covered_sample_count,
            quality_flags=tuple(flags),
            diagnostics=tuple(diagnostics),
        )

    if any(isinstance(v, bool) for v in convertible_raw):
        diagnostics.append("布尔通道按 True=1.0 / False=0.0 换算后计算数值统计。")
    if any(
        isinstance(v, int) and not isinstance(v, bool) and abs(v) > FLOAT64_EXACT_INT_LIMIT
        for v in convertible_raw
    ):
        diagnostics.append("样本包含超出 float64 精确整数范围的大整数，统计结果存在浮点舍入。")

    numeric = np.asarray(floats, dtype=np.float64)
    mean_val = float(np.mean(numeric))
    min_val = float(np.min(numeric))
    max_val = float(np.max(numeric))
    std_val: float | None = None
    if effective_valid_count >= 2:
        std_val = float(np.std(numeric, ddof=1))
    else:
        diagnostics.append("有效样本不足 2 条，未计算样本标准差（ddof=1）。")

    return ChannelStatistics(
        channel_id=series.channel.channel_id,
        unit=series.channel.unit,
        count=count,
        valid_count=effective_valid_count,
        missing_count=missing_count,
        invalid_count=effective_invalid_count,
        mean=mean_val,
        std=std_val,
        min=min_val,
        max=max_val,
        time_range=series.time_range,
        valid_fraction=effective_valid_fraction,
        coverage=summary.coverage,
        coverage_computable=summary.coverage_computable,
        expected_sample_count=summary.expected_sample_count,
        covered_sample_count=summary.covered_sample_count,
        quality_flags=tuple(flags),
        diagnostics=tuple(diagnostics),
    )


class Run:
    """单次实验运行实例，绑定数据源会话并记录冻结窗口与分析结果。"""

    def __init__(
        self,
        *,
        source: Source,
        experiment: Experiment,
        run_id: str | None = None,
        cache_budget: CacheBudget | None = None,
    ) -> None:
        if experiment.channels is not None:
            unknown = [cid for cid in experiment.channels if cid not in source.channels]
            if unknown:
                raise ValueError(f"实验请求的通道在数据源中不存在：{', '.join(unknown)}")
        if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
            raise ValueError("run_id 必须为非空字符串或 None")

        self._run_id = run_id.strip() if run_id is not None else f"run-{uuid.uuid4().hex[:12]}"
        self._experiment = experiment
        self._stream: DataStream = (
            LiveDataStream(source, cache_budget=cache_budget)
            if isinstance(source, BridgeLiveSource)
            else DataStream(source, cache_budget=cache_budget)
        )
        self._windows: list[Window] = []
        self._windows_by_id: dict[str, Window] = {}
        self._results: list[AnalysisResult] = []
        self._io_validations: list[IOValidationResult] = []
        self._io_validations_by_id: dict[str, IOValidationResult] = {}
        self._first_order_identifications: list[FirstOrderIdentificationResult] = []
        self._damping_estimations: list[DampingEstimationResult] = []
        self._model_validations: list[ModelValidationResult] = []
        self._pid_simulations: list[PIDSimulationResult] = []
        self._pid_tunings: list[PIDTuningResult] = []
        self._created_at = _utc_now_iso()

    @property
    def run_id(self) -> str:
        """返回本次运行的唯一标识。"""
        return self._run_id

    @property
    def experiment(self) -> Experiment:
        """返回本次运行绑定的实验定义。"""
        return self._experiment

    @property
    def dataset_id(self) -> str | None:
        """返回底层数据集稳定标识。"""
        return self._stream.dataset_id

    @property
    def source_ref(self) -> str:
        """返回数据源的可追溯引用标识。"""
        return self._stream.source_ref

    @property
    def session(self) -> Session:
        """返回本次运行绑定的观测会话。"""
        return self._stream.session

    @property
    def stream(self) -> DataStream:
        """返回底层数据流对象。"""
        return self._stream

    @property
    def windows(self) -> tuple[Window, ...]:
        """返回本次运行冻结过的窗口快照历史。"""
        return tuple(self._windows)

    @property
    def results(self) -> tuple[AnalysisResult, ...]:
        """返回本次运行产出的分析结果历史。"""
        return tuple(self._results)

    @property
    def io_validations(self) -> tuple[IOValidationResult, ...]:
        """返回本次运行产出的 I/O 校验与对齐结果历史。"""
        return tuple(self._io_validations)

    @property
    def first_order_identifications(self) -> tuple[FirstOrderIdentificationResult, ...]:
        """返回本次运行产出的一阶系统辨识结果历史。"""
        return tuple(self._first_order_identifications)

    @property
    def damping_estimations(self) -> tuple[DampingEstimationResult, ...]:
        """返回本次运行产出的自由衰减阻尼估计结果历史。"""
        return tuple(self._damping_estimations)

    @property
    def model_validations(self) -> tuple[ModelValidationResult, ...]:
        """返回本次运行产出的独立留出模型验证结果历史。"""
        return tuple(self._model_validations)

    @property
    def pid_simulations(self) -> tuple[PIDSimulationResult, ...]:
        """返回本次运行产出的 PID 基线仿真结果历史。"""
        return tuple(self._pid_simulations)

    @property
    def pid_tunings(self) -> tuple[PIDTuningResult, ...]:
        """返回本次运行产出的自动 PID 候选整定结果历史。"""
        return tuple(self._pid_tunings)

    @property
    def created_at(self) -> str:
        """返回运行创建时间戳（UTC ISO 8601）。"""
        return self._created_at

    def append_batch(self, batch: Batch) -> None:
        """向当前运行的数据流追加新批次，不影响已冻结快照。"""
        self._stream.append_batch(batch)

    def cache_usage(self) -> CacheUsage:
        """返回当前运行数据流的缓存预算与淘汰统计快照。"""
        return self._stream.cache_usage()

    def pull_once(
        self,
        *,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = DEFAULT_PULL_TIMEOUT_MS,
        cursor: str | None = None,
        request_timeout_s: float | None = None,
    ) -> LivePullStepResult:
        """从绑定的实时契约源拉取一轮增量批次（仅适用于实时数据源）。"""
        if not isinstance(self._stream, LiveDataStream):
            raise ValueError("当前运行绑定的不是实时契约数据源，无法执行 pull_once")
        return self._stream.pull_once(
            max_batches=max_batches,
            max_samples=max_samples,
            timeout_ms=timeout_ms,
            cursor=cursor,
            request_timeout_s=request_timeout_s,
        )

    def pull_available(
        self,
        *,
        max_pulls: int = 8,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = 0,
        request_timeout_s: float | None = None,
    ) -> tuple[LivePullStepResult, ...]:
        """连续拉取当前可用增量批次（仅适用于实时数据源）。"""
        if not isinstance(self._stream, LiveDataStream):
            raise ValueError("当前运行绑定的不是实时契约数据源，无法执行 pull_available")
        return self._stream.pull_available(
            max_pulls=max_pulls,
            max_batches=max_batches,
            max_samples=max_samples,
            timeout_ms=timeout_ms,
            request_timeout_s=request_timeout_s,
        )

    def freeze_window(
        self,
        *,
        channels: Sequence[str] | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        last_n: int | None = None,
    ) -> Window:
        """选择通道与区间并冻结不可变快照，同时纳入本次运行溯源历史。"""
        target_channels = channels if channels is not None else self._experiment.channels
        window = self._stream.freeze_window(
            channels=target_channels,
            start_time=start_time,
            end_time=end_time,
            last_n=last_n,
            run_id=self._run_id,
        )
        self._windows.append(window)
        self._windows_by_id[window.snapshot_id] = window
        return window

    def _resolve_stat_channels(
        self,
        window: Window,
        channels: Sequence[str] | None,
    ) -> tuple[str, ...]:
        """校验统计请求涉及的通道均存在于冻结窗口中。"""
        if channels is None:
            return tuple(window.series.keys())
        normalized = _normalize_optional_channels(channels)
        assert normalized is not None
        unknown = [cid for cid in normalized if cid not in window.series]
        if unknown:
            raise ValueError(f"冻结窗口不包含指定通道：{', '.join(unknown)}")
        return normalized

    def compute_statistics(
        self,
        window: Window,
        *,
        channels: Sequence[str] | None = None,
    ) -> AnalysisResult:
        """基于本运行冻结的窗口核算统计量，并记录完整可复现输入溯源与诊断。"""
        owned = self._windows_by_id.get(window.snapshot_id)
        if owned is None or owned is not window:
            raise ValueError(f"窗口快照 {window.snapshot_id} 不属于当前运行 {self._run_id}")

        selected_ids = self._resolve_stat_channels(window, channels)
        has_discontinuity = any(b.kind == "discontinuous" for b in window.boundaries)
        raw_start = window.selection.get("start_time")
        raw_end = window.selection.get("end_time")
        raw_last_n = window.selection.get("last_n")
        start_bound = raw_start if isinstance(raw_start, float) else None
        end_bound = raw_end if isinstance(raw_end, float) else None
        is_valid_last_n = isinstance(raw_last_n, int) and not isinstance(raw_last_n, bool)
        last_n = raw_last_n if is_valid_last_n else None

        stats_map: dict[str, ChannelStatistics] = {}
        diagnostics: list[str] = []
        time_mins: list[float] = []
        time_maxs: list[float] = []
        selected_seqs: set[int] = set()
        selected_series: list[ChannelSeries] = []

        for cid in selected_ids:
            series = window.series[cid]
            selected_series.append(series)
            stat = _compute_channel_statistics(
                series,
                has_discontinuity=has_discontinuity,
                start_bound=start_bound,
                end_bound=end_bound,
                last_n=last_n,
            )
            stats_map[cid] = stat
            for msg in stat.diagnostics:
                diagnostics.append(f"[{cid}] {msg}")
            if series.time_range is not None:
                time_mins.append(series.time_range[0])
                time_maxs.append(series.time_range[1])
            for seq in series.batch_seqs.tolist():
                selected_seqs.add(int(seq))

        # 沿用窗口按到达顺序投影的批次序号，避免受通道顺序影响。
        ordered_seqs = tuple(seq for seq in window.batch_seqs if seq in selected_seqs)
        sample_count = sum(stat.count for stat in stats_map.values())
        valid_count = sum(stat.valid_count for stat in stats_map.values())
        missing_count = sum(stat.missing_count for stat in stats_map.values())
        _raw_valid_fraction, coverage, coverage_computable, base_flags = (
            evaluate_series_coverage_and_quality(
                selected_series,
                has_discontinuity=has_discontinuity,
                start_bound=start_bound,
                end_bound=end_bound,
                last_n=last_n,
            )
        )
        valid_fraction = (valid_count / sample_count) if sample_count > 0 else None
        extra_flags = [flag for stat in stats_map.values() for flag in stat.quality_flags]
        if "stale" in window.quality_flags:
            extra_flags.append("stale")
        quality_flags = merge_quality_flags(base_flags, extra_flags)

        effective_selection = {
            "channels": selected_ids,
            "start_time": start_bound,
            "end_time": end_bound,
            "last_n": last_n,
        }
        result = AnalysisResult(
            result_id=f"res-{uuid.uuid4().hex[:12]}",
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            method=STATISTICS_METHOD,
            algorithm_version=STATISTICS_ALGORITHM_VERSION,
            dataset_id=window.dataset_id,
            source_ref=window.source_ref,
            session=window.session,
            window_snapshot_id=window.snapshot_id,
            channels=selected_ids,
            channel_definitions={cid: window.channels[cid] for cid in selected_ids},
            selection=effective_selection,
            window_selection=window.selection,
            boundaries=window.boundaries,
            time_range=(min(time_mins), max(time_maxs)) if time_mins else None,
            batch_seqs=ordered_seqs,
            sample_count=sample_count,
            valid_count=valid_count,
            missing_count=missing_count,
            valid_fraction=valid_fraction,
            coverage=coverage,
            coverage_computable=coverage_computable,
            quality_flags=quality_flags,
            assumptions=(
                "仅对有效且非缺失的有限数值样本计算统计量，不对缺失样本做静默补零或插值。",
                "标准差采用样本标准差（ddof=1），有效样本不足 2 条时不输出标准差。",
                "采样覆盖率仅在声明期望采样间隔且无断点时计算，否则显式标记不可计算。",
            ),
            diagnostics=tuple(diagnostics),
            statistics=stats_map,
            created_at=_utc_now_iso(),
        )
        self._results.append(result)
        return result

    def validate_io(
        self,
        window: Window,
        *,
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
        """基于本运行冻结的窗口校验实际输入与测量输出、换算单位并对齐时间轴。"""
        owned = self._windows_by_id.get(window.snapshot_id)
        if owned is None or owned is not window:
            raise ValueError(f"窗口快照 {window.snapshot_id} 不属于当前运行 {self._run_id}")

        result = validate_window_io(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            window=window,
            output_channel=output_channel,
            input_channel=input_channel,
            reference_channel=reference_channel,
            channel_map=channel_map,
            alignment=alignment,
            anchor=anchor,
            tolerance=tolerance,
            max_gap=max_gap,
            loop_mode=loop_mode,
            operating_condition=operating_condition,
        )
        self._io_validations.append(result)
        self._io_validations_by_id[result.validation_id] = result
        return result

    def identify_first_order(
        self,
        io_validation: IOValidationResult,
        *,
        baseline_input: float | None = None,
        baseline_output: float | None = None,
        min_input_variation: float | None = None,
        fit_initial_state: bool = False,
    ) -> FirstOrderIdentificationResult:
        """基于本运行产出的 IOValidationResult 辨识一阶模型并记录完整溯源历史。"""
        owned = self._io_validations_by_id.get(io_validation.validation_id)
        if owned is None or owned is not io_validation:
            raise ValueError(
                f"I/O 校验结果 {io_validation.validation_id} 不属于当前运行 {self._run_id}"
            )

        result = identify_first_order_model(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            io_validation=io_validation,
            baseline_input=baseline_input,
            baseline_output=baseline_output,
            min_input_variation=min_input_variation,
            fit_initial_state=fit_initial_state,
        )
        self._first_order_identifications.append(result)
        return result

    def estimate_damping(
        self,
        io_validation: IOValidationResult,
        *,
        physical_constraints: PhysicalConstraints | None = None,
        detrend_linear: bool = False,
        sensitivity_intervals: Sequence[tuple[float, float]] | None = None,
        min_cycles: float = DEFAULT_MIN_CYCLES,
        max_input_variation: float | None = None,
    ) -> DampingEstimationResult:
        """基于本运行产出的 IOValidationResult 估计自由衰减阻尼比与频率并记录溯源历史。"""
        owned = self._io_validations_by_id.get(io_validation.validation_id)
        if owned is None or owned is not io_validation:
            raise ValueError(
                f"I/O 校验结果 {io_validation.validation_id} 不属于当前运行 {self._run_id}"
            )

        result = estimate_free_decay_damping(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            io_validation=io_validation,
            physical_constraints=physical_constraints,
            detrend_linear=detrend_linear,
            sensitivity_intervals=sensitivity_intervals,
            min_cycles=min_cycles,
            max_input_variation=max_input_variation,
        )
        self._damping_estimations.append(result)
        return result

    def validate_model(
        self,
        identification: IdentifiableResult,
        validation_io: IOValidationResult,
        *,
        thresholds: ValidationThresholds,
        initial_output_mode: InitialOutputMode = "first_sample",
        initial_output: float | None = None,
    ) -> ModelValidationResult:
        """基于本运行产出的留出 IOValidationResult 验证模型并记录完整溯源历史。"""
        owned = self._io_validations_by_id.get(validation_io.validation_id)
        if owned is None or owned is not validation_io:
            raise ValueError(
                f"I/O 校验结果 {validation_io.validation_id} 不属于当前运行 {self._run_id}"
            )

        result = validate_holdout_model(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            identification=identification,
            validation_io=validation_io,
            thresholds=thresholds,
            initial_output_mode=initial_output_mode,
            initial_output=initial_output,
        )
        self._model_validations.append(result)
        return result

    def simulate_pid_baseline(
        self,
        model_validation: ModelGateInput,
        *,
        controller: PIDControllerDefinition,
        scenario: PIDScenario,
        initial_state: PIDInitialState,
        evaluation: MetricEvaluationConfig | None = None,
        model: FirstOrderModel | None = None,
    ) -> PIDSimulationResult:
        """在通过 T06 门禁的已验证模型上仿真 PID 基线响应并记录可追溯结果。"""
        result = simulate_pid_baseline(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            model_validation=model_validation,
            controller=controller,
            scenario=scenario,
            initial_state=initial_state,
            evaluation=evaluation,
            model=model,
        )
        self._pid_simulations.append(result)
        return result

    def tune_pid(
        self,
        model_validation: ModelGateInput,
        *,
        baseline_controller: PIDControllerDefinition,
        scenario: PIDScenario,
        initial_state: PIDInitialState,
        search_bounds: PIDSearchBounds,
        hard_constraints: PIDHardConstraints | None = None,
        objectives: PIDObjectiveConfig | None = None,
        search_config: PIDSearchConfig | None = None,
        evaluation: MetricEvaluationConfig | None = None,
        model: FirstOrderModel | None = None,
    ) -> PIDTuningResult:
        """在通过 T06 门禁的已验证模型上自动搜索 PID 候选、同条件对照并记录可追溯结果。"""
        result = tune_pid_candidates(
            run_id=self._run_id,
            experiment_name=self._experiment.name,
            model_validation=model_validation,
            baseline_controller=baseline_controller,
            scenario=scenario,
            initial_state=initial_state,
            search_bounds=search_bounds,
            hard_constraints=hard_constraints,
            objectives=objectives,
            search_config=search_config,
            evaluation=evaluation,
            model=model,
        )
        self._pid_tunings.append(result)
        return result


def create_run(
    source: Source,
    *,
    experiment: Experiment | None = None,
    name: str = "default",
    channels: Sequence[str] | None = None,
    description: str = "",
    config: Mapping[str, object] | None = None,
    run_id: str | None = None,
    cache_budget: CacheBudget | None = None,
) -> Run:
    """公开实验运行入口：绑定数据源并创建可冻结窗口与计算的 Run。"""
    if experiment is not None:
        if channels is not None:
            raise ValueError("已传入 experiment 时，请通过 Experiment.channels 指定默认通道")
        return experiment.create_run(source, run_id=run_id, cache_budget=cache_budget)

    resolved_experiment = Experiment(
        name=name,
        channels=_normalize_optional_channels(channels),
        description=description,
        config=config or {},
    )
    return resolved_experiment.create_run(source, run_id=run_id, cache_budget=cache_budget)
