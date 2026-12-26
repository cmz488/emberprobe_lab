"""EmberProbe Lab 持久化 Kernel 启动入口（含 Windows 中断唤醒协同）。"""

from __future__ import annotations

import math
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

_WAKE_EVENT = threading.Event()
_ORIG_SLEEP: Callable[[float], None] = time.sleep
_ORIG_INTERRUPT_MAIN: Callable[[], None] | None = None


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


def _interrupt_main_and_wake() -> None:
    """先向主线程注入 SIGINT，再唤醒可能阻塞在主线程 sleep 的等待事件。"""
    if _ORIG_INTERRUPT_MAIN is not None:
        _ORIG_INTERRUPT_MAIN()
    _WAKE_EVENT.set()


def install_windows_interrupt_bridge() -> threading.Event:
    """协同 ipykernel 的 Windows 中断线程与主线程 time.sleep，避免长休眠阻塞中断。"""
    global _ORIG_SLEEP, _ORIG_INTERRUPT_MAIN
    import ipykernel.parentpoller as parentpoller

    _WAKE_EVENT.clear()
    _ORIG_INTERRUPT_MAIN = parentpoller.interrupt_main
    _ORIG_SLEEP = time.sleep
    parentpoller.interrupt_main = _interrupt_main_and_wake  # type: ignore[assignment]
    time.sleep = _interruptible_sleep  # type: ignore[assignment]
    return _WAKE_EVENT


def main() -> None:
    """对齐 ipykernel_launcher 路径清理规则，按平台安装中断桥后启动内核实例。"""
    if sys.path and (sys.path[0] == "" or Path(sys.path[0]) == Path.cwd()):
        del sys.path[0]
    if sys.platform == "win32":
        install_windows_interrupt_bridge()

    from ipykernel import kernelapp as app

    app.launch_new_instance()


if __name__ == "__main__":
    main()
