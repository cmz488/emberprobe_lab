"""一阶输入输出系统辨识、ZOH 前向预测、残差核算与参数不确定性评估。"""

from __future__ import annotations

import math
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import numpy as np
from scipy.optimize import least_squares
from scipy.stats import t as student_t

from emberlab.data import QualityFlag, Session
from emberlab.io_validation import (
    AlignmentReport,
    IOValidationResult,
    LoopMode,
    MissingInterval,
    ValidatedSignal,
)
from emberlab.window import freeze_value, merge_quality_flags, thaw_value

FIRST_ORDER_METHOD = "first_order_zoh_nlls"
FIRST_ORDER_ALGORITHM_VERSION = "0.1.0"
MIN_IDENTIFICATION_SAMPLES = 4
DEFAULT_MIN_RELATIVE_VARIATION = 1e-6
MAX_COLLINEARITY_CONDITION_NUMBER = 1e6
HALF_FLOAT64_MAX = 0.5 * sys.float_info.max
UNVALIDATED_LIMITATION = (
    "当前模型尚未通过独立留出数据验证（status='unvalidated'），拟合误差低不能单独证明模型泛化有效，"
    "禁止直接进入 PID 参数整定。"
)

ModelStatus = Literal["validated", "failed", "unvalidated", "unidentifiable"]
BaselineInputSource = Literal["explicit", "inferred_first_sample", "unavailable"]
BaselineOutputSource = Literal["explicit", "estimated", "unavailable"]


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


def _validate_optional_finite_float(value: float | None, name: str) -> float | None:
    """校验可选数值参数为有限浮点数，超大整数溢出统一转为带参数名的 ValueError。"""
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
    return numeric


def _to_float_vector(values: Sequence[float] | np.ndarray, name: str) -> np.ndarray:
    """将序列安全转换为一维 float64 数组，拦截溢出与非数值输入。"""
    try:
        arr = np.asarray(values, dtype=np.float64)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须全部为有限数值：{exc}") from exc
    if arr.ndim != 1:
        raise ValueError(f"{name} 必须为一维序列")
    if arr.size == 0:
        raise ValueError(f"{name} 预测输入序列不能为空")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} 必须全部为有限数值")
    return arr


def simulate_first_order_zoh(
    timestamps: np.ndarray,
    input_values: np.ndarray,
    *,
    gain: float,
    time_constant: float,
    steady_state_offset: float,
    initial_output: float,
    baseline_input: float | None = None,
    baseline_output: float | None = None,
) -> np.ndarray:
    """按零阶保持精确离散递推 τ·dy/dt + y = K·u + b，支持非均匀采样间隔。"""
    n = int(timestamps.size)
    if n == 0:
        return _readonly_float_array([])
    use_deviation = baseline_input is not None and baseline_output is not None
    y_pred = np.empty(n, dtype=np.float64)
    y_pred[0] = initial_output
    for idx in range(n - 1):
        dt = float(timestamps[idx + 1] - timestamps[idx])
        decay = math.exp(-dt / time_constant)
        u_val = float(input_values[idx])
        if use_deviation:
            assert baseline_input is not None and baseline_output is not None
            half_du = 0.5 * u_val - 0.5 * baseline_input
            if abs(half_du) <= HALF_FLOAT64_MAX:
                target = baseline_output + gain * (u_val - baseline_input)
            else:
                target = gain * u_val + steady_state_offset
        else:
            target = gain * u_val + steady_state_offset
        y_pred[idx + 1] = decay * y_pred[idx] + (1.0 - decay) * target
    y_pred.flags.writeable = False
    return y_pred


