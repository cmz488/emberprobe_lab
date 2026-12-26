"""T24 / A9 跨平台安装、启动与固定录制离线重放验证脚本（Linux / Windows 通用，零硬件）。"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import emberlab
from emberlab.kernel_backend import (
    ProjectAuthorizationError,
    runtime_dir_path,
    stop_backend,
)
from emberlab.release_evidence import (
    RELEASE_EVIDENCE_SCHEMA_VERSION,
    canonical_json_sha256,
    normalized_text_sha256,
    parse_platform_replay_evidence,
)

TEMPERATURE_SCRIPT = (
    "import matplotlib.pyplot as plt\n"
    "import emberlab\n\n"
    "run = emberlab_ctx.create_run(name='t24-xplat-temp')\n"
    "win = run.freeze_window(channels=['temperature', 'voltage'])\n"
    "stats = run.compute_statistics(win).statistics\n"
    "t_stat = stats['temperature']\n"
    "v_stat = stats['voltage']\n"
    "ma = emberlab.moving_average(win.series['temperature'], window_size=3)\n"
    "fig, ax = plt.subplots(figsize=(3.2, 2.0))\n"
    "ax.plot(win.series['temperature'].timestamps, win.series['temperature'].values)\n"
    "emberlab_ctx.save_figure(fig, 't24_temp.png', title='T24 跨平台固定录制验证')\n"
    "plt.close(fig)\n"
    "emberlab_ctx.record_result({\n"
    "    'temperature_mean_c': float(t_stat.mean),\n"
    "    'temperature_std_c': float(t_stat.std),\n"
    "    'temperature_min_c': float(t_stat.min),\n"
    "    'temperature_max_c': float(t_stat.max),\n"
    "    'temperature_valid_count': float(t_stat.valid_count),\n"
    "    'voltage_mean_v': float(v_stat.mean),\n"
    "    'voltage_valid_count': float(v_stat.valid_count),\n"
    "    'voltage_missing_count': float(v_stat.missing_count),\n"
    "    'voltage_invalid_count': float(v_stat.invalid_count),\n"
    "    'moving_avg_last_c': float(ma.values[-1]),\n"
    "})\n"
)

DAMPING_SCRIPT = (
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
    "                'evidence': 'optical_encoder_100cnt_per_mm',\n"
    "            }\n"
    "        },\n"
    "    },\n"
    "    source_ref='memory://mech-t24.toml',\n"
    ")\n"
    "run = emberlab_ctx.create_run(name='t24-xplat-damping')\n"
    "io_res = run.validate_io(\n"
    "    run.freeze_window(), output_channel='slider_disp_enc',\n"
    "    channel_map=cmap, loop_mode='open_loop',\n"
    ")\n"
    "est = run.estimate_damping(io_res)\n"
    "report = emberlab.build_damping_report(est)\n"
    "emberlab.record_report_in_run(emberlab_ctx, report)\n"
)

PID_SCRIPT_TEMPLATE = (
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
    "                'evidence': 'ntc_cal_2026',\n"
    "            },\n"
    "        },\n"
    "    },\n"
    "    source_ref='memory://thermal-t24.toml',\n"
    ")\n"
    "fit_run = emberlab_ctx.create_run(name='t24-xplat-thermal-fit')\n"
    "fit_io = fit_run.validate_io(\n"
    "    fit_run.freeze_window(), input_channel='heater_pwm_ccr',\n"
    "    output_channel='block_temp_adc', channel_map=cmap, loop_mode='open_loop',\n"
    ")\n"
    "ident = fit_run.identify_first_order(fit_io)\n"
    "val_rec = emberlab.get_run_record(emberlab_ctx.workspace, __HOLDOUT_RUN_ID__)\n"
    "assert val_rec.input.recording_file is not None\n"
    "val_ds = emberlab.load_recording(val_rec.run_dir / val_rec.input.recording_file)\n"
    "val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name='t24-xplat-val')\n"
    "val_io = val_run.validate_io(\n"
    "    val_run.freeze_window(), input_channel='heater_pwm_ccr',\n"
    "    output_channel='block_temp_adc', channel_map=cmap, loop_mode='open_loop',\n"
    ")\n"
    "validation = val_run.validate_model(\n"
    "    ident, val_io,\n"
    "    thresholds=emberlab.ValidationThresholds(\n"
    "        max_rmse=0.6, max_abs_bias=0.25, unit='degC',\n"
    "        source='preregistered://t24-xplat', min_r2=0.95,\n"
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
    "    search_config=emberlab.PIDSearchConfig(budget=10, seed=2026),\n"
    ")\n"
    "report = emberlab.build_first_order_pid_report(\n"
    "    ident, holdout_validation=validation, pid_tuning=tuning\n"
    ")\n"
    "emberlab.record_report_in_run(emberlab_ctx, report)\n"
)


def _emberlab_exe() -> Path:
    """定位当前锁定虚拟环境中的 emberlab CLI 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(*args: str, cwd: Path, timeout: float = 90.0) -> subprocess.CompletedProcess[str]:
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
    """计算目录下所有普通文件的相对路径 SHA-256 映射。"""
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


