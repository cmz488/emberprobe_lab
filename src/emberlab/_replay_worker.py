"""EmberProbe Lab 独立离线重放子进程（与前台持久化 Kernel 进程隔离 + 不可撤销硬件/网络守卫）。"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from emberlab._offline_guard import (
    get_blocked_hardware_attempts,
    lock_offline_replay_guard,
)
from emberlab._run_runtime import prepare_run_context
from emberlab.isolation import (
    DEFAULT_MAX_OUTPUT_CHARS,
    ExecutionLimits,
    apply_process_resource_limits,
    install_workspace_audit_guard,
    redact_text,
)

REPLAY_WORKER_RESULT_FILENAME = ".replay_worker_result.json"
REPLAY_WORKER_PAYLOAD_FILENAME = ".replay_worker_payload.json"
REPLAY_WORKER_STDOUT_FILENAME = ".replay_worker_stdout.txt"
REPLAY_WORKER_STDERR_FILENAME = ".replay_worker_stderr.txt"


def _install_linux_parent_death_signal(parent_pid: int) -> None:
    """在 Linux 下绑定父进程退出信号 SIGTERM，防止后端强杀后残留孤儿重放子进程。"""
    if not sys.platform.startswith("linux") or parent_pid <= 0:
        return
    import ctypes

    with contextlib.suppress(Exception):
        libc = ctypes.CDLL(None)
        libc.prctl(1, int(signal.SIGTERM))
    if os.getppid() != parent_pid:
        os._exit(143)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析独立离线重放子进程启动参数。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab 独立离线重放子进程")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--payload-file", required=True, type=Path)
    parser.add_argument("--result-file", required=True, type=Path)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--max-output-chars", type=int, default=DEFAULT_MAX_OUTPUT_CHARS)
    parser.add_argument("--max-memory-mb", type=int, default=0)
    parser.add_argument("--max-cpu-time-s", type=int, default=0)
    return parser.parse_args(argv)


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    """原子写出重放工作进程的结构化结果 JSON。"""
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(encoded)
    os.replace(tmp, path)


def _execute_snapshot_isolated(
    code_text: str,
    filename: str,
    ctx_payload: dict[str, object],
    workspace: Path,
) -> tuple[str, str | None, dict[str, object] | None]:
    """在全新进程与独立全局字典中执行固化代码，不共享前台 Kernel 状态。"""
    replay_ns: dict[str, Any] = {
        "__name__": "__main__",
        "__builtins__": __builtins__,
    }
    ctx_kwargs = dict(ctx_payload)
    ctx_kwargs["offline_replay"] = True
    prepare_run_context(replay_ns, **ctx_kwargs)

    try:
        tree = ast.parse(code_text, filename=filename, mode="exec")
        last_expr = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        if tree.body:
            exec(compile(tree, filename, "exec"), replay_ns)
        value: Any = None
        if last_expr is not None:
            expr_node = ast.Expression(body=last_expr.value)
            ast.fix_missing_locations(expr_node)
            value = eval(compile(expr_node, filename, "eval"), replay_ns)
        result_text = repr(value) if value is not None else None
        return ("ok", result_text, None)
    except KeyboardInterrupt as exc:
        tb_lines = [
            redact_text(line, workspace=workspace)
            for line in traceback.format_exception(type(exc), exc, exc.__traceback__)
        ]
        return (
            "interrupted",
            None,
            {
                "ename": "KeyboardInterrupt",
                "evalue": redact_text(str(exc), workspace=workspace),
                "traceback": tb_lines,
            },
        )
    except BaseException as exc:
        tb_lines = [
            redact_text(line, workspace=workspace)
            for line in traceback.format_exception(type(exc), exc, exc.__traceback__)
        ]
        return (
            "error",
            None,
            {
                "ename": type(exc).__name__,
                "evalue": redact_text(str(exc), workspace=workspace),
                "traceback": tb_lines,
            },
        )


def _bound_error_obj(
    error_obj: dict[str, object] | None,
    max_chars: int,
) -> tuple[dict[str, object] | None, bool]:
    """按工程输出字符上限截断异常描述与回溯行。"""
    if error_obj is None:
        return (None, False)
    raw_val = str(error_obj.get("evalue") or "")
    cut_val = len(raw_val) > max_chars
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
            "evalue": raw_val[:max_chars],
            "traceback": bounded_tb,
        },
        cut_val or cut_tb,
    )


def main(argv: list[str] | None = None) -> int:
    """装配资源上限、工程文件守卫与不可撤销的离线硬件/网络守卫后执行固化重放。"""
    args = _parse_args(argv)
    workspace = args.workspace.expanduser().resolve()
    runtime_dir = args.runtime_dir.expanduser().resolve()
    payload = json.loads(args.payload_file.read_text(encoding="utf-8"))
    code_text = str(payload["code_text"])
    filename = str(payload["filename"])
    ctx_payload = dict(payload["ctx_payload"])

    os.chdir(workspace)
    _install_linux_parent_death_signal(args.parent_pid)
    limits = ExecutionLimits(
        max_output_chars=args.max_output_chars,
        max_memory_mb=args.max_memory_mb if args.max_memory_mb > 0 else None,
        max_cpu_time_s=args.max_cpu_time_s if args.max_cpu_time_s > 0 else None,
    )
    apply_process_resource_limits(limits)
    install_workspace_audit_guard(
        workspace,
        runtime_dir,
        allow_parent_probe_pid=args.parent_pid if args.parent_pid > 0 else None,
    )
    # 永久锁定离线硬件/Bridge/网络守卫（PEP 578 审计钩子不可撤销）。
    lock_offline_replay_guard()

    start_ts = time.monotonic()
    status, raw_result, raw_error = _execute_snapshot_isolated(
        code_text,
        filename,
        ctx_payload,
        workspace,
    )
    sys.stdout.flush()
    sys.stderr.flush()
    duration_ms = round((time.monotonic() - start_ts) * 1000.0, 2)

    max_chars = args.max_output_chars
    sanitized_res: str | None = None
    cut_res = False
    if raw_result is not None:
        sanitized_res = redact_text(raw_result, workspace=workspace)
        cut_res = len(sanitized_res) > max_chars
        sanitized_res = sanitized_res[:max_chars]

    bounded_err, cut_err = _bound_error_obj(raw_error, max_chars)
    attempts = [
        {
            "operation": item.get("operation", ""),
            "target": redact_text(item.get("target", ""), workspace=workspace),
        }
        for item in get_blocked_hardware_attempts()
    ]
    result_payload: dict[str, object] = {
        "status": status,
        "result_text": sanitized_res,
        "error": bounded_err,
        "truncated": cut_res or cut_err,
        "duration_ms": duration_ms,
        "blocked_attempts": attempts,
    }
    _atomic_write_json(args.result_file, result_payload)
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
