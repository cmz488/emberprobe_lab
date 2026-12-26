"""脚本与临时片段提交、运行固化、快照独立性及失败可追溯测试（T15 / A4 / A6 / A7）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pyarrow.parquet as pq
import pytest

import emberlab
from emberlab.kernel_backend import runtime_dir_path, stop_backend


def _emberlab_exe() -> Path:
    """定位当前虚拟环境安装的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _cli_env() -> dict[str, str]:
    """构造强制 UTF-8 编解码的子进程环境变量。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_cli(
    *args: str,
    cwd: Path,
    input_text: str | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程运行 emberlab CLI 并采集输出。"""
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(),
        input=input_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _dir_file_hashes(root: Path) -> dict[str, str]:
    """计算目录下所有普通文件的相对路径到 SHA-256 的映射，用于验证旧运行未被改动。"""
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


@pytest.fixture
def managed_workspaces() -> Iterator[list[Path]]:
    """跟踪测试中启动的隔离工程，退出时兜底停止后端防止残留进程。"""
    tracked: list[Path] = []
    yield tracked
    for ws in tracked:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def _init_isolated_project(base: Path, name: str, tracked: list[Path]) -> Path:
    """创建并初始化一个隔离测试工程目录并登记自动清理。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    proc = _run_cli("init", str(ws), "--json", cwd=ws)
    assert proc.returncode == 0, proc.stderr
    tracked.append(ws)
    return ws


def test_snippet_and_script_execution_with_authorization_boundaries_and_shared_kernel(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """授权工程可执行临时代码与正式脚本并返回运行标识/输出/异常，越界脚本与未授权目录被拒。"""
    # 1. 未授权工程拒绝提交
    uninit = tmp_path / "uninit_proj"
    uninit.mkdir()
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.submit_snippet(uninit, "x = 1", auto_start=False)

    # 2. 启动隔离授权工程与持久 Kernel
    ws = _init_isolated_project(tmp_path, "proj_submit_basic", managed_workspaces)
    start_status = emberlab.start_backend(ws)
    assert start_status.running is True

    # 3. 越界脚本、符号链接越界脚本、.runtime 内部文件均必须被拒绝
    outside_script = tmp_path / "outside.py"
    outside_script.write_text("print('should not run')\n", encoding="utf-8")
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.submit_script(ws, outside_script)

    if os.name != "nt":
        escape_link = ws / "emberlab" / "scripts" / "escape.py"
        escape_link.symlink_to(outside_script)
        with pytest.raises(emberlab.ProjectAuthorizationError):
            emberlab.submit_script(ws, escape_link)

    runtime_secret = runtime_dir_path(ws) / "backend.json"
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.submit_script(ws, runtime_secret)

    # 4. 临时代码片段执行：返回 run_id、execution_id、stdout、result_text 且共享持久 Kernel 上下文
    snippet_res = emberlab.submit_snippet(
        ws,
        "shared_gain = 3.5\nprint('snippet_ready')\nshared_gain * 2",
        experiment_name="quick-probe",
        config={"note": "ad-hoc check"},
    )
    assert snippet_res.run_id.startswith("run-")
    assert snippet_res.execution_id.startswith("exec-")
    assert snippet_res.mode == "snippet"
    assert snippet_res.status == "completed"
    assert snippet_res.stdout.strip() == "snippet_ready"
    assert snippet_res.result_text == "7.0"
    assert snippet_res.error is None
    assert snippet_res.read_code_snapshot().startswith("shared_gain = 3.5")

    # 5. 正式脚本执行：可读取持久 Kernel 中已定义变量，也可被后续人工 connect 接管查看
    script_path = ws / "emberlab" / "scripts" / "formal_calc.py"
    script_path.write_text(
        "assert 'shared_gain' in globals()\n"
        "formal_output = shared_gain * float(emberlab_ctx.config['factor'])\n"
        "print(f'formal={formal_output:.2f}')\n"
        "emberlab_ctx.record_result({'formal_output': formal_output})\n",
        encoding="utf-8",
    )
    script_res = emberlab.submit_script(
        ws,
        script_path,
        config={"factor": 4},
    )
    assert script_res.run_id != snippet_res.run_id
    assert script_res.mode == "script"
    assert script_res.status == "completed"
    assert script_res.stdout.strip() == "formal=14.00"
    assert script_res.custom_result == {"formal_output": 14.0}
    assert script_res.code.source_path == "emberlab/scripts/formal_calc.py"

    # 人工无 AI 通过 CLI connect 读取正式脚本留在持久 Kernel 中的变量
    connect_chk = _run_cli(
        "connect",
        str(ws),
        "-c",
        "print(f'human_sees={formal_output:.1f}')",
        "--json",
        cwd=ws,
    )
    assert connect_chk.returncode == 0, connect_chk.stderr
    assert json.loads(connect_chk.stdout)["stdout"].strip() == "human_sees=14.0"

    # 6. 临时代码异常返回结构化异常并落盘可追溯
    err_res = emberlab.submit_snippet(
        ws,
        "print('before_boom')\n1 / 0\n",
        experiment_name="snippet-error",
    )
    assert err_res.run_id.startswith("run-")
    assert err_res.status == "failed"
    assert err_res.stdout.strip() == "before_boom"
    assert err_res.error is not None
    assert err_res.error.ename == "ZeroDivisionError"
    assert len(err_res.error.traceback) >= 1


def test_recorded_data_preprocessing_custom_analysis_and_full_solidification(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """使用录制数据执行预处理与自定义分析，完整固化输入/Parquet/代码/配置/依赖与图表。"""
    ws = _init_isolated_project(tmp_path, "proj_solidify_rec", managed_workspaces)
    # 放置测试用录制数据副本和模拟锁文件（不触碰真实仓库与网络）
    input_copy = ws / "emberlab" / "recorded_temp.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_copy)
    original_input_sha = hashlib.sha256(input_copy.read_bytes()).hexdigest()

    lock_file = ws / "emberlab" / "uv.lock"
    lock_file.write_text('version = 1\n# isolated test lockfile\n', encoding="utf-8")
    expected_lock_sha = hashlib.sha256(lock_file.read_bytes()).hexdigest()

    script_path = ws / "emberlab" / "scripts" / "thermal_analysis.py"
    script_path.write_text(
        "import matplotlib.pyplot as plt\n"
        "import numpy as np\n"
        "import emberlab\n\n"
        "run = emberlab_ctx.create_run(name='thermal-preprocess')\n"
        "window = run.freeze_window(channels=['temperature', 'voltage'])\n"
        "temp_series = window.series['temperature']\n"
        "baselined = emberlab.remove_baseline(\n"
        "    temp_series,\n"
        "    mode='first_n',\n"
        "    baseline_samples=int(emberlab_ctx.config['baseline_samples']),\n"
        "    window_snapshot_id=window.snapshot_id,\n"
        ")\n"
        "smoothed = emberlab.moving_average(\n"
        "    temp_series,\n"
        "    window_size=int(emberlab_ctx.config['ma_window']),\n"
        "    causal=True,\n"
        "    window_snapshot_id=window.snapshot_id,\n"
        ")\n"
        "def custom_slope_fn(win, cfg):\n"
        "    arrays = win.series['temperature'].to_numpy()\n"
        "    mask = arrays['valid']\n"
        "    v_ts, v_vals = arrays['timestamps'][mask], arrays['values'][mask]\n"
        "    rate = float((v_vals[-1] - v_vals[0]) / (v_ts[-1] - v_ts[0]))\n"
        "    return {'rise_rate_degc_per_s': rate, 'gain': float(cfg['gain'])}\n\n"
        "custom_res = emberlab.apply_custom_analysis(\n"
        "    window,\n"
        "    custom_slope_fn,\n"
        "    config={'gain': emberlab_ctx.config['gain']},\n"
        ")\n"
        "fig, ax = plt.subplots(figsize=(4, 2.5))\n"
        "ax.plot(baselined.timestamps, baselined.values, label='delta_T')\n"
        "ax.set_xlabel('t (s)')\n"
        "ax.set_ylabel('delta T (degC)')\n"
        "fig_path = emberlab_ctx.save_figure(fig, 'thermal_delta.png', title='温升曲线')\n"
        "plt.close(fig)\n"
        "emberlab_ctx.record_result({\n"
        "    'baseline_offset': baselined.parameters['baseline_offset'],\n"
        "    'delta_max': float(np.nanmax(baselined.values)),\n"
        "    'ma_last': float(smoothed.values[-1]),\n"
        "    'custom_rise_rate': custom_res.outputs['rise_rate_degc_per_s'],\n"
        "    'quality_flags': list(custom_res.quality_flags),\n"
        "    'figure_name': fig_path.name,\n"
        "})\n"
        "print('analysis_done')\n",
        encoding="utf-8",
    )

    cfg_payload = {"baseline_samples": 1, "ma_window": 3, "gain": 1.0}
    proc = _run_cli(
        "submit",
        str(ws),
        "--script",
        str(script_path),
        "--input",
        str(input_copy),
        "--config",
        json.dumps(cfg_payload),
        "--name",
        "thermal-solidify",
        "--auto-start",
        "--json",
        cwd=ws,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["status"] == "completed"
    assert result["mode"] == "script"
    assert result["experiment_name"] == "thermal-solidify"
    assert result["stdout"].strip() == "analysis_done"

    # 1. 核对预登记数值结果：温度 20..30 -> baseline=20, delta_max=10, ma_last=28, rate=20
    custom = result["custom_result"]
    assert custom["baseline_offset"] == pytest.approx(20.0, abs=1e-12)
    assert custom["delta_max"] == pytest.approx(10.0, abs=1e-12)
    assert custom["ma_last"] == pytest.approx(28.0, abs=1e-12)
    assert custom["custom_rise_rate"] == pytest.approx(20.0, abs=1e-12)
    assert "missing" in custom["quality_flags"]
    assert "invalid" in custom["quality_flags"]

    # 2. 核对完整落盘材料（代码、配置、依赖、输入 JSON + Parquet、日志、图表）
    run_dir = Path(result["run_dir"])
    assert run_dir.is_dir()
    assert (run_dir / "metadata.json").is_file()
    assert (run_dir / "results.json").is_file()
    assert (run_dir / "snapshot" / "code.py").is_file()
    assert (run_dir / "snapshot" / "config.json").is_file()
    assert (run_dir / "snapshot" / "lab.toml").is_file()
    assert (run_dir / "snapshot" / "channels.toml").is_file()
    assert (run_dir / "snapshot" / "dependencies.json").is_file()
    assert (run_dir / "snapshot" / "uv.lock").is_file()
    assert (run_dir / "logs" / "stdout.txt").is_file()
    assert (run_dir / "logs" / "stderr.txt").is_file()
    assert (run_dir / "logs" / "execution.json").is_file()

    # 核对依赖快照
    deps = result["dependencies"]
    assert deps["lockfile_sha256"] == expected_lock_sha
    assert deps["emberprobe_lab_version"]
    for pkg in ("numpy", "scipy", "ipykernel", "jupyter-client", "pyarrow", "matplotlib"):
        assert pkg in deps["core_packages"]
        assert deps["core_packages"][pkg] is not None
    deps_file_data = json.loads((run_dir / "snapshot" / "dependencies.json").read_text("utf-8"))
    assert deps_file_data["installed_package_count"] >= 8

    # 核对输入固化（JSON 副本 + Parquet 数值存档 + 会话与固件边界）
    inp = result["input"]
    assert inp["present"] is True
    assert inp["dataset_id"] == "sample-thermal-recording-v1"
    assert inp["session_id"] == "rec-thermal-001"
    assert inp["firmware"] == "stm32f4-thermal-demo@0.1.0"
    assert inp["clock_source"] == "device_monotonic"
    assert inp["time_unit"] == "s"
    assert inp["time_range"] == [0.0, 0.5]
    assert inp["recording_sha256"] == original_input_sha
    assert inp["sample_count"] == 12
    assert inp["valid_count"] == 10
    assert inp["missing_count"] == 1

    parquet_path = run_dir / "input" / "data.parquet"
    assert parquet_path.is_file()
    table = pq.read_table(parquet_path)
    assert table.num_rows == 12
    assert set(table.column_names) >= {
        "batch_seq",
        "channel_id",
        "timestamp",
        "value_float",
        "value_raw_json",
        "valid",
        "missing",
    }

    # 核对静态图表产物
    assert len(result["figures"]) == 1
    fig_entry = result["figures"][0]
    assert fig_entry["path"] == "figures/thermal_delta.png"
    assert fig_entry["title"] == "温升曲线"
    fig_bytes = (run_dir / fig_entry["path"]).read_bytes()
    assert fig_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # 删除原输入文件后，已固化的运行输入副本仍完整可校验
    input_copy.unlink()
    saved_rec = run_dir / "input" / "recording.json"
    assert hashlib.sha256(saved_rec.read_bytes()).hexdigest() == original_input_sha


def test_editing_script_produces_independent_snapshots_and_failed_runs_are_traceable(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """编辑脚本后再运行两次快照完全独立且旧运行不可变，失败/语法错误运行同样完整可追溯。"""
    ws = _init_isolated_project(tmp_path, "proj_edit_trace", managed_workspaces)
    emberlab.start_backend(ws)

    input_path = ws / "emberlab" / "rec.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_path)

    script = ws / "emberlab" / "scripts" / "evolving_analysis.py"
    code_v1 = (
        "import emberlab\n"
        "run = emberlab_ctx.create_run(name='v1')\n"
        "win = run.freeze_window(channels=['temperature'])\n"
        "stat = run.compute_statistics(win).statistics['temperature']\n"
        "emberlab_ctx.record_result({'version': 1, 'mean_c': stat.mean})\n"
        "print('run_v1_ok')\n"
    )
    script.write_text(code_v1, encoding="utf-8")

    # 1. 运行版本 1
    run1 = emberlab.submit_script(
        ws,
        script,
        input_path=input_path,
        config={"revision": "v1"},
    )
    assert run1.status == "completed"
    assert run1.custom_result == {"version": 1, "mean_c": pytest.approx(25.0)}
    run1_hashes_before = _dir_file_hashes(run1.run_dir)

    # 2. 原地编辑同一脚本为版本 2 并再次运行
    code_v2 = (
        "import emberlab\n"
        "run = emberlab_ctx.create_run(name='v2')\n"
        "win = run.freeze_window(channels=['temperature'])\n"
        "stat = run.compute_statistics(win).statistics['temperature']\n"
        "emberlab_ctx.record_result({'version': 2, 'mean_k': stat.mean + 273.15})\n"
        "print('run_v2_ok')\n"
    )
    script.write_text(code_v2, encoding="utf-8")

    run2 = emberlab.submit_script(
        ws,
        script,
        input_path=input_path,
        config={"revision": "v2"},
    )
    assert run2.status == "completed"
    assert run2.run_id != run1.run_id
    assert run2.code.sha256 != run1.code.sha256
    assert run2.custom_result == {"version": 2, "mean_k": pytest.approx(298.15)}
    assert run1.read_code_snapshot() == code_v1
    assert run2.read_code_snapshot() == code_v2

    # 验证 run1 目录内全部文件字节级未受任何影响
    assert _dir_file_hashes(run1.run_dir) == run1_hashes_before

    # 3. 编辑脚本引入运行时异常，验证失败执行可追溯且不破坏前两次快照
    code_v3_fail = (
        "print('step_before_failure')\n"
        "raise RuntimeError('sensor calibration invalid')\n"
    )
    script.write_text(code_v3_fail, encoding="utf-8")
    run3 = emberlab.submit_script(
        ws,
        script,
        input_path=input_path,
        config={"revision": "v3_fail"},
    )
    assert run3.status == "failed"
    assert run3.stdout.strip() == "step_before_failure"
    assert run3.error is not None
    assert run3.error.ename == "RuntimeError"
    assert "sensor calibration invalid" in run3.error.evalue
    assert run3.read_code_snapshot() == code_v3_fail
    assert run3.input.present is True
    assert run3.input.dataset_id == "sample-thermal-recording-v1"
    assert run3.config.user_config["revision"] == "v3_fail"

    # 4. 编辑脚本引入语法错误，验证同样落盘可追溯
    code_v4_syntax = "def broken(:\n    pass\n"
    script.write_text(code_v4_syntax, encoding="utf-8")
    run4 = emberlab.submit_script(ws, script, config={"revision": "v4_syntax"})
    assert run4.status == "failed"
    assert run4.error is not None
    assert run4.error.ename == "SyntaxError"
    assert run4.read_code_snapshot() == code_v4_syntax

    assert _dir_file_hashes(run1.run_dir) == run1_hashes_before

    # 5. 通过 SDK 与 CLI 只读查询列表和详情（含停止后端后的离线只读查询，绝不自动执行代码）
    marker = ws / "must_not_run_on_inspect.flag"
    code_v5_side_effect = (
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
    )
    script.write_text(code_v5_side_effect, encoding="utf-8")
    run5 = emberlab.submit_script(ws, script)
    assert marker.is_file()
    marker.unlink()

    emberlab.stop_backend(ws)
    assert emberlab.get_backend_status(ws).running is False

    listed = emberlab.list_runs(ws)
    listed_ids = [item.run_id for item in listed]
    assert {run1.run_id, run2.run_id, run3.run_id, run4.run_id, run5.run_id}.issubset(
        set(listed_ids)
    )

    reloaded_run3 = emberlab.get_run_record(ws, run3.run_id)
    assert reloaded_run3.status == "failed"
    assert reloaded_run3.error is not None
    assert reloaded_run3.error.ename == "RuntimeError"
    assert reloaded_run3.read_code_snapshot() == code_v3_fail

    reloaded_run5 = emberlab.get_run_record(ws, run5.run_id)
    assert reloaded_run5.status == "completed"
    # 打开历史记录绝不自动执行代码
    assert not marker.exists()

    cli_list = _run_cli("runs", str(ws), "--json", cwd=ws)
    assert cli_list.returncode == 0, cli_list.stderr
    cli_items = json.loads(cli_list.stdout)
    assert len(cli_items) >= 5

    cli_detail = _run_cli("runs", str(ws), "--run-id", run3.run_id, "--json", cwd=ws)
    assert cli_detail.returncode == 0, cli_detail.stderr
    detail_json = json.loads(cli_detail.stdout)
    assert detail_json["run_id"] == run3.run_id
    assert detail_json["status"] == "failed"
    assert detail_json["error"]["ename"] == "RuntimeError"
    assert not marker.exists()


def test_timeout_solidification_path_traversal_and_cross_project_isolation(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """超时执行应固化可追溯且 Kernel 恢复；run_id 路径穿越与跨工程脚本访问应被拒绝。"""
    ws_a = _init_isolated_project(tmp_path, "proj_iso_a", managed_workspaces)
    ws_b = _init_isolated_project(tmp_path, "proj_iso_b", managed_workspaces)
    emberlab.start_backend(ws_a)
    emberlab.start_backend(ws_b)

    # 1. 超时执行固化并恢复 Kernel
    timed_out = emberlab.submit_snippet(
        ws_a,
        "import time\nprint('entering_sleep')\ntime.sleep(15)\n",
        experiment_name="timeout-trace",
        timeout_s=0.8,
    )
    assert timed_out.status == "timeout"
    assert timed_out.run_id.startswith("run-")
    assert "entering_sleep" in timed_out.stdout

    reloaded_timeout = emberlab.get_run_record(ws_a, timed_out.run_id)
    assert reloaded_timeout.status == "timeout"

    recovered = emberlab.submit_snippet(ws_a, "print('recovered_ok')")
    assert recovered.status == "completed"
    assert recovered.stdout.strip() == "recovered_ok"

    # 2. run_id 路径穿越必须被拒绝
    with pytest.raises(ValueError, match="run_id"):
        emberlab.get_run_record(ws_a, "../lab.toml")

    # 3. 工程 B 无法执行工程 A 的脚本，且两工程运行目录相互隔离
    script_a = ws_a / "emberlab" / "scripts" / "only_a.py"
    script_a.write_text("print('only_a')\n", encoding="utf-8")
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.submit_script(ws_b, script_a)

    assert len(emberlab.list_runs(ws_a)) >= 2
    assert len(emberlab.list_runs(ws_b)) == 0


def test_experiment_toml_client_api_interrupt_solidification_and_runs_dir_guard(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证 experiment.toml 快照、Client 提交接口、跨进程中断固化与 runs_dir 越界拦截。"""
    import time

    ws = _init_isolated_project(tmp_path, "proj_advanced", managed_workspaces)
    exp_dir = ws / "emberlab" / "experiments" / "step_demo"
    exp_dir.mkdir(parents=True, exist_ok=True)
    exp_toml = exp_dir / "experiment.toml"
    exp_toml.write_text('title = "阶跃分析实验"\nversion = 1\n', encoding="utf-8")
    expected_exp_sha = hashlib.sha256(exp_toml.read_bytes()).hexdigest()

    script_file = exp_dir / "analysis.py"
    script_file.write_text(
        "cfg_copy = emberlab_ctx.config\n"
        "cfg_copy['nested']['k'] = 999\n"
        "assert emberlab_ctx.config['nested']['k'] == 42\n"
        "emberlab_ctx.record_result({'k_seen': emberlab_ctx.config['nested']['k']})\n",
        encoding="utf-8",
    )

    with emberlab.connect_kernel(ws, auto_start=True) as client:
        res = client.submit_script(
            script_file,
            config={"nested": {"k": 42}},
        )
        assert res.status == "completed"
        assert res.custom_result == {"k_seen": 42}
        assert res.config.experiment_toml_snapshot == "snapshot/experiment.toml"
        assert res.config.experiment_toml_sha256 == expected_exp_sha
        assert any(item.run_id == res.run_id for item in client.list_runs())
        assert client.get_run(res.run_id).run_id == res.run_id

    # 跨进程中断 submit 应固化 status=interrupted 与部分 stdout，且保留中断前变量
    marker = ws / "submit_busy.flag"
    long_code = (
        "import pathlib, time\n"
        "kept_before_submit_int = 'alive'\n"
        "print('submit_started', flush=True)\n"
        f"pathlib.Path({str(marker)!r}).write_text('1', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [str(_emberlab_exe()), "submit", str(ws), "-c", long_code, "--json"],
        cwd=ws,
        env=_cli_env(),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file()
        int_proc = _run_cli("interrupt", str(ws), "--json", cwd=ws)
        assert int_proc.returncode == 0, int_proc.stderr
        out_text, err_text = proc.communicate(timeout=10.0)
        assert proc.returncode == 130, err_text
        interrupted_json = json.loads(out_text)
        assert interrupted_json["status"] == "interrupted"
        assert "submit_started" in interrupted_json["stdout"]
        assert interrupted_json["error"]["ename"] == "KeyboardInterrupt"
        reloaded_int = emberlab.get_run_record(ws, interrupted_json["run_id"])
        assert reloaded_int.status == "interrupted"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # 篡改 lab.toml 的 runs_dir 指向 .runtime 或工程外必须被拒绝
    ws_bad = _init_isolated_project(tmp_path, "proj_bad_runs_dir", managed_workspaces)
    lab_toml = ws_bad / "emberlab" / "lab.toml"
    orig_toml = lab_toml.read_text(encoding="utf-8")
    bad_runtime_toml = orig_toml.replace('runs_dir = "runs"', 'runs_dir = ".runtime/sub"')
    lab_toml.write_text(bad_runtime_toml, encoding="utf-8")
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.list_runs(ws_bad)

    bad_escape_toml = orig_toml.replace('runs_dir = "runs"', 'runs_dir = "../../escape"')
    lab_toml.write_text(bad_escape_toml, encoding="utf-8")
    with pytest.raises(emberlab.ProjectAuthorizationError):
        emberlab.list_runs(ws_bad)


def test_input_and_config_workspace_isolation_and_readonly_metadata_hardening(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证跨工程/工程外输入与配置拦截、metadata 越界路径拒判及损坏记录结构化报错。"""
    ws_a = _init_isolated_project(tmp_path, "proj_sec_a", managed_workspaces)
    ws_b = _init_isolated_project(tmp_path, "proj_sec_b", managed_workspaces)
    emberlab.start_backend(ws_b)

    rec_a = ws_a / "emberlab" / "rec_a.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_a)
    outside_rec = tmp_path / "outside_rec.json"
    shutil.copyfile(emberlab.sample_recording_path(), outside_rec)

    # 1. 跨工程与工程外 input_path 均被拒绝
    with pytest.raises(emberlab.ProjectAuthorizationError) as exc_cross:
        emberlab.submit_snippet(ws_b, "print(1)", input_path=rec_a)
    assert exc_cross.value.code == "INPUT_OUT_OF_WORKSPACE"

    with pytest.raises(emberlab.ProjectAuthorizationError) as exc_ext:
        emberlab.submit_snippet(ws_b, "print(1)", input_path=outside_rec)
    assert exc_ext.value.code == "INPUT_OUT_OF_WORKSPACE"

    if os.name != "nt":
        sym_rec = ws_b / "emberlab" / "link_outside.json"
        sym_rec.symlink_to(outside_rec)
        with pytest.raises(emberlab.ProjectAuthorizationError) as exc_sym:
            emberlab.submit_snippet(ws_b, "print(1)", input_path=sym_rec)
        assert exc_sym.value.code == "INPUT_OUT_OF_WORKSPACE"

    # 2. CLI --config 指向工程外文件被拒绝
    outside_cfg = tmp_path / "outside_cfg.json"
    outside_cfg.write_text('{"k": 1}\n', encoding="utf-8")
    cfg_proc = _run_cli(
        "submit",
        str(ws_b),
        "-c",
        "print(1)",
        "--config",
        str(outside_cfg),
        "--json",
        cwd=ws_b,
    )
    assert cfg_proc.returncode == 1
    assert json.loads(cfg_proc.stderr)["error"]["code"] == "CONFIG_OUT_OF_WORKSPACE"

    # 3. 篡改 metadata.json 产物路径指向绝对路径、.. 越界或符号链接均被拒绝
    rec_b = ws_b / "emberlab" / "rec_b.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_b)
    ok_run = emberlab.submit_snippet(ws_b, "print('safe')", input_path=rec_b)
    meta_path = ok_run.run_dir / "metadata.json"
    orig_meta_text = meta_path.read_text(encoding="utf-8")

    for section, key, bad_val in (
        ("code", "snapshot_file", "/etc/hostname"),
        ("code", "snapshot_file", "../../lab.toml"),
        ("dependencies", "snapshot_file", "/etc/hostname"),
        ("input", "manifest_file", "/etc/hostname"),
    ):
        tampered = json.loads(orig_meta_text)
        tampered[section][key] = bad_val
        meta_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(ValueError, match="路径"):
            emberlab.get_run_record(ws_b, ok_run.run_id)

    meta_path.write_text(orig_meta_text, encoding="utf-8")
    if os.name != "nt":
        snap_code = ok_run.run_dir / "snapshot" / "code.py"
        snap_code.unlink()
        snap_code.symlink_to(outside_cfg)
        with pytest.raises(ValueError, match="符号链接"):
            emberlab.get_run_record(ws_b, ok_run.run_id)

    # 4. 损坏的 metadata.json 在 CLI 下返回结构化 JSON 错误，无未捕获 traceback
    corrupt_dir = ws_b / "emberlab" / "runs" / "run-corrupt"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "metadata.json").write_text('{"run_id": "run-corrupt"}\n', encoding="utf-8")
    corrupt_proc = _run_cli("runs", str(ws_b), "--run-id", "run-corrupt", "--json", cwd=ws_b)
    assert corrupt_proc.returncode == 1
    assert "Traceback" not in corrupt_proc.stderr
    corrupt_err = json.loads(corrupt_proc.stderr)
    assert corrupt_err["ok"] is False
    assert "损坏" in corrupt_err["error"]["message"] or "缺少" in corrupt_err["error"]["message"]


def test_prepare_failure_restores_kernel_idle_and_solidifies_or_cleans_up(
    tmp_path: Path,
    managed_workspaces: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准备阶段失败时 Kernel 必须恢复 idle 且不残留半成品，已建目录失败则落盘或清理。"""
    import emberlab.run_store as run_store

    ws = _init_isolated_project(tmp_path, "proj_prep_fail", managed_workspaces)
    emberlab.start_backend(ws)

    # 1. POSIX 非 root 下 runs 目录只读导致 _allocate_run_dir 失败：Kernel 必须回到 idle 且无残留
    runs_dir = ws / "emberlab" / "runs"
    if os.name != "nt" and os.geteuid() != 0:
        runs_dir.chmod(0o555)
        try:
            with pytest.raises(emberlab.BackendOperationError):
                emberlab.submit_snippet(ws, "print('x')")
            st = emberlab.get_backend_status(ws)
            assert st.kernel_state == "idle"
            assert st.active_execution_id is None
            assert emberlab.list_runs(ws) == ()
        finally:
            runs_dir.chmod(0o755)

        recovered = emberlab.submit_snippet(ws, "print('after_ro_ok')")
        assert recovered.status == "completed"
        assert recovered.stdout.strip() == "after_ro_ok"

    # 2. run_dir 已分配后准备阶段抛异常：应落盘可追溯 failed 记录
    ws_unit = _init_isolated_project(tmp_path, "proj_prep_unit", managed_workspaces)
    submission = run_store.validate_submission(ws_unit, mode="snippet", code="x = 1\n")

    def _boom_input(*_args: object, **_kwargs: object) -> object:
        raise OSError("simulated parquet write failure")

    monkeypatch.setattr(run_store, "_snapshot_input_dataset", _boom_input)
    with pytest.raises(run_store.RunPreparationFailedError) as exc_prep:
        run_store.prepare_solidified_run(
            submission,
            backend_id="backend-unit",
            kernel_id="kern-unit",
            kernel_generation=1,
        )
    failed_rec = exc_prep.value.solidified_result
    assert failed_rec.status == "failed"
    assert failed_rec.error is not None
    assert failed_rec.error.ename == "OSError"
    assert emberlab.get_run_record(ws_unit, failed_rec.run_id).status == "failed"

    # 3. 若连 failed 记录都无法落盘，应自动清理半成品目录，不污染 list_runs
    before_count = len(emberlab.list_runs(ws_unit))

    def _boom_finalize(*_args: object, **_kwargs: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(run_store, "finalize_solidified_run", _boom_finalize)
    with pytest.raises(OSError, match="simulated parquet write failure"):
        run_store.prepare_solidified_run(
            submission,
            backend_id="backend-unit",
            kernel_id="kern-unit",
            kernel_generation=1,
        )
    assert len(emberlab.list_runs(ws_unit)) == before_count
    assert len(list((ws_unit / "emberlab" / "runs").iterdir())) == before_count
