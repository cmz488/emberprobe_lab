"""独立留出实测模型验证、区间重叠与泄漏核查、预登记阈值判定及整定门禁。"""

from __future__ import annotations

import math
import os
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import numpy as np

from emberlab.damping import (
    DEFAULT_MAX_RELATIVE_INPUT_VARIATION,
    FREE_DECAY_TUNING_LIMITATION,
    DampingEstimationResult,
    DampingModel,
    DampingUncertainty,
)
from emberlab.data import QualityFlag, Session
from emberlab.identification import (
    FirstOrderIdentificationResult,
    FirstOrderModel,
    FirstOrderUncertainty,
    ModelStatus,
)
from emberlab.io_validation import (
    AlignmentReport,
    IOValidationResult,
    MissingInterval,
    ValidatedSignal,
)
from emberlab.window import merge_quality_flags

MODEL_VALIDATION_METHOD = "holdout_model_validation"
MODEL_VALIDATION_ALGORITHM_VERSION = "0.1.0"
DEFAULT_MIN_VALIDATION_SAMPLES = 4
OVERLAP_TIME_EPS = 1e-12
DUPLICATE_VALUE_REL_TOL = 1e-12
MIN_DUPLICATE_CONTIGUOUS_RUN = 4
MIN_DUPLICATE_DYNAMIC_STEPS = 1
MAX_ANCHORS_PER_KEY = 32
MAX_DT_ULP_FRACTION = 0.01
DT_LOG2_BINS_PER_OCTAVE = 32.0
HALF_FLOAT64_MAX = 0.5 * sys.float_info.max
VALID_INITIAL_OUTPUT_MODES = frozenset({"first_sample", "model_steady_state", "explicit"})
FAILED_CHECK_BLOCK_REASON: dict[str, str] = {
    "rmse": "rmse_exceeded",
    "abs_bias": "bias_exceeded",
    "max_abs_error": "max_abs_error_exceeded",
    "r2": "r2_below_threshold",
}

InitialOutputMode = Literal["first_sample", "model_steady_state", "explicit"]
ModelKind = Literal["first_order_io", "free_decay_damping"]
OverlapScope = Literal[
    "none",
    "same_io_validation",
    "same_window_snapshot",
    "same_run",
    "same_dataset",
    "same_session",
    "same_source_ref",
    "duplicate_samples",
]
CheckOperator = Literal["<=", ">="]
DynamicThresholdSource = Literal["explicit_min_dynamic_std", "default_max_rmse"]
DuplicateCheckStatus = Literal["none", "duplicate", "inconclusive"]
AnchorKey = tuple[str, str, str, str, int]
IdentifiableResult = FirstOrderIdentificationResult | DampingEstimationResult


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _immutable_array(data: object, dtype: object) -> np.ndarray:
    """构造与入参解耦且底层 bytes 缓冲不可恢复写权限的只读 NumPy 数组。"""
    copied = np.array(data, dtype=dtype, copy=True)
    raw_bytes = copied.tobytes()
    return np.frombuffer(raw_bytes, dtype=copied.dtype).reshape(copied.shape)


def _immutable_float_array(data: object) -> np.ndarray:
    """构造独立不可写 float64 NumPy 数组。"""
    return _immutable_array(data, np.float64)


def _clone_immutable_signal(signal: ValidatedSignal) -> ValidatedSignal:
    """深拷贝 ValidatedSignal 并将其全部数组字段绑定到独立不可写底层缓冲。"""
    return ValidatedSignal(
        channel_id=signal.channel_id,
        declaration=signal.declaration,
        declaration_source=signal.declaration_source,
        unit=signal.unit,
        quantity=signal.quantity,
        raw_values=tuple(signal.raw_values),
        physical_values=_immutable_float_array(signal.physical_values),
        source_timestamps=_immutable_float_array(signal.source_timestamps),
        interpolated_mask=_immutable_array(signal.interpolated_mask, np.bool_),
        valid_mask=_immutable_array(signal.valid_mask, np.bool_),
    )


def _json_float_list(arr: np.ndarray) -> list[float | None]:
    """将浮点数组转为严格 JSON 兼容列表，非有限值映射为 None。"""
    result: list[float | None] = []
    for item in arr.tolist():
        val = float(item)
        result.append(val if math.isfinite(val) else None)
    return result


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复字符串。"""
    if value not in items:
        items.append(value)


def _normalize_source_ref(source_ref: str) -> str:
    """规范化数据源引用，使等价本地文件路径可稳定比对。"""
    cleaned = source_ref.strip()
    if not cleaned or "://" in cleaned:
        return cleaned
    return os.path.normcase(str(Path(cleaned).expanduser().resolve(strict=False)))


def _validate_finite_float(value: object, name: str) -> float:
    """校验参数为有限非布尔浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 超出有限浮点范围：{value}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    return numeric


def _safe_half_span(values: np.ndarray) -> float:
    """按 0.5*max - 0.5*min 计算半跨度，避免满量程相减溢出。"""
    if values.size == 0:
        return 0.0
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        hi = float(np.max(values))
        lo = float(np.min(values))
        return 0.5 * hi - 0.5 * lo


def _scaled_rms(values: np.ndarray) -> float:
    """按最大绝对值预缩放计算均方根，覆盖直至 float64 上限且不溢出。"""
    if values.size == 0:
        return 0.0
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        abs_max = float(np.max(np.abs(values)))
        if abs_max == 0.0:
            return 0.0
        if not math.isfinite(abs_max):
            return float("nan")
        scaled = values / abs_max
        return abs_max * float(np.sqrt(np.mean(scaled**2)))


