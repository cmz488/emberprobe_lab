"""离散并联 PID 基线闭环仿真、T06 验证门禁与独立指标复算（Issue #8 / v0.1 T07）。"""

from __future__ import annotations

import math
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import numpy as np

from emberlab.damping import DampingEstimationResult
from emberlab.data import QualityFlag
from emberlab.identification import (
    FirstOrderIdentificationResult,
    FirstOrderModel,
    ModelStatus,
)
from emberlab.model_validation import (
    DynamicThresholdSource,
    IdentifiableResult,
    ModelKind,
    ModelValidationResult,
    ThresholdCheck,
    ValidationMetrics,
    ValidationThresholds,
)
from emberlab.window import merge_quality_flags

PID_BASELINE_METHOD = "discrete_parallel_pid_baseline"
PID_ALGORITHM_VERSION = "0.1.0"
MAX_SIMULATION_STEPS = 200_000
SIMULATION_OVERFLOW_LIMIT = 1e150
HALF_FLOAT64_MAX = 0.5 * sys.float_info.max
GRID_REL_TOL = 1e-9
EVIDENCE_REL_TOL = 1e-9
BLOCKING_VALIDATION_QUALITY_FLAGS = frozenset(
    {"invalid", "discontinuous", "insufficient", "stale"}
)
VALID_INITIAL_OUTPUT_MODES = frozenset({"first_sample", "model_steady_state", "explicit"})

EvidenceLevel = Literal["control_simulation"]
PIDForm = Literal["parallel"]
FeedbackDirection = Literal["direct", "reverse"]
IntegratorMethod = Literal["backward_euler", "forward_euler", "trapezoidal"]
DerivativeSource = Literal["measurement", "error"]
AntiWindupMethod = Literal["conditional_integration", "back_calculation", "integrator_clamp"]
GridAlignmentMode = Literal["strict", "floor"]
IAEMethod = Literal["trapezoidal", "left_rectangle"]
SimulationStatus = Literal["completed", "unstable", "blocked"]
StabilityStatus = Literal["settled", "unsettled", "unstable", "not_evaluated"]
SettlingStatusReason = Literal[
    "settled",
    "never_entered_band",
    "exited_band_before_end",
    "entered_only_at_final_sample",
    "zero_step_amplitude",
]
SaturationBound = Literal["upper", "lower"]
PrevErrorSource = Literal["explicit", "initial_error_bumpless"]
PrevMeasurementSource = Literal["explicit", "initial_output_bumpless"]
ModelGateInput = ModelValidationResult | IdentifiableResult

VALID_DIRECTIONS = frozenset({"direct", "reverse"})
VALID_INTEGRATOR_METHODS = frozenset({"backward_euler", "forward_euler", "trapezoidal"})
VALID_DERIVATIVE_SOURCES = frozenset({"measurement", "error"})
VALID_ANTI_WINDUP = frozenset({"conditional_integration", "back_calculation", "integrator_clamp"})
VALID_GRID_ALIGNMENTS = frozenset({"strict", "floor"})
VALID_IAE_METHODS = frozenset({"trapezoidal", "left_rectangle"})


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _immutable_array(data: object, dtype: object) -> np.ndarray:
    """构造与入参解耦且底层 bytes 缓冲不可恢复写权限的只读 NumPy 数组。"""
    copied = np.array(data, dtype=dtype, copy=True)
    raw_bytes = copied.tobytes()
    return np.frombuffer(raw_bytes, dtype=copied.dtype).reshape(copied.shape)


def _immutable_float_array(data: object) -> np.ndarray:
    """构造独立不可写 float64 数组。"""
    return _immutable_array(data, np.float64)


def _immutable_bool_array(data: object) -> np.ndarray:
    """构造独立不可写 bool 数组。"""
    return _immutable_array(data, np.bool_)


def _json_float_list(arr: np.ndarray | None) -> list[float | None] | None:
    """将只读浮点数组转为严格 JSON 兼容列表，非有限值映射为 None。"""
    if arr is None:
        return None
    result: list[float | None] = []
    for item in arr.tolist():
        val = float(item)
        result.append(val if math.isfinite(val) else None)
    return result


def _json_bool_list(arr: np.ndarray | None) -> list[bool] | None:
    """将只读布尔数组转为严格 JSON 兼容布尔列表。"""
    if arr is None:
        return None
    return [bool(item) for item in arr.tolist()]


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复字符串。"""
    if value not in items:
        items.append(value)


def _validate_finite_float(value: object, name: str) -> float:
    """校验参数为非布尔有限浮点数，拦截超大整数溢出。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 超出有限浮点范围：{value}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} 必须为有限数值：{value}")
    return numeric


def _validate_optional_finite_float(value: object | None, name: str) -> float | None:
    """校验可选数值参数为有限浮点数。"""
    if value is None:
        return None
    return _validate_finite_float(value, name)