def _rmtree_with_retry(path: Path, *, timeout_s: float = 15.0) -> None:
    """兼容 Windows 日志句柄短暂延迟释放的目录树删除，超时后显式报错。"""
    deadline = time.monotonic() + timeout_s
    while path.exists():
        err = _try_rmtree_once(path)
        if err is None:
            return
        if time.monotonic() >= deadline:
            raise err
        time.sleep(0.1)


def _resolve_git_commit() -> str:
    """读取当前仓库或 CI 注入的 Git 提交哈希（不暴露本地路径）。"""
    env_sha = os.environ.get("GITHUB_SHA", "").strip()
    if env_sha:
        return env_sha
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    )
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise RuntimeError("无法获取当前 Git 提交 SHA。")
    return sha


def _resolve_ci_metadata() -> tuple[str, str | None, str | None]:
    """识别普通 GitHub Actions CI 或本地隔离运行环境及脱敏来源信息。"""
    if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        return ("local_isolated", None, None)
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else None
    job_id = os.environ.get("GITHUB_JOB", "test-and-smoke").strip() or "test-and-smoke"
    runner_os = os.environ.get("RUNNER_OS", platform.system()).strip() or platform.system()
    job_name = f"{job_id} ({runner_os})"
    return ("ci_github_actions", run_url, job_name)


def _sanitized_platform_label() -> str:
    """构造不含用户名或主机名的简洁跨平台标识。"""
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def _run_install_and_start_checks(ws: Path) -> dict[str, Any]:
    """执行真实安装版本检查、未初始化诊断、初始化、离线诊断及后端启停检查。"""
    ver_proc = _run_cli("--version", cwd=ws)
    before_proc = _run_cli("doctor", str(ws), "--json", cwd=ws)
    init_proc = _run_cli("init", str(ws), "--json", cwd=ws)
    after_proc = _run_cli("doctor", str(ws), "--json", cwd=ws)
    start_proc = _run_cli("start", str(ws), "--json", cwd=ws)
    status_proc = _run_cli("status", str(ws), "--json", cwd=ws)
    stop_proc = _run_cli("stop", str(ws), "--json", cwd=ws)

    before_doc = json.loads(before_proc.stdout)
    after_doc = json.loads(after_proc.stdout)
    start_doc = json.loads(start_proc.stdout)
    status_doc = json.loads(status_proc.stdout)
    stop_doc = json.loads(stop_proc.stdout)

    return {
        "version_returncode": ver_proc.returncode,
        "cli_version_output": ver_proc.stdout.strip(),
        "doctor_before_init_returncode": before_proc.returncode,
        "doctor_before_init_offline_ready": before_doc["offline_ready"],
        "init_returncode": init_proc.returncode,
        "doctor_after_init_returncode": after_proc.returncode,
        "doctor_after_init_offline_ready": after_doc["offline_ready"],
        "doctor_after_init_online_ready": after_doc["online_ready"],
        "start_returncode": start_proc.returncode,
        "start_backend_state": start_doc["state"],
        "start_kernel_state": start_doc["kernel_state"],
        "status_returncode": status_proc.returncode,
        "status_backend_state": status_doc["state"],
        "status_kernel_generation": status_doc["kernel_generation"],
        "stop_returncode": stop_proc.returncode,
        "stop_new_state": stop_doc["state"],
    }


