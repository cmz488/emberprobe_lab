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
    ts_val = [round(i * 0.1, 6) for i in range(101)]
    u_val = [15.0 if t < 1.5 else 45.0 for t in ts_val]
    y_val = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    val_src, val_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_val,
        session_id="sess-s4-val",
        dataset_id="dataset-s4-val",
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


def test_r1_rejects_same_recording_source_ref_replay_and_allows_independent_time_reset() -> None:
    """R1（P1）：同 recording source_ref 重建标识重放须拦截，不同独立运行时间重置须放行。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_fit = _analytical_first_order_piecewise(
        ts_fit,
        u_fit,
        y_init=25.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-r1-fit",
        dataset_id="dataset-r1-fit",
        source_ref="memory://recording-r1-shared",
    )
    fit_run = emberlab.create_run(fit_src, name="r1-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.2,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r1/v1",
    )

    # 1) 保留相同 recording source_ref 但重建 session_id / dataset_id / source_id 重放原样本 -> 拒绝
    replay_src, replay_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="reload-new-session",
        dataset_id="reload-new-dataset",
        source_ref=fit_io.source_ref,
    )
    replay_run = emberlab.create_run(replay_src, name="r1-replay")
    replay_io = replay_run.validate_io(
        replay_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=replay_cmap,
        loop_mode="open_loop",
    )
    res_replay = replay_run.validate_model(identified, replay_io, thresholds=thresholds)
    assert res_replay.status == "unvalidated"
    assert res_replay.ready_for_tuning is False
    assert res_replay.metrics is None
    assert res_replay.overlap.same_source_stream is True
    assert res_replay.overlap.overlap_detected is True
    assert res_replay.overlap.overlap_scope == "same_source_ref"
    assert "interval_overlap" in res_replay.rejection_reasons

    # 2) 对照：不同独立录制文件、不同 dataset/session，但时间轴均从 t=0.0 开始 -> 放行
    u_indep = [15.0 if t < 1.0 else 50.0 for t in ts_fit]
    y_indep = _analytical_first_order_piecewise(
        ts_fit,
        u_indep,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    indep_src, indep_cmap = _make_thermal_source(
        ts_fit,
        u_indep,
        y_indep,
        session_id="sess-r1-independent",
        dataset_id="dataset-r1-independent",
        source_ref="memory://recording-r1-independent",
    )
    indep_run = emberlab.create_run(indep_src, name="r1-indep")
    indep_io = indep_run.validate_io(
        indep_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=indep_cmap,
        loop_mode="open_loop",
    )
    res_indep = indep_run.validate_model(identified, indep_io, thresholds=thresholds)
    assert res_indep.status == "validated"
    assert res_indep.ready_for_tuning is True
    assert res_indep.overlap.same_source_stream is False
    assert res_indep.overlap.overlap_detected is False

    # 3) 对照：实时采集源共享同一 Bridge source_ref 但为不同 session 且时间轴重置 -> 放行
    live_session_fit = emberlab.Session(
        session_id="live-sess-001",
        source_id="bridge://localhost:9000",
        source_kind="live",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="stm32f4@0.1.0",
    )
    live_session_val = emberlab.Session(
        session_id="live-sess-002",
        source_id="bridge://localhost:9000",
        source_kind="live",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="stm32f4@0.1.0",
    )
    live_ds_fit = emberlab.RecordedDataset(
        dataset_id="live-ds-1",
        source_ref="bridge://localhost:9000",
        session=live_session_fit,
        channels=fit_src.channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="live-sess-001",
                samples=fit_src.dataset.batches[0].samples,
            ),
        ),
    )
    live_ds_val = emberlab.RecordedDataset(
        dataset_id="live-ds-2",
        source_ref="bridge://localhost:9000",
        session=live_session_val,
        channels=indep_src.channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="live-sess-002",
                samples=indep_src.dataset.batches[0].samples,
            ),
        ),
    )
    live_fit_run = emberlab.create_run(emberlab.RecordingSource(live_ds_fit), name="live-fit")
    live_fit_io = live_fit_run.validate_io(
        live_fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    live_id = live_fit_run.identify_first_order(live_fit_io)
    live_val_run = emberlab.create_run(emberlab.RecordingSource(live_ds_val), name="live-val")
    live_val_io = live_val_run.validate_io(
        live_val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=indep_cmap,
        loop_mode="open_loop",
    )
    res_live = live_val_run.validate_model(live_id, live_val_io, thresholds=thresholds)
    assert res_live.status == "validated"
    assert res_live.ready_for_tuning is True
    assert res_live.overlap.same_source_stream is False


def test_r2_rejects_flat_or_last_sample_only_input_and_allows_constant_input_transient() -> None:
    """R2（P1）：恒定平衡点与仅末拍跳变无动态证据须判 unvalidated；恒输入但有真实初态瞬变须放行。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-r2-fit",
        dataset_id="dataset-r2-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="r2-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.05,
        max_abs_bias=0.05,
        unit="degC",
        source="preregistered://r2/v1",
    )

    # 1) 20 个恒定平衡点 u=10, y=25 -> 无动态证据，拒绝验证
    ts_flat = [round(i * 0.1, 6) for i in range(20)]
    flat_src, flat_cmap = _make_thermal_source(
        ts_flat,
        [10.0] * 20,
        [25.0] * 20,
        session_id="sess-r2-flat",
        dataset_id="dataset-r2-flat",
        output_scale=1.0,
        output_offset=0.0,
    )
    flat_run = emberlab.create_run(flat_src, name="r2-flat")
    flat_io = flat_run.validate_io(
        flat_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=flat_cmap,
        loop_mode="open_loop",
    )
    res_flat = flat_run.validate_model(identified, flat_io, thresholds=thresholds)
    assert res_flat.status == "unvalidated"
    assert res_flat.ready_for_tuning is False
    assert res_flat.metrics is None
    assert "insufficient_validation_dynamics" in res_flat.rejection_reasons

    # 2) 仅最后一拍改变 u（ZOH 递推未作用）-> 无动态证据，拒绝验证（5 点保证样本数充足）
    ts_last = [round(i * 0.1, 6) for i in range(5)]
    last_src, last_cmap = _make_thermal_source(
        ts_last,
        [10.0, 10.0, 10.0, 10.0, 60.0],
        [25.0] * 5,
        session_id="sess-r2-last",
        dataset_id="dataset-r2-last",
        output_scale=1.0,
        output_offset=0.0,
    )
    last_run = emberlab.create_run(last_src, name="r2-last")
    last_io = last_run.validate_io(
        last_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=last_cmap,
        loop_mode="open_loop",
    )
    res_last = last_run.validate_model(identified, last_io, thresholds=thresholds)
    assert res_last.status == "unvalidated"
    assert res_last.ready_for_tuning is False
    assert "insufficient_validation_dynamics" in res_last.rejection_reasons

    # 3) 对照：恒定输入 u=10%，但初态偏离平衡点 y(0)=55 degC 真实指数衰减至 25 degC -> 有效验证通过
    ts_trans = [round(i * 0.1, 6) for i in range(51)]
    u_trans = [10.0] * len(ts_trans)
    y_trans = _analytical_first_order_piecewise(
        ts_trans,
        u_trans,
        y_init=55.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    trans_src, trans_cmap = _make_thermal_source(
        ts_trans,
        u_trans,
        y_trans,
        session_id="sess-r2-transient",
        dataset_id="dataset-r2-transient",
        output_scale=1.0,
        output_offset=0.0,
    )
    trans_run = emberlab.create_run(trans_src, name="r2-transient")
    trans_io = trans_run.validate_io(
        trans_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=trans_cmap,
        loop_mode="open_loop",
    )
    res_trans = trans_run.validate_model(
        identified,
        trans_io,
        thresholds=thresholds,
        initial_output_mode="first_sample",
    )
    assert res_trans.status == "validated"
    assert res_trans.ready_for_tuning is True
    assert res_trans.metrics is not None and res_trans.metrics.rmse < 1e-3


def test_r3_first_sample_excludes_init_point_from_scoring_without_affecting_other_modes() -> None:
    """R3（P1）：first_sample 首点保留展示但排除计分及有效样本数，其他初态模式不误删首点。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-r3-fit",
        dataset_id="dataset-r3-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="r3-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.model is not None

    # 1) 5 点残差 [0, 1, 1, 1, 1]，阈值 0.9：排除首点后 4 个预测点误差均为 1.0 -> 必须 failed
    ts_5 = [0.0, 0.1, 0.2, 0.3, 0.4]
    u_5 = [10.0, 60.0, 60.0, 60.0, 60.0]
    y_pred_5 = identified.model.predict(ts_5, u_5, initial_output=25.0)
    y_meas_5 = (y_pred_5 + np.asarray([0.0, 1.0, 1.0, 1.0, 1.0])).tolist()

    src_5, cmap_5 = _make_thermal_source(
        ts_5,
        u_5,
        y_meas_5,
        session_id="sess-r3-init5",
        dataset_id="dataset-r3-init5",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_5 = emberlab.create_run(src_5, name="r3-init5")
    io_5 = run_5.validate_io(
        run_5.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_5,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.9,
        max_abs_bias=0.9,
        unit="degC",
        source="preregistered://r3/v1",
        min_sample_count=4,
    )
    res_first = run_5.validate_model(
        identified,
        io_5,
        thresholds=thresholds,
        initial_output_mode="first_sample",
    )
    assert res_first.status == "failed"
    assert res_first.ready_for_tuning is False
    # 展示数组保留全部 5 点，首点残差为 0
    assert res_first.timestamps.size == 5
    assert res_first.predicted_output is not None and res_first.predicted_output.size == 5
    assert res_first.residuals is not None and res_first.residuals.size == 5
    assert res_first.residuals[0] == pytest.approx(0.0, abs=1e-12)
    # 计分与有效样本数排除首点
    assert res_first.metrics is not None
    assert res_first.metrics.sample_count == 4
    assert res_first.metrics.excluded_initial_sample is True
    assert res_first.metrics.rmse == pytest.approx(1.0, abs=1e-6)
    assert res_first.metrics.bias == pytest.approx(1.0, abs=1e-6)
    assert res_first.metrics.abs_bias == pytest.approx(1.0, abs=1e-6)

    # 2) 其他初态模式（model_steady_state / explicit）保留全部 5 点计分不误删
    res_ss = run_5.validate_model(
        identified,
        io_5,
        thresholds=thresholds,
        initial_output_mode="model_steady_state",
    )
    assert res_ss.metrics is not None
    assert res_ss.metrics.sample_count == 5
    assert res_ss.metrics.excluded_initial_sample is False
    assert res_ss.metrics.rmse == pytest.approx(math.sqrt(4.0 / 5.0), abs=1e-4)
    assert res_ss.metrics.bias == pytest.approx(0.8, abs=1e-4)

    res_exp = run_5.validate_model(
        identified,
        io_5,
        thresholds=thresholds,
        initial_output_mode="explicit",
        initial_output=25.0,
    )
    assert res_exp.metrics is not None
    assert res_exp.metrics.sample_count == 5
    assert res_exp.metrics.excluded_initial_sample is False

    # 3) 4 点样本在 first_sample 下有效计分样本仅为 3 < min_sample_count=4 -> unvalidated
    src_4, cmap_4 = _make_thermal_source(
        ts_5[:4],
        u_5[:4],
        y_pred_5[:4].tolist(),
        session_id="sess-r3-init4",
        dataset_id="dataset-r3-init4",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_4 = emberlab.create_run(src_4, name="r3-init4")
    io_4 = run_4.validate_io(
        run_4.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_4,
        loop_mode="open_loop",
    )
    res_short_first = run_4.validate_model(
        identified,
        io_4,
        thresholds=thresholds,
        initial_output_mode="first_sample",
    )
    assert res_short_first.status == "unvalidated"
    assert "insufficient_validation_samples" in res_short_first.rejection_reasons
    # 同 4 点在 explicit 模式下不排除首点，有效计分样本为 4 >= 4 -> validated
    res_short_exp = run_4.validate_model(
        identified,
        io_4,
        thresholds=thresholds,
        initial_output_mode="explicit",
        initial_output=25.0,
    )
    assert res_short_exp.status == "validated"
    assert res_short_exp.metrics is not None and res_short_exp.metrics.sample_count == 4


def test_r4_extreme_float64_subtraction_overflow_returns_strict_json_unvalidated() -> None:
    """R4（P2）：极端有限值相减溢出不抛 RuntimeWarning，返回严格 JSON 的 unvalidated。"""
    import json
    import warnings

    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-r4-fit",
        dataset_id="dataset-r4-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="r4-fit")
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
        source="preregistered://r4-overflow/v1",
    )

    ts_5 = [0.0, 0.1, 0.2, 0.3, 0.4]
    ov_src, ov_cmap = _make_thermal_source(
        ts_5,
        [10.0, 60.0, 60.0, 60.0, 60.0],
        [1e308, -1e308, 1e308, -1e308, 1e308],
        session_id="sess-r4-overflow",
        dataset_id="dataset-r4-overflow",
        output_scale=1.0,
        output_offset=0.0,
    )
    ov_run = emberlab.create_run(ov_src, name="r4-overflow")
    ov_io = ov_run.validate_io(
        ov_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=ov_cmap,
        loop_mode="open_loop",
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        res_ov = ov_run.validate_model(
            identified,
            ov_io,
            thresholds=thresholds,
            initial_output_mode="first_sample",
        )
    assert res_ov.status == "unvalidated"
    assert res_ov.ready_for_tuning is False
    assert res_ov.metrics is None
    assert "prediction_numeric_overflow" in res_ov.rejection_reasons
    encoded = json.dumps(res_ov.to_dict(), allow_nan=False)
    assert json.loads(encoded)["status"] == "unvalidated"


def test_r5_result_arrays_and_snapshots_use_independent_immutable_buffers() -> None:
    """R5（P2）：结果数组与快照不与原 IO 共享别名，且底层缓冲禁止 setflags(write=True) 篡改。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-r5-fit",
        dataset_id="dataset-r5-fit",
        duration=12.0,
    )
    ts_val = [round(i * 0.1, 6) for i in range(101)]
    u_val = [15.0 if t < 1.5 else 45.0 for t in ts_val]
    y_val = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    val_src, val_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_val,
        session_id="sess-r5-val",
        dataset_id="dataset-r5-val",
    )
    fit_run = emberlab.create_run(fit_src, name="r5-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)

    val_run = emberlab.create_run(val_src, name="r5-val")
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
        source="preregistered://r5-immutable/v1",
    )
    result = val_run.validate_model(identified, val_io, thresholds=thresholds)

    # 1) 零别名检查
    assert result.timestamps is not val_io.timestamps
    assert result.measured_output is not val_io.output.physical_values
    assert result.measured_input is not None
    assert val_io.actual_input is not None
    assert result.measured_input is not val_io.actual_input.physical_values
    assert result.validation_output_snapshot is not val_io.output
    assert result.validation_output_snapshot.physical_values is not val_io.output.physical_values
    assert result.validation_input_snapshot is not None
    assert result.validation_input_snapshot is not val_io.actual_input
    assert (
        result.validation_input_snapshot.physical_values
        is not val_io.actual_input.physical_values
    )

    # 2) 所有关键数组（含预测、残差与快照数组）禁止恢复写权限
    immutable_arrays = [
        result.timestamps,
        result.measured_input,
        result.measured_output,
        result.predicted_output,
        result.residuals,
        result.validation_output_snapshot.physical_values,
        result.validation_output_snapshot.source_timestamps,
        result.validation_output_snapshot.interpolated_mask,
        result.validation_output_snapshot.valid_mask,
        result.validation_input_snapshot.physical_values,
        result.validation_input_snapshot.source_timestamps,
        result.validation_input_snapshot.interpolated_mask,
        result.validation_input_snapshot.valid_mask,
    ]
    for arr in immutable_arrays:
        assert arr is not None
        assert arr.flags.writeable is False
        with pytest.raises(ValueError):
            arr.setflags(write=True)

    # 3) 即使调用方强行改写原 val_io 数组，也不得污染已冻结的验证结果
    orig_y0 = float(result.measured_output[0])
    val_io.output.physical_values.setflags(write=True)
    val_io.output.physical_values[0] = -9999.0
    assert float(result.measured_output[0]) == pytest.approx(orig_y0)
    assert float(result.validation_output_snapshot.physical_values[0]) == pytest.approx(orig_y0)


