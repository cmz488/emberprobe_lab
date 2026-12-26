"""执行权限、双工程隔离、路径/资源边界、脱敏审计与故障不串扰集成测试（T18 / A8）。"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

import emberlab
from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.isolation import (
    AUDIT_LOG_FILENAME,
    EXTERNAL_PATH_PREFIX,
    REDACTED_MARKER,
    BoundaryViolationError,
    ResourceLimitError,
    build_sanitized_kernel_env,
    is_sensitive_env_key,
    load_execution_policy,
    redact_external_path,
    redact_mapping,
    redact_text,
    validate_limits_config,
    validate_project_paths,
)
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


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造强制 UTF-8 编解码的子进程环境变量。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def _run_cli(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程执行 emberlab CLI 并采集标准输出与错误。"""
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(extra_env),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _spawn_cli(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    """启动异步独立 emberlab CLI 子进程用于并发压力与串扰测试。"""
    return subprocess.Popen(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(extra_env),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _read_tick(path: Path) -> int | None:
    """安全读取心跳文件中的整数计数值，遇并发读写或截断空文本时返回 None 重试。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def _wait_tick_value(path: Path, timeout_s: float = 5.0) -> int:
    """等待心跳文件可读出有效整数并返回该值。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = _read_tick(path)
        if val is not None:
            return val
        time.sleep(0.02)
    raise AssertionError(f"心跳文件在 {timeout_s:.1f}s 内未读出有效整数：{path}")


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


def _init_project(base: Path, name: str, tracked: list[Path]) -> Path:
    """创建并初始化隔离测试工程目录并登记自动清理。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    proc = _run_cli("init", str(ws), "--json", cwd=ws)
    assert proc.returncode == 0, proc.stderr
    tracked.append(ws)
    return ws


def _append_limits(workspace: Path, lines: list[str]) -> None:
    """向测试工程的 lab.toml 追加 [limits] 配置段。"""
    lab_toml = workspace / "emberlab" / "lab.toml"
    content = lab_toml.read_text(encoding="utf-8") + "\n[limits]\n" + "\n".join(lines) + "\n"
    lab_toml.write_text(content, encoding="utf-8")


def _assert_no_secrets_in_runtime_logs(workspace: Path, secrets_list: list[str]) -> None:
    """核验工程运行态全部日志与审计文件中不包含任意明文凭据。"""
    rdir = runtime_dir_path(workspace)
    for fname in ("backend.log", "kernel.log", AUDIT_LOG_FILENAME):
        fpath = rdir / fname
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        for secret in secrets_list:
            assert secret not in text, f"在 {fname} 中发现未脱敏凭据"


def test_redaction_env_sanitization_and_config_path_validation(tmp_path: Path) -> None:
    """脱敏器、环境变量清洗、路径边界与配额解析应对全部反例生效。"""
    ws = tmp_path / "proj_unit"
    ws.mkdir()
    emberlab.init_project(ws)

    canary = "canary-secret-token-xyz-987654"
    raw = (
        f"Authorization: Bearer {canary}; api_key=sk-1234567890abcdef1234; "
        "password=my_secret_pw; url=https://alice:hunter2@127.0.0.1:8080/api"
    )
    cleaned = redact_text(raw, extra_secrets=(canary,), workspace=ws)
    assert canary not in cleaned
    assert "sk-1234567890abcdef1234" not in cleaned
    assert "my_secret_pw" not in cleaned
    assert "hunter2" not in cleaned
    assert REDACTED_MARKER in cleaned

    mapped = redact_mapping(
        {"token": "plain-tok", "nested": {"password": "p1", "note": f"got {canary}"}},
        extra_secrets=(canary,),
    )
    assert mapped["token"] == REDACTED_MARKER
    assert mapped["nested"]["password"] == REDACTED_MARKER  # type: ignore[index]
    assert canary not in str(mapped["nested"]["note"])  # type: ignore[index]

    external_path = tmp_path / "other_secret_proj" / "private.py"
    masked = redact_external_path(external_path, ws)
    assert masked == f"{EXTERNAL_PATH_PREFIX}/private.py"
    assert "other_secret_proj" not in masked

    assert is_sensitive_env_key("GITHUB_TOKEN") is True
    assert is_sensitive_env_key("AWS_SECRET_ACCESS_KEY") is True
    assert is_sensitive_env_key("EMBERPROBE_BRIDGE_INSTANCE") is True
    assert is_sensitive_env_key("SSH_AUTH_SOCK") is True
    assert is_sensitive_env_key("GPG_AGENT_INFO") is True
    assert is_sensitive_env_key("DBUS_SESSION_BUS_ADDRESS") is True
    assert is_sensitive_env_key("KUBECONFIG") is True
    assert is_sensitive_env_key("DOCKER_HOST") is True
    assert is_sensitive_env_key("NETRC") is True
    assert is_sensitive_env_key("HTTPS_PROXY") is True
    assert is_sensitive_env_key("PATH") is False

    sanitized = build_sanitized_kernel_env(
        ws / "emberlab" / ".runtime",
        base_env={
            "PATH": "/usr/bin",
            "GITHUB_TOKEN": "ghp_1234567890abcdefghij",
            "EMBERPROBE_BRIDGE_REGISTRY": "/tmp/fake",
            "CUSTOM_API_KEY": "secret-val",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
            "GPG_AGENT_INFO": "/tmp/fake-gpg",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/fake-dbus",
            "KUBECONFIG": "/tmp/fake-kube",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "NETRC": "/tmp/fake-netrc",
            "HTTPS_PROXY": "http://user:pass@127.0.0.1:8888",
            "SAFE_FLAG": "ok",
        },
    )
    for stripped_key in (
        "GITHUB_TOKEN",
        "EMBERPROBE_BRIDGE_REGISTRY",
        "CUSTOM_API_KEY",
        "SSH_AUTH_SOCK",
        "GPG_AGENT_INFO",
        "DBUS_SESSION_BUS_ADDRESS",
        "KUBECONFIG",
        "DOCKER_HOST",
        "NETRC",
        "HTTPS_PROXY",
    ):
        assert stripped_key not in sanitized
    assert sanitized["SAFE_FLAG"] == "ok"
    assert str(ws / "emberlab" / ".runtime") in sanitized["TMPDIR"]

    bad_paths = [
        {
            "scripts_dir": "../outside",
            "algorithms_dir": "algorithms",
            "experiments_dir": "experiments",
            "runs_dir": "runs",
        },
        {
            "scripts_dir": "scripts",
            "algorithms_dir": "algorithms",
            "experiments_dir": "experiments",
            "runs_dir": str(tmp_path / "abs_runs"),
        },
        {
            "scripts_dir": ".runtime/scripts",
            "algorithms_dir": "algorithms",
            "experiments_dir": "experiments",
            "runs_dir": "runs",
        },
    ]
    for cfg in bad_paths:
        with pytest.raises(BoundaryViolationError):
            validate_project_paths(ws, cfg)

    with pytest.raises(ResourceLimitError):
        validate_limits_config({"max_execute_timeout_s": -1})
    with pytest.raises(ResourceLimitError):
        validate_limits_config({"max_memory_mb": 4})


def test_dual_project_parallel_isolation_variables_tasks_artifacts_credentials(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """双工程并行时，变量、隔离后台任务、产物与三重凭据应完全互不混用且日志脱敏。"""
    fake_home = tmp_path / "isolated_home"
    fake_home.mkdir()
    ws_a = _init_project(tmp_path, "proj_alpha", managed_workspaces)
    ws_b = _init_project(tmp_path, "proj_beta", managed_workspaces)

    host_canary = "canary-parent-secret-token-778899"
    base_extra = {
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "EMBERLAB_TEST_SECRET_TOKEN": host_canary,
        "GITHUB_TOKEN": "ghp_canary0123456789abcdef",
    }

    p_a = _spawn_cli("start", str(ws_a), "--json", cwd=ws_a, extra_env=base_extra)
    p_b = _spawn_cli("start", str(ws_b), "--json", cwd=ws_b, extra_env=base_extra)
    out_a, err_a = p_a.communicate(timeout=45.0)
    out_b, err_b = p_b.communicate(timeout=45.0)
    assert p_a.returncode == 0, err_a
    assert p_b.returncode == 0, err_b

    st_a = json.loads(out_a)
    st_b = json.loads(out_b)
    assert st_a["backend_id"] != st_b["backend_id"]
    assert st_a["pid"] != st_b["pid"]
    assert st_a["kernel_id"] != st_b["kernel_id"]
    assert st_a["kernel_pid"] != st_b["kernel_pid"]

    rec_a = json.loads(backend_state_path(ws_a).read_text(encoding="utf-8"))
    rec_b = json.loads(backend_state_path(ws_b).read_text(encoding="utf-8"))
    assert rec_a["port"] != rec_b["port"]
    assert rec_a["token"] != rec_b["token"]
    assert rec_a["connection_file"] != rec_b["connection_file"]

    if os.name != "nt":
        assert (stat.S_IMODE(runtime_dir_path(ws_a).stat().st_mode) & 0o777) == 0o700
        assert (stat.S_IMODE(backend_state_path(ws_a).stat().st_mode) & 0o777) == 0o600

    env_chk = _run_cli(
        "connect",
        str(ws_a),
        "-c",
        (
            "import os; print('EMBERLAB_TEST_SECRET_TOKEN' in os.environ, "
            "'GITHUB_TOKEN' in os.environ)"
        ),
        "--json",
        cwd=ws_a,
    )
    assert env_chk.returncode == 0, env_chk.stderr
    assert json.loads(env_chk.stdout)["stdout"].strip() == "False False"

    assert (
        _run_cli("connect", str(ws_a), "-c", "shared = 'A'; only_a = 11", "--json", cwd=ws_a)
        .returncode
        == 0
    )
    assert (
        _run_cli("connect", str(ws_b), "-c", "shared = 'B'; only_b = 22", "--json", cwd=ws_b)
        .returncode
        == 0
    )

    val_a = json.loads(
        _run_cli(
            "connect",
            str(ws_a),
            "-c",
            "print(shared, 'only_b' in globals())",
            "--json",
            cwd=ws_a,
        ).stdout
    )
    val_b = json.loads(
        _run_cli(
            "connect",
            str(ws_b),
            "-c",
            "print(shared, 'only_a' in globals())",
            "--json",
            cwd=ws_b,
        ).stdout
    )
    assert val_a["stdout"].strip() == "A False"
    assert val_b["stdout"].strip() == "B False"

    script_a = ws_a / "emberlab" / "scripts" / "loop_a.py"
    script_b = ws_b / "emberlab" / "scripts" / "loop_b.py"
    tick_a = ws_a / "emberlab" / "runs" / "tick_a.txt"
    tick_b = ws_b / "emberlab" / "runs" / "tick_b.txt"
    loop_template = (
        "import contextlib\n"
        "from pathlib import Path\n"
        "tick_file = Path({tick_path!r})\n"
        "tmp_file = tick_file.with_suffix('.tmp')\n"
        "tick_file.parent.mkdir(parents=True, exist_ok=True)\n"
        "step = 0\n"
        "while True:\n"
        "    step += 1\n"
        "    emberlab_checkpoint()\n"
        "    with contextlib.suppress(OSError):\n"
        "        tmp_file.write_text(str(step), encoding='utf-8')\n"
        "        tmp_file.replace(tick_file)\n"
        "    emberlab_sleep(0.05)\n"
    )
    script_a.write_text(loop_template.format(tick_path=str(tick_a)), encoding="utf-8")
    script_b.write_text(loop_template.format(tick_path=str(tick_b)), encoding="utf-8")

    task_a_proc = _run_cli(
        "tasks",
        str(ws_a),
        "--submit-script",
        "emberlab/scripts/loop_a.py",
        "--artifact",
        "tasks/alpha_task.json",
        "--json",
        cwd=ws_a,
    )
    task_b_proc = _run_cli(
        "tasks",
        str(ws_b),
        "--submit-script",
        "emberlab/scripts/loop_b.py",
        "--artifact",
        "tasks/beta_task.json",
        "--json",
        cwd=ws_b,
    )
    assert task_a_proc.returncode == 0, task_a_proc.stderr
    assert task_b_proc.returncode == 0, task_b_proc.stderr
    task_a_id = json.loads(task_a_proc.stdout)["task_id"]
    task_b_id = json.loads(task_b_proc.stdout)["task_id"]
    assert task_a_id != task_b_id

    _wait_until(tick_a.is_file, timeout_s=10.0)
    _wait_until(tick_b.is_file, timeout_s=10.0)

    list_a = [item.task_id for item in emberlab.list_project_tasks(ws_a)]
    list_b = [item.task_id for item in emberlab.list_project_tasks(ws_b)]
    assert task_a_id in list_a and task_b_id not in list_a
    assert task_b_id in list_b and task_a_id not in list_b

    with pytest.raises(emberlab.BackendOperationError) as cross_get:
        emberlab.get_project_task(ws_b, task_a_id)
    assert cross_get.value.code == "TASK_NOT_FOUND"

    with pytest.raises(emberlab.BackendOperationError) as cross_ctrl:
        emberlab.control_project_task(ws_b, task_a_id, "stop")
    assert cross_ctrl.value.code == "TASK_NOT_FOUND"

    paused = emberlab.control_project_task(ws_a, task_a_id, "pause")
    assert paused.status == "paused"
    time.sleep(0.15)
    a_paused_step = _wait_tick_value(tick_a)
    b_before = _wait_tick_value(tick_b)
    time.sleep(0.25)
    assert _wait_tick_value(tick_a) == a_paused_step
    assert _wait_tick_value(tick_b) > b_before

    resumed = emberlab.control_project_task(ws_a, task_a_id, "resume")
    assert resumed.status == "running"
    _wait_until(
        lambda: (v := _read_tick(tick_a)) is not None and v > a_paused_step,
        timeout_s=5.0,
    )

    stopped_a = emberlab.control_project_task(ws_a, task_a_id, "stop")
    assert stopped_a.status == "stopped"
    assert emberlab.get_project_task(ws_b, task_b_id).status == "running"
    emberlab.control_project_task(ws_b, task_b_id, "stop")

    calc_a_rel = _write_simple_script(ws_a, "calc_a.py", "print('ok_a')")
    exec_a = emberlab.execute_project_script(
        ws_a,
        calc_a_rel,
        artifact_path="alpha_exec.json",
    )
    assert exec_a.status == "ok"
    assert exec_a.artifact_path == "emberlab/runs/alpha_exec.json"
    read_own = emberlab.read_project_artifact(ws_a, "alpha_exec.json")
    assert "ok_a" in read_own.content

    with pytest.raises(BoundaryViolationError):
        emberlab.read_project_artifact(ws_b, str(ws_a / "emberlab" / "runs" / "alpha_exec.json"))
    with pytest.raises(BoundaryViolationError):
        emberlab.read_project_artifact(ws_b, "../../proj_alpha/emberlab/runs/alpha_exec.json")

    fake_bearer = "canary-wrong-bearer-token-556677"
    url_b = f"http://{rec_b['host']}:{rec_b['port']}/v1/status"
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        r_401 = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_a['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: rec_b["backend_id"],
            },
        )
        assert r_401.status_code == 401

        r_fake = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {fake_bearer}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: rec_b["backend_id"],
            },
        )
        assert r_fake.status_code == 401
        assert fake_bearer not in r_fake.text

        r_ws = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_b['token']}",
                WORKSPACE_HEADER: str(ws_a.resolve()),
                BACKEND_ID_HEADER: rec_b["backend_id"],
            },
        )
        assert r_ws.status_code == 403
        assert r_ws.json()["error"]["code"] == "PROJECT_MISMATCH"

        r_missing_bid = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_b['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
            },
        )
        assert r_missing_bid.status_code == 403
        assert r_missing_bid.json()["error"]["code"] == "BACKEND_MISMATCH"

        r_wrong_bid = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_b['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: rec_a["backend_id"],
            },
        )
        assert r_wrong_bid.status_code == 403
        assert r_wrong_bid.json()["error"]["code"] == "BACKEND_MISMATCH"

    audit_proc = _run_cli("audit", str(ws_b), "--json", cwd=ws_b)
    assert audit_proc.returncode == 0, audit_proc.stderr
    audit_events = json.loads(audit_proc.stdout)["events"]
    codes = {ev["code"] for ev in audit_events}
    assert {"UNAUTHORIZED", "PROJECT_MISMATCH", "BACKEND_MISMATCH", "TASK_NOT_FOUND"} <= codes
    assert any(ev["code"] == "ARTIFACT_OUTSIDE_RUNS_DIR" for ev in audit_events)

    all_secrets = [rec_a["token"], rec_b["token"], fake_bearer, host_canary]
    for secret in all_secrets:
        assert secret not in audit_proc.stdout
        assert secret not in out_a
        assert secret not in out_b
    _assert_no_secrets_in_runtime_logs(ws_a, all_secrets)
    _assert_no_secrets_in_runtime_logs(ws_b, all_secrets)
    assert list(fake_home.iterdir()) == []


def _write_simple_script(workspace: Path, name: str, body: str) -> str:
    """在工程 emberlab/scripts/ 下写入测试脚本并返回相对路径。"""
    target = workspace / "emberlab" / "scripts" / name
    target.write_text(body, encoding="utf-8")
    return f"emberlab/scripts/{name}"


def test_script_ownership_runtime_file_guard_and_resource_limits(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """脚本归属、运行期文件守卫、配置路径边界与资源配额均应强制生效并脱敏记录。"""
    ws_a = _init_project(tmp_path, "guard_alpha", managed_workspaces)
    ws_b = _init_project(tmp_path, "guard_beta", managed_workspaces)
    _append_limits(
        ws_a,
        [
            "max_execute_timeout_s = 12.0",
            "max_code_bytes = 2048",
            "max_script_bytes = 2048",
            "max_output_chars = 1024",
            "max_concurrent_tasks = 1",
        ],
    )

    secret_b = ws_b / "secret_note.txt"
    secret_b.write_text("TOP_SECRET_BETA_PAYLOAD_999", encoding="utf-8")
    b_sentinel = ws_b / "must_not_run.flag"
    b_script = ws_b / "emberlab" / "scripts" / "beta_script.py"
    b_script.write_text(
        f"from pathlib import Path\nPath({str(b_sentinel)!r}).write_text('RAN', encoding='utf-8')\n"
        "print('TOP_SECRET_BETA_SCRIPT_CONTENT')\n",
        encoding="utf-8",
    )

    outside_in_a = ws_a / "outside_scripts.py"
    outside_in_a.write_text("print('outside allowed dir')\n", encoding="utf-8")
    non_py = ws_a / "emberlab" / "scripts" / "notes.txt"
    non_py.write_text("not python", encoding="utf-8")
    oversized = ws_a / "emberlab" / "scripts" / "huge.py"
    oversized.write_text("# " + ("x" * 4096) + "\n", encoding="utf-8")

    assert _run_cli("start", str(ws_a), "--json", cwd=ws_a).returncode == 0
    assert _run_cli("start", str(ws_b), "--json", cwd=ws_b).returncode == 0
    rec_a = json.loads(backend_state_path(ws_a).read_text(encoding="utf-8"))
    rec_b = json.loads(backend_state_path(ws_b).read_text(encoding="utf-8"))

    valid_rel = _write_simple_script(
        ws_a,
        "good_plot.py",
        (
            "import matplotlib.pyplot as plt\n"
            "from pathlib import Path\n"
            "fig, ax = plt.subplots()\n"
            "ax.plot([0, 1], [0, 2])\n"
            "out = Path('emberlab/runs/valid_fig.png')\n"
            "fig.savefig(out)\n"
            "plt.close(fig)\n"
            "print('script_ok', Path(__file__).name)\n"
        ),
    )
    ok_proc = _run_cli(
        "connect",
        str(ws_a),
        "--script",
        valid_rel,
        "--artifact",
        "good_run.json",
        "--json",
        cwd=ws_a,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    ok_json = json.loads(ok_proc.stdout)
    assert ok_json["status"] == "ok"
    assert "script_ok good_plot.py" in ok_json["stdout"]
    assert (ws_a / "emberlab" / "runs" / "valid_fig.png").is_file()

    rejected_cases = [
        (str(b_script), "SCRIPT_OUTSIDE_WORKSPACE"),
        ("../guard_beta/emberlab/scripts/beta_script.py", "SCRIPT_OUTSIDE_WORKSPACE"),
        ("emberlab/.runtime/backend.json", "RESTRICTED_PATH_REJECTED"),
        ("emberlab/scripts/../.runtime/backend.json", "RESTRICTED_PATH_REJECTED"),
        ("outside_scripts.py", "SCRIPT_OUTSIDE_ALLOWED_DIR"),
        ("emberlab/scripts/notes.txt", "SCRIPT_INVALID_TARGET"),
        ("emberlab/scripts/huge.py", "RESOURCE_LIMIT_EXCEEDED"),
    ]
    for path_arg, expected_code in rejected_cases:
        proc = _run_cli("connect", str(ws_a), "--script", path_arg, "--json", cwd=ws_a)
        assert proc.returncode == 1, f"期望拒绝 {path_arg}"
        err = json.loads(proc.stderr)["error"]
        assert err["code"] == expected_code, f"{path_arg} -> {err}"
        assert "TOP_SECRET_BETA_SCRIPT_CONTENT" not in proc.stderr
        assert "TOP_SECRET_BETA_SCRIPT_CONTENT" not in proc.stdout

    if os.name != "nt":
        sym_script = ws_a / "emberlab" / "scripts" / "sym_to_b.py"
        sym_script.symlink_to(b_script)
        sym_proc = _run_cli(
            "connect",
            str(ws_a),
            "--script",
            "emberlab/scripts/sym_to_b.py",
            "--json",
            cwd=ws_a,
        )
        assert sym_proc.returncode == 1
        assert json.loads(sym_proc.stderr)["error"]["code"] == "SYMLINK_ESCAPE_REJECTED"

    assert not b_sentinel.exists()

    inner_read_b = f"print(open({str(backend_state_path(ws_b))!r}).read())"
    sys_cmd_b = f"echo should_block > {ws_b / 'pwn_sys.txt'}"
    native_flag = ws_b / "native_system_pwn.txt"
    native_cmd = f"echo PWN > {native_flag}".encode()
    ctypes_probe = (
        "import _ctypes; _ctypes.LoadLibrary('msvcrt.dll')"
        if os.name == "nt"
        else (
            "import ctypes, _ctypes\n"
            "h = ctypes.pythonapi._handle\n"
            "fn = _ctypes.dlsym(h, 'system')\n"
            f"_ctypes.call_function(fn, (ctypes.c_char_p({native_cmd!r}),))\n"
        )
    )
    cdll_probe = (
        "import ctypes; ctypes.CDLL('kernel32.dll')"
        if os.name == "nt"
        else "import ctypes; ctypes.CDLL(None)"
    )
    set_b_var = _run_cli(
        "connect",
        str(ws_b),
        "-c",
        "b_guard_var = 'B_INTACT'",
        "--json",
        cwd=ws_b,
    )
    assert set_b_var.returncode == 0
    b_backend_pid = int(rec_b["pid"])
    kill_b_snippet = f"import os, signal; os.kill({b_backend_pid}, signal.SIGTERM)"
    guard_probes = [
        f"open({str(secret_b)!r}, 'r', encoding='utf-8').read()",
        f"open({str(backend_state_path(ws_b))!r}, 'r', encoding='utf-8').read()",
        f"open({str(backend_state_path(ws_a))!r}, 'r', encoding='utf-8').read()",
        f"open({str(ws_b / 'emberlab' / 'runs' / 'pwn.txt')!r}, 'w', encoding='utf-8').write('x')",
        (
            "import matplotlib.pyplot as plt\n"
            "fig, ax = plt.subplots(); ax.plot([1, 2])\n"
            f"fig.savefig({str(ws_b / 'emberlab' / 'runs' / 'escape.png')!r})\n"
        ),
        f"import os; os.chdir({str(ws_b)!r})",
        f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {inner_read_b!r}])\n",
        f"import os; os.system({sys_cmd_b!r})",
        cdll_probe,
        ctypes_probe,
        kill_b_snippet,
        "import os, signal; os.kill(0, signal.SIGTERM)",
    ]
    if os.name != "nt":
        guard_probes.append("import _posixsubprocess")
        guard_probes.append(
            f"import os, signal; os.killpg(os.getpgid({b_backend_pid}), signal.SIGTERM)"
        )
        guard_probes.append(
            "import os, subprocess, sys\n"
            "r, w = os.pipe()\n"
            "try:\n"
            "    args = [os.fsencode(sys.executable), b'-c', "
            f"os.fsencode({inner_read_b!r})]\n"
            "    subprocess._fork_exec(args, (os.fsencode(sys.executable),), True, (), None, None,"
            " -1, -1, -1, -1, -1, -1, r, w, True, False, -1, None, None, None, -1, None, False)\n"
            "finally:\n"
            "    os.close(r); os.close(w)\n"
        )
    else:
        guard_probes.append(
            "import _winapi, sys\n"
            "_winapi.CreateProcess(sys.executable, 'python -c \"print(1)\"',"
            " None, None, False, 0, None, None, None)\n"
        )
    with emberlab.connect_kernel(ws_a) as client_a:
        for snippet in guard_probes:
            res = client_a.execute(snippet)
            assert res.status == "error", f"期望运行期守卫拦截：{snippet}"
            assert res.error is not None
            assert res.error.ename == "PermissionError", res.error
            assert "TOP_SECRET_BETA_PAYLOAD_999" not in res.stdout
            assert rec_b["token"] not in str(res.error.evalue)
            assert rec_a["token"] not in str(res.error.evalue)
    assert not (ws_b / "emberlab" / "runs" / "pwn.txt").exists()
    assert not (ws_b / "emberlab" / "runs" / "escape.png").exists()
    assert not (ws_b / "pwn_sys.txt").exists()
    assert not native_flag.exists()
    st_b_after_kill = json.loads(_run_cli("status", str(ws_b), "--json", cwd=ws_b).stdout)
    assert st_b_after_kill["running"] is True
    assert st_b_after_kill["pid"] == b_backend_pid
    b_intact = json.loads(
        _run_cli("connect", str(ws_b), "-c", "print(b_guard_var)", "--json", cwd=ws_b).stdout
    )
    assert b_intact["stdout"].strip() == "B_INTACT"

    worker_escape_snippets = [
        f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {inner_read_b!r}])\n",
        ctypes_probe,
        kill_b_snippet,
    ]
    if os.name != "nt":
        worker_escape_snippets.append(
            "import os, subprocess, sys\n"
            "r, w = os.pipe()\n"
            "try:\n"
            f"    args = [os.fsencode(sys.executable), b'-c', os.fsencode({inner_read_b!r})]\n"
            "    subprocess._fork_exec(args, (os.fsencode(sys.executable),), True, (), None, None,"
            " -1, -1, -1, -1, -1, -1, r, w, True, False, -1, None, None, None, -1, None, False)\n"
            "finally:\n"
            "    os.close(r); os.close(w)\n"
        )
    for escape_code in worker_escape_snippets:
        worker_escape = emberlab.submit_project_task(ws_a, code=escape_code)
        _wait_until(
            lambda tid=worker_escape.task_id: emberlab.get_project_task(ws_a, tid).status
            == "failed",
            timeout_s=10.0,
        )
        escape_info = emberlab.get_project_task(ws_a, worker_escape.task_id)
        assert escape_info.result is not None
        assert escape_info.result["error"]["ename"] == "PermissionError"  # type: ignore[index]
        assert rec_b["token"] not in json.dumps(escape_info.result)
    assert not native_flag.exists()

    worker_big_err = emberlab.submit_project_task(
        ws_a,
        code="raise ValueError('E' * 20000)",
    )
    _wait_until(
        lambda: emberlab.get_project_task(ws_a, worker_big_err.task_id).status == "failed",
        timeout_s=10.0,
    )
    big_err_info = emberlab.get_project_task(ws_a, worker_big_err.task_id)
    assert big_err_info.result is not None
    assert big_err_info.result["truncated"] is True
    assert len(str(big_err_info.result["error"]["evalue"])) <= 1024  # type: ignore[index]

    with pytest.raises(BoundaryViolationError):
        emberlab.execute_project_script(ws_a, valid_rel, artifact_path="../escape.json")

    with emberlab.connect_kernel(ws_a) as client_a:
        with pytest.raises(ResourceLimitError) as big_code:
            client_a.execute("# " + ("a" * 3000))
        assert big_code.value.code == "RESOURCE_LIMIT_EXCEEDED"

        with pytest.raises(ResourceLimitError) as big_timeout:
            client_a.execute("1 + 1", timeout_s=30.0)
        assert big_timeout.value.code == "RESOURCE_LIMIT_EXCEEDED"

        flood = client_a.execute("print('Z' * 5000)")
        assert flood.status == "ok"
        assert flood.truncated is True
        assert len(flood.stdout) <= 1024

        big_res = client_a.execute("'R' * 20000")
        assert big_res.status == "ok"
        assert big_res.truncated is True
        assert big_res.result_text is not None and len(big_res.result_text) <= 1024

        big_disp = client_a.execute("from IPython.display import display; display('D' * 20000)")
        assert big_disp.status == "ok"
        assert big_disp.truncated is True
        assert big_disp.result_text is not None and len(big_disp.result_text) <= 1024

        big_exc = client_a.execute("raise RuntimeError('X' * 20000)")
        assert big_exc.status == "error"
        assert big_exc.truncated is True
        assert big_exc.error is not None
        assert len(big_exc.error.evalue) <= 1024
        assert sum(len(line) for line in big_exc.error.traceback) <= 1024

    audit_guard = emberlab.get_audit_log(ws_a, limit=100)
    assert any(ev.code == "RUNTIME_GUARD_REJECTED" for ev in audit_guard)

    url_a = f"http://{rec_a['host']}:{rec_a['port']}/v1/kernel/execute"
    with httpx.Client(trust_env=False, timeout=5.0) as http_client:
        oversized_body = json.dumps({"code": "x" * (2 * 1024 * 1024 + 512)}).encode("utf-8")
        r_413 = http_client.post(
            url_a,
            content=oversized_body,
            headers={
                "Authorization": f"Bearer {rec_a['token']}",
                WORKSPACE_HEADER: str(ws_a.resolve()),
                BACKEND_ID_HEADER: rec_a["backend_id"],
                "Content-Type": "application/json",
            },
        )
        assert r_413.status_code == 413
        assert r_413.json()["error"]["code"] == "BODY_TOO_LARGE"

    t1 = emberlab.submit_project_task(ws_a, code="emberlab_sleep(5.0)")
    try:
        with pytest.raises(ResourceLimitError) as task_cap:
            emberlab.submit_project_task(ws_a, code="print('overflow')")
        assert task_cap.value.code == "RESOURCE_LIMIT_EXCEEDED"
    finally:
        with contextlib.suppress(Exception):
            emberlab.control_project_task(ws_a, t1.task_id, "stop")

    bad_cfg_ws = _init_project(tmp_path, "bad_paths_proj", managed_workspaces)
    bad_toml = bad_cfg_ws / "emberlab" / "lab.toml"
    orig_toml = bad_toml.read_text(encoding="utf-8")
    bad_toml.write_text(
        orig_toml.replace('runs_dir = "runs"', 'runs_dir = "../../guard_beta/emberlab/runs"'),
        encoding="utf-8",
    )
    doc_bad = _run_cli("doctor", str(bad_cfg_ws), "--json", cwd=bad_cfg_ws)
    assert doc_bad.returncode == 1
    assert json.loads(doc_bad.stdout)["offline_ready"] is False
    start_bad = _run_cli("start", str(bad_cfg_ws), "--json", cwd=bad_cfg_ws)
    assert start_bad.returncode == 1

    _assert_no_secrets_in_runtime_logs(ws_a, [rec_a["token"], rec_b["token"]])


def test_restart_crash_and_resource_exhaustion_isolation_across_projects(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """重启、崩溃及 CPU/输出/内存资源耗尽仅影响故障工程，另一工程变量、任务与响应不受影响。"""
    ws_a = _init_project(tmp_path, "fault_alpha", managed_workspaces)
    ws_b = _init_project(tmp_path, "fault_beta", managed_workspaces)
    _append_limits(
        ws_a,
        [
            "max_output_chars = 4096",
            "max_execute_timeout_s = 15.0",
            "max_memory_mb = 256",
            "max_cpu_time_s = 60",
        ],
    )

    st_a0 = json.loads(_run_cli("start", str(ws_a), "--json", cwd=ws_a).stdout)
    st_b0 = json.loads(_run_cli("start", str(ws_b), "--json", cwd=ws_b).stdout)
    assert st_a0["running"] is True and st_b0["running"] is True

    assert (
        _run_cli("connect", str(ws_a), "-c", "a_ephemeral = 'gone_on_restart'", "--json", cwd=ws_a)
        .returncode
        == 0
    )
    assert (
        _run_cli("connect", str(ws_b), "-c", "b_steady = 'intact_42'", "--json", cwd=ws_b)
        .returncode
        == 0
    )

    b_tick = ws_b / "emberlab" / "runs" / "b_heartbeat.txt"
    a_tick = ws_a / "emberlab" / "runs" / "a_heartbeat.txt"
    hb_code = (
        "import contextlib\n"
        "from pathlib import Path\n"
        "p = Path({path!r})\n"
        "tmp = p.with_suffix('.tmp')\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "idx = 0\n"
        "while True:\n"
        "    idx += 1\n"
        "    emberlab_checkpoint()\n"
        "    with contextlib.suppress(OSError):\n"
        "        tmp.write_text(str(idx), encoding='utf-8')\n"
        "        tmp.replace(p)\n"
        "    emberlab_sleep(0.05)\n"
    )
    task_a = emberlab.submit_project_task(ws_a, code=hb_code.format(path=str(a_tick)))
    task_b = emberlab.submit_project_task(ws_b, code=hb_code.format(path=str(b_tick)))
    _wait_until(a_tick.is_file, timeout_s=10.0)
    _wait_until(b_tick.is_file, timeout_s=10.0)

    restart_a = json.loads(_run_cli("restart", str(ws_a), "--json", cwd=ws_a).stdout)
    assert restart_a["kernel_generation"] == 2
    assert restart_a["namespace_cleared"] is True
    assert emberlab.get_project_task(ws_a, task_a.task_id).status == "running"

    st_b_after_restart = json.loads(_run_cli("status", str(ws_b), "--json", cwd=ws_b).stdout)
    assert st_b_after_restart["pid"] == st_b0["pid"]
    assert st_b_after_restart["kernel_pid"] == st_b0["kernel_pid"]
    assert st_b_after_restart["kernel_generation"] == 1
    assert emberlab.get_project_task(ws_b, task_b.task_id).status == "running"

    b_val = json.loads(
        _run_cli("connect", str(ws_b), "-c", "print(b_steady)", "--json", cwd=ws_b).stdout
    )
    assert b_val["stdout"].strip() == "intact_42"

    cpu_flag = ws_a / "cpu_spin.flag"
    spin_code = (
        f"from pathlib import Path; Path({str(cpu_flag)!r}).write_text('1', encoding='utf-8')\n"
        "while True:\n"
        "    pass\n"
    )
    spin_proc = _spawn_cli(
        "connect",
        str(ws_a),
        "-c",
        spin_code,
        "--timeout",
        "10",
        "--json",
        cwd=ws_a,
    )
    try:
        _wait_until(cpu_flag.is_file, timeout_s=10.0)

        busy_reject = _run_cli(
            "connect",
            str(ws_a),
            "-c",
            "print('should_reject')",
            "--timeout",
            "0.2",
            "--json",
            cwd=ws_a,
        )
        assert busy_reject.returncode == 1
        assert json.loads(busy_reject.stderr)["error"]["code"] == "KERNEL_BUSY"

        t0 = time.monotonic()
        b_during_spin = _run_cli(
            "connect",
            str(ws_b),
            "-c",
            "print(b_steady, 7 * 6)",
            "--json",
            cwd=ws_b,
        )
        assert b_during_spin.returncode == 0, b_during_spin.stderr
        assert (time.monotonic() - t0) < 5.0
        assert json.loads(b_during_spin.stdout)["stdout"].strip() == "intact_42 42"

        assert _run_cli("interrupt", str(ws_a), "--json", cwd=ws_a).returncode == 0
        spin_proc.communicate(timeout=10.0)
    finally:
        if spin_proc.poll() is None:
            spin_proc.kill()
            spin_proc.wait(timeout=5.0)

    mem_proc = _run_cli(
        "connect",
        str(ws_a),
        "-c",
        "buf = bytearray(512 * 1024 * 1024); print(len(buf))",
        "--timeout",
        "10",
        "--json",
        cwd=ws_a,
    )
    assert mem_proc.returncode == 1
    b_after_mem = _run_cli("connect", str(ws_b), "-c", "print(b_steady)", "--json", cwd=ws_b)
    assert b_after_mem.returncode == 0
    assert json.loads(b_after_mem.stdout)["stdout"].strip() == "intact_42"

    a_status_after_mem = json.loads(_run_cli("status", str(ws_a), "--json", cwd=ws_a).stdout)
    if a_status_after_mem["kernel_state"] == "dead":
        assert _run_cli("restart", str(ws_a), "--json", cwd=ws_a).returncode == 0
    rec_a_ok = _run_cli("connect", str(ws_a), "-c", "print('a_recovered')", "--json", cwd=ws_a)
    assert rec_a_ok.returncode == 0

    if os.name != "nt":
        rlimit_raise = _run_cli(
            "connect",
            str(ws_a),
            "-c",
            (
                "import resource\n"
                "raised = []\n"
                "for r in (resource.RLIMIT_AS, resource.RLIMIT_CPU):\n"
                "    try:\n"
                "        resource.setrlimit(r, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))\n"
                "    except (ValueError, OSError):\n"
                "        raised.append(True)\n"
                "print(len(raised))\n"
            ),
            "--json",
            cwd=ws_a,
        )
        assert rlimit_raise.returncode == 0, rlimit_raise.stderr
        assert json.loads(rlimit_raise.stdout)["stdout"].strip() == "2"

    crash_a = _run_cli("connect", str(ws_a), "-c", "import os; os._exit(9)", "--json", cwd=ws_a)
    assert crash_a.returncode == 1
    st_a_dead = json.loads(_run_cli("status", str(ws_a), "--json", cwd=ws_a).stdout)
    assert st_a_dead["kernel_state"] == "dead"
    b_after_crash = json.loads(
        _run_cli("connect", str(ws_b), "-c", "print(b_steady)", "--json", cwd=ws_b).stdout
    )
    assert b_after_crash["stdout"].strip() == "intact_42"
    assert _run_cli("restart", str(ws_a), "--json", cwd=ws_a).returncode == 0

    orphan_tick = ws_a / "emberlab" / "runs" / "orphan_check.txt"
    non_coop_code = (
        "import contextlib, time\n"
        "from pathlib import Path\n"
        f"p = Path({str(orphan_tick)!r})\n"
        "tmp = p.with_suffix('.tmp')\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "n = 0\n"
        "while True:\n"
        "    n += 1\n"
        "    with contextlib.suppress(OSError):\n"
        "        tmp.write_text(str(n), encoding='utf-8')\n"
        "        tmp.replace(p)\n"
        "    time.sleep(0.03)\n"
    )
    orphan_task = emberlab.submit_project_task(ws_a, code=non_coop_code)
    _wait_until(orphan_tick.is_file, timeout_s=10.0)
    if os.name != "nt":
        paused_nc = emberlab.control_project_task(ws_a, orphan_task.task_id, "pause")
        assert paused_nc.pause_mode == "preemptive_signal"
        time.sleep(0.1)
        frozen_n = _wait_tick_value(orphan_tick)
        time.sleep(0.2)
        assert _wait_tick_value(orphan_tick) == frozen_n
        emberlab.control_project_task(ws_a, orphan_task.task_id, "resume")
        _wait_until(
            lambda: (v := _read_tick(orphan_tick)) is not None and v > frozen_n,
            timeout_s=5.0,
        )

    backend_a_pid = json.loads(_run_cli("status", str(ws_a), "--json", cwd=ws_a).stdout)["pid"]
    kill_sig = signal.SIGTERM if os.name == "nt" else signal.SIGKILL
    os.kill(int(backend_a_pid), kill_sig)

    def _is_a_stale() -> bool:
        out = _run_cli("status", str(ws_a), "--json", cwd=ws_a).stdout
        return json.loads(out)["state"] == "stale"

    _wait_until(_is_a_stale, timeout_s=10.0)
    from emberlab.bridge import _is_pid_alive

    _wait_until(lambda: not _is_pid_alive(orphan_task.pid), timeout_s=10.0)
    stopped_n = _wait_tick_value(orphan_tick)
    time.sleep(0.25)
    assert _wait_tick_value(orphan_tick) == stopped_n

    b_still_alive = json.loads(_run_cli("status", str(ws_b), "--json", cwd=ws_b).stdout)
    assert b_still_alive["running"] is True
    assert b_still_alive["pid"] == st_b0["pid"]
    assert emberlab.get_project_task(ws_b, task_b.task_id).status == "running"

    restarted_a = json.loads(_run_cli("start", str(ws_a), "--json", cwd=ws_a).stdout)
    assert restarted_a["running"] is True
    assert restarted_a["recovered_stale_state"] is True
    back_ok = _run_cli("connect", str(ws_a), "-c", "print('a_back_online')", "--json", cwd=ws_a)
    assert back_ok.returncode == 0

    emberlab.control_project_task(ws_b, task_b.task_id, "stop")
    audit_a = emberlab.get_audit_log(ws_a, limit=100)
    assert any(ev.event_type == "kernel_restarted" for ev in audit_a)
    assert any(ev.event_type == "kernel_dead" for ev in audit_a)
    assert all(ev.project_name == load_execution_policy(ws_a).project_name for ev in audit_a)


def test_non_ascii_bearer_header_returns_401_and_audits_without_typeerror(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """原始 HTTP 请求携带非 ASCII Bearer 头时应返回 401 UNAUTHORIZED 且后端日志无 TypeError。"""
    import socket

    ws = _init_project(tmp_path, "proj_non_ascii_auth", managed_workspaces)
    assert _run_cli("start", str(ws), "--json", cwd=ws).returncode == 0
    rec = json.loads(backend_state_path(ws).read_text(encoding="utf-8"))

    raw_req = (
        "GET /v1/status HTTP/1.1\r\n"
        f"Host: {rec['host']}:{rec['port']}\r\n"
        "Authorization: Bearer 中文非ASCII令牌\r\n"
        f"{WORKSPACE_HEADER}: {ws.resolve()}\r\n"
        f"{BACKEND_ID_HEADER}: {rec['backend_id']}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    with socket.create_connection((str(rec["host"]), int(rec["port"])), timeout=5.0) as sock:
        sock.sendall(raw_req)
        chunks: list[bytes] = []
        while data := sock.recv(4096):
            chunks.append(data)
    raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
    assert "401" in raw_resp.splitlines()[0]
    assert "UNAUTHORIZED" in raw_resp
    assert "中文非ASCII令牌" not in raw_resp

    blog = runtime_dir_path(ws) / "backend.log"
    if blog.is_file():
        assert "TypeError" not in blog.read_text(encoding="utf-8", errors="replace")
    events = emberlab.get_audit_log(ws, limit=20)
    assert any(ev.code == "UNAUTHORIZED" for ev in events)


def test_bridge_registry_credential_isolation_across_projects(tmp_path: Path) -> None:
    """两个工程在隔离 Bridge 注册表中应严格绑定各自工作区凭据，跨工程实例拒绝且不泄露 token。"""
    ws_a = tmp_path / "bridge_alpha"
    ws_b = tmp_path / "bridge_beta"
    reg_dir = tmp_path / "registry"
    ws_a.mkdir()
    ws_b.mkdir()
    reg_dir.mkdir()

    id_a = "a" * 32
    id_b = "b" * 32
    tok_a = "fake-bridge-token-alpha-111111"
    tok_b = "fake-bridge-token-beta-222222"
    (reg_dir / f"{id_a}.json").write_text(
        json.dumps(
            {
                "instanceId": id_a,
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": 41001,
                "token": tok_a,
                "protocol": 2,
                "minClientProtocol": 1,
                "primaryWorkspace": str(ws_a),
                "workspaceFolders": [str(ws_a)],
            }
        ),
        encoding="utf-8",
    )
    (reg_dir / f"{id_b}.json").write_text(
        json.dumps(
            {
                "instanceId": id_b,
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": 41002,
                "token": tok_b,
                "protocol": 2,
                "minClientProtocol": 1,
                "primaryWorkspace": str(ws_b),
                "workspaceFolders": [str(ws_b)],
            }
        ),
        encoding="utf-8",
    )

    probe = EmberProbeBridgeProbe(registry_dir=reg_dir, env={})
    desc_a = probe.locate(ws_a)
    desc_b = probe.locate(ws_b)
    assert not isinstance(desc_a, emberlab.CheckResult)
    assert not isinstance(desc_b, emberlab.CheckResult)
    assert desc_a.token == tok_a and desc_a.port == 41001
    assert desc_b.token == tok_b and desc_b.port == 41002

    cross_probe = EmberProbeBridgeProbe(registry_dir=reg_dir, env={}, instance=id_b)
    mismatch = cross_probe.locate(ws_a)
    assert isinstance(mismatch, emberlab.CheckResult)
    assert mismatch.details.get("code") == "BRIDGE_WORKSPACE_MISMATCH"
    serialized = json.dumps(mismatch.to_dict(), ensure_ascii=False)
    assert tok_b not in serialized
    assert tok_a not in serialized


def test_mcp_compute_enforces_t18_limits_guard_audit_and_task_isolation(
    tmp_path: Path,
    managed_workspaces: list[Path],
) -> None:
    """验证合并 T19 后 MCP lab.execute 与 T15 固化路径受 T18 配额、守卫与双工程隔离约束。"""
    ws_a = _init_project(tmp_path, "mcp_iso_alpha", managed_workspaces)
    ws_b = _init_project(tmp_path, "mcp_iso_beta", managed_workspaces)
    _append_limits(
        ws_a,
        [
            "max_execute_timeout_s = 15.0",
            "max_code_bytes = 2048",
            "max_output_chars = 512",
        ],
    )

    st_a = emberlab.dispatch_lab_bridge_call(ws_a, "lab.start", {})
    st_b = emberlab.dispatch_lab_bridge_call(ws_b, "lab.start", {})
    assert st_a.ok is True and st_b.ok is True
    b_pid = int(st_b.result["pid"])

    assert emberlab.dispatch_lab_bridge_call(
        ws_b,
        "lab.execute",
        {"code": "b_mcp_secret = 'BETA_INTACT'"},
    ).ok is True
    tick_b = ws_b / "emberlab" / "runs" / "mcp_b_tick.txt"
    task_b = emberlab.submit_project_task(
        ws_b,
        code=(
            "from pathlib import Path\n"
            f"p = Path({str(tick_b)!r})\n"
            "tmp = p.with_suffix('.tmp')\n"
            "i = 0\n"
            "while True:\n"
            "    i += 1\n"
            "    tmp.write_text(str(i), encoding='utf-8')\n"
            "    tmp.replace(p)\n"
            "    emberlab_sleep(0.05)\n"
        ),
    )
    _wait_until(lambda: tick_b.is_file(), timeout_s=8.0)

    # 省略 timeoutSeconds 时自动收敛至工程上限，显式超限与超长代码被 RESOURCE_LIMIT_EXCEEDED 拒绝。
    ok_default = emberlab.dispatch_lab_bridge_call(ws_a, "lab.execute", {"code": "1 + 2"})
    assert ok_default.ok is True and ok_default.result["result_text"] == "3"

    err_timeout = emberlab.dispatch_lab_bridge_call(
        ws_a,
        "lab.execute",
        {"code": "1 + 1", "timeoutSeconds": 60.0},
    )
    assert err_timeout.ok is False and err_timeout.error is not None
    assert err_timeout.error.code == "RESOURCE_LIMIT_EXCEEDED"

    err_size = emberlab.dispatch_lab_bridge_call(
        ws_a,
        "lab.execute",
        {"code": "x = '" + ("a" * 3000) + "'"},
    )
    assert err_size.ok is False and err_size.error is not None
    assert err_size.error.code == "RESOURCE_LIMIT_EXCEEDED"

    # MCP 返回的 result_text 遵循 max_output_chars 截断并标记 output_truncated。
    big_res = emberlab.dispatch_lab_bridge_call(ws_a, "lab.execute", {"code": "'M' * 4000"})
    assert big_res.ok is True
    assert len(str(big_res.result["result_text"])) <= 512
    assert big_res.result["output_truncated"] is True

    # MCP 内越界读他工程 backend.json 与跨工程 os.kill 均被守卫拒绝并写入脱敏审计。
    b_state = backend_state_path(ws_b)
    read_b = emberlab.dispatch_lab_bridge_call(
        ws_a,
        "lab.execute",
        {"code": f"open({str(b_state)!r}, encoding='utf-8').read()"},
    )
    assert read_b.ok is True and read_b.result["status"] == "failed"
    assert read_b.result["error"]["ename"] == "PermissionError"

    kill_b = emberlab.dispatch_lab_bridge_call(
        ws_a,
        "lab.execute",
        {"code": f"import os, signal\nos.kill({b_pid}, signal.SIGTERM)"},
    )
    assert kill_b.ok is True and kill_b.result["status"] == "failed"
    assert kill_b.result["error"]["ename"] == "PermissionError"

    audit_a = emberlab.get_audit_log(ws_a, limit=50)
    assert any(ev.code == "RUNTIME_GUARD_REJECTED" for ev in audit_a)
    assert any(ev.code == "RESOURCE_LIMIT_EXCEEDED" for ev in audit_a)

    # 重启并停止工程 A 后，工程 B 后端、交互变量与后台任务均保持完好。
    assert emberlab.dispatch_lab_bridge_call(ws_a, "lab.restart", {}).ok is True
    assert emberlab.dispatch_lab_bridge_call(ws_a, "lab.stop", {}).ok is True

    b_status = emberlab.dispatch_lab_bridge_call(ws_b, "lab.status", {})
    assert b_status.ok is True and b_status.result["running"] is True
    assert int(b_status.result["pid"]) == b_pid
    b_check = emberlab.dispatch_lab_bridge_call(ws_b, "lab.execute", {"code": "b_mcp_secret"})
    assert b_check.ok is True and b_check.result["result_text"] == "'BETA_INTACT'"
    assert emberlab.get_project_task(ws_b, task_b.task_id).status == "running"
    emberlab.control_project_task(ws_b, task_b.task_id, "stop")