def _assert_replay_guard_fields(
    case_id: str,
    *,
    replay_verdict: Any,
    within_tolerance: Any,
    code_executed: Any,
    hardware_access_allowed: Any,
    blocked_hardware_attempts: Any,
) -> None:
    """统一断言单条离线重放的匹配结论、代码执行与零硬件访问守卫。"""
    assert replay_verdict == "matched", f"{case_id} 重放结论非 matched：{replay_verdict!r}"
    assert within_tolerance is True, f"{case_id} 未通过容差判定：{within_tolerance!r}"
    assert code_executed is True, f"{case_id} 未实际执行固化代码：{code_executed!r}"
    assert hardware_access_allowed is False, (
        f"{case_id} 离线重放允许硬件访问：{hardware_access_allowed!r}"
    )
    assert blocked_hardware_attempts == 0, (
        f"{case_id} 检测到受阻硬件访问尝试：{blocked_hardware_attempts!r}"
    )


def _stop_and_wipe_runtime(ws: Path) -> None:
    """停止工程后端并带重试清空 .runtime 临时缓存，确保释放 backend.log 句柄。"""
    stop_proc = _run_cli("stop", str(ws), "--json", cwd=ws)
    assert stop_proc.returncode == 0, stop_proc.stdout or stop_proc.stderr
    rt_dir = runtime_dir_path(ws)
    if rt_dir.exists():
        _rmtree_with_retry(rt_dir, timeout_s=15.0)


def _ensure_backend_stopped(ws: Path) -> None:
    """在清理临时目录前显式停止工程后端并等待运行态退出，不静默吞错。"""
    if not (ws / "emberlab").is_dir():
        return
    try:
        stop_result = stop_backend(ws, timeout_s=15.0)
    except ProjectAuthorizationError:
        return
    assert stop_result.state == "stopped", f"后端未正常停止：{stop_result.state}"
    rt_dir = runtime_dir_path(ws)
    if rt_dir.exists():
        _rmtree_with_retry(rt_dir, timeout_s=15.0)


