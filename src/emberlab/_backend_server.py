"""EmberProbe Lab 独立工程后端守护进程与持久化 Jupyter Kernel 托管服务。"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import unquote

from jupyter_client import BlockingKernelClient, KernelManager
from jupyter_client.kernelspec import KernelSpec, KernelSpecManager

from emberlab._kernel_launcher import (
    INTERRUPT_FILE_ENV,
    LIMIT_CPU_TIME_S_ENV,
    LIMIT_MEMORY_MB_ENV,
    RUNTIME_BOUNDARY_ENV,
    WORKSPACE_BOUNDARY_ENV,
)
from emberlab._replay_worker import (
    REPLAY_WORKER_PAYLOAD_FILENAME,
    REPLAY_WORKER_RESULT_FILENAME,
    REPLAY_WORKER_STDERR_FILENAME,
    REPLAY_WORKER_STDOUT_FILENAME,
)
from emberlab._stream_task_runner import (
    StreamBackgroundTask,
    TaskConflictError,
    prepare_task_snapshots,
    spawn_persistent_subprocess,
)
from emberlab.background_tasks import (
    DEFAULT_TASK_MAX_RESULTS,
    DEFAULT_TASK_POLL_INTERVAL_S,
    DEFAULT_TASK_PULL_TIMEOUT_MS,
    VALID_GAP_POLICIES,
    VALID_TASK_MODES,
    VALID_TASK_SOURCE_KINDS,
    list_tasks_offline,
    load_task_detail_offline,
    load_task_results_offline,
    new_task_id,
    validate_task_id,
)
from emberlab.data import load_recording
from emberlab.isolation import (
    DEFAULT_MAX_OUTPUT_CHARS,
    BoundaryViolationError,
    ExecutionPolicy,
    ResourceLimitError,
    SanitizedAuditLogger,
    build_sanitized_kernel_env,
    create_windows_kill_on_close_job,
    load_execution_policy,
    redact_external_path,
    redact_text,
    validate_artifact_path,
    validate_project_file_path,
    validate_script_path,
)
from emberlab.kernel_backend import (
    BACKEND_ID_HEADER,
    BACKEND_STATE_SCHEMA_VERSION,
    DEFAULT_EXECUTE_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    KERNEL_LOG_FILENAME,
    WORKSPACE_HEADER,
    KernelState,
    ProjectAuthorizationError,
    canonical_workspace_path,
    workspace_key,
    write_private_json_atomic,
)
from emberlab.live_stream import RealtimeCapabilityError
from emberlab.replay import (
    ReplayToleranceConfig,
    _inspect_parent_run,
    finalize_executed_replay,
    prepare_replay_run,
    solidify_non_executing_replay,
)
from emberlab.run_store import (
    MAX_INPUT_FILE_BYTES,
    PreparedRun,
    RunPreparationFailedError,
    ValidatedSubmission,
    finalize_solidified_run,
    get_run_record,
    list_runs,
    prepare_solidified_run,
    validate_submission,
)
from emberlab.stream_resilience import RecoveryConfirmationRequiredError

MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024
MAX_OVERSIZED_DRAIN_BYTES = 4 * 1024 * 1024
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TASK_PATH_RE = re.compile(r"^/v1/tasks/([A-Za-z0-9._-]+)$")
TASK_RESULTS_PATH_RE = re.compile(r"^/v1/tasks/([A-Za-z0-9._-]+)/results$")
TASK_CONTROL_PATH_RE = re.compile(r"^/v1/tasks/([A-Za-z0-9._-]+)/control$")
VALID_TASK_ACTIONS = frozenset({"pause", "resume", "stop", "confirm_recovery"})
TERMINAL_TASK_STATES = frozenset({"completed", "stopped", "failed"})


class KernelBusyTimeoutError(RuntimeError):
    """排队等待前台执行锁超出本次请求期限时抛出，确保过期请求不被执行。"""


class TaskNotFoundError(KeyError):
    """请求查询或控制的任务不属于当前工程或不存在时抛出。"""


class _EmberLabKernelSpecManager(KernelSpecManager):
    """返回内置受控 KernelSpec，确保 KernelManager 始终通过 emberlab._kernel_launcher 启动。"""

    def __init__(self, argv: list[str]) -> None:
        super().__init__()
        self._emberlab_argv = list(argv)

    def get_kernel_spec(self, kernel_name: str) -> KernelSpec:
        """忽略宿主全局 kernelspec，固定返回指向当前解释器与受控启动器的规格。"""
        return KernelSpec(
            argv=list(self._emberlab_argv),
            display_name="EmberProbe Lab Python",
            language="python",
            interrupt_mode="signal",
        )


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _strip_ansi(text: str) -> str:
    """清除回溯文本中的 ANSI 终端颜色转义序列。"""
    return ANSI_ESCAPE_RE.sub("", text)


def _extract_kernel_pid(km: KernelManager) -> int | None:
    """从 KernelManager 的 provisioner 或子进程对象中提取内核进程 PID。"""
    provisioner = getattr(km, "provisioner", None)
    prov_pid = getattr(provisioner, "pid", None)
    if isinstance(prov_pid, int) and prov_pid > 0:
        return prov_pid
    kernel_proc = getattr(km, "kernel", None)
    proc_pid = getattr(kernel_proc, "pid", None)
    if isinstance(proc_pid, int) and proc_pid > 0:
        return proc_pid
    return None


def _parse_positive_timeout(raw: object, default: float) -> float:
    """校验并解析请求中的正有限超时秒数。"""
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("timeout_s 必须为正数。")
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValueError("timeout_s 必须为有限正数。")
    return val


def _append_bounded(
    chunks: list[str],
    current_len: int,
    text: str,
    max_chars: int,
) -> tuple[int, bool]:
    """按字符预算上限追加输出片段，返回更新后长度与是否发生截断。"""
    remaining = max_chars - current_len
    if remaining <= 0:
        return (current_len, True)
    if len(text) <= remaining:
        chunks.append(text)
        return (current_len + len(text), False)
    chunks.append(text[:remaining])
    return (max_chars, True)


def _drain_channel(getter: Any, max_messages: int = 256) -> None:
    """非阻塞清空通道中可能残留的历史消息，避免污染新执行采集。"""
    for _ in range(max_messages):
        try:
            getter(timeout=0)
        except Exception:
            return


def _try_interrupt_km(km: KernelManager) -> None:
    """尽力向底层 Kernel 发送中断请求，忽略已退出导致的异常。"""
    with contextlib.suppress(Exception):
        km.interrupt_kernel()


def _send_local_interrupt(interrupt_file: Path | None) -> bool:
    """通过内核进程自托管的 127.0.0.1 令牌通道发送中断，成功返回 True。"""
    if interrupt_file is None or not interrupt_file.is_file() or interrupt_file.is_symlink():
        return False
    try:
        info = json.loads(interrupt_file.read_text(encoding="utf-8"))
        host = str(info.get("host") or "")
        port = int(info.get("port") or 0)
        token = str(info.get("token") or "")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if host != "127.0.0.1" or not (1 <= port <= 65535) or not token:
        return False

    try:
        with socket.create_connection((host, port), timeout=1.5) as sock:
            sock.settimeout(1.5)
            sock.sendall((token + "\n").encode("utf-8"))
            ack = sock.recv(16)
        return ack.strip() == b"OK"
    except OSError:
        return False


def _unlink_regular_file(path: Path) -> None:
    """仅删除已存在且非符号链接的普通文件。"""
    if not path.exists() or path.is_symlink():
        return
    with contextlib.suppress(OSError):
        path.unlink()


def _close_windows_handle(handle: Any) -> None:
    """在 Windows 下释放 Job Object 内核句柄。"""
    if os.name != "nt" or not handle:
        return
    import ctypes

    with contextlib.suppress(Exception):
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]


def _try_wait_ready_step(client: BlockingKernelClient, step: float) -> bool:
    """在单步时间内等待 Kernel 握手就绪，超时返回 False。"""
    try:
        client.wait_for_ready(timeout=step)
    except RuntimeError:
        return False
    return True


def _wait_client_ready(
    km: KernelManager,
    client: BlockingKernelClient,
    timeout_s: float,
) -> None:
    """分段调用 wait_for_ready，规避偶发 ZMQ 首包慢加入并尽早发现内核提前退出。"""
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"等待持久化 Kernel 握手就绪超时（>{timeout_s:.1f}s）。")
        if not km.is_alive():
            raise RuntimeError("持久化 Kernel 进程在握手就绪前意外退出。")
        if _try_wait_ready_step(client, min(4.0, remaining)):
            return


def _safe_cleanup_launch_failure(
    km: KernelManager,
    log_fp: BinaryIO,
    conn_file: Path,
) -> None:
    """启动 Kernel 失败时回收子进程、日志句柄与连接文件。"""
    with contextlib.suppress(Exception):
        km.shutdown_kernel(now=True)
    with contextlib.suppress(OSError):
        log_fp.close()
    with contextlib.suppress(OSError):
        conn_file.unlink()


def _read_optional_json_dict(path: Path) -> dict[str, object] | None:
    """尽力读取普通 JSON 文件，不可用或损坏时返回 None。"""
    if not path.is_file() or path.is_symlink():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _send_pipe_command(proc: subprocess.Popen[str], command: str) -> bool:
    """向任务工作进程标准输入发送单行控制指令。"""
    if proc.stdin is None or proc.poll() is not None:
        return False
    try:
        proc.stdin.write(command + "\n")
        proc.stdin.flush()
    except OSError:
        return False
    return True


@dataclass
class _ManagedTask:
    """单工程后端托管的隔离后台任务内部状态。"""

    task_id: str
    backend_id: str
    workspace: str
    project_name: str
    kind: str
    script_path: str | None
    artifact_file: Path
    artifact_rel: str
    payload_file: Path
    proc: subprocess.Popen[str]
    job_handle: Any
    pid: int
    status: str
    created_at: str
    updated_at: str
    finished_at: str | None = None
    exit_code: int | None = None
    result: dict[str, object] | None = None
    summary: str = "后台任务正在工程隔离进程中运行。"

    def to_dict(self) -> dict[str, object]:
        """转换为不含凭据的公开任务状态字典。"""
        pause_mode = "cooperative_checkpoint" if os.name == "nt" else "preemptive_signal"
        return {
            "task_id": self.task_id,
            "backend_id": self.backend_id,
            "workspace": self.workspace,
            "project_name": self.project_name,
            "name": self.task_id,
            "kind": self.kind,
            "mode": None,
            "source_kind": None,
            "script_path": self.script_path,
            "source_script_path": self.script_path,
            "artifact_path": self.artifact_rel,
            "pid": self.pid,
            "status": self.status,
            "state": self.status,
            "pause_mode": pause_mode,
            "result_count": 1 if self.result is not None else 0,
            "is_stale": False,
            "has_error": self.status == "failed",
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "result": self.result,
            "summary": self.summary,
        }


class _IsolatedTaskManager:
    """统一管理单工程隔离后台任务（T18 通用与 T16 三模式共享 task_id 与配额）。"""

    def __init__(
        self,
        *,
        workspace: Path,
        runtime_dir: Path,
        backend_id: str,
        project_name: str,
        extra_secrets: tuple[str, ...] = (),
        on_audit: Any = None,
    ) -> None:
        self._workspace = workspace
        self._runtime_dir = runtime_dir
        self._tasks_runtime_dir = runtime_dir / "tasks"
        self._backend_id = backend_id
        self._project_name = project_name
        self._extra_secrets = extra_secrets
        self._on_audit = on_audit
        self._lock = threading.Lock()
        self._tasks: dict[str, _ManagedTask | StreamBackgroundTask] = {}
        self._reserved_slots: set[str] = set()
        self._starting_tasks: dict[str, StreamBackgroundTask] = {}
        self._shutting_down = False

    def _is_entry_active_unlocked(self, task: _ManagedTask | StreamBackgroundTask) -> bool:
        """判断单个任务条目是否仍占用并发配额（非终态即视为活跃）。"""
        if isinstance(task, StreamBackgroundTask):
            return task.is_active
        return task.status not in TERMINAL_TASK_STATES

    def _refresh_one_unlocked(self, task: _ManagedTask | StreamBackgroundTask) -> None:
        """同步检查单个通用任务子进程退出状态并回填结果产物。"""
        if isinstance(task, StreamBackgroundTask):
            return
        if task.status in TERMINAL_TASK_STATES:
            return
        code = task.proc.poll()
        if code is None:
            return
        task.exit_code = int(code)
        task.finished_at = _utc_now_iso()
        task.updated_at = task.finished_at
        loaded = _read_optional_json_dict(task.artifact_file)
        task.result = loaded
        reported = str(loaded.get("status") or "") if loaded else ""
        if reported in TERMINAL_TASK_STATES:
            task.status = reported
        else:
            task.status = "completed" if code == 0 else "failed"
        task.summary = f"后台任务已结束（状态 {task.status}，退出码 {code}）。"
        _unlink_regular_file(task.payload_file)
        _close_windows_handle(task.job_handle)
        task.job_handle = None

    def _refresh_all_unlocked(self) -> None:
        """刷新当前工程全部任务状态。"""
        for task in self._tasks.values():
            self._refresh_one_unlocked(task)

    def _check_capacity_unlocked(self, policy: ExecutionPolicy) -> None:
        """校验当前工程总活跃与启动预留任务数（含 T18 与 T16）不超过 max_concurrent_tasks。"""
        if self._shutting_down:
            raise RuntimeError("工程后端正在停机，拒绝提交新后台任务。")
        self._refresh_all_unlocked()
        active = sum(1 for t in self._tasks.values() if self._is_entry_active_unlocked(t))
        total_active = active + len(self._reserved_slots)
        if total_active >= policy.limits.max_concurrent_tasks:
            raise ResourceLimitError(
                f"工程并发后台任务数已达上限 {policy.limits.max_concurrent_tasks}。",
                code="RESOURCE_LIMIT_EXCEEDED",
                details={
                    "limit_name": "max_concurrent_tasks",
                    "observed": total_active,
                    "limit": policy.limits.max_concurrent_tasks,
                },
            )

    def active_count(self) -> int:
        """返回当前工程处于运行、暂停、待确认或启动预留态的后台任务总数。"""
        with self._lock:
            self._refresh_all_unlocked()
            active = sum(1 for t in self._tasks.values() if self._is_entry_active_unlocked(t))
            return active + len(self._reserved_slots)

    def summary_counts(self) -> dict[str, int]:
        """汇总当前工程全部任务的运行、暂停、待确认、失败与过期计数。"""
        items = self.list_tasks()
        counts = {
            "total": len(items),
            "running": 0,
            "paused": 0,
            "awaiting_reconfirm": 0,
            "failed": 0,
            "stale": 0,
        }
        for item in items:
            state = str(item.get("state") or item.get("status") or "")
            if state in counts:
                counts[state] += 1
            if item.get("is_stale") is True:
                counts["stale"] += 1
        return counts

    def _spawn_worker_process(
        self,
        *,
        policy: ExecutionPolicy,
        task_id: str,
        payload_file: Path,
        artifact_file: Path,
    ) -> tuple[subprocess.Popen[str], Any]:
        """以脱敏隔离环境变量和配置资源限额拉起单工程任务子进程。"""
        env = build_sanitized_kernel_env(self._runtime_dir, limits=policy.limits)
        cmd = [
            sys.executable,
            "-m",
            "emberlab._task_worker",
            "--workspace",
            str(self._workspace),
            "--runtime-dir",
            str(self._runtime_dir),
            "--task-id",
            task_id,
            "--result-file",
            str(artifact_file),
            "--payload-file",
            str(payload_file),
            "--parent-pid",
            str(os.getpid()),
            "--max-output-chars",
            str(policy.limits.max_output_chars),
            "--max-artifact-bytes",
            str(policy.limits.max_artifact_bytes),
            "--max-memory-mb",
            str(policy.limits.max_memory_mb or 0),
            "--max-cpu-time-s",
            str(policy.limits.max_cpu_time_s or 0),
        ]
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self._workspace),
            "env": env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = spawn_persistent_subprocess(cmd, **popen_kwargs)
        job_handle = create_windows_kill_on_close_job(proc.pid)
        return (proc, job_handle)

    def submit(
        self,
        *,
        policy: ExecutionPolicy,
        code: str,
        filename: str,
        kind: str,
        script_rel: str | None,
        artifact_file: Path,
    ) -> dict[str, object]:
        """在并发配额内启动新的隔离后台任务并登记至当前工程统一任务表。"""
        with self._lock:
            self._check_capacity_unlocked(policy)
            task_id = new_task_id()
            self._tasks_runtime_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(self._tasks_runtime_dir, 0o700)
            payload_file = self._tasks_runtime_dir / f"{task_id}.payload.json"
            write_private_json_atomic(payload_file, {"code": code, "filename": filename})

            proc, job_handle = self._spawn_worker_process(
                policy=policy,
                task_id=task_id,
                payload_file=payload_file,
                artifact_file=artifact_file,
            )
            now = _utc_now_iso()
            artifact_rel = Path(
                os.path.relpath(str(artifact_file), str(self._workspace))
            ).as_posix()
            managed = _ManagedTask(
                task_id=task_id,
                backend_id=self._backend_id,
                workspace=str(self._workspace),
                project_name=self._project_name,
                kind=kind,
                script_path=script_rel,
                artifact_file=artifact_file,
                artifact_rel=artifact_rel,
                payload_file=payload_file,
                proc=proc,
                job_handle=job_handle,
                pid=proc.pid,
                status="running",
                created_at=now,
                updated_at=now,
            )
            self._tasks[task_id] = managed
            return managed.to_dict()

    def _reserve_stream_slot(self, policy: ExecutionPolicy) -> str:
        """在持锁下原子检查并发配额并预留 task_id 槽位，杜绝多线程并发超配额 TOCTOU。"""
        with self._lock:
            self._check_capacity_unlocked(policy)
            task_id = new_task_id()
            self._reserved_slots.add(task_id)
            return task_id

    def _release_failed_stream_slot(self, task_id: str, task_dir: Path | None) -> None:
        """启动失败或停机中止时回滚预留槽位并清理临时快照目录。"""
        with self._lock:
            self._reserved_slots.discard(task_id)
            self._starting_tasks.pop(task_id, None)
        if task_dir is not None:
            shutil.rmtree(task_dir, ignore_errors=True)

    def _register_starting_stream(self, task_id: str, stream_task: StreamBackgroundTask) -> None:
        """在启动子进程/拉取前将任务登记至 _starting_tasks，确保 shutdown_all 不遗漏。"""
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("工程后端正在停机，已中止新后台任务启动。")
            self._starting_tasks[task_id] = stream_task

    def _commit_started_stream(self, task_id: str, stream_task: StreamBackgroundTask) -> bool:
        """将已启动任务原子移入 _tasks 并释放预留槽位，若期间触发停机返回 False。"""
        with self._lock:
            self._starting_tasks.pop(task_id, None)
            self._reserved_slots.discard(task_id)
            self._tasks[task_id] = stream_task
            return not self._shutting_down

    def submit_stream(
        self,
        *,
        policy: ExecutionPolicy,
        params: Mapping[str, Any],
    ) -> dict[str, object]:
        """在原子配额预留内固化 T15 快照并启动 T16 快照/滚动/累积隔离分析任务。"""
        task_id = self._reserve_stream_slot(policy)
        task_dir: Path | None = None
        try:
            task_dir, code_text, code_sha = prepare_task_snapshots(
                workspace=self._workspace,
                task_id=task_id,
                code_bytes=params["code_bytes"],
                user_config=params["user_config"],
            )
            stream_task = StreamBackgroundTask(
                task_id=task_id,
                name=params["name"],
                mode=params["mode"],
                source_kind=params["source_kind"],
                workspace=self._workspace,
                runtime_dir=self._runtime_dir,
                project_name=self._project_name,
                task_dir=task_dir,
                backend_id=self._backend_id,
                policy=policy,
                extra_secrets=self._extra_secrets,
                gap_policy=params["gap_policy"],
                batch_size=params["batch_size"],
                window_size=params["window_size"],
                start_time=params["start_time"],
                end_time=params["end_time"],
                batch_interval_s=params["batch_interval_s"],
                stale_after_s=params["stale_after_s"],
                poll_interval_s=params["poll_interval_s"],
                pull_timeout_ms=params["pull_timeout_ms"],
                channels=params["channels"],
                source_script_path=params["script_rel"],
                code_text=code_text,
                code_sha256=code_sha,
                user_config=params["user_config"],
                input_path=params["input_rel"],
                input_abs_path=params["input_abs"],
                bridge_instance=params["bridge_instance"],
                max_results=params["max_results"],
                on_audit=self._on_audit,
            )
            self._register_starting_stream(task_id, stream_task)
            if params["source_kind"] == "bridge_live":
                detail = stream_task.start_live(expected_session_id=params["expected_session_id"])
            else:
                detail = stream_task.start_recording()
        except Exception:
            self._release_failed_stream_slot(task_id, task_dir)
            raise

        if not self._commit_started_stream(task_id, stream_task):
            with contextlib.suppress(Exception):
                stream_task.stop(
                    reason="工程后端停机自动停止活动任务",
                    actor="system",
                    is_backend_shutdown=True,
                )
            raise RuntimeError("工程后端正在停机，已终止新启动的后台任务。")
        return detail.to_dict()

    def list_tasks(self) -> list[dict[str, object]]:
        """合并当前工程内存任务表与受控持久化历史任务，按创建时间倒序返回。"""
        by_id: dict[str, dict[str, object]] = {}
        for offline in list_tasks_offline(self._workspace):
            item = offline.to_dict()
            item["backend_id"] = self._backend_id
            item["workspace"] = str(self._workspace)
            item["project_name"] = self._project_name
            by_id[offline.task_id] = item
        with self._lock:
            self._refresh_all_unlocked()
            entries = list(self._tasks.values())
        for task in entries:
            if isinstance(task, StreamBackgroundTask):
                by_id[task.task_id] = task.to_summary_dict()
            else:
                by_id[task.task_id] = task.to_dict()
        ordered = sorted(
            by_id.values(),
            key=lambda row: (str(row.get("created_at") or ""), str(row.get("task_id") or "")),
            reverse=True,
        )
        return ordered

    def get_task(self, task_id: str) -> dict[str, object]:
        """查询当前工程指定任务详情（在线优先内存表，回退工程受控持久化目录）。"""
        safe_id = validate_task_id(task_id)
        with self._lock:
            task = self._tasks.get(safe_id)
            if isinstance(task, _ManagedTask):
                self._refresh_one_unlocked(task)
                return task.to_dict()
        if isinstance(task, StreamBackgroundTask):
            return task.to_dict()
        try:
            return load_task_detail_offline(self._workspace, safe_id).to_dict()
        except ValueError as exc:
            raise TaskNotFoundError(f"任务 {safe_id} 不存在于当前工程。") from exc

    def get_task_results(
        self,
        task_id: str,
        *,
        limit: int | None = None,
    ) -> dict[str, object]:
        """查询当前工程指定任务产出的窗口/快照结果列表，跨工程返回 TaskNotFoundError。"""
        safe_id = validate_task_id(task_id)
        with self._lock:
            task = self._tasks.get(safe_id)
        if isinstance(task, StreamBackgroundTask):
            items = task.results(limit=limit)
            return {"task_id": safe_id, "results": [item.to_dict() for item in items]}
        if isinstance(task, _ManagedTask):
            return {"task_id": safe_id, "results": []}
        try:
            items = load_task_results_offline(self._workspace, safe_id, limit=limit)
        except ValueError as exc:
            raise TaskNotFoundError(f"任务 {safe_id} 不存在于当前工程。") from exc
        return {"task_id": safe_id, "results": [item.to_dict() for item in items]}

    def _signal_posix_task(self, pid: int, sig_name: str) -> None:
        """在 POSIX 平台上按信号名向任务子进程发送挂起或恢复信号。"""
        if sys.platform == "win32" or os.name == "nt":
            return
        sig = getattr(signal, sig_name, None)
        if sig is None:
            return
        with contextlib.suppress(OSError):
            os.kill(pid, sig)

    def _stop_task_unlocked(self, task: _ManagedTask) -> None:
        """优雅停止或强杀指定后台任务子进程并清理临时载荷。"""
        if task.status == "paused" and sys.platform != "win32":
            self._signal_posix_task(task.pid, "SIGCONT")
        _send_pipe_command(task.proc, "STOP")
        with contextlib.suppress(subprocess.TimeoutExpired):
            task.proc.wait(timeout=1.5)
        if task.proc.poll() is None:
            with contextlib.suppress(OSError):
                task.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                task.proc.wait(timeout=1.5)
        if task.proc.poll() is None:
            with contextlib.suppress(OSError):
                task.proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                task.proc.wait(timeout=1.0)
        task.exit_code = task.proc.returncode
        task.status = "stopped"
        task.finished_at = _utc_now_iso()
        task.updated_at = task.finished_at
        task.result = _read_optional_json_dict(task.artifact_file)
        task.summary = "已停止指定后台任务，其他工程及当前工程其余任务不受影响。"
        _unlink_regular_file(task.payload_file)
        _close_windows_handle(task.job_handle)
        task.job_handle = None

    def _pause_task_unlocked(self, task: _ManagedTask) -> dict[str, object]:
        """发送暂停指令并在 POSIX 上以 SIGSTOP 挂起任务子进程。"""
        _send_pipe_command(task.proc, "PAUSE")
        if sys.platform != "win32":
            self._signal_posix_task(task.pid, "SIGSTOP")
        task.status = "paused"
        task.updated_at = _utc_now_iso()
        task.summary = (
            "已发送检查点暂停指令（Windows 下为协作式暂停，仅在 checkpoint/sleep 生效）。"
            if sys.platform == "win32"
            else "已通过 SIGSTOP 挂起指定后台任务，不影响其他任务与工程。"
        )
        return task.to_dict()

    def _resume_task_unlocked(self, task: _ManagedTask) -> dict[str, object]:
        """在 POSIX 上先发 SIGCONT 再通知恢复任务子进程继续运行。"""
        if sys.platform != "win32":
            self._signal_posix_task(task.pid, "SIGCONT")
        _send_pipe_command(task.proc, "RESUME")
        task.status = "running"
        task.updated_at = _utc_now_iso()
        task.summary = "已恢复指定后台任务继续运行。"
        return task.to_dict()

    def _control_stream_task(
        self,
        task: StreamBackgroundTask,
        action: str,
        body: Mapping[str, Any],
    ) -> dict[str, object]:
        """分发 T16 流式任务的 pause/resume/confirm_recovery/stop 控制动作。"""
        if action == "pause":
            reason = str(body.get("reason") or "人工请求暂停任务")
            actor = str(body.get("actor") or "human")
            return task.pause(reason=reason, actor=actor)
        if action == "resume":
            actor = str(body.get("actor") or "human")
            return task.resume(actor=actor)
        if action == "stop":
            reason = str(body.get("reason") or "人工请求停止任务")
            actor = str(body.get("actor") or "human")
            return task.stop(reason=reason, actor=actor)
        confirmed_by = str(body.get("confirmed_by") or "").strip()
        if not confirmed_by:
            raise ValueError("confirm_recovery 必须提供非空 confirmed_by 确认人标识。")
        raw_sess = body.get("expected_session_id")
        if not isinstance(raw_sess, str) or not raw_sess.strip():
            raise TaskConflictError(
                "confirm_recovery 必须由人工显式提供非空 expected_session_id 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        exp_fw = body.get("expected_firmware")
        b_inst = body.get("bridge_instance")
        return task.confirm_recovery(
            confirmed_by=confirmed_by,
            note=str(body.get("note") or ""),
            expected_session_id=raw_sess.strip(),
            expected_firmware=str(exp_fw) if exp_fw is not None else None,
            bridge_instance=str(b_inst) if b_inst is not None else None,
        )

    def _control_offline_task_error(self, safe_id: str) -> None:
        """若 task_id 属于当前工程历史离线记录则报 TASK_NOT_ACTIVE，否则报 TASK_NOT_FOUND。"""
        try:
            offline = load_task_detail_offline(self._workspace, safe_id)
        except ValueError as exc:
            raise TaskNotFoundError(f"任务 {safe_id} 不存在于当前工程。") from exc
        raise TaskConflictError(
            f"历史任务 {safe_id}（状态 {offline.state}）不在当前运行上下文中，仅支持只读查验。",
            code="TASK_NOT_ACTIVE",
        )

    def _control_managed_task_unlocked(
        self,
        task: _ManagedTask,
        safe_id: str,
        action: str,
    ) -> dict[str, object]:
        """在持锁状态下控制 T18 通用隔离子进程任务，返回兼容 T18 与 T16 客户端的统一载荷。"""
        self._refresh_one_unlocked(task)
        prev = task.status
        if prev in TERMINAL_TASK_STATES:
            raise TaskConflictError(
                f"任务 {safe_id} 已处于终态（{prev}），禁止再次控制。",
                code="TASK_TERMINAL",
            )
        if action == "confirm_recovery":
            raise TaskConflictError(
                f"任务 {safe_id} 不存在待确认的跨会话恢复请求。",
                code="NO_PENDING_RECOVERY",
            )
        if action == "pause":
            task_dict = self._pause_task_unlocked(task)
        elif action == "resume":
            task_dict = self._resume_task_unlocked(task)
        else:
            self._stop_task_unlocked(task)
            task_dict = task.to_dict()
        merged = dict(task_dict)
        merged["action"] = action
        merged["previous_state"] = prev
        merged["impact_summary"] = str(task_dict.get("summary") or "")
        merged["task"] = task_dict
        return merged

    def control_task(
        self,
        task_id: str,
        action: str,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, object]:
        """对当前工程指定任务执行 pause、resume、confirm_recovery 或 stop 控制。"""
        if action not in VALID_TASK_ACTIONS:
            raise ValueError(f"不支持的任务控制动作：{action}。")
        safe_id = validate_task_id(task_id)
        with self._lock:
            task = self._tasks.get(safe_id)
            if isinstance(task, _ManagedTask):
                return self._control_managed_task_unlocked(task, safe_id, action)
        if isinstance(task, StreamBackgroundTask):
            return self._control_stream_task(task, action, body or {})
        self._control_offline_task_error(safe_id)
        raise TaskNotFoundError(f"任务 {safe_id} 不存在于当前工程。")

    def _cleanup_one_task_unlocked(self, task: _ManagedTask) -> None:
        """停止单个未终结通用任务或回收已终结任务的临时载荷与句柄。"""
        if task.status not in TERMINAL_TASK_STATES:
            self._stop_task_unlocked(task)
            return
        _unlink_regular_file(task.payload_file)
        _close_windows_handle(task.job_handle)
        task.job_handle = None

    def shutdown_all(self) -> None:
        """后端停机时优雅停止当前工程所有活跃与启动中任务（T18 + T16）并清理订阅与子进程。"""
        with self._lock:
            self._shutting_down = True
            managed_list = [t for t in self._tasks.values() if isinstance(t, _ManagedTask)]
            stream_by_id: dict[str, StreamBackgroundTask] = {
                tid: t
                for tid, t in self._tasks.items()
                if isinstance(t, StreamBackgroundTask)
            }
            stream_by_id.update(self._starting_tasks)
            for task in managed_list:
                self._cleanup_one_task_unlocked(task)
        for stask in stream_by_id.values():
            with contextlib.suppress(Exception):
                stask.stop(
                    reason="工程后端停机自动停止活动任务",
                    actor="system",
                    is_backend_shutdown=True,
                )


class _ExecutionCollector:
    """收集单次 Kernel 执行期间的 stdout/stderr、返回值与异常消息。"""

    def __init__(
        self,
        msg_id: str,
        *,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> None:
        self.msg_id = msg_id
        self.max_output_chars = max_output_chars
        self.stdout_chunks: list[str] = []
        self.stderr_chunks: list[str] = []
        self.stdout_len = 0
        self.stderr_len = 0
        self.truncated = False
        self.result_text: str | None = None
        self.error: dict[str, object] | None = None
        self.iopub_idle = False
        self.shell_done = False
        self.shell_status = "ok"
        self.execution_count: int | None = None

    def handle_iopub(self, msg: dict[str, Any]) -> None:
        """处理单条匹配当前 msg_id 的 iopub 消息。"""
        parent_id = msg.get("parent_header", {}).get("msg_id")
        if parent_id != self.msg_id:
            return
        msg_type = msg.get("msg_type")
        content = msg.get("content") or {}
        if msg_type == "stream":
            self._handle_stream(content)
            return
        if msg_type in ("execute_result", "display_data"):
            self._handle_display(content)
            return
        if msg_type == "error":
            self._handle_error(content)
            return
        if msg_type == "status" and content.get("execution_state") == "idle":
            self.iopub_idle = True

    def _handle_stream(self, content: dict[str, Any]) -> None:
        """追加标准输出或标准错误流文本并强制执行容量上限。"""
        text = str(content.get("text") or "")
        if content.get("name") == "stderr":
            self.stderr_len, cut = _append_bounded(
                self.stderr_chunks,
                self.stderr_len,
                text,
                self.max_output_chars,
            )
        else:
            self.stdout_len, cut = _append_bounded(
                self.stdout_chunks,
                self.stdout_len,
                text,
                self.max_output_chars,
            )
        self.truncated = self.truncated or cut

    def _handle_display(self, content: dict[str, Any]) -> None:
        """记录表达式求值或展示对象的纯文本摘要并按输出字符上限截断。"""
        data = content.get("data")
        if not isinstance(data, dict) or "text/plain" not in data:
            return
        text = str(data["text/plain"])
        if len(text) > self.max_output_chars:
            self.result_text = text[: self.max_output_chars]
            self.truncated = True
            return
        self.result_text = text

    def _bound_traceback(self, raw_tb: object) -> list[str]:
        """清理 ANSI 序列并按输出字符预算截断回溯文本列表。"""
        if not isinstance(raw_tb, list):
            return []
        bounded: list[str] = []
        remaining = self.max_output_chars
        for line in raw_tb:
            clean = _strip_ansi(str(line))
            if remaining <= 0:
                self.truncated = True
                break
            if len(clean) > remaining:
                bounded.append(clean[:remaining])
                self.truncated = True
                break
            bounded.append(clean)
            remaining -= len(clean)
        return bounded

    def _handle_error(self, content: dict[str, Any]) -> None:
        """记录 Kernel 抛出的结构化异常并强制按字符上限截断异常值与回溯。"""
        evalue = str(content.get("evalue") or "")
        if len(evalue) > self.max_output_chars:
            evalue = evalue[: self.max_output_chars]
            self.truncated = True
        self.error = {
            "ename": str(content.get("ename") or "Exception"),
            "evalue": evalue,
            "traceback": self._bound_traceback(content.get("traceback")),
        }

    def handle_shell(self, msg: dict[str, Any]) -> None:
        """处理单条匹配当前 msg_id 的 shell execute_reply 消息。"""
        parent_id = msg.get("parent_header", {}).get("msg_id")
        if parent_id != self.msg_id:
            return
        content = msg.get("content") or {}
        self.shell_done = True
        self.shell_status = str(content.get("status") or "ok")
        ec = content.get("execution_count")
        if isinstance(ec, int) and not isinstance(ec, bool):
            self.execution_count = ec
        if self.shell_status == "error" and self.error is None:
            self._handle_error(content)


class ProjectKernelBackend:
    """管理单个工程后端的唯一持久化 Jupyter Kernel、权限策略、隔离任务与脱敏审计。"""

    def __init__(
        self,
        *,
        workspace: Path,
        project_name: str,
        runtime_dir: Path,
        state_file: Path,
        backend_id: str,
    ) -> None:
        self.workspace = canonical_workspace_path(workspace)
        self.workspace_cmp_key = workspace_key(self.workspace)
        self.project_name = project_name
        self.runtime_dir = runtime_dir
        self.state_file = state_file
        self.backend_id = backend_id
        self.token = secrets.token_hex(32)
        self.host = "127.0.0.1"
        self.port = 0
        self.pid = os.getpid()
        self.started_at = _utc_now_iso()

        self.policy: ExecutionPolicy = load_execution_policy(self.workspace)
        self.audit = SanitizedAuditLogger(
            runtime_dir=self.runtime_dir,
            workspace=self.workspace,
            backend_id=self.backend_id,
            project_name=self.project_name,
            extra_secrets=(self.token,),
        )
        self.tasks = _IsolatedTaskManager(
            workspace=self.workspace,
            runtime_dir=self.runtime_dir,
            backend_id=self.backend_id,
            project_name=self.project_name,
            extra_secrets=(self.token,),
            on_audit=self.audit.record,
        )

        self._state_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._execute_lock = threading.Lock()
        self._replay_lock = threading.Lock()
        self._active_replay_proc: subprocess.Popen[bytes] | None = None
        self._replay_interrupted = False

        self._km: KernelManager | None = None
        self._client: BlockingKernelClient | None = None
        self._kernel_log_fp: BinaryIO | None = None
        self._connection_file: Path | None = None
        self._interrupt_file: Path | None = None
        self._kernel_job_handle: Any = None

        self._kernel_id = ""
        self._kernel_pid: int | None = None
        self._kernel_generation = 0
        self._kernel_started_at = ""
        self._kernel_state: KernelState = "stopped"
        self._execution_count = 0
        self._active_execution_id: str | None = None
        self._interrupt_exec_id: str | None = None
        self._restart_requested = False
        self._stopping = False
        self._serving = False
        self._last_state_change = "后端正在初始化。"
        self._server: BackendHTTPServer | None = None

    def attach_server(self, server: BackendHTTPServer) -> None:
        """绑定 HTTP 服务器实例并记录实际监听端口。"""
        self._server = server
        self.port = int(server.server_address[1])

    def mark_serving(self) -> None:
        """标记 HTTP 服务已进入主事件循环。"""
        self._serving = True

    def _refresh_policy(self) -> ExecutionPolicy:
        """重新读取并校验工程 lab.toml 策略，拒绝运行期篡改路径或资源配置。"""
        try:
            policy = load_execution_policy(self.workspace)
        except (BoundaryViolationError, ResourceLimitError) as exc:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code=exc.code,
                target="emberlab/lab.toml",
                summary=str(exc),
                details=exc.details,
            )
            raise
        self.policy = policy
        return policy

    def verify_auth(
        self,
        auth_header: str,
        ws_header: str,
        backend_id_header: str,
        *,
        endpoint: str = "",
    ) -> tuple[int, str, str] | None:
        """三重校验 Bearer Token、目标工作区与后端标识，失败写入脱敏审计并返回错误。"""
        prefix = "Bearer "
        if not auth_header.startswith(prefix):
            self.audit.record(
                "auth_rejected",
                outcome="rejected",
                code="UNAUTHORIZED",
                target=endpoint,
                summary="请求缺少 Bearer 凭据，已拒绝。",
            )
            return (HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "缺少 Bearer 凭据。")
        candidate = auth_header[len(prefix) :].strip()
        if not hmac.compare_digest(candidate.encode("utf-8"), self.token.encode("utf-8")):
            self.audit.record(
                "auth_rejected",
                outcome="rejected",
                code="UNAUTHORIZED",
                target=endpoint,
                summary="请求提供的 Bearer 凭据无效，已拒绝。",
            )
            return (HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "后端访问凭据无效。")
        if not ws_header.strip() or workspace_key(ws_header) != self.workspace_cmp_key:
            self.audit.record(
                "auth_rejected",
                outcome="rejected",
                code="PROJECT_MISMATCH",
                target=redact_external_path(ws_header, self.workspace),
                summary="请求工作区与当前工程后端不匹配，已拒绝跨工程访问。",
                details={"endpoint": endpoint},
            )
            return (
                HTTPStatus.FORBIDDEN,
                "PROJECT_MISMATCH",
                "请求工作区与当前工程后端不匹配，已拒绝跨工程访问。",
            )
        if backend_id_header.strip() != self.backend_id:
            self.audit.record(
                "auth_rejected",
                outcome="rejected",
                code="BACKEND_MISMATCH",
                target=endpoint,
                summary="请求的后端实例标识缺失或不匹配，已拒绝。",
            )
            return (
                HTTPStatus.FORBIDDEN,
                "BACKEND_MISMATCH",
                "请求的后端实例标识与当前服务不匹配。",
            )
        return None

    def start_initial_kernel(self, timeout_s: float = DEFAULT_START_TIMEOUT_S) -> None:
        """启动首个持久化 ipykernel 实例并原子写入 backend.json。"""
        with self._lifecycle_lock:
            self._launch_fresh_kernel(timeout_s=timeout_s)
            self._persist_state_unlocked()

    def _launch_fresh_kernel(self, *, timeout_s: float) -> None:
        """在工程隔离运行目录下创建新的 KernelManager、路径守卫与资源限额。"""
        kernel_id = f"kern-{uuid.uuid4().hex[:12]}"
        conn_file = self.runtime_dir / f"kernel-{kernel_id}.json"
        interrupt_file = (
            self.runtime_dir / f"interrupt-{kernel_id}.json"
            if sys.platform == "win32"
            else None
        )
        env = build_sanitized_kernel_env(
            self.runtime_dir,
            limits=self.policy.limits,
            sync_current_process=True,
        )
        env[WORKSPACE_BOUNDARY_ENV] = str(self.workspace)
        env[RUNTIME_BOUNDARY_ENV] = str(self.runtime_dir)
        if self.policy.limits.max_memory_mb is not None:
            env[LIMIT_MEMORY_MB_ENV] = str(self.policy.limits.max_memory_mb)
        if self.policy.limits.max_cpu_time_s is not None:
            env[LIMIT_CPU_TIME_S_ENV] = str(self.policy.limits.max_cpu_time_s)
        if interrupt_file is not None:
            env[INTERRUPT_FILE_ENV] = str(interrupt_file)

        kernel_argv = [
            sys.executable,
            "-m",
            "emberlab._kernel_launcher",
            "-f",
            "{connection_file}",
            "--HistoryManager.enabled=False",
            "--HistoryManager.hist_file=:memory:",
        ]
        km = KernelManager(
            connection_file=str(conn_file),
            kernel_spec_manager=_EmberLabKernelSpecManager(kernel_argv),
        )
        log_fp = open(self.runtime_dir / KERNEL_LOG_FILENAME, "ab")
        try:
            km.start_kernel(cwd=str(self.workspace), env=env, stdout=log_fp, stderr=log_fp)
            if os.name != "nt" and conn_file.exists():
                os.chmod(conn_file, 0o600)
            client = km.client()
            client.start_channels()
            _wait_client_ready(km, client, timeout_s)
        except Exception:
            _safe_cleanup_launch_failure(km, log_fp, conn_file)
            if interrupt_file is not None:
                _unlink_regular_file(interrupt_file)
            raise

        self._commit_launched_kernel(
            km,
            client,
            log_fp,
            conn_file,
            interrupt_file,
            None,
            kernel_id,
        )

    def _commit_launched_kernel(
        self,
        km: KernelManager,
        client: BlockingKernelClient,
        log_fp: BinaryIO,
        conn_file: Path,
        interrupt_file: Path | None,
        job_handle: Any,
        kernel_id: str,
    ) -> None:
        """登记新启动的持久化 Kernel 实例与元数据并写入生命周期审计记录。"""
        with self._state_lock:
            self._km = km
            self._client = client
            self._kernel_log_fp = log_fp
            self._connection_file = conn_file
            self._interrupt_file = interrupt_file
            self._kernel_job_handle = job_handle
            self._kernel_id = kernel_id
            self._kernel_pid = _extract_kernel_pid(km)
            self._kernel_generation += 1
            self._kernel_started_at = _utc_now_iso()
            self._kernel_state = "idle"
            self._execution_count = 0
            self._active_execution_id = None
            self._interrupt_exec_id = None
            gen = self._kernel_generation
            kpid = self._kernel_pid
            self._last_state_change = f"持久化 Kernel 已就绪（代次 {gen}，ID {kernel_id}）。"

        self.audit.record(
            "kernel_started",
            outcome="lifecycle",
            code="OK",
            target=kernel_id,
            summary=f"工程持久化 Kernel 启动就绪（代次 {gen}）。",
            details={"kernel_id": kernel_id, "kernel_generation": gen, "kernel_pid": kpid},
        )

    def _signal_kernel_interrupt(
        self,
        km: KernelManager,
        interrupt_file: Path | None,
    ) -> None:
        """跨平台触发内核中断：Windows 优先走进程内令牌通道，POSIX 沿用原生 SIGINT。"""
        if sys.platform == "win32":
            if _send_local_interrupt(interrupt_file):
                return
            _try_interrupt_km(km)
            return
        _try_interrupt_km(km)

    def _shutdown_current_kernel_unlocked(self) -> None:
        """关闭当前托管的 KernelManager 与客户端通道并清理旧连接、句柄与中断描述文件。"""
        with self._state_lock:
            km = self._km
            client = self._client
            log_fp = self._kernel_log_fp
            conn_file = self._connection_file
            interrupt_file = self._interrupt_file
            job_handle = self._kernel_job_handle
            self._km = None
            self._client = None
            self._kernel_log_fp = None
            self._connection_file = None
            self._interrupt_file = None
            self._kernel_job_handle = None

        if client is not None:
            with contextlib.suppress(Exception):
                client.stop_channels()
        if km is not None:
            with contextlib.suppress(Exception):
                km.shutdown_kernel(now=True)
        if log_fp is not None:
            with contextlib.suppress(OSError):
                log_fp.close()
        _close_windows_handle(job_handle)
        if conn_file is not None:
            _unlink_regular_file(conn_file)
        if interrupt_file is not None:
            _unlink_regular_file(interrupt_file)

    def _persist_state_unlocked(self) -> None:
        """将当前后端端点、内核元数据与私密凭据原子落盘。"""
        with self._state_lock:
            payload: dict[str, object] = {
                "schema_version": BACKEND_STATE_SCHEMA_VERSION,
                "backend_id": self.backend_id,
                "workspace": str(self.workspace),
                "project_name": self.project_name,
                "pid": self.pid,
                "host": self.host,
                "port": self.port,
                "token": self.token,
                "kernel_id": self._kernel_id,
                "kernel_pid": self._kernel_pid,
                "kernel_generation": self._kernel_generation,
                "connection_file": str(self._connection_file) if self._connection_file else "",
                "started_at": self.started_at,
                "kernel_started_at": self._kernel_started_at,
            }
        write_private_json_atomic(self.state_file, payload)

    def _mark_kernel_dead_if_needed(self) -> bool:
        """原子将 Kernel 状态标记为 dead，仅首次切换时返回 True。"""
        with self._state_lock:
            if self._kernel_state == "dead":
                return False
            self._kernel_state = "dead"
            return True

    def _refresh_kernel_liveness(self) -> KernelState:
        """检查底层 Kernel 进程是否存活并返回当前实时状态。"""
        with self._state_lock:
            km = self._km
            state = self._kernel_state
            kernel_id = self._kernel_id
        if state in ("restarting", "stopped"):
            return state
        if km is not None and km.is_alive():
            return state
        if self._mark_kernel_dead_if_needed():
            self.audit.record(
                "kernel_dead",
                outcome="error",
                code="KERNEL_DEAD",
                target=kernel_id,
                summary="检测到持久化 Kernel 进程已意外退出，可通过 restart 恢复。",
            )
        return "dead"

    def status_dict(self) -> dict[str, object]:
        """构建无凭据的后端、策略与 Kernel 实时状态字典。"""
        kstate = self._refresh_kernel_liveness()
        active_tasks = self.tasks.active_count()
        summary_map = {
            "idle": "工程后端与持久化 Kernel 正在运行（空闲，可立即连接执行）。",
            "busy": "工程后端正在运行，持久化 Kernel 正在执行前台计算。",
            "restarting": "工程后端正在重置持久化 Kernel。",
            "dead": "工程后端在线，但持久化 Kernel 已意外退出，可执行 emberlab restart 恢复。",
            "stopped": "工程后端正在停止。",
        }
        with self._state_lock:
            return {
                "workspace": str(self.workspace),
                "project_name": self.project_name,
                "backend_id": self.backend_id,
                "pid": self.pid,
                "kernel_id": self._kernel_id,
                "kernel_pid": self._kernel_pid,
                "kernel_generation": self._kernel_generation,
                "kernel_state": kstate,
                "execution_count": self._execution_count,
                "active_execution_id": self._active_execution_id,
                "active_task_count": active_tasks,
                "task_counts": self.tasks.summary_counts(),
                "policy_summary": self.policy.to_summary_dict(),
                "started_at": self.started_at,
                "kernel_started_at": self._kernel_started_at,
                "last_state_change": self._last_state_change,
                "summary": summary_map.get(kstate, "工程后端正在运行。"),
            }

    def _begin_execution(
        self,
        exec_id: str,
    ) -> tuple[KernelManager, BlockingKernelClient, str, int]:
        """校验 Kernel 存活并将状态切换为 busy，返回本次执行句柄。"""
        with self._state_lock:
            km = self._km
            client = self._client
            kernel_id = self._kernel_id
            kernel_gen = self._kernel_generation
            if self._stopping or km is None or client is None or not km.is_alive():
                raise RuntimeError("持久化 Kernel 当前不可用，请先检查状态或执行 restart。")
            self._kernel_state = "busy"
            self._active_execution_id = exec_id
            self._interrupt_exec_id = None
            return (km, client, kernel_id, kernel_gen)

    def _finish_execution(
        self,
        exec_id: str,
        kernel_gen: int,
        execution_count: int | None,
    ) -> None:
        """在执行结束后恢复 idle 状态并更新执行计数。"""
        with self._state_lock:
            same_kernel = self._kernel_generation == kernel_gen
            if same_kernel and self._kernel_state == "busy":
                self._kernel_state = "idle"
            if self._active_execution_id == exec_id:
                self._active_execution_id = None
            if execution_count is not None and same_kernel:
                self._execution_count = execution_count

    def _poll_once(self, client: BlockingKernelClient, collector: _ExecutionCollector) -> None:
        """短超时读取一轮 iopub 与 shell 消息。"""
        with contextlib.suppress(queue.Empty):
            collector.handle_iopub(client.get_iopub_msg(timeout=0.05))
        with contextlib.suppress(queue.Empty):
            collector.handle_shell(client.get_shell_msg(timeout=0.01))

    def _record_kernel_died(self, collector: _ExecutionCollector) -> None:
        """当 Kernel 在执行中意外退出时补充结构化错误。"""
        if collector.error is None:
            collector.error = {
                "ename": "KernelDiedError",
                "evalue": "持久化 Kernel 在执行期间意外退出。",
                "traceback": [],
            }

    def _poll_execution(
        self,
        client: BlockingKernelClient,
        km: KernelManager,
        collector: _ExecutionCollector,
        *,
        deadline: float,
    ) -> tuple[bool, bool]:
        """轮询收集 iopub 与 shell 响应，返回 (是否超时, 是否因重置/停机中止)。"""
        timed_out = False
        while not (collector.iopub_idle and collector.shell_done):
            if self._stopping or self._restart_requested:
                return (False, True)
            if time.monotonic() >= deadline and not timed_out:
                timed_out = True
                self._signal_kernel_interrupt(km, self._interrupt_file)
                deadline = time.monotonic() + 2.0
            if timed_out and time.monotonic() >= deadline:
                return (True, False)
            self._poll_once(client, collector)
            if not km.is_alive() and not (collector.iopub_idle and collector.shell_done):
                self._record_kernel_died(collector)
                return (timed_out, False)
        return (timed_out, False)

    def _finalize_execution_status(
        self,
        collector: _ExecutionCollector,
        exec_id: str,
        *,
        timed_out: bool,
        aborted_by_lifecycle: bool,
    ) -> tuple[str, str]:
        """依据采集结果与中断标记确定最终执行状态与中文摘要。"""
        if timed_out:
            return ("timeout", "前台计算执行超时，已发送中断请求。")
        if aborted_by_lifecycle:
            return ("interrupted", "前台计算因 Kernel 重置或后端停止而中止。")
        ename = str(collector.error.get("ename")) if collector.error else ""
        was_interrupted = ename == "KeyboardInterrupt" or self._interrupt_exec_id == exec_id
        if was_interrupted:
            return ("interrupted", "前台计算已中断，持久化 Kernel 与原交互变量保留。")
        if collector.error is not None or collector.shell_status != "ok":
            return ("error", f"代码执行抛出异常：{ename or 'Error'}。")
        return ("ok", "代码已在持久化 Kernel 中执行完成。")

    def _sanitize_error_obj(
        self,
        err: dict[str, object] | None,
        max_output_chars: int,
    ) -> tuple[dict[str, object] | None, bool]:
        """对执行异常与回溯内容执行凭据脱敏并再次强制输出字符上限。"""
        if err is None:
            return (None, False)
        secrets_tuple = (self.token,)
        evalue = redact_text(str(err.get("evalue") or ""), extra_secrets=secrets_tuple)
        truncated = len(evalue) > max_output_chars
        if truncated:
            evalue = evalue[:max_output_chars]
        tb_raw = err.get("traceback")
        tb_clean: list[str] = []
        remaining = max_output_chars
        for line in tb_raw if isinstance(tb_raw, list) else []:
            safe_line = redact_text(str(line), extra_secrets=secrets_tuple)
            if remaining <= 0:
                truncated = True
                break
            if len(safe_line) > remaining:
                tb_clean.append(safe_line[:remaining])
                truncated = True
                break
            tb_clean.append(safe_line)
            remaining -= len(safe_line)
        return (
            {
                "ename": str(err.get("ename") or "Exception"),
                "evalue": evalue,
                "traceback": tb_clean,
            },
            truncated,
        )

    def _validate_execute_limits(
        self,
        policy: ExecutionPolicy,
        *,
        code: str,
        timeout_s: float,
        is_script: bool,
    ) -> None:
        """校验代码体积与超时上限是否符合工程配额，越界写入脱敏审计并拒绝。"""
        max_bytes = policy.limits.max_script_bytes if is_script else policy.limits.max_code_bytes
        limit_key = "max_script_bytes" if is_script else "max_code_bytes"
        code_bytes = len(code.encode("utf-8"))
        if code_bytes > max_bytes:
            self.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code="RESOURCE_LIMIT_EXCEEDED",
                target=limit_key,
                summary=f"提交代码体积 {code_bytes} 字节超出上限 {max_bytes} 字节。",
                details={"limit_name": limit_key, "observed": code_bytes, "limit": max_bytes},
            )
            raise ResourceLimitError(
                f"提交代码体积 {code_bytes} 字节超出工程上限 {max_bytes} 字节。",
                code="RESOURCE_LIMIT_EXCEEDED",
            )
        if timeout_s > policy.limits.max_execute_timeout_s:
            self.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code="RESOURCE_LIMIT_EXCEEDED",
                target="max_execute_timeout_s",
                summary=(
                    f"请求超时 {timeout_s:.2f}s 超出工程上限 "
                    f"{policy.limits.max_execute_timeout_s:.2f}s。"
                ),
                details={
                    "limit_name": "max_execute_timeout_s",
                    "observed": timeout_s,
                    "limit": policy.limits.max_execute_timeout_s,
                },
            )
            raise ResourceLimitError(
                f"请求超时 {timeout_s:.2f}s 超出工程允许上限 "
                f"{policy.limits.max_execute_timeout_s:.2f}s。",
                code="RESOURCE_LIMIT_EXCEEDED",
            )

    def _write_execution_artifact(
        self,
        policy: ExecutionPolicy,
        artifact_file: Path,
        result_payload: dict[str, object],
    ) -> str:
        """将脱敏执行结果写入已校验的工程 runs_dir 产物文件并检查体积上限。"""
        encoded = (json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(encoded) > policy.limits.max_artifact_bytes:
            self.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code="RESOURCE_LIMIT_EXCEEDED",
                target=redact_external_path(artifact_file, self.workspace),
                summary="执行产物大小超出工程上限，已拒绝写入。",
                details={
                    "limit_name": "max_artifact_bytes",
                    "observed": len(encoded),
                    "limit": policy.limits.max_artifact_bytes,
                },
            )
            raise ResourceLimitError(
                f"执行产物大小 {len(encoded)} 字节超出上限 "
                f"{policy.limits.max_artifact_bytes} 字节。",
                code="RESOURCE_LIMIT_EXCEEDED",
            )
        artifact_file.parent.mkdir(parents=True, exist_ok=True)
        artifact_file.write_bytes(encoded)
        return Path(os.path.relpath(str(artifact_file), str(self.workspace))).as_posix()

    def _execute_locked(
        self,
        policy: ExecutionPolicy,
        code: str,
        exec_id: str,
        timeout_s: float,
        start_ts: float,
        *,
        script_rel: str | None = None,
        artifact_file: Path | None = None,
    ) -> dict[str, object]:
        """在持有执行锁的情况下向 Kernel 发送代码、脱敏输出并按需落盘受控产物。"""
        km, client, kernel_id, kernel_gen = self._begin_execution(exec_id)
        collector: _ExecutionCollector | None = None
        try:
            _drain_channel(client.get_iopub_msg)
            _drain_channel(client.get_shell_msg)
            msg_id = client.execute(code, store_history=True, allow_stdin=False)
            collector = _ExecutionCollector(
                msg_id,
                max_output_chars=policy.limits.max_output_chars,
            )
            timed_out, aborted = self._poll_execution(
                client,
                km,
                collector,
                deadline=time.monotonic() + timeout_s,
            )
        finally:
            ec = collector.execution_count if collector is not None else None
            self._finish_execution(exec_id, kernel_gen, ec)

        status, summary = self._finalize_execution_status(
            collector,
            exec_id,
            timed_out=timed_out,
            aborted_by_lifecycle=aborted,
        )
        secrets_tuple = (self.token,)
        max_chars = policy.limits.max_output_chars
        sanitized_result: str | None = None
        cut_result = False
        if collector.result_text is not None:
            sanitized_result = redact_text(collector.result_text, extra_secrets=secrets_tuple)
            if len(sanitized_result) > max_chars:
                sanitized_result = sanitized_result[:max_chars]
                cut_result = True
        sanitized_err, cut_err = self._sanitize_error_obj(collector.error, max_chars)
        result_payload: dict[str, object] = {
            "execution_id": exec_id,
            "status": status,
            "execution_count": collector.execution_count,
            "stdout": redact_text("".join(collector.stdout_chunks), extra_secrets=secrets_tuple),
            "stderr": redact_text("".join(collector.stderr_chunks), extra_secrets=secrets_tuple),
            "result_text": sanitized_result,
            "error": sanitized_err,
            "kernel_id": kernel_id,
            "kernel_generation": kernel_gen,
            "duration_ms": round((time.monotonic() - start_ts) * 1000.0, 2),
            "truncated": collector.truncated or cut_result or cut_err,
            "script_path": script_rel,
            "artifact_path": None,
            "summary": summary,
        }
        if artifact_file is not None:
            result_payload["artifact_path"] = self._write_execution_artifact(
                policy,
                artifact_file,
                result_payload,
            )

        self._record_execution_audit(
            exec_id=exec_id,
            status=status,
            summary=summary,
            script_rel=script_rel,
            kernel_gen=kernel_gen,
            artifact_path=result_payload["artifact_path"],
            error_obj=sanitized_err,
        )
        return result_payload

    def _record_execution_audit(
        self,
        *,
        exec_id: str,
        status: str,
        summary: str,
        script_rel: str | None,
        kernel_gen: int,
        artifact_path: object,
        error_obj: dict[str, object] | None,
    ) -> None:
        """记录执行审计事件；运行期守卫拦截时额外写入明确的 rejected 安全审计条目。"""
        is_guard_deny = (
            error_obj is not None
            and error_obj.get("ename") == "PermissionError"
            and any(k in str(error_obj.get("evalue") or "") for k in ("越界", "禁止"))
        )
        if is_guard_deny:
            self.audit.record(
                "runtime_guard_rejected",
                outcome="rejected",
                code="RUNTIME_GUARD_REJECTED",
                target=script_rel or "<snippet>",
                summary=str(error_obj.get("evalue") or summary),
                details={"execution_id": exec_id, "kernel_generation": kernel_gen},
            )
            return
        event_name = "script_executed" if script_rel else "kernel_executed"
        self.audit.record(
            event_name,
            outcome="allowed" if status == "ok" else "error",
            code=status.upper(),
            target=script_rel or "<snippet>",
            summary=summary,
            details={
                "execution_id": exec_id,
                "kernel_generation": kernel_gen,
                "artifact_path": artifact_path,
            },
        )

    def _validate_optional_artifact(
        self,
        policy: ExecutionPolicy,
        raw_artifact: object,
    ) -> Path | None:
        """校验可选产物路径，越界时写入脱敏审计并抛出异常。"""
        if raw_artifact is None or raw_artifact == "":
            return None
        if not isinstance(raw_artifact, str):
            raise ValueError("artifact_path 必须为字符串。")
        try:
            return validate_artifact_path(policy, raw_artifact)
        except BoundaryViolationError as exc:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code=exc.code,
                target=redact_external_path(raw_artifact, self.workspace),
                summary=str(exc),
                details=exc.details,
            )
            raise

    def _run_silent_helper(
        self,
        client: BlockingKernelClient,
        km: KernelManager,
        code: str,
        *,
        timeout_s: float = 3.0,
    ) -> None:
        """在 Kernel 内静默执行上下文注入或恢复代码，不污染执行历史计数。"""
        _drain_channel(client.get_iopub_msg)
        _drain_channel(client.get_shell_msg)
        msg_id = client.execute(code, silent=True, store_history=False, allow_stdin=False)
        collector = _ExecutionCollector(msg_id)
        deadline = time.monotonic() + timeout_s
        while not collector.shell_done:
            if time.monotonic() >= deadline or not km.is_alive():
                return
            self._poll_once(client, collector)

    def _build_context_setup_code(self, prepared: PreparedRun) -> str:
        """构造在持久化 Kernel 内注入 emberlab_ctx 的安全序列化代码。"""
        input_path = (
            str(prepared.run_dir / prepared.input_info.recording_file)
            if prepared.input_info.present and prepared.input_info.recording_file
            else None
        )
        parquet_path = (
            str(prepared.run_dir / prepared.input_info.parquet_file)
            if prepared.input_info.present and prepared.input_info.parquet_file
            else None
        )
        payload = {
            "run_id": prepared.run_id,
            "workspace": str(prepared.workspace),
            "run_dir": str(prepared.run_dir),
            "figures_dir": str(prepared.run_dir / "figures"),
            "config": dict(prepared.config_info.user_config),
            "selection": dict(prepared.input_info.selection),
            "input_path": input_path,
            "parquet_path": parquet_path,
            "script_path": str(prepared.script_abs_path) if prepared.script_abs_path else None,
        }
        payload_json = json.dumps(payload, ensure_ascii=False)
        return (
            "import json as _el_json\n"
            "from emberlab import _run_runtime as _el_rt\n"
            f"_el_rt.prepare_run_context(globals(), **_el_json.loads({payload_json!r}))\n"
            "del _el_json, _el_rt\n"
        )

    def _build_exec_result_dict(
        self,
        *,
        policy: ExecutionPolicy,
        exec_id: str,
        kernel_id: str,
        kernel_gen: int,
        start_ts: float,
        collector: _ExecutionCollector | None,
        timed_out: bool,
        aborted: bool,
        setup_exc: Exception | None,
    ) -> dict[str, object]:
        """将执行采集结果或启动期异常脱敏截断并汇总为统一的终态落盘字典。"""
        duration_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        secrets_tuple = (self.token,)
        max_chars = policy.limits.max_output_chars
        if collector is None:
            ename = type(setup_exc).__name__ if setup_exc else "KernelExecutionError"
            raw_evalue = str(setup_exc) if setup_exc else "执行前上下文准备失败。"
            evalue = redact_text(raw_evalue, extra_secrets=secrets_tuple)[:max_chars]
            return {
                "execution_id": exec_id,
                "status": "error",
                "execution_count": None,
                "stdout": "",
                "stderr": "",
                "result_text": None,
                "error": {"ename": ename, "evalue": evalue, "traceback": []},
                "kernel_id": kernel_id,
                "kernel_generation": kernel_gen,
                "duration_ms": duration_ms,
                "truncated": len(raw_evalue) > max_chars,
                "summary": f"运行准备或发送阶段失败：{ename}。",
            }
        status, summary = self._finalize_execution_status(
            collector,
            exec_id,
            timed_out=timed_out,
            aborted_by_lifecycle=aborted,
        )
        sanitized_result: str | None = None
        cut_result = False
        if collector.result_text is not None:
            sanitized_result = redact_text(collector.result_text, extra_secrets=secrets_tuple)
            cut_result = len(sanitized_result) > max_chars
            sanitized_result = sanitized_result[:max_chars]
        sanitized_err, cut_err = self._sanitize_error_obj(collector.error, max_chars)
        return {
            "execution_id": exec_id,
            "status": status,
            "execution_count": collector.execution_count,
            "stdout": redact_text("".join(collector.stdout_chunks), extra_secrets=secrets_tuple),
            "stderr": redact_text("".join(collector.stderr_chunks), extra_secrets=secrets_tuple),
            "result_text": sanitized_result,
            "error": sanitized_err,
            "kernel_id": kernel_id,
            "kernel_generation": kernel_gen,
            "duration_ms": duration_ms,
            "truncated": collector.truncated or cut_result or cut_err,
            "summary": summary,
        }

    def _restore_run_context_safe(
        self,
        client: BlockingKernelClient,
        km: KernelManager,
    ) -> None:
        """在 Kernel 存活且未停止时静默恢复 __file__ 状态。"""
        if not km.is_alive() or self._stopping or self._restart_requested:
            return
        teardown = (
            "from emberlab import _run_runtime as _el_rt\n"
            "_el_rt.restore_run_context(globals())\n"
            "del _el_rt\n"
        )
        self._run_silent_helper(client, km, teardown, timeout_s=2.0)

    def _submit_run_locked(
        self,
        policy: ExecutionPolicy,
        submission: ValidatedSubmission,
        exec_id: str,
        timeout_s: float,
        start_ts: float,
    ) -> dict[str, object]:
        """在持有执行锁下先固化运行快照，再执行代码并确保异常后恢复 idle 与终态落盘。"""
        km, client, kernel_id, kernel_gen = self._begin_execution(exec_id)
        prepared: PreparedRun | None = None
        collector: _ExecutionCollector | None = None
        timed_out = False
        aborted = False
        setup_exc: Exception | None = None
        try:
            prepared = prepare_solidified_run(
                submission,
                backend_id=self.backend_id,
                kernel_id=kernel_id,
                kernel_generation=kernel_gen,
            )
            self._run_silent_helper(client, km, self._build_context_setup_code(prepared))
            _drain_channel(client.get_iopub_msg)
            _drain_channel(client.get_shell_msg)
            msg_id = client.execute(prepared.code_text, store_history=True, allow_stdin=False)
            collector = _ExecutionCollector(
                msg_id,
                max_output_chars=policy.limits.max_output_chars,
            )
            timed_out, aborted = self._poll_execution(
                client,
                km,
                collector,
                deadline=time.monotonic() + timeout_s,
            )
        except RunPreparationFailedError as prep_err:
            return prep_err.solidified_result.to_dict()
        except Exception as exc:
            if prepared is None:
                raise
            setup_exc = exc
        finally:
            if prepared is not None:
                self._restore_run_context_safe(client, km)
            ec = collector.execution_count if collector is not None else None
            self._finish_execution(exec_id, kernel_gen, ec)

        exec_dict = self._build_exec_result_dict(
            policy=policy,
            exec_id=exec_id,
            kernel_id=kernel_id,
            kernel_gen=kernel_gen,
            start_ts=start_ts,
            collector=collector,
            timed_out=timed_out,
            aborted=aborted,
            setup_exc=setup_exc,
        )
        solidified = finalize_solidified_run(prepared, exec_dict)
        raw_err = exec_dict.get("error")
        self._record_execution_audit(
            exec_id=exec_id,
            status=str(exec_dict["status"]),
            summary=str(exec_dict["summary"]),
            script_rel=submission.source_rel_path,
            kernel_gen=kernel_gen,
            artifact_path=solidified.run_dir,
            error_obj=raw_err if isinstance(raw_err, dict) else None,
        )
        return solidified.to_dict()

    def submit_run(self, body: dict[str, Any]) -> dict[str, object]:
        """校验提交与工程资源边界、按总期限排队并在持久化 Kernel 中固化执行。"""
        mode = body.get("mode")
        if mode not in ("snippet", "script"):
            raise ValueError("mode 必须为 'snippet' 或 'script'。")
        policy = self._refresh_policy()
        raw_timeout = body.get("timeout_s")
        timeout_s = (
            min(DEFAULT_EXECUTE_TIMEOUT_S, policy.limits.max_execute_timeout_s)
            if raw_timeout is None
            else _parse_positive_timeout(raw_timeout, DEFAULT_EXECUTE_TIMEOUT_S)
        )

        submission = validate_submission(
            self.workspace,
            mode=mode,
            code=body.get("code"),
            script_path=body.get("script_path"),
            experiment_name=body.get("experiment_name"),
            input_path=body.get("input_path"),
            config=body.get("config"),
            selection=body.get("selection"),
        )
        self._validate_execute_limits(
            policy,
            code=submission.code_text,
            timeout_s=timeout_s,
            is_script=(mode == "script"),
        )

        start_ts = time.monotonic()
        deadline = start_ts + timeout_s
        exec_id = f"exec-{uuid.uuid4().hex[:12]}"
        if not self._execute_lock.acquire(timeout=timeout_s):
            raise KernelBusyTimeoutError(
                f"持久化 Kernel 正忙于其他前台计算，排队等待超过 {timeout_s:.2f}s，"
                "已取消本次提交且未创建运行快照。"
            )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KernelBusyTimeoutError(
                    f"持久化 Kernel 排队耗尽请求期限（{timeout_s:.2f}s），"
                    "已取消本次提交且未创建运行快照。"
                )
            return self._submit_run_locked(policy, submission, exec_id, remaining, start_ts)
        finally:
            self._execute_lock.release()

    def _build_replay_worker_payload(self, prepared: PreparedRun) -> dict[str, object]:
        """构造传递给独立离线重放子进程的输入与运行上下文载荷。"""
        input_path = (
            str(prepared.run_dir / prepared.input_info.recording_file)
            if prepared.input_info.present and prepared.input_info.recording_file
            else None
        )
        parquet_path = (
            str(prepared.run_dir / prepared.input_info.parquet_file)
            if prepared.input_info.present and prepared.input_info.parquet_file
            else None
        )
        snap_path = str(prepared.run_dir / prepared.code_info.snapshot_file)
        return {
            "code_text": prepared.code_text,
            "filename": snap_path,
            "ctx_payload": {
                "run_id": prepared.run_id,
                "workspace": str(prepared.workspace),
                "run_dir": str(prepared.run_dir),
                "figures_dir": str(prepared.run_dir / "figures"),
                "config": dict(prepared.config_info.user_config),
                "selection": dict(prepared.input_info.selection),
                "input_path": input_path,
                "parquet_path": parquet_path,
                "script_path": snap_path,
                "parent_run_id": prepared.parent_run_id,
                "snapshot_dir": str(prepared.run_dir / "snapshot"),
            },
        }

    def _spawn_replay_worker(
        self,
        policy: ExecutionPolicy,
        payload_file: Path,
        result_file: Path,
        guard_log_file: Path,
        stdout_fp: BinaryIO,
        stderr_fp: BinaryIO,
    ) -> tuple[subprocess.Popen[bytes], Any]:
        """启动与前台持久化 Kernel 完全隔离的独立离线重放 Python 子进程。"""
        cmd = [
            sys.executable,
            "-m",
            "emberlab._replay_worker",
            "--workspace",
            str(self.workspace),
            "--runtime-dir",
            str(self.runtime_dir),
            "--payload-file",
            str(payload_file),
            "--result-file",
            str(result_file),
            "--guard-log-file",
            str(guard_log_file),
            "--parent-pid",
            str(os.getpid()),
            "--max-output-chars",
            str(policy.limits.max_output_chars),
            "--max-memory-mb",
            str(policy.limits.max_memory_mb or 0),
            "--max-cpu-time-s",
            str(policy.limits.max_cpu_time_s or 0),
        ]
        env = build_sanitized_kernel_env(self.runtime_dir, limits=policy.limits)
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.workspace),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": stdout_fp,
            "stderr": stderr_fp,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(cmd, **popen_kwargs)
        job_handle = create_windows_kill_on_close_job(proc.pid) if os.name == "nt" else None
        return (proc, job_handle)

    def _wait_replay_worker(
        self,
        proc: subprocess.Popen[bytes],
        deadline: float,
    ) -> tuple[bool, bool]:
        """等待独立离线重放子进程结束，超时或收到停机/中断请求时安全终止子进程。"""
        timed_out = False
        interrupted = False
        while proc.poll() is None:
            if self._stopping or self._replay_interrupted:
                interrupted = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.02)
        if not timed_out and (self._stopping or self._replay_interrupted):
            interrupted = True
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
        return (timed_out, interrupted)

    def _read_bounded_worker_stream(self, path: Path, max_chars: int) -> tuple[str, bool]:
        """读取并清理独立重放子进程输出流文件，同时执行凭据脱敏与字符上限截断。"""
        if not path.is_file() or path.is_symlink():
            return ("", False)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        finally:
            _unlink_regular_file(path)
        sanitized = redact_text(raw, extra_secrets=(self.token,))
        if len(sanitized) > max_chars:
            return (sanitized[:max_chars], True)
        return (sanitized, False)

    def _read_guard_log_attempts(self, path: Path) -> list[dict[str, str]]:
        """读取并清理 .runtime 内受保护的离线重放拦截日志 JSONL。"""
        if not path.is_file() or path.is_symlink():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        finally:
            _unlink_regular_file(path)
        items: list[dict[str, str]] = []
        for line in lines:
            parsed = self._parse_guard_log_line(line)
            if parsed is not None:
                items.append(parsed)
        return items

    def _parse_guard_log_line(self, line: str) -> dict[str, str] | None:
        """解析单条拦截日志 JSONL 并执行凭据脱敏。"""
        if not line.strip():
            return None
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None
        return {
            "operation": str(raw.get("operation") or ""),
            "target": redact_text(str(raw.get("target") or ""), extra_secrets=(self.token,)),
        }

    def _merge_blocked_attempts(
        self,
        worker_attempts: object,
        sink_attempts: list[dict[str, str]],
    ) -> tuple[dict[str, str], ...]:
        """合并子进程返回与受保护日志通道记录的拦截尝试，去重保序。"""
        merged: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        raw_list = worker_attempts if isinstance(worker_attempts, list) else []
        for item in (*sink_attempts, *raw_list):
            if not isinstance(item, dict):
                continue
            op = str(item.get("operation") or "")
            tgt = redact_text(str(item.get("target") or ""), extra_secrets=(self.token,))
            key = (op, tgt)
            if key not in seen:
                seen.add(key)
                merged.append({"operation": op, "target": tgt})
        return tuple(merged)

    def _build_worker_exec_dict(
        self,
        *,
        policy: ExecutionPolicy,
        exec_id: str,
        start_ts: float,
        worker_data: dict[str, Any] | None,
        sink_attempts: list[dict[str, str]],
        stdout_text: str,
        stderr_text: str,
        cut_stream: bool,
        timed_out: bool,
        interrupted: bool,
    ) -> tuple[dict[str, object], tuple[dict[str, str], ...]]:
        """将独立重放子进程结果、输出流与受保护拦截日志组装为统一终态落盘字典。"""
        duration_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        data = worker_data or {}
        attempts = self._merge_blocked_attempts(data.get("blocked_attempts"), sink_attempts)
        if timed_out:
            return (
                {
                    "execution_id": exec_id,
                    "status": "timeout",
                    "execution_count": None,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    "result_text": None,
                    "error": {
                        "ename": "TimeoutError",
                        "evalue": "独立离线重放子进程执行超时，已终止。",
                        "traceback": [],
                    },
                    "kernel_id": "isolated-replay-worker",
                    "kernel_generation": 0,
                    "duration_ms": duration_ms,
                    "truncated": cut_stream,
                    "summary": "离线重放子进程执行超时。",
                },
                attempts,
            )
        if interrupted:
            return (
                {
                    "execution_id": exec_id,
                    "status": "interrupted",
                    "execution_count": None,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    "result_text": None,
                    "error": {
                        "ename": "KeyboardInterrupt",
                        "evalue": "离线重放子进程收到中断或停机请求。",
                        "traceback": [],
                    },
                    "kernel_id": "isolated-replay-worker",
                    "kernel_generation": 0,
                    "duration_ms": duration_ms,
                    "truncated": cut_stream,
                    "summary": "离线重放子进程已被中断。",
                },
                attempts,
            )

        status = str(data.get("status") or "error")
        err_obj = data.get("error") if isinstance(data.get("error"), dict) else None
        if worker_data is None and err_obj is None:
            err_obj = {
                "ename": "ReplayWorkerError",
                "evalue": "独立离线重放子进程异常退出且未写出结果文件。",
                "traceback": [],
            }
        sanitized_err, cut_err = self._sanitize_error_obj(err_obj, policy.limits.max_output_chars)
        raw_res = data.get("result_text")
        res_text = (
            redact_text(str(raw_res), extra_secrets=(self.token,))[: policy.limits.max_output_chars]
            if raw_res is not None
            else None
        )
        exec_dict: dict[str, object] = {
            "execution_id": exec_id,
            "status": status,
            "execution_count": None,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "result_text": res_text,
            "error": sanitized_err,
            "kernel_id": "isolated-replay-worker",
            "kernel_generation": 0,
            "duration_ms": float(data.get("duration_ms") or duration_ms),
            "truncated": cut_stream or cut_err or bool(data.get("truncated", False)),
            "summary": f"独立离线重放子进程执行结束（状态：{status}）。",
        }
        return (exec_dict, attempts)

    def _set_active_replay_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        """登记或清理当前活跃的独立离线重放子进程句柄。"""
        with self._state_lock:
            self._active_replay_proc = proc
            self._replay_interrupted = False

    def _run_replay_worker_process(
        self,
        policy: ExecutionPolicy,
        payload_file: Path,
        result_file: Path,
        guard_log_file: Path,
        stdout_file: Path,
        stderr_file: Path,
        timeout_s: float,
    ) -> tuple[bool, bool]:
        """在独立子进程中执行重放并等待其完成、超时或被中断。"""
        job_handle: Any = None
        try:
            with open(stdout_file, "wb") as out_fp, open(stderr_file, "wb") as err_fp:
                proc, job_handle = self._spawn_replay_worker(
                    policy,
                    payload_file,
                    result_file,
                    guard_log_file,
                    out_fp,
                    err_fp,
                )
                self._set_active_replay_proc(proc)
                return self._wait_replay_worker(proc, deadline=time.monotonic() + timeout_s)
        finally:
            self._set_active_replay_proc(None)
            _close_windows_handle(job_handle)
            _unlink_regular_file(payload_file)

    def _replay_run_isolated(
        self,
        policy: ExecutionPolicy,
        parent: Any,
        materials: Any,
        tolerance: ReplayToleranceConfig,
        experiment_name: str | None,
        exec_id: str,
        timeout_s: float,
        start_ts: float,
    ) -> dict[str, object]:
        """在独立隔离 Python 子进程中执行固化快照，绝不共享前台 Kernel 状态。"""
        prepared = prepare_replay_run(
            policy,
            parent,
            backend_id=self.backend_id,
            kernel_id="isolated-replay-worker",
            kernel_generation=0,
            experiment_name=experiment_name,
        )
        payload_file = prepared.run_dir / REPLAY_WORKER_PAYLOAD_FILENAME
        result_file = prepared.run_dir / REPLAY_WORKER_RESULT_FILENAME
        guard_log_file = self.runtime_dir / f"replay-guard-{exec_id}.jsonl"
        stdout_file = prepared.run_dir / REPLAY_WORKER_STDOUT_FILENAME
        stderr_file = prepared.run_dir / REPLAY_WORKER_STDERR_FILENAME
        payload_file.write_text(
            json.dumps(self._build_replay_worker_payload(prepared), ensure_ascii=False),
            encoding="utf-8",
        )
        timed_out, interrupted = self._run_replay_worker_process(
            policy,
            payload_file,
            result_file,
            guard_log_file,
            stdout_file,
            stderr_file,
            timeout_s,
        )

        worker_data = _read_optional_json_dict(result_file)
        _unlink_regular_file(result_file)
        sink_attempts = self._read_guard_log_attempts(guard_log_file)
        stdout_text, cut_out = self._read_bounded_worker_stream(
            stdout_file,
            policy.limits.max_output_chars,
        )
        stderr_text, cut_err = self._read_bounded_worker_stream(
            stderr_file,
            policy.limits.max_output_chars,
        )
        exec_dict, blocked_attempts = self._build_worker_exec_dict(
            policy=policy,
            exec_id=exec_id,
            start_ts=start_ts,
            worker_data=worker_data,
            sink_attempts=sink_attempts,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            cut_stream=cut_out or cut_err,
            timed_out=timed_out,
            interrupted=interrupted,
        )
        replay_res = finalize_executed_replay(
            prepared,
            parent,
            materials,
            exec_dict,
            tolerance=tolerance,
            blocked_attempts=blocked_attempts,
        )
        return self._audit_and_return_replay(parent, replay_res, blocked_attempts)

    def _audit_and_return_replay(
        self,
        parent: Any,
        replay_res: Any,
        blocked_attempts: tuple[dict[str, str], ...],
    ) -> dict[str, object]:
        """写入脱敏的离线重放审计日志并返回序列化结果。"""
        audit_code = (
            "OFFLINE_REPLAY_HARDWARE_BLOCKED"
            if blocked_attempts
            else replay_res.verdict.upper()
        )
        self.audit.record(
            "replay_run",
            outcome="rejected" if blocked_attempts else "allowed",
            code=audit_code,
            target=parent.run_id,
            summary=replay_res.summary,
            details={
                "parent_run_id": parent.run_id,
                "replay_run_id": replay_res.replay_run_id,
                "verdict": replay_res.verdict,
                "within_tolerance": replay_res.within_tolerance,
                "blocked_hardware_attempts": len(blocked_attempts),
            },
        )
        return replay_res.to_dict()

    def replay_run(self, body: dict[str, Any]) -> dict[str, object]:
        """校验工程权限与父运行持久副本完整性后，在独立子进程执行离线重放并生成差异报告。"""
        parent_run_id = body.get("parent_run_id")
        if not isinstance(parent_run_id, str) or not parent_run_id.strip():
            raise ValueError("parent_run_id 必须为非空字符串。")
        policy = self._refresh_policy()
        tolerance = ReplayToleranceConfig.from_mapping(body.get("tolerance"))
        require_input = bool(body.get("require_input", False))
        require_integrity = bool(body.get("require_integrity_manifest", False))
        reexecute_incomplete = bool(body.get("reexecute_incomplete", False))
        raw_name = body.get("experiment_name")
        experiment_name = str(raw_name) if isinstance(raw_name, str) and raw_name.strip() else None

        raw_timeout = body.get("timeout_s")
        timeout_s = (
            min(DEFAULT_EXECUTE_TIMEOUT_S, policy.limits.max_execute_timeout_s)
            if raw_timeout is None
            else _parse_positive_timeout(raw_timeout, DEFAULT_EXECUTE_TIMEOUT_S)
        )

        parent, materials = _inspect_parent_run(
            policy,
            parent_run_id,
            require_input=require_input,
            require_integrity_manifest=require_integrity,
        )
        if not materials.intact:
            return solidify_non_executing_replay(
                policy,
                parent,
                materials,
                verdict="tampered",
                tolerance=tolerance,
                experiment_name=experiment_name,
            ).to_dict()
        if not materials.complete:
            return solidify_non_executing_replay(
                policy,
                parent,
                materials,
                verdict="missing_materials",
                tolerance=tolerance,
                experiment_name=experiment_name,
            ).to_dict()
        if parent.status in ("interrupted", "timeout", "running") and not reexecute_incomplete:
            return solidify_non_executing_replay(
                policy,
                parent,
                materials,
                verdict="incomplete_parent_preserved",
                tolerance=tolerance,
                experiment_name=experiment_name,
            ).to_dict()

        code_text = parent.read_code_snapshot()
        self._validate_execute_limits(
            policy,
            code=code_text,
            timeout_s=timeout_s,
            is_script=(parent.mode == "script"),
        )
        start_ts = time.monotonic()
        deadline = start_ts + timeout_s
        exec_id = f"exec-{uuid.uuid4().hex[:12]}"
        if not self._replay_lock.acquire(timeout=timeout_s):
            raise KernelBusyTimeoutError(
                f"当前工程正有其他离线重放执行，排队等待超过 {timeout_s:.2f}s，"
                "已取消本次重放且未创建新运行。"
            )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KernelBusyTimeoutError(
                    f"离线重放排队耗尽请求期限（{timeout_s:.2f}s），"
                    "已取消本次重放且未创建新运行。"
                )
            return self._replay_run_isolated(
                policy,
                parent,
                materials,
                tolerance,
                experiment_name,
                exec_id,
                remaining,
                start_ts,
            )
        finally:
            self._replay_lock.release()

    def list_runs_payload(self) -> dict[str, object]:
        """只读返回当前工程全部固化运行摘要列表。"""
        return {"runs": [item.to_dict() for item in list_runs(self.workspace)]}

    def get_run_payload(self, run_id: str) -> dict[str, object]:
        """只读返回当前工程指定 run_id 的完整固化运行记录。"""
        return get_run_record(self.workspace, run_id).to_dict()

    def execute(
        self,
        code: str,
        *,
        timeout_s: float | None = None,
        artifact_path: str | None = None,
        script_rel: str | None = None,
        is_script: bool = False,
    ) -> dict[str, object]:
        """在持久化 Kernel 中校验配额与产物边界并按总期限排队执行代码。"""
        policy = self._refresh_policy()
        effective_timeout = (
            min(DEFAULT_EXECUTE_TIMEOUT_S, policy.limits.max_execute_timeout_s)
            if timeout_s is None
            else timeout_s
        )
        self._validate_execute_limits(
            policy,
            code=code,
            timeout_s=effective_timeout,
            is_script=is_script,
        )
        artifact_file = self._validate_optional_artifact(policy, artifact_path)

        start_ts = time.monotonic()
        deadline = start_ts + effective_timeout
        exec_id = f"exec-{uuid.uuid4().hex[:12]}"
        if not self._execute_lock.acquire(timeout=effective_timeout):
            self.audit.record(
                "kernel_busy_rejected",
                outcome="rejected",
                code="KERNEL_BUSY",
                target=script_rel or "<snippet>",
                summary=f"前台计算排队等待超过 {effective_timeout:.2f}s，已拒收。",
            )
            raise KernelBusyTimeoutError(
                f"持久化 Kernel 正忙于其他前台计算，排队等待超过 {effective_timeout:.2f}s，"
                "已取消本次请求且未执行代码。"
            )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KernelBusyTimeoutError(
                    f"持久化 Kernel 排队耗尽请求期限（{effective_timeout:.2f}s），"
                    "已取消本次请求且未执行代码。"
                )
            return self._execute_locked(
                policy,
                code,
                exec_id,
                remaining,
                start_ts,
                script_rel=script_rel,
                artifact_file=artifact_file,
            )
        finally:
            self._execute_lock.release()

    def execute_script(
        self,
        script_path: str,
        *,
        timeout_s: float | None = None,
        artifact_path: str | None = None,
    ) -> dict[str, object]:
        """校验脚本归属与工程边界后，在持久化 Kernel 中以对应 __file__ 执行脚本。"""
        policy = self._refresh_policy()
        try:
            resolved_script = validate_script_path(policy, script_path)
        except (BoundaryViolationError, ResourceLimitError) as exc:
            event_type = (
                "resource_limit_rejected"
                if isinstance(exc, ResourceLimitError)
                else "boundary_rejected"
            )
            self.audit.record(
                event_type,
                outcome="rejected",
                code=exc.code,
                target=redact_external_path(script_path, self.workspace),
                summary=str(exc),
                details=exc.details,
            )
            raise

        try:
            source = resolved_script.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise BoundaryViolationError(
                f"脚本无法以 UTF-8 读取：{redact_external_path(resolved_script, self.workspace)}",
                code="SCRIPT_INVALID_TARGET",
            ) from exc

        script_rel = Path(os.path.relpath(str(resolved_script), str(self.workspace))).as_posix()
        wrapped = (
            f"__file__ = {str(resolved_script)!r}\n"
            f"exec(compile({source!r}, {str(resolved_script)!r}, 'exec'), globals())\n"
        )
        return self.execute(
            wrapped,
            timeout_s=timeout_s,
            artifact_path=artifact_path,
            script_rel=script_rel,
            is_script=True,
        )

    def _validate_stream_positive_int(self, value: object, label: str) -> int:
        """校验非布尔正整数任务参数。"""
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{label} 必须为正整数。")
        return value

    def _validate_stream_optional_float(
        self,
        value: object,
        label: str,
        *,
        allow_zero: bool = False,
        allow_negative: bool = False,
    ) -> float | None:
        """校验可选有限浮点任务参数。"""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{label} 必须为有限数值。")
        numeric = float(value)
        if not math.isfinite(numeric):
            raise ValueError(f"{label} 必须为有限数值。")
        if not allow_negative and (
            (allow_zero and numeric < 0.0) or (not allow_zero and numeric <= 0.0)
        ):
            raise ValueError(f"{label} 数值超出合法范围。")
        return numeric

    def _validate_stream_code_source(
        self,
        policy: ExecutionPolicy,
        body: Mapping[str, Any],
    ) -> tuple[bytes, str | None]:
        """校验 T16 任务的代码来源（受控脚本或片段），越界时写入审计并拒绝。"""
        code = body.get("code")
        script_path = body.get("script_path")
        if bool(code is not None) == bool(script_path is not None):
            raise ValueError("必须且仅能指定 code 或 script_path 其中之一。")
        if script_path is not None:
            if not isinstance(script_path, str) or not script_path.strip():
                raise ValueError("script_path 必须为非空字符串。")
            try:
                resolved = validate_script_path(policy, script_path)
            except (BoundaryViolationError, ResourceLimitError) as exc:
                ev_type = (
                    "boundary_rejected"
                    if isinstance(exc, BoundaryViolationError)
                    else "resource_limit_rejected"
                )
                self.audit.record(
                    ev_type,
                    outcome="rejected",
                    code=exc.code,
                    target=redact_external_path(script_path, self.workspace),
                    summary=str(exc),
                    details=exc.details,
                )
                raise
            raw_bytes = resolved.read_bytes()
            raw_bytes.decode("utf-8")
            rel = Path(os.path.relpath(str(resolved), str(self.workspace))).as_posix()
            return (raw_bytes, rel)
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code 必须为非空字符串。")
        self._validate_execute_limits(policy, code=code, timeout_s=1.0, is_script=False)
        return (code.encode("utf-8"), None)

    def _validate_stream_input_source(
        self,
        policy: ExecutionPolicy,
        raw_input: object,
    ) -> tuple[Path | None, str | None]:
        """校验 T16 录制输入文件路径归属当前工程且体积合法。"""
        if raw_input is None:
            return (None, None)
        if not isinstance(raw_input, str) or not raw_input.strip():
            raise ValueError("input_path 必须为非空字符串。")
        try:
            resolved = validate_project_file_path(policy, raw_input, allow_missing=False)
        except BoundaryViolationError as exc:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code=exc.code,
                target=redact_external_path(raw_input, self.workspace),
                summary=str(exc),
                details=exc.details,
            )
            raise
        if not resolved.is_file():
            raise BoundaryViolationError("input_path 不是普通文件。", code="INVALID_PATH")
        size = resolved.stat().st_size
        if size > MAX_INPUT_FILE_BYTES:
            raise ResourceLimitError(
                f"输入录制文件体积 {size} 字节超出上限 {MAX_INPUT_FILE_BYTES} 字节。",
                code="RESOURCE_LIMIT_EXCEEDED",
            )
        load_recording(resolved)
        rel = Path(os.path.relpath(str(resolved), str(self.workspace))).as_posix()
        return (resolved, rel)

    def _parse_stream_task_params(
        self,
        policy: ExecutionPolicy,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """严格校验并规范化 T16 三模式任务提交参数，避免失败时产生残留目录或进程。"""
        mode = body.get("mode")
        if mode not in VALID_TASK_MODES:
            raise ValueError(f"非法的任务模式：{mode!r}（仅支持 snapshot/rolling/cumulative）。")
        gap_policy = body.get("gap_policy", "latest")
        if gap_policy not in VALID_GAP_POLICIES:
            raise ValueError(f"非法的缺失策略：{gap_policy!r}（仅支持 latest/complete/stop）。")

        code_bytes, script_rel = self._validate_stream_code_source(policy, body)
        input_abs, input_rel = self._validate_stream_input_source(policy, body.get("input_path"))

        raw_source = body.get("source_kind")
        source_kind = (
            raw_source
            if raw_source is not None
            else ("recording" if input_abs is not None else "bridge_live")
        )
        if source_kind not in VALID_TASK_SOURCE_KINDS:
            raise ValueError(f"非法的数据源类型：{source_kind!r}。")
        if source_kind == "recording" and input_abs is None:
            raise ValueError("recording 模式后台任务必须提供工程内 input_path。")

        raw_channels = body.get("channels") or []
        if not isinstance(raw_channels, list):
            raise ValueError("channels 必须为字符串列表。")
        channels = tuple(str(c).strip() for c in raw_channels if isinstance(c, str) and c.strip())
        if source_kind == "bridge_live" and not channels:
            raise ValueError("bridge_live 后台任务必须提供至少一个通道标识。")

        raw_cfg = body.get("config")
        if raw_cfg is not None and not isinstance(raw_cfg, Mapping):
            raise ValueError("config 必须为 JSON 对象。")
        cfg_json = json.dumps(dict(raw_cfg or {}), ensure_ascii=False, allow_nan=False)
        user_config = dict(json.loads(cfg_json))

        batch_size = self._validate_stream_positive_int(
            1 if body.get("batch_size") is None else body["batch_size"],
            "batch_size",
        )
        raw_win = body.get("window_size")
        window_size = (
            None
            if raw_win is None
            else self._validate_stream_positive_int(raw_win, "window_size")
        )
        start_time = self._validate_stream_optional_float(
            body.get("start_time"), "start_time", allow_zero=True, allow_negative=True
        )
        end_time = self._validate_stream_optional_float(
            body.get("end_time"), "end_time", allow_zero=True, allow_negative=True
        )
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ValueError("start_time 不能大于 end_time。")
        if (start_time is not None or end_time is not None) and (
            source_kind != "recording" or mode != "snapshot"
        ):
            raise ValueError(
                "start_time/end_time 仅支持 recording 录制源的 snapshot 模式，"
                "bridge_live 实时流与 rolling/cumulative 模式不支持固定起止时间参数。"
            )
        batch_interval_s = (
            self._validate_stream_optional_float(
                0.0 if body.get("batch_interval_s") is None else body["batch_interval_s"],
                "batch_interval_s",
                allow_zero=True,
            )
            or 0.0
        )
        if source_kind == "bridge_live" and batch_interval_s > 0.0:
            raise ValueError(
                "batch_interval_s 仅支持 recording 录制源控速，bridge_live 不支持该参数。"
            )
        stale_after_s = self._validate_stream_optional_float(
            body.get("stale_after_s"),
            "stale_after_s",
        )
        poll_interval_s = (
            self._validate_stream_optional_float(
                DEFAULT_TASK_POLL_INTERVAL_S
                if body.get("poll_interval_s") is None
                else body["poll_interval_s"],
                "poll_interval_s",
            )
            or DEFAULT_TASK_POLL_INTERVAL_S
        )
        raw_pull = (
            DEFAULT_TASK_PULL_TIMEOUT_MS
            if body.get("pull_timeout_ms") is None
            else body["pull_timeout_ms"]
        )
        if isinstance(raw_pull, bool) or not isinstance(raw_pull, int) or raw_pull < 0:
            raise ValueError("pull_timeout_ms 必须为非负整数。")
        max_results = self._validate_stream_positive_int(
            DEFAULT_TASK_MAX_RESULTS if body.get("max_results") is None else body["max_results"],
            "max_results",
        )
        default_name = Path(script_rel).stem if script_rel else f"{mode}_task"
        return {
            "name": str(body.get("name") or "").strip() or default_name,
            "mode": mode,
            "source_kind": source_kind,
            "gap_policy": gap_policy,
            "code_bytes": code_bytes,
            "script_rel": script_rel,
            "input_abs": input_abs,
            "input_rel": input_rel,
            "channels": channels,
            "user_config": user_config,
            "batch_size": batch_size,
            "window_size": window_size,
            "start_time": start_time,
            "end_time": end_time,
            "batch_interval_s": batch_interval_s,
            "stale_after_s": stale_after_s,
            "poll_interval_s": poll_interval_s,
            "pull_timeout_ms": raw_pull,
            "bridge_instance": body.get("bridge_instance"),
            "expected_session_id": body.get("expected_session_id"),
            "max_results": max_results,
        }

    def submit_stream_task(self, body: Mapping[str, Any]) -> dict[str, object]:
        """校验 T18 策略与参数边界后提交 T16 快照/滚动/累积隔离后台任务。"""
        policy = self._refresh_policy()
        params = self._parse_stream_task_params(policy, body)
        try:
            task_info = self.tasks.submit_stream(policy=policy, params=params)
        except ResourceLimitError as exc:
            self.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code=exc.code,
                target="max_concurrent_tasks",
                summary=str(exc),
                details=exc.details,
            )
            raise
        self.audit.record(
            "task_submitted",
            outcome="allowed",
            code="OK",
            target=params["script_rel"] or "<stream_task_snippet>",
            summary=(
                f"已启动隔离后台分析任务 {task_info['task_id']}"
                f"（mode={params['mode']}，gap_policy={params['gap_policy']}）。"
            ),
            details={
                "task_id": task_info["task_id"],
                "mode": params["mode"],
                "source_kind": params["source_kind"],
                "gap_policy": params["gap_policy"],
            },
        )
        return task_info

    def submit_task(
        self,
        *,
        code: str | None = None,
        script_path: str | None = None,
        artifact_path: str | None = None,
    ) -> dict[str, object]:
        """校验脚本/代码与产物边界后，为当前工程启动独立隔离后台任务。"""
        policy = self._refresh_policy()
        if bool(code is not None) == bool(script_path is not None):
            raise ValueError("必须且仅能指定 code 或 script_path 其中之一。")

        script_rel: str | None = None
        if script_path is not None:
            try:
                resolved_script = validate_script_path(policy, script_path)
            except (BoundaryViolationError, ResourceLimitError) as exc:
                ev_type = (
                    "boundary_rejected"
                    if isinstance(exc, BoundaryViolationError)
                    else "resource_limit_rejected"
                )
                self.audit.record(
                    ev_type,
                    outcome="rejected",
                    code=exc.code,
                    target=redact_external_path(script_path, self.workspace),
                    summary=str(exc),
                    details=exc.details,
                )
                raise
            task_code = resolved_script.read_text(encoding="utf-8")
            filename = str(resolved_script)
            script_rel = Path(os.path.relpath(str(resolved_script), str(self.workspace))).as_posix()
            kind = "script"
        else:
            assert code is not None
            self._validate_execute_limits(policy, code=code, timeout_s=1.0, is_script=False)
            task_code = code
            filename = "<emberlab_task_snippet>"
            kind = "snippet"

        target_artifact = self._validate_optional_artifact(policy, artifact_path)
        if target_artifact is None:
            default_rel = f"tasks/task-{uuid.uuid4().hex[:12]}.json"
            target_artifact = validate_artifact_path(policy, default_rel)

        try:
            task_info = self.tasks.submit(
                policy=policy,
                code=task_code,
                filename=filename,
                kind=kind,
                script_rel=script_rel,
                artifact_file=target_artifact,
            )
        except ResourceLimitError as exc:
            self.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code=exc.code,
                target="max_concurrent_tasks",
                summary=str(exc),
                details=exc.details,
            )
            raise

        self.audit.record(
            "task_submitted",
            outcome="allowed",
            code="OK",
            target=script_rel or "<task_snippet>",
            summary=f"已启动工程隔离后台任务 {task_info['task_id']}。",
            details={"task_id": task_info["task_id"], "artifact_path": task_info["artifact_path"]},
        )
        return task_info

    def list_tasks(self) -> dict[str, object]:
        """列出当前工程所属的隔离后台任务。"""
        return {"tasks": self.tasks.list_tasks()}

    def get_task(self, task_id: str) -> dict[str, object]:
        """获取当前工程指定任务详情，跨工程或不存在时记录脱敏拒绝并报错。"""
        try:
            return self.tasks.get_task(task_id)
        except TaskNotFoundError:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code="TASK_NOT_FOUND",
                target=task_id,
                summary="请求查询的任务不属于当前工程或不存在。",
            )
            raise

    def get_task_results(
        self,
        task_id: str,
        *,
        limit: int | None = None,
    ) -> dict[str, object]:
        """获取当前工程指定任务产出的结果列表，跨工程或不存在时记录脱敏拒绝并报错。"""
        try:
            return self.tasks.get_task_results(task_id, limit=limit)
        except TaskNotFoundError:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code="TASK_NOT_FOUND",
                target=task_id,
                summary="请求查询结果的任务不属于当前工程或不存在。",
            )
            raise

    def control_task(
        self,
        task_id: str,
        action: str,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, object]:
        """控制当前工程指定任务（pause/resume/confirm_recovery/stop），越界任务 ID 拒绝并审计。"""
        try:
            info = self.tasks.control_task(task_id, action, body)
        except TaskNotFoundError:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code="TASK_NOT_FOUND",
                target=task_id,
                summary=f"拒绝控制不属于当前工程的任务（动作 {action}）。",
            )
            raise
        curr_status = info.get("status") or info.get("state")
        self.audit.record(
            "task_controlled",
            outcome="lifecycle",
            code="OK",
            target=task_id,
            summary=f"已对任务 {task_id} 执行 {action}，当前状态 {curr_status}。",
            details={"task_id": task_id, "action": action, "status": curr_status},
        )
        return info

    def read_artifact(self, artifact_path: str) -> dict[str, object]:
        """只读获取当前工程 runs_dir 内的脱敏产物内容，越界读取拒绝并写入审计。"""
        policy = self._refresh_policy()
        try:
            resolved = validate_artifact_path(policy, artifact_path, must_exist=True)
        except BoundaryViolationError as exc:
            self.audit.record(
                "boundary_rejected",
                outcome="rejected",
                code=exc.code,
                target=redact_external_path(artifact_path, self.workspace),
                summary=str(exc),
                details=exc.details,
            )
            raise

        size = resolved.stat().st_size
        if size > policy.limits.max_artifact_bytes:
            raise ResourceLimitError(
                f"产物文件体积 {size} 字节超出读取上限 {policy.limits.max_artifact_bytes} 字节。",
                code="RESOURCE_LIMIT_EXCEEDED",
            )
        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        rel = Path(os.path.relpath(str(resolved), str(self.workspace))).as_posix()
        return {
            "workspace": str(self.workspace),
            "backend_id": self.backend_id,
            "artifact_path": rel,
            "size_bytes": size,
            "content": redact_text(raw_text, extra_secrets=(self.token,)),
        }

    def get_audit_log(self, *, limit: int = 100) -> dict[str, object]:
        """返回当前工程最近 limit 条脱敏审计事件。"""
        bounded = max(1, min(limit, 500))
        return {
            "workspace": str(self.workspace),
            "backend_id": self.backend_id,
            "events": self.audit.read_recent(limit=bounded),
        }

    def _wait_briefly_for_idle(self, timeout_s: float = 0.5) -> KernelState:
        """发送中断信号后短暂等待前台计算落回 idle，超时则如实返回当前状态。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._state_lock:
                state = self._kernel_state
            if state != "busy":
                return state
            time.sleep(0.02)
        with self._state_lock:
            return self._kernel_state

    def _interrupt_active_replay_worker(self) -> bool:
        """若当前有活跃离线重放子进程，则标记中断并通知其退出，不影响前台交互变量。"""
        with self._state_lock:
            proc = self._active_replay_proc
            if proc is None or proc.poll() is not None:
                return False
            self._replay_interrupted = True
        with contextlib.suppress(OSError):
            proc.terminate()
        return True

    def interrupt(self) -> dict[str, object]:
        """无阻塞地中断当前前台计算或活跃重放子进程，保留持久化 Kernel、交互变量与后台任务。"""
        with self._state_lock:
            km = self._km
            interrupt_file = self._interrupt_file
            prev_state = self._kernel_state
            kernel_id = self._kernel_id
            kernel_gen = self._kernel_generation
            active_exec_id = self._active_execution_id

        if km is None or not km.is_alive():
            raise RuntimeError("持久化 Kernel 未存活，无法中断，可执行 restart 重建。")

        if prev_state != "busy":
            stopped_replay = self._interrupt_active_replay_worker()
            impact = (
                "已中断正在运行的独立离线重放子进程；持久化 Kernel 与交互命名空间未受影响。"
                if stopped_replay
                else "当前无正在运行的前台计算，Kernel 保持 idle，交互命名空间未受影响。"
            )
            with self._state_lock:
                self._last_state_change = impact
            return {
                "backend_id": self.backend_id,
                "kernel_id": kernel_id,
                "kernel_generation": kernel_gen,
                "previous_kernel_state": prev_state,
                "kernel_state": prev_state,
                "interrupted": stopped_replay,
                "active_execution_id": None,
                "namespace_preserved": True,
                "impact_summary": impact,
            }

        with self._state_lock:
            self._interrupt_exec_id = active_exec_id
        self._signal_kernel_interrupt(km, interrupt_file)
        current_state = self._wait_briefly_for_idle(timeout_s=0.5)
        impact = (
            f"已中断前台执行 {active_exec_id}；持久化 Kernel（代次 {kernel_gen}）"
            "与此前定义的交互变量保留，且不影响独立后台任务与已落盘结果。"
        )
        with self._state_lock:
            self._last_state_change = impact
        self.audit.record(
            "kernel_interrupted",
            outcome="lifecycle",
            code="OK",
            target=kernel_id,
            summary=impact,
            details={"execution_id": active_exec_id, "kernel_generation": kernel_gen},
        )
        return {
            "backend_id": self.backend_id,
            "kernel_id": kernel_id,
            "kernel_generation": kernel_gen,
            "previous_kernel_state": prev_state,
            "kernel_state": current_state,
            "interrupted": True,
            "active_execution_id": active_exec_id,
            "namespace_preserved": True,
            "impact_summary": impact,
        }

    def _prepare_restart(self) -> tuple[str, int | None, int, KernelState, KernelManager | None]:
        """标记重置状态并抓取重置前的 Kernel 实例快照。"""
        with self._state_lock:
            prev = (
                self._kernel_id,
                self._kernel_pid,
                self._kernel_generation,
                self._kernel_state,
                self._km,
            )
            self._restart_requested = True
            self._kernel_state = "restarting"
            return prev

    def _restart_locked(self, timeout_s: float) -> dict[str, object]:
        """在持有生命周期锁下安全替换持久化 Kernel 并保留独立后台任务。"""
        self._refresh_policy()
        prev_id, prev_pid, prev_gen, prev_state, old_km = self._prepare_restart()
        if old_km is not None and old_km.is_alive():
            self._signal_kernel_interrupt(old_km, self._interrupt_file)

        acquired = self._execute_lock.acquire(timeout=3.0)
        if not acquired:
            self._shutdown_current_kernel_unlocked()
            acquired = self._execute_lock.acquire(timeout=5.0)

        try:
            self._shutdown_current_kernel_unlocked()
            self._restart_requested = False
            self._launch_fresh_kernel(timeout_s=timeout_s)
            self._persist_state_unlocked()
        finally:
            if acquired:
                self._execute_lock.release()

        return self._build_restart_response(prev_id, prev_pid, prev_gen, prev_state)

    def _build_restart_response(
        self,
        prev_id: str,
        prev_pid: int | None,
        prev_gen: int,
        prev_state: KernelState,
    ) -> dict[str, object]:
        """组装 Kernel 重置后的代次与影响范围响应并写入脱敏审计记录。"""
        with self._state_lock:
            impact = (
                f"已重置工程持久化 Kernel（代次 {prev_gen} -> {self._kernel_generation}，"
                f"PID {prev_pid} -> {self._kernel_pid}）。原交互命名空间中的变量、函数和导入状态"
                "已清空；工程后端保持运行，工程文件、配置及独立后台任务边界不受影响。"
            )
            self._last_state_change = impact
            resp: dict[str, object] = {
                "backend_id": self.backend_id,
                "previous_kernel_id": prev_id,
                "kernel_id": self._kernel_id,
                "previous_kernel_pid": prev_pid,
                "kernel_pid": self._kernel_pid,
                "previous_kernel_generation": prev_gen,
                "kernel_generation": self._kernel_generation,
                "previous_kernel_state": prev_state,
                "kernel_state": self._kernel_state,
                "namespace_cleared": True,
                "backend_preserved": True,
                "impact_summary": impact,
            }
        self.audit.record(
            "kernel_restarted",
            outcome="lifecycle",
            code="OK",
            target=str(resp["kernel_id"]),
            summary=impact,
            details={
                "previous_kernel_id": prev_id,
                "kernel_id": resp["kernel_id"],
                "previous_kernel_generation": prev_gen,
                "kernel_generation": resp["kernel_generation"],
            },
        )
        return resp

    def restart(self, *, timeout_s: float = DEFAULT_START_TIMEOUT_S) -> dict[str, object]:
        """关闭旧 Kernel 并启动全新代次 Kernel，明确返回状态变化与影响范围。"""
        with self._lifecycle_lock:
            return self._restart_locked(timeout_s)

    def request_stop(self) -> dict[str, object]:
        """标记停机并异步关闭 HTTP 服务，使当前停机响应先完整返回。"""
        with self._state_lock:
            self._stopping = True
            self._kernel_state = "stopped"
            km = self._km
            prev_kpid = self._kernel_pid
            impact = (
                "已停止工程后端与持久化 Kernel，并清理运行态与凭据文件；"
                "内存交互变量不再保留，已保存的工程文件与记录不受影响。"
            )
            self._last_state_change = impact

        self.audit.record(
            "backend_stopped",
            outcome="lifecycle",
            code="OK",
            target=self.backend_id,
            summary=impact,
        )
        if km is not None and km.is_alive():
            self._signal_kernel_interrupt(km, self._interrupt_file)

        if self._server is not None and self._serving:
            threading.Thread(
                target=self._delayed_server_shutdown,
                args=(self._server,),
                daemon=True,
            ).start()

        return {
            "backend_id": self.backend_id,
            "pid": self.pid,
            "previous_kernel_pid": prev_kpid,
            "state": "stopped",
            "impact_summary": impact,
        }

    def _delayed_server_shutdown(self, server: BackendHTTPServer) -> None:
        """短暂等待停机 HTTP 响应刷新后再退出主事件循环。"""
        time.sleep(0.03)
        server.shutdown()

    def cleanup(self) -> None:
        """停止托管 Kernel、清理工程任务与活跃重放子进程并删除状态与连接文件。"""
        with self._lifecycle_lock:
            self._stopping = True
            self._interrupt_active_replay_worker()
            self.tasks.shutdown_all()
            self._shutdown_current_kernel_unlocked()
            _unlink_regular_file(self.state_file)


