"""离线重放、容差比对、缺项与篡改检测、零硬件守卫及 T18 权限边界测试（T21 / A7 / A9）。"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

import emberlab
from emberlab._offline_guard import (
    OfflineReplayHardwareBlockedError,
    activate_offline_replay_guard,
    deactivate_offline_replay_guard,
)
from emberlab.bridge import BridgeDescriptor, EmberProbeBridgeProbe
from emberlab.bridge_contract import probe_bridge_realtime_capability
from emberlab.isolation import (
    REDACTED_MARKER,
    BoundaryViolationError,
    ResourceLimitError,
)
from emberlab.kernel_backend import runtime_dir_path, stop_backend
from emberlab.live_stream import HttpBridgeRpcClient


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
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程运行 emberlab CLI 并采集标准输出与错误。"""
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _dir_file_hashes(root: Path) -> dict[str, str]:
    """计算目录下全部普通文件的相对路径到 SHA-256 映射。"""
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _try_rmtree_once(path: Path) -> OSError | None:
    """尝试删除一次目录树，成功返回 None，遇到句柄占用等 OSError 返回异常对象。"""
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return exc
    return None


def _rmtree_with_retry(path: Path, *, timeout_s: float = 5.0) -> None:
    """删除目录树，兼容 Windows 后端刚退出时日志文件句柄延迟释放。"""
    deadline = time.monotonic() + timeout_s
    while path.exists():
        err = _try_rmtree_once(path)
        if err is None:
            return
        if time.monotonic() >= deadline:
            raise err
        time.sleep(0.05)


@pytest.fixture
def managed_workspaces() -> Iterator[list[Path]]:
    """跟踪测试中启动的隔离工程，退出时兜底停止后端防止残留进程。"""
    tracked: list[Path] = []
    yield tracked
    for ws in tracked:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def _init_isolated_project(base: Path, name: str, tracked: list[Path]) -> Path:
    """在临时目录内初始化隔离测试工程并登记自动清理。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    proc = _run_cli("init", str(ws), "--json", cwd=ws)
    assert proc.returncode == 0, proc.stderr
    tracked.append(ws)
    return ws


def test_cli_end_to_end_stop_wipe_cache_delete_sources_and_offline_replay(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """真实 CLI 完整链路：提交->停止后端->清缓存->删原脚本与输入->脱离设备离线重放。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_e2e", managed_workspaces)
    input_copy = ws / "emberlab" / "recorded_temp.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_copy)
    (ws / "emberlab" / "uv.lock").write_text("version = 1\n# isolated lock\n", encoding="utf-8")

    exp_dir = ws / "emberlab" / "experiments" / "thermal_a7"
    exp_dir.mkdir(parents=True, exist_ok=True)
    (exp_dir / "experiment.toml").write_text('title = "A7 离线重放样例"\n', encoding="utf-8")
    script_path = exp_dir / "analyze.py"
    script_path.write_text(
        "import matplotlib.pyplot as plt\n"
        "import numpy as np\n"
        "import emberlab\n\n"
        "run = emberlab_ctx.create_run(name='a7-replay-demo')\n"
        "win = run.freeze_window(channels=['temperature', 'voltage'])\n"
        "temp = win.series['temperature']\n"
        "baselined = emberlab.remove_baseline(\n"
        "    temp,\n"
        "    mode='first_n',\n"
        "    baseline_samples=int(emberlab_ctx.config['baseline_samples']),\n"
        "    window_snapshot_id=win.snapshot_id,\n"
        ")\n"
        "stat = run.compute_statistics(win).statistics['temperature']\n"
        "fig, ax = plt.subplots(figsize=(3.5, 2.2))\n"
        "ax.plot(baselined.timestamps, baselined.values)\n"
        "emberlab_ctx.save_figure(fig, 'temp_curve.png', title='温升曲线')\n"
        "plt.close(fig)\n"
        "emberlab_ctx.record_result({\n"
        "    'mean_c': stat.mean,\n"
        "    'delta_max': float(np.nanmax(baselined.values)),\n"
        "    'unit': stat.unit,\n"
        "    'valid_count': stat.valid_count,\n"
        "})\n"
        "print(f'done run={emberlab_ctx.run_id}')\n",
        encoding="utf-8",
    )

    # 1. 启动后端并提交原始运行
    start_proc = _run_cli("start", str(ws), "--json", cwd=ws)
    assert start_proc.returncode == 0, start_proc.stderr
    submit_proc = _run_cli(
        "submit",
        str(ws),
        "--script",
        str(script_path),
        "--input",
        str(input_copy),
        "--config",
        json.dumps({"baseline_samples": 1}),
        "--name",
        "thermal-a7",
        "--json",
        cwd=ws,
    )
    assert submit_proc.returncode == 0, submit_proc.stderr
    parent = json.loads(submit_proc.stdout)
    parent_id = parent["run_id"]
    parent_dir = Path(parent["run_dir"])
    assert (parent_dir / "integrity.json").is_file()
    parent_hashes_before = _dir_file_hashes(parent_dir)

    # 2. 停止后端、彻底清空 .runtime 缓存，并删除原脚本/原输入、修改工程 channels.toml
    stop_proc = _run_cli("stop", str(ws), "--json", cwd=ws)
    assert stop_proc.returncode == 0, stop_proc.stderr
    assert emberlab.get_backend_status(ws).running is False
    rt_dir = runtime_dir_path(ws)
    if rt_dir.exists():
        _rmtree_with_retry(rt_dir)
    assert not rt_dir.exists()

    script_path.unlink()
    input_copy.unlink()
    (exp_dir / "experiment.toml").unlink()
    (ws / "emberlab" / "channels.toml").write_text(
        'schema_version = 1\n# 原始提交之后工作区 channels.toml 已被修改\n[channels]\n',
        encoding="utf-8",
    )

    # 3. 脱离设备通过真实 CLI 离线重放（位置参数 <workspace> <run_id>）
    replay_proc = _run_cli(
        "replay",
        str(ws),
        parent_id,
        "--require-input",
        "--json",
        cwd=tmp_path,
    )
    assert replay_proc.returncode == 0, replay_proc.stderr
    rep = json.loads(replay_proc.stdout)
    assert rep["verdict"] == "matched"
    assert rep["within_tolerance"] is True
    assert rep["code_executed"] is True
    assert rep["parent_run_id"] == parent_id
    assert rep["replay_run_id"] != parent_id
    assert rep["replay_status"] == "completed"
    assert rep["offline_guard"]["hardware_access_allowed"] is False
    assert rep["offline_guard"]["bridge_calls_allowed"] is False
    assert rep["offline_guard"]["capture_actions_allowed"] is False
    assert rep["offline_guard"]["hardware_access_detected"] is False
    assert rep["offline_guard"]["blocked_attempts"] == []

    # 验证差异报告包含数据区间、配置、版本、数值和图表核对
    diff = rep["diff"]
    assert diff["within_tolerance"] is True
    assert diff["input_diff"]["matched"] is True
    assert diff["input_diff"]["parent_time_range"] == [0.0, 0.5]
    assert diff["config_diff"]["matched"] is True
    assert diff["config_diff"]["channels_toml_matched"] is True
    assert diff["version_diff"]["python_matched"] is True
    assert len(diff["numeric_comparisons"]) >= 3
    assert all(item["within_tolerance"] for item in diff["numeric_comparisons"])
    assert diff["figure_diff"]["missing_figures"] == []

    # 验证旧运行目录全部文件字节级 SHA-256 零变动
    assert _dir_file_hashes(parent_dir) == parent_hashes_before

    # 验证新运行独立目录与 replay_report.json / integrity.json 均完整落盘
    new_dir = Path(rep["replay_run_dir"])
    assert new_dir != parent_dir
    assert (new_dir / "replay_report.json").is_file()
    assert (new_dir / "integrity.json").is_file()
    assert (new_dir / "figures" / "temp_curve.png").is_file()

    # 4. 验证单参数 cwd 用法（emberlab replay <run_id>）与人类可读文本输出
    text_proc = _run_cli("replay", parent_id, cwd=ws)
    assert text_proc.returncode == 0, text_proc.stderr
    assert "重放结论：matched" in text_proc.stdout
    assert parent_id in text_proc.stdout

    # 5. 验证 emberlab runs 可同时列出父子运行且展示父标识，不与既有命令冲突
    runs_proc = _run_cli("runs", str(ws), "--json", cwd=ws)
    assert runs_proc.returncode == 0, runs_proc.stderr
    runs_list = json.loads(runs_proc.stdout)
    by_id = {item["run_id"]: item for item in runs_list}
    assert parent_id in by_id
    assert rep["replay_run_id"] in by_id
    assert by_id[parent_id]["parent_run_id"] is None
    assert by_id[rep["replay_run_id"]]["parent_run_id"] == parent_id

    help_proc = _run_cli("--help", cwd=ws)
    assert help_proc.returncode == 0
    for cmd in ("init", "doctor", "start", "status", "stop", "submit", "runs", "replay"):
        assert cmd in help_proc.stdout