def _run_temperature_replay_case(ws: Path, base: Path) -> dict[str, Any]:
    """执行固定温度录制（recorded_temperature_run.json）固化与脱机重放。"""
    src_path = emberlab.sample_recording_path()
    rec_meta = json.loads(src_path.read_text(encoding="utf-8"))
    rec_sha = canonical_json_sha256(src_path)

    rec_copy = ws / "emberlab" / "t24_temp_rec.json"
    shutil.copyfile(src_path, rec_copy)
    script = ws / "emberlab" / "scripts" / "t24_temp_replay.py"
    script.write_text(TEMPERATURE_SCRIPT, encoding="utf-8", newline="\n")
    script_sha = normalized_text_sha256(TEMPERATURE_SCRIPT)

    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0
    sub_proc = _run_cli(
        "submit",
        str(ws),
        "--script",
        str(script),
        "--input",
        str(rec_copy),
        "--json",
        cwd=ws,
    )
    assert sub_proc.returncode == 0, sub_proc.stdout or sub_proc.stderr
    parent = json.loads(sub_proc.stdout)
    parent_dir = Path(parent["run_dir"])
    hashes_before = _dir_hashes(parent_dir)
    snap_code_sha = normalized_text_sha256(
        (parent_dir / "snapshot" / "code.py").read_text(encoding="utf-8")
    )

    _stop_and_wipe_runtime(ws)
    script.unlink()
    rec_copy.unlink()

    rep_proc = _run_cli(
        "replay",
        str(ws),
        parent["run_id"],
        "--require-input",
        "--require-integrity",
        "--json",
        cwd=base,
    )
    assert rep_proc.returncode == 0, rep_proc.stderr
    rep = json.loads(rep_proc.stdout)
    blocked_count = len(rep["offline_guard"]["blocked_attempts"])
    _assert_replay_guard_fields(
        "temperature_stats_replay",
        replay_verdict=rep["verdict"],
        within_tolerance=rep["within_tolerance"],
        code_executed=rep["code_executed"],
        hardware_access_allowed=rep["offline_guard"]["hardware_access_allowed"],
        blocked_hardware_attempts=blocked_count,
    )
    parent_unchanged = _dir_hashes(parent_dir) == hashes_before
    assert parent_unchanged, "temperature_stats_replay 父运行目录 SHA-256 发生变化"
    replay_results = json.loads((Path(rep["replay_run_dir"]) / "results.json").read_text("utf-8"))
    custom = replay_results["custom_result"]
    _stop_and_wipe_runtime(ws)

    return {
        "case_id": "temperature_stats_replay",
        "dataset_id": rec_meta["dataset_id"],
        "session_id": rec_meta["session"]["session_id"],
        "firmware": rec_meta["session"]["firmware"],
        "evidence_origin": "simulated_recording",
        "recording_canonical_sha256": rec_sha,
        "auxiliary_recording_canonical_sha256": None,
        "script_sha256": script_sha,
        "snapshot_code_sha256": snap_code_sha,
        "parent_run_id": parent["run_id"],
        "replay_run_id": rep["replay_run_id"],
        "parent_dir_sha256_unchanged": parent_unchanged,
        "replay_verdict": rep["verdict"],
        "within_tolerance": rep["within_tolerance"],
        "code_executed": rep["code_executed"],
        "hardware_access_allowed": rep["offline_guard"]["hardware_access_allowed"],
        "blocked_hardware_attempts": blocked_count,
        "report_offline_verify_passed": None,
        "ranking_verified": None,
        "candidate_ranking": [],
        "numeric_outputs": {k: float(v) for k, v in custom.items()},
    }


