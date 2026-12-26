"""独立阻尼报告、一阶模型 PID 对照报告、CLI 导出与 T21 离线重放复核测试（v0.1 T22）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import emberlab
from emberlab.kernel_backend import runtime_dir_path, stop_backend


def _emberlab_exe() -> Path:
    """定位当前虚拟环境内的 emberlab CLI 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(*args: str, cwd: Path, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程执行 emberlab CLI。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _dir_hashes(root: Path) -> dict[str, str]:
    """计算目录下全部普通文件的相对路径 SHA-256 映射。"""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _try_rmtree_once(path: Path) -> OSError | None:
    """尝试删除一次目录树，成功返回 None，句柄占用时返回异常。"""
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return exc
    return None


def _rmtree_with_retry(path: Path, *, timeout_s: float = 5.0) -> None:
    """兼容 Windows 日志句柄延迟释放的目录树删除助手。"""
    deadline = time.monotonic() + timeout_s
    while path.exists():
        err = _try_rmtree_once(path)
        if err is None:
            return
        if time.monotonic() >= deadline:
            raise err
        time.sleep(0.05)


def _mechanical_channel_map() -> emberlab.ChannelMap:
    """构造内置机械教学台自由衰减样例的已确认通道映射。"""
    return emberlab.parse_channel_map(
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


def _thermal_channel_map() -> emberlab.ChannelMap:
    """构造内置热过程阶跃样例的已确认输入/输出通道映射。"""
    return emberlab.parse_channel_map(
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
                    "evidence": "pwm_timer_arr_1000",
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
        },
        source_ref="memory://thermal-channels.toml",
    )


def _build_sample_damping_estimation() -> emberlab.DampingEstimationResult:
    """基于内置机械教学台自由衰减仿真录制运行 T05 阻尼估计。"""
    ds = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="mech-decay-t22")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=_mechanical_channel_map(),
        loop_mode="open_loop",
        operating_condition={"rig": "spring_mass_bench", "release_mm": 35.0},
    )
    return run.estimate_damping(io_res)


def _build_sample_thermal_chain(
    *,
    hard_constraints: emberlab.PIDHardConstraints | None = None,
    budget: int = 12,
    seed: int = 2026,
) -> tuple[
    emberlab.FirstOrderIdentificationResult,
    emberlab.ModelValidationResult,
    emberlab.PIDTuningResult,
]:
    """基于内置热过程拟合与留出录制样例运行完整 T04 -> T06 -> T08 链路。"""
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="thermal-fit-t22")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ident = fit_run.identify_first_order(fit_io)
    assert ident.identifiable is True

    val_ds = emberlab.load_recording(emberlab.sample_thermal_step_holdout_recording_path())
    val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name="thermal-val-t22")
    val_io = val_run.validate_io(
        val_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    validation = val_run.validate_model(
        ident,
        val_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.6,
            max_abs_bias=0.25,
            unit="degC",
            source="preregistered://thermal-t22",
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
    constraints = hard_constraints or emberlab.PIDHardConstraints(
        require_settled=True,
        max_overshoot_percent=15.0,
        max_abs_steady_state_error=0.5,
    )
    tuning = val_run.tune_pid(
        validation,
        baseline_controller=baseline_ctrl,
        scenario=scenario,
        initial_state=init_state,
        search_bounds=bounds,
        hard_constraints=constraints,
        objectives=emberlab.PIDObjectiveConfig(
            priorities=("iae", "overshoot_percent", "settling_time"),
        ),
        search_config=emberlab.PIDSearchConfig(budget=budget, seed=seed),
    )
    return (ident, validation, tuning)


def _make_synthetic_free_decay_source(
    *,
    session_id: str,
    amplitude: float = 30.0,
    zeta: float = 0.08,
    fn_hz: float = 2.0,
    phase: float = 0.2,
    t_offset: float = 0.0,
    noise_sigma: float = 0.0,
    seed: int = 42,
) -> tuple[emberlab.RecordingSource, emberlab.ChannelMap]:
    """构造解析真值欠阻尼自由衰减录制夹具，用于带物理约束与留出复现的阻尼报告验证。"""
    import numpy as np

    dt = 0.01
    ts = [round(t_offset + i * dt, 6) for i in range(351)]
    wn = 2.0 * math.pi * fn_hz
    sigma = zeta * wn
    wd = wn * math.sqrt(1.0 - zeta * zeta)
    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, noise_sigma, size=len(ts)) if noise_sigma > 0.0 else [0.0] * len(ts)
    samples = [
        emberlab.Sample(
            channel_id="disp_mm",
            timestamp=t,
            value=amplitude * math.exp(-sigma * t) * math.cos(wd * t + phase) + float(err),
        )
        for t, err in zip(ts, noise, strict=True)
    ]
    session = emberlab.Session(
        session_id=session_id,
        source_id=f"recording://fixture/{session_id}",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        firmware="stm32f4-mech-fixture@0.1.0",
        status="closed",
    )
    channels = {
        "disp_mm": emberlab.Channel(
            channel_id="disp_mm",
            name="位移",
            variable="rig.disp_mm",
            value_type="float64",
            unit="mm",
            observed_since=0.0,
            expected_interval=dt,
        )
    }
    ds = emberlab.RecordedDataset(
        dataset_id=f"ds-{session_id}",
        source_ref=f"memory://{session_id}",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session_id,
                received_at=ts[-1] + dt,
                samples=tuple(samples),
            ),
        ),
    )
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                "disp_mm": {
                    "variable": "rig.disp_mm",
                    "name": "滑块位移",
                    "quantity": "displacement",
                    "unit": "mm",
                    "scale": 1.0,
                    "offset": 0.0,
                    "confirmation_status": "confirmed",
                    "role": "measured_output",
                    "evidence": "fixture_cal",
                }
            },
        },
        source_ref=f"memory://{session_id}.toml",
    )
    return (emberlab.RecordingSource(ds), cmap)


def test_damping_report_full_export_and_offline_verification(tmp_path: Path) -> None:
    """A6/A11：独立生成并导出阻尼报告，区分观测与拟合、保留补测需求与静态图并离线复算通过。"""
    est = _build_sample_damping_estimation()
    report = emberlab.build_damping_report(est)

    assert report.report_kind == "damping_analysis"
    assert report.ready_for_tuning is False
    assert report.evidence.evidence_origin == "simulated_recording"
    assert report.evidence.hardware_measured is False
    assert report.evidence.hardware_written is False
    assert report.evidence.evidence_layers_present == ("measured", "fitted")
    assert "control_simulation" not in report.evidence.evidence_layers_present

    retest_codes = {item.code for item in report.retest_requirements}
    assert "damping_real_hardware_measurement" in retest_codes
    assert "damping_physical_constraints" in retest_codes
    assert "damping_independent_holdout" in retest_codes
    assert "damping_interval_sensitivity" in retest_codes
    assert len(report.evidence.unverified_evidence) >= 2

    out_dir = tmp_path / "damping_report"
    bundle = emberlab.export_report(report, out_dir)
    assert bundle.json_path.is_file()
    assert bundle.markdown_path.is_file()
    assert len(bundle.figures) == 2
    for fig in bundle.figures:
        assert (out_dir / fig.rel_path).is_file()
        assert (out_dir / fig.rel_path).stat().st_size > 1000

    md_text = bundle.markdown_path.read_text(encoding="utf-8")
    assert "自由衰减阻尼分析报告" in md_text
    assert "simulated_recording" in md_text
    assert "未输出有量纲物理阻尼系数" in md_text
    assert "damping_fit_and_residuals.png" in md_text

    # 严格 JSON 兼容且支持纯离线复算与静态图哈希校验。
    loaded = json.loads(bundle.json_path.read_text(encoding="utf-8"))
    assert loaded["report_kind"] == "damping_analysis"
    verification = emberlab.verify_damping_report(bundle.json_path)
    assert verification.passed is True
    assert verification.metrics_verified is True
    assert verification.figures_verified is True
    assert verification.hardware_accessed is False
    assert verification.verdict == "incomplete_evidence"
    assert any(
        item.code == "damping_physical_constraints"
        for item in verification.retest_requirements
    )


def test_damping_report_with_physical_constraints_and_holdout_validation(tmp_path: Path) -> None:
    """A11：提供已校准物理约束与独立留出复现验证时，阻尼报告输出有量纲系数并离线复算留出误差。"""
    src_fit, cmap_fit = _make_synthetic_free_decay_source(
        session_id="decay-fit-phys", amplitude=32.0
    )
    run_fit = emberlab.create_run(src_fit, name="decay-fit")
    io_fit = run_fit.validate_io(
        run_fit.freeze_window(),
        output_channel="disp_mm",
        channel_map=cmap_fit,
        loop_mode="open_loop",
    )
    constraints = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=0.5,
        inertia_unit="kg",
        inertia_std_error=0.005,
        calibrated=True,
        coordinate_calibrated=True,
        evidence="electronic_scale_cal_2026",
    )
    est = run_fit.estimate_damping(io_fit, physical_constraints=constraints)
    assert est.physical_damping is not None

    src_val, cmap_val = _make_synthetic_free_decay_source(
        session_id="decay-val-phys",
        amplitude=32.0,
        t_offset=0.5,
        noise_sigma=0.005,
        seed=77,
    )
    run_val = emberlab.create_run(src_val, name="decay-val")
    io_val = run_val.validate_io(
        run_val.freeze_window(),
        output_channel="disp_mm",
        channel_map=cmap_val,
        loop_mode="open_loop",
    )
    hv = run_val.validate_model(
        est,
        io_val,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.2,
            max_abs_bias=0.1,
            unit="mm",
            source="preregistered://decay-holdout",
        ),
    )
    assert hv.status == "validated"

    report = emberlab.build_damping_report(est, holdout_validation=hv)
    assert report.status == "complete"
    assert report.ready_for_tuning is False
    assert "holdout_prediction" in report.evidence.evidence_layers_present

    bundle = emberlab.export_report(report, tmp_path / "damping_complete")
    ver = emberlab.verify_damping_report(bundle.json_path)
    assert ver.passed is True
    assert ver.metrics_verified is True
    assert any(c.check_id == "damping.holdout.rmse" and c.passed for c in ver.checks)


