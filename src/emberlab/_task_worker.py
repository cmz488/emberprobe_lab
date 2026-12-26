"""EmberProbe Lab 单工程隔离后台任务工作进程（跨平台暂停/恢复/停止与路径边界守卫）。"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from emberlab.bridge import _is_pid_alive
from emberlab.isolation import (
    DEFAULT_MAX_ARTIFACT_BYTES,
    DEFAULT_MAX_OUTPUT_CHARS,
    ExecutionLimits,
    apply_process_resource_limits,
    install_workspace_audit_guard,
    redact_text,
)


class TaskStoppedError(BaseException):
    """收到工程后端停止指令时在任务检查点抛出以优雅终止任务。"""


def _install_linux_parent_death_signal(parent_pid: int) -> None:
    """在 Linux 下绑定父进程退出信号 SIGTERM，防止后端强杀后残留孤儿任务。"""
    if not sys.platform.startswith("linux") or parent_pid <= 0:
        return
    import ctypes

    with contextlib.suppress(Exception):
        libc = ctypes.CDLL(None)
        libc.prctl(1, int(signal.SIGTERM))
    if os.getppid() != parent_pid:
        os._exit(143)


class _TaskControlChannel:
    """通过标准输入管道与父进程心跳监控实现跨平台暂停/恢复/停止与孤儿防护。"""

    def __init__(self, parent_pid: int) -> None:
        self._parent_pid = parent_pid
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="emberlab-task-ctrl",
            daemon=True,
        )
        self._reader_thread.start()
        if parent_pid > 0:
            self._watch_thread = threading.Thread(
                target=self._parent_watch_loop,
                name="emberlab-task-parent-watch",
                daemon=True,
            )
            self._watch_thread.start()

    def mark_finished(self) -> None:
        """标记任务主体已结束，停止孤儿退出看门狗。"""
        self._done_event.set()

    def _trigger_forced_exit(self) -> None:
        """父进程退出或管道断开时通知停止并在短暂宽限后强制退出进程。"""
        self._stop_event.set()
        self._resume_event.set()
        if not self._done_event.wait(0.2):
            os._exit(143)

    def _apply_command(self, cmd: str) -> bool:
        """应用单条控制指令，收到 STOP 返回 True 结束监听循环。"""
        if cmd == "PAUSE":
            self._resume_event.clear()
            return False
        if cmd == "RESUME":
            self._resume_event.set()
            return False
        if cmd == "STOP":
            self._stop_event.set()
            self._resume_event.set()
            return True
        return False

    def _consume_stdin_commands(self) -> None:
        """从标准输入持续读取控制行直至收到 STOP 或 EOF。"""
        for raw_line in sys.stdin:
            if self._apply_command(raw_line.strip().upper()):
                return

    def _reader_loop(self) -> None:
        """持续读取后端控制指令，管道 EOF（父进程意外退出）时触发终止。"""
        with contextlib.suppress(OSError):
            self._consume_stdin_commands()
        if not self._done_event.is_set():
            self._trigger_forced_exit()

    def _parent_watch_loop(self) -> None:
        """周期检查后端父进程存活，父进程消失时立即退出避免孤儿任务。"""
        while not self._done_event.wait(0.2):
            if os.name != "nt" and os.getppid() != self._parent_pid:
                self._trigger_forced_exit()
                return
            if not _is_pid_alive(self._parent_pid):
                self._trigger_forced_exit()
                return

    def checkpoint(self) -> None:
        """在任务循环检查点响应暂停阻塞或停止中断。"""
        while not self._resume_event.is_set():
            if self._stop_event.is_set():
                raise TaskStoppedError("任务已收到停止指令。")
            self._resume_event.wait(0.05)
        if self._stop_event.is_set():
            raise TaskStoppedError("任务已收到停止指令。")

    def sleep(self, seconds: float) -> None:
        """可被暂停与停止响应的受控休眠。"""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            self.checkpoint()
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        self.checkpoint()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析隔离后台任务工作进程启动参数。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab 单工程隔离后台任务工作进程")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--result-file", required=True, type=Path)
    parser.add_argument("--payload-file", required=True, type=Path)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--max-output-chars", type=int, default=DEFAULT_MAX_OUTPUT_CHARS)
    parser.add_argument("--max-artifact-bytes", type=int, default=DEFAULT_MAX_ARTIFACT_BYTES)
    parser.add_argument("--max-memory-mb", type=int, default=0)
    parser.add_argument("--max-cpu-time-s", type=int, default=0)
    return parser.parse_args(argv)


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """按字符上限截断任务输出文本。"""
    if len(text) <= max_chars:
        return (text, False)
    return (text[:max_chars], True)


def _truncate_error_obj(
    error_obj: dict[str, object] | None,
    max_chars: int,
) -> tuple[dict[str, object] | None, bool]:
    """按输出字符上限截断任务异常值与回溯列表。"""
    if error_obj is None:
        return (None, False)
    evalue, cut_val = _truncate_text(str(error_obj.get("evalue") or ""), max_chars)
    raw_tb = error_obj.get("traceback")
    tb_lines = raw_tb if isinstance(raw_tb, list) else []
    bounded_tb: list[str] = []
    remaining = max_chars
    cut_tb = False
    for line in tb_lines:
        text = str(line)
        if remaining <= 0:
            cut_tb = True
            break
        if len(text) > remaining:
            bounded_tb.append(text[:remaining])
            remaining = 0
            cut_tb = True
            break
        bounded_tb.append(text)
        remaining -= len(text)
    return (
        {
            "ename": str(error_obj.get("ename") or "Exception"),
            "evalue": evalue,
            "traceback": bounded_tb,
        },
        cut_val or cut_tb,
    )


def _write_result_json(path: Path, payload: dict[str, Any], max_bytes: int) -> None:
    """将脱敏后的任务结果写入受控产物路径并强制执行体积上限。"""
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        trimmed = dict(payload)
        trimmed["stdout"] = str(payload.get("stdout") or "")[:512]
        trimmed["stderr"] = str(payload.get("stderr") or "")[:512]
        trimmed["truncated"] = True
        trimmed["summary"] = "任务产物超出体积上限，输出已截断。"
        encoded = (json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded)


def _execute_task_code(
    code: str,
    filename: str,
    workspace: Path,
    ctrl: _TaskControlChannel,
    task_id: str,
) -> tuple[str, str, str, dict[str, object] | None]:
    """在受控命名空间内执行任务代码并采集标准输出、错误与异常。"""
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    exec_globals: dict[str, Any] = {
        "__name__": "__main__",
        "__file__": filename,
        "EMBERLAB_TASK_ID": task_id,
        "EMBERLAB_WORKSPACE": str(workspace),
        "emberlab_checkpoint": ctrl.checkpoint,
        "emberlab_sleep": ctrl.sleep,
    }
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            compiled = compile(code, filename, "exec")
            exec(compiled, exec_globals, exec_globals)
    except TaskStoppedError:
        return ("stopped", out_buf.getvalue(), err_buf.getvalue(), None)
    except BaseException as exc:
        tb_lines = [
            redact_text(line, workspace=workspace)
            for line in traceback.format_exception(type(exc), exc, exc.__traceback__)
        ]
        err_info: dict[str, object] = {
            "ename": type(exc).__name__,
            "evalue": redact_text(str(exc), workspace=workspace),
            "traceback": tb_lines,
        }
        return ("failed", out_buf.getvalue(), err_buf.getvalue(), err_info)
    return ("completed", out_buf.getvalue(), err_buf.getvalue(), None)


def main(argv: list[str] | None = None) -> int:
    """运行单个工程隔离任务并落盘脱敏结果产物。"""
    args = _parse_args(argv)
    workspace = args.workspace.expanduser().resolve()
    runtime_dir = args.runtime_dir.expanduser().resolve()
    payload = json.loads(args.payload_file.read_text(encoding="utf-8"))
    code = str(payload["code"])
    filename = str(payload.get("filename") or "<emberlab_task>")

    os.chdir(workspace)
    _install_linux_parent_death_signal(args.parent_pid)
    limits = ExecutionLimits(
        max_output_chars=args.max_output_chars,
        max_artifact_bytes=args.max_artifact_bytes,
        max_memory_mb=args.max_memory_mb if args.max_memory_mb > 0 else None,
        max_cpu_time_s=args.max_cpu_time_s if args.max_cpu_time_s > 0 else None,
    )
    ctrl = _TaskControlChannel(args.parent_pid)
    limit_status = apply_process_resource_limits(limits)
    install_workspace_audit_guard(
        workspace,
        runtime_dir,
        allow_parent_probe_pid=args.parent_pid if args.parent_pid > 0 else None,
    )

    start_ts = time.monotonic()
    status, raw_out, raw_err, error_obj = _execute_task_code(
        code,
        filename,
        workspace,
        ctrl,
        args.task_id,
    )
    ctrl.mark_finished()
    stdout, cut_out = _truncate_text(
        redact_text(raw_out, workspace=workspace),
        args.max_output_chars,
    )
    stderr, cut_err = _truncate_text(
        redact_text(raw_err, workspace=workspace),
        args.max_output_chars,
    )
    bounded_error, cut_err_obj = _truncate_error_obj(error_obj, args.max_output_chars)

    result_payload: dict[str, Any] = {
        "task_id": args.task_id,
        "status": status,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": cut_out or cut_err or cut_err_obj,
        "error": bounded_error,
        "duration_ms": round((time.monotonic() - start_ts) * 1000.0, 2),
        "resource_limits": limit_status,
    }
    _write_result_json(args.result_file, result_payload, args.max_artifact_bytes)
    return 0 if status in ("completed", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
