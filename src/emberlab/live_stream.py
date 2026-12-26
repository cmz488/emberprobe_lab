"""EmberProbe 契约源增量实时拉取、有界实时窗口流与能力失败诊断。"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Protocol

from emberlab.bridge import DEFAULT_PROBE_TIMEOUT_S, BridgeDescriptor, EmberProbeBridgeProbe
from emberlab.bridge_contract import (
    DEFAULT_TRACKER_MAX_BOUNDARIES,
    DEFAULT_TRACKER_MAX_HISTORY,
    ESTIMATED_TRACKER_CURSOR_BYTES,
    ESTIMATED_TRACKER_HISTORY_ENTRY_BYTES,
    PROPOSED_REALTIME_METHODS,
    BridgeChannelDescriptor,
    BridgeContinuationOutcome,
    BridgeContinuationTracker,
    BridgeHistoryQueryPage,
    BridgeOutcomeKind,
    BridgeRealtimeCapability,
    BridgeSubscription,
    ClockSourceRole,
    ContractValidationError,
    InterfaceStatus,
    assert_not_legacy_realtime_masquerade,
    classify_bridge_error,
    evaluate_bridge_capabilities,
    parse_bridge_history_query_response,
    parse_bridge_pull_response,
    parse_bridge_subscription,
    probe_bridge_realtime_capability,
    subscription_metadata_bytes,
)
from emberlab.data import Batch, Channel, QualityFlag, Session, SessionBoundary
from emberlab.doctor import CheckResult
from emberlab.window import (
    ESTIMATED_DEDUP_ENTRY_BYTES,
    CacheBudget,
    CacheBudgetExceededError,
    DataStream,
    freeze_value,
    thaw_value,
)

DEFAULT_PULL_MAX_BATCHES = 8
DEFAULT_PULL_MAX_SAMPLES = 1024
DEFAULT_PULL_TIMEOUT_MS = 1500
DEFAULT_BRIDGE_CLIENT_NAME = "emberlab"
DEFAULT_MAX_RECORDED_CALLS = 256
TRANSPORT_FAULT_ERROR_CODES = frozenset(
    {"BRIDGE_UNAVAILABLE", "BRIDGE_TIMEOUT", "BRIDGE_RESPONSE_INVALID"}
)
ESTIMATED_TRANSPORT_BOUNDARY_BASE_BYTES = 96
MAX_STORED_CURSOR_PREVIEW_BYTES = 96
MAX_STORED_REASON_BYTES = 160
MAX_STORED_SEQ_PREVIEW_ITEMS = 8
ESTIMATED_STORED_SEQ_ITEM_BYTES = 16
SUMMARY_STORAGE_RESERVE_BYTES = 832


def _utf8_len(value: str | None) -> int:
    """计算可选字符串的 UTF-8 实际字节长度。"""
    return 0 if value is None else len(value.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限安全截断超长文本，保留总字节数与短摘要，避免永久滞留大字符串。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    digest8 = hashlib.sha256(raw).hexdigest()[:8]
    suffix = f"...[{len(raw)}B:{digest8}]"
    suffix_bytes = len(suffix.encode("utf-8"))
    keep = max(0, max_bytes - suffix_bytes)
    prefix = raw[:keep].decode("utf-8", errors="ignore")
    return f"{prefix}{suffix}"


def _sanitize_optional_str(value: str | None, max_bytes: int) -> str | None:
    """对可选字符串执行 UTF-8 上限截断。"""
    return None if value is None else _truncate_utf8(value, max_bytes)


def _sanitize_boundary(boundary: SessionBoundary | None) -> SessionBoundary | None:
    """截断边界 reason，防止滞留超长错误文本。"""
    if boundary is None:
        return None
    return SessionBoundary(
        kind=_truncate_utf8(boundary.kind, 64),
        timestamp=boundary.timestamp,
        received_at=boundary.received_at,
        reason=_truncate_utf8(boundary.reason, MAX_STORED_REASON_BYTES),
        batch_seq=boundary.batch_seq,
    )


def _truncate_seqs(
    seqs: tuple[int, ...],
    max_items: int = MAX_STORED_SEQ_PREVIEW_ITEMS,
) -> tuple[int, ...]:
    """截断常驻批次序号元组至尾部固定条数，避免单页大批量序号常驻内存。"""
    if len(seqs) <= max_items:
        return seqs
    return seqs[-max_items:]


def _sanitize_outcome(outcome: BridgeContinuationOutcome) -> BridgeContinuationOutcome:
    """构造仅保留有界游标预览、原因文本与尾部序号预览的常驻续读摘要。"""
    return BridgeContinuationOutcome(
        ok=outcome.ok,
        outcome_kind=outcome.outcome_kind,
        interface_status=outcome.interface_status,
        error_code=outcome.error_code,
        session_id=_sanitize_optional_str(outcome.session_id, MAX_STORED_CURSOR_PREVIEW_BYTES),
        subscription_id=_sanitize_optional_str(
            outcome.subscription_id, MAX_STORED_CURSOR_PREVIEW_BYTES
        ),
        cursor=_sanitize_optional_str(outcome.cursor, MAX_STORED_CURSOR_PREVIEW_BYTES),
        next_cursor=_sanitize_optional_str(outcome.next_cursor, MAX_STORED_CURSOR_PREVIEW_BYTES),
        history_revision=outcome.history_revision,
        clock_source=outcome.clock_source,
        time_source_role=outcome.time_source_role,
        missing_sample_count=outcome.missing_sample_count,
        accepted_batch_seqs=_truncate_seqs(outcome.accepted_batch_seqs),
        retransmitted_batch_seqs=_truncate_seqs(outcome.retransmitted_batch_seqs),
        retry_same_cursor_safe=outcome.retry_same_cursor_safe,
        requires_resubscribe=outcome.requires_resubscribe,
        requires_user_reconfirm=outcome.requires_user_reconfirm,
        can_masquerade_via_csv=outcome.can_masquerade_via_csv,
        offline_recording_allowed=outcome.offline_recording_allowed,
        boundary=_sanitize_boundary(outcome.boundary),
        reason=_truncate_utf8(outcome.reason, MAX_STORED_REASON_BYTES),
        earliest_available_cursor=_sanitize_optional_str(
            outcome.earliest_available_cursor, MAX_STORED_CURSOR_PREVIEW_BYTES
        ),
        latest_available_cursor=_sanitize_optional_str(
            outcome.latest_available_cursor, MAX_STORED_CURSOR_PREVIEW_BYTES
        ),
        current_session_id=_sanitize_optional_str(
            outcome.current_session_id, MAX_STORED_CURSOR_PREVIEW_BYTES
        ),
    )


def _sanitize_details(details: Mapping[str, object]) -> dict[str, object]:
    """截断诊断详情映射中的长字符串，防止拒绝响应在诊断对象中常驻大文本。"""
    cleaned: dict[str, object] = {}
    for key, val in details.items():
        cleaned[key] = (
            _truncate_utf8(val, MAX_STORED_CURSOR_PREVIEW_BYTES) if isinstance(val, str) else val
        )
    return cleaned


def _sanitize_diagnostic(
    diag: RealtimeFailureDiagnostic | None,
) -> RealtimeFailureDiagnostic | None:
    """构造有界长度的常驻失败诊断对象。"""
    if diag is None:
        return None
    return RealtimeFailureDiagnostic(
        code=_truncate_utf8(diag.code, 64),
        outcome_kind=diag.outcome_kind,
        reason=_truncate_utf8(diag.reason, MAX_STORED_REASON_BYTES),
        interface_status=diag.interface_status,
        missing_realtime_methods=diag.missing_realtime_methods,
        legacy_snapshot_methods=diag.legacy_snapshot_methods,
        can_masquerade_via_csv=diag.can_masquerade_via_csv,
        offline_recording_allowed=diag.offline_recording_allowed,
        remediation=tuple(_truncate_utf8(tip, MAX_STORED_REASON_BYTES) for tip in diag.remediation),
        details=_sanitize_details(diag.details),
    )


def _stored_summary_bytes(
    outcome: BridgeContinuationOutcome | None,
    diag: RealtimeFailureDiagnostic | None,
) -> int:
    """估算常驻 _last_outcome 与 _last_error 字符串及序号元组的实际字节数。"""
    total = 0
    if outcome is not None:
        seq_items = len(outcome.accepted_batch_seqs) + len(outcome.retransmitted_batch_seqs)
        total += (
            _utf8_len(outcome.cursor)
            + _utf8_len(outcome.next_cursor)
            + _utf8_len(outcome.reason)
            + _utf8_len(outcome.earliest_available_cursor)
            + _utf8_len(outcome.latest_available_cursor)
            + _utf8_len(outcome.current_session_id)
            + seq_items * ESTIMATED_STORED_SEQ_ITEM_BYTES
        )
    if diag is not None:
        total += _utf8_len(diag.code) + _utf8_len(diag.reason)
    return total


def _projected_min_bytes(subscription: BridgeSubscription, cursor: str) -> int:
    """计算维持当前订阅静态元数据与指定不可淘汰当前游标所需的最小总字节数。"""
    return (
        subscription_metadata_bytes(subscription)
        + ESTIMATED_TRACKER_CURSOR_BYTES
        + _utf8_len(cursor)
        + ESTIMATED_TRACKER_HISTORY_ENTRY_BYTES
        + _utf8_len(subscription.session.session_id)
        + _utf8_len(subscription.subscription_id)
        + ESTIMATED_DEDUP_ENTRY_BYTES
        + SUMMARY_STORAGE_RESERVE_BYTES
    )

StartPosition = Literal["latest", "earliest"]


class BridgeRpcClient(Protocol):
    """EmberProbe Agent Bridge 契约调用传输协议（支持真实 HTTP 与离线契约源）。"""

    @property
    def source_ref(self) -> str:
        """返回不含敏感凭据的端点或契约源引用标识。"""

    def call(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, object]:
        """调用单个 Bridge RPC 方法并返回 JSON 响应信封。"""

    def close(self) -> None:
        """释放底层连接资源。"""


@dataclass(frozen=True)
class RealtimeFailureDiagnostic:
    """无法获得实时能力或绑定会话失败时的结构化诊断报告。"""

    code: str
    outcome_kind: BridgeOutcomeKind
    reason: str
    interface_status: InterfaceStatus = "baseline_48c61bce"
    missing_realtime_methods: tuple[str, ...] = ()
    legacy_snapshot_methods: tuple[str, ...] = ()
    can_masquerade_via_csv: bool = False
    offline_recording_allowed: bool = True
    remediation: tuple[str, ...] = ()
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """强制禁止旧版 CSV 伪装实时订阅并冻结嵌套字段。"""
        if self.can_masquerade_via_csv:
            raise ValueError("旧版 Bridge 严禁通过 CSV 轮询或有限采样伪装实时订阅")
        object.__setattr__(self, "missing_realtime_methods", tuple(self.missing_realtime_methods))
        object.__setattr__(self, "legacy_snapshot_methods", tuple(self.legacy_snapshot_methods))
        object.__setattr__(self, "remediation", tuple(self.remediation))
        object.__setattr__(self, "details", freeze_value(dict(self.details)))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的诊断字典（不含敏感凭据）。"""
        return {
            "code": self.code,
            "outcome_kind": self.outcome_kind,
            "reason": self.reason,
            "interface_status": self.interface_status,
            "missing_realtime_methods": list(self.missing_realtime_methods),
            "legacy_snapshot_methods": list(self.legacy_snapshot_methods),
            "can_masquerade_via_csv": self.can_masquerade_via_csv,
            "offline_recording_allowed": self.offline_recording_allowed,
            "remediation": list(self.remediation),
            "details": thaw_value(self.details),
        }