class BackendHTTPServer(ThreadingHTTPServer):
    """绑定单一工程后端实例的多线程本地回环 HTTP 服务器。"""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], backend: ProjectKernelBackend) -> None:
        self.backend = backend
        super().__init__(server_address, BackendRequestHandler)


class BackendRequestHandler(BaseHTTPRequestHandler):
    """工程后端本地回环 JSON RPC 处理器。"""

    server: BackendHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        """屏蔽默认 stderr 访问日志，避免干扰输出或泄漏请求细节。"""
        return

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, object],
        *,
        close_connection: bool = False,
    ) -> None:
        """编码并发送 UTF-8 JSON 响应体。"""
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        if close_connection:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()

    def _send_error_json(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        close_connection: bool = False,
    ) -> None:
        """返回统一格式且经过凭据脱敏的结构化错误 JSON。"""
        safe_msg = redact_text(message, extra_secrets=(self.server.backend.token,))
        self._send_json(
            status_code,
            {"ok": False, "error": {"code": code, "message": safe_msg}},
            close_connection=close_connection,
        )

    def _authorize(self) -> bool:
        """校验请求头中的 Bearer Token、工作区与后端标识。"""
        err = self.server.backend.verify_auth(
            self.headers.get("Authorization", ""),
            self.headers.get(WORKSPACE_HEADER, ""),
            self.headers.get(BACKEND_ID_HEADER, ""),
            endpoint=urllib.parse.urlsplit(self.path).path,
        )
        if err is None:
            return True
        self._send_error_json(err[0], err[1], err[2])
        return False

    def _drain_oversized_body(self, content_len: int) -> None:
        """在上限范围内排空超限请求体字节，避免 Windows 下提前关闭连接触发客户端 RST。"""
        if content_len <= 0 or content_len > MAX_OVERSIZED_DRAIN_BYTES:
            return
        remaining = content_len
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def _read_json_body(self) -> dict[str, Any] | None:
        """按大小上限读取并解析请求 JSON 对象，超限记录脱敏审计并响应 413/400。"""
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_len = int(raw_len)
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "BAD_REQUEST", "无效的 Content-Length。")
            return None
        if content_len < 0 or content_len > MAX_REQUEST_BODY_BYTES:
            self._drain_oversized_body(content_len)
            self.server.backend.audit.record(
                "resource_limit_rejected",
                outcome="rejected",
                code="BODY_TOO_LARGE",
                target=urllib.parse.urlsplit(self.path).path,
                summary="请求体大小超出工程上限，已拒绝。",
                details={"observed": content_len, "limit": MAX_REQUEST_BODY_BYTES},
            )
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "BODY_TOO_LARGE",
                "请求体过大。",
                close_connection=True,
            )
            return None
        if content_len == 0:
            return {}
        raw_bytes = self.rfile.read(content_len)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_JSON", "请求体不是合法 JSON。")
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "INVALID_JSON",
                "请求体必须为 JSON 对象。",
            )
            return None
        return parsed

    def _dispatch_get(self, path: str, query: dict[str, list[str]]) -> dict[str, object]:
        """按路径分发 GET 查询请求（状态、固化运行、任务与脱敏审计）并返回 data 对象。"""
        backend = self.server.backend
        if path == "/v1/status":
            return backend.status_dict()
        if path == "/v1/runs":
            return backend.list_runs_payload()
        if path.startswith("/v1/runs/"):
            return backend.get_run_payload(unquote(path[len("/v1/runs/") :]))
        if path == "/v1/tasks":
            return backend.list_tasks()
        if path == "/v1/audit":
            raw_limit = (query.get("limit") or ["100"])[0]
            try:
                limit = int(raw_limit)
            except ValueError as exc:
                raise ValueError("limit 必须为整数。") from exc
            return backend.get_audit_log(limit=limit)
        task_res_match = TASK_RESULTS_PATH_RE.match(path)
        if task_res_match is not None:
            raw_lim = query.get("limit")
            limit = int(raw_lim[0]) if raw_lim and raw_lim[0] else None
            return backend.get_task_results(unquote(task_res_match.group(1)), limit=limit)
        task_match = TASK_PATH_RE.match(path)
        if task_match is not None:
            return backend.get_task(unquote(task_match.group(1)))
        raise KeyError(path)

    def do_GET(self) -> None:
        """处理状态、运行记录、任务与脱敏审计日志 GET 查询请求。"""
        if not self._authorize():
            return
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            data = self._dispatch_get(parsed.path, query)
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        except TaskNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "TASK_NOT_FOUND", str(exc))
            return
        except KeyError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知接口路径。")
            return
        except ValueError as exc:
            if parsed.path.startswith("/v1/runs/"):
                self._send_error_json(HTTPStatus.NOT_FOUND, "RUN_NOT_FOUND", str(exc))
                return
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def do_POST(self) -> None:
        """分发执行、脚本、运行提交、任务、产物读取、中断、重置与停机 POST 控制请求。"""
        if not self._authorize():
            return
        body = self._read_json_body()
        if body is None:
            return
        try:
            data = self._dispatch_post(urllib.parse.urlsplit(self.path).path, body)
        except TaskNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "TASK_NOT_FOUND", str(exc))
            return
        except KeyError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知接口路径。")
            return
        except (BoundaryViolationError, ResourceLimitError, ProjectAuthorizationError) as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        except TaskConflictError as exc:
            self._send_error_json(HTTPStatus.CONFLICT, exc.code, str(exc))
            return
        except RecoveryConfirmationRequiredError as exc:
            self._send_error_json(
                HTTPStatus.CONFLICT,
                "RECOVERY_CONFIRMATION_REQUIRED",
                str(exc),
            )
            return
        except KernelBusyTimeoutError as exc:
            self._send_error_json(HTTPStatus.CONFLICT, "KERNEL_BUSY", str(exc))
            return
        except RealtimeCapabilityError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, exc.diagnostic.code, str(exc))
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", str(exc))
            return
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "BACKEND_ERROR", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _dispatch_post(self, path: str, body: dict[str, Any]) -> dict[str, object]:
        """按路径调用后端对应控制方法并返回响应 data 对象。"""
        backend = self.server.backend
        if path == "/v1/kernel/execute":
            code = body.get("code")
            if not isinstance(code, str):
                raise ValueError("code 必须为字符串。")
            raw_timeout = body.get("timeout_s")
            timeout = (
                None
                if raw_timeout is None
                else _parse_positive_timeout(raw_timeout, DEFAULT_EXECUTE_TIMEOUT_S)
            )
            return backend.execute(
                code,
                timeout_s=timeout,
                artifact_path=body.get("artifact_path"),
            )
        if path == "/v1/kernel/execute-script":
            script_path = body.get("script_path")
            if not isinstance(script_path, str):
                raise ValueError("script_path 必须为字符串。")
            raw_timeout = body.get("timeout_s")
            timeout = (
                None
                if raw_timeout is None
                else _parse_positive_timeout(raw_timeout, DEFAULT_EXECUTE_TIMEOUT_S)
            )
            return backend.execute_script(
                script_path,
                timeout_s=timeout,
                artifact_path=body.get("artifact_path"),
            )
        if path == "/v1/runs/submit":
            return backend.submit_run(body)
        if path == "/v1/runs/replay":
            return backend.replay_run(body)
        if path == "/v1/tasks":
            if body.get("mode") is not None:
                return backend.submit_stream_task(body)
            return backend.submit_task(
                code=body.get("code"),
                script_path=body.get("script_path"),
                artifact_path=body.get("artifact_path"),
            )
        ctrl_match = TASK_CONTROL_PATH_RE.match(path)
        if ctrl_match is not None:
            action = body.get("action")
            if not isinstance(action, str):
                raise ValueError("action 必须为字符串。")
            return backend.control_task(unquote(ctrl_match.group(1)), action, body)
        if path == "/v1/artifacts/read":
            artifact_path = body.get("artifact_path")
            if not isinstance(artifact_path, str):
                raise ValueError("artifact_path 必须为字符串。")
            return backend.read_artifact(artifact_path)
        if path == "/v1/kernel/interrupt":
            return backend.interrupt()
        if path == "/v1/kernel/restart":
            timeout = _parse_positive_timeout(body.get("timeout_s"), DEFAULT_START_TIMEOUT_S)
            return backend.restart(timeout_s=timeout)
        if path == "/v1/backend/stop":
            return backend.request_stop()
        raise KeyError(path)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析工程后端守护进程启动参数。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab 独立工程后端进程")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--project-name", required=True)
    parser.add_argument("--state-file", required=True, type=Path)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--backend-id", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """启动工程后端 HTTP 服务与持久化 Jupyter Kernel，并在退出时清理资源。"""
    args = _parse_args(argv)
    backend = ProjectKernelBackend(
        workspace=args.workspace,
        project_name=args.project_name,
        runtime_dir=args.runtime_dir,
        state_file=args.state_file,
        backend_id=args.backend_id,
    )
    server = BackendHTTPServer(("127.0.0.1", 0), backend)
    backend.attach_server(server)

    def _handle_signal(_signum: int, _frame: object) -> None:
        if not backend._serving:
            raise SystemExit(0)
        backend.request_stop()

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

    try:
        backend.start_initial_kernel()
        backend.mark_serving()
        server.serve_forever(poll_interval=0.2)
    finally:
        with contextlib.suppress(Exception):
            server.server_close()
        backend.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
