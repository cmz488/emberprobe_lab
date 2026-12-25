"""自动 PID 候选搜索、同条件对照、约束淘汰与离线复算公开接口测试（Issue #9 / v0.1 T08）。"""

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
        firmware="stm32f4-pid-tuning-fixture@0.1.0",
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
    tag: str = "t08",
) -> tuple[emberlab.Run, emberlab.FirstOrderIdentificationResult, emberlab.ModelValidationResult]:
    """按完整 T03->T04->T06 链路构造通过留出验证的一阶对象模型。"""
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
        source=f"preregistered://t08-fixture/{tag}",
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


def _offline_compute_settling(
    t_post: list[float],
    y_post: list[float],
    r_target: float,
    step_amp: float,
    eval_cfg: dict[str, object],
) -> tuple[bool, float | None]:
    """按离线 JSON 配置独立核算是否稳定入带与调节时间。"""
    band_abs = eval_cfg["settling_band_absolute"]
    band_frac = float(eval_cfg["settling_band_fraction"])
    min_hold = int(eval_cfg["min_settling_hold_samples"])
    if band_abs is None and step_amp == 0.0:
        return (False, None)
    half_band = float(band_abs) if band_abs is not None else band_frac * step_amp
    in_band = [abs(val - r_target) <= half_band for val in y_post]
    if not in_band[-1]:
        return (False, None)
    last_out = max((idx for idx, flag in enumerate(in_band) if not flag), default=-1)
    settle_rel = last_out + 1
    if len(y_post) - settle_rel < min_hold:
        return (False, None)
    return (True, t_post[settle_rel] - t_post[0])


def _offline_recompute_metrics_from_dict(sim_dict: dict[str, object]) -> dict[str, object]:
    """仅依赖导出 JSON 字典中的轨迹与评价配置，独立纯 Python 复算五项闭环指标。"""
    ts = [float(v) for v in sim_dict["timestamps"]]  # type: ignore[union-attr]
    r_seq = [float(v) for v in sim_dict["setpoint"]]  # type: ignore[union-attr]
    y_seq = [float(v) for v in sim_dict["predicted_output"]]  # type: ignore[union-attr]
    u_app = [float(v) for v in sim_dict["control_output"]]  # type: ignore[union-attr]
    u_cmd = [float(v) for v in sim_dict["command_output"]]  # type: ignore[union-attr]
    step_idx = int(sim_dict["step_index"])  # type: ignore[arg-type]
    eval_cfg = sim_dict["evaluation_config"]
    assert isinstance(eval_cfg, dict)

    t_post = ts[step_idx:]
    r_post = r_seq[step_idx:]
    y_post = y_seq[step_idx:]
    r_target = r_post[0]
    delta_r = r_target - y_post[0]
    step_amp = abs(delta_r)

    if step_amp > 0.0:
        sign_step = 1.0 if delta_r > 0.0 else -1.0
        overshoot_abs = max(0.0, max(sign_step * (val - r_target) for val in y_post))
        overshoot_pct: float | None = 100.0 * overshoot_abs / step_amp
    else:
        overshoot_abs = 0.0
        overshoot_pct = None

    settled, settling_time = _offline_compute_settling(t_post, y_post, r_target, step_amp, eval_cfg)
    n_post = len(y_post)
    ss_samples = eval_cfg["steady_state_window_samples"]
    if ss_samples is not None:
        ss_count = int(ss_samples)
    else:
        ss_count = max(1, math.ceil(float(eval_cfg["steady_state_window_fraction"]) * n_post))
    ss_err = sum(r_target - val for val in y_post[-ss_count:]) / ss_count

    iae = 0.0
    iae_method = str(eval_cfg["iae_method"])
    for idx in range(n_post - 1):
        dt = t_post[idx + 1] - t_post[idx]
        e0 = abs(r_post[idx] - y_post[idx])
        e1 = abs(r_post[idx + 1] - y_post[idx + 1])
        iae += 0.5 * (e0 + e1) * dt if iae_method == "trapezoidal" else e0 * dt

    sat_flags = sim_dict["saturated"]
    assert isinstance(sat_flags, list)
    sat_fraction = sum(1 for flag in sat_flags if flag) / len(sat_flags)

    return {
        "overshoot_percent": overshoot_pct,
        "overshoot_absolute": overshoot_abs,
        "settled": settled,
        "settling_time": settling_time,
        "abs_steady_state_error": abs(ss_err),
        "iae": iae,
        "peak_applied_control": max(abs(v) for v in u_app[step_idx:]),
        "peak_command_control": max(abs(v) for v in u_cmd[step_idx:]),
        "saturation_fraction": sat_fraction,
    }


def _run_thermal_builtin_tuning(
    *,
    seed: int,
    budget: int = 10,
    strategy: emberlab.SearchStrategy = "latin_hypercube_local_refine",
) -> emberlab.PIDTuningResult:
    """在内置热过程教学录制样例上端到端运行 T03->T04->T06->T08。"""
    cmap = emberlab.parse_channel_map(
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
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="thermal-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    identified = fit_run.identify_first_order(fit_io)
    assert identified.identifiable is True

    val_ds = emberlab.load_recording(emberlab.sample_thermal_step_holdout_recording_path())
    val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name="thermal-val")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    validation = val_run.validate_model(
        identified,
        val_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.6,
            max_abs_bias=0.25,
            unit="degC",
            source="preregistered://thermal-t08",
            min_r2=0.95,
        ),
    )
    assert validation.status == "validated"
    assert validation.model is not None

    baseline_ctrl = emberlab.PIDControllerDefinition(
        kp=0.5,
        ki=0.05,
        kd=0.0,
        sample_time=0.2,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
        limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit="%"),
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=50.0,
        duration=40.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )
    bounds = emberlab.PIDSearchBounds(
        kp_bounds=(0.2, 8.0),
        ki_bounds=(0.02, 2.0),
        kd_bounds=(0.0, 0.5),
    )
    constraints = emberlab.PIDHardConstraints(
        require_settled=True,
        max_overshoot_percent=15.0,
        max_abs_steady_state_error=0.5,
    )
    objectives = emberlab.PIDObjectiveConfig(
        priorities=("iae", "overshoot_percent", "settling_time"),
    )
    search_cfg = emberlab.PIDSearchConfig(
        budget=budget,
        seed=seed,
        strategy=strategy,
    )
    return val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=objectives,
        search_config=search_cfg,
    )