def _validate_non_empty_str(value: object, name: str) -> str:
    """校验非空字符串并去除首尾空白。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须为非空字符串")
    return value.strip()


def _validate_optional_unit(value: object | None, name: str) -> str | None:
    """校验可选单位字符串。"""
    if value is None:
        return None
    return _validate_non_empty_str(value, name)


def _normalize_unit_text(unit: str) -> str:
    """移除单位表达式中的空白以便比对。"""
    return "".join(unit.split())


def _canonical_kp_unit(input_unit: str, output_unit: str) -> str:
    """生成比例增益标准单位 U/Y。"""
    return f"{input_unit}/{output_unit}"


def _canonical_ki_unit(input_unit: str, output_unit: str, time_unit: str) -> str:
    """生成积分增益标准单位 U/(Y*T)。"""
    return f"{input_unit}/({output_unit}*{time_unit})"


def _canonical_kd_unit(input_unit: str, output_unit: str, time_unit: str) -> str:
    """生成微分增益标准单位 (U*T)/Y。"""
    return f"({input_unit}*{time_unit})/{output_unit}"


def _to_finite_float_vector(values: Sequence[float] | np.ndarray, name: str) -> np.ndarray:
    """将一维数值序列安全转换为有限 float64 数组。"""
    try:
        arr = np.asarray(values, dtype=np.float64)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须全部为有限数值：{exc}") from exc
    if arr.ndim != 1:
        raise ValueError(f"{name} 必须为一维序列")
    if arr.size < 2:
        raise ValueError(f"{name} 长度至少为 2")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} 必须全部为有限数值")
    return arr


def _clip_scalar(val: float, lo: float | None, hi: float | None) -> float:
    """按可选上下界截断标量值。"""
    if lo is not None and val < lo:
        return lo
    if hi is not None and val > hi:
        return hi
    return val


@dataclass(frozen=True)
class PIDLimits:
    """控制器输出饱和上下限与积分器限幅配置。"""

    u_min: float | None = None
    u_max: float | None = None
    integrator_min: float | None = None
    integrator_max: float | None = None
    unit: str | None = None

    def __post_init__(self) -> None:
        """校验控制量与积分器上下限严格有序且有限。"""
        u_min = _validate_optional_finite_float(self.u_min, "u_min")
        u_max = _validate_optional_finite_float(self.u_max, "u_max")
        if u_min is not None and u_max is not None and u_max <= u_min:
            raise ValueError(f"u_max 必须严格大于 u_min：u_min={u_min}, u_max={u_max}")

        i_min = _validate_optional_finite_float(self.integrator_min, "integrator_min")
        i_max = _validate_optional_finite_float(self.integrator_max, "integrator_max")
        if i_min is not None and i_max is not None and i_max <= i_min:
            raise ValueError(
                f"integrator_max 必须严格大于 integrator_min："
                f"integrator_min={i_min}, integrator_max={i_max}"
            )

        unit = _validate_optional_unit(self.unit, "limits.unit")
        object.__setattr__(self, "u_min", u_min)
        object.__setattr__(self, "u_max", u_max)
        object.__setattr__(self, "integrator_min", i_min)
        object.__setattr__(self, "integrator_max", i_max)
        object.__setattr__(self, "unit", unit)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的限幅配置字典。"""
        return {
            "u_min": self.u_min,
            "u_max": self.u_max,
            "integrator_min": self.integrator_min,
            "integrator_max": self.integrator_max,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class PIDControllerDefinition:
    """显式声明的离散并联 PID 控制器定义、方向、单位、滤波、饱和与抗积分饱和约定。"""

    kp: float
    ki: float
    kd: float
    sample_time: float
    time_unit: str
    input_unit: str
    output_unit: str
    direction: FeedbackDirection = "direct"
    form: PIDForm = "parallel"
    integrator_method: IntegratorMethod = "backward_euler"
    derivative_source: DerivativeSource = "measurement"
    derivative_filter_tau: float = 0.0
    limits: PIDLimits = field(default_factory=PIDLimits)
    anti_windup: AntiWindupMethod = "conditional_integration"
    back_calculation_gain: float | None = None
    kp_unit: str | None = None
    ki_unit: str | None = None
    kd_unit: str | None = None

    def __post_init__(self) -> None:
        """校验离散并联形式、增益非负、单位自洽与抗积分饱和配置。"""
        if self.form != "parallel":
            raise ValueError(
                f"首版仅支持离散并联形式 form='parallel'，拒绝混用其他增益定义：{self.form}"
            )
        if self.direction not in VALID_DIRECTIONS:
            raise ValueError(f"direction 必须为 'direct' 或 'reverse'：{self.direction}")
        if self.integrator_method not in VALID_INTEGRATOR_METHODS:
            raise ValueError(f"不支持的 integrator_method：{self.integrator_method}")
        if self.derivative_source not in VALID_DERIVATIVE_SOURCES:
            raise ValueError(f"不支持的 derivative_source：{self.derivative_source}")
        if self.anti_windup not in VALID_ANTI_WINDUP:
            raise ValueError(f"不支持的 anti_windup：{self.anti_windup}")
        if not isinstance(self.limits, PIDLimits):
            raise ValueError("limits 必须为 PIDLimits 实例")

        kp = _validate_finite_float(self.kp, "kp")
        ki = _validate_finite_float(self.ki, "ki")
        kd = _validate_finite_float(self.kd, "kd")
        if kp < 0.0 or ki < 0.0 or kd < 0.0:
            raise ValueError(
                f"离散并联 PID 增益须为非负数（反馈方向由 direction 单独声明）："
                f"kp={kp}, ki={ki}, kd={kd}"
            )

        ts = _validate_finite_float(self.sample_time, "sample_time")
        if ts <= 0.0:
            raise ValueError(f"sample_time 必须为正数：{ts}")
        tau_f = _validate_finite_float(self.derivative_filter_tau, "derivative_filter_tau")
        if tau_f < 0.0:
            raise ValueError(f"derivative_filter_tau 不能为负数：{tau_f}")

        time_unit = _validate_non_empty_str(self.time_unit, "time_unit")
        input_unit = _validate_non_empty_str(self.input_unit, "input_unit")
        output_unit = _validate_non_empty_str(self.output_unit, "output_unit")

        if self.limits.unit is not None and self.limits.unit != input_unit:
            raise ValueError(
                f"limits.unit ({self.limits.unit}) 与控制量单位 input_unit ({input_unit}) 不一致"
            )

        kb = _validate_optional_finite_float(self.back_calculation_gain, "back_calculation_gain")
        if self.anti_windup == "back_calculation":
            if kb is None or kb <= 0.0:
                raise ValueError(
                    "anti_windup='back_calculation' 时必须提供正数 back_calculation_gain"
                )
            if kb * ts > 1.0 + 1e-12:
                raise ValueError(
                    f"反算增益需满足 back_calculation_gain * sample_time <= 1.0："
                    f"kb*Ts={kb * ts:.6g}"
                )
        elif kb is not None:
            raise ValueError(
                "仅当 anti_windup='back_calculation' 时允许设置 back_calculation_gain"
            )

        has_u_sat = self.limits.u_min is not None or self.limits.u_max is not None
        if (
            self.anti_windup == "integrator_clamp"
            and has_u_sat
            and ki > 0.0
            and (self.limits.integrator_min is None or self.limits.integrator_max is None)
        ):
            raise ValueError(
                "存在控制量饱和且 ki > 0 时，anti_windup='integrator_clamp' 必须同时设置 "
                "limits.integrator_min 与 limits.integrator_max，禁止无界积分饱和"
            )

        exp_kp_unit = _canonical_kp_unit(input_unit, output_unit)
        exp_ki_unit = _canonical_ki_unit(input_unit, output_unit, time_unit)
        exp_kd_unit = _canonical_kd_unit(input_unit, output_unit, time_unit)

        self._check_gain_unit(self.kp_unit, exp_kp_unit, "kp_unit")
        self._check_gain_unit(self.ki_unit, exp_ki_unit, "ki_unit")
        self._check_gain_unit(self.kd_unit, exp_kd_unit, "kd_unit")

        object.__setattr__(self, "kp", kp)
        object.__setattr__(self, "ki", ki)
        object.__setattr__(self, "kd", kd)
        object.__setattr__(self, "sample_time", ts)
        object.__setattr__(self, "derivative_filter_tau", tau_f)
        object.__setattr__(self, "time_unit", time_unit)
        object.__setattr__(self, "input_unit", input_unit)
        object.__setattr__(self, "output_unit", output_unit)
        object.__setattr__(self, "back_calculation_gain", kb)
        object.__setattr__(self, "kp_unit", exp_kp_unit)
        object.__setattr__(self, "ki_unit", exp_ki_unit)
        object.__setattr__(self, "kd_unit", exp_kd_unit)

    @staticmethod
    def _check_gain_unit(provided: str | None, expected: str, field_name: str) -> None:
        """核验显式传入的增益单位与物理量纲一致。"""
        if provided is None:
            return
        cleaned = _validate_non_empty_str(provided, field_name)
        if _normalize_unit_text(cleaned) != _normalize_unit_text(expected):
            raise ValueError(
                f"{field_name} ({cleaned}) 与声明量纲推导单位 ({expected}) 不一致"
            )

    @property
    def error_sign(self) -> Literal[1, -1]:
        """返回误差方向符号：direct=+1（适配 K>0），reverse=-1（适配 K<0）。"""
        return 1 if self.direction == "direct" else -1

    @property
    def derivative_filter_alpha(self) -> float:
        """返回一阶低通微分滤波器离散系数 alpha = Ts / (tau_f + Ts)。"""
        return self.sample_time / (self.derivative_filter_tau + self.sample_time)

    def to_dict(self) -> dict[str, object]:
        """转换为完整可复算的控制器定义字典。"""
        sign_str = "+" if self.error_sign > 0 else "-"
        v_expr = "-error_sign * y[k]" if self.derivative_source == "measurement" else "e[k]"
        if self.integrator_method == "forward_euler":
            i_formula = "I_used[k] = I[k]; delta_I[k] = Ki * Ts * e[k]"
        elif self.integrator_method == "backward_euler":
            i_formula = "delta_I[k] = Ki * Ts * e[k]; I_cand[k] = clip(I[k-1] + delta_I[k])"
        else:
            i_formula = (
                "delta_I[k] = 0.5 * Ki * Ts * (e[k] + e[k-1]); "
                "I_cand[k] = clip(I[k-1] + delta_I[k])"
            )
        if self.anti_windup == "conditional_integration":
            aw_formula = "freeze integrator increment when saturated in same sign as delta_I[k]"
        elif self.anti_windup == "back_calculation":
            aw_formula = "I_next = clip(I_cand + Kb * Ts * (u_applied[k] - u_cmd[k]))"
        else:
            aw_formula = "I_next = clip(I_prev + delta_I[k], integrator_min, integrator_max)"

        return {
            "form": self.form,
            "kp": self.kp,
            "ki": self.ki,
            "kd": self.kd,
            "kp_unit": self.kp_unit,
            "ki_unit": self.ki_unit,
            "kd_unit": self.kd_unit,
            "sample_time": self.sample_time,
            "time_unit": self.time_unit,
            "input_unit": self.input_unit,
            "output_unit": self.output_unit,
            "direction": self.direction,
            "error_sign": self.error_sign,
            "error_formula": f"e[k] = {sign_str}(r[k] - y[k])",
            "control_law_formula": (
                "u_cmd[k] = u_bias + P[k] + I_used_or_cand[k] + D[k]; "
                "u_applied[k] = clip(u_cmd[k], u_min, u_max)"
            ),
            "integrator_method": self.integrator_method,
            "integrator_formula": i_formula,
            "derivative_source": self.derivative_source,
            "derivative_filter_tau": self.derivative_filter_tau,
            "derivative_filter_alpha": self.derivative_filter_alpha,
            "derivative_formula": (
                f"D[k] = (1 - alpha) * D[k-1] + alpha * Kd * (v[k] - v[k-1]) / Ts, "
                f"v[k] = {v_expr}"
            ),
            "anti_windup": self.anti_windup,
            "anti_windup_formula": aw_formula,
            "back_calculation_gain": self.back_calculation_gain,
            "limits": self.limits.to_dict(),
        }


@dataclass(frozen=True)
class PIDInitialState:
    """闭环仿真请求初态，全部初始条件显式声明并进入结果。"""

    initial_output: float
    control_bias: float = 0.0
    initial_integrator: float = 0.0
    previous_error: float | None = None
    previous_measurement: float | None = None
    initial_derivative_filter_state: float = 0.0
    output_unit: str | None = None
    input_unit: str | None = None

    def __post_init__(self) -> None:
        """校验初态各数值字段均为有限非布尔浮点数。"""
        y0 = _validate_finite_float(self.initial_output, "initial_output")
        u_bias = _validate_finite_float(self.control_bias, "control_bias")
        i_init = _validate_finite_float(self.initial_integrator, "initial_integrator")
        prev_e = _validate_optional_finite_float(self.previous_error, "previous_error")
        prev_y = _validate_optional_finite_float(self.previous_measurement, "previous_measurement")
        d_init = _validate_finite_float(
            self.initial_derivative_filter_state, "initial_derivative_filter_state"
        )
        out_unit = _validate_optional_unit(self.output_unit, "initial_state.output_unit")
        in_unit = _validate_optional_unit(self.input_unit, "initial_state.input_unit")

        object.__setattr__(self, "initial_output", y0)
        object.__setattr__(self, "control_bias", u_bias)
        object.__setattr__(self, "initial_integrator", i_init)
        object.__setattr__(self, "previous_error", prev_e)
        object.__setattr__(self, "previous_measurement", prev_y)
        object.__setattr__(self, "initial_derivative_filter_state", d_init)
        object.__setattr__(self, "output_unit", out_unit)
        object.__setattr__(self, "input_unit", in_unit)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的请求初态字典。"""
        return {
            "initial_output": self.initial_output,
            "control_bias": self.control_bias,
            "initial_integrator": self.initial_integrator,
            "previous_error": self.previous_error,
            "previous_measurement": self.previous_measurement,
            "initial_derivative_filter_state": self.initial_derivative_filter_state,
            "output_unit": self.output_unit,
            "input_unit": self.input_unit,
        }


@dataclass(frozen=True)
class ResolvedPIDInitialState:
    """仿真实际采用并解析完备的初始条件快照（含首步控制器输出与来源标注）。"""

    initial_output: float
    initial_setpoint: float
    initial_error: float
    control_bias: float
    initial_integrator: float
    previous_error: float
    previous_error_source: PrevErrorSource
    previous_measurement: float
    previous_measurement_source: PrevMeasurementSource
    initial_derivative_filter_state: float
    initial_command_output: float | None
    initial_control_output: float | None
    output_unit: str
    input_unit: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的已解析初态字典。"""
        return {
            "initial_output": self.initial_output,
            "initial_setpoint": self.initial_setpoint,
            "initial_error": self.initial_error,
            "control_bias": self.control_bias,
            "initial_integrator": self.initial_integrator,
            "previous_error": self.previous_error,
            "previous_error_source": self.previous_error_source,
            "previous_measurement": self.previous_measurement,
            "previous_measurement_source": self.previous_measurement_source,
            "initial_derivative_filter_state": self.initial_derivative_filter_state,
            "initial_command_output": self.initial_command_output,
            "initial_control_output": self.initial_control_output,
            "output_unit": self.output_unit,
            "input_unit": self.input_unit,
        }


@dataclass(frozen=True)
class PIDScenario:
    """设定值阶跃仿真场景配置与网格对齐策略。"""

    setpoint_initial: float
    setpoint_target: float
    duration: float
    setpoint_unit: str
    time_unit: str
    start_time: float = 0.0
    step_time: float = 0.0
    grid_alignment: GridAlignmentMode = "strict"
    name: str = "step_response"

    def __post_init__(self) -> None:
        """校验阶跃设定值、时长、时间坐标与网格对齐模式。"""
        sp_init = _validate_finite_float(self.setpoint_initial, "setpoint_initial")
        sp_target = _validate_finite_float(self.setpoint_target, "setpoint_target")
        duration = _validate_finite_float(self.duration, "duration")
        if duration <= 0.0:
            raise ValueError(f"duration 必须为正数：{duration}")
        start_time = _validate_finite_float(self.start_time, "start_time")
        step_time = _validate_finite_float(self.step_time, "step_time")
        if step_time < start_time or step_time >= start_time + duration:
            raise ValueError(
                f"step_time ({step_time}) 必须落在 [start_time, start_time + duration) "
                f"= [{start_time}, {start_time + duration}) 内"
            )
        if self.grid_alignment not in VALID_GRID_ALIGNMENTS:
            raise ValueError(f"grid_alignment 必须为 'strict' 或 'floor'：{self.grid_alignment}")

        sp_unit = _validate_non_empty_str(self.setpoint_unit, "setpoint_unit")
        t_unit = _validate_non_empty_str(self.time_unit, "time_unit")
        name = _validate_non_empty_str(self.name, "scenario.name")

        object.__setattr__(self, "setpoint_initial", sp_init)
        object.__setattr__(self, "setpoint_target", sp_target)
        object.__setattr__(self, "duration", duration)
        object.__setattr__(self, "start_time", start_time)
        object.__setattr__(self, "step_time", step_time)
        object.__setattr__(self, "setpoint_unit", sp_unit)
        object.__setattr__(self, "time_unit", t_unit)
        object.__setattr__(self, "name", name)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的仿真场景字典。"""
        return {
            "name": self.name,
            "setpoint_initial": self.setpoint_initial,
            "setpoint_target": self.setpoint_target,
            "start_time": self.start_time,
            "step_time": self.step_time,
            "duration": self.duration,
            "setpoint_unit": self.setpoint_unit,
            "time_unit": self.time_unit,
            "grid_alignment": self.grid_alignment,
        }


@dataclass(frozen=True)
class MetricEvaluationConfig:
    """独立指标核算口径配置（误差带、稳态误差窗口、IAE 积分规则与最小保持点数）。"""

    settling_band_fraction: float = 0.02
    settling_band_absolute: float | None = None
    steady_state_window_fraction: float = 0.1
    steady_state_window_samples: int | None = None
    iae_method: IAEMethod = "trapezoidal"
    min_settling_hold_samples: int = 2

    def __post_init__(self) -> None:
        """校验各项指标评价参数范围。"""
        band_frac = _validate_finite_float(self.settling_band_fraction, "settling_band_fraction")
        if band_frac <= 0.0 or band_frac >= 1.0:
            raise ValueError(f"settling_band_fraction 必须在 (0, 1) 内：{band_frac}")
        band_abs = _validate_optional_finite_float(
            self.settling_band_absolute, "settling_band_absolute"
        )
        if band_abs is not None and band_abs <= 0.0:
            raise ValueError(f"settling_band_absolute 必须为正数：{band_abs}")

        ss_frac = _validate_finite_float(
            self.steady_state_window_fraction, "steady_state_window_fraction"
        )
        if ss_frac <= 0.0 or ss_frac > 1.0:
            raise ValueError(f"steady_state_window_fraction 必须在 (0, 1] 内：{ss_frac}")

        ss_samples = self.steady_state_window_samples
        if ss_samples is not None:
            if isinstance(ss_samples, bool) or not isinstance(ss_samples, int) or ss_samples < 1:
                raise ValueError(f"steady_state_window_samples 必须为正整数：{ss_samples}")

        if self.iae_method not in VALID_IAE_METHODS:
            raise ValueError(f"不支持的 iae_method：{self.iae_method}")

        hold = self.min_settling_hold_samples
        if isinstance(hold, bool) or not isinstance(hold, int) or hold < 2:
            raise ValueError(f"min_settling_hold_samples 必须为 >= 2 的整数：{hold}")

        object.__setattr__(self, "settling_band_fraction", band_frac)
        object.__setattr__(self, "settling_band_absolute", band_abs)
        object.__setattr__(self, "steady_state_window_fraction", ss_frac)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的评价配置字典。"""
        return {
            "settling_band_fraction": self.settling_band_fraction,
            "settling_band_absolute": self.settling_band_absolute,
            "steady_state_window_fraction": self.steady_state_window_fraction,
            "steady_state_window_samples": self.steady_state_window_samples,
            "iae_method": self.iae_method,
            "min_settling_hold_samples": self.min_settling_hold_samples,
        }


@dataclass(frozen=True)
class SaturationEvent:
    """单段连续控制量饱和事件记录。"""

    bound: SaturationBound
    start_index: int
    end_index: int
    start_time: float
    end_time: float
    sample_count: int
    peak_command: float
    applied_limit: float

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的饱和事件字典。"""
        return {
            "bound": self.bound,
            "start_index": self.start_index,
            "end_index": self.end_index,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "sample_count": self.sample_count,
            "peak_command": self.peak_command,
            "applied_limit": self.applied_limit,
        }


@dataclass(frozen=True)
class SaturationSummary:
    """整段仿真的控制量饱和统计与抗积分饱和介入次数。"""

    any_saturated: bool
    saturated_sample_count: int
    upper_saturated_count: int
    lower_saturated_count: int
    total_sample_count: int
    saturation_fraction: float
    saturated_duration: float
    max_excess_over_limit: float
    anti_windup_active_count: int
    u_min: float | None
    u_max: float | None
    unit: str
    time_unit: str
    events: tuple[SaturationEvent, ...]

    def __post_init__(self) -> None:
        """将事件序列规整为不可变元组。"""
        object.__setattr__(self, "events", tuple(self.events))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的饱和摘要字典。"""
        return {
            "any_saturated": self.any_saturated,
            "saturated_sample_count": self.saturated_sample_count,
            "upper_saturated_count": self.upper_saturated_count,
            "lower_saturated_count": self.lower_saturated_count,
            "total_sample_count": self.total_sample_count,
            "saturation_fraction": self.saturation_fraction,
            "saturated_duration": self.saturated_duration,
            "max_excess_over_limit": self.max_excess_over_limit,
            "anti_windup_active_count": self.anti_windup_active_count,
            "u_min": self.u_min,
            "u_max": self.u_max,
            "unit": self.unit,
            "time_unit": self.time_unit,
            "events": [ev.to_dict() for ev in self.events],
        }


@dataclass(frozen=True)
class PIDMetrics:
    """可独立复算的闭环五项核心评价指标表（超调、调节时间、稳态误差、IAE、控制量峰值）。"""

    overshoot_percent: float | None
    overshoot_percent_unit: str
    overshoot_absolute: float
    overshoot_absolute_unit: str
    overshoot_reference_amplitude: float
    settled: bool
    settling_time: float | None
    settling_timestamp: float | None
    settling_band_fraction: float | None
    settling_band_half_width: float
    settling_status_reason: SettlingStatusReason
    ever_entered_settling_band: bool
    exited_settling_band_after_entry: bool
    steady_state_error: float
    abs_steady_state_error: float
    final_tracking_error: float
    steady_state_window_sample_count: int
    steady_state_window_time_range: tuple[float, float]
    iae: float
    iae_unit: str
    iae_method: IAEMethod
    peak_applied_control: float
    peak_command_control: float
    max_applied_control: float
    min_applied_control: float
    max_command_control: float
    min_command_control: float
    output_unit: str
    control_unit: str
    time_unit: str
    evaluation_time_range: tuple[float, float]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的指标表字典。"""
        return {
            "overshoot_percent": self.overshoot_percent,
            "overshoot_percent_unit": self.overshoot_percent_unit,
            "overshoot_absolute": self.overshoot_absolute,
            "overshoot_absolute_unit": self.overshoot_absolute_unit,
            "overshoot_reference_amplitude": self.overshoot_reference_amplitude,
            "settled": self.settled,
            "settling_time": self.settling_time,
            "settling_timestamp": self.settling_timestamp,
            "settling_band_fraction": self.settling_band_fraction,
            "settling_band_half_width": self.settling_band_half_width,
            "settling_status_reason": self.settling_status_reason,
            "ever_entered_settling_band": self.ever_entered_settling_band,
            "exited_settling_band_after_entry": self.exited_settling_band_after_entry,
            "steady_state_error": self.steady_state_error,
            "abs_steady_state_error": self.abs_steady_state_error,
            "final_tracking_error": self.final_tracking_error,
            "steady_state_window_sample_count": self.steady_state_window_sample_count,
            "steady_state_window_time_range": list(self.steady_state_window_time_range),
            "iae": self.iae,
            "iae_unit": self.iae_unit,
            "iae_method": self.iae_method,
            "peak_applied_control": self.peak_applied_control,
            "peak_command_control": self.peak_command_control,
            "max_applied_control": self.max_applied_control,
            "min_applied_control": self.min_applied_control,
            "max_command_control": self.max_command_control,
            "min_command_control": self.min_command_control,
            "output_unit": self.output_unit,
            "control_unit": self.control_unit,
            "time_unit": self.time_unit,
            "evaluation_time_range": list(self.evaluation_time_range),
        }


@dataclass(frozen=True)
class PIDSimulationResult:
    """PID 基线闭环仿真结果，包含完整模型/控制器溯源、只读轨迹、饱和记录与评价表。"""

    simulation_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    evidence_level: EvidenceLevel
    hardware_written: bool
    model_validation_id: str | None
    identification_id: str
    fit_run_id: str
    validation_run_id: str | None
    model_status: ModelStatus
    model_kind: ModelKind
    model_ready_for_tuning: bool
    model: FirstOrderModel | None
    controller: PIDControllerDefinition
    scenario: PIDScenario
    initial_state_request: PIDInitialState
    resolved_initial_state: ResolvedPIDInitialState | None
    evaluation_config: MetricEvaluationConfig
    effective_duration: float | None
    step_index: int | None
    effective_step_time: float | None
    sample_count: int
    status: SimulationStatus
    stability_status: StabilityStatus
    settled: bool
    rejection_reasons: tuple[str, ...]
    metrics: PIDMetrics | None
    saturation: SaturationSummary | None
    timestamps: np.ndarray | None
    setpoint: np.ndarray | None
    predicted_output: np.ndarray | None
    error: np.ndarray | None
    proportional_term: np.ndarray | None
    integral_term: np.ndarray | None
    derivative_term: np.ndarray | None
    command_output: np.ndarray | None
    control_output: np.ndarray | None
    saturated: np.ndarray | None
    saturated_high: np.ndarray | None
    saturated_low: np.ndarray | None
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    remediation_suggestions: tuple[str, ...]
    created_at: str

    def __post_init__(self) -> None:
        """规整所有序列字段为不可变元组。"""
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "remediation_suggestions", tuple(self.remediation_suggestions))

    def recompute_metrics(self, config: MetricEvaluationConfig | None = None) -> PIDMetrics:
        """从本结果保留的只读轨迹独立复算全部五项指标。"""
        if self.status != "completed":
            raise ValueError(f"仿真状态为 '{self.status}'，无法复算完整闭环指标")
        assert self.timestamps is not None
        assert self.setpoint is not None
        assert self.predicted_output is not None
        assert self.control_output is not None
        assert self.command_output is not None
        assert self.step_index is not None
        return evaluate_pid_response(
            timestamps=self.timestamps,
            setpoint=self.setpoint,
            predicted_output=self.predicted_output,
            control_output=self.control_output,
            command_output=self.command_output,
            step_index=self.step_index,
            output_unit=self.controller.output_unit,
            control_unit=self.controller.input_unit,
            time_unit=self.controller.time_unit,
            config=config or self.evaluation_config,
        )

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、严格 JSON 兼容的完整可复核字典。"""
        return {
            "simulation_id": self.simulation_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "evidence_level": self.evidence_level,
            "hardware_written": self.hardware_written,
            "model_validation_id": self.model_validation_id,
            "identification_id": self.identification_id,
            "fit_run_id": self.fit_run_id,
            "validation_run_id": self.validation_run_id,
            "model_status": self.model_status,
            "model_kind": self.model_kind,
            "model_ready_for_tuning": self.model_ready_for_tuning,
            "model": self.model.to_dict() if self.model is not None else None,
            "controller": self.controller.to_dict(),
            "scenario": self.scenario.to_dict(),
            "initial_state_request": self.initial_state_request.to_dict(),
            "resolved_initial_state": (
                self.resolved_initial_state.to_dict()
                if self.resolved_initial_state is not None
                else None
            ),
            "evaluation_config": self.evaluation_config.to_dict(),
            "effective_duration": self.effective_duration,
            "step_index": self.step_index,
            "effective_step_time": self.effective_step_time,
            "sample_count": self.sample_count,
            "status": self.status,
            "stability_status": self.stability_status,
            "settled": self.settled,
            "rejection_reasons": list(self.rejection_reasons),
            "metrics": self.metrics.to_dict() if self.metrics is not None else None,
            "saturation": self.saturation.to_dict() if self.saturation is not None else None,
            "timestamps": _json_float_list(self.timestamps),
            "setpoint": _json_float_list(self.setpoint),
            "predicted_output": _json_float_list(self.predicted_output),
            "error": _json_float_list(self.error),
            "proportional_term": _json_float_list(self.proportional_term),
            "integral_term": _json_float_list(self.integral_term),
            "derivative_term": _json_float_list(self.derivative_term),
            "command_output": _json_float_list(self.command_output),
            "control_output": _json_float_list(self.control_output),
            "saturated": _json_bool_list(self.saturated),
            "saturated_high": _json_bool_list(self.saturated_high),
            "saturated_low": _json_bool_list(self.saturated_low),
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "remediation_suggestions": list(self.remediation_suggestions),
            "created_at": self.created_at,
        }


def _evaluate_settling(
    t_post: np.ndarray,
    y_post: np.ndarray,
    r_target: float,
    step_amp: float,
    config: MetricEvaluationConfig,
) -> tuple[bool, float | None, float | None, float | None, float, SettlingStatusReason, bool, bool]:
    """按严格保持至末点语义核算调节时间与未稳定原因，绝不用仿真结束时间替代调节时间。"""
    if config.settling_band_absolute is not None:
        band_frac: float | None = None
        half_width = config.settling_band_absolute
    elif step_amp > 0.0:
        band_frac = config.settling_band_fraction
        half_width = band_frac * step_amp
    else:
        return (
            False,
            None,
            None,
            config.settling_band_fraction,
            0.0,
            "zero_step_amplitude",
            False,
            False,
        )

    in_band = np.abs(y_post - r_target) <= half_width
    ever_entered = bool(np.any(in_band))
    if not ever_entered:
        return (False, None, None, band_frac, half_width, "never_entered_band", False, False)

    first_in = int(np.argmax(in_band))
    exited_after = bool(np.any(~in_band[first_in + 1 :]))
    if not bool(in_band[-1]):
        return (
            False,
            None,
            None,
            band_frac,
            half_width,
            "exited_band_before_end",
            True,
            True,
        )

    out_indices = np.flatnonzero(~in_band)
    settle_rel = 0 if out_indices.size == 0 else int(out_indices[-1]) + 1
    hold_samples = int(y_post.size) - settle_rel
    if hold_samples < config.min_settling_hold_samples:
        return (
            False,
            None,
            None,
            band_frac,
            half_width,
            "entered_only_at_final_sample",
            True,
            exited_after,
        )

    settling_ts = float(t_post[settle_rel])
    settling_elapsed = float(settling_ts - t_post[0])
    return (
        True,
        settling_elapsed,
        settling_ts,
        band_frac,
        half_width,
        "settled",
        True,
        exited_after,
    )


def evaluate_pid_response(
    *,
    timestamps: Sequence[float] | np.ndarray,
    setpoint: Sequence[float] | np.ndarray,
    predicted_output: Sequence[float] | np.ndarray,
    control_output: Sequence[float] | np.ndarray,
    command_output: Sequence[float] | np.ndarray | None = None,
    step_index: int = 0,
    output_unit: str,
    control_unit: str,
    time_unit: str,
    config: MetricEvaluationConfig | None = None,
) -> PIDMetrics:
    """从闭环响应轨迹独立复算超调、调节时间、稳态误差、IAE 与控制量峰值。"""
    eval_cfg = config if config is not None else MetricEvaluationConfig()
    if not isinstance(eval_cfg, MetricEvaluationConfig):
        raise ValueError("config 必须为 MetricEvaluationConfig 实例")

    ts = _to_finite_float_vector(timestamps, "timestamps")
    r_arr = _to_finite_float_vector(setpoint, "setpoint")
    y_arr = _to_finite_float_vector(predicted_output, "predicted_output")
    u_app = _to_finite_float_vector(control_output, "control_output")
    u_cmd = (
        u_app
        if command_output is None
        else _to_finite_float_vector(command_output, "command_output")
    )

    n = int(ts.size)
    if not (r_arr.size == n and y_arr.size == n and u_app.size == n and u_cmd.size == n):
        raise ValueError("timestamps、setpoint、predicted_output 与控制量数组必须等长")
    if np.any(np.diff(ts) <= 0.0):
        raise ValueError("timestamps 必须严格单调递增")
    if isinstance(step_index, bool) or not isinstance(step_index, int):
        raise ValueError(f"step_index 必须为整数：{step_index}")
    if step_index < 0 or step_index >= n - 1:
        raise ValueError(f"step_index ({step_index}) 必须落在 [0, {n - 2}] 内")

    out_unit = _validate_non_empty_str(output_unit, "output_unit")
    ctrl_unit = _validate_non_empty_str(control_unit, "control_unit")
    t_unit = _validate_non_empty_str(time_unit, "time_unit")

    t_post = ts[step_index:]
    r_post = r_arr[step_index:]
    y_post = y_arr[step_index:]
    u_app_post = u_app[step_index:]
    u_cmd_post = u_cmd[step_index:]

    r_target = float(r_post[0])
    if not np.allclose(r_post, r_target, rtol=1e-12, atol=1e-12):
        raise ValueError("阶跃后设定值序列 setpoint[step_index:] 必须为常值才能核算阶跃评价指标")
    y_start = float(y_post[0])
    delta_r = r_target - y_start
    step_amp = abs(delta_r)

    if step_amp > 0.0:
        step_sign = 1.0 if delta_r > 0.0 else -1.0
        overshoot_abs = max(0.0, float(np.max(step_sign * (y_post - r_target))))
        overshoot_pct: float | None = 100.0 * overshoot_abs / step_amp
    else:
        overshoot_abs = 0.0
        overshoot_pct = None

    (
        settled,
        settling_time,
        settling_ts,
        band_frac,
        band_half_width,
        settling_reason,
        ever_entered,
        exited_after,
    ) = _evaluate_settling(t_post, y_post, r_target, step_amp, eval_cfg)

    n_post = int(y_post.size)
    if eval_cfg.steady_state_window_samples is not None:
        ss_count = eval_cfg.steady_state_window_samples
        if ss_count > n_post:
            raise ValueError(
                f"steady_state_window_samples ({ss_count}) 不能超过阶跃后样本数 ({n_post})"
            )
    else:
        ss_count = max(1, math.ceil(eval_cfg.steady_state_window_fraction * n_post))

    ss_errors = r_target - y_post[-ss_count:]
    ss_error = float(np.mean(ss_errors))
    final_err = float(r_target - y_post[-1])
    ss_range = (float(t_post[-ss_count]), float(t_post[-1]))

    dt_post = np.diff(t_post)
    abs_err_post = np.abs(r_post - y_post)
    if eval_cfg.iae_method == "trapezoidal":
        iae = float(np.sum(0.5 * (abs_err_post[:-1] + abs_err_post[1:]) * dt_post))
    else:
        iae = float(np.sum(abs_err_post[:-1] * dt_post))

    return PIDMetrics(
        overshoot_percent=overshoot_pct,
        overshoot_percent_unit="%",
        overshoot_absolute=overshoot_abs,
        overshoot_absolute_unit=out_unit,
        overshoot_reference_amplitude=step_amp,
        settled=settled,
        settling_time=settling_time,
        settling_timestamp=settling_ts,
        settling_band_fraction=band_frac,
        settling_band_half_width=band_half_width,
        settling_status_reason=settling_reason,
        ever_entered_settling_band=ever_entered,
        exited_settling_band_after_entry=exited_after,
        steady_state_error=ss_error,
        abs_steady_state_error=abs(ss_error),
        final_tracking_error=final_err,
        steady_state_window_sample_count=ss_count,
        steady_state_window_time_range=ss_range,
        iae=iae,
        iae_unit=f"{out_unit}*{t_unit}",
        iae_method=eval_cfg.iae_method,
        peak_applied_control=float(np.max(np.abs(u_app_post))),
        peak_command_control=float(np.max(np.abs(u_cmd_post))),
        max_applied_control=float(np.max(u_app_post)),
        min_applied_control=float(np.min(u_app_post)),
        max_command_control=float(np.max(u_cmd_post)),
        min_command_control=float(np.min(u_cmd_post)),
        output_unit=out_unit,
        control_unit=ctrl_unit,
        time_unit=t_unit,
        evaluation_time_range=(float(t_post[0]), float(t_post[-1])),
    )


@dataclass(frozen=True)
class _ModelProvenance:
    """统一提取上游模型验证或辨识结果的溯源字段。"""

    model_validation_id: str | None
    identification_id: str
    fit_run_id: str
    validation_run_id: str | None
    model_status: ModelStatus
    model_kind: ModelKind
    model_ready_for_tuning: bool
    model: FirstOrderModel | None
    quality_flags: tuple[QualityFlag, ...]


def _extract_provenance(source_obj: ModelGateInput) -> _ModelProvenance:
    """将输入对象规整为统一门禁溯源结构。"""
    if isinstance(source_obj, ModelValidationResult):
        fo_model = source_obj.model if isinstance(source_obj.model, FirstOrderModel) else None
        return _ModelProvenance(
            model_validation_id=source_obj.validation_id,
            identification_id=source_obj.identification_id,
            fit_run_id=source_obj.fit_run_id,
            validation_run_id=source_obj.run_id,
            model_status=source_obj.status,
            model_kind=source_obj.model_kind,
            model_ready_for_tuning=source_obj.ready_for_tuning,
            model=fo_model,
            quality_flags=source_obj.quality_flags,
        )
    if isinstance(source_obj, FirstOrderIdentificationResult):
        return _ModelProvenance(
            model_validation_id=None,
            identification_id=source_obj.identification_id,
            fit_run_id=source_obj.run_id,
            validation_run_id=None,
            model_status=source_obj.status,
            model_kind="first_order_io",
            model_ready_for_tuning=False,
            model=source_obj.model,
            quality_flags=source_obj.quality_flags,
        )
    if isinstance(source_obj, DampingEstimationResult):
        return _ModelProvenance(
            model_validation_id=None,
            identification_id=source_obj.estimation_id,
            fit_run_id=source_obj.run_id,
            validation_run_id=None,
            model_status=source_obj.status,
            model_kind="free_decay_damping",
            model_ready_for_tuning=False,
            model=None,
            quality_flags=source_obj.quality_flags,
        )
    raise ValueError(
        "model_validation 必须为 ModelValidationResult（或待门禁拦截的辨识/阻尼结果）："
        f"{type(source_obj).__name__}"
    )


def _check_t06_validation_gate(
    source_obj: ModelGateInput,
    explicit_model: FirstOrderModel | None,
) -> tuple[FirstOrderModel | None, list[str], list[str], list[str]]:
    """逐项核验 T06 验证门禁与模型一致性，拒绝未验证、失败、阻尼及篡改结果。"""
    reasons: list[str] = []
    diagnostics: list[str] = []
    remediations: list[str] = []

    if isinstance(source_obj, FirstOrderIdentificationResult):
        _append_unique(reasons, "model_not_validated")
        if not source_obj.identifiable or source_obj.status == "unidentifiable":
            _append_unique(reasons, "model_unidentifiable")
        diagnostics.append(
            f"辨识结果 {source_obj.identification_id} 尚未经过 T06 独立留出验证，"
            "禁止进入 PID 仿真。"
        )
        _append_unique(remediations, "请先通过 Run.validate_model 使用独立留出记录验证模型。")
        return (None, reasons, diagnostics, remediations)

    if isinstance(source_obj, DampingEstimationResult):
        _append_unique(reasons, "model_not_validated")
        _append_unique(reasons, "incomplete_plant_model")
        diagnostics.append(
            f"自由衰减阻尼结果 {source_obj.estimation_id} 仅描述输出自振模态，"
            "缺少对象输入增益，禁止整定 PID。"
        )
        _append_unique(remediations, "请辨识并通过留出验证完整的一阶输入输出对象模型。")
        return (None, reasons, diagnostics, remediations)

    assert isinstance(source_obj, ModelValidationResult)
    if not source_obj.is_complete_plant_model or source_obj.model_kind != "first_order_io":
        _append_unique(reasons, "incomplete_plant_model")
        diagnostics.append(
            f"验证结果 {source_obj.validation_id} 对应模型类型 '{source_obj.model_kind}' "
            "不是完整输入输出对象模型，禁止用于 PID 仿真与整定。"
        )
        _append_unique(remediations, "请使用通过留出验证的一阶输入输出对象模型（first_order_io）。")

    if source_obj.status != "validated":
        _append_unique(reasons, "model_validation_not_passed")
        diagnostics.append(
            f"模型验证状态为 '{source_obj.status}'（需为 'validated'），T06 门禁已阻断仿真。"
        )
        _append_unique(remediations, "核查留出误差与数据质量，修复并重新通过 T06 独立留出验证。")

    if not source_obj.ready_for_tuning:
        _append_unique(reasons, "model_not_ready_for_tuning")
        diagnostics.append("验证结果标记 ready_for_tuning=False，不允许进入控制仿真。")

    for block_reason in source_obj.tuning_block_reasons:
        _append_unique(reasons, block_reason)
    for rej_reason in source_obj.rejection_reasons:
        _append_unique(reasons, rej_reason)

    if source_obj.overlap.overlap_detected or source_obj.overlap.leakage_detected:
        _append_unique(reasons, "validation_overlap_or_leakage")
        diagnostics.append("验证结果存在拟合/留出区间重叠或预处理泄漏标记，已阻断进入 PID 仿真。")

    if not source_obj.quality_flags or any(
        flag in BLOCKING_VALIDATION_QUALITY_FLAGS for flag in source_obj.quality_flags
    ):
        _append_unique(reasons, "validation_quality_flags_blocked")
        diagnostics.append(
            f"验证结果包含阻断性质量标记或缺少质量标记（quality_flags={source_obj.quality_flags}），"
            "已阻断进入 PID 仿真。"
        )

    model = source_obj.model if isinstance(source_obj.model, FirstOrderModel) else None
    if model is None:
        _append_unique(reasons, "missing_first_order_model")
        diagnostics.append("验证结果未携带有效的 FirstOrderModel 实例。")
        return (None, reasons, diagnostics, remediations)

    if explicit_model is not None and explicit_model != model:
        _append_unique(reasons, "model_mismatch_with_validation")
        diagnostics.append("显式传入的模型参数与 T06 验证结果中固化的模型不一致，已拒绝仿真。")
        _append_unique(remediations, "请直接使用与 ModelValidationResult 绑定的同一验证模型。")

    model_ok = _check_plant_model_integrity(source_obj, model, reasons, diagnostics)
    if (
        model_ok
        and source_obj.is_complete_plant_model
        and source_obj.model_kind == "first_order_io"
    ):
        _verify_validation_evidence(source_obj, model, reasons, diagnostics)
    return (model, reasons, diagnostics, remediations)


def _close_scalar(actual: float, expected: float, abs_tol: float = 0.0) -> bool:
    """按相对容差与可选绝对容差比较两有限标量，默认纯相对比较避免小量级篡改漏检。"""
    if not (math.isfinite(actual) and math.isfinite(expected)):
        return False
    return math.isclose(
        actual,
        expected,
        rel_tol=EVIDENCE_REL_TOL,
        abs_tol=abs_tol,
    )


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


def _recompute_validation_metrics(
    y_meas: np.ndarray,
    y_pred: np.ndarray,
    unit: str,
    *,
    exclude_first_sample: bool,
) -> ValidationMetrics | None:
    """按 T06 统一口径从轨迹独立重算留出误差指标，用于门禁一致性校验。"""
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
        y_std_pop = _safe_population_std(score_y_meas)
        if y_std_pop is None:
            return None
        if y_std_pop <= 0.0:
            r2: float | None = None
        else:
            ratio = rmse / y_std_pop
            r2 = 1.0 - ratio * ratio
            if not (math.isfinite(ratio) and math.isfinite(r2)):
                return None

    if not all(math.isfinite(v) for v in (rmse, bias, abs_bias, max_abs)):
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


def _check_plant_model_integrity(
    validation: ModelValidationResult,
    model: FirstOrderModel,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """核验对象模型全部字段有限性、稳态偏移恒等式、零增益及单位元数据一致性。"""
    units_consistent = (
        model.input_unit == validation.input_unit
        and model.output_unit == validation.output_unit
        and model.time_unit == validation.time_unit
        and model.gain_unit == f"{model.output_unit}/{model.input_unit}"
        and model.time_constant_unit == model.time_unit
    )
    if not units_consistent:
        _append_unique(reasons, "model_metadata_inconsistent")
        diagnostics.append("FirstOrderModel 内部单位元数据与验证结果不一致，疑似被篡改。")

    params_finite = (
        math.isfinite(model.gain)
        and math.isfinite(model.time_constant)
        and model.time_constant > 0.0
        and math.isfinite(model.baseline_input)
        and math.isfinite(model.baseline_output)
        and math.isfinite(model.steady_state_offset)
        and math.isfinite(model.initial_output)
    )
    if not params_finite:
        _append_unique(reasons, "invalid_plant_model_parameters")
        diagnostics.append("对象模型参数包含非有限值或非正时间常数。")
        return False

    if model.gain == 0.0:
        _append_unique(reasons, "zero_plant_gain")
        diagnostics.append("对象稳态增益为 0，控制输入无法影响输出，无法进行闭环 PID 仿真。")
        return False

    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        gain_u_base = model.gain * model.baseline_input
        expected_offset = model.baseline_output - gain_u_base
    scale = max(
        abs(model.baseline_output),
        abs(gain_u_base) if math.isfinite(gain_u_base) else 0.0,
        abs(model.steady_state_offset),
    )
    if not math.isfinite(expected_offset) or not _close_scalar(
        model.steady_state_offset, expected_offset, EVIDENCE_REL_TOL * scale
    ):
        _append_unique(reasons, "model_steady_state_offset_inconsistent")
        diagnostics.append(
            "FirstOrderModel 稳态偏移 steady_state_offset 与 "
            "baseline_output - gain * baseline_input 不一致，模型疑似被篡改。"
        )
    return True


def _verify_validation_arrays_and_prediction(
    validation: ModelValidationResult,
    model: FirstOrderModel,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[np.ndarray, np.ndarray, bool] | None:
    """用模型与留出轨迹重算前向预测及残差，确保模型参数与留出证据严格绑定。"""
    ts = validation.timestamps
    u_vals = validation.measured_input
    y_vals = validation.measured_output
    stored_pred = validation.predicted_output
    stored_res = validation.residuals
    if u_vals is None or stored_pred is None or stored_res is None:
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("验证结果缺少留出输入、预测曲线或残差轨迹，无法核验模型绑定。")
        return None

    arrs = (ts, u_vals, y_vals, stored_pred, stored_res)
    if any(arr.ndim != 1 or arr.size < 2 or not np.all(np.isfinite(arr)) for arr in arrs):
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("验证轨迹维度异常、长度不足或包含非有限值。")
        return None
    n = int(ts.size)
    if any(arr.size != n for arr in arrs) or validation.validation_sample_count != n:
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("验证轨迹长度不一致或与 validation_sample_count 不符。")
        return None
    if np.any(np.diff(ts) <= 0.0):
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("验证时间轴非严格单调递增。")
        return None

    in_snap = validation.validation_input_snapshot
    out_snap = validation.validation_output_snapshot
    if (
        in_snap is None
        or in_snap.unit != model.input_unit
        or out_snap.unit != model.output_unit
        or in_snap.physical_values.shape != u_vals.shape
        or out_snap.physical_values.shape != y_vals.shape
        or not np.allclose(in_snap.physical_values, u_vals, rtol=EVIDENCE_REL_TOL, atol=0.0)
        or not np.allclose(out_snap.physical_values, y_vals, rtol=EVIDENCE_REL_TOL, atol=0.0)
    ):
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("留出输入/输出快照与轨迹数组或单位不一致。")
        return None

    mode = validation.initial_output_mode
    resolved_y0 = validation.resolved_initial_output
    if (
        mode not in VALID_INITIAL_OUTPUT_MODES
        or resolved_y0 is None
        or not math.isfinite(resolved_y0)
    ):
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("验证结果缺少有效的 initial_output_mode 或 resolved_initial_output。")
        return None

    if mode == "first_sample":
        if not _close_scalar(resolved_y0, float(y_vals[0])):
            _append_unique(reasons, "model_evidence_mismatch")
            diagnostics.append("first_sample 模式下 resolved_initial_output 与留出首样本不符。")
            return None
    elif mode == "model_steady_state":
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            exp_y0 = model.baseline_output + model.gain * (float(u_vals[0]) - model.baseline_input)
        y0_scale = max(abs(model.baseline_output), abs(exp_y0) if math.isfinite(exp_y0) else 0.0)
        if not math.isfinite(exp_y0) or not _close_scalar(
            resolved_y0, exp_y0, EVIDENCE_REL_TOL * y0_scale
        ):
            _append_unique(reasons, "model_evidence_mismatch")
            diagnostics.append(
                "model_steady_state 模式下 resolved_initial_output 与模型稳态初值不符。"
            )
            return None

    try:
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            recomp_pred = model.predict(ts, u_vals, initial_output=resolved_y0)
    except ValueError:
        _append_unique(reasons, "model_evidence_mismatch")
        diagnostics.append("使用当前模型重算留出预测失败。")
        return None

    if not np.all(np.isfinite(recomp_pred)):
        _append_unique(reasons, "model_evidence_mismatch")
        diagnostics.append("使用当前模型重算留出预测出现非有限值。")
        return None

    pred_scale = max(
        float(np.max(np.abs(recomp_pred))),
        float(np.max(np.abs(stored_pred))),
    )
    if not np.allclose(
        stored_pred,
        recomp_pred,
        rtol=EVIDENCE_REL_TOL,
        atol=EVIDENCE_REL_TOL * pred_scale,
    ):
        _append_unique(reasons, "model_evidence_mismatch")
        diagnostics.append("模型前向重算轨迹与 ModelValidationResult.predicted_output 不一致。")

    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        recomp_res = y_vals - recomp_pred
    res_scale = max(
        float(np.max(np.abs(recomp_res))) if np.all(np.isfinite(recomp_res)) else 0.0,
        float(np.max(np.abs(stored_res))),
    )
    if not np.all(np.isfinite(recomp_res)) or not np.allclose(
        stored_res,
        recomp_res,
        rtol=EVIDENCE_REL_TOL,
        atol=EVIDENCE_REL_TOL * res_scale,
    ):
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append("存储的留出残差与 y_meas - y_pred 重算结果不一致。")

    return (y_vals, recomp_pred, mode == "first_sample")


def _verify_dynamic_evidence(
    validation: ModelValidationResult,
    y_vals: np.ndarray,
    recomp_pred: np.ndarray,
    exclude_first: bool,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """要求 validated 结果携带非空且与重算总体标准差及预登记阈值一致的 dynamic_evidence。"""
    dyn = validation.dynamic_evidence
    if dyn is None:
        _append_unique(reasons, "missing_dynamic_evidence")
        diagnostics.append("验证结果缺少 dynamic_evidence，无法确认留出区间具备有效动态证据。")
        return

    thresholds = validation.thresholds
    score_y_meas = y_vals[1:] if exclude_first else y_vals
    score_y_pred = recomp_pred[1:] if exclude_first else recomp_pred
    pred_std = _safe_population_std(score_y_pred)
    meas_std = _safe_population_std(score_y_meas)
    if pred_std is None or meas_std is None:
        _append_unique(reasons, "dynamic_evidence_inconsistent")
        diagnostics.append("重算留出动态总体标准差出现非有限值。")
        return

    if thresholds.min_dynamic_std is not None:
        exp_floor = thresholds.min_dynamic_std
        exp_source: DynamicThresholdSource = "explicit_min_dynamic_std"
    else:
        exp_floor = thresholds.max_rmse
        exp_source = "default_max_rmse"

    recomp_passed = pred_std > exp_floor and meas_std > exp_floor
    consistent = (
        dyn.unit == thresholds.unit
        and dyn.unit == validation.output_unit
        and dyn.threshold_source == exp_source
        and _close_scalar(dyn.threshold, exp_floor)
        and _close_scalar(dyn.predicted_std, pred_std)
        and _close_scalar(dyn.measured_std, meas_std)
        and dyn.passed == recomp_passed
    )
    if not consistent:
        _append_unique(reasons, "dynamic_evidence_inconsistent")
        diagnostics.append("dynamic_evidence 的单位、阈值来源、标准差或判定结果与留出重算不一致。")
    if not dyn.passed or not recomp_passed:
        _append_unique(reasons, "insufficient_validation_dynamics")
        diagnostics.append("留出验证动态证据未达门槛，已阻断进入 PID 仿真。")


def _expected_threshold_specs(
    metrics: ValidationMetrics,
    thresholds: ValidationThresholds,
) -> dict[str, tuple[str, float, float | None, str | None, bool]]:
    """按预登记阈值构造完整必需检查项规格映射。"""
    specs: dict[str, tuple[str, float, float | None, str | None, bool]] = {
        "rmse": (
            "<=",
            thresholds.max_rmse,
            metrics.rmse,
            thresholds.unit,
            metrics.rmse <= thresholds.max_rmse,
        ),
        "abs_bias": (
            "<=",
            thresholds.max_abs_bias,
            metrics.abs_bias,
            thresholds.unit,
            metrics.abs_bias <= thresholds.max_abs_bias,
        ),
    }
    if thresholds.max_abs_error is not None:
        specs["max_abs_error"] = (
            "<=",
            thresholds.max_abs_error,
            metrics.max_abs_error,
            thresholds.unit,
            metrics.max_abs_error <= thresholds.max_abs_error,
        )
    if thresholds.min_r2 is not None:
        specs["r2"] = (
            ">=",
            thresholds.min_r2,
            metrics.r2,
            None,
            metrics.r2 is not None and metrics.r2 >= thresholds.min_r2,
        )
    return specs


def _check_matches_spec(
    chk: ThresholdCheck,
    spec: tuple[str, float, float | None, str | None, bool],
) -> bool:
    """核对单项 ThresholdCheck 的操作符、单位、阈值、观测值与通过标记。"""
    exp_op, exp_thr, exp_obs, exp_unit, exp_passed = spec
    if chk.operator != exp_op or chk.unit != exp_unit or chk.passed is not exp_passed:
        return False
    if not _close_scalar(chk.threshold, exp_thr):
        return False
    if exp_obs is None:
        return chk.observed is None
    if chk.observed is None:
        return False
    return _close_scalar(chk.observed, exp_obs)


def _verify_metrics_and_threshold_checks(
    validation: ModelValidationResult,
    y_vals: np.ndarray,
    recomp_pred: np.ndarray,
    exclude_first: bool,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """从留出轨迹独立重算 ValidationMetrics 与完整必需 ThresholdCheck 集合并逐项核对。"""
    thresholds = validation.thresholds
    if thresholds.unit != validation.output_unit:
        _append_unique(reasons, "validation_evidence_inconsistent")
        diagnostics.append(
            f"预登记阈值单位 ({thresholds.unit}) 与验证输出单位 ({validation.output_unit}) 不一致。"
        )
        return

    recomp_metrics = _recompute_validation_metrics(
        y_vals,
        recomp_pred,
        thresholds.unit,
        exclude_first_sample=exclude_first,
    )
    stored_metrics = validation.metrics
    if stored_metrics is None or recomp_metrics is None:
        _append_unique(reasons, "validation_metrics_inconsistent")
        diagnostics.append("验证结果缺少可核对的留出误差指标或重算溢出。")
        return

    r2_ok = (stored_metrics.r2 is None and recomp_metrics.r2 is None) or (
        stored_metrics.r2 is not None
        and recomp_metrics.r2 is not None
        and _close_scalar(stored_metrics.r2, recomp_metrics.r2)
    )
    metrics_ok = (
        stored_metrics.unit == thresholds.unit
        and stored_metrics.sample_count == recomp_metrics.sample_count
        and stored_metrics.sample_count >= thresholds.min_sample_count
        and stored_metrics.excluded_initial_sample == recomp_metrics.excluded_initial_sample
        and _close_scalar(stored_metrics.rmse, recomp_metrics.rmse)
        and _close_scalar(stored_metrics.bias, recomp_metrics.bias)
        and _close_scalar(stored_metrics.abs_bias, recomp_metrics.abs_bias)
        and _close_scalar(stored_metrics.max_abs_error, recomp_metrics.max_abs_error)
        and r2_ok
    )
    if not metrics_ok:
        _append_unique(reasons, "validation_metrics_inconsistent")
        diagnostics.append("存储的 ValidationMetrics 与留出轨迹重算指标或阈值单位不一致。")

    expected_specs = _expected_threshold_specs(recomp_metrics, thresholds)
    seen: set[str] = set()
    checks_ok = True
    for chk in validation.threshold_checks:
        if chk.name in seen or chk.name not in expected_specs:
            checks_ok = False
            break
        seen.add(chk.name)
        if not _check_matches_spec(chk, expected_specs[chk.name]) or not chk.passed:
            checks_ok = False
            break
    if seen != set(expected_specs.keys()):
        checks_ok = False
    if not all(spec[4] for spec in expected_specs.values()):
        checks_ok = False

    if not checks_ok:
        _append_unique(reasons, "validation_checks_incomplete_or_inconsistent")
        diagnostics.append(
            "threshold_checks 存在缺项、重复、多余项，或与重算指标及预登记阈值判定不一致。"
        )


def _verify_validation_evidence(
    validation: ModelValidationResult,
    model: FirstOrderModel,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """端到端重算核验 T06 验证轨迹、动态证据、误差指标与完整阈值检查表。"""
    verified = _verify_validation_arrays_and_prediction(validation, model, reasons, diagnostics)
    if verified is None:
        return
    y_vals, recomp_pred, exclude_first = verified
    _verify_dynamic_evidence(validation, y_vals, recomp_pred, exclude_first, reasons, diagnostics)
    _verify_metrics_and_threshold_checks(
        validation, y_vals, recomp_pred, exclude_first, reasons, diagnostics
    )


def _check_units_and_direction(
    model: FirstOrderModel,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    reasons: list[str],
    diagnostics: list[str],
    remediations: list[str],
) -> None:
    """核验控制器、场景、初态与对象模型的单位一致及反馈方向与增益符号匹配。"""
    unit_checks = (
        (
            controller.input_unit,
            model.input_unit,
            "input_unit_mismatch",
            "控制器控制量单位",
            "对象输入单位",
        ),
        (
            controller.output_unit,
            model.output_unit,
            "output_unit_mismatch",
            "控制器输出单位",
            "对象输出单位",
        ),
        (
            controller.time_unit,
            model.time_unit,
            "time_unit_mismatch",
            "控制器时间单位",
            "对象时间单位",
        ),
        (
            scenario.setpoint_unit,
            model.output_unit,
            "setpoint_unit_mismatch",
            "设定值单位",
            "对象输出单位",
        ),
        (
            scenario.time_unit,
            model.time_unit,
            "scenario_time_unit_mismatch",
            "场景时间单位",
            "对象时间单位",
        ),
    )
    for actual, expected, code, actual_label, expected_label in unit_checks:
        if actual != expected:
            _append_unique(reasons, code)
            diagnostics.append(
                f"{actual_label} ({actual}) 与{expected_label} ({expected}) 不一致。"
            )
            _append_unique(remediations, f"统一单位为与已验证模型一致的 {expected} 后重新仿真。")

    if initial_state.output_unit is not None and initial_state.output_unit != model.output_unit:
        _append_unique(reasons, "initial_output_unit_mismatch")
        diagnostics.append(
            f"初态输出单位 ({initial_state.output_unit}) "
            f"与对象输出单位 ({model.output_unit}) 不一致。"
        )
    if initial_state.input_unit is not None and initial_state.input_unit != model.input_unit:
        _append_unique(reasons, "initial_input_unit_mismatch")
        diagnostics.append(
            f"初态输入单位 ({initial_state.input_unit}) "
            f"与对象输入单位 ({model.input_unit}) 不一致。"
        )

    if model.gain != 0.0 and controller.error_sign * model.gain < 0.0:
        expected_dir = "direct" if model.gain > 0.0 else "reverse"
        _append_unique(reasons, "feedback_direction_mismatch")
        diagnostics.append(
            f"控制器方向 direction='{controller.direction}'"
            f"（error_sign={controller.error_sign:+d}）"
            f"与对象增益 K={model.gain:.6g} 构成正反馈，正确负反馈方向应为 '{expected_dir}'。"
        )
        _append_unique(
            remediations,
            f"将控制器 direction 调整为 '{expected_dir}' 以构成负反馈闭环。",
        )


def _resolve_time_grid(
    scenario: PIDScenario,
    controller: PIDControllerDefinition,
) -> tuple[np.ndarray, int, float, list[str]]:
    """按显式网格对齐策略生成均匀离散时间轴与阶跃起点索引。"""
    ts = controller.sample_time
    raw_steps = scenario.duration / ts
    if raw_steps < 1.0 - GRID_REL_TOL:
        raise ValueError(
            f"scenario.duration ({scenario.duration}) 至少需覆盖 1 个采样周期 sample_time ({ts})"
        )

    nearest_steps = round(raw_steps)
    is_exact_duration = nearest_steps >= 1 and abs(raw_steps - nearest_steps) <= GRID_REL_TOL * max(
        1.0, raw_steps
    )
    diagnostics: list[str] = []

    if scenario.grid_alignment == "strict":
        if not is_exact_duration:
            raise ValueError(
                f"strict 网格对齐模式下 scenario.duration ({scenario.duration}) 必须为 "
                f"sample_time ({ts}) 的正整数倍（当前比值 {raw_steps:.12g}）"
            )
        step_count = int(nearest_steps)
    else:
        step_count = int(math.floor(raw_steps + GRID_REL_TOL))
        if step_count < 1:
            raise ValueError("floor 网格对齐后有效步数不足 1 步")
        if not is_exact_duration:
            diagnostics.append(
                f"grid_alignment='floor' 已将请求时长 {scenario.duration:g} {scenario.time_unit} "
                f"向下截断对齐至 {step_count * ts:g} {scenario.time_unit}（{step_count} 步）。"
            )

    if step_count > MAX_SIMULATION_STEPS:
        raise ValueError(
            f"仿真步数 {step_count} 超过安全上限 {MAX_SIMULATION_STEPS}，"
            "请增大 sample_time 或缩短 duration"
        )

    step_offset = scenario.step_time - scenario.start_time
    raw_step_idx = step_offset / ts
    nearest_step_idx = round(raw_step_idx)
    is_exact_step = abs(raw_step_idx - nearest_step_idx) <= GRID_REL_TOL * max(1.0, raw_step_idx)

    if scenario.grid_alignment == "strict":
        if not is_exact_step:
            raise ValueError(
                f"strict 网格对齐模式下 step_time - start_time ({step_offset}) 必须为 "
                f"sample_time ({ts}) 的整数倍（当前比值 {raw_step_idx:.12g}）"
            )
        step_index = int(nearest_step_idx)
    else:
        step_index = max(0, int(math.ceil(raw_step_idx - GRID_REL_TOL)))
        if not is_exact_step:
            diagnostics.append(
                f"grid_alignment='floor' 已将阶跃时刻 {scenario.step_time:g} {scenario.time_unit} "
                f"对齐至采样网格点 {scenario.start_time + step_index * ts:g} {scenario.time_unit}。"
            )

    if step_index >= step_count:
        raise ValueError(
            f"对齐后的阶跃索引 ({step_index}) 晚于或等于有效末步 ({step_count})，缺少阶跃响应步数"
        )

    timestamps = scenario.start_time + np.arange(step_count + 1, dtype=np.float64) * ts
    if not np.all(np.isfinite(timestamps)) or np.any(np.diff(timestamps) <= 0.0):
        raise ValueError("start_time 量级过大或 sample_time 过小，采样时间网格失去浮点单调精度")
    effective_duration = float(step_count * ts)
    return (timestamps, step_index, effective_duration, diagnostics)


def _step_integrator_and_saturation(
    *,
    controller: PIDControllerDefinition,
    i_state: float,
    e_k: float,
    e_prev: float,
    p_k: float,
    d_k: float,
    u_bias: float,
) -> tuple[float, float, float, float, bool, bool, bool]:
    """执行单步积分、限幅与抗饱和，返回 (i_rec, i_next, u_cmd, u_app, sat_hi, sat_lo, aw)。"""
    ts = controller.sample_time
    ki = controller.ki
    u_min = controller.limits.u_min
    u_max = controller.limits.u_max
    i_min = controller.limits.integrator_min
    i_max = controller.limits.integrator_max

    if controller.integrator_method == "forward_euler":
        i_used = i_state
        u_cmd = u_bias + p_k + i_used + d_k
        u_app = _clip_scalar(u_cmd, u_min, u_max)
        sat_hi = u_max is not None and u_cmd > u_max
        sat_lo = u_min is not None and u_cmd < u_min
        delta_i = ki * ts * e_k
        i_next, aw_active = _apply_anti_windup_update(
            controller=controller,
            base_i=i_used,
            cand_i=_clip_scalar(i_used + delta_i, i_min, i_max),
            delta_i=delta_i,
            u_cmd=u_cmd,
            u_app=u_app,
            sat_hi=sat_hi,
            sat_lo=sat_lo,
        )
        return (i_used, i_next, u_cmd, u_app, sat_hi, sat_lo, aw_active)

    if controller.integrator_method == "backward_euler":
        delta_i = ki * ts * e_k
    else:
        delta_i = 0.5 * ki * ts * (e_k + e_prev)

    i_raw_next = i_state + delta_i
    i_cand = _clip_scalar(i_raw_next, i_min, i_max)
    u_cmd = u_bias + p_k + i_cand + d_k
    u_app = _clip_scalar(u_cmd, u_min, u_max)
    sat_hi = u_max is not None and u_cmd > u_max
    sat_lo = u_min is not None and u_cmd < u_min
    i_commit, aw_active = _apply_anti_windup_update(
        controller=controller,
        base_i=i_state,
        cand_i=i_cand,
        delta_i=delta_i,
        u_cmd=u_cmd,
        u_app=u_app,
        sat_hi=sat_hi,
        sat_lo=sat_lo,
    )
    if controller.anti_windup == "integrator_clamp" and i_cand != i_raw_next:
        aw_active = True
    return (i_commit, i_commit, u_cmd, u_app, sat_hi, sat_lo, aw_active)


def _apply_anti_windup_update(
    *,
    controller: PIDControllerDefinition,
    base_i: float,
    cand_i: float,
    delta_i: float,
    u_cmd: float,
    u_app: float,
    sat_hi: bool,
    sat_lo: bool,
) -> tuple[float, bool]:
    """根据声明的抗积分饱和策略计算提交后的积分器状态及是否触发介入。"""
    i_min = controller.limits.integrator_min
    i_max = controller.limits.integrator_max

    if controller.anti_windup == "conditional_integration":
        if (sat_hi and delta_i > 0.0) or (sat_lo and delta_i < 0.0):
            return (base_i, True)
        return (cand_i, False)

    if controller.anti_windup == "back_calculation":
        assert controller.back_calculation_gain is not None
        diff = u_app - u_cmd
        if diff == 0.0:
            return (cand_i, False)
        corrected = cand_i + controller.back_calculation_gain * controller.sample_time * diff
        return (_clip_scalar(corrected, i_min, i_max), True)

    clamped = (i_min is not None and base_i + delta_i < i_min) or (
        i_max is not None and base_i + delta_i > i_max
    )
    return (cand_i, clamped)


def _advance_first_order_zoh_step(
    y_curr: float,
    u_applied: float,
    *,
    model: FirstOrderModel,
    decay: float,
) -> float:
    """按零阶保持精确推进单步一阶对象状态，兼容极端幅值防溢出。"""
    half_du = 0.5 * u_applied - 0.5 * model.baseline_input
    if abs(half_du) <= HALF_FLOAT64_MAX:
        target = model.baseline_output + model.gain * (u_applied - model.baseline_input)
    else:
        target = model.gain * u_applied + model.steady_state_offset
    return decay * y_curr + (1.0 - decay) * target


def _all_bounded_finite(*values: float) -> bool:
    """判断本步全部标量状态均有限且处于安全浮点量级内。"""
    for val in values:
        if not math.isfinite(val) or abs(val) > SIMULATION_OVERFLOW_LIMIT:
            return False
    return True


def _detect_finite_divergence(
    r_post: np.ndarray,
    y_post: np.ndarray,
) -> bool:
    """检测未溢出但明显发散的离散闭环响应（如极点位于单位圆外的增幅振荡）。"""
    n_post = int(y_post.size)
    if n_post < 8:
        return False
    abs_err = np.abs(r_post - y_post)
    ref_scale = max(abs(float(r_post[0] - y_post[0])), abs(float(y_post[0])), 1.0)

    half = n_post // 2
    first_max = float(np.max(abs_err[:half]))
    second_max = float(np.max(abs_err[half:]))
    if second_max > 100.0 * ref_scale and second_max > 10.0 * max(first_max, 1e-12):
        return True

    q_len = n_post // 4
    if q_len < 2:
        return False
    q1 = float(np.max(abs_err[:q_len]))
    q2 = float(np.max(abs_err[q_len : 2 * q_len]))
    q3 = float(np.max(abs_err[2 * q_len : 3 * q_len]))
    q4 = float(np.max(abs_err[3 * q_len :]))
    return q1 < q2 < q3 < q4 and q4 > 5.0 * max(q1, ref_scale) and q4 > 2.0 * q3


def _build_saturation_summary(
    *,
    timestamps: np.ndarray,
    u_cmd: np.ndarray,
    u_app: np.ndarray,
    sat_hi: np.ndarray,
    sat_lo: np.ndarray,
    anti_windup_active_count: int,
    controller: PIDControllerDefinition,
) -> SaturationSummary:
    """从逐点饱和标记汇总饱和统计量与连续饱和事件列表。"""
    sat_any = sat_hi | sat_lo
    total = int(timestamps.size)
    sat_count = int(np.sum(sat_any))
    hi_count = int(np.sum(sat_hi))
    lo_count = int(np.sum(sat_lo))
    sat_hold_count = int(np.sum(sat_any[:-1])) if total >= 2 else 0
    max_excess = float(np.max(np.abs(u_cmd - u_app))) if total > 0 else 0.0

    events: list[SaturationEvent] = []
    idx = 0
    while idx < total:
        if not bool(sat_any[idx]):
            idx += 1
            continue
        bound: SaturationBound = "upper" if bool(sat_hi[idx]) else "lower"
        bound_mask = sat_hi if bound == "upper" else sat_lo
        end_idx = idx
        while end_idx + 1 < total and bool(bound_mask[end_idx + 1]):
            end_idx += 1
        seg_cmd = u_cmd[idx : end_idx + 1]
        peak_cmd = float(np.max(seg_cmd)) if bound == "upper" else float(np.min(seg_cmd))
        applied_lim = (
            controller.limits.u_max if bound == "upper" else controller.limits.u_min
        )
        assert applied_lim is not None
        events.append(
            SaturationEvent(
                bound=bound,
                start_index=idx,
                end_index=end_idx,
                start_time=float(timestamps[idx]),
                end_time=float(timestamps[end_idx]),
                sample_count=end_idx - idx + 1,
                peak_command=peak_cmd,
                applied_limit=applied_lim,
            )
        )
        idx = end_idx + 1

    return SaturationSummary(
        any_saturated=sat_count > 0,
        saturated_sample_count=sat_count,
        upper_saturated_count=hi_count,
        lower_saturated_count=lo_count,
        total_sample_count=total,
        saturation_fraction=(sat_count / total) if total > 0 else 0.0,
        saturated_duration=float(sat_hold_count * controller.sample_time),
        max_excess_over_limit=max_excess,
        anti_windup_active_count=anti_windup_active_count,
        u_min=controller.limits.u_min,
        u_max=controller.limits.u_max,
        unit=controller.input_unit,
        time_unit=controller.time_unit,
        events=tuple(events),
    )


def _make_blocked_result(
    *,
    run_id: str,
    experiment_name: str,
    prov: _ModelProvenance,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    evaluation_config: MetricEvaluationConfig,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
    remediations: Sequence[str],
) -> PIDSimulationResult:
    """构造被 T06 门禁或单位/方向校验阻断的结构化仿真结果。"""
    return PIDSimulationResult(
        simulation_id=f"pid-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=PID_BASELINE_METHOD,
        algorithm_version=PID_ALGORITHM_VERSION,
        evidence_level="control_simulation",
        hardware_written=False,
        model_validation_id=prov.model_validation_id,
        identification_id=prov.identification_id,
        fit_run_id=prov.fit_run_id,
        validation_run_id=prov.validation_run_id,
        model_status=prov.model_status,
        model_kind=prov.model_kind,
        model_ready_for_tuning=prov.model_ready_for_tuning,
        model=prov.model,
        controller=controller,
        scenario=scenario,
        initial_state_request=initial_state,
        resolved_initial_state=None,
        evaluation_config=evaluation_config,
        effective_duration=None,
        step_index=None,
        effective_step_time=None,
        sample_count=0,
        status="blocked",
        stability_status="not_evaluated",
        settled=False,
        rejection_reasons=tuple(reasons),
        metrics=None,
        saturation=None,
        timestamps=None,
        setpoint=None,
        predicted_output=None,
        error=None,
        proportional_term=None,
        integral_term=None,
        derivative_term=None,
        command_output=None,
        control_output=None,
        saturated=None,
        saturated_high=None,
        saturated_low=None,
        quality_flags=merge_quality_flags(prov.quality_flags, ("invalid",)),
        assumptions=(
            "PID 基线仿真仅在通过 T06 独立留出验证的完整一阶输入输出模型上执行。",
            "本结果仅代表离线控制仿真预演，禁止自动写入硬件或替代实机闭环测试。",
        ),
        diagnostics=tuple(diagnostics),
        limitations=(
            "未满足模型验证门禁、单位一致性或负反馈方向前提，未执行闭环仿真。",
        ),
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
    )


def _run_closed_loop_simulation(
    *,
    model: FirstOrderModel,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    timestamps: np.ndarray,
    step_index: int,
) -> tuple[
    dict[str, np.ndarray],
    ResolvedPIDInitialState,
    int,
    int | None,
    list[str],
]:
    """执行确定性离散并联 PID + ZOH 一阶对象闭环仿真，遇数值溢出立即安全中止。"""
    n = int(timestamps.size)
    ts = controller.sample_time
    sign = float(controller.error_sign)
    decay = math.exp(-ts / model.time_constant)
    alpha = controller.derivative_filter_alpha

    r_arr = np.full(n, scenario.setpoint_target, dtype=np.float64)
    if step_index > 0:
        r_arr[:step_index] = scenario.setpoint_initial

    y_arr = np.empty(n, dtype=np.float64)
    e_arr = np.empty(n, dtype=np.float64)
    p_arr = np.empty(n, dtype=np.float64)
    i_arr = np.empty(n, dtype=np.float64)
    d_arr = np.empty(n, dtype=np.float64)
    u_cmd_arr = np.empty(n, dtype=np.float64)
    u_app_arr = np.empty(n, dtype=np.float64)
    sat_hi_arr = np.empty(n, dtype=np.bool_)
    sat_lo_arr = np.empty(n, dtype=np.bool_)

    diagnostics: list[str] = []
    y_curr = initial_state.initial_output
    e0 = sign * (float(r_arr[0]) - y_curr)
    if initial_state.previous_error is None:
        e_prev = e0
        prev_e_source: PrevErrorSource = "initial_error_bumpless"
    else:
        e_prev = initial_state.previous_error
        prev_e_source = "explicit"

    if initial_state.previous_measurement is None:
        y_prev = y_curr
        prev_y_source: PrevMeasurementSource = "initial_output_bumpless"
    else:
        y_prev = initial_state.previous_measurement
        prev_y_source = "explicit"

    v_prev = (-sign * y_prev) if controller.derivative_source == "measurement" else e_prev
    d_prev = initial_state.initial_derivative_filter_state
    i_init_clipped = _clip_scalar(
        initial_state.initial_integrator,
        controller.limits.integrator_min,
        controller.limits.integrator_max,
    )
    if i_init_clipped != initial_state.initial_integrator:
        diagnostics.append(
            f"初始积分器状态 {initial_state.initial_integrator:g} 超出限幅范围，"
            f"已钳位至 {i_init_clipped:g}。"
        )
    i_state = i_init_clipped

    aw_active_count = 0
    overflow_step: int | None = None
    valid_steps = 0

    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        for k in range(n):
            r_k = float(r_arr[k])
            e_k = sign * (r_k - y_curr)
            p_k = controller.kp * e_k
            v_k = (-sign * y_curr) if controller.derivative_source == "measurement" else e_k
            dv_raw = (v_k - v_prev) / ts
            d_k = (1.0 - alpha) * d_prev + alpha * controller.kd * dv_raw

            i_rec, i_next, u_cmd, u_app, sat_hi, sat_lo, aw_act = _step_integrator_and_saturation(
                controller=controller,
                i_state=i_state,
                e_k=e_k,
                e_prev=e_prev,
                p_k=p_k,
                d_k=d_k,
                u_bias=initial_state.control_bias,
            )
            if not _all_bounded_finite(y_curr, e_k, p_k, i_rec, i_next, d_k, u_cmd, u_app):
                overflow_step = k
                break

            y_arr[k] = y_curr
            e_arr[k] = e_k
            p_arr[k] = p_k
            i_arr[k] = i_rec
            d_arr[k] = d_k
            u_cmd_arr[k] = u_cmd
            u_app_arr[k] = u_app
            sat_hi_arr[k] = sat_hi
            sat_lo_arr[k] = sat_lo
            if aw_act:
                aw_active_count += 1
            valid_steps = k + 1

            e_prev = e_k
            v_prev = v_k
            d_prev = d_k
            i_state = i_next

            if k < n - 1:
                y_next = _advance_first_order_zoh_step(y_curr, u_app, model=model, decay=decay)
                if not _all_bounded_finite(y_next):
                    overflow_step = k + 1
                    break
                y_curr = y_next

    resolved_prev_e = (
        e0 if prev_e_source == "initial_error_bumpless" else initial_state.previous_error
    )
    resolved_prev_y = (
        initial_state.initial_output
        if prev_y_source == "initial_output_bumpless"
        else initial_state.previous_measurement
    )
    assert resolved_prev_e is not None and resolved_prev_y is not None
    resolved_init = ResolvedPIDInitialState(
        initial_output=initial_state.initial_output,
        initial_setpoint=float(r_arr[0]),
        initial_error=e0,
        control_bias=initial_state.control_bias,
        initial_integrator=i_init_clipped,
        previous_error=resolved_prev_e,
        previous_error_source=prev_e_source,
        previous_measurement=resolved_prev_y,
        previous_measurement_source=prev_y_source,
        initial_derivative_filter_state=initial_state.initial_derivative_filter_state,
        initial_command_output=float(u_cmd_arr[0]) if valid_steps > 0 else None,
        initial_control_output=float(u_app_arr[0]) if valid_steps > 0 else None,
        output_unit=controller.output_unit,
        input_unit=controller.input_unit,
    )

    sl = slice(0, valid_steps)
    sat_any = sat_hi_arr[sl] | sat_lo_arr[sl]
    arrays = {
        "timestamps": _immutable_float_array(timestamps[sl]),
        "setpoint": _immutable_float_array(r_arr[sl]),
        "predicted_output": _immutable_float_array(y_arr[sl]),
        "error": _immutable_float_array(e_arr[sl]),
        "proportional_term": _immutable_float_array(p_arr[sl]),
        "integral_term": _immutable_float_array(i_arr[sl]),
        "derivative_term": _immutable_float_array(d_arr[sl]),
        "command_output": _immutable_float_array(u_cmd_arr[sl]),
        "control_output": _immutable_float_array(u_app_arr[sl]),
        "saturated": _immutable_bool_array(sat_any),
        "saturated_high": _immutable_bool_array(sat_hi_arr[sl]),
        "saturated_low": _immutable_bool_array(sat_lo_arr[sl]),
    }
    return (arrays, resolved_init, aw_active_count, overflow_step, diagnostics)


def _execute_validated_pid_simulation(
    *,
    run_id: str,
    experiment_name: str,
    prov: _ModelProvenance,
    plant_model: FirstOrderModel,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    eval_cfg: MetricEvaluationConfig,
    timestamps: np.ndarray,
    step_index: int,
    effective_duration: float,
    base_diagnostics: Sequence[str] = (),
) -> PIDSimulationResult:
    """在已完成门禁与时间网格对齐的条件下执行离散并联 PID 闭环仿真并组装结果。"""
    diagnostics = list(base_diagnostics)
    remediations: list[str] = []
    effective_step_time = float(timestamps[step_index])

    arrays, resolved_init, aw_active_count, overflow_step, sim_diags = _run_closed_loop_simulation(
        model=plant_model,
        controller=controller,
        scenario=scenario,
        initial_state=initial_state,
        timestamps=timestamps,
        step_index=step_index,
    )
    diagnostics.extend(sim_diags)

    valid_count = int(arrays["timestamps"].size)
    sat_summary = (
        _build_saturation_summary(
            timestamps=arrays["timestamps"],
            u_cmd=arrays["command_output"],
            u_app=arrays["control_output"],
            sat_hi=arrays["saturated_high"],
            sat_lo=arrays["saturated_low"],
            anti_windup_active_count=aw_active_count,
            controller=controller,
        )
        if valid_count > 0
        else None
    )

    is_diverged = overflow_step is not None
    if not is_diverged:
        is_diverged = _detect_finite_divergence(
            arrays["setpoint"][step_index:],
            arrays["predicted_output"][step_index:],
        )

    base_assumptions = (
        f"受控对象采用零阶保持离散化的已验证一阶模型"
        f"（K={plant_model.gain:.6g} {plant_model.gain_unit}，"
        f"tau={plant_model.time_constant:.6g} {plant_model.time_constant_unit}）。",
        f"控制器采用离散并联 PID（direction='{controller.direction}'，"
        f"integrator='{controller.integrator_method}'，"
        f"derivative_source='{controller.derivative_source}'，"
        f"anti_windup='{controller.anti_windup}'，"
        f"Ts={controller.sample_time:g} {controller.time_unit}）。",
        "所有响应与指标仅代表指定模型和场景下的离线控制仿真预测，不替代真实硬件闭环实测。",
    )
    limitations = (
        "仿真结果依赖所固定一阶线性模型在当前工况内的有效性，未包含未建模延迟、非线性或外部扰动。",
        "禁止将仿真结果自动写入 MCU；任何真机调参均须人工复核并受安全限幅保护。",
    )

    if is_diverged:
        unstable_reasons = (
            ("simulation_numeric_overflow",)
            if overflow_step is not None
            else ("closed_loop_unstable_divergence",)
        )
        if overflow_step is not None:
            fail_time = float(timestamps[min(overflow_step, timestamps.size - 1)])
            diagnostics.append(
                f"闭环仿真在步索引 {overflow_step}（t={fail_time:g} {controller.time_unit}）"
                "触发数值溢出或非有限值，已安全中止。"
            )
        else:
            diagnostics.append(
                "闭环响应误差呈显著发散增长，判定为离散闭环不稳定，不输出有效指标。"
            )
        remediations.append("降低 Kp/Ki/Kd 或缩短采样周期 Ts 后重新核验离散闭环稳定性。")
        return PIDSimulationResult(
            simulation_id=f"pid-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            experiment_name=experiment_name,
            method=PID_BASELINE_METHOD,
            algorithm_version=PID_ALGORITHM_VERSION,
            evidence_level="control_simulation",
            hardware_written=False,
            model_validation_id=prov.model_validation_id,
            identification_id=prov.identification_id,
            fit_run_id=prov.fit_run_id,
            validation_run_id=prov.validation_run_id,
            model_status=prov.model_status,
            model_kind=prov.model_kind,
            model_ready_for_tuning=prov.model_ready_for_tuning,
            model=plant_model,
            controller=controller,
            scenario=scenario,
            initial_state_request=initial_state,
            resolved_initial_state=resolved_init,
            evaluation_config=eval_cfg,
            effective_duration=effective_duration,
            step_index=step_index,
            effective_step_time=effective_step_time,
            sample_count=valid_count,
            status="unstable",
            stability_status="unstable",
            settled=False,
            rejection_reasons=unstable_reasons,
            metrics=None,
            saturation=sat_summary,
            timestamps=arrays["timestamps"],
            setpoint=arrays["setpoint"],
            predicted_output=arrays["predicted_output"],
            error=arrays["error"],
            proportional_term=arrays["proportional_term"],
            integral_term=arrays["integral_term"],
            derivative_term=arrays["derivative_term"],
            command_output=arrays["command_output"],
            control_output=arrays["control_output"],
            saturated=arrays["saturated"],
            saturated_high=arrays["saturated_high"],
            saturated_low=arrays["saturated_low"],
            quality_flags=merge_quality_flags(prov.quality_flags, ("invalid",)),
            assumptions=base_assumptions,
            diagnostics=tuple(diagnostics),
            limitations=limitations,
            remediation_suggestions=tuple(remediations),
            created_at=_utc_now_iso(),
        )

    metrics = evaluate_pid_response(
        timestamps=arrays["timestamps"],
        setpoint=arrays["setpoint"],
        predicted_output=arrays["predicted_output"],
        control_output=arrays["control_output"],
        command_output=arrays["command_output"],
        step_index=step_index,
        output_unit=controller.output_unit,
        control_unit=controller.input_unit,
        time_unit=controller.time_unit,
        config=eval_cfg,
    )
    if not metrics.settled:
        diagnostics.append(
            f"响应未在仿真时长内进入并保持于 ±{metrics.settling_band_half_width:.6g} "
            f"{metrics.output_unit} 误差带（原因：{metrics.settling_status_reason}），"
            "settling_time 保持为 None。"
        )
        remediations.append(
            "可延长仿真时长或调整 PID 参数（尤其积分增益）以消除稳态偏差或加快收敛。"
        )
    if sat_summary is not None and sat_summary.any_saturated:
        diagnostics.append(
            f"仿真期间发生 {len(sat_summary.events)} 段控制量饱和"
            f"（共 {sat_summary.saturated_sample_count}/{sat_summary.total_sample_count} 点，"
            f"最大超限 {sat_summary.max_excess_over_limit:.6g} {controller.input_unit}）。"
        )

    stability_status: StabilityStatus = "settled" if metrics.settled else "unsettled"
    return PIDSimulationResult(
        simulation_id=f"pid-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=PID_BASELINE_METHOD,
        algorithm_version=PID_ALGORITHM_VERSION,
        evidence_level="control_simulation",
        hardware_written=False,
        model_validation_id=prov.model_validation_id,
        identification_id=prov.identification_id,
        fit_run_id=prov.fit_run_id,
        validation_run_id=prov.validation_run_id,
        model_status=prov.model_status,
        model_kind=prov.model_kind,
        model_ready_for_tuning=prov.model_ready_for_tuning,
        model=plant_model,
        controller=controller,
        scenario=scenario,
        initial_state_request=initial_state,
        resolved_initial_state=resolved_init,
        evaluation_config=eval_cfg,
        effective_duration=effective_duration,
        step_index=step_index,
        effective_step_time=effective_step_time,
        sample_count=valid_count,
        status="completed",
        stability_status=stability_status,
        settled=metrics.settled,
        rejection_reasons=(),
        metrics=metrics,
        saturation=sat_summary,
        timestamps=arrays["timestamps"],
        setpoint=arrays["setpoint"],
        predicted_output=arrays["predicted_output"],
        error=arrays["error"],
        proportional_term=arrays["proportional_term"],
        integral_term=arrays["integral_term"],
        derivative_term=arrays["derivative_term"],
        command_output=arrays["command_output"],
        control_output=arrays["control_output"],
        saturated=arrays["saturated"],
        saturated_high=arrays["saturated_high"],
        saturated_low=arrays["saturated_low"],
        quality_flags=prov.quality_flags,
        assumptions=base_assumptions,
        diagnostics=tuple(diagnostics),
        limitations=limitations,
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
    )


def simulate_pid_baseline(
    *,
    run_id: str,
    experiment_name: str,
    model_validation: ModelGateInput,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    evaluation: MetricEvaluationConfig | None = None,
    model: FirstOrderModel | None = None,
) -> PIDSimulationResult:
    """在通过 T06 留出验证的一阶对象模型上仿真离散并联 PID 基线并核算评价指标。"""
    if not isinstance(controller, PIDControllerDefinition):
        raise ValueError("controller 必须为 PIDControllerDefinition 实例")
    if not isinstance(scenario, PIDScenario):
        raise ValueError("scenario 必须为 PIDScenario 实例")
    if not isinstance(initial_state, PIDInitialState):
        raise ValueError("initial_state 必须为 PIDInitialState 实例")
    eval_cfg = evaluation if evaluation is not None else MetricEvaluationConfig()
    if not isinstance(eval_cfg, MetricEvaluationConfig):
        raise ValueError("evaluation 必须为 MetricEvaluationConfig 实例")
    if model is not None and not isinstance(model, FirstOrderModel):
        raise ValueError("model 必须为 FirstOrderModel 或 None")

    prov = _extract_provenance(model_validation)
    plant_model, reasons, diagnostics, remediations = _check_t06_validation_gate(
        model_validation, model
    )
    if plant_model is not None:
        _check_units_and_direction(
            plant_model, controller, scenario, initial_state, reasons, diagnostics, remediations
        )

    if reasons or plant_model is None:
        return _make_blocked_result(
            run_id=run_id,
            experiment_name=experiment_name,
            prov=prov,
            controller=controller,
            scenario=scenario,
            initial_state=initial_state,
            evaluation_config=eval_cfg,
            reasons=reasons,
            diagnostics=diagnostics,
            remediations=remediations,
        )

    timestamps, step_index, effective_duration, grid_diags = _resolve_time_grid(
        scenario, controller
    )
    diagnostics.extend(grid_diags)
    return _execute_validated_pid_simulation(
        run_id=run_id,
        experiment_name=experiment_name,
        prov=prov,
        plant_model=plant_model,
        controller=controller,
        scenario=scenario,
        initial_state=initial_state,
        eval_cfg=eval_cfg,
        timestamps=timestamps,
        step_index=step_index,
        effective_duration=effective_duration,
        base_diagnostics=diagnostics,
    )


def resolve_pid_time_grid(
    scenario: PIDScenario,
    controller: PIDControllerDefinition,
) -> tuple[np.ndarray, int, float, list[str]]:
    """公开离散 PID 仿真时间网格解析入口。"""
    return _resolve_time_grid(scenario, controller)


def resimulate_pid_closed_loop(
    *,
    model: FirstOrderModel,
    controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    timestamps: np.ndarray,
    step_index: int,
) -> tuple[dict[str, np.ndarray], ResolvedPIDInitialState, int, int | None, list[str]]:
    """公开离散并联 PID 闭环轨迹独立复算入口（仅离线控制仿真，零硬件访问）。"""
    return _run_closed_loop_simulation(
        model=model,
        controller=controller,
        scenario=scenario,
        initial_state=initial_state,
        timestamps=timestamps,
        step_index=step_index,
    )