def test_r6_rejects_renamed_full_partial_and_shifted_replay_and_free_decay_input_overflow() -> None:
    """R6：换名重导全量/部分/平移重复样本均须拦截；自由衰减极端输入跨度不抛 RuntimeWarning。"""
    import warnings

    # 1) 换名重导（更换 session_id / dataset_id / source_ref）的全量与部分重叠重放 -> 拒绝
    ts_all = [round(i * 0.1, 6) for i in range(241)]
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
    fit_src, fit_cmap = _make_thermal_source(
        ts_all,
        u_all,
        y_all,
        session_id="sess-r6-fit",
        dataset_id="dataset-r6-fit",
        source_ref="memory://r6-fit-original",
    )
    fit_run = emberlab.create_run(fit_src, name="r6-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(start_time=0.0, end_time=12.0),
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
        source="preregistered://r6/v1",
    )

    # 1a) 全量换名重放 [0, 12]
    renamed_src, renamed_cmap = _make_thermal_source(
        ts_all,
        u_all,
        y_all,
        session_id="sess-r6-renamed",
        dataset_id="dataset-r6-renamed",
        source_ref="memory://r6-totally-different-ref",
    )
    renamed_run = emberlab.create_run(renamed_src, name="r6-renamed")
    full_io = renamed_run.validate_io(
        renamed_run.freeze_window(start_time=0.0, end_time=12.0),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=renamed_cmap,
        loop_mode="open_loop",
    )
    res_full = renamed_run.validate_model(
        identified, full_io, thresholds=thresholds, initial_output_mode="model_steady_state"
    )
    assert res_full.status == "unvalidated"
    assert res_full.ready_for_tuning is False
    assert res_full.overlap.overlap_detected is True
    assert res_full.overlap.overlap_scope == "duplicate_samples"
    assert "duplicate_sample_data" in res_full.rejection_reasons

    # 1b) 部分重叠换名重放 [6, 18]
    partial_io = renamed_run.validate_io(
        renamed_run.freeze_window(start_time=6.0, end_time=18.0),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=renamed_cmap,
        loop_mode="open_loop",
    )
    res_partial = renamed_run.validate_model(
        identified, partial_io, thresholds=thresholds, initial_output_mode="first_sample"
    )
    assert res_partial.status == "unvalidated"
    assert res_partial.ready_for_tuning is False
    assert res_partial.overlap.overlap_scope == "duplicate_samples"
    assert "duplicate_sample_data" in res_partial.rejection_reasons

    # 1c) 平移时间轴后的换名复制片段（把 [2.0, 10.0] 平移到 [0.0, 8.0]）
    shifted_ts = [round(t - 2.0, 6) for t in ts_all[20:101]]
    shifted_src, shifted_cmap = _make_thermal_source(
        shifted_ts,
        u_all[20:101],
        y_all[20:101],
        session_id="sess-r6-shifted",
        dataset_id="dataset-r6-shifted",
        source_ref="memory://r6-shifted-copy",
    )
    shifted_run = emberlab.create_run(shifted_src, name="r6-shifted")
    shifted_io = shifted_run.validate_io(
        shifted_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=shifted_cmap,
        loop_mode="open_loop",
    )
    res_shifted = shifted_run.validate_model(
        identified, shifted_io, thresholds=thresholds, initial_output_mode="first_sample"
    )
    assert res_shifted.status == "unvalidated"
    assert res_shifted.ready_for_tuning is False
    assert "duplicate_sample_data" in res_shifted.rejection_reasons

    # 2) 自由衰减验证输入跨度 [-1e308, 1e308] 不触发 RuntimeWarning，明确拒为受迫输入
    decay_src, decay_cmap = _make_free_decay_source(
        session_id="sess-r6-decay",
        dataset_id="dataset-r6-decay",
    )
    decay_run = emberlab.create_run(decay_src, name="r6-decay")
    decay_fit_io = decay_run.validate_io(
        decay_run.freeze_window(start_time=0.0, end_time=2.0),
        output_channel="disp_enc",
        channel_map=decay_cmap,
        loop_mode="open_loop",
    )
    decay_est = decay_run.estimate_damping(decay_fit_io)

    ts_ext = [2.2, 2.3, 2.4, 2.5, 2.6]
    ext_samples = [
        emberlab.Sample(channel_id="disp_enc", timestamp=t, value=12.0 + idx * 0.5)
        for idx, t in enumerate(ts_ext)
    ] + [
        emberlab.Sample(channel_id="u_ext", timestamp=t, value=1e308 if idx % 2 == 0 else -1e308)
        for idx, t in enumerate(ts_ext)
    ]
    ext_sess = emberlab.Session(
        session_id="sess-r6-decay-ext",
        source_id="recording://fixture/r6-decay-ext",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="sim",
    )
    ext_ds = emberlab.RecordedDataset(
        dataset_id="dataset-r6-decay-ext",
        source_ref="memory://r6-decay-ext",
        session=ext_sess,
        channels={
            "disp_enc": emberlab.Channel(
                channel_id="disp_enc",
                name="位移",
                variable="sensor.slider_mm",
                value_type="float64",
                observed_since=2.2,
                expected_interval=0.1,
            ),
            "u_ext": emberlab.Channel(
                channel_id="u_ext",
                name="外力",
                variable="ctrl.force_n",
                value_type="float64",
                observed_since=2.2,
                expected_interval=0.1,
            ),
        },
        batches=(
            emberlab.Batch(batch_seq=1, session_id=ext_sess.session_id, samples=tuple(ext_samples)),
        ),
    )
    ext_cmap = emberlab.parse_channel_map(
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
                },
                "u_ext": {
                    "variable": "ctrl.force_n",
                    "name": "外力",
                    "quantity": "force",
                    "unit": "N",
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
            },
        },
        source_ref="memory://r6-decay-ext.toml",
    )
    ext_run = emberlab.create_run(emberlab.RecordingSource(ext_ds), name="r6-decay-ext")
    ext_io = ext_run.validate_io(
        ext_run.freeze_window(),
        input_channel="u_ext",
        output_channel="disp_enc",
        channel_map=ext_cmap,
        loop_mode="open_loop",
    )
    decay_thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="mm",
        source="preregistered://r6-decay/v1",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        res_ext = ext_run.validate_model(decay_est, ext_io, thresholds=decay_thresholds)
    assert res_ext.status == "unvalidated"
    assert res_ext.ready_for_tuning is False
    assert "non_constant_input_in_free_decay" in res_ext.rejection_reasons


