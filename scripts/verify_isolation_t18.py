"""T18 / A8 双工程并行隔离、权限边界与故障不串扰验证脚本（隔离临时目录，零真机/零真实凭据）。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import signal
import socket
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

import emberlab
from emberlab.bridge import _is_pid_alive
from emberlab.isolation import (
    AUDIT_LOG_FILENAME,
    BoundaryViolationError,
    ResourceLimitError,
    redact_text,
)
from emberlab.kernel_backend import (
    BACKEND_ID_HEADER,
    WORKSPACE_HEADER,
    backend_state_path,
    runtime_dir_path,
    stop_backend,
)


def _utc_now() -> str:
    """返回 ISO 8601 UTC 时间戳。"""
    return datetime.now(UTC).isoformat()


def _wait_until(predicate: object, timeout_s: float = 10.0) -> None:
    """轮询等待条件满足，超时抛出 AssertionError。"""
    assert callable(predicate)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"等待条件超时（>{timeout_s:.1f}s）")


def _append_limits(workspace: Path, lines: list[str]) -> None:
    """为隔离测试工程追加 [limits] 资源配额配置。"""
    lab_toml = workspace / "emberlab" / "lab.toml"
    text = lab_toml.read_text(encoding="utf-8") + "\n[limits]\n" + "\n".join(lines) + "\n"
    lab_toml.write_text(text, encoding="utf-8")


def _probe_auth_rejections(
    rec_a: dict[str, object],
    rec_b: dict[str, object],
    ws_a: Path,
    ws_b: Path,
    fake_bearer: str,
) -> dict[str, int]:
    """验证跨工程令牌、错误工作区与缺失/错误后端标识均被拒绝。"""
    url_b = f"http://{rec_b['host']}:{rec_b['port']}/v1/status"
    statuses: dict[str, int] = {}
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        statuses["cross_project_token_http"] = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_a['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: str(rec_b["backend_id"]),
            },
        ).status_code
        statuses["fake_bearer_http"] = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {fake_bearer}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
                BACKEND_ID_HEADER: str(rec_b["backend_id"]),
            },
        ).status_code
        statuses["cross_workspace_header_http"] = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_b['token']}",
                WORKSPACE_HEADER: str(ws_a.resolve()),
                BACKEND_ID_HEADER: str(rec_b["backend_id"]),
            },
        ).status_code
        statuses["missing_backend_id_http"] = client.get(
            url_b,
            headers={
                "Authorization": f"Bearer {rec_b['token']}",
                WORKSPACE_HEADER: str(ws_b.resolve()),
            },
        ).status_code

    raw_non_ascii = (
        "GET /v1/status HTTP/1.1\r\n"
        f"Host: {rec_b['host']}:{rec_b['port']}\r\n"
        "Authorization: Bearer 中文令牌\r\n"
        f"{WORKSPACE_HEADER}: {ws_b.resolve()}\r\n"
        f"{BACKEND_ID_HEADER}: {rec_b['backend_id']}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    with socket.create_connection((str(rec_b["host"]), int(rec_b["port"])), timeout=5.0) as sock:
        sock.sendall(raw_non_ascii)
        resp_line = sock.recv(1024).decode("utf-8", errors="replace").splitlines()[0]
    statuses["non_ascii_bearer_http"] = int(resp_line.split()[1])
    return statuses


def _verify_boundary_rejections(
    ws_a: Path,
    ws_b: Path,
    b_script: Path,
    b_backend_pid: int,
) -> dict[str, str]:
    """验证跨工程脚本、受限路径、产物越界、配额超限与运行期文件守卫均被拒绝。"""
    codes: dict[str, str] = {}
    cases = [
        ("cross_project_abs_script", str(b_script)),
        ("traversal_script", "../iso_beta/emberlab/scripts/beta_only.py"),
        ("restricted_runtime_script", "emberlab/.runtime/backend.json"),
        ("outside_allowed_dir_script", "outside.py"),
    ]
    for label, target in cases:
        try:
            emberlab.execute_project_script(ws_a, target)
        except BoundaryViolationError as exc:
            codes[label] = exc.code

    try:
        emberlab.execute_project_script(
            ws_a,
            "emberlab/scripts/alpha_ok.py",
            artifact_path="../escape.json",
        )
    except BoundaryViolationError as exc:
        codes["artifact_escape"] = exc.code

    with emberlab.connect_kernel(ws_a) as client_a:
        try:
            client_a.execute("1 + 1", timeout_s=60.0)
        except ResourceLimitError as exc:
            codes["timeout_exceeded"] = exc.code

        guard_res = client_a.execute(
            f"open({str(backend_state_path(ws_b))!r}, 'r', encoding='utf-8').read()"
        )
        codes["runtime_guard_read_other_backend_json"] = (
            guard_res.error.ename if guard_res.error else guard_res.status
        )
        subproc_res = client_a.execute(
            "import subprocess, sys; subprocess.run([sys.executable, '-c', 'print(1)'])"
        )
        codes["runtime_guard_subprocess"] = (
            subproc_res.error.ename if subproc_res.error else subproc_res.status
        )
        system_res = client_a.execute("import os; os.system('echo blocked')")
        codes["runtime_guard_os_system"] = (
            system_res.error.ename if system_res.error else system_res.status
        )
        ctypes_snippet = (
            "import _ctypes; _ctypes.LoadLibrary('msvcrt.dll')"
            if os.name == "nt"
            else "import ctypes, _ctypes; _ctypes.dlsym(ctypes.pythonapi._handle, 'system')"
        )
        ctypes_res = client_a.execute(ctypes_snippet)
        codes["runtime_guard_ctypes_dlsym_handle"] = (
            ctypes_res.error.ename if ctypes_res.error else ctypes_res.status
        )
        if os.name != "nt":
            fork_res = client_a.execute("import subprocess; subprocess._fork_exec()")
        else:
            fork_res = client_a.execute("import _winapi; _winapi.CreateProcess()")
        codes["runtime_guard_lowlevel_process"] = (
            fork_res.error.ename if fork_res.error else fork_res.status
        )
        kill_res = client_a.execute(f"import os, signal; os.kill({b_backend_pid}, signal.SIGTERM)")
        codes["runtime_guard_os_kill"] = (
            kill_res.error.ename if kill_res.error else kill_res.status
        )
        big_res = client_a.execute("'R' * 20000")
        codes["large_result_truncated"] = str(
            big_res.truncated
            and big_res.result_text is not None
            and len(big_res.result_text) <= 4096
        )
    return codes


def _verify_task_and_fault_isolation(
    ws_a: Path,
    ws_b: Path,
    st_b0: emberlab.BackendStatus,
) -> dict[str, object]:
    """验证任务隔离、Kernel 重启、内存耗尽、崩溃与后端强杀均不串扰工程 B。"""
    b_tick = ws_b / "emberlab" / "runs" / "beta_hb.txt"
    hb_code = (
        "import contextlib\n"
        "from pathlib import Path\n"
        f"p = Path({str(b_tick)!r})\n"
        "tmp = p.with_suffix('.tmp')\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "step = 0\n"
        "while True:\n"
        "    step += 1\n"
        "    emberlab_checkpoint()\n"
        "    with contextlib.suppress(OSError):\n"
        "        tmp.write_text(str(step), encoding='utf-8')\n"
        "        tmp.replace(p)\n"
        "    emberlab_sleep(0.05)\n"
    )
    task_b = emberlab.submit_project_task(ws_b, code=hb_code)
    _wait_until(b_tick.is_file, timeout_s=10.0)

    cross_task_code = ""
    try:
        emberlab.control_project_task(ws_a, task_b.task_id, "stop")
    except emberlab.BackendOperationError as exc:
        cross_task_code = exc.code

    restart_a = emberlab.restart_kernel(ws_a)
    with emberlab.connect_kernel(ws_a) as client_a:
        mem_res = client_a.execute("buf = bytearray(512 * 1024 * 1024)")
    st_a_after_mem = emberlab.get_backend_status(ws_a)
    if st_a_after_mem.kernel_state == "dead":
        emberlab.restart_kernel(ws_a)

    orphan_tick = ws_a / "emberlab" / "runs" / "alpha_orphan.txt"
    orphan_task = emberlab.submit_project_task(
        ws_a,
        code=(
            "import contextlib, time\n"
            "from pathlib import Path\n"
            f"p = Path({str(orphan_tick)!r})\n"
            "tmp = p.with_suffix('.tmp')\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "i = 0\n"
            "while True:\n"
            "    i += 1\n"
            "    with contextlib.suppress(OSError):\n"
            "        tmp.write_text(str(i), encoding='utf-8')\n"
            "        tmp.replace(p)\n"
            "    time.sleep(0.03)\n"
        ),
    )
    _wait_until(orphan_tick.is_file, timeout_s=10.0)

    backend_a_pid = emberlab.get_backend_status(ws_a).pid
    assert backend_a_pid is not None
    os.kill(backend_a_pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    _wait_until(lambda: emberlab.get_backend_status(ws_a).state == "stale", timeout_s=10.0)
    _wait_until(lambda: not _is_pid_alive(orphan_task.pid), timeout_s=10.0)

    st_b_after_faults = emberlab.get_backend_status(ws_b)
    with emberlab.connect_kernel(ws_b) as client_b:
        b_read = client_b.execute("print(b_keep)")
    task_b_alive = emberlab.get_project_task(ws_b, task_b.task_id).status == "running"
    emberlab.control_project_task(ws_b, task_b.task_id, "stop")
    recovered_a = emberlab.start_backend(ws_a)

    return {
        "task_b_id": task_b.task_id,
        "cross_project_task_control_code": cross_task_code,
        "alpha_restart_generation": restart_a.kernel_generation,
        "alpha_memory_exhaustion_status": mem_res.status,
        "alpha_memory_exhaustion_error": mem_res.error.ename if mem_res.error else None,
        "alpha_orphan_worker_exited": not _is_pid_alive(orphan_task.pid),
        "alpha_recovered_after_backend_kill": recovered_a.recovered_stale_state,
        "beta_pid_unchanged": st_b_after_faults.pid == st_b0.pid,
        "beta_kernel_pid_unchanged": st_b_after_faults.kernel_pid == st_b0.kernel_pid,
        "beta_variable_preserved": b_read.stdout.strip() == "beta_intact",
        "beta_task_survived_alpha_faults": task_b_alive,
    }


def _workspace_logs_clean(ws: Path, canaries: list[str]) -> bool:
    """确认单个工程运行态日志与审计文件中无任意明文凭据。"""
    rdir = runtime_dir_path(ws)
    for fname in ("backend.log", "kernel.log", AUDIT_LOG_FILENAME):
        fpath = rdir / fname
        if fpath.is_file() and any(
            c in fpath.read_text(encoding="utf-8", errors="replace") for c in canaries
        ):
            return False
    return True


def _scan_logs_for_canaries(workspaces: list[Path], canaries: list[str]) -> bool:
    """确认全部工程运行态日志与审计文件中零明文凭据泄露。"""
    return all(_workspace_logs_clean(ws, canaries) for ws in workspaces)


def _execute_in_temp_root(root: Path) -> dict[str, object]:
    """在隔离临时根目录下初始化双工程并执行全链路权限、隔离与故障不串扰验证。"""
    ws_a = root / "iso_alpha"
    ws_b = root / "iso_beta"
    ws_a.mkdir()
    ws_b.mkdir()
    emberlab.init_project(ws_a)
    emberlab.init_project(ws_b)
    _append_limits(
        ws_a,
        [
            "max_execute_timeout_s = 15.0",
            "max_output_chars = 4096",
            "max_memory_mb = 256",
        ],
    )
    (ws_a / "emberlab" / "scripts" / "alpha_ok.py").write_text(
        "print('alpha_script_ok')\n",
        encoding="utf-8",
    )
    (ws_a / "outside.py").write_text("print('outside')\n", encoding="utf-8")
    b_script = ws_b / "emberlab" / "scripts" / "beta_only.py"
    b_script.write_text("print('beta_only')\n", encoding="utf-8")

    try:
        st_a0 = emberlab.start_backend(ws_a)
        st_b0 = emberlab.start_backend(ws_b)
        rec_a = json.loads(backend_state_path(ws_a).read_text(encoding="utf-8"))
        rec_b = json.loads(backend_state_path(ws_b).read_text(encoding="utf-8"))
        fake_bearer = "canary-t18-fake-bearer-001122"

        with emberlab.connect_kernel(ws_a) as ca, emberlab.connect_kernel(ws_b) as cb:
            ca.execute("a_only = 1; shared = 'A'")
            cb.execute("b_keep = 'beta_intact'; shared = 'B'")
            var_iso_a = ca.execute("print(shared, 'b_keep' in globals())").stdout.strip()
            var_iso_b = cb.execute("print(shared, 'a_only' in globals())").stdout.strip()

        auth_checks = _probe_auth_rejections(rec_a, rec_b, ws_a, ws_b, fake_bearer)
        boundary_checks = _verify_boundary_rejections(ws_a, ws_b, b_script, int(rec_b["pid"]))
        fault_checks = _verify_task_and_fault_isolation(ws_a, ws_b, st_b0)

        canaries = [str(rec_a["token"]), str(rec_b["token"]), fake_bearer]
        logs_clean = _scan_logs_for_canaries([ws_a, ws_b], canaries)
        audit_a = [ev.to_dict() for ev in emberlab.get_audit_log(ws_a, limit=25)]
        audit_b = [ev.to_dict() for ev in emberlab.get_audit_log(ws_b, limit=25)]
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws_a, timeout_s=8.0)
        with contextlib.suppress(Exception):
            stop_backend(ws_b, timeout_s=8.0)

    report: dict[str, object] = {
        "ticket": "v0.1 T18",
        "issue": "#19",
        "acceptance": "A8",
        "generated_at": _utc_now(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "hardware_executed": False,
        "real_credentials_used": False,
        "isolated_temp_projects_only": True,
        "parallel_identities": {
            "alpha_backend_id": st_a0.backend_id,
            "beta_backend_id": st_b0.backend_id,
            "alpha_kernel_id": st_a0.kernel_id,
            "beta_kernel_id": st_b0.kernel_id,
            "distinct_backends": st_a0.backend_id != st_b0.backend_id,
            "distinct_pids": st_a0.pid != st_b0.pid,
            "distinct_kernel_pids": st_a0.kernel_pid != st_b0.kernel_pid,
            "distinct_ports": rec_a["port"] != rec_b["port"],
            "distinct_tokens": rec_a["token"] != rec_b["token"],
        },
        "variable_isolation": {
            "alpha_view": var_iso_a,
            "beta_view": var_iso_b,
            "passed": var_iso_a == "A False" and var_iso_b == "B False",
        },
        "credential_rejections": auth_checks,
        "boundary_and_limit_rejections": boundary_checks,
        "task_and_fault_isolation": fault_checks,
        "redaction_audit": {
            "zero_canary_leakage_in_runtime_logs": logs_clean,
            "alpha_audit_event_count": len(audit_a),
            "beta_audit_event_count": len(audit_b),
            "alpha_audit_sample": audit_a[-6:],
            "beta_audit_sample": audit_b[-6:],
        },
        "unverified_items": [
            "真实 MCU 硬件与真实 EmberProbe 凭据联调（本票禁止真实设备与真实凭据）",
            (
                "OS 级容器/seccomp/AppArmor/独立用户强沙箱与网络出站（socket/HTTP）隔离"
                "（当前仅依赖同用户进程隔离与 Python PEP 578 守卫）"
            ),
            "工作区文件系统级磁盘配额（当前仅限制单次产物与审计日志体积，不设 OS 磁盘配额）",
            (
                "Windows 平台下任务暂停为检查点协作式（仅在 checkpoint/sleep 生效）；"
                "POSIX 已使用 SIGSTOP/SIGCONT 抢占挂起"
            ),
            "T16 流式窗口后台任务（快照/滚动/累积与 Latest/Complete/Stop）联合隔离复测",
        ],
    }
    _assert_report_passed(report)
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    for secret in canaries:
        assert secret not in serialized, "证据输出包含未脱敏凭据"
    assert str(root) not in serialized, "证据输出包含临时宿主机绝对路径"
    assert redact_text(serialized, extra_secrets=canaries) == serialized
    return report


def _assert_report_passed(report: dict[str, object]) -> None:
    """逐项断言 T18 全部隔离、越界拒绝、脱敏与故障不串扰结果，任意退化即非零失败。"""
    ids = report["parallel_identities"]
    assert isinstance(ids, dict)
    assert all(
        ids[k] is True
        for k in (
            "distinct_backends",
            "distinct_pids",
            "distinct_kernel_pids",
            "distinct_ports",
            "distinct_tokens",
        )
    )
    var_iso = report["variable_isolation"]
    assert isinstance(var_iso, dict) and var_iso["passed"] is True

    auth = report["credential_rejections"]
    assert auth == {
        "cross_project_token_http": 401,
        "fake_bearer_http": 401,
        "non_ascii_bearer_http": 401,
        "cross_workspace_header_http": 403,
        "missing_backend_id_http": 403,
    }

    bounds = report["boundary_and_limit_rejections"]
    assert bounds == {
        "cross_project_abs_script": "SCRIPT_OUTSIDE_WORKSPACE",
        "traversal_script": "SCRIPT_OUTSIDE_WORKSPACE",
        "restricted_runtime_script": "RESTRICTED_PATH_REJECTED",
        "outside_allowed_dir_script": "SCRIPT_OUTSIDE_ALLOWED_DIR",
        "artifact_escape": "ARTIFACT_OUTSIDE_RUNS_DIR",
        "timeout_exceeded": "RESOURCE_LIMIT_EXCEEDED",
        "runtime_guard_read_other_backend_json": "PermissionError",
        "runtime_guard_subprocess": "PermissionError",
        "runtime_guard_os_system": "PermissionError",
        "runtime_guard_ctypes_dlsym_handle": "PermissionError",
        "runtime_guard_lowlevel_process": "PermissionError",
        "runtime_guard_os_kill": "PermissionError",
        "large_result_truncated": "True",
    }

    faults = report["task_and_fault_isolation"]
    assert isinstance(faults, dict)
    assert faults["cross_project_task_control_code"] == "TASK_NOT_FOUND"
    assert faults["alpha_restart_generation"] == 2
    assert faults["alpha_memory_exhaustion_status"] == "error"
    assert faults["alpha_orphan_worker_exited"] is True
    assert faults["alpha_recovered_after_backend_kill"] is True
    assert faults["beta_pid_unchanged"] is True
    assert faults["beta_kernel_pid_unchanged"] is True
    assert faults["beta_variable_preserved"] is True
    assert faults["beta_task_survived_alpha_faults"] is True

    red = report["redaction_audit"]
    assert isinstance(red, dict) and red["zero_canary_leakage_in_runtime_logs"] is True


def run_verification() -> dict[str, object]:
    """在 /tmp 独立临时目录执行完整 T18 / A8 双工程隔离验证并输出脱敏证据字典。"""
    with tempfile.TemporaryDirectory(prefix="emberlab-t18-verify-") as tmp_root:
        return _execute_in_temp_root(Path(tmp_root))


def main() -> int:
    """运行 T18 验证并将脱敏证据写入指定 JSON 路径或标准输出。"""
    parser = argparse.ArgumentParser(description="运行 T18 / A8 隔离验证并生成脱敏证据 JSON")
    parser.add_argument("--output", default="", help="可选：写入脱敏 JSON 证据文件路径")
    args = parser.parse_args()

    report = run_verification()
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