@dataclass(frozen=True)
class ValidationThresholds:
    """预登记留出验证阈值与来源，要求同时约束 RMSE 与系统偏差。"""

    max_rmse: float
    max_abs_bias: float
    unit: str
    source: str
    max_abs_error: float | None = None
    min_r2: float | None = None
    min_sample_count: int = DEFAULT_MIN_VALIDATION_SAMPLES
    min_dynamic_std: float | None = None

    def __post_init__(self) -> None:
        """校验阈值数值范围、单位与来源字符串非空。"""
        max_rmse = _validate_finite_float(self.max_rmse, "max_rmse")
        if max_rmse <= 0.0:
            raise ValueError(f"max_rmse 必须为正数：{max_rmse}")
        max_abs_bias = _validate_finite_float(self.max_abs_bias, "max_abs_bias")
        if max_abs_bias < 0.0:
            raise ValueError(f"max_abs_bias 不能为负数：{max_abs_bias}")
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise ValueError("thresholds.unit 必须为非空单位字符串")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("thresholds.source 必须为非空预登记来源说明")

        max_abs_err: float | None = None
        if self.max_abs_error is not None:
            max_abs_err = _validate_finite_float(self.max_abs_error, "max_abs_error")
            if max_abs_err <= 0.0:
                raise ValueError(f"max_abs_error 必须为正数：{max_abs_err}")

        min_r2: float | None = None
        if self.min_r2 is not None:
            min_r2 = _validate_finite_float(self.min_r2, "min_r2")
            if min_r2 > 1.0:
                raise ValueError(f"min_r2 不能大于 1.0：{min_r2}")

        if isinstance(self.min_sample_count, bool) or not isinstance(self.min_sample_count, int):
            raise ValueError(f"min_sample_count 必须为整数：{self.min_sample_count}")
        if self.min_sample_count < 2:
            raise ValueError(f"min_sample_count 至少为 2：{self.min_sample_count}")

        min_dyn_std: float | None = None
        if self.min_dynamic_std is not None:
            min_dyn_std = _validate_finite_float(self.min_dynamic_std, "min_dynamic_std")
            if min_dyn_std <= 0.0:
                raise ValueError(f"min_dynamic_std 必须为正数：{min_dyn_std}")

        object.__setattr__(self, "max_rmse", max_rmse)
        object.__setattr__(self, "max_abs_bias", max_abs_bias)
        object.__setattr__(self, "unit", self.unit.strip())
        object.__setattr__(self, "source", self.source.strip())
        object.__setattr__(self, "max_abs_error", max_abs_err)
        object.__setattr__(self, "min_r2", min_r2)
        object.__setattr__(self, "min_dynamic_std", min_dyn_std)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的预登记阈值字典。"""
        return {
            "max_rmse": self.max_rmse,
            "max_abs_bias": self.max_abs_bias,
            "unit": self.unit,
            "source": self.source,
            "max_abs_error": self.max_abs_error,
            "min_r2": self.min_r2,
            "min_sample_count": self.min_sample_count,
            "min_dynamic_std": self.min_dynamic_std,
        }


@dataclass(frozen=True)
class ThresholdCheck:
    """单项预登记验证阈值的核算明细。"""

    name: str
    observed: float | None
    threshold: float
    operator: CheckOperator
    unit: str | None
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的阈值核查条目字典。"""
        return {
            "name": self.name,
            "observed": self.observed,
            "threshold": self.threshold,
            "operator": self.operator,
            "unit": self.unit,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DynamicEvidence:
    """记录计分区间内的预测与实测动态标准差、实际动态门槛及判定结果，供复核。"""

    predicted_std: float
    measured_std: float
    threshold: float
    threshold_source: DynamicThresholdSource
    unit: str
    passed: bool

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的动态证据字典。"""
        return {
            "predicted_std": self.predicted_std,
            "measured_std": self.measured_std,
            "threshold": self.threshold,
            "threshold_source": self.threshold_source,
            "unit": self.unit,
            "passed": self.passed,
        }


@dataclass(frozen=True)
class ValidationMetrics:
    """独立留出区间上的误差指标与单位。"""

    rmse: float
    bias: float
    abs_bias: float
    max_abs_error: float
    r2: float | None
    unit: str
    sample_count: int
    excluded_initial_sample: bool = False

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的留出验证指标字典。"""
        return {
            "rmse": self.rmse,
            "bias": self.bias,
            "abs_bias": self.abs_bias,
            "max_abs_error": self.max_abs_error,
            "r2": self.r2,
            "unit": self.unit,
            "sample_count": self.sample_count,
            "excluded_initial_sample": self.excluded_initial_sample,
        }


@dataclass(frozen=True)
class OverlapReport:
    """拟合区间与留出验证区间的独立性、重叠及预处理泄漏核查报告。"""

    independent_runs: bool
    same_source_stream: bool
    overlap_detected: bool
    leakage_detected: bool
    overlap_scope: OverlapScope
    fit_time_range: tuple[float, float] | None
    validation_time_range: tuple[float, float] | None
    fit_effective_span: tuple[float, float] | None
    validation_effective_span: tuple[float, float] | None
    overlap_interval: tuple[float, float] | None
    reasons: tuple[str, ...]
    summary: str

    def __post_init__(self) -> None:
        """规整原因为不可变元组。"""
        object.__setattr__(self, "reasons", tuple(self.reasons))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的重叠与泄漏核查字典。"""
        return {
            "independent_runs": self.independent_runs,
            "same_source_stream": self.same_source_stream,
            "overlap_detected": self.overlap_detected,
            "leakage_detected": self.leakage_detected,
            "overlap_scope": self.overlap_scope,
            "fit_time_range": (
                list(self.fit_time_range) if self.fit_time_range is not None else None
            ),
            "validation_time_range": (
                list(self.validation_time_range)
                if self.validation_time_range is not None
                else None
            ),
            "fit_effective_span": (
                list(self.fit_effective_span) if self.fit_effective_span is not None else None
            ),
            "validation_effective_span": (
                list(self.validation_effective_span)
                if self.validation_effective_span is not None
                else None
            ),
            "overlap_interval": (
                list(self.overlap_interval) if self.overlap_interval is not None else None
            ),
            "reasons": list(self.reasons),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ModelValidationResult:
    """独立留出验证结果，保留预测曲线、残差、阈值判定、四态标识与整定门禁。"""

    validation_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    model_kind: ModelKind
    is_complete_plant_model: bool
    identification_id: str
    fit_run_id: str
    fit_experiment_name: str
    fit_io_validation_id: str
    fit_window_snapshot_id: str
    fit_dataset_id: str | None
    fit_source_ref: str
    fit_session: Session
    fit_time_range: tuple[float, float] | None
    fit_sample_count: int
    validation_io_id: str
    validation_window_snapshot_id: str
    validation_dataset_id: str | None
    validation_source_ref: str
    validation_session: Session
    validation_time_range: tuple[float, float] | None
    validation_sample_count: int
    input_channel_id: str | None
    output_channel_id: str
    input_unit: str | None
    output_unit: str | None
    time_unit: str
    initial_output_mode: InitialOutputMode | None
    resolved_initial_output: float | None
    thresholds: ValidationThresholds
    overlap: OverlapReport
    status: ModelStatus
    ready_for_tuning: bool
    tuning_block_reasons: tuple[str, ...]
    rejection_reasons: tuple[str, ...]
    threshold_checks: tuple[ThresholdCheck, ...]
    metrics: ValidationMetrics | None
    model: FirstOrderModel | DampingModel | None
    parameter_uncertainty: FirstOrderUncertainty | DampingUncertainty | None
    timestamps: np.ndarray
    measured_input: np.ndarray | None
    measured_output: np.ndarray
    predicted_output: np.ndarray | None
    residuals: np.ndarray | None
    validation_input_snapshot: ValidatedSignal | None
    validation_output_snapshot: ValidatedSignal
    alignment: AlignmentReport
    missing_intervals: tuple[MissingInterval, ...]
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    remediation_suggestions: tuple[str, ...]
    created_at: str
    dynamic_evidence: DynamicEvidence | None = None

    def __post_init__(self) -> None:
        """规整所有序列字段为不可变元组。"""
        object.__setattr__(self, "tuning_block_reasons", tuple(self.tuning_block_reasons))
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))
        object.__setattr__(self, "threshold_checks", tuple(self.threshold_checks))
        object.__setattr__(self, "missing_intervals", tuple(self.missing_intervals))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "remediation_suggestions", tuple(self.remediation_suggestions))

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、严格 JSON 兼容的完整可复核字典。"""
        return {
            "validation_id": self.validation_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "model_kind": self.model_kind,
            "is_complete_plant_model": self.is_complete_plant_model,
            "identification_id": self.identification_id,
            "fit_run_id": self.fit_run_id,
            "fit_experiment_name": self.fit_experiment_name,
            "fit_io_validation_id": self.fit_io_validation_id,
            "fit_window_snapshot_id": self.fit_window_snapshot_id,
            "fit_dataset_id": self.fit_dataset_id,
            "fit_source_ref": self.fit_source_ref,
            "fit_session": self.fit_session.to_dict(),
            "fit_time_range": (
                list(self.fit_time_range) if self.fit_time_range is not None else None
            ),
            "fit_sample_count": self.fit_sample_count,
            "validation_io_id": self.validation_io_id,
            "validation_window_snapshot_id": self.validation_window_snapshot_id,
            "validation_dataset_id": self.validation_dataset_id,
            "validation_source_ref": self.validation_source_ref,
            "validation_session": self.validation_session.to_dict(),
            "validation_time_range": (
                list(self.validation_time_range)
                if self.validation_time_range is not None
                else None
            ),
            "validation_sample_count": self.validation_sample_count,
            "input_channel_id": self.input_channel_id,
            "output_channel_id": self.output_channel_id,
            "input_unit": self.input_unit,
            "output_unit": self.output_unit,
            "time_unit": self.time_unit,
            "initial_output_mode": self.initial_output_mode,
            "resolved_initial_output": self.resolved_initial_output,
            "thresholds": self.thresholds.to_dict(),
            "overlap": self.overlap.to_dict(),
            "status": self.status,
            "ready_for_tuning": self.ready_for_tuning,
            "tuning_block_reasons": list(self.tuning_block_reasons),
            "rejection_reasons": list(self.rejection_reasons),
            "threshold_checks": [item.to_dict() for item in self.threshold_checks],
            "metrics": self.metrics.to_dict() if self.metrics is not None else None,
            "dynamic_evidence": (
                self.dynamic_evidence.to_dict() if self.dynamic_evidence is not None else None
            ),
            "model": self.model.to_dict() if self.model is not None else None,
            "parameter_uncertainty": (
                self.parameter_uncertainty.to_dict()
                if self.parameter_uncertainty is not None
                else None
            ),
            "timestamps": _json_float_list(self.timestamps),
            "measured_input": (
                _json_float_list(self.measured_input) if self.measured_input is not None else None
            ),
            "measured_output": _json_float_list(self.measured_output),
            "predicted_output": (
                _json_float_list(self.predicted_output)
                if self.predicted_output is not None
                else None
            ),
            "residuals": _json_float_list(self.residuals) if self.residuals is not None else None,
            "validation_input_snapshot": (
                self.validation_input_snapshot.to_dict()
                if self.validation_input_snapshot is not None
                else None
            ),
            "validation_output_snapshot": self.validation_output_snapshot.to_dict(),
            "alignment": self.alignment.to_dict(),
            "missing_intervals": [item.to_dict() for item in self.missing_intervals],
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "remediation_suggestions": list(self.remediation_suggestions),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class _IdentificationMeta:
    """统一抽取一阶辨识与自由衰减阻尼结果的公共溯源与门禁属性。"""

    model_kind: ModelKind
    is_complete_plant_model: bool
    identification_id: str
    run_id: str
    experiment_name: str
    io_validation_id: str
    window_snapshot_id: str
    dataset_id: str | None
    source_ref: str
    session: Session
    time_range: tuple[float, float] | None
    window_time_range: tuple[float, float] | None
    sample_count: int
    status: ModelStatus
    identifiable: bool
    rejection_reasons: tuple[str, ...]
    model: FirstOrderModel | DampingModel | None
    uncertainty: FirstOrderUncertainty | DampingUncertainty | None
    timestamps: np.ndarray
    input_snapshot: ValidatedSignal | None
    output_snapshot: ValidatedSignal
    quality_flags: tuple[QualityFlag, ...]


def _extract_meta(identification: IdentifiableResult) -> _IdentificationMeta:
    """将上游辨识或阻尼结果规范化为统一只读元数据视图。"""
    if isinstance(identification, FirstOrderIdentificationResult):
        return _IdentificationMeta(
            model_kind="first_order_io",
            is_complete_plant_model=True,
            identification_id=identification.identification_id,
            run_id=identification.run_id,
            experiment_name=identification.experiment_name,
            io_validation_id=identification.io_validation_id,
            window_snapshot_id=identification.window_snapshot_id,
            dataset_id=identification.dataset_id,
            source_ref=identification.source_ref,
            session=identification.session,
            time_range=identification.time_range,
            window_time_range=identification.window_time_range,
            sample_count=identification.sample_count,
            status=identification.status,
            identifiable=identification.identifiable,
            rejection_reasons=identification.rejection_reasons,
            model=identification.model,
            uncertainty=identification.uncertainty,
            timestamps=identification.timestamps,
            input_snapshot=identification.input_snapshot,
            output_snapshot=identification.output_snapshot,
            quality_flags=identification.quality_flags,
        )
    if isinstance(identification, DampingEstimationResult):
        return _IdentificationMeta(
            model_kind="free_decay_damping",
            is_complete_plant_model=False,
            identification_id=identification.estimation_id,
            run_id=identification.run_id,
            experiment_name=identification.experiment_name,
            io_validation_id=identification.io_validation_id,
            window_snapshot_id=identification.window_snapshot_id,
            dataset_id=identification.dataset_id,
            source_ref=identification.source_ref,
            session=identification.session,
            time_range=identification.time_range,
            window_time_range=identification.window_time_range,
            sample_count=identification.sample_count,
            status=identification.status,
            identifiable=identification.identifiable,
            rejection_reasons=identification.rejection_reasons,
            model=identification.model,
            uncertainty=identification.uncertainty,
            timestamps=identification.timestamps,
            input_snapshot=None,
            output_snapshot=identification.output_snapshot,
            quality_flags=identification.quality_flags,
        )
    raise ValueError(
        "identification 必须为 FirstOrderIdentificationResult 或 DampingEstimationResult："
        f"{type(identification).__name__}"
    )


def _span_from_arrays(
    arrays: Sequence[np.ndarray | None],
    extra_ranges: Sequence[tuple[float, float] | None] = (),
) -> tuple[float, float] | None:
    """汇总多个时间数组与时间范围的总包围区间 [min, max]。"""
    lows: list[float] = []
    highs: list[float] = []
    for arr in arrays:
        if arr is None or arr.size == 0:
            continue
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            continue
        lows.append(float(np.min(finite)))
        highs.append(float(np.max(finite)))
    for span in extra_ranges:
        if span is None:
            continue
        lows.append(float(span[0]))
        highs.append(float(span[1]))
    if not lows:
        return None
    return (min(lows), max(highs))


def _interval_overlap(
    first: tuple[float, float] | None,
    second: tuple[float, float] | None,
) -> tuple[float, float] | None:
    """判断两闭区间是否重叠或端点相接，返回交集区间或 None。"""
    if first is None or second is None:
        return None
    lo = max(first[0], second[0])
    hi = min(first[1], second[1])
    if lo <= hi + OVERLAP_TIME_EPS:
        return (lo, max(lo, hi))
    return None


def _signals_share_channel(fit_sig: ValidatedSignal, val_sig: ValidatedSignal) -> bool:
    """判断两信号是否对应同一底层通道标识或变量路径。"""
    return (
        fit_sig.channel_id == val_sig.channel_id
        or fit_sig.declaration.variable == val_sig.declaration.variable
    )


def _scaling_changed(fit_sig: ValidatedSignal, val_sig: ValidatedSignal) -> bool:
    """判断同流同通道的物理换算比例或偏移在拟合与留出之间是否发生变化。"""
    scale_same = math.isclose(
        fit_sig.declaration.scale,
        val_sig.declaration.scale,
        rel_tol=1e-12,
        abs_tol=1e-15,
    )
    offset_same = math.isclose(
        fit_sig.declaration.offset,
        val_sig.declaration.offset,
        rel_tol=1e-12,
        abs_tol=1e-15,
    )
    return not (scale_same and offset_same)


def _check_same_stream_preprocessing(
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    reasons: list[str],
    diagnostics: list[str],
    remediations: list[str],
) -> bool:
    """核查同数据源下拟合与留出通道的物理换算系数是否保持一致。"""
    changed = False
    pairs: list[tuple[str, ValidatedSignal, ValidatedSignal]] = [
        ("输出", meta.output_snapshot, validation_io.output),
    ]
    if meta.input_snapshot is not None and validation_io.actual_input is not None:
        pairs.append(("输入", meta.input_snapshot, validation_io.actual_input))

    for role_label, fit_sig, val_sig in pairs:
        if not _signals_share_channel(fit_sig, val_sig):
            continue
        if not _scaling_changed(fit_sig, val_sig):
            continue
        changed = True
        _append_unique(reasons, "preprocessing_inconsistency")
        diagnostics.append(
            f"同数据源{role_label}通道 {val_sig.channel_id} 的物理换算系数"
            "与拟合阶段不一致，疑似使用留出信息调整预处理。"
        )
        _append_unique(
            remediations,
            "固定拟合阶段确定的 channels.toml 换算参数，不在留出段重新调整预处理。",
        )
    return changed


def _finite_abs_max(arrays: Sequence[np.ndarray | None]) -> float:
    """汇总多个数组中的有限最大绝对值，用于保持单位缩放无关的比较与动态判定。"""
    best = 0.0
    for arr in arrays:
        if arr is None or arr.size == 0:
            continue
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            continue
        best = max(best, float(np.max(np.abs(finite))))
    return best


def _sample_pair_matches(
    y_a: float,
    y_b: float,
    u_a: float | None,
    u_b: float | None,
    *,
    y_scale: float,
    u_scale: float,
) -> bool:
    """按单位缩放无关的相对容差判断两条样本的物理输出及可选输入是否重合。"""
    if not (math.isfinite(y_a) and math.isfinite(y_b)):
        return False
    y_abs_tol = DUPLICATE_VALUE_REL_TOL * y_scale
    if not math.isclose(y_a, y_b, rel_tol=DUPLICATE_VALUE_REL_TOL, abs_tol=y_abs_tol):
        return False
    if u_a is None or u_b is None:
        return True
    if not (math.isfinite(u_a) and math.isfinite(u_b)):
        return False
    u_abs_tol = DUPLICATE_VALUE_REL_TOL * u_scale
    return math.isclose(u_a, u_b, rel_tol=DUPLICATE_VALUE_REL_TOL, abs_tol=u_abs_tol)


def _is_dynamic_step(y0: float, y1: float, variation_scale: float) -> bool:
    """按去直流偏置后的变化量级（兼顾 float64 ULP）判断相邻输出是否存在有效动态变化。"""
    if not (math.isfinite(y0) and math.isfinite(y1)):
        return False
    if not math.isfinite(variation_scale) or variation_scale <= 0.0:
        return False
    half_dy = abs(0.5 * y1 - 0.5 * y0)
    ulp_floor = 4.0 * math.ulp(max(abs(y0), abs(y1)))
    step_floor = max(1e-9 * variation_scale, ulp_floor)
    return half_dy > step_floor


def _safe_dt_at(ts: np.ndarray, idx: int) -> float:
    """安全计算相邻时间戳步长 ts[idx+1] - ts[idx]，屏蔽极端值相减溢出告警。"""
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        return float(ts[idx + 1] - ts[idx])


def _dynamic_anchor_key(
    y0: float,
    y1: float,
    u0: float | None,
    u1: float | None,
    dt: float,
    variation_scale: float,
) -> AnchorKey | None:
    """结合输出变化、可选输入对与对数步长分桶构造动态锚点键；平缓平台或非法值返回 None。"""
    if not _is_dynamic_step(y0, y1, variation_scale):
        return None
    if not math.isfinite(dt) or dt <= 0.0:
        return None
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        dy = y1 - y0
    if not math.isfinite(dy):
        return None
    if u0 is not None and u1 is not None:
        if not (math.isfinite(u0) and math.isfinite(u1)):
            return None
        u0_str, u1_str = f"{u0:.6e}", f"{u1:.6e}"
    else:
        u0_str, u1_str = "", ""
    dt_bin = math.floor(math.log2(dt) * DT_LOG2_BINS_PER_OCTAVE)
    return (f"{y0:.10e}", f"{dy:.4e}", u0_str, u1_str, dt_bin)


def _dts_match(ts_a0: float, ts_a1: float, ts_b0: float, ts_b1: float) -> bool:
    """按受采样间隔约束的 ULP 容差比较相邻时间步长，兼容 Unix 时间原点并区分不同采样率。"""
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        dt_a = ts_a1 - ts_a0
        dt_b = ts_b1 - ts_b0
        diff = abs(dt_a - dt_b)
    if not (math.isfinite(dt_a) and math.isfinite(dt_b) and math.isfinite(diff)):
        return False
    if dt_a <= 0.0 or dt_b <= 0.0:
        return False
    dt_ref = min(dt_a, dt_b)
    ulp_a = math.ulp(max(abs(ts_a0), abs(ts_a1)))
    ulp_b = math.ulp(max(abs(ts_b0), abs(ts_b1)))
    capped_ulp_tol = min(4.0 * max(ulp_a, ulp_b), MAX_DT_ULP_FRACTION * dt_ref)
    tol = max(1e-9 * max(dt_a, dt_b), capped_ulp_tol)
    return diff <= tol


def _expand_diagonal_match(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
    fit_idx: int,
    val_idx: int,
    *,
    y_scale: float,
    u_scale: float,
) -> tuple[int, int] | None:
    """从命中锚点沿对角线双向扩展最大连续一致片段，返回留出起止下标 (val_lo, val_hi)。"""
    ok0 = _sample_pair_matches(
        float(fit_y[fit_idx]),
        float(val_y[val_idx]),
        float(fit_u[fit_idx]) if fit_u is not None else None,
        float(val_u[val_idx]) if val_u is not None else None,
        y_scale=y_scale,
        u_scale=u_scale,
    )
    ok1 = _sample_pair_matches(
        float(fit_y[fit_idx + 1]),
        float(val_y[val_idx + 1]),
        float(fit_u[fit_idx + 1]) if fit_u is not None else None,
        float(val_u[val_idx + 1]) if val_u is not None else None,
        y_scale=y_scale,
        u_scale=u_scale,
    )
    dt_ok = _dts_match(
        float(fit_ts[fit_idx]),
        float(fit_ts[fit_idx + 1]),
        float(val_ts[val_idx]),
        float(val_ts[val_idx + 1]),
    )
    if not (ok0 and ok1 and dt_ok):
        return None

    f_lo, v_lo = fit_idx, val_idx
    while f_lo > 0 and v_lo > 0:
        if not _dts_match(
            float(fit_ts[f_lo - 1]),
            float(fit_ts[f_lo]),
            float(val_ts[v_lo - 1]),
            float(val_ts[v_lo]),
        ):
            break
        if not _sample_pair_matches(
            float(fit_y[f_lo - 1]),
            float(val_y[v_lo - 1]),
            float(fit_u[f_lo - 1]) if fit_u is not None else None,
            float(val_u[v_lo - 1]) if val_u is not None else None,
            y_scale=y_scale,
            u_scale=u_scale,
        ):
            break
        f_lo -= 1
        v_lo -= 1

    f_hi, v_hi = fit_idx + 1, val_idx + 1
    n_fit, n_val = int(fit_ts.size), int(val_ts.size)
    while f_hi + 1 < n_fit and v_hi + 1 < n_val:
        if not _dts_match(
            float(fit_ts[f_hi]),
            float(fit_ts[f_hi + 1]),
            float(val_ts[v_hi]),
            float(val_ts[v_hi + 1]),
        ):
            break
        if not _sample_pair_matches(
            float(fit_y[f_hi + 1]),
            float(val_y[v_hi + 1]),
            float(fit_u[f_hi + 1]) if fit_u is not None else None,
            float(val_u[v_hi + 1]) if val_u is not None else None,
            y_scale=y_scale,
            u_scale=u_scale,
        ):
            break
        f_hi += 1
        v_hi += 1

    return (v_lo, v_hi)


def _block_is_dynamic_duplicate(
    val_y: np.ndarray,
    v_lo: int,
    v_hi: int,
    *,
    variation_scale: float,
    min_run_length: int,
) -> bool:
    """按去直流偏置变化量级判定连续一致片段是否达到最小长度且含至少一次真实动态跳变。"""
    block_len = v_hi - v_lo + 1
    if block_len < min_run_length:
        return False
    seg = val_y[v_lo : v_hi + 1]
    dynamic_steps = sum(
        1
        for idx in range(int(seg.size) - 1)
        if _is_dynamic_step(float(seg[idx]), float(seg[idx + 1]), variation_scale)
    )
    if dynamic_steps < MIN_DUPLICATE_DYNAMIC_STEPS:
        return False
    seg_abs_max = float(np.max(np.abs(seg)))
    span_floor = max(1e-9 * variation_scale, 4.0 * math.ulp(seg_abs_max))
    return _safe_half_span(seg) > span_floor


def _build_dynamic_anchor_index(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    *,
    variation_scale: float,
) -> tuple[dict[AnchorKey, list[int]], set[AnchorKey]]:
    """为动态变化拟合点建键并记录超限截断桶，长平缓平台索引为空。"""
    index: dict[AnchorKey, list[int]] = {}
    truncated: set[AnchorKey] = set()
    for idx in range(int(fit_y.size) - 1):
        key = _dynamic_anchor_key(
            float(fit_y[idx]),
            float(fit_y[idx + 1]),
            float(fit_u[idx]) if fit_u is not None else None,
            float(fit_u[idx + 1]) if fit_u is not None else None,
            _safe_dt_at(fit_ts, idx),
            variation_scale,
        )
        if key is None:
            continue
        bucket = index.setdefault(key, [])
        if len(bucket) < MAX_ANCHORS_PER_KEY:
            bucket.append(idx)
        else:
            truncated.add(key)
    return (index, truncated)


def _scan_anchor_candidates(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
    candidates: Sequence[int],
    val_idx: int,
    checked_diagonals: dict[int, int],
    *,
    u_scale: float,
    variation_scale: float,
    min_run_length: int,
) -> tuple[float, float] | None:
    """沿未扫描过的对角线核验动态锚点候选，命中连续动态复制时返回留出区间。"""
    for fit_idx in candidates:
        diag = val_idx - fit_idx
        if checked_diagonals.get(diag, -1) >= val_idx:
            continue
        span = _expand_diagonal_match(
            fit_ts,
            fit_y,
            fit_u,
            val_ts,
            val_y,
            val_u,
            fit_idx,
            val_idx,
            y_scale=variation_scale,
            u_scale=u_scale,
        )
        if span is None:
            continue
        v_lo, v_hi = span
        checked_diagonals[diag] = max(checked_diagonals.get(diag, -1), v_hi)
        if _block_is_dynamic_duplicate(
            val_y,
            v_lo,
            v_hi,
            variation_scale=variation_scale,
            min_run_length=min_run_length,
        ):
            return (float(val_ts[v_lo]), float(val_ts[v_hi]))
    return None


def _probe_val_anchor(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
    anchor_index: dict[AnchorKey, list[int]],
    truncated_keys: set[AnchorKey],
    val_idx: int,
    base_key: AnchorKey,
    checked_diagonals: dict[int, int],
    *,
    u_scale: float,
    variation_scale: float,
    min_run_length: int,
) -> tuple[tuple[float, float] | None, bool]:
    """查询目标对数步长分桶及相邻 ±1 分桶，返回 (命中区间, 是否触及截断桶)。"""
    y0_str, dy_str, u0_str, u1_str, dt_bin = base_key
    hit_truncated = False
    for bin_offset in (0, -1, 1):
        probe_key: AnchorKey = (y0_str, dy_str, u0_str, u1_str, dt_bin + bin_offset)
        candidates = anchor_index.get(probe_key)
        if not candidates:
            continue
        hit = _scan_anchor_candidates(
            fit_ts,
            fit_y,
            fit_u,
            val_ts,
            val_y,
            val_u,
            candidates,
            val_idx,
            checked_diagonals,
            u_scale=u_scale,
            variation_scale=variation_scale,
            min_run_length=min_run_length,
        )
        if hit is not None:
            return (hit, False)
        if probe_key in truncated_keys:
            hit_truncated = True
    return (None, hit_truncated)


def _scan_shifted_duplicates_with_status(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
    *,
    min_contiguous_run: int = MIN_DUPLICATE_CONTIGUOUS_RUN,
) -> tuple[DuplicateCheckStatus, tuple[float, float] | None]:
    """线性时间检测连续动态复制，最小匹配长度与预登记 min_sample_count 联动。"""
    effective_min_run = max(2, min(MIN_DUPLICATE_CONTIGUOUS_RUN, min_contiguous_run))
    if fit_ts.size < effective_min_run or val_ts.size < effective_min_run:
        return ("none", None)
    fit_finite = fit_y[np.isfinite(fit_y)]
    val_finite = val_y[np.isfinite(val_y)]
    variation_scale = max(_safe_half_span(fit_finite), _safe_half_span(val_finite))
    if not math.isfinite(variation_scale) or variation_scale <= 0.0:
        return ("none", None)
    u_scale = _finite_abs_max((fit_u, val_u))
    anchor_index, truncated_keys = _build_dynamic_anchor_index(
        fit_ts, fit_y, fit_u, variation_scale=variation_scale
    )
    if not anchor_index:
        return ("none", None)

    checked_diagonals: dict[int, int] = {}
    hit_truncated = False
    for val_idx in range(int(val_y.size) - 1):
        base_key = _dynamic_anchor_key(
            float(val_y[val_idx]),
            float(val_y[val_idx + 1]),
            float(val_u[val_idx]) if val_u is not None else None,
            float(val_u[val_idx + 1]) if val_u is not None else None,
            _safe_dt_at(val_ts, val_idx),
            variation_scale,
        )
        if base_key is None:
            continue
        hit, truncated_seen = _probe_val_anchor(
            fit_ts,
            fit_y,
            fit_u,
            val_ts,
            val_y,
            val_u,
            anchor_index,
            truncated_keys,
            val_idx,
            base_key,
            checked_diagonals,
            u_scale=u_scale,
            variation_scale=variation_scale,
            min_run_length=effective_min_run,
        )
        if hit is not None:
            return ("duplicate", hit)
        hit_truncated = hit_truncated or truncated_seen
    if hit_truncated:
        return ("inconclusive", None)
    return ("none", None)


def _detect_shifted_dynamic_duplicates(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
) -> tuple[float, float] | None:
    """线性时间检测同时间戳或任意时间原点平移后的连续动态重复片段（长平台 O(N)）。"""
    status, interval = _scan_shifted_duplicates_with_status(
        fit_ts, fit_y, fit_u, val_ts, val_y, val_u
    )
    return interval if status == "duplicate" else None


def _is_exact_full_replay(
    fit_ts: np.ndarray,
    fit_y: np.ndarray,
    fit_u: np.ndarray | None,
    val_ts: np.ndarray,
    val_y: np.ndarray,
    val_u: np.ndarray | None,
) -> tuple[float, float] | None:
    """独立于动态筛选检测等长序列的全量逐点精确重放（含任意时间原点平移与任意物理量级）。"""
    n_val = int(val_ts.size)
    if n_val < 2 or n_val != int(fit_ts.size):
        return None
    y_scale = _finite_abs_max((fit_y, val_y))
    u_scale = _finite_abs_max((fit_u, val_u))
    for idx in range(n_val - 1):
        if not _dts_match(
            float(fit_ts[idx]),
            float(fit_ts[idx + 1]),
            float(val_ts[idx]),
            float(val_ts[idx + 1]),
        ):
            return None
    for idx in range(n_val):
        ok = _sample_pair_matches(
            float(fit_y[idx]),
            float(val_y[idx]),
            float(fit_u[idx]) if fit_u is not None else None,
            float(val_u[idx]) if val_u is not None else None,
            y_scale=y_scale,
            u_scale=u_scale,
        )
        if not ok:
            return None
    return (float(val_ts[0]), float(val_ts[-1]))


def _detect_duplicate_recording_samples(
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    *,
    min_contiguous_run: int = MIN_DUPLICATE_CONTIGUOUS_RUN,
) -> tuple[DuplicateCheckStatus, tuple[float, float] | None]:
    """优先检出全量精确重放，再以含输入与步长分桶的动态指纹检出复制或保守判定未决。"""
    if meta.timestamps.size == 0 or validation_io.timestamps.size == 0:
        return ("none", None)
    fit_y = meta.output_snapshot.physical_values
    val_y = validation_io.output.physical_values
    fit_u = meta.input_snapshot.physical_values if meta.input_snapshot is not None else None
    val_u = (
        validation_io.actual_input.physical_values
        if validation_io.actual_input is not None
        else None
    )
    if (fit_u is None) != (val_u is None):
        fit_u = None
        val_u = None

    full_replay = _is_exact_full_replay(
        meta.timestamps, fit_y, fit_u, validation_io.timestamps, val_y, val_u
    )
    if full_replay is not None:
        return ("duplicate", full_replay)
    return _scan_shifted_duplicates_with_status(
        meta.timestamps,
        fit_y,
        fit_u,
        validation_io.timestamps,
        val_y,
        val_u,
        min_contiguous_run=min_contiguous_run,
    )


def _resolve_stream_scope(
    *,
    independent_runs: bool,
    same_dataset: bool,
    same_session: bool,
    same_source_ref: bool,
) -> OverlapScope:
    """根据共享维度确定同数据源流的重叠作用域标签。"""
    if same_dataset and independent_runs:
        return "same_dataset"
    if not independent_runs:
        return "same_run"
    if same_session:
        return "same_session"
    if same_source_ref:
        return "same_source_ref"
    return "same_source_ref"


def _evaluate_same_stream_overlap(
    *,
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    stream_scope: OverlapScope,
    fit_aligned_range: tuple[float, float] | None,
    val_aligned_range: tuple[float, float] | None,
    fit_span: tuple[float, float] | None,
    val_span: tuple[float, float] | None,
    reasons: list[str],
    diagnostics: list[str],
    remediations: list[str],
) -> tuple[bool, bool, OverlapScope, tuple[float, float] | None]:
    """核查同一数据流内的对齐区间、窗口边界、源时间戳越界与预处理一致性。"""
    overlap_detected = False
    leakage_detected = False
    overlap_scope: OverlapScope = "none"
    overlap_interval: tuple[float, float] | None = None

    aligned_ov = _interval_overlap(fit_aligned_range, val_aligned_range)
    window_ov = _interval_overlap(fit_span, validation_io.window_time_range)
    effective_ov = _interval_overlap(fit_span, val_span)

    if aligned_ov is not None:
        overlap_detected = True
        leakage_detected = True
        overlap_scope = stream_scope
        overlap_interval = aligned_ov
        _append_unique(reasons, "interval_overlap")
        diagnostics.append(
            f"拟合与留出段来自同一数据源且对齐时间区间存在重叠或端点相接 "
            f"[{aligned_ov[0]:.6g}, {aligned_ov[1]:.6g}]。"
        )
    elif window_ov is not None:
        overlap_detected = True
        leakage_detected = True
        overlap_scope = stream_scope
        overlap_interval = window_ov
        _append_unique(reasons, "window_range_overlap")
        diagnostics.append(
            f"留出冻结窗口时间范围侵入拟合区间 [{window_ov[0]:.6g}, {window_ov[1]:.6g}]，"
            "拒绝在可能泄漏边界样本的窗口上验证。"
        )
    elif effective_ov is not None:
        overlap_detected = True
        leakage_detected = True
        overlap_scope = stream_scope
        overlap_interval = effective_ov
        _append_unique(reasons, "preprocessing_alignment_leakage")
        diagnostics.append(
            "留出段预处理对齐的源时间戳侵入拟合区间 "
            f"[{effective_ov[0]:.6g}, {effective_ov[1]:.6g}]，存在跨界信息泄漏。"
        )

    if overlap_detected:
        remediations.append("确保留出窗口与拟合区间之间保留明确时间间隔，或改用另一次独立实测运行。")

    preproc_changed = _check_same_stream_preprocessing(
        meta, validation_io, reasons, diagnostics, remediations
    )
    if preproc_changed:
        leakage_detected = True
        overlap_scope = stream_scope if overlap_scope == "none" else overlap_scope

    return (overlap_detected, leakage_detected, overlap_scope, overlap_interval)


def _check_overlap_and_leakage(
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    *,
    min_contiguous_run: int = MIN_DUPLICATE_CONTIGUOUS_RUN,
) -> tuple[OverlapReport, list[str], list[str], list[str]]:
    """核查拟合段与留出段的独立性、来源/内容重放、区间重叠及同流预处理一致性。"""
    independent_runs = meta.run_id != validation_io.run_id
    same_io = meta.io_validation_id == validation_io.validation_id
    same_win = meta.window_snapshot_id == validation_io.window_snapshot_id
    same_dataset = (
        meta.dataset_id is not None
        and validation_io.dataset_id is not None
        and meta.dataset_id == validation_io.dataset_id
    )
    same_session = (
        meta.session.session_id == validation_io.session.session_id
        and meta.session.source_id == validation_io.session.source_id
    )
    both_recordings = (
        meta.session.source_kind == "recording"
        and validation_io.session.source_kind == "recording"
    )
    norm_ref_match = _normalize_source_ref(meta.source_ref) == _normalize_source_ref(
        validation_io.source_ref
    )
    same_source_ref = norm_ref_match and (
        both_recordings or meta.session.session_id == validation_io.session.session_id
    )
    same_recording_source_id = (
        both_recordings and meta.session.source_id == validation_io.session.source_id
    )
    same_stream = (
        same_io
        or same_win
        or (not independent_runs)
        or same_dataset
        or same_session
        or same_source_ref
        or same_recording_source_id
    )

    fit_aligned_range = meta.time_range
    val_ts = validation_io.timestamps
    val_aligned_range = (
        (float(val_ts[0]), float(val_ts[-1]))
        if val_ts.size > 0
        else validation_io.window_time_range
    )
    fit_span = _span_from_arrays(
        (
            meta.timestamps,
            meta.input_snapshot.source_timestamps if meta.input_snapshot is not None else None,
            meta.output_snapshot.source_timestamps,
        ),
        (fit_aligned_range, meta.window_time_range),
    )
    val_span = _span_from_arrays(
        (
            val_ts,
            validation_io.actual_input.source_timestamps
            if validation_io.actual_input is not None
            else None,
            validation_io.output.source_timestamps,
        ),
        (val_aligned_range, validation_io.window_time_range),
    )

    reasons: list[str] = []
    diagnostics: list[str] = []
    remediations: list[str] = []
    overlap_detected = False
    leakage_detected = False
    overlap_interval: tuple[float, float] | None = None
    overlap_scope: OverlapScope = "none"

    if same_io:
        overlap_detected = True
        leakage_detected = True
        overlap_scope = "same_io_validation"
        overlap_interval = _interval_overlap(fit_span, val_span)
        _append_unique(reasons, "same_io_validation")
        diagnostics.append("留出验证直接复用了拟合阶段的 IOValidationResult，属于完全数据泄漏。")
        remediations.append("选取独立运行或严格不重叠时间窗口重新执行 validate_io 后再验证。")
    elif same_win:
        overlap_detected = True
        leakage_detected = True
        overlap_scope = "same_window_snapshot"
        overlap_interval = _interval_overlap(fit_span, val_span)
        _append_unique(reasons, "same_window_snapshot")
        diagnostics.append("留出验证复用了拟合阶段的冻结窗口快照，无法验证模型泛化能力。")
        remediations.append("冻结独立于拟合区间的新窗口或使用另一次实测运行。")
    elif same_stream:
        stream_scope = _resolve_stream_scope(
            independent_runs=independent_runs,
            same_dataset=same_dataset,
            same_session=same_session,
            same_source_ref=same_source_ref or same_recording_source_id,
        )
        overlap_detected, leakage_detected, overlap_scope, overlap_interval = (
            _evaluate_same_stream_overlap(
                meta=meta,
                validation_io=validation_io,
                stream_scope=stream_scope,
                fit_aligned_range=fit_aligned_range,
                val_aligned_range=val_aligned_range,
                fit_span=fit_span,
                val_span=val_span,
                reasons=reasons,
                diagnostics=diagnostics,
                remediations=remediations,
            )
        )
    if not overlap_detected:
        dup_status, dup_interval = _detect_duplicate_recording_samples(
            meta, validation_io, min_contiguous_run=min_contiguous_run
        )
        if dup_status == "duplicate" and dup_interval is not None:
            same_stream = True
            overlap_detected = True
            leakage_detected = True
            overlap_scope = "duplicate_samples"
            overlap_interval = dup_interval
            _append_unique(reasons, "duplicate_sample_data")
            diagnostics.append(
                "检测到留出样本与拟合样本内容连续精确重合"
                f"（区间 [{dup_interval[0]:.6g}, {dup_interval[1]:.6g}]），"
                "无论同源或换名/平移时间轴均禁止使用重复原始记录自证验证。"
            )
            remediations.append("使用真正独立采集或严格不重叠的实测留出记录重新验证。")
        elif dup_status == "inconclusive":
            leakage_detected = True
            overlap_scope = "duplicate_samples"
            _append_unique(reasons, "duplicate_check_inconclusive")
            diagnostics.append(
                "拟合与留出样本命中高度重复的同输入同步长动态锚点桶且候选超出检索上限，"
                "无法排除复制或重放泄漏，保守拒绝验证。"
            )
            remediations.append("选取激励模式或工况明显独立于拟合段的真实留出实测记录再验证。")

    if overlap_detected or leakage_detected:
        summary = "检测到拟合与留出区间重叠、重复样本重放或预处理信息泄漏，已拒绝验证。"
    elif not same_stream:
        summary = "独立运行留出记录，与拟合数据无共享流。"
    else:
        summary = "同一数据源的非重叠留出分段，预处理参数一致。"

    report = OverlapReport(
        independent_runs=independent_runs,
        same_source_stream=same_stream,
        overlap_detected=overlap_detected,
        leakage_detected=leakage_detected,
        overlap_scope=overlap_scope,
        fit_time_range=fit_aligned_range,
        validation_time_range=val_aligned_range,
        fit_effective_span=fit_span,
        validation_effective_span=val_span,
        overlap_interval=overlap_interval,
        reasons=tuple(reasons),
        summary=summary,
    )
    return (report, reasons, diagnostics, remediations)


def _missing_overlaps_zoh_span(item: MissingInterval, t_start: float, t_end: float) -> bool:
    """判断缺失或未对齐区间是否落在零阶保持预测演进区间 [t_start, t_end) 内。"""
    if item.start_time is None:
        return True
    end_time = item.end_time if item.end_time is not None else item.start_time
    if end_time <= item.start_time:
        return (t_start - OVERLAP_TIME_EPS) <= item.start_time < (t_end - OVERLAP_TIME_EPS)
    return (
        item.start_time < (t_end - OVERLAP_TIME_EPS)
        and end_time > (t_start + OVERLAP_TIME_EPS)
    )


def _check_first_order_validation_io(
    model: FirstOrderModel,
    validation_io: IOValidationResult,
    thresholds: ValidationThresholds,
    *,
    initial_output_mode: InitialOutputMode,
) -> tuple[list[str], list[str], list[str], list[QualityFlag]]:
    """校验一阶模型留出段 I/O 就绪性、有效计分样本数、单位一致性、单调性与缺失区间。"""
    reasons: list[str] = []
    diagnostics: list[str] = []
    remediations: list[str] = []
    extra_flags: list[QualityFlag] = []

    if thresholds.unit != model.output_unit:
        _append_unique(reasons, "threshold_unit_mismatch")
        diagnostics.append(
            f"预登记阈值单位 {thresholds.unit} 与模型输出单位 {model.output_unit} 不一致。"
        )
        remediations.append(f"将 ValidationThresholds.unit 修正为 {model.output_unit} 并核对数值。")
        extra_flags.append("invalid")

    if validation_io.actual_input is None:
        _append_unique(reasons, "missing_actual_input")
        diagnostics.append("留出 I/O 缺少对象实际输入通道（actual_input=None），无法前向仿真预测。")
        remediations.append("补充实际输入通道并重新执行 validate_io。")
        extra_flags.append("insufficient")

    if not validation_io.plant_io_ready or validation_io.degraded:
        _append_unique(reasons, "validation_io_not_ready")
        for item in validation_io.degradation_reasons:
            _append_unique(reasons, item)
        diagnostics.append("留出段 I/O 校验处于降级状态（plant_io_ready=False），拒绝验证。")
        remediations.append("排查留出段断点、缺测或未确认通道映射后重新采集有效留出记录。")
        extra_flags.append("invalid")

    if validation_io.session.time_unit != model.time_unit:
        _append_unique(reasons, "time_unit_mismatch")
        diagnostics.append(
            f"留出段时钟单位 {validation_io.session.time_unit} "
            f"与模型时间单位 {model.time_unit} 不一致。"
        )
        remediations.append("统一拟合与留出记录的时间轴单位后再验证。")
        extra_flags.append("invalid")

    if validation_io.output.unit != model.output_unit:
        _append_unique(reasons, "unit_mismatch")
        diagnostics.append(
            f"留出段输出单位 {validation_io.output.unit} "
            f"与模型输出单位 {model.output_unit} 不一致。"
        )
        remediations.append("在 channels.toml 中统一输出物理单位与换算系数。")
        extra_flags.append("invalid")

    if (
        validation_io.actual_input is not None
        and validation_io.actual_input.unit != model.input_unit
    ):
        _append_unique(reasons, "unit_mismatch")
        diagnostics.append(
            f"留出段输入单位 {validation_io.actual_input.unit} "
            f"与模型输入单位 {model.input_unit} 不一致。"
        )
        remediations.append("在 channels.toml 中统一输入物理单位与换算系数。")
        extra_flags.append("invalid")

    ts = validation_io.timestamps
    scored_count = (
        max(0, int(ts.size) - 1) if initial_output_mode == "first_sample" else int(ts.size)
    )
    if scored_count < thresholds.min_sample_count:
        _append_unique(reasons, "insufficient_validation_samples")
        diagnostics.append(
            f"留出段有效计分样本数为 {scored_count}（总样本 {ts.size}），"
            f"低于预登记最小样本数 {thresholds.min_sample_count}。"
        )
        remediations.append("延长独立留出观测区间以满足最小计分样本数要求。")
        extra_flags.append("insufficient")

    if validation_io.actual_input is None:
        return (reasons, diagnostics, remediations, extra_flags)

    u_sig = validation_io.actual_input
    y_sig = validation_io.output
    has_invalid = (
        not np.all(u_sig.valid_mask)
        or not np.all(y_sig.valid_mask)
        or not np.all(np.isfinite(ts))
        or not np.all(np.isfinite(u_sig.physical_values))
        or not np.all(np.isfinite(y_sig.physical_values))
    )
    if has_invalid:
        _append_unique(reasons, "non_finite_or_invalid_samples")
        diagnostics.append("留出段输入或输出包含无效或非有限样本，拒绝验证。")
        remediations.append("选取无缺失、无无效值的连续留出窗口。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
        _append_unique(reasons, "non_monotonic_timestamps")
        diagnostics.append("留出段时间轴非严格单调递增，无法确定性前向仿真。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.all(np.isfinite(ts)):
        blocking = [
            item
            for item in validation_io.missing_intervals
            if u_sig.channel_id in item.channel_ids
            and _missing_overlaps_zoh_span(item, float(ts[0]), float(ts[-1]))
        ]
        if blocking:
            _append_unique(reasons, "missing_validation_input_intervals")
            diagnostics.append(
                f"留出段实际输入通道 {u_sig.channel_id} 存在 {len(blocking)} 处缺失/未对齐区间，"
                "拒绝跨缺失区间前向预测。"
            )
            remediations.append("选取实际输入完整连续的留出区间重新验证。")
            extra_flags.append("missing")

    return (reasons, diagnostics, remediations, extra_flags)


def _check_free_decay_constant_input(
    validation_io: IOValidationResult,
    reasons: list[str],
    diagnostics: list[str],
    extra_flags: list[QualityFlag],
) -> None:
    """按防溢出半跨度校验自由衰减留出段中可选的实际输入保持恒定。"""
    if validation_io.actual_input is None or validation_io.timestamps.size < 2:
        return
    u_vals = validation_io.actual_input.physical_values
    if not np.all(np.isfinite(u_vals)):
        return
    half_span = _safe_half_span(u_vals)
    u_abs_max = float(np.max(np.abs(u_vals)))
    half_tol = 0.5 * DEFAULT_MAX_RELATIVE_INPUT_VARIATION * u_abs_max
    if math.isfinite(half_span) and half_span <= half_tol:
        return
    _append_unique(reasons, "non_constant_input_in_free_decay")
    diagnostics.append("留出段存在变化的实际输入，属于受迫响应而非自由衰减。")
    extra_flags.append("invalid")


def _check_free_decay_validation_io(
    model: DampingModel,
    validation_io: IOValidationResult,
    thresholds: ValidationThresholds,
) -> tuple[list[str], list[str], list[str], list[QualityFlag]]:
    """校验自由衰减留出段前提：允许无主动输入，拦截闭环、受迫输入、单位不匹配与降级。"""
    reasons: list[str] = []
    diagnostics: list[str] = []
    remediations: list[str] = []
    extra_flags: list[QualityFlag] = []

    if thresholds.unit != model.output_unit:
        _append_unique(reasons, "threshold_unit_mismatch")
        diagnostics.append(
            f"预登记阈值单位 {thresholds.unit} 与衰减模型输出单位 {model.output_unit} 不一致。"
        )
        remediations.append(f"将 ValidationThresholds.unit 修正为 {model.output_unit}。")
        extra_flags.append("invalid")

    if validation_io.loop_mode == "closed_loop":
        _append_unique(reasons, "closed_loop_not_free_decay")
        diagnostics.append("闭环留出记录不属于无激励自由衰减，拒绝用于自由衰减验证。")
        remediations.append("选取开环无主动激励的后续衰减段进行验证。")
        extra_flags.append("invalid")

    blocking_io = [
        item for item in validation_io.degradation_reasons if item != "missing_actual_input"
    ]
    if blocking_io:
        _append_unique(reasons, "validation_io_not_ready")
        for item in blocking_io:
            _append_unique(reasons, item)
        diagnostics.append(f"自由衰减留出段存在阻断性质量降级（{', '.join(blocking_io)}）。")
        remediations.append("排查断点或通道声明后再验证。")
        extra_flags.append("invalid")

    if validation_io.session.time_unit != model.time_unit:
        _append_unique(reasons, "time_unit_mismatch")
        diagnostics.append(
            f"留出段时钟单位 {validation_io.session.time_unit} "
            f"与模型时间单位 {model.time_unit} 不一致。"
        )
        extra_flags.append("invalid")

    if validation_io.output.unit != model.output_unit:
        _append_unique(reasons, "unit_mismatch")
        diagnostics.append(
            f"留出段输出单位 {validation_io.output.unit} "
            f"与模型输出单位 {model.output_unit} 不一致。"
        )
        extra_flags.append("invalid")

    ts = validation_io.timestamps
    y_sig = validation_io.output
    if ts.size < thresholds.min_sample_count:
        _append_unique(reasons, "insufficient_validation_samples")
        diagnostics.append(
            f"留出衰减段样本数为 {ts.size}，低于最小样本数 {thresholds.min_sample_count}。"
        )
        extra_flags.append("insufficient")

    has_invalid = (
        not np.all(y_sig.valid_mask)
        or not np.all(np.isfinite(ts))
        or not np.all(np.isfinite(y_sig.physical_values))
    )
    if has_invalid:
        _append_unique(reasons, "non_finite_or_invalid_samples")
        diagnostics.append("留出衰减段输出包含无效或非有限样本，拒绝验证。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
        _append_unique(reasons, "non_monotonic_timestamps")
        diagnostics.append("留出衰减段时间轴非严格单调递增。")
        extra_flags.append("invalid")

    _check_free_decay_constant_input(validation_io, reasons, diagnostics, extra_flags)
    return (reasons, diagnostics, remediations, extra_flags)


def _safe_population_std(values: np.ndarray) -> float | None:
    """按最大绝对值预缩放计算总体标准差，非有限值返回 None。"""
    if values.size == 0:
        return 0.0
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        abs_max = float(np.max(np.abs(values)))
        if abs_max == 0.0:
            return 0.0
        if not math.isfinite(abs_max):
            return None
        scaled = values / abs_max
        std_val = abs_max * _scaled_rms(scaled - float(np.mean(scaled)))
    return std_val if math.isfinite(std_val) else None


def _evaluate_validation_dynamics(
    y_vals: np.ndarray,
    y_pred: np.ndarray,
    thresholds: ValidationThresholds,
    *,
    exclude_first_sample: bool,
) -> DynamicEvidence | None:
    """核算计分区间内的预测与实测动态标准差并构造结构化动态证据，溢出返回 None。

    若未显式预登记 min_dynamic_std，则保守采用 max_rmse 作为动态标准差下限。
    """
    score_y_meas = y_vals[1:] if exclude_first_sample else y_vals
    score_y_pred = y_pred[1:] if exclude_first_sample else y_pred
    pred_std = _safe_population_std(score_y_pred)
    meas_std = _safe_population_std(score_y_meas)
    if pred_std is None or meas_std is None:
        return None
    if thresholds.min_dynamic_std is not None:
        dyn_floor = thresholds.min_dynamic_std
        source: DynamicThresholdSource = "explicit_min_dynamic_std"
    else:
        dyn_floor = thresholds.max_rmse
        source = "default_max_rmse"
    return DynamicEvidence(
        predicted_std=pred_std,
        measured_std=meas_std,
        threshold=dyn_floor,
        threshold_source=source,
        unit=thresholds.unit,
        passed=(pred_std > dyn_floor and meas_std > dyn_floor),
    )


def _resolve_initial_output(
    model: FirstOrderModel,
    u_vals: np.ndarray,
    y_vals: np.ndarray,
    *,
    mode: InitialOutputMode,
    explicit_initial_output: float | None,
) -> float:
    """按指定因果初态模式计算留出前向预测初值，不触碰留出后续样本。"""
    if mode == "first_sample":
        return float(y_vals[0])
    if mode == "model_steady_state":
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            du = float(u_vals[0]) - model.baseline_input
            return float(model.baseline_output + model.gain * du)
    if explicit_initial_output is None:
        raise ValueError("initial_output_mode='explicit' 时必须提供有限的 initial_output")
    return explicit_initial_output


def _safe_r2(score_y_meas: np.ndarray, rmse: float) -> tuple[float | None, bool]:
    """在防溢出上下文中核算决定系数 R²，返回 (R², 是否数值有效)。"""
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        y_abs_max = float(np.max(np.abs(score_y_meas)))
        if y_abs_max == 0.0:
            return (None, True)
        y_scaled = score_y_meas / y_abs_max
        y_std_pop = y_abs_max * _scaled_rms(y_scaled - float(np.mean(y_scaled)))
        if y_std_pop <= 0.0:
            return (None, True)
        ratio = rmse / y_std_pop
        r2 = 1.0 - ratio * ratio
    if not math.isfinite(ratio) or not math.isfinite(r2):
        return (None, False)
    return (r2, True)


def _compute_validation_metrics(
    y_meas: np.ndarray,
    y_pred: np.ndarray,
    unit: str,
    *,
    exclude_first_sample: bool,
) -> ValidationMetrics | None:
    """按统一符号约定 residuals = y_meas - y_pred 核算留出区间的 RMSE、偏差与 R²。"""
    score_y_meas = y_meas[1:] if exclude_first_sample else y_meas
    score_y_pred = y_pred[1:] if exclude_first_sample else y_pred
    if score_y_meas.size == 0:
        return None

    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        residuals = score_y_meas - score_y_pred
        if not np.all(np.isfinite(residuals)):
            return None
        max_abs = float(np.max(np.abs(residuals)))
        rmse = _scaled_rms(residuals)
        bias = 0.0 if max_abs == 0.0 else max_abs * float(np.mean(residuals / max_abs))
        abs_bias = abs(bias)

    r2, r2_valid = _safe_r2(score_y_meas, rmse)
    scalars = (rmse, bias, abs_bias, max_abs)
    if not r2_valid or not all(math.isfinite(v) for v in scalars):
        return None
    return ValidationMetrics(
        rmse=rmse,
        bias=bias,
        abs_bias=abs_bias,
        max_abs_error=max_abs,
        r2=r2,
        unit=unit,
        sample_count=int(score_y_meas.size),
        excluded_initial_sample=exclude_first_sample,
    )


def _evaluate_thresholds(
    metrics: ValidationMetrics,
    thresholds: ValidationThresholds,
) -> tuple[ThresholdCheck, ...]:
    """逐项核对 RMSE、偏差与可选极值/R² 预登记阈值。"""
    checks: list[ThresholdCheck] = [
        ThresholdCheck(
            name="rmse",
            observed=metrics.rmse,
            threshold=thresholds.max_rmse,
            operator="<=",
            unit=thresholds.unit,
            passed=metrics.rmse <= thresholds.max_rmse,
            detail=(
                f"RMSE={metrics.rmse:.6g} {thresholds.unit} "
                f"{'<=' if metrics.rmse <= thresholds.max_rmse else '>'} "
                f"阈值 {thresholds.max_rmse:.6g} {thresholds.unit}"
            ),
        ),
        ThresholdCheck(
            name="abs_bias",
            observed=metrics.abs_bias,
            threshold=thresholds.max_abs_bias,
            operator="<=",
            unit=thresholds.unit,
            passed=metrics.abs_bias <= thresholds.max_abs_bias,
            detail=(
                f"|偏差|={metrics.abs_bias:.6g} {thresholds.unit}（bias={metrics.bias:.6g}）"
                f"{'<=' if metrics.abs_bias <= thresholds.max_abs_bias else '>'} "
                f"阈值 {thresholds.max_abs_bias:.6g} {thresholds.unit}"
            ),
        ),
    ]
    if thresholds.max_abs_error is not None:
        ok = metrics.max_abs_error <= thresholds.max_abs_error
        checks.append(
            ThresholdCheck(
                name="max_abs_error",
                observed=metrics.max_abs_error,
                threshold=thresholds.max_abs_error,
                operator="<=",
                unit=thresholds.unit,
                passed=ok,
                detail=(
                    f"最大绝对误差={metrics.max_abs_error:.6g} {thresholds.unit} "
                    f"{'<=' if ok else '>'} 阈值 {thresholds.max_abs_error:.6g} {thresholds.unit}"
                ),
            )
        )
    if thresholds.min_r2 is not None:
        ok = metrics.r2 is not None and metrics.r2 >= thresholds.min_r2
        obs_text = f"{metrics.r2:.6g}" if metrics.r2 is not None else "不可计算"
        checks.append(
            ThresholdCheck(
                name="r2",
                observed=metrics.r2,
                threshold=thresholds.min_r2,
                operator=">=",
                unit=None,
                passed=ok,
                detail=f"R²={obs_text} {'>=' if ok else '<'} 阈值 {thresholds.min_r2:.6g}",
            )
        )
    return tuple(checks)


def _make_rejected_result(
    *,
    run_id: str,
    experiment_name: str,
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    thresholds: ValidationThresholds,
    overlap: OverlapReport,
    status: ModelStatus,
    initial_output_mode: InitialOutputMode | None,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
    remediations: Sequence[str],
    extra_flags: Sequence[QualityFlag],
    dynamic_evidence: DynamicEvidence | None = None,
) -> ModelValidationResult:
    """构造未通过前置核查或不可辨识时的拒绝验证结果，保留独立只读溯源与补测建议。"""
    ts = _immutable_float_array(validation_io.timestamps)
    u_vals = (
        _immutable_float_array(validation_io.actual_input.physical_values)
        if validation_io.actual_input is not None
        else None
    )
    y_vals = _immutable_float_array(validation_io.output.physical_values)
    in_snapshot = (
        _clone_immutable_signal(validation_io.actual_input)
        if validation_io.actual_input is not None
        else None
    )
    out_snapshot = _clone_immutable_signal(validation_io.output)
    val_range = (float(ts[0]), float(ts[-1])) if ts.size > 0 else validation_io.window_time_range
    quality_flags = merge_quality_flags(
        merge_quality_flags(meta.quality_flags, validation_io.quality_flags),
        extra_flags,
    )

    tuning_blocks: list[str] = ["not_validated" if status == "unvalidated" else status]
    if not meta.is_complete_plant_model:
        _append_unique(tuning_blocks, "not_complete_plant_model")
    for item in reasons:
        _append_unique(tuning_blocks, item)

    limitations: list[str] = []
    if not meta.is_complete_plant_model:
        limitations.append(FREE_DECAY_TUNING_LIMITATION)
    if status == "unidentifiable":
        limitations.append(
            "上游模型处于不可辨识状态（status='unidentifiable'），禁止进入 PID 参数整定。"
        )
    else:
        limitations.append(
            "当前验证未满足独立留出或数据质量前提，模型仍为未验证状态，禁止进入 PID 参数整定。"
        )

    return ModelValidationResult(
        validation_id=f"mval-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=MODEL_VALIDATION_METHOD,
        algorithm_version=MODEL_VALIDATION_ALGORITHM_VERSION,
        model_kind=meta.model_kind,
        is_complete_plant_model=meta.is_complete_plant_model,
        identification_id=meta.identification_id,
        fit_run_id=meta.run_id,
        fit_experiment_name=meta.experiment_name,
        fit_io_validation_id=meta.io_validation_id,
        fit_window_snapshot_id=meta.window_snapshot_id,
        fit_dataset_id=meta.dataset_id,
        fit_source_ref=meta.source_ref,
        fit_session=meta.session,
        fit_time_range=meta.time_range,
        fit_sample_count=meta.sample_count,
        validation_io_id=validation_io.validation_id,
        validation_window_snapshot_id=validation_io.window_snapshot_id,
        validation_dataset_id=validation_io.dataset_id,
        validation_source_ref=validation_io.source_ref,
        validation_session=validation_io.session,
        validation_time_range=val_range,
        validation_sample_count=int(ts.size),
        input_channel_id=(
            validation_io.actual_input.channel_id
            if validation_io.actual_input is not None
            else None
        ),
        output_channel_id=validation_io.output.channel_id,
        input_unit=(
            validation_io.actual_input.unit if validation_io.actual_input is not None else None
        ),
        output_unit=validation_io.output.unit,
        time_unit=validation_io.session.time_unit,
        initial_output_mode=initial_output_mode,
        resolved_initial_output=None,
        thresholds=thresholds,
        overlap=overlap,
        status=status,
        ready_for_tuning=False,
        tuning_block_reasons=tuple(tuning_blocks),
        rejection_reasons=tuple(reasons),
        threshold_checks=(),
        metrics=None,
        model=meta.model,
        parameter_uncertainty=meta.uncertainty,
        timestamps=ts,
        measured_input=u_vals,
        measured_output=y_vals,
        predicted_output=None,
        residuals=None,
        validation_input_snapshot=in_snapshot,
        validation_output_snapshot=out_snapshot,
        alignment=validation_io.alignment,
        missing_intervals=validation_io.missing_intervals,
        quality_flags=quality_flags,
        assumptions=(
            "独立留出验证要求拟合与验证区间无重叠、预处理不使用留出信息且通道单位一致。",
            f"预登记阈值来源：{thresholds.source}。",
        ),
        diagnostics=tuple(diagnostics),
        limitations=tuple(limitations),
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
        dynamic_evidence=dynamic_evidence,
    )


def _predict_validation_curve(
    model: FirstOrderModel | DampingModel,
    ts: np.ndarray,
    u_vals: np.ndarray | None,
    y_vals: np.ndarray,
    *,
    initial_output_mode: InitialOutputMode,
    explicit_y0: float | None,
) -> tuple[np.ndarray | None, float | None, str | None]:
    """执行只读前向预测并校验有限数值，返回 (独立不可写预测曲线, 初态值, 溢出错误描述)。"""
    if isinstance(model, FirstOrderModel):
        assert u_vals is not None
        resolved_y0 = _resolve_initial_output(
            model,
            u_vals,
            y_vals,
            mode=initial_output_mode,
            explicit_initial_output=explicit_y0,
        )
        if not math.isfinite(resolved_y0):
            return (None, None, "留出预测初始状态超出 float64 有限范围。")
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            raw_pred = model.predict(ts, u_vals, initial_output=resolved_y0)
        if not np.all(np.isfinite(raw_pred)):
            return (None, None, "一阶模型前向预测出现非有限值。")
        return (_immutable_float_array(raw_pred), resolved_y0, None)

    try:
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            raw_pred = model.predict(ts)
    except ValueError as exc:
        return (None, None, f"自由衰减前向预测超出有限浮点范围：{exc}")
    if not np.all(np.isfinite(raw_pred)):
        return (None, None, "自由衰减前向预测出现非有限值。")
    return (_immutable_float_array(raw_pred), None, None)


def _safe_residuals(y_vals: np.ndarray, y_pred: np.ndarray) -> np.ndarray | None:
    """在屏蔽溢出告警下计算 y_vals - y_pred，存在非有限值时返回 None。"""
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        diff = y_vals - y_pred
    if not np.all(np.isfinite(diff)):
        return None
    return _immutable_float_array(diff)


def _build_evaluated_result(
    *,
    run_id: str,
    experiment_name: str,
    meta: _IdentificationMeta,
    validation_io: IOValidationResult,
    thresholds: ValidationThresholds,
    overlap: OverlapReport,
    initial_output_mode: InitialOutputMode | None,
    resolved_initial_output: float | None,
    ts: np.ndarray,
    u_vals: np.ndarray | None,
    y_vals: np.ndarray,
    y_pred: np.ndarray,
    residuals: np.ndarray,
    metrics: ValidationMetrics,
    checks: tuple[ThresholdCheck, ...],
    dynamic_evidence: DynamicEvidence,
) -> ModelValidationResult:
    """核算留出阈值判定、四态状态与整定门禁，返回深度只读 ModelValidationResult。"""
    failed_checks = [chk for chk in checks if not chk.passed]
    all_passed = not failed_checks
    status: ModelStatus = "validated" if all_passed else "failed"

    tuning_blocks: list[str] = []
    limitations: list[str] = []
    remediations: list[str] = []
    if not all_passed:
        _append_unique(tuning_blocks, "validation_failed")
        limitations.append(
            "留出验证误差或偏差超出预登记阈值（status='failed'），禁止进入 PID 参数整定。"
        )
        remediations.append(
            "核查拟合与留出工况一致性、传感器零偏或换算系数，或改用更高阶/分区模型后重新辨识。"
        )
    for chk in failed_checks:
        _append_unique(tuning_blocks, FAILED_CHECK_BLOCK_REASON.get(chk.name, chk.name))
    if not meta.is_complete_plant_model:
        _append_unique(tuning_blocks, "not_complete_plant_model")
        limitations.append(FREE_DECAY_TUNING_LIMITATION)
        remediations.append("若需进行 PID 参数整定，须采集带实际输入的受迫响应并辨识完整对象模型。")

    dyn_floor = (
        thresholds.min_dynamic_std
        if thresholds.min_dynamic_std is not None
        else thresholds.max_rmse
    )
    dyn_note = (
        f"采用显式预登记动态标准差门槛 min_dynamic_std={dyn_floor:.6g} {thresholds.unit}。"
        if thresholds.min_dynamic_std is not None
        else (
            f"未指定独立 min_dynamic_std，保守要求计分区间预测与实测标准差均高于 "
            f"max_rmse={dyn_floor:.6g} {thresholds.unit}。"
        )
    )
    assumptions = [
        "验证阶段保持拟合得到的模型参数与物理换算不变，仅按留出输入或衰减时间轴前向仿真预测。",
        f"预登记阈值来源：{thresholds.source}。",
        dyn_note,
    ]
    if metrics.excluded_initial_sample:
        assumptions.append(
            "first_sample 模式使用留出首样本初始化状态，展示数组保留首点，"
            "误差计分与有效样本数已排除首点。"
        )

    in_snapshot = (
        _clone_immutable_signal(validation_io.actual_input)
        if validation_io.actual_input is not None
        else None
    )
    out_snapshot = _clone_immutable_signal(validation_io.output)
    ready_for_tuning = all_passed and meta.is_complete_plant_model
    val_range = (float(ts[0]), float(ts[-1])) if ts.size > 0 else validation_io.window_time_range
    quality_flags = merge_quality_flags(meta.quality_flags, validation_io.quality_flags)

    return ModelValidationResult(
        validation_id=f"mval-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=MODEL_VALIDATION_METHOD,
        algorithm_version=MODEL_VALIDATION_ALGORITHM_VERSION,
        model_kind=meta.model_kind,
        is_complete_plant_model=meta.is_complete_plant_model,
        identification_id=meta.identification_id,
        fit_run_id=meta.run_id,
        fit_experiment_name=meta.experiment_name,
        fit_io_validation_id=meta.io_validation_id,
        fit_window_snapshot_id=meta.window_snapshot_id,
        fit_dataset_id=meta.dataset_id,
        fit_source_ref=meta.source_ref,
        fit_session=meta.session,
        fit_time_range=meta.time_range,
        fit_sample_count=meta.sample_count,
        validation_io_id=validation_io.validation_id,
        validation_window_snapshot_id=validation_io.window_snapshot_id,
        validation_dataset_id=validation_io.dataset_id,
        validation_source_ref=validation_io.source_ref,
        validation_session=validation_io.session,
        validation_time_range=val_range,
        validation_sample_count=int(ts.size),
        input_channel_id=(
            validation_io.actual_input.channel_id
            if validation_io.actual_input is not None
            else None
        ),
        output_channel_id=validation_io.output.channel_id,
        input_unit=(
            validation_io.actual_input.unit if validation_io.actual_input is not None else None
        ),
        output_unit=validation_io.output.unit,
        time_unit=validation_io.session.time_unit,
        initial_output_mode=initial_output_mode,
        resolved_initial_output=resolved_initial_output,
        thresholds=thresholds,
        overlap=overlap,
        status=status,
        ready_for_tuning=ready_for_tuning,
        tuning_block_reasons=tuple(tuning_blocks),
        rejection_reasons=(),
        threshold_checks=checks,
        metrics=metrics,
        model=meta.model,
        parameter_uncertainty=meta.uncertainty,
        timestamps=ts,
        measured_input=u_vals,
        measured_output=y_vals,
        predicted_output=y_pred,
        residuals=residuals,
        validation_input_snapshot=in_snapshot,
        validation_output_snapshot=out_snapshot,
        alignment=validation_io.alignment,
        missing_intervals=validation_io.missing_intervals,
        quality_flags=quality_flags,
        assumptions=tuple(assumptions),
        diagnostics=tuple(item.detail for item in checks),
        limitations=tuple(limitations),
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
        dynamic_evidence=dynamic_evidence,
    )


def validate_holdout_model(
    *,
    run_id: str,
    experiment_name: str,
    identification: IdentifiableResult,
    validation_io: IOValidationResult,
    thresholds: ValidationThresholds,
    initial_output_mode: InitialOutputMode = "first_sample",
    initial_output: float | None = None,
) -> ModelValidationResult:
    """用独立留出实测 I/O 记录前向验证已辨识模型，并输出是否允许进入整定的判定。"""
    if not isinstance(thresholds, ValidationThresholds):
        raise ValueError("thresholds 必须为 ValidationThresholds 实例")
    if initial_output_mode not in VALID_INITIAL_OUTPUT_MODES:
        raise ValueError(f"不支持的 initial_output_mode：{initial_output_mode}")
    explicit_y0 = (
        _validate_finite_float(initial_output, "initial_output")
        if initial_output is not None
        else None
    )
    if initial_output_mode != "explicit" and explicit_y0 is not None:
        raise ValueError("仅当 initial_output_mode='explicit' 时允许传入 initial_output")

    meta = _extract_meta(identification)
    overlap, ov_reasons, ov_diag, ov_rem = _check_overlap_and_leakage(
        meta,
        validation_io,
        min_contiguous_run=thresholds.min_sample_count,
    )

    if not meta.identifiable or meta.status == "unidentifiable" or meta.model is None:
        reasons = list(meta.rejection_reasons) or ["model_unidentifiable"]
        diag = [
            f"上游辨识结果 {meta.identification_id} 状态为 '{meta.status}'"
            f"（identifiable={meta.identifiable}），不存在可供留出验证的有效模型。"
        ]
        rems = [
            "施加充分激励并确保实际输入与输出通道质量达标后重新辨识模型。"
            if meta.is_complete_plant_model
            else (
                "在开环无激励条件下重新采集足够周期的自由衰减记录；"
                "若需整定 PID 须辨识完整对象模型。"
            )
        ]
        return _make_rejected_result(
            run_id=run_id,
            experiment_name=experiment_name,
            meta=meta,
            validation_io=validation_io,
            thresholds=thresholds,
            overlap=overlap,
            status="unidentifiable",
            initial_output_mode=initial_output_mode if meta.is_complete_plant_model else None,
            reasons=reasons,
            diagnostics=diag,
            remediations=rems,
            extra_flags=("insufficient",),
        )

    if isinstance(meta.model, FirstOrderModel):
        io_reasons, io_diag, io_rem, io_flags = _check_first_order_validation_io(
            meta.model,
            validation_io,
            thresholds,
            initial_output_mode=initial_output_mode,
        )
        effective_mode: InitialOutputMode | None = initial_output_mode
    else:
        io_reasons, io_diag, io_rem, io_flags = _check_free_decay_validation_io(
            meta.model, validation_io, thresholds
        )
        effective_mode = None

    all_reasons: list[str] = []
    for item in (*ov_reasons, *io_reasons):
        _append_unique(all_reasons, item)
    all_diag = [*ov_diag, *io_diag]
    all_rem: list[str] = []
    for item in (*ov_rem, *io_rem):
        _append_unique(all_rem, item)
    extra_flags: list[QualityFlag] = list(io_flags)
    if ov_reasons:
        extra_flags.append("invalid")

    if all_reasons:
        return _make_rejected_result(
            run_id=run_id,
            experiment_name=experiment_name,
            meta=meta,
            validation_io=validation_io,
            thresholds=thresholds,
            overlap=overlap,
            status="unvalidated",
            initial_output_mode=effective_mode,
            reasons=all_reasons,
            diagnostics=all_diag,
            remediations=all_rem,
            extra_flags=extra_flags,
        )

    ts = _immutable_float_array(validation_io.timestamps)
    y_vals = _immutable_float_array(validation_io.output.physical_values)
    u_vals = (
        _immutable_float_array(validation_io.actual_input.physical_values)
        if isinstance(meta.model, FirstOrderModel) and validation_io.actual_input is not None
        else None
    )
    y_pred, resolved_y0, pred_err = _predict_validation_curve(
        meta.model,
        ts,
        u_vals,
        y_vals,
        initial_output_mode=initial_output_mode,
        explicit_y0=explicit_y0,
    )
    residuals = _safe_residuals(y_vals, y_pred) if y_pred is not None else None
    exclude_first = effective_mode == "first_sample"
    metrics = (
        _compute_validation_metrics(
            y_vals, y_pred, thresholds.unit, exclude_first_sample=exclude_first
        )
        if y_pred is not None and residuals is not None
        else None
    )
    if y_pred is None or residuals is None or metrics is None:
        return _make_rejected_result(
            run_id=run_id,
            experiment_name=experiment_name,
            meta=meta,
            validation_io=validation_io,
            thresholds=thresholds,
            overlap=overlap,
            status="unvalidated",
            initial_output_mode=effective_mode,
            reasons=("prediction_numeric_overflow",),
            diagnostics=(pred_err or "留出预测残差或误差指标计算超出 float64 有限范围。",),
            remediations=("核查留出时间区间与通道量级后再执行验证。",),
            extra_flags=("invalid",),
        )

    checks = _evaluate_thresholds(metrics, thresholds)
    all_passed = all(chk.passed for chk in checks)
    dynamic_evidence = _evaluate_validation_dynamics(
        y_vals,
        y_pred,
        thresholds,
        exclude_first_sample=exclude_first,
    )
    if dynamic_evidence is None:
        return _make_rejected_result(
            run_id=run_id,
            experiment_name=experiment_name,
            meta=meta,
            validation_io=validation_io,
            thresholds=thresholds,
            overlap=overlap,
            status="unvalidated",
            initial_output_mode=effective_mode,
            reasons=("prediction_numeric_overflow",),
            diagnostics=("留出动态幅值统计超出 float64 有限范围。",),
            remediations=("核查留出时间区间与通道量级后再执行验证。",),
            extra_flags=("invalid",),
        )

    if all_passed and not dynamic_evidence.passed:
        return _make_rejected_result(
            run_id=run_id,
            experiment_name=experiment_name,
            meta=meta,
            validation_io=validation_io,
            thresholds=thresholds,
            overlap=overlap,
            status="unvalidated",
            initial_output_mode=effective_mode,
            reasons=("insufficient_validation_dynamics",),
            diagnostics=(
                f"留出计分区间预测标准差 {dynamic_evidence.predicted_std:.6g} {thresholds.unit}、"
                f"实测标准差 {dynamic_evidence.measured_std:.6g} {thresholds.unit} 未同时超过"
                f"动态门槛 {dynamic_evidence.threshold:.6g} {thresholds.unit}，已拒绝验证。"
            ),
            remediations=("在留出区间施加足以产生显著动态响应的阶跃/多阶跃激励，或选取真实初态瞬变记录。",),
            extra_flags=("insufficient",),
            dynamic_evidence=dynamic_evidence,
        )

    return _build_evaluated_result(
        run_id=run_id,
        experiment_name=experiment_name,
        meta=meta,
        validation_io=validation_io,
        thresholds=thresholds,
        overlap=overlap,
        initial_output_mode=effective_mode,
        resolved_initial_output=resolved_y0,
        ts=ts,
        u_vals=u_vals,
        y_vals=y_vals,
        y_pred=y_pred,
        residuals=residuals,
        metrics=metrics,
        checks=checks,
        dynamic_evidence=dynamic_evidence,
    )
