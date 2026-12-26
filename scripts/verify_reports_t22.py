"""T22 / A6 / A7 / A11 / A13 隔离工程真实 CLI 报告导出与离线重放验证脚本（零真机、零真实凭据）。"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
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

import emberlab
from emberlab.kernel_backend import runtime_dir_path, stop_backend


def _utc_now() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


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


def _write_scripts(ws: Path, holdout_run_id: str) -> tuple[Path, Path]:
    """在隔离工程 scripts 目录写入阻尼报告与一阶模型 PID 对照报告分析脚本。"""
    damp_script = ws / "emberlab" / "scripts" / "t22_damping_report.py"
    damp_script.write_text(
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
        "    source_ref='memory://mech-t22.toml',\n"
        ")\n"
        "run = emberlab_ctx.create_run(name='t22-verify-damping')\n"
        "io_res = run.validate_io(\n"
        "    run.freeze_window(), output_channel='slider_disp_enc',\n"
        "    channel_map=cmap, loop_mode='open_loop',\n"
        ")\n"
        "est = run.estimate_damping(io_res)\n"
        "report = emberlab.build_damping_report(est)\n"
        "emberlab.record_report_in_run(emberlab_ctx, report)\n",
        encoding="utf-8",
    )

    pid_script = ws / "emberlab" / "scripts" / "t22_pid_report.py"
    pid_script.write_text(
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
        "    source_ref='memory://thermal-t22.toml',\n"
        ")\n"
        "fit_run = emberlab_ctx.create_run(name='t22-verify-thermal-fit')\n"
        "fit_io = fit_run.validate_io(\n"
        "    fit_run.freeze_window(), input_channel='heater_pwm_ccr',\n"
        "    output_channel='block_temp_adc', channel_map=cmap, loop_mode='open_loop',\n"
        ")\n"
        "ident = fit_run.identify_first_order(fit_io)\n"
        f"val_rec = emberlab.get_run_record(emberlab_ctx.workspace, {holdout_run_id!r})\n"
        "assert val_rec.input.recording_file is not None\n"
        "val_ds = emberlab.load_recording(val_rec.run_dir / val_rec.input.recording_file)\n"
        "val_run = emberlab.create_run(emberlab.RecordingSource(val_ds), name='t22-verify-val')\n"
        "val_io = val_run.validate_io(\n"
        "    val_run.freeze_window(), input_channel='heater_pwm_ccr',\n"
        "    output_channel='block_temp_adc', channel_map=cmap, loop_mode='open_loop',\n"
        ")\n"
        "validation = val_run.validate_model(\n"
        "    ident, val_io,\n"
        "    thresholds=emberlab.ValidationThresholds(\n"
        "        max_rmse=0.6, max_abs_bias=0.25, unit='degC',\n"
        "        source='preregistered://t22-verify', min_r2=0.95,\n"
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
        "emberlab.record_report_in_run(emberlab_ctx, report)\n",
        encoding="utf-8",
    )
    return (damp_script, pid_script)


def _run_verification_in_dir(base: Path) -> dict[str, object]:
    """在隔离临时目录执行阻尼与 PID 报告的固化、停机清缓存重放、导出与复核。"""
    ws = base / "t22_isolated_proj"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        assert _run_cli("init", str(ws), "--json", cwd=ws).returncode == 0
        assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0

        mech_in = ws / "emberlab" / "mech_decay.json"
        fit_in = ws / "emberlab" / "thermal_fit.json"
        val_in = ws / "emberlab" / "thermal_holdout.json"
        shutil.copyfile(emberlab.sample_mechanical_decay_recording_path(), mech_in)
        shutil.copyfile(emberlab.sample_thermal_step_fit_recording_path(), fit_in)
        shutil.copyfile(emberlab.sample_thermal_step_holdout_recording_path(), val_in)
        sub_val = _run_cli(
            "submit",
            str(ws),
            "-c",
            "emberlab_ctx.record_result({'role': 'holdout_input_snapshot'})",
            "--input",
            str(val_in),
            "--name",
            "t22-holdout-input",
            "--json",
            cwd=ws,
        )
        assert sub_val.returncode == 0, sub_val.stderr
        holdout_run_id = json.loads(sub_val.stdout)["run_id"]
        damp_script, pid_script = _write_scripts(ws, holdout_run_id)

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
        damp_hashes = _dir_hashes(Path(damp_parent["run_dir"]))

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
        pid_hashes = _dir_hashes(Path(pid_parent["run_dir"]))

        assert _run_cli("stop", str(ws), "--json", cwd=ws).returncode == 0
        rt_dir = runtime_dir_path(ws)
        if rt_dir.exists():
            _rmtree_with_retry(rt_dir)
        damp_script.unlink()
        mech_in.unlink()
        pid_script.unlink()
        fit_in.unlink()
        val_in.unlink()

        damp_out = base / "out_damping"
        exp_damp = _run_cli(
            "report",
            "export",
            str(ws),
            "--run-id",
            damp_parent["run_id"],
            "--with-replay",
            "--require-input",
            "--output-dir",
            str(damp_out),
            "--json",
            cwd=base,
        )
        assert exp_damp.returncode == 0, exp_damp.stderr
        exp_damp_doc = json.loads(exp_damp.stdout)
        ver_damp = _run_cli(
            "report",
            "verify",
            str(ws),
            "--report",
            exp_damp_doc["json_path"],
            "--run-id",
            damp_parent["run_id"],
            "--replay-run-id",
            exp_damp_doc["replay_reference"]["replay_run_id"],
            "--json",
            cwd=base,
        )
        assert ver_damp.returncode == 0, ver_damp.stderr
        ver_damp_doc = json.loads(ver_damp.stdout)

        pid_out = base / "out_pid"
        exp_pid = _run_cli(
            "report",
            "export",
            str(ws),
            "--run-id",
            pid_parent["run_id"],
            "--with-replay",
            "--require-input",
            "--output-dir",
            str(pid_out),
            "--json",
            cwd=base,
        )
        assert exp_pid.returncode == 0, exp_pid.stderr
        exp_pid_doc = json.loads(exp_pid.stdout)
        ver_pid = _run_cli(
            "report",
            "verify",
            str(ws),
            "--report",
            exp_pid_doc["json_path"],
            "--run-id",
            pid_parent["run_id"],
            "--replay-run-id",
            exp_pid_doc["replay_reference"]["replay_run_id"],
            "--json",
            cwd=base,
        )
        assert ver_pid.returncode == 0, ver_pid.stderr
        ver_pid_doc = json.loads(ver_pid.stdout)

        # 篡改防线抽检：伪装模拟为真机实测必须拦截。
        tampered = json.loads(Path(exp_pid_doc["json_path"]).read_text(encoding="utf-8"))
        tampered["evidence"]["evidence_origin"] = "real_hardware_measurement"
        tampered["evidence"]["hardware_measured"] = True
        tampered_path = pid_out / "tampered.json"
        tampered_path.write_text(
            json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tamp_proc = _run_cli(
            "report", "verify", "--report", str(tampered_path), "--json", cwd=base
        )
        assert tamp_proc.returncode == 1
        tamp_doc = json.loads(tamp_proc.stdout)

        assert _dir_hashes(Path(damp_parent["run_dir"])) == damp_hashes
        assert _dir_hashes(Path(pid_parent["run_dir"])) == pid_hashes

        return {
            "schema_version": 1,
            "generated_at": _utc_now(),
            "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python_version": platform.python_version(),
            "hardware_executed": False,
            "real_credentials_used": False,
            "isolated_temp_projects_only": True,
            "passed": True,
            "checks": {
                "damping_report_exported_figures": len(exp_damp_doc["figures"]),
                "damping_replay_verdict": exp_damp_doc["replay_reference"]["verdict"],
                "damping_offline_verify_passed": ver_damp_doc["passed"],
                "damping_evidence_origin": ver_damp_doc["evidence_origin"],
                "damping_retest_count": len(ver_damp_doc["retest_requirements"]),
                "pid_report_exported_figures": len(exp_pid_doc["figures"]),
                "pid_replay_verdict": exp_pid_doc["replay_reference"]["verdict"],
                "pid_offline_verify_passed": ver_pid_doc["passed"],
                "pid_ranking_verified": ver_pid_doc["ranking_verified"],
                "pid_evidence_origin": ver_pid_doc["evidence_origin"],
                "pid_retest_count": len(ver_pid_doc["retest_requirements"]),
                "anti_spoofing_blocked": (
                    not tamp_doc["passed"] and tamp_doc["verdict"] == "mismatch"
                ),
                "parent_runs_sha256_unchanged": True,
                "hardware_accessed": (
                    ver_damp_doc["hardware_accessed"] or ver_pid_doc["hardware_accessed"]
                ),
            },
            "unverified_items": [
                "真实机械教学台与真实 MCU 传感器的实机自由衰减采样与 A11 阻尼报告实测验证。",
                "真实受控教学对象的实机开环辨识、留出验证与人工确认后的台架 PID 闭环实测验证"
                "（A10/A12/A13）。",
                "真实 MCU 实测运行记录在断开硬件并重启后端后的实机 A7 报告重放验收。",
            ],
        }
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def run_verification() -> dict[str, object]:
    """在隔离临时目录内执行完整 T22 CLI 报告导出与离线重放复核并返回脱敏报告。"""
    with tempfile.TemporaryDirectory(prefix="emberlab-t22-verify-") as tmp:
        return _run_verification_in_dir(Path(tmp))


def main() -> int:
    """运行 T22 独立验证脚本并可选写出 JSON 证据文件。"""
    parser = argparse.ArgumentParser(
        description="EmberProbe Lab T22 辨识整定报告与重放隔离验证脚本"
    )
    parser.add_argument("--output", default="", help="可选：输出结构化 JSON 证据路径")
    args = parser.parse_args()
    report = run_verification()
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