def test_bounded_auto_tuning_generates_distinct_candidates_and_matches_offline_recomputation() -> (
    None
):
    """A13 核心链路：自动生成多组有界不同候选、同条件仿真对照基线并独立离线复算指标与排序。"""
    val_run, identified, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="core"
    )
    assert validation.model is not None

    baseline_ctrl = emberlab.PIDControllerDefinition(
        kp=0.4,
        ki=0.1,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
        integrator_method="backward_euler",
        derivative_source="measurement",
        derivative_filter_tau=0.05,
        limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit="%"),
        anti_windup="conditional_integration",
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=25.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )
    bounds = emberlab.PIDSearchBounds(
        kp_bounds=(0.2, 6.0),
        ki_bounds=(0.05, 4.0),
        kd_bounds=(0.0, 0.3),
        kp_unit="%/degC",
        ki_unit="%/(degC*s)",
        kd_unit="(%*s)/degC",
    )
    constraints = emberlab.PIDHardConstraints(
        require_settled=True,
        max_overshoot_percent=10.0,
        max_settling_time=12.0,
        max_abs_steady_state_error=0.2,
        output_unit="degC",
        control_unit="%",
        time_unit="s",
    )
    objectives = emberlab.PIDObjectiveConfig(
        mode="lexicographic",
        priorities=("iae", "overshoot_percent", "settling_time"),
    )
    search_cfg = emberlab.PIDSearchConfig(
        budget=16,
        seed=2026,
        strategy="latin_hypercube_local_refine",
    )

    result = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=objectives,
        search_config=search_cfg,
    )

    assert result.status == "completed"
    assert result.recommendation_status == "recommended"
    assert result.recommended_candidate_id is not None
    assert result.best_feasible_candidate_id == result.recommended_candidate_id
    assert result.no_recommendation_reason is None
    assert result.evidence_level == "control_simulation"
    assert result.hardware_written is False
    assert result.model_validation_id == validation.validation_id
    assert result.identification_id == identified.identification_id
    assert result.same_conditions_verified is True
    assert result.evaluated_candidate_count == 16
    assert result.distinct_candidate_count == 16
    assert result.distinct_candidate_count >= 2
    assert result.feasible_candidate_count >= 1
    assert result.feasible_candidate_count + result.eliminated_candidate_count == 16
    assert result in val_run.pid_tunings

    # 搜索空间、目标优先级、预算、算法版本与种子完整记录
    assert result.search_bounds == bounds
    assert result.hard_constraints == constraints
    assert result.objective_config == objectives
    assert result.search_config == search_cfg
    assert result.algorithm_version != ""

    # 校验全部候选均严格落在边界内、彼此不同且不同于基线，且不写硬件
    assert result.baseline is not None
    assert result.baseline.is_baseline is True
    assert result.baseline.simulation.hardware_written is False
    assert result.baseline.simulation.evidence_level == "control_simulation"

    seen_params: set[tuple[float, float, float]] = set()
    base_params = (baseline_ctrl.kp, baseline_ctrl.ki, baseline_ctrl.kd)
    for cand in result.candidates:
        c = cand.controller
        assert bounds.kp_bounds[0] <= c.kp <= bounds.kp_bounds[1]
        assert bounds.ki_bounds[0] <= c.ki <= bounds.ki_bounds[1]
        assert bounds.kd_bounds[0] <= c.kd <= bounds.kd_bounds[1]
        assert c.kp_unit == "%/degC"
        assert c.ki_unit == "%/(degC*s)"
        assert c.kd_unit == "(%*s)/degC"
        assert c.sample_time == baseline_ctrl.sample_time
        assert c.direction == baseline_ctrl.direction
        assert c.integrator_method == baseline_ctrl.integrator_method
        assert c.derivative_source == baseline_ctrl.derivative_source
        assert c.derivative_filter_tau == baseline_ctrl.derivative_filter_tau
        assert c.limits == baseline_ctrl.limits
        assert c.anti_windup == baseline_ctrl.anti_windup
        assert cand.simulation.hardware_written is False
        assert cand.simulation.evidence_level == "control_simulation"
        params = (c.kp, c.ki, c.kd)
        assert params != base_params
        assert params not in seen_params
        seen_params.add(params)

    # 逐一与 T07 simulate_pid_baseline 核对同条件仿真完全一致
    recommended = result.recommended_candidate
    assert recommended is not None
    assert recommended.rank == 1
    assert recommended.beats_baseline is True
    assert recommended.feasible is True
    direct_sim = val_run.simulate_pid_baseline(
        validation,
        controller=recommended.controller,
        scenario=scenario,
        initial_state=init_state,
    )
    assert direct_sim.predicted_output is not None
    assert recommended.simulation.predicted_output is not None
    assert np.array_equal(direct_sim.predicted_output, recommended.simulation.predicted_output)
    assert direct_sim.metrics == recommended.simulation.metrics

    # 严格 JSON 导出与仅基于 JSON 轨迹的纯 Python 离线指标及排序复算
    exported = result.to_dict()
    encoded = json.dumps(exported, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["hardware_written"] is False
    assert decoded["evidence_level"] == "control_simulation"
    assert decoded["search_config"]["seed"] == 2026
    assert decoded["search_config"]["budget"] == 16

    offline_feasible: list[tuple[tuple[float, ...], str]] = []
    for cand_dict in decoded["candidates"]:
        sim_dict = cand_dict["simulation"]
        if sim_dict["status"] != "completed":
            assert cand_dict["feasible"] is False
            assert cand_dict["rank"] is None
            continue
        recomp = _offline_recompute_metrics_from_dict(sim_dict)
        stored_m = sim_dict["metrics"]
        assert stored_m["iae"] == pytest.approx(recomp["iae"], abs=1e-10)
        assert stored_m["overshoot_percent"] == pytest.approx(
            recomp["overshoot_percent"], abs=1e-10
        )
        assert stored_m["settled"] is recomp["settled"]
        if recomp["settling_time"] is None:
            assert stored_m["settling_time"] is None
        else:
            assert stored_m["settling_time"] == pytest.approx(recomp["settling_time"], abs=1e-12)
        assert stored_m["abs_steady_state_error"] == pytest.approx(
            recomp["abs_steady_state_error"], abs=1e-10
        )
        assert stored_m["peak_applied_control"] == pytest.approx(
            recomp["peak_applied_control"], abs=1e-10
        )

        is_ok = (
            bool(recomp["settled"])
            and float(recomp["overshoot_percent"]) <= 10.0
            and float(recomp["settling_time"]) <= 12.0
            and float(recomp["abs_steady_state_error"]) <= 0.2
        )
        assert cand_dict["feasible"] is is_ok
        if is_ok:
            key = (
                float(recomp["iae"]),
                float(recomp["overshoot_percent"]),
                float(recomp["settling_time"]),
                float(cand_dict["parameters"]["kp"]),
                float(cand_dict["parameters"]["ki"]),
                float(cand_dict["parameters"]["kd"]),
            )
            offline_feasible.append((key, str(cand_dict["candidate_id"])))
        else:
            assert cand_dict["rank"] is None
            assert len(cand_dict["constraint_violations"]) >= 1
            assert len(cand_dict["elimination_reasons"]) >= 1

    offline_feasible.sort(key=lambda item: item[0])
    expected_order = [cid for _, cid in offline_feasible]
    actual_order = [c.candidate_id for c in result.feasible_candidates]
    assert actual_order == expected_order
    assert decoded["recommended_candidate_id"] == expected_order[0]

    # 公开离线复算方法与独立 rank_pid_candidates 结果完全一致
    recomputed = result.recompute_comparison()
    assert recomputed.recommendation_status == result.recommendation_status
    assert recomputed.recommended_candidate_id == result.recommended_candidate_id
    assert [c.candidate_id for c in recomputed.candidates] == [
        c.candidate_id for c in result.candidates
    ]
    assert [c.rank for c in recomputed.candidates] == [c.rank for c in result.candidates]


def test_reproducibility_cross_run_replay_and_seed_variation() -> None:
    """跨 Run 重放同种子完全复现参数、指标与排序；变更种子产生不同候选；budget=2 亦有效。"""
    run_a = _run_thermal_builtin_tuning(seed=1337, budget=10)
    run_b = _run_thermal_builtin_tuning(seed=1337, budget=10)
    run_c = _run_thermal_builtin_tuning(seed=2027, budget=10)

    assert run_a.status == "completed"
    assert run_b.status == "completed"
    assert run_a.recommendation_status == run_b.recommendation_status
    assert run_a.recommended_candidate_id == run_b.recommended_candidate_id

    params_a = [(c.controller.kp, c.controller.ki, c.controller.kd) for c in run_a.candidates]
    params_b = [(c.controller.kp, c.controller.ki, c.controller.kd) for c in run_b.candidates]
    params_c = [(c.controller.kp, c.controller.ki, c.controller.kd) for c in run_c.candidates]
    assert params_a == params_b
    assert set(params_a) != set(params_c)

    for ca, cb in zip(run_a.candidates, run_b.candidates, strict=True):
        assert ca.candidate_id == cb.candidate_id
        assert ca.rank == cb.rank
        assert ca.feasible == cb.feasible
        assert ca.simulation.metrics == cb.simulation.metrics
        assert ca.constraint_violations == cb.constraint_violations

    # 最小预算 budget=2 与纯随机策略均满足 >=2 组不同候选及种子可复现/敏感
    min_a = _run_thermal_builtin_tuning(seed=7, budget=2, strategy="random_bounded")
    min_b = _run_thermal_builtin_tuning(seed=7, budget=2, strategy="random_bounded")
    min_c = _run_thermal_builtin_tuning(seed=8, budget=2, strategy="random_bounded")
    assert min_a.distinct_candidate_count == 2
    assert [(c.controller.kp, c.controller.ki, c.controller.kd) for c in min_a.candidates] == [
        (c.controller.kp, c.controller.ki, c.controller.kd) for c in min_b.candidates
    ]
    assert {(c.controller.kp, c.controller.ki, c.controller.kd) for c in min_a.candidates} != {
        (c.controller.kp, c.controller.ki, c.controller.kd) for c in min_c.candidates
    }


def test_objective_priority_switching_weighted_sum_and_conflicting_objectives() -> None:
    """切换目标优先级与加权和模式可解释地改变排序，目标冲突时不强行推荐。"""
    val_run, _, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="obj-tradeoff"
    )
    assert validation.model is not None

    baseline_ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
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
        setpoint_target=55.0,
        duration=20.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )
    # 含快而高超调（高 Ki）与慢而低超调（低 Ki）的候选区
    bounds = emberlab.PIDSearchBounds(
        kp_bounds=(0.6, 5.0),
        ki_bounds=(0.3, 6.0),
        kd_bounds=(0.0, 0.0),
    )
    constraints = emberlab.PIDHardConstraints(
        require_settled=True,
        max_overshoot_percent=40.0,
    )
    search_cfg = emberlab.PIDSearchConfig(budget=14, seed=99, strategy="random_bounded")

    fast_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=emberlab.PIDObjectiveConfig(
            mode="lexicographic",
            priorities=("settling_time", "iae", "overshoot_percent"),
        ),
        search_config=search_cfg,
    )
    gentle_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=emberlab.PIDObjectiveConfig(
            mode="lexicographic",
            priorities=("overshoot_percent", "peak_applied_control", "settling_time"),
        ),
        search_config=search_cfg,
    )

    assert fast_res.best_feasible_candidate is not None
    assert gentle_res.best_feasible_candidate is not None
    fast_m = fast_res.best_feasible_candidate.simulation.metrics
    gentle_m = gentle_res.best_feasible_candidate.simulation.metrics
    assert fast_m is not None and gentle_m is not None
    assert fast_m.settling_time is not None and gentle_m.settling_time is not None
    assert fast_m.overshoot_percent is not None and gentle_m.overshoot_percent is not None
    assert fast_m.settling_time <= gentle_m.settling_time
    assert gentle_m.overshoot_percent <= fast_m.overshoot_percent

    # weighted_sum 模式独立核验显式标定尺度与加权分值公式
    weighted_obj = emberlab.PIDObjectiveConfig(
        mode="weighted_sum",
        priorities=(
            emberlab.ObjectivePriority(metric="iae", weight=0.6, scale=100.0),
            emberlab.ObjectivePriority(metric="overshoot_percent", weight=0.4, scale=20.0),
        ),
    )
    weighted_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=weighted_obj,
        search_config=search_cfg,
    )
    assert weighted_res.resolved_objective_scales["iae"] == pytest.approx(100.0)
    assert weighted_res.resolved_objective_scales["overshoot_percent"] == pytest.approx(20.0)
    prev_score = -math.inf
    for cand in weighted_res.feasible_candidates:
        assert cand.simulation.metrics is not None
        assert cand.simulation.metrics.overshoot_percent is not None
        expected_score = (
            0.6 * (cand.simulation.metrics.iae / 100.0)
            + 0.4 * (cand.simulation.metrics.overshoot_percent / 20.0)
        )
        assert cand.objective_score == pytest.approx(expected_score, abs=1e-12)
        assert cand.objective_score >= prev_score - 1e-12
        prev_score = cand.objective_score

    # 目标冲突：基线 0 超调，搜索区域全是强积分（必产生超调），超调为首要目标时绝不强行推荐
    conflict_bounds = emberlab.PIDSearchBounds(
        kp_bounds=(1.2, 3.0),
        ki_bounds=(2.5, 5.0),
        kd_bounds=(0.0, 0.0),
    )
    conflict_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=conflict_bounds,
        hard_constraints=constraints,
        objectives=emberlab.PIDObjectiveConfig(
            mode="lexicographic",
            priorities=("overshoot_percent", "iae"),
        ),
        search_config=emberlab.PIDSearchConfig(budget=8, seed=11, strategy="random_bounded"),
    )
    assert conflict_res.baseline is not None
    assert conflict_res.baseline.simulation.metrics is not None
    assert conflict_res.baseline.simulation.metrics.overshoot_percent == pytest.approx(
        0.0, abs=1e-12
    )
    assert conflict_res.feasible_candidate_count >= 1
    assert conflict_res.recommendation_status == "no_improvement"
    assert conflict_res.recommended_candidate_id is None
    assert conflict_res.no_recommendation_reason is not None


