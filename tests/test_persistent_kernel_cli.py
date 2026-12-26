"""持久化 Kernel 工程后端真实跨进程 CLI、隔离与凭据边界测试（T14 / A4）。"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from emberlab.kernel_backend import (
    BACKEND_ID_HEADER,
    WORKSPACE_HEADER,
    backend_state_path,
    runtime_dir_path,
    stop_backend,
)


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
    """以真实独立子进程运行 emberlab CLI 并采集标准输出与错误。"""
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


def _spawn_cli(*args: str, cwd: Path) -> subprocess.Popen[str]:
    """启动异步独立 emberlab CLI 子进程，用于跨终端并发测试。"""
    return subprocess.Popen(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _wait_until(predicate: object, *, timeout_s: float = 15.0, interval_s: float = 0.05) -> None:
    """轮询等待指定条件在超时前成立。"""
    assert callable(predicate)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise AssertionError(f"条件在 {timeout_s:.1f}s 内未满足")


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


def test_cli_manual_start_status_stop_lifecycle_and_idempotency(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """CLI 应支持手动启动、查询、复用与停止工程后端，且权限收紧、不泄露凭据。"""
    ws = _init_isolated_project(tmp_path, "rig_lifecycle", managed_workspaces)

    before = _run_cli("status", str(ws), "--json", cwd=ws)
    assert before.returncode == 0
    before_json = json.loads(before.stdout)
    assert before_json["state"] == "stopped"
    assert before_json["running"] is False

    started = _run_cli("start", str(ws), "--json", cwd=ws)
    assert started.returncode == 0, started.stderr
    start_json = json.loads(started.stdout)
    assert start_json["state"] == "running"
    assert start_json["running"] is True
    assert start_json["already_running"] is False
    assert start_json["kernel_state"] == "idle"
    assert start_json["kernel_generation"] == 1
    assert isinstance(start_json["pid"], int) and start_json["pid"] > 0
    assert isinstance(start_json["kernel_pid"], int) and start_json["kernel_pid"] > 0

    state_file = backend_state_path(ws)
    assert state_file.is_file()
    raw_state = json.loads(state_file.read_text(encoding="utf-8"))
    secret_token = raw_state["token"]
    assert isinstance(secret_token, str) and len(secret_token) >= 32
    assert secret_token not in started.stdout
    assert secret_token not in started.stderr

    if os.name != "nt":
        assert (stat.S_IMODE(runtime_dir_path(ws).stat().st_mode) & 0o777) == 0o700
        assert (stat.S_IMODE(state_file.stat().st_mode) & 0o777) == 0o600
        conn_path = Path(raw_state["connection_file"])
        assert conn_path.parent == runtime_dir_path(ws)
        assert (stat.S_IMODE(conn_path.stat().st_mode) & 0o777) == 0o600

    reused = _run_cli("start", str(ws), "--json", cwd=ws)
    assert reused.returncode == 0, reused.stderr
    reuse_json = json.loads(reused.stdout)
    assert reuse_json["already_running"] is True
    assert reuse_json["backend_id"] == start_json["backend_id"]
    assert reuse_json["pid"] == start_json["pid"]
    assert reuse_json["kernel_id"] == start_json["kernel_id"]

    status_text = _run_cli("status", str(ws), cwd=ws)
    assert status_text.returncode == 0
    assert "运行中" in status_text.stdout
    assert start_json["backend_id"] in status_text.stdout
    assert secret_token not in status_text.stdout

    launcher_check = _run_cli(
        "connect",
        str(ws),
        "-c",
        (
            "import os, sys, time; "
            "print(os.environ.get('EMBERLAB_KERNEL_LAUNCHER'), "
            "time.sleep.__module__, "
            "time.sleep.__name__, "
            "any('HistoryManager.enabled=False' in a for a in sys.argv))"
        ),
        "--json",
        cwd=ws,
    )
    assert launcher_check.returncode == 0, launcher_check.stderr
    launcher_out = json.loads(launcher_check.stdout)["stdout"].strip().split()
    assert launcher_out[0] == "1"
    interrupt_file = runtime_dir_path(ws) / f"interrupt-{start_json['kernel_id']}.json"
    if sys.platform == "win32":
        assert launcher_out[1] == "emberlab._kernel_launcher"
        assert launcher_out[2] == "_interruptible_sleep"
        assert interrupt_file.is_file()
    else:
        assert not interrupt_file.exists()
    assert launcher_out[3] == "True"

    doctor_proc = _run_cli("doctor", str(ws), "--json", cwd=ws)
    assert doctor_proc.returncode == 0
    assert json.loads(doctor_proc.stdout)["offline_ready"] is True

    stopped = _run_cli("stop", str(ws), "--json", cwd=ws)
    assert stopped.returncode == 0, stopped.stderr
    stop_json = json.loads(stopped.stdout)
    assert stop_json["previous_state"] == "running"
    assert stop_json["state"] == "stopped"
    assert stop_json["already_stopped"] is False
    assert stop_json["previous_backend_id"] == start_json["backend_id"]
    assert "交互变量不再保留" in stop_json["impact_summary"]
    assert not state_file.exists()
    assert not interrupt_file.exists()

    stopped_again = _run_cli("stop", str(ws), "--json", cwd=ws)
    assert stopped_again.returncode == 0
    assert json.loads(stopped_again.stdout)["already_stopped"] is True

    after_stop = _run_cli("status", str(ws), "--json", cwd=ws)
    assert after_stop.returncode == 0
    assert json.loads(after_stop.stdout)["running"] is False

    connect_stopped = _run_cli("connect", str(ws), "-c", "1 + 1", "--json", cwd=ws)
    assert connect_stopped.returncode == 1
    err_payload = json.loads(connect_stopped.stderr)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "BACKEND_NOT_RUNNING"


def test_cli_cross_terminal_variable_persistence_and_repl_disconnect(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """断开一个终端 REPL 后，新终端子进程应能读取原交互变量、函数与导入状态。"""
    ws = _init_isolated_project(tmp_path, "rig_persist", managed_workspaces)

    start_proc = _run_cli("start", str(ws), "--json", cwd=ws)
    assert start_proc.returncode == 0, start_proc.stderr

    repl_input = (
        "import math\n"
        "gain_kp = 2.5\n"
        "def scale_value(x):\n"
        "    return gain_kp * x\n"
        "\n"
        ":status\n"
        ":quit\n"
    )
    term_a = _run_cli("connect", str(ws), cwd=ws, input_text=repl_input)
    assert term_a.returncode == 0, term_a.stderr
    assert "已连接到工程持久化 Kernel" in term_a.stdout
    assert "已断开终端连接，工程后端与持久化 Kernel 仍在后台运行" in term_a.stdout

    term_b = _run_cli(
        "connect",
        str(ws),
        "-c",
        "print(f'{scale_value(4):.1f}', int(math.sqrt(81)))",
        "--json",
        cwd=ws,
    )
    assert term_b.returncode == 0, term_b.stderr
    payload_b = json.loads(term_b.stdout)
    assert payload_b["status"] == "ok"
    assert payload_b["stdout"].strip() == "10.0 9"

    term_err = _run_cli("connect", str(ws), "-c", "1 / 0", "--json", cwd=ws)
    assert term_err.returncode == 1
    payload_err = json.loads(term_err.stdout)
    assert payload_err["status"] == "error"
    assert payload_err["error"]["ename"] == "ZeroDivisionError"

    term_c = _run_cli(
        "connect",
        str(ws),
        "-c",
        "-",
        "--json",
        cwd=ws,
        input_text="gain_kp + 0.5\n",
    )
    assert term_c.returncode == 0, term_c.stderr
    payload_c = json.loads(term_c.stdout)
    assert payload_c["status"] == "ok"
    assert payload_c["result_text"] == "3.0"


def test_cli_project_isolation_and_credential_boundaries(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """两个工程应拥有独立后端与持久化 Kernel，变量、凭据、重置与停机互不干扰。"""
    ws_a = _init_isolated_project(tmp_path, "proj_alpha", managed_workspaces)
    ws_b = _init_isolated_project(tmp_path, "proj_beta", managed_workspaces)

    start_a = json.loads(_run_cli("start", str(ws_a), "--json", cwd=ws_a).stdout)
    start_b = json.loads(_run_cli("start", str(ws_b), "--json", cwd=ws_b).stdout)
    assert start_a["backend_id"] != start_b["backend_id"]
    assert start_a["pid"] != start_b["pid"]
    assert start_a["kernel_id"] != start_b["kernel_id"]
    assert start_a["kernel_pid"] != start_b["kernel_pid"]

    state_a = json.loads(backend_state_path(ws_a).read_text(encoding="utf-8"))
    state_b = json.loads(backend_state_path(ws_b).read_text(encoding="utf-8"))
    assert state_a["port"] != state_b["port"]
    assert state_a["token"] != state_b["token"]

    set_a = _run_cli(
        "connect",
        str(ws_a),
        "-c",
        "tag = 'alpha'; secret_a = 101",
        "--json",
        cwd=ws_a,
    )
    set_b = _run_cli(
        "connect",
        str(ws_b),
        "-c",
        "tag = 'beta'; secret_b = 202",
        "--json",
        cwd=ws_b,
    )
    assert set_a.returncode == 0 and set_b.returncode == 0

    chk_a = json.loads(
        _run_cli(
            "connect",
            str(ws_a),
            "-c",
            "print(tag, 'secret_b' in globals())",
            "--json",
            cwd=ws_a,
        ).stdout
    )
    chk_b = json.loads(
        _run_cli(
            "connect",
            str(ws_b),
            "-c",
            "print(tag, 'secret_a' in globals())",
            "--json",
            cwd=ws_b,
        ).stdout
    )
    assert chk_a["stdout"].strip() == "alpha False"
    assert chk_b["stdout"].strip() == "beta False"

    url_a = f"http://{state_a['host']}:{state_a['port']}/v1/status"
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        bad_token = client.get(
            url_a,
            headers={
                "Authorization": "Bearer wrong-token",
                WORKSPACE_HEADER: str(ws_a.resolve()),
            },
        )
        assert bad_token.status_code == 401

        cross_ws = client.get(
            url_a,
            headers={
                "Authorization": f"Bearer {state_a['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: state_a["backend_id"],
            },
        )
        assert cross_ws.status_code == 403
        assert cross_ws.json()["error"]["code"] == "PROJECT_MISMATCH"

        wrong_bid = client.get(
            url_a,
            headers={
                "Authorization": f"Bearer {state_a['token']}",
                WORKSPACE_HEADER: str(ws_a.resolve()),
                BACKEND_ID_HEADER: state_b["backend_id"],
            },
        )
        assert wrong_bid.status_code == 403
        assert wrong_bid.json()["error"]["code"] == "BACKEND_MISMATCH"

    assert _run_cli("restart", str(ws_a), "--json", cwd=ws_a).returncode == 0
    assert _run_cli("stop", str(ws_a), "--json", cwd=ws_a).returncode == 0

    still_b = json.loads(_run_cli("status", str(ws_b), "--json", cwd=ws_b).stdout)
    assert still_b["running"] is True
    assert still_b["backend_id"] == start_b["backend_id"]
    assert still_b["kernel_pid"] == start_b["kernel_pid"]

    read_b = json.loads(
        _run_cli("connect", str(ws_b), "-c", "print(tag, secret_b)", "--json", cwd=ws_b).stdout
    )
    assert read_b["stdout"].strip() == "beta 202"

    for log_name in ("backend.log", "kernel.log"):
        log_path = runtime_dir_path(ws_b) / log_name
        if log_path.is_file():
            content = log_path.read_text(encoding="utf-8", errors="replace")
            assert state_b["token"] not in content


def test_cli_cross_process_interrupt_preserves_variables_and_reports_state(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """跨终端中断正在运行的前台计算应终止执行、说明状态变化并保留既有交互变量。"""
    ws = _init_isolated_project(tmp_path, "rig_interrupt", managed_workspaces)
    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0

    prep = _run_cli(
        "connect",
        str(ws),
        "-c",
        "preserved_note = 'kept_across_interrupt'",
        "--json",
        cwd=ws,
    )
    assert prep.returncode == 0

    idle_int = _run_cli("interrupt", str(ws), "--json", cwd=ws)
    assert idle_int.returncode == 0
    idle_payload = json.loads(idle_int.stdout)
    assert idle_payload["interrupted"] is False
    assert idle_payload["previous_kernel_state"] == "idle"
    assert idle_payload["namespace_preserved"] is True

    marker = ws / "busy.flag"
    busy_code = (
        "import pathlib, time\n"
        f"pathlib.Path({str(marker)!r}).write_text('running', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    long_proc = _spawn_cli("connect", str(ws), "-c", busy_code, "--json", cwd=ws)
    try:
        _wait_until(marker.is_file, timeout_s=10.0)

        def _is_busy() -> bool:
            st = _run_cli("status", str(ws), "--json", cwd=ws)
            return st.returncode == 0 and json.loads(st.stdout)["kernel_state"] == "busy"

        _wait_until(_is_busy, timeout_s=10.0)

        int_proc = _run_cli("interrupt", str(ws), "--json", cwd=ws)
        assert int_proc.returncode == 0, int_proc.stderr
        int_json = json.loads(int_proc.stdout)
        assert int_json["interrupted"] is True
        assert int_json["previous_kernel_state"] == "busy"
        assert int_json["namespace_preserved"] is True
        assert int_json["active_execution_id"] is not None
        assert "交互变量保留" in int_json["impact_summary"]

        stdout_long, stderr_long = long_proc.communicate(timeout=10.0)
        assert long_proc.returncode == 130, stderr_long
        long_json = json.loads(stdout_long)
        assert long_json["status"] == "interrupted"
        assert long_json["error"]["ename"] == "KeyboardInterrupt"
    finally:
        if long_proc.poll() is None:
            long_proc.kill()
            long_proc.wait(timeout=5.0)

    after_int = _run_cli(
        "connect",
        str(ws),
        "-c",
        "print(preserved_note)",
        "--json",
        cwd=ws,
    )
    assert after_int.returncode == 0, after_int.stderr
    assert json.loads(after_int.stdout)["stdout"].strip() == "kept_across_interrupt"


def test_cli_restart_clears_namespace_and_reports_state_change(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """重置 Kernel 应清空交互变量、递增代次并向用户明确说明变更与保留边界。"""
    ws = _init_isolated_project(tmp_path, "rig_restart", managed_workspaces)
    start_json = json.loads(_run_cli("start", str(ws), "--json", cwd=ws).stdout)

    set_var = _run_cli("connect", str(ws), "-c", "ephemeral_state = 404", "--json", cwd=ws)
    assert set_var.returncode == 0

    restarted = _run_cli("restart", str(ws), "--json", cwd=ws)
    assert restarted.returncode == 0, restarted.stderr
    restart_json = json.loads(restarted.stdout)
    assert restart_json["backend_preserved"] is True
    assert restart_json["namespace_cleared"] is True
    assert restart_json["previous_kernel_generation"] == 1
    assert restart_json["kernel_generation"] == 2
    assert restart_json["previous_kernel_id"] == start_json["kernel_id"]
    assert restart_json["kernel_id"] != start_json["kernel_id"]
    assert restart_json["previous_kernel_pid"] != restart_json["kernel_pid"]
    assert restart_json["kernel_state"] == "idle"
    assert "已清空" in restart_json["impact_summary"]

    verify_cleared = _run_cli(
        "connect",
        str(ws),
        "-c",
        "print('ephemeral_state' in globals())",
        "--json",
        cwd=ws,
    )
    assert verify_cleared.returncode == 0, verify_cleared.stderr
    assert json.loads(verify_cleared.stdout)["stdout"].strip() == "False"

    restart_human = _run_cli("restart", str(ws), cwd=ws)
    assert restart_human.returncode == 0
    assert "代次 2" in restart_human.stdout and "代次 3" in restart_human.stdout
    assert "已清空" in restart_human.stdout


def test_authorization_and_stale_or_tampered_state_boundaries(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """未授权工程、篡改跨工程状态文件与陈旧 PID 状态文件均应正确拦截或恢复。"""
    uninit = tmp_path / "uninitialized_dir"
    uninit.mkdir()
    for cmd in ("start", "status", "stop", "interrupt", "restart"):
        proc = _run_cli(cmd, str(uninit), "--json", cwd=uninit)
        assert proc.returncode == 1
        err = json.loads(proc.stderr)
        assert err["error"]["code"] == "PROJECT_NOT_AUTHORIZED"
    assert not runtime_dir_path(uninit).exists()

    ws = _init_isolated_project(tmp_path, "rig_boundary", managed_workspaces)
    other_ws = _init_isolated_project(tmp_path, "rig_other", managed_workspaces)

    rdir = runtime_dir_path(ws)
    rdir.mkdir(parents=True, exist_ok=True)
    state_file = backend_state_path(ws)
    tampered = {
        "schema_version": 1,
        "backend_id": "backend-tampered",
        "workspace": str(other_ws.resolve()),
        "project_name": "rig_other",
        "pid": os.getpid(),
        "host": "127.0.0.1",
        "port": 59999,
        "token": "fake-token-value",
        "kernel_id": "kern-tampered",
        "kernel_pid": None,
        "kernel_generation": 1,
        "connection_file": "",
        "started_at": "2026-01-01T00:00:00+00:00",
        "kernel_started_at": "2026-01-01T00:00:00+00:00",
    }
    state_file.write_text(json.dumps(tampered), encoding="utf-8")

    tampered_status = _run_cli("status", str(ws), "--json", cwd=ws)
    assert tampered_status.returncode == 1
    assert json.loads(tampered_status.stderr)["error"]["code"] == "PROJECT_MISMATCH"

    stale = dict(tampered)
    stale["workspace"] = str(ws.resolve())
    stale["project_name"] = "rig_boundary"
    stale["pid"] = 999_999_999
    state_file.write_text(json.dumps(stale), encoding="utf-8")

    stale_status = _run_cli("status", str(ws), "--json", cwd=ws)
    assert stale_status.returncode == 0
    assert json.loads(stale_status.stdout)["state"] == "stale"

    recovered = _run_cli("start", str(ws), "--json", cwd=ws)
    assert recovered.returncode == 0, recovered.stderr
    rec_json = json.loads(recovered.stdout)
    assert rec_json["running"] is True
    assert rec_json["recovered_stale_state"] is True


def test_cli_concurrent_start_busy_restart_dead_kernel_and_no_home_pollution(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """并发启动应复用单实例、忙时重置与崩溃恢复应生效，且不向用户主目录写入任何文件。"""
    fake_home = tmp_path / "isolated_home"
    fake_home.mkdir()
    ws = _init_isolated_project(tmp_path, "rig_resilience", managed_workspaces)

    env = _cli_env()
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)

    p1 = subprocess.Popen(
        [str(_emberlab_exe()), "start", str(ws), "--json"],
        cwd=ws,
        env=env,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    p2 = subprocess.Popen(
        [str(_emberlab_exe()), "start", str(ws), "--json"],
        cwd=ws,
        env=env,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out1, err1 = p1.communicate(timeout=30.0)
    out2, err2 = p2.communicate(timeout=30.0)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    j1 = json.loads(out1)
    j2 = json.loads(out2)
    assert j1["backend_id"] == j2["backend_id"]
    assert j1["pid"] == j2["pid"]
    assert j1["kernel_id"] == j2["kernel_id"]
    assert sorted([j1["already_running"], j2["already_running"]]) == [False, True]

    marker = ws / "busy_restart.flag"
    busy_code = (
        "import pathlib, time\n"
        f"pathlib.Path({str(marker)!r}).write_text('1', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    long_proc = _spawn_cli("connect", str(ws), "-c", busy_code, "--json", cwd=ws)
    try:
        _wait_until(marker.is_file, timeout_s=10.0)
        restarted = _run_cli("restart", str(ws), "--json", cwd=ws)
        assert restarted.returncode == 0, restarted.stderr
        r_json = json.loads(restarted.stdout)
        assert r_json["kernel_generation"] == 2
        assert r_json["namespace_cleared"] is True

        long_out, _long_err = long_proc.communicate(timeout=10.0)
        assert long_proc.returncode == 130
        assert json.loads(long_out)["status"] == "interrupted"
    finally:
        if long_proc.poll() is None:
            long_proc.kill()
            long_proc.wait(timeout=5.0)

    crash_proc = _run_cli("connect", str(ws), "-c", "import os; os._exit(2)", "--json", cwd=ws)
    assert crash_proc.returncode == 1

    dead_status = json.loads(_run_cli("status", str(ws), "--json", cwd=ws).stdout)
    assert dead_status["running"] is True
    assert dead_status["kernel_state"] == "dead"

    recovered = _run_cli("restart", str(ws), "--json", cwd=ws)
    assert recovered.returncode == 0, recovered.stderr
    assert json.loads(recovered.stdout)["kernel_generation"] == 3

    alive_check = _run_cli("connect", str(ws), "-c", "print(6 * 7)", "--json", cwd=ws)
    assert alive_check.returncode == 0
    assert json.loads(alive_check.stdout)["stdout"].strip() == "42"

    stop_proc = subprocess.run(
        [str(_emberlab_exe()), "stop", str(ws), "--json"],
        cwd=ws,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20.0,
        check=False,
    )
    assert stop_proc.returncode == 0, stop_proc.stderr
    assert list(fake_home.iterdir()) == []


def test_auto_start_sdk_disconnect_and_symlink_rejection(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """connect --auto-start 与 SDK 断开重连应保留状态，符号链接状态文件应被拒绝。"""
    import emberlab

    ws = _init_isolated_project(tmp_path, "rig_sdk", managed_workspaces)
    auto_proc = _run_cli(
        "connect",
        str(ws),
        "--auto-start",
        "-c",
        "auto_var = 'ready'",
        "--json",
        cwd=ws,
    )
    assert auto_proc.returncode == 0, auto_proc.stderr
    assert json.loads(auto_proc.stdout)["status"] == "ok"

    with emberlab.connect_kernel(ws) as client:
        res = client.execute("print(auto_var)")
        assert res.status == "ok"
        assert res.stdout.strip() == "ready"
    assert client.closed is True
    with pytest.raises(emberlab.BackendOperationError):
        client.status()

    after_close = emberlab.get_backend_status(ws)
    assert after_close.running is True

    if os.name != "nt":
        ws_sym = _init_isolated_project(tmp_path, "rig_symlink", managed_workspaces)
        sym_rdir = runtime_dir_path(ws_sym)
        sym_rdir.mkdir(parents=True, exist_ok=True)
        backend_state_path(ws_sym).symlink_to(backend_state_path(ws))
        sym_status = _run_cli("status", str(ws_sym), "--json", cwd=ws_sym)
        assert sym_status.returncode == 1
        assert json.loads(sym_status.stderr)["error"]["code"] == "STATE_SYMLINK_REJECTED"


def test_cli_queued_execute_timeout_cancels_without_late_side_effects(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """排队超时被拒收的 execute 不得在锁释放后延迟执行，且单次执行自身超时保持生效。"""
    ws = _init_isolated_project(tmp_path, "rig_queue_timeout", managed_workspaces)
    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0

    busy_flag = ws / "busy_a.flag"
    late_marker = ws / "must_not_exist.flag"
    code_a = (
        "import pathlib, time\n"
        f"pathlib.Path({str(busy_flag)!r}).write_text('a', encoding='utf-8')\n"
        "time.sleep(15)\n"
    )
    proc_a = _spawn_cli("connect", str(ws), "-c", code_a, "--json", cwd=ws)
    try:
        _wait_until(busy_flag.is_file, timeout_s=10.0)

        code_b = (
            "import pathlib\n"
            f"pathlib.Path({str(late_marker)!r}).write_text('executed', encoding='utf-8')\n"
        )
        t0 = time.monotonic()
        proc_b = _run_cli(
            "connect",
            str(ws),
            "-c",
            code_b,
            "--timeout",
            "0.2",
            "--json",
            cwd=ws,
            timeout=10.0,
        )
        elapsed_b = time.monotonic() - t0
        assert proc_b.returncode == 1
        assert elapsed_b < 5.0
        err_b = json.loads(proc_b.stderr)
        assert err_b["ok"] is False
        assert err_b["error"]["code"] == "KERNEL_BUSY"
        assert not late_marker.exists()

        int_res = _run_cli("interrupt", str(ws), "--json", cwd=ws)
        assert int_res.returncode == 0, int_res.stderr
        stdout_a, stderr_a = proc_a.communicate(timeout=10.0)
        assert proc_a.returncode == 130, stderr_a
        assert json.loads(stdout_a)["status"] == "interrupted"
    finally:
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5.0)

    time.sleep(0.4)
    assert not late_marker.exists()

    after_queue = json.loads(_run_cli("status", str(ws), "--json", cwd=ws).stdout)
    assert after_queue["kernel_state"] == "idle"
    assert after_queue["execution_count"] == 1

    self_timeout = _run_cli(
        "connect",
        str(ws),
        "-c",
        "import time; time.sleep(15)",
        "--timeout",
        "0.8",
        "--json",
        cwd=ws,
        timeout=15.0,
    )
    assert self_timeout.returncode == 1
    st_json = json.loads(self_timeout.stdout)
    assert st_json["status"] == "timeout"

    still_ok = _run_cli("connect", str(ws), "-c", "print('ok_after_timeout')", "--json", cwd=ws)
    assert still_ok.returncode == 0, still_ok.stderr
    assert json.loads(still_ok.stdout)["stdout"].strip() == "ok_after_timeout"


def test_kernel_launcher_interrupt_bridge_wakes_main_thread_sleep(tmp_path: Path) -> None:
    """本地回环中断通道应拒绝错误令牌，并在正确令牌到达时即时唤醒主线程 sleep。"""
    import socket
    import threading

    import ipykernel.parentpoller as parentpoller

    from emberlab import _backend_server, _kernel_launcher

    orig_sleep = time.sleep
    orig_int = parentpoller.interrupt_main
    desc_file = tmp_path / "interrupt-test.json"
    server_sock, stop_event, port, _token = _kernel_launcher.start_local_interrupt_listener(
        desc_file
    )
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5) as sock:
            sock.settimeout(1.0)
            sock.sendall(b"wrong-token\n")
            assert sock.recv(16) == b""

        _kernel_launcher.install_windows_interrupt_bridge()

        def _trigger() -> None:
            orig_sleep(0.15)
            assert _backend_server._send_local_interrupt(desc_file) is True

        thread = threading.Thread(target=_trigger, daemon=True)
        thread.start()
        t0 = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            time.sleep(10.0)
        assert time.monotonic() - t0 < 2.0
        thread.join(timeout=2.0)
    finally:
        stop_event.set()
        with contextlib.suppress(OSError):
            server_sock.close()
        time.sleep = orig_sleep
        parentpoller.interrupt_main = orig_int
