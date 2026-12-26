"""EmberProbe Lab 单工程隔离后台任务工作进程（跨平台暂停/恢复/停止与路径边界守卫）。"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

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


class _TaskControlChannel:
    """通过标准输入管道接收后端 PAUSE/RESUME/STOP 指令的跨平台控制通道。"""

    def __init__(self) -> None:
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._reader_loop,
            name="emberlab-task-ctrl",
            daemon=True,
        )
        self._thread.start()

    def _reader_loop(self) -> None:
        """持续读取后端控制指令并更新暂停与停止事件。"""
        for raw_line in sys.stdin:
            cmd = raw_line.strip().upper()
            if cmd == "PAUSE":
                self._resume_event.clear()
            elif cmd == "RESUME":
                self._resume_event.set()
            elif cmd == "STOP":
                self._stop_event.set()
                self._resume_event.set()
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
    limits = ExecutionLimits(
        max_output_chars=args.max_output_chars,
        max_artifact_bytes=args.max_artifact_bytes,
        max_memory_mb=args.max_memory_mb if args.max_memory_mb > 0 else None,
        max_cpu_time_s=args.max_cpu_time_s if args.max_cpu_time_s > 0 else None,
    )
    ctrl = _TaskControlChannel()
    install_workspace_audit_guard(workspace, runtime_dir)
    limit_status = apply_process_resource_limits(limits)

    start_ts = time.monotonic()
    status, raw_out, raw_err, error_obj = _execute_task_code(
        code,
        filename,
        workspace,
        ctrl,
        args.task_id,
    )
    stdout, cut_out = _truncate_text(
        redact_text(raw_out, workspace=workspace),
        args.max_output_chars,
    )
    stderr, cut_err = _truncate_text(
        redact_text(raw_err, workspace=workspace),
        args.max_output_chars,
    )

    result_payload: dict[str, Any] = {
        "task_id": args.task_id,
        "status": status,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": cut_out or cut_err,
        "error": error_obj,
        "duration_ms": round((time.monotonic() - start_ts) * 1000.0, 2),
        "resource_limits": limit_status,
    }
    _write_result_json(args.result_file, result_payload, args.max_artifact_bytes)
    return 0 if status in ("completed", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