def _run_damping_report_replay_case(ws: Path, base: Path) -> dict[str, Any]:
    """执行固定机械自由衰减录制（recorded_mechanical_free_decay.json）报告固化与重放。"""
    src_path = emberlab.sample_mechanical_decay_recording_path()
    rec_meta = json.loads(src_path.read_text(encoding="utf-8"))
    rec_sha = canonical_json_sha256(src_path)

    rec_copy = ws / "emberlab" / "t24_mech_decay.json"
    shutil.copyfile(src_path, rec_copy)
    script = ws / "emberlab" / "scripts" / "t24_damping_replay.py"
    script.write_text(DAMPING_SCRIPT, encoding="utf-8", newline="\n")
    script_sha = normalized_text_sha256(DAMPING_SCRIPT)

    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0
    sub_proc = _run_cli(
        "submit",
        str(ws),
        "--script",
        str(script),
        "--input",
        str(rec_copy),
        "--json",
        cwd=ws,
    )
    assert sub_proc.returncode == 0, sub_proc.stdout or sub_proc.stderr
    parent = json.loads(sub_proc.stdout)
    parent_dir = Path(parent["run_dir"])
    hashes_before = _dir_hashes(parent_dir)
    snap_code_sha = normalized_text_sha256(
        (parent_dir / "snapshot" / "code.py").read_text(encoding="utf-8")
    )

    _stop_and_wipe_runtime(ws)
    script.unlink()
    rec_copy.unlink()

    out_dir = base / "t24_out_damping"
    exp_proc = _run_cli(
        "report",
        "export",
        str(ws),
        "--run-id",
        parent["run_id"],
        "--with-replay",
        "--require-input",
        "--require-integrity",
        "--output-dir",
        str(out_dir),
        "--json",
        cwd=base,
    )
    assert exp_proc.returncode == 0, exp_proc.stderr
    exp_doc = json.loads(exp_proc.stdout)
    ver_proc = _run_cli(
        "report",
        "verify",
        str(ws),
        "--report",
        exp_doc["json_path"],
        "--run-id",
        parent["run_id"],
        "--replay-run-id",
        exp_doc["replay_reference"]["replay_run_id"],
        "--json",
        cwd=base,
    )
    assert ver_proc.returncode == 0, ver_proc.stderr
    ver_doc = json.loads(ver_proc.stdout)
    replay_ref = exp_doc["replay_reference"]
    _assert_replay_guard_fields(
        "mechanical_damping_report_replay",
        replay_verdict=replay_ref["verdict"],
        within_tolerance=replay_ref["within_tolerance"],
        code_executed=replay_ref["code_executed"],
        hardware_access_allowed=replay_ref["hardware_access_allowed"],
        blocked_hardware_attempts=replay_ref["blocked_hardware_attempts"],
    )
    assert ver_doc["passed"] is True, ver_doc
    assert ver_doc["hardware_accessed"] is False, ver_doc
    parent_unchanged = _dir_hashes(parent_dir) == hashes_before
    assert parent_unchanged, "mechanical_damping_report_replay 父运行目录 SHA-256 发生变化"
    rep_json = json.loads(Path(exp_doc["json_path"]).read_text(encoding="utf-8"))
    model = rep_json["estimation"]["model"]
    fit = rep_json["estimation"]["fit_metrics"]
    _stop_and_wipe_runtime(ws)

    return {
        "case_id": "mechanical_damping_report_replay",
        "dataset_id": rec_meta["dataset_id"],
        "session_id": rec_meta["session"]["session_id"],
        "firmware": rec_meta["session"]["firmware"],
        "evidence_origin": rep_json["evidence"]["evidence_origin"],
        "recording_canonical_sha256": rec_sha,
        "auxiliary_recording_canonical_sha256": None,
        "script_sha256": script_sha,
        "snapshot_code_sha256": snap_code_sha,
        "parent_run_id": parent["run_id"],
        "replay_run_id": replay_ref["replay_run_id"],
        "parent_dir_sha256_unchanged": parent_unchanged,
        "replay_verdict": replay_ref["verdict"],
        "within_tolerance": replay_ref["within_tolerance"],
        "code_executed": replay_ref["code_executed"],
        "hardware_access_allowed": replay_ref["hardware_access_allowed"],
        "blocked_hardware_attempts": replay_ref["blocked_hardware_attempts"],
        "report_offline_verify_passed": ver_doc["passed"],
        "ranking_verified": None,
        "candidate_ranking": [],
        "numeric_outputs": {
            "damping_ratio": float(model["damping_ratio"]),
            "damped_freq_hz": float(model["damped_frequency"]),
            "natural_freq_hz": float(model["natural_frequency"]),
            "fit_rmse": float(fit["rmse"]),
            "ready_for_tuning": 0.0 if not rep_json["ready_for_tuning"] else 1.0,
        },
    }