def test_no_feasible_candidate_cases_never_force_recommendation() -> None:
    """覆盖严苛约束无可行解、全不稳定区、全未稳定区与零阶跃场景，均不强行推荐且不写硬件。"""
    val_run, _, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="infeasible"
    )
    assert validation.model is not None

    baseline_ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
        ki=0.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
        limits=emberlab.PIDLimits(u_min=0.0, u_max=60.0, unit="%"),
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=15.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )

    # 1) 不可能满足的硬约束（max_settling_time=0.05s 且禁止饱和）
    impossible_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.5, 4.0), ki_bounds=(0.2, 2.0)),
        hard_constraints=emberlab.PIDHardConstraints(
            require_settled=True,
            max_settling_time=0.05,
            max_peak_applied_control=15.0,
        ),
        search_config=emberlab.PIDSearchConfig(budget=6, seed=1),
    )
    assert impossible_res.status == "completed"
    assert impossible_res.recommendation_status == "no_feasible_candidate"
    assert impossible_res.recommended_candidate_id is None
    assert impossible_res.best_feasible_candidate_id is None
    assert impossible_res.feasible_candidate_count == 0
    assert impossible_res.eliminated_candidate_count == 6
    assert impossible_res.hardware_written is False
    assert impossible_res.no_recommendation_reason is not None
    for cand in impossible_res.candidates:
        assert cand.feasible is False
        assert cand.rank is None
        assert len(cand.constraint_violations) >= 1
        assert len(cand.elimination_reasons) >= 1
    json.dumps(impossible_res.to_dict(), allow_nan=False)

    # 2) 全区间闭环发散/溢出（无饱和限幅 + 极大增益）
    unbounded_ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
        ki=0.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    unstable_res = val_run.tune_pid(
        validation,
        baseline_controller=unbounded_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(80.0, 200.0), ki_bounds=(10.0, 40.0)),
        hard_constraints=emberlab.PIDHardConstraints(require_settled=False),
        search_config=emberlab.PIDSearchConfig(budget=5, seed=3, strategy="random_bounded"),
    )
    assert unstable_res.status == "completed"
    assert unstable_res.recommendation_status == "no_feasible_candidate"
    assert unstable_res.recommended_candidate_id is None
    assert unstable_res.feasible_candidate_count == 0
    for cand in unstable_res.candidates:
        assert cand.simulation.status == "unstable"
        assert cand.feasible is False
        assert any(v.constraint == "closed_loop_stability" for v in cand.constraint_violations)
    json.dumps(unstable_res.to_dict(), allow_nan=False)

    # 3) 仿真过短导致全部未稳定（require_settled=True）
    short_scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=0.4,
        setpoint_unit="degC",
        time_unit="s",
    )
    unsettled_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=short_scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.2, 2.0), ki_bounds=(0.0, 0.5)),
        hard_constraints=emberlab.PIDHardConstraints(require_settled=True),
        search_config=emberlab.PIDSearchConfig(budget=4, seed=5, strategy="random_bounded"),
    )
    assert unsettled_res.recommendation_status == "no_feasible_candidate"
    assert unsettled_res.recommended_candidate_id is None
    for cand in unsettled_res.candidates:
        assert cand.simulation.settled is False
        assert any(v.constraint == "require_settled" for v in cand.constraint_violations)

    # 4) 零阶跃场景（overshoot_percent=None, settled=False）不崩溃且不强行推荐
    zero_step = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=25.0,
        duration=5.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    zero_res = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=zero_step,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.5, 2.0), ki_bounds=(0.1, 0.5)),
        hard_constraints=emberlab.PIDHardConstraints(
            require_settled=True, max_overshoot_percent=5.0
        ),
        search_config=emberlab.PIDSearchConfig(budget=3, seed=9, strategy="random_bounded"),
    )
    assert zero_res.status == "completed"
    assert zero_res.recommendation_status == "no_feasible_candidate"
    assert zero_res.recommended_candidate_id is None
    json.dumps(zero_res.to_dict(), allow_nan=False)


