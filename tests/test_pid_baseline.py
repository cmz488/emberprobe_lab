"""PID 基线仿真与独立指标复算公开接口测试（Issue #8 / v0.1 T07）。"""

from __future__ import annotations

import json
import math
from dataclasses import replace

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
    """独立解析求解分段常值输入的一阶连续对象响应真值。"""
    y_vals = [y_init]
    for idx in range(len(timestamps) - 1):
        dt = timestamps[idx + 1] - timestamps[idx]
        y_eq = y_base + gain * (inputs[idx] - u_base)
        y_next = y_eq + (y_vals[-1] - y_eq) * math.exp(-dt / tau)
        y_vals.append(y_next)
    return y_vals


def _make_first_order_source(
    timestamps: list[float],
    u_phys: list[float],
    y_phys: list[float],
    *,
    session_id: str,
    dataset_id: str,
    time_unit: str = "s",
    input_unit: str = "%",
    output_unit: str = "degC",
    dt: float = 0.1,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造无噪一阶对象录制夹具与已确认通道映射。"""
    samples: list[emberlab.Sample] = []
    for ts, u_val, y_val in zip(timestamps, u_phys, y_phys, strict=True):
        samples.append(emberlab.Sample(channel_id="u_ch", timestamp=ts, value=float(u_val)))
        samples.append(emberlab.Sample(channel_id="y_ch", timestamp=ts, value=float(y_val)))

    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit=time_unit,
        status="closed",
        firmware="stm32f4-pid-fixture@0.1.0",
    )
    channels = {
        "u_ch": emberlab.Channel(
            channel_id="u_ch",
            name="执行器输入",
            variable="ctrl.u_applied",
            value_type="float64",
            unit=None,
            observed_since=timestamps[0],
            expected_interval=dt,
        ),
        "y_ch": emberlab.Channel(
            channel_id="y_ch",
            name="对象测量输出",
            variable="sensor.y_meas",
            value_type="float64",
            unit=None,
            observed_since=timestamps[0],
            expected_interval=dt,
        ),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id=dataset_id,
        source_ref=f"memory://{dataset_id}",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session_id,
                received_at=timestamps[-1] + dt,
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "u_ch": {
                    "variable": "ctrl.u_applied",
                    "name": "执行器输入",
                    "quantity": "actuator_input",
                    "unit": input_unit,
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                    "evidence": "fixture_cal",
                },
                "y_ch": {
                    "variable": "sensor.y_meas",
                    "name": "对象测量输出",
                    "quantity": "plant_output",
                    "unit": output_unit,
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "fixture_cal",
                },
            },
        },
        source_ref=f"memory://{dataset_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def _build_validated_first_order_model(
    *,
    gain: float = 0.8,
    tau: float = 2.0,
    u_base: float = 10.0,
    y_base: float = 25.0,
    time_unit: str = "s",
    input_unit: str = "%",
    output_unit: str = "degC",
    tag: str = "std",
) -> tuple[emberlab.Run, emberlab.FirstOrderIdentificationResult, emberlab.ModelValidationResult]:
    """按完整 T03->T04->T06 链路生成通过独立留出验证的一阶教学模型。"""
    time_scale = 1000.0 if time_unit == "ms" else 1.0
    dt = 0.1 * time_scale
    tau_scaled = tau * time_scale

    ts_fit = [round(i * dt, 6) for i in range(121)]
    u_fit = [u_base if t < 0.5 * time_scale else u_base + 50.0 for t in ts_fit]
    y_fit = _analytical_first_order_piecewise(
        ts_fit,
        u_fit,
        y_init=y_base,
        u_base=u_base,
        y_base=y_base,
        gain=gain,
        tau=tau_scaled,
    )
    fit_src, fit_cmap = _make_first_order_source(
        ts_fit,
        u_fit,
        y_fit,
        session_id=f"sess-fit-{tag}",
        dataset_id=f"ds-fit-{tag}",
        time_unit=time_unit,
        input_unit=input_unit,
        output_unit=output_unit,
        dt=dt,
    )
    fit_run = emberlab.create_run(fit_src, name=f"fit-{tag}")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=fit_cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.identifiable is True

    ts_val = [round(i * dt, 6) for i in range(141)]
    u_val = [
        u_base + 10.0
        if t < 1.0 * time_scale
        else (u_base + 40.0 if t < 7.0 * time_scale else u_base + 20.0)
        for t in ts_val
    ]
    y_val = _analytical_first_order_piecewise(
        ts_val,
        u_val,
        y_init=y_base + gain * 10.0,
        u_base=u_base,
        y_base=y_base,
        gain=gain,
        tau=tau_scaled,
    )
    val_src, val_cmap = _make_first_order_source(
        ts_val,
        u_val,
        y_val,
        session_id=f"sess-val-{tag}",
        dataset_id=f"ds-val-{tag}",
        time_unit=time_unit,
        input_unit=input_unit,
        output_unit=output_unit,
        dt=dt,
    )
    val_run = emberlab.create_run(val_src, name=f"val-{tag}")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=val_cmap,
        loop_mode="open_loop",
    )
    thresholds = emberlab.ValidationThresholds(
        max_rmse=0.2,
        max_abs_bias=0.1,
        unit=output_unit,
        source=f"preregistered://t07-fixture/{tag}",
        min_r2=0.99,
    )
    validation = val_run.validate_model(
        identified,
        val_io,
        thresholds=thresholds,
        initial_output_mode="model_steady_state",
    )
    assert validation.status == "validated"
    assert validation.ready_for_tuning is True
    return (val_run, identified, validation)


def _independent_reference_pid_sim(
    *,
    gain: float,
    tau: float,
    u_base: float,
    y_base: float,
    kp: float,
    ki: float,
    kd: float,
    ts: float,
    direction: str,
    integrator_method: str,
    derivative_source: str,
    derivative_filter_tau: float,
    anti_windup: str,
    back_calculation_gain: float | None,
    u_min: float | None,
    u_max: float | None,
    i_min: float | None,
    i_max: float | None,
    y0: float,
    u_bias: float,
    i_init: float,
    prev_error: float | None,
    prev_measurement: float | None,
    d_init: float,
    r_init: float,
    r_target: float,
    start_time: float,
    step_time: float,
    step_count: int,
) -> dict[str, list[float] | list[bool]]:
    """完全独立的纯 Python 离散并联 PID + ZOH 一阶闭环参考实现，用于逐点对照。"""

    def clip(val: float, lo: float | None, hi: float | None) -> float:
        if lo is not None and val < lo:
            val = lo
        if hi is not None and val > hi:
            val = hi
        return val

    sign = 1.0 if direction == "direct" else -1.0
    decay = math.exp(-ts / tau)
    alpha = ts / (derivative_filter_tau + ts)

    n = step_count + 1
    times = [start_time + k * ts for k in range(n)]
    r_seq = [r_init if t < step_time - 1e-12 * ts else r_target for t in times]

    y = y0
    e0 = sign * (r_seq[0] - y0)
    e_prev = e0 if prev_error is None else prev_error
    y_prev = y0 if prev_measurement is None else prev_measurement
    v_prev = (-sign * y_prev) if derivative_source == "measurement" else e_prev
    d_prev = d_init
    i_state = clip(i_init, i_min, i_max)

    y_list: list[float] = []
    e_list: list[float] = []
    p_list: list[float] = []
    i_list: list[float] = []
    d_list: list[float] = []
    u_cmd_list: list[float] = []
    u_app_list: list[float] = []
    sat_list: list[bool] = []

    for k in range(n):
        r_k = r_seq[k]
        e_k = sign * (r_k - y)
        p_k = kp * e_k

        v_k = (-sign * y) if derivative_source == "measurement" else e_k
        dv_raw = (v_k - v_prev) / ts
        d_k = (1.0 - alpha) * d_prev + alpha * kd * dv_raw

        if integrator_method == "forward_euler":
            i_used = i_state
            u_cmd = u_bias + p_k + i_used + d_k
            u_app = clip(u_cmd, u_min, u_max)
            sat_hi = u_max is not None and u_cmd > u_max
            sat_lo = u_min is not None and u_cmd < u_min
            delta_i = ki * ts * e_k
            if anti_windup == "conditional_integration":
                if (sat_hi and delta_i > 0.0) or (sat_lo and delta_i < 0.0):
                    i_next = i_used
                else:
                    i_next = clip(i_used + delta_i, i_min, i_max)
            elif anti_windup == "back_calculation":
                assert back_calculation_gain is not None
                i_next = clip(
                    i_used + delta_i + back_calculation_gain * ts * (u_app - u_cmd),
                    i_min,
                    i_max,
                )
            else:
                i_next = clip(i_used + delta_i, i_min, i_max)
            i_recorded = i_used
            i_state = i_next
        else:
            if integrator_method == "backward_euler":
                delta_i = ki * ts * e_k
            else:
                delta_i = 0.5 * ki * ts * (e_k + e_prev)
            i_cand = clip(i_state + delta_i, i_min, i_max)
            u_cmd = u_bias + p_k + i_cand + d_k
            u_app = clip(u_cmd, u_min, u_max)
            sat_hi = u_max is not None and u_cmd > u_max
            sat_lo = u_min is not None and u_cmd < u_min
            if anti_windup == "conditional_integration":
                if (sat_hi and delta_i > 0.0) or (sat_lo and delta_i < 0.0):
                    i_commit = i_state
                else:
                    i_commit = i_cand
            elif anti_windup == "back_calculation":
                assert back_calculation_gain is not None
                i_commit = clip(
                    i_cand + back_calculation_gain * ts * (u_app - u_cmd),
                    i_min,
                    i_max,
                )
            else:
                i_commit = i_cand
            i_recorded = i_commit
            i_state = i_commit

        y_list.append(y)
        e_list.append(e_k)
        p_list.append(p_k)
        i_list.append(i_recorded)
        d_list.append(d_k)
        u_cmd_list.append(u_cmd)
        u_app_list.append(u_app)
        sat_list.append(sat_hi or sat_lo)

        e_prev = e_k
        v_prev = v_k
        d_prev = d_k

        if k < n - 1:
            target = y_base + gain * (u_app - u_base)
            y = decay * y + (1.0 - decay) * target

    return {
        "timestamps": times,
        "setpoint": r_seq,
        "y": y_list,
        "e": e_list,
        "p": p_list,
        "i": i_list,
        "d": d_list,
        "u_cmd": u_cmd_list,
        "u_app": u_app_list,
        "sat": sat_list,
    }


def _independent_recompute_metrics(
    *,
    timestamps: list[float],
    setpoint: list[float],
    y: list[float],
    u_cmd: list[float],
    u_app: list[float],
    step_index: int = 0,
    band_fraction: float = 0.02,
    ss_window_fraction: float = 0.1,
    iae_method: str = "trapezoidal",
    min_hold: int = 2,
) -> dict[str, object]:
    """完全独立的纯 Python 五项指标复算脚本，对照声明公式核算结果。"""
    t_post = timestamps[step_index:]
    y_post = y[step_index:]
    r_target = setpoint[step_index]
    y_start = y_post[0]
    delta_r = r_target - y_start
    step_amp = abs(delta_r)

    if step_amp > 0.0:
        sign_step = 1.0 if delta_r > 0.0 else -1.0
        overshoot_abs = max(0.0, max(sign_step * (val - r_target) for val in y_post))
        overshoot_pct: float | None = 100.0 * overshoot_abs / step_amp
    else:
        overshoot_abs = 0.0
        overshoot_pct = None

    half_band = band_fraction * step_amp
    in_band = [abs(val - r_target) <= half_band for val in y_post]
    n_post = len(y_post)
    if not in_band[-1]:
        settled = False
        settling_time: float | None = None
    else:
        last_out = None
        for idx, flag in enumerate(in_band):
            if not flag:
                last_out = idx
        settle_rel = 0 if last_out is None else last_out + 1
        hold_count = n_post - settle_rel
        if hold_count < min_hold:
            settled = False
            settling_time = None
        else:
            settled = True
            settling_time = t_post[settle_rel] - t_post[0]

    ss_count = max(1, math.ceil(ss_window_fraction * n_post))
    ss_err = sum(r_target - val for val in y_post[-ss_count:]) / ss_count

    iae = 0.0
    for idx in range(n_post - 1):
        dt = t_post[idx + 1] - t_post[idx]
        e0 = abs(setpoint[step_index + idx] - y_post[idx])
        e1 = abs(setpoint[step_index + idx + 1] - y_post[idx + 1])
        if iae_method == "trapezoidal":
            iae += 0.5 * (e0 + e1) * dt
        else:
            iae += e0 * dt

    peak_u_app = max(abs(v) for v in u_app[step_index:])
    peak_u_cmd = max(abs(v) for v in u_cmd[step_index:])

    return {
        "overshoot_percent": overshoot_pct,
        "overshoot_absolute": overshoot_abs,
        "settled": settled,
        "settling_time": settling_time,
        "steady_state_error": ss_err,
        "iae": iae,
        "peak_applied_control": peak_u_app,
        "peak_command_control": peak_u_cmd,
    }


def test_analytical_p_and_pi_baseline_matches_independent_reference_and_metrics() -> None:
    """对照闭式解析解与独立参考实现核算 P 与 PI 基线响应及全部五项评价指标。"""
    val_run, identified, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="pi-ref"
    )
    assert validation.model is not None
    model = validation.model
    assert isinstance(model, emberlab.FirstOrderModel)

    # 1) 纯 P 控制：与闭式解析解 y[k] = y_inf + (y0 - y_inf) * alpha_cl^k 对齐，稳态误差超带且未稳定
    p_ctrl = emberlab.PIDControllerDefinition(
        kp=5.0,
        ki=0.0,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=20.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=model.baseline_input,
    )

    p_res = val_run.simulate_pid_baseline(
        validation,
        controller=p_ctrl,
        scenario=scenario,
        initial_state=init_state,
    )
    assert p_res.status == "completed"
    assert p_res.stability_status == "unsettled"
    assert p_res.settled is False
    assert p_res.hardware_written is False
    assert p_res.evidence_level == "control_simulation"
    assert p_res.model_validation_id == validation.validation_id
    assert p_res.identification_id == identified.identification_id
    assert p_res.predicted_output is not None
    assert p_res.timestamps is not None
    assert p_res.metrics is not None

    # 闭式解析验证：alpha_cl = a - K*Kp*(1 - a), y_inf = y0 + (K*Kp)/(1 + K*Kp)*(r - y0)
    a = math.exp(-0.1 / model.time_constant)
    k_loop = model.gain * p_ctrl.kp
    alpha_cl = a - k_loop * (1.0 - a)
    y_inf = model.baseline_output + (k_loop / (1.0 + k_loop)) * (55.0 - model.baseline_output)
    y_analytic = np.array([y_inf + (25.0 - y_inf) * (alpha_cl**k) for k in range(201)])
    assert np.allclose(p_res.predicted_output, y_analytic, atol=1e-9, rtol=1e-9)

    assert p_res.metrics.overshoot_percent == pytest.approx(0.0, abs=1e-12)
    assert p_res.metrics.settled is False
    assert p_res.metrics.settling_time is None
    assert p_res.metrics.settling_timestamp is None
    assert p_res.metrics.settling_status_reason == "never_entered_band"
    assert p_res.metrics.steady_state_error == pytest.approx(55.0 - y_inf, abs=1e-3)
    assert p_res.metrics.peak_applied_control == pytest.approx(
        model.baseline_input + 5.0 * 30.0, abs=1e-9
    )

    # 2) PI 控制：产生超调、准确入带稳定，并对照独立脚本复算全部轨迹与五项指标
    pi_ctrl = emberlab.PIDControllerDefinition(
        kp=3.0,
        ki=2.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
        integrator_method="backward_euler",
    )
    pi_res = val_run.simulate_pid_baseline(
        validation,
        controller=pi_ctrl,
        scenario=scenario,
        initial_state=init_state,
    )
    assert pi_res.status == "completed"
    assert pi_res.stability_status == "settled"
    assert pi_res.settled is True
    assert pi_res.metrics is not None
    assert pi_res.timestamps is not None
    assert pi_res.setpoint is not None
    assert pi_res.predicted_output is not None
    assert pi_res.command_output is not None
    assert pi_res.control_output is not None

    ref_traj = _independent_reference_pid_sim(
        gain=model.gain,
        tau=model.time_constant,
        u_base=model.baseline_input,
        y_base=model.baseline_output,
        kp=3.0,
        ki=2.5,
        kd=0.0,
        ts=0.1,
        direction="direct",
        integrator_method="backward_euler",
        derivative_source="measurement",
        derivative_filter_tau=0.0,
        anti_windup="conditional_integration",
        back_calculation_gain=None,
        u_min=None,
        u_max=None,
        i_min=None,
        i_max=None,
        y0=25.0,
        u_bias=model.baseline_input,
        i_init=0.0,
        prev_error=None,
        prev_measurement=None,
        d_init=0.0,
        r_init=25.0,
        r_target=55.0,
        start_time=0.0,
        step_time=0.0,
        step_count=200,
    )
    assert np.allclose(pi_res.predicted_output, ref_traj["y"], atol=1e-11, rtol=1e-11)
    assert np.allclose(pi_res.control_output, ref_traj["u_app"], atol=1e-11, rtol=1e-11)
    assert np.allclose(pi_res.command_output, ref_traj["u_cmd"], atol=1e-11, rtol=1e-11)

    ref_metrics = _independent_recompute_metrics(
        timestamps=pi_res.timestamps.tolist(),
        setpoint=pi_res.setpoint.tolist(),
        y=pi_res.predicted_output.tolist(),
        u_cmd=pi_res.command_output.tolist(),
        u_app=pi_res.control_output.tolist(),
    )
    assert pi_res.metrics.overshoot_percent is not None
    assert pi_res.metrics.overshoot_percent > 1.0
    assert pi_res.metrics.overshoot_absolute > 0.0
    assert pi_res.metrics.overshoot_percent_unit == "%"
    assert pi_res.metrics.overshoot_absolute_unit == "degC"
    pi_metrics_dict = pi_res.metrics.to_dict()
    assert pi_metrics_dict["overshoot_percent_unit"] == "%"
    assert pi_metrics_dict["overshoot_absolute_unit"] == "degC"
    assert "overshoot_unit" not in pi_metrics_dict
    assert pi_res.metrics.overshoot_percent == pytest.approx(
        ref_metrics["overshoot_percent"], abs=1e-10
    )
    assert pi_res.metrics.settling_time is not None
    assert pi_res.metrics.settling_time < 20.0
    assert pi_res.metrics.settling_time == pytest.approx(ref_metrics["settling_time"], abs=1e-12)
    assert pi_res.metrics.steady_state_error == pytest.approx(
        ref_metrics["steady_state_error"], abs=1e-12
    )
    assert abs(pi_res.metrics.steady_state_error) < 1e-3
    assert pi_res.metrics.iae == pytest.approx(ref_metrics["iae"], abs=1e-10)
    assert pi_res.metrics.iae_unit == "degC*s"
    assert pi_res.metrics.peak_applied_control == pytest.approx(
        ref_metrics["peak_applied_control"], abs=1e-10
    )
    assert pi_res.metrics.peak_command_control == pytest.approx(
        ref_metrics["peak_command_control"], abs=1e-10
    )

    # 通过公开 evaluate_pid_response 复算结果也须完全一致
    recomputed = emberlab.evaluate_pid_response(
        timestamps=pi_res.timestamps,
        setpoint=pi_res.setpoint,
        predicted_output=pi_res.predicted_output,
        control_output=pi_res.control_output,
        command_output=pi_res.command_output,
        step_index=0,
        output_unit="degC",
        control_unit="%",
        time_unit="s",
    )
    assert recomputed == pi_res.metrics
    assert pi_res in val_run.pid_simulations


def test_t06_gate_blocks_unvalidated_failed_unidentifiable_free_decay_and_tampered() -> None:
    """CE1 & CE2：T06 验证门禁阻断未验证、失败、不可辨识、自由衰减及篡改或不一致的模型。"""
    val_run, identified, validated = _build_validated_first_order_model(tag="gate")
    ctrl = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=0.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=40.0,
        duration=10.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=25.0)

    # 1) 直接传入未验证的 FirstOrderIdentificationResult
    res_unval_direct = val_run.simulate_pid_baseline(
        identified, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_unval_direct.status == "blocked"
    assert res_unval_direct.settled is False
    assert res_unval_direct.metrics is None
    assert "model_not_validated" in res_unval_direct.rejection_reasons

    # 2) T06 验证失败（极严阈值）
    # 构造带噪声的留出记录触发 status='failed'
    ts_noisy = [round(i * 0.1, 6) for i in range(61)]
    u_noisy = [15.0 if t < 1.0 else 45.0 for t in ts_noisy]
    y_noisy = [
        val + 3.0
        for val in _analytical_first_order_piecewise(
            ts_noisy, u_noisy, y_init=29.0, u_base=10.0, y_base=25.0, gain=0.8, tau=2.0
        )
    ]
    bad_src, bad_cmap = _make_first_order_source(
        ts_noisy, u_noisy, y_noisy, session_id="sess-bad-gate", dataset_id="ds-bad-gate"
    )
    bad_run = emberlab.create_run(bad_src, name="bad-val")
    bad_io = bad_run.validate_io(
        bad_run.freeze_window(),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=bad_cmap,
        loop_mode="open_loop",
    )
    failed_val = bad_run.validate_model(
        identified,
        bad_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.1, max_abs_bias=0.05, unit="degC", source="preregistered://strict"
        ),
    )
    assert failed_val.status == "failed"
    res_failed = bad_run.simulate_pid_baseline(
        failed_val, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_failed.status == "blocked"
    assert res_failed.metrics is None
    assert "model_validation_not_passed" in res_failed.rejection_reasons

    # 3) T06 验证被拦截（status='unvalidated'，如单位不匹配）
    unval_result = bad_run.validate_model(
        identified,
        bad_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=1.0, max_abs_bias=0.5, unit="K", source="preregistered://wrong-unit"
        ),
    )
    assert unval_result.status == "unvalidated"
    res_unval = bad_run.simulate_pid_baseline(
        unval_result, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_unval.status == "blocked"
    assert res_unval.metrics is None

    # 4) 不可辨识模型
    ts_const = [round(i * 0.1, 6) for i in range(20)]
    const_src, const_cmap = _make_first_order_source(
        ts_const, [10.0] * 20, [25.0] * 20, session_id="sess-const", dataset_id="ds-const"
    )
    const_run = emberlab.create_run(const_src, name="const-id")
    const_io = const_run.validate_io(
        const_run.freeze_window(),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=const_cmap,
        loop_mode="open_loop",
    )
    unident = const_run.identify_first_order(const_io)
    assert unident.status == "unidentifiable"
    unident_val = bad_run.validate_model(
        unident,
        bad_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.5, max_abs_bias=0.2, unit="degC", source="preregistered://unident"
        ),
    )
    res_unident = bad_run.simulate_pid_baseline(
        unident_val, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_unident.status == "blocked"
    assert res_unident.metrics is None

    # 5) 自由衰减阻尼验证结果（即便 status='validated'，is_complete_plant_model=False 也必须拦截）
    mech_dataset = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    mech_run = emberlab.create_run(emberlab.RecordingSource(mech_dataset), name="mech-decay")
    mech_cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "slider_disp_enc": {
                    "variable": "rig.slider_encoder_cnt",
                    "name": "弹簧质量滑块位移",
                    "quantity": "displacement",
                    "unit": "mm",
                    "scale": 0.01,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "bench_cal",
                }
            },
        }
    )
    fit_decay_io = mech_run.validate_io(
        mech_run.freeze_window(start_time=0.0, end_time=1.8),
        output_channel="slider_disp_enc",
        channel_map=mech_cmap,
        loop_mode="open_loop",
    )
    damping_est = mech_run.estimate_damping(fit_decay_io)
    assert damping_est.identifiable is True
    val_decay_io = mech_run.validate_io(
        mech_run.freeze_window(start_time=2.0, end_time=3.5),
        output_channel="slider_disp_enc",
        channel_map=mech_cmap,
        loop_mode="open_loop",
    )
    decay_val = mech_run.validate_model(
        damping_est,
        val_decay_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=2.0, max_abs_bias=1.0, unit="mm", source="preregistered://decay-check"
        ),
    )
    assert decay_val.is_complete_plant_model is False
    assert decay_val.ready_for_tuning is False

    decay_ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
        ki=0.0,
        kd=0.0,
        sample_time=0.01,
        time_unit="s",
        input_unit="N",
        output_unit="mm",
    )
    decay_scenario = emberlab.PIDScenario(
        setpoint_initial=0.0,
        setpoint_target=1.0,
        duration=1.0,
        setpoint_unit="mm",
        time_unit="s",
    )
    res_decay_val = mech_run.simulate_pid_baseline(
        decay_val,
        controller=decay_ctrl,
        scenario=decay_scenario,
        initial_state=emberlab.PIDInitialState(initial_output=0.0),
    )
    assert res_decay_val.status == "blocked"
    assert "incomplete_plant_model" in res_decay_val.rejection_reasons

    # 直接传入自由衰减估计同样拦截
    res_decay_direct = mech_run.simulate_pid_baseline(
        damping_est,
        controller=decay_ctrl,
        scenario=decay_scenario,
        initial_state=emberlab.PIDInitialState(initial_output=0.0),
    )
    assert res_decay_direct.status == "blocked"
    assert "incomplete_plant_model" in res_decay_direct.rejection_reasons

    # 6) 篡改 validation（ready_for_tuning=False / tuning_block_reasons 非空 / overlap=True）
    tampered_not_ready = replace(validated, ready_for_tuning=False)
    res_t1 = val_run.simulate_pid_baseline(
        tampered_not_ready, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_t1.status == "blocked"
    assert "model_not_ready_for_tuning" in res_t1.rejection_reasons

    tampered_blocks = replace(validated, tuning_block_reasons=("manual_hold",))
    res_t2 = val_run.simulate_pid_baseline(
        tampered_blocks, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_t2.status == "blocked"
    assert "manual_hold" in res_t2.rejection_reasons

    tampered_overlap = replace(validated, overlap=replace(validated.overlap, overlap_detected=True))
    res_t3 = val_run.simulate_pid_baseline(
        tampered_overlap, controller=ctrl, scenario=scenario, initial_state=init_state
    )
    assert res_t3.status == "blocked"
    assert "validation_overlap_or_leakage" in res_t3.rejection_reasons

    # 7) 显式传入的 model 与 validation.model 不一致
    assert isinstance(validated.model, emberlab.FirstOrderModel)
    altered_model = replace(validated.model, gain=validated.model.gain * 2.0)
    res_mismatch = val_run.simulate_pid_baseline(
        validated,
        controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        model=altered_model,
    )
    assert res_mismatch.status == "blocked"
    assert "model_mismatch_with_validation" in res_mismatch.rejection_reasons


def test_unit_and_parameter_validation_rejects_invalid_inputs() -> None:
    """CE3 & CE4：单位不匹配、非法参数、bool 冒充、超大整数、max<=min 与增益定义混用均被拦截。"""
    val_run, _id, validation = _build_validated_first_order_model(tag="units")

    # 控制器与场景自身非法参数立即抛 ValueError
    with pytest.raises(ValueError):
        emberlab.PIDLimits(u_min=10.0, u_max=10.0)
    with pytest.raises(ValueError):
        emberlab.PIDLimits(u_min=20.0, u_max=10.0)
    with pytest.raises(ValueError):
        emberlab.PIDLimits(integrator_min=5.0, integrator_max=5.0)
    with pytest.raises(ValueError):
        emberlab.PIDLimits(u_min=True, u_max=10.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=float("nan"),
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=10**400,
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.0,
            kd=0.0,
            sample_time=0.0,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.0,
            kd=0.0,
            sample_time=-0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=-1.0,
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            form="standard",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            direction="invalid",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            kp_unit="V/degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            ki_unit="%/(degC*ms)",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.1,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            kd_unit="%/degC",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit="V"),
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0),
            anti_windup="integrator_clamp",
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            anti_windup="back_calculation",
            back_calculation_gain=None,
        )
    with pytest.raises(ValueError):
        emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.5,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            anti_windup="back_calculation",
            back_calculation_gain=20.0,
        )
    with pytest.raises(ValueError):
        emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=50.0,
            duration=0.0,
            setpoint_unit="degC",
            time_unit="s",
        )
    with pytest.raises(ValueError):
        emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=50.0,
            duration=-5.0,
            setpoint_unit="degC",
            time_unit="s",
        )
    with pytest.raises(ValueError):
        emberlab.PIDInitialState(initial_output=float("inf"))

    # 跨对象单位不匹配 -> 返回 blocked 并给出明确原因
    good_ctrl = emberlab.PIDControllerDefinition(
        kp=2.0, ki=0.5, kd=0.0, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    good_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=45.0,
        duration=10.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    good_init = emberlab.PIDInitialState(initial_output=25.0)

    bad_sp = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=45.0,
        duration=10.0,
        setpoint_unit="K",
        time_unit="s",
    )
    res_sp = val_run.simulate_pid_baseline(
        validation, controller=good_ctrl, scenario=bad_sp, initial_state=good_init
    )
    assert res_sp.status == "blocked"
    assert "setpoint_unit_mismatch" in res_sp.rejection_reasons

    bad_in_ctrl = emberlab.PIDControllerDefinition(
        kp=2.0, ki=0.5, kd=0.0, sample_time=0.1, time_unit="s", input_unit="V", output_unit="degC"
    )
    res_in = val_run.simulate_pid_baseline(
        validation, controller=bad_in_ctrl, scenario=good_scenario, initial_state=good_init
    )
    assert res_in.status == "blocked"
    assert "input_unit_mismatch" in res_in.rejection_reasons

    bad_t_ctrl = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=0.5,
        kd=0.0,
        sample_time=100.0,
        time_unit="ms",
        input_unit="%",
        output_unit="degC",
    )
    res_t = val_run.simulate_pid_baseline(
        validation, controller=bad_t_ctrl, scenario=good_scenario, initial_state=good_init
    )
    assert res_t.status == "blocked"
    assert "time_unit_mismatch" in res_t.rejection_reasons

    bad_init = emberlab.PIDInitialState(initial_output=25.0, output_unit="K")
    res_init_u = val_run.simulate_pid_baseline(
        validation, controller=good_ctrl, scenario=good_scenario, initial_state=bad_init
    )
    assert res_init_u.status == "blocked"
    assert "initial_output_unit_mismatch" in res_init_u.rejection_reasons


def test_settling_time_unsettled_semantics_never_substitutes_end_time() -> None:
    """CE5, CE6, CE7：未入带、入带后越出、仅末点入带及零阶跃均不以结束时间替代调节时间。"""
    val_run, _id, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="settling"
    )
    assert isinstance(validation.model, emberlab.FirstOrderModel)

    # 1) 慢响应：在 1.5 s 内从未进入 ±2% 误差带
    slow_ctrl = emberlab.PIDControllerDefinition(
        kp=0.5, ki=0.2, kd=0.0, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    slow_res = val_run.simulate_pid_baseline(
        validation,
        controller=slow_ctrl,
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=55.0,
            duration=1.5,
            setpoint_unit="degC",
            time_unit="s",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    assert slow_res.status == "completed"
    assert slow_res.stability_status == "unsettled"
    assert slow_res.settled is False
    assert slow_res.metrics is not None
    assert slow_res.metrics.settled is False
    assert slow_res.metrics.settling_time is None
    assert slow_res.metrics.settling_status_reason == "never_entered_band"
    assert slow_res.metrics.ever_entered_settling_band is False

    # 2) 超调/振荡场景：穿入误差带后越出，在仿真结束时刻仍位于带外
    osc_ctrl = emberlab.PIDControllerDefinition(
        kp=1.5, ki=4.0, kd=0.0, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    # 先跑 10 s 找出首次入带后又越出带外的时刻，再在带外处截断验证
    full_osc = val_run.simulate_pid_baseline(
        validation,
        controller=osc_ctrl,
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=55.0,
            duration=10.0,
            setpoint_unit="degC",
            time_unit="s",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    assert full_osc.predicted_output is not None and full_osc.timestamps is not None
    half_band = 0.02 * 30.0
    entered_idx = next(
        idx for idx, yv in enumerate(full_osc.predicted_output) if abs(yv - 55.0) <= half_band
    )
    exited_idx = next(
        idx
        for idx in range(entered_idx + 1, len(full_osc.predicted_output))
        if abs(full_osc.predicted_output[idx] - 55.0) > half_band
    )
    trunc_duration = round(float(full_osc.timestamps[exited_idx]), 6)

    exit_res = val_run.simulate_pid_baseline(
        validation,
        controller=osc_ctrl,
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=55.0,
            duration=trunc_duration,
            setpoint_unit="degC",
            time_unit="s",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    assert exit_res.status == "completed"
    assert exit_res.stability_status == "unsettled"
    assert exit_res.settled is False
    assert exit_res.metrics is not None
    assert exit_res.metrics.settled is False
    assert exit_res.metrics.settling_time is None
    assert exit_res.metrics.ever_entered_settling_band is True
    assert exit_res.metrics.exited_settling_band_after_entry is True
    assert exit_res.metrics.settling_status_reason == "exited_band_before_end"

    # 3) 仅末点进入误差带：同样不能以仿真结束时间作为调节时间
    ts_edge = [0.0, 0.1, 0.2, 0.3, 0.4]
    r_edge = [10.0] * 5
    y_edge = [0.0, 4.0, 7.0, 9.0, 9.95]
    u_edge = [1.0] * 5
    edge_metrics = emberlab.evaluate_pid_response(
        timestamps=ts_edge,
        setpoint=r_edge,
        predicted_output=y_edge,
        control_output=u_edge,
        output_unit="degC",
        control_unit="%",
        time_unit="s",
    )
    assert edge_metrics.settled is False
    assert edge_metrics.settling_time is None
    assert edge_metrics.settling_status_reason == "entered_only_at_final_sample"

    # 4) 零阶跃幅值：默认相对带下超调百分比为 None，指定绝对带时正常判定
    zero_step_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=25.0,
        duration=2.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    res_zero_rel = val_run.simulate_pid_baseline(
        validation,
        controller=slow_ctrl,
        scenario=zero_step_scenario,
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    assert res_zero_rel.metrics is not None
    assert res_zero_rel.metrics.overshoot_percent is None
    assert res_zero_rel.metrics.settling_status_reason == "zero_step_amplitude"
    assert res_zero_rel.metrics.settled is False

    res_zero_abs = val_run.simulate_pid_baseline(
        validation,
        controller=slow_ctrl,
        scenario=zero_step_scenario,
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
        evaluation=emberlab.MetricEvaluationConfig(settling_band_absolute=0.5),
    )
    assert res_zero_abs.metrics is not None
    assert res_zero_abs.metrics.settled is True
    assert res_zero_abs.metrics.settling_time == pytest.approx(0.0, abs=1e-12)


def test_saturation_events_and_anti_windup_modes_match_independent_reference() -> None:
    """CE8：低限幅大阶跃下施加控制量不越限，饱和事件准确，指令峰值与施加峰值分开，抗积分饱和一致。"""
    val_run, _id, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="sat"
    )
    assert isinstance(validation.model, emberlab.FirstOrderModel)
    model = validation.model

    limits = emberlab.PIDLimits(u_min=0.0, u_max=60.0, unit="%")
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=60.0,
        duration=15.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=25.0, control_bias=model.baseline_input)

    for aw_mode, kb, i_bounds in (
        ("conditional_integration", None, (None, None)),
        ("back_calculation", 2.0, (None, None)),
        ("integrator_clamp", None, (-20.0, 50.0)),
    ):
        ctrl_limits = emberlab.PIDLimits(
            u_min=limits.u_min,
            u_max=limits.u_max,
            integrator_min=i_bounds[0],
            integrator_max=i_bounds[1],
            unit="%",
        )
        ctrl = emberlab.PIDControllerDefinition(
            kp=4.0,
            ki=2.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            direction="direct",
            limits=ctrl_limits,
            anti_windup=aw_mode,  # type: ignore[arg-type]
            back_calculation_gain=kb,
        )
        res = val_run.simulate_pid_baseline(
            validation, controller=ctrl, scenario=scenario, initial_state=init_state
        )
        assert res.status == "completed"
        assert res.control_output is not None
        assert res.command_output is not None
        assert res.predicted_output is not None
        assert res.integral_term is not None
        assert res.saturation is not None
        assert res.metrics is not None

        assert float(np.max(res.control_output)) <= 60.0 + 1e-12
        assert float(np.min(res.control_output)) >= 0.0 - 1e-12
        assert res.saturation.any_saturated is True
        assert res.saturation.upper_saturated_count > 0
        assert len(res.saturation.events) >= 1
        assert res.saturation.events[0].bound == "upper"
        assert res.saturation.events[0].applied_limit == 60.0
        assert res.metrics.peak_command_control > res.metrics.peak_applied_control
        assert res.metrics.peak_applied_control == pytest.approx(60.0, abs=1e-12)
        assert res.saturation.max_excess_over_limit > 0.0

        ref = _independent_reference_pid_sim(
            gain=model.gain,
            tau=model.time_constant,
            u_base=model.baseline_input,
            y_base=model.baseline_output,
            kp=4.0,
            ki=2.0,
            kd=0.0,
            ts=0.1,
            direction="direct",
            integrator_method="backward_euler",
            derivative_source="measurement",
            derivative_filter_tau=0.0,
            anti_windup=aw_mode,
            back_calculation_gain=kb,
            u_min=0.0,
            u_max=60.0,
            i_min=i_bounds[0],
            i_max=i_bounds[1],
            y0=25.0,
            u_bias=model.baseline_input,
            i_init=0.0,
            prev_error=None,
            prev_measurement=None,
            d_init=0.0,
            r_init=25.0,
            r_target=60.0,
            start_time=0.0,
            step_time=0.0,
            step_count=150,
        )
        assert np.allclose(res.predicted_output, ref["y"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.control_output, ref["u_app"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.command_output, ref["u_cmd"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.integral_term, ref["i"], atol=1e-11, rtol=1e-11)


def test_negative_step_nonzero_y0_and_negative_gain_reverse_direction() -> None:
    """CE9：非零初值、负阶跃、负增益反向作用均正确收敛并核算超调；错误方向被阻断。"""
    # 负增益制冷对象：K = -0.6 degC/%, tau = 2.0 s, u_base = 20 %, y_base = 30 degC
    val_run, _id, validation = _build_validated_first_order_model(
        gain=-0.6, tau=2.0, u_base=20.0, y_base=30.0, tag="neg-gain"
    )
    assert isinstance(validation.model, emberlab.FirstOrderModel)
    model = validation.model

    # 1) 正确反向作用 + 负阶跃（从 y0=30 degC 降温至 r=18 degC）
    rev_ctrl = emberlab.PIDControllerDefinition(
        kp=4.0,
        ki=3.0,
        kd=0.2,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="reverse",
        derivative_filter_tau=0.2,
    )
    down_scenario = emberlab.PIDScenario(
        setpoint_initial=30.0,
        setpoint_target=18.0,
        duration=20.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=30.0, control_bias=model.baseline_input)
    res = val_run.simulate_pid_baseline(
        validation, controller=rev_ctrl, scenario=down_scenario, initial_state=init_state
    )
    assert res.status == "completed"
    assert res.settled is True
    assert res.metrics is not None
    assert res.predicted_output is not None
    assert res.timestamps is not None
    assert res.setpoint is not None
    assert res.command_output is not None
    assert res.control_output is not None
    assert abs(res.metrics.steady_state_error) < 1e-2

    # 独立复算验证负阶跃方向下的超调与调节时间
    ref = _independent_reference_pid_sim(
        gain=model.gain,
        tau=model.time_constant,
        u_base=model.baseline_input,
        y_base=model.baseline_output,
        kp=4.0,
        ki=3.0,
        kd=0.2,
        ts=0.1,
        direction="reverse",
        integrator_method="backward_euler",
        derivative_source="measurement",
        derivative_filter_tau=0.2,
        anti_windup="conditional_integration",
        back_calculation_gain=None,
        u_min=None,
        u_max=None,
        i_min=None,
        i_max=None,
        y0=30.0,
        u_bias=model.baseline_input,
        i_init=0.0,
        prev_error=None,
        prev_measurement=None,
        d_init=0.0,
        r_init=30.0,
        r_target=18.0,
        start_time=0.0,
        step_time=0.0,
        step_count=200,
    )
    assert np.allclose(res.predicted_output, ref["y"], atol=1e-11, rtol=1e-11)
    ref_m = _independent_recompute_metrics(
        timestamps=res.timestamps.tolist(),
        setpoint=res.setpoint.tolist(),
        y=res.predicted_output.tolist(),
        u_cmd=res.command_output.tolist(),
        u_app=res.control_output.tolist(),
    )
    assert res.metrics.overshoot_percent == pytest.approx(ref_m["overshoot_percent"], abs=1e-10)
    assert res.metrics.settling_time == pytest.approx(ref_m["settling_time"], abs=1e-12)

    # 2) 错误方向（负增益对象配 direct）-> 显式阻断
    wrong_ctrl = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=1.0,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    res_wrong = val_run.simulate_pid_baseline(
        validation, controller=wrong_ctrl, scenario=down_scenario, initial_state=init_state
    )
    assert res_wrong.status == "blocked"
    assert res_wrong.metrics is None
    assert "feedback_direction_mismatch" in res_wrong.rejection_reasons


def test_derivative_filter_initial_step_and_integrator_methods_match_reference() -> None:
    """CE10：设定值阶跃下微分与低通滤波首步无未声明脉冲，各积分方式与独立复算一致。"""
    val_run, _id, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="deriv"
    )
    assert isinstance(validation.model, emberlab.FirstOrderModel)
    model = validation.model

    # 延迟阶跃场景（t=0.5 s 发生设定值跳变）：区分 derivative_source='measurement' 与 'error'
    delayed_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        start_time=0.0,
        step_time=0.5,
        duration=12.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=25.0, control_bias=model.baseline_input)

    # 1) derivative_source='measurement'：t=0 与 t=step_time 均无设定值微分脉冲
    ctrl_meas = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=1.0,
        kd=1.5,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        derivative_source="measurement",
        derivative_filter_tau=0.2,
    )
    res_meas = val_run.simulate_pid_baseline(
        validation, controller=ctrl_meas, scenario=delayed_scenario, initial_state=init_state
    )
    assert res_meas.status == "completed"
    assert res_meas.derivative_term is not None
    assert res_meas.step_index == 5
    assert res_meas.derivative_term[0] == pytest.approx(0.0, abs=1e-15)
    assert res_meas.derivative_term[5] == pytest.approx(0.0, abs=1e-12)

    # 2) derivative_source='error'：t=0 无未声明脉冲，t=step_time 按声明滤波公式产生精确微分跳变
    ctrl_err = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=1.0,
        kd=1.5,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        derivative_source="error",
        derivative_filter_tau=0.2,
    )
    res_err = val_run.simulate_pid_baseline(
        validation, controller=ctrl_err, scenario=delayed_scenario, initial_state=init_state
    )
    assert res_err.status == "completed"
    assert res_err.derivative_term is not None
    assert res_err.derivative_term[0] == pytest.approx(0.0, abs=1e-15)
    alpha = 0.1 / (0.2 + 0.1)
    expected_d_step = alpha * 1.5 * (30.0 / 0.1)
    assert res_err.derivative_term[5] == pytest.approx(expected_d_step, abs=1e-11)

    # 3) 三种离散积分方式（backward_euler / forward_euler / trapezoidal）逐点对照独立参考实现
    for method in ("backward_euler", "forward_euler", "trapezoidal"):
        ctrl = emberlab.PIDControllerDefinition(
            kp=2.5,
            ki=1.5,
            kd=0.4,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            integrator_method=method,  # type: ignore[arg-type]
            derivative_source="measurement",
            derivative_filter_tau=0.15,
        )
        res = val_run.simulate_pid_baseline(
            validation,
            controller=ctrl,
            scenario=delayed_scenario,
            initial_state=emberlab.PIDInitialState(
                initial_output=25.0,
                control_bias=model.baseline_input,
                initial_integrator=1.5,
                initial_derivative_filter_state=0.2,
            ),
        )
        assert res.status == "completed"
        assert res.predicted_output is not None and res.control_output is not None
        assert res.derivative_term is not None and res.integral_term is not None
        ref = _independent_reference_pid_sim(
            gain=model.gain,
            tau=model.time_constant,
            u_base=model.baseline_input,
            y_base=model.baseline_output,
            kp=2.5,
            ki=1.5,
            kd=0.4,
            ts=0.1,
            direction="direct",
            integrator_method=method,
            derivative_source="measurement",
            derivative_filter_tau=0.15,
            anti_windup="conditional_integration",
            back_calculation_gain=None,
            u_min=None,
            u_max=None,
            i_min=None,
            i_max=None,
            y0=25.0,
            u_bias=model.baseline_input,
            i_init=1.5,
            prev_error=None,
            prev_measurement=None,
            d_init=0.2,
            r_init=25.0,
            r_target=55.0,
            start_time=0.0,
            step_time=0.5,
            step_count=120,
        )
        assert np.allclose(res.predicted_output, ref["y"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.control_output, ref["u_app"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.derivative_term, ref["d"], atol=1e-11, rtol=1e-11)
        assert np.allclose(res.integral_term, ref["i"], atol=1e-11, rtol=1e-11)


def test_unstable_closed_loop_returns_unstable_with_strict_json_and_no_nan() -> None:
    """CE12：离散闭环发散与浮点溢出返回 unstable，不输出 NaN 指标，严格 JSON 可序列化。"""
    val_run, _id, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="unstable"
    )
    assert isinstance(validation.model, emberlab.FirstOrderModel)

    # 1) 轻中度离散发散（极点 z ≈ -1.39，在 10 s 内大幅震荡发散并可能溢出）
    div_ctrl = emberlab.PIDControllerDefinition(
        kp=60.0, ki=0.0, kd=0.0, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    unstable_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=10.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    res_div = val_run.simulate_pid_baseline(
        validation,
        controller=div_ctrl,
        scenario=unstable_scenario,
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    assert res_div.status == "unstable"
    assert res_div.stability_status == "unstable"
    assert res_div.settled is False
    assert res_div.metrics is None
    assert len(res_div.rejection_reasons) > 0
    payload_div = json.dumps(res_div.to_dict(), allow_nan=False)
    assert "NaN" not in payload_div

    # 2) 极端高增益触发多步溢出与首步即时溢出（valid_steps=0）
    for kp_extreme in (1e6, 1e160):
        overflow_ctrl = emberlab.PIDControllerDefinition(
            kp=kp_extreme,
            ki=0.0,
            kd=0.0,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        )
        res_ov = val_run.simulate_pid_baseline(
            validation,
            controller=overflow_ctrl,
            scenario=unstable_scenario,
            initial_state=emberlab.PIDInitialState(
                initial_output=25.0, control_bias=validation.model.baseline_input
            ),
        )
        assert res_ov.status == "unstable"
        assert res_ov.settled is False
        assert res_ov.metrics is None
        payload_ov = json.dumps(res_ov.to_dict(), allow_nan=False)
        assert "Infinity" not in payload_ov
        assert "NaN" not in payload_ov


def test_determinism_immutability_grid_alignment_and_builtin_thermal_pipeline() -> None:
    """CE13, CE14 与内置热过程样例端到端复现：确定性、缓冲只读、网格对齐边界及毫秒尺度不变性。"""
    # 1) 网格对齐边界行为
    val_run, _id, validation = _build_validated_first_order_model(tag="grid")
    assert isinstance(validation.model, emberlab.FirstOrderModel)
    ctrl = emberlab.PIDControllerDefinition(
        kp=2.5, ki=1.2, kd=0.1, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0, control_bias=validation.model.baseline_input
    )

    # strict 模式下非整倍时长与非整倍阶跃时刻均拒绝
    with pytest.raises(ValueError, match="整数倍"):
        val_run.simulate_pid_baseline(
            validation,
            controller=ctrl,
            scenario=emberlab.PIDScenario(
                setpoint_initial=25.0,
                setpoint_target=50.0,
                duration=1.05,
                setpoint_unit="degC",
                time_unit="s",
                grid_alignment="strict",
            ),
            initial_state=init_state,
        )
    with pytest.raises(ValueError, match="整数倍"):
        val_run.simulate_pid_baseline(
            validation,
            controller=ctrl,
            scenario=emberlab.PIDScenario(
                setpoint_initial=25.0,
                setpoint_target=50.0,
                duration=2.0,
                step_time=0.15,
                setpoint_unit="degC",
                time_unit="s",
                grid_alignment="strict",
            ),
            initial_state=init_state,
        )
    with pytest.raises(ValueError):
        val_run.simulate_pid_baseline(
            validation,
            controller=ctrl,
            scenario=emberlab.PIDScenario(
                setpoint_initial=25.0,
                setpoint_target=50.0,
                duration=0.05,
                setpoint_unit="degC",
                time_unit="s",
                grid_alignment="floor",
            ),
            initial_state=init_state,
        )

    # floor 模式下显式截断至 floor(duration/Ts)*Ts 并记录诊断
    res_floor = val_run.simulate_pid_baseline(
        validation,
        controller=ctrl,
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=50.0,
            duration=10.07,
            setpoint_unit="degC",
            time_unit="s",
            grid_alignment="floor",
        ),
        initial_state=init_state,
    )
    assert res_floor.status == "completed"
    assert res_floor.effective_duration == pytest.approx(10.0, abs=1e-12)
    assert res_floor.sample_count == 101
    assert any("截断" in msg or "对齐" in msg for msg in res_floor.diagnostics)

    # 2) 重复运行确定性、不可变底层缓冲与严格 JSON 序列化
    std_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=50.0,
        duration=15.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    before_val_dict = validation.to_dict()
    run1 = val_run.simulate_pid_baseline(
        validation, controller=ctrl, scenario=std_scenario, initial_state=init_state
    )
    run2 = val_run.simulate_pid_baseline(
        validation, controller=ctrl, scenario=std_scenario, initial_state=init_state
    )
    assert validation.to_dict() == before_val_dict
    assert run1.metrics == run2.metrics
    assert run1.saturation == run2.saturation
    assert run1.predicted_output is not None and run2.predicted_output is not None
    assert np.array_equal(run1.predicted_output, run2.predicted_output)
    assert run1.predicted_output is not run2.predicted_output

    for arr in (
        run1.timestamps,
        run1.setpoint,
        run1.predicted_output,
        run1.error,
        run1.control_output,
        run1.command_output,
        run1.saturated,
    ):
        assert arr is not None
        assert arr.flags.writeable is False
        with pytest.raises(ValueError):
            arr.setflags(write=True)

    dumped = run1.to_dict()
    encoded = json.dumps(dumped, allow_nan=False)
    assert json.loads(encoded)["evidence_level"] == "control_simulation"
    assert json.loads(encoded)["hardware_written"] is False
    dumped["diagnostics"] = ["mutated"]  # type: ignore[assignment]
    assert run1.to_dict()["diagnostics"] != ["mutated"]

    # 3) 内置成对热过程教学仿真样例端到端复现（fit -> holdout validate -> PID baseline）
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    val_ds = emberlab.load_recording(emberlab.sample_thermal_step_holdout_recording_path())
    thermal_cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "heater_pwm_ccr": {
                    "variable": "ctrl.heater_pwm_ccr",
                    "name": "加热器占空比",
                    "quantity": "duty_cycle",
                    "unit": "%",
                    "scale": 0.1,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                    "evidence": "tim1_arr_1000",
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
                    "evidence": "ntc_cal_2026",
                },
            },
        }
    )
    t_fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="builtin-thermal-fit")
    t_fit_io = t_fit_run.validate_io(
        t_fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=thermal_cmap,
        loop_mode="open_loop",
    )
    t_id = t_fit_run.identify_first_order(t_fit_io)
    t_val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name="builtin-thermal-val")
    t_val_io = t_val_run.validate_io(
        t_val_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=thermal_cmap,
        loop_mode="open_loop",
    )
    t_val = t_val_run.validate_model(
        t_id,
        t_val_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.6,
            max_abs_bias=0.25,
            unit="degC",
            source="preregistered://builtin-thermal-v1",
            min_r2=0.98,
        ),
        initial_output_mode="model_steady_state",
    )
    assert t_val.ready_for_tuning is True
    assert isinstance(t_val.model, emberlab.FirstOrderModel)

    t_pid = t_val_run.simulate_pid_baseline(
        t_val,
        controller=emberlab.PIDControllerDefinition(
            kp=3.0,
            ki=1.5,
            kd=0.1,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit="%"),
            derivative_filter_tau=0.2,
        ),
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=50.0,
            duration=20.0,
            setpoint_unit="degC",
            time_unit="s",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=t_val.model.baseline_input
        ),
    )
    assert t_pid.status == "completed"
    assert t_pid.settled is True
    assert t_pid.metrics is not None
    assert t_pid.recompute_metrics() == t_pid.metrics
    assert t_pid.hardware_written is False

    # 4) 毫秒尺度不变性：s 与 ms 模型同物理比例缩放后，超调/峰值一致且调节时间与 IAE 乘 1000
    ms_run, _ms_id, ms_val = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, time_unit="ms", tag="ms-scale"
    )
    assert isinstance(ms_val.model, emberlab.FirstOrderModel)
    s_res = val_run.simulate_pid_baseline(
        validation,
        controller=emberlab.PIDControllerDefinition(
            kp=3.0,
            ki=2.0,
            kd=0.2,
            sample_time=0.1,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
            derivative_filter_tau=0.2,
        ),
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=55.0,
            duration=15.0,
            setpoint_unit="degC",
            time_unit="s",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=validation.model.baseline_input
        ),
    )
    ms_res = ms_run.simulate_pid_baseline(
        ms_val,
        controller=emberlab.PIDControllerDefinition(
            kp=3.0,
            ki=2.0 / 1000.0,
            kd=0.2 * 1000.0,
            sample_time=100.0,
            time_unit="ms",
            input_unit="%",
            output_unit="degC",
            derivative_filter_tau=200.0,
        ),
        scenario=emberlab.PIDScenario(
            setpoint_initial=25.0,
            setpoint_target=55.0,
            duration=15000.0,
            setpoint_unit="degC",
            time_unit="ms",
        ),
        initial_state=emberlab.PIDInitialState(
            initial_output=25.0, control_bias=ms_val.model.baseline_input
        ),
    )
    assert s_res.metrics is not None and ms_res.metrics is not None
    assert s_res.metrics.overshoot_percent == pytest.approx(
        ms_res.metrics.overshoot_percent, abs=1e-6
    )
    assert s_res.metrics.settling_time is not None and ms_res.metrics.settling_time is not None
    assert ms_res.metrics.settling_time == pytest.approx(
        s_res.metrics.settling_time * 1000.0, abs=1e-6
    )
    assert ms_res.metrics.iae == pytest.approx(s_res.metrics.iae * 1000.0, rel=1e-6)
    assert ms_res.metrics.iae_unit == "degC*ms"
    assert ms_res.metrics.peak_applied_control == pytest.approx(
        s_res.metrics.peak_applied_control, abs=1e-6
    )


def test_t06_gate_evidence_binding_and_valid_split_modes() -> None:
    """回归：拦截 T06 模型/轨迹/动态/指标/阈值/质量篡改，放行合法同源分段与三初态模式。"""
    val_run, _id, validated = _build_validated_first_order_model(tag="ev-bind")
    assert isinstance(validated.model, emberlab.FirstOrderModel)
    assert validated.metrics is not None
    assert validated.dynamic_evidence is not None
    assert validated.predicted_output is not None
    assert validated.residuals is not None

    ctrl = emberlab.PIDControllerDefinition(
        kp=2.0,
        ki=0.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=40.0,
        duration=2.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=25.0)

    # 1) 篡改模型、偏移、轨迹、指标、阈值、动态证据、threshold_checks 与 quality_flags 均阻断
    m = validated.model
    consistent_gain_x2 = replace(
        m,
        gain=m.gain * 2.0,
        steady_state_offset=m.baseline_output - (m.gain * 2.0) * m.baseline_input,
    )
    extra_check = emberlab.ThresholdCheck(
        name="extra_check",
        observed=0.0,
        threshold=1.0,
        operator="<=",
        unit="degC",
        passed=True,
        detail="extra",
    )
    tampered_cases: list[tuple[str, emberlab.ModelValidationResult, str]] = [
        (
            "model_gain_x2",
            replace(validated, model=replace(m, gain=m.gain * 2.0)),
            "model_evidence_mismatch",
        ),
        (
            "model_gain_x2_consistent_offset",
            replace(validated, model=consistent_gain_x2),
            "model_evidence_mismatch",
        ),
        (
            "model_tau_x2",
            replace(validated, model=replace(m, time_constant=m.time_constant * 2.0)),
            "model_evidence_mismatch",
        ),
        (
            "model_baseline_in_plus1",
            replace(validated, model=replace(m, baseline_input=m.baseline_input + 1.0)),
            "model_steady_state_offset_inconsistent",
        ),
        (
            "model_ss_offset_plus1",
            replace(validated, model=replace(m, steady_state_offset=m.steady_state_offset + 1.0)),
            "model_steady_state_offset_inconsistent",
        ),
        (
            "model_initial_output_nan",
            replace(validated, model=replace(m, initial_output=float("nan"))),
            "invalid_plant_model_parameters",
        ),
        (
            "metrics_rmse_x2",
            replace(
                validated,
                metrics=replace(validated.metrics, rmse=validated.metrics.rmse * 2.0),
            ),
            "validation_metrics_inconsistent",
        ),
        (
            "thresholds_rmse_tiny",
            replace(validated, thresholds=replace(validated.thresholds, max_rmse=1e-12)),
            "validation_checks_incomplete_or_inconsistent",
        ),
        (
            "predicted_plus1",
            replace(validated, predicted_output=validated.predicted_output + 1.0),
            "model_evidence_mismatch",
        ),
        (
            "residuals_plus1",
            replace(validated, residuals=validated.residuals + 1.0),
            "validation_evidence_inconsistent",
        ),
        (
            "dynamic_evidence_none",
            replace(validated, dynamic_evidence=None),
            "missing_dynamic_evidence",
        ),
        (
            "dynamic_evidence_bad_unit",
            replace(
                validated,
                dynamic_evidence=replace(validated.dynamic_evidence, unit="K"),
            ),
            "dynamic_evidence_inconsistent",
        ),
        (
            "dynamic_evidence_bad_std",
            replace(
                validated,
                dynamic_evidence=replace(
                    validated.dynamic_evidence,
                    predicted_std=validated.dynamic_evidence.predicted_std * 2.0,
                ),
            ),
            "dynamic_evidence_inconsistent",
        ),
        (
            "threshold_checks_first_only",
            replace(validated, threshold_checks=validated.threshold_checks[:1]),
            "validation_checks_incomplete_or_inconsistent",
        ),
        (
            "threshold_checks_duplicate",
            replace(
                validated,
                threshold_checks=validated.threshold_checks + (validated.threshold_checks[0],),
            ),
            "validation_checks_incomplete_or_inconsistent",
        ),
        (
            "threshold_checks_extra",
            replace(
                validated,
                threshold_checks=validated.threshold_checks + (extra_check,),
            ),
            "validation_checks_incomplete_or_inconsistent",
        ),
        (
            "quality_flags_invalid",
            replace(validated, quality_flags=("invalid",)),
            "validation_quality_flags_blocked",
        ),
    ]
    for label, tampered, expected_reason in tampered_cases:
        res = val_run.simulate_pid_baseline(
            tampered, controller=ctrl, scenario=scenario, initial_state=init_state
        )
        assert res.status == "blocked", f"{label} 应被阻断，实际状态 {res.status}"
        assert res.metrics is None
        assert expected_reason in res.rejection_reasons, (
            f"{label} 预期原因 {expected_reason}，实际 {res.rejection_reasons}"
        )

    # 2) 同 Run 非重叠分段（independent_runs=False）与三种 initial_output_mode 均正常通过不误拒
    ts_all = [round(i * 0.1, 6) for i in range(361)]
    u_all = [
        10.0 if t < 1.0 else (50.0 if t < 12.5 else (15.0 if t < 25.0 else 45.0)) for t in ts_all
    ]
    y_all = _analytical_first_order_piecewise(
        ts_all, u_all, y_init=20.0, u_base=10.0, y_base=20.0, gain=0.6, tau=1.5
    )
    split_src, split_cmap = _make_first_order_source(
        ts_all, u_all, y_all, session_id="sess-split-ok", dataset_id="ds-split-ok"
    )
    split_run = emberlab.create_run(split_src, name="split-ok")
    fit_io = split_run.validate_io(
        split_run.freeze_window(start_time=0.0, end_time=12.0),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=split_cmap,
        loop_mode="open_loop",
    )
    split_id = split_run.identify_first_order(fit_io)
    val_io = split_run.validate_io(
        split_run.freeze_window(start_time=24.0, end_time=36.0),
        input_channel="u_ch",
        output_channel="y_ch",
        channel_map=split_cmap,
        loop_mode="open_loop",
    )
    split_thresholds = emberlab.ValidationThresholds(
        max_rmse=0.5,
        max_abs_bias=0.2,
        max_abs_error=1.0,
        min_r2=0.98,
        min_dynamic_std=1.0,
        unit="degC",
        source="preregistered://split-modes-check",
    )
    for mode, explicit_y0 in (
        ("first_sample", None),
        ("model_steady_state", None),
        ("explicit", float(val_io.output.physical_values[0])),
    ):
        mode_val = split_run.validate_model(
            split_id,
            val_io,
            thresholds=split_thresholds,
            initial_output_mode=mode,  # type: ignore[arg-type]
            initial_output=explicit_y0,
        )
        assert mode_val.status == "validated"
        assert mode_val.ready_for_tuning is True
        assert mode_val.overlap.independent_runs is False

        sim_res = split_run.simulate_pid_baseline(
            mode_val,
            controller=emberlab.PIDControllerDefinition(
                kp=3.5,
                ki=2.5,
                kd=0.0,
                sample_time=0.1,
                time_unit="s",
                input_unit="%",
                output_unit="degC",
            ),
            scenario=emberlab.PIDScenario(
                setpoint_initial=20.0,
                setpoint_target=40.0,
                duration=12.0,
                setpoint_unit="degC",
                time_unit="s",
            ),
            initial_state=emberlab.PIDInitialState(initial_output=20.0, control_bias=10.0),
        )
        assert sim_res.status == "completed", f"mode={mode} 不应误拒：{sim_res.rejection_reasons}"
        assert sim_res.metrics is not None
        assert sim_res.metrics.overshoot_absolute > 0.0
        assert sim_res.metrics.overshoot_percent is not None
        assert sim_res.metrics.overshoot_percent > 0.0
        assert sim_res.metrics.overshoot_percent_unit == "%"
        assert sim_res.metrics.overshoot_absolute_unit == "degC"