def test_damping_report_preserves_unidentifiable_failure_path(tmp_path: Path) -> None:
    """A11 失败路径：闭环响应拒绝作为自由衰减，阻尼报告保留失败原因、静态图与补测需求。"""
    ds = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="closed-loop-reject")
    io_res = run.validate_io(
        run.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=_mechanical_channel_map(),
        loop_mode="closed_loop",
    )
    est = run.estimate_damping(io_res)
    assert est.identifiable is False

    report = emberlab.build_damping_report(est)
    assert report.status == "failed"
    assert "closed_loop_not_free_decay" in report.failure_reasons
    assert any(item.code == "damping_unidentifiable" for item in report.retest_requirements)

    bundle = emberlab.export_report(report, tmp_path / "damping_failed")
    assert len(bundle.figures) >= 1
    assert (tmp_path / "damping_failed" / bundle.figures[0].rel_path).is_file()
    ver = emberlab.verify_damping_report(bundle.json_path)
    assert ver.passed is True
    assert ver.verdict == "incomplete_evidence"


def test_first_order_pid_report_full_export_and_ranking_verification(tmp_path: Path) -> None:
    """A6/A13：独立生成一阶模型 PID 对照报告，区分四层证据、导出静态图并离线复算指标与排序。"""
    ident, validation, tuning = _build_sample_thermal_chain()
    report = emberlab.build_first_order_pid_report(
        ident,
        holdout_validation=validation,
        pid_tuning=tuning,
    )

    assert report.report_kind == "first_order_pid_comparison"
    assert report.model_ready_for_tuning is True
    assert report.evidence.evidence_origin == "simulated_recording"
    assert report.evidence.hardware_measured is False
    assert report.evidence.hardware_written is False
    assert report.evidence.evidence_layers_present == (
        "measured",
        "fitted",
        "holdout_prediction",
        "control_simulation",
    )
    assert len(report.candidate_table) == 1 + len(tuning.candidates)
    assert report.candidate_table[0].is_baseline is True
    assert report.recommendation_status == tuning.recommendation_status
    assert report.recommended_candidate_id == tuning.recommended_candidate_id

    out_dir = tmp_path / "pid_report"
    bundle = emberlab.export_report(report, out_dir)
    assert len(bundle.figures) == 2
    md_text = bundle.markdown_path.read_text(encoding="utf-8")
    assert "PID 候选参数对照表（控制仿真层 · 非实测）" in md_text
    assert "first_order_fit_and_holdout.png" in md_text
    assert "pid_candidates_comparison.png" in md_text

    ver = emberlab.verify_first_order_pid_report(bundle.json_path)
    assert ver.passed is True
    assert ver.metrics_verified is True
    assert ver.ranking_verified is True
    assert ver.figures_verified is True
    assert ver.hardware_accessed is False
    assert any(c.check_id == "pid.ranking_order" and c.passed for c in ver.checks)


def test_first_order_pid_report_failure_and_no_feasible_paths(tmp_path: Path) -> None:
    """A12/A13 失败路径：涵盖常值不可辨识、缺少留出验证与无可行候选情形，明确补测需求。"""
    # 1) 缺少留出验证时阻断整定并提示补测留出集。
    ident, validation, _ = _build_sample_thermal_chain(budget=4)
    unvalidated_report = emberlab.build_first_order_pid_report(ident)
    assert unvalidated_report.model_ready_for_tuning is False
    assert unvalidated_report.recommendation_status == "blocked"
    assert any(
        r.code == "missing_holdout_validation" for r in unvalidated_report.retest_requirements
    )

    # 2) 硬约束过严导致无可行候选，保留淘汰原因且不强行推荐。
    strict_constraints = emberlab.PIDHardConstraints(
        require_settled=True,
        max_settling_time=0.05,
        max_overshoot_percent=0.01,
    )
    ident2, val2, no_feas_tuning = _build_sample_thermal_chain(
        hard_constraints=strict_constraints,
        budget=6,
    )
    assert no_feas_tuning.recommendation_status == "no_feasible_candidate"
    nf_report = emberlab.build_first_order_pid_report(
        ident2,
        holdout_validation=val2,
        pid_tuning=no_feas_tuning,
    )
    assert nf_report.recommended_candidate_id is None
    assert nf_report.recommendation_status == "no_feasible_candidate"
    assert any(
        r.code == "pid_tuning_no_feasible_candidate" for r in nf_report.retest_requirements
    )
    assert any(not row.feasible and row.elimination_reasons for row in nf_report.candidate_table)

    bundle = emberlab.export_report(nf_report, tmp_path / "pid_no_feasible")
    ver = emberlab.verify_first_order_pid_report(bundle.json_path)
    assert ver.passed is True
    assert ver.ranking_verified is True


def test_first_order_constant_input_overlap_and_baseline_only_paths(tmp_path: Path) -> None:
    """A10/A12/A13 边界：常值不可辨识、留出区间重叠阻断、仅基线仿真离线复算与篡改检出。"""
    # 1) 常值输入不可辨识一阶模型路径。
    dt = 0.1
    ts = [round(i * dt, 4) for i in range(30)]
    const_samples = [
        emberlab.Sample(channel_id="heater_pwm_ccr", timestamp=t, value=200) for t in ts
    ] + [emberlab.Sample(channel_id="block_temp_adc", timestamp=t, value=1000) for t in ts]
    const_sess = emberlab.Session(
        session_id="sess-const-t22",
        source_id="recording://fixture/const-t22",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        firmware="stm32f4-const-sim@0.1.0",
        status="closed",
    )
    const_ds = emberlab.RecordedDataset(
        dataset_id="ds-const-t22",
        source_ref="memory://const-t22",
        session=const_sess,
        channels={
            "heater_pwm_ccr": emberlab.Channel(
                channel_id="heater_pwm_ccr",
                name="PWM",
                variable="ctrl.heater_pwm_ccr",
                value_type="int32",
                unit=None,
                observed_since=0.0,
                expected_interval=dt,
            ),
            "block_temp_adc": emberlab.Channel(
                channel_id="block_temp_adc",
                name="Temp",
                variable="sensor.block_temp_adc",
                value_type="int32",
                unit=None,
                observed_since=0.0,
                expected_interval=dt,
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-const-t22",
                received_at=ts[-1] + dt,
                samples=tuple(const_samples),
            ),
        ),
    )
    c_run = emberlab.create_run(emberlab.RecordingSource(const_ds), name="const-unident")
    c_io = c_run.validate_io(
        c_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=_thermal_channel_map(),
        loop_mode="open_loop",
    )
    c_ident = c_run.identify_first_order(c_io)
    assert c_ident.identifiable is False
    c_report = emberlab.build_first_order_pid_report(c_ident)
    assert c_report.status == "failed"
    assert "constant_input" in c_report.failure_reasons
    assert any(r.code == "first_order_unidentifiable" for r in c_report.retest_requirements)
    c_bundle = emberlab.export_report(c_report, tmp_path / "const_unident_report")
    assert emberlab.verify_first_order_pid_report(c_bundle.json_path).passed is True

    # 2) 留出区间与拟合区间同源重叠：显式阻断整定并提示补测独立验证集。
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="overlap-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ident = fit_run.identify_first_order(fit_io)
    overlap_hv = fit_run.validate_model(
        ident,
        fit_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.6, max_abs_bias=0.25, unit="degC", source="preregistered://overlap"
        ),
    )
    assert overlap_hv.ready_for_tuning is False
    ov_report = emberlab.build_first_order_pid_report(ident, holdout_validation=overlap_hv)
    assert ov_report.model_ready_for_tuning is False
    assert ov_report.recommendation_status == "blocked"
    assert ov_report.quality_summary["overlap_detected"] is True
    assert any(r.code == "holdout_validation_blocked" for r in ov_report.retest_requirements)

    # 3) 仅基线 PID 仿真报告离线复算与指标篡改检出。
    ident_ok, val_ok, tuning_ok = _build_sample_thermal_chain(budget=4)
    assert tuning_ok.baseline is not None
    base_report = emberlab.build_first_order_pid_report(
        ident_ok,
        holdout_validation=val_ok,
        pid_baseline=tuning_ok.baseline.simulation,
    )
    assert base_report.recommendation_status == "not_run"
    assert len(base_report.candidate_table) == 1
    base_bundle = emberlab.export_report(base_report, tmp_path / "baseline_only")
    assert emberlab.verify_first_order_pid_report(base_bundle.json_path).passed is True

    bad_doc = json.loads(base_bundle.json_path.read_text(encoding="utf-8"))
    bad_doc["pid_baseline"]["metrics"]["iae"] = 123456.0
    assert emberlab.verify_first_order_pid_report(bad_doc).passed is False