def test_no_improvement_retains_baseline_and_infeasible_baseline_can_be_improved() -> None:
    """强基线在次优搜索空间返回 no_improvement；违约基线被可行候选超越并返回 recommended。"""
    val_run, _, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="baseline-cmp"
    )
    assert validation.model is not None

    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=25.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )

    # 1) 强基线 + 次优但可行的搜索区间 -> no_improvement
    strong_baseline = emberlab.PIDControllerDefinition(
        kp=5.0,
        ki=2.5,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    no_imp_res = val_run.tune_pid(
        validation,
        baseline_controller=strong_baseline,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.5, 1.2), ki_bounds=(0.25, 0.6)),
        hard_constraints=emberlab.PIDHardConstraints(
            require_settled=True, max_overshoot_percent=10.0
        ),
        objectives=emberlab.PIDObjectiveConfig(priorities=("iae", "settling_time")),
        search_config=emberlab.PIDSearchConfig(budget=6, seed=17, strategy="random_bounded"),
    )
    assert no_imp_res.status == "completed"
    assert no_imp_res.recommendation_status == "no_improvement"
    assert no_imp_res.recommended_candidate_id is None
    assert no_imp_res.best_feasible_candidate_id is not None
    assert no_imp_res.baseline is not None
    assert no_imp_res.baseline.feasible is True
    assert no_imp_res.baseline.rank_with_baseline == 1
    assert all(not c.beats_baseline for c in no_imp_res.candidates)
    assert no_imp_res.no_recommendation_reason is not None
    assert no_imp_res.hardware_written is False

    # 2) 不满足硬约束的纯 P 基线（未稳定、稳态误差大）+ 可行 PI 搜索区间 -> recommended
    weak_p_baseline = emberlab.PIDControllerDefinition(
        kp=1.0,
        ki=0.0,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    fixed_res = val_run.tune_pid(
        validation,
        baseline_controller=weak_p_baseline,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(1.0, 4.0), ki_bounds=(0.5, 2.0)),
        hard_constraints=emberlab.PIDHardConstraints(
            require_settled=True, max_overshoot_percent=10.0
        ),
        search_config=emberlab.PIDSearchConfig(budget=8, seed=21),
    )
    assert fixed_res.baseline is not None
    assert fixed_res.baseline.feasible is False
    assert fixed_res.baseline.rank_with_baseline is None
    assert len(fixed_res.baseline.constraint_violations) >= 1
    assert fixed_res.recommendation_status == "recommended"
    assert fixed_res.recommended_candidate is not None
    assert fixed_res.recommended_candidate.rank == 1
    assert fixed_res.recommended_candidate.rank_with_baseline == 1
    assert fixed_res.recommended_candidate.beats_baseline is True


