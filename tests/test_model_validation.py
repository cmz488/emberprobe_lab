"""独立留出模型验证公开接口接缝测试（Issue #7 / v0.1 T06）。"""

from __future__ import annotations

import math

import numpy as np
import pytest

import emberlab


def _analytical_first_order_piecewise(
    timestamps: list[float],
    inputs: list[float],
    *,
    y_init: float,
    u_base: float,
    y_base: float,
    gain: float,
    tau: float,
) -> list[float]:
    """独立解析求解分段常值输入的一阶连续对象响应真值，用于留出预测基准核算。"""
    y_vals = [y_init]
    for idx in range(len(timestamps) - 1):
        dt = timestamps[idx + 1] - timestamps[idx]
        y_eq = y_base + gain * (inputs[idx] - u_base)
        y_next = y_eq + (y_vals[-1] - y_eq) * math.exp(-dt / tau)
        y_vals.append(y_next)
    return y_vals


def _make_thermal_source(
    timestamps: list[float],
    u_phys: list[float],
    y_phys: list[float],
    *,
    session_id: str,
    dataset_id: str,
    source_ref: str | None = None,
    time_unit: str = "s",
    input_unit: str = "%",
    output_unit: str = "degC",
    input_scale: float = 0.1,
    input_offset: float = 0.0,
    output_scale: float = 0.05,
    output_offset: float = -25.0,
    dt: float | None = 0.1,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造带原始通道计数与已确认 TOML 换算的一阶加热块录制夹具。"""
    samples: list[emberlab.Sample] = []
    for ts, u_val, y_val in zip(timestamps, u_phys, y_phys, strict=True):
        raw_u = int(round((u_val - input_offset) / input_scale))
        raw_y = (y_val - output_offset) / output_scale
        samples.append(emberlab.Sample(channel_id="pwm_raw", timestamp=ts, value=raw_u))
        samples.append(emberlab.Sample(channel_id="temp_adc", timestamp=ts, value=raw_y))

    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit=time_unit,
        status="closed",
        firmware="stm32f4-thermal-demo@0.1.0",
    )
    channels = {
        "pwm_raw": emberlab.Channel(
            channel_id="pwm_raw",
            name="加热器 PWM 计数",
            variable="ctrl.heater_ccr",
            value_type="int32",
            unit=None,
            observed_since=timestamps[0],
            expected_interval=dt,
        ),
        "temp_adc": emberlab.Channel(
            channel_id="temp_adc",
            name="加热块温度 ADC",
            variable="sensor.block_temp_adc",
            value_type="float64",
            unit=None,
            observed_since=timestamps[0],
            expected_interval=dt,
        ),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id=dataset_id,
        source_ref=source_ref or f"memory://{dataset_id}",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session_id,
                received_at=timestamps[-1] + (dt or 0.1),
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "pwm_raw": {
                    "variable": "ctrl.heater_ccr",
                    "name": "加热器占空比",
                    "quantity": "duty_cycle",
                    "unit": input_unit,
                    "scale": input_scale,
                    "offset": input_offset,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                    "evidence": "tim1_arr_1000",
                },
                "temp_out": {
                    "variable": "sensor.block_temp_adc",
                    "name": "加热块温度",
                    "quantity": "temperature",
                    "unit": output_unit,
                    "scale": output_scale,
                    "offset": output_offset,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "ntc_cal_2026",
                },
            },
        },
        source_ref=f"memory://{dataset_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def test_cross_run_holdout_validation_passes_and_unlocks_tuning() -> None:
    """S1：跨 Run 独立留出记录验证一阶模型，输出预测曲线、残差、RMSE、偏差并允许进入整定。"""
    gain = 0.8
    tau = 2.0
    u_base = 10.0
    y_base = 25.0

    # 运行 1（拟合段）：单阶跃 10% -> 60%
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_fit = _analytical_first_order_piecewise(
        ts_fit,
        u_fit,
        y_init=y_base,
        u_base=u_base,
        y_base=y_base,
        gain=gain,
        tau=tau,
    )
    fit_source, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-thermal-fit-001",
        dataset_id="dataset-thermal-fit-001",
    )
    fit_run = emberlab.create_run(fit_source, name="thermal-fit")
    fit_window = fit_run.freeze_window()
    fit_io = fit_run.validate_io(
        fit_window,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.status == "unvalidated"
    assert identified.ready_for_tuning is False

    # 运行 2（独立留出段）：多阶跃 20% -> 50% -> 30%，叠加轻微确定性传感器观测误差
    ts_val = [round(i * 0.1, 6) for i in range(141)]
    u_val = [20.0 if t < 1.0 else (50.0 if t < 7.0 else 30.0) for t in ts_val]
    y_val_true = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=y_base + gain * (20.0 - u_base),
        u_base=u_base,
        y_base=y_base,
        gain=gain,
        tau=tau,
    )
    rng = np.random.default_rng(20261226)
    noise = rng.normal(0.0, 0.08, size=len(y_val_true))
    y_val_meas = [float(v + e) for v, e in zip(y_val_true, noise, strict=True)]

    val_source, val_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_val_meas,
        session_id="sess-thermal-holdout-002",
        dataset_id="dataset-thermal-holdout-002",
    )
    val_run = emberlab.create_run(val_source, name="thermal-holdout-check")
    val_window = val_run.freeze_window()
    val_io = val_run.validate_io(
        val_window,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )

    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://thermal-bench-v1/a12-thresholds",
        max_abs_error=0.8,
        min_r2=0.98,
    )

    result = val_run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="model_steady_state",
    )

    assert result.status == "validated"
    assert result.is_complete_plant_model is True
    assert result.ready_for_tuning is True
    assert result.rejection_reasons == ()
    assert result.tuning_block_reasons == ()
    assert result.model_kind == "first_order_io"

    assert result.run_id == val_run.run_id
    assert result.fit_run_id == fit_run.run_id
    assert result.identification_id == identified.identification_id
    assert result.fit_io_validation_id == fit_io.validation_id
    assert result.validation_io_id == val_io.validation_id
    assert result.overlap.independent_runs is True
    assert result.overlap.same_source_stream is False
    assert result.overlap.overlap_detected is False
    assert result.overlap.leakage_detected is False

    assert result.predicted_output is not None
    assert result.residuals is not None
    assert result.measured_input is not None
    assert result.predicted_output.shape == result.measured_output.shape
    assert np.allclose(result.residuals, result.measured_output - result.predicted_output)
    assert np.allclose(result.predicted_output, np.asarray(y_val_true), atol=1e-2)

    assert result.metrics is not None
    assert result.metrics.unit == "degC"
    assert result.metrics.sample_count == len(ts_val)
    assert result.metrics.rmse == pytest.approx(float(np.sqrt(np.mean(noise**2))), abs=2e-2)
    assert result.metrics.bias == pytest.approx(float(np.mean(noise)), abs=2e-2)
    assert result.metrics.abs_bias == pytest.approx(abs(result.metrics.bias), abs=1e-12)
    assert result.metrics.rmse <= thresholds.max_rmse
    assert result.metrics.abs_bias <= thresholds.max_abs_bias
    assert result.metrics.max_abs_error <= 0.8
    assert result.metrics.r2 is not None and result.metrics.r2 >= 0.98

    assert result.thresholds == thresholds
    check_names = {item.name for item in result.threshold_checks}
    assert {"rmse", "abs_bias", "max_abs_error", "r2"} <= check_names
    assert all(item.passed for item in result.threshold_checks)
    assert result.parameter_uncertainty == identified.uncertainty
    assert result.model == identified.model
    assert result in val_run.model_validations
    # 验证过程不得修改原辨识对象状态或模型参数
    assert identified.status == "unvalidated"
    assert identified.ready_for_tuning is False


def test_same_run_non_overlapping_split_and_initial_output_modes() -> None:
    """S1：同会话非重叠分段验证通过，并核对三种因果初态模式的前向预测差异。"""
    gain = 0.6
    tau = 1.5
    u_base = 10.0
    y_base = 20.0

    # 同一录制包含两段激励：前段 [0, 12] 拟合，后段 [15, 27] 独立验证（中间有 3 s 间隔）
    ts_all = [round(i * 0.1, 6) for i in range(271)]
    u_all = [
        10.0 if t < 1.0 else (50.0 if t < 12.5 else (15.0 if t < 16.0 else 45.0))
        for t in ts_all
    ]
    y_all = _analytical_first_order_piecewise(
        ts_all,
        u_all,
        y_init=y_base,
        u_base=u_base,
        y_base=y_base,
        gain=gain,
        tau=tau,
    )
    source, cmap = _make_thermal_source(
        ts_all,
        u_all,
        y_all,
        session_id="sess-thermal-split-001",
        dataset_id="dataset-thermal-split-001",
    )
    run = emberlab.create_run(source, name="thermal-split")
    fit_win = run.freeze_window(start_time=0.0, end_time=12.0)
    val_win = run.freeze_window(start_time=15.0, end_time=27.0)

    fit_io = run.validate_io(
        fit_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    val_io = run.validate_io(
        val_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    identified = run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.2,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://thermal-split/v1",
    )

    # 1) first_sample：在 t=15.0 仍处于瞬态衰减过程中，使用留出首样本 y(15.0) 精确跟踪后续轨迹
    res_first = run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="first_sample",
    )
    assert res_first.status == "validated"
    assert res_first.ready_for_tuning is True
    assert res_first.overlap.independent_runs is False
    assert res_first.overlap.same_source_stream is True
    assert res_first.overlap.overlap_detected is False
    assert res_first.initial_output_mode == "first_sample"
    assert res_first.resolved_initial_output == pytest.approx(val_io.output.physical_values[0])
    assert res_first.metrics is not None and res_first.metrics.rmse < 1e-3

    # 2) explicit：由外部预登记已知初态 y(15.0) 精确复现
    known_y15 = float(val_io.output.physical_values[0])
    res_explicit = run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="explicit",
        initial_output=known_y15,
    )
    assert res_explicit.status == "validated"
    assert res_explicit.resolved_initial_output == pytest.approx(known_y15)
    assert res_explicit.metrics is not None and res_explicit.metrics.rmse < 1e-3

    # 3) model_steady_state：在 t=15.0 尚未回到稳态时，按稳态公式启动会产生可观测瞬态初态偏差
    res_ss = run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="model_steady_state",
    )
    expected_ss_init = y_base + gain * (15.0 - u_base)
    assert res_ss.resolved_initial_output == pytest.approx(expected_ss_init, abs=1e-3)
    assert res_ss.metrics is not None
    assert res_ss.metrics.rmse > res_first.metrics.rmse


def _build_split_recording_run(
    *,
    session_id: str = "sess-overlap-001",
    dataset_id: str = "dataset-overlap-001",
    duration: float = 24.0,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造覆盖 [0, duration] 的双阶跃一阶录制夹具，便于测试重叠与分段。"""
    n_steps = int(round(duration / 0.1)) + 1
    ts_all = [round(i * 0.1, 6) for i in range(n_steps)]
    u_all = [
        10.0 if t < 1.0 else (55.0 if t < 12.0 else (20.0 if t < 15.0 else 50.0))
        for t in ts_all
    ]
    y_all = _analytical_first_order_piecewise(
        ts_all,
        u_all,
        y_init=25.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    return _make_thermal_source(
        ts_all,
        u_all,
        y_all,
        session_id=session_id,
        dataset_id=dataset_id,
    )


def test_rejects_same_io_snapshot_partial_overlap_and_touching_boundary() -> None:
    """S2：复用拟合 I/O、同快照、区间重叠及端点相接均拒绝验证并保持 status='unvalidated'。"""
    source, cmap = _build_split_recording_run()
    run = emberlab.create_run(source, name="overlap-checks")
    fit_win = run.freeze_window(start_time=0.0, end_time=12.0)
    fit_io = run.validate_io(
        fit_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    identified = run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://overlap-test/v1",
    )

    # 1) 直接复用同一个 IOValidationResult
    res_same_io = run.validate_model(identified, fit_io, thresholds=thresholds)
    assert res_same_io.status == "unvalidated"
    assert res_same_io.ready_for_tuning is False
    assert res_same_io.predicted_output is None
    assert res_same_io.metrics is None
    assert res_same_io.overlap.overlap_detected is True
    assert res_same_io.overlap.leakage_detected is True
    assert res_same_io.overlap.overlap_scope == "same_io_validation"
    assert "same_io_validation" in res_same_io.rejection_reasons
    assert "not_validated" in res_same_io.tuning_block_reasons
    assert res_same_io.remediation_suggestions

    # 2) 复用同一 Window 快照创建的新 IOValidationResult
    val_io_same_win = run.validate_io(
        fit_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_same_win = run.validate_model(identified, val_io_same_win, thresholds=thresholds)
    assert res_same_win.status == "unvalidated"
    assert res_same_win.ready_for_tuning is False
    assert res_same_win.overlap.overlap_scope == "same_window_snapshot"
    assert "same_window_snapshot" in res_same_win.rejection_reasons

    # 3) 部分时间区间重叠：[0.0, 12.0] 与 [10.0, 22.0]
    partial_win = run.freeze_window(start_time=10.0, end_time=22.0)
    partial_io = run.validate_io(
        partial_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_partial = run.validate_model(identified, partial_io, thresholds=thresholds)
    assert res_partial.status == "unvalidated"
    assert res_partial.ready_for_tuning is False
    assert res_partial.overlap.overlap_detected is True
    assert res_partial.overlap.overlap_interval == pytest.approx((10.0, 12.0))
    assert "interval_overlap" in res_partial.rejection_reasons

    # 4) 闭区间端点相接：[0.0, 12.0] 与 [12.0, 24.0] 共享 t=12.0 样本
    touch_win = run.freeze_window(start_time=12.0, end_time=24.0)
    touch_io = run.validate_io(
        touch_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_touch = run.validate_model(identified, touch_io, thresholds=thresholds)
    assert res_touch.status == "unvalidated"
    assert res_touch.ready_for_tuning is False
    assert res_touch.overlap.overlap_detected is True
    assert res_touch.overlap.overlap_interval == pytest.approx((12.0, 12.0))
    assert "interval_overlap" in res_touch.rejection_reasons


def test_rejects_cross_run_reload_of_same_recording_with_overlapping_interval() -> None:
    """S2：两个不同 Run 重载同一份录制数据集且时间区间重叠时仍须拦截。"""
    source_a, cmap_a = _build_split_recording_run(
        session_id="sess-shared-rec",
        dataset_id="dataset-shared-rec",
    )
    source_b, cmap_b = _build_split_recording_run(
        session_id="sess-shared-rec",
        dataset_id="dataset-shared-rec",
    )
    run_fit = emberlab.create_run(source_a, name="fit-run")
    run_val = emberlab.create_run(source_b, name="val-run-reloaded")

    fit_io = run_fit.validate_io(
        run_fit.freeze_window(start_time=0.0, end_time=12.0),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_a,
        loop_mode="open_loop",
    )
    val_io = run_val.validate_io(
        run_val.freeze_window(start_time=8.0, end_time=20.0),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_b,
        loop_mode="open_loop",
    )
    identified = run_fit.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://cross-run-overlap/v1",
    )

    result = run_val.validate_model(identified, val_io, thresholds=thresholds)

    assert result.status == "unvalidated"
    assert result.ready_for_tuning is False
    assert result.overlap.independent_runs is True
    assert result.overlap.same_source_stream is True
    assert result.overlap.overlap_detected is True
    assert result.overlap.overlap_scope == "same_dataset"
    assert "interval_overlap" in result.rejection_reasons


def test_rejects_alignment_boundary_and_preprocessing_leakage() -> None:
    """S2：对齐窗口跨界引用拟合端样本，或同流修改换算预处理参数时，均拦截并标明泄漏。"""
    # 构造输入采样较稀的场景：输入在 11.8 和 12.4 有点，输出在 12.1 处用 linear 插值必然引用 11.8
    ts_out = [round(i * 0.2, 6) for i in range(121)]
    ts_in = [round(i * 0.4, 6) for i in range(61)]
    u_on_out = [10.0 if t < 1.0 else (50.0 if t < 12.0 else 30.0) for t in ts_out]
    y_on_out = _analytical_first_order_piecewise(
        ts_out,
        u_on_out,
        y_init=25.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    samples: list[emberlab.Sample] = [
        emberlab.Sample(channel_id="temp_adc", timestamp=t, value=(y + 25.0) / 0.05)
        for t, y in zip(ts_out, y_on_out, strict=True)
    ]
    for t in ts_in:
        u_val = 10.0 if t < 1.0 else (50.0 if t < 12.0 else 30.0)
        samples.append(
            emberlab.Sample(channel_id="pwm_raw", timestamp=t, value=int(round(u_val / 0.1)))
        )

    session = emberlab.Session(
        session_id="sess-align-leak-001",
        source_id="recording://fixture/align-leak",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="stm32f4-thermal-demo@0.1.0",
    )
    channels = {
        "pwm_raw": emberlab.Channel(
            channel_id="pwm_raw",
            name="PWM",
            variable="ctrl.heater_ccr",
            value_type="int32",
            observed_since=0.0,
            expected_interval=0.4,
        ),
        "temp_adc": emberlab.Channel(
            channel_id="temp_adc",
            name="Temp",
            variable="sensor.block_temp_adc",
            value_type="float64",
            observed_since=0.0,
            expected_interval=0.2,
        ),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id="dataset-align-leak-001",
        source_ref="memory://align-leak",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(batch_seq=1, session_id=session.session_id, samples=tuple(samples)),
        ),
    )
    _, cmap = _build_split_recording_run()
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="align-leak")

    # 拟合段 [0.0, 11.8]，留出窗口选 [11.6, 24.0] 再靠 nearest/linear 对齐（窗口已侵入拟合区间）
    fit_win = run.freeze_window(start_time=0.0, end_time=11.8)
    fit_io = run.validate_io(
        fit_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        alignment="linear",
        max_gap=0.5,
        loop_mode="open_loop",
    )
    identified = run.identify_first_order(fit_io)
    assert identified.identifiable is True

    # 1) 验证窗口起点 11.7 覆盖拟合端边界，对齐后虽主时间戳靠后但窗口与源点侵入拟合区间
    leak_win = run.freeze_window(start_time=11.7, end_time=24.0)
    leak_io = run.validate_io(
        leak_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        alignment="linear",
        max_gap=0.5,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://leak-test/v1",
    )
    res_leak = run.validate_model(identified, leak_io, thresholds=thresholds)
    assert res_leak.status == "unvalidated"
    assert res_leak.ready_for_tuning is False
    assert res_leak.overlap.leakage_detected is True
    assert any(
        r in res_leak.rejection_reasons
        for r in ("interval_overlap", "window_range_overlap", "preprocessing_alignment_leakage")
    )

    # 2) 非重叠窗口 [13.0, 24.0]，但在留出阶段篡改同通道预处理换算系数（模拟用留出信息调整预处理）
    clean_win = run.freeze_window(start_time=13.0, end_time=24.0)
    altered_cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "pwm_raw": {
                    "variable": "ctrl.heater_ccr",
                    "name": "加热器占空比",
                    "quantity": "duty_cycle",
                    "unit": "%",
                    "scale": 0.1,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
                "temp_out": {
                    "variable": "sensor.block_temp_adc",
                    "name": "加热块温度",
                    "quantity": "temperature",
                    "unit": "degC",
                    "scale": 0.055,
                    "offset": -24.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
            },
        },
        source_ref="memory://altered-holdout.toml",
    )
    altered_io = run.validate_io(
        clean_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=altered_cmap,
        alignment="linear",
        max_gap=0.5,
        loop_mode="open_loop",
    )
    res_preproc = run.validate_model(identified, altered_io, thresholds=thresholds)
    assert res_preproc.status == "unvalidated"
    assert res_preproc.ready_for_tuning is False
    assert res_preproc.overlap.leakage_detected is True
    assert "preprocessing_inconsistency" in res_preproc.rejection_reasons


def test_rejects_degraded_validation_io_unit_mismatch_and_insufficient_samples() -> None:
    """S2：留出段降级/缺测/单位不匹配/阈值单位冲突/样本不足均拒绝验证并保持 unvalidated。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-precond-fit",
        dataset_id="dataset-precond-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="precond-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://precond/v1",
        min_sample_count=5,
    )

    # 1) 留出段缺少实际输入（仅输出）-> validation_io_not_ready / missing_actual_input
    val_src, val_cmap = _build_split_recording_run(
        session_id="sess-precond-val",
        dataset_id="dataset-precond-val",
        duration=10.0,
    )
    val_run = emberlab.create_run(val_src, name="precond-val")
    val_io_no_in = val_run.validate_io(
        val_run.freeze_window(),
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    res_no_in = val_run.validate_model(identified, val_io_no_in, thresholds=thresholds)
    assert res_no_in.status == "unvalidated"
    assert res_no_in.ready_for_tuning is False
    assert "missing_actual_input" in res_no_in.rejection_reasons

    # 2) 单位不匹配（留出段输出单位为 K，与模型 degC 不一致）
    ts_short = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    u_short = [10.0, 40.0, 40.0, 40.0, 40.0, 40.0]
    y_short = [298.15, 299.0, 300.0, 301.0, 302.0, 303.0]
    k_src, k_cmap = _make_thermal_source(
        ts_short,
        u_short,
        y_short,
        session_id="sess-kelvin",
        dataset_id="dataset-kelvin",
        output_unit="K",
    )
    k_run = emberlab.create_run(k_src, name="kelvin-val")
    k_io = k_run.validate_io(
        k_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=k_cmap,
        loop_mode="open_loop",
    )
    res_unit = k_run.validate_model(identified, k_io, thresholds=thresholds)
    assert res_unit.status == "unvalidated"
    assert res_unit.ready_for_tuning is False
    assert "unit_mismatch" in res_unit.rejection_reasons

    # 3) 预登记阈值单位与模型输出单位不一致
    val_io_ok = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    bad_unit_thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="V",
        source="preregistered://wrong-unit/v1",
    )
    res_t_unit = val_run.validate_model(identified, val_io_ok, thresholds=bad_unit_thresholds)
    assert res_t_unit.status == "unvalidated"
    assert res_t_unit.ready_for_tuning is False
    assert "threshold_unit_mismatch" in res_t_unit.rejection_reasons

    # 4) 留出样本数不足（仅 3 条 < min_sample_count=5）
    tiny_win = val_run.freeze_window(start_time=0.0, end_time=0.2)
    tiny_io = val_run.validate_io(
        tiny_win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    res_tiny = val_run.validate_model(identified, tiny_io, thresholds=thresholds)
    assert res_tiny.status == "unvalidated"
    assert res_tiny.ready_for_tuning is False
    assert "insufficient_validation_samples" in res_tiny.rejection_reasons


def test_wrong_model_and_bias_drift_fail_thresholds_even_with_high_r2() -> None:
    """S3：错误模型与系统偏差漂移触发 status='failed'，单一高 R² 不能绕过偏差或 RMSE 阈值。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-s3-fit",
        dataset_id="dataset-s3-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="s3-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)

    # 1) 错误对象模型（真实对象增益 1.35、时间常数 4.0，明显偏离拟合模型 0.8 / 2.0）
    ts_val = [round(i * 0.1, 6) for i in range(121)]
    u_val = [15.0 if t < 1.0 else 55.0 for t in ts_val]
    y_wrong = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=25.0 + 1.35 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=1.35,
        tau=4.0,
    )
    wrong_src, wrong_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_wrong,
        session_id="sess-s3-wrong-plant",
        dataset_id="dataset-s3-wrong-plant",
    )
    wrong_run = emberlab.create_run(wrong_src, name="s3-wrong-plant")
    wrong_io = wrong_run.validate_io(
        wrong_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=wrong_cmap,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.8,
        max_abs_bias=0.3,
        unit="degC",
        source="preregistered://s3-thresholds/v1",
        min_r2=0.95,
    )

    res_wrong = wrong_run.validate_model(
        identified,
        wrong_io,
        thresholds=thresholds,
        initial_output_mode="first_sample",
    )
    assert res_wrong.status == "failed"
    assert res_wrong.is_complete_plant_model is True
    assert res_wrong.ready_for_tuning is False
    assert res_wrong.metrics is not None
    assert res_wrong.metrics.rmse > thresholds.max_rmse
    assert res_wrong.predicted_output is not None
    assert res_wrong.residuals is not None
    assert "validation_failed" in res_wrong.tuning_block_reasons
    assert "rmse_exceeded" in res_wrong.tuning_block_reasons
    failed_checks = {c.name for c in res_wrong.threshold_checks if not c.passed}
    assert "rmse" in failed_checks
    assert res_wrong.remediation_suggestions

    # 2) 大幅值响应 + 1.2 degC 恒定偏差：R² > 0.97 仍满足 min_r2=0.95，但偏差超阈仍须判 failed
    y_true_big = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    y_biased = [v + 1.2 for v in y_true_big]
    bias_src, bias_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_biased,
        session_id="sess-s3-bias-drift",
        dataset_id="dataset-s3-bias-drift",
    )
    bias_run = emberlab.create_run(bias_src, name="s3-bias-drift")
    bias_io = bias_run.validate_io(
        bias_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=bias_cmap,
        loop_mode="open_loop",
    )
    loose_rmse_thresholds = emberlab.ValidationThresholds(
        max_rmse=2.0,
        max_abs_bias=0.3,
        unit="degC",
        source="preregistered://s3-bias-check/v1",
        min_r2=0.95,
    )
    res_bias = bias_run.validate_model(
        identified,
        bias_io,
        thresholds=loose_rmse_thresholds,
        initial_output_mode="model_steady_state",
    )
    assert res_bias.status == "failed"
    assert res_bias.ready_for_tuning is False
    assert res_bias.metrics is not None
    assert res_bias.metrics.r2 is not None and res_bias.metrics.r2 >= 0.95
    assert res_bias.metrics.rmse <= loose_rmse_thresholds.max_rmse
    assert res_bias.metrics.bias == pytest.approx(1.2, abs=0.05)
    assert res_bias.metrics.abs_bias > loose_rmse_thresholds.max_abs_bias
    check_map = {c.name: c.passed for c in res_bias.threshold_checks}
    assert check_map["r2"] is True
    assert check_map["rmse"] is True
    assert check_map["abs_bias"] is False
    assert "bias_exceeded" in res_bias.tuning_block_reasons


