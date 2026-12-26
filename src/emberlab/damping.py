"""欠阻尼二阶自由衰减阻尼比、频率估计、物理约束校核与区间敏感性分析。"""

from __future__ import annotations

import math
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import numpy as np
from scipy.optimize import OptimizeResult, least_squares
from scipy.signal import lombscargle
from scipy.stats import t as student_t

from emberlab.data import QualityFlag, Session
from emberlab.identification import FitMetrics, ModelStatus
from emberlab.io_validation import (
    AlignmentReport,
    IOValidationResult,
    LoopMode,
    MissingInterval,
    ValidatedSignal,
)
from emberlab.window import freeze_value, merge_quality_flags, thaw_value

DAMPING_METHOD = "underdamped_second_order_free_decay_nlls"
DAMPING_ALGORITHM_VERSION = "0.1.0"
MIN_DAMPING_SAMPLES = 8
DEFAULT_MIN_CYCLES = 1.5
MIN_DECAY_SIGMA_NORM = 1e-9
MIN_DAMPING_RATIO = 1e-6
MAX_DAMPING_RATIO = 0.98
MIN_NORM_AMPLITUDE = 1e-6
MIN_INITIAL_SNR = 3.0
MIN_OSCILLATION_F_STAT = 15.0
MIN_ACTIVE_R2 = 0.35
DEFAULT_MAX_RELATIVE_INPUT_VARIATION = 1e-6
MAX_COLLINEARITY_CONDITION_NUMBER = 1e6
DEFAULT_SENSITIVITY_ZETA_THRESHOLD = 0.15
DEFAULT_SENSITIVITY_FREQ_THRESHOLD = 0.05
MAX_SAFE_EXP_ARG = 700.0
HALF_FLOAT64_MAX = 0.5 * sys.float_info.max
FREE_DECAY_TUNING_LIMITATION = (
    "自由衰减阻尼分析仅反映无激励衰减特征，不等同于完整受控对象输入输出模型，"
    "禁止直接进入 PID 参数整定（ready_for_tuning=False）。"
)
UNVALIDATED_DAMPING_LIMITATION = (
    "当前阻尼估计尚未经独立复现记录验证（status='unvalidated'），"
    "拟合误差低不能单独证明参数在不同幅值或区间下不变。"
)
MISSING_PHYSICAL_CONSTRAINTS_LIMITATION = (
    "未提供已校准的质量/转动惯量与运动坐标约束，已拒绝推算有量纲阻尼系数，"
    "仅报告数据支持的无量纲阻尼比与频率。"
)

CoordinateKind = Literal["translational", "rotational", "unknown"]
IntervalSensitivityStatus = Literal["stable", "sensitive", "insufficient"]

VALID_COORDINATE_KINDS = frozenset({"translational", "rotational", "unknown"})
TRANSLATIONAL_OUTPUT_UNITS = frozenset({"m", "mm", "cm", "um", "µm"})
ROTATIONAL_OUTPUT_UNITS = frozenset({"rad", "deg", "mrad"})
TIME_UNIT_TO_SECONDS: Mapping[str, float] = {
    "s": 1.0,
    "ms": 1e-3,
    "us": 1e-6,
    "µs": 1e-6,
}
MASS_UNIT_TO_KG: Mapping[str, float] = {
    "kg": 1.0,
    "g": 1e-3,
}
INERTIA_UNIT_TO_KG_M2: Mapping[str, float] = {
    "kg*m^2": 1.0,
    "kg·m^2": 1.0,
    "kg*m2": 1.0,
}


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _readonly_float_array(data: object) -> np.ndarray:
    """构造不可写 float64 NumPy 数组。"""
    arr = np.asarray(data, dtype=np.float64)
    arr.flags.writeable = False
    return arr


def _json_float_list(arr: np.ndarray) -> list[float | None]:
    """将浮点数组转换为严格 JSON 兼容列表，非有限值映射为 None。"""
    result: list[float | None] = []
    for item in arr.tolist():
        val = float(item)
        result.append(val if math.isfinite(val) else None)
    return result


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复字符串。"""
    if value not in items:
        items.append(value)


def _validate_required_finite_float(value: object, name: str) -> float:
    """校验必填数值参数为有限浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 超出有限浮点范围：{value}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    return numeric


def _validate_optional_finite_float(value: float | None, name: str) -> float | None:
    """校验可选数值参数为有限浮点数。"""
    if value is None:
        return None
    return _validate_required_finite_float(value, name)


def _validate_sensitivity_intervals(
    intervals: Sequence[tuple[float, float]] | None,
) -> tuple[tuple[float, float], ...] | None:
    """校验用户显式指定的区间敏感性评估子区间序列。"""
    if intervals is None:
        return None
    if isinstance(intervals, (str, bytes)) or not isinstance(intervals, Sequence):
        raise ValueError("sensitivity_intervals 必须为 (start, end) 区间序列或 None")
    if not intervals:
        raise ValueError("sensitivity_intervals 不能为空序列")

    parsed: list[tuple[float, float]] = []
    for idx, item in enumerate(intervals):
        if isinstance(item, (str, bytes)) or not isinstance(item, Sequence) or len(item) != 2:
            raise ValueError(f"sensitivity_intervals[{idx}] 必须为二元时间区间 (start, end)")
        start = _validate_required_finite_float(item[0], f"sensitivity_intervals[{idx}][0]")
        end = _validate_required_finite_float(item[1], f"sensitivity_intervals[{idx}][1]")
        if start >= end:
            raise ValueError(
                f"sensitivity_intervals[{idx}] 必须满足 start < end：({start}, {end})"
            )
        parsed.append((start, end))
    return tuple(parsed)


def _to_float_vector(values: Sequence[float] | np.ndarray, name: str) -> np.ndarray:
    """将序列转换为一维有限 float64 数组。"""
    try:
        arr = np.asarray(values, dtype=np.float64)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须全部为有限数值：{exc}") from exc
    if arr.ndim != 1:
        raise ValueError(f"{name} 必须为一维序列")
    if arr.size == 0:
        raise ValueError(f"{name} 不能为空")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} 必须全部为有限数值")
    return arr


def _frequency_units_for(time_unit: str) -> tuple[str, str, str]:
    """根据时间基准单位返回 (频率单位, 角频率单位, 衰减率单位)。"""
    freq_unit = "Hz" if time_unit == "s" else f"1/{time_unit}"
    return (freq_unit, f"rad/{time_unit}", f"1/{time_unit}")


def _scaled_rms(values: np.ndarray) -> float:
    """按最大绝对值预缩放计算均方根，覆盖直至 float64 上限的幅值。"""
    abs_max = float(np.max(np.abs(values)))
    if abs_max == 0.0:
        return 0.0
    if not math.isfinite(abs_max):
        return float("nan")
    scaled = values / abs_max
    return abs_max * float(np.sqrt(np.mean(scaled**2)))


def _compute_fit_metrics(
    y_meas: np.ndarray,
    y_fit: np.ndarray,
    unit: str,
) -> FitMetrics | None:
    """按预缩放稳定算法核算拟合区间的 RMSE、偏差、最大绝对误差与 R²。"""
    residuals = y_meas - y_fit
    if not np.all(np.isfinite(residuals)):
        return None
    max_abs = float(np.max(np.abs(residuals)))
    rmse = _scaled_rms(residuals)
    bias = 0.0 if max_abs == 0.0 else max_abs * float(np.mean(residuals / max_abs))

    y_abs_max = float(np.max(np.abs(y_meas)))
    if y_abs_max == 0.0:
        y_std_pop = 0.0
    else:
        y_scaled = y_meas / y_abs_max
        y_std_pop = y_abs_max * _scaled_rms(y_scaled - float(np.mean(y_scaled)))

    r2: float | None = None
    if y_std_pop > 0.0:
        ratio = rmse / y_std_pop
        if not math.isfinite(ratio) or not math.isfinite(ratio * ratio):
            return None
        r2 = 1.0 - ratio * ratio

    scalars = (rmse, bias, max_abs)
    if not all(math.isfinite(v) for v in scalars) or (r2 is not None and not math.isfinite(r2)):
        return None
    return FitMetrics(rmse=rmse, bias=bias, max_abs_error=max_abs, r2=r2, unit=unit)


def evaluate_free_decay(
    timestamps: np.ndarray,
    *,
    reference_time: float,
    amplitude: float,
    decay_rate: float,
    damped_angular_frequency: float,
    phase: float,
    equilibrium_offset: float,
    linear_drift_rate: float = 0.0,
) -> np.ndarray:
    """按欠阻尼自由衰减解析式计算响应曲线，拦截指数或结果溢出并返回只读数组。"""
    tau = timestamps - reference_time
    if not np.all(np.isfinite(tau)):
        raise ValueError("预测时间偏移超出有限浮点范围")
    exp_arg = -decay_rate * tau
    if not np.all(np.isfinite(exp_arg)) or bool(np.any(exp_arg > MAX_SAFE_EXP_ARG)):
        raise ValueError("预测时间戳超出指数衰减模型有限数值范围，发生指数溢出")
    angle = damped_angular_frequency * tau + phase
    if not np.all(np.isfinite(angle)):
        raise ValueError("预测时间戳导致振荡相位超出有限浮点范围")
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        envelope = np.exp(exp_arg)
        osc_term = amplitude * envelope * np.cos(angle)
        drift_term = linear_drift_rate * tau
        y_pred = equilibrium_offset + drift_term + osc_term
    if not np.all(np.isfinite(y_pred)):
        raise ValueError("前向预测输出超出有限浮点范围")
    return _readonly_float_array(y_pred)


