"""离线重放期间的硬件、Bridge 与网络访问运行期阻断守卫（T21 / A7）。"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.request
from collections.abc import Callable
from typing import Any

from emberlab.isolation import BoundaryViolationError

OFFLINE_REPLAY_ENV = "EMBERLAB_OFFLINE_REPLAY"
_GUARD_CHECK_AUDIT_EVENT = "emberlab.offline_replay.guard_check"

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
    safe_op = str(operation)
    safe_target = str(target)[:160]
    with _GUARD_LOCK:
        if len(_BLOCKED_ATTEMPTS) < 64:
            _BLOCKED_ATTEMPTS.append({"operation": safe_op, "target": safe_target})


def _make_assert_hardware_allowed() -> Callable[[str, str], None]:
    """构造闭包绑定 C 层 sys.audit 的守卫校验入口，防止经模块全局改写清空拦截证据。"""
    raw_audit = sys.audit
    event_name = _GUARD_CHECK_AUDIT_EVENT
    to_str = str

    def _assert_hardware_allowed(operation: str, target: str = "") -> None:
        """在硬件/Bridge/网络/采集入口处校验离线重放守卫；锁定态直接经 PEP 578 钩子拦截。"""
        raw_audit(event_name, to_str(operation), to_str(target))
        if not is_offline_replay_active():
            return
        record_blocked_attempt(operation, target)
        raise OfflineReplayHardwareBlockedError(
            f"离线重放模式下禁止执行硬件、Bridge、网络或在线采集操作：{operation}",
            operation=operation,
            target=target,
        )

    return _assert_hardware_allowed


assert_hardware_allowed = _make_assert_hardware_allowed()


def get_blocked_hardware_attempts() -> tuple[dict[str, str], ...]:
    """返回当前离线重放窗口内累计拦截的硬件/网络调用记录副本。"""
    with _GUARD_LOCK:
        return tuple(dict(item) for item in _BLOCKED_ATTEMPTS)


def _make_network_blockers(
    check_fn: Callable[[str, str], None],
) -> tuple[Callable[..., Any], Callable[..., Any], Callable[..., Any]]:
    """构造闭包绑定原始守卫校验入口的 urllib 与 httpx 拦截包装器，防止被模块全局覆写绕过。"""
    get_attr = getattr
    to_str = str

    def _urlopen(url: Any, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        target = get_attr(url, "full_url", to_str(url))
        check_fn("urllib.request.urlopen", to_str(target))
        raise AssertionError("unreachable")

    def _httpx_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        target = to_str(get_attr(request, "url", ""))
        check_fn("httpx.Client.send", target)
        raise AssertionError("unreachable")

    async def _httpx_async_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        target = to_str(get_attr(request, "url", ""))
        check_fn("httpx.AsyncClient.send", target)
        raise AssertionError("unreachable")

    return (_urlopen, _httpx_send, _httpx_async_send)


_blocked_urlopen, _blocked_httpx_send, _blocked_httpx_async_send = _make_network_blockers(
    assert_hardware_allowed
)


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


def _build_locked_hook_bundle(
    sink_fd: int | None,
) -> tuple[
    Callable[[str, tuple[Any, ...]], None],
    Callable[[], tuple[dict[str, str], ...]],
]:
    """构造完全闭包固化的 PEP 578 审计钩子与只读读取器，不依赖任何可变模块全局。"""
    guard_check_event = _GUARD_CHECK_AUDIT_EVENT
    blocked_events = _BLOCKED_NETWORK_AUDIT_EVENTS
    hw_re = _HARDWARE_DEVICE_RE
    err_cls = OfflineReplayHardwareBlockedError
    private_lock = threading.Lock()
    private_attempts: list[dict[str, str]] = []
    os_write = os.write
    json_dumps = json.dumps
    fsdecode = os.fsdecode
    fspath = os.fspath
    pathlike = os.PathLike
    to_str = str
    is_inst = isinstance
    get_len = len

    def _write_sink_line(entry: dict[str, str]) -> None:
        if sink_fd is None:
            return
        raw = (json_dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            os_write(sink_fd, raw)
        except OSError:
            pass

    def _record_private(op: str, target: str) -> None:
        entry = {"operation": to_str(op), "target": to_str(target)[:160]}
        with private_lock:
            if get_len(private_attempts) < 64:
                private_attempts.append(entry)
        _write_sink_line(entry)

    def _extract_target(event: str, args: tuple[Any, ...]) -> str:
        if not args:
            return ""
        if event in ("http.client.connect", "socket.getaddrinfo") and get_len(args) >= 2:
            return f"{args[0]}:{args[1]}"[:120]
        if event == "socket.connect" and get_len(args) >= 2:
            return to_str(args[1])[:120]
        return to_str(args[0])[:120]

    def _matches_hw_device(raw: object) -> bool:
        if is_inst(raw, bytes):
            text = fsdecode(raw)
        elif is_inst(raw, (str, pathlike)):
            text = fspath(raw)
        else:
            return False
        return bool(hw_re.match(text.strip()))

    def _locked_audit_hook(event: str, args: tuple[Any, ...]) -> None:
        if event == guard_check_event:
            op = to_str(args[0]) if get_len(args) >= 1 else guard_check_event
            target = to_str(args[1])[:160] if get_len(args) >= 2 else ""
            _record_private(op, target)
            raise err_cls(
                f"离线重放模式下禁止执行硬件、Bridge、网络或在线采集操作：{op}",
                operation=op,
                target=target,
            )
        if event in blocked_events:
            target = _extract_target(event, args)
            _record_private(event, target)
            raise err_cls(
                f"离线重放模式下禁止执行硬件、Bridge、网络或在线采集操作：{event}",
                operation=event,
                target=target,
            )
        if event == "open" and args and _matches_hw_device(args[0]):
            target = to_str(args[0])[:120]
            _record_private("hardware_device_open", target)
            raise err_cls(
                f"离线重放模式下禁止打开硬件设备节点：{target}",
                operation="hardware_device_open",
                target=target,
            )

    def _read_private_attempts() -> tuple[dict[str, str], ...]:
        with private_lock:
            return tuple(dict(item) for item in private_attempts)

    return (_locked_audit_hook, _read_private_attempts)


def activate_offline_replay_guard() -> None:
    """开启离线重放硬件与网络阻断守卫（支持重入计数）。"""
    global _GUARD_DEPTH
    with _GUARD_LOCK:
        if _GUARD_DEPTH == 0:
            _BLOCKED_ATTEMPTS.clear()
            os.environ[OFFLINE_REPLAY_ENV] = "1"
            _install_network_patches()
        _GUARD_DEPTH += 1


def install_locked_offline_replay_hook(
    *,
    sink_fd: int | None = None,
) -> Callable[[], tuple[dict[str, str], ...]]:
    """永久锁定离线守卫并安装不依赖模块全局的 PEP 578 审计钩子，返回私有记录读取器。"""
    global _GUARD_LOCKED, _GUARD_DEPTH, _AUDIT_HOOK_INSTALLED
    hook, read_private = _build_locked_hook_bundle(sink_fd)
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
        sys.addaudithook(hook)
    return read_private


def lock_offline_replay_guard() -> None:
    """在独立重放子进程内永久锁定离线守卫并安装不可撤销的 PEP 578 网络/硬件审计钩子。"""
    install_locked_offline_replay_hook(sink_fd=None)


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


def _make_deactivate_offline_replay_guard() -> Callable[[], tuple[dict[str, str], ...]]:
    """构造闭包绑定 C 层 sys.audit 的守卫关闭入口，锁定态下无法被绕过或隐藏证据。"""
    raw_audit = sys.audit
    event_name = _GUARD_CHECK_AUDIT_EVENT

    def _deactivate_offline_replay_guard() -> tuple[dict[str, str], ...]:
        """关闭可解除的离线守卫；若守卫已锁定（独立重放子进程）则经 PEP 578 钩子直接拦截。"""
        raw_audit(event_name, "deactivate_offline_replay_guard", "locked")
        with _GUARD_LOCK:
            if not _GUARD_LOCKED:
                return _deactivate_unlocked()
        record_blocked_attempt("deactivate_offline_replay_guard", "locked")
        raise OfflineReplayHardwareBlockedError(
            "离线重放守卫已在独立子进程中永久锁定，禁止关闭或绕过。",
            operation="deactivate_offline_replay_guard",
            target="locked",
        )

    return _deactivate_offline_replay_guard


deactivate_offline_replay_guard = _make_deactivate_offline_replay_guard()