def test_t06_gate_unit_and_direction_checks_block_tuning() -> None:
    """T06 门禁阻断未验证、失败、自由衰减、篡改证据、单位不一致与正反馈方向，均不执行候选搜索。"""
    val_run, identified, validated = _build_validated_first_order_model(tag="t08-gate")
    ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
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
        setpoint_target=45.0,
        duration=10.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(initial_output=25.0)
    bounds = emberlab.PIDSearchBounds(kp_bounds=(0.5, 3.0), ki_bounds=(0.1, 1.5))
    search_cfg = emberlab.PIDSearchConfig(budget=4, seed=1)

    # 1) 未验证辨识结果
    res_unval = val_run.tune_pid(
        identified,
        baseline_controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        search_config=search_cfg,
    )
    assert res_unval.status == "blocked"
    assert res_unval.recommendation_status == "blocked"
    assert res_unval.recommended_candidate_id is None
    assert res_unval.evaluated_candidate_count == 0
    assert res_unval.hardware_written is False
    assert "model_not_validated" in res_unval.rejection_reasons

    # 2) 自由衰减阻尼模型（即使验证通过也缺少完整输入输出模型）
    mech_ds = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    mech_run = emberlab.create_run(emberlab.RecordingSource(mech_ds), name="mech-t08-gate")
    mech_cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "slider_disp_enc": {
                    "variable": "rig.slider_encoder_cnt",
                    "name": "滑块位移",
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
            max_rmse=2.0, max_abs_bias=1.0, unit="mm", source="preregistered://decay"
        ),
    )
    res_decay = mech_run.tune_pid(
        decay_val,
        baseline_controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        search_config=search_cfg,
    )
    assert res_decay.status == "blocked"
    assert "incomplete_plant_model" in res_decay.rejection_reasons

    # 3) 篡改模型增益（与留出证据失配）
    assert validated.model is not None
    tampered_model = replace(
        validated.model,
        gain=validated.model.gain * 1.5,
        steady_state_offset=validated.model.baseline_output
        - (validated.model.gain * 1.5) * validated.model.baseline_input,
    )
    tampered_val = replace(validated, model=tampered_model)
    res_tampered = val_run.tune_pid(
        tampered_val,
        baseline_controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        search_config=search_cfg,
    )
    assert res_tampered.status == "blocked"
    assert "model_evidence_mismatch" in res_tampered.rejection_reasons

    # 4) 反馈方向错误（正增益配 reverse 构成正反馈）
    wrong_dir_ctrl = replace(ctrl, direction="reverse")
    res_wrong_dir = val_run.tune_pid(
        validated,
        baseline_controller=wrong_dir_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        search_config=search_cfg,
    )
    assert res_wrong_dir.status == "blocked"
    assert "feedback_direction_mismatch" in res_wrong_dir.rejection_reasons

    # 5) 约束单位与模型不一致、搜索边界单位与模型不一致
    res_bad_constraint_unit = val_run.tune_pid(
        validated,
        baseline_controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=emberlab.PIDHardConstraints(output_unit="K"),
        search_config=search_cfg,
    )
    assert res_bad_constraint_unit.status == "blocked"
    assert "constraint_output_unit_mismatch" in res_bad_constraint_unit.rejection_reasons

    res_bad_bounds_unit = val_run.tune_pid(
        validated,
        baseline_controller=ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(
            kp_bounds=(0.5, 3.0), ki_bounds=(0.1, 1.5), kp_unit="V/degC"
        ),
        search_config=search_cfg,
    )
    assert res_bad_bounds_unit.status == "blocked"
    assert "search_bounds_unit_mismatch" in res_bad_bounds_unit.rejection_reasons
    json.dumps(res_bad_bounds_unit.to_dict(), allow_nan=False)