@dataclass(frozen=True)
class PhysicalConstraints:
    """独立标定的机械物理约束，决定能否由自由衰减推导有量纲阻尼系数。"""

    coordinate_kind: CoordinateKind = "unknown"
    inertia_value: float | None = None
    inertia_unit: str | None = None
    inertia_std_error: float | None = None
    calibrated: bool = False
    coordinate_calibrated: bool = False
    evidence: str | None = None

    def __post_init__(self) -> None:
        """校验基本字段类型与有限性，不完整约束留待估计阶段显式拒绝。"""
        if self.coordinate_kind not in VALID_COORDINATE_KINDS:
            raise ValueError(f"coordinate_kind 非法：{self.coordinate_kind}")
        inertia = _validate_optional_finite_float(self.inertia_value, "inertia_value")
        inertia_se = _validate_optional_finite_float(self.inertia_std_error, "inertia_std_error")
        if inertia_se is not None and inertia_se < 0.0:
            raise ValueError(f"inertia_std_error 不能为负数：{inertia_se}")
        if not isinstance(self.calibrated, bool):
            raise ValueError("calibrated 必须为布尔值")
        if not isinstance(self.coordinate_calibrated, bool):
            raise ValueError("coordinate_calibrated 必须为布尔值")
        unit = self.inertia_unit.strip() if isinstance(self.inertia_unit, str) else None
        ev = self.evidence.strip() if isinstance(self.evidence, str) else None
        object.__setattr__(self, "inertia_value", inertia)
        object.__setattr__(self, "inertia_std_error", inertia_se)
        object.__setattr__(self, "inertia_unit", unit or None)
        object.__setattr__(self, "evidence", ev or None)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的约束字典。"""
        return {
            "coordinate_kind": self.coordinate_kind,
            "inertia_value": self.inertia_value,
            "inertia_unit": self.inertia_unit,
            "inertia_std_error": self.inertia_std_error,
            "calibrated": self.calibrated,
            "coordinate_calibrated": self.coordinate_calibrated,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class PhysicalDampingEstimate:
    """在完备校准物理约束下推导的有量纲阻尼系数、刚度与误差传播结果。"""

    coordinate_kind: Literal["translational", "rotational"]
    damping_coefficient: float
    damping_coefficient_unit: str
    damping_coefficient_std_error: float
    stiffness: float
    stiffness_unit: str
    stiffness_std_error: float
    inertia_value_si: float
    inertia_unit_si: str
    evidence: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的有量纲参数字典。"""
        return {
            "coordinate_kind": self.coordinate_kind,
            "damping_coefficient": self.damping_coefficient,
            "damping_coefficient_unit": self.damping_coefficient_unit,
            "damping_coefficient_std_error": self.damping_coefficient_std_error,
            "stiffness": self.stiffness,
            "stiffness_unit": self.stiffness_unit,
            "stiffness_std_error": self.stiffness_std_error,
            "inertia_value_si": self.inertia_value_si,
            "inertia_unit_si": self.inertia_unit_si,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class DampingModel:
    """欠阻尼二阶自由衰减模型，区分阻尼振荡频率与固有频率。"""

    damping_ratio: float
    damping_ratio_unit: str
    decay_rate: float
    decay_rate_unit: str
    damped_angular_frequency: float
    damped_frequency: float
    natural_angular_frequency: float
    natural_frequency: float
    frequency_unit: str
    angular_frequency_unit: str
    amplitude: float
    phase: float
    equilibrium_offset: float
    linear_drift_rate: float
    linear_drift_unit: str
    reference_time: float
    output_unit: str
    time_unit: str

    def predict(self, timestamps: Sequence[float] | np.ndarray) -> np.ndarray:
        """在指定时间轴上前向计算自由衰减拟合曲线，返回只读有限 NumPy 数组。"""
        ts = _to_float_vector(timestamps, "timestamps")
        if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
            raise ValueError("timestamps 必须严格单调递增")
        return evaluate_free_decay(
            ts,
            reference_time=self.reference_time,
            amplitude=self.amplitude,
            decay_rate=self.decay_rate,
            damped_angular_frequency=self.damped_angular_frequency,
            phase=self.phase,
            equilibrium_offset=self.equilibrium_offset,
            linear_drift_rate=self.linear_drift_rate,
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的模型参数字典。"""
        return {
            "damping_ratio": self.damping_ratio,
            "damping_ratio_unit": self.damping_ratio_unit,
            "decay_rate": self.decay_rate,
            "decay_rate_unit": self.decay_rate_unit,
            "damped_angular_frequency": self.damped_angular_frequency,
            "damped_frequency": self.damped_frequency,
            "natural_angular_frequency": self.natural_angular_frequency,
            "natural_frequency": self.natural_frequency,
            "frequency_unit": self.frequency_unit,
            "angular_frequency_unit": self.angular_frequency_unit,
            "amplitude": self.amplitude,
            "phase": self.phase,
            "equilibrium_offset": self.equilibrium_offset,
            "linear_drift_rate": self.linear_drift_rate,
            "linear_drift_unit": self.linear_drift_unit,
            "reference_time": self.reference_time,
            "output_unit": self.output_unit,
            "time_unit": self.time_unit,
        }


@dataclass(frozen=True)
class DampingUncertainty:
    """基于无量纲雅可比协方差与 Delta 方法的阻尼比与频率不确定性依据。"""

    damping_ratio_std_error: float
    decay_rate_std_error: float
    damped_angular_frequency_std_error: float
    damped_frequency_std_error: float
    natural_angular_frequency_std_error: float
    natural_frequency_std_error: float
    damping_ratio_ci_95: tuple[float, float]
    damped_frequency_ci_95: tuple[float, float]
    natural_frequency_ci_95: tuple[float, float]
    residual_std: float
    jacobian_condition_number: float
    degrees_of_freedom: int
    basis: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的不确定性字典。"""
        return {
            "damping_ratio_std_error": self.damping_ratio_std_error,
            "decay_rate_std_error": self.decay_rate_std_error,
            "damped_angular_frequency_std_error": self.damped_angular_frequency_std_error,
            "damped_frequency_std_error": self.damped_frequency_std_error,
            "natural_angular_frequency_std_error": self.natural_angular_frequency_std_error,
            "natural_frequency_std_error": self.natural_frequency_std_error,
            "damping_ratio_ci_95": list(self.damping_ratio_ci_95),
            "damped_frequency_ci_95": list(self.damped_frequency_ci_95),
            "natural_frequency_ci_95": list(self.natural_frequency_ci_95),
            "residual_std": self.residual_std,
            "jacobian_condition_number": self.jacobian_condition_number,
            "degrees_of_freedom": self.degrees_of_freedom,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class IntervalSensitivityEntry:
    """单个子时间区间上的自由衰减估计摘要、残差指标与重复样本标记。"""

    label: str
    time_range: tuple[float, float]
    sample_count: int
    total_cycles: float | None
    usable_cycles: float | None
    identifiable: bool
    damping_ratio: float | None
    damped_frequency: float | None
    natural_frequency: float | None
    rmse: float | None
    rejection_reasons: tuple[str, ...] = ()
    duplicate_of: str | None = None

    def __post_init__(self) -> None:
        """规整拒绝原因序列为不可变元组。"""
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的子区间评估字典。"""
        return {
            "label": self.label,
            "time_range": list(self.time_range),
            "sample_count": self.sample_count,
            "total_cycles": self.total_cycles,
            "usable_cycles": self.usable_cycles,
            "identifiable": self.identifiable,
            "damping_ratio": self.damping_ratio,
            "damped_frequency": self.damped_frequency,
            "natural_frequency": self.natural_frequency,
            "rmse": self.rmse,
            "rejection_reasons": list(self.rejection_reasons),
            "duplicate_of": self.duplicate_of,
        }


@dataclass(frozen=True)
class IntervalSensitivityReport:
    """跨多个去重衰减子区间的阻尼比与固有频率敏感性对照报告。"""

    status: IntervalSensitivityStatus
    entries: tuple[IntervalSensitivityEntry, ...]
    identifiable_count: int
    distinct_identifiable_count: int
    damping_ratio_range: tuple[float, float] | None
    damping_ratio_relative_spread: float | None
    natural_frequency_range: tuple[float, float] | None
    natural_frequency_relative_spread: float | None
    damping_ratio_threshold: float
    natural_frequency_threshold: float
    sensitive: bool
    summary: str

    def __post_init__(self) -> None:
        """规整子区间条目为不可变元组。"""
        object.__setattr__(self, "entries", tuple(self.entries))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的区间敏感性报告字典。"""
        return {
            "status": self.status,
            "entries": [entry.to_dict() for entry in self.entries],
            "identifiable_count": self.identifiable_count,
            "distinct_identifiable_count": self.distinct_identifiable_count,
            "damping_ratio_range": (
                list(self.damping_ratio_range) if self.damping_ratio_range is not None else None
            ),
            "damping_ratio_relative_spread": self.damping_ratio_relative_spread,
            "natural_frequency_range": (
                list(self.natural_frequency_range)
                if self.natural_frequency_range is not None
                else None
            ),
            "natural_frequency_relative_spread": self.natural_frequency_relative_spread,
            "damping_ratio_threshold": self.damping_ratio_threshold,
            "natural_frequency_threshold": self.natural_frequency_threshold,
            "sensitive": self.sensitive,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class DampingConfig:
    """记录自由衰减阻尼分析的可复算配置快照与实际输入恒定判定阈值。"""

    detrend_linear: bool
    min_cycles: float
    max_input_variation: float | None
    effective_max_input_variation: float | None
    physical_constraints: PhysicalConstraints | None
    sensitivity_intervals: tuple[tuple[float, float], ...] | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的配置字典。"""
        return {
            "detrend_linear": self.detrend_linear,
            "min_cycles": self.min_cycles,
            "max_input_variation": self.max_input_variation,
            "effective_max_input_variation": self.effective_max_input_variation,
            "physical_constraints": (
                self.physical_constraints.to_dict()
                if self.physical_constraints is not None
                else None
            ),
            "sensitivity_intervals": (
                [list(pair) for pair in self.sensitivity_intervals]
                if self.sensitivity_intervals is not None
                else None
            ),
        }


@dataclass(frozen=True)
class DampingEstimationResult:
    """欠阻尼自由衰减阻尼估计结果，保留完整溯源、残差、区间敏感性、约束判定与局限说明。"""

    estimation_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    io_validation_id: str
    window_snapshot_id: str
    dataset_id: str | None
    source_ref: str
    session: Session
    channel_map_ref: str | None
    loop_mode: LoopMode
    operating_condition: Mapping[str, object]
    time_range: tuple[float, float] | None
    sample_count: int
    output_channel_id: str
    output_unit: str | None
    time_unit: str
    config: DampingConfig
    status: ModelStatus
    identifiable: bool
    ready_for_tuning: bool
    rejection_reasons: tuple[str, ...]
    model: DampingModel | None
    fit_metrics: FitMetrics | None
    uncertainty: DampingUncertainty | None
    physical_damping: PhysicalDampingEstimate | None
    physical_damping_rejection_reasons: tuple[str, ...]
    interval_sensitivity: IntervalSensitivityReport | None
    total_cycles: float | None
    usable_cycles: float | None
    noise_std_estimate: float | None
    initial_snr: float | None
    drift_rate_estimate: float | None
    timestamps: np.ndarray
    measured_output: np.ndarray
    fitted_output: np.ndarray | None
    residuals: np.ndarray | None
    output_snapshot: ValidatedSignal
    alignment: AlignmentReport
    missing_intervals: tuple[MissingInterval, ...]
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    created_at: str
    window_time_range: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        """深度冻结工况映射与序列字段。"""
        object.__setattr__(
            self,
            "operating_condition",
            freeze_value(thaw_value(self.operating_condition)),
        )
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))
        object.__setattr__(
            self,
            "physical_damping_rejection_reasons",
            tuple(self.physical_damping_rejection_reasons),
        )
        object.__setattr__(self, "missing_intervals", tuple(self.missing_intervals))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、严格 JSON 兼容的完整可复核字典。"""
        return {
            "estimation_id": self.estimation_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "io_validation_id": self.io_validation_id,
            "window_snapshot_id": self.window_snapshot_id,
            "dataset_id": self.dataset_id,
            "source_ref": self.source_ref,
            "session": self.session.to_dict(),
            "channel_map_ref": self.channel_map_ref,
            "loop_mode": self.loop_mode,
            "operating_condition": thaw_value(self.operating_condition),
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "window_time_range": (
                list(self.window_time_range) if self.window_time_range is not None else None
            ),
            "sample_count": self.sample_count,
            "output_channel_id": self.output_channel_id,
            "output_unit": self.output_unit,
            "time_unit": self.time_unit,
            "config": self.config.to_dict(),
            "status": self.status,
            "identifiable": self.identifiable,
            "ready_for_tuning": self.ready_for_tuning,
            "rejection_reasons": list(self.rejection_reasons),
            "model": self.model.to_dict() if self.model is not None else None,
            "fit_metrics": self.fit_metrics.to_dict() if self.fit_metrics is not None else None,
            "uncertainty": self.uncertainty.to_dict() if self.uncertainty is not None else None,
            "physical_damping": (
                self.physical_damping.to_dict() if self.physical_damping is not None else None
            ),
            "physical_damping_rejection_reasons": list(self.physical_damping_rejection_reasons),
            "interval_sensitivity": (
                self.interval_sensitivity.to_dict()
                if self.interval_sensitivity is not None
                else None
            ),
            "total_cycles": self.total_cycles,
            "usable_cycles": self.usable_cycles,
            "noise_std_estimate": self.noise_std_estimate,
            "initial_snr": self.initial_snr,
            "drift_rate_estimate": self.drift_rate_estimate,
            "timestamps": _json_float_list(self.timestamps),
            "measured_output": _json_float_list(self.measured_output),
            "fitted_output": (
                _json_float_list(self.fitted_output) if self.fitted_output is not None else None
            ),
            "residuals": _json_float_list(self.residuals) if self.residuals is not None else None,
            "output_snapshot": self.output_snapshot.to_dict(),
            "alignment": self.alignment.to_dict(),
            "missing_intervals": [item.to_dict() for item in self.missing_intervals],
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class _SegmentFitSuccess:
    """单个连续衰减区间的核心拟合成功产物，供主结果与子区间敏感性复用。"""

    model: DampingModel
    fit_metrics: FitMetrics
    uncertainty: DampingUncertainty
    y_fit: np.ndarray
    residuals: np.ndarray
    total_cycles: float
    usable_cycles: float
    noise_std: float
    initial_snr: float | None
    drift_rate_estimate: float
    diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class _SegmentFitFailure:
    """单个连续衰减区间的核心拟合拒绝原因与诊断。"""

    reasons: tuple[str, ...]
    diagnostics: tuple[str, ...]
    extra_flags: tuple[QualityFlag, ...]


def _check_free_decay_input(
    io_validation: IOValidationResult,
    *,
    max_input_variation: float | None,
    reasons: list[str],
    diagnostics: list[str],
    extra_flags: list[QualityFlag],
) -> float | None:
    """校验可选实际输入通道在自由衰减期间保持恒定，采用单位无关的相对阈值或显式容差。"""
    u_sig = io_validation.actual_input
    if u_sig is None or io_validation.timestamps.size < 2:
        return max_input_variation

    u_vals = u_sig.physical_values
    input_missing = [
        item for item in io_validation.missing_intervals if u_sig.channel_id in item.channel_ids
    ]
    if not np.all(u_sig.valid_mask) or not np.all(np.isfinite(u_vals)) or input_missing:
        _append_unique(reasons, "unverifiable_free_decay_input")
        diagnostics.append("存在无效或缺失的实际输入记录，无法确认衰减区间内无外部激励变化。")
        extra_flags.append("invalid")
        return max_input_variation

    u_min = float(np.min(u_vals))
    u_max = float(np.max(u_vals))
    half_span = 0.5 * u_max - 0.5 * u_min
    u_abs_max = float(np.max(np.abs(u_vals)))
    effective_tol = (
        max_input_variation
        if max_input_variation is not None
        else DEFAULT_MAX_RELATIVE_INPUT_VARIATION * u_abs_max
    )
    if half_span > 0.5 * effective_tol:
        _append_unique(reasons, "non_constant_input_in_free_decay")
        unit_text = f" {u_sig.unit}" if u_sig.unit else ""
        diagnostics.append(
            f"衰减窗口内实际输入跨度超出自由衰减恒定容差 {effective_tol:.6g}{unit_text}，"
            "属于受迫响应而非自由衰减。"
        )
        extra_flags.append("invalid")
    return effective_tol


def _check_free_decay_preconditions(
    io_validation: IOValidationResult,
    *,
    max_input_variation: float | None,
) -> tuple[list[str], list[str], list[str], list[QualityFlag], float | None]:
    """校验自由衰减前置条件：允许无主动输入，拦截质量降级、闭环、受迫输入与非单调时间轴。"""
    reasons: list[str] = []
    diagnostics: list[str] = []
    limitations: list[str] = list(io_validation.limitations)
    extra_flags: list[QualityFlag] = []

    if io_validation.loop_mode == "closed_loop":
        _append_unique(reasons, "closed_loop_not_free_decay")
        diagnostics.append("闭环受控响应不属于无激励自由衰减，拒绝将闭环振荡解释为自由衰减阻尼。")
        extra_flags.append("invalid")

    # 自由衰减允许仅测量输出（缺失实际输入），其余降级原因均阻断辨识。
    blocking_io_reasons = [
        item for item in io_validation.degradation_reasons if item != "missing_actual_input"
    ]
    if blocking_io_reasons:
        for item in blocking_io_reasons:
            _append_unique(reasons, item)
        diagnostics.append(
            f"上游 I/O 校验存在阻断性降级原因（{', '.join(blocking_io_reasons)}），拒绝阻尼估计。"
        )
        extra_flags.append("invalid")

    ts = io_validation.timestamps
    y_sig = io_validation.output
    y_vals = y_sig.physical_values

    if ts.size < MIN_DAMPING_SAMPLES:
        _append_unique(reasons, "insufficient_samples")
        diagnostics.append(
            f"有效样本数仅为 {ts.size}（至少需要 {MIN_DAMPING_SAMPLES} 条），无法估计自由衰减参数。"
        )
        extra_flags.append("insufficient")

    has_invalid = (
        not np.all(y_sig.valid_mask)
        or not np.all(np.isfinite(ts))
        or not np.all(np.isfinite(y_vals))
    )
    if has_invalid:
        _append_unique(reasons, "non_finite_or_invalid_samples")
        diagnostics.append("输出序列包含无效或非有限物理样本，拒绝拟合。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
        _append_unique(reasons, "non_monotonic_timestamps")
        diagnostics.append("时间轴包含非严格递增或重复时间戳，拒绝拟合。")
        extra_flags.append("invalid")

    effective_max_input_var = _check_free_decay_input(
        io_validation,
        max_input_variation=max_input_variation,
        reasons=reasons,
        diagnostics=diagnostics,
        extra_flags=extra_flags,
    )

    if (
        ts.size >= 2
        and np.all(np.isfinite(y_vals))
        and float(np.max(y_vals)) == float(np.min(y_vals))
    ):
        _append_unique(reasons, "constant_output")
        diagnostics.append("输出全程恒定（跨度为 0），无振荡衰减信息。")
        extra_flags.append("insufficient")

    output_missing = [
        item for item in io_validation.missing_intervals if y_sig.channel_id in item.channel_ids
    ]
    if output_missing:
        diagnostics.append(
            f"输出通道 {y_sig.channel_id} 存在 {len(output_missing)} 处缺失/缺口记录，"
            "拟合仅基于保留的有效采样时间戳进行。"
        )

    return (reasons, diagnostics, limitations, extra_flags, effective_max_input_var)


def _normalize_output(values: np.ndarray) -> tuple[np.ndarray, float, float] | None:
    """两步预缩放将有限输出序列归一化至 [-1, 1] 无量纲坐标，避免满量程溢出。"""
    pre_scale = float(np.max(np.abs(values)))
    if pre_scale == 0.0 or not math.isfinite(pre_scale):
        return None
    tmp = values / pre_scale
    ref_tmp = float(np.mean(tmp))
    rel_scale = float(np.max(np.abs(tmp - ref_tmp)))
    if rel_scale == 0.0 or not math.isfinite(rel_scale):
        return None
    norm_vals = (tmp - ref_tmp) / rel_scale
    y_ref = pre_scale * ref_tmp
    y_scale = pre_scale * rel_scale
    if not np.all(np.isfinite(norm_vals)) or not math.isfinite(y_ref) or not math.isfinite(y_scale):
        return None
    if y_scale <= 0.0:
        return None
    return (norm_vals, y_ref, y_scale)


def _varpro_linear_solve(
    t_norm: np.ndarray,
    y_norm: np.ndarray,
    sigma_norm: float,
    omega_norm: float,
    *,
    detrend_linear: bool,
) -> tuple[np.ndarray, float]:
    """给定 (sigma_norm, omega_norm)，用线性最小二乘求最优线性参数与残差平方和。"""
    env = np.exp(-sigma_norm * t_norm)
    cols = [
        env * np.cos(omega_norm * t_norm),
        env * np.sin(omega_norm * t_norm),
        np.ones_like(t_norm),
    ]
    if detrend_linear:
        cols.append(t_norm)
    design = np.column_stack(cols)
    coef, _, _, _ = np.linalg.lstsq(design, y_norm, rcond=None)
    resid = design @ coef - y_norm
    return (coef, float(np.dot(resid, resid)))


def _merge_unique_frequencies(
    base: list[float],
    extras: Sequence[float],
    *,
    rel_tol: float = 0.12,
    limit: int = 5,
) -> list[float]:
    """按相对频率间隔去重并合并候选角频率列表。"""
    merged = list(base)
    for omega in extras:
        if all(abs(omega - prev) > rel_tol * max(omega, prev) for prev in merged):
            merged.append(omega)
        if len(merged) >= limit:
            break
    return merged[:limit]


def _extract_fft_peaks(
    t_slice: np.ndarray,
    y_slice: np.ndarray,
    *,
    omega_min: float,
    omega_max: float,
) -> list[float]:
    """对近似均匀采样序列用零填充 FFT 在全 Nyquist 范围提取前 3 个谱峰。"""
    diffs = np.diff(t_slice)
    dt_min = float(np.min(diffs))
    dt_max = float(np.max(diffs))
    if dt_min <= 0.0 or dt_max / dt_min > 1.05:
        return []

    dt_mean = float(np.mean(diffs))
    n_fft = 1 << max(10, int(math.ceil(math.log2(max(t_slice.size * 4, 1024)))))
    freqs = np.fft.rfftfreq(n_fft, d=dt_mean)
    omegas = 2.0 * math.pi * freqs
    power = np.abs(np.fft.rfft(y_slice, n=n_fft)) ** 2
    valid = (omegas >= omega_min) & (omegas <= omega_max)
    if not np.any(valid):
        return []

    sub_omegas = omegas[valid]
    sub_power = power[valid]
    peaks: list[tuple[float, float]] = []
    for idx in range(1, sub_power.size - 1):
        if sub_power[idx] >= sub_power[idx - 1] and sub_power[idx] >= sub_power[idx + 1]:
            peaks.append((float(sub_power[idx]), float(sub_omegas[idx])))
    if not peaks:
        best_idx = int(np.argmax(sub_power))
        peaks.append((float(sub_power[best_idx]), float(sub_omegas[best_idx])))
    peaks.sort(key=lambda item: item[0], reverse=True)
    return _merge_unique_frequencies([], [w for _p, w in peaks], rel_tol=0.15, limit=3)


def _extract_spectral_peaks(
    t_slice: np.ndarray,
    y_slice: np.ndarray,
    *,
    omega_min: float,
    omega_max: float,
) -> list[float]:
    """在全 Nyquist 范围内提取前 3 个谱峰：均匀采样优先 FFT，非均匀采样用 Lomb-Scargle。"""
    fft_peaks = _extract_fft_peaks(t_slice, y_slice, omega_min=omega_min, omega_max=omega_max)
    if fft_peaks:
        return fft_peaks

    cycles_upper = max(1.0, omega_max / (2.0 * math.pi))
    n_grid = min(8192, max(512, int(cycles_upper * 8.0)))
    omega_grid = np.linspace(omega_min, omega_max, n_grid)
    power = lombscargle(t_slice, y_slice, omega_grid, normalize=False)

    peaks: list[tuple[float, float]] = []
    for idx in range(1, n_grid - 1):
        if power[idx] >= power[idx - 1] and power[idx] >= power[idx + 1]:
            peaks.append((float(power[idx]), float(omega_grid[idx])))
    if not peaks:
        best_idx = int(np.argmax(power))
        peaks.append((float(power[best_idx]), float(omega_grid[best_idx])))
    peaks.sort(key=lambda item: item[0], reverse=True)
    return _merge_unique_frequencies([], [w for _p, w in peaks], rel_tol=0.15, limit=3)


def _candidate_frequencies_and_sigma_hint(
    t_norm: np.ndarray,
    y_norm: np.ndarray,
    *,
    detrend_linear: bool,
    omega_min: float,
    omega_max: float,
) -> tuple[list[float], float]:
    """同时在全区间与活跃衰减段提取角频率候选峰，并估算包络衰减率初值。"""
    if detrend_linear:
        slope, intercept = np.polyfit(t_norm, y_norm, 1)
        y_centered = y_norm - (slope * t_norm + intercept)
    else:
        y_centered = y_norm - float(np.mean(y_norm))

    abs_y = np.abs(y_centered)
    peak_y = float(np.max(abs_y))
    active_indices = np.flatnonzero(abs_y >= 0.15 * peak_y) if peak_y > 0.0 else np.array([])
    dt_med = float(np.median(np.diff(t_norm)))
    t_active = float(t_norm[active_indices[-1]]) if active_indices.size > 0 else 1.0
    sigma_hint = math.log(1.0 / 0.15) / max(t_active, dt_med)

    candidates = _extract_spectral_peaks(
        t_norm, y_centered, omega_min=omega_min, omega_max=omega_max
    )
    # 针对长记录快衰减场景，在包络仍显著的早段额外提取高频谱峰。
    early_mask = t_norm <= min(1.0, max(2.0 * t_active, MIN_DAMPING_SAMPLES * dt_med))
    has_early_window = (
        int(np.count_nonzero(early_mask)) >= MIN_DAMPING_SAMPLES
        and float(t_norm[early_mask][-1]) < 0.7
    )
    if not has_early_window:
        return (candidates[:5], sigma_hint)

    early_peaks = _extract_spectral_peaks(
        t_norm[early_mask],
        y_centered[early_mask],
        omega_min=omega_min,
        omega_max=omega_max,
    )
    return (_merge_unique_frequencies(candidates, early_peaks, rel_tol=0.12, limit=5), sigma_hint)


def _free_decay_residual_and_jac(
    theta: np.ndarray,
    t_norm: np.ndarray,
    y_norm: np.ndarray,
    *,
    detrend_linear: bool,
) -> tuple[np.ndarray, np.ndarray]:
    """计算无量纲自由衰减模型的残差向量与精确解析雅可比矩阵。"""
    sigma = float(theta[0])
    omega = math.exp(float(theta[1]))
    c1 = float(theta[2])
    c2 = float(theta[3])
    y_eq = float(theta[4])
    drift = float(theta[5]) if detrend_linear else 0.0

    angle = omega * t_norm
    cos_a = np.cos(angle)
    sin_a = np.sin(angle)
    env = np.exp(-sigma * t_norm)
    osc = c1 * cos_a + c2 * sin_a
    d_osc_d_angle = -c1 * sin_a + c2 * cos_a

    pred = y_eq + drift * t_norm + env * osc
    resid = pred - y_norm

    n_params = 6 if detrend_linear else 5
    jac = np.empty((t_norm.size, n_params), dtype=np.float64)
    jac[:, 0] = -t_norm * env * osc
    jac[:, 1] = env * d_osc_d_angle * (omega * t_norm)
    jac[:, 2] = env * cos_a
    jac[:, 3] = env * sin_a
    jac[:, 4] = 1.0
    if detrend_linear:
        jac[:, 5] = t_norm
    return (resid, jac)


def _is_better_opt(candidate: OptimizeResult, current: OptimizeResult | None) -> bool:
    """比较两组多初值收敛解：代价在浮点误差内持平时优先选取梯度最优性更小者。"""
    if current is None:
        return True
    cand_cost = float(candidate.cost)
    curr_cost = float(current.cost)
    cost_tol = 1e-12 * max(1.0, cand_cost, curr_cost)
    if abs(cand_cost - curr_cost) <= cost_tol:
        return float(candidate.optimality) < float(current.optimality)
    return cand_cost < curr_cost


def _solve_free_decay_nlls(
    t_norm: np.ndarray,
    y_norm: np.ndarray,
    *,
    detrend_linear: bool,
) -> tuple[OptimizeResult | None, float, float, float]:
    """按采样分辨率自适应设置 Nyquist 频率与衰减率上界，结合 VarPro 粗筛与精确解析雅可比求解。"""
    dt_med = float(np.median(np.diff(t_norm)))
    omega_min = 0.25 * 2.0 * math.pi
    omega_max = 0.95 * math.pi / dt_med
    if not math.isfinite(omega_max) or omega_max <= omega_min:
        return (None, omega_min, omega_max, 40.0)

    log_w_min = math.log(omega_min)
    log_w_max = math.log(omega_max)
    sigma_min = -10.0
    # 物理上每步衰减率不超过 2.0（单步衰减 e^-2），不设随总时长截断的固定周期/衰减硬帽。
    sigma_max = max(40.0, 2.0 / dt_med)

    freq_candidates, sigma_hint = _candidate_frequencies_and_sigma_hint(
        t_norm,
        y_norm,
        detrend_linear=detrend_linear,
        omega_min=omega_min,
        omega_max=omega_max,
    )
    raw_sigmas = [0.1, 0.5, 1.5, 4.0, 10.0, 25.0, sigma_hint, 2.0 * sigma_hint]
    sigma_grid = sorted(
        {
            round(min(sigma_max * 0.9, max(0.05, s_val)), 6)
            for s_val in raw_sigmas
            if math.isfinite(s_val)
        }
    )

    scored_starts: list[tuple[float, np.ndarray]] = []
    for omega_init in freq_candidates:
        clamped_w = min(omega_max * 0.98, max(omega_min * 1.02, omega_init))
        for sigma_init in sigma_grid:
            coef, rss = _varpro_linear_solve(
                t_norm, y_norm, sigma_init, clamped_w, detrend_linear=detrend_linear
            )
            x0 = np.concatenate(([sigma_init, math.log(clamped_w)], coef))
            scored_starts.append((rss, x0))
    scored_starts.sort(key=lambda item: item[0])

    n_params = 6 if detrend_linear else 5
    lower = np.full(n_params, -np.inf, dtype=np.float64)
    upper = np.full(n_params, np.inf, dtype=np.float64)
    lower[0], upper[0] = sigma_min, sigma_max
    lower[1], upper[1] = log_w_min, log_w_max

    def resid_fn(theta: np.ndarray) -> np.ndarray:
        return _free_decay_residual_and_jac(theta, t_norm, y_norm, detrend_linear=detrend_linear)[0]

    def jac_fn(theta: np.ndarray) -> np.ndarray:
        return _free_decay_residual_and_jac(theta, t_norm, y_norm, detrend_linear=detrend_linear)[1]

    best_opt = None
    for _rss, x0 in scored_starts[:4]:
        opt = least_squares(
            resid_fn,
            x0=x0,
            jac=jac_fn,
            bounds=(lower, upper),
            method="trf",
            ftol=None,
            xtol=1e-13,
            gtol=1e-13,
        )
        if opt.success and _is_better_opt(opt, best_opt):
            best_opt = opt
    return (best_opt, omega_min, omega_max, sigma_max)


def _evaluate_damping_uncertainty(
    jac_log_w_norm: np.ndarray,
    residuals_norm: np.ndarray,
    *,
    sigma_norm: float,
    omega_d_norm: float,
    damping_ratio: float,
    damped_freq: float,
    natural_freq: float,
    t_scale: float,
    y_scale: float,
) -> tuple[DampingUncertainty | None, str | None]:
    """在无量纲空间核算雅可比协方差，并用 Delta 方法传播阻尼比与频率标准误及 95% 置信区间。"""
    n_samples, n_params = jac_log_w_norm.shape
    dof = n_samples - n_params
    if dof <= 0:
        return (None, "insufficient_degrees_of_freedom")

    # 将列 1 从 ∂r̃/∂(log ω̃_d) 转为 ∂r̃/∂ω̃_d = (1/ω̃_d)·∂r̃/∂(log ω̃_d)。
    jac_norm = np.array(jac_log_w_norm, dtype=np.float64, copy=True)
    jac_norm[:, 1] = jac_norm[:, 1] / omega_d_norm

    col_norms = np.linalg.norm(jac_norm, axis=0)
    if np.any(col_norms <= 1e-15) or not np.all(np.isfinite(col_norms)):
        return (None, "singular_jacobian")

    jac_unit = jac_norm / col_norms
    singular_vals = np.linalg.svd(jac_unit, compute_uv=False)
    if singular_vals.size == 0 or singular_vals[-1] <= 1e-12:
        return (None, "poor_identifiability")
    cond_number = float(singular_vals[0] / singular_vals[-1])
    if not math.isfinite(cond_number) or cond_number > MAX_COLLINEARITY_CONDITION_NUMBER:
        return (None, "poor_identifiability")

    jtj = jac_norm.T @ jac_norm
    try:
        jtj_inv = np.linalg.inv(jtj)
    except np.linalg.LinAlgError:
        return (None, "singular_jacobian")

    rss_norm = float(np.sum(residuals_norm**2))
    residual_var_norm = rss_norm / dof
    residual_std = y_scale * math.sqrt(max(0.0, residual_var_norm))
    cov_2x2 = residual_var_norm * jtj_inv[:2, :2]

    var_sigma_n = float(cov_2x2[0, 0])
    var_wd_n = float(cov_2x2[1, 1])
    if var_sigma_n < -1e-12 or var_wd_n < -1e-12:
        return (None, "singular_jacobian")

    omega_n_norm = math.hypot(omega_d_norm, sigma_norm)
    grad_wn = np.array([sigma_norm / omega_n_norm, omega_d_norm / omega_n_norm], dtype=np.float64)
    grad_zeta = np.array(
        [
            (omega_d_norm**2) / (omega_n_norm**3),
            -(sigma_norm * omega_d_norm) / (omega_n_norm**3),
        ],
        dtype=np.float64,
    )
    var_wn_n = float(grad_wn @ cov_2x2 @ grad_wn)
    var_zeta = float(grad_zeta @ cov_2x2 @ grad_zeta)
    if var_wn_n < -1e-12 or var_zeta < -1e-12:
        return (None, "singular_jacobian")

    sigma_se = math.sqrt(max(0.0, var_sigma_n)) / t_scale
    wd_se = math.sqrt(max(0.0, var_wd_n)) / t_scale
    wn_se = math.sqrt(max(0.0, var_wn_n)) / t_scale
    fd_se = wd_se / (2.0 * math.pi)
    fn_se = wn_se / (2.0 * math.pi)
    zeta_se = math.sqrt(max(0.0, var_zeta))

    t_crit = float(student_t.ppf(0.975, dof))
    zeta_ci = (max(0.0, damping_ratio - t_crit * zeta_se), damping_ratio + t_crit * zeta_se)
    fd_ci = (max(0.0, damped_freq - t_crit * fd_se), damped_freq + t_crit * fd_se)
    fn_ci = (max(0.0, natural_freq - t_crit * fn_se), natural_freq + t_crit * fn_se)

    scalars = (
        zeta_se,
        sigma_se,
        wd_se,
        fd_se,
        wn_se,
        fn_se,
        residual_std,
        zeta_ci[0],
        zeta_ci[1],
        fd_ci[0],
        fd_ci[1],
        fn_ci[0],
        fn_ci[1],
    )
    if not all(math.isfinite(val) for val in scalars):
        return (None, "numeric_overflow")

    uncertainty = DampingUncertainty(
        damping_ratio_std_error=zeta_se,
        decay_rate_std_error=sigma_se,
        damped_angular_frequency_std_error=wd_se,
        damped_frequency_std_error=fd_se,
        natural_angular_frequency_std_error=wn_se,
        natural_frequency_std_error=fn_se,
        damping_ratio_ci_95=zeta_ci,
        damped_frequency_ci_95=fd_ci,
        natural_frequency_ci_95=fn_ci,
        residual_std=residual_std,
        jacobian_condition_number=cond_number,
        degrees_of_freedom=dof,
        basis=(
            f"基于无量纲化雅可比近似协方差 s²(JᵀJ)⁻¹ 与一阶 Delta 方法解析传播阻尼比和频率标准误，"
            f"自由度 df={dof} 的 95% Student-t 置信区间；条件数按列归一化雅可比计算。"
        ),
    )
    return (uncertainty, None)


def _check_oscillation_sufficiency(
    t_norm: np.ndarray,
    y_norm: np.ndarray,
    residuals_norm: np.ndarray,
    *,
    detrend_linear: bool,
    amplitude: float,
    noise_std: float,
    t_usable_norm: float,
    usable_cycles: float,
    min_cycles: float,
    dof: int,
) -> _SegmentFitFailure | None:
    """结合初始信噪比、有效可用周期与活跃段振荡统计显著性，拒绝纯噪声与微弱伪拟合。"""
    initial_snr = (amplitude / noise_std) if noise_std > 0.0 else None
    if initial_snr is not None and initial_snr < MIN_INITIAL_SNR:
        return _SegmentFitFailure(
            reasons=("insufficient_snr",),
            diagnostics=(
                f"初始振荡信噪比仅为 {initial_snr:.2f}（低于下限 {MIN_INITIAL_SNR:.1f}），"
                "信号被噪声淹没，拒绝输出阻尼估计。",
            ),
            extra_flags=("insufficient",),
        )

    min_usable_required = min(1.0, min_cycles)
    if usable_cycles < min_usable_required:
        return _SegmentFitFailure(
            reasons=("insufficient_usable_cycles",),
            diagnostics=(
                f"高于噪声/包络门限的有效可用振荡周期仅 {usable_cycles:.2f} 个"
                f"（低于下限 {min_usable_required:.2f} 个），无法可靠辨识阻尼比与频率。",
            ),
            extra_flags=("insufficient",),
        )

    if noise_std <= 0.0:
        return None

    # 相对常数或线性基线原假设核算 F 统计量，拦截白噪声随机频峰过拟合。
    if detrend_linear:
        design_null = np.column_stack((np.ones_like(t_norm), t_norm))
    else:
        design_null = np.ones((t_norm.size, 1), dtype=np.float64)
    coef_null, _, _, _ = np.linalg.lstsq(design_null, y_norm, rcond=None)
    null_resid = y_norm - design_null @ coef_null
    rss_null = float(np.dot(null_resid, null_resid))
    rss_full = float(np.dot(residuals_norm, residuals_norm))
    if rss_full > 0.0 and rss_null > 0.0:
        f_stat = ((rss_null - rss_full) / 4.0) / (rss_full / dof)
        if not math.isfinite(f_stat) or f_stat < MIN_OSCILLATION_F_STAT:
            return _SegmentFitFailure(
                reasons=("weak_oscillation_signal",),
                diagnostics=(
                    f"衰减振荡相对基线模型的 F 统计量仅为 {f_stat:.2f}"
                    f"（低于阈值 {MIN_OSCILLATION_F_STAT:.1f}），缺少统计显著的自由衰减振荡。",
                ),
                extra_flags=("insufficient",),
            )

    min_active_end = float(t_norm[min(MIN_DAMPING_SAMPLES - 1, t_norm.size - 1)])
    active_mask = t_norm <= max(t_usable_norm, min_active_end)
    if int(np.count_nonzero(active_mask)) >= 6:
        rss_active_null = float(np.dot(null_resid[active_mask], null_resid[active_mask]))
        rss_active_full = float(np.dot(residuals_norm[active_mask], residuals_norm[active_mask]))
        active_r2 = (1.0 - rss_active_full / rss_active_null) if rss_active_null > 0.0 else 0.0
        if active_r2 < MIN_ACTIVE_R2:
            return _SegmentFitFailure(
                reasons=("weak_oscillation_signal",),
                diagnostics=(
                    f"有效衰减段解释度 R²={active_r2:.3f} 低于阈值 {MIN_ACTIVE_R2:.2f}，"
                    "数据不足以支持欠阻尼自由衰减模型。",
                ),
                extra_flags=("insufficient",),
            )
    return None


def _fit_free_decay_segment(
    ts: np.ndarray,
    y_vals: np.ndarray,
    *,
    detrend_linear: bool,
    min_cycles: float,
    time_unit: str,
    output_unit: str,
) -> _SegmentFitSuccess | _SegmentFitFailure:
    """对单个连续递增时间段执行无量纲自由衰减拟合、物理还原与充分性校验。"""
    if ts.size < MIN_DAMPING_SAMPLES:
        return _SegmentFitFailure(
            reasons=("insufficient_samples",),
            diagnostics=(f"子区间有效样本数仅为 {ts.size}（至少需要 {MIN_DAMPING_SAMPLES} 条）。",),
            extra_flags=("insufficient",),
        )

    t0 = float(ts[0])
    half_t_span = 0.5 * float(ts[-1]) - 0.5 * t0
    t_scale = 2.0 * half_t_span if half_t_span <= HALF_FLOAT64_MAX else float("inf")
    if not math.isfinite(t_scale) or t_scale <= 0.0:
        return _SegmentFitFailure(
            reasons=("numeric_overflow",),
            diagnostics=("时间轴跨度超出 float64 有限范围，拒绝估计。",),
            extra_flags=("invalid",),
        )
    t_norm = (ts - t0) / t_scale

    norm_pack = _normalize_output(y_vals)
    if norm_pack is None:
        return _SegmentFitFailure(
            reasons=("constant_output",),
            diagnostics=("输出相对均值幅值为 0 或非有限，无法辨识自由衰减。",),
            extra_flags=("insufficient",),
        )
    y_norm, y_ref, y_scale = norm_pack

    opt, omega_min_n, omega_max_n, sigma_max_n = _solve_free_decay_nlls(
        t_norm, y_norm, detrend_linear=detrend_linear
    )
    if opt is None:
        return _SegmentFitFailure(
            reasons=("optimization_failed",),
            diagnostics=("自由衰减非线性最小二乘未收敛，拒绝输出无依据估计。",),
            extra_flags=("invalid",),
        )

    sigma_n = float(opt.x[0])
    omega_d_n = math.exp(float(opt.x[1]))
    c1_n = float(opt.x[2])
    c2_n = float(opt.x[3])
    y_eq_n = float(opt.x[4])
    drift_n = float(opt.x[5]) if detrend_linear else 0.0

    amp_norm = math.hypot(c1_n, c2_n)
    if amp_norm <= MIN_NORM_AMPLITUDE:
        return _SegmentFitFailure(
            reasons=("no_oscillation_amplitude",),
            diagnostics=("拟合振荡幅值趋近于零，信号不包含可辨识自由衰减振荡。",),
            extra_flags=("insufficient",),
        )

    omega_n_norm = math.hypot(omega_d_n, sigma_n)
    zeta = sigma_n / omega_n_norm
    if sigma_n <= MIN_DECAY_SIGMA_NORM or zeta <= MIN_DAMPING_RATIO:
        return _SegmentFitFailure(
            reasons=("non_decaying_signal",),
            diagnostics=(
                f"估计衰减率 σ={sigma_n / t_scale:.4g} 1/{time_unit} 非正或趋零，"
                "信号未呈衰减趋势（无阻尼或发散），不属于欠阻尼自由衰减。",
            ),
            extra_flags=("invalid",),
        )

    if sigma_n >= sigma_max_n * 0.99:
        return _SegmentFitFailure(
            reasons=("decay_rate_at_bound",),
            diagnostics=(
                f"估计归一化衰减率 σ·T={sigma_n:.4g} 触碰优化搜索上界 {sigma_max_n:.4g}，"
                "采样分辨率或窗口截断范围不足以唯一辨识衰减率。",
            ),
            extra_flags=("insufficient",),
        )

    total_cycles = omega_d_n / (2.0 * math.pi)
    if total_cycles < min_cycles:
        return _SegmentFitFailure(
            reasons=("insufficient_cycles",),
            diagnostics=(
                f"观测区间仅包含约 {total_cycles:.2f} 个阻尼振荡周期"
                f"（低于最小要求 {min_cycles:.2f} 周期），无法可靠分离阻尼比与频率。",
            ),
            extra_flags=("insufficient",),
        )

    if omega_d_n <= omega_min_n * 1.01 or omega_d_n >= omega_max_n * 0.99:
        return _SegmentFitFailure(
            reasons=("frequency_at_bound",),
            diagnostics=("估计振荡频率触碰采样 Nyquist 或窗口下界，无法唯一辨识。",),
            extra_flags=("insufficient",),
        )

    if zeta >= MAX_DAMPING_RATIO:
        return _SegmentFitFailure(
            reasons=("overdamped_or_non_oscillatory",),
            diagnostics=(
                f"估计阻尼比 ζ={zeta:.3f} 接近或超过临界阻尼上限 {MAX_DAMPING_RATIO}，"
                "欠阻尼振荡特征不足。",
            ),
            extra_flags=("insufficient",),
        )

    sigma = sigma_n / t_scale
    omega_d = omega_d_n / t_scale
    omega_n = omega_n_norm / t_scale
    freq_d = omega_d / (2.0 * math.pi)
    freq_n = omega_n / (2.0 * math.pi)
    amplitude = amp_norm * y_scale
    phase = math.atan2(-c2_n, c1_n)
    y_eq = y_ref + y_eq_n * y_scale
    drift_rate = (drift_n * y_scale) / t_scale

    physical_vals = (sigma, omega_d, omega_n, freq_d, freq_n, amplitude, phase, y_eq, drift_rate)
    if not all(math.isfinite(v) for v in physical_vals):
        return _SegmentFitFailure(
            reasons=("numeric_overflow",),
            diagnostics=("物理参数还原超出 float64 有限范围，已拒绝输出。",),
            extra_flags=("invalid",),
        )

    try:
        y_fit = evaluate_free_decay(
            ts,
            reference_time=t0,
            amplitude=amplitude,
            decay_rate=sigma,
            damped_angular_frequency=omega_d,
            phase=phase,
            equilibrium_offset=y_eq,
            linear_drift_rate=drift_rate,
        )
    except ValueError:
        return _SegmentFitFailure(
            reasons=("numeric_overflow",),
            diagnostics=("前向拟合曲线出现非有限值，已拒绝输出。",),
            extra_flags=("invalid",),
        )

    residuals = _readonly_float_array(y_vals - y_fit)
    residuals_norm = residuals / y_scale
    if not np.all(np.isfinite(residuals)) or not np.all(np.isfinite(residuals_norm)):
        return _SegmentFitFailure(
            reasons=("numeric_overflow",),
            diagnostics=("残差计算出现非有限值，已拒绝输出。",),
            extra_flags=("invalid",),
        )

    uncertainty, unc_err = _evaluate_damping_uncertainty(
        opt.jac,
        residuals_norm,
        sigma_norm=sigma_n,
        omega_d_norm=omega_d_n,
        damping_ratio=zeta,
        damped_freq=freq_d,
        natural_freq=freq_n,
        t_scale=t_scale,
        y_scale=y_scale,
    )
    if uncertainty is None or unc_err is not None:
        return _SegmentFitFailure(
            reasons=(unc_err or "poor_identifiability",),
            diagnostics=(f"雅可比病态或自由度不足（{unc_err}），无法唯一确定阻尼比与频率。",),
            extra_flags=("insufficient",),
        )

    noise_std = uncertainty.residual_std
    floor_amp = max(2.0 * noise_std, 0.02 * amplitude)
    t_usable_norm = (
        min(1.0, math.log(amplitude / floor_amp) / sigma_n) if amplitude > floor_amp else 0.0
    )
    usable_cycles = max(0.0, t_usable_norm * total_cycles)
    initial_snr = (amplitude / noise_std) if noise_std > 0.0 else None

    suff_failure = _check_oscillation_sufficiency(
        t_norm,
        y_norm,
        residuals_norm,
        detrend_linear=detrend_linear,
        amplitude=amplitude,
        noise_std=noise_std,
        t_usable_norm=t_usable_norm,
        usable_cycles=usable_cycles,
        min_cycles=min_cycles,
        dof=uncertainty.degrees_of_freedom,
    )
    if suff_failure is not None:
        return suff_failure

    fit_metrics = _compute_fit_metrics(y_vals, y_fit, output_unit)
    if fit_metrics is None:
        return _SegmentFitFailure(
            reasons=("numeric_overflow",),
            diagnostics=("拟合误差指标超出有限浮点范围，已拒绝输出。",),
            extra_flags=("invalid",),
        )

    freq_unit, ang_unit, decay_unit = _frequency_units_for(time_unit)
    model = DampingModel(
        damping_ratio=zeta,
        damping_ratio_unit="1",
        decay_rate=sigma,
        decay_rate_unit=decay_unit,
        damped_angular_frequency=omega_d,
        damped_frequency=freq_d,
        natural_angular_frequency=omega_n,
        natural_frequency=freq_n,
        frequency_unit=freq_unit,
        angular_frequency_unit=ang_unit,
        amplitude=amplitude,
        phase=phase,
        equilibrium_offset=y_eq,
        linear_drift_rate=drift_rate,
        linear_drift_unit=f"{output_unit}/{time_unit}",
        reference_time=t0,
        output_unit=output_unit,
        time_unit=time_unit,
    )

    seg_diags: list[str] = []
    if detrend_linear:
        drift_est = drift_rate
    else:
        tau_arr = ts - t0
        tau_centered = tau_arr - float(np.mean(tau_arr))
        denom = float(np.dot(tau_centered, tau_centered))
        drift_est = (
            float(np.dot(tau_centered, residuals - float(np.mean(residuals))) / denom)
            if denom > 0.0
            else 0.0
        )
        if abs(drift_est * t_scale) > max(0.05 * amplitude, 3.0 * noise_std):
            seg_diags.append(
                f"残差存在显著线性漂移趋势（约 {drift_est:.4g} {output_unit}/{time_unit}），"
                "建议核查零点漂移或启用 detrend_linear=True 重新比较。"
            )
    if initial_snr is not None and initial_snr < 5.0:
        seg_diags.append(f"初始信噪比偏低（SNR≈{initial_snr:.2f}），阻尼比估计不确定性增大。")
    if usable_cycles < min_cycles:
        seg_diags.append(
            f"高于噪声/包络门限的有效可用周期为 {usable_cycles:.2f} 个，尾段噪声影响较显著。"
        )
    if uncertainty.damping_ratio_ci_95[0] <= 0.0:
        seg_diags.append(
            "阻尼比 95% 置信区间包含零，现有噪声水平下无法可靠区分零阻尼与微弱正阻尼。"
        )

    return _SegmentFitSuccess(
        model=model,
        fit_metrics=fit_metrics,
        uncertainty=uncertainty,
        y_fit=y_fit,
        residuals=residuals,
        total_cycles=total_cycles,
        usable_cycles=usable_cycles,
        noise_std=noise_std,
        initial_snr=initial_snr,
        drift_rate_estimate=drift_est,
        diagnostics=tuple(seg_diags),
    )


def _evaluate_interval_sensitivity(
    ts: np.ndarray,
    y_vals: np.ndarray,
    *,
    full_fit: _SegmentFitSuccess,
    detrend_linear: bool,
    min_cycles: float,
    time_unit: str,
    output_unit: str,
    custom_intervals: tuple[tuple[float, float], ...] | None,
) -> IntervalSensitivityReport:
    """在去重后的子区间上重复估计，明确区分 stable / sensitive / insufficient 三种状态。"""
    t0 = float(ts[0])
    t1 = float(ts[-1])
    tau = ts - t0
    span = float(tau[-1])
    dt_min = float(np.min(np.diff(tau))) if tau.size >= 2 else span
    entries: list[IntervalSensitivityEntry] = []
    seen_subsets: dict[tuple[int, int, int], str] = {}

    if custom_intervals is None:
        full_sig = (0, int(ts.size) - 1, int(ts.size))
        seen_subsets[full_sig] = "full"
        entries.append(
            IntervalSensitivityEntry(
                label="full",
                time_range=(t0, t1),
                sample_count=int(ts.size),
                total_cycles=full_fit.total_cycles,
                usable_cycles=full_fit.usable_cycles,
                identifiable=True,
                damping_ratio=full_fit.model.damping_ratio,
                damped_frequency=full_fit.model.damped_frequency,
                natural_frequency=full_fit.model.natural_frequency,
                rmse=full_fit.fit_metrics.rmse,
                rejection_reasons=(),
                duplicate_of=None,
            )
        )
        # 在相对时间 tau = ts - t0 上切分默认子区间，保证时间原点平移不变性。
        specs = [
            ("early_70pct", 0.0, 0.70 * span, t0, t0 + 0.70 * span),
            ("middle_70pct", 0.15 * span, 0.85 * span, t0 + 0.15 * span, t0 + 0.85 * span),
            ("late_70pct", 0.30 * span, span, t0 + 0.30 * span, t1),
        ]
    else:
        specs = [
            (f"interval_{idx + 1}", start - t0, end - t0, start, end)
            for idx, (start, end) in enumerate(custom_intervals)
        ]

    # 边界容差仅按跨度与最小采样间隔缩放，不受绝对时间戳原点量级影响。
    bound_eps = min(1e-12 * span, 0.01 * dt_min)
    for label, rel_start, rel_end, req_start, req_end in specs:
        indices = np.flatnonzero((tau >= rel_start - bound_eps) & (tau <= rel_end + bound_eps))
        sub_ts = ts[indices]
        sub_y = y_vals[indices]
        actual_range = (
            (float(sub_ts[0]), float(sub_ts[-1])) if sub_ts.size > 0 else (req_start, req_end)
        )
        subset_sig = (
            (int(indices[0]), int(indices[-1]), int(indices.size)) if indices.size > 0 else None
        )
        dup_of = seen_subsets.get(subset_sig) if subset_sig is not None else None
        if subset_sig is not None and dup_of is None:
            seen_subsets[subset_sig] = label

        outcome = _fit_free_decay_segment(
            sub_ts,
            sub_y,
            detrend_linear=detrend_linear,
            min_cycles=min_cycles,
            time_unit=time_unit,
            output_unit=output_unit,
        )
        if isinstance(outcome, _SegmentFitSuccess):
            entries.append(
                IntervalSensitivityEntry(
                    label=label,
                    time_range=actual_range,
                    sample_count=int(sub_ts.size),
                    total_cycles=outcome.total_cycles,
                    usable_cycles=outcome.usable_cycles,
                    identifiable=True,
                    damping_ratio=outcome.model.damping_ratio,
                    damped_frequency=outcome.model.damped_frequency,
                    natural_frequency=outcome.model.natural_frequency,
                    rmse=outcome.fit_metrics.rmse,
                    rejection_reasons=(),
                    duplicate_of=dup_of,
                )
            )
        else:
            entries.append(
                IntervalSensitivityEntry(
                    label=label,
                    time_range=actual_range,
                    sample_count=int(sub_ts.size),
                    total_cycles=None,
                    usable_cycles=None,
                    identifiable=False,
                    damping_ratio=None,
                    damped_frequency=None,
                    natural_frequency=None,
                    rmse=None,
                    rejection_reasons=outcome.reasons,
                    duplicate_of=dup_of,
                )
            )

    identifiable_entries = [item for item in entries if item.identifiable]
    distinct_ident = [item for item in identifiable_entries if item.duplicate_of is None]
    ident_count = len(identifiable_entries)
    distinct_count = len(distinct_ident)

    if distinct_count < 2:
        dup_note = (
            "（存在选中相同样本集合的重复区间已去重）" if ident_count > distinct_count else ""
        )
        return IntervalSensitivityReport(
            status="insufficient",
            entries=tuple(entries),
            identifiable_count=ident_count,
            distinct_identifiable_count=distinct_count,
            damping_ratio_range=None,
            damping_ratio_relative_spread=None,
            natural_frequency_range=None,
            natural_frequency_relative_spread=None,
            damping_ratio_threshold=DEFAULT_SENSITIVITY_ZETA_THRESHOLD,
            natural_frequency_threshold=DEFAULT_SENSITIVITY_FREQ_THRESHOLD,
            sensitive=False,
            summary=(
                f"去重后仅 {distinct_count} 个独立可辨识子区间{dup_note}，"
                "证据不足以判定区间稳定性。"
            ),
        )

    zetas = [item.damping_ratio for item in distinct_ident if item.damping_ratio is not None]
    fns = [item.natural_frequency for item in distinct_ident if item.natural_frequency is not None]
    zeta_range = (min(zetas), max(zetas))
    fn_range = (min(fns), max(fns))
    zeta_spread = (zeta_range[1] - zeta_range[0]) / full_fit.model.damping_ratio
    fn_spread = (fn_range[1] - fn_range[0]) / full_fit.model.natural_frequency
    sensitive = (
        zeta_spread > DEFAULT_SENSITIVITY_ZETA_THRESHOLD
        or fn_spread > DEFAULT_SENSITIVITY_FREQ_THRESHOLD
    )
    status: IntervalSensitivityStatus = "sensitive" if sensitive else "stable"
    if sensitive:
        summary = (
            f"在 {distinct_count} 个独立可辨识子区间上存在明显区间敏感性："
            f"阻尼比区间 [{zeta_range[0]:.4g}, {zeta_range[1]:.4g}]（相对离散 {zeta_spread:.1%}），"
            f"固有频率区间 [{fn_range[0]:.4g}, {fn_range[1]:.4g}] {full_fit.model.frequency_unit}"
            f"（相对离散 {fn_spread:.1%}），可能受尾段噪声、零点漂移或幅值相关非线性摩擦影响。"
        )
    else:
        summary = (
            f"在 {distinct_count} 个独立可辨识子区间上参数保持稳定："
            f"阻尼比相对离散 {zeta_spread:.1%}（阈值 {DEFAULT_SENSITIVITY_ZETA_THRESHOLD:.0%}），"
            f"固有频率相对离散 {fn_spread:.1%}（阈值 {DEFAULT_SENSITIVITY_FREQ_THRESHOLD:.0%}）。"
        )

    return IntervalSensitivityReport(
        status=status,
        entries=tuple(entries),
        identifiable_count=ident_count,
        distinct_identifiable_count=distinct_count,
        damping_ratio_range=zeta_range,
        damping_ratio_relative_spread=zeta_spread,
        natural_frequency_range=fn_range,
        natural_frequency_relative_spread=fn_spread,
        damping_ratio_threshold=DEFAULT_SENSITIVITY_ZETA_THRESHOLD,
        natural_frequency_threshold=DEFAULT_SENSITIVITY_FREQ_THRESHOLD,
        sensitive=sensitive,
        summary=summary,
    )


def _compute_physical_damping_values(
    *,
    coordinate_kind: Literal["translational", "rotational"],
    model: DampingModel,
    uncertainty: DampingUncertainty,
    time_to_sec: float,
    inertia_si: float,
    inertia_se_si: float,
    inertia_unit_si: str,
    c_unit: str,
    k_unit: str,
    evidence: str,
) -> tuple[PhysicalDampingEstimate | None, tuple[str, ...], list[str]]:
    """在防溢出与防下溢守卫下计算 SI 单位阻尼系数、刚度及其不确定性。"""
    try:
        sigma_si = model.decay_rate / time_to_sec
        sigma_se_si = uncertainty.decay_rate_std_error / time_to_sec
        wn_si = model.natural_angular_frequency / time_to_sec
        wn_se_si = uncertainty.natural_angular_frequency_std_error / time_to_sec

        c_val = 2.0 * sigma_si * inertia_si
        c_se = math.hypot(2.0 * inertia_si * sigma_se_si, 2.0 * sigma_si * inertia_se_si)
        wn_sq = wn_si * wn_si
        k_val = wn_sq * inertia_si
        k_se = math.hypot(2.0 * wn_si * inertia_si * wn_se_si, wn_sq * inertia_se_si)
    except OverflowError:
        return (None, ("numeric_overflow",), ["有量纲阻尼系数或刚度计算发生浮点溢出，已拒绝输出。"])

    scalars = (sigma_si, sigma_se_si, wn_si, wn_se_si, c_val, c_se, k_val, k_se)
    if not all(math.isfinite(val) for val in scalars):
        return (None, ("numeric_overflow",), ["有量纲阻尼系数或刚度计算超出有限范围，已拒绝输出。"])
    if sigma_si <= 0.0 or wn_si <= 0.0 or c_val <= 0.0 or k_val <= 0.0:
        return (
            None,
            ("numeric_underflow",),
            ["有量纲阻尼系数或刚度换算下溢为零，已拒绝输出无依据零值。"],
        )

    return (
        PhysicalDampingEstimate(
            coordinate_kind=coordinate_kind,
            damping_coefficient=c_val,
            damping_coefficient_unit=c_unit,
            damping_coefficient_std_error=c_se,
            stiffness=k_val,
            stiffness_unit=k_unit,
            stiffness_std_error=k_se,
            inertia_value_si=inertia_si,
            inertia_unit_si=inertia_unit_si,
            evidence=evidence,
        ),
        (),
        [],
    )


def _evaluate_physical_damping(
    *,
    model: DampingModel,
    uncertainty: DampingUncertainty,
    output_unit: str,
    time_unit: str,
    constraints: PhysicalConstraints | None,
) -> tuple[PhysicalDampingEstimate | None, tuple[str, ...], list[str]]:
    """仅当质量/惯量、运动坐标、时间基准与独立标定证据完备时推导有量纲阻尼系数。"""
    if constraints is None:
        return (None, ("missing_physical_constraints",), [MISSING_PHYSICAL_CONSTRAINTS_LIMITATION])

    reasons: list[str] = []
    notes: list[str] = []

    if constraints.coordinate_kind == "unknown":
        _append_unique(reasons, "unknown_motion_coordinate")
        notes.append("未声明运动坐标类型（translational/rotational），拒绝推算有量纲阻尼系数。")
    if not constraints.calibrated:
        _append_unique(reasons, "uncalibrated_inertia")
        notes.append("质量/转动惯量尚未标定（calibrated=False），拒绝推算有量纲阻尼系数。")
    if not constraints.coordinate_calibrated:
        _append_unique(reasons, "uncalibrated_motion_coordinate")
        notes.append("运动坐标尚未标定（coordinate_calibrated=False），拒绝推算有量纲阻尼系数。")
    if constraints.evidence is None:
        _append_unique(reasons, "missing_calibration_evidence")
        notes.append("缺少质量或运动坐标的独立测量/标定证据（evidence），拒绝推算有量纲阻尼系数。")
    if constraints.inertia_value is None or constraints.inertia_value <= 0.0:
        _append_unique(reasons, "missing_or_invalid_inertia")
        notes.append("缺少正值等效质量或转动惯量，拒绝推算有量纲阻尼系数。")

    time_to_sec = TIME_UNIT_TO_SECONDS.get(time_unit)
    if time_to_sec is None:
        _append_unique(reasons, "unsupported_time_unit_for_si")
        notes.append(f"时间单位 {time_unit} 无法确定换算为 SI 秒，拒绝推算有量纲阻尼系数。")

    inertia_si: float | None = None
    inertia_scale: float | None = None
    inertia_unit_si = ""
    c_unit = ""
    k_unit = ""
    if constraints.coordinate_kind == "translational":
        if output_unit not in TRANSLATIONAL_OUTPUT_UNITS:
            _append_unique(reasons, "incompatible_coordinate_unit")
            notes.append(
                f"平动阻尼要求已校准位移单位，当前输出单位为 {output_unit}，拒绝推算阻尼系数。"
            )
        inertia_scale = MASS_UNIT_TO_KG.get(constraints.inertia_unit or "")
        if inertia_scale is None:
            _append_unique(reasons, "unsupported_inertia_unit")
            notes.append(f"平动等效质量单位 {constraints.inertia_unit} 不受支持（需 kg 或 g）。")
        elif constraints.inertia_value is not None and constraints.inertia_value > 0.0:
            inertia_si = constraints.inertia_value * inertia_scale
            inertia_unit_si = "kg"
            c_unit = "N*s/m"
            k_unit = "N/m"
    elif constraints.coordinate_kind == "rotational":
        if output_unit not in ROTATIONAL_OUTPUT_UNITS:
            _append_unique(reasons, "incompatible_coordinate_unit")
            notes.append(
                f"转动阻尼要求已校准角度单位，当前输出单位为 {output_unit}，拒绝推算阻尼系数。"
            )
        inertia_scale = INERTIA_UNIT_TO_KG_M2.get(constraints.inertia_unit or "")
        if inertia_scale is None:
            _append_unique(reasons, "unsupported_inertia_unit")
            notes.append(f"转动惯量单位 {constraints.inertia_unit} 不受支持（需 kg*m^2）。")
        elif constraints.inertia_value is not None and constraints.inertia_value > 0.0:
            inertia_si = constraints.inertia_value * inertia_scale
            inertia_unit_si = "kg*m^2"
            c_unit = "N*m*s/rad"
            k_unit = "N*m/rad"

    if inertia_si is not None and (not math.isfinite(inertia_si) or inertia_si <= 0.0):
        _append_unique(reasons, "numeric_underflow")
        notes.append("等效质量或转动惯量换算为 SI 单位后下溢为零或非有限，已拒绝推算阻尼系数。")

    if (
        reasons
        or inertia_si is None
        or inertia_scale is None
        or time_to_sec is None
        or constraints.evidence is None
    ):
        return (None, tuple(reasons), notes)

    assert constraints.coordinate_kind in ("translational", "rotational")
    inertia_se_si = (
        constraints.inertia_std_error * inertia_scale
        if constraints.inertia_std_error is not None
        else 0.0
    )
    return _compute_physical_damping_values(
        coordinate_kind=constraints.coordinate_kind,
        model=model,
        uncertainty=uncertainty,
        time_to_sec=time_to_sec,
        inertia_si=inertia_si,
        inertia_se_si=inertia_se_si,
        inertia_unit_si=inertia_unit_si,
        c_unit=c_unit,
        k_unit=k_unit,
        evidence=constraints.evidence,
    )


def _make_damping_rejection(
    *,
    run_id: str,
    experiment_name: str,
    io_validation: IOValidationResult,
    config: DampingConfig,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
    limitations: Sequence[str],
    extra_flags: Sequence[QualityFlag],
) -> DampingEstimationResult:
    """构造状态为 unidentifiable 且保留完整溯源的自由衰减拒绝结果。"""
    ts = _readonly_float_array(io_validation.timestamps)
    y_meas = _readonly_float_array(io_validation.output.physical_values)
    time_range = (float(ts[0]), float(ts[-1])) if ts.size > 0 else io_validation.window_time_range
    merged_limitations = list(limitations)
    _append_unique(merged_limitations, FREE_DECAY_TUNING_LIMITATION)
    phys_reasons = (
        ("missing_physical_constraints",)
        if config.physical_constraints is None
        else ("model_unidentifiable",)
    )
    return DampingEstimationResult(
        estimation_id=f"damp-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=DAMPING_METHOD,
        algorithm_version=DAMPING_ALGORITHM_VERSION,
        io_validation_id=io_validation.validation_id,
        window_snapshot_id=io_validation.window_snapshot_id,
        dataset_id=io_validation.dataset_id,
        source_ref=io_validation.source_ref,
        session=io_validation.session,
        channel_map_ref=io_validation.channel_map_ref,
        loop_mode=io_validation.loop_mode,
        operating_condition=io_validation.operating_condition,
        time_range=time_range,
        sample_count=int(ts.size),
        output_channel_id=io_validation.output.channel_id,
        output_unit=io_validation.output.unit,
        time_unit=io_validation.session.time_unit,
        config=config,
        status="unidentifiable",
        identifiable=False,
        ready_for_tuning=False,
        rejection_reasons=tuple(reasons),
        model=None,
        fit_metrics=None,
        uncertainty=None,
        physical_damping=None,
        physical_damping_rejection_reasons=phys_reasons,
        interval_sensitivity=None,
        total_cycles=None,
        usable_cycles=None,
        noise_std_estimate=None,
        initial_snr=None,
        drift_rate_estimate=None,
        timestamps=ts,
        measured_output=y_meas,
        fitted_output=None,
        residuals=None,
        output_snapshot=io_validation.output,
        alignment=io_validation.alignment,
        missing_intervals=io_validation.missing_intervals,
        quality_flags=merge_quality_flags(io_validation.quality_flags, extra_flags),
        assumptions=(
            "欠阻尼自由衰减阻尼估计要求开环无外部变化激励、已知单位、无断点且包含足够振荡周期。",
        ),
        diagnostics=tuple(diagnostics),
        limitations=tuple(merged_limitations),
        created_at=_utc_now_iso(),
        window_time_range=io_validation.window_time_range,
    )


def estimate_free_decay_damping(
    *,
    run_id: str,
    experiment_name: str,
    io_validation: IOValidationResult,
    physical_constraints: PhysicalConstraints | None = None,
    detrend_linear: bool = False,
    sensitivity_intervals: Sequence[tuple[float, float]] | None = None,
    min_cycles: float = DEFAULT_MIN_CYCLES,
    max_input_variation: float | None = None,
) -> DampingEstimationResult:
    """从已校验输出序列估计欠阻尼二阶自由衰减的阻尼比、阻尼振荡频率与固有频率。"""
    if not isinstance(detrend_linear, bool):
        raise ValueError(f"detrend_linear 必须为布尔值：{detrend_linear}")
    validated_min_cycles = _validate_required_finite_float(min_cycles, "min_cycles")
    if validated_min_cycles <= 0.0:
        raise ValueError(f"min_cycles 必须为正数：{min_cycles}")
    validated_max_input_var = _validate_optional_finite_float(
        max_input_variation, "max_input_variation"
    )
    if validated_max_input_var is not None and validated_max_input_var < 0.0:
        raise ValueError(f"max_input_variation 不能为负数：{max_input_variation}")
    if physical_constraints is not None and not isinstance(
        physical_constraints, PhysicalConstraints
    ):
        raise ValueError("physical_constraints 必须为 PhysicalConstraints 或 None")
    validated_intervals = _validate_sensitivity_intervals(sensitivity_intervals)

    reasons, diagnostics, limitations, extra_flags, effective_max_input_var = (
        _check_free_decay_preconditions(
            io_validation,
            max_input_variation=validated_max_input_var,
        )
    )
    config = DampingConfig(
        detrend_linear=detrend_linear,
        min_cycles=validated_min_cycles,
        max_input_variation=validated_max_input_var,
        effective_max_input_variation=effective_max_input_var,
        physical_constraints=physical_constraints,
        sensitivity_intervals=validated_intervals,
    )
    if reasons:
        return _make_damping_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=config,
            reasons=reasons,
            diagnostics=diagnostics,
            limitations=limitations,
            extra_flags=extra_flags,
        )

    assert io_validation.output.unit is not None
    output_unit = io_validation.output.unit
    time_unit = io_validation.session.time_unit
    ts = _readonly_float_array(io_validation.timestamps)
    y_vals = _readonly_float_array(io_validation.output.physical_values)

    outcome = _fit_free_decay_segment(
        ts,
        y_vals,
        detrend_linear=detrend_linear,
        min_cycles=validated_min_cycles,
        time_unit=time_unit,
        output_unit=output_unit,
    )
    if isinstance(outcome, _SegmentFitFailure):
        return _make_damping_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=config,
            reasons=outcome.reasons,
            diagnostics=(*diagnostics, *outcome.diagnostics),
            limitations=limitations,
            extra_flags=(*extra_flags, *outcome.extra_flags),
        )

    all_diagnostics = [*diagnostics, *outcome.diagnostics]
    sensitivity = _evaluate_interval_sensitivity(
        ts,
        y_vals,
        full_fit=outcome,
        detrend_linear=detrend_linear,
        min_cycles=validated_min_cycles,
        time_unit=time_unit,
        output_unit=output_unit,
        custom_intervals=validated_intervals,
    )
    if sensitivity.status != "stable":
        all_diagnostics.append(sensitivity.summary)

    phys_est, phys_reasons, phys_notes = _evaluate_physical_damping(
        model=outcome.model,
        uncertainty=outcome.uncertainty,
        output_unit=output_unit,
        time_unit=time_unit,
        constraints=physical_constraints,
    )
    for note in phys_notes:
        _append_unique(limitations, note)
    _append_unique(limitations, FREE_DECAY_TUNING_LIMITATION)
    _append_unique(limitations, UNVALIDATED_DAMPING_LIMITATION)

    assumptions = (
        "对象在当前区间近似满足线性欠阻尼单自由度自由衰减响应 "
        "y(t) = y_eq + d·(t-t0) + A·exp(-σ(t-t0))·cos(ω_d(t-t0)+φ)。",
        "阻尼振荡频率 ω_d = ω_n·√(1-ζ²) 与无阻尼固有频率 ω_n = √(ω_d²+σ²) 严格区分报告。",
        "有量纲阻尼系数仅在独立标定质量/转动惯量与运动坐标约束完备时推导，否则拒绝推断。",
    )
    return DampingEstimationResult(
        estimation_id=f"damp-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=DAMPING_METHOD,
        algorithm_version=DAMPING_ALGORITHM_VERSION,
        io_validation_id=io_validation.validation_id,
        window_snapshot_id=io_validation.window_snapshot_id,
        dataset_id=io_validation.dataset_id,
        source_ref=io_validation.source_ref,
        session=io_validation.session,
        channel_map_ref=io_validation.channel_map_ref,
        loop_mode=io_validation.loop_mode,
        operating_condition=io_validation.operating_condition,
        time_range=(float(ts[0]), float(ts[-1])),
        sample_count=int(ts.size),
        output_channel_id=io_validation.output.channel_id,
        output_unit=output_unit,
        time_unit=time_unit,
        config=config,
        status="unvalidated",
        identifiable=True,
        ready_for_tuning=False,
        rejection_reasons=(),
        model=outcome.model,
        fit_metrics=outcome.fit_metrics,
        uncertainty=outcome.uncertainty,
        physical_damping=phys_est,
        physical_damping_rejection_reasons=phys_reasons,
        interval_sensitivity=sensitivity,
        total_cycles=outcome.total_cycles,
        usable_cycles=outcome.usable_cycles,
        noise_std_estimate=outcome.noise_std,
        initial_snr=outcome.initial_snr,
        drift_rate_estimate=outcome.drift_rate_estimate,
        timestamps=ts,
        measured_output=y_vals,
        fitted_output=outcome.y_fit,
        residuals=outcome.residuals,
        output_snapshot=io_validation.output,
        alignment=io_validation.alignment,
        missing_intervals=io_validation.missing_intervals,
        quality_flags=io_validation.quality_flags,
        assumptions=assumptions,
        diagnostics=tuple(all_diagnostics),
        limitations=tuple(limitations),
        created_at=_utc_now_iso(),
        window_time_range=io_validation.window_time_range,
    )


def evaluate_physical_damping(
    *,
    model: DampingModel,
    uncertainty: DampingUncertainty,
    output_unit: str,
    time_unit: str,
    constraints: PhysicalConstraints | None,
) -> tuple[PhysicalDampingEstimate | None, tuple[str, ...], list[str]]:
    """公开有量纲物理阻尼复算入口：仅在标定物理约束完备时推导阻尼系数与刚度。"""
    return _evaluate_physical_damping(
        model=model,
        uncertainty=uncertainty,
        output_unit=output_unit,
        time_unit=time_unit,
        constraints=constraints,
    )
