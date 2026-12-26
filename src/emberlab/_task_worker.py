"""EmberProbe Lab 单工程隔离后台任务工作进程（支持一次性 exec 与持久流式窗口 stream_eval）。"""

from __future__ import annotations

import argparse
import ast
import contextlib
import copy
import inspect
import io
import json
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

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


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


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


def _start_parent_watchdog(parent_pid: int, done_event: threading.Event) -> None:
    """启动父进程心跳监控线程，后端异常消失时主动退出避免孤儿进程残留。"""
    if parent_pid <= 0:
        return

    def _watch() -> None:
        while not done_event.wait(0.2):
            if os.name != "nt" and os.getppid() != parent_pid:
                os._exit(143)
            if not _is_pid_alive(parent_pid):
                os._exit(143)

    threading.Thread(target=_watch, name="emberlab-task-parent-watch", daemon=True).start()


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
    parser.add_argument("--mode", choices=("exec", "stream_eval"), default="exec")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--result-file", type=Path, default=None)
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
    payload: dict[str, object] = {
        "ename": str(error_obj.get("ename") or "Exception"),
        "evalue": evalue,
        "traceback": bounded_tb,
    }
    if error_obj.get("occurred_at"):
        payload["occurred_at"] = str(error_obj["occurred_at"])
    return (payload, cut_val or cut_tb)


def _format_redacted_error(
    exc: BaseException,
    workspace: Path,
    max_chars: int,
) -> tuple[dict[str, object], bool]:
    """将运行期异常格式化为脱敏且有界的结构化错误对象。"""
    tb_lines = [
        redact_text(line, workspace=workspace)
        for line in traceback.format_exception(type(exc), exc, exc.__traceback__)
    ]
    raw_err: dict[str, object] = {
        "ename": type(exc).__name__,
        "evalue": redact_text(str(exc), workspace=workspace),
        "traceback": tb_lines,
        "occurred_at": _utc_now_iso(),
    }
    bounded, cut = _truncate_error_obj(raw_err, max_chars)
    assert bounded is not None
    return (bounded, cut)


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
    """在受控命名空间内执行一次性任务代码并采集标准输出、错误与异常。"""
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


def _run_exec_mode(
    args: argparse.Namespace,
    workspace: Path,
    runtime_dir: Path,
    limits: ExecutionLimits,
) -> int:
    """运行 T18 一次性工程隔离任务并落盘脱敏结果产物。"""
    if args.result_file is None:
        raise ValueError("exec 模式必须指定 --result-file。")
    payload = json.loads(args.payload_file.read_text(encoding="utf-8"))
    code = str(payload["code"])
    filename = str(payload.get("filename") or "<emberlab_task>")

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


PROTO_FRAME_PREFIX = "EMBERLAB_PROTO_V1:"


def _write_protocol_line(proto_out: TextIO, payload: Mapping[str, object]) -> None:
    """向与脚本 stdout 物理隔离的私有协议管道写入带帧头标识的单行严格 JSON。"""
    line = PROTO_FRAME_PREFIX + json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
    proto_out.write(line)
    proto_out.flush()


def _detach_protocol_stdout() -> TextIO:
    """复制原始标准输出 fd 作为私有协议流，并将 fd 1 重定向到 devnull 隔离脚本噪声。"""
    sys.stdout.flush()
    proto_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    return os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)


def _source_declares_analyze(code: str) -> bool:
    """通过 AST 静态检查源码顶层是否定义了 analyze 函数。"""
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "analyze":
            return True
    return False


def _validate_json_mapping(raw: object, label: str) -> dict[str, object]:
    """校验分析返回值为严格可 JSON 序列化的字典映射（禁止 NaN/Infinity）。"""
    if not isinstance(raw, Mapping):
        raise TypeError(f"{label} 必须返回字典映射（Mapping），实际收到：{type(raw).__name__}")
    encoded = json.dumps(dict(raw), ensure_ascii=False, allow_nan=False)
    return dict(json.loads(encoded))


def _count_callable_arity(func: Callable[..., Any]) -> int:
    """统计分析函数接受的位置参数个数（含 *args 时按 3 参处理）。"""
    params = list(inspect.signature(func).parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return 3
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional)


