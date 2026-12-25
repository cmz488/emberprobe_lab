"""欠阻尼二阶自由衰减阻尼估计公开接口接缝测试（Issue #6 / v0.1 T05）。"""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

import emberlab


def _analytical_free_decay(
    timestamps: list[float],
    *,
    amplitude: float,
    damping_ratio: float,
    natural_frequency_hz: float,
    phase: float = 0.0,
    equilibrium: float = 0.0,
    linear_drift: float = 0.0,
) -> list[float]:
    """独立解析计算欠阻尼二阶自由衰减响应真值，用于预登记容差核验。"""
    t0 = timestamps[0]
    omega_n = 2.0 * math.pi * natural_frequency_hz
    sigma = damping_ratio * omega_n
    omega_d = omega_n * math.sqrt(1.0 - damping_ratio * damping_ratio)
    values: list[float] = []
    for ts in timestamps:
        tau = ts - t0
        y_val = (
            equilibrium
            + linear_drift * tau
            + amplitude * math.exp(-sigma * tau) * math.cos(omega_d * tau + phase)
        )
        values.append(y_val)
    return values


def _make_spring_mass_decay_source(
    *,
    amplitude: float = 40.0,
    damping_ratio: float = 0.08,
    natural_frequency_hz: float = 2.0,
    phase: float = 0.25,
    equilibrium: float = 12.0,
    linear_drift: float = 0.0,
    dt: float = 0.01,
    duration: float = 4.0,
    time_unit: str = "s",
    output_unit: str = "mm",
    output_quantity: str = "displacement",
    output_scale: float = 0.05,
    output_offset: float = -10.0,
    session_id: str = "sess-spring-mass-001",
    noise_sigma: float = 0.0,
    seed: int = 20261226,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造带原始编码器计数与 TOML 换算的弹簧质量自由衰减录制测试夹具。"""
    n_steps = int(round(duration / dt)) + 1
    time_factor = 1000.0 if time_unit == "ms" else 1.0
    ts_sec = [round(idx * dt, 6) for idx in range(n_steps)]
    y_phys = _analytical_free_decay(
        ts_sec,
        amplitude=amplitude,
        damping_ratio=damping_ratio,
        natural_frequency_hz=natural_frequency_hz,
        phase=phase,
        equilibrium=equilibrium,
        linear_drift=linear_drift,
    )
    if noise_sigma > 0.0:
        rng = np.random.default_rng(seed)
        noise = rng.normal(0.0, noise_sigma, size=len(y_phys))
        y_phys = [float(val + err) for val, err in zip(y_phys, noise, strict=True)]

    timestamps = [round(ts * time_factor, 6) for ts in ts_sec]
    samples = [
        emberlab.Sample(
            channel_id="disp_enc",
            timestamp=ts,
            value=(y_val - output_offset) / output_scale,
        )
        for ts, y_val in zip(timestamps, y_phys, strict=True)
    ]

    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit=time_unit,
        status="closed",
        firmware="stm32f4-mech-rig@0.1.0",
    )
    channels = {
        "disp_enc": emberlab.Channel(
            channel_id="disp_enc",
            name="滑块位移编码器原始值",
            variable="sensor.slider_enc",
            value_type="float64",
            unit=None,
            observed_since=timestamps[0],
            expected_interval=dt * time_factor,
        )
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
                received_at=timestamps[-1] + dt * time_factor,
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "disp_enc": {
                    "variable": "sensor.slider_enc",
                    "name": "滑块位移",
                    "quantity": output_quantity,
                    "unit": output_unit,
                    "scale": output_scale,
                    "offset": output_offset,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "encoder_cal_2026",
                }
            },
        },
        source_ref=f"memory://{session_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


def test_estimate_damping_returns_frequencies_ratio_residuals_and_traceability() -> None:
    """S1：从自由衰减记录估计阻尼比、阻尼振荡频率与固有频率，返回残差、不确定性与完整溯源。"""
    true_zeta = 0.08
    true_fn = 2.0
    true_fd = true_fn * math.sqrt(1.0 - true_zeta * true_zeta)
    true_wn = 2.0 * math.pi * true_fn
    true_wd = 2.0 * math.pi * true_fd

    source, cmap = _make_spring_mass_decay_source(
        amplitude=40.0,
        damping_ratio=true_zeta,
        natural_frequency_hz=true_fn,
        phase=0.25,
        equilibrium=12.0,
    )
    run = emberlab.create_run(source, name="spring-mass-free-decay")
    window = run.freeze_window()
    io_result = run.validate_io(
        window,
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"rig": "spring_mass_bench_v1", "release_mm": 40.0},
    )

    result = run.estimate_damping(io_result)

    assert result.status == "unvalidated"
    assert result.identifiable is True
    assert result.ready_for_tuning is False
    assert result.rejection_reasons == ()

    assert result.run_id == run.run_id
    assert result.experiment_name == "spring-mass-free-decay"
    assert result.io_validation_id == io_result.validation_id
    assert result.window_snapshot_id == window.snapshot_id
    assert result.dataset_id == "dataset-sess-spring-mass-001"
    assert result.channel_map_ref == "memory://sess-spring-mass-001.toml"
    assert result.loop_mode == "open_loop"
    assert result.operating_condition["rig"] == "spring_mass_bench_v1"
    assert result.output_channel_id == "disp_enc"
    assert result.output_unit == "mm"
    assert result.time_unit == "s"
    assert result.time_range == pytest.approx((0.0, 4.0))

    assert result.model is not None
    assert result.model.damping_ratio == pytest.approx(true_zeta, abs=1e-4)
    assert result.model.damping_ratio_unit == "1"
    assert result.model.natural_frequency == pytest.approx(true_fn, abs=1e-4)
    assert result.model.damped_frequency == pytest.approx(true_fd, abs=1e-4)
    assert result.model.natural_angular_frequency == pytest.approx(true_wn, abs=1e-3)
    assert result.model.damped_angular_frequency == pytest.approx(true_wd, abs=1e-3)
    assert result.model.natural_frequency > result.model.damped_frequency
    assert result.model.frequency_unit == "Hz"
    assert result.model.angular_frequency_unit == "rad/s"
    assert result.model.decay_rate_unit == "1/s"
    assert result.model.amplitude == pytest.approx(40.0, abs=1e-3)
    assert result.model.equilibrium_offset == pytest.approx(12.0, abs=1e-3)

    assert result.fitted_output is not None
    assert result.residuals is not None
    assert result.timestamps.flags.writeable is False
    assert result.measured_output.flags.writeable is False
    assert result.fitted_output.flags.writeable is False
    assert result.residuals.flags.writeable is False
    assert np.allclose(result.residuals, result.measured_output - result.fitted_output)

    assert result.fit_metrics is not None
    assert result.fit_metrics.unit == "mm"
    assert result.fit_metrics.rmse < 1e-4
    assert abs(result.fit_metrics.bias) < 1e-4
    assert result.fit_metrics.r2 is not None and result.fit_metrics.r2 > 0.999999

    assert result.uncertainty is not None
    assert math.isfinite(result.uncertainty.damping_ratio_std_error)
    assert math.isfinite(result.uncertainty.damped_frequency_std_error)
    assert math.isfinite(result.uncertainty.natural_frequency_std_error)
    assert (
        result.uncertainty.damping_ratio_ci_95[0]
        <= result.model.damping_ratio
        <= result.uncertainty.damping_ratio_ci_95[1]
    )
    assert (
        result.uncertainty.natural_frequency_ci_95[0]
        <= result.model.natural_frequency
        <= result.uncertainty.natural_frequency_ci_95[1]
    )
    assert math.isfinite(result.uncertainty.jacobian_condition_number)
    assert result.uncertainty.degrees_of_freedom > 0
    assert result.uncertainty.basis

    assert result.usable_cycles is not None and result.usable_cycles >= 3.0
    assert result.total_cycles is not None and result.total_cycles == pytest.approx(
        4.0 * true_fd, rel=1e-2
    )
    assert result.physical_damping is None
    assert "missing_physical_constraints" in result.physical_damping_rejection_reasons
    assert result in run.damping_estimations
    assert any("物理约束" in note or "阻尼系数" in note for note in result.limitations)
    assert any("PID" in note or "整定" in note for note in result.limitations)


def test_estimate_damping_rejects_io_validation_from_other_run() -> None:
    """S1：跨 Run 传入非当前运行的 IOValidationResult 必须显式报错。"""
    source, cmap = _make_spring_mass_decay_source()
    run_a = emberlab.create_run(source, name="run-a")
    run_b = emberlab.create_run(source, name="run-b")
    io_a = run_a.validate_io(
        run_a.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    with pytest.raises(ValueError, match="不属于当前运行"):
        run_b.estimate_damping(io_a)


def _make_custom_decay_source(
    timestamps: list[float],
    y_vals: list[float],
    *,
    output_unit: str = "mm",
    output_quantity: str = "displacement",
    time_unit: str = "s",
    session_id: str = "sess-custom-decay",
    expected_interval: float | None = None,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """根据给定时间轴与物理输出序列构造自由衰减录制数据源与已确认通道映射。"""
    samples = [
        emberlab.Sample(channel_id="y_disp", timestamp=ts, value=y_val)
        for ts, y_val in zip(timestamps, y_vals, strict=True)
    ]
    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit=time_unit,
        status="closed",
        firmware="stm32f4-mech-rig@0.1.0",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id=f"dataset-{session_id}",
        source_ref=f"memory://{session_id}",
        session=session,
        channels={
            "y_disp": emberlab.Channel(
                channel_id="y_disp",
                name="振动位移",
                variable="sensor.y_disp",
                value_type="float64",
                unit=output_unit,
                quantity=output_quantity,
                observed_since=timestamps[0],
                expected_interval=expected_interval,
            )
        },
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
                "y_disp": {
                    "variable": "sensor.y_disp",
                    "name": "振动位移",
                    "quantity": output_quantity,
                    "unit": output_unit,
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                }
            },
        },
        source_ref=f"memory://{session_id}.toml",
    )
    return (emberlab.RecordingSource(dataset), cmap)


@pytest.mark.parametrize(
    ("true_zeta", "true_fn", "zeta_tol", "freq_rel_tol"),
    [
        (0.05, 3.2, 0.005, 0.01),
        (0.35, 1.5, 0.015, 0.015),
    ],
)
def test_estimate_damping_noisy_ground_truth_within_preregistered_tolerance(
    true_zeta: float,
    true_fn: float,
    zeta_tol: float,
    freq_rel_tol: float,
) -> None:
    """S2：含噪轻阻尼与中等欠阻尼真值均满足预登记容差，且阻尼振荡频率与固有频率清晰区分。"""
    noise_sigma = 0.25
    true_fd = true_fn * math.sqrt(1.0 - true_zeta * true_zeta)
    source, cmap = _make_spring_mass_decay_source(
        amplitude=30.0,
        damping_ratio=true_zeta,
        natural_frequency_hz=true_fn,
        phase=-0.4,
        equilibrium=5.0,
        dt=0.005,
        duration=3.5,
        noise_sigma=noise_sigma,
        seed=20261226,
        session_id=f"sess-noisy-{int(true_zeta * 100)}",
    )
    run = emberlab.create_run(source, name="noisy-ground-truth")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.estimate_damping(io_res)

    assert result.status == "unvalidated"
    assert result.model is not None
    assert result.uncertainty is not None
    assert result.model.damping_ratio == pytest.approx(true_zeta, abs=zeta_tol)
    assert result.model.natural_frequency == pytest.approx(true_fn, rel=freq_rel_tol)
    assert result.model.damped_frequency == pytest.approx(true_fd, rel=freq_rel_tol)
    assert result.model.natural_frequency > result.model.damped_frequency
    assert result.uncertainty.residual_std == pytest.approx(noise_sigma, rel=0.15)
    assert abs(result.model.damping_ratio - true_zeta) <= (
        3.5 * result.uncertainty.damping_ratio_std_error
    )
    assert abs(result.model.natural_frequency - true_fn) <= (
        3.5 * result.uncertainty.natural_frequency_std_error
    )

    # 噪声幅值加倍时，残差标准差与阻尼比标准误近似成比例增大。
    source_2x, cmap_2x = _make_spring_mass_decay_source(
        amplitude=30.0,
        damping_ratio=true_zeta,
        natural_frequency_hz=true_fn,
        phase=-0.4,
        equilibrium=5.0,
        dt=0.005,
        duration=3.5,
        noise_sigma=2.0 * noise_sigma,
        seed=20261226,
        session_id=f"sess-noisy-2x-{int(true_zeta * 100)}",
    )
    run_2x = emberlab.create_run(source_2x, name="noisy-ground-truth-2x")
    io_2x = run_2x.validate_io(
        run_2x.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap_2x,
        loop_mode="open_loop",
    )
    res_2x = run_2x.estimate_damping(io_2x)
    assert res_2x.uncertainty is not None
    assert res_2x.uncertainty.residual_std == pytest.approx(
        2.0 * result.uncertainty.residual_std,
        rel=0.05,
    )
    assert res_2x.uncertainty.damping_ratio_std_error == pytest.approx(
        2.0 * result.uncertainty.damping_ratio_std_error,
        rel=0.15,
    )


def test_estimate_damping_with_linear_drift_diagnostic_and_detrend() -> None:
    """S2：存在线性基线漂移时发出诊断提示，启用 detrend_linear=True 可精确恢复漂移率与阻尼参数。"""
    source, cmap = _make_spring_mass_decay_source(
        amplitude=30.0,
        damping_ratio=0.07,
        natural_frequency_hz=2.2,
        phase=0.1,
        equilibrium=10.0,
        linear_drift=1.5,
        dt=0.01,
        duration=4.0,
        session_id="sess-drift",
    )
    run = emberlab.create_run(source, name="drift-check")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    res_plain = run.estimate_damping(io_res, detrend_linear=False)
    assert res_plain.identifiable is True
    assert res_plain.drift_rate_estimate is not None
    assert abs(res_plain.drift_rate_estimate) > 0.5
    assert any("漂移" in msg for msg in res_plain.diagnostics)

    res_detrend = run.estimate_damping(io_res, detrend_linear=True)
    assert res_detrend.identifiable is True
    assert res_detrend.model is not None
    assert res_detrend.fit_metrics is not None
    assert res_detrend.model.damping_ratio == pytest.approx(0.07, abs=1e-4)
    assert res_detrend.model.natural_frequency == pytest.approx(2.2, abs=1e-4)
    assert res_detrend.model.linear_drift_rate == pytest.approx(1.5, abs=1e-3)
    assert res_detrend.model.linear_drift_unit == "mm/s"
    assert res_detrend.fit_metrics.rmse < 1e-4


def test_estimate_damping_nonuniform_sampling_and_predict_validation() -> None:
    """S2：非均匀采样时间轴可精确还原参数，且 DampingModel.predict 支持前向预测并校验输入。"""
    dts = [0.006, 0.015, 0.009, 0.018, 0.007, 0.013] * 55
    timestamps = [0.0]
    for step_dt in dts:
        timestamps.append(round(timestamps[-1] + step_dt, 6))
    y_vals = _analytical_free_decay(
        timestamps,
        amplitude=25.0,
        damping_ratio=0.12,
        natural_frequency_hz=2.5,
        phase=0.5,
        equilibrium=-3.0,
    )
    source, cmap = _make_custom_decay_source(
        timestamps, y_vals, session_id="sess-nonuniform-decay"
    )
    run = emberlab.create_run(source, name="nonuniform-decay")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="y_disp",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    result = run.estimate_damping(io_res)

    assert result.identifiable is True
    assert result.model is not None
    assert result.model.damping_ratio == pytest.approx(0.12, abs=1e-4)
    assert result.model.natural_frequency == pytest.approx(2.5, abs=1e-4)

    holdout_ts = [0.1, 0.35, 0.8, 1.4, 2.2]
    expected_holdout = _analytical_free_decay(
        [0.0, *holdout_ts],
        amplitude=25.0,
        damping_ratio=0.12,
        natural_frequency_hz=2.5,
        phase=0.5,
        equilibrium=-3.0,
    )[1:]
    pred = result.model.predict(holdout_ts)
    assert pred.flags.writeable is False
    assert pred.tolist() == pytest.approx(expected_holdout, abs=1e-3)

    with pytest.raises(ValueError, match="不能为空"):
        result.model.predict([])
    with pytest.raises(ValueError, match="有限数值"):
        result.model.predict([0.0, float("nan")])
    with pytest.raises(ValueError, match="严格单调递增"):
        result.model.predict([0.0, 0.1, 0.1])


def test_estimate_damping_millisecond_and_extreme_magnitude_scale_invariance() -> None:
    """S2：毫秒时间基准与极端幅值（1e-9 / 1e180）下无量纲阻尼比与条件数保持尺度不变。"""
    src_s, cmap_s = _make_spring_mass_decay_source(
        damping_ratio=0.09, natural_frequency_hz=2.0, time_unit="s", session_id="sess-s"
    )
    src_ms, cmap_ms = _make_spring_mass_decay_source(
        damping_ratio=0.09, natural_frequency_hz=2.0, time_unit="ms", session_id="sess-ms"
    )
    run_s = emberlab.create_run(src_s, name="scale-s")
    res_s = run_s.estimate_damping(
        run_s.validate_io(
            run_s.freeze_window(),
            output_channel="disp_enc",
            channel_map=cmap_s,
            loop_mode="open_loop",
        )
    )
    run_ms = emberlab.create_run(src_ms, name="scale-ms")
    res_ms = run_ms.estimate_damping(
        run_ms.validate_io(
            run_ms.freeze_window(),
            output_channel="disp_enc",
            channel_map=cmap_ms,
            loop_mode="open_loop",
        )
    )

    assert res_s.model is not None and res_ms.model is not None
    assert res_s.uncertainty is not None and res_ms.uncertainty is not None
    assert res_ms.model.damping_ratio == pytest.approx(res_s.model.damping_ratio, abs=1e-6)
    assert res_ms.model.natural_frequency == pytest.approx(
        res_s.model.natural_frequency / 1000.0, rel=1e-5
    )
    assert res_ms.model.frequency_unit == "1/ms"
    assert res_ms.model.angular_frequency_unit == "rad/ms"
    assert res_ms.model.decay_rate_unit == "1/ms"
    assert res_ms.uncertainty.jacobian_condition_number == pytest.approx(
        res_s.uncertainty.jacobian_condition_number, rel=1e-3
    )

    # 极小物理幅值（1e-9）与超大物理幅值（1e180）均应稳定收敛而不溢出。
    ts = [round(idx * 0.01, 6) for idx in range(301)]
    for scale_factor, tag in ((1e-9, "nano"), (1e180, "huge")):
        y_vals = _analytical_free_decay(
            ts,
            amplitude=2.0 * scale_factor,
            damping_ratio=0.1,
            natural_frequency_hz=2.0,
            equilibrium=5.0 * scale_factor,
        )
        src_x, cmap_x = _make_custom_decay_source(
            ts, y_vals, output_unit="m", session_id=f"sess-{tag}", expected_interval=0.01
        )
        run_x = emberlab.create_run(src_x, name=f"scale-{tag}")
        res_x = run_x.estimate_damping(
            run_x.validate_io(
                run_x.freeze_window(),
                output_channel="y_disp",
                channel_map=cmap_x,
                loop_mode="open_loop",
            )
        )
        assert res_x.identifiable is True
        assert res_x.model is not None
        assert res_x.model.damping_ratio == pytest.approx(0.1, abs=1e-4)
        assert res_x.model.natural_frequency == pytest.approx(2.0, abs=1e-4)


def test_estimate_damping_computes_physical_damping_with_calibrated_constraints() -> None:
    """S3：提供完整校准的平动质量或转动惯量约束时，正确推算有量纲阻尼系数、刚度与 SI 单位。"""
    # 平动弹簧-质量-阻尼系统：m=0.5 kg, c=1.0 N*s/m, k=80.0 N/m。
    mass_kg = 0.5
    true_c = 1.0
    true_k = 80.0
    true_wn = math.sqrt(true_k / mass_kg)
    true_fn = true_wn / (2.0 * math.pi)
    true_zeta = true_c / (2.0 * math.sqrt(true_k * mass_kg))

    src_t, cmap_t = _make_spring_mass_decay_source(
        amplitude=30.0,
        damping_ratio=true_zeta,
        natural_frequency_hz=true_fn,
        dt=0.005,
        duration=3.0,
        time_unit="ms",
        output_unit="mm",
        session_id="sess-phys-trans",
    )
    run_t = emberlab.create_run(src_t, name="phys-translational")
    io_t = run_t.validate_io(
        run_t.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap_t,
        loop_mode="open_loop",
    )
    trans_constraints = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=500.0,
        inertia_unit="g",
        inertia_std_error=5.0,
        calibrated=True,
        coordinate_calibrated=True,
        evidence="digital_scale_and_caliper_2026",
    )
    res_t = run_t.estimate_damping(io_t, physical_constraints=trans_constraints)

    assert res_t.identifiable is True
    assert res_t.ready_for_tuning is False
    assert res_t.physical_damping is not None
    assert res_t.physical_damping_rejection_reasons == ()
    assert res_t.physical_damping.coordinate_kind == "translational"
    assert res_t.physical_damping.inertia_value_si == pytest.approx(0.5)
    assert res_t.physical_damping.inertia_unit_si == "kg"
    assert res_t.physical_damping.damping_coefficient == pytest.approx(true_c, abs=1e-3)
    assert res_t.physical_damping.damping_coefficient_unit == "N*s/m"
    assert res_t.physical_damping.stiffness == pytest.approx(true_k, abs=1e-2)
    assert res_t.physical_damping.stiffness_unit == "N/m"
    assert res_t.physical_damping.damping_coefficient_std_error > 0.0
    assert res_t.physical_damping.evidence == "digital_scale_and_caliper_2026"

    # 转动惯量-扭簧-阻尼系统：J=0.02 kg*m^2, c_theta=0.04 N*m*s/rad, k_theta=4.0 N*m/rad。
    inertia_j = 0.02
    true_c_rot = 0.04
    true_k_rot = 4.0
    true_wn_rot = math.sqrt(true_k_rot / inertia_j)
    true_fn_rot = true_wn_rot / (2.0 * math.pi)
    true_zeta_rot = true_c_rot / (2.0 * math.sqrt(true_k_rot * inertia_j))

    src_r, cmap_r = _make_spring_mass_decay_source(
        amplitude=45.0,
        damping_ratio=true_zeta_rot,
        natural_frequency_hz=true_fn_rot,
        dt=0.005,
        duration=3.0,
        time_unit="s",
        output_unit="deg",
        output_quantity="angle",
        session_id="sess-phys-rot",
    )
    run_r = emberlab.create_run(src_r, name="phys-rotational")
    io_r = run_r.validate_io(
        run_r.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap_r,
        loop_mode="open_loop",
    )
    rot_constraints = emberlab.PhysicalConstraints(
        coordinate_kind="rotational",
        inertia_value=inertia_j,
        inertia_unit="kg*m^2",
        calibrated=True,
        coordinate_calibrated=True,
        evidence="bifilar_pendulum_inertia_cal_2026",
    )
    res_r = run_r.estimate_damping(io_r, physical_constraints=rot_constraints)

    assert res_r.identifiable is True
    assert res_r.physical_damping is not None
    assert res_r.physical_damping_rejection_reasons == ()
    assert res_r.physical_damping.damping_coefficient == pytest.approx(true_c_rot, abs=1e-4)
    assert res_r.physical_damping.damping_coefficient_unit == "N*m*s/rad"
    assert res_r.physical_damping.stiffness == pytest.approx(true_k_rot, abs=1e-3)
    assert res_r.physical_damping.stiffness_unit == "N*m/rad"


def test_estimate_damping_refuses_physical_damping_when_constraints_incomplete() -> None:
    """S3：物理约束缺失、未校准、缺证据或量纲/时间基准不兼容时拒绝推算阻尼系数但保留无量纲结果。"""
    source, cmap = _make_spring_mass_decay_source(
        damping_ratio=0.08,
        natural_frequency_hz=2.0,
        output_unit="mm",
        time_unit="s",
        session_id="sess-refuse-phys",
    )
    run = emberlab.create_run(source, name="refuse-phys")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )

    cases = [
        (None, "missing_physical_constraints"),
        (
            emberlab.PhysicalConstraints(
                coordinate_kind="translational",
                inertia_value=0.5,
                inertia_unit="kg",
                calibrated=False,
                coordinate_calibrated=True,
                evidence="scale",
            ),
            "uncalibrated_inertia",
        ),
        (
            emberlab.PhysicalConstraints(
                coordinate_kind="translational",
                inertia_value=0.5,
                inertia_unit="kg",
                calibrated=True,
                coordinate_calibrated=False,
                evidence="scale",
            ),
            "uncalibrated_motion_coordinate",
        ),
        (
            emberlab.PhysicalConstraints(
                coordinate_kind="translational",
                inertia_value=0.5,
                inertia_unit="kg",
                calibrated=True,
                coordinate_calibrated=True,
                evidence=None,
            ),
            "missing_calibration_evidence",
        ),
        (
            emberlab.PhysicalConstraints(
                coordinate_kind="rotational",
                inertia_value=0.02,
                inertia_unit="kg*m^2",
                calibrated=True,
                coordinate_calibrated=True,
                evidence="bifilar",
            ),
            "incompatible_coordinate_unit",
        ),
        (
            emberlab.PhysicalConstraints(
                coordinate_kind="translational",
                inertia_value=0.0,
                inertia_unit="kg",
                calibrated=True,
                coordinate_calibrated=True,
                evidence="scale",
            ),
            "missing_or_invalid_inertia",
        ),
    ]
    for constraints, expected_reason in cases:
        res = run.estimate_damping(io_res, physical_constraints=constraints)
        assert res.identifiable is True
        assert res.model is not None
        assert res.model.damping_ratio == pytest.approx(0.08, abs=1e-4)
        assert res.physical_damping is None
        assert expected_reason in res.physical_damping_rejection_reasons

    # 传感器仅输出电压 V 而非标定位移坐标时，同样拒绝推算平动阻尼系数。
    src_v, cmap_v = _make_spring_mass_decay_source(
        damping_ratio=0.08,
        natural_frequency_hz=2.0,
        output_unit="V",
        output_quantity="voltage",
        session_id="sess-voltage-only",
    )
    run_v = emberlab.create_run(src_v, name="voltage-only")
    io_v = run_v.validate_io(
        run_v.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap_v,
        loop_mode="open_loop",
    )
    res_v = run_v.estimate_damping(
        io_v,
        physical_constraints=emberlab.PhysicalConstraints(
            coordinate_kind="translational",
            inertia_value=0.5,
            inertia_unit="kg",
            calibrated=True,
            coordinate_calibrated=True,
            evidence="scale_2026",
        ),
    )
    assert res_v.identifiable is True
    assert res_v.physical_damping is None
    assert "incompatible_coordinate_unit" in res_v.physical_damping_rejection_reasons

    # 非 SI 时间单位（ticks）下拒绝推算 SI 有量纲阻尼系数。
    src_tk, cmap_tk = _make_spring_mass_decay_source(
        damping_ratio=0.08,
        natural_frequency_hz=2.0,
        time_unit="ticks",
        session_id="sess-ticks",
    )
    run_tk = emberlab.create_run(src_tk, name="ticks-time")
    io_tk = run_tk.validate_io(
        run_tk.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap_tk,
        loop_mode="open_loop",
    )
    res_tk = run_tk.estimate_damping(
        io_tk,
        physical_constraints=emberlab.PhysicalConstraints(
            coordinate_kind="translational",
            inertia_value=0.5,
            inertia_unit="kg",
            calibrated=True,
            coordinate_calibrated=True,
            evidence="scale_2026",
        ),
    )
    assert res_tk.identifiable is True
    assert res_tk.physical_damping is None
    assert "unsupported_time_unit_for_si" in res_tk.physical_damping_rejection_reasons


def test_estimate_damping_rejects_invalid_io_closed_loop_forced_and_non_decaying() -> None:
    """S3：闭环、未知单位、断点、受迫变化输入、常值、发散、周期不足与过阻尼均应拒绝估计。"""
    # 1) 闭环模式拒绝作为自由衰减。
    src, cmap = _make_spring_mass_decay_source(session_id="sess-closed-loop")
    run_cl = emberlab.create_run(src, name="reject-closed-loop")
    io_cl = run_cl.validate_io(
        run_cl.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    res_cl = run_cl.estimate_damping(io_cl)
    assert res_cl.status == "unidentifiable"
    assert res_cl.identifiable is False
    assert res_cl.ready_for_tuning is False
    assert res_cl.model is None
    assert "closed_loop_not_free_decay" in res_cl.rejection_reasons

    # 2) 未知单位与未确认映射均被拒绝。
    run_nou = emberlab.create_run(src, name="reject-no-unit")
    io_nou = run_nou.validate_io(
        run_nou.freeze_window(),
        output_channel="disp_enc",
        channel_map=None,
        loop_mode="open_loop",
    )
    res_nou = run_nou.estimate_damping(io_nou)
    assert res_nou.status == "unidentifiable"
    assert "unknown_unit" in res_nou.rejection_reasons
    assert "unconfirmed_channel_declaration" in res_nou.rejection_reasons

    # 3) 采样断点拒绝跨越拟合。
    ts = [round(idx * 0.01, 6) for idx in range(201)]
    y_vals = _analytical_free_decay(
        ts, amplitude=20.0, damping_ratio=0.08, natural_frequency_hz=2.0
    )
    b1 = emberlab.Batch(
        batch_seq=1,
        session_id="sess-gap",
        samples=tuple(
            emberlab.Sample(channel_id="y_disp", timestamp=t, value=y)
            for t, y in zip(ts[:100], y_vals[:100], strict=True)
        ),
    )
    b2 = emberlab.Batch(
        batch_seq=2,
        session_id="sess-gap",
        discontinuous=True,
        boundary_reason="reset",
        samples=tuple(
            emberlab.Sample(channel_id="y_disp", timestamp=t, value=y)
            for t, y in zip(ts[100:], y_vals[100:], strict=True)
        ),
    )
    ds_gap = emberlab.RecordedDataset(
        dataset_id="ds-gap",
        source_ref="memory://gap",
        session=emberlab.Session(
            session_id="sess-gap",
            source_id="recording://gap",
            source_kind="recording",
            version="1",
            clock_source="device_monotonic",
            time_unit="s",
            status="closed",
        ),
        channels={
            "y_disp": emberlab.Channel(
                channel_id="y_disp",
                name="位移",
                variable="sensor.y_disp",
                value_type="float64",
                unit="mm",
                expected_interval=0.01,
            )
        },
        batches=(b1, b2),
    )
    cmap_y = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "y_disp": {
                    "variable": "sensor.y_disp",
                    "unit": "mm",
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                }
            },
        }
    )
    run_gap = emberlab.create_run(emberlab.RecordingSource(ds_gap), name="reject-gap")
    io_gap = run_gap.validate_io(
        run_gap.freeze_window(), output_channel="y_disp", channel_map=cmap_y, loop_mode="open_loop"
    )
    res_gap = run_gap.estimate_damping(io_gap)
    assert res_gap.status == "unidentifiable"
    assert "discontinuous_window" in res_gap.rejection_reasons

    # 4) 常值输出、发散振荡（sigma < 0）、周期不足与纯指数过阻尼均被拒绝。
    src_const, cmap_const = _make_custom_decay_source(
        ts, [10.0] * len(ts), session_id="sess-const"
    )
    run_const = emberlab.create_run(src_const, name="reject-const")
    res_const = run_const.estimate_damping(
        run_const.validate_io(
            run_const.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_const,
            loop_mode="open_loop",
        )
    )
    assert res_const.status == "unidentifiable"
    assert "constant_output" in res_const.rejection_reasons

    y_growing = [20.0 * math.exp(0.4 * t) * math.cos(2.0 * math.pi * 2.0 * t) for t in ts]
    src_grow, cmap_grow = _make_custom_decay_source(ts, y_growing, session_id="sess-grow")
    run_grow = emberlab.create_run(src_grow, name="reject-grow")
    res_grow = run_grow.estimate_damping(
        run_grow.validate_io(
            run_grow.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_grow,
            loop_mode="open_loop",
        )
    )
    assert res_grow.status == "unidentifiable"
    assert "non_decaying_signal" in res_grow.rejection_reasons

    ts_short = [round(idx * 0.01, 6) for idx in range(41)]
    y_short = _analytical_free_decay(
        ts_short, amplitude=20.0, damping_ratio=0.05, natural_frequency_hz=2.0
    )
    src_short, cmap_short = _make_custom_decay_source(ts_short, y_short, session_id="sess-short")
    run_short = emberlab.create_run(src_short, name="reject-short")
    res_short = run_short.estimate_damping(
        run_short.validate_io(
            run_short.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_short,
            loop_mode="open_loop",
        ),
        min_cycles=1.5,
    )
    assert res_short.status == "unidentifiable"
    assert "insufficient_cycles" in res_short.rejection_reasons

    y_overdamped = [20.0 * math.exp(-3.0 * t) for t in ts]
    src_od, cmap_od = _make_custom_decay_source(ts, y_overdamped, session_id="sess-overdamped")
    run_od = emberlab.create_run(src_od, name="reject-overdamped")
    res_od = run_od.estimate_damping(
        run_od.validate_io(
            run_od.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_od,
            loop_mode="open_loop",
        )
    )
    assert res_od.status == "unidentifiable"
    assert res_od.model is None


def test_estimate_damping_accepts_zero_constant_input_and_rejects_varying_forced_input() -> None:
    """S3：自由衰减期间实际输入恒定为 0 时允许辨识，若输入存在主动变化则作为受迫响应拒绝。"""
    ts = [round(idx * 0.01, 6) for idx in range(301)]
    y_vals = _analytical_free_decay(
        ts, amplitude=25.0, damping_ratio=0.08, natural_frequency_hz=2.0
    )

    def _run_with_input(u_vals: list[float], sid: str) -> emberlab.DampingEstimationResult:
        samples: list[emberlab.Sample] = []
        for t, u, y in zip(ts, u_vals, y_vals, strict=True):
            samples.append(emberlab.Sample(channel_id="u_torque", timestamp=t, value=u))
            samples.append(emberlab.Sample(channel_id="y_disp", timestamp=t, value=y))
        ds = emberlab.RecordedDataset(
            dataset_id=f"ds-{sid}",
            source_ref=f"memory://{sid}",
            session=emberlab.Session(
                session_id=sid,
                source_id=f"recording://{sid}",
                source_kind="recording",
                version="1",
                clock_source="device_monotonic",
                time_unit="s",
                status="closed",
            ),
            channels={
                "u_torque": emberlab.Channel(
                    channel_id="u_torque",
                    name="驱动力矩",
                    variable="ctrl.torque",
                    value_type="float64",
                    unit="N*m",
                    expected_interval=0.01,
                ),
                "y_disp": emberlab.Channel(
                    channel_id="y_disp",
                    name="位移",
                    variable="sensor.y_disp",
                    value_type="float64",
                    unit="mm",
                    expected_interval=0.01,
                ),
            },
            batches=(emberlab.Batch(batch_seq=1, session_id=sid, samples=tuple(samples)),),
        )
        cmap = emberlab.parse_channel_map(
            {
                "schema_version": 1,
                "channels": {
                    "u_torque": {
                        "variable": "ctrl.torque",
                        "unit": "N*m",
                        "confirmation_status": "confirmed",
                        "role": "plant_input",
                    },
                    "y_disp": {
                        "variable": "sensor.y_disp",
                        "unit": "mm",
                        "confirmation_status": "confirmed",
                        "role": "measured_output",
                    },
                },
            }
        )
        run = emberlab.create_run(emberlab.RecordingSource(ds), name=sid)
        io_res = run.validate_io(
            run.freeze_window(),
            input_channel="u_torque",
            output_channel="y_disp",
            channel_map=cmap,
            loop_mode="open_loop",
        )
        return run.estimate_damping(io_res)

    res_free = _run_with_input([0.0] * len(ts), "sess-free-zero-u")
    assert res_free.identifiable is True
    assert res_free.ready_for_tuning is False

    u_forced = [0.0 if t < 1.0 else 1.5 for t in ts]
    res_forced = _run_with_input(u_forced, "sess-forced-step-u")
    assert res_forced.status == "unidentifiable"
    assert res_forced.identifiable is False
    assert "non_constant_input_in_free_decay" in res_forced.rejection_reasons


def test_estimate_damping_rejects_pure_undamped_sinusoid() -> None:
    """S3 边界补充：零阻尼纯正弦波（σ=0）不属于衰减过程，必须拒绝估计。"""
    ts = [round(idx * 0.01, 6) for idx in range(301)]
    y_undamped = [20.0 * math.cos(2.0 * math.pi * 2.0 * t + 0.3) for t in ts]
    src, cmap = _make_custom_decay_source(ts, y_undamped, session_id="sess-undamped")
    run = emberlab.create_run(src, name="reject-undamped")
    res = run.estimate_damping(
        run.validate_io(
            run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
        )
    )
    assert res.status == "unidentifiable"
    assert res.identifiable is False
    assert "non_decaying_signal" in res.rejection_reasons


def test_estimate_damping_interval_sensitivity_on_stationary_and_custom_intervals() -> None:
    """S4：理想线性自由衰减在默认多子区间与自定义区间上保持低敏感性，并校验区间参数合法性。"""
    source, cmap = _make_spring_mass_decay_source(
        amplitude=40.0,
        damping_ratio=0.06,
        natural_frequency_hz=2.2,
        dt=0.01,
        duration=4.0,
        session_id="sess-stationary-sens",
    )
    run = emberlab.create_run(source, name="stationary-sensitivity")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res = run.estimate_damping(io_res)

    assert res.interval_sensitivity is not None
    sens = res.interval_sensitivity
    assert sens.status == "stable"
    assert len(sens.entries) == 4
    assert sens.identifiable_count == 4
    assert sens.distinct_identifiable_count == 4
    assert sens.sensitive is False
    assert sens.damping_ratio_relative_spread is not None
    assert sens.damping_ratio_relative_spread < 0.02
    assert sens.natural_frequency_relative_spread is not None
    assert sens.natural_frequency_relative_spread < 0.01
    assert sens.summary

    res_custom = run.estimate_damping(io_res, sensitivity_intervals=[(0.0, 2.5), (1.0, 3.8)])
    assert res_custom.interval_sensitivity is not None
    assert len(res_custom.interval_sensitivity.entries) == 2
    assert res_custom.interval_sensitivity.identifiable_count == 2

    with pytest.raises(ValueError, match="sensitivity_intervals"):
        run.estimate_damping(io_res, sensitivity_intervals=[(2.0, 1.0)])


def test_mechanical_teaching_rig_sample_shows_fit_residuals_and_interval_sensitivity() -> None:
    """S4：机械教学台自由衰减仿真录制样例展示拟合、残差、区间敏感性，且无约束时不推算阻尼系数。"""
    sample_path = emberlab.sample_mechanical_decay_recording_path()
    dataset = emberlab.load_recording(sample_path)
    source = emberlab.RecordingSource(dataset)
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "slider_disp_enc": {
                    "variable": "rig.slider_encoder_cnt",
                    "name": "机械教学台滑块位移",
                    "quantity": "displacement",
                    "unit": "mm",
                    "scale": 0.01,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "optical_encoder_100cnt_per_mm",
                }
            },
        },
        source_ref="memory://mech-rig-channels.toml",
    )

    run = emberlab.create_run(source, name="mech-rig-free-decay")
    io_full = run.validate_io(
        run.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"rig": "spring_mass_damper_teaching_bench", "release_mm": 35.0},
    )
    res_full = run.estimate_damping(io_full)

    assert res_full.status == "unvalidated"
    assert res_full.identifiable is True
    assert res_full.ready_for_tuning is False
    assert res_full.model is not None
    assert res_full.fit_metrics is not None
    assert res_full.residuals is not None
    assert res_full.physical_damping is None
    assert "missing_physical_constraints" in res_full.physical_damping_rejection_reasons
    assert res_full.model.natural_frequency > res_full.model.damped_frequency
    assert 0.03 < res_full.model.damping_ratio < 0.25
    assert 1.8 < res_full.model.natural_frequency < 2.5

    assert res_full.interval_sensitivity is not None
    assert res_full.interval_sensitivity.status == "sensitive"
    assert res_full.interval_sensitivity.identifiable_count >= 3
    assert res_full.interval_sensitivity.distinct_identifiable_count >= 3
    assert res_full.interval_sensitivity.sensitive is True
    assert res_full.interval_sensitivity.damping_ratio_relative_spread is not None
    assert res_full.interval_sensitivity.damping_ratio_relative_spread > 0.15
    assert any("区间敏感" in note for note in res_full.diagnostics)

    # 独立冻结早段与晚段窗口也可单独比较阻尼估计与残差。
    io_early = run.validate_io(
        run.freeze_window(start_time=0.0, end_time=2.2),
        output_channel="slider_disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    io_late = run.validate_io(
        run.freeze_window(start_time=1.0, end_time=3.5),
        output_channel="slider_disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    res_early = run.estimate_damping(io_early)
    res_late = run.estimate_damping(io_late)
    assert res_early.model is not None and res_late.model is not None
    assert res_late.model.damping_ratio > res_early.model.damping_ratio
    assert len(run.damping_estimations) == 3


def test_damping_estimation_result_is_deeply_immutable_and_strict_json_serializable() -> None:
    """S4：阻尼估计结果（成功、有约束、拒绝）深度只读且满足严格 JSON 导出。"""
    source, cmap = _make_spring_mass_decay_source(
        amplitude=30.0,
        damping_ratio=0.08,
        natural_frequency_hz=2.0,
        session_id="sess-json-audit",
    )
    run = emberlab.create_run(source, name="json-audit")
    io_ok = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"rig": "bench_a", "nested": {"trial": 1}},
    )
    constraints = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=0.4,
        inertia_unit="kg",
        calibrated=True,
        coordinate_calibrated=True,
        evidence="scale_cert_2026",
    )
    res_ok = run.estimate_damping(io_ok, physical_constraints=constraints)

    with pytest.raises(TypeError):
        res_ok.operating_condition["rig"] = "tampered"  # type: ignore[index]

    payload_ok = res_ok.to_dict()
    encoded_ok = json.dumps(payload_ok, ensure_ascii=False, allow_nan=False)
    assert '"damping_ratio"' in encoded_ok
    assert '"interval_sensitivity"' in encoded_ok
    assert '"physical_damping"' in encoded_ok

    payload_ok["operating_condition"]["rig"] = "mutated"  # type: ignore[index]
    assert res_ok.operating_condition["rig"] == "bench_a"

    # 拒绝结果同样满足严格 JSON 导出且保留完整溯源。
    io_bad = run.validate_io(
        run.freeze_window(),
        output_channel="disp_enc",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    res_bad = run.estimate_damping(io_bad)
    encoded_bad = json.dumps(res_bad.to_dict(), ensure_ascii=False, allow_nan=False)
    assert '"unidentifiable"' in encoded_bad


def test_long_recording_fast_decay_remains_accurate_across_durations() -> None:
    """P1-1 回归：同一快衰减信号在 2s、5s、10s 不同记录长度下均精确恢复衰减率与物理阻尼系数。"""
    constraints = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=1.0,
        inertia_unit="kg",
        calibrated=True,
        coordinate_calibrated=True,
        evidence="scale_1kg",
    )
    true_sigma = 8.0
    true_fd = 10.0
    true_wd = 2.0 * math.pi * true_fd
    true_wn = math.hypot(true_wd, true_sigma)
    true_zeta = true_sigma / true_wn

    for seconds in (2, 5, 10):
        ts = [round(idx * 0.01, 6) for idx in range(seconds * 100 + 1)]
        y_vals = [math.exp(-true_sigma * t) * math.cos(true_wd * t) for t in ts]
        src, cmap = _make_custom_decay_source(
            ts, y_vals, output_unit="m", session_id=f"sess-fast-{seconds}s", expected_interval=0.01
        )
        run = emberlab.create_run(src, name=f"fast-decay-{seconds}s")
        io_res = run.validate_io(
            run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
        )
        res = run.estimate_damping(io_res, physical_constraints=constraints)

        assert res.identifiable is True
        assert res.model is not None
        assert res.physical_damping is not None
        assert res.model.decay_rate == pytest.approx(true_sigma, rel=1e-3)
        assert res.model.damping_ratio == pytest.approx(true_zeta, abs=1e-4)
        assert res.model.damped_frequency == pytest.approx(true_fd, rel=1e-3)
        assert res.physical_damping.damping_coefficient == pytest.approx(16.0, rel=1e-3)


def test_rejects_pure_noise_weak_signal_impulse_and_ramp_without_physical_damping() -> None:
    """P1-2 回归：纯高斯白噪声、强噪声弱振荡、单点冲击与线性斜坡均判不可辨识且不输出阻尼系数。"""
    ts = [round(idx * 0.01, 6) for idx in range(301)]
    constraints = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=1.0,
        inertia_unit="kg",
        calibrated=True,
        coordinate_calibrated=True,
        evidence="scale_1kg",
    )

    def _run_case(y_vals: list[float], tag: str) -> emberlab.DampingEstimationResult:
        src, cmap = _make_custom_decay_source(
            ts, y_vals, output_unit="m", session_id=f"sess-{tag}", expected_interval=0.01
        )
        run = emberlab.create_run(src, name=tag)
        io_res = run.validate_io(
            run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
        )
        return run.estimate_damping(io_res, physical_constraints=constraints)

    for seed in range(5):
        rng = np.random.default_rng(seed)
        res_noise = _run_case(rng.normal(size=len(ts)).tolist(), f"white-noise-{seed}")
        assert res_noise.status == "unidentifiable"
        assert res_noise.identifiable is False
        assert res_noise.model is None
        assert res_noise.physical_damping is None

    rng_weak = np.random.default_rng(42)
    y_weak = [
        float(0.5 * math.exp(-0.8 * t) * math.cos(4.0 * math.pi * t) + err)
        for t, err in zip(ts, rng_weak.normal(0.0, 2.0, size=len(ts)), strict=True)
    ]
    res_weak = _run_case(y_weak, "weak-osc")
    assert res_weak.identifiable is False
    assert res_weak.physical_damping is None

    y_impulse = [10.0] + [0.0] * (len(ts) - 1)
    res_imp = _run_case(y_impulse, "impulse")
    assert res_imp.identifiable is False
    assert res_imp.physical_damping is None

    res_ramp = _run_case(list(ts), "ramp")
    assert res_ramp.identifiable is False
    assert res_ramp.physical_damping is None


def test_forced_input_rejection_is_unit_invariant_and_supports_explicit_tolerance() -> None:
    """P2-1 回归：受迫输入判定与单位无关（N*m 与 nN*m 一致），支持显式容差。"""
    ts = [round(idx * 0.01, 6) for idx in range(251)]
    y_vals = _analytical_free_decay(
        ts, amplitude=20.0, damping_ratio=0.08, natural_frequency_hz=2.0
    )

    def _run_step_input(
        unit: str,
        amp: float,
        max_var: float | None = None,
    ) -> emberlab.DampingEstimationResult:
        u_vals = [0.0 if t < 1.0 else amp for t in ts]
        samples = [
            item
            for t, u, y in zip(ts, u_vals, y_vals, strict=True)
            for item in (
                emberlab.Sample(channel_id="u_in", timestamp=t, value=u),
                emberlab.Sample(channel_id="y_disp", timestamp=t, value=y),
            )
        ]
        sid = f"sess-u-{unit.replace('*', '_')}"
        ds = emberlab.RecordedDataset(
            dataset_id=f"ds-{sid}",
            source_ref=f"memory://{sid}",
            session=emberlab.Session(
                session_id=sid,
                source_id=f"recording://{sid}",
                source_kind="recording",
                version="1",
                clock_source="device_monotonic",
                time_unit="s",
                status="closed",
            ),
            channels={
                "u_in": emberlab.Channel(
                    channel_id="u_in",
                    name="输入",
                    variable="ctrl.u",
                    value_type="float64",
                    unit=unit,
                    expected_interval=0.01,
                ),
                "y_disp": emberlab.Channel(
                    channel_id="y_disp",
                    name="位移",
                    variable="sensor.y_disp",
                    value_type="float64",
                    unit="mm",
                    expected_interval=0.01,
                ),
            },
            batches=(emberlab.Batch(batch_seq=1, session_id=sid, samples=tuple(samples)),),
        )
        cmap = emberlab.parse_channel_map(
            {
                "schema_version": 1,
                "channels": {
                    "u_in": {
                        "variable": "ctrl.u",
                        "unit": unit,
                        "confirmation_status": "confirmed",
                        "role": "plant_input",
                    },
                    "y_disp": {
                        "variable": "sensor.y_disp",
                        "unit": "mm",
                        "confirmation_status": "confirmed",
                        "role": "measured_output",
                    },
                },
            }
        )
        run = emberlab.create_run(emberlab.RecordingSource(ds), name=sid)
        io_res = run.validate_io(
            run.freeze_window(),
            input_channel="u_in",
            output_channel="y_disp",
            channel_map=cmap,
            loop_mode="open_loop",
        )
        return run.estimate_damping(io_res, max_input_variation=max_var)

    res_nm = _run_step_input("N*m", 5e-10)
    res_nnm = _run_step_input("nN*m", 0.5)
    assert res_nm.identifiable is False
    assert res_nnm.identifiable is False
    assert "non_constant_input_in_free_decay" in res_nm.rejection_reasons
    assert "non_constant_input_in_free_decay" in res_nnm.rejection_reasons

    res_allowed = _run_step_input("N*m", 5e-10, max_var=1e-9)
    assert res_allowed.identifiable is True
    assert res_allowed.config.effective_max_input_variation == pytest.approx(1e-9)


def test_interval_sensitivity_deduplicates_identical_sample_subsets_and_validates_none() -> None:
    """P2-2 & P3-1 回归：选中相同样本的子区间去重并判 insufficient，非法 None 区间抛 ValueError。"""
    source, cmap = _make_spring_mass_decay_source(
        amplitude=30.0, damping_ratio=0.08, natural_frequency_hz=2.0, session_id="sess-dup-int"
    )
    run = emberlab.create_run(source, name="dup-intervals")
    io_res = run.validate_io(
        run.freeze_window(), output_channel="disp_enc", channel_map=cmap, loop_mode="open_loop"
    )

    for intervals in ([(0.0, 2.0), (0.0, 2.0)], [(-1.0, 2.0), (0.0, 2.001)]):
        res = run.estimate_damping(io_res, sensitivity_intervals=intervals)
        assert res.interval_sensitivity is not None
        sens = res.interval_sensitivity
        assert sens.status == "insufficient"
        assert sens.sensitive is False
        assert sens.distinct_identifiable_count == 1
        assert sens.damping_ratio_relative_spread is None
        assert sens.entries[1].duplicate_of == "interval_1"

    with pytest.raises(ValueError, match="sensitivity_intervals"):
        run.estimate_damping(io_res, sensitivity_intervals=[(None, 2.0)])  # type: ignore[list-item]


def test_physical_damping_overflow_underflow_and_predict_overflow_guards() -> None:
    """P2-3 & P2-4 回归：物理系数溢出/下溢仅拒物理系数；predict 溢出抛 ValueError。"""
    ts_base = [round(idx * 0.01, 6) for idx in range(251)]
    y_vals = _analytical_free_decay(
        ts_base, amplitude=20.0, damping_ratio=0.08, natural_frequency_hz=2.0
    )
    constraints_ok = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=1.0,
        inertia_unit="kg",
        calibrated=True,
        coordinate_calibrated=True,
        evidence="scale",
    )

    # 极小时间尺度导致 ω_n² 溢出：保留无量纲结果，单独拒绝物理阻尼系数。
    ts_tiny = [t * 1e-160 for t in ts_base]
    src_tiny, cmap_tiny = _make_custom_decay_source(
        ts_tiny, y_vals, output_unit="m", session_id="sess-tiny-t"
    )
    run_tiny = emberlab.create_run(src_tiny, name="tiny-time")
    res_tiny = run_tiny.estimate_damping(
        run_tiny.validate_io(
            run_tiny.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_tiny,
            loop_mode="open_loop",
        ),
        physical_constraints=constraints_ok,
    )
    assert res_tiny.identifiable is True
    assert res_tiny.model is not None
    assert res_tiny.physical_damping is None
    assert "numeric_overflow" in res_tiny.physical_damping_rejection_reasons
    json.dumps(res_tiny.to_dict(), allow_nan=False)

    # 质量 5e-324 g 换算 kg 下溢为 0：拒绝物理系数而不输出 0。
    src_uf, cmap_uf = _make_custom_decay_source(
        ts_base, y_vals, output_unit="m", session_id="sess-underflow-m"
    )
    run_uf = emberlab.create_run(src_uf, name="underflow-mass")
    res_uf = run_uf.estimate_damping(
        run_uf.validate_io(
            run_uf.freeze_window(),
            output_channel="y_disp",
            channel_map=cmap_uf,
            loop_mode="open_loop",
        ),
        physical_constraints=emberlab.PhysicalConstraints(
            coordinate_kind="translational",
            inertia_value=5e-324,
            inertia_unit="g",
            calibrated=True,
            coordinate_calibrated=True,
            evidence="tiny_mass",
        ),
    )
    assert res_uf.identifiable is True
    assert res_uf.model is not None
    assert res_uf.physical_damping is None
    assert "numeric_underflow" in res_uf.physical_damping_rejection_reasons

    # 极大负时间偏移预测触发指数溢出时抛出 ValueError，且不产生 inf 或 RuntimeWarning。
    with pytest.raises(ValueError, match="溢出"):
        res_uf.model.predict([-1000.0, 0.0])


def test_interval_sensitivity_is_invariant_to_unix_time_origin_and_excludes_out_of_range() -> None:
    """第二轮 P1 回归：Unix 时间原点平移不改变区间归属，完全越界子区间采样数为 0。"""
    dt = 2.0**-16
    rel_ts = [idx * dt for idx in range(301)]
    span = rel_ts[-1]
    y_vals = _analytical_free_decay(
        rel_ts,
        amplitude=10.0,
        damping_ratio=0.06,
        natural_frequency_hz=2000.0,
    )

    counts_by_origin: dict[float, tuple[int, int, str]] = {}
    for origin in (0.0, 1_700_000_000.0):
        ts = [origin + t for t in rel_ts]
        src, cmap = _make_custom_decay_source(
            ts, y_vals, output_unit="m", session_id=f"sess-origin-{int(origin)}"
        )
        run = emberlab.create_run(src, name=f"origin-{int(origin)}")
        io_res = run.validate_io(
            run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
        )
        # 第一个区间完全早于记录起点，第二个区间位于记录内。
        intervals = [
            (origin - 0.5 * span, origin - 0.1 * span),
            (origin + 0.1 * span, origin + 0.8 * span),
        ]
        res = run.estimate_damping(io_res, sensitivity_intervals=intervals)
        assert res.interval_sensitivity is not None
        sens = res.interval_sensitivity
        counts_by_origin[origin] = (
            sens.entries[0].sample_count,
            sens.entries[1].sample_count,
            sens.status,
        )

    assert counts_by_origin[0.0][0] == 0
    assert counts_by_origin[1_700_000_000.0] == counts_by_origin[0.0]
    assert counts_by_origin[1_700_000_000.0][2] == "insufficient"


def test_long_high_frequency_fast_decay_recovers_beyond_250_cycles() -> None:
    """第二轮 P2 回归：100 Hz 采样下 30 Hz 快衰减在 5s/10s/12s（>250 周期）均准确恢复。"""
    true_sigma = 8.0
    true_fd = 30.0
    true_wd = 2.0 * math.pi * true_fd
    true_zeta = true_sigma / math.hypot(true_wd, true_sigma)

    for seconds in (5, 10, 12):
        ts = [round(idx * 0.01, 6) for idx in range(seconds * 100 + 1)]
        y_vals = [math.exp(-true_sigma * t) * math.cos(true_wd * t) for t in ts]
        src, cmap = _make_custom_decay_source(
            ts, y_vals, output_unit="m", session_id=f"sess-30hz-{seconds}s", expected_interval=0.01
        )
        run = emberlab.create_run(src, name=f"hf-decay-{seconds}s")
        io_res = run.validate_io(
            run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
        )
        res = run.estimate_damping(io_res)

        assert res.identifiable is True
        assert res.model is not None
        assert res.model.decay_rate == pytest.approx(true_sigma, rel=1e-3)
        assert res.model.damped_frequency == pytest.approx(true_fd, rel=1e-3)
        assert res.model.damping_ratio == pytest.approx(true_zeta, abs=1e-4)


def test_noisy_undamped_sinusoid_reports_zero_damping_diagnostic_when_accepted() -> None:
    """第二轮建议回归：含噪零阻尼正弦波若拟合出微弱正阻尼，必须明确提示置信区间含零。"""
    ts = [round(idx * 0.01, 6) for idx in range(301)]
    rng = np.random.default_rng(2)
    y_vals = (
        np.cos(4.0 * math.pi * np.asarray(ts)) + rng.normal(0.0, 0.02, size=len(ts))
    ).tolist()
    src, cmap = _make_custom_decay_source(
        ts, y_vals, output_unit="m", session_id="sess-noisy-undamped", expected_interval=0.01
    )
    run = emberlab.create_run(src, name="noisy-undamped")
    io_res = run.validate_io(
        run.freeze_window(), output_channel="y_disp", channel_map=cmap, loop_mode="open_loop"
    )
    res = run.estimate_damping(io_res)
    if res.identifiable:
        assert res.uncertainty is not None
        assert res.uncertainty.damping_ratio_ci_95[0] == 0.0
        assert any("零阻尼" in note for note in res.diagnostics)
