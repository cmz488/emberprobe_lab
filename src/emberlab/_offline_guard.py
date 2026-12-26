"""离线重放期间的硬件、Bridge 与网络访问运行期阻断守卫（T21 / A7）。"""

from __future__ import annotations

import os
import re
import sys
import threading
import urllib.request
from collections.abc import Callable
from typing import Any

from emberlab.isolation import BoundaryViolationError

OFFLINE_REPLAY_ENV = "EMBERLAB_OFFLINE_REPLAY"

_GUARD_LOCK = threading.Lock()
_GUARD_DEPTH = 0
_GUARD_LOCKED = False
_AUDIT_HOOK_INSTALLED = False
_BLOCKED_ATTEMPTS: list[dict[str, str]] = []
_ORIG_URLOPEN: Callable[..., Any] | None = None
_ORIG_HTTPX_SEND: Callable[..., Any] | None = None
_ORIG_HTTPX_ASYNC_SEND: Callable[..., Any] | None = None

_BLOCKED_NETWORK_AUDIT_EVENTS = frozenset(
    {
        "socket.__new__",
        "socket.connect",
        "socket.bind",
        "socket.sendmsg",
        "socket.sendto",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.gethostbyname_ex",
        "socket.getnameinfo",
        "socket.getfqdn",
        "socket.sethostname",
        "urllib.Request",
        "http.client.connect",
        "http.client.send",
        "ftplib.connect",
        "ftplib.sendcmd",
        "smtplib.connect",
        "imaplib.open",
        "poplib.connect",
        "telnetlib.open",
        "webbrowser.open",
    }
)
_HARDWARE_DEVICE_RE = re.compile(
    r"^(?:/dev/(?:tty|cu\.|hidraw|bus/usb|spidev|i2c-)|\\\\\.\\com\d+|com\d+)$",
    re.IGNORECASE,
)


class OfflineReplayHardwareBlockedError(BoundaryViolationError):
    """离线重放期间尝试访问硬件、Agent Bridge、采集接口或网络时抛出。"""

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
        return _GUARD_LOCKED or _GUARD_DEPTH > 0 or os.environ.get(OFFLINE_REPLAY_ENV) == "1"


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
    """在硬件/Bridge/网络/采集入口处校验离线重放守卫，激活时立即记录并拒绝。"""
    if not is_offline_replay_active():
        return
    record_blocked_attempt(operation, target)
    raise OfflineReplayHardwareBlockedError(
        f"离线重放模式下禁止执行硬件、Bridge、网络或在线采集操作：{operation}",
        operation=operation,
        target=target,
    )


def get_blocked_hardware_attempts() -> tuple[dict[str, str], ...]:
    """返回当前离线重放窗口内累计拦截的硬件/网络调用记录副本。"""
    with _GUARD_LOCK:
        return tuple(dict(item) for item in _BLOCKED_ATTEMPTS)


def _format_audit_target(event: str, args: tuple[Any, ...]) -> str:
    """从 PEP 578 审计参数中提取脱敏且简短的目标描述。"""
    if not args:
        return ""
    if event in ("http.client.connect", "socket.getaddrinfo") and len(args) >= 2:
        return f"{args[0]}:{args[1]}"[:120]
    if event == "socket.connect" and len(args) >= 2:
        return str(args[1])[:120]
    return str(args[0])[:120]


def _is_hardware_device_path(raw: object) -> bool:
    """判断 open 审计事件路径是否指向串口、USB、HID、SPI 或 I2C 硬件设备节点。"""
    if isinstance(raw, bytes):
        text = os.fsdecode(raw)
    elif isinstance(raw, (str, os.PathLike)):
        text = os.fspath(raw)
    else:
        return False
    return bool(_HARDWARE_DEVICE_RE.match(text.strip()))


def _offline_replay_audit_hook(event: str, args: tuple[Any, ...]) -> None:
    """不可撤销的 PEP 578 审计钩子：拦截离线重放子进程内全部套接字、HTTP 与硬件设备访问。"""
    if not is_offline_replay_active():
        return
    if event in _BLOCKED_NETWORK_AUDIT_EVENTS:
        assert_hardware_allowed(event, target=_format_audit_target(event, args))
        return
    if event == "open" and args and _is_hardware_device_path(args[0]):
        assert_hardware_allowed("hardware_device_open", target=str(args[0])[:120])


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


def lock_offline_replay_guard() -> None:
    """在独立重放子进程内永久锁定离线守卫并安装不可撤销的 PEP 578 网络/硬件审计钩子。"""
    global _GUARD_LOCKED, _GUARD_DEPTH, _AUDIT_HOOK_INSTALLED
    with _GUARD_LOCK:
        if _GUARD_DEPTH == 0:
            _BLOCKED_ATTEMPTS.clear()
            os.environ[OFFLINE_REPLAY_ENV] = "1"
            _install_network_patches()
            _GUARD_DEPTH = 1
        _GUARD_LOCKED = True
        should_install = not _AUDIT_HOOK_INSTALLED
        _AUDIT_HOOK_INSTALLED = True
    if should_install:
        sys.addaudithook(_offline_replay_audit_hook)


def _deactivate_unlocked() -> tuple[dict[str, str], ...]:
    """在持有守卫锁下递减可解除守卫计数并在归零时恢复补丁。"""
    global _GUARD_DEPTH
    attempts = tuple(dict(item) for item in _BLOCKED_ATTEMPTS)
    if _GUARD_DEPTH > 0:
        _GUARD_DEPTH -= 1
    if _GUARD_DEPTH == 0:
        os.environ.pop(OFFLINE_REPLAY_ENV, None)
        _restore_network_patches()
        _BLOCKED_ATTEMPTS.clear()
    return attempts


def deactivate_offline_replay_guard() -> tuple[dict[str, str], ...]:
    """关闭可解除的离线守卫；若守卫已锁定（独立重放子进程）则拒绝关闭并记录阻断尝试。"""
    with _GUARD_LOCK:
        if not _GUARD_LOCKED:
            return _deactivate_unlocked()
    record_blocked_attempt("deactivate_offline_replay_guard", "locked")
    raise OfflineReplayHardwareBlockedError(
        "离线重放守卫已在独立子进程中永久锁定，禁止关闭或绕过。",
        operation="deactivate_offline_replay_guard",
        target="locked",
    )