class RealtimeCapabilityError(RuntimeError):
    """实时能力缺失、Bridge 不可达或会话绑定校验失败时抛出的结构化异常。"""

    def __init__(self, diagnostic: RealtimeFailureDiagnostic) -> None:
        super().__init__(diagnostic.reason)
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class WorkspaceRealtimeStatus:
    """指定工作区的 EmberProbe Bridge 发现与实时能力诊断结果。"""

    workspace: Path
    realtime_available: bool
    descriptor: BridgeDescriptor | None = None
    capability: BridgeRealtimeCapability | None = None
    diagnostic: RealtimeFailureDiagnostic | None = None
    offline_recording_allowed: bool = True

    def to_dict(self) -> dict[str, object]:
        """导出脱敏后的工作区实时能力诊断字典（绝不输出 Bridge token）。"""
        descriptor_summary: dict[str, object] | None = None
        if self.descriptor is not None:
            descriptor_summary = {
                "endpoint": self.descriptor.endpoint,
                "source": self.descriptor.source,
                "instance_id": self.descriptor.instance_id,
                "host_app": self.descriptor.host_app,
                "matched_root": self.descriptor.matched_root,
            }
        return {
            "workspace": str(self.workspace),
            "realtime_available": self.realtime_available,
            "descriptor": descriptor_summary,
            "capability": None if self.capability is None else self.capability.to_dict(),
            "diagnostic": None if self.diagnostic is None else self.diagnostic.to_dict(),
            "offline_recording_allowed": self.offline_recording_allowed,
        }


@dataclass(frozen=True)
class LivePullStepResult:
    """单次实时增量拉取步骤的结果视图（LiveDataStream 仅常驻无样本有界摘要）。"""

    outcome: BridgeContinuationOutcome
    batches: tuple[Batch, ...] = ()
    has_more: bool = False
    diagnostic: RealtimeFailureDiagnostic | None = None
    accepted_batch_count: int = 0
    accepted_sample_count: int = 0
    retransmitted_batch_count: int = 0
    transport_boundary: SessionBoundary | None = None
    gap_candidate_batches: tuple[Batch, ...] = ()

    def __post_init__(self) -> None:
        """冻结本轮接受的批次元组并同步精确计数摘要。"""
        frozen_batches = tuple(self.batches)
        object.__setattr__(self, "batches", frozen_batches)
        object.__setattr__(self, "gap_candidate_batches", tuple(self.gap_candidate_batches))
        if self.accepted_batch_count == 0:
            batch_count = (
                len(frozen_batches)
                if frozen_batches
                else len(self.outcome.accepted_batch_seqs)
            )
            object.__setattr__(self, "accepted_batch_count", batch_count)
        if frozen_batches and self.accepted_sample_count == 0:
            total_samples = sum(len(batch.samples) for batch in frozen_batches)
            object.__setattr__(self, "accepted_sample_count", total_samples)
        if self.retransmitted_batch_count == 0 and self.outcome.retransmitted_batch_seqs:
            object.__setattr__(
                self,
                "retransmitted_batch_count",
                len(self.outcome.retransmitted_batch_seqs),
            )

    def without_batches(self) -> LivePullStepResult:
        """返回剥离原始批次对象并截断超长字符串与序号元组的 O(1) 摘要视图。"""
        return LivePullStepResult(
            outcome=_sanitize_outcome(self.outcome),
            batches=(),
            has_more=self.has_more,
            diagnostic=_sanitize_diagnostic(self.diagnostic),
            accepted_batch_count=self.accepted_batch_count,
            accepted_sample_count=self.accepted_sample_count,
            retransmitted_batch_count=self.retransmitted_batch_count,
            transport_boundary=_sanitize_boundary(self.transport_boundary),
            gap_candidate_batches=(),
        )

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的拉取步骤摘要。"""
        return {
            "outcome": self.outcome.to_dict(),
            "accepted_batch_count": self.accepted_batch_count,
            "accepted_sample_count": self.accepted_sample_count,
            "retransmitted_batch_count": self.retransmitted_batch_count,
            "has_more": self.has_more,
            "diagnostic": None if self.diagnostic is None else self.diagnostic.to_dict(),
            "transport_boundary": (
                None if self.transport_boundary is None else self.transport_boundary.to_dict()
            ),
        }


@dataclass(frozen=True)
class LiveHistoryQueryResult:
    """单次 lab.history.query 历史补读查询的结构化结果。"""

    ok: bool
    page: BridgeHistoryQueryPage | None = None
    outcome: BridgeContinuationOutcome | None = None
    diagnostic: RealtimeFailureDiagnostic | None = None

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的历史补读查询摘要。"""
        return {
            "ok": self.ok,
            "page": None if self.page is None else self.page.to_dict(),
            "outcome": None if self.outcome is None else self.outcome.to_dict(),
            "diagnostic": None if self.diagnostic is None else self.diagnostic.to_dict(),
        }


@dataclass(frozen=True)
class LiveStreamStatus:
    """实时有界数据流的当前绑定身份、游标、传输断线状态与元数据占用快照。"""

    session_id: str
    subscription_id: str
    consumer_id: str
    source_ref: str
    state: str
    current_cursor: str
    history_revision: int
    clock_source: str
    time_source_role: ClockSourceRole
    time_unit: str
    independent_of_chart_ui: bool
    channel_ids: tuple[str, ...]
    visible_channel_ids: tuple[str, ...]
    hidden_channel_ids: tuple[str, ...]
    rejected_channels: tuple[Mapping[str, object], ...]
    total_accepted_batches: int
    retransmit_count: int
    known_cursor_count: int
    tracker_dedup_count: int
    tracker_boundary_count: int
    tracker_evicted_history_count: int
    tracker_evicted_cursor_count: int
    tracker_evicted_boundary_count: int
    transport_disconnected: bool = False
    transport_boundary_count: int = 0
    last_error: RealtimeFailureDiagnostic | None = None

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的实时流状态摘要。"""
        return {
            "session_id": self.session_id,
            "subscription_id": self.subscription_id,
            "consumer_id": self.consumer_id,
            "source_ref": self.source_ref,
            "state": self.state,
            "current_cursor": self.current_cursor,
            "history_revision": self.history_revision,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "time_unit": self.time_unit,
            "independent_of_chart_ui": self.independent_of_chart_ui,
            "channel_ids": list(self.channel_ids),
            "visible_channel_ids": list(self.visible_channel_ids),
            "hidden_channel_ids": list(self.hidden_channel_ids),
            "rejected_channels": [thaw_value(item) for item in self.rejected_channels],
            "total_accepted_batches": self.total_accepted_batches,
            "retransmit_count": self.retransmit_count,
            "known_cursor_count": self.known_cursor_count,
            "tracker_dedup_count": self.tracker_dedup_count,
            "tracker_boundary_count": self.tracker_boundary_count,
            "tracker_evicted_history_count": self.tracker_evicted_history_count,
            "tracker_evicted_cursor_count": self.tracker_evicted_cursor_count,
            "tracker_evicted_boundary_count": self.tracker_evicted_boundary_count,
            "transport_disconnected": self.transport_disconnected,
            "transport_boundary_count": self.transport_boundary_count,
            "last_error": None if self.last_error is None else self.last_error.to_dict(),
        }


def _validate_positive_int(value: object, label: str) -> int:
    """校验并返回非布尔正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数：{value}")
    return value