def test_damping_curve_tamper_and_unauthorized_workspace_rejection(tmp_path: Path) -> None:
    """反篡改与权限边界：篡改阻尼拟合曲线/指标与访问未授权工程运行必须拒绝。"""
    est = _build_sample_damping_estimation()
    report = emberlab.build_damping_report(est)
    tampered_doc = report.to_dict()
    tampered_doc["estimation"]["fitted_output"][0] = 9999.0
    ver_curve = emberlab.verify_damping_report(tampered_doc)
    assert ver_curve.passed is False
    assert any(c.check_id == "damping.fit.curve" and not c.passed for c in ver_curve.checks)

    uninit_ws = tmp_path / "uninit_proj"
    uninit_ws.mkdir()
    proc = _run_cli(
        "report",
        "verify",
        str(uninit_ws),
        "--run-id",
        "run-does-not-exist",
        "--json",
        cwd=tmp_path,
    )
    assert proc.returncode == 1
    err = json.loads(proc.stderr)
    assert err["error"]["code"] == "PROJECT_NOT_AUTHORIZED"
    assert not (uninit_ws / "emberlab").exists()


def test_report_rejects_mismatched_chain_and_anti_spoofing(tmp_path: Path) -> None:
    """反伪装与链路一致性：拒绝模拟冒充真机实测、拒绝跨模型拼装、拦截 JSON 事后篡改。"""
    est = _build_sample_damping_estimation()
    with pytest.raises(ValueError, match="禁止将模拟数据伪装为真实硬件实测"):
        emberlab.build_damping_report(
            est,
            evidence_origin="real_hardware_measurement",
            hardware_evidence_ref="fake-ref",
        )
    with pytest.raises(ValueError, match="不得弱化标记为未核验录制数据"):
        emberlab.build_damping_report(est, evidence_origin="recorded_unverified_hardware")

    ident, validation, tuning = _build_sample_thermal_chain(budget=4)
    ident_other, _, _ = _build_sample_thermal_chain(budget=4, seed=99)
    with pytest.raises(ValueError, match="identification_id"):
        emberlab.build_first_order_pid_report(ident_other, holdout_validation=validation)
    with pytest.raises(ValueError, match="identification_id"):
        emberlab.build_first_order_pid_report(ident_other, pid_tuning=tuning)

    # 篡改导出后的 JSON 证据来源、候选排名与静态图字节，离线复核必须全部检出。
    report = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    )
    out_dir = tmp_path / "tamper_check"
    bundle = emberlab.export_report(report, out_dir)
    doc = json.loads(bundle.json_path.read_text(encoding="utf-8"))
    doc["evidence"]["evidence_origin"] = "real_hardware_measurement"
    doc["evidence"]["hardware_measured"] = True
    doc["candidate_table"][1]["iae"] = 99999.0
    doc["candidate_table"][1]["rank"] = 99
    tampered_json = out_dir / "tampered_report.json"
    tampered_json.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # 同时篡改其中一张静态图内容。
    fig_path = out_dir / bundle.figures[0].rel_path
    fig_path.write_bytes(fig_path.read_bytes() + b"corrupt")

    ver = emberlab.verify_first_order_pid_report(tampered_json)
    assert ver.passed is False
    assert ver.verdict == "mismatch"
    assert ver.metrics_verified is False
    assert ver.ranking_verified is False
    assert ver.figures_verified is False
    assert any(c.check_id == "evidence.anti_spoofing" and not c.passed for c in ver.checks)