def test_negative_gain_reverse_direction_ms_units_and_saturation_constraint() -> None:
    """负增益对象（reverse）、毫秒时间尺度、反算抗饱和及饱和占比硬约束完整协同。"""
    val_run, _, validation = _build_validated_first_order_model(
        gain=-0.8,
        tau=2.0,
        u_base=20.0,
        y_base=60.0,
        time_unit="ms",
        input_unit="V",
        output_unit="degC",
        tag="neg-ms",
    )
    assert validation.model is not None

    baseline_ctrl = emberlab.PIDControllerDefinition(
        kp=0.3,
        ki=0.0001,
        kd=0.0,
        sample_time=100.0,
        time_unit="ms",
        input_unit="V",
        output_unit="degC",
        direction="reverse",
        integrator_method="trapezoidal",
        derivative_source="measurement",
        derivative_filter_tau=50.0,
        limits=emberlab.PIDLimits(u_min=0.0, u_max=80.0, unit="V"),
        anti_windup="back_calculation",
        back_calculation_gain=0.005,
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=60.0,
        setpoint_target=35.0,
        duration=20_000.0,
        setpoint_unit="degC",
        time_unit="ms",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=60.0,
        control_bias=validation.model.baseline_input,
    )
    bounds = emberlab.PIDSearchBounds(
        kp_bounds=(0.2, 5.0),
        ki_bounds=(0.0001, 0.003),
        kd_bounds=(0.0, 50.0),
    )
    constraints = emberlab.PIDHardConstraints(
        require_settled=True,
        max_overshoot_percent=12.0,
        max_saturation_fraction=0.25,
        max_peak_applied_control=80.0,
        output_unit="degC",
        control_unit="V",
        time_unit="ms",
    )

    result = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        search_config=emberlab.PIDSearchConfig(budget=12, seed=42),
    )
    assert result.status == "completed"
    assert result.recommendation_status == "recommended"
    assert result.recommended_candidate is not None
    rec = result.recommended_candidate
    assert rec.controller.direction == "reverse"
    assert rec.controller.kp_unit == "V/degC"
    assert rec.controller.ki_unit == "V/(degC*ms)"
    assert rec.controller.kd_unit == "(V*ms)/degC"
    assert rec.simulation.metrics is not None
    assert rec.simulation.metrics.iae_unit == "degC*ms"
    assert rec.simulation.saturation is not None
    assert rec.simulation.saturation.saturation_fraction <= 0.25
    assert result.recompute_comparison().recommended_candidate_id == rec.candidate_id
    json.dumps(result.to_dict(), allow_nan=False)