def _validate_non_negative_int(value: object, label: str) -> int:
    """校验并返回非布尔非负整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} 必须为非负整数：{value}")
    return value


def _validate_method_name(method: object) -> str:
    """校验 RPC 方法名非空且未违反禁止 CSV 伪装红线。"""
    if not isinstance(method, str) or not method.strip():
        raise ValueError("Bridge RPC 方法名必须为非空字符串")
    cleaned = method.strip()
    assert_not_legacy_realtime_masquerade(cleaned)
    return cleaned


def _extract_safe_request_context(
    method: str,
    params: Mapping[str, object],
) -> dict[str, object]:
    """提取不含凭据的请求上下文用于传输超时或断连错误信封。"""
    details: dict[str, object] = {"method": method, "missing_sample_count": None}
    for key in ("session_id", "subscription_id", "cursor"):
        raw = params.get(key)
        if isinstance(raw, str) and raw.strip():
            details[key] = raw.strip()
    return details


def _build_transport_error_envelope(
    code: str,
    message: str,
    method: str,
    params: Mapping[str, object],
    *,
    extra_details: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """将客户端传输异常或畸形 HTTP 响应归一化为契约错误信封。"""
    details = _extract_safe_request_context(method, params)
    if extra_details:
        details.update(extra_details)
    return {
        "ok": False,
        "error": {
            "code": code,
            "category": "extension",
            "stage": "request",
            "message": message,
            "retryable": code == "BRIDGE_TIMEOUT",
            "details": details,
        },
    }


class HttpBridgeRpcClient:
    """基于 httpx 的本地 127.0.0.1 Agent Bridge HTTP 契约客户端。"""

    def __init__(
        self,
        descriptor: BridgeDescriptor,
        *,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        client_name: str = DEFAULT_BRIDGE_CLIENT_NAME,
        transport: Any = None,
    ) -> None:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError(f"timeout_s 必须为正数：{timeout_s}")
        self._descriptor = descriptor
        self._timeout_s = float(timeout_s)
        self._client_name = client_name
        self._transport = transport
        self._client: Any = None
        self._closed = False

    @property
    def source_ref(self) -> str:
        """返回不含 token 的本地 Bridge 引用标识。"""
        base = f"bridge://{self._descriptor.host}:{self._descriptor.port}"
        if self._descriptor.instance_id:
            return f"{base}/{self._descriptor.instance_id}"
        return base

    def _ensure_client(self) -> Any:
        """按需初始化复用的 httpx.Client，禁用环境变量代理干扰本地回环。"""
        if self._client is not None:
            return self._client
        import httpx

        kwargs: dict[str, Any] = {"timeout": self._timeout_s, "trust_env": False}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        self._client = httpx.Client(**kwargs)
        return self._client

    def call(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, object]:
        """向本地 Agent Bridge 发送单次 JSON-RPC 请求并归一化传输异常。"""
        from emberlab._offline_guard import assert_hardware_allowed

        cleaned_method = _validate_method_name(method)
        assert_hardware_allowed("HttpBridgeRpcClient.call", target=cleaned_method)
        if self._closed:
            return _build_transport_error_envelope(
                "BRIDGE_UNAVAILABLE",
                "Bridge HTTP 客户端已关闭。",
                cleaned_method,
                params or {},
            )
        req_params: dict[str, object] = dict(params) if params is not None else {}
        effective_timeout = self._timeout_s if timeout_s is None else float(timeout_s)
        headers = {
            "Authorization": f"Bearer {self._descriptor.token}",
            "Content-Type": "application/json",
            "X-EmberProbe-Channel": "mcp",
            "X-EmberProbe-Client": self._client_name,
        }

        import httpx

        try:
            client = self._ensure_client()
            response = client.post(
                self._descriptor.endpoint,
                headers=headers,
                json={"method": cleaned_method, "params": req_params},
                timeout=effective_timeout,
            )
        except httpx.ConnectTimeout:
            return _build_transport_error_envelope(
                "BRIDGE_UNAVAILABLE",
                "连接本地 Agent Bridge 端点超时（端点不可达或已断开）。",
                cleaned_method,
                req_params,
            )
        except httpx.TimeoutException:
            return _build_transport_error_envelope(
                "BRIDGE_TIMEOUT",
                f"Agent Bridge 请求超时（>{effective_timeout:.2f}s）。",
                cleaned_method,
                req_params,
            )
        except httpx.HTTPError:
            return _build_transport_error_envelope(
                "BRIDGE_UNAVAILABLE",
                "无法连接到本地 Agent Bridge 端点。",
                cleaned_method,
                req_params,
            )

        try:
            payload = response.json()
        except ValueError:
            return _build_transport_error_envelope(
                "BRIDGE_RESPONSE_INVALID",
                f"Agent Bridge 返回非 JSON 响应（HTTP {response.status_code}）。",
                cleaned_method,
                req_params,
                extra_details={"status_code": int(response.status_code)},
            )
        if not isinstance(payload, dict):
            return _build_transport_error_envelope(
                "BRIDGE_RESPONSE_INVALID",
                "Agent Bridge 响应顶层必须为 JSON 对象。",
                cleaned_method,
                req_params,
                extra_details={"status_code": int(response.status_code)},
            )
        return payload

    def close(self) -> None:
        """关闭底层 httpx 连接池。"""
        self._closed = True
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> HttpBridgeRpcClient:
        """支持上下文管理器自动关闭连接。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时释放连接。"""
        self.close()


def _default_realtime_capabilities() -> dict[str, object]:
    """构造声明全部拟议实时方法的默认契约 capabilities 响应。"""
    return {
        "ok": True,
        "result": {
            "protocol": 2,
            "minClientProtocol": 1,
            "methods": ["capabilities", "config.get", *PROPOSED_REALTIME_METHODS],
        },
    }


def _default_unsubscribe_response(params: Mapping[str, object]) -> dict[str, object]:
    """构造不停止上游采样的默认 lab.unsubscribe 响应。"""
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "subscription_id": str(params.get("subscription_id") or ""),
            "released": True,
            "other_consumers_affected": False,
            "sampling_stopped": False,
        },
    }


class ContractBridgeRpcClient:
    """面向离线契约样例与回放测试的内存 Bridge RPC 客户端。"""

    def __init__(
        self,
        *,
        capabilities_response: Mapping[str, object] | None = None,
        subscribe_response: Mapping[str, object]
        | Callable[[Mapping[str, object]], Mapping[str, object]]
        | None = None,
        pull_responses: Sequence[Mapping[str, object]]
        | Callable[[Mapping[str, object]], Mapping[str, object]] = (),
        history_query_response: Mapping[str, object]
        | Callable[[Mapping[str, object]], Mapping[str, object]]
        | None = None,
        unsubscribe_response: Mapping[str, object]
        | Callable[[Mapping[str, object]], Mapping[str, object]]
        | None = None,
        source_ref: str = "contract://bridge-v1",
        max_recorded_calls: int = DEFAULT_MAX_RECORDED_CALLS,
    ) -> None:
        _validate_positive_int(max_recorded_calls, "max_recorded_calls")
        self._source_ref = source_ref
        self._capabilities_response = (
            _default_realtime_capabilities()
            if capabilities_response is None
            else capabilities_response
        )
        self._subscribe_response = subscribe_response
        self._pull_callable = pull_responses if callable(pull_responses) else None
        self._pull_queue: deque[Mapping[str, object]] = (
            deque() if callable(pull_responses) else deque(pull_responses)
        )
        self._history_query_response = history_query_response
        self._unsubscribe_response = unsubscribe_response
        self._recent_calls: deque[tuple[str, Mapping[str, object]]] = deque(
            maxlen=max_recorded_calls
        )
        self._call_count = 0
        self._method_counts: dict[str, int] = {}
        self._closed = False

    @property
    def source_ref(self) -> str:
        """返回契约源引用标识。"""
        return self._source_ref

    @property
    def call_count(self) -> int:
        """返回累计 RPC 调用次数。"""
        return self._call_count

    @property
    def method_counts(self) -> Mapping[str, int]:
        """返回按方法名统计的累计调用次数。"""
        return MappingProxyType(dict(self._method_counts))

    @property
    def recent_calls(self) -> tuple[tuple[str, Mapping[str, object]], ...]:
        """返回有界保留的近期调用记录。"""
        return tuple(self._recent_calls)

    def _resolve_handler(
        self,
        handler: Mapping[str, object]
        | Callable[[Mapping[str, object]], Mapping[str, object]]
        | None,
        params: Mapping[str, object],
        method: str,
    ) -> Mapping[str, object]:
        """求值静态响应字典或回调处理器，未配置时返回 METHOD_NOT_FOUND。"""
        if handler is None:
            return {
                "ok": False,
                "error": {
                    "code": "METHOD_NOT_FOUND",
                    "message": f"Unsupported Agent Bridge method: {method}",
                },
            }
        return handler(params) if callable(handler) else handler

    def _handle_pull(self, params: Mapping[str, object]) -> Mapping[str, object]:
        """分发单次 lab.pull 请求到回调或预设响应队列。"""
        if self._pull_callable is not None:
            return self._pull_callable(params)
        if self._pull_queue:
            return self._pull_queue.popleft()
        return _build_transport_error_envelope(
            "BRIDGE_TIMEOUT",
            "契约源预设拉取序列已耗尽。",
            "lab.pull",
            params,
        )

    def call(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, object]:
        """按契约规则处理 capabilities、lab.subscribe、lab.pull、lab.history.query 与释放。"""
        del timeout_s
        cleaned = _validate_method_name(method)
        req_params: Mapping[str, object] = {} if params is None else dict(params)
        self._call_count += 1
        self._method_counts[cleaned] = self._method_counts.get(cleaned, 0) + 1
        self._recent_calls.append((cleaned, freeze_value(dict(req_params))))  # type: ignore[arg-type]

        if cleaned == "capabilities":
            return self._capabilities_response
        if cleaned == "lab.subscribe":
            return self._resolve_handler(self._subscribe_response, req_params, cleaned)
        if cleaned == "lab.pull":
            return self._handle_pull(req_params)
        if cleaned == "lab.history.query":
            return self._resolve_handler(self._history_query_response, req_params, cleaned)
        if cleaned == "lab.unsubscribe":
            if self._unsubscribe_response is None:
                return _default_unsubscribe_response(req_params)
            return self._resolve_handler(self._unsubscribe_response, req_params, cleaned)
        return self._resolve_handler(None, req_params, cleaned)

    def close(self) -> None:
        """标记契约客户端已关闭。"""
        self._closed = True


def _remediation_for_outcome(outcome_kind: BridgeOutcomeKind) -> tuple[str, ...]:
    """按归一化失败类型生成明确的中文处理建议，始终指明离线录制可用。"""
    offline_tip = (
        "离线录制与历史回放仍可正常使用（可通过 load_recording / RecordingSource 创建运行）。"
    )
    mapping: dict[BridgeOutcomeKind, tuple[str, ...]] = {
        "capability_missing": (
            "升级上游 EmberProbe 到支持 lab.subscribe / lab.pull / "
            "lab.history.query / lab.unsubscribe 的版本。",
            "系统已拒绝使用 variables.exportCsv 或 variables.sample 伪装实时订阅。",
            offline_tip,
        ),
        "cursor_expired": (
            "当前游标已超出上游环形缓冲保留窗口，请显式重建订阅或按策略查询历史。",
            offline_tip,
        ),
        "history_cleared": (
            "上游历史已被清空，请先人工核对数据边界后重新建立订阅，禁止静默拼接。",
            offline_tip,
        ),
        "session_changed": (
            "活动观测会话或固件已切换，请先核对新会话标识并明确确认后重新订阅。",
            offline_tip,
        ),
        "capacity_exceeded": (
            "上游实时订阅消费者或通道数已达上限，请释放空闲订阅或缩减订阅通道后重试。",
            offline_tip,
        ),
        "timeout": (
            "拉取或探活超时，未推断缺失样本数；可保持同一游标安全重试或检查 EmberProbe 响应状态。",
            offline_tip,
        ),
        "unavailable": (
            "请在 VS Code 中打开当前工作区并启用 EmberProbe Agent Bridge 后重试。",
            offline_tip,
        ),
        "conflict": (
            "检测到同序号批次载荷冲突，已原子拒绝并保留原已接受数据，请排查上游重传一致性。",
            offline_tip,
        ),
    }
    return mapping.get(
        outcome_kind,
        (
            "请检查 EmberProbe 扩展状态、工作区信任设置与 Bridge 契约版本一致性。",
            offline_tip,
        ),
    )


def _diagnostic_from_locate_check(check: CheckResult) -> RealtimeFailureDiagnostic:
    """将工作区 Bridge 发现失败结果转换为实时能力诊断。"""
    raw_code = str(check.details.get("code") or "BRIDGE_UNAVAILABLE")
    outcome_kind: BridgeOutcomeKind = (
        "invalid_response" if raw_code == "BRIDGE_DESCRIPTOR_INVALID" else "unavailable"
    )
    remediation = tuple(check.remediation) + (
        "实时能力不可用时，仍可通过 load_recording / RecordingSource 使用离线录制数据。",
    )
    return RealtimeFailureDiagnostic(
        code=raw_code,
        outcome_kind=outcome_kind,
        reason=check.summary,
        interface_status="baseline_48c61bce",
        missing_realtime_methods=PROPOSED_REALTIME_METHODS,
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        remediation=remediation,
        details=dict(check.details),
    )


def _diagnostic_from_capability(
    capability: BridgeRealtimeCapability,
) -> RealtimeFailureDiagnostic:
    """将不支持实时订阅的能力评估结果转换为结构化失败诊断。"""
    default_code = (
        "CAPABILITY_MISSING"
        if capability.outcome_kind == "capability_missing"
        else "BRIDGE_CAPABILITY_UNAVAILABLE"
    )
    return RealtimeFailureDiagnostic(
        code=capability.error_code or default_code,
        outcome_kind=capability.outcome_kind,
        reason=capability.reason,
        interface_status=capability.interface_status,
        missing_realtime_methods=capability.missing_realtime_methods,
        legacy_snapshot_methods=capability.legacy_snapshot_methods,
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        remediation=_remediation_for_outcome(capability.outcome_kind),
        details={
            "bridge_protocol": capability.bridge_protocol,
            "present_methods": list(capability.present_methods),
        },
    )


def _diagnostic_from_outcome(outcome: BridgeContinuationOutcome) -> RealtimeFailureDiagnostic:
    """将失败的续读或订阅错误分类结果转换为结构化诊断。"""
    return RealtimeFailureDiagnostic(
        code=outcome.error_code or outcome.outcome_kind.upper(),
        outcome_kind=outcome.outcome_kind,
        reason=outcome.reason,
        interface_status=outcome.interface_status,
        missing_realtime_methods=(
            PROPOSED_REALTIME_METHODS if outcome.outcome_kind == "capability_missing" else ()
        ),
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        remediation=_remediation_for_outcome(outcome.outcome_kind),
        details={
            "session_id": outcome.session_id,
            "subscription_id": outcome.subscription_id,
            "cursor": outcome.cursor,
            "requires_resubscribe": outcome.requires_resubscribe,
            "requires_user_reconfirm": outcome.requires_user_reconfirm,
            "retry_same_cursor_safe": outcome.retry_same_cursor_safe,
        },
    )


def _diagnostic_from_subscribe_error(
    envelope: Mapping[str, object],
) -> RealtimeFailureDiagnostic:
    """解析 lab.subscribe 失败信封并映射为准确的失败诊断。"""
    err = envelope.get("error") if isinstance(envelope, Mapping) else None
    raw_code = err.get("code") if isinstance(err, Mapping) else None
    if raw_code == "BRIDGE_UNAVAILABLE":
        msg = str(err.get("message") or "无法连接到本地 Agent Bridge 端点。")
        return RealtimeFailureDiagnostic(
            code="BRIDGE_UNAVAILABLE",
            outcome_kind="unavailable",
            reason=msg,
            interface_status="baseline_48c61bce",
            can_masquerade_via_csv=False,
            offline_recording_allowed=True,
            remediation=_remediation_for_outcome("unavailable"),
        )
    outcome = classify_bridge_error(envelope, method="lab.subscribe")
    return _diagnostic_from_outcome(outcome)


def check_realtime_capability(
    rpc_client: BridgeRpcClient,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
) -> BridgeRealtimeCapability:
    """通过契约客户端查询 capabilities 并评估是否具备完整实时订阅能力。"""
    from emberlab._offline_guard import assert_hardware_allowed

    assert_hardware_allowed("check_realtime_capability", target=rpc_client.source_ref)
    envelope = rpc_client.call("capabilities", {}, timeout_s=timeout_s)
    err = envelope.get("error") if isinstance(envelope, Mapping) else None
    code = err.get("code") if isinstance(err, Mapping) else None
    if code == "BRIDGE_TIMEOUT":
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="timeout",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_TIMEOUT",
            reason=str(err.get("message") or "查询 Bridge capabilities 超时。"),
        )
    if code == "BRIDGE_UNAVAILABLE":
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="unavailable",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_UNAVAILABLE",
            reason=str(err.get("message") or "无法连接到 Agent Bridge 端点。"),
        )
    if code in ("UNAUTHORIZED", "WORKSPACE_UNTRUSTED", "AGENT_SKILLS_RETIRED"):
        msg = str(err.get("message") or "Bridge 拒绝了当前请求。")
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="unavailable",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code=str(code),
            reason=f"EmberProbe Bridge 访问被拒绝（{code}）：{msg}",
        )
    return evaluate_bridge_capabilities(envelope)


def inspect_workspace_realtime(
    workspace: Path | str,
    *,
    probe: EmberProbeBridgeProbe | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    transport: Any = None,
) -> WorkspaceRealtimeStatus:
    """检查指定工作区的 Bridge 发现与实时能力，缺失时给出明确原因且确认离线录制可用。"""
    from emberlab._offline_guard import assert_hardware_allowed

    assert_hardware_allowed("inspect_workspace_realtime", target=str(workspace))
    workspace_path = Path(workspace).expanduser().resolve()
    active_probe = probe or EmberProbeBridgeProbe(timeout_s=timeout_s, transport=transport)
    located = active_probe.locate(workspace_path)
    if isinstance(located, CheckResult):
        return WorkspaceRealtimeStatus(
            workspace=workspace_path,
            realtime_available=False,
            diagnostic=_diagnostic_from_locate_check(located),
            offline_recording_allowed=True,
        )

    capability = probe_bridge_realtime_capability(
        located,
        timeout_s=timeout_s,
        transport=transport,
    )
    if capability.realtime_supported:
        return WorkspaceRealtimeStatus(
            workspace=workspace_path,
            realtime_available=True,
            descriptor=located,
            capability=capability,
            diagnostic=None,
            offline_recording_allowed=True,
        )
    return WorkspaceRealtimeStatus(
        workspace=workspace_path,
        realtime_available=False,
        descriptor=located,
        capability=capability,
        diagnostic=_diagnostic_from_capability(capability),
        offline_recording_allowed=True,
    )


def _normalize_one_channel(item: object, idx: int) -> str | dict[str, object]:
    """校验并规范化单条订阅通道输入。"""
    if isinstance(item, str):
        cleaned = item.strip()
        if not cleaned:
            raise ValueError(f"channels[{idx}] 必须为非空字符串")
        return cleaned
    if isinstance(item, Mapping):
        variable = item.get("variable")
        if not isinstance(variable, str) or not variable.strip():
            raise ValueError(f"channels[{idx}] 映射必须包含非空 variable 字段")
        return dict(item)
    raise ValueError(f"channels[{idx}] 必须为变量名字符串或通道定义映射")


def _normalize_subscribe_channels(
    channels: Sequence[str | Mapping[str, object]],
) -> list[str | dict[str, object]]:
    """校验并规范化订阅请求的通道列表。"""
    if isinstance(channels, str) or not channels:
        raise ValueError("channels 必须为非空通道序列（不能为单个字符串）")
    return [_normalize_one_channel(item, idx) for idx, item in enumerate(channels)]


def _resolve_rpc_client(
    *,
    workspace: Path | str | None,
    descriptor: BridgeDescriptor | None,
    rpc_client: BridgeRpcClient | None,
    probe: EmberProbeBridgeProbe | None,
    timeout_s: float,
    transport: Any,
) -> tuple[BridgeRpcClient, bool]:
    """按唯一指定的连接方式解析 RPC 客户端，返回 (client, owns_client)。"""
    provided = sum(item is not None for item in (workspace, descriptor, rpc_client))
    if provided != 1:
        raise ValueError("必须且只能指定 workspace、descriptor 或 rpc_client 之一")
    if rpc_client is not None:
        return (rpc_client, False)
    if descriptor is not None:
        return (HttpBridgeRpcClient(descriptor, timeout_s=timeout_s, transport=transport), True)

    assert workspace is not None
    active_probe = probe or EmberProbeBridgeProbe(timeout_s=timeout_s, transport=transport)
    located = active_probe.locate(workspace)
    if isinstance(located, CheckResult):
        raise RealtimeCapabilityError(_diagnostic_from_locate_check(located))
    return (HttpBridgeRpcClient(located, timeout_s=timeout_s, transport=transport), True)


def _best_effort_unsubscribe(
    rpc_client: BridgeRpcClient,
    subscription_id: str,
    consumer_id: str,
    *,
    timeout_s: float,
) -> Mapping[str, object] | None:
    """尽最大努力释放指定订阅，不停止上游采样且不覆盖主异常。"""
    try:
        return rpc_client.call(
            "lab.unsubscribe",
            {"subscription_id": subscription_id, "consumer_id": consumer_id},
            timeout_s=timeout_s,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class _RequestedChannelSpec:
    """规范化后的单条订阅请求通道规格。"""

    variable: str
    explicit_channel_id: str | None = None


def _extract_requested_specs(
    channels: Sequence[str | dict[str, object]],
) -> list[_RequestedChannelSpec]:
    """将请求通道列表转换为待核对规格列表。"""
    specs: list[_RequestedChannelSpec] = []
    for item in channels:
        if isinstance(item, str):
            specs.append(_RequestedChannelSpec(variable=item, explicit_channel_id=None))
            continue
        raw_cid = item.get("channel_id")
        cid = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
        specs.append(
            _RequestedChannelSpec(variable=str(item["variable"]).strip(), explicit_channel_id=cid)
        )
    return specs


def _match_channel_spec(
    channel: Channel,
    remaining: Sequence[_RequestedChannelSpec],
) -> int | None:
    """按显式 channel_id 优先、再按无别名变量名匹配唯一未消费的请求槽位。"""
    for idx, spec in enumerate(remaining):
        if (
            spec.explicit_channel_id is not None
            and spec.explicit_channel_id == channel.channel_id
            and spec.variable == channel.variable
        ):
            return idx
    for idx, spec in enumerate(remaining):
        if spec.explicit_channel_id is None and spec.variable == channel.variable:
            return idx
    return None


def _validate_consumer_identity(
    subscription: BridgeSubscription,
    expected_consumer_id: str,
) -> None:
    """校验订阅响应的 consumer_id 与本次请求严格一致。"""
    if subscription.consumer_id == expected_consumer_id:
        return
    raise RealtimeCapabilityError(
        RealtimeFailureDiagnostic(
            code="CONSUMER_MISMATCH",
            outcome_kind="invalid_response",
            reason=(
                f"订阅响应消费者标识 {subscription.consumer_id} 与请求标识 "
                f"{expected_consumer_id} 不一致，已拒绝绑定并释放订阅。"
            ),
            interface_status=subscription.interface_status,
            remediation=_remediation_for_outcome("invalid_response"),
            details={
                "expected_consumer_id": expected_consumer_id,
                "actual_consumer_id": subscription.consumer_id,
                "subscription_id": subscription.subscription_id,
            },
        )
    )


def _validate_subscribed_channels(
    subscription: BridgeSubscription,
    requested_channels: Sequence[str | dict[str, object]],
) -> None:
    """校验订阅返回的已接受与已拒绝通道完全归属本次请求，拒绝无关通道或静默遗漏。"""
    remaining = _extract_requested_specs(requested_channels)
    requested_vars = {spec.variable for spec in remaining}

    for desc in subscription.channel_descriptors:
        matched_idx = _match_channel_spec(desc.channel, remaining)
        if matched_idx is None:
            raise RealtimeCapabilityError(
                RealtimeFailureDiagnostic(
                    code="CHANNEL_MISMATCH",
                    outcome_kind="invalid_response",
                    reason=(
                        f"订阅返回了未请求或别名不匹配的通道 "
                        f"{desc.channel.channel_id}（variable={desc.channel.variable}），已拒绝绑定。"
                    ),
                    interface_status=subscription.interface_status,
                    remediation=_remediation_for_outcome("invalid_response"),
                    details={
                        "unexpected_channel_id": desc.channel.channel_id,
                        "unexpected_variable": desc.channel.variable,
                        "subscription_id": subscription.subscription_id,
                    },
                )
            )
        remaining.pop(matched_idx)

    rejected_vars: set[str] = set()
    for item in subscription.rejected_channels:
        raw_var = item.get("variable")
        if not isinstance(raw_var, str) or raw_var.strip() not in requested_vars:
            raise RealtimeCapabilityError(
                RealtimeFailureDiagnostic(
                    code="CHANNEL_MISMATCH",
                    outcome_kind="invalid_response",
                    reason=f"订阅 rejected_channels 包含与请求无关的条目：{raw_var!r}",
                    interface_status=subscription.interface_status,
                    remediation=_remediation_for_outcome("invalid_response"),
                    details={"subscription_id": subscription.subscription_id},
                )
            )
        rejected_vars.add(raw_var.strip())

    unaccounted = [spec.variable for spec in remaining if spec.variable not in rejected_vars]
    if unaccounted:
        raise RealtimeCapabilityError(
            RealtimeFailureDiagnostic(
                code="CHANNEL_MISMATCH",
                outcome_kind="invalid_response",
                reason=(
                    "上游静默遗漏了请求的通道且未列入 rejected_channels："
                    f"{', '.join(unaccounted)}"
                ),
                interface_status=subscription.interface_status,
                remediation=_remediation_for_outcome("invalid_response"),
                details={
                    "unaccounted_variables": unaccounted,
                    "subscription_id": subscription.subscription_id,
                },
            )
        )


def _validate_expected_session(
    subscription: BridgeSubscription,
    expected_session_id: str | None,
) -> None:
    """核对上游返回会话与调用方显式指定的目标会话一致。"""
    expected = expected_session_id.strip() if expected_session_id is not None else None
    if expected is None or subscription.session.session_id == expected:
        return
    raise RealtimeCapabilityError(
        RealtimeFailureDiagnostic(
            code="SESSION_MISMATCH",
            outcome_kind="session_changed",
            reason=(
                f"上游活动会话 {subscription.session.session_id} 与期望绑定会话 "
                f"{expected} 不一致，已释放临时订阅并拒绝绑定。"
            ),
            interface_status=subscription.interface_status,
            remediation=_remediation_for_outcome("session_changed"),
            details={
                "expected_session_id": expected,
                "actual_session_id": subscription.session.session_id,
                "subscription_id": subscription.subscription_id,
            },
        )
    )


def _extract_raw_subscribe_identity(
    sub_resp: Mapping[str, object],
    fallback_consumer: str,
) -> tuple[str | None, str]:
    """在解析完整订阅前提取原始 subscription_id 与 consumer_id，保障任意校验失败均可释放。"""
    raw_result = sub_resp.get("result")
    if not isinstance(raw_result, Mapping):
        return (None, fallback_consumer)
    raw_sub = raw_result.get("subscription_id")
    sub_id = raw_sub.strip() if isinstance(raw_sub, str) and raw_sub.strip() else None
    raw_consumer = raw_result.get("consumer_id")
    consumer = (
        raw_consumer.strip()
        if isinstance(raw_consumer, str) and raw_consumer.strip()
        else fallback_consumer
    )
    return (sub_id, consumer)


def _validate_subscription_budget(
    subscription: BridgeSubscription,
    max_bytes: int | None,
) -> None:
    """在握手阶段校验订阅元数据与初始游标最小开销不超过总字节预算。"""
    if max_bytes is None:
        return
    min_bytes = _projected_min_bytes(subscription, subscription.initial_cursor)
    if min_bytes <= max_bytes:
        return
    raise RealtimeCapabilityError(
        RealtimeFailureDiagnostic(
            code="CACHE_BUDGET_EXCEEDED",
            outcome_kind="capacity_exceeded",
            reason=(
                f"订阅静态元数据与初始游标最小开销（{min_bytes} 字节）超出总缓存预算 "
                f"{max_bytes} 字节，已拒绝绑定并释放订阅。"
            ),
            interface_status=subscription.interface_status,
            remediation=_remediation_for_outcome("capacity_exceeded"),
            details={
                "min_required_bytes": min_bytes,
                "max_bytes": max_bytes,
                "initial_cursor_bytes": _utf8_len(subscription.initial_cursor),
            },
        )
    )


def _subscribe_and_validate(
    client: BridgeRpcClient,
    *,
    consumer_id: str,
    channels: list[str | dict[str, object]],
    start_position: StartPosition,
    expected_session_id: str | None,
    max_bytes: int | None,
    timeout_s: float,
) -> BridgeSubscription:
    """校验实时能力、发起独立订阅并核对消费者、通道归属、会话与字节预算，失败均释放订阅。"""
    capability = check_realtime_capability(client, timeout_s=timeout_s)
    if not capability.realtime_supported:
        raise RealtimeCapabilityError(_diagnostic_from_capability(capability))

    sub_resp = client.call(
        "lab.subscribe",
        {
            "consumer_id": consumer_id,
            "channels": channels,
            "start_position": start_position,
            "independent_of_chart_ui": True,
        },
        timeout_s=timeout_s,
    )
    if not isinstance(sub_resp, Mapping) or sub_resp.get("ok") is not True:
        raise RealtimeCapabilityError(_diagnostic_from_subscribe_error(sub_resp))

    raw_sub_id, raw_consumer_id = _extract_raw_subscribe_identity(sub_resp, consumer_id)
    try:
        subscription = _parse_subscription_or_raise(sub_resp)
        _validate_consumer_identity(subscription, consumer_id)
        _validate_subscribed_channels(subscription, channels)
        _validate_expected_session(subscription, expected_session_id)
        _validate_subscription_budget(subscription, max_bytes)
        return subscription
    except Exception:
        if raw_sub_id is not None:
            _best_effort_unsubscribe(client, raw_sub_id, raw_consumer_id, timeout_s=timeout_s)
        raise


def _parse_subscription_or_raise(sub_resp: Mapping[str, object]) -> BridgeSubscription:
    """解析订阅响应，契约不合时转换为结构化 RealtimeCapabilityError。"""
    try:
        return parse_bridge_subscription(sub_resp)
    except (ContractValidationError, ValueError) as exc:
        code = (
            exc.error_code
            if isinstance(exc, ContractValidationError)
            else "INVALID_SUBSCRIPTION"
        )
        raise RealtimeCapabilityError(
            RealtimeFailureDiagnostic(
                code=code,
                outcome_kind="invalid_response",
                reason=str(exc),
                interface_status="proposed",
                remediation=_remediation_for_outcome("invalid_response"),
            )
        ) from exc


class BridgeLiveSource:
    """明确绑定单一上游会话的 Bridge 实时增量数据源，实现统一 Source 协议。"""

    def __init__(
        self,
        *,
        rpc_client: BridgeRpcClient,
        subscription: BridgeSubscription,
        owns_client: bool = False,
        default_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        max_history_entries: int = DEFAULT_TRACKER_MAX_HISTORY,
        max_boundaries: int = DEFAULT_TRACKER_MAX_BOUNDARIES,
        requested_channels: Sequence[str | Mapping[str, object]] | None = None,
    ) -> None:
        self._rpc_client = rpc_client
        self._subscription = subscription
        self._owns_client = owns_client
        self._default_timeout_s = float(default_timeout_s)
        self._requested_channels: tuple[str | dict[str, object], ...] = tuple(
            dict(item) if isinstance(item, Mapping) else item
            for item in (
                requested_channels
                if requested_channels is not None
                else [desc.channel.variable for desc in subscription.channel_descriptors]
            )
        )
        self._tracker = BridgeContinuationTracker(
            subscription,
            max_history_entries=max_history_entries,
            max_boundaries=max_boundaries,
            max_retained_batches=0,
        )
        self._subscription_static_bytes = subscription_metadata_bytes(subscription)
        self._max_transport_boundaries = max_boundaries
        self._transport_boundaries: deque[SessionBoundary] = deque(maxlen=max_boundaries)
        self._transport_boundaries_bytes = 0
        self._transport_disconnected = False
        self._last_outcome: BridgeContinuationOutcome | None = None
        self._last_error: RealtimeFailureDiagnostic | None = None
        self._closed = False

    @classmethod
    def connect(
        cls,
        *,
        channels: Sequence[str | Mapping[str, object]],
        workspace: Path | str | None = None,
        descriptor: BridgeDescriptor | None = None,
        rpc_client: BridgeRpcClient | None = None,
        expected_session_id: str | None = None,
        consumer_id: str | None = None,
        start_position: StartPosition = "latest",
        probe: EmberProbeBridgeProbe | None = None,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        transport: Any = None,
        max_bytes: int | None = None,
        max_history_entries: int = DEFAULT_TRACKER_MAX_HISTORY,
        max_boundaries: int = DEFAULT_TRACKER_MAX_BOUNDARIES,
    ) -> BridgeLiveSource:
        """先验能力再创建独立订阅，并校验显式会话绑定、预算门槛与契约字段。"""
        from emberlab._offline_guard import assert_hardware_allowed

        assert_hardware_allowed("BridgeLiveSource.connect", target=str(workspace or ""))
        normalized_channels = _normalize_subscribe_channels(channels)
        if start_position not in ("latest", "earliest"):
            raise ValueError(f"start_position 必须为 latest 或 earliest：{start_position}")
        if expected_session_id is not None and (
            not isinstance(expected_session_id, str) or not expected_session_id.strip()
        ):
            raise ValueError("expected_session_id 必须为非空字符串或 None")
        resolved_consumer = (
            f"emberlab-{uuid.uuid4().hex[:8]}"
            if consumer_id is None
            else consumer_id.strip()
        )
        if not resolved_consumer:
            raise ValueError("consumer_id 必须为非空字符串")

        client, owns_client = _resolve_rpc_client(
            workspace=workspace,
            descriptor=descriptor,
            rpc_client=rpc_client,
            probe=probe,
            timeout_s=timeout_s,
            transport=transport,
        )
        try:
            subscription = _subscribe_and_validate(
                client,
                consumer_id=resolved_consumer,
                channels=normalized_channels,
                start_position=start_position,
                expected_session_id=expected_session_id,
                max_bytes=max_bytes,
                timeout_s=timeout_s,
            )
            return cls(
                rpc_client=client,
                subscription=subscription,
                owns_client=owns_client,
                default_timeout_s=timeout_s,
                max_history_entries=max_history_entries,
                max_boundaries=max_boundaries,
                requested_channels=normalized_channels,
            )
        except Exception:
            if owns_client:
                client.close()
            raise

    @property
    def dataset_id(self) -> str | None:
        """实时订阅源无静态数据集标识，返回 None。"""
        return None

    @property
    def source_ref(self) -> str:
        """返回不含敏感凭据的实时订阅引用标识。"""
        return f"{self._rpc_client.source_ref}#sub={self._subscription.subscription_id}"

    @property
    def session(self) -> Session:
        """返回绑定的观测会话对象。"""
        return self._subscription.session

    @property
    def session_id(self) -> str:
        """返回绑定的明确会话标识。"""
        return self._subscription.session.session_id

    @property
    def subscription(self) -> BridgeSubscription:
        """返回订阅握手元数据。"""
        return self._subscription

    @property
    def subscription_id(self) -> str:
        """返回订阅标识。"""
        return self._subscription.subscription_id

    @property
    def consumer_id(self) -> str:
        """返回消费者标识。"""
        return self._subscription.consumer_id

    @property
    def channels(self) -> Mapping[str, Channel]:
        """返回订阅已接受的只读通道定义表。"""
        return self._subscription.channels

    @property
    def channel_descriptors(self) -> tuple[BridgeChannelDescriptor, ...]:
        """返回包含图表可见性与可用性的通道描述元组。"""
        return self._subscription.channel_descriptors

    @property
    def rejected_channels(self) -> tuple[Mapping[str, object], ...]:
        """返回订阅阶段被上游拒绝的通道及原因。"""
        return self._subscription.rejected_channels

    @property
    def tracker(self) -> BridgeContinuationTracker:
        """返回底层有界游标与幂等续读跟踪器。"""
        return self._tracker

    @property
    def current_cursor(self) -> str:
        """返回当前已确认续读游标。"""
        return self._tracker.current_cursor

    @property
    def history_revision(self) -> int:
        """返回当前跟踪的历史清空代次。"""
        return self._tracker.history_revision

    @property
    def state(self) -> str:
        """返回当前连接或续读状态（传输断线且未失效时为 disconnected）。"""
        if self._closed:
            return "closed"
        if self._tracker.state != "active":
            return self._tracker.state
        return "disconnected" if self._transport_disconnected else "active"

    @property
    def transport_disconnected(self) -> bool:
        """返回当前是否处于传输断线待核对恢复状态。"""
        return self._transport_disconnected

    @property
    def boundaries(self) -> tuple[SessionBoundary, ...]:
        """返回续读跟踪器边界与有界保留的传输断线边界。"""
        return self._tracker.boundaries + tuple(self._transport_boundaries)

    @property
    def estimated_metadata_bytes(self) -> int:
        """返回订阅静态元数据、跟踪器游标/去重/边界、传输故障边界与摘要的估算总字节数。"""
        if self._closed:
            return 0
        return (
            self._subscription_static_bytes
            + self._tracker.estimated_metadata_bytes
            + self._transport_boundaries_bytes
            + _stored_summary_bytes(self._last_outcome, self._last_error)
        )

    @staticmethod
    def _transport_boundary_bytes(boundary: SessionBoundary) -> int:
        """估算单条传输故障边界占用的确定性字节数。"""
        return (
            ESTIMATED_TRANSPORT_BOUNDARY_BASE_BYTES
            + _utf8_len(boundary.kind)
            + _utf8_len(boundary.reason)
        )

    def _record_transport_fault(self, error_code: str, reason: str) -> SessionBoundary:
        """记录真实传输故障边界（仅记录宿主时间，截断超长原因）并置断线态。"""
        bounded_reason = _truncate_utf8(f"{error_code}: {reason}", MAX_STORED_REASON_BYTES)
        boundary = SessionBoundary(
            kind="transport_disconnected",
            timestamp=None,
            received_at=time.time() * 1000.0,
            reason=bounded_reason,
            batch_seq=self._tracker.highest_accepted_seq,
        )
        if len(self._transport_boundaries) == self._max_transport_boundaries:
            evicted = self._transport_boundaries.popleft()
            self._transport_boundaries_bytes -= self._transport_boundary_bytes(evicted)
        self._transport_boundaries.append(boundary)
        self._transport_boundaries_bytes += self._transport_boundary_bytes(boundary)
        self._transport_disconnected = True
        return boundary

    def tighten_transport_boundary_limit(self, max_boundaries: int) -> None:
        """与总缓存预算对齐，收紧传输故障边界队列上限。"""
        if max_boundaries < self._max_transport_boundaries:
            self._max_transport_boundaries = max_boundaries
            self._transport_boundaries = deque(self._transport_boundaries, maxlen=max_boundaries)
            self._transport_boundaries_bytes = sum(
                self._transport_boundary_bytes(b) for b in self._transport_boundaries
            )

    def evict_oldest_metadata_entry(self) -> bool:
        """在总字节预算压力下淘汰最旧传输边界或跟踪器非必需元数据。"""
        if self._transport_boundaries:
            evicted = self._transport_boundaries.popleft()
            self._transport_boundaries_bytes -= self._transport_boundary_bytes(evicted)
            return True
        return self._tracker.evict_oldest_metadata_entry()

    @property
    def retransmit_count(self) -> int:
        """返回累计识别出的幂等重传批次数。"""
        return self._tracker.retransmit_count

    @property
    def total_accepted_batches(self) -> int:
        """返回累计接受的唯一批次数。"""
        return self._tracker.total_accepted_batches

    @property
    def last_outcome(self) -> BridgeContinuationOutcome | None:
        """返回最近一次拉取的归一化结果。"""
        return self._last_outcome

    @property
    def last_error(self) -> RealtimeFailureDiagnostic | None:
        """返回最近一次拉取失败的结构化诊断。"""
        return self._last_error

    def read_batches(self) -> tuple[Batch, ...]:
        """实现 Source 协议初始加载接缝；实时数据通过 pull_once 增量拉取。"""
        return ()

    def pull_once(
        self,
        *,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = DEFAULT_PULL_TIMEOUT_MS,
        cursor: str | None = None,
        request_timeout_s: float | None = None,
        pre_commit_check: Callable[[tuple[Batch, ...]], None] | None = None,
    ) -> LivePullStepResult:
        """按当前游标（或显式重放游标）执行一次增量拉取并完成契约校验与去重。"""
        _validate_positive_int(max_batches, "max_batches")
        _validate_positive_int(max_samples, "max_samples")
        _validate_non_negative_int(timeout_ms, "timeout_ms")

        if self._closed:
            outcome = BridgeContinuationOutcome(
                ok=False,
                outcome_kind="subscription_not_found",
                interface_status=self._subscription.interface_status,
                error_code="SUBSCRIPTION_CLOSED",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                reason="实时订阅已关闭，无法继续拉取批次。",
            )
            raw_diag = _diagnostic_from_outcome(outcome)
            self._last_outcome = _sanitize_outcome(outcome)
            self._last_error = _sanitize_diagnostic(raw_diag)
            return LivePullStepResult(
                outcome=outcome,
                batches=(),
                has_more=False,
                diagnostic=raw_diag,
            )

        active_cursor = self._tracker.current_cursor if cursor is None else cursor.strip()
        if not active_cursor:
            raise ValueError("cursor 必须为非空字符串或 None")

        http_timeout = (
            float(request_timeout_s)
            if request_timeout_s is not None
            else max(self._default_timeout_s, timeout_ms / 1000.0 + 1.0)
        )
        envelope = self._rpc_client.call(
            "lab.pull",
            {
                "subscription_id": self.subscription_id,
                "cursor": active_cursor,
                "max_batches": max_batches,
                "max_samples": max_samples,
                "timeout_ms": timeout_ms,
            },
            timeout_s=http_timeout,
        )
        return self._consume_envelope(envelope, pre_commit_check=pre_commit_check)

    def _consume_envelope(
        self,
        envelope: Mapping[str, object],
        *,
        pre_commit_check: Callable[[tuple[Batch, ...]], None] | None = None,
    ) -> LivePullStepResult:
        """将单次 lab.pull 响应交由有界续读跟踪器原子校验，真实传输故障留边界并置断线态。"""
        err = envelope.get("error") if isinstance(envelope, Mapping) else None
        if isinstance(err, Mapping) and err.get("code") == "BRIDGE_UNAVAILABLE":
            reason = str(err.get("message") or "无法连接到本地 Agent Bridge 端点。")
            outcome = BridgeContinuationOutcome(
                ok=False,
                outcome_kind="unavailable",
                interface_status="baseline_48c61bce",
                error_code="BRIDGE_UNAVAILABLE",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                retry_same_cursor_safe=True,
                reason=reason,
            )
            raw_diag = _diagnostic_from_outcome(outcome)
            fault_boundary = self._record_transport_fault("BRIDGE_UNAVAILABLE", reason)
            self._last_outcome = _sanitize_outcome(outcome)
            self._last_error = _sanitize_diagnostic(raw_diag)
            return LivePullStepResult(
                outcome=outcome,
                batches=(),
                has_more=False,
                diagnostic=raw_diag,
                transport_boundary=fault_boundary,
            )

        outcome, new_batches = self._tracker.consume_pull_envelope(
            envelope,
            pre_commit_check=pre_commit_check,
        )
        self._last_outcome = _sanitize_outcome(outcome)
        has_more = False
        if outcome.ok:
            # 仅在会话、订阅、历史代次、时钟与游标连续性全部校验通过后才解除断线态。
            self._transport_disconnected = False
            raw_result = envelope.get("result")
            if outcome.outcome_kind == "batches" and isinstance(raw_result, Mapping):
                has_more = bool(raw_result.get("has_more"))
            return LivePullStepResult(
                outcome=outcome,
                batches=new_batches,
                has_more=has_more,
                diagnostic=None,
            )

        raw_diag = _diagnostic_from_outcome(outcome)
        self._last_error = _sanitize_diagnostic(raw_diag)
        fault_boundary: SessionBoundary | None = None
        if outcome.error_code in TRANSPORT_FAULT_ERROR_CODES:
            fault_boundary = self._record_transport_fault(outcome.error_code, outcome.reason)
        gap_candidates: tuple[Batch, ...] = ()
        if outcome.error_code == "BATCH_SEQ_GAP":
            gap_candidates = self._extract_gap_candidate_batches(envelope)
        return LivePullStepResult(
            outcome=outcome,
            batches=(),
            has_more=False,
            diagnostic=raw_diag,
            transport_boundary=fault_boundary,
            gap_candidate_batches=gap_candidates,
        )

    def _extract_gap_candidate_batches(
        self, envelope: Mapping[str, object]
    ) -> tuple[Batch, ...]:
        """提取 BATCH_SEQ_GAP 拒绝页中的已契约校验候选批次，供策略层核对跳号范围。"""
        try:
            page = parse_bridge_pull_response(envelope, self._subscription.channels)
        except (ContractValidationError, ValueError):
            return ()
        return page.batches

    def query_history(
        self,
        *,
        channels: Sequence[str] | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        max_batches: int = 32,
        timeout_s: float | None = None,
    ) -> LiveHistoryQueryResult:
        """调用 lab.history.query 执行只读历史补读查询，并严格校验会话、代次与时钟契约。"""
        _validate_positive_int(max_batches, "max_batches")
        if self._closed:
            outcome = BridgeContinuationOutcome(
                ok=False,
                outcome_kind="subscription_not_found",
                interface_status=self._subscription.interface_status,
                error_code="SUBSCRIPTION_CLOSED",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                reason="实时订阅已关闭，无法执行历史补读查询。",
            )
            return LiveHistoryQueryResult(
                ok=False,
                outcome=outcome,
                diagnostic=_diagnostic_from_outcome(outcome),
            )

        params: dict[str, object] = {
            "subscription_id": self.subscription_id,
            "max_batches": max_batches,
        }
        if channels is not None:
            params["channels"] = list(channels)
        if start_time is not None:
            params["start_time"] = float(start_time)
        if end_time is not None:
            params["end_time"] = float(end_time)

        effective_timeout = self._default_timeout_s if timeout_s is None else float(timeout_s)
        envelope = self._rpc_client.call("lab.history.query", params, timeout_s=effective_timeout)
        return self._validate_history_envelope(envelope)

    def _validate_history_envelope(
        self, envelope: Mapping[str, object]
    ) -> LiveHistoryQueryResult:
        """校验 lab.history.query 响应，确保会话、订阅、历史代次与时钟单位严格匹配。"""
        if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
            context = {
                "session_id": self.session_id,
                "subscription_id": self.subscription_id,
                "cursor": self.current_cursor,
            }
            outcome = classify_bridge_error(
                envelope, method="lab.history.query", context=context
            )
            return LiveHistoryQueryResult(
                ok=False,
                outcome=outcome,
                diagnostic=_diagnostic_from_outcome(outcome),
            )

        try:
            page = parse_bridge_history_query_response(envelope, self._subscription.channels)
        except (ContractValidationError, ValueError) as exc:
            code = exc.error_code if isinstance(exc, ContractValidationError) else "INVALID_HISTORY"
            outcome = BridgeContinuationOutcome(
                ok=False,
                outcome_kind="invalid_response",
                interface_status="proposed",
                error_code=code,
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                reason=str(exc),
            )
            return LiveHistoryQueryResult(
                ok=False,
                outcome=outcome,
                diagnostic=_diagnostic_from_outcome(outcome),
            )

        mismatch_outcome = self._check_history_page_identity(page)
        if mismatch_outcome is not None:
            return LiveHistoryQueryResult(
                ok=False,
                page=page,
                outcome=mismatch_outcome,
                diagnostic=_diagnostic_from_outcome(mismatch_outcome),
            )
        return LiveHistoryQueryResult(ok=True, page=page)

    def _check_history_page_identity(
        self, page: BridgeHistoryQueryPage
    ) -> BridgeContinuationOutcome | None:
        """核对历史补读响应与当前订阅的会话、订阅、历史代次及时钟契约是否一致。"""
        if page.session_id != self.session_id:
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="session_changed",
                interface_status=page.interface_status,
                error_code="SESSION_CHANGED",
                session_id=self.session_id,
                current_session_id=page.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                requires_resubscribe=True,
                requires_user_reconfirm=True,
                boundary=SessionBoundary(
                    kind="session_changed",
                    reason=f"history_session_mismatch:{page.session_id}",
                ),
                reason=(
                    f"历史补读响应会话 {page.session_id} 与当前绑定会话 {self.session_id} 不一致，"
                    "禁止静默拼接。"
                ),
            )
        if page.subscription_id != self.subscription_id:
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="subscription_not_found",
                interface_status=page.interface_status,
                error_code="SUBSCRIPTION_MISMATCH",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                reason="历史补读响应订阅标识与当前订阅不匹配。",
            )
        if page.history_revision != self.history_revision:
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="history_cleared",
                interface_status=page.interface_status,
                error_code="HISTORY_CLEARED",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                history_revision=page.history_revision,
                requires_resubscribe=True,
                requires_user_reconfirm=True,
                boundary=SessionBoundary(
                    kind="history_cleared",
                    reason=f"history_revision_changed:{page.history_revision}",
                ),
                reason="历史补读响应代次与当前订阅不一致，历史已清空。",
            )
        clock_mismatch = (
            page.clock_source != self.session.clock_source
            or page.time_source_role != self._subscription.time_source_role
            or page.time_unit != self.session.time_unit
        )
        if clock_mismatch:
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="invalid_response",
                interface_status=page.interface_status,
                error_code="CLOCK_CONTRACT_MISMATCH",
                session_id=self.session_id,
                subscription_id=self.subscription_id,
                cursor=self.current_cursor,
                next_cursor=self.current_cursor,
                reason="历史补读响应时钟来源或时间单位与当前订阅不一致。",
            )
        return None

    def commit_recovered_batches(
        self,
        batches: Sequence[Batch],
        *,
        allow_gap: bool = False,
        gap_boundary: SessionBoundary | None = None,
        pre_commit_check: Callable[[tuple[Batch, ...]], None] | None = None,
    ) -> tuple[Batch, ...]:
        """在显式缺失策略下原子提交补读或同会话跳缺口批次。"""
        if self._closed:
            raise ValueError("实时订阅已关闭，无法提交恢复批次")
        return self._tracker.commit_recovered_batches(
            batches,
            allow_gap=allow_gap,
            gap_boundary=gap_boundary,
            pre_commit_check=pre_commit_check,
        )

    @property
    def owns_client(self) -> bool:
        """返回当前实时数据源是否负责在关闭时释放底层 RPC 客户端。"""
        return self._owns_client

    def transfer_client_ownership_to(self, target: BridgeLiveSource) -> None:
        """将共享底层 RPC 客户端的释放所有权原子转移至同客户端的新实时数据源。"""
        if not self._owns_client:
            return
        if target._rpc_client is not self._rpc_client:
            raise ValueError("只能向共享同一底层 RPC 客户端的目标实时数据源转移所有权")
        target._owns_client = True
        self._owns_client = False

    def resubscribe_same_session(
        self,
        *,
        start_position: StartPosition = "latest",
        timeout_s: float | None = None,
        max_bytes: int | None = None,
        transfer_client_ownership: bool = True,
    ) -> BridgeLiveSource:
        """在同一会话、固件、代次与时钟契约不变前提下重建订阅；若身份变化则拒收并释放。"""
        effective_timeout = self._default_timeout_s if timeout_s is None else float(timeout_s)
        candidate = BridgeLiveSource.connect(
            channels=self._requested_channels,
            rpc_client=self._rpc_client,
            expected_session_id=self.session_id,
            consumer_id=self.consumer_id,
            start_position=start_position,
            timeout_s=effective_timeout,
            max_bytes=max_bytes,
            max_history_entries=self._tracker._max_history_entries,
            max_boundaries=self._max_transport_boundaries,
        )
        identity_err = self._check_same_session_candidate(candidate)
        if identity_err is not None:
            candidate.close()
            raise RealtimeCapabilityError(identity_err)
        if transfer_client_ownership:
            self.transfer_client_ownership_to(candidate)
        return candidate

    def _check_same_session_candidate(
        self, candidate: BridgeLiveSource
    ) -> RealtimeFailureDiagnostic | None:
        """核对同会话重订阅候选流的固件、历史代次与时钟契约未发生变化。"""
        if candidate.session.firmware != self.session.firmware:
            return RealtimeFailureDiagnostic(
                code="FIRMWARE_CHANGED",
                outcome_kind="session_changed",
                reason=(
                    f"重订阅检测到固件变化（{self.session.firmware} -> "
                    f"{candidate.session.firmware}），禁止静默跳过，需人工确认。"
                ),
                interface_status=candidate.subscription.interface_status,
                remediation=_remediation_for_outcome("session_changed"),
                details={
                    "previous_firmware": self.session.firmware,
                    "new_firmware": candidate.session.firmware,
                },
            )
        if candidate.history_revision != self.history_revision:
            return RealtimeFailureDiagnostic(
                code="HISTORY_CLEARED",
                outcome_kind="history_cleared",
                reason=(
                    f"重订阅检测到历史代次变化（{self.history_revision} -> "
                    f"{candidate.history_revision}），需人工确认后恢复。"
                ),
                interface_status=candidate.subscription.interface_status,
                remediation=_remediation_for_outcome("history_cleared"),
            )
        clock_changed = (
            candidate.session.clock_source != self.session.clock_source
            or candidate.subscription.time_source_role != self._subscription.time_source_role
            or candidate.session.time_unit != self.session.time_unit
        )
        if clock_changed:
            return RealtimeFailureDiagnostic(
                code="CLOCK_CONTRACT_MISMATCH",
                outcome_kind="session_changed",
                reason="重订阅检测到时钟来源或时间单位变化，禁止静默继续。",
                interface_status=candidate.subscription.interface_status,
                remediation=_remediation_for_outcome("session_changed"),
            )
        return None

    def status(self) -> LiveStreamStatus:
        """导出当前绑定身份、可见/隐藏通道分布及跟踪器有界元数据计数。"""
        visible = tuple(
            desc.channel.channel_id
            for desc in self._subscription.channel_descriptors
            if desc.chart_visible
        )
        hidden = tuple(
            desc.channel.channel_id
            for desc in self._subscription.channel_descriptors
            if not desc.chart_visible
        )
        return LiveStreamStatus(
            session_id=self.session_id,
            subscription_id=self.subscription_id,
            consumer_id=self.consumer_id,
            source_ref=self.source_ref,
            state=self.state,
            current_cursor=self.current_cursor,
            history_revision=self.history_revision,
            clock_source=self._subscription.session.clock_source,
            time_source_role=self._subscription.time_source_role,
            time_unit=self._subscription.session.time_unit,
            independent_of_chart_ui=self._subscription.independent_of_chart_ui,
            channel_ids=tuple(self._subscription.channels.keys()),
            visible_channel_ids=visible,
            hidden_channel_ids=hidden,
            rejected_channels=self._subscription.rejected_channels,
            total_accepted_batches=self._tracker.total_accepted_batches,
            retransmit_count=self._tracker.retransmit_count,
            known_cursor_count=len(self._tracker.known_cursors),
            tracker_dedup_count=self._tracker.dedup_entry_count,
            tracker_boundary_count=len(self._tracker.boundaries),
            tracker_evicted_history_count=self._tracker.evicted_history_count,
            tracker_evicted_cursor_count=self._tracker.evicted_cursor_count,
            tracker_evicted_boundary_count=self._tracker.evicted_boundary_count,
            transport_disconnected=self._transport_disconnected,
            transport_boundary_count=len(self._transport_boundaries),
            last_error=self._last_error,
        )

    def close(self) -> Mapping[str, object] | None:
        """幂等释放当前独立订阅并清理跟踪器保留结构，不停止上游采样或其他消费者。"""
        if self._closed:
            return None
        self._closed = True
        try:
            return _best_effort_unsubscribe(
                self._rpc_client,
                self.subscription_id,
                self.consumer_id,
                timeout_s=self._default_timeout_s,
            )
        finally:
            self._tracker.clear_retained_metadata()
            self._transport_boundaries.clear()
            self._transport_boundaries_bytes = 0
            self._subscription_static_bytes = 0
            self._last_outcome = None
            self._last_error = None
            self._transport_disconnected = False
            if self._owns_client:
                self._rpc_client.close()

    def __enter__(self) -> BridgeLiveSource:
        """支持上下文管理器自动释放订阅。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时释放独立订阅。"""
        self.close()


class LiveDataStream(DataStream):
    """绑定实时契约源的有界数据流，支持持续增量拉取、重传去重与冻结窗口隔离。"""

    def __init__(
        self,
        source: BridgeLiveSource,
        *,
        cache_budget: CacheBudget | None = None,
    ) -> None:
        if not isinstance(source, BridgeLiveSource):
            raise ValueError("LiveDataStream 必须绑定 BridgeLiveSource 实例")
        self._live_source = source
        self._last_pull_result: LivePullStepResult | None = None
        super().__init__(source, cache_budget=cache_budget)
        _validate_subscription_budget(source.subscription, self._budget.max_bytes)
        source.tracker.tighten_metadata_limits(
            max_history_entries=self._effective_max_dedup,
            max_boundaries=self._effective_max_boundaries,
        )
        source.tighten_transport_boundary_limit(self._effective_max_boundaries)
        self._enforce_budget()

    def _pre_commit_check(self, batches: tuple[Batch, ...]) -> None:
        """提交前校验批次兼容性并按实际 UTF-8 长度核验不可淘汰游标不超总字节预算。"""
        self._validate_batches_for_append(batches)
        max_bytes = self._budget.max_bytes
        if max_bytes is None or not batches:
            return
        for batch in batches:
            cursor = batch.cursor or ""
            projected = _projected_min_bytes(self._live_source.subscription, cursor)
            if projected > max_bytes:
                raise CacheBudgetExceededError(
                    f"新批次游标最小开销（{projected} 字节，游标长 {_utf8_len(cursor)} 字节）"
                    f"超出总缓存预算 {max_bytes} 字节，已原子拒绝且保持原游标不变。"
                )

    @property
    def live_source(self) -> BridgeLiveSource:
        """返回底层绑定的实时契约数据源。"""
        return self._live_source

    @property
    def state(self) -> str:
        """返回底层实时数据源的续读状态。"""
        return self._live_source.state

    @property
    def current_cursor(self) -> str:
        """返回当前已确认续读游标。"""
        return self._live_source.current_cursor

    @property
    def retransmit_count(self) -> int:
        """汇总契约跟踪器与数据流去重器识别的幂等重传批次数。"""
        return self._retransmit_count + self._live_source.retransmit_count

    @property
    def last_pull_result(self) -> LivePullStepResult | None:
        """返回最近一次拉取步骤结果。"""
        return self._last_pull_result

    def _external_metadata_bytes(self) -> int:
        """将底层续读跟踪器与传输故障边界保留元数据纳入总缓存字节预算。"""
        return self._live_source.estimated_metadata_bytes

    def _evict_one_unit(self) -> bool:
        """先淘汰缓存样本与流元数据，必要时继续压缩跟踪器与传输边界元数据以守住总预算。"""
        if super()._evict_one_unit():
            return True
        return self._live_source.evict_oldest_metadata_entry()

    def _extra_window_quality_flags(self) -> tuple[QualityFlag, ...]:
        """实时流处于传输断线、过期、清空或会话切换状态时，为后续冻结窗口附加 stale 标记。"""
        stale_states = ("disconnected", "resubscribe_required", "reconfirm_required")
        if self._live_source.state in stale_states:
            return ("stale",)
        return ()

    def append_batch(self, batch: Batch) -> None:
        """拒绝绕过订阅与游标校验的外部注入，保证实时窗口写入原子性。"""
        del batch
        raise ValueError(
            "实时数据流禁止直接调用 append_batch 注入外部批次，"
            "请通过 pull_once / pull_available 按契约游标拉取"
        )

    def pull_once(
        self,
        *,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = DEFAULT_PULL_TIMEOUT_MS,
        cursor: str | None = None,
        request_timeout_s: float | None = None,
    ) -> LivePullStepResult:
        """按两阶段原子校验拉取一轮增量批次；向调用方返回本轮批次，内部仅存 O(1) 截断摘要。"""
        step = self._live_source.pull_once(
            max_batches=max_batches,
            max_samples=max_samples,
            timeout_ms=timeout_ms,
            cursor=cursor,
            request_timeout_s=request_timeout_s,
            pre_commit_check=self._pre_commit_check,
        )
        for batch in step.batches:
            self._append_batch_impl(batch)
        if step.outcome.boundary is not None:
            self.record_boundary(step.outcome.boundary)
        if step.transport_boundary is not None:
            self.record_boundary(step.transport_boundary)
        self._last_pull_result = step.without_batches()
        self._enforce_budget()
        return step

    def pull_available(
        self,
        *,
        max_pulls: int = 8,
        max_batches: int = DEFAULT_PULL_MAX_BATCHES,
        max_samples: int = DEFAULT_PULL_MAX_SAMPLES,
        timeout_ms: int = 0,
        request_timeout_s: float | None = None,
    ) -> tuple[LivePullStepResult, ...]:
        """连续拉取当前可用增量批次，遇到空批超时、会话结束、错误或无更多数据时停止。"""
        _validate_positive_int(max_pulls, "max_pulls")
        steps: list[LivePullStepResult] = []
        for _ in range(max_pulls):
            step = self.pull_once(
                max_batches=max_batches,
                max_samples=max_samples,
                timeout_ms=timeout_ms,
                request_timeout_s=request_timeout_s,
            )
            steps.append(step)
            should_stop = (
                not step.outcome.ok
                or step.outcome.outcome_kind in ("timeout", "session_ended")
                or not step.has_more
            )
            if should_stop:
                break
        return tuple(steps)

    def query_history(
        self,
        *,
        channels: Sequence[str] | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        max_batches: int = 32,
        timeout_s: float | None = None,
    ) -> LiveHistoryQueryResult:
        """通过底层实时订阅执行只读历史补读查询。"""
        return self._live_source.query_history(
            channels=channels,
            start_time=start_time,
            end_time=end_time,
            max_batches=max_batches,
            timeout_s=timeout_s,
        )

    def commit_recovered_batches(
        self,
        batches: Sequence[Batch],
        *,
        allow_gap: bool = False,
        gap_boundary: SessionBoundary | None = None,
    ) -> tuple[Batch, ...]:
        """在显式缺失策略下原子提交补读或同会话跳缺口批次并同步有界缓存。"""
        committed = self._live_source.commit_recovered_batches(
            batches,
            allow_gap=allow_gap,
            gap_boundary=gap_boundary,
            pre_commit_check=self._pre_commit_check,
        )
        for batch in committed:
            self._append_batch_impl(batch)
        if gap_boundary is not None:
            self.record_boundary(gap_boundary)
        self._enforce_budget()
        return committed

    def resubscribe_same_session(
        self,
        *,
        start_position: StartPosition = "latest",
        timeout_s: float | None = None,
        transfer_client_ownership: bool = True,
    ) -> LiveDataStream:
        """在同一会话与固件契约不变的前提下建立替代实时流（默认转移底层客户端所有权）。"""
        new_source = self._live_source.resubscribe_same_session(
            start_position=start_position,
            timeout_s=timeout_s,
            max_bytes=self._budget.max_bytes,
            transfer_client_ownership=transfer_client_ownership,
        )
        try:
            return LiveDataStream(new_source, cache_budget=self._budget)
        except Exception:
            if transfer_client_ownership:
                new_source.transfer_client_ownership_to(self._live_source)
            new_source.close()
            raise

    def status(self) -> LiveStreamStatus:
        """返回底层实时订阅身份、游标与元数据有界统计。"""
        return self._live_source.status()

    def close(self) -> Mapping[str, object] | None:
        """释放底层独立订阅并清理内存缓冲与拉取摘要，已冻结窗口不受影响。"""
        result = self._live_source.close()
        self._last_pull_result = None
        self._clear_buffers()
        return result

    def __enter__(self) -> LiveDataStream:
        """支持上下文管理器自动释放实时订阅。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时释放实时订阅。"""
        self.close()


def connect_bridge_live_source(
    *,
    channels: Sequence[str | Mapping[str, object]],
    workspace: Path | str | None = None,
    descriptor: BridgeDescriptor | None = None,
    rpc_client: BridgeRpcClient | None = None,
    expected_session_id: str | None = None,
    consumer_id: str | None = None,
    start_position: StartPosition = "latest",
    probe: EmberProbeBridgeProbe | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    transport: Any = None,
    max_bytes: int | None = None,
    max_history_entries: int = DEFAULT_TRACKER_MAX_HISTORY,
    max_boundaries: int = DEFAULT_TRACKER_MAX_BOUNDARIES,
) -> BridgeLiveSource:
    """连接并绑定明确会话的 EmberProbe 实时契约数据源。"""
    return BridgeLiveSource.connect(
        channels=channels,
        workspace=workspace,
        descriptor=descriptor,
        rpc_client=rpc_client,
        expected_session_id=expected_session_id,
        consumer_id=consumer_id,
        start_position=start_position,
        probe=probe,
        timeout_s=timeout_s,
        transport=transport,
        max_bytes=max_bytes,
        max_history_entries=max_history_entries,
        max_boundaries=max_boundaries,
    )


def open_live_stream(
    *,
    channels: Sequence[str | Mapping[str, object]],
    cache_budget: CacheBudget | None = None,
    workspace: Path | str | None = None,
    descriptor: BridgeDescriptor | None = None,
    rpc_client: BridgeRpcClient | None = None,
    expected_session_id: str | None = None,
    consumer_id: str | None = None,
    start_position: StartPosition = "latest",
    probe: EmberProbeBridgeProbe | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    transport: Any = None,
) -> LiveDataStream:
    """一站式创建绑定明确会话、带总缓存预算与有界元数据的实时数据流。"""
    if cache_budget is not None and not isinstance(cache_budget, CacheBudget):
        raise ValueError("cache_budget 必须为 CacheBudget 实例或 None")
    resolved_budget = cache_budget or CacheBudget()
    tracker_history = min(DEFAULT_TRACKER_MAX_HISTORY, resolved_budget.effective_dedup_limit())
    tracker_boundaries = min(
        DEFAULT_TRACKER_MAX_BOUNDARIES,
        resolved_budget.effective_boundary_limit(),
    )
    source = BridgeLiveSource.connect(
        channels=channels,
        workspace=workspace,
        descriptor=descriptor,
        rpc_client=rpc_client,
        expected_session_id=expected_session_id,
        consumer_id=consumer_id,
        start_position=start_position,
        probe=probe,
        timeout_s=timeout_s,
        transport=transport,
        max_bytes=resolved_budget.max_bytes,
        max_history_entries=tracker_history,
        max_boundaries=tracker_boundaries,
    )
    try:
        return LiveDataStream(source, cache_budget=resolved_budget)
    except Exception:
        source.close()
        raise