def test_export_blocks_runtime_and_immutable_run_dir(tmp_path: Path) -> None:
    """安全护栏：禁止把报告导出到 .runtime 或包含 metadata.json/integrity.json 的固化运行目录。"""
    est = _build_sample_damping_estimation()
    report = emberlab.build_damping_report(est)

    with pytest.raises(ValueError, match="\\.runtime"):
        emberlab.export_report(report, tmp_path / ".runtime" / "leak")

    fake_run_dir = tmp_path / "run-immutable"
    fake_run_dir.mkdir()
    (fake_run_dir / "metadata.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="不可变固化运行目录"):
        emberlab.export_report(report, fake_run_dir / "reports")


def _write_damping_script(script_path: Path) -> None:
    """写出供固化运行与 T21 离线重放使用的阻尼报告脚本。"""
    script_path.write_text(
        "import emberlab\n\n"
        "cmap = emberlab.parse_channel_map(\n"
        "    {\n"
        "        'schema_version': 1,\n"
        "        'channels': {\n"
        "            'slider_disp_enc': {\n"
        "                'variable': 'rig.slider_encoder_cnt',\n"
        "                'name': '滑块位移',\n"
        "                'quantity': 'displacement',\n"
        "                'unit': 'mm',\n"
        "                'scale': 0.01,\n"
        "                'offset': 0.0,\n"
        "                'confirmation_status': 'confirmed',\n"
        "                'role': 'measured_output',\n"
        "                'evidence': 'optical_encoder',\n"
        "            }\n"
        "        },\n"
        "    },\n"
        "    source_ref='memory://mech.toml',\n"
        ")\n"
        "run = emberlab_ctx.create_run(name='cli-damping-t22')\n"
        "io_res = run.validate_io(\n"
        "    run.freeze_window(),\n"
        "    output_channel='slider_disp_enc',\n"
        "    channel_map=cmap,\n"
        "    loop_mode='open_loop',\n"
        ")\n"
        "est = run.estimate_damping(io_res)\n"
        "report = emberlab.build_damping_report(est)\n"
        "emberlab.record_report_in_run(emberlab_ctx, report)\n",
        encoding="utf-8",
    )


def _write_pid_script(script_path: Path, holdout_run_id: str) -> None:
    """写出供固化运行与 T21 离线重放使用的一阶辨识+验证+PID 报告脚本（读取固化留出运行）。"""
    script_path.write_text(
        "import emberlab\n\n"
        "cmap = emberlab.parse_channel_map(\n"
        "    {\n"
        "        'schema_version': 1,\n"
        "        'channels': {\n"
        "            'heater_pwm_ccr': {\n"
        "                'variable': 'ctrl.heater_pwm_ccr',\n"
        "                'name': '加热 PWM',\n"
        "                'quantity': 'duty_cycle',\n"
        "                'unit': '%',\n"
        "                'scale': 0.1,\n"
        "                'offset': 0.0,\n"
        "                'confirmation_status': 'confirmed',\n"
        "                'role': 'plant_input',\n"
        "                'evidence': 'pwm_arr_1000',\n"
        "            },\n"
        "            'block_temp_adc': {\n"
        "                'variable': 'sensor.block_temp_adc',\n"
        "                'name': '加热块温度',\n"
        "                'quantity': 'temperature',\n"
        "                'unit': 'degC',\n"
        "                'scale': 0.05,\n"
        "                'offset': -25.0,\n"
        "                'confirmation_status': 'confirmed',\n"
        "                'role': 'measured_output',\n"
        "                'evidence': 'ntc_cal',\n"
        "            },\n"
        "        },\n"
        "    },\n"
        "    source_ref='memory://thermal.toml',\n"
        ")\n"
        "fit_run = emberlab_ctx.create_run(name='cli-thermal-fit')\n"
        "fit_io = fit_run.validate_io(\n"
        "    fit_run.freeze_window(),\n"
        "    input_channel='heater_pwm_ccr',\n"
        "    output_channel='block_temp_adc',\n"
        "    channel_map=cmap,\n"
        "    loop_mode='open_loop',\n"
        ")\n"
        "ident = fit_run.identify_first_order(fit_io)\n"
        f"val_rec = emberlab.get_run_record(emberlab_ctx.workspace, {holdout_run_id!r})\n"
        "assert val_rec.input.recording_file is not None\n"
        "val_ds = emberlab.load_recording(val_rec.run_dir / val_rec.input.recording_file)\n"
        "val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name='cli-thermal-val')\n"
        "val_io = val_run.validate_io(\n"
        "    val_run.freeze_window(),\n"
        "    input_channel='heater_pwm_ccr',\n"
        "    output_channel='block_temp_adc',\n"
        "    channel_map=cmap,\n"
        "    loop_mode='open_loop',\n"
        ")\n"
        "validation = val_run.validate_model(\n"
        "    ident,\n"
        "    val_io,\n"
        "    thresholds=emberlab.ValidationThresholds(\n"
        "        max_rmse=0.6, max_abs_bias=0.25, unit='degC',\n"
        "        source='preregistered://cli-thermal', min_r2=0.95,\n"
        "    ),\n"
        ")\n"
        "assert validation.model is not None\n"
        "tuning = val_run.tune_pid(\n"
        "    validation,\n"
        "    baseline_controller=emberlab.PIDControllerDefinition(\n"
        "        kp=0.5, ki=0.05, kd=0.0, sample_time=0.2,\n"
        "        time_unit='s', input_unit='%', output_unit='degC',\n"
        "        limits=emberlab.PIDLimits(u_min=0.0, u_max=100.0, unit='%'),\n"
        "    ),\n"
        "    scenario=emberlab.PIDScenario(\n"
        "        setpoint_initial=25.0, setpoint_target=50.0, duration=40.0,\n"
        "        setpoint_unit='degC', time_unit='s',\n"
        "    ),\n"
        "    initial_state=emberlab.PIDInitialState(\n"
        "        initial_output=25.0, control_bias=validation.model.baseline_input,\n"
        "    ),\n"
        "    search_bounds=emberlab.PIDSearchBounds(\n"
        "        kp_bounds=(0.2, 8.0), ki_bounds=(0.02, 2.0), kd_bounds=(0.0, 0.5),\n"
        "    ),\n"
        "    hard_constraints=emberlab.PIDHardConstraints(\n"
        "        require_settled=True, max_overshoot_percent=15.0,\n"
        "        max_abs_steady_state_error=0.5,\n"
        "    ),\n"
        "    objectives=emberlab.PIDObjectiveConfig(\n"
        "        priorities=('iae', 'overshoot_percent', 'settling_time'),\n"
        "    ),\n"
        "    search_config=emberlab.PIDSearchConfig(budget=8, seed=2026),\n"
        ")\n"
        "report = emberlab.build_first_order_pid_report(\n"
        "    ident, holdout_validation=validation, pid_tuning=tuning\n"
        ")\n"
        "emberlab.record_report_in_run(emberlab_ctx, report)\n",
        encoding="utf-8",
    )


def _rewrite_copied_run_id(run_dir: Path, new_id: str) -> None:
    """同步复制运行目录内的 run_id 与 integrity.json 供缺失材料负例使用。"""
    from emberlab.run_store import write_run_integrity_manifest

    for rel in ("metadata.json", "results.json", "logs/execution.json"):
        fp = run_dir / rel
        if fp.is_file():
            doc = json.loads(fp.read_text(encoding="utf-8"))
            doc["run_id"] = new_id
            fp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_run_integrity_manifest(run_dir)


def test_cli_report_export_and_verify_with_t21_offline_replay(tmp_path: Path) -> None:
    """A7/A11/A13 端到端：停机清缓存后复用 T21 离线重放导出并复核阻尼与 PID 两套报告。"""
    ws = tmp_path / "t22_proj"
    ws.mkdir()
    try:
        assert _run_cli("init", str(ws), "--json", cwd=ws).returncode == 0
        assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0

        mech_in = ws / "emberlab" / "mech_decay.json"
        shutil.copyfile(emberlab.sample_mechanical_decay_recording_path(), mech_in)
        fit_in = ws / "emberlab" / "thermal_fit.json"
        shutil.copyfile(emberlab.sample_thermal_step_fit_recording_path(), fit_in)
        val_in = ws / "emberlab" / "thermal_holdout.json"
        shutil.copyfile(emberlab.sample_thermal_step_holdout_recording_path(), val_in)

        sub_holdout = _run_cli(
            "submit",
            str(ws),
            "-c",
            "emberlab_ctx.record_result({'role': 'holdout_input_snapshot'})",
            "--input",
            str(val_in),
            "--name",
            "holdout-input-snapshot",
            "--json",
            cwd=ws,
        )
        assert sub_holdout.returncode == 0, sub_holdout.stderr
        holdout_run_id = json.loads(sub_holdout.stdout)["run_id"]

        damp_script = ws / "emberlab" / "scripts" / "run_damping.py"
        pid_script = ws / "emberlab" / "scripts" / "run_pid.py"
        _write_damping_script(damp_script)
        _write_pid_script(pid_script, holdout_run_id)

        sub_damp = _run_cli(
            "submit",
            str(ws),
            "--script",
            str(damp_script),
            "--input",
            str(mech_in),
            "--json",
            cwd=ws,
        )
        assert sub_damp.returncode == 0, sub_damp.stderr
        damp_parent = json.loads(sub_damp.stdout)
        damp_parent_id = damp_parent["run_id"]
        damp_parent_hashes = _dir_hashes(Path(damp_parent["run_dir"]))

        sub_pid = _run_cli(
            "submit",
            str(ws),
            "--script",
            str(pid_script),
            "--input",
            str(fit_in),
            "--json",
            cwd=ws,
        )
        assert sub_pid.returncode == 0, sub_pid.stderr
        pid_parent = json.loads(sub_pid.stdout)
        pid_parent_id = pid_parent["run_id"]
        pid_parent_hashes = _dir_hashes(Path(pid_parent["run_dir"]))

        # 停止后端、清空运行态缓存并删除原始脚本与拟合输入，模拟脱离设备与原始文件离线复核。
        assert _run_cli("stop", str(ws), "--json", cwd=ws).returncode == 0
        rt_dir = runtime_dir_path(ws)
        if rt_dir.exists():
            _rmtree_with_retry(rt_dir)
        damp_script.unlink()
        mech_in.unlink()
        pid_script.unlink()
        fit_in.unlink()
        val_in.unlink()

        # 1) CLI 导出阻尼报告并联动执行 T21 离线重放（--with-replay）。
        damp_out = tmp_path / "exported_damping"
        exp_damp = _run_cli(
            "report",
            "export",
            str(ws),
            "--run-id",
            damp_parent_id,
            "--with-replay",
            "--require-input",
            "--output-dir",
            str(damp_out),
            "--json",
            cwd=tmp_path,
        )
        assert exp_damp.returncode == 0, exp_damp.stderr
        exp_damp_json = json.loads(exp_damp.stdout)
        assert exp_damp_json["report_kind"] == "damping_analysis"
        assert exp_damp_json["replay_reference"]["verdict"] == "matched"
        damp_child_id = exp_damp_json["replay_reference"]["replay_run_id"]
        assert damp_child_id and damp_child_id != damp_parent_id
        assert _dir_hashes(Path(damp_parent["run_dir"])) == damp_parent_hashes

        # 2) CLI 离线复核既有父子运行与导出的阻尼报告 JSON。
        ver_damp = _run_cli(
            "report",
            "verify",
            str(ws),
            "--report",
            exp_damp_json["json_path"],
            "--run-id",
            damp_parent_id,
            "--replay-run-id",
            damp_child_id,
            "--json",
            cwd=tmp_path,
        )
        assert ver_damp.returncode == 0, ver_damp.stderr
        ver_damp_json = json.loads(ver_damp.stdout)
        assert ver_damp_json["passed"] is True
        assert ver_damp_json["replay_verified"] is True
        assert ver_damp_json["metrics_verified"] is True
        assert ver_damp_json["figures_verified"] is True
        assert ver_damp_json["hardware_accessed"] is False

        # 3) CLI 对 PID 运行执行 --run-replay 核对父子指标与候选排序，并导出复核 Markdown。
        ver_pid_md = tmp_path / "pid_verify.md"
        ver_pid = _run_cli(
            "report",
            "verify",
            str(ws),
            "--run-id",
            pid_parent_id,
            "--run-replay",
            "--require-input",
            "--markdown",
            str(ver_pid_md),
            "--json",
            cwd=tmp_path,
        )
        assert ver_pid.returncode == 0, ver_pid.stderr
        ver_pid_json = json.loads(ver_pid.stdout)
        assert ver_pid_json["passed"] is True
        assert ver_pid_json["metrics_verified"] is True
        assert ver_pid_json["ranking_verified"] is True
        assert ver_pid_json["replay_verified"] is True
        assert ver_pid_json["replay_reference"]["verdict"] == "matched"
        assert ver_pid_md.is_file()
        assert _dir_hashes(Path(pid_parent["run_dir"])) == pid_parent_hashes

        pid_child_id = ver_pid_json["replay_reference"]["replay_run_id"]
        pid_out = tmp_path / "exported_pid"
        exp_pid = _run_cli(
            "report",
            "export",
            str(ws),
            "--run-id",
            pid_parent_id,
            "--replay-run-id",
            pid_child_id,
            "--output-dir",
            str(pid_out),
            "--json",
            cwd=tmp_path,
        )
        assert exp_pid.returncode == 0, exp_pid.stderr
        exp_pid_json = json.loads(exp_pid.stdout)
        assert len(exp_pid_json["figures"]) == 2
        assert "T21 离线重放与差异对照" in Path(exp_pid_json["markdown_path"]).read_text(
            encoding="utf-8"
        )

        # 4) --from-json 纯离线重新渲染导出，且 --require-complete-evidence 在缺少真机实测时返回 1。
        reexport_dir = tmp_path / "reexport_from_json"
        reexp = _run_cli(
            "report",
            "export",
            "--from-json",
            exp_pid_json["json_path"],
            "--output-dir",
            str(reexport_dir),
            "--json",
            cwd=tmp_path,
        )
        assert reexp.returncode == 0, reexp.stderr
        strict_ver = _run_cli(
            "report",
            "verify",
            "--report",
            str(reexport_dir / "report.json"),
            "--require-complete-evidence",
            "--json",
            cwd=tmp_path,
        )
        assert strict_ver.returncode == 1
        assert json.loads(strict_ver.stdout)["verdict"] == "incomplete_evidence"

        # 5) 缺失输入材料负例：删除复制父运行的持久化 recording.json，重放阻断并列明补测需求。
        runs_dir = ws / "emberlab" / "runs"
        miss_dir = runs_dir / "run-t22-missing-input"
        shutil.copytree(Path(damp_parent["run_dir"]), miss_dir)
        _rewrite_copied_run_id(miss_dir, "run-t22-missing-input")
        (miss_dir / "input" / "recording.json").unlink()

        miss_ver = _run_cli(
            "report",
            "verify",
            str(ws),
            "--run-id",
            "run-t22-missing-input",
            "--run-replay",
            "--require-input",
            "--json",
            cwd=tmp_path,
        )
        assert miss_ver.returncode == 1
        miss_json = json.loads(miss_ver.stdout)
        assert miss_json["verdict"] == "replay_failed"
        assert miss_json["replay_verified"] is False
        assert any(
            item["code"] == "replay_missing_materials"
            for item in miss_json["retest_requirements"]
        )

        # 6) --from-json 不能与 --with-replay 或 --replay-run-id 共存。
        bad_cli = _run_cli(
            "report",
            "export",
            "--from-json",
            exp_pid_json["json_path"],
            "--with-replay",
            "--output-dir",
            str(tmp_path / "bad_export"),
            "--json",
            cwd=tmp_path,
        )
        assert bad_cli.returncode == 1
        assert "不能与 --with-replay" in bad_cli.stderr
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def test_review_round1_nine_tamper_and_boundary_defects(tmp_path: Path) -> None:
    """回归覆盖第一轮独立审查全部 9 项离线复核篡改与路径穿越缺陷。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=6)
    pid_report = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    )
    pid_out = tmp_path / "pid_base"
    pid_bundle = emberlab.export_report(pid_report, pid_out)
    pid_doc = json.loads(pid_bundle.json_path.read_text(encoding="utf-8"))

    # 1) 删除 pid_tuning 但保留 recommendation_status="recommended" 必须失败。
    d1 = json.loads(json.dumps(pid_doc))
    d1["pid_tuning"] = None
    v1 = emberlab.verify_first_order_pid_report(d1)
    assert v1.passed is False and v1.ranking_verified is False

    # 2) 删除 holdout_validation（PID 与完整阻尼报告均拦截）。
    d2 = json.loads(json.dumps(pid_doc))
    d2["holdout_validation"] = None
    assert emberlab.verify_first_order_pid_report(d2).passed is False

    src_fit, cmap_fit = _make_synthetic_free_decay_source(session_id="r1-dfit", amplitude=32.0)
    run_fit = emberlab.create_run(src_fit, name="r1-dfit")
    io_fit = run_fit.validate_io(
        run_fit.freeze_window(),
        output_channel="disp_mm",
        channel_map=cmap_fit,
        loop_mode="open_loop",
    )
    phys_cfg = emberlab.PhysicalConstraints(
        coordinate_kind="translational",
        inertia_value=0.5,
        inertia_unit="kg",
        inertia_std_error=0.005,
        calibrated=True,
        coordinate_calibrated=True,
        evidence="scale_cal_2026",
    )
    est_phys = run_fit.estimate_damping(io_fit, physical_constraints=phys_cfg)
    src_val, cmap_val = _make_synthetic_free_decay_source(
        session_id="r1-dval", amplitude=32.0, t_offset=0.5, noise_sigma=0.005, seed=91
    )
    run_val = emberlab.create_run(src_val, name="r1-dval")
    io_val = run_val.validate_io(
        run_val.freeze_window(),
        output_channel="disp_mm",
        channel_map=cmap_val,
        loop_mode="open_loop",
    )
    hv_damp = run_val.validate_model(
        est_phys,
        io_val,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.2, max_abs_bias=0.1, unit="mm", source="preregistered://r1-damp"
        ),
    )
    damp_report = emberlab.build_damping_report(est_phys, holdout_validation=hv_damp)
    damp_doc = damp_report.to_dict()

    d2_damp = json.loads(json.dumps(damp_doc))
    d2_damp["holdout_validation"] = None
    assert emberlab.verify_damping_report(d2_damp).passed is False

    # 3) 篡改 holdout_validation.thresholds 远小于实际误差但保留 status='validated' 必须失败。
    d3 = json.loads(json.dumps(pid_doc))
    d3["holdout_validation"]["thresholds"]["max_rmse"] = 1e-9
    d3["holdout_validation"]["thresholds"]["max_abs_bias"] = 1e-9
    assert emberlab.verify_first_order_pid_report(d3).passed is False

    # 4) 篡改 holdout_validation.predicted_output 为全 0（PID 与阻尼均拦截）。
    d4_pid = json.loads(json.dumps(pid_doc))
    d4_pid["holdout_validation"]["predicted_output"] = [0.0] * len(
        d4_pid["holdout_validation"]["predicted_output"]
    )
    assert emberlab.verify_first_order_pid_report(d4_pid).passed is False

    d4_damp = json.loads(json.dumps(damp_doc))
    d4_damp["holdout_validation"]["predicted_output"] = [0.0] * len(
        d4_damp["holdout_validation"]["predicted_output"]
    )
    assert emberlab.verify_damping_report(d4_damp).passed is False

    # 5) 篡改 candidate_table kp 或 tuning controller kp 或三方同步改 kp（保留原轨迹）全部拦截。
    d5a = json.loads(json.dumps(pid_doc))
    d5a["candidate_table"][1]["kp"] = 999.0
    assert emberlab.verify_first_order_pid_report(d5a).passed is False

    d5b = json.loads(json.dumps(pid_doc))
    d5b["pid_tuning"]["candidates"][0]["controller"]["kp"] = 12345.0
    assert emberlab.verify_first_order_pid_report(d5b).passed is False

    d5c = json.loads(json.dumps(pid_doc))
    target_cid = d5c["pid_tuning"]["candidates"][0]["candidate_id"]
    d5c["pid_tuning"]["candidates"][0]["parameters"]["kp"] = 12345.0
    d5c["pid_tuning"]["candidates"][0]["controller"]["kp"] = 12345.0
    d5c["pid_tuning"]["candidates"][0]["simulation"]["controller"]["kp"] = 12345.0
    for row in d5c["candidate_table"]:
        if row["candidate_id"] == target_cid:
            row["kp"] = 12345.0
    assert emberlab.verify_first_order_pid_report(d5c).passed is False

    # 6) 删除导出 JSON 的 figures 或 --no-figures 导出后路径复核必须失败。
    no_fig_bundle = emberlab.export_report(
        pid_report, tmp_path / "pid_no_figs", include_figures=False
    )
    v6a = emberlab.verify_first_order_pid_report(no_fig_bundle.json_path)
    assert v6a.passed is False and v6a.figures_verified is False

    d6 = json.loads(json.dumps(pid_doc))
    d6["figures"] = []
    empty_fig_path = pid_out / "empty_figs.json"
    empty_fig_path.write_text(json.dumps(d6, ensure_ascii=False, indent=2), encoding="utf-8")
    v6b = emberlab.verify_first_order_pid_report(empty_fig_path)
    assert v6b.passed is False and v6b.figures_verified is False

    # 7) 导出文件名路径穿越（json_name / markdown_name）必须拒绝。
    with pytest.raises(ValueError, match="json_name"):
        emberlab.export_report(pid_report, tmp_path / "safe_out", json_name="../../escape.json")
    with pytest.raises(ValueError, match="markdown_name"):
        emberlab.export_report(pid_report, tmp_path / "safe_out", markdown_name="../escape.md")

    # 8) 阻尼 physical_damping 删除/篡改必须拦截。
    d8a = json.loads(json.dumps(damp_doc))
    d8a["estimation"]["physical_damping"] = None
    d8a["estimation"]["physical_damping_rejection_reasons"] = ["missing_physical_constraints"]
    assert emberlab.verify_damping_report(d8a).passed is False

    d8b = json.loads(json.dumps(damp_doc))
    d8b["estimation"]["physical_damping"]["damping_coefficient"] = 888.0
    assert emberlab.verify_damping_report(d8b).passed is False

    # 9) identifiable=True 且 model=None 内部不一致必须拦截。
    d9_damp = json.loads(json.dumps(damp_doc))
    d9_damp["estimation"]["model"] = None
    assert emberlab.verify_damping_report(d9_damp).passed is False

    d9_pid = json.loads(json.dumps(pid_doc))
    d9_pid["identification"]["model"] = None
    assert emberlab.verify_first_order_pid_report(d9_pid).passed is False


def test_review_round2_five_adversarial_defects(tmp_path: Path) -> None:
    """回归覆盖第二轮独立审查全部 5 类对抗篡改缺口与参数删除绕过。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=10)
    pid_report = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    )
    pid_doc = pid_report.to_dict()

    # 1a) 篡改 simulation.setpoint（即使保持其余轨迹不变）必须被闭环复算拦截。
    d1a = json.loads(json.dumps(pid_doc))
    base_sim = d1a["pid_tuning"]["baseline"]["simulation"]
    base_sim["setpoint"] = [base_sim["predicted_output"][-1]] * len(base_sim["setpoint"])
    assert emberlab.verify_first_order_pid_report(d1a).passed is False

    # 1b) 篡改 simulation.timestamps 缩放 0.1 必须被时间网格核对拦截。
    d1b = json.loads(json.dumps(pid_doc))
    d1b["pid_tuning"]["baseline"]["simulation"]["timestamps"] = [
        t * 0.1 for t in d1b["pid_tuning"]["baseline"]["simulation"]["timestamps"]
    ]
    assert emberlab.verify_first_order_pid_report(d1b).passed is False

    # 2) 留出阈值缺项、删除 threshold_checks / overlap / dynamic_evidence 或篡改 observed 均拦截。
    d2a = json.loads(json.dumps(pid_doc))
    del d2a["holdout_validation"]["thresholds"]["max_rmse"]
    assert emberlab.verify_first_order_pid_report(d2a).passed is False

    d2b = json.loads(json.dumps(pid_doc))
    d2b["holdout_validation"]["threshold_checks"] = []
    assert emberlab.verify_first_order_pid_report(d2b).passed is False

    d2c = json.loads(json.dumps(pid_doc))
    d2c["holdout_validation"]["threshold_checks"][0]["observed"] = 0.0
    assert emberlab.verify_first_order_pid_report(d2c).passed is False

    d2d = json.loads(json.dumps(pid_doc))
    d2d["holdout_validation"]["overlap"] = None
    assert emberlab.verify_first_order_pid_report(d2d).passed is False

    d2e = json.loads(json.dumps(pid_doc))
    d2e["holdout_validation"]["dynamic_evidence"] = None
    assert emberlab.verify_first_order_pid_report(d2e).passed is False

    d2f = json.loads(json.dumps(pid_doc))
    d2f["holdout_validation"]["dynamic_evidence"]["passed"] = False
    assert emberlab.verify_first_order_pid_report(d2f).passed is False

    # 3) 跨链路伪造 identification_id / model_validation_id / simulation.model 必须拦截。
    d3a = json.loads(json.dumps(pid_doc))
    d3a["holdout_validation"]["identification_id"] = "id1-forged-000"
    assert emberlab.verify_first_order_pid_report(d3a).passed is False

    d3b = json.loads(json.dumps(pid_doc))
    d3b["pid_tuning"]["candidates"][0]["simulation"]["model_validation_id"] = "val-forged-000"
    assert emberlab.verify_first_order_pid_report(d3b).passed is False

    d3c = json.loads(json.dumps(pid_doc))
    d3c["pid_tuning"]["candidates"][0]["simulation"]["model"]["gain"] = 99.0
    assert emberlab.verify_first_order_pid_report(d3c).passed is False

    # 4) 真机实测缺少 hardware_evidence_ref、抹掉表面字段但深层仍有 sim、或未知 origin 均拦截。
    d4a = json.loads(json.dumps(pid_doc))
    d4a["evidence"]["evidence_origin"] = "real_hardware_measurement"
    d4a["evidence"]["hardware_measured"] = True
    d4a["evidence"]["hardware_evidence_ref"] = None
    d4a["input_summary"]["fit_dataset_id"] = "opaque"
    d4a["input_summary"]["fit_firmware"] = "opaque"
    d4a["reproducibility"]["input_refs"] = []
    assert emberlab.verify_first_order_pid_report(d4a).passed is False

    d4b = json.loads(json.dumps(pid_doc))
    d4b["evidence"]["evidence_origin"] = "real_hardware_measurement"
    d4b["evidence"]["hardware_measured"] = True
    d4b["evidence"]["hardware_evidence_ref"] = "hw-ref-001"
    d4b["input_summary"]["fit_dataset_id"] = "opaque"
    d4b["input_summary"]["fit_firmware"] = "opaque"
    d4b["reproducibility"]["input_refs"] = []
    # 深层 identification.session.firmware 仍含 -sim@，递归扫描必须拦截。
    assert emberlab.verify_first_order_pid_report(d4b).passed is False

    d4c = json.loads(json.dumps(pid_doc))
    d4c["evidence"]["evidence_origin"] = "unknown_origin_value"
    assert emberlab.verify_first_order_pid_report(d4c).passed is False

    # 5) 改写硬约束与 config_snapshot 不一致、删 parameters.kp 或改 resolved_scales 均拦截。
    d5a = json.loads(json.dumps(pid_doc))
    d5a["pid_tuning"]["hard_constraints"]["require_settled"] = False
    d5a["pid_tuning"]["hard_constraints"]["max_overshoot_percent"] = None
    assert emberlab.verify_first_order_pid_report(d5a).passed is False

    d5b = json.loads(json.dumps(pid_doc))
    del d5b["pid_tuning"]["candidates"][0]["parameters"]["kp"]
    assert emberlab.verify_first_order_pid_report(d5b).passed is False

    d5c = json.loads(json.dumps(pid_doc))
    d5c["pid_tuning"]["resolved_objective_scales"]["iae"] = 99999.0
    assert emberlab.verify_first_order_pid_report(d5c).passed is False