def _run_pid_report_replay_case(ws: Path, base: Path) -> dict[str, Any]:
    """执行固定热过程阶跃与留出录制的一阶模型 PID 报告固化、重放与排序复核。"""
    fit_src = emberlab.sample_thermal_step_fit_recording_path()
    val_src = emberlab.sample_thermal_step_holdout_recording_path()
    fit_meta = json.loads(fit_src.read_text(encoding="utf-8"))
    fit_sha = canonical_json_sha256(fit_src)
    val_sha = canonical_json_sha256(val_src)

    fit_copy = ws / "emberlab" / "t24_thermal_fit.json"
    val_copy = ws / "emberlab" / "t24_thermal_holdout.json"
    shutil.copyfile(fit_src, fit_copy)
    shutil.copyfile(val_src, val_copy)

    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0
    sub_val = _run_cli(
        "submit",
        str(ws),
        "-c",
        "emberlab_ctx.record_result({'role': 't24_holdout_snapshot'})",
        "--input",
        str(val_copy),
        "--name",
        "t24-holdout-input",
        "--json",
        cwd=ws,
    )
    assert sub_val.returncode == 0, sub_val.stderr
    holdout_run_id = json.loads(sub_val.stdout)["run_id"]

    # 模板哈希跨平台恒定；实际运行脚本仅注入本次隔离工程的 holdout_run_id。
    template_sha = normalized_text_sha256(PID_SCRIPT_TEMPLATE)
    script_text = PID_SCRIPT_TEMPLATE.replace("__HOLDOUT_RUN_ID__", repr(holdout_run_id))
    script = ws / "emberlab" / "scripts" / "t24_pid_replay.py"
    script.write_text(script_text, encoding="utf-8", newline="\n")

    sub_pid = _run_cli(
        "submit",
        str(ws),
        "--script",
        str(script),
        "--input",
        str(fit_copy),
        "--json",
        cwd=ws,
    )
    assert sub_pid.returncode == 0, sub_pid.stderr
    parent = json.loads(sub_pid.stdout)
    parent_dir = Path(parent["run_dir"])
    hashes_before = _dir_hashes(parent_dir)
    snap_raw = (parent_dir / "snapshot" / "code.py").read_text(encoding="utf-8")
    snap_normalized = snap_raw.replace(repr(holdout_run_id), "__HOLDOUT_RUN_ID__")
    snap_template_sha = normalized_text_sha256(snap_normalized)

    _stop_and_wipe_runtime(ws)
    script.unlink()
    fit_copy.unlink()
    val_copy.unlink()

    out_dir = base / "t24_out_pid"
    exp_proc = _run_cli(
        "report",
        "export",
        str(ws),
        "--run-id",
        parent["run_id"],
        "--with-replay",
        "--require-input",
        "--require-integrity",
        "--output-dir",
        str(out_dir),
        "--json",
        cwd=base,
    )
    assert exp_proc.returncode == 0, exp_proc.stderr
    exp_doc = json.loads(exp_proc.stdout)
    ver_proc = _run_cli(
        "report",
        "verify",
        str(ws),
        "--report",
        exp_doc["json_path"],
        "--run-id",
        parent["run_id"],
        "--replay-run-id",
        exp_doc["replay_reference"]["replay_run_id"],
        "--json",
        cwd=base,
    )
    assert ver_proc.returncode == 0, ver_proc.stderr
    ver_doc = json.loads(ver_proc.stdout)
    replay_ref = exp_doc["replay_reference"]
    _assert_replay_guard_fields(
        "thermal_pid_report_replay",
        replay_verdict=replay_ref["verdict"],
        within_tolerance=replay_ref["within_tolerance"],
        code_executed=replay_ref["code_executed"],
        hardware_access_allowed=replay_ref["hardware_access_allowed"],
        blocked_hardware_attempts=replay_ref["blocked_hardware_attempts"],
    )
    assert ver_doc["passed"] is True, ver_doc
    assert ver_doc["ranking_verified"] is True, ver_doc
    assert ver_doc["hardware_accessed"] is False, ver_doc
    parent_unchanged = _dir_hashes(parent_dir) == hashes_before
    assert parent_unchanged, "thermal_pid_report_replay 父运行目录 SHA-256 发生变化"
    rep_json = json.loads(Path(exp_doc["json_path"]).read_text(encoding="utf-8"))
    model = rep_json["identification"]["model"]
    val_metrics = rep_json["holdout_validation"]["metrics"]
    table = rep_json["candidate_table"]
    ranking = [row["candidate_id"] for row in table]
    baseline_row = next(row for row in table if row["is_baseline"])
    best_row = next(row for row in table if row["rank"] == 1)
    _stop_and_wipe_runtime(ws)

    return {
        "case_id": "thermal_pid_report_replay",
        "dataset_id": fit_meta["dataset_id"],
        "session_id": fit_meta["session"]["session_id"],
        "firmware": fit_meta["session"]["firmware"],
        "evidence_origin": rep_json["evidence"]["evidence_origin"],
        "recording_canonical_sha256": fit_sha,
        "auxiliary_recording_canonical_sha256": val_sha,
        "script_sha256": template_sha,
        "snapshot_code_sha256": snap_template_sha,
        "parent_run_id": parent["run_id"],
        "replay_run_id": replay_ref["replay_run_id"],
        "parent_dir_sha256_unchanged": parent_unchanged,
        "replay_verdict": replay_ref["verdict"],
        "within_tolerance": replay_ref["within_tolerance"],
        "code_executed": replay_ref["code_executed"],
        "hardware_access_allowed": replay_ref["hardware_access_allowed"],
        "blocked_hardware_attempts": replay_ref["blocked_hardware_attempts"],
        "report_offline_verify_passed": ver_doc["passed"],
        "ranking_verified": ver_doc["ranking_verified"],
        "candidate_ranking": ranking,
        "numeric_outputs": {
            "model_gain": float(model["gain"]),
            "model_tau": float(model["time_constant"]),
            "holdout_rmse": float(val_metrics["rmse"]),
            "holdout_bias": float(val_metrics["bias"]),
            "holdout_r2": float(val_metrics["r2"]),
            "baseline_iae": float(baseline_row["iae"]),
            "best_candidate_iae": float(best_row["iae"]),
            "candidate_count": float(len(table)),
        },
    }