@dataclass(frozen=True)
class FirstOrderModel:
    """连续时间一阶线性定常对象模型 τ·d(y - y0)/dt + (y - y0) = K·(u - u0)。"""

    gain: float
    gain_unit: str
    time_constant: float
    time_constant_unit: str
    baseline_input: float
    baseline_output: float
    steady_state_offset: float
    initial_output: float
    input_unit: str
    output_unit: str
    time_unit: str

    def predict(
        self,
        timestamps: Sequence[float] | np.ndarray,
        input_values: Sequence[float] | np.ndarray,
        *,
        initial_output: float | None = None,
    ) -> np.ndarray:
        """在指定时间轴与实际输入序列上前向预测模型输出，返回只读 NumPy 数组。"""
        ts = _to_float_vector(timestamps, "timestamps")
        u_vals = _to_float_vector(input_values, "input_values")
        if ts.size != u_vals.size:
            raise ValueError("timestamps 与 input_values 必须为等长一维序列")
        if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
            raise ValueError("timestamps 必须严格单调递增")

        y_init = self.initial_output if initial_output is None else _validate_optional_finite_float(
            initial_output, "initial_output"
        )
        assert y_init is not None
        return simulate_first_order_zoh(
            ts,
            u_vals,
            gain=self.gain,
            time_constant=self.time_constant,
            steady_state_offset=self.steady_state_offset,
            initial_output=y_init,
            baseline_input=self.baseline_input,
            baseline_output=self.baseline_output,
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的模型参数字典。"""
        return {
            "gain": self.gain,
            "gain_unit": self.gain_unit,
            "time_constant": self.time_constant,
            "time_constant_unit": self.time_constant_unit,
            "baseline_input": self.baseline_input,
            "baseline_output": self.baseline_output,
            "steady_state_offset": self.steady_state_offset,
            "initial_output": self.initial_output,
            "input_unit": self.input_unit,
            "output_unit": self.output_unit,
            "time_unit": self.time_unit,
        }


@dataclass(frozen=True)
class FitMetrics:
    """拟合区间误差指标（与独立留出验证指标分开记录）。"""

    rmse: float
    bias: float
    max_abs_error: float
    r2: float | None
    unit: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的指标字典。"""
        return {
            "rmse": self.rmse,
            "bias": self.bias,
            "max_abs_error": self.max_abs_error,
            "r2": self.r2,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class FirstOrderUncertainty:
    """基于非线性最小二乘雅可比协方差的参数不确定性依据。"""

    gain_std_error: float
    time_constant_std_error: float
    gain_ci_95: tuple[float, float]
    time_constant_ci_95: tuple[float, float]
    residual_std: float
    jacobian_condition_number: float
    degrees_of_freedom: int
    basis: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的不确定性依据字典。"""
        return {
            "gain_std_error": self.gain_std_error,
            "time_constant_std_error": self.time_constant_std_error,
            "gain_ci_95": list(self.gain_ci_95),
            "time_constant_ci_95": list(self.time_constant_ci_95),
            "residual_std": self.residual_std,
            "jacobian_condition_number": self.jacobian_condition_number,
            "degrees_of_freedom": self.degrees_of_freedom,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class FirstOrderConfig:
    """记录一阶辨识的可复算配置、有效激励阈值与基线参数来源。"""

    fit_initial_state: bool
    min_input_variation: float | None
    effective_min_input_variation: float | None
    baseline_input: float | None
    baseline_input_source: BaselineInputSource
    resolved_baseline_input: float | None
    baseline_output: float | None
    baseline_output_source: BaselineOutputSource
    resolved_baseline_output: float | None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的复算配置字典。"""
        return {
            "fit_initial_state": self.fit_initial_state,
            "min_input_variation": self.min_input_variation,
            "effective_min_input_variation": self.effective_min_input_variation,
            "baseline_input": self.baseline_input,
            "baseline_input_source": self.baseline_input_source,
            "resolved_baseline_input": self.resolved_baseline_input,
            "baseline_output": self.baseline_output,
            "baseline_output_source": self.baseline_output_source,
            "resolved_baseline_output": self.resolved_baseline_output,
        }


@dataclass(frozen=True)
class FirstOrderIdentificationResult:
    """一阶系统辨识结果，保留可复核输入快照、参数单位、拟合残差与不确定性依据。"""

    identification_id: str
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
    input_channel_id: str | None
    output_channel_id: str
    input_unit: str | None
    output_unit: str | None
    time_unit: str
    config: FirstOrderConfig
    status: ModelStatus
    identifiable: bool
    ready_for_tuning: bool
    rejection_reasons: tuple[str, ...]
    model: FirstOrderModel | None
    fit_metrics: FitMetrics | None
    uncertainty: FirstOrderUncertainty | None
    timestamps: np.ndarray
    measured_input: np.ndarray | None
    measured_output: np.ndarray
    fitted_output: np.ndarray | None
    residuals: np.ndarray | None
    input_snapshot: ValidatedSignal | None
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
        """深度冻结工况字典与序列字段。"""
        object.__setattr__(
            self,
            "operating_condition",
            freeze_value(thaw_value(self.operating_condition)),
        )
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))
        object.__setattr__(self, "missing_intervals", tuple(self.missing_intervals))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、严格 JSON 兼容的完整可复核字典。"""
        return {
            "identification_id": self.identification_id,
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
            "input_channel_id": self.input_channel_id,
            "output_channel_id": self.output_channel_id,
            "input_unit": self.input_unit,
            "output_unit": self.output_unit,
            "time_unit": self.time_unit,
            "config": self.config.to_dict(),
            "fit_initial_state": self.config.fit_initial_state,
            "min_input_variation": self.config.min_input_variation,
            "effective_min_input_variation": self.config.effective_min_input_variation,
            "baseline_input": self.config.resolved_baseline_input,
            "baseline_input_source": self.config.baseline_input_source,
            "baseline_output": self.config.resolved_baseline_output,
            "baseline_output_source": self.config.baseline_output_source,
            "status": self.status,
            "identifiable": self.identifiable,
            "ready_for_tuning": self.ready_for_tuning,
            "rejection_reasons": list(self.rejection_reasons),
            "model": self.model.to_dict() if self.model is not None else None,
            "fit_metrics": self.fit_metrics.to_dict() if self.fit_metrics is not None else None,
            "uncertainty": self.uncertainty.to_dict() if self.uncertainty is not None else None,
            "timestamps": _json_float_list(self.timestamps),
            "measured_input": (
                _json_float_list(self.measured_input) if self.measured_input is not None else None
            ),
            "measured_output": _json_float_list(self.measured_output),
            "fitted_output": (
                _json_float_list(self.fitted_output) if self.fitted_output is not None else None
            ),
            "residuals": _json_float_list(self.residuals) if self.residuals is not None else None,
            "input_snapshot": (
                self.input_snapshot.to_dict() if self.input_snapshot is not None else None
            ),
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
class _FitSpec:
    """封装非线性最小二乘待估参数布局与基线配置。"""

    u_base: float
    fixed_y_base: float | None
    fit_initial_state: bool


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复字符串。"""
    if value not in items:
        items.append(value)


def _unpack_params(theta: np.ndarray, spec: _FitSpec) -> tuple[float, float, float, float]:
    """将优化变量解包为 (gain, tau, y_base, y_init)。"""
    gain = float(theta[0])
    tau = math.exp(float(theta[1]))
    idx = 2
    if spec.fixed_y_base is None:
        y_base = float(theta[idx])
        idx += 1
    else:
        y_base = spec.fixed_y_base
    y_init = float(theta[idx]) if spec.fit_initial_state else y_base
    return (gain, tau, y_base, y_init)


