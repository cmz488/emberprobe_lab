"""录制与窗口数据的可追溯预处理与自定义分析接口（A6）。"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

import numpy as np
from scipy import signal as scipy_signal

from emberlab.data import QualityFlag
from emberlab.window import (
    ChannelSeries,
    Window,
    freeze_value,
    merge_quality_flags,
    thaw_value,
)

PREPROCESSING_ALGORITHM_VERSION = "0.1.0"
BaselineMode = Literal["mean", "first_n", "value"]


def _readonly_copy(arr: np.ndarray) -> np.ndarray:
    """生成只读 NumPy 数组副本，确保预处理输出不可被外部篡改。"""
    copy = np.array(arr, copy=True)
    copy.flags.writeable = False
    return copy


def _float_list_json(arr: np.ndarray) -> list[float | None]:
    """将含 NaN 的浮点数组转为兼容严格 JSON 的列表。"""
    return [None if not math.isfinite(float(v)) else float(v) for v in arr.tolist()]


def _extract_float_series(
    series: ChannelSeries,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
    """将 ChannelSeries 安全提取为 float64 数组与掩码，分离无法换算的超大整数。"""
    n = series.sample_count
    ts = np.asarray(series.timestamps, dtype=np.float64)
    missing = np.asarray(series.missing_mask, dtype=np.bool_)
    raw_valid = np.asarray(series.valid_mask, dtype=np.bool_)

    vals = np.full(n, np.nan, dtype=np.float64)
    valid = np.zeros(n, dtype=np.bool_)
    unconvertible = 0

    for idx, raw in enumerate(series.raw_values):
        if missing[idx] or not raw_valid[idx] or raw is None:
            continue
        try:
            num = float(raw)
        except OverflowError:
            unconvertible += 1
            continue
        if not math.isfinite(num):
            unconvertible += 1
            continue
        vals[idx] = num
        valid[idx] = True
    return (ts, vals, valid, missing, unconvertible)


def _base_diagnostics_and_flags(
    series: ChannelSeries,
    *,
    has_discontinuity: bool,
    unconvertible: int,
) -> tuple[list[QualityFlag], list[str]]:
    """收集预处理前的通道缺失、无效、断点与未知单位诊断信息。"""
    flags: list[QualityFlag] = []
    diags: list[str] = []
    if series.missing_count > 0:
        flags.append("missing")
        diags.append(f"输入存在 {series.missing_count} 条缺失样本，预处理未执行静默补零或插值。")
    invalid_total = series.invalid_count + unconvertible
    if invalid_total > 0:
        flags.append("invalid")
        diags.append(f"输入存在 {invalid_total} 条无效或不可换算样本，已从计算中排除。")
    if has_discontinuity:
        flags.append("discontinuous")
        diags.append("输入窗口包含采样断点，请结合边界分段核验预处理结果。")
    if series.channel.unit is None:
        diags.append("通道缺少已确认单位，输出不附加物理量纲。")
    return (flags, diags)


def _finalize_flags(flags: Sequence[QualityFlag]) -> tuple[QualityFlag, ...]:
    """规整质量标记列表，无异常时标记为 valid。"""
    merged = merge_quality_flags(flags, ())
    return merged if merged else ("valid",)


@dataclass(frozen=True)
class PreprocessedSeries:
    """单通道预处理结果，保留只读数组、参数、质量标记、假设与诊断。"""

    channel_id: str
    method: str
    algorithm_version: str
    unit: str | None
    timestamps: np.ndarray
    values: np.ndarray
    valid_mask: np.ndarray
    missing_mask: np.ndarray
    sample_count: int
    valid_count: int
    missing_count: int
    parameters: Mapping[str, object]
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    source_window_snapshot_id: str | None = None

    def __post_init__(self) -> None:
        """冻结输出数组与参数字典，防止结果被就地修改。"""
        object.__setattr__(self, "timestamps", _readonly_copy(self.timestamps))
        object.__setattr__(self, "values", _readonly_copy(self.values))
        object.__setattr__(self, "valid_mask", _readonly_copy(self.valid_mask))
        object.__setattr__(self, "missing_mask", _readonly_copy(self.missing_mask))
        object.__setattr__(self, "parameters", freeze_value(dict(self.parameters)))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    def to_numpy(self, *, valid_only: bool = False) -> dict[str, np.ndarray]:
        """导出只读 NumPy 数组视图，与 ChannelSeries.to_numpy 保持一致结构。"""
        if not valid_only:
            return {
                "timestamps": self.timestamps,
                "values": self.values,
                "valid": self.valid_mask,
                "missing": self.missing_mask,
            }
        mask = self.valid_mask
        return {
            "timestamps": _readonly_copy(self.timestamps[mask]),
            "values": _readonly_copy(self.values[mask]),
            "valid": _readonly_copy(self.valid_mask[mask]),
            "missing": _readonly_copy(self.missing_mask[mask]),
        }

    def to_dict(self) -> dict[str, object]:
        """转换为严格兼容 JSON 的字典表示。"""
        return {
            "channel_id": self.channel_id,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "unit": self.unit,
            "timestamps": _float_list_json(self.timestamps),
            "values": _float_list_json(self.values),
            "valid_mask": [bool(v) for v in self.valid_mask.tolist()],
            "missing_mask": [bool(v) for v in self.missing_mask.tolist()],
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "parameters": thaw_value(self.parameters),
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "source_window_snapshot_id": self.source_window_snapshot_id,
        }


@dataclass(frozen=True)
class CustomAnalysisResult:
    """自定义用户分析函数的可追溯结果，记录配置、单位、质量标记与输出。"""

    function_name: str
    method: str
    algorithm_version: str
    channels: tuple[str, ...]
    units: Mapping[str, str | None]
    config: Mapping[str, object]
    outputs: Mapping[str, object]
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    window_snapshot_id: str
    time_range: tuple[float, float] | None

    def __post_init__(self) -> None:
        """深度冻结输出、配置与单位映射。"""
        object.__setattr__(self, "channels", tuple(self.channels))
        object.__setattr__(self, "units", MappingProxyType(dict(self.units)))
        object.__setattr__(self, "config", freeze_value(dict(self.config)))
        object.__setattr__(self, "outputs", freeze_value(dict(self.outputs)))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    def to_dict(self) -> dict[str, object]:
        """转换为严格兼容 JSON 的字典表示。"""
        return {
            "function_name": self.function_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "channels": list(self.channels),
            "units": dict(self.units),
            "config": thaw_value(self.config),
            "outputs": thaw_value(self.outputs),
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "window_snapshot_id": self.window_snapshot_id,
            "time_range": list(self.time_range) if self.time_range is not None else None,
        }


def _build_empty_preprocessed(
    series: ChannelSeries,
    *,
    method: str,
    ts: np.ndarray,
    missing: np.ndarray,
    parameters: Mapping[str, object],
    flags: Sequence[QualityFlag],
    assumptions: Sequence[str],
    diagnostics: Sequence[str],
    window_snapshot_id: str | None,
) -> PreprocessedSeries:
    """构造全 NaN 且有效数为 0 的拒绝/样本不足预处理结果。"""
    n = ts.size
    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method=method,
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=np.full(n, np.nan, dtype=np.float64),
        valid_mask=np.zeros(n, dtype=np.bool_),
        missing_mask=missing,
        sample_count=n,
        valid_count=0,
        missing_count=int(np.count_nonzero(missing)),
        parameters=parameters,
        quality_flags=_finalize_flags(flags),
        assumptions=tuple(assumptions),
        diagnostics=tuple(diagnostics),
        source_window_snapshot_id=window_snapshot_id,
    )


def _validate_baseline_params(
    mode: BaselineMode,
    baseline_samples: int,
    baseline_value: float | None,
) -> None:
    """在检查样本数之前前置校验基线扣除模式及对应参数合法性。"""
    if mode == "mean":
        return
    if mode == "first_n":
        if isinstance(baseline_samples, bool) or not isinstance(baseline_samples, int):
            raise ValueError("baseline_samples 必须为正整数")
        if baseline_samples <= 0:
            raise ValueError("baseline_samples 必须为正整数")
        return
    if mode == "value":
        is_num = isinstance(baseline_value, (int, float)) and not isinstance(baseline_value, bool)
        if not is_num or not math.isfinite(float(baseline_value)):
            raise ValueError("mode='value' 时必须提供有限的 baseline_value")
        return
    raise ValueError(f"不支持的基线扣除模式：{mode}")


def _compute_baseline_offset(
    valid_vals: np.ndarray,
    *,
    mode: BaselineMode,
    baseline_samples: int,
    baseline_value: float | None,
) -> float:
    """按已校验的基线模式计算扣除偏置量。"""
    if mode == "mean":
        return float(np.mean(valid_vals))
    if mode == "first_n":
        count = min(int(baseline_samples), int(valid_vals.size))
        return float(np.mean(valid_vals[:count]))
    assert baseline_value is not None
    return float(baseline_value)


def remove_baseline(
    series: ChannelSeries,
    *,
    mode: BaselineMode = "mean",
    baseline_samples: int = 1,
    baseline_value: float | None = None,
    has_discontinuity: bool = False,
    window_snapshot_id: str | None = None,
) -> PreprocessedSeries:
    """对单通道有效样本执行基线扣除，缺失与无效点保持 NaN。"""
    _validate_baseline_params(mode, baseline_samples, baseline_value)
    ts, vals, valid, missing, unconv = _extract_float_series(series)
    flags, diags = _base_diagnostics_and_flags(
        series,
        has_discontinuity=has_discontinuity,
        unconvertible=unconv,
    )
    assumptions = (
        "仅对有效有限样本扣除基线偏置，缺失与无效样本保持 NaN。",
        "基线扣除保持原通道物理量纲不变。",
    )
    valid_vals = vals[valid]
    if valid_vals.size == 0:
        flags.append("insufficient")
        diags.append("有效样本数为 0，无法估计基线偏置。")
        return _build_empty_preprocessed(
            series,
            method="remove_baseline",
            ts=ts,
            missing=missing,
            parameters={"mode": mode, "baseline_offset": None},
            flags=flags,
            assumptions=assumptions,
            diagnostics=diags,
            window_snapshot_id=window_snapshot_id,
        )

    offset = _compute_baseline_offset(
        valid_vals,
        mode=mode,
        baseline_samples=baseline_samples,
        baseline_value=baseline_value,
    )
    out = np.full_like(vals, np.nan)
    out[valid] = vals[valid] - offset
    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method="remove_baseline",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=out,
        valid_mask=valid,
        missing_mask=missing,
        sample_count=int(ts.size),
        valid_count=int(np.count_nonzero(valid)),
        missing_count=int(np.count_nonzero(missing)),
        parameters={
            "mode": mode,
            "baseline_samples": baseline_samples if mode == "first_n" else None,
            "baseline_offset": offset,
        },
        quality_flags=_finalize_flags(flags),
        assumptions=assumptions,
        diagnostics=tuple(diags),
        source_window_snapshot_id=window_snapshot_id,
    )


def detrend_linear(
    series: ChannelSeries,
    *,
    has_discontinuity: bool = False,
    window_snapshot_id: str | None = None,
) -> PreprocessedSeries:
    """按原始时间戳对有效样本执行最小二乘线性去趋势，不插值缺失点。"""
    ts, vals, valid, missing, unconv = _extract_float_series(series)
    flags, diags = _base_diagnostics_and_flags(
        series,
        has_discontinuity=has_discontinuity,
        unconvertible=unconv,
    )
    assumptions = (
        "基于原始时间戳对有效样本做一阶线性最小二乘拟合后扣除趋势项。",
        "缺失与无效样本不参与拟合且保持 NaN。",
    )
    v_ts = ts[valid]
    v_vals = vals[valid]
    if v_vals.size < 2 or float(np.ptp(v_ts)) == 0.0:
        flags.append("insufficient")
        diags.append("有效样本不足 2 个或时间跨度为 0，无法执行线性去趋势。")
        return _build_empty_preprocessed(
            series,
            method="detrend_linear",
            ts=ts,
            missing=missing,
            parameters={"slope": None, "intercept": None},
            flags=flags,
            assumptions=assumptions,
            diagnostics=diags,
            window_snapshot_id=window_snapshot_id,
        )

    slope_arr = np.polyfit(v_ts, v_vals, deg=1)
    slope = float(slope_arr[0])
    intercept = float(slope_arr[1])
    out = np.full_like(vals, np.nan)
    out[valid] = v_vals - (slope * v_ts + intercept)
    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method="detrend_linear",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=out,
        valid_mask=valid,
        missing_mask=missing,
        sample_count=int(ts.size),
        valid_count=int(np.count_nonzero(valid)),
        missing_count=int(np.count_nonzero(missing)),
        parameters={"slope": slope, "intercept": intercept},
        quality_flags=_finalize_flags(flags),
        assumptions=assumptions,
        diagnostics=tuple(diags),
        source_window_snapshot_id=window_snapshot_id,
    )


def _window_bounds(idx: int, n: int, window_size: int, causal: bool) -> tuple[int, int]:
    """计算单个样本索引在因果或居中滑窗下的 [lo, hi) 边界。"""
    if causal:
        return (max(0, idx - window_size + 1), idx + 1)
    half_left = (window_size - 1) // 2
    half_right = window_size - 1 - half_left
    return (max(0, idx - half_left), min(n, idx + half_right + 1))


def moving_average(
    series: ChannelSeries,
    *,
    window_size: int = 3,
    causal: bool = True,
    has_discontinuity: bool = False,
    window_snapshot_id: str | None = None,
) -> PreprocessedSeries:
    """对单通道有效样本执行因果或居中滑动平均，原缺失/无效位置保持 NaN。"""
    if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size <= 0:
        raise ValueError("window_size 必须为正整数")

    ts, vals, valid, missing, unconv = _extract_float_series(series)
    flags, diags = _base_diagnostics_and_flags(
        series,
        has_discontinuity=has_discontinuity,
        unconvertible=unconv,
    )
    assumptions = (
        "仅对窗口内有效样本取算术平均，不向原缺失或无效位置填补插值。",
        f"滑窗长度 {window_size}，模式为{'因果' if causal else '居中'}。",
    )
    n = int(ts.size)
    if int(np.count_nonzero(valid)) == 0:
        flags.append("insufficient")
        diags.append("有效样本数为 0，无法计算滑动平均。")
        return _build_empty_preprocessed(
            series,
            method="moving_average",
            ts=ts,
            missing=missing,
            parameters={"window_size": window_size, "causal": causal},
            flags=flags,
            assumptions=assumptions,
            diagnostics=diags,
            window_snapshot_id=window_snapshot_id,
        )

    out = np.full(n, np.nan, dtype=np.float64)
    out_valid = np.zeros(n, dtype=np.bool_)
    for idx in range(n):
        if not valid[idx]:
            continue
        lo, hi = _window_bounds(idx, n, window_size, causal)
        slice_mask = valid[lo:hi]
        out[idx] = float(np.mean(vals[lo:hi][slice_mask]))
        out_valid[idx] = True

    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method="moving_average",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=out,
        valid_mask=out_valid,
        missing_mask=missing,
        sample_count=n,
        valid_count=int(np.count_nonzero(out_valid)),
        missing_count=int(np.count_nonzero(missing)),
        parameters={"window_size": window_size, "causal": causal},
        quality_flags=_finalize_flags(flags),
        assumptions=assumptions,
        diagnostics=tuple(diags),
        source_window_snapshot_id=window_snapshot_id,
    )


def _validate_lowpass_preconditions(
    series: ChannelSeries,
    *,
    cutoff_hz: float,
    order: int,
    sampling_interval: float | None,
    has_discontinuity: bool,
    valid: np.ndarray,
    missing: np.ndarray,
) -> tuple[float | None, list[QualityFlag], list[str]]:
    """校验低通滤波采样周期、奈奎斯特条件、连续性与最小样本数。"""
    extra_flags: list[QualityFlag] = []
    extra_diags: list[str] = []
    dt = sampling_interval if sampling_interval is not None else series.channel.expected_interval
    if dt is None or isinstance(dt, bool) or not math.isfinite(float(dt)) or float(dt) <= 0.0:
        extra_flags.append("invalid")
        extra_diags.append(
            "缺少有效采样间隔（expected_interval 或 sampling_interval），拒绝低通滤波。"
        )
        return (None, extra_flags, extra_diags)
    dt_val = float(dt)
    if has_discontinuity:
        extra_flags.extend(["discontinuous", "invalid"])
        extra_diags.append("输入存在采样断点，拒绝跨断点执行低通滤波。")
        return (None, extra_flags, extra_diags)
    if bool(np.any(missing)) or not bool(np.all(valid)):
        extra_flags.append("invalid")
        extra_diags.append("输入包含缺失或无效样本，低通滤波需要完整均匀有效序列，拒绝静默插值。")
        return (None, extra_flags, extra_diags)
    nyquist = 0.5 / dt_val
    if cutoff_hz <= 0.0 or cutoff_hz >= nyquist:
        extra_flags.append("invalid")
        extra_diags.append(
            f"截止频率 {cutoff_hz} Hz 不满足 0 < cutoff_hz < 奈奎斯特频率 ({nyquist:.4g} Hz)。"
        )
        return (None, extra_flags, extra_diags)
    min_len = max(3 * (order + 1) + 1, 6)
    if int(valid.size) < min_len:
        extra_flags.append("insufficient")
        extra_diags.append(f"样本数 {valid.size} 少于 {order} 阶滤波所需最少 {min_len} 点。")
        return (None, extra_flags, extra_diags)
    return (dt_val, extra_flags, extra_diags)


def lowpass_filter(
    series: ChannelSeries,
    *,
    cutoff_hz: float,
    order: int = 2,
    sampling_interval: float | None = None,
    zero_phase: bool = True,
    has_discontinuity: bool = False,
    window_snapshot_id: str | None = None,
) -> PreprocessedSeries:
    """使用 SciPy Butterworth 滤波器执行低通滤波，前置条件不满足时明确拒绝。"""
    if isinstance(order, bool) or not isinstance(order, int) or order <= 0:
        raise ValueError("order 必须为正整数")
    if isinstance(cutoff_hz, bool) or not math.isfinite(float(cutoff_hz)):
        raise ValueError("cutoff_hz 必须为有限数值")

    ts, vals, valid, missing, unconv = _extract_float_series(series)
    flags, diags = _base_diagnostics_and_flags(
        series,
        has_discontinuity=has_discontinuity,
        unconvertible=unconv,
    )
    assumptions = (
        "假设输入为无断点、无缺失的近似均匀采样序列。",
        f"采用 {order} 阶 Butterworth {'零相位 filtfilt' if zero_phase else '因果 lfilter'} 滤波。",
    )
    dt_val, pre_flags, pre_diags = _validate_lowpass_preconditions(
        series,
        cutoff_hz=float(cutoff_hz),
        order=order,
        sampling_interval=sampling_interval,
        has_discontinuity=has_discontinuity,
        valid=valid,
        missing=missing,
    )
    flags.extend(pre_flags)
    diags.extend(pre_diags)
    params: dict[str, object] = {
        "cutoff_hz": float(cutoff_hz),
        "order": order,
        "sampling_interval": dt_val,
        "zero_phase": zero_phase,
    }
    if dt_val is None:
        return _build_empty_preprocessed(
            series,
            method="lowpass_filter",
            ts=ts,
            missing=missing,
            parameters=params,
            flags=flags,
            assumptions=assumptions,
            diagnostics=diags,
            window_snapshot_id=window_snapshot_id,
        )

    wn = float(cutoff_hz) / (0.5 / dt_val)
    b_coef, a_coef = scipy_signal.butter(order, wn, btype="low", analog=False)
    filtered = (
        scipy_signal.filtfilt(b_coef, a_coef, vals)
        if zero_phase
        else scipy_signal.lfilter(b_coef, a_coef, vals)
    )
    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method="lowpass_filter",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=np.asarray(filtered, dtype=np.float64),
        valid_mask=valid,
        missing_mask=missing,
        sample_count=int(ts.size),
        valid_count=int(np.count_nonzero(valid)),
        missing_count=int(np.count_nonzero(missing)),
        parameters=params,
        quality_flags=_finalize_flags(flags),
        assumptions=assumptions,
        diagnostics=tuple(diags),
        source_window_snapshot_id=window_snapshot_id,
    )


def mask_outliers_mad(
    series: ChannelSeries,
    *,
    threshold: float = 3.5,
    has_discontinuity: bool = False,
    window_snapshot_id: str | None = None,
) -> PreprocessedSeries:
    """基于稳健中位数绝对偏差（MAD）掩蔽离群尖峰，不篡改原始序列。"""
    if isinstance(threshold, bool) or not math.isfinite(float(threshold)) or float(threshold) <= 0:
        raise ValueError("threshold 必须为正有限数值")

    ts, vals, valid, missing, unconv = _extract_float_series(series)
    flags, diags = _base_diagnostics_and_flags(
        series,
        has_discontinuity=has_discontinuity,
        unconvertible=unconv,
    )
    assumptions = (
        "使用修正 Z 分数 0.6745 * |x - median| / MAD 识别离群点并置为 NaN。",
        "MAD 为 0（多数样本恒定）时按与中位数是否严格不等判定尖峰离群点。",
    )
    v_vals = vals[valid]
    if v_vals.size < 3:
        flags.append("insufficient")
        diags.append("有效样本不足 3 个，无法稳健估计 MAD 离群阈值。")
        return _build_empty_preprocessed(
            series,
            method="mask_outliers_mad",
            ts=ts,
            missing=missing,
            parameters={"threshold": float(threshold), "outlier_count": 0},
            flags=flags,
            assumptions=assumptions,
            diagnostics=diags,
            window_snapshot_id=window_snapshot_id,
        )

    median = float(np.median(v_vals))
    abs_dev = np.abs(vals - median)
    mad = float(np.median(abs_dev[valid]))
    if mad == 0.0:
        is_outlier = valid & (abs_dev > 0.0)
    else:
        modified_z = 0.6744897501960817 * abs_dev / mad
        is_outlier = valid & (modified_z > float(threshold))

    outlier_count = int(np.count_nonzero(is_outlier))
    out = vals.copy()
    out[is_outlier] = np.nan
    out_valid = valid & (~is_outlier)
    if outlier_count > 0:
        diags.append(f"检测到 {outlier_count} 个 MAD 离群样本，已在预处理输出中掩蔽为 NaN。")

    return PreprocessedSeries(
        channel_id=series.channel.channel_id,
        method="mask_outliers_mad",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        unit=series.channel.unit,
        timestamps=ts,
        values=out,
        valid_mask=out_valid,
        missing_mask=missing,
        sample_count=int(ts.size),
        valid_count=int(np.count_nonzero(out_valid)),
        missing_count=int(np.count_nonzero(missing)),
        parameters={
            "threshold": float(threshold),
            "median": median,
            "mad": mad,
            "outlier_count": outlier_count,
        },
        quality_flags=_finalize_flags(flags),
        assumptions=assumptions,
        diagnostics=tuple(diags),
        source_window_snapshot_id=window_snapshot_id,
    )


def _resolve_custom_channels(
    window: Window,
    channels: Sequence[str] | None,
) -> tuple[str, ...]:
    """校验自定义分析请求的通道均存在于冻结窗口内。"""
    if channels is None:
        return tuple(window.series.keys())
    if isinstance(channels, str):
        raise ValueError("channels 必须为通道标识序列而非单个字符串")
    selected = tuple(dict.fromkeys(channels))
    if not selected:
        raise ValueError("channels 不能为空序列")
    unknown = [cid for cid in selected if cid not in window.series]
    if unknown:
        raise ValueError(f"冻结窗口不包含指定通道：{', '.join(unknown)}")
    return selected


def _collect_window_diagnostics(
    window: Window,
    selected_ids: tuple[str, ...],
) -> tuple[dict[str, str | None], list[QualityFlag], list[str], tuple[float, float] | None]:
    """汇总所选通道的单位、质量标记、缺失/无效诊断与时间区间。"""
    units: dict[str, str | None] = {}
    flags: list[QualityFlag] = []
    diags: list[str] = []
    t_mins: list[float] = []
    t_maxs: list[float] = []

    if any(b.kind == "discontinuous" for b in window.boundaries):
        flags.append("discontinuous")
        diags.append("冻结窗口包含采样断点，自定义分析结果须结合边界核验。")
    if "stale" in window.quality_flags:
        flags.append("stale")

    for cid in selected_ids:
        series = window.series[cid]
        units[cid] = series.channel.unit
        if series.channel.unit is None:
            diags.append(f"[{cid}] 通道缺少已确认单位。")
        if series.missing_count > 0:
            flags.append("missing")
            diags.append(f"[{cid}] 存在 {series.missing_count} 条缺失样本。")
        if series.invalid_count > 0:
            flags.append("invalid")
            diags.append(f"[{cid}] 存在 {series.invalid_count} 条无效样本。")
        if series.valid_count == 0:
            flags.append("insufficient")
            diags.append(f"[{cid}] 有效样本数为 0。")
        if series.time_range is not None:
            t_mins.append(series.time_range[0])
            t_maxs.append(series.time_range[1])

    time_range = (min(t_mins), max(t_maxs)) if t_mins else None
    return (units, flags, diags, time_range)


def apply_custom_analysis(
    window: Window,
    fn: Callable[[Window, dict[str, object]], Mapping[str, object]],
    *,
    config: Mapping[str, object] | None = None,
    channels: Sequence[str] | None = None,
    name: str | None = None,
) -> CustomAnalysisResult:
    """在不可变冻结窗口上执行自定义分析函数，并附带完整单位、质量与配置溯源。"""
    if not callable(fn):
        raise ValueError("fn 必须为可调用对象")

    selected_ids = _resolve_custom_channels(window, channels)
    cfg_snapshot: dict[str, object] = copy.deepcopy(dict(config)) if config is not None else {}
    default_fn_name = getattr(fn, "__name__", "custom_fn")
    fn_name = name.strip() if isinstance(name, str) and name.strip() else default_fn_name

    raw_output = fn(window, copy.deepcopy(cfg_snapshot))
    if not isinstance(raw_output, Mapping):
        raise ValueError("自定义分析函数返回值必须为可 JSON 序列化的 Mapping")
    try:
        json.dumps(dict(raw_output), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"自定义分析返回值包含非 JSON 或非有限数值：{exc}") from exc

    units, flags, diags, time_range = _collect_window_diagnostics(window, selected_ids)
    return CustomAnalysisResult(
        function_name=fn_name,
        method="custom_analysis",
        algorithm_version=PREPROCESSING_ALGORITHM_VERSION,
        channels=selected_ids,
        units=units,
        config=cfg_snapshot,
        outputs=copy.deepcopy(dict(raw_output)),
        quality_flags=_finalize_flags(flags),
        assumptions=(
            "自定义函数直接消费冻结窗口只读数据，原始样本未被原地修改。",
            "输出结构与物理意义由调用方函数定义，窗口质量与单位诊断已自动附加。",
        ),
        diagnostics=tuple(diags),
        window_snapshot_id=window.snapshot_id,
        time_range=time_range,
    )
