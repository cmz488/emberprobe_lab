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
import signal
import socket
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, unquote, urlsplit

from jupyter_client import BlockingKernelClient, KernelManager
from jupyter_client.kernelspec import KernelSpec, KernelSpecManager

from emberlab._kernel_launcher import INTERRUPT_FILE_ENV
from emberlab._task_manager import (
    ProjectTaskManager,
    TaskConflictError,
    TaskNotFoundError,
)
from emberlab.kernel_backend import (
    BACKEND_ID_HEADER,
    BACKEND_STATE_SCHEMA_VERSION,
    DEFAULT_EXECUTE_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    KERNEL_LOG_FILENAME,
    MAX_OUTPUT_CHARS,
    WORKSPACE_HEADER,
    KernelState,
    ProjectAuthorizationError,
    canonical_workspace_path,
    workspace_key,
    write_private_json_atomic,
)
from emberlab.live_stream import RealtimeCapabilityError
from emberlab.run_store import (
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
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class KernelBusyTimeoutError(RuntimeError):
    """排队等待前台执行锁超出本次请求期限时抛出，确保过期请求不被执行。"""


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


def _append_bounded(chunks: list[str], current_len: int, text: str) -> tuple[int, bool]:
    """按字符预算上限追加输出片段，返回更新后长度与是否发生截断。"""
    remaining = MAX_OUTPUT_CHARS - current_len
    if remaining <= 0:
        return (current_len, True)
    if len(text) <= remaining:
        chunks.append(text)
        return (current_len + len(text), False)
    chunks.append(text[:remaining])
    return (MAX_OUTPUT_CHARS, True)


def _drain_channel(getter: Any, max_messages: int = 256) -> None:
    """非阻塞清空通道中可能残留的历史消息，避免污染新执行采集。"""
    for _ in range(max_messages):
        try:
            getter(timeout=0)
        except Exception:
            return


def _build_isolated_kernel_env(runtime_dir: Path) -> dict[str, str]:
    """构造工程内隔离的 Jupyter 与 IPython 环境变量，并同步写入当前后端进程环境。"""
    env = os.environ.copy()
    subdirs = {
        "JUPYTER_RUNTIME_DIR": runtime_dir / "jupyter_runtime",
        "JUPYTER_DATA_DIR": runtime_dir / "jupyter_data",
        "JUPYTER_CONFIG_DIR": runtime_dir / "jupyter_config",
        "IPYTHONDIR": runtime_dir / "ipython",
    }
    for key, path in subdirs.items():
        path.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(path, 0o700)
        env[key] = str(path)
        os.environ[key] = str(path)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["MPLBACKEND"] = "Agg"
    return env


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


class _ExecutionCollector:
    """收集单次 Kernel 执行期间的 stdout/stderr、返回值与异常消息。"""

    def __init__(self, msg_id: str) -> None:
        self.msg_id = msg_id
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
            self.stderr_len, cut = _append_bounded(self.stderr_chunks, self.stderr_len, text)
        else:
            self.stdout_len, cut = _append_bounded(self.stdout_chunks, self.stdout_len, text)
        self.truncated = self.truncated or cut

    def _handle_display(self, content: dict[str, Any]) -> None:
        """记录表达式求值或展示对象的纯文本摘要。"""
        data = content.get("data")
        if isinstance(data, dict) and "text/plain" in data:
            self.result_text = str(data["text/plain"])

    def _handle_error(self, content: dict[str, Any]) -> None:
        """记录 Kernel 抛出的结构化异常与清理后的回溯行。"""
        raw_tb = content.get("traceback")
        tb = [_strip_ansi(str(line)) for line in raw_tb] if isinstance(raw_tb, list) else []
        self.error = {
            "ename": str(content.get("ename") or "Exception"),
            "evalue": str(content.get("evalue") or ""),
            "traceback": tb,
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
    """管理单个工程后端的唯一持久化 Jupyter Kernel 及状态落盘。"""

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

        self._state_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._execute_lock = threading.Lock()

        self._km: KernelManager | None = None
        self._client: BlockingKernelClient | None = None
        self._kernel_log_fp: BinaryIO | None = None
        self._connection_file: Path | None = None
        self._interrupt_file: Path | None = None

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
        self._task_manager = ProjectTaskManager(
            workspace=self.workspace,
            project_name=self.project_name,
            backend_id=self.backend_id,
        )

    def attach_server(self, server: BackendHTTPServer) -> None:
        """绑定 HTTP 服务器实例并记录实际监听端口。"""
        self._server = server
        self.port = int(server.server_address[1])

    def mark_serving(self) -> None:
        """标记 HTTP 服务已进入主事件循环。"""
        self._serving = True

    def verify_auth(
        self,
        auth_header: str,
        ws_header: str,
        backend_id_header: str,
    ) -> tuple[int, str, str] | None:
        """校验 Bearer Token、目标工作区与后端标识，失败返回 (状态码, 错误码, 说明)。"""
        prefix = "Bearer "
        if not auth_header.startswith(prefix):
            return (HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "缺少 Bearer 凭据。")
        candidate = auth_header[len(prefix) :].strip()
        if not hmac.compare_digest(candidate, self.token):
            return (HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "后端访问凭据无效。")
        if not ws_header.strip() or workspace_key(ws_header) != self.workspace_cmp_key:
            return (
                HTTPStatus.FORBIDDEN,
                "PROJECT_MISMATCH",
                "请求工作区与当前工程后端不匹配，已拒绝跨工程访问。",
            )
        if backend_id_header.strip() and backend_id_header.strip() != self.backend_id:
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
        """在工程隔离运行目录下创建新的 KernelManager 与连接文件。"""
        kernel_id = f"kern-{uuid.uuid4().hex[:12]}"
        conn_file = self.runtime_dir / f"kernel-{kernel_id}.json"
        interrupt_file = (
            self.runtime_dir / f"interrupt-{kernel_id}.json"
            if sys.platform == "win32"
            else None
        )
        env = _build_isolated_kernel_env(self.runtime_dir)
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

        self._commit_launched_kernel(km, client, log_fp, conn_file, interrupt_file, kernel_id)

    def _commit_launched_kernel(
        self,
        km: KernelManager,
        client: BlockingKernelClient,
        log_fp: BinaryIO,
        conn_file: Path,
        interrupt_file: Path | None,
        kernel_id: str,
    ) -> None:
        """登记新启动的持久化 Kernel 实例与元数据。"""
        with self._state_lock:
            self._km = km
            self._client = client
            self._kernel_log_fp = log_fp
            self._connection_file = conn_file
            self._interrupt_file = interrupt_file
            self._kernel_id = kernel_id
            self._kernel_pid = _extract_kernel_pid(km)
            self._kernel_generation += 1
            self._kernel_started_at = _utc_now_iso()
            self._kernel_state = "idle"
            self._execution_count = 0
            self._active_execution_id = None
            self._interrupt_exec_id = None
            self._last_state_change = (
                f"持久化 Kernel 已就绪（代次 {self._kernel_generation}，ID {kernel_id}）。"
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
        """关闭当前托管的 KernelManager 与客户端通道并清理旧连接与中断描述文件。"""
        with self._state_lock:
            km = self._km
            client = self._client
            log_fp = self._kernel_log_fp
            conn_file = self._connection_file
            interrupt_file = self._interrupt_file
            self._km = None
            self._client = None
            self._kernel_log_fp = None
            self._connection_file = None
            self._interrupt_file = None

        if client is not None:
            with contextlib.suppress(Exception):
                client.stop_channels()
        if km is not None:
            with contextlib.suppress(Exception):
                km.shutdown_kernel(now=True)
        if log_fp is not None:
            with contextlib.suppress(OSError):
                log_fp.close()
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

    def _refresh_kernel_liveness(self) -> KernelState:
        """检查底层 Kernel 进程是否存活并返回当前实时状态。"""
        with self._state_lock:
            km = self._km
            state = self._kernel_state
        if state in ("restarting", "stopped"):
            return state
        if km is None or not km.is_alive():
            with self._state_lock:
                self._kernel_state = "dead"
            return "dead"
        return state

    def status_dict(self) -> dict[str, object]:
        """构建无凭据的后端与 Kernel 实时状态字典。"""
        kstate = self._refresh_kernel_liveness()
        summary_map = {
            "idle": "工程后端与持久化 Kernel 正在运行（空闲，可立即连接执行）。",
            "busy": "工程后端正在运行，持久化 Kernel 正在执行前台计算。",
            "restarting": "工程后端正在重置持久化 Kernel。",
            "dead": "工程后端在线，但持久化 Kernel 已意外退出，可执行 emberlab restart 恢复。",
            "stopped": "工程后端正在停止。",
        }
        task_summary = self._task_manager.summary_counts()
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
                "started_at": self.started_at,
                "kernel_started_at": self._kernel_started_at,
                "last_state_change": self._last_state_change,
                "task_summary": task_summary,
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

    def _execute_locked(
        self,
        code: str,
        exec_id: str,
        timeout_s: float,
        start_ts: float,
    ) -> dict[str, object]:
        """在持有执行锁的情况下向 Kernel 发送代码并汇总结果。"""
        km, client, kernel_id, kernel_gen = self._begin_execution(exec_id)
        collector: _ExecutionCollector | None = None
        try:
            _drain_channel(client.get_iopub_msg)
            _drain_channel(client.get_shell_msg)
            msg_id = client.execute(code, store_history=True, allow_stdin=False)
            collector = _ExecutionCollector(msg_id)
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
        return {
            "execution_id": exec_id,
            "status": status,
            "execution_count": collector.execution_count,
            "stdout": "".join(collector.stdout_chunks),
            "stderr": "".join(collector.stderr_chunks),
            "result_text": collector.result_text,
            "error": collector.error,
            "kernel_id": kernel_id,
            "kernel_generation": kernel_gen,
            "duration_ms": round((time.monotonic() - start_ts) * 1000.0, 2),
            "truncated": collector.truncated,
            "summary": summary,
        }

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
        exec_id: str,
        kernel_id: str,
        kernel_gen: int,
        start_ts: float,
        collector: _ExecutionCollector | None,
        timed_out: bool,
        aborted: bool,
        setup_exc: Exception | None,
    ) -> dict[str, object]:
        """将执行采集结果或启动期异常汇总为统一的终态落盘字典。"""
        duration_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        if collector is None:
            ename = type(setup_exc).__name__ if setup_exc else "KernelExecutionError"
            evalue = str(setup_exc) if setup_exc else "执行前上下文准备失败。"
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
                "truncated": False,
                "summary": f"运行准备或发送阶段失败：{ename}。",
            }
        status, summary = self._finalize_execution_status(
            collector,
            exec_id,
            timed_out=timed_out,
            aborted_by_lifecycle=aborted,
        )
        return {
            "execution_id": exec_id,
            "status": status,
            "execution_count": collector.execution_count,
            "stdout": "".join(collector.stdout_chunks),
            "stderr": "".join(collector.stderr_chunks),
            "result_text": collector.result_text,
            "error": collector.error,
            "kernel_id": kernel_id,
            "kernel_generation": kernel_gen,
            "duration_ms": duration_ms,
            "truncated": collector.truncated,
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
            collector = _ExecutionCollector(msg_id)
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
        return solidified.to_dict()

    def submit_run(self, body: dict[str, Any]) -> dict[str, object]:
        """校验提交边界、按总期限排队并在持久化 Kernel 中固化执行脚本或临时代码。"""
        mode = body.get("mode")
        if mode not in ("snippet", "script"):
            raise ValueError("mode 必须为 'snippet' 或 'script'。")
        timeout_s = _parse_positive_timeout(body.get("timeout_s"), DEFAULT_EXECUTE_TIMEOUT_S)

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
            return self._submit_run_locked(submission, exec_id, remaining, start_ts)
        finally:
            self._execute_lock.release()

    def list_runs_payload(self) -> dict[str, object]:
        """只读返回当前工程全部固化运行摘要列表。"""
        return {"runs": [item.to_dict() for item in list_runs(self.workspace)]}

    def get_run_payload(self, run_id: str) -> dict[str, object]:
        """只读返回当前工程指定 run_id 的完整固化运行记录。"""
        return get_run_record(self.workspace, run_id).to_dict()

    def submit_task(self, body: dict[str, Any]) -> dict[str, object]:
        """在当前工程后端提交并托管独立后台分析任务。"""
        return self._task_manager.submit_task(body)

    def list_tasks_payload(self) -> dict[str, object]:
        """列出当前工程全部后台分析任务摘要（活跃与历史合并）。"""
        return self._task_manager.list_tasks_payload()

    def get_task_payload(self, task_id: str) -> dict[str, object]:
        """查询当前工程指定后台任务详情。"""
        return self._task_manager.get_task_payload(task_id)

    def get_task_results_payload(
        self,
        task_id: str,
        *,
        limit: int | None = None,
    ) -> dict[str, object]:
        """查询当前工程指定后台任务的窗口结果列表。"""
        return self._task_manager.get_task_results_payload(task_id, limit=limit)

    def pause_task(self, task_id: str, body: dict[str, Any]) -> dict[str, object]:
        """暂停指定后台任务，不影响其他任务与持久化 Kernel。"""
        return self._task_manager.pause_task(task_id, body)

    def resume_task(self, task_id: str, body: dict[str, Any]) -> dict[str, object]:
        """恢复手动暂停的后台任务。"""
        return self._task_manager.resume_task(task_id, body)

    def confirm_task_recovery(self, task_id: str, body: dict[str, Any]) -> dict[str, object]:
        """人工核对确认跨会话或断连边界后开启新分段恢复后台任务。"""
        return self._task_manager.confirm_recovery(task_id, body)

    def stop_task(self, task_id: str, body: dict[str, Any]) -> dict[str, object]:
        """停止指定后台任务并释放订阅，不影响其他任务与上游原采样。"""
        return self._task_manager.stop_task(task_id, body)

    def execute(
        self,
        code: str,
        *,
        timeout_s: float = DEFAULT_EXECUTE_TIMEOUT_S,
    ) -> dict[str, object]:
        """在持久化 Kernel 中按总期限排队并串行执行代码，超时未获锁直接拒收。"""
        start_ts = time.monotonic()
        deadline = start_ts + timeout_s
        exec_id = f"exec-{uuid.uuid4().hex[:12]}"
        if not self._execute_lock.acquire(timeout=timeout_s):
            raise KernelBusyTimeoutError(
                f"持久化 Kernel 正忙于其他前台计算，排队等待超过 {timeout_s:.2f}s，"
                "已取消本次请求且未执行代码。"
            )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KernelBusyTimeoutError(
                    f"持久化 Kernel 排队耗尽请求期限（{timeout_s:.2f}s），"
                    "已取消本次请求且未执行代码。"
                )
            return self._execute_locked(code, exec_id, remaining, start_ts)
        finally:
            self._execute_lock.release()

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

    def interrupt(self) -> dict[str, object]:
        """无阻塞地中断当前前台计算，保留持久化 Kernel 与交互变量。"""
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
            impact = "当前无正在运行的前台计算，Kernel 保持 idle，交互命名空间未受影响。"
            with self._state_lock:
                self._last_state_change = impact
            return {
                "backend_id": self.backend_id,
                "kernel_id": kernel_id,
                "kernel_generation": kernel_gen,
                "previous_kernel_state": prev_state,
                "kernel_state": prev_state,
                "interrupted": False,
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
        """在持有生命周期锁下安全替换持久化 Kernel 并落盘新状态。"""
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
        """组装 Kernel 重置后的代次与影响范围响应。"""
        with self._state_lock:
            impact = (
                f"已重置工程持久化 Kernel（代次 {prev_gen} -> {self._kernel_generation}，"
                f"PID {prev_pid} -> {self._kernel_pid}）。原交互命名空间中的变量、函数和导入状态"
                "已清空；工程后端保持运行，工程文件、配置及独立后台任务边界不受影响。"
            )
            self._last_state_change = impact
            return {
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
        """停止活动后台任务、托管 Kernel 并删除当前工程的状态与连接文件。"""
        self._task_manager.shutdown_all()
        with self._lifecycle_lock:
            self._stopping = True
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

    def _send_json(self, status_code: int, payload: dict[str, object]) -> None:
        """编码并发送 UTF-8 JSON 响应体。"""
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error_json(self, status_code: int, code: str, message: str) -> None:
        """返回统一格式的结构化错误 JSON。"""
        self._send_json(
            status_code,
            {"ok": False, "error": {"code": code, "message": message}},
        )

    def _authorize(self) -> bool:
        """校验请求头中的 Bearer Token、工作区与后端标识。"""
        err = self.server.backend.verify_auth(
            self.headers.get("Authorization", ""),
            self.headers.get(WORKSPACE_HEADER, ""),
            self.headers.get(BACKEND_ID_HEADER, ""),
        )
        if err is None:
            return True
        self._send_error_json(err[0], err[1], err[2])
        return False

    def _read_json_body(self) -> dict[str, Any] | None:
        """按大小上限读取并解析请求 JSON 对象，失败时直接响应 400。"""
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_len = int(raw_len)
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "BAD_REQUEST", "无效的 Content-Length。")
            return None
        if content_len < 0 or content_len > MAX_REQUEST_BODY_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "BODY_TOO_LARGE",
                "请求体过大。",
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

    def _handle_get_runs(self) -> None:
        """处理 GET /v1/runs 只读列表请求。"""
        try:
            data = self.server.backend.list_runs_payload()
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _handle_get_run_detail(self, run_id: str) -> None:
        """处理 GET /v1/runs/<run_id> 只读详情请求。"""
        try:
            data = self.server.backend.get_run_payload(run_id)
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "RUN_NOT_FOUND", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _handle_get_tasks(self) -> None:
        """处理 GET /v1/tasks 列表请求。"""
        try:
            data = self.server.backend.list_tasks_payload()
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _handle_get_task_detail(self, task_id: str) -> None:
        """处理 GET /v1/tasks/<task_id> 详情请求。"""
        try:
            data = self.server.backend.get_task_payload(task_id)
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        except TaskNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "TASK_NOT_FOUND", str(exc))
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _handle_get_task_results(self, task_id: str, query_str: str) -> None:
        """处理 GET /v1/tasks/<task_id>/results 窗口结果查询请求。"""
        qs = parse_qs(query_str)
        limit: int | None = None
        if "limit" in qs and qs["limit"]:
            try:
                limit = int(qs["limit"][0])
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", "limit 必须为整数。")
                return
        try:
            data = self.server.backend.get_task_results_payload(task_id, limit=limit)
        except ProjectAuthorizationError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, exc.code, str(exc))
            return
        except TaskNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "TASK_NOT_FOUND", str(exc))
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def do_GET(self) -> None:
        """处理 GET /v1/status、运行查询与后台任务查询路由。"""
        if not self._authorize():
            return
        parsed = urlsplit(self.path)
        route = parsed.path
        if route == "/v1/status":
            self._send_json(HTTPStatus.OK, {"ok": True, "data": self.server.backend.status_dict()})
            return
        if route == "/v1/runs":
            self._handle_get_runs()
            return
        if route.startswith("/v1/runs/"):
            self._handle_get_run_detail(unquote(route[len("/v1/runs/") :]))
            return
        if route == "/v1/tasks":
            self._handle_get_tasks()
            return
        if route.startswith("/v1/tasks/"):
            tail = route[len("/v1/tasks/") :]
            if tail.endswith("/results"):
                task_id = unquote(tail[: -len("/results")])
                self._handle_get_task_results(task_id, parsed.query)
                return
            self._handle_get_task_detail(unquote(tail))
            return
        self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知接口路径。")

    def do_POST(self) -> None:
        """分发执行、脚本提交、后台任务控制、中断、重置与停机 POST 控制请求。"""
        if not self._authorize():
            return
        body = self._read_json_body()
        if body is None:
            return
        try:
            data = self._dispatch_post(body)
        except TaskNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "TASK_NOT_FOUND", str(exc))
            return
        except KeyError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知接口路径。")
            return
        except ProjectAuthorizationError as exc:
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

    def _dispatch_task_post(self, route: str, body: dict[str, Any]) -> dict[str, object]:
        """分发 /v1/tasks/* POST 后台任务提交与控制请求。"""
        backend = self.server.backend
        if route == "/v1/tasks/submit":
            return backend.submit_task(body)
        tail = route[len("/v1/tasks/") :]
        parts = tail.split("/")
        if len(parts) != 2:
            raise KeyError(route)
        task_id = unquote(parts[0])
        action = parts[1]
        if action == "pause":
            return backend.pause_task(task_id, body)
        if action == "resume":
            return backend.resume_task(task_id, body)
        if action == "confirm-recovery":
            return backend.confirm_task_recovery(task_id, body)
        if action == "stop":
            return backend.stop_task(task_id, body)
        raise KeyError(route)

    def _dispatch_post(self, body: dict[str, Any]) -> dict[str, object]:
        """按路径调用后端对应控制方法并返回响应 data 对象。"""
        backend = self.server.backend
        route = urlsplit(self.path).path
        if route == "/v1/kernel/execute":
            code = body.get("code")
            if not isinstance(code, str):
                raise ValueError("code 必须为字符串。")
            timeout = _parse_positive_timeout(body.get("timeout_s"), DEFAULT_EXECUTE_TIMEOUT_S)
            return backend.execute(code, timeout_s=timeout)
        if route == "/v1/runs/submit":
            return backend.submit_run(body)
        if route.startswith("/v1/tasks/"):
            return self._dispatch_task_post(route, body)
        if route == "/v1/kernel/interrupt":
            return backend.interrupt()
        if route == "/v1/kernel/restart":
            timeout = _parse_positive_timeout(body.get("timeout_s"), DEFAULT_START_TIMEOUT_S)
            return backend.restart(timeout_s=timeout)
        if route == "/v1/backend/stop":
            return backend.request_stop()
        raise KeyError(route)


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