def _invoke_analyze_fn(
    func: Callable[..., Any],
    window: Any,
    task_mode: str,
    cum_state: dict[str, Any],
    config: dict[str, object],
) -> dict[str, object]:
    """按参数个数调用冻结脚本中的 analyze 函数并返回严格 JSON 字典。"""
    arity = _count_callable_arity(func)
    cfg_copy = copy.deepcopy(config)
    run_state = cum_state if task_mode == "cumulative" else {}
    if arity <= 1:
        output = func(window)
    elif arity == 2:
        output = func(window, cfg_copy)
    else:
        output = func(window, run_state, cfg_copy)
    return _validate_json_mapping(output, "analyze() 返回值")


def _prepare_stream_analyzer(
    *,
    code: str,
    filename: str,
    task_id: str,
    task_mode: str,
    workspace: Path,
) -> tuple[Callable[..., Any] | None, Any | None]:
    """在受守卫环境中编译并按模式准备 analyze 函数或快照顶层编译对象。"""
    declares_fn = _source_declares_analyze(code)
    compiled = compile(code, filename, "exec")
    if task_mode == "snapshot" and not declares_fn:
        return (None, compiled)

    namespace: dict[str, Any] = {
        "__name__": f"emberlab_bg_{task_id.replace('-', '_')}",
        "__file__": filename,
        "EMBERLAB_TASK_ID": task_id,
        "EMBERLAB_WORKSPACE": str(workspace),
    }
    exec(compiled, namespace, namespace)  # noqa: S102
    analyze_fn = namespace.get("analyze")
    if not callable(analyze_fn):
        raise ValueError(
            "rolling/cumulative 模式或包含顶层执行的脚本必须定义可调用函数 "
            "analyze(window, state, config)（或 1~2 参数形式）。"
        )
    return (analyze_fn, None)


def _eval_snapshot_script(
    compiled: Any,
    *,
    filename: str,
    task_id: str,
    workspace: Path,
    window: Any,
    config: dict[str, object],
) -> dict[str, object] | None:
    """对未定义 analyze() 的快照脚本在受控命名空间内注入 window/config 执行并读取 RESULT。"""
    namespace: dict[str, Any] = {
        "__name__": f"emberlab_bg_{task_id.replace('-', '_')}",
        "__file__": filename,
        "EMBERLAB_TASK_ID": task_id,
        "EMBERLAB_WORKSPACE": str(workspace),
        "window": window,
        "config": copy.deepcopy(config),
        "state": {},
    }
    exec(compiled, namespace, namespace)  # noqa: S102
    if "RESULT" not in namespace or namespace["RESULT"] is None:
        return None
    return _validate_json_mapping(namespace["RESULT"], "脚本 RESULT")


def _dispatch_stream_eval(
    *,
    window: Any,
    analyze_fn: Callable[..., Any] | None,
    snapshot_compiled: Any | None,
    filename: str,
    task_id: str,
    task_mode: str,
    config: dict[str, object],
    cum_state: dict[str, Any],
    workspace: Path,
) -> dict[str, object] | None:
    """按是否定义 analyze 函数分发单窗口求值。"""
    if analyze_fn is not None:
        return _invoke_analyze_fn(analyze_fn, window, task_mode, cum_state, config)
    return _eval_snapshot_script(
        snapshot_compiled,
        filename=filename,
        task_id=task_id,
        workspace=workspace,
        window=window,
        config=config,
    )


def _handle_stream_eval_request(
    req: Mapping[str, Any],
    *,
    deserialize_window: Callable[[Mapping[str, Any]], Any],
    analyze_fn: Callable[..., Any] | None,
    snapshot_compiled: Any | None,
    filename: str,
    task_id: str,
    task_mode: str,
    config: dict[str, object],
    cum_state: dict[str, Any],
    workspace: Path,
    max_output_chars: int,
) -> dict[str, object]:
    """在隔离子进程中对单个冻结窗口执行分析并输出脱敏 JSON 响应。"""
    req_id = str(req.get("req_id") or "")
    if req.get("reset_state") is True:
        cum_state.clear()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    try:
        window = deserialize_window(req["window"])
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            custom_out = _dispatch_stream_eval(
                window=window,
                analyze_fn=analyze_fn,
                snapshot_compiled=snapshot_compiled,
                filename=filename,
                task_id=task_id,
                task_mode=task_mode,
                config=config,
                cum_state=cum_state,
                workspace=workspace,
            )
    except BaseException as exc:
        stdout, cut_out = _truncate_text(
            redact_text(out_buf.getvalue(), workspace=workspace),
            max_output_chars,
        )
        stderr, cut_err = _truncate_text(
            redact_text(err_buf.getvalue(), workspace=workspace),
            max_output_chars,
        )
        err_obj, cut_err_obj = _format_redacted_error(exc, workspace, max_output_chars)
        return {
            "req_id": req_id,
            "ok": False,
            "error": err_obj,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": cut_out or cut_err or cut_err_obj,
        }

    stdout, cut_out = _truncate_text(
        redact_text(out_buf.getvalue(), workspace=workspace),
        max_output_chars,
    )
    stderr, cut_err = _truncate_text(
        redact_text(err_buf.getvalue(), workspace=workspace),
        max_output_chars,
    )
    return {
        "req_id": req_id,
        "ok": True,
        "custom_output": custom_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": cut_out or cut_err,
    }