def test_r7_rejects_same_source_ref_shifted_replay_while_keeping_valid_split() -> None:
    """R7（二轮 P1）：保留原 source_ref 平移时间轴重放须拦截，正常不重叠切分仍放行。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_fit = _analytical_first_order_piecewise(
        ts_fit,
        u_fit,
        y_init=25.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-r7-fit",
        dataset_id="dataset-r7-fit",
        source_ref="memory://r7-shared-ref",
    )
    fit_run = emberlab.create_run(fit_src, name="r7-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.1,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r7/v1",
    )

    # 同 source_ref + 异 source_ref 均做 +20s 平移重放 -> 二者皆须拦截
    for idx, ref in enumerate((fit_io.source_ref, "memory://r7-new-ref")):
        shifted_src, shifted_cmap = _make_thermal_source(
            [round(t + 20.0, 6) for t in ts_fit],
            u_fit,
            y_fit,
            session_id=f"sess-r7-shifted-{idx}",
            dataset_id=f"dataset-r7-shifted-{idx}",
            source_ref=ref,
            dt=None,
        )
        run_s = emberlab.create_run(shifted_src, name=f"r7-shift-{idx}")
        io_s = run_s.validate_io(
            run_s.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=shifted_cmap,
            loop_mode="open_loop",
        )
        res_s = run_s.validate_model(identified, io_s, thresholds=thresholds)
        assert res_s.status == "unvalidated"
        assert res_s.ready_for_tuning is False
        assert res_s.overlap.overlap_detected is True
        assert "duplicate_sample_data" in res_s.rejection_reasons


def test_r8_rejects_flat_noise_and_tiny_step_while_keeping_transient_and_failed_controls() -> None:
    """R8（二轮 P1）：平预测叠噪声与微小阶跃拒为 unvalidated，真瞬变通过且错模型仍判 failed。"""
    fit_src, fit_cmap = _build_split_recording_run(
        session_id="sess-r8-fit",
        dataset_id="dataset-r8-fit",
        duration=12.0,
    )
    fit_run = emberlab.create_run(fit_src, name="r8-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.1,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r8/v1",
    )
    ts_20 = [round(i * 0.1, 6) for i in range(20)]

    # 1) 恒定 u=10、平预测 25、实测在 [24.91, 25.09] 交替抖动（RMSE≈0.0876, R²≈0）-> unvalidated
    noise_y = [25.0] + [24.91, 25.09] * 9 + [25.0]
    noise_src, noise_cmap = _make_thermal_source(
        ts_20,
        [10.0] * 20,
        noise_y,
        session_id="sess-r8-noise",
        dataset_id="dataset-r8-noise",
        output_scale=1.0,
        output_offset=0.0,
    )
    noise_run = emberlab.create_run(noise_src, name="r8-noise")
    noise_io = noise_run.validate_io(
        noise_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=noise_cmap,
        loop_mode="open_loop",
    )
    res_noise = noise_run.validate_model(identified, noise_io, thresholds=thresholds)
    assert res_noise.status == "unvalidated"
    assert res_noise.ready_for_tuning is False
    assert "insufficient_validation_dynamics" in res_noise.rejection_reasons

    # 2) 微小阶跃 u=[10]*18+[10.1,10.1]、实测恒 25（最大预测变化仅 0.0039 << 0.1）-> unvalidated
    tiny_src, tiny_cmap = _make_thermal_source(
        ts_20,
        [10.0] * 18 + [10.1, 10.1],
        [25.0] * 20,
        session_id="sess-r8-tiny",
        dataset_id="dataset-r8-tiny",
        output_scale=1.0,
        output_offset=0.0,
    )
    tiny_run = emberlab.create_run(tiny_src, name="r8-tiny")
    tiny_io = tiny_run.validate_io(
        tiny_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=tiny_cmap,
        loop_mode="open_loop",
    )
    res_tiny = tiny_run.validate_model(identified, tiny_io, thresholds=thresholds)
    assert res_tiny.status == "unvalidated"
    assert res_tiny.ready_for_tuning is False
    assert "insufficient_validation_dynamics" in res_tiny.rejection_reasons

    # 3) 对照：显著阶跃下传感器卡死在 25（模型预测强动态但实测不动）-> 明确判 failed
    stuck_src, stuck_cmap = _make_thermal_source(
        ts_20,
        [10.0] * 4 + [60.0] * 16,
        [25.0] * 20,
        session_id="sess-r8-stuck",
        dataset_id="dataset-r8-stuck",
        output_scale=1.0,
        output_offset=0.0,
    )
    stuck_run = emberlab.create_run(stuck_src, name="r8-stuck")
    stuck_io = stuck_run.validate_io(
        stuck_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=stuck_cmap,
        loop_mode="open_loop",
    )
    res_stuck = stuck_run.validate_model(identified, stuck_io, thresholds=thresholds)
    assert res_stuck.status == "failed"
    assert res_stuck.ready_for_tuning is False

    # 4) 对照：恒输入真初态瞬变（55 -> 25）在错误稳态假设 model_steady_state 下 -> 明确判 failed
    ts_trans = [round(i * 0.1, 6) for i in range(41)]
    y_trans = _analytical_first_order_piecewise(
        ts_trans,
        [10.0] * 41,
        y_init=55.0,
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    trans_src, trans_cmap = _make_thermal_source(
        ts_trans,
        [10.0] * 41,
        y_trans,
        session_id="sess-r8-trans-ss",
        dataset_id="dataset-r8-trans-ss",
        output_scale=1.0,
        output_offset=0.0,
    )
    trans_run = emberlab.create_run(trans_src, name="r8-trans-ss")
    trans_io = trans_run.validate_io(
        trans_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=trans_cmap,
        loop_mode="open_loop",
    )
    res_trans_fail = trans_run.validate_model(
        identified, trans_io, thresholds=thresholds, initial_output_mode="model_steady_state"
    )
    assert res_trans_fail.status == "failed"
    assert res_trans_fail.ready_for_tuning is False


def test_r9_isolated_coincidental_matches_do_not_trigger_duplicate_false_positive() -> None:
    """R9（二轮 P2）：独立不同阶跃或量化记录仅在零散点偶合不得误报 duplicate_sample_data。"""
    ts = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts]
    y_fit = _analytical_first_order_piecewise(
        ts, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts,
        u_fit,
        y_fit,
        session_id="sess-r9-fit",
        dataset_id="dataset-r9-fit",
        source_ref="memory://r9-fit",
    )
    fit_run = emberlab.create_run(fit_src, name="r9-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.1,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r9/v1",
    )

    # 独立多阶跃，仅 i=0 与 i=6 两个不连续点与拟合样本重合，其余点均独立偏移
    u_val = [10.0 if t < 0.5 else (60.0 if t < 0.7 else 30.0) for t in ts]
    y_val_base = _analytical_first_order_piecewise(
        ts, u_val, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    y_val = [v if idx in (0, 6) else v + 0.02 for idx, v in enumerate(y_val_base)]
    val_src, val_cmap = _make_thermal_source(
        ts,
        u_val,
        y_val,
        session_id="sess-r9-val",
        dataset_id="dataset-r9-val",
        source_ref="memory://r9-other",
    )
    val_run = emberlab.create_run(val_src, name="r9-val")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    res = val_run.validate_model(identified, val_io, thresholds=thresholds)
    assert res.status == "validated"
    assert res.ready_for_tuning is True
    assert res.overlap.overlap_detected is False
    assert res.rejection_reasons == ()


def test_r10_long_flat_plateau_shifted_validation_completes_in_linear_time() -> None:
    """R10（二轮 P2）：长平台（500 点）独立留出校验避免立方级扫描，耗时应远低于 0.2 秒。"""
    import time

    n_plateau = 400
    ts_fit = [round(i * 0.1, 6) for i in range(n_plateau + 60)]
    u_fit = [10.0] * n_plateau + [60.0] * 60
    y_fit = _analytical_first_order_piecewise(
        ts_fit, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-r10-fit",
        dataset_id="dataset-r10-fit",
        source_ref="memory://r10-fit",
    )
    fit_run = emberlab.create_run(fit_src, name="r10-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)

    ts_val = [round(300.0 + i * 0.1, 6) for i in range(n_plateau + 60)]
    u_val = [10.0] * n_plateau + [45.0] * 60
    y_val = _analytical_first_order_piecewise(
        ts_val, u_val, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    val_src, val_cmap = _make_thermal_source(
        ts_val,
        u_val,
        y_val,
        session_id="sess-r10-val",
        dataset_id="dataset-r10-val",
        source_ref="memory://r10-val",
    )
    val_run = emberlab.create_run(val_src, name="r10-val")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.2,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r10/v1",
    )

    t0 = time.perf_counter()
    res = val_run.validate_model(identified, val_io, thresholds=thresholds)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.2
    assert res.status == "validated"
    assert res.ready_for_tuning is True

    # 2) 超大有限时间戳 [1e300 + i*1e297] 不触发 OverflowError 或 RuntimeWarning
    huge_ts = [1e300 + i * 1e297 for i in range(6)]
    huge_src, huge_cmap = _make_thermal_source(
        huge_ts,
        [10.0, 20.0, 20.0, 30.0, 30.0, 40.0],
        [25.0, 26.0, 27.0, 28.0, 29.0, 30.0],
        session_id="sess-r10-huge-ts",
        dataset_id="dataset-r10-huge-ts",
        source_ref="memory://r10-huge-ts",
        dt=None,
    )
    huge_run = emberlab.create_run(huge_src, name="r10-huge-ts")
    huge_io = huge_run.validate_io(
        huge_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=huge_cmap,
        loop_mode="open_loop",
    )
    res_huge = huge_run.validate_model(identified, huge_io, thresholds=thresholds)
    assert res_huge.status == "failed"
    assert res_huge.ready_for_tuning is False


def test_r11_unix_epoch_shifted_replay_rejected_and_different_interval_allowed() -> None:
    """R11（三轮 P1）：Unix 时间原点平移重放须拦截，不同采样间隔的真实独立记录须放行。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_fit = _analytical_first_order_piecewise(
        ts_fit, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-r11-fit",
        dataset_id="dataset-r11-fit",
        source_ref="memory://r11-fit",
    )
    fit_run = emberlab.create_run(fit_src, name="r11-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.1,
        max_abs_bias=0.1,
        unit="degC",
        source="preregistered://r11/v1",
    )

    unix_base = 1_700_000_000.0

    # 1) 同源与异源在 Unix 时间原点 (+1.7e9) 下全量平移重放 -> 均须拒绝
    for idx, ref in enumerate((fit_io.source_ref, "memory://r11-other-ref")):
        ts_unix = [v + unix_base for v in ts_fit]
        rep_src, rep_cmap = _make_thermal_source(
            ts_unix,
            u_fit,
            y_fit,
            session_id=f"sess-r11-unix-{idx}",
            dataset_id=f"dataset-r11-unix-{idx}",
            source_ref=ref,
            dt=None,
        )
        rep_run = emberlab.create_run(rep_src, name=f"r11-unix-{idx}")
        rep_io = rep_run.validate_io(
            rep_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=rep_cmap,
            loop_mode="open_loop",
        )
        res = rep_run.validate_model(identified, rep_io, thresholds=thresholds)
        assert res.status == "unvalidated"
        assert res.ready_for_tuning is False
        assert res.overlap.overlap_detected is True
        assert "duplicate_sample_data" in res.rejection_reasons

    # 2) 部分片段平移到 Unix 时间原点（取 [2.0, 10.0] 片段）-> 同样拒绝
    part_ts = [v + unix_base for v in ts_fit[20:101]]
    part_src, part_cmap = _make_thermal_source(
        part_ts,
        u_fit[20:101],
        y_fit[20:101],
        session_id="sess-r11-unix-part",
        dataset_id="dataset-r11-unix-part",
        source_ref="memory://r11-unix-part",
        dt=None,
    )
    part_run = emberlab.create_run(part_src, name="r11-unix-part")
    part_io = part_run.validate_io(
        part_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=part_cmap,
        loop_mode="open_loop",
    )
    res_part = part_run.validate_model(identified, part_io, thresholds=thresholds)
    assert res_part.status == "unvalidated"
    assert "duplicate_sample_data" in res_part.rejection_reasons

    # 3) 对照：Unix 时间原点下真正不同采样间隔（dt=0.105s）的独立响应 -> 放行通过
    ts_diff_dt = [unix_base + i * 0.105 for i in range(100)]
    u_diff_dt = [15.0 if (t - unix_base) < 1.0 else 50.0 for t in ts_diff_dt]
    y_diff_dt = _analytical_first_order_piecewise(
        ts_diff_dt,
        u_diff_dt,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )
    diff_src, diff_cmap = _make_thermal_source(
        ts_diff_dt,
        u_diff_dt,
        y_diff_dt,
        session_id="sess-r11-diff-dt",
        dataset_id="dataset-r11-diff-dt",
        source_ref="memory://r11-diff-dt",
        dt=None,
    )
    diff_run = emberlab.create_run(diff_src, name="r11-diff-dt")
    diff_io = diff_run.validate_io(
        diff_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=diff_cmap,
        loop_mode="open_loop",
    )
    res_diff = diff_run.validate_model(identified, diff_io, thresholds=thresholds)
    assert res_diff.status == "validated"
    assert res_diff.ready_for_tuning is True
    assert res_diff.overlap.overlap_detected is False


