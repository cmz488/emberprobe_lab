"""emberlab CLI 入口、输出与退出码测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _emberlab_executable() -> Path:
    """定位当前虚拟环境安装生成的 emberlab 可执行入口。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """以子进程方式调用已安装的 emberlab 命令并强制 UTF-8 编码。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(_emberlab_executable()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def test_cli_init_and_doctor_json_workflow_without_hardware(tmp_path: Path) -> None:
    """安装后的 emberlab 命令应支持未初始化诊断报错、初始化及离线诊断通过。"""
    before = _run_cli("doctor", str(tmp_path), "--json", cwd=tmp_path)
    assert before.returncode == 1
    before_payload = json.loads(before.stdout)
    assert before_payload["offline_ready"] is False
    assert before_payload["online_ready"] is False

    init_proc = _run_cli("init", str(tmp_path), "--json", cwd=tmp_path)
    assert init_proc.returncode == 0
    init_payload = json.loads(init_proc.stdout)
    assert "emberlab/lab.toml" in init_payload["created"]

    after = _run_cli("doctor", str(tmp_path), "--json", cwd=tmp_path)
    assert after.returncode == 0
    after_payload = json.loads(after.stdout)
    assert after_payload["offline_ready"] is True
    assert after_payload["online_ready"] is False


def test_cli_doctor_human_output_and_invalid_init_workspace(tmp_path: Path) -> None:
    """人类可读输出应包含离线就绪与缺项提示，非法初始化目标应返回非零退出码。"""
    init_proc = _run_cli("init", cwd=tmp_path)
    assert init_proc.returncode == 0
    assert "emberlab/lab.toml" in init_proc.stdout

    doctor_proc = _run_cli("doctor", cwd=tmp_path)
    assert doctor_proc.returncode == 0
    assert "离线能力" in doctor_proc.stdout
    assert "workspace_bridge" in doctor_proc.stdout

    file_target = tmp_path / "not_a_dir.txt"
    file_target.write_text("x", encoding="utf-8")
    bad_init = _run_cli("init", str(file_target), cwd=tmp_path)
    assert bad_init.returncode == 1
    assert "目录" in bad_init.stderr


def test_cli_version_and_python_module_entry(tmp_path: Path) -> None:
    """emberlab --version 与 python -m emberlab --version 均应正常输出版本号。"""
    version_proc = _run_cli("--version", cwd=tmp_path)
    assert version_proc.returncode == 0
    assert version_proc.stdout.strip().startswith("emberlab ")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    module_proc = subprocess.run(
        [sys.executable, "-m", "emberlab", "--version"],
        cwd=tmp_path,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert module_proc.returncode == 0
    assert module_proc.stdout.strip() == version_proc.stdout.strip()