def _run_stream_eval_mode(
    args: argparse.Namespace,
    workspace: Path,
    runtime_dir: Path,
    limits: ExecutionLimits,
) -> int:
    """运行受 T18 守卫保护的持久窗口求值子进程，按行响应 EVAL/STOP 指令。"""
    payload = json.loads(args.payload_file.read_text(encoding="utf-8"))
    code = str(payload["code"])
    filename = str(payload.get("filename") or "<emberlab_bg_task>")
    task_mode = str(payload.get("task_mode") or "rolling")
    raw_cfg = payload.get("config")
    config: dict[str, object] = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}

    # 预加载窗口反序列化与科学计算核心模块，避免守卫激活后动态导入受阻。
    import numpy as _np  # noqa: F401

    from emberlab.background_tasks import deserialize_window_for_worker

    # 在安装审计守卫前将协议输出迁移到私有 fd，防止 sys.__stdout__/os.write(1) 污染。
    proto_out = _detach_protocol_stdout()
    done_event = threading.Event()
    _start_parent_watchdog(args.parent_pid, done_event)
    limit_status = apply_process_resource_limits(limits)
    install_workspace_audit_guard(
        workspace,
        runtime_dir,
        allow_parent_probe_pid=args.parent_pid if args.parent_pid > 0 else None,
    )

    init_out = io.StringIO()
    init_err = io.StringIO()
    try:
        with contextlib.redirect_stdout(init_out), contextlib.redirect_stderr(init_err):
            analyze_fn, snapshot_compiled = _prepare_stream_analyzer(
                code=code,
                filename=filename,
                task_id=args.task_id,
                task_mode=task_mode,
                workspace=workspace,
            )
    except BaseException as exc:
        err_obj, _cut = _format_redacted_error(exc, workspace, args.max_output_chars)
        _write_protocol_line(proto_out, {"ready": False, "error": err_obj})
        done_event.set()
        proto_out.close()
        return 1

    _write_protocol_line(
        proto_out,
        {"ready": True, "pid": os.getpid(), "resource_limits": limit_status},
    )

    cum_state: dict[str, Any] = {}
    for raw_line in sys.stdin:
        stripped = raw_line.strip()
        if not stripped:
            continue
        req = json.loads(stripped)
        cmd = str(req.get("cmd") or "").upper()
        if cmd == "STOP":
            break
        if cmd != "EVAL":
            continue
        resp = _handle_stream_eval_request(
            req,
            deserialize_window=deserialize_window_for_worker,
            analyze_fn=analyze_fn,
            snapshot_compiled=snapshot_compiled,
            filename=filename,
            task_id=args.task_id,
            task_mode=task_mode,
            config=config,
            cum_state=cum_state,
            workspace=workspace,
            max_output_chars=args.max_output_chars,
        )
        _write_protocol_line(proto_out, resp)

    done_event.set()
    proto_out.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """运行单个工程隔离任务工作进程（一次性 exec 或持久窗口 stream_eval）。"""
    args = _parse_args(argv)
    workspace = args.workspace.expanduser().resolve()
    runtime_dir = args.runtime_dir.expanduser().resolve()
    os.chdir(workspace)
    _install_linux_parent_death_signal(args.parent_pid)
    limits = ExecutionLimits(
        max_output_chars=args.max_output_chars,
        max_artifact_bytes=args.max_artifact_bytes,
        max_memory_mb=args.max_memory_mb if args.max_memory_mb > 0 else None,
        max_cpu_time_s=args.max_cpu_time_s if args.max_cpu_time_s > 0 else None,
    )
    if args.mode == "stream_eval":
        return _run_stream_eval_mode(args, workspace, runtime_dir, limits)
    return _run_exec_mode(args, workspace, runtime_dir, limits)


if __name__ == "__main__":
    raise SystemExit(main())
