"""预处理与自定义分析数值准确度、容差及限制说明测试（T15 / A6）。"""

from __future__ import annotations

import math

import numpy as np
import pytest

import emberlab


def _make_series_window(
    values: list[float | None],
    *,
    dt: float = 0.01,
    unit: str | None = "degC",
    valid_flags: list[bool] | None = None,
    missing_flags: list[bool] | None = None,
    discontinuous: bool = False,
    expected_interval: float | None = 0.01,
) -> tuple[emberlab.Run, emberlab.Window]:
    """构造单通道测试录制数据集并冻结不可变窗口。"""
    session = emberlab.Session(
        session_id="sess-preproc",
        source_id="recording://preproc-synth",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch = emberlab.Channel(
        channel_id="sig",
        name="测试信号",
        variable="test.sig",
        value_type="float64",
        unit=unit,
        observed_since=0.0,
        expected_interval=expected_interval,
    )
    samples: list[emberlab.Sample] = []
    for idx, val in enumerate(values):
        is_missing = missing_flags[idx] if missing_flags is not None else (val is None)
        is_valid = valid_flags[idx] if valid_flags is not None else (not is_missing)
        samples.append(
            emberlab.Sample(
                channel_id="sig",
                timestamp=round(idx * dt, 9),
                value=val,
                valid=is_valid,
                missing=is_missing,
            )
        )
    batch = emberlab.Batch(
        batch_seq=1,
        session_id="sess-preproc",
        samples=tuple(samples),
        discontinuous=discontinuous,
        boundary_reason="test_gap" if discontinuous else None,
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="preproc-synth",
        source_ref="memory://preproc-synth",
        session=session,
        channels={"sig": ch},
        batches=(batch,),
    )
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="preproc-test")
    return (run, run.freeze_window())


def test_remove_baseline_and_detrend_linear_match_preregistered_reference() -> None:
    """基线扣除与线性去趋势应在预登记容差内还原真值，并保留缺失掩码与单位。"""
    # 预登记真值：y(t) = 10.0 + 2.5 * t，在 t=0..0.4s，步长 0.1s
    vals: list[float | None] = [10.0, 10.25, None, 10.75, 11.0]
    _run, window = _make_series_window(vals, dt=0.1, unit="degC", expected_interval=0.1)
    series = window.series["sig"]

    # 1. 首样本基线扣除：应减去 10.0，缺失点保持 NaN 且不静默补零
    baselined = emberlab.remove_baseline(
        series,
        mode="first_n",
        baseline_samples=1,
        window_snapshot_id=window.snapshot_id,
    )
    assert baselined.unit == "degC"
    assert baselined.parameters["baseline_offset"] == pytest.approx(10.0, abs=1e-12)
    assert baselined.valid_count == 4
    assert baselined.missing_count == 1
    assert "missing" in baselined.quality_flags
    assert baselined.values[0] == pytest.approx(0.0, abs=1e-12)
    assert baselined.values[1] == pytest.approx(0.25, abs=1e-12)
    assert math.isnan(float(baselined.values[2]))
    assert baselined.values[3] == pytest.approx(0.75, abs=1e-12)
    assert baselined.values[4] == pytest.approx(1.0, abs=1e-12)

    # 2. 线性去趋势：纯线性斜坡去趋势后所有有效点残差应为 0（容差 1e-10）
    detrended = emberlab.detrend_linear(series, window_snapshot_id=window.snapshot_id)
    assert detrended.unit == "degC"
    assert detrended.parameters["slope"] == pytest.approx(2.5, abs=1e-10)
    assert detrended.parameters["intercept"] == pytest.approx(10.0, abs=1e-10)
    valid_vals = detrended.values[detrended.valid_mask]
    assert np.allclose(valid_vals, 0.0, atol=1e-10)
    assert math.isnan(float(detrended.values[2]))

    # 3. 有效样本不足 2 个时，线性去趋势应明确标记 insufficient
    _r2, tiny_win = _make_series_window([5.0], dt=0.1, unit=None, expected_interval=None)
    insufficient = emberlab.detrend_linear(tiny_win.series["sig"])
    assert "insufficient" in insufficient.quality_flags
    assert any("不足" in msg for msg in insufficient.diagnostics)
    assert any("单位" in msg for msg in insufficient.diagnostics)