def test_r12_small_unit_scale_replay_rejected_and_independent_small_scale_allowed() -> None:
    """R12（三轮 P1）：1e-12 A / 1e-15 A 等小量级重放须拦截，同量级不同独立记录不得误拒。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_fit_base = _analytical_first_order_piecewise(
        ts_fit, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )

    u_indep = [15.0 if t < 1.0 else 45.0 for t in ts_fit]
    y_indep_base = _analytical_first_order_piecewise(
        ts_fit,
        u_indep,
        y_init=25.0 + 0.8 * (15.0 - 10.0),
        u_base=10.0,
        y_base=25.0,
        gain=0.8,
        tau=2.0,
    )

    for scale, unit in ((1e-12, "A"), (1e-15, "A")):
        fit_src, fit_cmap = _make_thermal_source(
            ts_fit,
            u_fit,
            [v * scale for v in y_fit_base],
            session_id=f"sess-r12-fit-{scale}",
            dataset_id=f"dataset-r12-fit-{scale}",
            output_scale=scale,
            output_offset=0.0,
            output_unit=unit,
        )
        fit_run = emberlab.create_run(fit_src, name=f"r12-fit-{scale}")
        fit_io = fit_run.validate_io(
            fit_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=fit_cmap,
            loop_mode="open_loop",
        )
        identified = fit_run.identify_first_order(fit_io)
        thresholds = emberlab.ValidationThresholds(
            max_rmse=0.1 * scale,
            max_abs_bias=0.1 * scale,
            unit=unit,
            source=f"preregistered://r12/{scale}",
        )

        # 1) 全量换名重放 -> 必须拒绝
        rep_src, rep_cmap = _make_thermal_source(
            ts_fit,
            u_fit,
            [v * scale for v in y_fit_base],
            session_id=f"sess-r12-rep-{scale}",
            dataset_id=f"dataset-r12-rep-{scale}",
            output_scale=scale,
            output_offset=0.0,
            output_unit=unit,
        )
        rep_run = emberlab.create_run(rep_src, name=f"r12-rep-{scale}")
        rep_io = rep_run.validate_io(
            rep_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=rep_cmap,
            loop_mode="open_loop",
        )
        res_rep = rep_run.validate_model(identified, rep_io, thresholds=thresholds)
        assert res_rep.status == "unvalidated"
        assert res_rep.ready_for_tuning is False
        assert "duplicate_sample_data" in res_rep.rejection_reasons

        # 2) 部分片段平移重放（[2.0, 10.0] -> +20s）-> 同样必须拒绝
        part_src, part_cmap = _make_thermal_source(
            [round(t + 20.0, 6) for t in ts_fit[20:101]],
            u_fit[20:101],
            [v * scale for v in y_fit_base[20:101]],
            session_id=f"sess-r12-part-{scale}",
            dataset_id=f"dataset-r12-part-{scale}",
            output_scale=scale,
            output_offset=0.0,
            output_unit=unit,
            dt=None,
        )
        part_run = emberlab.create_run(part_src, name=f"r12-part-{scale}")
        part_io = part_run.validate_io(
            part_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=part_cmap,
            loop_mode="open_loop",
        )
        res_part = part_run.validate_model(identified, part_io, thresholds=thresholds)
        assert res_part.status == "unvalidated"
        assert "duplicate_sample_data" in res_part.rejection_reasons

        # 3) 对照：同小量级下真正独立的不同阶跃记录 -> 必须通过不得误拒
        indep_src, indep_cmap = _make_thermal_source(
            ts_fit,
            u_indep,
            [v * scale for v in y_indep_base],
            session_id=f"sess-r12-indep-{scale}",
            dataset_id=f"dataset-r12-indep-{scale}",
            output_scale=scale,
            output_offset=0.0,
            output_unit=unit,
        )
        indep_run = emberlab.create_run(indep_src, name=f"r12-indep-{scale}")
        indep_io = indep_run.validate_io(
            indep_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=indep_cmap,
            loop_mode="open_loop",
        )
        res_indep = indep_run.validate_model(identified, indep_io, thresholds=thresholds)
        assert res_indep.status == "validated"
        assert res_indep.ready_for_tuning is True
        assert res_indep.overlap.overlap_detected is False


def test_r13_high_dc_offset_partial_slices_rejected_and_min_dynamic_std_controls() -> None:
    """R13（四轮 P1）：高直流偏置下部分切片重放须拦截，并验证显式 min_dynamic_std 门槛对照。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if t < 0.5 else 60.0 for t in ts_fit]
    y_base_curve = _analytical_first_order_piecewise(
        ts_fit, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )

    dc_offset = 100_000.0
    y_pressure = [dc_offset + (v - 25.0) * 0.04 for v in y_base_curve]

    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_pressure,
        session_id="sess-r13-fit",
        dataset_id="dataset-r13-fit",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    fit_run = emberlab.create_run(fit_src, name="r13-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.identifiable is True

    strict_th = emberlab.ValidationThresholds(
        max_rmse=0.01,
        max_abs_bias=0.01,
        unit="Pa",
        source="preregistered://r13-pressure/v1",
    )

    # 1) 全量 121、前 120 及中段切片 [5:105]、[10:90]、[20:80] 换名重放 -> 全部须拒绝
    for label, sl in (
        ("full121", slice(0, 121)),
        ("prefix120", slice(0, 120)),
        ("slice_5_105", slice(5, 105)),
        ("slice_10_90", slice(10, 90)),
        ("slice_20_80", slice(20, 80)),
    ):
        rep_src, rep_cmap = _make_thermal_source(
            ts_fit[sl],
            u_fit[sl],
            y_pressure[sl],
            session_id=f"sess-r13-{label}",
            dataset_id=f"dataset-r13-{label}",
            output_scale=1.0,
            output_offset=0.0,
            output_unit="Pa",
            dt=None,
        )
        rep_run = emberlab.create_run(rep_src, name=f"r13-{label}")
        rep_io = rep_run.validate_io(
            rep_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=rep_cmap,
            loop_mode="open_loop",
        )
        res = rep_run.validate_model(identified, rep_io, thresholds=strict_th)
        assert res.status == "unvalidated", f"{label} 应被拒绝"
        assert res.ready_for_tuning is False
        assert "duplicate_sample_data" in res.rejection_reasons

    # 2) 高直流偏置下的真正独立记录 + 显式 min_dynamic_std 三档对照（None / 0.05 / 1.0）
    u_indep = [20.0 if t < 1.0 else 50.0 for t in ts_fit]
    y_indep = _analytical_first_order_piecewise(
        ts_fit,
        u_indep,
        y_init=dc_offset + 0.32,
        u_base=10.0,
        y_base=dc_offset,
        gain=0.032,
        tau=2.0,
    )
    indep_src, indep_cmap = _make_thermal_source(
        ts_fit,
        u_indep,
        y_indep,
        session_id="sess-r13-indep",
        dataset_id="dataset-r13-indep",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    indep_run = emberlab.create_run(indep_src, name="r13-indep")
    indep_io = indep_run.validate_io(
        indep_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=indep_cmap,
        loop_mode="open_loop",
    )

    for dyn_floor, expected_status, expected_ready in (
        (None, "unvalidated", False),
        (0.05, "validated", True),
        (1.0, "unvalidated", False),
    ):
        th = emberlab.ValidationThresholds(
            max_rmse=0.5,
            max_abs_bias=0.5,
            unit="Pa",
            source="preregistered://r13-dyn-floor/v1",
            min_dynamic_std=dyn_floor,
        )
        res_dyn = indep_run.validate_model(identified, indep_io, thresholds=th)
        assert res_dyn.status == expected_status
        assert res_dyn.ready_for_tuning is expected_ready
        assert res_dyn.overlap.overlap_detected is False
        assert res_dyn.dynamic_evidence is not None
        assert res_dyn.dynamic_evidence.unit == "Pa"
        assert res_dyn.dynamic_evidence.passed is expected_ready
        expected_src = "default_max_rmse" if dyn_floor is None else "explicit_min_dynamic_std"
        assert res_dyn.dynamic_evidence.threshold_source == expected_src
        assert res_dyn.dynamic_evidence.threshold == pytest.approx(
            0.5 if dyn_floor is None else dyn_floor
        )
        assert res_dyn.to_dict()["dynamic_evidence"]["passed"] is expected_ready


def test_r14_periodic_bucket_overflow_replay_rejected_and_independent_periodic_allowed() -> None:
    """R14（五轮 P1）：高重复周期输出后段切片重放（31/32/40）须拦截，真独立周期记录须放行。"""
    for repeats in (31, 32, 40):
        k = 2 * repeats
        ts = [min(i, k) * math.log(2.0) + max(0, i - k) * math.log(1.5) for i in range(k + 21)]
        u = [([12.0, 9.0] if i < k else [13.0, 8.0])[i % 2] for i in range(len(ts))]
        y = [25.0 + (i % 2) for i in range(len(ts))]

        fit_src, fit_cmap = _make_thermal_source(
            ts,
            u,
            y,
            session_id=f"sess-r14-fit-{repeats}",
            dataset_id=f"dataset-r14-fit-{repeats}",
            output_scale=1.0,
            output_offset=0.0,
            output_unit="Pa",
            dt=None,
        )
        fit_run = emberlab.create_run(fit_src, name=f"r14-fit-{repeats}")
        fit_io = fit_run.validate_io(
            fit_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=fit_cmap,
            loop_mode="open_loop",
        )
        identified = fit_run.identify_first_order(
            fit_io, baseline_input=10.0, baseline_output=25.0
        )
        assert identified.identifiable is True

        copy_src, copy_cmap = _make_thermal_source(
            ts[k:],
            u[k:],
            y[k:],
            session_id=f"sess-r14-copy-{repeats}",
            dataset_id=f"dataset-r14-copy-{repeats}",
            output_scale=1.0,
            output_offset=0.0,
            output_unit="Pa",
            dt=None,
        )
        copy_run = emberlab.create_run(copy_src, name=f"r14-copy-{repeats}")
        copy_io = copy_run.validate_io(
            copy_run.freeze_window(),
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=copy_cmap,
            loop_mode="open_loop",
        )
        th = emberlab.ValidationThresholds(
            max_rmse=0.01,
            max_abs_bias=0.01,
            unit="Pa",
            source=f"preregistered://r14/{repeats}",
        )
        res = copy_run.validate_model(identified, copy_io, thresholds=th)
        assert res.status == "unvalidated", f"repeats={repeats} 应被拒绝"
        assert res.ready_for_tuning is False
        assert "duplicate_sample_data" in res.rejection_reasons

    # 2) 对照：拟合端仅含 40 周期 ln(2) + (12/9)，独立留出端为 ln(1.5) + (13/8) -> 不重叠且应通过
    k_only = 80
    ts_train = [i * math.log(2.0) for i in range(k_only)]
    u_train = [[12.0, 9.0][i % 2] for i in range(k_only)]
    y_train = [25.0 + (i % 2) for i in range(k_only)]
    t_src, t_cmap = _make_thermal_source(
        ts_train,
        u_train,
        y_train,
        session_id="sess-r14-indep-fit",
        dataset_id="dataset-r14-indep-fit",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    t_run = emberlab.create_run(t_src, name="r14-indep-fit")
    t_io = t_run.validate_io(
        t_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=t_cmap,
        loop_mode="open_loop",
    )
    t_model = t_run.identify_first_order(t_io, baseline_input=10.0, baseline_output=25.0)

    ts_ind = [i * math.log(1.5) for i in range(21)]
    u_ind = [[13.0, 8.0][i % 2] for i in range(21)]
    y_ind = [25.0 + (i % 2) for i in range(21)]
    i_src, i_cmap = _make_thermal_source(
        ts_ind,
        u_ind,
        y_ind,
        session_id="sess-r14-indep-val",
        dataset_id="dataset-r14-indep-val",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    i_run = emberlab.create_run(i_src, name="r14-indep-val")
    i_io = i_run.validate_io(
        i_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=i_cmap,
        loop_mode="open_loop",
    )
    res_ind = i_run.validate_model(
        t_model,
        i_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.01, max_abs_bias=0.01, unit="Pa", source="preregistered://r14-indep"
        ),
    )
    assert res_ind.status == "validated"
    assert res_ind.ready_for_tuning is True
    assert res_ind.overlap.overlap_detected is False

    # 3) 对照：同输入同步长同输出键超 32 个诱饵后接尾段真复制 -> 不得静默放行，拒为 unvalidated
    dt_step = math.log(2.0)
    u_adv: list[float] = []
    # 36 个 3 步周期 [12, 9, 10]（首步均为 25->26, u=12->9，第 3 步各不同），末尾接 6 步真复制段
    for idx in range(36):
        u_adv.extend([12.0, 9.0, 10.0 + 0.05 * (idx % 5)])
    tail_start = len(u_adv)
    u_adv.extend([12.0, 9.0, 12.0, 9.0, 14.0, 8.0, 14.0])
    ts_adv = [i * dt_step for i in range(len(u_adv))]
    y_adv = _analytical_first_order_piecewise(
        ts_adv, u_adv, y_init=25.0, u_base=10.0, y_base=25.0, gain=1.0, tau=1.0
    )
    adv_src, adv_cmap = _make_thermal_source(
        ts_adv,
        u_adv,
        y_adv,
        session_id="sess-r14-adv-fit",
        dataset_id="dataset-r14-adv-fit",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    adv_run = emberlab.create_run(adv_src, name="r14-adv-fit")
    adv_io = adv_run.validate_io(
        adv_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=adv_cmap,
        loop_mode="open_loop",
    )
    adv_model = adv_run.identify_first_order(adv_io, baseline_input=10.0, baseline_output=25.0)
    adv_copy_src, adv_copy_cmap = _make_thermal_source(
        ts_adv[tail_start:],
        u_adv[tail_start:],
        y_adv[tail_start:],
        session_id="sess-r14-adv-copy",
        dataset_id="dataset-r14-adv-copy",
        output_scale=1.0,
        output_offset=0.0,
        output_unit="Pa",
        dt=None,
    )
    adv_copy_run = emberlab.create_run(adv_copy_src, name="r14-adv-copy")
    adv_copy_io = adv_copy_run.validate_io(
        adv_copy_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=adv_copy_cmap,
        loop_mode="open_loop",
    )
    res_adv = adv_copy_run.validate_model(
        adv_model,
        adv_copy_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.05, max_abs_bias=0.05, unit="Pa", source="preregistered://r14-adv"
        ),
    )
    assert res_adv.status == "unvalidated"
    assert res_adv.ready_for_tuning is False
    assert any(
        r in res_adv.rejection_reasons
        for r in ("duplicate_sample_data", "duplicate_check_inconclusive")
    )


def test_r15_single_transition_and_short_slice_copies_rejected_with_independent_controls() -> None:
    """R15（复审 P1）：单动态跳变与 2-3 点短片段精确复制须拒绝，独立短记录与平基线对照须放行。"""
    ts_fit = [round(i * 0.1, 6) for i in range(121)]
    u_fit = [10.0 if i < 10 else 60.0 for i in range(121)]
    y_fit = _analytical_first_order_piecewise(
        ts_fit, u_fit, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    fit_src, fit_cmap = _make_thermal_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id="sess-r15-fit",
        dataset_id="dataset-r15-fit",
        source_ref="memory://r15-fit",
        output_scale=1.0,
        output_offset=0.0,
    )
    fit_run = emberlab.create_run(fit_src, name="r15-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    th_default = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://r15/v1",
    )

    # A) 5 点复制 fit[7:12]（仅 1 次动态跳变，默认 first_sample + min_sample_count=4）-> 拒绝
    cut_a = slice(7, 12)
    src_a, cmap_a = _make_thermal_source(
        [round(i * 0.1, 6) for i in range(5)],
        u_fit[cut_a],
        y_fit[cut_a],
        session_id="sess-r15-copy-a",
        dataset_id="dataset-r15-copy-a",
        source_ref="memory://r15-copy-a",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_a = emberlab.create_run(src_a, name="r15-copy-a")
    io_a = run_a.validate_io(
        run_a.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_a,
        loop_mode="open_loop",
    )
    res_a = run_a.validate_model(identified, io_a, thresholds=th_default)
    assert res_a.status == "unvalidated"
    assert res_a.ready_for_tuning is False
    assert res_a.overlap.leakage_detected is True
    assert "duplicate_sample_data" in res_a.rejection_reasons

    # B) 3 点复制 fit[11:14]（explicit + min_sample_count=3）-> 拒绝
    cut_b = slice(11, 14)
    src_b, cmap_b = _make_thermal_source(
        [round(i * 0.1, 6) for i in range(3)],
        u_fit[cut_b],
        y_fit[cut_b],
        session_id="sess-r15-copy-b",
        dataset_id="dataset-r15-copy-b",
        source_ref="memory://r15-copy-b",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_b = emberlab.create_run(src_b, name="r15-copy-b")
    io_b = run_b.validate_io(
        run_b.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_b,
        loop_mode="open_loop",
    )
    th_b = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://r15-b/v1",
        min_sample_count=3,
    )
    res_b = run_b.validate_model(
        identified,
        io_b,
        thresholds=th_b,
        initial_output_mode="explicit",
        initial_output=float(io_b.output.physical_values[0]),
    )
    assert res_b.status == "unvalidated"
    assert res_b.ready_for_tuning is False
    assert res_b.overlap.leakage_detected is True
    assert "duplicate_sample_data" in res_b.rejection_reasons

    # C) 4 点复制 fit[8:12]（单动态跳变 + explicit + min_sample_count=4）-> 拒绝
    cut_c = slice(8, 12)
    src_c, cmap_c = _make_thermal_source(
        [round(i * 0.1, 6) for i in range(4)],
        u_fit[cut_c],
        y_fit[cut_c],
        session_id="sess-r15-copy-c",
        dataset_id="dataset-r15-copy-c",
        source_ref="memory://r15-copy-c",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_c = emberlab.create_run(src_c, name="r15-copy-c")
    io_c = run_c.validate_io(
        run_c.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_c,
        loop_mode="open_loop",
    )
    res_c = run_c.validate_model(
        identified,
        io_c,
        thresholds=th_default,
        initial_output_mode="explicit",
        initial_output=float(io_c.output.physical_values[0]),
    )
    assert res_c.status == "unvalidated"
    assert res_c.ready_for_tuning is False
    assert res_c.overlap.leakage_detected is True
    assert "duplicate_sample_data" in res_c.rejection_reasons

    # D) 2 点复制 fit[10:12]（单动态跳变 + explicit + min_sample_count=2）-> 拒绝
    cut_d = slice(10, 12)
    src_d, cmap_d = _make_thermal_source(
        [round(i * 0.1, 6) for i in range(2)],
        u_fit[cut_d],
        y_fit[cut_d],
        session_id="sess-r15-copy-d",
        dataset_id="dataset-r15-copy-d",
        source_ref="memory://r15-copy-d",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_d = emberlab.create_run(src_d, name="r15-copy-d")
    io_d = run_d.validate_io(
        run_d.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_d,
        loop_mode="open_loop",
    )
    th_d = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        unit="degC",
        source="preregistered://r15-d/v1",
        min_sample_count=2,
    )
    res_d = run_d.validate_model(
        identified,
        io_d,
        thresholds=th_d,
        initial_output_mode="explicit",
        initial_output=float(io_d.output.physical_values[0]),
    )
    assert res_d.status == "unvalidated"
    assert res_d.ready_for_tuning is False
    assert res_d.overlap.leakage_detected is True
    assert "duplicate_sample_data" in res_d.rejection_reasons

    # E) 独立对照：同平基线前段 [10,10,10] 后接不同阶跃幅值 45%（5 点与 3 点独立短记录）-> 放行
    ts_e5 = [round(i * 0.1, 6) for i in range(5)]
    u_e5 = [10.0, 10.0, 10.0, 45.0, 45.0]
    y_e5 = _analytical_first_order_piecewise(
        ts_e5, u_e5, y_init=25.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    src_e5, cmap_e5 = _make_thermal_source(
        ts_e5,
        u_e5,
        y_e5,
        session_id="sess-r15-indep-5",
        dataset_id="dataset-r15-indep-5",
        source_ref="memory://r15-indep-5",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_e5 = emberlab.create_run(src_e5, name="r15-indep-5")
    io_e5 = run_e5.validate_io(
        run_e5.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_e5,
        loop_mode="open_loop",
    )
    res_e5 = run_e5.validate_model(identified, io_e5, thresholds=th_default)
    assert res_e5.status == "validated"
    assert res_e5.ready_for_tuning is True
    assert res_e5.overlap.overlap_detected is False

    ts_e3 = [round(i * 0.1, 6) for i in range(3)]
    u_e3 = [45.0, 45.0, 45.0]
    y_e3 = _analytical_first_order_piecewise(
        ts_e3, u_e3, y_init=26.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
    )
    src_e3, cmap_e3 = _make_thermal_source(
        ts_e3,
        u_e3,
        y_e3,
        session_id="sess-r15-indep-3",
        dataset_id="dataset-r15-indep-3",
        source_ref="memory://r15-indep-3",
        output_scale=1.0,
        output_offset=0.0,
    )
    run_e3 = emberlab.create_run(src_e3, name="r15-indep-3")
    io_e3 = run_e3.validate_io(
        run_e3.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_e3,
        loop_mode="open_loop",
    )
    res_e3 = run_e3.validate_model(
        identified,
        io_e3,
        thresholds=th_b,
        initial_output_mode="explicit",
        initial_output=26.0,
    )
    assert res_e3.status == "validated"
    assert res_e3.ready_for_tuning is True
    assert res_e3.overlap.overlap_detected is False