def test_config_validation_same_condition_guard_and_immutability() -> None:
    """非法参数、单点退化边界、不同条件候选混排与结果不可变性均得到严格校验。"""
    with pytest.raises(ValueError, match="kp_bounds"):
        emberlab.PIDSearchBounds(kp_bounds=(-0.1, 1.0), ki_bounds=(0.0, 1.0))
    with pytest.raises(ValueError, match="kp_bounds"):
        emberlab.PIDSearchBounds(kp_bounds=(2.0, 1.0), ki_bounds=(0.0, 1.0))
    with pytest.raises(ValueError, match="单点"):
        emberlab.PIDSearchBounds(
            kp_bounds=(1.0, 1.0), ki_bounds=(0.5, 0.5), kd_bounds=(0.0, 0.0)
        )
    with pytest.raises(ValueError, match="budget"):
        emberlab.PIDSearchConfig(budget=1, seed=0)
    with pytest.raises(ValueError, match="budget"):
        emberlab.PIDSearchConfig(budget=True, seed=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="seed"):
        emberlab.PIDSearchConfig(budget=4, seed=-1)
    with pytest.raises(ValueError, match="priorities"):
        emberlab.PIDObjectiveConfig(priorities=())
    with pytest.raises(ValueError, match="重复"):
        emberlab.PIDObjectiveConfig(priorities=("iae", "iae"))
    with pytest.raises(ValueError, match="max_saturation_fraction"):
        emberlab.PIDHardConstraints(max_saturation_fraction=1.5)

    # integrator_clamp + 控制量饱和但未设积分器上下限时，若搜索允许 ki > 0 须立即拒绝
    val_run, _, validation = _build_validated_first_order_model(tag="guard")
    assert validation.model is not None
    clamp_p_ctrl = emberlab.PIDControllerDefinition(
        kp=1.0,
        ki=0.0,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
        limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit="%"),
        anti_windup="integrator_clamp",
    )
    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=15.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0, control_bias=validation.model.baseline_input
    )
    with pytest.raises(ValueError, match="integrator_clamp"):
        val_run.tune_pid(
            validation,
            baseline_controller=clamp_p_ctrl,
            scenario=scenario,
            initial_state=init_state,
            search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.5, 2.0), ki_bounds=(0.0, 1.0)),
            search_config=emberlab.PIDSearchConfig(budget=4, seed=0),
        )

    # rank_pid_candidates 拒绝不同场景或不同采样周期的候选混排
    ctrl_a = emberlab.PIDControllerDefinition(
        kp=1.0, ki=0.5, kd=0.0, sample_time=0.1, time_unit="s", input_unit="%", output_unit="degC"
    )
    ctrl_b_diff_ts = emberlab.PIDControllerDefinition(
        kp=2.0, ki=0.8, kd=0.0, sample_time=0.2, time_unit="s", input_unit="%", output_unit="degC"
    )
    sim_base = val_run.simulate_pid_baseline(
        validation, controller=ctrl_a, scenario=scenario, initial_state=init_state
    )
    sim_diff_ts = val_run.simulate_pid_baseline(
        validation, controller=ctrl_b_diff_ts, scenario=scenario, initial_state=init_state
    )
    with pytest.raises(ValueError, match="同条件"):
        emberlab.rank_pid_candidates(
            baseline_simulation=sim_base,
            candidate_simulations=(("cand-001", sim_diff_ts),),
            constraints=emberlab.PIDHardConstraints(),
            objectives=emberlab.PIDObjectiveConfig(),
        )

    # 结果不可变性检查
    tuning_res = val_run.tune_pid(
        validation,
        baseline_controller=ctrl_a,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.5, 3.0), ki_bounds=(0.2, 1.5)),
        search_config=emberlab.PIDSearchConfig(budget=4, seed=5),
    )
    with pytest.raises(TypeError):
        tuning_res.resolved_objective_scales["iae"] = 999.0  # type: ignore[index]
    first_cand = tuning_res.candidates[0]
    assert first_cand.simulation.predicted_output is not None
    with pytest.raises(ValueError):
        first_cand.simulation.predicted_output[0] = -1.0
    dumped = tuning_res.to_dict()
    dumped["hardware_written"] = True
    assert tuning_res.hardware_written is False


