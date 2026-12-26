"""单工程隔离流式后台分析任务运行器（融合 T18 进程隔离、T17 缺失策略与 T15 快照固化）。"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from emberlab._task_worker import PROTO_FRAME_PREFIX
from emberlab.background_tasks import (
    BACKGROUND_TASK_SCHEMA_VERSION,
    TERMINAL_BACKGROUND_STATES,
    BackgroundTaskDetail,
    BackgroundTaskError,
    BackgroundTaskEvent,
    BackgroundTaskMode,
    BackgroundTaskResult,
    BackgroundTaskSourceKind,
    BackgroundTaskState,
    atomic_write_bytes,
    atomic_write_json,
    ensure_tasks_dir,
    serialize_window_for_worker,
    sha256_bytes,
    utc_now_iso,
)
from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.data import Batch, RecordingSource, load_recording
from emberlab.experiment import _compute_channel_statistics
from emberlab.isolation import (
    ExecutionPolicy,
    build_sanitized_kernel_env,
    create_windows_kill_on_close_job,
    redact_text,
)
from emberlab.kernel_backend import write_private_json_atomic
from emberlab.live_stream import LiveDataStream, open_live_stream
from emberlab.stream_resilience import (
    GapPolicy,
    LiveStreamTaskCoordinator,
    RecoveryConfirmationRequiredError,
    StreamPolicyConfig,
    TaskResultRecord,
    TaskStatusSnapshot,
)
from emberlab.window import DataStream, Window

MAX_TASK_EVENTS = 256
WORKER_STARTUP_TIMEOUT_S = 15.0

AuditCallback = Callable[..., None]


class _PersistentProcessSpawner:
    """用常驻单线程派生子进程，避免 Linux PR_SET_PDEATHSIG 因 HTTP 线程退出误杀。"""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[list[str], dict[str, Any], list[Any], threading.Event]] = (
            queue.Queue()
        )
        self._thread = threading.Thread(
            target=self._loop,
            name="emberlab-proc-spawner",
            daemon=True,
        )
        self._thread.start()

    def _loop(self) -> None:
        """在常驻线程内按序执行 subprocess.Popen 并回传结果或异常。"""
        while True:
            cmd, kwargs, box, done = self._queue.get()
            try:
                box.append(subprocess.Popen(cmd, **kwargs))
            except BaseException as exc:
                box.append(exc)
            finally:
                done.set()

    def spawn(self, cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        """将子进程创建委派给常驻线程执行，确保 Linux parent task 生命周期与后端进程一致。"""
        box: list[Any] = []
        done = threading.Event()
        self._queue.put((cmd, kwargs, box, done))
        done.wait()
        result = box[0]
        if isinstance(result, BaseException):
            raise result
        return result


_SPAWNER_LOCK = threading.Lock()
_SPAWNER_SINGLETON: _PersistentProcessSpawner | None = None


def spawn_persistent_subprocess(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
    """通过进程级常驻 spawner 线程派生受控任务子进程。"""
    global _SPAWNER_SINGLETON
    with _SPAWNER_LOCK:
        if _SPAWNER_SINGLETON is None:
            _SPAWNER_SINGLETON = _PersistentProcessSpawner()
        spawner = _SPAWNER_SINGLETON
    return spawner.spawn(cmd, **kwargs)


class TaskConflictError(RuntimeError):
    """任务当前状态与控制请求冲突时抛出（映射为 HTTP 409）。"""

    def __init__(self, message: str, *, code: str = "TASK_STATE_CONFLICT") -> None:
        super().__init__(message)
        self.code = code


class _TaskAbortedSignal(BaseException):
    """任务已收到停止指令时用于穿透 T17 协调器异常捕获并丢弃在途求值结果的内部控制信号。"""


class _WorkerEvalError(RuntimeError):
    """隔离工作子进程执行分析脚本失败时向协调器抛出的受控错误载体。"""

    def __init__(
        self,
        error: BackgroundTaskError,
        *,
        stdout: str = "",
        stderr: str = "",
        truncated: bool = False,
    ) -> None:
        super().__init__(f"{error.ename}: {error.evalue}")
        self.error = error
        self.stdout = stdout
        self.stderr = stderr
        self.truncated = truncated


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


def _copy_optional_project_file(src: Path, dst: Path) -> None:
    """将存在的工程普通配置文件复制到任务快照目录。"""
    if src.is_file() and not src.is_symlink():
        shutil.copyfile(src, dst)


def _describe_task_summary(
    *,
    name: str,
    mode: BackgroundTaskMode,
    state: BackgroundTaskState,
    result_count: int,
    is_stale: bool,
    stale_reason: str | None,
    last_error: str | None,
    pending_reconfirm: bool,
) -> str:
    """生成突出错误、待确认与过期提示的中文任务摘要。"""
    parts = [f"任务 {name}（{mode}）当前状态：{state}，已产出 {result_count} 份结果。"]
    if pending_reconfirm:
        parts.append("检测到断连或会话/固件边界变化，等待人工核对后显式确认恢复。")
    if is_stale:
        parts.append(f"【过期数据提示】{stale_reason or '结果已过期，禁止直接当作当前有效结论'}。")
    if last_error:
        parts.append(f"【错误提示】{last_error}")
    return " ".join(parts)


def _is_runtime_guard_error(err: BackgroundTaskError) -> bool:
    """判断异常是否由 T18 运行期 PEP 578 守卫拦截触发。"""
    if err.ename != "PermissionError":
        return False
    return any(key in err.evalue for key in ("越界", "禁止"))


class _IsolatedStreamWorkerClient:
    """管理单个分析任务专属的受控隔离子进程（emberlab._task_worker --mode stream_eval）。"""

    def __init__(
        self,
        *,
        workspace: Path,
        runtime_dir: Path,
        task_id: str,
        policy: ExecutionPolicy,
        extra_secrets: tuple[str, ...],
        payload_file: Path,
    ) -> None:
        self._workspace = workspace
        self._runtime_dir = runtime_dir
        self._task_id = task_id
        self._policy = policy
        self._extra_secrets = extra_secrets
        self._payload_file = payload_file
        self._io_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._job_handle: Any = None
        self._closed = False
        self.pid: int = 0

    def _spawn_process(self) -> subprocess.Popen[str]:
        """按 T18 脱敏环境与资源限额参数启动独立窗口求值子进程。"""
        env = build_sanitized_kernel_env(self._runtime_dir, limits=self._policy.limits)
        cmd = [
            sys.executable,
            "-m",
            "emberlab._task_worker",
            "--mode",
            "stream_eval",
            "--workspace",
            str(self._workspace),
            "--runtime-dir",
            str(self._runtime_dir),
            "--task-id",
            self._task_id,
            "--payload-file",
            str(self._payload_file),
            "--parent-pid",
            str(os.getpid()),
            "--max-output-chars",
            str(self._policy.limits.max_output_chars),
            "--max-artifact-bytes",
            str(self._policy.limits.max_artifact_bytes),
            "--max-memory-mb",
            str(self._policy.limits.max_memory_mb or 0),
            "--max-cpu-time-s",
            str(self._policy.limits.max_cpu_time_s or 0),
        ]
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self._workspace),
            "env": env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        return spawn_persistent_subprocess(cmd, **popen_kwargs)

    def _redact_error_dict(self, raw: Mapping[str, Any]) -> BackgroundTaskError:
        """对子进程回传的结构化异常执行二次凭据脱敏。"""
        raw_tb = raw.get("traceback")
        tb_lines = tuple(
            redact_text(str(line), extra_secrets=self._extra_secrets, workspace=self._workspace)
            for line in (raw_tb if isinstance(raw_tb, list) else [])
        )
        return BackgroundTaskError(
            ename=str(raw.get("ename") or "Exception"),
            evalue=redact_text(
                str(raw.get("evalue") or ""),
                extra_secrets=self._extra_secrets,
                workspace=self._workspace,
            ),
            traceback=tb_lines,
            occurred_at=str(raw.get("occurred_at") or utc_now_iso()),
        )

    def _decode_protocol_frame(self, raw_line: str, *, context: str) -> dict[str, Any]:
        """校验私有协议帧头并解析严格 JSON 对象，任何错位或非 JSON 均转为结构化协议错误。"""
        stripped = raw_line.strip()
        if not stripped.startswith(PROTO_FRAME_PREFIX):
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerProtocolError",
                    evalue=f"{context}收到非法协议帧（缺少帧头标识）。",
                    occurred_at=utc_now_iso(),
                )
            )
        body = stripped[len(PROTO_FRAME_PREFIX) :]
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerProtocolError",
                    evalue=f"{context}协议 JSON 解析失败：{exc}",
                    occurred_at=utc_now_iso(),
                )
            ) from exc
        if not isinstance(parsed, dict):
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerProtocolError",
                    evalue=f"{context}返回了非对象协议响应。",
                    occurred_at=utc_now_iso(),
                )
            )
        return parsed

    def _read_handshake_line(self, proc: subprocess.Popen[str]) -> dict[str, Any]:
        """在限定时间内读取子进程启动就绪握手协议帧。"""
        result_box: list[str] = []

        def _reader() -> None:
            if proc.stdout is None:
                return
            with contextlib.suppress(OSError, ValueError):
                result_box.append(proc.stdout.readline())

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()
        reader.join(timeout=WORKER_STARTUP_TIMEOUT_S)
        if reader.is_alive():
            self.close()
            raise RuntimeError(f"隔离分析子进程启动握手超时（>{WORKER_STARTUP_TIMEOUT_S:.1f}s）。")
        line = result_box[0].strip() if result_box else ""
        if not line:
            code = proc.poll()
            self.close()
            raise RuntimeError(f"隔离分析子进程在就绪前意外退出（退出码 {code}）。")
        try:
            return self._decode_protocol_frame(line, context="子进程启动握手")
        except _WorkerEvalError as exc:
            self.close()
            raise RuntimeError(exc.error.evalue) from exc

    def start(self) -> int:
        """启动隔离子进程并完成脚本编译与守卫就绪握手，失败时清理进程并抛错。"""
        proc = self._spawn_process()
        self._proc = proc
        self._job_handle = create_windows_kill_on_close_job(proc.pid)
        self.pid = proc.pid
        handshake = self._read_handshake_line(proc)
        _unlink_regular_file(self._payload_file)
        if handshake.get("ready") is True:
            return self.pid
        raw_err = handshake.get("error")
        err_obj = (
            self._redact_error_dict(raw_err)
            if isinstance(raw_err, Mapping)
            else BackgroundTaskError(
                ename="WorkerInitError",
                evalue="隔离分析子进程初始化失败。",
                occurred_at=utc_now_iso(),
            )
        )
        self.close()
        raise _WorkerEvalError(err_obj)

    def _send_and_read_response(self, payload: Mapping[str, object]) -> dict[str, Any]:
        """在持 I/O 锁下发送单条 EVAL JSON 行并读取对应响应行。"""
        proc = self._proc
        if self._closed or proc is None or proc.stdin is None or proc.stdout is None:
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerClosedError",
                    evalue="隔离分析子进程已关闭。",
                    occurred_at=utc_now_iso(),
                )
            )
        line = json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
            raw_resp = proc.stdout.readline()
        except OSError as exc:
            code = proc.poll()
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerCrashedError",
                    evalue=f"隔离分析子进程通信中断（退出码 {code}）：{exc}",
                    occurred_at=utc_now_iso(),
                )
            ) from exc

        if not raw_resp.strip():
            code = proc.poll()
            raise _WorkerEvalError(
                BackgroundTaskError(
                    ename="WorkerCrashedError",
                    evalue=f"隔离分析子进程意外退出（退出码 {code}）。",
                    occurred_at=utc_now_iso(),
                )
            )
        return self._decode_protocol_frame(raw_resp, context="隔离分析子进程")

    def evaluate_window(
        self,
        window: Window,
        *,
        reset_state: bool = False,
    ) -> tuple[dict[str, object] | None, str, str, bool]:
        """在隔离子进程内对指定窗口求值，返回 (custom_output, stdout, stderr, truncated)。"""
        req = {
            "cmd": "EVAL",
            "req_id": uuid.uuid4().hex[:10],
            "window": serialize_window_for_worker(window),
            "reset_state": reset_state,
        }
        with self._io_lock:
            resp = self._send_and_read_response(req)

        stdout = redact_text(
            str(resp.get("stdout") or ""),
            extra_secrets=self._extra_secrets,
            workspace=self._workspace,
        )
        stderr = redact_text(
            str(resp.get("stderr") or ""),
            extra_secrets=self._extra_secrets,
            workspace=self._workspace,
        )
        truncated = bool(resp.get("truncated", False))
        if resp.get("ok") is True:
            raw_out = resp.get("custom_output")
            custom = dict(raw_out) if isinstance(raw_out, Mapping) else None
            return (custom, stdout, stderr, truncated)

        raw_err = resp.get("error")
        err_obj = (
            self._redact_error_dict(raw_err)
            if isinstance(raw_err, Mapping)
            else BackgroundTaskError(
                ename="WorkerEvalError",
                evalue="任务脚本执行失败。",
                occurred_at=utc_now_iso(),
            )
        )
        raise _WorkerEvalError(err_obj, stdout=stdout, stderr=stderr, truncated=truncated)

    def _terminate_proc(self, proc: subprocess.Popen[str]) -> None:
        """依次尝试优雅 STOP、terminate 与 kill 彻底终止子进程。"""
        if proc.poll() is None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.write(json.dumps({"cmd": "STOP"}) + "\n")
                proc.stdin.flush()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.8)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)

    def _close_pipe_safe(self, stream: Any) -> None:
        """忽略关闭异常并安全释放子进程标准管道。"""
        if stream is None:
            return
        with contextlib.suppress(OSError):
            stream.close()

    def close(self) -> None:
        """无条件终止隔离子进程并回收管道、载荷文件与 Windows Job 句柄。"""
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            self._terminate_proc(proc)
            self._close_pipe_safe(proc.stdin)
            self._close_pipe_safe(proc.stdout)
        _unlink_regular_file(self._payload_file)
        _close_windows_handle(self._job_handle)
        self._job_handle = None


def prepare_task_snapshots(
    *,
    workspace: Path,
    task_id: str,
    code_bytes: bytes,
    user_config: Mapping[str, object],
) -> tuple[Path, str, str]:
    """在 runs_dir/tasks/<task_id>/snapshot 下固化提交时刻代码、配置与工程 TOML 快照。"""
    tasks_root = ensure_tasks_dir(workspace)
    task_dir = tasks_root / task_id
    snap_dir = task_dir / "snapshot"
    snap_dir.mkdir(parents=True, exist_ok=False)

    code_text = code_bytes.decode("utf-8")
    code_sha = sha256_bytes(code_bytes)
    atomic_write_bytes(snap_dir / "code.py", code_bytes)
    atomic_write_json(snap_dir / "config.json", dict(user_config))

    project_dir = workspace / "emberlab"
    _copy_optional_project_file(project_dir / "lab.toml", snap_dir / "lab.toml")
    _copy_optional_project_file(project_dir / "channels.toml", snap_dir / "channels.toml")
    return (task_dir, code_text, code_sha)


class StreamBackgroundTask:
    """单工程托管的隔离并行分析任务（支持 snapshot/rolling/cumulative、T17 策略与 T15 快照）。"""

    def __init__(
        self,
        *,
        task_id: str,
        name: str,
        mode: BackgroundTaskMode,
        source_kind: BackgroundTaskSourceKind,
        workspace: Path,
        runtime_dir: Path,
        project_name: str,
        task_dir: Path,
        backend_id: str,
        policy: ExecutionPolicy,
        extra_secrets: tuple[str, ...],
        gap_policy: GapPolicy,
        batch_size: int,
        window_size: int | None,
        start_time: float | None,
        end_time: float | None,
        batch_interval_s: float,
        stale_after_s: float | None,
        poll_interval_s: float,
        pull_timeout_ms: int,
        channels: tuple[str, ...],
        source_script_path: str | None,
        code_text: str,
        code_sha256: str,
        user_config: dict[str, object],
        input_path: str | None,
        input_abs_path: Path | None,
        bridge_instance: str | None,
        max_results: int,
        on_audit: AuditCallback | None = None,
    ) -> None:
        self.task_id = task_id
        self.name = name
        self.mode = mode
        self.source_kind = source_kind
        self.workspace = workspace
        self.runtime_dir = runtime_dir
        self.project_name = project_name
        self.task_dir = task_dir
        self.artifact_rel = Path(
            os.path.relpath(str(task_dir / "metadata.json"), str(workspace))
        ).as_posix()
        self.backend_id = backend_id
        self._policy = policy
        self._extra_secrets = extra_secrets
        self.gap_policy = gap_policy
        self.batch_size = batch_size
        self.window_size = window_size
        self.start_time = start_time
        self.end_time = end_time
        self.batch_interval_s = batch_interval_s
        self.stale_after_s = stale_after_s
        self.poll_interval_s = poll_interval_s
        self.pull_timeout_ms = pull_timeout_ms
        self.channels = channels
        self.source_script_path = source_script_path
        self.code_text = code_text
        self.code_sha256 = code_sha256
        self.user_config = user_config
        self.input_path = input_path
        self._input_abs_path = input_abs_path
        self.bridge_instance = bridge_instance
        self.max_results = max_results
        self._on_audit = on_audit

        self._lock = threading.RLock()
        self._pull_lock = threading.Lock()
        self._wake = threading.Event()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._shutdown_requested = False
        self._pending_coord_pause: str | None = None
        self._pending_coord_resume = False
        self._thread: threading.Thread | None = None
        self._worker: _IsolatedStreamWorkerClient | None = None
        self._coordinator: LiveStreamTaskCoordinator | None = None
        self._coord_task_id: str | None = None

        now_iso = utc_now_iso()
        self._created_at = now_iso
        self._updated_at = now_iso
        self._finished_at: str | None = None
        self._state: BackgroundTaskState = "running"
        self._pause_reason: str | None = None
        self._session_id: str | None = None
        self._firmware: str | None = None
        self._segment_id: str | None = None
        self._segment_count = 0
        self._quality_flags: tuple[str, ...] = ()
        self._is_stale = False
        self._stale_reason: str | None = None
        self._coverage: float | None = None
        self._coverage_computable = False
        self._last_valid_sample_time: float | None = None
        self._last_valid_result_at: str | None = None
        self._last_valid_result_id: str | None = None
        self._backlog: dict[str, object] | None = None
        self._skipped_ranges: list[dict[str, object]] = []
        self._backfill_attempts: list[dict[str, object]] = []
        self._gap_events: list[dict[str, object]] = []
        self._segments: list[dict[str, object]] = []
        self._confirmations: list[dict[str, object]] = []
        self._pending_confirmation: dict[str, object] | None = None
        self._error: BackgroundTaskError | None = None
        self._last_error: str | None = None
        self._captured_error: BackgroundTaskError | None = None
        self._last_eval_io: tuple[str, str, bool] = ("", "", False)
        self._events: list[BackgroundTaskEvent] = [
            BackgroundTaskEvent(
                timestamp=now_iso,
                kind="task_submitted",
                message=(
                    f"已提交隔离后台任务（mode={mode}，source={source_kind}，"
                    f"gap_policy={gap_policy}，sha256={code_sha256[:12]}）。"
                ),
            )
        ]
        self._results: list[BackgroundTaskResult] = []
        self._result_seq = 0
        self._seen_coord_results = 0

        # cumulative 分段累计范围追踪（分段切换后自动重置，严禁跨会话静默拼接）
        self._cum_segment_id: str | None = None
        self._cum_first_time: float | None = None
        self._cum_last_time: float | None = None
        self._cum_sample_count = 0
        self._cum_valid_count = 0
        self._cum_batch_count = 0
        self._pending_reset_state = False

    @property
    def status(self) -> BackgroundTaskState:
        """返回当前任务运行状态。"""
        with self._lock:
            return self._state

    @property
    def is_active(self) -> bool:
        """判断任务是否仍占用工程并发任务配额（非终态即视为活跃）。"""
        with self._lock:
            return self._state not in TERMINAL_BACKGROUND_STATES

    @property
    def pid(self) -> int:
        """返回专属隔离工作子进程 PID（未启动或已退出时返回原 PID 或 0）。"""
        return 0 if self._worker is None else self._worker.pid

    def _safe_text(self, text: str) -> str:
        """对事件与诊断消息执行工程级凭据与外部路径脱敏。"""
        return redact_text(text, extra_secrets=self._extra_secrets, workspace=self.workspace)

    def _emit_audit(
        self,
        event_type: str,
        *,
        outcome: str,
        code: str,
        summary: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """向工程审计日志记录脱敏事件。"""
        if self._on_audit is None:
            return
        self._on_audit(
            event_type,
            outcome=outcome,
            code=code,
            target=self.source_script_path or self.task_id,
            summary=summary,
            details=details,
        )

    def _record_event_unlocked(self, kind: str, message: str, *, actor: str = "system") -> None:
        """在持锁状态下追加有界脱敏任务事件。"""
        self._events.append(
            BackgroundTaskEvent(
                timestamp=utc_now_iso(),
                kind=kind,
                message=self._safe_text(message),
                actor=actor,
            )
        )
        if len(self._events) > MAX_TASK_EVENTS:
            self._events = self._events[-MAX_TASK_EVENTS:]

    def _reset_cumulative_tracker_unlocked(self, segment_id: str | None) -> None:
        """重置当前分段的累积范围统计并标记下一次求值清空子进程累计状态。"""
        self._cum_segment_id = segment_id
        self._cum_first_time = None
        self._cum_last_time = None
        self._cum_sample_count = 0
        self._cum_valid_count = 0
        self._cum_batch_count = 0
        self._pending_reset_state = True

    def _update_cumulative_bounds_unlocked(
        self,
        segment_id: str,
        step_range: tuple[float, float] | None,
        sample_count: int,
        valid_count: int,
        batch_count: int,
    ) -> tuple[tuple[float, float] | None, int, int, int]:
        """按分段推进 cumulative 范围，返回 (time_range, samples, valid, batches)。"""
        if self._cum_segment_id is None:
            self._cum_segment_id = segment_id
        elif self._cum_segment_id != segment_id:
            self._reset_cumulative_tracker_unlocked(segment_id)
        if step_range is not None:
            self._cum_first_time = (
                step_range[0]
                if self._cum_first_time is None
                else min(self._cum_first_time, step_range[0])
            )
            self._cum_last_time = (
                step_range[1]
                if self._cum_last_time is None
                else max(self._cum_last_time, step_range[1])
            )
        self._cum_sample_count += sample_count
        self._cum_valid_count += valid_count
        self._cum_batch_count += max(1, batch_count)
        cum_range = (
            (self._cum_first_time, self._cum_last_time)
            if self._cum_first_time is not None and self._cum_last_time is not None
            else step_range
        )
        return (
            cum_range,
            self._cum_sample_count,
            self._cum_valid_count,
            self._cum_batch_count,
        )

    def _append_result_unlocked(self, result: BackgroundTaskResult) -> None:
        """在持锁状态下追加结果并更新最后有效结果时间戳。"""
        self._results.append(result)
        if len(self._results) > self.max_results:
            self._results = self._results[-self.max_results :]
        if result.last_valid_sample_time is not None:
            self._last_valid_sample_time = result.last_valid_sample_time
        if result.last_valid_result_at is not None:
            self._last_valid_result_at = result.last_valid_result_at
            self._last_valid_result_id = result.result_id

    def _build_detail_unlocked(self) -> BackgroundTaskDetail:
        """在持锁状态下构建不可变 BackgroundTaskDetail 快照。"""
        latest = self._results[-1] if self._results else None
        summary = _describe_task_summary(
            name=self.name,
            mode=self.mode,
            state=self._state,
            result_count=self._result_seq,
            is_stale=self._is_stale,
            stale_reason=self._stale_reason,
            last_error=self._last_error,
            pending_reconfirm=self._pending_confirmation is not None,
        )
        return BackgroundTaskDetail(
            schema_version=BACKGROUND_TASK_SCHEMA_VERSION,
            task_id=self.task_id,
            name=self.name,
            kind="background_analysis",
            mode=self.mode,
            source_kind=self.source_kind,
            state=self._state,
            pause_reason=self._pause_reason,
            workspace=self.workspace,
            project_name=self.project_name,
            task_dir=self.task_dir,
            artifact_path=self.artifact_rel,
            backend_id=self.backend_id,
            pid=self.pid,
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            window_size=self.window_size,
            stale_after_s=self.stale_after_s,
            channels=self.channels,
            source_script_path=self.source_script_path,
            code_snapshot_file="snapshot/code.py",
            code_sha256=self.code_sha256,
            config_snapshot_file="snapshot/config.json",
            user_config=dict(self.user_config),
            input_path=self.input_path,
            created_at=self._created_at,
            updated_at=self._updated_at,
            finished_at=self._finished_at,
            session_id=self._session_id,
            firmware=self._firmware,
            segment_id=self._segment_id,
            segment_count=self._segment_count,
            result_count=self._result_seq,
            quality_flags=self._quality_flags,
            is_stale=self._is_stale,
            stale_reason=self._stale_reason,
            coverage=self._coverage,
            coverage_computable=self._coverage_computable,
            last_valid_sample_time=self._last_valid_sample_time,
            last_valid_result_at=self._last_valid_result_at,
            last_valid_result_id=self._last_valid_result_id,
            backlog=None if self._backlog is None else dict(self._backlog),
            skipped_ranges=tuple(dict(item) for item in self._skipped_ranges),
            backfill_attempts=tuple(dict(item) for item in self._backfill_attempts),
            gap_events=tuple(dict(item) for item in self._gap_events),
            segments=tuple(dict(item) for item in self._segments),
            confirmations=tuple(dict(item) for item in self._confirmations),
            pending_confirmation=(
                None if self._pending_confirmation is None else dict(self._pending_confirmation)
            ),
            error=self._error,
            last_error=self._last_error,
            latest_result=latest,
            events=tuple(self._events),
            summary=summary,
        )

    def _persist_unlocked(self) -> None:
        """将当前脱敏任务元数据与结果列表原子落盘到受控 runs_dir/tasks/<task_id>/。"""
        detail = self._build_detail_unlocked()
        atomic_write_json(self.task_dir / "metadata.json", detail.to_dict())
        atomic_write_json(
            self.task_dir / "results.json",
            {
                "schema_version": BACKGROUND_TASK_SCHEMA_VERSION,
                "task_id": self.task_id,
                "result_count": self._result_seq,
                "results": [item.to_dict() for item in self._results],
            },
        )

    def _start_worker_process(self) -> None:
        """写入私有载荷并拉起受 T18 守卫保护的专属隔离求值子进程。"""
        tasks_rt = self.runtime_dir / "tasks"
        tasks_rt.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(tasks_rt, 0o700)
        payload_file = tasks_rt / f"{self.task_id}.stream.payload.json"
        snapshot_path = self.task_dir / "snapshot" / "code.py"
        write_private_json_atomic(
            payload_file,
            {
                "code": self.code_text,
                "filename": str(snapshot_path),
                "task_mode": self.mode,
                "config": dict(self.user_config),
                "task_id": self.task_id,
            },
        )
        worker = _IsolatedStreamWorkerClient(
            workspace=self.workspace,
            runtime_dir=self.runtime_dir,
            task_id=self.task_id,
            policy=self._policy,
            extra_secrets=self._extra_secrets,
            payload_file=payload_file,
        )
        try:
            worker.start()
        except _WorkerEvalError as exc:
            if _is_runtime_guard_error(exc.error):
                self._emit_audit(
                    "runtime_guard_rejected",
                    outcome="rejected",
                    code="RUNTIME_GUARD_REJECTED",
                    summary=exc.error.evalue,
                    details={"task_id": self.task_id},
                )
            raise ValueError(f"{exc.error.ename}: {exc.error.evalue}") from exc
        self._worker = worker

    def _is_aborted_locked_check(self) -> bool:
        """判断当前任务是否已进入停止流程。"""
        with self._lock:
            return self._shutdown_requested or self._state == "stopped"

    def _check_pause_commit_gate(self) -> bool:
        """检查当前任务是否仍在暂停等待态；若已停止立即抛出中止信号。"""
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                raise _TaskAbortedSignal("任务已停止，丢弃在途求值结果。")
            return self._state == "paused"

    def _wait_if_paused_before_commit(self) -> None:
        """在提交在途求值结果前冻结暂停态并在停止时立即丢弃结果。"""
        while self._check_pause_commit_gate():
            self._resume_event.wait(timeout=0.05)

    def _eval_window_in_worker(self, window: Window) -> Mapping[str, object]:
        """将单个冻结窗口发往隔离子进程计算；暂停时冻结提交，停止时丢弃在途结果与强杀错误。"""
        if self._is_aborted_locked_check():
            raise _TaskAbortedSignal("任务已停止，跳过窗口求值。")
        worker = self._worker
        if worker is None:
            raise _TaskAbortedSignal("工作进程已释放。")
        with self._lock:
            reset_flag = self._pending_reset_state
            self._pending_reset_state = False
        try:
            custom_out, stdout, stderr, truncated = worker.evaluate_window(
                window,
                reset_state=reset_flag,
            )
        except _WorkerEvalError as exc:
            if self._is_aborted_locked_check():
                raise _TaskAbortedSignal("任务已停止，忽略终止子进程产生的退出错误。") from None
            with self._lock:
                self._captured_error = exc.error
                self._last_eval_io = (exc.stdout, exc.stderr, exc.truncated)
            if _is_runtime_guard_error(exc.error):
                self._emit_audit(
                    "runtime_guard_rejected",
                    outcome="rejected",
                    code="RUNTIME_GUARD_REJECTED",
                    summary=exc.error.evalue,
                    details={"task_id": self.task_id},
                )
            raise

        self._wait_if_paused_before_commit()
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                raise _TaskAbortedSignal("任务已停止，丢弃在途求值结果。")
            self._last_eval_io = (stdout, stderr, truncated)
        return {} if custom_out is None else custom_out

    def _convert_coord_result_unlocked(
        self,
        rec: TaskResultRecord,
        *,
        sequence: int,
    ) -> BackgroundTaskResult:
        """将 T17 协调器产出的 TaskResultRecord 转为持久化 BackgroundTaskResult。"""
        stats_dict = {cid: stat.to_dict() for cid, stat in rec.statistics.items()}
        custom = None if rec.custom_output is None else dict(rec.custom_output)
        stdout, stderr, truncated = self._last_eval_io
        self._last_eval_io = ("", "", False)
        step_range = rec.time_range
        time_range = step_range
        cum_range: tuple[float, float] | None = None
        cum_samples: int | None = None
        cum_valid: int | None = None
        cum_batches: int | None = None
        if self.mode == "cumulative":
            cum_range, cum_samples, cum_valid, cum_batches = (
                self._update_cumulative_bounds_unlocked(
                    rec.segment_id,
                    step_range,
                    rec.sample_count,
                    rec.valid_count,
                    len(rec.batch_seqs),
                )
            )
            time_range = cum_range

        return BackgroundTaskResult(
            result_id=rec.result_id,
            task_id=self.task_id,
            sequence=sequence,
            mode=self.mode,
            segment_id=rec.segment_id,
            session_id=rec.session_id,
            firmware=rec.firmware,
            clock_source=rec.clock_source,
            time_unit=rec.time_unit,
            window_snapshot_id=rec.window_snapshot_id,
            batch_seqs=rec.batch_seqs,
            time_range=time_range,
            step_time_range=step_range,
            cumulative_time_range=cum_range,
            sample_count=rec.sample_count,
            valid_count=rec.valid_count,
            missing_count=rec.missing_count,
            cumulative_sample_count=cum_samples,
            cumulative_valid_count=cum_valid,
            cumulative_batch_count=cum_batches,
            coverage=rec.coverage,
            coverage_computable=rec.coverage_computable,
            quality_flags=tuple(str(flag) for flag in rec.quality_flags),
            is_stale=rec.is_stale,
            last_valid_sample_time=rec.last_valid_sample_time,
            last_valid_result_at=rec.last_valid_result_at,
            statistics=stats_dict,
            custom_output=custom,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            diagnostics=rec.diagnostics,
            created_at=rec.created_at or utc_now_iso(),
        )

    def _fallback_error_from_last_error_unlocked(self) -> None:
        """当非停止任务在协调器进入 failed 但未记录结构化 error 时，补齐脱敏故障对象与事件。"""
        if self._state != "failed" or self._error is not None:
            return
        raw_msg = self._last_error or "后台任务执行失败。"
        ename, _, evalue = raw_msg.partition(":")
        self._error = BackgroundTaskError(
            ename=ename.strip() or "TaskExecutionError",
            evalue=self._safe_text(evalue.strip() if evalue else raw_msg),
            occurred_at=utc_now_iso(),
        )
        self._last_error = f"{self._error.ename}: {self._error.evalue}"
        self._finished_at = self._error.occurred_at
        self._record_event_unlocked("task_failed", f"任务脚本执行异常：{self._last_error}")

    def _sync_from_coordinator_unlocked(self) -> bool:
        """在调用方已持有 _pull_lock 且持 _lock 前提下同步 T17 协调器状态与新结果。"""
        if self._coordinator is None or self._coord_task_id is None:
            return False
        if self._shutdown_requested or self._state in ("stopped", "completed"):
            return False
        snap: TaskStatusSnapshot = self._coordinator.task_status(self._coord_task_id)
        all_results = self._coordinator.task_results(self._coord_task_id)
        changed = False

        if self._state != "paused" and len(all_results) > self._seen_coord_results:
            for item in all_results[self._seen_coord_results :]:
                self._result_seq += 1
                converted = self._convert_coord_result_unlocked(item, sequence=self._result_seq)
                self._append_result_unlocked(converted)
            self._seen_coord_results = len(all_results)
            changed = True

        prev_marker = (
            self._state,
            self._pause_reason,
            self._is_stale,
            self._stale_reason,
            self._last_error,
            self._segment_id,
            self._pending_confirmation is not None,
        )
        if self._state not in ("paused", "completed", "stopped"):
            self._state = snap.task_state
            self._pause_reason = snap.pause_reason
        self._session_id = snap.session_id
        self._firmware = snap.firmware
        self._segment_id = snap.segment_id
        self._segment_count = snap.segment_count
        self._quality_flags = tuple(str(f) for f in snap.quality_flags)
        self._is_stale = snap.is_stale
        self._stale_reason = snap.stale_reason
        self._coverage = snap.coverage
        self._coverage_computable = snap.coverage_computable
        if snap.last_valid_sample_time is not None:
            self._last_valid_sample_time = snap.last_valid_sample_time
        if snap.last_valid_result_at is not None:
            self._last_valid_result_at = snap.last_valid_result_at
        if snap.last_valid_result_id is not None:
            self._last_valid_result_id = snap.last_valid_result_id
        self._backlog = snap.backlog.to_dict()
        self._skipped_ranges = [item.to_dict() for item in snap.skipped_ranges]
        self._backfill_attempts = [item.to_dict() for item in snap.backfill_attempts]
        self._gap_events = [item.to_dict() for item in snap.gap_events]
        self._segments = [seg.to_dict() for seg in self._coordinator.segments]
        self._confirmations = [rec.to_dict() for rec in self._coordinator.recovery_records]
        self._pending_confirmation = (
            None if snap.pending_confirmation is None else snap.pending_confirmation.to_dict()
        )
        if snap.last_error is not None:
            self._last_error = self._safe_text(snap.last_error)
        if self._captured_error is not None and self._error is None:
            self._error = self._captured_error
            self._last_error = f"{self._error.ename}: {self._error.evalue}"
            self._finished_at = self._captured_error.occurred_at
            self._record_event_unlocked("task_failed", f"任务脚本执行异常：{self._last_error}")
        self._fallback_error_from_last_error_unlocked()

        curr_marker = (
            self._state,
            self._pause_reason,
            self._is_stale,
            self._stale_reason,
            self._last_error,
            self._segment_id,
            self._pending_confirmation is not None,
        )
        if curr_marker != prev_marker:
            changed = True
            self._updated_at = utc_now_iso()
        return changed

    def _close_coordinator_safe(self, coord: LiveStreamTaskCoordinator | None) -> None:
        """安全关闭 T17 协调器并释放独立订阅（不停止上游原有采样）。"""
        if coord is None:
            return
        with contextlib.suppress(Exception):
            coord.close()

    def _close_worker_safe(self) -> None:
        """安全关闭当前任务专属的隔离子进程。"""
        if self._worker is None:
            return
        self._worker.close()

    def start_live(self, *, expected_session_id: str | None) -> BackgroundTaskDetail:
        """同步启动隔离子进程、建立 T17 实时协调器并拉起后台拉取循环。"""
        self._start_worker_process()
        effective_window_size = None if self.mode == "cumulative" else self.window_size
        policy_cfg = StreamPolicyConfig(
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            window_size=effective_window_size,
            stale_after_s=self.stale_after_s,
        )
        probe = EmberProbeBridgeProbe(instance=self.bridge_instance)
        try:
            stream = open_live_stream(
                channels=list(self.channels),
                workspace=self.workspace,
                expected_session_id=expected_session_id,
                consumer_id=f"emberlab-{self.task_id}",
                probe=probe,
            )
        except Exception:
            self._close_worker_safe()
            raise

        try:
            coord = LiveStreamTaskCoordinator(stream)
            inner_id = coord.register_task(
                self.name,
                policy_cfg,
                task_id=self.task_id,
                analyzer=self._eval_window_in_worker,
            )
            with self._lock:
                self._coordinator = coord
                self._coord_task_id = inner_id
                self._sync_from_coordinator_unlocked()
                self._persist_unlocked()
                detail = self._build_detail_unlocked()
        except Exception:
            with contextlib.suppress(Exception):
                stream.close()
            self._close_worker_safe()
            raise

        worker_thread = threading.Thread(
            target=self._run_live_loop,
            name=f"emberlab-bg-{self.task_id}",
            daemon=True,
        )
        self._thread = worker_thread
        worker_thread.start()
        return detail

    def _sync_and_persist_if_changed_unlocked(self) -> None:
        """在持锁状态下同步协调器状态并在变更时原子落盘。"""
        if self._sync_from_coordinator_unlocked():
            self._persist_unlocked()

    def _apply_pending_coord_transitions_locked(self) -> None:
        """在持有 _pull_lock 下补齐暂停/恢复控制到 T17 协调器，确保协调器单线程串行访问。"""
        coord = self._coordinator
        cid = self._coord_task_id
        if coord is None or cid is None:
            return
        with self._lock:
            pause_reason = self._pending_coord_pause
            do_resume = self._pending_coord_resume
            self._pending_coord_pause = None
            self._pending_coord_resume = False
        if pause_reason is not None:
            with contextlib.suppress(Exception):
                coord.pause_task(cid, reason=pause_reason)
        if do_resume:
            with contextlib.suppress(Exception):
                coord.resume_task(cid)

    def _try_sync_coordinator_nonblocking(self) -> None:
        """尝试非阻塞获取 _pull_lock 同步 T17 协调器状态，避免与拉取线程并发读写撕裂。"""
        if self._coordinator is None:
            return
        if not self._pull_lock.acquire(blocking=False):
            return
        try:
            self._apply_pending_coord_transitions_locked()
            with self._lock:
                self._sync_and_persist_if_changed_unlocked()
        finally:
            self._pull_lock.release()

    def _check_before_pull(self) -> str:
        """检查当前任务是否应停止循环、空转刷新过期状态或执行单步拉取。"""
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                return "stop"
            if self._coordinator is None:
                return "stop"
            if self._state in ("paused", "awaiting_reconfirm"):
                return "wait"
            return "pull"

    def _complete_snapshot_if_ready_unlocked(self) -> bool:
        """快照模式产出首份有效结果后立即结束任务并返回 True。"""
        if self.mode != "snapshot" or self._result_seq < 1 or self._state != "running":
            return False
        self._state = "completed"
        self._finished_at = utc_now_iso()
        self._updated_at = self._finished_at
        self._record_event_unlocked("task_completed", "快照任务已固定输入范围并完成分析。")
        return True

    def _record_loop_failure(self, exc: Exception) -> None:
        """记录拉取循环未预期异常并将任务转入 failed 终态落盘。"""
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                return
            err_obj = BackgroundTaskError(
                ename=type(exc).__name__,
                evalue=self._safe_text(str(exc)),
                occurred_at=utc_now_iso(),
            )
            self._error = err_obj
            self._last_error = f"{err_obj.ename}: {err_obj.evalue}"
            self._state = "failed"
            self._finished_at = err_obj.occurred_at
            self._updated_at = self._finished_at
            self._record_event_unlocked("task_failed", f"后台拉取循环异常：{self._last_error}")
            self._persist_unlocked()

    def _sync_after_step_pull(self) -> bool:
        """单步拉取完成后在持状态锁下同步协调器与快照完成态，返回是否继续循环。"""
        with self._lock:
            changed = self._sync_from_coordinator_unlocked()
            if self._complete_snapshot_if_ready_unlocked():
                changed = True
            if changed:
                self._persist_unlocked()
            return not self._shutdown_requested and self._state not in TERMINAL_BACKGROUND_STATES

    def _step_pull_once_locked(self) -> bool:
        """在持拉取锁下执行单步协调器拉取并同步结果，返回 False 表示应结束循环。"""
        with self._pull_lock:
            self._apply_pending_coord_transitions_locked()
            coord = self._coordinator
            if coord is None or self._shutdown_requested:
                return False
            if self.status != "running":
                self._sync_and_persist_locked()
                return True
            coord.step_pull(timeout_ms=self.pull_timeout_ms)
            self._apply_pending_coord_transitions_locked()
            return self._sync_after_step_pull()

    def _sync_and_persist_locked(self) -> None:
        """在持状态锁下同步协调器状态并在发生变更时原子落盘。"""
        with self._lock:
            self._sync_and_persist_if_changed_unlocked()

    def _run_live_step_once(self) -> bool:
        """执行单步实时拉取与状态同步（全程在 _pull_lock 下串行访问 T17 协调器）。"""
        decision = self._check_before_pull()
        if decision == "stop":
            return False
        if decision == "wait":
            self._try_sync_coordinator_nonblocking()
            return True

        try:
            return self._step_pull_once_locked()
        except _TaskAbortedSignal:
            return False
        except RecoveryConfirmationRequiredError:
            self._try_sync_coordinator_nonblocking()
            return True
        except Exception as exc:
            self._record_loop_failure(exc)
            return False

    def _cleanup_live_loop(self) -> None:
        """实时拉取线程退出时按终态在 _pull_lock 下安全释放订阅与隔离子进程。"""
        with self._lock:
            is_terminal = self._state in TERMINAL_BACKGROUND_STATES
            coord = self._coordinator
        if is_terminal:
            with self._pull_lock:
                self._close_coordinator_safe(coord)
            self._close_worker_safe()
        with self._lock:
            self._persist_unlocked()

    def _run_live_loop(self) -> None:
        """实时任务独立后台拉取循环。"""
        try:
            while self._run_live_step_once():
                self._wake.wait(timeout=self.poll_interval_s)
                self._wake.clear()
        finally:
            self._cleanup_live_loop()

    def _compute_recording_result_unlocked(
        self,
        *,
        window: Window,
        custom: dict[str, object] | None,
        stdout: str,
        stderr: str,
        truncated: bool,
        batch_seqs: tuple[int, ...],
    ) -> BackgroundTaskResult:
        """对录制窗口计算统计并组装 BackgroundTaskResult。"""
        stats_map: dict[str, object] = {}
        latest_valid: float | None = None
        has_disc = bool(window.boundaries) or ("discontinuous" in window.quality_flags)

        for cid, series in window.series.items():
            stat = _compute_channel_statistics(
                series,
                has_discontinuity=has_disc,
                start_bound=None,
                end_bound=None,
                last_n=None,
            )
            stats_map[cid] = stat.to_dict()
            valid_ts = series.to_numpy(valid_only=True)["timestamps"]
            if valid_ts.size > 0:
                cand = float(valid_ts.max())
                latest_valid = cand if latest_valid is None else max(latest_valid, cand)

        self._result_seq += 1
        now_iso = utc_now_iso()
        flags = tuple(str(flag) for flag in window.quality_flags)
        step_range = window.time_range
        time_range = step_range
        cum_range: tuple[float, float] | None = None
        cum_samples: int | None = None
        cum_valid: int | None = None
        cum_batches: int | None = None
        if self.mode == "cumulative":
            cum_range, cum_samples, cum_valid, cum_batches = (
                self._update_cumulative_bounds_unlocked(
                    "seg-001",
                    step_range,
                    window.sample_count,
                    window.valid_count,
                    len(batch_seqs),
                )
            )
            time_range = cum_range

        return BackgroundTaskResult(
            result_id=f"res-{uuid.uuid4().hex[:12]}",
            task_id=self.task_id,
            sequence=self._result_seq,
            mode=self.mode,
            segment_id="seg-001",
            session_id=window.session.session_id,
            firmware=window.session.firmware,
            clock_source=window.session.clock_source,
            time_unit=window.session.time_unit,
            window_snapshot_id=window.snapshot_id,
            batch_seqs=batch_seqs,
            time_range=time_range,
            step_time_range=step_range,
            cumulative_time_range=cum_range,
            sample_count=window.sample_count,
            valid_count=window.valid_count,
            missing_count=window.missing_count,
            cumulative_sample_count=cum_samples,
            cumulative_valid_count=cum_valid,
            cumulative_batch_count=cum_batches,
            coverage=window.coverage,
            coverage_computable=window.coverage_computable,
            quality_flags=flags,
            is_stale="stale" in flags,
            last_valid_sample_time=latest_valid,
            last_valid_result_at=now_iso if window.valid_count > 0 else None,
            statistics=stats_map,
            custom_output=custom,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            created_at=now_iso,
        )

    def _wait_recording_gate(self) -> bool:
        """录制流每步前响应暂停阻塞与停止退出，返回 False 表示已停止。"""
        while not self._resume_event.is_set():
            if self._shutdown_requested:
                return False
            self._resume_event.wait(timeout=0.05)
        return not self._shutdown_requested

    def _sleep_recording_interval(self) -> bool:
        """可被暂停与停止中断的录制批次间隔等待，返回 False 表示已停止。"""
        if self.batch_interval_s <= 0.0:
            return not self._shutdown_requested
        deadline = time.monotonic() + self.batch_interval_s
        while time.monotonic() < deadline:
            if not self._wait_recording_gate():
                return False
            remain = deadline - time.monotonic()
            if remain > 0:
                self._wake.wait(timeout=min(0.05, remain))
                self._wake.clear()
        return self._wait_recording_gate()

    def _commit_recording_result_unlocked(
        self,
        window: Window,
        custom_map: Mapping[str, object],
        batch_seqs: tuple[int, ...],
        *,
        completed: bool,
    ) -> None:
        """在已持 _lock 前提下写入录制窗口结果并原子落盘。"""
        stdout, stderr, truncated = self._last_eval_io
        self._last_eval_io = ("", "", False)
        res = self._compute_recording_result_unlocked(
            window=window,
            custom=dict(custom_map),
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            batch_seqs=batch_seqs,
        )
        self._session_id = window.session.session_id
        self._firmware = window.session.firmware
        self._segment_id = "seg-001"
        self._segment_count = 1
        self._quality_flags = res.quality_flags
        self._is_stale = res.is_stale
        self._coverage = res.coverage
        self._coverage_computable = res.coverage_computable
        self._append_result_unlocked(res)
        self._updated_at = utc_now_iso()
        if completed:
            self._state = "completed"
            self._finished_at = self._updated_at
            self._record_event_unlocked("task_completed", "录制快照分析已完成。")
        self._persist_unlocked()

    def _try_commit_recording_window(
        self,
        window: Window,
        custom_map: Mapping[str, object],
        batch_seqs: tuple[int, ...],
        *,
        completed: bool,
    ) -> bool:
        """在锁内尝试提交录制结果；仍在暂停态返回 False 继续等待恢复。"""
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                return True
            if self._state == "paused":
                return False
            self._commit_recording_result_unlocked(
                window,
                custom_map,
                batch_seqs,
                completed=completed,
            )
            return True

    def _eval_and_commit_recording_window(
        self,
        window: Window,
        batch_seqs: tuple[int, ...],
        *,
        completed: bool,
    ) -> None:
        """在隔离子进程中对录制冻结窗口求值；暂停时冻结提交，停止时丢弃，恢复后再落盘。"""
        custom_map = self._eval_window_in_worker(window)
        while True:
            self._wait_if_paused_before_commit()
            if self._try_commit_recording_window(
                window,
                custom_map,
                batch_seqs,
                completed=completed,
            ):
                return

    def _freeze_recording_step_window(
        self,
        stream: DataStream,
        group: list[Batch],
        selected: list[str] | None,
    ) -> Window:
        """按 rolling/cumulative 模式从录制数据流冻结当前步窗口。"""
        if self.mode == "rolling" and self.window_size is not None:
            return stream.freeze_window(channels=selected, last_n=self.window_size)
        times = [s.timestamp for b in group for s in b.samples]
        start_t = min(times) if times else None
        end_t = max(times) if times else None
        return stream.freeze_window(channels=selected, start_time=start_t, end_time=end_t)

    def _process_recording_batches(self, source: RecordingSource, stream: DataStream) -> None:
        """按 snapshot/rolling/cumulative 模式推进录制批次并支持暂停与停止。"""
        selected = list(self.channels) if self.channels else None
        batches = list(source.read_batches())
        if self.mode == "snapshot":
            for batch in batches:
                stream.append_batch(batch)
            window = stream.freeze_window(
                channels=selected,
                start_time=self.start_time,
                end_time=self.end_time,
                last_n=self.window_size,
            )
            self._eval_and_commit_recording_window(window, window.batch_seqs, completed=True)
            return

        group: list[Batch] = []
        for batch in batches:
            if not self._wait_recording_gate():
                return
            stream.append_batch(batch)
            group.append(batch)
            if len(group) < self.batch_size:
                continue
            window = self._freeze_recording_step_window(stream, group, selected)
            seqs = tuple(item.batch_seq for item in group)
            group = []
            self._eval_and_commit_recording_window(window, seqs, completed=False)
            if not self._sleep_recording_interval():
                return

        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_BACKGROUND_STATES:
                return
            self._state = "completed"
            self._finished_at = utc_now_iso()
            self._updated_at = self._finished_at
            self._record_event_unlocked(
                "task_completed",
                f"录制任务已完成，共处理 {self._result_seq} 个窗口。",
            )
            self._persist_unlocked()

    def _mark_recording_failed(self, err_obj: BackgroundTaskError, stale_prefix: str) -> None:
        """将录制任务标记为 failed、保留最后有效结果并原子落盘。"""
        with self._lock:
            if self._state in TERMINAL_BACKGROUND_STATES:
                return
            self._error = err_obj
            self._last_error = f"{err_obj.ename}: {err_obj.evalue}"
            self._state = "failed"
            self._pause_reason = "task_error"
            self._is_stale = True
            self._stale_reason = f"{stale_prefix}：{self._last_error}"
            self._finished_at = err_obj.occurred_at or utc_now_iso()
            self._updated_at = self._finished_at
            self._record_event_unlocked("task_failed", f"录制任务失败：{self._last_error}")
            self._persist_unlocked()

    def _run_recording_worker(self) -> None:
        """录制源后台推进线程，停止信号安静退出，脚本异常转入 failed 保留最后有效结果。"""
        try:
            assert self._input_abs_path is not None
            dataset = load_recording(self._input_abs_path)
            source = RecordingSource(dataset)
            stream = DataStream(source)
            self._process_recording_batches(source, stream)
        except _TaskAbortedSignal:
            return
        except _WorkerEvalError as exc:
            self._mark_recording_failed(exc.error, "任务分析脚本执行异常")
        except Exception as exc:
            err_obj = BackgroundTaskError(
                ename=type(exc).__name__,
                evalue=self._safe_text(str(exc)),
                occurred_at=utc_now_iso(),
            )
            self._mark_recording_failed(err_obj, "录制任务运行异常")
        finally:
            self._close_worker_safe()
            with self._lock:
                self._persist_unlocked()

    def start_recording(self) -> BackgroundTaskDetail:
        """启动隔离子进程并在后台线程推进录制分析任务。"""
        self._start_worker_process()
        with self._lock:
            self._persist_unlocked()
        worker_thread = threading.Thread(
            target=self._run_recording_worker,
            name=f"emberlab-rec-{self.task_id}",
            daemon=True,
        )
        self._thread = worker_thread
        worker_thread.start()
        if self.mode == "snapshot" or self.batch_interval_s <= 0.0:
            worker_thread.join(timeout=1.5)
        return self.detail()

    def detail(self) -> BackgroundTaskDetail:
        """返回当前任务最新详情（非阻塞同步 T17 状态，避免与拉取线程并发撕裂）。"""
        self._try_sync_coordinator_nonblocking()
        with self._lock:
            return self._build_detail_unlocked()

    def to_dict(self) -> dict[str, object]:
        """返回与统一 /v1/tasks 接口兼容的任务详情字典。"""
        return self.detail().to_dict()

    def to_summary_dict(self) -> dict[str, object]:
        """返回与统一 GET /v1/tasks 列表兼容的任务摘要字典（含 T18 归属标识）。"""
        payload = self.detail().to_summary().to_dict()
        payload["backend_id"] = self.backend_id
        payload["workspace"] = str(self.workspace)
        payload["project_name"] = self.project_name
        return payload

    def results(self, *, limit: int | None = None) -> tuple[BackgroundTaskResult, ...]:
        """返回当前任务产出的结果元组，可选按末尾条数截断。"""
        self._try_sync_coordinator_nonblocking()
        with self._lock:
            items = list(self._results)
            if limit is not None and limit >= 0:
                items = items[-limit:] if limit > 0 else []
            return tuple(items)

    def pause(self, *, reason: str, actor: str) -> dict[str, object]:
        """仅暂停当前任务并冻结在途结果提交，不影响同工程其他并行任务与持久化 Kernel。"""
        with self._lock:
            prev = self._state
            if prev in TERMINAL_BACKGROUND_STATES:
                raise TaskConflictError(
                    f"任务 {self.task_id} 已处于终态 {prev}，禁止再次暂停。",
                    code="TASK_TERMINAL",
                )
            if prev == "awaiting_reconfirm":
                raise TaskConflictError(
                    f"任务 {self.task_id} 正等待跨会话恢复确认，无需重复暂停。",
                    code="RECOVERY_CONFIRMATION_REQUIRED",
                )
            self._resume_event.clear()
            self._state = "paused"
            self._pause_reason = "manual"
            self._pending_coord_pause = reason
            self._pending_coord_resume = False
            self._updated_at = utc_now_iso()
            self._record_event_unlocked("task_paused", f"任务已暂停：{reason}", actor=actor)
            self._persist_unlocked()
            detail = self._build_detail_unlocked()
        self._try_sync_coordinator_nonblocking()
        return {
            "task_id": self.task_id,
            "action": "pause",
            "previous_state": prev,
            "state": detail.state,
            "status": detail.state,
            "impact_summary": (
                f"已暂停任务 {self.task_id}，工程内其他并行任务与持久化 Kernel 不受影响。"
            ),
            "task": detail.to_dict(),
        }

    def resume(self, *, actor: str) -> dict[str, object]:
        """恢复手动暂停任务；已停止/已完成/已失败或待确认跨会话任务将被拒绝。"""
        with self._lock:
            prev = self._state
            if prev in TERMINAL_BACKGROUND_STATES:
                raise TaskConflictError(
                    f"任务 {self.task_id} 已处于终态 {prev}，禁止自动重启，请提交新任务。",
                    code="TASK_TERMINAL",
                )
            if prev == "awaiting_reconfirm" or self._pending_confirmation is not None:
                raise TaskConflictError(
                    f"任务 {self.task_id} 因断连、会话或固件切换处于 awaiting_reconfirm，"
                    "必须人工核对后通过 confirm_recovery 开启新分段恢复。",
                    code="RECOVERY_CONFIRMATION_REQUIRED",
                )
            self._pending_coord_pause = None
            self._pending_coord_resume = True
            self._state = "running"
            self._pause_reason = None
            self._resume_event.set()
            self._updated_at = utc_now_iso()
            self._record_event_unlocked("task_resumed", "任务已恢复运行。", actor=actor)
            self._persist_unlocked()
            detail = self._build_detail_unlocked()
        self._try_sync_coordinator_nonblocking()
        self._wake.set()
        return {
            "task_id": self.task_id,
            "action": "resume",
            "previous_state": prev,
            "state": detail.state,
            "status": detail.state,
            "impact_summary": f"已恢复任务 {self.task_id} 从暂停位置继续处理，其他任务不受影响。",
            "task": detail.to_dict(),
        }

    def _validate_recovery_inputs_locked(
        self,
        *,
        expected_session_id: str,
        expected_firmware: str | None,
    ) -> tuple[BackgroundTaskState, LiveStreamTaskCoordinator]:
        """核验待确认状态及人工显式提供的会话与固件核对参数。"""
        prev = self._state
        if prev in TERMINAL_BACKGROUND_STATES:
            raise TaskConflictError(
                f"任务 {self.task_id} 已处于终态 {prev}，禁止通过确认恢复重启已终止任务。",
                code="TASK_TERMINAL",
            )
        coord = self._coordinator
        pending = self._pending_confirmation
        if prev != "awaiting_reconfirm" or coord is None or pending is None:
            raise TaskConflictError(
                f"任务 {self.task_id} 当前状态为 {prev}，不存在待确认的跨会话恢复请求。",
                code="NO_PENDING_RECOVERY",
            )
        if not expected_session_id.strip():
            raise TaskConflictError(
                "confirm_recovery 必须由人工显式提供非空 expected_session_id 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        pending_sess = pending.get("expected_new_session_id")
        if (
            isinstance(pending_sess, str)
            and pending_sess.strip()
            and pending_sess.strip() != expected_session_id.strip()
        ):
            raise TaskConflictError(
                f"人工核对的 expected_session_id ({expected_session_id}) 与上游新会话 "
                f"({pending_sess}) 不一致，已拒绝恢复。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        prev_fw = pending.get("previous_firmware")
        new_fw = pending.get("expected_new_firmware")
        fw_changed = pending.get("trigger") == "firmware_changed" or (
            isinstance(new_fw, str) and new_fw != prev_fw
        )
        if fw_changed and expected_firmware is None:
            raise TaskConflictError(
                "检测到固件变更，confirm_recovery 必须由人工显式提供 expected_firmware 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        return (prev, coord)

    def _commit_recovery_locked(
        self,
        coord: LiveStreamTaskCoordinator,
        new_stream: LiveDataStream,
        *,
        confirmed_by: str,
        clean_session: str,
        expected_firmware: str | None,
        note: str,
    ) -> tuple[Any, BackgroundTaskDetail]:
        """在拉取锁与状态锁下提交 T17 分段恢复并重置 cumulative 分段状态。"""
        kwargs: dict[str, Any] = {
            "confirmed": True,
            "confirmed_by": confirmed_by,
            "expected_session_id": clean_session,
            "note": note,
        }
        if expected_firmware is not None:
            kwargs["expected_firmware"] = expected_firmware
        with self._pull_lock, self._lock:
            rec = coord.confirm_recovery(new_stream, **kwargs)
            if self.mode == "cumulative":
                self._reset_cumulative_tracker_unlocked(rec.new_segment_id)
            self._sync_from_coordinator_unlocked()
            self._resume_event.set()
            self._updated_at = utc_now_iso()
            self._record_event_unlocked(
                "recovery_confirmed",
                f"人工 {confirmed_by} 已核对确认开启独立分段 {rec.new_segment_id}"
                f"（会话 {rec.previous_session_id} -> {rec.new_session_id}，无静默拼接）。",
                actor=confirmed_by,
            )
            self._persist_unlocked()
            return (rec, self._build_detail_unlocked())

    def confirm_recovery(
        self,
        *,
        confirmed_by: str,
        note: str,
        expected_session_id: str,
        expected_firmware: str | None,
        bridge_instance: str | None,
    ) -> dict[str, object]:
        """人工核对会话与固件变更后建立新订阅并开启独立新分段恢复（严禁静默拼接）。"""
        clean_session = expected_session_id.strip() if isinstance(expected_session_id, str) else ""
        with self._lock:
            prev, coord = self._validate_recovery_inputs_locked(
                expected_session_id=clean_session,
                expected_firmware=expected_firmware,
            )
            target_instance = bridge_instance or self.bridge_instance

        probe = EmberProbeBridgeProbe(instance=target_instance)
        new_stream: LiveDataStream = open_live_stream(
            channels=list(self.channels),
            workspace=self.workspace,
            expected_session_id=clean_session,
            consumer_id=f"emberlab-{self.task_id}",
            probe=probe,
        )
        try:
            rec, detail = self._commit_recovery_locked(
                coord,
                new_stream,
                confirmed_by=confirmed_by,
                clean_session=clean_session,
                expected_firmware=expected_firmware,
                note=note,
            )
        except RecoveryConfirmationRequiredError as exc:
            with contextlib.suppress(Exception):
                new_stream.close()
            raise TaskConflictError(str(exc), code="RECOVERY_CONFIRMATION_REQUIRED") from exc
        except Exception:
            with contextlib.suppress(Exception):
                new_stream.close()
            raise

        self._wake.set()
        return {
            "task_id": self.task_id,
            "action": "confirm_recovery",
            "previous_state": prev,
            "state": detail.state,
            "status": detail.state,
            "impact_summary": (
                f"已由 {confirmed_by} 确认开启新分段 {rec.new_segment_id} 并恢复任务 "
                f"{self.task_id}，旧段与新段独立追溯，未发生静默拼接。"
            ),
            "confirmation": rec.to_dict(),
            "task": detail.to_dict(),
        }

    def _stop_terminal_unlocked(
        self,
        prev: BackgroundTaskState,
        *,
        is_backend_shutdown: bool,
    ) -> dict[str, object]:
        """处理已终结任务收到停止请求的分支。"""
        if is_backend_shutdown:
            self._close_worker_safe()
            self._persist_unlocked()
            return {"task_id": self.task_id, "previous_state": prev, "state": prev}
        raise TaskConflictError(
            f"任务 {self.task_id} 已处于终态 {prev}，禁止再次停止或覆盖终态证据。",
            code="TASK_TERMINAL",
        )

    def _stop_reconfirm_on_shutdown_unlocked(
        self,
        prev: BackgroundTaskState,
    ) -> tuple[dict[str, object], LiveStreamTaskCoordinator | None]:
        """后端停机时保留 awaiting_reconfirm 与历史证据并返回待关闭协调器。"""
        self._record_event_unlocked(
            "backend_stopped",
            "工程后端停机，保留待确认跨会话恢复状态与历史结果供离线查验。",
            actor="system",
        )
        self._persist_unlocked()
        return (
            {"task_id": self.task_id, "previous_state": prev, "state": prev},
            self._coordinator,
        )

    def _close_coord_under_pull_lock(self, coord: LiveStreamTaskCoordinator | None) -> None:
        """在拉取锁保护下安全关闭协调器连接。"""
        with self._pull_lock:
            self._close_coordinator_safe(coord)

    def _stop_coord_task_safe(self, coord: LiveStreamTaskCoordinator | None) -> None:
        """尽力通知协调器停止目标任务，忽略已关闭或未注册异常。"""
        if coord is None or self._coord_task_id is None:
            return
        with contextlib.suppress(Exception):
            coord.stop_task(self._coord_task_id)

    def stop(
        self,
        *,
        reason: str,
        actor: str,
        is_backend_shutdown: bool = False,
    ) -> dict[str, object]:
        """停止指定后台任务并释放订阅与子进程；终态任务拒绝二次控制并保留原证据。"""
        with self._lock:
            prev = self._state
            if prev in TERMINAL_BACKGROUND_STATES:
                return self._stop_terminal_unlocked(prev, is_backend_shutdown=is_backend_shutdown)

            self._shutdown_requested = True
            self._pending_coord_pause = None
            self._pending_coord_resume = False
            self._resume_event.set()
            coord = self._coordinator
            if is_backend_shutdown and prev == "awaiting_reconfirm":
                payload, pending_coord = self._stop_reconfirm_on_shutdown_unlocked(prev)
                self._wake.set()
                self._close_worker_safe()
                self._close_coord_under_pull_lock(pending_coord)
                return payload

            self._state = "stopped"
            self._finished_at = utc_now_iso()
            self._updated_at = self._finished_at
            self._record_event_unlocked("task_stopped", f"任务已停止：{reason}", actor=actor)
            self._persist_unlocked()

        # 先唤醒并终止子进程，使在途求值立刻抛 _TaskAbortedSignal 退出，避免迟到结果或误写 failed。
        self._wake.set()
        self._close_worker_safe()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        with self._pull_lock:
            self._stop_coord_task_safe(coord)
            self._close_coordinator_safe(coord)
        with self._lock:
            self._persist_unlocked()
            detail = self._build_detail_unlocked()
        return {
            "task_id": self.task_id,
            "action": "stop",
            "previous_state": prev,
            "state": detail.state,
            "status": detail.state,
            "impact_summary": (
                f"已停止任务 {self.task_id} 并释放其独立订阅与工作进程，"
                "已停止任务不会自动重启，其他任务与上游采样不受影响。"
            ),
            "task": detail.to_dict(),
        }