def test_moving_average_and_mad_outlier_masking_match_hand_calculated_values() -> None:
    """滑动平均与 MAD 异常值掩码应通过独立手算参考值，不篡改原始序列。"""
    # 预登记序列：[2, 4, 6, 8, 10]，因果 3 点均值应为 [2, 3, 4, 6, 8]
    _run, window = _make_series_window([2.0, 4.0, 6.0, 8.0, 10.0], dt=0.1, unit="V")
    ma = emberlab.moving_average(window.series["sig"], window_size=3, causal=True)
    assert ma.unit == "V"
    assert ma.quality_flags == ("valid",)
    assert np.allclose(ma.values, [2.0, 3.0, 4.0, 6.0, 8.0], atol=1e-12)

    # 含已知离群尖峰 100.0 的平稳序列
    noisy = [10.0, 10.1, 9.9, 10.0, 100.0, 10.1, 9.9, 10.0]
    _run2, win2 = _make_series_window(noisy, dt=0.05, unit="degC")
    masked = emberlab.mask_outliers_mad(win2.series["sig"], threshold=3.5)
    assert masked.valid_count == 7
    assert bool(masked.valid_mask[4]) is False
    assert math.isnan(float(masked.values[4]))
    assert masked.parameters["outlier_count"] == 1
    assert any("离群" in msg for msg in masked.diagnostics)
    # 原始冻结窗口不被篡改
    assert win2.series["sig"].raw_values[4] == pytest.approx(100.0)


def test_lowpass_filter_attenuates_high_freq_and_rejects_invalid_conditions() -> None:
    """低通滤波应在通带保幅、阻带衰减，并在断点/缺采样周期/超奈奎斯特时拒绝伪造结果。"""
    fs = 100.0
    dt = 1.0 / fs
    t = np.arange(0, 400) * dt
    # 1 Hz 有效正弦（幅值 2.0）叠加 25 Hz 高频噪声（幅值 1.0）
    clean = 2.0 * np.sin(2.0 * math.pi * 1.0 * t)
    noisy = clean + 1.0 * np.sin(2.0 * math.pi * 25.0 * t)

    _run, win = _make_series_window(
        [float(x) for x in noisy],
        dt=dt,
        unit="rad/s",
        expected_interval=dt,
    )
    filtered = emberlab.lowpass_filter(
        win.series["sig"],
        cutoff_hz=5.0,
        order=3,
        zero_phase=True,
    )
    assert filtered.unit == "rad/s"
    assert filtered.quality_flags == ("valid",)
    # 取中段避开边界瞬态，验证与 1 Hz 真值 RMSE < 0.08
    mid_err = filtered.values[50:350] - clean[50:350]
    rmse = float(np.sqrt(np.mean(mid_err**2)))
    assert rmse < 0.08

    # 1. 超过奈奎斯特频率（cutoff >= fs/2）必须明确拒绝
    bad_nyq = emberlab.lowpass_filter(win.series["sig"], cutoff_hz=60.0)
    assert "invalid" in bad_nyq.quality_flags
    assert bad_nyq.valid_count == 0
    assert any("奈奎斯特" in msg for msg in bad_nyq.diagnostics)

    # 2. 存在采样断点时拒绝跨断点滤波
    _r_disc, win_disc = _make_series_window(
        [float(x) for x in noisy[:60]],
        dt=dt,
        expected_interval=dt,
        discontinuous=True,
    )
    disc_res = emberlab.lowpass_filter(
        win_disc.series["sig"],
        cutoff_hz=5.0,
        has_discontinuity=True,
    )
    assert "discontinuous" in disc_res.quality_flags
    assert "invalid" in disc_res.quality_flags
    assert disc_res.valid_count == 0

    # 3. 缺少期望采样间隔且未显式提供 sampling_interval 时拒绝滤波
    _r_no_dt, win_no_dt = _make_series_window(
        [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        dt=0.1,
        expected_interval=None,
    )
    no_dt_res = emberlab.lowpass_filter(win_no_dt.series["sig"], cutoff_hz=1.0)
    assert "invalid" in no_dt_res.quality_flags
    assert any("采样间隔" in msg for msg in no_dt_res.diagnostics)


def test_apply_custom_analysis_on_recorded_sample_preserves_provenance_and_limitations() -> None:
    """对内置录制样例运行自定义分析函数，核对数值容差、单位与缺测/无效诊断。"""
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="custom-fn-check")
    window = run.freeze_window(channels=["temperature", "voltage"])

    def compute_thermal_rise_rate(
        win: emberlab.Window,
        cfg: dict[str, object],
    ) -> dict[str, object]:
        scale = float(cfg.get("scale", 1.0))
        arrays = win.series["temperature"].to_numpy()
        valid = arrays["valid"]
        valid_ts = arrays["timestamps"][valid]
        valid_vals = arrays["values"][valid]
        slope = float((valid_vals[-1] - valid_vals[0]) / (valid_ts[-1] - valid_ts[0]))
        return {
            "delta_temperature": float(valid_vals[-1] - valid_vals[0]),
            "rise_rate_degc_per_s": slope * scale,
            "valid_samples": int(valid_vals.size),
        }

    result = emberlab.apply_custom_analysis(
        window,
        compute_thermal_rise_rate,
        config={"scale": 1.0},
        channels=["temperature", "voltage"],
    )
    assert result.function_name == "compute_thermal_rise_rate"
    assert result.window_snapshot_id == window.snapshot_id
    assert result.units["temperature"] == "degC"
    assert result.units["voltage"] == "V"
    # 20.0 -> 30.0 历时 0.5s，升温速率精确定为 20.0 degC/s
    assert result.outputs["delta_temperature"] == pytest.approx(10.0, abs=1e-12)
    assert result.outputs["rise_rate_degc_per_s"] == pytest.approx(20.0, abs=1e-12)
    assert result.outputs["valid_samples"] == 6
    # voltage 通道包含缺失与无效点，诊断与质量标记必须如实保留
    assert "missing" in result.quality_flags
    assert "invalid" in result.quality_flags
    assert any("voltage" in msg for msg in result.diagnostics)