def _assert_pid_mutation_rejected(base_doc: dict[str, object], mutate_fn: object) -> None:
    """深拷贝一阶 PID 报告字典、施加篡改并断言离线复核拒绝。"""
    doc = json.loads(json.dumps(base_doc))
    assert callable(mutate_fn)
    mutate_fn(doc)
    res = emberlab.verify_first_order_pid_report(doc)
    assert res.passed is False
    assert res.verdict == "mismatch"


def test_review_round3_five_residual_tamper_defects() -> None:
    """回归覆盖第三轮独立复审全部 5 组残余离线复核缺口。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=8)
    pid_doc = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    ).to_dict()
    assert emberlab.verify_first_order_pid_report(pid_doc).passed is True

    damp_doc = emberlab.build_damping_report(_build_sample_damping_estimation()).to_dict()
    assert emberlab.verify_damping_report(damp_doc).passed is True

    # 1) 证据层双向一致、layer_descriptions、防误导声明与 unverified_evidence 校验。
    for bad_layers in (
        [],
        ["measured"],
        ["fitted", "holdout_prediction", "control_simulation"],
        ["measured", "fitted", "holdout_prediction"],
        ["measured", "fitted", "holdout_prediction", "control_simulation", "bogus"],
        ["measured", "measured", "fitted", "holdout_prediction", "control_simulation"],
    ):
        _assert_pid_mutation_rejected(
            pid_doc,
            lambda d, ly=bad_layers: d["evidence"].__setitem__("evidence_layers_present", ly),
        )
    _assert_pid_mutation_rejected(
        pid_doc, lambda d: d["evidence"].__setitem__("layer_descriptions", {})
    )
    _assert_pid_mutation_rejected(
        pid_doc, lambda d: d["evidence"]["layer_descriptions"].__setitem__("fitted", "   ")
    )
    _assert_pid_mutation_rejected(
        pid_doc,
        lambda d: d["evidence"]["layer_descriptions"].__setitem__("fitted", "篡改为真实硬件实测"),
    )
    _assert_pid_mutation_rejected(
        pid_doc,
        lambda d: d["evidence"].__setitem__(
            "simulation_not_equal_measurement_notice", "可以当作实测"
        ),
    )
    _assert_pid_mutation_rejected(
        pid_doc, lambda d: d["evidence"].__setitem__("unverified_evidence", [])
    )

    damp_empty_layers = json.loads(json.dumps(damp_doc))
    damp_empty_layers["evidence"]["evidence_layers_present"] = []
    assert emberlab.verify_damping_report(damp_empty_layers).passed is False

    # 2) 清空或降级 retest_requirements 不得伪造 verdict='verified'，须拦截并保留推导补测项。
    doc_no_retest = json.loads(json.dumps(pid_doc))
    doc_no_retest["retest_requirements"] = []
    res_no_retest = emberlab.verify_first_order_pid_report(doc_no_retest)
    assert res_no_retest.passed is False
    assert res_no_retest.verdict == "mismatch"
    assert any(
        r.code == "plant_real_hardware_measurement" for r in res_no_retest.retest_requirements
    )

    doc_downgrade = json.loads(json.dumps(pid_doc))
    doc_downgrade["retest_requirements"][0]["priority"] = "recommended"
    assert emberlab.verify_first_order_pid_report(doc_downgrade).passed is False

    # 3) 可选阈值类型校验 + threshold_checks 多余/重复项拦截（删除 min_r2 但留 r2 项或改字符串）。
    def _set_both_opt(d: dict[str, object], key: str, val: object) -> None:
        d["holdout_validation"]["thresholds"][key] = val  # type: ignore[index]
        d["reproducibility"]["config_snapshot"]["holdout_thresholds"][key] = val  # type: ignore[index]

    _assert_pid_mutation_rejected(pid_doc, lambda d: _set_both_opt(d, "min_r2", None))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _set_both_opt(d, "min_r2", "bad"))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _set_both_opt(d, "min_dynamic_std", "bad"))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _set_both_opt(d, "max_abs_error", -1.0))
    _assert_pid_mutation_rejected(
        pid_doc,
        lambda d: d["holdout_validation"]["threshold_checks"].append(
            dict(d["holdout_validation"]["threshold_checks"][0])
        ),
    )

    # 4) 重叠泄漏报告翻转 overlap 布尔为 False 但保留区间与 reasons 必须拦截。
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="overlap-r3")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ov_ident = fit_run.identify_first_order(fit_io)
    ov_val = fit_run.validate_model(
        ov_ident,
        fit_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=0.6, max_abs_bias=0.25, unit="degC", source="preregistered://overlap-r3"
        ),
    )
    ov_doc = emberlab.build_first_order_pid_report(ov_ident, holdout_validation=ov_val).to_dict()
    assert emberlab.verify_first_order_pid_report(ov_doc).passed is True
    ov_flip = json.loads(json.dumps(ov_doc))
    ov_flip["holdout_validation"]["overlap"]["overlap_detected"] = False
    ov_flip["holdout_validation"]["overlap"]["leakage_detected"] = False
    assert emberlab.verify_first_order_pid_report(ov_flip).passed is False

    # 5a) 仅基线路径候选表全字段校验。
    base_only_doc = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_baseline=tuning.baseline.simulation
    ).to_dict()
    assert emberlab.verify_first_order_pid_report(base_only_doc).passed is True
    base_row = base_only_doc["candidate_table"][0]
    for field, bad_val in (
        ("feasible", not base_row["feasible"]),
        ("rank", 99),
        ("rank_with_baseline", 99),
        ("iae", 123456.0),
        ("settled", not base_row["settled"]),
        ("elimination_reasons", ["伪造"]),
        ("beats_baseline", True),
        ("improvement_summary", "伪造改进"),
    ):
        _assert_pid_mutation_rejected(
            base_only_doc,
            lambda d, k=field, v=bad_val: d["candidate_table"][0].__setitem__(k, v),
        )

    # 5b) 完整整定路径候选表扩展字段校验（文本/状态/目标值/违约/淘汰原因）。
    for field, bad_val in (
        ("elimination_reasons", ["伪造淘汰"]),
        ("constraint_violations", [{"code": "fake"}]),
        ("generation_stage", "forged_stage"),
        ("simulation_status", "failed"),
        ("stability_status", "unstable"),
        ("settling_status_reason", "forged_reason"),
        ("improvement_summary", "伪造显著更优"),
        ("is_baseline", True),
        ("objective_values", {"iae": 99999.0}),
        ("metric_deltas_vs_baseline", {"iae": -99999.0}),
    ):
        _assert_pid_mutation_rejected(
            pid_doc,
            lambda d, k=field, v=bad_val: d["candidate_table"][1].__setitem__(k, v),
        )


def _scrub_overlap_block(doc: dict[str, object], *, rewrite_fit_ids: bool = False) -> None:
    """将 holdout_validation.overlap 洗白为无重叠状态，可选同步改写顶层 fit_* ID。"""
    hv = doc["holdout_validation"]
    assert isinstance(hv, dict)
    hv["overlap"] = {
        "independent_runs": True,
        "same_source_stream": False,
        "overlap_detected": False,
        "leakage_detected": False,
        "overlap_scope": "none",
        "fit_time_range": None,
        "validation_time_range": None,
        "fit_effective_span": None,
        "validation_effective_span": None,
        "overlap_interval": None,
        "reasons": [],
        "summary": "伪造无重叠",
    }
    if rewrite_fit_ids:
        hv["fit_io_validation_id"] = "x-fit-io"
        hv["fit_window_snapshot_id"] = "x-fit-win"


def _weaken_origin_to_recorded(doc: dict[str, object]) -> None:
    """将模拟报告降级标为 recorded_unverified_hardware 并同步改写 measured 层描述。"""
    ev = doc["evidence"]
    assert isinstance(ev, dict)
    ev["evidence_origin"] = "recorded_unverified_hardware"
    ev["layer_descriptions"]["measured"] = (
        "录制数据观测序列（尚未附真机采集证明，不得标为已真机实测）。"
    )


def test_review_round4_overlap_scrub_tandem_and_origin_defects() -> None:
    """回归覆盖第四轮独立复审全部 4 组缺口：overlap 洗白、双改/双删、模拟降级与空壳补测。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=8)
    pid_doc = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    ).to_dict()
    damp_doc = emberlab.build_damping_report(_build_sample_damping_estimation()).to_dict()
    assert emberlab.verify_first_order_pid_report(pid_doc).passed is True
    assert emberlab.verify_damping_report(damp_doc).passed is True

    # 1) 同运行与跨运行同数据源重叠报告洗白 overlap 块（含同步改顶层 ID）必须拦截。
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r4-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ov_ident = fit_run.identify_first_order(fit_io)
    thresh = emberlab.ValidationThresholds(
        max_rmse=0.6, max_abs_bias=0.25, unit="degC", source="preregistered://ov-r4"
    )
    same_run_doc = emberlab.build_first_order_pid_report(
        ov_ident, holdout_validation=fit_run.validate_model(ov_ident, fit_io, thresholds=thresh)
    ).to_dict()
    assert emberlab.verify_first_order_pid_report(same_run_doc).passed is True
    _assert_pid_mutation_rejected(same_run_doc, lambda d: _scrub_overlap_block(d))
    _assert_pid_mutation_rejected(
        same_run_doc, lambda d: _scrub_overlap_block(d, rewrite_fit_ids=True)
    )

    cross_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r4-cross")
    cross_io = cross_run.validate_io(
        cross_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    cross_doc = emberlab.build_first_order_pid_report(
        ov_ident, holdout_validation=cross_run.validate_model(ov_ident, cross_io, thresholds=thresh)
    ).to_dict()
    assert emberlab.verify_first_order_pid_report(cross_doc).passed is True
    _assert_pid_mutation_rejected(cross_doc, lambda d: _scrub_overlap_block(d))
    _assert_pid_mutation_rejected(
        cross_doc, lambda d: _scrub_overlap_block(d, rewrite_fit_ids=True)
    )

    # 2) candidate_table 与 pid_tuning 同步双改或双删 generation_stage / evaluation_order 必须拦截。
    def _tandem_set(d: dict[str, object], key: str, val: object) -> None:
        d["candidate_table"][1][key] = val  # type: ignore[index]
        d["pid_tuning"]["candidates"][0][key] = val  # type: ignore[index]

    def _tandem_del(d: dict[str, object], key: str) -> None:
        d["candidate_table"][1].pop(key, None)  # type: ignore[index]
        d["pid_tuning"]["candidates"][0].pop(key, None)  # type: ignore[index]

    _assert_pid_mutation_rejected(pid_doc, lambda d: _tandem_set(d, "generation_stage", "forged"))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _tandem_set(d, "generation_stage", "baseline"))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _tandem_set(d, "evaluation_order", 999))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _tandem_del(d, "generation_stage"))
    _assert_pid_mutation_rejected(pid_doc, lambda d: _tandem_del(d, "evaluation_order"))

    # 3) 模拟源降级标为 recorded_unverified_hardware（即使同步改 layer_descriptions）必须拦截。
    _assert_pid_mutation_rejected(pid_doc, _weaken_origin_to_recorded)
    damp_weak = json.loads(json.dumps(damp_doc))
    _weaken_origin_to_recorded(damp_weak)
    assert emberlab.verify_damping_report(damp_weak).passed is False

    # 4) 空壳补测说明与空壳 unverified_evidence 必须拦截。
    def _empty_retest_shell(d: dict[str, object]) -> None:
        d["retest_requirements"][0]["category"] = ""  # type: ignore[index]
        d["retest_requirements"][0]["reason"] = ""  # type: ignore[index]
        d["retest_requirements"][0]["suggested_action"] = ""  # type: ignore[index]

    _assert_pid_mutation_rejected(pid_doc, _empty_retest_shell)
    _assert_pid_mutation_rejected(
        pid_doc, lambda d: d["evidence"].__setitem__("unverified_evidence", ["x"])
    )


