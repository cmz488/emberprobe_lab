"""EmberProbe Lab 持久化 Kernel 启动入口（含仅在 Windows 启用的本地回环中断通道与休眠唤醒）。"""

from __future__ import annotations

import _thread
import contextlib
import hmac
import math
import os
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from emberlab.isolation import (
    ExecutionLimits,
    apply_process_resource_limits,
    install_workspace_audit_guard,
)
from emberlab.kernel_backend import write_private_json_atomic

INTERRUPT_FILE_ENV = "EMBERLAB_INTERRUPT_FILE"
LAUNCHER_ACTIVE_ENV = "EMBERLAB_KERNEL_LAUNCHER"
WORKSPACE_BOUNDARY_ENV = "EMBERLAB_KERNEL_WORKSPACE"
RUNTIME_BOUNDARY_ENV = "EMBERLAB_KERNEL_RUNTIME_DIR"
LIMIT_MEMORY_MB_ENV = "EMBERLAB_LIMIT_MEMORY_MB"
LIMIT_CPU_TIME_S_ENV = "EMBERLAB_LIMIT_CPU_TIME_S"

_WAKE_EVENT = threading.Event()
_ORIG_SLEEP: Callable[[float], None] = time.sleep
_ORIG_INTERRUPT_MAIN: Callable[[], None] = _thread.interrupt_main


def _interruptible_sleep(secs: float) -> None:
    """在主线程使用可唤醒事件实现 sleep，非主线程或非正数参数沿用原始 time.sleep。"""
    if threading.current_thread() is not threading.main_thread():
        _ORIG_SLEEP(secs)
        return
    if isinstance(secs, bool) or not isinstance(secs, (int, float)):
        _ORIG_SLEEP(secs)
        return
    if not math.isfinite(secs) or secs <= 0:
        _ORIG_SLEEP(secs)
        return

    _WAKE_EVENT.clear()
    try:
        woken = _WAKE_EVENT.wait(float(secs))
    finally:
        _WAKE_EVENT.clear()
    if woken:
        _ORIG_SLEEP(0)


def _trigger_main_interrupt() -> None:
    """在主线程允许 SIGINT 时注入中断信号并唤醒主线程 sleep。"""
    if callable(signal.getsignal(signal.SIGINT)):
        _ORIG_INTERRUPT_MAIN()
    _WAKE_EVENT.set()


def install_windows_interrupt_bridge() -> threading.Event:
    """协同 ipykernel 的中断机制与主线程 time.sleep，避免长休眠阻塞中断。"""
    global _ORIG_SLEEP, _ORIG_INTERRUPT_MAIN
    import ipykernel.parentpoller as parentpoller

    _WAKE_EVENT.clear()
    _ORIG_INTERRUPT_MAIN = parentpoller.interrupt_main
    _ORIG_SLEEP = time.sleep
    _interruptible_sleep.__module__ = "emberlab._kernel_launcher"
    parentpoller.interrupt_main = _trigger_main_interrupt  # type: ignore[assignment]
    time.sleep = _interruptible_sleep  # type: ignore[assignment]
    return _WAKE_EVENT


def _send_ack(conn: socket.socket) -> None:
    """尽力回复中断确认字节，忽略对端提前断开异常。"""
    with contextlib.suppress(OSError):
        conn.sendall(b"OK\n")


def _handle_interrupt_conn(conn: socket.socket, expected_token: str) -> None:
    """校验单次本地回环中断请求的令牌，匹配时触发主线程中断。"""
    with conn:
        conn.settimeout(1.0)
        try:
            raw = conn.recv(256)
        except OSError:
            return
        candidate = raw.decode("utf-8", errors="ignore").strip()
        if candidate and hmac.compare_digest(
            candidate.encode("utf-8"),
            expected_token.encode("utf-8"),
        ):
            _trigger_main_interrupt()
            _send_ack(conn)


def _serve_interrupt_loop(
    server_sock: socket.socket,
    expected_token: str,
    stop_event: threading.Event,
) -> None:
    """在后台守护线程中循环接收经鉴权的本地中断请求。"""
    server_sock.settimeout(0.5)
    while not stop_event.is_set():
        try:
            conn, _addr = server_sock.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        _handle_interrupt_conn(conn, expected_token)


def start_local_interrupt_listener(
    descriptor_path: Path,
) -> tuple[socket.socket, threading.Event, int, str]:
    """启动仅监听 127.0.0.1 的带令牌中断控制线程，绕过 Windows venv 句柄继承限制。"""
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = int(server_sock.getsockname()[1])
    token = secrets.token_hex(32)
    write_private_json_atomic(
        descriptor_path,
        {
            "host": "127.0.0.1",
            "port": port,
            "token": token,
            "pid": os.getpid(),
        },
    )
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_serve_interrupt_loop,
        args=(server_sock, token, stop_event),
        name="emberlab-interrupt-listener",
        daemon=True,
    )
    thread.start()
    return (server_sock, stop_event, port, token)


def _parse_optional_positive_int_env(name: str) -> int | None:
    """读取并消费正整数资源上限环境变量，无效时返回 None。"""
    raw = os.environ.pop(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _arm_kernel_isolation(app: object) -> None:
    """在内核初始化完成后施加资源上限并安装工程文件与进程创建守卫。"""
    ws_raw = os.environ.pop(WORKSPACE_BOUNDARY_ENV, "").strip()
    rt_raw = os.environ.pop(RUNTIME_BOUNDARY_ENV, "").strip()
    max_mem_mb = _parse_optional_positive_int_env(LIMIT_MEMORY_MB_ENV)
    max_cpu_s = _parse_optional_positive_int_env(LIMIT_CPU_TIME_S_ENV)
    has_limits = max_mem_mb is not None or max_cpu_s is not None
    limits = ExecutionLimits(max_memory_mb=max_mem_mb, max_cpu_time_s=max_cpu_s)

    # Windows Job Object 需调用 ctypes.WinDLL，须在安装审计守卫前完成。
    if os.name == "nt" and has_limits:
        apply_process_resource_limits(limits)
    if ws_raw and rt_raw:
        install_workspace_audit_guard(Path(ws_raw), Path(rt_raw))
    if os.name == "nt" or not has_limits:
        return
    io_loop = getattr(app, "io_loop", None)
    if io_loop is not None and hasattr(io_loop, "call_later"):
        io_loop.call_later(0.0, apply_process_resource_limits, limits)
        return
    apply_process_resource_limits(limits)


def main() -> None:
    """对齐 ipykernel_launcher 路径清理规则，安装中断通道与工程边界守卫后启动内核。"""
    os.environ[LAUNCHER_ACTIVE_ENV] = "1"
    if sys.path and (sys.path[0] == "" or Path(sys.path[0]) == Path.cwd()):
        del sys.path[0]
    if sys.platform == "win32":
        install_windows_interrupt_bridge()
        interrupt_file = os.environ.pop(INTERRUPT_FILE_ENV, "").strip()
        if interrupt_file:
            start_local_interrupt_listener(Path(interrupt_file))

    from ipykernel.kernelapp import IPKernelApp

    app = IPKernelApp.instance()
    app.initialize()
    _arm_kernel_isolation(app)
    app.start()


if __name__ == "__main__":
    main()