def _make_rejection_result(
    *,
    run_id: str,
    experiment_name: str,
    io_validation: IOValidationResult,
    config: FirstOrderConfig,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
    limitations: Sequence[str],
    extra_flags: Sequence[QualityFlag],
) -> FirstOrderIdentificationResult:
    """构造状态为 unidentifiable 且保留完整输入溯源与复算配置的拒绝结果。"""
    actual_in = io_validation.actual_input
    ts = _readonly_float_array(io_validation.timestamps)
    y_meas = _readonly_float_array(io_validation.output.physical_values)
    u_meas = _readonly_float_array(actual_in.physical_values) if actual_in is not None else None
    time_range = (float(ts[0]), float(ts[-1])) if ts.size > 0 else io_validation.window_time_range
    quality_flags = merge_quality_flags(io_validation.quality_flags, extra_flags)
    return FirstOrderIdentificationResult(
        identification_id=f"id1-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=FIRST_ORDER_METHOD,
        algorithm_version=FIRST_ORDER_ALGORITHM_VERSION,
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
        input_channel_id=actual_in.channel_id if actual_in is not None else None,
        output_channel_id=io_validation.output.channel_id,
        input_unit=actual_in.unit if actual_in is not None else None,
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
        timestamps=ts,
        measured_input=u_meas,
        measured_output=y_meas,
        fitted_output=None,
        residuals=None,
        input_snapshot=actual_in,
        output_snapshot=io_validation.output,
        alignment=io_validation.alignment,
        missing_intervals=io_validation.missing_intervals,
        quality_flags=quality_flags,
        assumptions=(
            "一阶辨识要求实际输入与测量输出均通过 I/O 校验、"
            "具备已知单位、无断点且存在有效输入变化。",
        ),
        diagnostics=tuple(diagnostics),
        limitations=tuple(limitations),
        created_at=_utc_now_iso(),
        window_time_range=io_validation.window_time_range,
    )


def _missing_interval_overlaps_zoh_span(
    item: MissingInterval,
    t_start: float,
    t_end: float,
) -> bool:
    """判断缺失或未对齐区间是否落在零阶保持激励演进区间 [t_start, t_end) 内。"""
    if item.start_time is None:
        return True
    end_time = item.end_time if item.end_time is not None else item.start_time
    if end_time <= item.start_time:
        return (t_start - 1e-12) <= item.start_time < (t_end - 1e-12)
    return item.start_time < (t_end - 1e-12) and end_time > (t_start + 1e-12)


def _find_blocking_input_missing_intervals(
    io_validation: IOValidationResult,
    t_start: float,
    t_end: float,
) -> list[MissingInterval]:
    """筛出拟合区间内涉及实际输入通道的缺失、无效或未对齐证据（忽略仅涉及辅助参考的缺失）。"""
    assert io_validation.actual_input is not None
    input_cid = io_validation.actual_input.channel_id
    return [
        item
        for item in io_validation.missing_intervals
        if input_cid in item.channel_ids
        and _missing_interval_overlaps_zoh_span(item, t_start, t_end)
    ]