def test_remove_baseline_validates_params_even_when_all_samples_missing_or_invalid() -> None:
    """全缺失或全无效序列上，remove_baseline 仍须前置校验非法参数而非静默返回 insufficient。"""
    _run, empty_win = _make_series_window([None, None, None], dt=0.1, unit="degC")
    series = empty_win.series["sig"]

    with pytest.raises(ValueError, match="基线扣除模式"):
        emberlab.remove_baseline(series, mode="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="baseline_samples"):
        emberlab.remove_baseline(series, mode="first_n", baseline_samples=0)
    with pytest.raises(ValueError, match="baseline_samples"):
        emberlab.remove_baseline(series, mode="first_n", baseline_samples=True)
    with pytest.raises(ValueError, match="baseline_value"):
        emberlab.remove_baseline(series, mode="value", baseline_value=None)
    with pytest.raises(ValueError, match="baseline_value"):
        emberlab.remove_baseline(series, mode="value", baseline_value=float("nan"))
    with pytest.raises(ValueError, match="baseline_value"):
        emberlab.remove_baseline(series, mode="value", baseline_value=True)

    # 合法参数在全缺失输入上应如实返回 insufficient
    valid_res = emberlab.remove_baseline(series, mode="mean")
    assert "insufficient" in valid_res.quality_flags
    assert valid_res.valid_count == 0


def test_apply_custom_analysis_deep_copies_nested_config_against_mutation() -> None:
    """自定义函数修改嵌套配置副本不得污染调用方原始配置或结果快照中的配置。"""
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="deepcopy-cfg")
    window = run.freeze_window(channels=["temperature"])

    caller_cfg: dict[str, object] = {"nested": {"k": 1}, "items": [1, 2]}

    def mutating_fn(_win: emberlab.Window, cfg: dict[str, object]) -> dict[str, object]:
        nested = cfg["nested"]
        items = cfg["items"]
        assert isinstance(nested, dict) and isinstance(items, list)
        nested["k"] = 999
        items.append(3)
        return {"seen": nested["k"]}

    result = emberlab.apply_custom_analysis(window, mutating_fn, config=caller_cfg)
    assert result.outputs == {"seen": 999}
    assert caller_cfg == {"nested": {"k": 1}, "items": [1, 2]}
    assert result.config["nested"]["k"] == 1
    assert result.config["items"] == (1, 2)
