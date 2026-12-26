"""离线重放期间的硬件、Bridge 与网络访问运行期阻断守卫（T21 / A7）。"""

from __future__ import annotations

import os
import threading
import urllib.request
from collections.abc import Callable
from typing import Any

from emberlab.isolation import BoundaryViolationError

OFFLINE_REPLAY_ENV = "EMBERLAB_OFFLINE_REPLAY"

_GUARD_LOCK = threading.Lock()
_GUARD_DEPTH = 0
_BLOCKED_ATTEMPTS: list[dict[str, str]] = []
_ORIG_URLOPEN: Callable[..., Any] | None = None
_ORIG_HTTPX_SEND: Callable[..., Any] | None = None
_ORIG_HTTPX_ASYNC_SEND: Callable[..., Any] | None = None


class OfflineReplayHardwareBlockedError(BoundaryViolationError):
    """离线重放期间尝试访问硬件、Agent Bridge、采集接口或外部网络时抛出。"""

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        target: str = "",
    ) -> None:
        super().__init__(
            message,
            code="OFFLINE_REPLAY_HARDWARE_BLOCKED",
            details={"operation": operation, "target": target},
        )
        self.operation = operation
        self.target = target


def is_offline_replay_active() -> bool:
    """判断当前进程是否处于离线重放硬件阻断保护窗口内。"""
    with _GUARD_LOCK:
        return _GUARD_DEPTH > 0 or os.environ.get(OFFLINE_REPLAY_ENV) == "1"


def record_blocked_attempt(operation: str, target: str = "") -> None:
    """记录单次被拦截的硬件、Bridge 或网络访问尝试（保持有界且不含凭据）。"""
    safe_target = str(target)[:160]
    with _GUARD_LOCK:
        if len(_BLOCKED_ATTEMPTS) < 64:
            _BLOCKED_ATTEMPTS.append(
                {
                    "operation": str(operation),
                    "target": safe_target,
                }
            )


def assert_hardware_allowed(operation: str, target: str = "") -> None:
    """在硬件/Bridge/采集入口处校验离线重放守卫，激活时立即记录并拒绝。"""
    if not is_offline_replay_active():
        return
    record_blocked_attempt(operation, target)
    raise OfflineReplayHardwareBlockedError(
        f"离线重放模式下禁止执行硬件、Bridge 或在线采集操作：{operation}",
        operation=operation,
        target=target,
    )


def get_blocked_hardware_attempts() -> tuple[dict[str, str], ...]:
    """返回当前离线重放窗口内累计拦截的硬件/网络调用记录副本。"""
    with _GUARD_LOCK:
        return tuple(dict(item) for item in _BLOCKED_ATTEMPTS)


def _blocked_urlopen(url: Any, *args: Any, **kwargs: Any) -> Any:
    """离线重放期间替代 urllib.request.urlopen，拒绝一切网络与本地 Bridge 请求。"""
    del args, kwargs
    target = getattr(url, "full_url", str(url))
    assert_hardware_allowed("urllib.request.urlopen", target=str(target))
    raise AssertionError("unreachable")


def _blocked_httpx_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
    """离线重放期间替代 httpx.Client.send，拒绝发送任何 HTTP 请求。"""
    del self, args, kwargs
    target = str(getattr(request, "url", ""))
    assert_hardware_allowed("httpx.Client.send", target=target)
    raise AssertionError("unreachable")


async def _blocked_httpx_async_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
    """离线重放期间替代 httpx.AsyncClient.send，拒绝发送任何异步 HTTP 请求。"""
    del self, args, kwargs
    target = str(getattr(request, "url", ""))
    assert_hardware_allowed("httpx.AsyncClient.send", target=target)
    raise AssertionError("unreachable")


def _install_network_patches() -> None:
    """安装 urllib 与 httpx 同步/异步发送拦截补丁。"""
    global _ORIG_URLOPEN, _ORIG_HTTPX_SEND, _ORIG_HTTPX_ASYNC_SEND
    _ORIG_URLOPEN = urllib.request.urlopen
    urllib.request.urlopen = _blocked_urlopen
    try:
        import httpx
    except ModuleNotFoundError:
        return
    _ORIG_HTTPX_SEND = httpx.Client.send
    _ORIG_HTTPX_ASYNC_SEND = httpx.AsyncClient.send
    httpx.Client.send = _blocked_httpx_send  # type: ignore[method-assign]
    httpx.AsyncClient.send = _blocked_httpx_async_send  # type: ignore[method-assign]


def _restore_network_patches() -> None:
    """恢复离线重放前保存的 urllib 与 httpx 原始发送方法。"""
    global _ORIG_URLOPEN, _ORIG_HTTPX_SEND, _ORIG_HTTPX_ASYNC_SEND
    if _ORIG_URLOPEN is not None:
        urllib.request.urlopen = _ORIG_URLOPEN
        _ORIG_URLOPEN = None
    try:
        import httpx
    except ModuleNotFoundError:
        return
    if _ORIG_HTTPX_SEND is not None:
        httpx.Client.send = _ORIG_HTTPX_SEND  # type: ignore[method-assign]
        _ORIG_HTTPX_SEND = None
    if _ORIG_HTTPX_ASYNC_SEND is not None:
        httpx.AsyncClient.send = _ORIG_HTTPX_ASYNC_SEND  # type: ignore[method-assign]
        _ORIG_HTTPX_ASYNC_SEND = None


def activate_offline_replay_guard() -> None:
    """开启离线重放硬件与网络阻断守卫（支持重入计数）。"""
    global _GUARD_DEPTH
    with _GUARD_LOCK:
        if _GUARD_DEPTH == 0:
            _BLOCKED_ATTEMPTS.clear()
            os.environ[OFFLINE_REPLAY_ENV] = "1"
            _install_network_patches()
        _GUARD_DEPTH += 1


def deactivate_offline_replay_guard() -> tuple[dict[str, str], ...]:
    """关闭离线重放硬件与网络阻断守卫并返回本次窗口拦截记录。"""
    global _GUARD_DEPTH
    with _GUARD_LOCK:
        attempts = tuple(dict(item) for item in _BLOCKED_ATTEMPTS)
        if _GUARD_DEPTH > 0:
            _GUARD_DEPTH -= 1
        if _GUARD_DEPTH == 0:
            os.environ.pop(OFFLINE_REPLAY_ENV, None)
            _restore_network_patches()
            _BLOCKED_ATTEMPTS.clear()
        return attempts
