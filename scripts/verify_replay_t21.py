"""T21 / A7 / A9 隔离工程真实 CLI 离线重放独立验证脚本（零真机、零真实凭据、仅临时目录）。"""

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


def _run_cli(*args: str, cwd: Path, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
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
    """尝试删除一次目录树，成功返回 None，遇到句柄占用等 OSError 返回异常对象。"""
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return exc
    return None


def _rmtree_with_retry(path: Path, *, timeout_s: float = 5.0) -> None:
    """删除目录树，兼容 Windows 后端退出后日志文件句柄短暂延迟释放。"""
    deadline = time.monotonic() + timeout_s
    while path.exists():
        err = _try_rmtree_once(path)
        if err is None:
            return
        if time.monotonic() >= deadline:
            raise err
        time.sleep(0.05)


def _rewrite_copied_id(run_dir: Path, new_id: str) -> None:
    """同步复制运行目录内的 run_id 与 integrity.json 供负例验证使用。"""
    from emberlab.run_store import write_run_integrity_manifest

    for rel in ("metadata.json", "results.json", "logs/execution.json"):
        path = run_dir / rel
        if path.is_file():
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["run_id"] = new_id
            path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_run_integrity_manifest(run_dir)


def _prepare_demo_project(base: Path) -> tuple[Path, Path, Path]:
    """在临时目录初始化隔离工程并写入测试脚本与录制数据副本。"""
    ws = base / "t21_isolated_proj"
    ws.mkdir(parents=True, exist_ok=True)
    init_proc = _run_cli("init", str(ws), "--json", cwd=ws)
    assert init_proc.returncode == 0, init_proc.stderr

    rec_copy = ws / "emberlab" / "rec_sample.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_copy)
    (ws / "emberlab" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    script = ws / "emberlab" / "scripts" / "t21_demo.py"
    script.write_text(
        "import matplotlib.pyplot as plt\n"
        "import numpy as np\n"
        "import emberlab\n\n"
        "run = emberlab_ctx.create_run(name='t21-verify')\n"
        "win = run.freeze_window(channels=['temperature'])\n"
        "stat = run.compute_statistics(win).statistics['temperature']\n"
        "fig, ax = plt.subplots(figsize=(3.2, 2.0))\n"
        "ax.plot(win.series['temperature'].timestamps, win.series['temperature'].values)\n"
        "emberlab_ctx.save_figure(fig, 't21_temp.png', title='T21 验证图')\n"
        "plt.close(fig)\n"
        "emberlab_ctx.record_result({\n"
        "    'mean_c': stat.mean,\n"
        "    'valid_count': stat.valid_count,\n"
        "    'unit': stat.unit,\n"
        "})\n",
        encoding="utf-8",
    )
    return (ws, script, rec_copy)


def _run_verification_in_dir(base: Path) -> dict[str, object]:
    """在指定临时根目录内执行 T21 离线重放正反例并组装结构化报告。"""
    ws, script, rec_copy = _prepare_demo_project(base)
    uninit = base / "t21_uninit"
    uninit.mkdir()
    try:
        assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0
        sub = _run_cli(
            "submit",
            str(ws),
            "--script",
            str(script),
            "--input",
            str(rec_copy),
            "--json",
            cwd=ws,
        )
        assert sub.returncode == 0, sub.stderr
        parent = json.loads(sub.stdout)
        parent_id = parent["run_id"]
        parent_dir = Path(parent["run_dir"])
        hashes_before = _dir_hashes(parent_dir)

        assert _run_cli("stop", str(ws), "--json", cwd=ws).returncode == 0
        rt_dir = runtime_dir_path(ws)
        if rt_dir.exists():
            _rmtree_with_retry(rt_dir)
        script.unlink()
        rec_copy.unlink()

        rep_proc = _run_cli(
            "replay",
            str(ws),
            parent_id,
            "--require-input",
            "--json",
            cwd=base,
        )
        assert rep_proc.returncode == 0, rep_proc.stderr
        rep = json.loads(rep_proc.stdout)
        assert rep["verdict"] == "matched"
        assert rep["within_tolerance"] is True
        assert rep["parent_run_id"] == parent_id
        assert rep["replay_run_id"] != parent_id
        assert rep["offline_guard"]["hardware_access_allowed"] is False
        assert rep["offline_guard"]["blocked_attempts"] == []
        assert _dir_hashes(parent_dir) == hashes_before

        # 缺输入负例
        runs_dir = ws / "emberlab" / "runs"
        miss_dir = runs_dir / "run-verify-missing"
        shutil.copytree(parent_dir, miss_dir)
        _rewrite_copied_id(miss_dir, "run-verify-missing")
        (miss_dir / "input" / "recording.json").unlink()
        miss_proc = _run_cli("replay", str(ws), "run-verify-missing", "--json", cwd=base)
        assert miss_proc.returncode == 1
        miss_json = json.loads(miss_proc.stdout)
        assert miss_json["verdict"] == "missing_materials"
        assert miss_json["code_executed"] is False

        # 篡改负例
        tamp_dir = runs_dir / "run-verify-tampered"
        shutil.copytree(parent_dir, tamp_dir)
        _rewrite_copied_id(tamp_dir, "run-verify-tampered")
        (tamp_dir / "snapshot" / "code.py").write_text(
            "raise RuntimeError('tampered')\n",
            encoding="utf-8",
        )
        tamp_proc = _run_cli("replay", str(ws), "run-verify-tampered", "--json", cwd=base)
        assert tamp_proc.returncode == 1
        tamp_json = json.loads(tamp_proc.stdout)
        assert tamp_json["verdict"] == "tampered"
        assert tamp_json["code_executed"] is False

        # 未授权工程拒绝负例
        unauth_proc = _run_cli("replay", str(uninit), parent_id, "--json", cwd=base)
        assert unauth_proc.returncode == 1
        unauth_code = json.loads(unauth_proc.stderr)["error"]["code"]
        assert unauth_code == "PROJECT_NOT_AUTHORIZED"
        assert not (uninit / "emberlab").exists()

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
                "stop_wipe_cache_delete_sources_replay_matched": True,
                "parent_dir_sha256_unchanged": True,
                "parent_child_lineage_preserved": True,
                "missing_materials_blocked_and_listed": True,
                "tampered_code_blocked_without_execution": True,
                "unauthorized_project_rejected": unauth_code,
                "hardware_access_allowed": rep["offline_guard"]["hardware_access_allowed"],
                "blocked_hardware_attempts": len(rep["offline_guard"]["blocked_attempts"]),
                "numeric_items_verified": len(rep["diff"]["numeric_comparisons"]),
            },
            "unverified_items": [
                (
                    "真实 MCU 与普通传感器在真实 EmberProbe 在线采样后的 A7 实机离线重放"
                    "（模拟与离线录制副本不等于实测）。"
                ),
            ],
        }
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)


def run_verification() -> dict[str, object]:
    """在隔离临时目录内执行完整 T21 CLI 正反例验证并返回脱敏结构化报告。"""
    with tempfile.TemporaryDirectory(prefix="emberlab-t21-verify-") as tmp:
        return _run_verification_in_dir(Path(tmp))


def main() -> int:
    """运行 T21 离线重放独立验证脚本并可选写出 JSON 证据文件。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab T21 离线重放隔离验证脚本")
    parser.add_argument("--output", default="", help="可选：输出结构化 JSON 报告路径")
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
