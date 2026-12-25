"""一阶系统辨识公开接口接缝测试（Issue #5 / v0.1 T04）。"""

from __future__ import annotations

import math

import numpy as np
import pytest

import emberlab


def _analytical_step_response(
    timestamps: list[float],
    *,
    step_time: float,
    u0: float,
    u1: float,
    y0: float,
    gain: float,
    tau: float,
) -> tuple[list[float], list[float]]:
    """独立解析计算一阶连续系统阶跃响应真值，用于预登记容差核验。"""
    u_vals: list[float] = []
    y_vals: list[float] = []
    delta_u = u1 - u0
    for ts in timestamps:
        if ts < step_time:
            u_vals.append(u0)
            y_vals.append(y0)
        else:
            u_vals.append(u1)
            dt = ts - step_time
            y_vals.append(y0 + gain * delta_u * (1.0 - math.exp(-dt / tau)))
    return (u_vals, y_vals)


def _make_thermal_step_source(
    *,
    gain: float = 0.8,
    tau: float = 2.0,
    u0: float = 10.0,
    u1: float = 60.0,
    y0: float = 25.0,
    step_time: float = 0.5,
    dt: float = 0.1,
    duration: float = 12.0,
    session_id: str = "sess-thermal-step-001",
    time_unit: str = "s",
    input_scale: float = 0.1,
    input_offset: float = 0.0,
    output_scale: float = 0.05,
    output_offset: float = -25.0,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造带原始整型通道与 TOML 换算的教学加热块阶跃录制测试夹具。"""
    n_steps = int(round(duration / dt)) + 1
    timestamps = [round(idx * dt, 6) for idx in range(n_steps)]
    u_phys, y_phys = _analytical_step_response(
        timestamps,
        step_time=step_time,
        u0=u0,
        u1=u1,
        y0=y0,
        gain=gain,
        tau=tau,
    )
    samples: list[emberlab.Sample] = []
    for ts, u_val, y_val in zip(timestamps, u_phys, y_phys, strict=True):
        raw_u = int(round((u_val - input_offset) / input_scale))
        raw_y = (y_val - output_offset) / output_scale
        samples.append(emberlab.Sample(channel_id="pwm_raw", timestamp=ts, value=raw_u))
        samples.append(emberlab.Sample(channel_id="temp_adc", timestamp=ts, value=raw_y))

    session = emberlab.Session(
        session_id=session_id,
        source_id="recording://fixture/thermal-step",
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
        dataset_id="fixture-thermal-step-v1",
        source_ref="memory://fixture-thermal-step",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session_id,
                received_at=duration + 0.05,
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
                    "unit": "%",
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
                    "unit": "degC",
                    "scale": output_scale,
                    "offset": output_offset,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "ntc_cal_2026",
                },
            },
        },
        source_ref="memory://thermal-channels.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def test_identify_first_order_returns_model_units_residuals_uncertainty_and_traceability() -> None:
    """S1：从校验后的教学加热块阶跃响应辨识一阶模型，输出参数、单位、拟合残差与不确定性依据。"""
    source, cmap = _make_thermal_step_source(gain=0.8, tau=2.0, u0=10.0, u1=60.0, y0=25.0)
    run = emberlab.create_run(source, name="thermal-first-order-id")
    window = run.freeze_window()
    io_result = run.validate_io(
        window,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"ambient_c": 25.0, "rig": "thermal_block_v1"},
    )

    result = run.identify_first_order(io_result)

    assert result.status == "unvalidated"
    assert result.identifiable is True
    assert result.ready_for_tuning is False
    assert result.rejection_reasons == ()

    assert result.run_id == run.run_id
    assert result.experiment_name == "thermal-first-order-id"
    assert result.io_validation_id == io_result.validation_id
    assert result.window_snapshot_id == window.snapshot_id
    assert result.dataset_id == "fixture-thermal-step-v1"
    assert result.channel_map_ref == "memory://thermal-channels.toml"
    assert result.loop_mode == "open_loop"
    assert result.operating_condition["ambient_c"] == 25.0
    assert result.operating_condition["rig"] == "thermal_block_v1"
    assert result.time_range == pytest.approx((0.0, 12.0))
    assert result.input_channel_id == "pwm_raw"
    assert result.output_channel_id == "temp_adc"
    assert result.input_unit == "%"
    assert result.output_unit == "degC"
    assert result.time_unit == "s"

    assert result.model is not None
    assert result.model.gain == pytest.approx(0.8, abs=1e-4)
    assert result.model.time_constant == pytest.approx(2.0, abs=1e-4)
    assert result.model.gain_unit == "degC/%"
    assert result.model.time_constant_unit == "s"
    assert result.model.baseline_input == pytest.approx(10.0, abs=1e-4)
    assert result.model.baseline_output == pytest.approx(25.0, abs=1e-3)
    assert result.model.input_unit == "%"
    assert result.model.output_unit == "degC"
    assert result.model.time_unit == "s"

    assert result.fitted_output is not None
    assert result.residuals is not None
    assert result.measured_input is not None
    assert result.timestamps.flags.writeable is False
    assert result.measured_input.flags.writeable is False
    assert result.measured_output.flags.writeable is False
    assert result.fitted_output.flags.writeable is False
    assert result.residuals.flags.writeable is False
    assert np.allclose(result.residuals, result.measured_output - result.fitted_output)

    assert result.fit_metrics is not None
    assert result.fit_metrics.unit == "degC"
    assert result.fit_metrics.rmse < 1e-4
    assert abs(result.fit_metrics.bias) < 1e-4
    assert result.fit_metrics.max_abs_error < 1e-3
    assert result.fit_metrics.r2 > 0.999999

    assert result.uncertainty is not None
    assert math.isfinite(result.uncertainty.gain_std_error)
    assert math.isfinite(result.uncertainty.time_constant_std_error)
    assert result.uncertainty.gain_std_error >= 0.0
    assert result.uncertainty.time_constant_std_error >= 0.0
    assert result.uncertainty.gain_ci_95[0] <= result.model.gain <= result.uncertainty.gain_ci_95[1]
    assert (
        result.uncertainty.time_constant_ci_95[0]
        <= result.model.time_constant
        <= result.uncertainty.time_constant_ci_95[1]
    )
    assert math.isfinite(result.uncertainty.jacobian_condition_number)
    assert result.uncertainty.degrees_of_freedom > 0
    assert result.uncertainty.basis

    assert result.input_snapshot is not None
    assert result.input_snapshot.raw_values[0] == 100
    assert result.input_snapshot.raw_values[-1] == 600
    assert result.input_snapshot.declaration.alias == "pwm_raw"
    assert result.output_snapshot.declaration.alias == "temp_out"
    assert result in run.first_order_identifications
    assert any("尚未验证" in note or "留出" in note for note in result.limitations)


def test_identify_first_order_rejects_io_validation_from_other_run() -> None:
    """S1：跨 Run 传入非当前运行的 IOValidationResult 必须显式报错。"""
    source, cmap = _make_thermal_step_source()
    run_a = emberlab.create_run(source, name="run-a")
    run_b = emberlab.create_run(source, name="run-b")
    window_a = run_a.freeze_window()
    io_a = run_a.validate_io(
        window_a,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    with pytest.raises(ValueError, match="不属于当前运行"):
        run_b.identify_first_order(io_a)


def _analytical_piecewise_response(
    timestamps: list[float],
    inputs: list[float],
    *,
    y_init: float,
    u_base: float,
    y_base: float,
    gain: float,
    tau: float,
) -> list[float]:
    """独立解析求解分段常值输入在非均匀时间轴上的一阶 ODE 响应真值。"""
    y_vals = [y_init]
    for idx in range(len(timestamps) - 1):
        dt = timestamps[idx + 1] - timestamps[idx]
        y_eq = y_base + gain * (inputs[idx] - u_base)
        y_next = y_eq + (y_vals[-1] - y_eq) * math.exp(-dt / tau)
        y_vals.append(y_next)
    return y_vals


def _make_custom_io_source(
    timestamps: list[float],
    u_vals: list[float],
    y_vals: list[float],
    *,
    input_unit: str = "V",
    output_unit: str = "rad/s",
    input_quantity: str = "voltage",
    output_quantity: str = "angular_velocity",
    time_unit: str = "s",
    session_id: str = "sess-custom-001",
    expected_interval: float | None = None,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """根据指定物理输入输出序列构造录制数据源与已确认 TOML 通道映射。"""
    samples: list[emberlab.Sample] = []
    for ts, u_val, y_val in zip(timestamps, u_vals, y_vals, strict=True):
        samples.append(emberlab.Sample(channel_id="u_in", timestamp=ts, value=u_val))
        samples.append(emberlab.Sample(channel_id="y_out", timestamp=ts, value=y_val))

    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit=time_unit,
        status="closed",
        firmware="stm32f4-motor-bench@0.1.0",
    )
    channels = {
        "u_in": emberlab.Channel(
            channel_id="u_in",
            name="实际输入",
            variable="ctrl.u_applied",
            value_type="float64",
            unit=input_unit,
            quantity=input_quantity,
            observed_since=timestamps[0],
            expected_interval=expected_interval,
        ),
        "y_out": emberlab.Channel(
            channel_id="y_out",
            name="测量输出",
            variable="sensor.y_meas",
            value_type="float64",
            unit=output_unit,
            quantity=output_quantity,
            observed_since=timestamps[0],
            expected_interval=expected_interval,
        ),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id=f"dataset-{session_id}",
        source_ref=f"memory://{session_id}",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session_id,
                received_at=timestamps[-1] + 0.01,
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "u_in": {
                    "variable": "ctrl.u_applied",
                    "name": "实际输入",
                    "quantity": input_quantity,
                    "unit": input_unit,
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
                "y_out": {
                    "variable": "sensor.y_meas",
                    "name": "测量输出",
                    "quantity": output_quantity,
                    "unit": output_unit,
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
            },
        },
        source_ref=f"memory://{session_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def test_identify_first_order_noisy_ground_truth_within_preregistered_tolerance() -> None:
    """S2：含零均值高斯噪声的已知真值阶跃响应满足预登记容差，且 95% 置信区间覆盖真值。"""
    true_gain = 12.5
    true_tau = 0.45
    noise_sigma = 0.15
    dt = 0.02
    timestamps = [round(idx * dt, 6) for idx in range(501)]
    u_vals, y_clean = _analytical_step_response(
        timestamps,
        step_time=0.4,
        u0=0.0,
        u1=2.0,
        y0=0.0,
        gain=true_gain,
        tau=true_tau,
    )
    rng = np.random.default_rng(20261226)
    noise = rng.normal(0.0, noise_sigma, size=len(timestamps))
    y_noisy = [float(y + e) for y, e in zip(y_clean, noise, strict=True)]

    source, cmap = _make_custom_io_source(
        timestamps,
        u_vals,
        y_noisy,
        input_unit="V",
        output_unit="rad/s",
        time_unit="s",
        session_id="sess-motor-noisy",
        expected_interval=dt,
    )
    run = emberlab.create_run(source, name="motor-noisy-ground-truth")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"load_g": 0.0},
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unvalidated"
    assert result.model is not None
    assert result.uncertainty is not None
    assert result.fit_metrics is not None
    # 预登记容差：增益 <= 1.2%（0.15），时间常数 <= 4.5%（0.02）。
    assert result.model.gain == pytest.approx(true_gain, abs=0.15)
    assert result.model.time_constant == pytest.approx(true_tau, abs=0.02)
    assert result.model.gain_unit == "rad/s/V"
    assert result.model.time_constant_unit == "s"
    assert result.uncertainty.residual_std == pytest.approx(noise_sigma, rel=0.15)
    assert result.uncertainty.gain_std_error > 0.0
    assert result.uncertainty.time_constant_std_error > 0.0
    assert abs(result.model.gain - true_gain) <= 3.0 * result.uncertainty.gain_std_error
    assert (
        abs(result.model.time_constant - true_tau)
        <= 3.0 * result.uncertainty.time_constant_std_error
    )

    # 噪声幅值加倍时，残差标准差与参数标准误应近似按比例增大。
    y_noisy_2x = [float(y + 2.0 * e) for y, e in zip(y_clean, noise, strict=True)]
    source_2x, cmap_2x = _make_custom_io_source(
        timestamps,
        u_vals,
        y_noisy_2x,
        input_unit="V",
        output_unit="rad/s",
        time_unit="s",
        session_id="sess-motor-noisy-2x",
        expected_interval=dt,
    )
    run_2x = emberlab.create_run(source_2x, name="motor-noisy-2x")
    io_2x = run_2x.validate_io(
        run_2x.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_2x,
        loop_mode="open_loop",
    )
    res_2x = run_2x.identify_first_order(io_2x)
    assert res_2x.uncertainty is not None
    assert res_2x.uncertainty.residual_std == pytest.approx(
        2.0 * result.uncertainty.residual_std,
        rel=0.05,
    )
    assert res_2x.uncertainty.time_constant_std_error == pytest.approx(
        2.0 * result.uncertainty.time_constant_std_error,
        rel=0.1,
    )


def test_identify_first_order_nonuniform_multistep_negative_gain_and_predict() -> None:
    """S2：非均匀采样时间轴、多阶跃激励与负增益（冷却）精确辨识并支持前向预测。"""
    true_gain = -1.5
    true_tau = 1.2
    u_base = 20.0
    y_base = 60.0

    dts = [0.05, 0.12, 0.08, 0.2, 0.06, 0.15] * 14
    timestamps = [0.0]
    for step_dt in dts:
        timestamps.append(round(timestamps[-1] + step_dt, 6))

    u_vals: list[float] = []
    for ts in timestamps:
        if ts < 1.0:
            u_vals.append(20.0)
        elif ts < 4.5:
            u_vals.append(50.0)
        else:
            u_vals.append(30.0)

    y_vals = _analytical_piecewise_response(
        timestamps,
        u_vals,
        y_init=y_base,
        u_base=u_base,
        y_base=y_base,
        gain=true_gain,
        tau=true_tau,
    )
    source, cmap = _make_custom_io_source(
        timestamps,
        u_vals,
        y_vals,
        input_unit="%",
        output_unit="degC",
        input_quantity="fan_duty",
        output_quantity="temperature",
        time_unit="s",
        session_id="sess-cooling-nonuniform",
    )
    run = emberlab.create_run(source, name="cooling-multistep")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unvalidated"
    assert result.model is not None
    assert result.model.gain == pytest.approx(true_gain, abs=1e-4)
    assert result.model.time_constant == pytest.approx(true_tau, abs=1e-4)

    holdout_ts = [0.0, 0.3, 0.8, 1.5, 2.5, 4.0]
    holdout_u = [40.0, 40.0, 10.0, 10.0, 35.0, 35.0]
    expected_holdout = _analytical_piecewise_response(
        holdout_ts,
        holdout_u,
        y_init=55.0,
        u_base=u_base,
        y_base=y_base,
        gain=true_gain,
        tau=true_tau,
    )
    predicted = result.model.predict(holdout_ts, holdout_u, initial_output=55.0)
    assert predicted.flags.writeable is False
    assert predicted.tolist() == pytest.approx(expected_holdout, abs=1e-3)


def test_identify_first_order_fit_initial_state_and_explicit_baseline() -> None:
    """S2：非稳态初值（fit_initial_state=True）与显式基线参数均可精确恢复模型参数。"""
    true_gain = 0.6
    true_tau = 1.8
    u_base = 10.0
    y_base = 25.0
    y_init = 42.0

    timestamps = [round(idx * 0.1, 6) for idx in range(121)]
    u_vals = [10.0 if ts < 3.0 else 50.0 for ts in timestamps]
    y_vals = _analytical_piecewise_response(
        timestamps,
        u_vals,
        y_init=y_init,
        u_base=u_base,
        y_base=y_base,
        gain=true_gain,
        tau=true_tau,
    )
    source, cmap = _make_custom_io_source(
        timestamps,
        u_vals,
        y_vals,
        input_unit="%",
        output_unit="degC",
        time_unit="s",
        session_id="sess-nonsteady-init",
        expected_interval=0.1,
    )
    run = emberlab.create_run(source, name="nonsteady-init")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    result_free = run.identify_first_order(io_res, fit_initial_state=True)
    assert result_free.model is not None
    assert result_free.model.gain == pytest.approx(true_gain, abs=1e-4)
    assert result_free.model.time_constant == pytest.approx(true_tau, abs=1e-4)
    assert result_free.model.baseline_output == pytest.approx(y_base, abs=1e-3)
    assert result_free.model.initial_output == pytest.approx(y_init, abs=1e-3)

    result_fixed = run.identify_first_order(
        io_res,
        baseline_input=u_base,
        baseline_output=y_base,
        fit_initial_state=True,
    )
    assert result_fixed.model is not None
    assert result_fixed.model.gain == pytest.approx(true_gain, abs=1e-4)
    assert result_fixed.model.time_constant == pytest.approx(true_tau, abs=1e-4)
    assert result_fixed.model.baseline_input == pytest.approx(u_base)
    assert result_fixed.model.baseline_output == pytest.approx(y_base)
    assert result_fixed.model.initial_output == pytest.approx(y_init, abs=1e-3)


def test_identify_first_order_millisecond_time_unit_is_scale_invariant() -> None:
    """S2：毫秒时间基准下时间常数按 ms 输出且列归一化雅可比条件数与秒基准一致。"""
    source_s, cmap_s = _make_thermal_step_source(
        gain=0.8, tau=2.0, step_time=0.5, dt=0.1, duration=12.0, time_unit="s"
    )
    source_ms, cmap_ms = _make_thermal_step_source(
        gain=0.8, tau=2000.0, step_time=500.0, dt=100.0, duration=12000.0, time_unit="ms"
    )

    run_s = emberlab.create_run(source_s, name="unit-s")
    io_s = run_s.validate_io(
        run_s.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_s,
        loop_mode="open_loop",
    )
    res_s = run_s.identify_first_order(io_s)

    run_ms = emberlab.create_run(source_ms, name="unit-ms")
    io_ms = run_ms.validate_io(
        run_ms.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_ms,
        loop_mode="open_loop",
    )
    res_ms = run_ms.identify_first_order(io_ms)

    assert res_s.model is not None and res_ms.model is not None
    assert res_s.uncertainty is not None and res_ms.uncertainty is not None
    assert res_ms.model.time_constant == pytest.approx(2000.0, abs=0.1)
    assert res_ms.model.time_constant_unit == "ms"
    assert res_ms.time_unit == "ms"
    assert res_ms.uncertainty.jacobian_condition_number == pytest.approx(
        res_s.uncertainty.jacobian_condition_number,
        rel=1e-3,
    )


def test_first_order_model_predict_validates_inputs() -> None:
    """S2：FirstOrderModel.predict 拒绝空序列、长度不匹配、非有限值与非单调时间轴。"""
    model = emberlab.FirstOrderModel(
        gain=0.8,
        gain_unit="degC/%",
        time_constant=2.0,
        time_constant_unit="s",
        baseline_input=10.0,
        baseline_output=25.0,
        steady_state_offset=17.0,
        initial_output=25.0,
        input_unit="%",
        output_unit="degC",
        time_unit="s",
    )

    with pytest.raises(ValueError, match="不能为空"):
        model.predict([], [])
    with pytest.raises(ValueError, match="等长"):
        model.predict([0.0, 0.1], [10.0])
    with pytest.raises(ValueError, match="有限数值"):
        model.predict([0.0, float("nan")], [10.0, 20.0])
    with pytest.raises(ValueError, match="严格单调递增"):
        model.predict([0.0, 0.1, 0.1], [10.0, 20.0, 20.0])


def test_identify_first_order_rejects_constant_and_last_sample_only_input() -> None:
    """S3：全区间常值输入与仅末尾样本变化的无效激励均应拒绝辨识并保留可审计记录。"""
    timestamps = [round(idx * 0.1, 6) for idx in range(30)]
    u_const = [20.0] * len(timestamps)
    y_vals = [25.0 + 0.05 * idx for idx in range(len(timestamps))]

    source, cmap = _make_custom_io_source(
        timestamps, u_const, y_vals, session_id="sess-const-input", expected_interval=0.1
    )
    run = emberlab.create_run(source, name="reject-const-input")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unidentifiable"
    assert result.identifiable is False
    assert result.ready_for_tuning is False
    assert result.model is None
    assert result.fitted_output is None
    assert result.residuals is None
    assert result.fit_metrics is None
    assert result.uncertainty is None
    assert "constant_input" in result.rejection_reasons
    assert "insufficient" in result.quality_flags
    assert result in run.first_order_identifications

    # 仅最后一点变化对 ZOH 递推无任何作用，同样视为无有效变化。
    u_last_only = [20.0] * (len(timestamps) - 1) + [60.0]
    source_last, cmap_last = _make_custom_io_source(
        timestamps, u_last_only, y_vals, session_id="sess-last-only", expected_interval=0.1
    )
    run_last = emberlab.create_run(source_last, name="reject-last-only")
    io_last = run_last.validate_io(
        run_last.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_last,
        loop_mode="open_loop",
    )
    res_last = run_last.identify_first_order(io_last)
    assert res_last.status == "unidentifiable"
    assert "constant_input" in res_last.rejection_reasons


def test_identify_first_order_rejects_insufficient_input_variation() -> None:
    """S3：输入变化幅值低于 min_input_variation 阈值时拒绝辨识。"""
    source, cmap = _make_thermal_step_source(u0=10.0, u1=10.2, gain=0.8, tau=2.0)
    run = emberlab.create_run(source, name="reject-small-step")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.identify_first_order(io_res, min_input_variation=1.0)

    assert result.status == "unidentifiable"
    assert result.model is None
    assert "insufficient_input_variation" in result.rejection_reasons


def test_identify_first_order_rejects_missing_actual_input_and_reference_only() -> None:
    """S3：缺少实际输入或闭环仅有参考指令时拒绝生成对象模型。"""
    timestamps = [round(idx * 0.1, 6) for idx in range(25)]
    ref_vals = [25.0 if ts < 0.5 else 45.0 for ts in timestamps]
    y_vals = [
        25.0 if ts < 0.5 else 25.0 + 20.0 * (1.0 - math.exp(-(ts - 0.5) / 1.0))
        for ts in timestamps
    ]

    samples: list[emberlab.Sample] = []
    for ts, r_val, y_val in zip(timestamps, ref_vals, y_vals, strict=True):
        samples.append(emberlab.Sample(channel_id="temp_ref", timestamp=ts, value=r_val))
        samples.append(emberlab.Sample(channel_id="temp_meas", timestamp=ts, value=y_val))

    session = emberlab.Session(
        session_id="sess-ref-only",
        source_id="recording://fixture/ref-only",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="fixture-ref-only",
        source_ref="memory://fixture-ref-only",
        session=session,
        channels={
            "temp_ref": emberlab.Channel(
                channel_id="temp_ref",
                name="温度目标值",
                variable="ctrl.temp_sp",
                value_type="float64",
                unit="degC",
                expected_interval=0.1,
            ),
            "temp_meas": emberlab.Channel(
                channel_id="temp_meas",
                name="实测温度",
                variable="sensor.temp_c",
                value_type="float64",
                unit="degC",
                expected_interval=0.1,
            ),
        },
        batches=(emberlab.Batch(batch_seq=1, session_id="sess-ref-only", samples=tuple(samples)),),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "temp_ref": {
                    "variable": "ctrl.temp_sp",
                    "unit": "degC",
                    "confirmation_status": "confirmed",
                    "role": "reference_command",
                },
                "temp_meas": {
                    "variable": "sensor.temp_c",
                    "unit": "degC",
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
            },
        }
    )

    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="reject-ref-only")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="temp_meas",
        reference_channel="temp_ref",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unidentifiable"
    assert result.identifiable is False
    assert result.model is None
    assert result.input_snapshot is None
    assert result.measured_input is None
    assert result.output_snapshot.channel_id == "temp_meas"
    assert "missing_actual_input" in result.rejection_reasons
    assert "io_not_ready" in result.rejection_reasons
    assert "reference_only_input" in result.rejection_reasons


def test_identify_first_order_rejects_discontinuous_and_unknown_unit_windows() -> None:
    """S3：采样断点与未知单位等上游降级 I/O 结果必须拒绝辨识。"""
    timestamps = [round(idx * 0.1, 6) for idx in range(20)]
    u_vals, y_vals = _analytical_step_response(
        timestamps, step_time=0.5, u0=10.0, u1=50.0, y0=25.0, gain=0.8, tau=1.0
    )
    batch1 = emberlab.Batch(
        batch_seq=1,
        session_id="sess-disc",
        samples=tuple(
            sample
            for idx in range(10)
            for sample in (
                emberlab.Sample(channel_id="u_in", timestamp=timestamps[idx], value=u_vals[idx]),
                emberlab.Sample(channel_id="y_out", timestamp=timestamps[idx], value=y_vals[idx]),
            )
        ),
    )
    batch2 = emberlab.Batch(
        batch_seq=2,
        session_id="sess-disc",
        discontinuous=True,
        boundary_reason="probe_reset",
        samples=tuple(
            sample
            for idx in range(10, 20)
            for sample in (
                emberlab.Sample(channel_id="u_in", timestamp=timestamps[idx], value=u_vals[idx]),
                emberlab.Sample(channel_id="y_out", timestamp=timestamps[idx], value=y_vals[idx]),
            )
        ),
    )
    session = emberlab.Session(
        session_id="sess-disc",
        source_id="recording://fixture/disc",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="fixture-disc",
        source_ref="memory://fixture-disc",
        session=session,
        channels={
            "u_in": emberlab.Channel(
                channel_id="u_in", name="输入", variable="ctrl.u", value_type="float64", unit="%"
            ),
            "y_out": emberlab.Channel(
                channel_id="y_out",
                name="输出",
                variable="sensor.y",
                value_type="float64",
                unit="degC",
            ),
        },
        batches=(batch1, batch2),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "u_in": {
                    "variable": "ctrl.u",
                    "unit": "%",
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
                "y_out": {
                    "variable": "sensor.y",
                    "unit": "degC",
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
            },
        }
    )
    run_disc = emberlab.create_run(emberlab.RecordingSource(dataset), name="reject-disc")
    io_disc = run_disc.validate_io(
        run_disc.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_disc = run_disc.identify_first_order(io_disc)
    assert res_disc.status == "unidentifiable"
    assert "discontinuous_window" in res_disc.rejection_reasons
    assert "discontinuous" in res_disc.quality_flags

    # 未知单位同样被拒绝。
    source_no_unit, _ = _make_thermal_step_source()
    cmap_no_unit = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "pwm_raw": {
                    "variable": "ctrl.heater_ccr",
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
                "temp_out": {
                    "variable": "sensor.block_temp_adc",
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
            },
        }
    )
    run_nu = emberlab.create_run(source_no_unit, name="reject-unknown-unit")
    io_nu = run_nu.validate_io(
        run_nu.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap_no_unit,
        loop_mode="open_loop",
    )
    res_nu = run_nu.identify_first_order(io_nu)
    assert res_nu.status == "unidentifiable"
    assert "unknown_unit" in res_nu.rejection_reasons


def test_identify_first_order_rejects_short_duplicate_ts_and_flat_output() -> None:
    """S3：样本数不足、重复时间戳及卡死常值输出（雅可比奇异）均拒绝输出参数。"""
    # 1. 样本数不足（仅 3 点）
    src_short, cmap_short = _make_custom_io_source(
        [0.0, 0.1, 0.2], [10.0, 50.0, 50.0], [25.0, 25.0, 27.0], session_id="sess-short"
    )
    run_short = emberlab.create_run(src_short, name="reject-short")
    io_short = run_short.validate_io(
        run_short.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_short,
        loop_mode="open_loop",
    )
    res_short = run_short.identify_first_order(io_short)
    assert res_short.status == "unidentifiable"
    assert "insufficient_samples" in res_short.rejection_reasons

    # 2. 重复时间戳（非严格递增）
    src_dup, cmap_dup = _make_custom_io_source(
        [0.0, 0.1, 0.1, 0.2, 0.3],
        [10.0, 50.0, 50.0, 50.0, 50.0],
        [25.0, 25.0, 26.0, 28.0, 30.0],
        session_id="sess-dup-ts",
    )
    run_dup = emberlab.create_run(src_dup, name="reject-dup-ts")
    io_dup = run_dup.validate_io(
        run_dup.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_dup,
        loop_mode="open_loop",
    )
    res_dup = run_dup.identify_first_order(io_dup)
    assert res_dup.status == "unidentifiable"
    assert "non_monotonic_timestamps" in res_dup.rejection_reasons

    # 3. 阶跃输入下传感器卡死常值输出（增益为 0，时间常数不可辨识）
    ts_flat = [round(idx * 0.1, 6) for idx in range(40)]
    u_flat = [10.0 if ts < 0.5 else 60.0 for ts in ts_flat]
    y_flat = [25.0] * len(ts_flat)
    src_flat, cmap_flat = _make_custom_io_source(
        ts_flat, u_flat, y_flat, session_id="sess-flat-out", expected_interval=0.1
    )
    run_flat = emberlab.create_run(src_flat, name="reject-flat-out")
    io_flat = run_flat.validate_io(
        run_flat.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_flat,
        loop_mode="open_loop",
    )
    res_flat = run_flat.identify_first_order(io_flat)
    assert res_flat.status == "unidentifiable"
    assert res_flat.model is None
    assert "singular_jacobian" in res_flat.rejection_reasons


def test_identify_first_order_rejects_integrator_ramp_hitting_tau_bound() -> None:
    """S3：纯积分斜坡响应无稳态曲率、时间常数触碰优化上界时必须拒绝无依据估计。"""
    ts_ramp = [round(idx * 0.1, 6) for idx in range(60)]
    u_ramp = [0.0 if ts < 0.5 else 1.0 for ts in ts_ramp]
    y_ramp = [0.0 if ts < 0.5 else 2.0 * (ts - 0.5) for ts in ts_ramp]
    src_ramp, cmap_ramp = _make_custom_io_source(
        ts_ramp, u_ramp, y_ramp, session_id="sess-integrator-ramp", expected_interval=0.1
    )
    run_ramp = emberlab.create_run(src_ramp, name="reject-integrator-ramp")
    io_ramp = run_ramp.validate_io(
        run_ramp.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_ramp,
        loop_mode="open_loop",
    )
    res_ramp = run_ramp.identify_first_order(io_ramp)

    assert res_ramp.status == "unidentifiable"
    assert res_ramp.identifiable is False
    assert res_ramp.model is None
    assert "time_constant_at_bound" in res_ramp.rejection_reasons
    assert "insufficient" in res_ramp.quality_flags


def test_identify_first_order_closed_loop_actual_input_and_arg_validation() -> None:
    """S3：闭环含实际输入时可辨识并显式标注闭环限制；非法调用参数立即抛 ValueError。"""
    source, cmap = _make_thermal_step_source()
    run = emberlab.create_run(source, name="closed-loop-actual-input")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="closed_loop",
    )

    with pytest.raises(ValueError, match="min_input_variation"):
        run.identify_first_order(io_res, min_input_variation=0.0)
    with pytest.raises(ValueError, match="baseline_input"):
        run.identify_first_order(io_res, baseline_input=float("inf"))
    with pytest.raises(ValueError, match="fit_initial_state"):
        run.identify_first_order(io_res, fit_initial_state="yes")  # type: ignore[arg-type]

    result = run.identify_first_order(io_res)
    assert result.status == "unvalidated"
    assert result.loop_mode == "closed_loop"
    assert any("闭环" in note for note in result.limitations)


def test_identify_first_order_to_dict_serializes_strict_json_and_preserves_immutability() -> None:
    """S4：成功与拒绝结果均可严格 JSON 序列化（禁 NaN/Inf），完整保留可复核输入且深度不可变。"""
    import json

    source, cmap = _make_thermal_step_source()
    run = emberlab.create_run(source, name="serialization-check")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"ambient_c": 24.5, "tags": ["bench", "step"]},
    )
    ok_res = run.identify_first_order(io_res)

    raw_json = json.dumps(ok_res.to_dict(), ensure_ascii=False, allow_nan=False)
    decoded = json.loads(raw_json)
    assert decoded["status"] == "unvalidated"
    assert decoded["identifiable"] is True
    assert decoded["ready_for_tuning"] is False
    assert decoded["model"]["gain"] == pytest.approx(0.8, abs=1e-4)
    assert decoded["model"]["gain_unit"] == "degC/%"
    assert decoded["model"]["time_constant"] == pytest.approx(2.0, abs=1e-4)
    assert decoded["model"]["time_constant_unit"] == "s"
    assert decoded["fit_metrics"]["unit"] == "degC"
    assert decoded["uncertainty"]["degrees_of_freedom"] > 0
    assert decoded["input_snapshot"]["raw_values"][0] == 100
    assert decoded["output_snapshot"]["declaration"]["alias"] == "temp_out"
    assert len(decoded["fitted_output"]) == decoded["sample_count"]
    assert len(decoded["residuals"]) == decoded["sample_count"]

    # 修改导出字典与尝试写入冻结工况均不影响结果对象。
    decoded["operating_condition"]["ambient_c"] = -999.0
    assert ok_res.operating_condition["ambient_c"] == 24.5
    with pytest.raises(TypeError):
        ok_res.operating_condition["ambient_c"] = 0.0  # type: ignore[index]

    # 拒绝结果同样满足严格 JSON 序列化。
    ts_c = [0.0, 0.1, 0.2, 0.3, 0.4]
    src_c, cmap_c = _make_custom_io_source(ts_c, [5.0] * 5, [10.0] * 5, session_id="sess-ser-rej")
    run_c = emberlab.create_run(src_c, name="ser-reject")
    io_c = run_c.validate_io(
        run_c.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_c,
        loop_mode="open_loop",
    )
    rej_res = run_c.identify_first_order(io_c)
    rej_decoded = json.loads(json.dumps(rej_res.to_dict(), ensure_ascii=False, allow_nan=False))
    assert rej_decoded["status"] == "unidentifiable"
    assert rej_decoded["model"] is None
    assert rej_decoded["fitted_output"] is None
    assert rej_decoded["residuals"] is None
    assert "constant_input" in rej_decoded["rejection_reasons"]
    assert rej_decoded["input_snapshot"]["raw_values"] == [5.0] * 5


def test_identify_first_order_rejects_missing_actual_input_in_fit_span() -> None:
    """P1 回归：实际输入在阶跃激励区间 [1, 3) 缺失时拒绝跨越未知激励拟合。"""
    from dataclasses import replace

    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_vals = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_vals = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 1.5)) for ts in timestamps]
    source, cmap = _make_custom_io_source(
        timestamps, u_vals, y_vals, session_id="sess-p1-missing-input", expected_interval=0.1
    )
    ds = source.dataset
    batch = ds.batches[0]
    masked_samples = tuple(
        replace(s, value=None, valid=False, missing=True)
        if s.channel_id == "u_in" and 1.0 <= s.timestamp < 3.0
        else s
        for s in batch.samples
    )
    masked_source = emberlab.RecordingSource(
        replace(ds, batches=(replace(batch, samples=masked_samples),))
    )

    run = emberlab.create_run(masked_source, name="p1-missing-input")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert io_res.status == "ready"
    assert "missing" in io_res.quality_flags

    result = run.identify_first_order(io_res)
    assert result.status == "unidentifiable"
    assert result.identifiable is False
    assert result.ready_for_tuning is False
    assert result.model is None
    assert result.fitted_output is None
    assert result.residuals is None
    assert "missing_input_intervals" in result.rejection_reasons
    assert "missing" in result.quality_flags
    assert any("未知激励" in msg or "缺失" in msg for msg in result.diagnostics)


def test_identify_first_order_rejects_omitted_timestamp_gap_in_actual_input() -> None:
    """P1 回归：实际输入在 [1, 3) 整段漏采（仅表现为网格时间戳缺口）同样拒绝拟合。"""
    from dataclasses import replace

    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_vals = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_vals = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 1.5)) for ts in timestamps]
    source, cmap = _make_custom_io_source(
        timestamps, u_vals, y_vals, session_id="sess-p1-gap-input", expected_interval=0.1
    )
    ds = source.dataset
    batch = ds.batches[0]
    dropped_samples = tuple(
        s for s in batch.samples if not (s.channel_id == "u_in" and 1.0 <= s.timestamp < 3.0)
    )
    gap_source = emberlab.RecordingSource(
        replace(ds, batches=(replace(batch, samples=dropped_samples),))
    )

    run = emberlab.create_run(gap_source, name="p1-gap-input")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unidentifiable"
    assert result.identifiable is False
    assert result.model is None
    assert "missing_input_intervals" in result.rejection_reasons


def test_identify_first_order_preserves_success_when_only_auxiliary_reference_is_missing() -> None:
    """P1 回归：实际输入输出完整而仅辅助参考通道缺失时，应保持正常辨识并保留缺失证据。"""
    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_vals = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_vals = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 1.5)) for ts in timestamps]
    samples: list[emberlab.Sample] = []
    for ts, u_val, y_val in zip(timestamps, u_vals, y_vals, strict=True):
        samples.append(emberlab.Sample(channel_id="u_in", timestamp=ts, value=u_val))
        samples.append(emberlab.Sample(channel_id="y_out", timestamp=ts, value=y_val))
        if 1.0 <= ts < 3.0:
            samples.append(
                emberlab.Sample(
                    channel_id="ref_cmd", timestamp=ts, value=None, valid=False, missing=True
                )
            )
        else:
            samples.append(emberlab.Sample(channel_id="ref_cmd", timestamp=ts, value=2.0))

    session = emberlab.Session(
        session_id="sess-p1-aux-ref-missing",
        source_id="recording://fixture/p1-aux-ref-missing",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="fixture-p1-aux-ref-missing",
        source_ref="memory://fixture-p1-aux-ref-missing",
        session=session,
        channels={
            "u_in": emberlab.Channel(
                channel_id="u_in",
                name="实际输入",
                variable="ctrl.u",
                value_type="float64",
                unit="V",
                quantity="voltage",
                observed_since=0.0,
                expected_interval=0.1,
            ),
            "y_out": emberlab.Channel(
                channel_id="y_out",
                name="测量输出",
                variable="sensor.y",
                value_type="float64",
                unit="rad/s",
                quantity="angular_velocity",
                observed_since=0.0,
                expected_interval=0.1,
            ),
            "ref_cmd": emberlab.Channel(
                channel_id="ref_cmd",
                name="参考指令",
                variable="ctrl.ref",
                value_type="float64",
                unit="rad/s",
                quantity="angular_velocity",
                observed_since=0.0,
                expected_interval=0.1,
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-p1-aux-ref-missing",
                received_at=8.05,
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "u_in": {
                    "variable": "ctrl.u",
                    "unit": "V",
                    "quantity": "voltage",
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                },
                "y_out": {
                    "variable": "sensor.y",
                    "unit": "rad/s",
                    "quantity": "angular_velocity",
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                },
                "ref_cmd": {
                    "variable": "ctrl.ref",
                    "unit": "rad/s",
                    "quantity": "angular_velocity",
                    "confirmation_status": "confirmed",
                    "role": "reference_command",
                },
            },
        }
    )

    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="p1-aux-ref-missing")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        reference_channel="ref_cmd",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.identify_first_order(io_res)

    assert result.status == "unvalidated"
    assert result.identifiable is True
    assert result.model is not None
    assert result.model.gain == pytest.approx(2.0, abs=1e-4)
    assert result.model.time_constant == pytest.approx(1.5, abs=1e-4)
    assert len(result.missing_intervals) > 0


def test_identify_first_order_is_scale_invariant_across_output_and_input_units() -> None:
    """P2 回归：同一物理响应改用 V/nV 输出单位或 A/nA 输入单位时，参数、残差与不确定性严格一致。"""
    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_base_seq = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_clean = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 0.75)) for ts in timestamps]

    # 1. 无噪声 2 nV 响应分别按 V 与 nV 表示
    results_clean: dict[str, emberlab.FirstOrderIdentificationResult] = {}
    for unit, scale in (("V", 1e-9), ("nV", 1.0)):
        y_scaled = [val * scale for val in y_clean]
        src, cmap = _make_custom_io_source(
            timestamps,
            u_base_seq,
            y_scaled,
            output_unit=unit,
            output_quantity="voltage",
            session_id=f"sess-p2-clean-{unit}",
            expected_interval=0.1,
        )
        run = emberlab.create_run(src, name=f"p2-clean-{unit}")
        io_res = run.validate_io(
            run.freeze_window(),
            input_channel="u_in",
            output_channel="y_out",
            channel_map=cmap,
            loop_mode="open_loop",
        )
        results_clean[unit] = run.identify_first_order(io_res)

    res_v = results_clean["V"]
    res_nv = results_clean["nV"]
    assert res_v.model is not None and res_nv.model is not None
    assert res_v.fit_metrics is not None and res_nv.fit_metrics is not None
    assert res_v.uncertainty is not None and res_nv.uncertainty is not None
    assert res_v.model.time_constant == pytest.approx(0.75, abs=1e-6)
    assert res_nv.model.time_constant == pytest.approx(0.75, abs=1e-6)
    assert res_v.model.gain / 1e-9 == pytest.approx(2.0, abs=1e-6)
    assert res_nv.model.gain == pytest.approx(2.0, abs=1e-6)
    assert res_v.fit_metrics.r2 == pytest.approx(1.0, abs=1e-9)
    assert res_nv.fit_metrics.r2 == pytest.approx(1.0, abs=1e-9)

    # 2. 含噪响应同时缩放输出（V vs nV）与输入（A vs nA），校验参数、残差和不确定性严格换算一致
    rng = np.random.default_rng(778899)
    noise = rng.normal(0.0, 0.03, size=len(timestamps))
    y_noisy_nv = [float(val + err) for val, err in zip(y_clean, noise, strict=True)]

    src_nv, cmap_nv = _make_custom_io_source(
        timestamps,
        u_base_seq,
        y_noisy_nv,
        input_unit="nA",
        output_unit="nV",
        input_quantity="current",
        output_quantity="voltage",
        session_id="sess-p2-noisy-n",
        expected_interval=0.1,
    )
    run_nv = emberlab.create_run(src_nv, name="p2-noisy-n")
    io_nv = run_nv.validate_io(
        run_nv.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_nv,
        loop_mode="open_loop",
    )
    out_nv = run_nv.identify_first_order(io_nv)

    u_scale = 1e-9
    y_scale = 1e-9
    src_si, cmap_si = _make_custom_io_source(
        timestamps,
        [val * u_scale for val in u_base_seq],
        [val * y_scale for val in y_noisy_nv],
        input_unit="A",
        output_unit="V",
        input_quantity="current",
        output_quantity="voltage",
        session_id="sess-p2-noisy-si",
        expected_interval=0.1,
    )
    run_si = emberlab.create_run(src_si, name="p2-noisy-si")
    io_si = run_si.validate_io(
        run_si.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_si,
        loop_mode="open_loop",
    )
    out_si = run_si.identify_first_order(io_si)

    assert out_nv.model is not None and out_si.model is not None
    assert out_nv.residuals is not None and out_si.residuals is not None
    assert out_nv.fit_metrics is not None and out_si.fit_metrics is not None
    assert out_nv.uncertainty is not None and out_si.uncertainty is not None
    gain_ratio = y_scale / u_scale
    assert out_si.model.time_constant == pytest.approx(out_nv.model.time_constant, rel=1e-8)
    assert out_si.model.gain == pytest.approx(out_nv.model.gain * gain_ratio, rel=1e-8)
    assert np.allclose(
        out_si.residuals, out_nv.residuals * y_scale, rtol=1e-8, atol=1e-8 * y_scale
    )
    assert out_si.fit_metrics.rmse == pytest.approx(out_nv.fit_metrics.rmse * y_scale, rel=1e-8)
    assert out_si.fit_metrics.r2 == pytest.approx(out_nv.fit_metrics.r2, rel=1e-8)
    assert out_si.uncertainty.residual_std == pytest.approx(
        out_nv.uncertainty.residual_std * y_scale, rel=1e-8
    )
    assert out_si.uncertainty.gain_std_error == pytest.approx(
        out_nv.uncertainty.gain_std_error * gain_ratio, rel=1e-7
    )
    assert out_si.uncertainty.time_constant_std_error == pytest.approx(
        out_nv.uncertainty.time_constant_std_error, rel=1e-7
    )
    assert out_si.uncertainty.jacobian_condition_number == pytest.approx(
        out_nv.uncertainty.jacobian_condition_number, rel=1e-7
    )


def test_identify_first_order_exports_distinguishable_reproducible_config_and_evidence() -> None:
    """P2 回归：自动基线、显式基线与拟合初态三种配置均可从严格 JSON 导出区分并无损复算。"""
    import json

    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_vals = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_vals = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 0.75)) for ts in timestamps]
    source, cmap = _make_custom_io_source(
        timestamps, u_vals, y_vals, session_id="sess-p2-config", expected_interval=0.1
    )
    run = emberlab.create_run(source, name="p2-config-replay")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    res_auto = run.identify_first_order(io_res)
    res_init = run.identify_first_order(io_res, fit_initial_state=True)
    res_explicit = run.identify_first_order(
        io_res,
        baseline_input=0.0,
        baseline_output=0.0,
        min_input_variation=0.5,
    )

    d_auto = json.loads(json.dumps(res_auto.to_dict(), ensure_ascii=False, allow_nan=False))
    d_init = json.loads(json.dumps(res_init.to_dict(), ensure_ascii=False, allow_nan=False))
    d_exp = json.loads(json.dumps(res_explicit.to_dict(), ensure_ascii=False, allow_nan=False))

    for payload in (d_auto, d_init, d_exp):
        assert payload["alignment"]["method"] == "exact"
        assert payload["alignment"]["matched_count"] == 81
        assert payload["missing_intervals"] == []
        assert "config" in payload

    assert d_auto["fit_initial_state"] is False
    assert d_auto["min_input_variation"] is None
    assert d_auto["effective_min_input_variation"] == pytest.approx(1e-6)
    assert d_auto["baseline_input_source"] == "inferred_first_sample"
    assert d_auto["baseline_output_source"] == "estimated"
    assert d_auto["config"]["baseline_input"] is None
    assert d_auto["config"]["baseline_output"] is None

    assert d_init["fit_initial_state"] is True
    assert d_init["uncertainty"]["degrees_of_freedom"] == (
        d_auto["uncertainty"]["degrees_of_freedom"] - 1
    )

    assert d_exp["fit_initial_state"] is False
    assert d_exp["min_input_variation"] == pytest.approx(0.5)
    assert d_exp["effective_min_input_variation"] == pytest.approx(0.5)
    assert d_exp["baseline_input_source"] == "explicit"
    assert d_exp["baseline_output_source"] == "explicit"
    assert d_exp["baseline_input"] == pytest.approx(0.0)
    assert d_exp["baseline_output"] == pytest.approx(0.0)
    assert d_exp["config"]["baseline_input"] == pytest.approx(0.0)
    assert d_exp["config"]["baseline_output"] == pytest.approx(0.0)
    assert d_exp["uncertainty"]["degrees_of_freedom"] == (
        d_auto["uncertainty"]["degrees_of_freedom"] + 1
    )

    # 依据导出的 config 字段可完整复算得到完全一致的结果。
    for original, exported in ((res_auto, d_auto), (res_init, d_init), (res_explicit, d_exp)):
        cfg = exported["config"]
        replayed = run.identify_first_order(
            io_res,
            baseline_input=cfg["baseline_input"],
            baseline_output=cfg["baseline_output"],
            min_input_variation=cfg["min_input_variation"],
            fit_initial_state=cfg["fit_initial_state"],
        )
        assert original.model is not None and replayed.model is not None
        assert original.uncertainty is not None and replayed.uncertainty is not None
        assert replayed.model.gain == pytest.approx(original.model.gain, rel=1e-12)
        assert replayed.model.time_constant == pytest.approx(
            original.model.time_constant, rel=1e-12
        )
        assert replayed.uncertainty.degrees_of_freedom == original.uncertainty.degrees_of_freedom


def test_identify_first_order_and_predict_convert_large_int_overflow_to_value_error() -> None:
    """P3 回归：超大整数溢出必须统一转换为带参数名的 ValueError，不得泄漏 OverflowError。"""
    source, cmap = _make_thermal_step_source()
    run = emberlab.create_run(source, name="p3-overflow")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    with pytest.raises(ValueError, match="min_input_variation"):
        run.identify_first_order(io_res, min_input_variation=10**400)
    with pytest.raises(ValueError, match="baseline_input"):
        run.identify_first_order(io_res, baseline_input=10**400)
    with pytest.raises(ValueError, match="baseline_output"):
        run.identify_first_order(io_res, baseline_output=-(10**400))

    result = run.identify_first_order(io_res)
    assert result.model is not None
    with pytest.raises(ValueError, match="initial_output"):
        result.model.predict([0.0, 0.1], [10.0, 20.0], initial_output=10**400)
    with pytest.raises(ValueError, match="timestamps"):
        result.model.predict([0.0, 10**400], [10.0, 20.0])
    with pytest.raises(ValueError, match="input_values"):
        result.model.predict([0.0, 0.1], [10.0, 10**400])


def test_identify_first_order_rejects_constant_output_under_explicit_baseline_and_init_state() -> (
    None
):
    """二轮 P1 回归：实测输出恒定为常值时，无论显式基线偏差或拟合初态均应拒绝辨识。"""
    import json

    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_vals = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_const = [25.0] * len(timestamps)
    source, cmap = _make_custom_io_source(
        timestamps, u_vals, y_const, session_id="sess-r2-flat-out", expected_interval=0.1
    )
    run = emberlab.create_run(source, name="r2-flat-output")
    io_res = run.validate_io(
        run.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    configs: list[dict[str, object]] = [
        {},
        {"baseline_input": 0.0, "baseline_output": 0.0},
        {"baseline_output": 24.99},
        {"fit_initial_state": True},
        {"baseline_output": 24.99, "fit_initial_state": True},
    ]
    for kwargs in configs:
        result = run.identify_first_order(io_res, **kwargs)  # type: ignore[arg-type]
        assert result.status == "unidentifiable"
        assert result.identifiable is False
        assert result.model is None
        assert result.fitted_output is None
        assert result.residuals is None
        assert "constant_output" in result.rejection_reasons
        assert "singular_jacobian" in result.rejection_reasons
        encoded = json.dumps(result.to_dict(), ensure_ascii=False, allow_nan=False)
        assert json.loads(encoded)["status"] == "unidentifiable"


def test_identify_first_order_handles_extreme_scales_without_overflow_or_nonfinite_json() -> None:
    """二轮 P2 回归：极端输出放大、正负满量程输入与超小输入均不抛未捕获异常且严格 JSON 合法。"""
    import json

    timestamps = [round(idx * 0.1, 6) for idx in range(81)]
    u_step = [0.0 if ts < 1.0 else 1.0 for ts in timestamps]
    y_unit = [2.0 * (1.0 - math.exp(-max(0.0, ts - 1.0) / 1.5)) for ts in timestamps]

    # 1. 输出放大 1e180：误差指标与 R² 不得因平方溢出为 inf/nan
    src_huge, cmap_huge = _make_custom_io_source(
        timestamps,
        u_step,
        [val * 1e180 for val in y_unit],
        session_id="sess-r2-huge-y",
        expected_interval=0.1,
    )
    run_huge = emberlab.create_run(src_huge, name="r2-huge-y")
    io_huge = run_huge.validate_io(
        run_huge.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_huge,
        loop_mode="open_loop",
    )
    res_huge = run_huge.identify_first_order(io_huge)
    assert res_huge.status == "unvalidated"
    assert res_huge.model is not None
    assert res_huge.fit_metrics is not None
    assert res_huge.uncertainty is not None
    assert res_huge.model.gain / 1e180 == pytest.approx(2.0, rel=1e-6)
    assert res_huge.model.time_constant == pytest.approx(1.5, rel=1e-6)
    assert math.isfinite(res_huge.fit_metrics.rmse)
    assert res_huge.fit_metrics.r2 == pytest.approx(1.0, abs=1e-9)
    assert math.isfinite(res_huge.uncertainty.residual_std)
    json.dumps(res_huge.to_dict(), ensure_ascii=False, allow_nan=False)

    # 2. 有限输入从 -1e308 跃变到 +1e308：差值不得导致 SciPy 非有限残差异常
    u_opp = [1e308 if val else -1e308 for val in u_step]
    src_opp, cmap_opp = _make_custom_io_source(
        timestamps, u_opp, y_unit, session_id="sess-r2-opposite-u", expected_interval=0.1
    )
    run_opp = emberlab.create_run(src_opp, name="r2-opposite-u")
    io_opp = run_opp.validate_io(
        run_opp.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_opp,
        loop_mode="open_loop",
    )
    res_opp = run_opp.identify_first_order(io_opp)
    assert res_opp.status in ("unvalidated", "unidentifiable")
    if res_opp.model is not None:
        assert math.isfinite(res_opp.model.gain)
        assert res_opp.model.time_constant == pytest.approx(1.5, rel=1e-6)
    json.dumps(res_opp.to_dict(), ensure_ascii=False, allow_nan=False)

    # 3. 输入幅值 1e-310 导致物理增益 2e310 超出 float64：必须明确拒绝且可严格 JSON 序列化
    src_tiny, cmap_tiny = _make_custom_io_source(
        timestamps,
        [val * 1e-310 for val in u_step],
        y_unit,
        session_id="sess-r2-tiny-u",
        expected_interval=0.1,
    )
    run_tiny = emberlab.create_run(src_tiny, name="r2-tiny-u")
    io_tiny = run_tiny.validate_io(
        run_tiny.freeze_window(),
        input_channel="u_in",
        output_channel="y_out",
        channel_map=cmap_tiny,
        loop_mode="open_loop",
    )
    res_tiny = run_tiny.identify_first_order(io_tiny)
    assert res_tiny.status == "unidentifiable"
    assert res_tiny.identifiable is False
    assert res_tiny.model is None
    assert "numeric_overflow" in res_tiny.rejection_reasons
    assert "invalid" in res_tiny.quality_flags
    json.dumps(res_tiny.to_dict(), ensure_ascii=False, allow_nan=False)
