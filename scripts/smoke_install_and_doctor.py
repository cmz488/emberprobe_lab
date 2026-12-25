"""跨平台安装、初始化与无硬件离线诊断冒烟脚本（Linux / Windows）。"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import emberlab


def emberlab_executable() -> Path:
    """定位当前 Python 环境安装的 emberlab 命令路径。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def run_emberlab(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """以 UTF-8 模式运行 emberlab 子进程并返回结果。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(emberlab_executable()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def run_smoke() -> dict[str, object]:
    """在临时工作区执行导入、版本、未初始化诊断、初始化与离线诊断冒烟校验。"""
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="emberlab-smoke-") as tmp_dir:
        workspace = Path(tmp_dir)
        version_proc = run_emberlab("--version", cwd=workspace)
        before_proc = run_emberlab("doctor", str(workspace), "--json", cwd=workspace)
        init_proc = run_emberlab("init", str(workspace), "--json", cwd=workspace)
        after_proc = run_emberlab("doctor", str(workspace), "--json", cwd=workspace)

    before_json = json.loads(before_proc.stdout) if before_proc.stdout.strip() else {}
    init_json = json.loads(init_proc.stdout) if init_proc.stdout.strip() else {}
    after_json = json.loads(after_proc.stdout) if after_proc.stdout.strip() else {}

    if version_proc.returncode != 0:
        failures.append(f"emberlab --version 返回非零退出码：{version_proc.returncode}")
    if before_proc.returncode != 1 or before_json.get("offline_ready") is not False:
        failures.append("未初始化工作区应返回退出码 1 且 offline_ready=false")
    if init_proc.returncode != 0 or "emberlab/lab.toml" not in init_json.get("created", []):
        failures.append("emberlab init 未正常创建默认配置")
    if after_proc.returncode != 0 or after_json.get("offline_ready") is not True:
        failures.append("初始化后的离线诊断未通过")
    if after_json.get("online_ready") is not False:
        failures.append("无硬件临时目录不应误判为在线已连接")

    return {
        "schema_version": 1,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "os": platform.system(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "package_name": "emberprobe-lab",
        "package_version": importlib.metadata.version("emberprobe-lab"),
        "import_name": emberlab.__name__,
        "cli_command": "emberlab",
        "cli_version_output": version_proc.stdout.strip(),
        "hardware_tested": False,
        "passed": not failures,
        "failures": failures,
        "steps": {
            "doctor_before_init": {
                "returncode": before_proc.returncode,
                "offline_ready": before_json.get("offline_ready"),
                "online_ready": before_json.get("online_ready"),
            },
            "init": {
                "returncode": init_proc.returncode,
                "created": init_json.get("created", []),
            },
            "doctor_after_init": {
                "returncode": after_proc.returncode,
                "offline_ready": after_json.get("offline_ready"),
                "online_ready": after_json.get("online_ready"),
                "checks": after_json.get("checks", []),
            },
        },
    }


def _configure_stdio_utf8() -> None:
    """将标准输出与错误流切换为 UTF-8，确保 Windows 控制台可输出中文报告。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    """运行跨平台冒烟测试并将结果写入 JSON 文件或标准输出。"""
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="运行 emberlab 安装与离线诊断冒烟测试")
    parser.add_argument("--output", type=Path, default=None, help="冒烟结果 JSON 输出路径")
    args = parser.parse_args()

    result = run_smoke()
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