def _null_ranges_and_scrub_overlap(
    doc: dict[str, object],
    *,
    primary_key: str,
    null_ids: bool = False,
    same_stream: bool = True,
    indep_runs: bool = False,
) -> None:
    """将主拟合块与留出块的时间范围及 overlap 区间置空，用于验证真实 timestamps 反查。"""
    pri = doc[primary_key]
    hv = doc["holdout_validation"]
    assert isinstance(pri, dict) and isinstance(hv, dict)
    pri["time_range"] = None
    hv["fit_time_range"] = None
    hv["validation_time_range"] = None
    if null_ids:
        pri["io_validation_id"] = None
        pri["window_snapshot_id"] = None
        hv["fit_io_validation_id"] = None
        hv["fit_window_snapshot_id"] = None
    hv["overlap"] = {
        "independent_runs": indep_runs,
        "same_source_stream": same_stream,
        "overlap_detected": False,
        "leakage_detected": False,
        "overlap_scope": "none",
        "fit_time_range": None,
        "validation_time_range": None,
        "fit_effective_span": None,
        "validation_effective_span": None,
        "overlap_interval": None,
        "reasons": [],
        "summary": "伪造无重叠",
    }


def _forge_nonoverlap_fit_range(doc: dict[str, object]) -> None:
    """将拟合时间范围同步伪改为 [-2.0, -1.0]（而 timestamps 仍在原区间）。"""
    pri = doc["identification"]
    hv = doc["holdout_validation"]
    assert isinstance(pri, dict) and isinstance(hv, dict)
    pri["time_range"] = [-2.0, -1.0]
    hv["fit_time_range"] = [-2.0, -1.0]
    ov = hv["overlap"]
    assert isinstance(ov, dict)
    ov["fit_time_range"] = [-2.0, -1.0]
    ov["fit_effective_span"] = [-2.0, -1.0]
    ov["overlap_interval"] = None
    ov["reasons"] = []
    ov["overlap_scope"] = "none"
    ov["overlap_detected"] = False
    ov["leakage_detected"] = False