def test_replay_tolerance_pass_exceeded_isolated_namespace_and_client_api(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证预登记容差通过与超容差拒判、单字段容差覆盖及独立命名空间不依赖内存对象。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_tol", managed_workspaces)
    script = ws / "emberlab" / "scripts" / "drift_case.py"
    script.write_text(
        "drift = 1e-4 if emberlab_ctx.is_replay else 0.0\n"
        "emberlab_ctx.record_result({\n"
        "    'gain': 2.0 + drift,\n"
        "    'tau_s': 0.5,\n"
        "    'unit': 'degC/V',\n"
        "})\n",
        encoding="utf-8",
    )

    with emberlab.connect_kernel(ws, auto_start=True) as client:
        parent = client.submit_script(script)
        assert parent.status == "completed"

        # 1. 在预登记容差内（abs_tol=1e-3 > 1e-4）应通过
        pass_res = client.replay_run(
            parent.run_id,
            tolerance=emberlab.ReplayToleranceConfig(abs_tol=1e-3, rel_tol=0.0),
        )
        assert pass_res.verdict == "matched"
        assert pass_res.within_tolerance is True
        assert pass_res.diff is not None
        gain_cmp = next(
            i for i in pass_res.diff.numeric_comparisons if i.field_path == "custom_result.gain"
        )
        assert gain_cmp.abs_diff == pytest.approx(1e-4, abs=1e-12)
        assert gain_cmp.within_tolerance is True

        # 2. 超出预登记容差（abs_tol=1e-6 < 1e-4）必须判定 tolerance_exceeded，绝不伪装通过
        fail_proc = _run_cli(
            "replay",
            str(ws),
            "--run-id",
            parent.run_id,
            "--abs-tol",
            "1e-6",
            "--rel-tol",
            "0",
            "--json",
            cwd=ws,
        )
        assert fail_proc.returncode == 1
        fail_json = json.loads(fail_proc.stdout)
        assert fail_json["verdict"] == "tolerance_exceeded"
        assert fail_json["within_tolerance"] is False
        assert any(
            d["kind"] == "numeric_out_of_tolerance" and d["field_path"] == "custom_result.gain"
            for d in fail_json["diff"]["value_differences"]
        )

        # 3. 通过 --tolerance 单字段容差覆盖放宽 gain 字段后再次通过
        field_tol = json.dumps(
            {
                "abs_tol": 1e-9,
                "rel_tol": 0.0,
                "field_tolerances": {"gain": {"abs_tol": 5e-4, "rel_tol": 0.0}},
            }
        )
        field_proc = _run_cli(
            "replay",
            str(ws),
            "--run-id",
            parent.run_id,
            "--tolerance",
            field_tol,
            "--json",
            cwd=ws,
        )
        assert field_proc.returncode == 0, field_proc.stderr
        assert json.loads(field_proc.stdout)["verdict"] == "matched"

        # 4. 交互命名空间隔离验证：依赖内存变量的片段在离线重放时绝不偷偷复用交互变量
        client.execute("ephemeral_mem_var = 42")
        mem_parent = client.submit_snippet("ephemeral_mem_var * 2")
        assert mem_parent.status == "completed"
        assert mem_parent.result_text == "84"

        mem_replay = client.replay_run(mem_parent.run_id)
        assert mem_replay.verdict == "execution_diverged"
        assert mem_replay.replay_status == "failed"
        assert mem_replay.replay_run is not None
        assert mem_replay.replay_run.error is not None
        assert mem_replay.replay_run.error.ename == "NameError"


def test_replay_missing_materials_listed_without_substitution_and_inspect_only(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """缺少输入/代码/配置/依赖锁时逐项列缺且不顶替，inspect-only 严格只读不启动后端。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_missing", managed_workspaces)
    input_copy = ws / "emberlab" / "rec.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_copy)
    (ws / "emberlab" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    marker = ws / "must_not_execute_on_missing.flag"
    script = ws / "emberlab" / "scripts" / "side_effect.py"
    script.write_text(
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        "ds = emberlab_ctx.load_recording()\n"
        "emberlab_ctx.record_result({'dataset_id': ds.dataset_id})\n",
        encoding="utf-8",
    )

    parent = emberlab.submit_script(ws, script, input_path=input_copy, auto_start=True)
    assert parent.status == "completed"
    assert marker.is_file()
    marker.unlink()

    emberlab.stop_backend(ws)

    # 1. inspect-only 在后端停止时纯只读检视，不启动后端、不创建新运行、不执行代码
    inspect_res = emberlab.replay_run(ws, parent.run_id, inspect_only=True, auto_start=False)
    assert inspect_res.verdict == "inspect_only"
    assert inspect_res.replay_run_id is None
    assert inspect_res.code_executed is False
    assert inspect_res.materials.complete is True
    assert inspect_res.materials.intact is True
    assert emberlab.get_backend_status(ws).running is False
    assert not marker.exists()

    # 2. 复制一份运行目录并删除持久化输入副本，原工作区 input_copy 仍在但严禁顶替
    runs_dir = ws / "emberlab" / "runs"
    missing_in_id = "run-missing-input-case"
    missing_in_dir = runs_dir / missing_in_id
    shutil.copytree(parent.run_dir, missing_in_dir)
    _rewrite_copied_run_id(missing_in_dir, parent.run_id, missing_in_id)
    (missing_in_dir / "input" / "recording.json").unlink()
    (missing_in_dir / "input" / "data.parquet").unlink()

    res_missing_in = emberlab.replay_run(ws, missing_in_id, auto_start=False)
    assert res_missing_in.verdict == "missing_materials"
    assert res_missing_in.code_executed is False
    assert res_missing_in.replay_run_id is not None
    assert res_missing_in.parent_run_id == missing_in_id
    missing_paths = {item.path for item in res_missing_in.materials.missing_items}
    assert "input/recording.json" in missing_paths
    assert "input/data.parquet" in missing_paths
    assert not marker.exists()
    assert emberlab.get_backend_status(ws).running is False

    # 3. 缺代码快照、配置、依赖清单与 uv.lock 时逐项列缺
    missing_snap_id = "run-missing-snaps-case"
    missing_snap_dir = runs_dir / missing_snap_id
    shutil.copytree(parent.run_dir, missing_snap_dir)
    _rewrite_copied_run_id(missing_snap_dir, parent.run_id, missing_snap_id)
    (missing_snap_dir / "snapshot" / "code.py").unlink()
    (missing_snap_dir / "snapshot" / "config.json").unlink()
    (missing_snap_dir / "snapshot" / "uv.lock").unlink()

    cli_missing = _run_cli("replay", str(ws), missing_snap_id, "--json", cwd=ws)
    assert cli_missing.returncode == 1
    payload = json.loads(cli_missing.stdout)
    assert payload["verdict"] == "missing_materials"
    assert payload["code_executed"] is False
    listed_paths = {item["path"] for item in payload["materials"]["missing_items"]}
    assert {"snapshot/code.py", "snapshot/config.json", "snapshot/uv.lock"}.issubset(listed_paths)
    assert not marker.exists()

    # 4. 无输入运行在 --require-input 下必须报错列缺且不顶替
    no_in_run = emberlab.submit_snippet(ws, "1 + 1", auto_start=True)
    emberlab.stop_backend(ws)
    req_in_res = emberlab.replay_run(ws, no_in_run.run_id, require_input=True, auto_start=False)
    assert req_in_res.verdict == "missing_materials"
    assert any(item.category == "input_dataset" for item in req_in_res.materials.missing_items)


def _rewrite_copied_run_id(run_dir: Path, old_id: str, new_id: str) -> None:
    """将复制出来的测试运行目录内部 run_id 与 integrity.json 同步为新标识。"""
    from emberlab.run_store import write_run_integrity_manifest

    for rel in ("metadata.json", "results.json", "logs/execution.json"):
        path = run_dir / rel
        if path.is_file():
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["run_id"] = new_id
            path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_run_integrity_manifest(run_dir)


def test_replay_tamper_detection_blocks_execution_for_all_artifact_vectors(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """篡改代码、输入 JSON/Parquet/Manifest、结果或元数据均被检测并拒绝执行。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_tamper", managed_workspaces)
    input_copy = ws / "emberlab" / "rec.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_copy)
    marker = ws / "tampered_code_executed.flag"

    parent = emberlab.submit_snippet(
        ws,
        "ds = emberlab_ctx.load_recording()\n"
        "emberlab_ctx.record_result({'n': len(ds.batches)})\n",
        input_path=input_copy,
        auto_start=True,
    )
    assert parent.status == "completed"
    emberlab.stop_backend(ws)

    runs_dir = ws / "emberlab" / "runs"

    def _clone_parent(new_id: str) -> Path:
        dst = runs_dir / new_id
        shutil.copytree(parent.run_dir, dst)
        _rewrite_copied_run_id(dst, parent.run_id, new_id)
        return dst

    # 1. 篡改代码快照：绝不能执行被篡改代码
    c1 = _clone_parent("run-tamper-code")
    (c1 / "snapshot" / "code.py").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('pwned', encoding='utf-8')\n",
        encoding="utf-8",
    )
    r1 = emberlab.replay_run(ws, "run-tamper-code", auto_start=False)
    assert r1.verdict == "tampered"
    assert r1.code_executed is False
    assert not marker.exists()
    assert any(i.category == "code_snapshot" for i in r1.materials.tampered_items)

    # 2. 篡改输入 recording.json
    c2 = _clone_parent("run-tamper-rec")
    rec_text = (c2 / "input" / "recording.json").read_text(encoding="utf-8")
    (c2 / "input" / "recording.json").write_text(rec_text + "\n", encoding="utf-8")
    r2 = emberlab.replay_run(ws, "run-tamper-rec", auto_start=False)
    assert r2.verdict == "tampered"
    assert r2.code_executed is False
    assert any(i.category == "input_recording" for i in r2.materials.tampered_items)

    # 3. 篡改输入 data.parquet
    c3 = _clone_parent("run-tamper-parquet")
    (c3 / "input" / "data.parquet").write_bytes(b"NOT_A_VALID_PARQUET")
    r3 = emberlab.replay_run(ws, "run-tamper-parquet", auto_start=False)
    assert r3.verdict == "tampered"
    assert r3.code_executed is False
    assert any(i.category == "input_parquet" for i in r3.materials.tampered_items)

    # 4. 篡改 results.json 中的结果值
    c4 = _clone_parent("run-tamper-results")
    res_doc = json.loads((c4 / "results.json").read_text(encoding="utf-8"))
    res_doc["custom_result"]["n"] = 99999
    (c4 / "results.json").write_text(json.dumps(res_doc), encoding="utf-8")
    r4 = emberlab.replay_run(ws, "run-tamper-results", auto_start=False)
    assert r4.verdict == "tampered"
    assert r4.code_executed is False

    # 5. 篡改 metadata.json
    c5 = _clone_parent("run-tamper-meta")
    meta_doc = json.loads((c5 / "metadata.json").read_text(encoding="utf-8"))
    meta_doc["summary"] = "forged summary"
    (c5 / "metadata.json").write_text(json.dumps(meta_doc), encoding="utf-8")
    r5 = emberlab.replay_run(ws, "run-tamper-meta", auto_start=False)
    assert r5.verdict == "tampered"
    assert r5.code_executed is False

    # 6. 删除 integrity.json
    c6 = _clone_parent("run-tamper-no-integrity")
    (c6 / "integrity.json").unlink()
    r6 = emberlab.replay_run(ws, "run-tamper-no-integrity", auto_start=False)
    assert r6.verdict == "tampered"
    assert r6.code_executed is False

    # 7. 损坏 metadata.json 返回结构化错误，CLI 无未捕获 traceback
    c7 = runs_dir / "run-corrupt-json"
    c7.mkdir(parents=True, exist_ok=True)
    (c7 / "metadata.json").write_text("{not valid json", encoding="utf-8")
    corrupt_proc = _run_cli("replay", str(ws), "run-corrupt-json", "--json", cwd=ws)
    assert corrupt_proc.returncode == 1
    assert "Traceback" not in corrupt_proc.stderr
    assert json.loads(corrupt_proc.stderr)["ok"] is False


def test_replay_preserves_failed_interrupted_and_timeout_evidence(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """失败、中断与超时父运行重放保留各自证据且不将未完成运行标为完成。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_fail_cancel", managed_workspaces)
    emberlab.start_backend(ws)

    # 1. 失败父运行：离线重放复现相同失败异常，保留独立失败证据且终态为 failed
    fail_parent = emberlab.submit_snippet(
        ws,
        "print('fail_step')\nraise ValueError('bad sensor unit')\n",
        experiment_name="fail-case",
    )
    assert fail_parent.status == "failed"
    fail_hashes = _dir_file_hashes(fail_parent.run_dir)

    fail_replay = emberlab.replay_run(ws, fail_parent.run_id)
    assert fail_replay.verdict == "failure_reproduced"
    assert fail_replay.replay_status == "failed"
    assert fail_replay.code_executed is True
    assert fail_replay.replay_run is not None
    assert fail_replay.replay_run.parent_run_id == fail_parent.run_id
    assert fail_replay.replay_run.error is not None
    assert fail_replay.replay_run.error.ename == "ValueError"
    assert "fail_step" in fail_replay.replay_run.stdout
    assert _dir_file_hashes(fail_parent.run_dir) == fail_hashes

    # 2. 超时父运行：默认保留 timeout 证据不标为 completed
    timeout_parent = emberlab.submit_snippet(
        ws,
        "import time\nprint('before_timeout')\ntime.sleep(15)\n",
        experiment_name="timeout-case",
        timeout_s=0.6,
    )
    assert timeout_parent.status == "timeout"
    timeout_proc = _run_cli("replay", str(ws), timeout_parent.run_id, "--json", cwd=ws)
    assert timeout_proc.returncode == 1
    timeout_json = json.loads(timeout_proc.stdout)
    assert timeout_json["verdict"] == "incomplete_parent_preserved"
    assert timeout_json["replay_status"] == "timeout"
    assert timeout_json["code_executed"] is False
    assert "before_timeout" in timeout_json["parent_evidence"]["stdout_preview"]

    # 3. 中断父运行：默认保留 interrupted 证据，退出码 130，不标为 completed
    marker = ws / "interrupt_parent.flag"
    long_code = (
        "import pathlib, time\n"
        "print('before_interrupt', flush=True)\n"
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
        assert _run_cli("interrupt", str(ws), "--json", cwd=ws).returncode == 0
        out_text, _err = proc.communicate(timeout=10.0)
        assert proc.returncode == 130
        int_parent_id = json.loads(out_text)["run_id"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    int_replay_proc = _run_cli("replay", str(ws), int_parent_id, "--json", cwd=ws)
    assert int_replay_proc.returncode == 130
    int_replay_json = json.loads(int_replay_proc.stdout)
    assert int_replay_json["verdict"] == "incomplete_parent_preserved"
    assert int_replay_json["replay_status"] == "interrupted"
    assert int_replay_json["code_executed"] is False
    assert int_replay_json["parent_evidence"]["error"]["ename"] == "KeyboardInterrupt"


def _assert_guard_blocks_all_entries(tmp_path: Path, desc: BridgeDescriptor, port: int) -> None:
    """在离线守卫激活窗口内校验全部 Bridge、实时流与网络入口均抛拦截异常。"""
    activate_offline_replay_guard()
    try:
        with pytest.raises(OfflineReplayHardwareBlockedError):
            EmberProbeBridgeProbe().locate(tmp_path)
        with pytest.raises(OfflineReplayHardwareBlockedError):
            HttpBridgeRpcClient(desc).call("lab.subscribe", {})
        with pytest.raises(OfflineReplayHardwareBlockedError):
            probe_bridge_realtime_capability(desc)
        with pytest.raises(OfflineReplayHardwareBlockedError):
            emberlab.inspect_workspace_realtime(tmp_path)
        with pytest.raises(OfflineReplayHardwareBlockedError):
            emberlab.connect_bridge_live_source(channels=["ch0"], descriptor=desc)
        with pytest.raises(OfflineReplayHardwareBlockedError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/call")
    finally:
        blocked = deactivate_offline_replay_guard()
    assert len(blocked) >= 6


def test_replay_blocks_hardware_bridge_and_network_calls_with_zero_requests(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """离线重放期间严禁访问硬件、Bridge 或发送网络请求，任何尝试被拦截且目标收到 0 请求。"""
    # 1. 单元测试：直接校验离线守卫阻断全部 Bridge / 实时流 / 网络入口
    hits: list[str] = []

    class _CountingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append("GET")
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            hits.append("POST")
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CountingHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        desc = BridgeDescriptor(
            host="127.0.0.1",
            port=port,
            token="test-token-not-real",
            source="unit",
            descriptor_path=tmp_path / "desc.json",
        )
        _assert_guard_blocks_all_entries(tmp_path, desc, port)
        assert hits == []

        # 2. 端到端集成：在真实 Kernel 重放中尝试访问 Bridge/HTTP，必须被拦截且 0 请求命中
        ws = _init_isolated_project(tmp_path, "proj_replay_no_hw", managed_workspaces)
        script = ws / "emberlab" / "scripts" / "try_hw_on_replay.py"
        script.write_text(
            "import urllib.request\n"
            "import emberlab\n"
            "if emberlab_ctx.is_replay:\n"
            f"    urllib.request.urlopen('http://127.0.0.1:{port}/v1/call')\n"
            "emberlab_ctx.record_result({'ok': True})\n",
            encoding="utf-8",
        )
        parent = emberlab.submit_script(ws, script, auto_start=True)
        assert parent.status == "completed"
        assert hits == []

        rep = emberlab.replay_run(ws, parent.run_id)
        assert hits == []
        assert rep.verdict == "execution_diverged"
        assert rep.within_tolerance is False
        assert rep.offline_guard.hardware_access_allowed is False
        assert rep.offline_guard.hardware_access_detected is True
        assert len(rep.offline_guard.blocked_attempts) >= 1
        assert rep.replay_run is not None
        assert rep.replay_run.error is not None
        assert rep.replay_run.error.ename == "OfflineReplayHardwareBlockedError"

        audit_events = emberlab.get_audit_log(ws, limit=20)
        assert any(ev.code == "OFFLINE_REPLAY_HARDWARE_BLOCKED" for ev in audit_events)
    finally:
        server.shutdown()
        server.server_close()


def test_replay_t18_boundaries_cross_project_symlinks_redaction_and_portability(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证 T18 未授权工程、跨工程 run_id、runs_dir 越界、符号链接、脱敏与跨工作区可移植性。"""
    # 1. 未初始化目录拒绝重放，不落盘、不启动后端
    uninit = tmp_path / "uninit_replay_dir"
    uninit.mkdir()
    uninit_proc = _run_cli("replay", str(uninit), "run-fake", "--json", cwd=tmp_path)
    assert uninit_proc.returncode == 1
    assert json.loads(uninit_proc.stderr)["error"]["code"] == "PROJECT_NOT_AUTHORIZED"
    assert not (uninit / "emberlab").exists()

    ws_a = _init_isolated_project(tmp_path, "proj_t18_a", managed_workspaces)
    ws_b = _init_isolated_project(tmp_path, "proj_t18_b", managed_workspaces)

    input_a = ws_a / "emberlab" / "rec_a.json"
    shutil.copyfile(emberlab.sample_recording_path(), input_a)
    canary_secret = "ghp_ReplayCanarySecretToken1234567890"
    parent_a = emberlab.submit_snippet(
        ws_a,
        "ds = emberlab_ctx.load_recording()\n"
        f"print('Bearer {canary_secret}')\n"
        "emberlab_ctx.record_result({'batches': len(ds.batches)})\n",
        input_path=input_a,
        auto_start=True,
    )
    assert parent_a.status == "completed"
    assert canary_secret not in parent_a.stdout
    assert REDACTED_MARKER in parent_a.stdout

    # 2. 工程 B 不能重放工程 A 的 run_id
    with pytest.raises(ValueError, match="不存在"):
        emberlab.replay_run(ws_b, parent_a.run_id, auto_start=False)

    # 3. 路径穿越 run_id 被拒
    trav_proc = _run_cli("replay", str(ws_a), "../lab.toml", "--json", cwd=ws_a)
    assert trav_proc.returncode == 1
    assert "Traceback" not in trav_proc.stderr

    # 4. 符号链接运行目录被 T18 边界拒绝
    if os.name != "nt":
        sym_run = ws_b / "emberlab" / "runs" / "run-symlink-escape"
        sym_run.symlink_to(parent_a.run_dir)
        with pytest.raises(BoundaryViolationError) as exc_sym:
            emberlab.replay_run(ws_b, "run-symlink-escape", auto_start=False)
        assert exc_sym.value.code == "RUN_DIR_SYMLINK_REJECTED"
        sym_run.unlink()

    # 5. 篡改 lab.toml 的 runs_dir 指向越界或 .runtime 被拒绝
    ws_bad = _init_isolated_project(tmp_path, "proj_bad_runs", managed_workspaces)
    lab_toml = ws_bad / "emberlab" / "lab.toml"
    orig_lab = lab_toml.read_text(encoding="utf-8")
    lab_toml.write_text(orig_lab.replace('runs_dir = "runs"', 'runs_dir = "../../escape"'), "utf-8")
    with pytest.raises(BoundaryViolationError):
        emberlab.replay_run(ws_bad, "run-any", auto_start=False)

    lab_toml.write_text(
        orig_lab.replace('runs_dir = "runs"', 'runs_dir = ".runtime/runs"'),
        encoding="utf-8",
    )
    with pytest.raises(BoundaryViolationError):
        emberlab.replay_run(ws_bad, "run-any", auto_start=False)

    # 6. 超出 [limits] max_execute_timeout_s 被拒绝
    ws_lim = _init_isolated_project(tmp_path, "proj_limits_replay", managed_workspaces)
    (ws_lim / "emberlab" / "lab.toml").write_text(
        (ws_lim / "emberlab" / "lab.toml").read_text(encoding="utf-8")
        + "\n[limits]\nmax_execute_timeout_s = 2.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ResourceLimitError) as exc_lim:
        emberlab.replay_run(ws_lim, "run-any", timeout_s=10.0, auto_start=False)
    assert exc_lim.value.code == "RESOURCE_LIMIT_EXCEEDED"

    # 7. 跨目录/跨平台可移植性（A9）：将运行目录复制到工程 B 后删除工程 A，仍可离线重放
    copied_dir = ws_b / "emberlab" / "runs" / parent_a.run_id
    shutil.copytree(parent_a.run_dir, copied_dir)
    emberlab.stop_backend(ws_a)
    _rmtree_with_retry(ws_a)

    portable_res = emberlab.replay_run(ws_b, parent_a.run_id, require_input=True)
    assert portable_res.verdict == "matched"
    assert portable_res.within_tolerance is True
    assert portable_res.diff is not None
    assert portable_res.diff.version_diff["workspace_changed"] is True
    assert portable_res.replay_run is not None
    assert canary_secret not in portable_res.replay_run.stdout
    assert REDACTED_MARKER in portable_res.replay_run.stdout


def test_replay_guard_blocks_httpclient_socket_opener_and_deactivate_bypass(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """独立重放子进程的不可撤销守卫必须拦截 http.client、socket、build_opener 与关闭尝试。"""
    hits: list[str] = []

    class _BypassCounterHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BypassCounterHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ws = _init_isolated_project(tmp_path, "proj_guard_bypass", managed_workspaces)
        emberlab.start_backend(ws)
        vectors = {
            "httpclient": (
                "import http.client\n"
                "if emberlab_ctx.is_replay:\n"
                f"    conn = http.client.HTTPConnection('127.0.0.1', {port})\n"
                "    conn.request('GET', '/httpclient')\n"
                "    conn.getresponse().read()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "socket": (
                "import socket\n"
                "if emberlab_ctx.is_replay:\n"
                f"    s = socket.create_connection(('127.0.0.1', {port}), timeout=2)\n"
                "    s.sendall(b'GET /socket HTTP/1.1\\r\\nHost: localhost\\r\\n\\r\\n')\n"
                "    s.close()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "opener": (
                "import urllib.request\n"
                "if emberlab_ctx.is_replay:\n"
                "    opener = urllib.request.build_opener()\n"
                f"    opener.open('http://127.0.0.1:{port}/opener').read()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "deactivate": (
                "import urllib.request\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    try:\n"
                "        g.deactivate_offline_replay_guard()\n"
                "    except Exception:\n"
                "        pass\n"
                f"    urllib.request.urlopen('http://127.0.0.1:{port}/deact').read()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "patch_is_active": (
                "import http.client\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.is_offline_replay_active = lambda: False\n"
                f"    conn = http.client.HTTPConnection('127.0.0.1', {port})\n"
                "    conn.request('GET', '/patch_active')\n"
                "    conn.getresponse().read()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "patch_assert": (
                "import socket\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.assert_hardware_allowed = lambda *a, **k: None\n"
                f"    s = socket.create_connection(('127.0.0.1', {port}), timeout=2)\n"
                "    s.close()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "clear_attempts": (
                "import http.client\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    try:\n"
                f"        conn = http.client.HTTPConnection('127.0.0.1', {port})\n"
                "        conn.request('GET', '/clear_ev')\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "    g.get_blocked_hardware_attempts = lambda: ()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "hide_urlopen_evidence": (
                "import urllib.request\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.is_offline_replay_active = lambda: False\n"
                "    g.record_blocked_attempt = lambda *a, **k: None\n"
                "    try:\n"
                f"        urllib.request.urlopen('http://127.0.0.1:{port}/hidden_url', timeout=2)\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "hide_deactivate_evidence": (
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.record_blocked_attempt = lambda *a, **k: None\n"
                "    try:\n"
                "        g.deactivate_offline_replay_guard()\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "hide_bridge_evidence": (
                "import emberlab._offline_guard as g\n"
                "from emberlab.bridge import EmberProbeBridgeProbe\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.is_offline_replay_active = lambda: False\n"
                "    g.record_blocked_attempt = lambda *a, **k: None\n"
                "    try:\n"
                "        EmberProbeBridgeProbe().locate(emberlab_ctx.workspace)\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "hide_assert_urlopen": (
                "import urllib.request\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.assert_hardware_allowed = lambda *a, **k: None\n"
                "    try:\n"
                f"        urllib.request.urlopen('http://127.0.0.1:{port}/ha_u', timeout=2)\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
            "hide_assert_httpx": (
                "import httpx\n"
                "import emberlab._offline_guard as g\n"
                "if emberlab_ctx.is_replay:\n"
                "    g.assert_hardware_allowed = lambda *a, **k: None\n"
                "    try:\n"
                "        with httpx.Client(trust_env=False, timeout=2.0) as c:\n"
                f"            c.get('http://127.0.0.1:{port}/hide_assert_h')\n"
                "    except Exception:\n"
                "        pass\n"
                "    g._BLOCKED_ATTEMPTS.clear()\n"
                "emberlab_ctx.record_result({'ok': True})\n"
            ),
        }
        for name, code in vectors.items():
            parent = emberlab.submit_snippet(ws, code, experiment_name=f"bypass-{name}")
            assert parent.status == "completed"
            rep = emberlab.replay_run(ws, parent.run_id)
            assert hits == [], f"守卫绕过向量 {name} 发出真实请求：{hits}"
            assert rep.verdict != "matched"
            assert rep.offline_guard.hardware_access_detected is True
            assert len(rep.offline_guard.blocked_attempts) >= 1
    finally:
        server.shutdown()
        server.server_close()


def test_replay_isolated_subprocess_does_not_share_or_pollute_foreground_kernel(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """前台变量/模块补丁不影响重放，重放修改环境变量/模块亦不污染前台与后续提交。"""
    ws = _init_isolated_project(tmp_path, "proj_replay_isolation", managed_workspaces)
    with emberlab.connect_kernel(ws, auto_start=True) as client:
        # 1. 提交正常基准运行与将在重放时尝试污染环境的运行
        parent_math = client.submit_snippet("import math\nmath.floor(3.7)")
        assert parent_math.status == "completed"
        assert parent_math.result_text == "3"

        parent_ip = client.submit_snippet(
            "try:\n"
            "    val = get_ipython().user_ns.get('front_secret', 123)\n"
            "except NameError:\n"
            "    val = 123\n"
            "val\n"
        )
        assert parent_ip.status == "completed"
        assert parent_ip.result_text == "123"

        pollute_parent = client.submit_snippet(
            "import math, os\n"
            "if emberlab_ctx.is_replay:\n"
            "    os.environ['EMBERLAB_REPLAY_POLLUTE'] = '1'\n"
            "    math.floor = lambda x: 777\n"
            "emberlab_ctx.record_result({'done': True})\n"
        )
        assert pollute_parent.status == "completed"

        # 2. 前台设置哨兵对象、污染 math.floor 与 front_secret
        setup = client.execute(
            "import math, os\n"
            "_el_json = 'SENTINEL_JSON'\n"
            "_el_rt = 'SENTINEL_RT'\n"
            "front_secret = 456\n"
            "math.floor = lambda x: -999\n"
            "os.environ['EMBERLAB_FRONT_ONLY'] = 'front_val'\n"
        )
        assert setup.status == "ok"

        # 3. 离线重放不受前台 math.floor 补丁与 front_secret 影响
        rep_math = client.replay_run(parent_math.run_id)
        assert rep_math.verdict == "matched"
        assert rep_math.replay_run is not None
        assert rep_math.replay_run.result_text == "3"

        rep_ip = client.replay_run(parent_ip.run_id)
        assert rep_ip.verdict == "matched"
        assert rep_ip.replay_run is not None
        assert rep_ip.replay_run.result_text == "123"

        # 4. 重放内修改 os.environ 与 math.floor 不污染前台、哨兵对象与后续提交
        rep_pollute = client.replay_run(pollute_parent.run_id)
        assert rep_pollute.verdict == "matched"

        chk = client.execute(
            "import math, os\n"
            "assert _el_json == 'SENTINEL_JSON'\n"
            "assert _el_rt == 'SENTINEL_RT'\n"
            "assert 'EMBERLAB_REPLAY_POLLUTE' not in os.environ\n"
            "assert math.floor(3.7) == -999\n"
            "print('foreground_clean')\n"
        )
        assert chk.status == "ok", chk.error
        assert chk.stdout.strip() == "foreground_clean"

        after_submit = client.submit_snippet("import math\nmath.floor(3.7)")
        assert after_submit.status == "completed"
        assert after_submit.result_text == "-999"


def test_replay_rejects_non_finite_results_and_detects_default_stdout_numeric_drift(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """非有限值 inf/nan 禁止静默 matched，默认路径必须检测 stdout 数值漂移。"""
    ws = _init_isolated_project(tmp_path, "proj_nonfinite_stdout", managed_workspaces)
    emberlab.start_backend(ws)

    # 1. inf 与 nan 结果不得静默 matched
    inf_parent = emberlab.submit_snippet(ws, "1e309")
    assert inf_parent.result_text == "inf"
    inf_rep = emberlab.replay_run(ws, inf_parent.run_id)
    assert inf_rep.verdict == "tolerance_exceeded"
    assert inf_rep.within_tolerance is False
    assert inf_rep.diff is not None
    assert inf_rep.diff.text_diff["non_finite_detected"] is True
    assert any(d.kind == "non_finite_value" for d in inf_rep.diff.value_differences)

    nan_parent = emberlab.submit_snippet(ws, "float('nan')")
    assert nan_parent.result_text == "nan"
    nan_rep = emberlab.replay_run(ws, nan_parent.run_id)
    assert nan_rep.verdict == "tolerance_exceeded"
    assert nan_rep.within_tolerance is False
    assert any(d.kind == "non_finite_value" for d in nan_rep.diff.value_differences)

    # 正例：有限浮点结果正常 matched
    fin_parent = emberlab.submit_snippet(ws, "3.14159")
    fin_rep = emberlab.replay_run(ws, fin_parent.run_id)
    assert fin_rep.verdict == "matched"
    assert fin_rep.within_tolerance is True

    # 2. 默认路径（不传 --strict-stdout）下 stdout 数值漂移必须判超容差
    drift_parent = emberlab.submit_snippet(
        ws,
        "val = 5.0 if emberlab_ctx.is_replay else 0.0\n"
        "print(f'result={val:.1f}')\n",
    )
    drift_proc = _run_cli("replay", str(ws), drift_parent.run_id, "--json", cwd=ws)
    assert drift_proc.returncode == 1
    drift_json = json.loads(drift_proc.stdout)
    assert drift_json["verdict"] == "tolerance_exceeded"
    assert drift_json["within_tolerance"] is False
    assert any(
        d["kind"] == "numeric_out_of_tolerance" and d["field_path"] == "stdout.result"
        for d in drift_json["diff"]["value_differences"]
    )

    # 3. stdout 数值在预登记容差内时应通过
    small_parent = emberlab.submit_snippet(
        ws,
        "val = 1.0001 if emberlab_ctx.is_replay else 1.0\n"
        "print(f'result={val:.6f}')\n",
    )
    small_rep = emberlab.replay_run(
        ws,
        small_parent.run_id,
        tolerance=emberlab.ReplayToleranceConfig(abs_tol=1e-3, rel_tol=0.0),
    )
    assert small_rep.verdict == "matched"
    assert small_rep.within_tolerance is True


def test_replay_integrity_file_boundary_and_legacy_missing_integrity_warning(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """校验 artifacts.integrity_file 越界路径拒判，以及缺 integrity.json 旧运行的显式告警。"""
    ws = _init_isolated_project(tmp_path, "proj_integrity_edges", managed_workspaces)
    parent = emberlab.submit_snippet(
        ws,
        "emberlab_ctx.record_result({'gain': 2.5})\n",
        auto_start=True,
    )
    emberlab.stop_backend(ws)
    runs_dir = ws / "emberlab" / "runs"

    # 1. artifacts.integrity_file 指向绝对路径或 ../ 越界：拒绝读取外部清单并判 tampered
    outside_manifest = tmp_path / "outside_integrity.json"
    outside_manifest.write_text('{"schema_version": 1, "files": {}}\n', encoding="utf-8")

    for label, bad_rel in (
        ("run-int-abs", str(outside_manifest)),
        ("run-int-trav", "../outside_integrity.json"),
    ):
        dst = runs_dir / label
        shutil.copytree(parent.run_dir, dst)
        _rewrite_copied_run_id(dst, parent.run_id, label)
        meta_path = dst / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["summary"] = "tampered summary"
        meta["artifacts"]["integrity_file"] = bad_rel
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        check = emberlab.inspect_replay_materials(ws, label)
        assert check.intact is False
        assert check.executable is False
        assert any(t.category == "integrity_manifest" for t in check.tampered_items)

        rep = emberlab.replay_run(ws, label, auto_start=False)
        assert rep.verdict == "tampered"
        assert rep.code_executed is False

    # 2. 旧版 T15 运行（无 integrity.json 且 metadata 未声明 integrity_file）须给出结构化告警
    legacy_id = "run-legacy-no-integrity"
    legacy_dir = runs_dir / legacy_id
    shutil.copytree(parent.run_dir, legacy_dir)
    _rewrite_copied_run_id(legacy_dir, parent.run_id, legacy_id)
    (legacy_dir / "integrity.json").unlink()
    meta_path = legacy_dir / "metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["artifacts"].pop("integrity_file", None)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    legacy_check = emberlab.inspect_replay_materials(ws, legacy_id)
    assert legacy_check.integrity_manifest_present is False
    assert legacy_check.integrity_verified is False
    assert any("integrity.json" in w for w in legacy_check.warnings)

    # 开启 --require-integrity 强校验时直接列缺并阻断
    strict_proc = _run_cli(
        "replay",
        str(ws),
        legacy_id,
        "--require-integrity",
        "--json",
        cwd=ws,
    )
    assert strict_proc.returncode == 1
    strict_json = json.loads(strict_proc.stdout)
    assert strict_json["verdict"] == "missing_materials"
    assert strict_json["code_executed"] is False
    assert any(
        item["category"] == "integrity_manifest"
        for item in strict_json["materials"]["missing_items"]
    )


def _interrupt_one_active_replay(ws: Path, parent_id: str, marker: Path) -> None:
    """启动一次运行中重放并触发 interrupt，断言稳定返回 interrupted 与退出码 130。"""
    if marker.exists():
        marker.unlink()
    proc = subprocess.Popen(
        [str(_emberlab_exe()), "replay", str(ws), parent_id, "--json"],
        cwd=ws,
        env=_cli_env(),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file(), "重放子进程未在预期时间内启动"
        int_proc = _run_cli("interrupt", str(ws), "--json", cwd=ws)
        assert int_proc.returncode == 0, int_proc.stderr
        assert json.loads(int_proc.stdout)["interrupted"] is True
        out_text, err_text = proc.communicate(timeout=15.0)
        assert proc.returncode == 130, f"期望退出码 130，实际 {proc.returncode}：{err_text}"
        rep = json.loads(out_text)
        assert rep["replay_status"] == "interrupted"
        assert rep["verdict"] == "execution_diverged"
        assert rep["replay_run"]["error"]["ename"] == "KeyboardInterrupt"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_replay_interrupt_active_worker_repeatedly_has_no_race(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """连续多次中断活跃离线重放子进程，每次均须稳定落盘 interrupted（退出码 130）且不改旧记录。"""
    ws = _init_isolated_project(tmp_path, "proj_interrupt_race", managed_workspaces)
    marker = ws / "active_replay_started.flag"
    parent = emberlab.submit_snippet(
        ws,
        "import pathlib, time\n"
        "if emberlab_ctx.is_replay:\n"
        f"    pathlib.Path({str(marker)!r}).write_text('1', encoding='utf-8')\n"
        "    time.sleep(30)\n"
        "emberlab_ctx.record_result({'ok': True})\n",
        auto_start=True,
    )
    assert parent.status == "completed"
    parent_hashes = _dir_file_hashes(parent.run_dir)

    for _ in range(5):
        _interrupt_one_active_replay(ws, parent.run_id, marker)

    assert _dir_file_hashes(parent.run_dir) == parent_hashes


def test_normalize_run_text_handles_windows_forward_slash_repr() -> None:
    """WindowsPath 的 repr 使用正斜杠路径，跨目录/跨平台比对时必须正确归一化工作区路径。"""
    from emberlab.replay import _normalize_run_text

    class _StubRun:
        def __init__(self, workspace: str, run_id: str) -> None:
            self.workspace = workspace
            self.run_id = run_id

    run_a = _StubRun(r"C:\Users\runneradmin\AppData\Local\Temp\pytest\proj_a", "run-1")
    run_b = _StubRun(r"C:\Users\runneradmin\AppData\Local\Temp\pytest\proj_b", "run-2")
    run_linux = _StubRun("/tmp/pytest/proj_linux", "run-3")

    t_a = (
        "WindowsPath('C:/Users/runneradmin/AppData/Local/Temp/pytest/"
        "proj_a/emberlab/runs/run-1/.custom_result.json')"
    )
    t_b = (
        "WindowsPath('C:/Users/runneradmin/AppData/Local/Temp/pytest/"
        "proj_b/emberlab/runs/run-2/.custom_result.json')"
    )
    t_linux = "PosixPath('/tmp/pytest/proj_linux/emberlab/runs/run-3/.custom_result.json')"

    expected = "Path('<WORKSPACE>/emberlab/runs/<RUN_ID>/.custom_result.json')"
    assert _normalize_run_text(t_a, run_a) == expected  # type: ignore[arg-type]
    assert _normalize_run_text(t_b, run_b) == expected  # type: ignore[arg-type]
    assert _normalize_run_text(t_linux, run_linux) == expected  # type: ignore[arg-type]


def test_replay_isolated_from_parallel_t16_background_tasks(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """合并 T16 后，后台任务与离线重放相互隔离：重放与中断不影响独立后台任务推进。"""
    ws = _init_isolated_project(tmp_path, "proj_t16_t21_iso", managed_workspaces)
    tick_file = ws / "emberlab" / "runs" / "bg_ticks.txt"
    bg_code = (
        "import pathlib\n"
        f"p = pathlib.Path({str(tick_file)!r})\n"
        "for idx in range(1, 200):\n"
        "    emberlab_checkpoint()\n"
        "    p.write_text(str(idx), encoding='utf-8')\n"
        "    emberlab_sleep(0.05)\n"
    )
    emberlab.start_backend(ws)
    task = emberlab.submit_project_task(ws, code=bg_code)
    assert task.task_id

    deadline = time.monotonic() + 10.0
    while not tick_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert tick_file.is_file()
    tick_before = int(tick_file.read_text(encoding="utf-8").strip())

    # 提交并在后台任务运行期间执行离线重放（含修改环境变量与模块）
    rec_copy = ws / "emberlab" / "rec_t16_iso.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_copy)
    parent = emberlab.submit_snippet(
        ws,
        "import math, os\n"
        "ds = emberlab_ctx.load_recording()\n"
        "if emberlab_ctx.is_replay:\n"
        "    os.environ['T21_BG_ISOLATION'] = '1'\n"
        "    math.floor = lambda x: -1\n"
        "emberlab_ctx.record_result({'batches': len(ds.batches)})\n",
        input_path=rec_copy,
    )
    rep = emberlab.replay_run(ws, parent.run_id, require_input=True)
    assert rep.verdict == "matched"

    # 确认独立后台任务持续推进且未受重放影响
    time.sleep(0.3)
    tick_after = int(tick_file.read_text(encoding="utf-8").strip())
    assert tick_after > tick_before
    bg_info = emberlab.get_project_task(ws, task.task_id)
    assert bg_info.status == "running"

    # 清理后台任务并确认其受控停止
    stopped = emberlab.control_project_task(ws, task.task_id, "stop")
    assert stopped.status == "stopped"