def _check_io_preconditions(
    io_validation: IOValidationResult,
    *,
    min_input_variation: float | None,
) -> tuple[list[str], list[str], list[str], list[QualityFlag], float | None]:
    """校验 I/O 就绪状态、样本有效性、缺失区间、时间轴与有效激励，返回有效阈值。"""
    reasons: list[str] = []
    diagnostics: list[str] = []
    limitations: list[str] = list(io_validation.limitations)
    extra_flags: list[QualityFlag] = []
    effective_threshold: float | None = min_input_variation

    if io_validation.actual_input is None:
        _append_unique(reasons, "missing_actual_input")
        diagnostics.append("缺少对象实际输入通道（actual_input=None），拒绝生成无依据一阶模型。")
        extra_flags.append("insufficient")

    if not io_validation.plant_io_ready or io_validation.degraded:
        _append_unique(reasons, "io_not_ready")
        for item in io_validation.degradation_reasons:
            _append_unique(reasons, item)
        diagnostics.append(
            "上游 I/O 校验处于降级状态（plant_io_ready=False），不满足一阶对象辨识前提。"
        )
        extra_flags.append("invalid")

    if io_validation.actual_input is None:
        return (reasons, diagnostics, limitations, extra_flags, effective_threshold)

    ts = io_validation.timestamps
    u_sig = io_validation.actual_input
    y_sig = io_validation.output
    u_vals = u_sig.physical_values
    y_vals = y_sig.physical_values

    if ts.size < MIN_IDENTIFICATION_SAMPLES:
        _append_unique(reasons, "insufficient_samples")
        diagnostics.append(
            f"有效对齐样本数仅为 {ts.size}（至少需要 {MIN_IDENTIFICATION_SAMPLES} 条），"
            "无法可靠估计一阶动态。"
        )
        extra_flags.append("insufficient")

    has_invalid = (
        not np.all(u_sig.valid_mask)
        or not np.all(y_sig.valid_mask)
        or not np.all(np.isfinite(ts))
        or not np.all(np.isfinite(u_vals))
        or not np.all(np.isfinite(y_vals))
    )
    if has_invalid:
        _append_unique(reasons, "non_finite_or_invalid_samples")
        diagnostics.append("输入或输出包含无效或非有限物理样本，拒绝拟合。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.any(np.diff(ts) <= 0.0):
        _append_unique(reasons, "non_monotonic_timestamps")
        diagnostics.append("对齐时间轴包含非严格递增或重复时间戳，无法构造确定性离散时间步。")
        extra_flags.append("invalid")

    if ts.size >= 2 and np.all(np.isfinite(ts)):
        blocking_missing = _find_blocking_input_missing_intervals(
            io_validation, float(ts[0]), float(ts[-1])
        )
        if blocking_missing:
            _append_unique(reasons, "missing_input_intervals")
            extra_flags.append("missing")
            known_starts = [m.start_time for m in blocking_missing if m.start_time is not None]
            known_ends = [
                m.end_time if m.end_time is not None else m.start_time
                for m in blocking_missing
                if m.start_time is not None
            ]
            span_desc = (
                f"（覆盖 [{min(known_starts):.6g}, {max(known_ends):.6g}]）"
                if known_starts and known_ends
                else ""
            )
            diagnostics.append(
                f"实际输入通道 {u_sig.channel_id} 在拟合区间 [{float(ts[0]):.6g}, "
                f"{float(ts[-1]):.6g}] 内存在 {len(blocking_missing)} 处缺失/无效/未对齐证据"
                f"{span_desc}，零阶保持不能跨越未知激励区间，已拒绝无依据估计。"
            )

    if ts.size >= 2 and np.all(np.isfinite(u_vals)):
        # 最后一条输入值不参与 ZOH 区间 [t_k, t_{k+1}] 递推，激励变化须由前 N-1 点提供。
        effective_u = u_vals[:-1]
        u_min = float(np.min(effective_u))
        u_max = float(np.max(effective_u))
        half_u_span = 0.5 * u_max - 0.5 * u_min
        u_abs_max = float(np.max(np.abs(effective_u)))
        threshold = (
            min_input_variation
            if min_input_variation is not None
            else (DEFAULT_MIN_RELATIVE_VARIATION * u_abs_max if u_abs_max > 0.0 else 0.0)
        )
        effective_threshold = threshold
        if u_max == u_min:
            _append_unique(reasons, "constant_input")
            diagnostics.append("有效区间内实际输入为常值（跨度为 0），无法辨识增益与时间常数。")
            extra_flags.append("insufficient")
        elif half_u_span < 0.5 * threshold:
            _append_unique(reasons, "insufficient_input_variation")
            span_text = f"{2.0 * half_u_span:.6g}" if half_u_span <= HALF_FLOAT64_MAX else ">1e308"
            diagnostics.append(
                f"实际输入有效变化幅度 {span_text} 低于阈值 {threshold:.6g}，拒绝无依据辨识。"
            )
            extra_flags.append("insufficient")

    return (reasons, diagnostics, limitations, extra_flags, effective_threshold)


def _initial_gain_estimate(
    u_vals: np.ndarray,
    y_vals: np.ndarray,
    u_base: float,
    y_base: float,
) -> float:
    """根据 ZOH 有效输入与输出端值构造稳健的初始增益猜测。"""
    u_active = u_vals[:-1]
    du_end = float(u_active[-1] - u_base)
    dy_end = float(y_vals[-1] - y_base)
    if abs(du_end) > 1e-12:
        return dy_end / du_end
    u_centered = u_active - u_base
    denom = float(np.dot(u_centered, u_centered))
    if denom > 1e-12:
        return float(np.dot(u_centered, y_vals[1:] - y_base)) / denom
    return 0.0


def _build_initial_vector(
    gain_guess: float,
    tau_guess: float,
    y_base_guess: float,
    y_init_guess: float,
    spec: _FitSpec,
) -> np.ndarray:
    """按参数布局拼装优化初值向量。"""
    values: list[float] = [gain_guess, math.log(tau_guess)]
    if spec.fixed_y_base is None:
        values.append(y_base_guess)
    if spec.fit_initial_state:
        values.append(y_init_guess)
    return np.asarray(values, dtype=np.float64)


def _build_bounds(
    spec: _FitSpec,
    log_tau_min: float,
    log_tau_max: float,
) -> tuple[np.ndarray, np.ndarray]:
    """按参数布局构造下界与上界向量。"""
    lower: list[float] = [-np.inf, log_tau_min]
    upper: list[float] = [np.inf, log_tau_max]
    if spec.fixed_y_base is None:
        lower.append(-np.inf)
        upper.append(np.inf)
    if spec.fit_initial_state:
        lower.append(-np.inf)
        upper.append(np.inf)
    return (np.asarray(lower, dtype=np.float64), np.asarray(upper, dtype=np.float64))


def _zoh_jacobian(
    ts: np.ndarray,
    u_vals: np.ndarray,
    theta: np.ndarray,
    spec: _FitSpec,
) -> np.ndarray:
    """按精确敏感度递推计算 ZOH 残差对无量纲优化参数的解析雅可比矩阵。"""
    gain, tau, y_base, y_init = _unpack_params(theta, spec)
    n = int(ts.size)
    n_params = int(theta.size)
    jac = np.zeros((n, n_params), dtype=np.float64)

    y_base_col = 2 if spec.fixed_y_base is None else None
    y_init_col = (3 if y_base_col is not None else 2) if spec.fit_initial_state else None

    if y_init_col is not None:
        jac[0, y_init_col] = 1.0
    elif y_base_col is not None:
        jac[0, y_base_col] = 1.0

    y_curr = y_init
    for idx in range(n - 1):
        dt = float(ts[idx + 1] - ts[idx])
        d_ratio = dt / tau
        decay = math.exp(-d_ratio)
        du = float(u_vals[idx]) - spec.u_base
        target = y_base + gain * du
        one_minus = 1.0 - decay

        jac[idx + 1, 0] = decay * jac[idx, 0] + one_minus * du
        jac[idx + 1, 1] = decay * jac[idx, 1] + d_ratio * decay * (y_curr - target)
        if y_base_col is not None:
            jac[idx + 1, y_base_col] = decay * jac[idx, y_base_col] + one_minus
        if y_init_col is not None:
            jac[idx + 1, y_init_col] = decay * jac[idx, y_init_col]
        y_curr = decay * y_curr + one_minus * target
    return jac


def _is_better_opt(candidate: object, current: object | None) -> bool:
    """比较两组多初值收敛解：代价在浮点误差内持平时优先选取梯度最优性更小者。"""
    if current is None:
        return True
    cand_cost = float(candidate.cost)  # type: ignore[attr-defined]
    curr_cost = float(current.cost)  # type: ignore[attr-defined]
    cost_tol = 1e-12 * max(1.0, cand_cost, curr_cost)
    if abs(cand_cost - curr_cost) <= cost_tol:
        return float(candidate.optimality) < float(current.optimality)  # type: ignore[attr-defined]
    return cand_cost < curr_cost


def _solve_nlls(
    ts: np.ndarray,
    u_vals: np.ndarray,
    y_vals: np.ndarray,
    spec: _FitSpec,
) -> tuple[object | None, float, float]:
    """多初值运行精确解析雅可比非线性最小二乘并返回最优解及时间常数边界。"""
    span = float(ts[-1] - ts[0])
    dt_min = float(np.min(np.diff(ts)))
    tau_min = max(1e-9, 0.01 * dt_min)
    tau_max = max(tau_min * 100.0, 50.0 * span)
    log_tau_min = math.log(tau_min)
    log_tau_max = math.log(tau_max)

    y_base_guess = spec.fixed_y_base if spec.fixed_y_base is not None else float(y_vals[0])
    gain_guess = _initial_gain_estimate(u_vals, y_vals, spec.u_base, y_base_guess)
    bounds = _build_bounds(spec, log_tau_min, log_tau_max)

    def residual_fn(theta: np.ndarray) -> np.ndarray:
        gain, tau, y_base, y_init = _unpack_params(theta, spec)
        offset = y_base - gain * spec.u_base
        pred = simulate_first_order_zoh(
            ts,
            u_vals,
            gain=gain,
            time_constant=tau,
            steady_state_offset=offset,
            initial_output=y_init,
            baseline_input=spec.u_base,
            baseline_output=y_base,
        )
        return pred - y_vals

    def jac_fn(theta: np.ndarray) -> np.ndarray:
        return _zoh_jacobian(ts, u_vals, theta, spec)

    tau_candidates = [
        min(tau_max * 0.5, max(tau_min * 2.0, factor * span))
        for factor in (0.05, 0.2, 0.5, 1.5)
    ]
    best_opt = None
    for tau_init in tau_candidates:
        x0 = _build_initial_vector(gain_guess, tau_init, y_base_guess, float(y_vals[0]), spec)
        opt = least_squares(
            residual_fn,
            x0=x0,
            jac=jac_fn,
            bounds=bounds,
            method="trf",
            ftol=None,
            xtol=1e-13,
            gtol=1e-13,
        )
        if opt.success and _is_better_opt(opt, best_opt):
            best_opt = opt
    return (best_opt, tau_min, tau_max)


def _scaled_rms(values: np.ndarray) -> float:
    """按最大绝对值预缩放计算均方根，支持直至 float64 上限且不触发平方溢出。"""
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
    """按预缩放稳定算法核算 RMSE、偏差、最大绝对误差与 R²，出现非有限值返回 None。"""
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

    all_finite = (
        math.isfinite(rmse)
        and math.isfinite(bias)
        and math.isfinite(max_abs)
        and (r2 is None or math.isfinite(r2))
    )
    if not all_finite:
        return None
    return FitMetrics(rmse=rmse, bias=bias, max_abs_error=max_abs, r2=r2, unit=unit)


def _evaluate_uncertainty(
    jac_log_tau_norm: np.ndarray,
    residuals_norm: np.ndarray,
    *,
    gain: float,
    tau: float,
    tau_norm: float,
    gain_scale: float,
    t_scale: float,
    y_scale: float,
) -> tuple[FirstOrderUncertainty | None, str | None]:
    """在无量纲空间核算雅可比协方差与共线性条件数，再解析换算回物理单位标准误与置信区间。"""
    n_samples, n_params = jac_log_tau_norm.shape
    dof = n_samples - n_params
    if dof <= 0:
        return (None, "insufficient_degrees_of_freedom")

    # 在无量纲坐标下将 ∂r̃/∂(log τ̃) 转为 ∂r̃/∂τ̃ = (1/τ̃)·∂r̃/∂(log τ̃)，保持尺度不变性。
    jac_norm = np.array(jac_log_tau_norm, dtype=np.float64, copy=True)
    jac_norm[:, 1] = jac_norm[:, 1] / tau_norm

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
    cov_norm = residual_var_norm * jtj_inv

    gain_var_norm = float(cov_norm[0, 0])
    tau_var_norm = float(cov_norm[1, 1])
    if gain_var_norm < -1e-12 or tau_var_norm < -1e-12:
        return (None, "singular_jacobian")

    gain_se = gain_scale * math.sqrt(max(0.0, gain_var_norm))
    tau_se = t_scale * math.sqrt(max(0.0, tau_var_norm))
    t_crit = float(student_t.ppf(0.975, dof))
    gain_ci = (gain - t_crit * gain_se, gain + t_crit * gain_se)
    tau_ci = (max(0.0, tau - t_crit * tau_se), tau + t_crit * tau_se)

    scalars = (
        gain_se,
        tau_se,
        residual_std,
        gain_ci[0],
        gain_ci[1],
        tau_ci[0],
        tau_ci[1],
    )
    if not all(math.isfinite(val) for val in scalars):
        return (None, "numeric_overflow")

    uncertainty = FirstOrderUncertainty(
        gain_std_error=gain_se,
        time_constant_std_error=tau_se,
        gain_ci_95=gain_ci,
        time_constant_ci_95=tau_ci,
        residual_std=residual_std,
        jacobian_condition_number=cond_number,
        degrees_of_freedom=dof,
        basis=(
            f"基于无量纲化雅可比近似协方差 s²(JᵀJ)⁻¹ 解析还原物理单位，自由度 df={dof} 的 "
            "95% Student-t 置信区间；条件数按单位无关列归一化雅可比计算。"
        ),
    )
    return (uncertainty, None)


def _build_config(
    *,
    fit_initial_state: bool,
    min_input_variation: float | None,
    effective_min_input_variation: float | None,
    baseline_input_arg: float | None,
    resolved_baseline_input: float | None,
    baseline_output_arg: float | None,
    resolved_baseline_output: float | None,
) -> FirstOrderConfig:
    """根据显式参数与解析结果组装可复算配置快照。"""
    u_source: BaselineInputSource = (
        "explicit"
        if baseline_input_arg is not None
        else ("inferred_first_sample" if resolved_baseline_input is not None else "unavailable")
    )
    y_source: BaselineOutputSource = (
        "explicit"
        if baseline_output_arg is not None
        else ("estimated" if resolved_baseline_output is not None else "unavailable")
    )
    return FirstOrderConfig(
        fit_initial_state=fit_initial_state,
        min_input_variation=min_input_variation,
        effective_min_input_variation=effective_min_input_variation,
        baseline_input=baseline_input_arg,
        baseline_input_source=u_source,
        resolved_baseline_input=resolved_baseline_input,
        baseline_output=baseline_output_arg,
        baseline_output_source=y_source,
        resolved_baseline_output=resolved_baseline_output,
    )


def _normalize_signal(
    values: np.ndarray,
    ref: float,
    *,
    active_count: int,
) -> tuple[np.ndarray, float, float] | None:
    """两步预缩放将有限序列归一化至 [-1, 1] 无量纲坐标，避免满量程差值溢出。"""
    active = values[:active_count]
    pre_scale = max(float(np.max(np.abs(active))), abs(ref))
    if pre_scale == 0.0 or not math.isfinite(pre_scale):
        return None
    active_tmp = active / pre_scale
    ref_tmp = ref / pre_scale
    rel_scale = max(
        float(np.max(active_tmp) - np.min(active_tmp)),
        float(np.max(np.abs(active_tmp - ref_tmp))),
    )
    if rel_scale == 0.0 or not math.isfinite(rel_scale):
        return None

    norm_vals = np.empty_like(values, dtype=np.float64)
    norm_vals[:active_count] = (active_tmp - ref_tmp) / rel_scale
    if active_count < values.size:
        tail = values[active_count:]
        tail_norm = ((tail / pre_scale) - ref_tmp) / rel_scale
        norm_vals[active_count:] = np.where(
            np.isfinite(tail_norm), tail_norm, norm_vals[active_count - 1]
        )
    if not np.all(np.isfinite(norm_vals)):
        return None
    return (norm_vals, pre_scale, rel_scale)


def _safe_gain_scale(
    y_pre: float,
    y_rel: float,
    u_pre: float,
    u_rel: float,
) -> float | None:
    """分解计算 (y_pre * y_rel) / (u_pre * u_rel)，不可表示为有限正 float64 时返回 None。"""
    ratio_pre = y_pre / u_pre
    ratio_rel = y_rel / u_rel
    scale = ratio_pre * ratio_rel
    if not math.isfinite(scale) or scale <= 0.0:
        return None
    return scale


def _safe_physical_scale(pre_scale: float, rel_scale: float) -> float | None:
    """还原单一物理轴的总尺度，溢出或非正时返回 None。"""
    total = pre_scale * rel_scale
    if not math.isfinite(total) or total <= 0.0:
        return None
    return total


def _make_numeric_overflow_rejection(
    *,
    run_id: str,
    experiment_name: str,
    io_validation: IOValidationResult,
    config: FirstOrderConfig,
    limitations: Sequence[str],
    detail: str,
) -> FirstOrderIdentificationResult:
    """构造数值超出 float64 有限范围时的明确拒绝结果。"""
    return _make_rejection_result(
        run_id=run_id,
        experiment_name=experiment_name,
        io_validation=io_validation,
        config=config,
        reasons=("numeric_overflow",),
        diagnostics=(detail,),
        limitations=limitations,
        extra_flags=("invalid",),
    )


def identify_first_order_model(
    *,
    run_id: str,
    experiment_name: str,
    io_validation: IOValidationResult,
    baseline_input: float | None = None,
    baseline_output: float | None = None,
    min_input_variation: float | None = None,
    fit_initial_state: bool = False,
) -> FirstOrderIdentificationResult:
    """从已校验的输入输出对齐序列辨识连续时间一阶模型并评估不确定性依据。"""
    u_base_arg = _validate_optional_finite_float(baseline_input, "baseline_input")
    y_base_arg = _validate_optional_finite_float(baseline_output, "baseline_output")
    min_var_arg = _validate_optional_finite_float(min_input_variation, "min_input_variation")
    if min_var_arg is not None and min_var_arg <= 0.0:
        raise ValueError(f"min_input_variation 必须为正数：{min_var_arg}")
    if not isinstance(fit_initial_state, bool):
        raise ValueError(f"fit_initial_state 必须为布尔值：{fit_initial_state}")

    reasons, diagnostics, limitations, extra_flags, effective_min_var = _check_io_preconditions(
        io_validation,
        min_input_variation=min_var_arg,
    )
    inferred_u_first: float | None = None
    if (
        io_validation.actual_input is not None
        and io_validation.actual_input.physical_values.size > 0
        and math.isfinite(float(io_validation.actual_input.physical_values[0]))
    ):
        inferred_u_first = float(io_validation.actual_input.physical_values[0])
    preliminary_u_base = u_base_arg if u_base_arg is not None else inferred_u_first
    reject_config = _build_config(
        fit_initial_state=fit_initial_state,
        min_input_variation=min_var_arg,
        effective_min_input_variation=effective_min_var,
        baseline_input_arg=u_base_arg,
        resolved_baseline_input=preliminary_u_base,
        baseline_output_arg=y_base_arg,
        resolved_baseline_output=y_base_arg,
    )

    if reasons:
        return _make_rejection_result(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            reasons=reasons,
            diagnostics=diagnostics,
            limitations=limitations,
            extra_flags=extra_flags,
        )

    assert io_validation.actual_input is not None
    assert io_validation.actual_input.unit is not None
    assert io_validation.output.unit is not None

    ts = _readonly_float_array(io_validation.timestamps)
    u_vals = _readonly_float_array(io_validation.actual_input.physical_values)
    y_vals = _readonly_float_array(io_validation.output.physical_values)
    u_base = u_base_arg if u_base_arg is not None else float(u_vals[0])

    # 独立检查实测输出跨度：恒定常值输出与基线设定和初态选项无关，均不可辨识。
    if float(np.max(y_vals)) == float(np.min(y_vals)):
        return _make_rejection_result(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            reasons=("constant_output", "singular_jacobian"),
            diagnostics=(
                "有效激励下实测输出全程恒定（跨度为 0），"
                "与基线设定无关均无法辨识增益与时间常数。",
            ),
            limitations=limitations,
            extra_flags=("insufficient",),
        )

    # 统一归一化时间、输入与输出到 O(1) 无量纲空间，消除物理单位量级与差值溢出干扰。
    t_origin = float(ts[0])
    half_t_span = 0.5 * float(ts[-1]) - 0.5 * t_origin
    t_scale = 2.0 * half_t_span if half_t_span <= HALF_FLOAT64_MAX else float("inf")
    dt_diffs = np.diff(ts)
    if not math.isfinite(t_scale) or t_scale <= 0.0 or not np.all(np.isfinite(dt_diffs)):
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="时间轴跨度或步长超出 float64 有限表示范围，拒绝无依据估计。",
        )
    t_norm = (ts - t_origin) / t_scale

    u_norm_pack = _normalize_signal(u_vals, u_base, active_count=int(u_vals.size) - 1)
    y_ref = y_base_arg if y_base_arg is not None else float(y_vals[0])
    y_norm_pack = _normalize_signal(y_vals, y_ref, active_count=int(y_vals.size))
    if u_norm_pack is None or y_norm_pack is None:
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="输入或输出量级归一化出现非有限值，无法稳定构造一阶辨识问题。",
        )
    u_norm, u_pre, u_rel = u_norm_pack
    y_norm, y_pre, y_rel = y_norm_pack
    y_scale = _safe_physical_scale(y_pre, y_rel)
    gain_scale = _safe_gain_scale(y_pre, y_rel, u_pre, u_rel)
    if y_scale is None or gain_scale is None:
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="输入与输出物理量级比值超出 float64 有限范围，无法表示物理增益或误差尺度。",
        )

    spec_norm = _FitSpec(
        u_base=0.0,
        fixed_y_base=0.0 if y_base_arg is not None else None,
        fit_initial_state=fit_initial_state,
    )

    opt, tau_min_norm, tau_max_norm = _solve_nlls(t_norm, u_norm, y_norm, spec_norm)
    if opt is None:
        return _make_rejection_result(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            reasons=("optimization_failed",),
            diagnostics=("非线性最小二乘优化未收敛，拒绝输出无依据参数。",),
            limitations=limitations,
            extra_flags=("invalid",),
        )

    gain_norm, tau_norm, y_base_norm, y_init_norm = _unpack_params(opt.x, spec_norm)
    tau_min = tau_min_norm * t_scale
    tau_max = tau_max_norm * t_scale
    tau = tau_norm * t_scale
    time_unit = io_validation.session.time_unit
    if tau_norm <= tau_min_norm * 1.01 or tau_norm >= tau_max_norm * 0.99:
        bound_msg = (
            f"估计时间常数 {tau:.4g} {time_unit} 触碰优化搜索边界 "
            f"[{tau_min:.4g}, {tau_max:.4g}] {time_unit}，"
            "当前采样间隔或观测时长不足以唯一辨识一阶动态。"
        )
        return _make_rejection_result(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            reasons=("time_constant_at_bound",),
            diagnostics=(bound_msg,),
            limitations=limitations,
            extra_flags=("insufficient",),
        )

    gain = gain_norm * gain_scale
    y_base = y_base_arg if y_base_arg is not None else (y_ref + y_scale * y_base_norm)
    y_init = y_base if not fit_initial_state else (y_ref + y_scale * y_init_norm)
    offset = y_base - gain * u_base
    physical_params = (gain, tau, y_base, y_init, offset, tau_min, tau_max)
    if not all(math.isfinite(val) for val in physical_params) or (gain_norm != 0.0 and gain == 0.0):
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail=(
                "辨识还原的物理参数（增益/时间常数/偏移）"
                "超出 float64 有限表示范围，已拒绝输出。"
            ),
        )

    y_fit = simulate_first_order_zoh(
        ts,
        u_vals,
        gain=gain,
        time_constant=tau,
        steady_state_offset=offset,
        initial_output=y_init,
        baseline_input=u_base,
        baseline_output=y_base,
    )
    if not np.all(np.isfinite(y_fit)):
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="物理单位前向拟合曲线出现非有限值，已拒绝输出无依据结果。",
        )

    residuals = _readonly_float_array(y_vals - y_fit)
    residuals_norm = residuals / y_scale
    if not np.all(np.isfinite(residuals)) or not np.all(np.isfinite(residuals_norm)):
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="残差计算出现非有限值，已拒绝输出无依据结果。",
        )

    uncertainty, unc_err = _evaluate_uncertainty(
        opt.jac,
        residuals_norm,
        gain=gain,
        tau=tau,
        tau_norm=tau_norm,
        gain_scale=gain_scale,
        t_scale=t_scale,
        y_scale=y_scale,
    )
    if uncertainty is None or unc_err is not None:
        if unc_err == "numeric_overflow":
            return _make_numeric_overflow_rejection(
                run_id=run_id,
                experiment_name=experiment_name,
                io_validation=io_validation,
                config=reject_config,
                limitations=limitations,
                detail="物理单位参数不确定性或置信区间超出 float64 有限范围，已拒绝输出。",
            )
        return _make_rejection_result(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            reasons=(unc_err or "poor_identifiability",),
            diagnostics=(
                f"参数雅可比矩阵病态或自由度不足（{unc_err}），现有激励无法唯一确定增益与时间常数。",
            ),
            limitations=limitations,
            extra_flags=("insufficient",),
        )

    input_unit = io_validation.actual_input.unit
    output_unit = io_validation.output.unit
    fit_metrics = _compute_fit_metrics(y_vals, y_fit, output_unit)
    if fit_metrics is None:
        return _make_numeric_overflow_rejection(
            run_id=run_id,
            experiment_name=experiment_name,
            io_validation=io_validation,
            config=reject_config,
            limitations=limitations,
            detail="拟合误差指标超出 float64 有限范围，已拒绝输出。",
        )

    resolved_config = _build_config(
        fit_initial_state=fit_initial_state,
        min_input_variation=min_var_arg,
        effective_min_input_variation=effective_min_var,
        baseline_input_arg=u_base_arg,
        resolved_baseline_input=u_base,
        baseline_output_arg=y_base_arg,
        resolved_baseline_output=y_base,
    )
    model = FirstOrderModel(
        gain=gain,
        gain_unit=f"{output_unit}/{input_unit}",
        time_constant=tau,
        time_constant_unit=time_unit,
        baseline_input=u_base,
        baseline_output=y_base,
        steady_state_offset=offset,
        initial_output=y_init,
        input_unit=input_unit,
        output_unit=output_unit,
        time_unit=time_unit,
    )

    dt_min = float(np.min(np.diff(ts)))
    if tau <= tau_min * 1.05 or tau < 0.25 * dt_min:
        diagnostics.append(
            f"估计时间常数 {tau:.4g} {time_unit} 接近或小于最小采样间隔 {dt_min:.4g} {time_unit}，"
            "时间分辨率可能不足。"
        )
    if tau >= tau_max * 0.95 or tau > 2.0 * t_scale:
        diagnostics.append(
            f"估计时间常数 {tau:.4g} {time_unit} 远大于观测时长 {t_scale:.4g} {time_unit}，"
            "增益与时间常数外推不确定性较高。"
        )
    if io_validation.loop_mode == "closed_loop":
        limitations.append(
            "当前数据来自闭环工况下的实际输入与测量输出；须确保反馈噪声与输入相关性不会引入闭环偏差。"
        )
    limitations.append(UNVALIDATED_LIMITATION)

    assumptions = (
        "对象在当前工况附近满足一阶线性定常动态方程 τ·d(y - y0)/dt + (y - y0) = K·(u - u0)。",
        "相邻采样点间假设实际输入按零阶保持（ZOH）分段恒定，精确离散递推支持非均匀采样间隔。",
        "参数不确定性基于无量纲化高斯-牛顿雅可比近似协方差，仅反映当前拟合区间内残差统计而非结构误差。",
    )
    return FirstOrderIdentificationResult(
        identification_id=f"id1-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=FIRST_ORDER_METHOD,
        algorithm_version=FIRST_ORDER_ALGORITHM_VERSION,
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
        input_channel_id=io_validation.actual_input.channel_id,
        output_channel_id=io_validation.output.channel_id,
        input_unit=input_unit,
        output_unit=output_unit,
        time_unit=time_unit,
        config=resolved_config,
        status="unvalidated",
        identifiable=True,
        ready_for_tuning=False,
        rejection_reasons=(),
        model=model,
        fit_metrics=fit_metrics,
        uncertainty=uncertainty,
        timestamps=ts,
        measured_input=u_vals,
        measured_output=y_vals,
        fitted_output=y_fit,
        residuals=residuals,
        input_snapshot=io_validation.actual_input,
        output_snapshot=io_validation.output,
        alignment=io_validation.alignment,
        missing_intervals=io_validation.missing_intervals,
        quality_flags=io_validation.quality_flags,
        assumptions=assumptions,
        diagnostics=tuple(diagnostics),
        limitations=tuple(limitations),
        created_at=_utc_now_iso(),
        window_time_range=io_validation.window_time_range,
    )