def test_unidentifiable_model_preserves_unidentifiable_status_and_blocks_tuning() -> None:
    """S3：不可辨识上游模型进入验证时返回 status='unidentifiable' 并阻断整定。"""
    # 常值输入产生不可辨识一阶结果
    ts_const = [round(i * 0.1, 6) for i in range(41)]
    u_const = [20.0] * len(ts_const)
    y_const = [33.0] * len(ts_const)
    const_src, const_cmap = _make_thermal_source(
        ts_const,
        u_const,
        y_const,
        session_id="sess-s3-const",
        dataset_id="dataset-s3-const",
    )
    fit_run = emberlab.create_run(const_src, name="s3-const-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=const_cmap,
        loop_mode="open_loop",
    )
    unident = fit_run.identify_first_order(fit_io)
    assert unident.status == "unidentifiable"

    val_src, val_cmap = _build_split_recording_run(
        session_id="sess-s3-val-for-unident",
        dataset_id="dataset-s3-val-for-unident",
        duration=10.0,
    )
    val_run = emberlab.create_run(val_src, name="s3-val-for-unident")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://s3-unident/v1",
    )

    result = val_run.validate_model(unident, val_io, thresholds=thresholds)
    assert result.status == "unidentifiable"
    assert result.ready_for_tuning is False
    assert result.predicted_output is None
    assert result.metrics is None
    assert "constant_input" in result.rejection_reasons
    assert "unidentifiable" in result.tuning_block_reasons
    assert result.remediation_suggestions