def test_review_round5_overlap_null_fake_range_and_unverified_text_defects() -> None:
    """回归覆盖第五轮独立复审缺口：置空/伪造 overlap 区间、误导未验证据文本与重复补测项。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=8)
    pid_doc = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    ).to_dict()
    damp_est = _build_sample_damping_estimation()
    damp_doc = emberlab.build_damping_report(damp_est).to_dict()

    # 1) 同运行与跨运行同源重叠：置空全部时间范围/ID、伪改非重叠 fit 区间、删 fit_session 均拦截。
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r5-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ov_ident = fit_run.identify_first_order(fit_io)
    thresh = emberlab.ValidationThresholds(
        max_rmse=0.6, max_abs_bias=0.25, unit="degC", source="preregistered://ov-r5"
    )
    same_doc = emberlab.build_first_order_pid_report(
        ov_ident, holdout_validation=fit_run.validate_model(ov_ident, fit_io, thresholds=thresh)
    ).to_dict()
    _assert_pid_mutation_rejected(
        same_doc,
        lambda d: _null_ranges_and_scrub_overlap(
            d, primary_key="identification", null_ids=True, same_stream=True, indep_runs=False
        ),
    )
    _assert_pid_mutation_rejected(
        same_doc, lambda d: d["holdout_validation"].__setitem__("fit_session", None)
    )

    cross_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r5-cross")
    cross_io = cross_run.validate_io(
        cross_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    cross_doc = emberlab.build_first_order_pid_report(
        ov_ident, holdout_validation=cross_run.validate_model(ov_ident, cross_io, thresholds=thresh)
    ).to_dict()
    _assert_pid_mutation_rejected(
        cross_doc,
        lambda d: _null_ranges_and_scrub_overlap(
            d, primary_key="identification", null_ids=False, same_stream=True, indep_runs=True
        ),
    )
    _assert_pid_mutation_rejected(cross_doc, _forge_nonoverlap_fit_range)

    # 阻尼同运行重叠置空时间范围同样必须拦截。
    mech_ds = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    mech_run = emberlab.create_run(emberlab.RecordingSource(mech_ds), name="damp-r5-ov")
    mech_io = mech_run.validate_io(
        mech_run.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=_mechanical_channel_map(),
        loop_mode="open_loop",
    )
    d_est = mech_run.estimate_damping(mech_io)
    d_ov = mech_run.validate_model(
        d_est,
        mech_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=2.0, max_abs_bias=1.0, unit="mm", source="preregistered://damp-r5"
        ),
    )
    damp_ov_doc = emberlab.build_damping_report(d_est, holdout_validation=d_ov).to_dict()
    _null_ranges_and_scrub_overlap(
        damp_ov_doc, primary_key="estimation", null_ids=True, same_stream=True, indep_runs=False
    )
    assert emberlab.verify_damping_report(damp_ov_doc).passed is False

    # 2) unverified_evidence 填入“已完成/已实测通过”等误导文本，双报告均拦截。
    for misleading in (
        ["真实硬件实测已完成，闭环仿真已实测通过"],
        ["真实硬件实测已完成", "闭环仿真已实测通过"],
        ["真实硬件MCU已实测仿真闭环完成"],
    ):
        _assert_pid_mutation_rejected(
            pid_doc,
            lambda d, txt=misleading: d["evidence"].__setitem__("unverified_evidence", txt),
        )
        damp_bad = json.loads(json.dumps(damp_doc))
        damp_bad["evidence"]["unverified_evidence"] = list(misleading)
        assert emberlab.verify_damping_report(damp_bad).passed is False

    # 3) 补测需求重复 code 与“无需补测”矛盾表述必须拦截。
    _assert_pid_mutation_rejected(
        pid_doc,
        lambda d: d["retest_requirements"].append(dict(d["retest_requirements"][0])),
    )
    _assert_pid_mutation_rejected(
        pid_doc,
        lambda d: d["retest_requirements"][0].__setitem__("reason", "真实硬件实测已完成无需补测"),
    )


def _forge_validation_provenance_and_scrub(doc: dict[str, object]) -> None:
    """将 holdout_validation 全部留出侧溯源改写为假独立源并清洗 overlap 布尔与原因。"""
    hv = doc["holdout_validation"]
    assert isinstance(hv, dict)
    hv["run_id"] = "run-forged-indep-999"
    hv["validation_io_id"] = "io-forged-indep-999"
    hv["validation_window_snapshot_id"] = "win-forged-indep-999"
    hv["validation_dataset_id"] = "ds-forged-indep-999"
    hv["validation_source_ref"] = "recording://forged-indep-999.json"
    hv["validation_session"] = {
        "session_id": "sess-forged-indep-999",
        "source_id": "recording://forged-indep-999",
        "source_kind": "recording",
        "version": "1",
        "clock_source": "device_monotonic",
        "time_unit": "s",
        "firmware": "fw-sim@1.0",
        "status": "closed",
        "boundaries": [],
    }
    ov = hv["overlap"]
    assert isinstance(ov, dict)
    ov["independent_runs"] = True
    ov["same_source_stream"] = False
    ov["overlap_detected"] = False
    ov["leakage_detected"] = False
    ov["overlap_scope"] = "none"
    ov["overlap_interval"] = None
    ov["reasons"] = []


def test_review_round6_provenance_extra_unverified_retest_and_interval_defects() -> None:
    """回归覆盖第六轮独立复审全部 4 组缺口：留出溯源改写、额外未验证据、补测文本与交集值。"""
    ident, validation, tuning = _build_sample_thermal_chain(budget=8)
    pid_doc = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning
    ).to_dict()
    damp_doc = emberlab.build_damping_report(_build_sample_damping_estimation()).to_dict()

    # 1) 跨运行同源重叠改写全部 validation 侧溯源字段并清洗 overlap 必须拦截（含阻尼路径）。
    cmap = _thermal_channel_map()
    fit_ds = emberlab.load_recording(emberlab.sample_thermal_step_fit_recording_path())
    fit_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r6-fit")
    fit_io = fit_run.validate_io(
        fit_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    ov_ident = fit_run.identify_first_order(fit_io)
    cross_run = emberlab.create_run(emberlab.RecordingSource(fit_ds), name="ov-r6-cross")
    cross_io = cross_run.validate_io(
        cross_run.freeze_window(),
        input_channel="heater_pwm_ccr",
        output_channel="block_temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    thresh = emberlab.ValidationThresholds(
        max_rmse=0.6, max_abs_bias=0.25, unit="degC", source="preregistered://ov-r6"
    )
    cross_doc = emberlab.build_first_order_pid_report(
        ov_ident, holdout_validation=cross_run.validate_model(ov_ident, cross_io, thresholds=thresh)
    ).to_dict()
    assert emberlab.verify_first_order_pid_report(cross_doc).passed is True
    _assert_pid_mutation_rejected(cross_doc, _forge_validation_provenance_and_scrub)

    # 阻尼跨运行同源重叠同样改写留出溯源并清洗 overlap 必须拦截。
    mech_ds = emberlab.load_recording(emberlab.sample_mechanical_decay_recording_path())
    m_fit = emberlab.create_run(emberlab.RecordingSource(mech_ds), name="damp-r6-fit")
    m_fit_io = m_fit.validate_io(
        m_fit.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=_mechanical_channel_map(),
        loop_mode="open_loop",
    )
    d_est = m_fit.estimate_damping(m_fit_io)
    m_val = emberlab.create_run(emberlab.RecordingSource(mech_ds), name="damp-r6-val")
    m_val_io = m_val.validate_io(
        m_val.freeze_window(),
        output_channel="slider_disp_enc",
        channel_map=_mechanical_channel_map(),
        loop_mode="open_loop",
    )
    d_ov = m_val.validate_model(
        d_est,
        m_val_io,
        thresholds=emberlab.ValidationThresholds(
            max_rmse=2.0, max_abs_bias=1.0, unit="mm", source="preregistered://damp-r6"
        ),
    )
    damp_cross_doc = emberlab.build_damping_report(d_est, holdout_validation=d_ov).to_dict()
    assert emberlab.verify_damping_report(damp_cross_doc).passed is True
    damp_forged = json.loads(json.dumps(damp_cross_doc))
    _forge_validation_provenance_and_scrub(damp_forged)
    assert emberlab.verify_damping_report(damp_forged).passed is False

    # 2) unverified_evidence 保留规范条目但追加额外误导条目，双报告均拦截。
    for extra_msg in (
        "未经验证的仿真结果等同于真实硬件实测表现。",
        "本次仿真结果虽未经过真实硬件验证，但可直接当作真实实测数据使用。",
        "未经真实硬件验证，闭环仿真响应可视为实测闭环响应。",
        "缺少真实硬件数据，但仿真闭环结果就是实测结果。",
    ):
        _assert_pid_mutation_rejected(
            pid_doc,
            lambda d, msg=extra_msg: d["evidence"]["unverified_evidence"].append(msg),
        )
        damp_extra = json.loads(json.dumps(damp_doc))
        damp_extra["evidence"]["unverified_evidence"].append(extra_msg)
        assert emberlab.verify_damping_report(damp_extra).passed is False

    # 3) 补测项 reason/suggested_action 替换为任意“已经完成/不用补测”变体必须拦截。
    for bad_reason in (
        "真实硬件实测已经完成，不用补测。",
        "真实硬件测量已经完成，不必再补测。",
        "已通过真实硬件验证，不需要再做补测。",
    ):
        _assert_pid_mutation_rejected(
            pid_doc,
            lambda d, txt=bad_reason: d["retest_requirements"][0].__setitem__("reason", txt),
        )

    # 4) overlap_interval 伪改为超出真实交集的 [100.0, 200.0] 必须拦截。
    _assert_pid_mutation_rejected(
        cross_doc,
        lambda d: d["holdout_validation"]["overlap"].__setitem__(
            "overlap_interval", [100.0, 200.0]
        ),
    )


def test_legacy_replay_reference_without_integrity_manifest_passes_verification() -> None:
    """回归覆盖旧版 T15 无 integrity.json 重放引用在双报告构建与复核间单源一致。"""
    legacy_ref = emberlab.ReplayReferenceSummary(
        parent_run_id="run-legacy-0001",
        replay_run_id="run-replay-0002",
        verdict="matched",
        parent_status="completed",
        replay_status="completed",
        code_executed=True,
        within_tolerance=True,
        materials_complete=True,
        materials_intact=True,
        integrity_manifest_present=False,
        integrity_verified=False,
        hardware_access_allowed=False,
        blocked_hardware_attempts=0,
        numeric_comparison_count=128,
        value_difference_count=0,
        input_diff=None,
        config_diff=None,
        version_diff=None,
        figure_diff=None,
        missing_items=(),
        tampered_items=(),
        warnings=("父运行缺少 integrity.json，仅按旧版材料校验。",),
        summary="旧版运行离线重放一致（无 integrity.json）。",
    )

    damp_rep = emberlab.build_damping_report(
        _build_sample_damping_estimation(), replay_reference=legacy_ref
    )
    damp_ver = emberlab.verify_damping_report(damp_rep.to_dict())
    assert damp_ver.passed is True, damp_ver.mismatches
    assert any(
        r.code == "replay_legacy_missing_integrity_manifest" and r.priority == "recommended"
        for r in damp_ver.retest_requirements
    )

    ident, validation, tuning = _build_sample_thermal_chain(budget=8)
    pid_rep = emberlab.build_first_order_pid_report(
        ident, holdout_validation=validation, pid_tuning=tuning, replay_reference=legacy_ref
    )
    pid_ver = emberlab.verify_first_order_pid_report(pid_rep.to_dict())
    assert pid_ver.passed is True, pid_ver.mismatches
    assert any(
        r.code == "replay_legacy_missing_integrity_manifest" and r.priority == "recommended"
        for r in pid_ver.retest_requirements
    )