def test_offline_recompute_overrides_unstable_baseline_weighted_sum_and_extra_constraints() -> None:
    """覆盖离线重算口径切换、不稳定基线配默认加权尺度及全部附加硬约束项核验。"""
    val_run, _, validation = _build_validated_first_order_model(
        gain=0.8, tau=2.0, u_base=10.0, y_base=25.0, tag="extra-edge"
    )
    assert validation.model is not None

    scenario = emberlab.PIDScenario(
        setpoint_initial=25.0,
        setpoint_target=55.0,
        duration=20.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    init_state = emberlab.PIDInitialState(
        initial_output=25.0,
        control_bias=validation.model.baseline_input,
    )

    # 1) 不稳定基线 + weighted_sum 无显式 scale：尺度回退确定性常量，找到可行候选并推荐
    unstable_baseline = emberlab.PIDControllerDefinition(
        kp=150.0,
        ki=30.0,
        kd=0.0,
        sample_time=0.1,
        time_unit="s",
        input_unit="%",
        output_unit="degC",
        direction="direct",
    )
    res_unstable_base = val_run.tune_pid(
        validation,
        baseline_controller=unstable_baseline,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=emberlab.PIDSearchBounds(kp_bounds=(0.8, 3.5), ki_bounds=(0.4, 2.0)),
        hard_constraints=emberlab.PIDHardConstraints(
            require_settled=True,
            max_overshoot_absolute=3.0,
            max_iae=250.0,
            max_peak_command_control=200.0,
        ),
        objectives=emberlab.PIDObjectiveConfig(
            mode="weighted_sum",
            priorities=(
                emberlab.ObjectivePriority("iae", weight=0.5),
                emberlab.ObjectivePriority("settling_time", weight=0.3),
                emberlab.ObjectivePriority("overshoot_absolute", weight=0.2),
            ),
        ),
        search_config=emberlab.PIDSearchConfig(budget=8, seed=33),
    )
    assert res_unstable_base.baseline is not None
    assert res_unstable_base.baseline.simulation.status == "unstable"
    assert res_unstable_base.baseline.feasible is False
    assert res_unstable_base.recommendation_status == "recommended"
    assert res_unstable_base.recommended_candidate is not None
    assert all(
        math.isfinite(v) and v > 0.0
        for v in res_unstable_base.resolved_objective_scales.values()
    )
    json.dumps(res_unstable_base.to_dict(), allow_nan=False)

    # 2) 离线复算切换更宽误差带（5%）时，逐个候选验证重算 metrics 与调节时间同步更新
    loose_eval = emberlab.MetricEvaluationConfig(settling_band_fraction=0.05)
    recomp_loose = res_unstable_base.recompute_comparison(evaluation_config=loose_eval)
    orig_by_id = {c.candidate_id: c for c in res_unstable_base.candidates}
    for cand_new in recomp_loose.candidates:
        if cand_new.simulation.status != "completed":
            continue
        assert cand_new.metrics is not None
        assert cand_new.metrics.settling_band_fraction == pytest.approx(0.05)
        assert cand_new.to_dict()["metrics"]["settling_band_fraction"] == pytest.approx(0.05)
        orig_metrics = orig_by_id[cand_new.candidate_id].metrics
        if (
            orig_metrics is not None
            and orig_metrics.settling_time is not None
            and cand_new.metrics.settling_time is not None
        ):
            assert cand_new.metrics.settling_time <= orig_metrics.settling_time + 1e-12

    # 3) 直接调用 evaluate_pid_constraints 核验超限违约及 output/control/time 三项错单位拦截
    top_sim = res_unstable_base.recommended_candidate.simulation
    ok_strict, viols, reasons = emberlab.evaluate_pid_constraints(
        top_sim,
        emberlab.PIDHardConstraints(
            max_iae=1.0,
            max_peak_command_control=1.0,
        ),
    )
    assert ok_strict is False
    assert "max_iae_exceeded" in reasons
    assert "max_peak_command_control_exceeded" in reasons
    assert len(viols) >= 2

    with pytest.raises(ValueError, match="output_unit"):
        emberlab.evaluate_pid_constraints(
            top_sim,
            emberlab.PIDHardConstraints(output_unit="K", max_overshoot_absolute=1000.0),
        )
    with pytest.raises(ValueError, match="control_unit"):
        emberlab.evaluate_pid_constraints(
            top_sim,
            emberlab.PIDHardConstraints(control_unit="A", max_peak_applied_control=1e9),
        )
    with pytest.raises(ValueError, match="time_unit"):
        emberlab.evaluate_pid_constraints(
            top_sim,
            emberlab.PIDHardConstraints(time_unit="ms", max_settling_time=1e6),
        )

    # 4) 极窄容差持平场景：相对容差内不构成显著改进，且基线保持合并排名第 1
    good_ctrl = res_unstable_base.recommended_candidate.controller
    same_sim = val_run.simulate_pid_baseline(
        validation, controller=good_ctrl, scenario=scenario, initial_state=init_state
    )
    near_ctrl = emberlab.PIDControllerDefinition(
        kp=good_ctrl.kp + 1e-12,
        ki=good_ctrl.ki,
        kd=good_ctrl.kd,
        sample_time=good_ctrl.sample_time,
        time_unit=good_ctrl.time_unit,
        input_unit=good_ctrl.input_unit,
        output_unit=good_ctrl.output_unit,
        direction=good_ctrl.direction,
    )
    near_sim = val_run.simulate_pid_baseline(
        validation, controller=near_ctrl, scenario=scenario, initial_state=init_state
    )
    tie_summary = emberlab.rank_pid_candidates(
        baseline_simulation=same_sim,
        candidate_simulations=(("cand-near", near_sim),),
        constraints=emberlab.PIDHardConstraints(require_settled=True),
        objectives=emberlab.PIDObjectiveConfig(
            priorities=("iae", "settling_time"),
            min_improvement_rel_tol=1e-6,
        ),
    )
    assert tie_summary.recommendation_status == "no_improvement"
    assert tie_summary.recommended_candidate_id is None
    assert tie_summary.baseline.rank_with_baseline == 1
    assert tie_summary.candidates[0].rank_with_baseline == 2
    assert tie_summary.candidates[0].beats_baseline is False

    # 5) 首要目标在相对容差内与基线持平、由次优先级决定排序、beats_baseline 与推荐一致
    short_scen = emberlab.PIDScenario(
        setpoint_initial=0.0,
        setpoint_target=10.0,
        duration=2.0,
        setpoint_unit="degC",
        time_unit="s",
    )
    short_init = emberlab.PIDInitialState(initial_output=0.0)
    base_stub = val_run.simulate_pid_baseline(
        validation,
        controller=emberlab.PIDControllerDefinition(
            kp=1.0,
            ki=0.0,
            kd=0.0,
            sample_time=1.0,
            time_unit="s",
            input_unit="%",
            output_unit="degC",
        ),
        scenario=short_scen,
        initial_state=short_init,
    )

    def _make_traj_sim(kp_val: float, y_mid: float, y_end: float) -> emberlab.PIDSimulationResult:
        """构造同条件三点阶跃响应仿真桩，精确控制 IAE 与超调百分比。"""
        y_arr = np.array([0.0, y_mid, y_end], dtype=np.float64)
        y_arr.setflags(write=False)
        ctrl_i = replace(base_stub.controller, kp=kp_val)
        return replace(base_stub, controller=ctrl_i, predicted_output=y_arr)

    # t=[0,1,2], r=[10,10,10], y=[0, y1, y2] -> IAE = 5 + |10-y1| + 0.5*|10-y2|
    # 基线 IAE=10.5, 超调=5%；A IAE=10.5-5e-9(容差内持平), 超调=6%；B IAE=10.5-4e-9, 超调=4%
    sim_base_tie = _make_traj_sim(1.0, 10.5, 0.0)
    sim_cand_a = _make_traj_sim(1.1, 10.6, 0.2 + 1e-8)
    sim_cand_b = _make_traj_sim(1.2, 10.4, -0.2 + 8e-9)

    lex_tie_summary = emberlab.rank_pid_candidates(
        baseline_simulation=sim_base_tie,
        candidate_simulations=(("cand-A", sim_cand_a), ("cand-B", sim_cand_b)),
        constraints=emberlab.PIDHardConstraints(require_settled=False),
        objectives=emberlab.PIDObjectiveConfig(
            mode="lexicographic",
            priorities=("iae", "overshoot_percent"),
            min_improvement_rel_tol=1e-9,
        ),
    )
    assert lex_tie_summary.recommendation_status == "recommended"
    assert lex_tie_summary.recommended_candidate_id == "cand-B"
    assert lex_tie_summary.best_feasible_candidate_id == "cand-B"
    assert lex_tie_summary.baseline.rank_with_baseline == 2

    cand_b_eval, cand_a_eval = lex_tie_summary.candidates
    assert cand_b_eval.candidate_id == "cand-B"
    assert cand_b_eval.rank == 1
    assert cand_b_eval.rank_with_baseline == 1
    assert cand_b_eval.beats_baseline is True
    assert cand_a_eval.candidate_id == "cand-A"
    assert cand_a_eval.rank == 2
    assert cand_a_eval.rank_with_baseline == 3
    assert cand_a_eval.beats_baseline is False