def _make_free_decay_source(
    *,
    amplitude: float = 40.0,
    damping_ratio: float = 0.08,
    natural_frequency_hz: float = 2.0,
    phase: float = 0.25,
    equilibrium: float = 12.0,
    dt: float = 0.01,
    duration: float = 4.0,
    session_id: str = "sess-s3-decay-001",
    dataset_id: str = "dataset-s3-decay-001",
    bias_shift_after: tuple[float, float] | None = None,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造欠阻尼自由衰减录制夹具，支持在指定时刻后注入偏差模拟模型失配。"""
    n_steps = int(round(duration / dt)) + 1
    timestamps = [round(i * dt, 6) for i in range(n_steps)]
    omega_n = 2.0 * math.pi * natural_frequency_hz
    sigma = damping_ratio * omega_n
    omega_d = omega_n * math.sqrt(1.0 - damping_ratio * damping_ratio)
    samples: list[emberlab.Sample] = []
    for ts in timestamps:
        y_val = equilibrium + amplitude * math.exp(-sigma * ts) * math.cos(omega_d * ts + phase)
        if bias_shift_after is not None and ts >= bias_shift_after[0]:
            y_val += bias_shift_after[1]
        samples.append(emberlab.Sample(channel_id="disp_enc", timestamp=ts, value=y_val))

    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="stm32f4-mech-rig@0.1.0",
    )
    channels = {
        "disp_enc": emberlab.Channel(
            channel_id="disp_enc",
            name="滑块位移",
            variable="sensor.slider_mm",
            value_type="float64",
            observed_since=0.0,
            expected_interval=dt,
        )
    }
    dataset = emberlab.RecordedDataset(
        dataset_id=dataset_id,
        source_ref=f"memory://{dataset_id}",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(batch_seq=1, session_id=session_id, samples=tuple(samples)),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "disp_enc": {
                    "variable": "sensor.slider_mm",
                    "name": "滑块位移",
                    "quantity": "displacement",
                    "unit": "mm",
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                }
            },
        },
        source_ref=f"memory://{dataset_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def test_free_decay_damping_validates_continuation_but_always_blocks_tuning() -> None:
    """S3：自由衰减阻尼模型可验证后续非重叠衰减段，但非完整对象模型，一律禁止进入整定。"""
    source, cmap = _make_free_decay_source()
    run = emberlab.create_run(source, name="s3-decay-val")

    fit_io = run.validate_io(
        run.freeze_window(start_time=0.0, end_time=2.0),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    damping_est = run.estimate_damping(fit_io)
    assert damping_est.identifiable is True
    assert damping_est.ready_for_tuning is False

    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="mm",
        source="preregistered://spring-mass-decay/v1",
    )

    # 1) 非重叠后续衰减段 [2.2, 4.0]：预测通过（status='validated'），但强制 ready_for_tuning=False
    tail_io = run.validate_io(
        run.freeze_window(start_time=2.2, end_time=4.0),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_pass = run.validate_model(damping_est, tail_io, thresholds=thresholds)
    assert res_pass.model_kind == "free_decay_damping"
    assert res_pass.is_complete_plant_model is False
    assert res_pass.status == "validated"
    assert res_pass.ready_for_tuning is False
    assert "not_complete_plant_model" in res_pass.tuning_block_reasons
    assert res_pass.metrics is not None and res_pass.metrics.rmse < 1e-2
    assert res_pass.predicted_output is not None
    assert res_pass.residuals is not None
    assert res_pass.parameter_uncertainty == damping_est.uncertainty
    assert any("整定" in note for note in res_pass.limitations)

    # 2) 重叠衰减区间 [1.5, 3.5] -> status='unvalidated'
    overlap_io = run.validate_io(
        run.freeze_window(start_time=1.5, end_time=3.5),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_ov = run.validate_model(damping_est, overlap_io, thresholds=thresholds)
    assert res_ov.status == "unvalidated"
    assert res_ov.ready_for_tuning is False
    assert res_ov.overlap.overlap_detected is True
    assert "not_complete_plant_model" in res_ov.tuning_block_reasons

    # 3) 后续段注入 +2.0 mm 漂移 -> status='failed' 且 ready_for_tuning=False
    drift_src, drift_cmap = _make_free_decay_source(
        session_id="sess-s3-decay-drift",
        dataset_id="dataset-s3-decay-drift",
        bias_shift_after=(2.2, 2.0),
    )
    drift_run = emberlab.create_run(drift_src, name="s3-decay-drift")
    drift_fit_io = drift_run.validate_io(
        drift_run.freeze_window(start_time=0.0, end_time=2.0),
        output_channel="disp_enc",
        channel_map=drift_cmap,
        loop_mode="open_loop",
    )
    drift_est = drift_run.estimate_damping(drift_fit_io)
    drift_tail_io = drift_run.validate_io(
        drift_run.freeze_window(start_time=2.2, end_time=4.0),
        output_channel="disp_enc",
        channel_map=drift_cmap,
        loop_mode="open_loop",
    )
    res_fail = drift_run.validate_model(drift_est, drift_tail_io, thresholds=thresholds)
    assert res_fail.status == "failed"
    assert res_fail.is_complete_plant_model is False
    assert res_fail.ready_for_tuning is False
    assert "validation_failed" in res_fail.tuning_block_reasons
    assert "not_complete_plant_model" in res_fail.tuning_block_reasons

    # 4) 不可辨识自由衰减估计（闭环输入）-> status='unidentifiable' 且阻断整定
    closed_io = run.validate_io(
        run.freeze_window(start_time=0.0, end_time=2.0),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    unident_damp = run.estimate_damping(closed_io)
    assert unident_damp.status == "unidentifiable"
    res_unident = run.validate_model(unident_damp, tail_io, thresholds=thresholds)
    assert res_unident.status == "unidentifiable"
    assert res_unident.is_complete_plant_model is False
    assert res_unident.ready_for_tuning is False
    assert "unidentifiable" in res_unident.tuning_block_reasons
    assert "not_complete_plant_model" in res_unident.tuning_block_reasons


def test_ownership_argument_validation_readonly_and_json_serialization() -> None:
    """S4：拒绝跨 Run 传入非本运行 validation_io，校验参数契约、数组只读与严格 JSON 序列化。"""
    import json

    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-s4-fit",
        dataset_id="dataset-s4-fit",
        duration=12.0,
    )
    val_src, val_cmap = _build_split_recording_run(
        session_id="sess-s4-val",
        dataset_id="dataset-s4-val",
        duration=10.0,
    )
    fit_run = emberlab.create_run(fit_src, name="s4-fit")
    val_run = emberlab.create_run(val_src, name="s4-val")
    other_run = emberlab.create_run(val_src, name="s4-other")

    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    other_io = other_run.validate_io(
        other_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://s4-contract/v1",
    )

    # 1) 非当前 Run 的 validation_io 必须报错
    with pytest.raises(ValueError, match="不属于当前运行"):
        val_run.validate_model(identified, other_io, thresholds=thresholds)

    # 2) 非法阈值与初态参数校验
    with pytest.raises(ValueError, match="max_rmse"):
        emberlab.ValidationThresholds(max_rmse=0.0, max_abs_bias=0.1, unit="degC", source="s")
    with pytest.raises(ValueError, match="max_abs_bias"):
        emberlab.ValidationThresholds(max_rmse=0.5, max_abs_bias=-0.1, unit="degC", source="s")
    with pytest.raises(ValueError, match="source"):
        emberlab.ValidationThresholds(max_rmse=0.5, max_abs_bias=0.1, unit="degC", source="  ")

    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    with pytest.raises(ValueError, match="initial_output"):
        val_run.validate_model(
            identified,
            val_io,
            thresholds=thresholds,
            initial_output_mode="explicit",
        )
    with pytest.raises(ValueError, match="initial_output"):
        val_run.validate_model(
            identified,
            val_io,
            thresholds=thresholds,
            initial_output_mode="first_sample",
            initial_output=25.0,
        )

    # 3) 只读数组与严格 JSON 序列化 + 深拷贝隔离
    result = val_run.validate_model(identified, val_io, thresholds=thresholds)
    assert result.timestamps.flags.writeable is False
    assert result.measured_output.flags.writeable is False
    assert result.measured_input is not None and result.measured_input.flags.writeable is False
    assert result.predicted_output is not None and result.predicted_output.flags.writeable is False
    assert result.residuals is not None and result.residuals.flags.writeable is False

    payload = result.to_dict()
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["status"] == "validated"
    assert decoded["ready_for_tuning"] is True
    assert decoded["is_complete_plant_model"] is True
    assert decoded["thresholds"]["source"] == "preregistered://s4-contract/v1"
    assert decoded["metrics"]["unit"] == "degC"
    assert len(decoded["predicted_output"]) == len(decoded["measured_output"])
    assert len(decoded["residuals"]) == len(decoded["measured_output"])
    assert decoded["parameter_uncertainty"] is not None

    # 修改导出字典不得影响原结果对象
    payload["threshold_checks"].clear()
    payload["residuals"].clear()
    assert len(result.threshold_checks) >= 2
    assert result.residuals is not None and result.residuals.size == len(val_io.timestamps)


def test_builtin_paired_thermal_recordings_end_to_end_holdout_validation() -> None:
    """S4：基于内置成对热过程教学录制样例完成辨识→独立留出验证端到端复现（A12 证据链路）。"""
    import json

    fit_path = emberlab.sample_thermal_step_fit_recording_path()
    holdout_path = emberlab.sample_thermal_step_holdout_recording_path()
    assert fit_path.is_file()
    assert holdout_path.is_file()

    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "heater_pwm_ccr": {
                    "variable": "ctrl.heater_pwm_ccr",
                    "name": "加热器 PWM 占空比",
                    "quantity": "duty_cycle",
                    "unit": "%",
                    "scale": 0.1,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                    "evidence": "tim1_arr_1000_bench_sim",
                },
                "block_temp_adc": {
                    "variable": "sensor.block_temp_adc",
                    "name": "加热块温度",
                    "quantity": "temperature",
                    "unit": "degC",
                    "scale": 0.05,
                    "offset": -25.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "ntc_cal_bench_sim",
                },
            },
        },
        source_ref="memory://thermal-bench-sim.toml",
    )

    fit_source = emberlab.RecordingSource(emberlab.load_recording(fit_path))
    holdout_source = emberlab.RecordingSource(emberlab.load_recording(holdout_path))

    fit_run = emberlab.create_run(fit_source, name="thermal-bench-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"ambient_c": 25.0, "fixture": "thermal_block_sim_v1"},
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.status == "unvalidated"
    assert identified.model is not None
    assert identified.model.gain == pytest.approx(0.80, abs=0.03)
    assert identified.model.time_constant == pytest.approx(2.2, abs=0.15)

    val_run = emberlab.create_run(holdout_source, name="thermal-bench-holdout")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"ambient_c": 25.0, "fixture": "thermal_block_sim_v1"},
    )

    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://thermal-bench-sim-v1/a12-acceptance",
        max_abs_error=1.0,
        min_r2=0.98,
    )
    result = val_run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="model_steady_state",
    )

    assert result.status == "validated"
    assert result.is_complete_plant_model is True
    assert result.ready_for_tuning is True
    assert result.overlap.independent_runs is True
    assert result.overlap.overlap_detected is False
    assert result.metrics is not None
    assert result.metrics.rmse < 0.25
    assert result.metrics.abs_bias < 0.1
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False))["ready_for_tuning"] is True