def _execute_all_platform_cases(base: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """在隔离临时目录执行本平台安装启动与三组固定录制离线重放。"""
    ws = base / "t24_isolated_proj"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        install_checks = _run_install_and_start_checks(ws)
        (ws / "emberlab" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        temp_case = _run_temperature_replay_case(ws, base)
        damp_case = _run_damping_report_replay_case(ws, base)
        pid_case = _run_pid_report_replay_case(ws, base)
        return (install_checks, [temp_case, damp_case, pid_case])
    finally:
        _ensure_backend_stopped(ws)


def run_cross_platform_verification() -> dict[str, Any]:
    """在隔离临时工程执行本平台安装、启动与三组固定录制离线重放并返回脱敏证据。"""
    exec_env, ci_run_url, ci_job_name = _resolve_ci_metadata()
    tmp_dir = Path(tempfile.mkdtemp(prefix="emberlab-t24-xplat-"))
    try:
        install_checks, replays = _execute_all_platform_cases(tmp_dir)
    finally:
        _rmtree_with_retry(tmp_dir, timeout_s=15.0)

    payload: dict[str, Any] = {
        "schema_version": RELEASE_EVIDENCE_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "os_name": platform.system(),
        "platform_label": _sanitized_platform_label(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "package_name": "emberprobe-lab",
        "package_version": importlib.metadata.version("emberprobe-lab"),
        "git_commit_sha": _resolve_git_commit(),
        "execution_environment": exec_env,
        "ci_run_url": ci_run_url,
        "ci_job_name": ci_job_name,
        "hardware_executed": False,
        "hardware_verified": False,
        "real_credentials_used": False,
        "isolated_temp_projects_only": True,
        "install_and_start": install_checks,
        "replays": replays,
        "passed": True,
    }
    # 写出前自检结构与脱敏合法性。
    parse_platform_replay_evidence(payload)
    return payload


def _configure_stdio_utf8() -> None:
    """将标准输出与错误流切换为 UTF-8，确保 Windows 终端正常输出中文。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    """运行单平台安装、启动与固定录制离线重放验证并写出脱敏 JSON 证据。"""
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(
        description="EmberProbe Lab T24 跨平台安装、启动与固定录制离线重放验证脚本"
    )
    parser.add_argument("--output", type=Path, default=None, help="脱敏 JSON 证据输出路径")
    args = parser.parse_args()

    payload = run_cross_platform_verification()
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
