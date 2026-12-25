"""EmberProbe Agent Bridge 增量续读契约样例加载、能力识别与续读状态校验。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from emberlab.bridge import DEFAULT_PROBE_TIMEOUT_S, BridgeDescriptor
from emberlab.data import (
    Batch,
    Channel,
    RecordedDataset,
    RecordingSource,
    Sample,
    Session,
    SessionBoundary,
    batch_payload_signature,
)
from emberlab.window import DataStream, freeze_value, thaw_value

BRIDGE_CONTRACT_SCHEMA_VERSION = 1
UPSTREAM_BASELINE_COMMIT = "48c61bceabec9080f1e44303199e3cc0ba06beb1"
BRIDGE_METHOD_NAME_RE = re.compile(r"^[a-z][a-zA-Z0-9.]*$")

PROPOSED_REALTIME_METHODS: tuple[str, ...] = (
    "lab.subscribe",
    "lab.pull",
    "lab.history.query",
    "lab.unsubscribe",
)
LEGACY_SNAPSHOT_METHODS: tuple[str, ...] = (
    "variables.exportCsv",
    "variables.sample",
)
BASELINE_VERIFIED_METHODS: frozenset[str] = frozenset(
    {
        "capabilities",
        "config.get",
        "variables.list",
        "variables.read",
        "variables.write",
        "variables.sample",
        "variables.exportCsv",
        "watch.add",
        "watch.list",
        "watch.remove",
        "chart.panels.list",
        "chart.history.status",
        "chart.history.clear",
        "sampling.status",
        "sampling.configure",
        "sampling.start",
        "sampling.stop",
    }
)

InterfaceStatus = Literal["baseline_48c61bce", "proposed"]
ClockSourceRole = Literal["device_sampling", "probe_read", "host_received"]
BridgeOutcomeKind = Literal[
    "supported",
    "batches",
    "timeout",
    "cursor_expired",
    "history_cleared",
    "capability_missing",
    "session_changed",
    "session_ended",
    "subscription_not_found",
    "capacity_exceeded",
    "conflict",
    "unavailable",
    "invalid_response",
]

CLOCK_SOURCE_ROLES: Mapping[str, ClockSourceRole] = MappingProxyType(
    {
        "device_monotonic": "device_sampling",
        "probe_monotonic": "probe_read",
        "host_monotonic_aligned": "host_received",
        "host_wall": "host_received",
    }
)
CLOCK_SOURCE_ALLOWED_UNITS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "device_monotonic": frozenset({"s", "ms", "us"}),
        "probe_monotonic": frozenset({"s", "ms", "us"}),
        "host_monotonic_aligned": frozenset({"ms", "s"}),
        "host_wall": frozenset({"ms", "s"}),
    }
)

_ErrorRule = tuple[BridgeOutcomeKind, InterfaceStatus, bool, bool, bool, str | None]
_StagedBatch = tuple[tuple[str, str, int], str, Batch]

_ERROR_CODE_RULES: Mapping[str, _ErrorRule] = MappingProxyType(
    {
        "BRIDGE_TIMEOUT": ("timeout", "baseline_48c61bce", True, False, False, None),
        "CURSOR_EXPIRED": ("cursor_expired", "proposed", False, True, False, "cursor_expired"),
        "HISTORY_CLEARED": (
            "history_cleared",
            "proposed",
            False,
            True,
            True,
            "history_cleared",
        ),
        "SESSION_CHANGED": (
            "session_changed",
            "proposed",
            False,
            True,
            True,
            "session_changed",
        ),
        "METHOD_NOT_FOUND": (
            "capability_missing",
            "baseline_48c61bce",
            False,
            False,
            False,
            None,
        ),
        "SUBSCRIPTION_NOT_FOUND": (
            "subscription_not_found",
            "proposed",
            False,
            True,
            False,
            None,
        ),
        "SUBSCRIPTION_CAPACITY_EXCEEDED": (
            "capacity_exceeded",
            "proposed",
            False,
            False,
            False,
            None,
        ),
    }
)


class ContractValidationError(ValueError):
    """带机器可读错误码的契约解析与校验异常。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class BridgeContractBundle:
    """跨语言共享 Bridge 契约样例包（可直接被上游 JS 与 Lab Python 复用）。"""

    base_dir: Path
    manifest: Mapping[str, object]
    subscription_and_pull: Mapping[str, object]
    retransmit_and_same_timestamp: Mapping[str, object]
    errors_and_legacy: Mapping[str, object]
    negative_contract_cases: Mapping[str, object]

    def __post_init__(self) -> None:
        """冻结全部样例字典，防止运行中误修改共享契约内容。"""
        object.__setattr__(self, "manifest", freeze_value(dict(self.manifest)))
        object.__setattr__(
            self, "subscription_and_pull", freeze_value(dict(self.subscription_and_pull))
        )
        object.__setattr__(
            self,
            "retransmit_and_same_timestamp",
            freeze_value(dict(self.retransmit_and_same_timestamp)),
        )
        object.__setattr__(self, "errors_and_legacy", freeze_value(dict(self.errors_and_legacy)))
        object.__setattr__(
            self,
            "negative_contract_cases",
            freeze_value(dict(self.negative_contract_cases)),
        )


@dataclass(frozen=True)
class BridgeRealtimeCapability:
    """Bridge 实时增量订阅能力评估结果（显式禁止旧版用 CSV/有限采样伪装实时订阅）。"""

    realtime_supported: bool
    interface_status: InterfaceStatus
    outcome_kind: BridgeOutcomeKind
    bridge_protocol: int | None
    present_methods: tuple[str, ...]
    missing_realtime_methods: tuple[str, ...]
    legacy_snapshot_methods: tuple[str, ...]
    error_code: str | None = None
    can_masquerade_via_csv: bool = False
    offline_recording_allowed: bool = True
    reason: str = ""

    def __post_init__(self) -> None:
        """强制锁定旧版不可伪装实时订阅红线并规整元组。"""
        if self.can_masquerade_via_csv:
            raise ValueError("旧版 Bridge 严禁通过 CSV 轮询或有限采样伪装实时订阅")
        object.__setattr__(self, "present_methods", tuple(self.present_methods))
        object.__setattr__(self, "missing_realtime_methods", tuple(self.missing_realtime_methods))
        object.__setattr__(self, "legacy_snapshot_methods", tuple(self.legacy_snapshot_methods))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "realtime_supported": self.realtime_supported,
            "interface_status": self.interface_status,
            "outcome_kind": self.outcome_kind,
            "bridge_protocol": self.bridge_protocol,
            "present_methods": list(self.present_methods),
            "missing_realtime_methods": list(self.missing_realtime_methods),
            "legacy_snapshot_methods": list(self.legacy_snapshot_methods),
            "error_code": self.error_code,
            "can_masquerade_via_csv": self.can_masquerade_via_csv,
            "offline_recording_allowed": self.offline_recording_allowed,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BridgeChannelDescriptor:
    """订阅响应中单个通道的可见性、可用性与元数据。"""

    channel: Channel
    chart_visible: bool
    available: bool = True


@dataclass(frozen=True)
class BridgeSubscription:
    """解析后的 Bridge 独立订阅握手信息。"""

    subscription_id: str
    consumer_id: str
    session: Session
    time_source_role: ClockSourceRole
    channels: Mapping[str, Channel]
    channel_descriptors: tuple[BridgeChannelDescriptor, ...]
    initial_cursor: str
    history_revision: int
    rejected_channels: tuple[Mapping[str, object], ...] = ()
    independent_of_chart_ui: bool = True
    interface_status: InterfaceStatus = "proposed"

    def __post_init__(self) -> None:
        """冻结订阅内的通道映射与拒绝列表。"""
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))
        object.__setattr__(self, "channel_descriptors", tuple(self.channel_descriptors))
        frozen_rejected = tuple(freeze_value(dict(item)) for item in self.rejected_channels)
        object.__setattr__(self, "rejected_channels", frozen_rejected)


@dataclass(frozen=True)
class BridgePullPage:
    """单次 lab.pull 成功响应的结构化视图。"""

    session_id: str
    subscription_id: str
    requested_cursor: str
    next_cursor: str
    history_revision: int
    poll_status: Literal["batches", "timeout", "session_ended"]
    timed_out: bool
    has_more: bool
    clock_source: str
    time_source_role: ClockSourceRole
    time_unit: str
    batches: tuple[Batch, ...]
    atomic_sync_guaranteed: bool = False
    missing_sample_count: int | None = None
    interface_status: InterfaceStatus = "proposed"


@dataclass(frozen=True)
class BridgeContinuationOutcome:
    """单步续读或错误响应的归一化分类结果。"""

    ok: bool
    outcome_kind: BridgeOutcomeKind
    interface_status: InterfaceStatus
    error_code: str | None = None
    session_id: str | None = None
    subscription_id: str | None = None
    cursor: str | None = None
    next_cursor: str | None = None
    history_revision: int | None = None
    clock_source: str | None = None
    time_source_role: ClockSourceRole | None = None
    missing_sample_count: int | None = None
    accepted_batch_seqs: tuple[int, ...] = ()
    retransmitted_batch_seqs: tuple[int, ...] = ()
    retry_same_cursor_safe: bool = False
    requires_resubscribe: bool = False
    requires_user_reconfirm: bool = False
    can_masquerade_via_csv: bool = False
    offline_recording_allowed: bool = True
    boundary: SessionBoundary | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        """校验旧版禁伪装红线并规整批次序号元组。"""
        if self.can_masquerade_via_csv:
            raise ValueError("不得允许旧版 Bridge 借 CSV 轮询或有限采样伪装实时订阅")
        object.__setattr__(self, "accepted_batch_seqs", tuple(self.accepted_batch_seqs))
        object.__setattr__(self, "retransmitted_batch_seqs", tuple(self.retransmitted_batch_seqs))

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的结果字典。"""
        return {
            "ok": self.ok,
            "outcome_kind": self.outcome_kind,
            "interface_status": self.interface_status,
            "error_code": self.error_code,
            "session_id": self.session_id,
            "subscription_id": self.subscription_id,
            "cursor": self.cursor,
            "next_cursor": self.next_cursor,
            "history_revision": self.history_revision,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "missing_sample_count": self.missing_sample_count,
            "accepted_batch_seqs": list(self.accepted_batch_seqs),
            "retransmitted_batch_seqs": list(self.retransmitted_batch_seqs),
            "retry_same_cursor_safe": self.retry_same_cursor_safe,
            "requires_resubscribe": self.requires_resubscribe,
            "requires_user_reconfirm": self.requires_user_reconfirm,
            "can_masquerade_via_csv": self.can_masquerade_via_csv,
            "offline_recording_allowed": self.offline_recording_allowed,
            "boundary": None if self.boundary is None else self.boundary.to_dict(),
            "reason": self.reason,
        }


def contract_fixture_dir() -> Path:
    """返回内置 Bridge v1 跨语言共享契约样例目录的绝对路径。"""
    resource = resources.files("emberlab.contracts.bridge_v1")
    return Path(str(resource)).resolve()


def _read_json_mapping(path: Path) -> dict[str, object]:
    """按 UTF-8 读取并校验 JSON 对象文件。"""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"契约样例文件读取失败（{path}）：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"契约样例顶层必须为 JSON 对象：{path}")
    return parsed


def load_bridge_contract_bundle(fixture_dir: Path | str | None = None) -> BridgeContractBundle:
    """加载内置或指定目录的跨语言 Bridge 契约样例包。"""
    base = (
        contract_fixture_dir()
        if fixture_dir is None
        else Path(fixture_dir).expanduser().resolve()
    )
    retransmit_path = base / "retransmit_and_same_timestamp.json"
    negative_path = base / "negative_contract_cases.json"
    return BridgeContractBundle(
        base_dir=base,
        manifest=_read_json_mapping(base / "manifest.json"),
        subscription_and_pull=_read_json_mapping(base / "subscription_and_pull.json"),
        retransmit_and_same_timestamp=_read_json_mapping(retransmit_path),
        errors_and_legacy=_read_json_mapping(base / "errors_and_legacy.json"),
        negative_contract_cases=_read_json_mapping(negative_path),
    )


def _require_str(mapping: Mapping[str, object], key: str, ctx: str) -> str:
    """读取并校验非空字符串字段。"""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 缺少非空字符串字段：{key}")
    return value.strip()


def _optional_str(mapping: Mapping[str, object], key: str, ctx: str) -> str | None:
    """读取可选字符串字段，空白或 None 归一为 None。"""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx}.{key} 必须为字符串或 null")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _require_int(mapping: Mapping[str, object], key: str, ctx: str) -> int:
    """读取并校验非布尔整数。"""
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx}.{key} 必须为整数")
    return value


def _optional_int(mapping: Mapping[str, object], key: str, ctx: str) -> int | None:
    """读取可选非布尔整数。"""
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx}.{key} 必须为整数或 null")
    return value


def _optional_float(mapping: Mapping[str, object], key: str, ctx: str) -> float | None:
    """读取可选非布尔数值并转为 float。"""
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx}.{key} 必须为数值或 null")
    return float(value)


def _require_bool(mapping: Mapping[str, object], key: str, ctx: str) -> bool:
    """读取并校验布尔字段。"""
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx}.{key} 必须为布尔值")
    return value


def _validate_clock_contract(
    clock_source: str,
    role: object,
    time_unit: str | None,
    ctx: str,
) -> ClockSourceRole:
    """校验时钟来源、角色与时间单位组合，禁止伪装时钟或使用非法单位。"""
    expected_role = CLOCK_SOURCE_ROLES.get(clock_source)
    if expected_role is None:
        raise ContractValidationError(
            "CLOCK_CONTRACT_MISMATCH", f"{ctx} 包含未知时钟来源：{clock_source}"
        )
    if role != expected_role:
        raise ContractValidationError(
            "CLOCK_CONTRACT_MISMATCH",
            f"{ctx} 的时钟来源 {clock_source} 必须标注为 {expected_role}，实际为 {role!r}",
        )
    allowed_units = CLOCK_SOURCE_ALLOWED_UNITS[clock_source]
    if time_unit is not None and time_unit not in allowed_units:
        raise ContractValidationError(
            "CLOCK_CONTRACT_MISMATCH",
            f"{ctx} 的时钟来源 {clock_source} 不允许时间单位 {time_unit!r}",
        )
    return expected_role


def _validate_interface_status(value: object, ctx: str) -> InterfaceStatus:
    """校验显式接口状态标签，区分现状与拟议接口。"""
    if value == "baseline_48c61bce":
        return "baseline_48c61bce"
    if value == "proposed":
        return "proposed"
    raise ContractValidationError(
        "INVALID_PULL_RESPONSE",
        f"{ctx} 必须显式标注 interface_status（baseline_48c61bce 或 proposed）",
    )


def _require_no_atomic_sync_claim(mapping: Mapping[str, object], ctx: str) -> bool:
    """按 fail-closed 要求校验 atomic_sync_guaranteed 必须显式为 False。"""
    claimed = _require_bool(mapping, "atomic_sync_guaranteed", ctx)
    if claimed:
        raise ContractValidationError(
            "UNSUPPORTED_ATOMIC_SYNC_CLAIM",
            f"{ctx} 断言 atomic_sync_guaranteed=true，契约禁止仅凭交付批次断言原子同步。",
        )
    return False


def assert_not_legacy_realtime_masquerade(method: str) -> None:
    """拒绝将旧版快照方法（variables.exportCsv / variables.sample）伪装为实时订阅流。"""
    if method in LEGACY_SNAPSHOT_METHODS:
        raise ValueError(
            f"禁止使用旧版快照方法 {method} 伪装实时订阅；"
            "缺少增量订阅能力时须显式报告 capability_missing，并允许使用合法离线录制数据。"
        )


def evaluate_bridge_capabilities(envelope: Mapping[str, object]) -> BridgeRealtimeCapability:
    """根据 Bridge capabilities 响应判断是否支持完整拟议实时订阅能力。"""
    if envelope.get("ok") is not True:
        err = envelope.get("error")
        code = (
            str(err.get("code", "INVALID_RESPONSE"))
            if isinstance(err, Mapping)
            else "INVALID_RESPONSE"
        )
        is_missing = code == "METHOD_NOT_FOUND"
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="capability_missing" if is_missing else "invalid_response",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code=code,
            can_masquerade_via_csv=False,
            offline_recording_allowed=True,
            reason=(
                "旧版 Bridge 未提供实时订阅能力（capabilities 不可用），"
                "禁止降级为 CSV 轮询伪装实时订阅。"
            ),
        )

    result = envelope.get("result")
    if not isinstance(result, Mapping):
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="invalid_response",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="INVALID_RESPONSE",
            reason="capabilities 响应缺少 result 对象。",
        )

    raw_methods = result.get("methods")
    methods = (
        tuple(item for item in raw_methods if isinstance(item, str) and item.strip())
        if isinstance(raw_methods, (list, tuple))
        else ()
    )
    method_set = set(methods)
    missing = tuple(name for name in PROPOSED_REALTIME_METHODS if name not in method_set)
    legacy_snapshots = tuple(name for name in LEGACY_SNAPSHOT_METHODS if name in method_set)
    protocol = _optional_int(result, "protocol", "capabilities.result")

    if not missing:
        return BridgeRealtimeCapability(
            realtime_supported=True,
            interface_status="proposed",
            outcome_kind="supported",
            bridge_protocol=protocol,
            present_methods=methods,
            missing_realtime_methods=(),
            legacy_snapshot_methods=legacy_snapshots,
            reason="Bridge 已声明全部拟议实时增量订阅方法。",
        )

    status: InterfaceStatus = (
        "baseline_48c61bce"
        if len(missing) == len(PROPOSED_REALTIME_METHODS)
        else "proposed"
    )
    return BridgeRealtimeCapability(
        realtime_supported=False,
        interface_status=status,
        outcome_kind="capability_missing",
        bridge_protocol=protocol,
        present_methods=methods,
        missing_realtime_methods=missing,
        legacy_snapshot_methods=legacy_snapshots,
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        reason=(
            f"Bridge 缺少实时增量方法（{', '.join(missing)}）；"
            "严禁以 variables.exportCsv 或 variables.sample 伪装实时订阅，可改用合法录制数据。"
        ),
    )


def _extract_error_clock(
    details: Mapping[str, object],
) -> tuple[str | None, ClockSourceRole | None]:
    """从错误详情中提取并校验可选时钟来源、角色与时间单位。"""
    clock_source = _optional_str(details, "clock_source", "error.details")
    if clock_source is None:
        return (None, None)
    time_unit = _optional_str(details, "time_unit", "error.details")
    role = _validate_clock_contract(
        clock_source, details.get("time_source_role"), time_unit, "error.details"
    )
    return (clock_source, role)


def classify_bridge_error(
    envelope: Mapping[str, object],
    *,
    method: str | None = None,
    context: Mapping[str, object] | None = None,
) -> BridgeContinuationOutcome:
    """将 Bridge 错误响应归一化为可区分的续读失败类型（超时、游标过期、历史清空、能力缺失等）。"""
    err = envelope.get("error")
    if not isinstance(err, Mapping):
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind="invalid_response",
            interface_status="baseline_48c61bce",
            error_code="INVALID_RESPONSE",
            reason="Bridge 错误响应缺少 error 对象。",
        )

    code = _optional_str(err, "code", "error") or "UNKNOWN_ERROR"
    message = _optional_str(err, "message", "error") or "Bridge 返回错误"
    raw_details = err.get("details")
    details: Mapping[str, object] = raw_details if isinstance(raw_details, Mapping) else {}
    ctx = context or {}

    rule = _ERROR_CODE_RULES.get(code)
    if rule is None:
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind="invalid_response",
            interface_status="baseline_48c61bce",
            error_code=code,
            reason=message,
        )

    outcome_kind, iface_status, retry_safe, need_resub, need_reconfirm, boundary_kind = rule
    clock_source, time_source_role = _extract_error_clock(details)
    session_id = _optional_str(details, "session_id", "error.details") or _optional_str(
        ctx, "session_id", "context"
    )
    sub_id = _optional_str(details, "subscription_id", "error.details") or _optional_str(
        ctx, "subscription_id", "context"
    )
    cursor = (
        _optional_str(details, "requested_cursor", "error.details")
        or _optional_str(details, "cursor", "error.details")
        or _optional_str(ctx, "cursor", "context")
    )
    history_rev = _optional_int(details, "current_history_revision", "error.details")
    if history_rev is None:
        history_rev = _optional_int(details, "history_revision", "error.details")
    missing_count = _optional_int(details, "missing_sample_count", "error.details")
    if outcome_kind == "timeout":
        missing_count = None

    boundary = None
    if boundary_kind is not None:
        received_ms = _optional_float(details, "cleared_at_host_ms", "error.details")
        boundary = SessionBoundary(
            kind=boundary_kind,
            timestamp=None,
            received_at=received_ms,
            reason=_optional_str(details, "reason", "error.details") or message,
        )

    effective_method = method or _optional_str(details, "method", "error.details")
    if code == "METHOD_NOT_FOUND" and effective_method:
        reason = f"旧版 Bridge 不支持方法 {effective_method}，实时能力缺失且禁止用 CSV 伪装。"
    else:
        reason = message

    return BridgeContinuationOutcome(
        ok=False,
        outcome_kind=outcome_kind,
        interface_status=iface_status,
        error_code=code,
        session_id=session_id,
        subscription_id=sub_id,
        cursor=cursor,
        next_cursor=cursor,
        history_revision=history_rev,
        clock_source=clock_source,
        time_source_role=time_source_role,
        missing_sample_count=missing_count,
        retry_same_cursor_safe=retry_safe,
        requires_resubscribe=need_resub,
        requires_user_reconfirm=need_reconfirm,
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        boundary=boundary,
        reason=reason,
    )


def _parse_channel_descriptor(raw: object, ctx: str) -> BridgeChannelDescriptor:
    """解析订阅响应中的单条通道定义与图表可见性。"""
    if not isinstance(raw, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 必须为对象")
    channel = Channel(
        channel_id=_require_str(raw, "channel_id", ctx),
        name=_require_str(raw, "name", ctx),
        variable=_require_str(raw, "variable", ctx),
        value_type=_require_str(raw, "value_type", ctx),
        unit=_optional_str(raw, "unit", ctx),
        quantity=_optional_str(raw, "quantity", ctx),
        observed_since=_optional_float(raw, "observed_since", ctx),
        expected_interval=_optional_float(raw, "expected_interval", ctx),
    )
    return BridgeChannelDescriptor(
        channel=channel,
        chart_visible=_require_bool(raw, "chart_visible", ctx),
        available=_require_bool(raw, "available", ctx),
    )


def parse_bridge_subscription(envelope: Mapping[str, object]) -> BridgeSubscription:
    """解析并校验拟议 lab.subscribe 响应中的会话、订阅、游标与时间来源。"""
    if envelope.get("ok") is not True:
        raise ValueError("lab.subscribe 响应 ok 必须为 true")
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ValueError("lab.subscribe 响应缺少 result 对象")

    iface_status = _validate_interface_status(
        result.get("interface_status"), "lab.subscribe.result"
    )
    raw_session = result.get("session")
    if not isinstance(raw_session, Mapping):
        raise ValueError("lab.subscribe.result 缺少 session 对象")

    clock_source = _require_str(raw_session, "clock_source", "subscribe.session")
    time_unit = _require_str(raw_session, "time_unit", "subscribe.session")
    time_source_role = _validate_clock_contract(
        clock_source, raw_session.get("time_source_role"), time_unit, "subscribe.session"
    )
    session = Session(
        session_id=_require_str(raw_session, "session_id", "subscribe.session"),
        source_id=_require_str(raw_session, "source_id", "subscribe.session"),
        source_kind=_require_str(raw_session, "source_kind", "subscribe.session"),
        version=_require_str(raw_session, "version", "subscribe.session"),
        clock_source=clock_source,
        time_unit=time_unit,
        status=_require_str(raw_session, "status", "subscribe.session"),
        firmware=_optional_str(raw_session, "firmware", "subscribe.session"),
    )

    raw_channels = result.get("channels")
    if not isinstance(raw_channels, (list, tuple)) or not raw_channels:
        raise ValueError("lab.subscribe.result 必须包含非空 channels 数组")

    descriptors: list[BridgeChannelDescriptor] = []
    channels_map: dict[str, Channel] = {}
    for idx, entry in enumerate(raw_channels):
        desc = _parse_channel_descriptor(entry, f"subscribe.channels[{idx}]")
        if desc.channel.channel_id in channels_map:
            raise ValueError(f"订阅通道标识重复：{desc.channel.channel_id}")
        descriptors.append(desc)
        channels_map[desc.channel.channel_id] = desc.channel

    raw_rejected = result.get("rejected_channels", [])
    if not isinstance(raw_rejected, (list, tuple)):
        raise ValueError("subscribe.rejected_channels 必须为数组")
    rejected = tuple(item for item in raw_rejected if isinstance(item, Mapping))

    history_revision = _require_int(result, "history_revision", "lab.subscribe.result")
    if history_revision < 0:
        raise ValueError("lab.subscribe.result.history_revision 不能为负数")
    return BridgeSubscription(
        subscription_id=_require_str(result, "subscription_id", "lab.subscribe.result"),
        consumer_id=_require_str(result, "consumer_id", "lab.subscribe.result"),
        session=session,
        time_source_role=time_source_role,
        channels=channels_map,
        channel_descriptors=tuple(descriptors),
        initial_cursor=_require_str(result, "initial_cursor", "lab.subscribe.result"),
        history_revision=history_revision,
        rejected_channels=rejected,
        independent_of_chart_ui=_require_bool(
            result, "independent_of_chart_ui", "lab.subscribe.result"
        ),
        interface_status=iface_status,
    )


def _parse_wire_sample(raw: object, ctx: str, channels: Mapping[str, Channel]) -> Sample:
    """解析单条 Bridge 批次样本，保留同时间戳多样本及探针/宿主时间戳。"""
    if not isinstance(raw, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 必须为对象")
    channel_id = _require_str(raw, "channel_id", ctx)
    if channel_id not in channels:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", f"{ctx} 引用了未订阅通道：{channel_id}"
        )
    ts = _optional_float(raw, "timestamp", ctx)
    if ts is None:
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 缺少有效 timestamp")
    return Sample(
        channel_id=channel_id,
        timestamp=ts,
        value=raw.get("value"),  # type: ignore[arg-type]
        valid=_require_bool(raw, "valid", ctx),
        missing=_require_bool(raw, "missing", ctx),
        host_received_at=_optional_float(raw, "host_received_at", ctx),
        probe_read_at=_optional_float(raw, "probe_read_at", ctx),
    )


def _parse_wire_batch(
    raw: object,
    ctx: str,
    channels: Mapping[str, Channel],
    *,
    expected_session_id: str,
    expected_subscription_id: str,
    expected_clock_source: str,
    expected_time_source_role: ClockSourceRole,
    expected_time_unit: str,
) -> Batch:
    """解析并校验单条 Bridge 交付批次，严格绑定会话、订阅、时钟来源与时间单位。"""
    if not isinstance(raw, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 必须为对象")
    batch_session = _require_str(raw, "session_id", ctx)
    batch_sub = _require_str(raw, "subscription_id", ctx)
    if batch_session != expected_session_id or batch_sub != expected_subscription_id:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", f"{ctx} 的会话或订阅归属与响应头不一致"
        )

    clock_source = _require_str(raw, "clock_source", ctx)
    time_unit = _require_str(raw, "time_unit", ctx)
    role = _validate_clock_contract(clock_source, raw.get("time_source_role"), time_unit, ctx)
    clock_mismatch = (
        clock_source != expected_clock_source
        or role != expected_time_source_role
        or time_unit != expected_time_unit
    )
    if clock_mismatch:
        raise ContractValidationError(
            "CLOCK_CONTRACT_MISMATCH",
            f"{ctx} 的时钟/角色/单位（{clock_source}/{role}/{time_unit}）"
            f"与响应页（{expected_clock_source}/{expected_time_source_role}/{expected_time_unit}）不一致",
        )
    _require_no_atomic_sync_claim(raw, ctx)

    raw_samples = raw.get("samples")
    if not isinstance(raw_samples, (list, tuple)):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"{ctx} 缺少 samples 数组")

    samples = tuple(
        _parse_wire_sample(item, f"{ctx}.samples[{s_idx}]", channels)
        for s_idx, item in enumerate(raw_samples)
    )
    return Batch(
        batch_seq=_require_int(raw, "batch_seq", ctx),
        session_id=batch_session,
        samples=samples,
        received_at=_optional_float(raw, "received_at", ctx),
        discontinuous=_require_bool(raw, "discontinuous", ctx),
        boundary_reason=_optional_str(raw, "boundary_reason", ctx),
        subscription_id=batch_sub,
        cursor=_require_str(raw, "cursor", ctx),
        clock_source=clock_source,
        time_unit=time_unit,
    )


def _validate_poll_status_invariants(
    *,
    poll_status: str,
    timed_out: bool,
    has_more: bool,
    requested_cursor: str,
    next_cursor: str,
    missing_count: int | None,
    batches: tuple[Batch, ...],
) -> None:
    """校验 poll_status 与 timed_out、has_more、游标及缺失计数的组合一致性。"""
    if (poll_status == "timeout") != timed_out:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "lab.pull.result 的 poll_status 与 timed_out 标记不一致"
        )
    if poll_status == "timeout" and (batches or next_cursor != requested_cursor or has_more):
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE",
            "长轮询超时响应不得夹带样本批次、声明 has_more 或推进游标",
        )
    if poll_status == "timeout" and missing_count is not None:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "长轮询超时不得伪造缺失样本数量"
        )
    if poll_status == "session_ended" and has_more:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "session_ended 响应不得声明 has_more=true"
        )
    if poll_status == "session_ended" and not batches and next_cursor != requested_cursor:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "空批次的 session_ended 响应不得漂移游标"
        )


def parse_bridge_pull_response(
    envelope: Mapping[str, object],
    channels: Mapping[str, Channel],
) -> BridgePullPage:
    """解析并校验单次 lab.pull 成功响应。"""
    if envelope.get("ok") is not True:
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.pull 成功响应 ok 必须为 true")
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.pull 响应缺少 result 对象")

    iface_status = _validate_interface_status(result.get("interface_status"), "lab.pull.result")
    session_id = _require_str(result, "session_id", "lab.pull.result")
    subscription_id = _require_str(result, "subscription_id", "lab.pull.result")
    requested_cursor = _require_str(result, "cursor", "lab.pull.result")
    next_cursor = _require_str(result, "next_cursor", "lab.pull.result")
    history_revision = _require_int(result, "history_revision", "lab.pull.result")
    if history_revision < 0:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "lab.pull.result.history_revision 不能为负数"
        )
    poll_status = _require_str(result, "poll_status", "lab.pull.result")
    if poll_status not in ("batches", "timeout", "session_ended"):
        raise ContractValidationError("INVALID_PULL_RESPONSE", f"非法的 poll_status：{poll_status}")

    clock_source = _require_str(result, "clock_source", "lab.pull.result")
    time_unit = _require_str(result, "time_unit", "lab.pull.result")
    time_source_role = _validate_clock_contract(
        clock_source, result.get("time_source_role"), time_unit, "lab.pull.result"
    )
    timed_out = _require_bool(result, "timed_out", "lab.pull.result")
    has_more = _require_bool(result, "has_more", "lab.pull.result")
    atomic_sync = _require_no_atomic_sync_claim(result, "lab.pull.result")
    missing_count = _optional_int(result, "missing_sample_count", "lab.pull.result")
    if missing_count is not None and missing_count < 0:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "lab.pull.result.missing_sample_count 不能为负数"
        )

    raw_batches = result.get("batches")
    if not isinstance(raw_batches, (list, tuple)):
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.pull.result 缺少 batches 数组")
    batches = tuple(
        _parse_wire_batch(
            item,
            f"lab.pull.batches[{idx}]",
            channels,
            expected_session_id=session_id,
            expected_subscription_id=subscription_id,
            expected_clock_source=clock_source,
            expected_time_source_role=time_source_role,
            expected_time_unit=time_unit,
        )
        for idx, item in enumerate(raw_batches)
    )
    _validate_poll_status_invariants(
        poll_status=poll_status,
        timed_out=timed_out,
        has_more=has_more,
        requested_cursor=requested_cursor,
        next_cursor=next_cursor,
        missing_count=missing_count,
        batches=batches,
    )

    return BridgePullPage(
        session_id=session_id,
        subscription_id=subscription_id,
        requested_cursor=requested_cursor,
        next_cursor=next_cursor,
        history_revision=history_revision,
        poll_status=poll_status,  # type: ignore[arg-type]
        timed_out=timed_out,
        has_more=has_more,
        clock_source=clock_source,
        time_source_role=time_source_role,
        time_unit=time_unit,
        batches=batches,
        atomic_sync_guaranteed=atomic_sync,
        missing_sample_count=missing_count,
        interface_status=iface_status,
    )


class BridgeContinuationTracker:
    """按契约校验单个订阅的游标链、时钟单位绑定、幂等重传去重与错误边界。"""

    def __init__(self, subscription: BridgeSubscription) -> None:
        self._subscription = subscription
        self._current_cursor = subscription.initial_cursor
        self._cursor_ranks: dict[str, int] = {subscription.initial_cursor: 0}
        self._highest_accepted_seq: int | None = None
        self._history_revision = subscription.history_revision
        self._seen_digests: dict[tuple[str, str, int], str] = {}
        self._accepted_batches: list[Batch] = []
        self._accepted_batch_seqs: list[int] = []
        self._retransmitted_batch_seqs: list[int] = []
        self._boundaries: list[SessionBoundary] = []
        self._state: Literal["active", "resubscribe_required", "reconfirm_required", "ended"] = (
            "active"
        )

    @property
    def subscription(self) -> BridgeSubscription:
        """返回绑定的订阅对象。"""
        return self._subscription

    @property
    def current_cursor(self) -> str:
        """返回当前已确认续读游标。"""
        return self._current_cursor

    @property
    def known_cursors(self) -> tuple[str, ...]:
        """按签发顺序返回本订阅已记录的游标链。"""
        return tuple(self._cursor_ranks.keys())

    @property
    def history_revision(self) -> int:
        """返回当前跟踪的历史清空代次。"""
        return self._history_revision

    @property
    def state(self) -> str:
        """返回当前续读状态。"""
        return self._state

    @property
    def accepted_batch_seqs(self) -> tuple[int, ...]:
        """返回已按首次到达计入的唯一批次序号序列。"""
        return tuple(self._accepted_batch_seqs)

    @property
    def retransmitted_batch_seqs(self) -> tuple[int, ...]:
        """返回已识别为幂等重传的批次序号序列。"""
        return tuple(self._retransmitted_batch_seqs)

    @property
    def retransmit_count(self) -> int:
        """返回累计识别出的幂等重传批次数。"""
        return len(self._retransmitted_batch_seqs)

    @property
    def accepted_batches(self) -> tuple[Batch, ...]:
        """返回已接受的唯一批次列表。"""
        return tuple(self._accepted_batches)

    @property
    def boundaries(self) -> tuple[SessionBoundary, ...]:
        """返回续读期间记录的断点与边界列表。"""
        return tuple(self._boundaries)

    def _reject(
        self,
        error_code: str,
        reason: str,
        *,
        outcome_kind: BridgeOutcomeKind = "invalid_response",
        page: BridgePullPage | None = None,
    ) -> BridgeContinuationOutcome:
        """构造不改变当前状态与游标的原子拒绝结果。"""
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind=outcome_kind,
            interface_status="proposed" if page is None else page.interface_status,
            error_code=error_code,
            session_id=self._subscription.session.session_id if page is None else page.session_id,
            subscription_id=self._subscription.subscription_id
            if page is None
            else page.subscription_id,
            cursor=self._current_cursor,
            next_cursor=self._current_cursor,
            history_revision=self._history_revision if page is None else page.history_revision,
            clock_source=self._subscription.session.clock_source
            if page is None
            else page.clock_source,
            time_source_role=self._subscription.time_source_role
            if page is None
            else page.time_source_role,
            reason=reason,
        )

    def _apply_error(self, envelope: Mapping[str, object]) -> BridgeContinuationOutcome:
        """处理 Bridge 失败响应并按失败类型更新续读状态与边界。"""
        context = {
            "session_id": self._subscription.session.session_id,
            "subscription_id": self._subscription.subscription_id,
            "cursor": self._current_cursor,
        }
        outcome = classify_bridge_error(envelope, method="lab.pull", context=context)
        if outcome.boundary is not None:
            self._boundaries.append(outcome.boundary)
        if outcome.requires_user_reconfirm:
            self._state = "reconfirm_required"
        elif outcome.requires_resubscribe:
            self._state = "resubscribe_required"
        return outcome

    def _check_page_identity(self, page: BridgePullPage) -> BridgeContinuationOutcome | None:
        """校验拉取页的会话、订阅、历史代次、游标链与时钟/单位绑定。"""
        expected_session = self._subscription.session.session_id
        if page.session_id != expected_session:
            boundary = SessionBoundary(kind="session_changed", reason="pull_session_mismatch")
            self._boundaries.append(boundary)
            self._state = "reconfirm_required"
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="session_changed",
                interface_status=page.interface_status,
                session_id=page.session_id,
                subscription_id=page.subscription_id,
                cursor=self._current_cursor,
                next_cursor=self._current_cursor,
                history_revision=page.history_revision,
                clock_source=page.clock_source,
                time_source_role=page.time_source_role,
                requires_resubscribe=True,
                requires_user_reconfirm=True,
                boundary=boundary,
                reason=(
                    f"拉取会话 {page.session_id} 与已绑定会话 {expected_session} 不一致，"
                    "禁止静默拼接。"
                ),
            )
        if page.subscription_id != self._subscription.subscription_id:
            return self._reject(
                "SUBSCRIPTION_MISMATCH",
                "响应订阅标识与当前订阅不匹配，已拒绝跨订阅串入。",
                outcome_kind="subscription_not_found",
                page=page,
            )
        if page.history_revision != self._history_revision:
            boundary = SessionBoundary(kind="history_cleared", reason="history_revision_changed")
            self._boundaries.append(boundary)
            self._state = "reconfirm_required"
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="history_cleared",
                interface_status=page.interface_status,
                session_id=page.session_id,
                subscription_id=page.subscription_id,
                cursor=self._current_cursor,
                next_cursor=self._current_cursor,
                history_revision=page.history_revision,
                clock_source=page.clock_source,
                time_source_role=page.time_source_role,
                requires_resubscribe=True,
                requires_user_reconfirm=True,
                boundary=boundary,
                reason=(
                    f"历史代次由 {self._history_revision} 变为 {page.history_revision}，"
                    "原游标已失效并记录清空边界。"
                ),
            )
        clock_mismatch = (
            page.clock_source != self._subscription.session.clock_source
            or page.time_source_role != self._subscription.time_source_role
            or page.time_unit != self._subscription.session.time_unit
        )
        if clock_mismatch:
            return self._reject(
                "CLOCK_CONTRACT_MISMATCH",
                (
                    f"拉取页时钟/角色/单位（{page.clock_source}/{page.time_source_role}/"
                    f"{page.time_unit}）与订阅（{self._subscription.session.clock_source}/"
                    f"{self._subscription.time_source_role}/{self._subscription.session.time_unit}"
                    "）不一致。"
                ),
                page=page,
            )
        if page.requested_cursor not in self._cursor_ranks:
            return self._reject(
                "UNKNOWN_CURSOR",
                f"请求游标 {page.requested_cursor} 不属于本订阅已签发游标链，已原子拒绝。",
                page=page,
            )
        return None

    def _validate_page_batches(
        self, page: BridgePullPage
    ) -> tuple[list[_StagedBatch], list[int], int | None] | BridgeContinuationOutcome:
        """先原子校验整页批次的序号连续性、重传幂等、冲突与游标推进。"""
        staged_digests = dict(self._seen_digests)
        staged_highest = self._highest_accepted_seq
        new_items: list[_StagedBatch] = []
        retransmits: list[int] = []

        for batch in page.batches:
            sub_id = batch.subscription_id or self._subscription.subscription_id
            key = (batch.session_id, sub_id, batch.batch_seq)
            digest = batch_payload_signature(batch)
            existing = staged_digests.get(key)
            if existing is not None and existing != digest:
                return self._reject(
                    "BATCH_PAYLOAD_CONFLICT",
                    f"重复批次序号 batch_seq={batch.batch_seq} 载荷与既有记录冲突，已拒绝提交。",
                    outcome_kind="conflict",
                    page=page,
                )
            if existing == digest:
                retransmits.append(batch.batch_seq)
                continue
            if staged_highest is not None and batch.batch_seq <= staged_highest:
                return self._reject(
                    "BATCH_SEQ_REGRESSION",
                    f"新批次序号 {batch.batch_seq} 倒退于已接收最大序号 {staged_highest}。",
                    page=page,
                )
            if staged_highest is not None and batch.batch_seq > staged_highest + 1:
                return self._reject(
                    "BATCH_SEQ_GAP",
                    f"新批次序号 {batch.batch_seq} 跳过预期序号 {staged_highest + 1}。",
                    page=page,
                )
            staged_highest = batch.batch_seq
            staged_digests[key] = digest
            new_items.append((key, digest, batch))

        cursor_error = self._validate_next_cursor(page, has_new=bool(new_items))
        if cursor_error is not None:
            return cursor_error
        return (new_items, retransmits, staged_highest)

    def _validate_next_cursor(
        self, page: BridgePullPage, *, has_new: bool
    ) -> BridgeContinuationOutcome | None:
        """校验 next_cursor 与游标链的单调性：新批必须签发新游标，纯重传/空页不得发明未知游标。"""
        if has_new and page.next_cursor in self._cursor_ranks:
            return self._reject(
                "INVALID_CURSOR_TRANSITION",
                f"包含新批次的响应复用了旧游标 {page.next_cursor}，已拒绝游标停滞或倒退。",
                page=page,
            )
        if not has_new and page.next_cursor not in self._cursor_ranks:
            return self._reject(
                "INVALID_CURSOR_TRANSITION",
                f"无新批次的响应返回了未知游标 {page.next_cursor}。",
                page=page,
            )
        if not has_new and not page.batches and page.next_cursor != page.requested_cursor:
            return self._reject(
                "INVALID_CURSOR_TRANSITION",
                "空批次响应不得漂移游标。",
                page=page,
            )
        return None

    def apply_pull_envelope(self, envelope: Mapping[str, object]) -> BridgeContinuationOutcome:
        """消费一次 lab.pull 响应（成功或失败），执行游标链、时钟绑定与幂等去重校验。"""
        if envelope.get("ok") is not True:
            return self._apply_error(envelope)

        if self._state != "active":
            need_reconfirm = self._state == "reconfirm_required"
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="session_ended" if self._state == "ended" else "cursor_expired",
                interface_status="proposed",
                error_code="CONTINUATION_INVALIDATED",
                session_id=self._subscription.session.session_id,
                subscription_id=self._subscription.subscription_id,
                cursor=self._current_cursor,
                next_cursor=self._current_cursor,
                history_revision=self._history_revision,
                requires_resubscribe=self._state != "ended",
                requires_user_reconfirm=need_reconfirm,
                reason=f"当前续读状态为 {self._state}，禁止在未重新订阅/核对前继续拼接批次。",
            )

        try:
            page = parse_bridge_pull_response(envelope, self._subscription.channels)
        except ContractValidationError as exc:
            return self._reject(exc.error_code, str(exc))
        except ValueError as exc:
            return self._reject("INVALID_PULL_RESPONSE", str(exc))

        mismatch = self._check_page_identity(page)
        if mismatch is not None:
            return mismatch

        if page.poll_status == "timeout":
            return BridgeContinuationOutcome(
                ok=True,
                outcome_kind="timeout",
                interface_status=page.interface_status,
                session_id=page.session_id,
                subscription_id=page.subscription_id,
                cursor=page.requested_cursor,
                next_cursor=self._current_cursor,
                history_revision=page.history_revision,
                clock_source=page.clock_source,
                time_source_role=page.time_source_role,
                missing_sample_count=None,
                retry_same_cursor_safe=True,
                reason="长轮询超时无新样本，保持原游标且不推断缺失样本数。",
            )

        validated = self._validate_page_batches(page)
        if isinstance(validated, BridgeContinuationOutcome):
            return validated

        new_items, retransmits, staged_highest = validated
        for key, digest, batch in new_items:
            self._seen_digests[key] = digest
            self._accepted_batches.append(batch)
            self._accepted_batch_seqs.append(batch.batch_seq)
        self._retransmitted_batch_seqs.extend(retransmits)
        self._highest_accepted_seq = staged_highest

        # 仅当本页包含新批次时向游标链追加新游标；纯重传严禁把 current_cursor 向后倒退。
        if new_items:
            self._cursor_ranks[page.next_cursor] = len(self._cursor_ranks)
            self._current_cursor = page.next_cursor

        if page.poll_status == "session_ended":
            self._state = "ended"
            return BridgeContinuationOutcome(
                ok=True,
                outcome_kind="session_ended",
                interface_status=page.interface_status,
                session_id=page.session_id,
                subscription_id=page.subscription_id,
                cursor=page.requested_cursor,
                next_cursor=self._current_cursor,
                history_revision=page.history_revision,
                clock_source=page.clock_source,
                time_source_role=page.time_source_role,
                missing_sample_count=page.missing_sample_count,
                accepted_batch_seqs=tuple(item[2].batch_seq for item in new_items),
                retransmitted_batch_seqs=tuple(retransmits),
                reason="上游观测会话已正常结束（如有尾批已先原子提交）。",
            )

        return BridgeContinuationOutcome(
            ok=True,
            outcome_kind="batches",
            interface_status=page.interface_status,
            session_id=page.session_id,
            subscription_id=page.subscription_id,
            cursor=page.requested_cursor,
            next_cursor=self._current_cursor,
            history_revision=page.history_revision,
            clock_source=page.clock_source,
            time_source_role=page.time_source_role,
            missing_sample_count=page.missing_sample_count,
            accepted_batch_seqs=tuple(item[2].batch_seq for item in new_items),
            retransmitted_batch_seqs=tuple(retransmits),
            retry_same_cursor_safe=False,
            reason="已接收并幂等校验本轮增量批次。",
        )

    def to_data_stream(self) -> DataStream:
        """将当前已接受批次与边界导出为标准 DataStream，便于窗口冻结核对。"""
        base_session = self._subscription.session
        merged_session = Session(
            session_id=base_session.session_id,
            source_id=base_session.source_id,
            source_kind=base_session.source_kind,
            version=base_session.version,
            clock_source=base_session.clock_source,
            time_unit=base_session.time_unit,
            status=base_session.status,
            firmware=base_session.firmware,
            boundaries=base_session.boundaries + tuple(self._boundaries),
        )
        dataset = RecordedDataset(
            dataset_id=f"bridge-contract-{self._subscription.subscription_id}",
            source_ref=f"bridge://{self._subscription.subscription_id}",
            session=merged_session,
            channels=self._subscription.channels,
            batches=tuple(self._accepted_batches),
        )
        return DataStream(RecordingSource(dataset))


def probe_bridge_realtime_capability(
    descriptor: BridgeDescriptor,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    transport: Any = None,
) -> BridgeRealtimeCapability:
    """向已发现的 Bridge 端点查询 capabilities 并评估实时增量能力（绝不回退 CSV 轮询）。"""
    import httpx

    headers = {
        "Authorization": f"Bearer {descriptor.token}",
        "Content-Type": "application/json",
    }
    client_kwargs: dict[str, Any] = {"timeout": timeout_s, "trust_env": False}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        with httpx.Client(**client_kwargs) as client:
            response = client.post(
                descriptor.endpoint,
                headers=headers,
                json={"method": "capabilities", "params": {}},
            )
    except httpx.TimeoutException:
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="timeout",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_TIMEOUT",
            reason=f"查询 Bridge capabilities 超时（>{timeout_s:.1f}s）。",
        )
    except httpx.HTTPError:
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="unavailable",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_UNAVAILABLE",
            reason="无法连接到 Agent Bridge 端点。",
        )

    try:
        payload = response.json()
    except ValueError:
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="invalid_response",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_RESPONSE_INVALID",
            reason=f"Bridge capabilities 返回非 JSON 响应（HTTP {response.status_code}）。",
        )

    if not isinstance(payload, Mapping):
        return BridgeRealtimeCapability(
            realtime_supported=False,
            interface_status="baseline_48c61bce",
            outcome_kind="invalid_response",
            bridge_protocol=None,
            present_methods=(),
            missing_realtime_methods=PROPOSED_REALTIME_METHODS,
            legacy_snapshot_methods=(),
            error_code="BRIDGE_RESPONSE_INVALID",
            reason="Bridge capabilities 返回非对象 JSON。",
        )
    return evaluate_bridge_capabilities(payload)


def _validate_manifest(manifest: Mapping[str, object]) -> None:
    """校验契约清单的版本、上游基线提交、现状与拟议方法名格式。"""
    if _require_int(manifest, "schema_version", "manifest") != BRIDGE_CONTRACT_SCHEMA_VERSION:
        raise ValueError("manifest.schema_version 不受支持")
    baseline = manifest.get("upstream_baseline")
    proposed = manifest.get("proposed_extension")
    guardrails = manifest.get("legacy_guardrails")
    if not isinstance(baseline, Mapping) or not isinstance(proposed, Mapping):
        raise ValueError("manifest 必须包含 upstream_baseline 与 proposed_extension 对象")
    if not isinstance(guardrails, Mapping):
        raise ValueError("manifest 必须包含 legacy_guardrails 对象")

    if _require_str(baseline, "commit", "manifest.upstream_baseline") != UPSTREAM_BASELINE_COMMIT:
        raise ValueError("manifest.upstream_baseline.commit 与基线 48c61bce 不一致")
    if baseline.get("interface_status") != "baseline_48c61bce":
        raise ValueError("manifest.upstream_baseline.interface_status 必须为 baseline_48c61bce")
    if proposed.get("interface_status") != "proposed":
        raise ValueError("manifest.proposed_extension.interface_status 必须为 proposed")
    if proposed.get("implemented_in_baseline") is not False:
        raise ValueError("manifest 必须显式标明拟议扩展尚未在基线实现")
    if guardrails.get("forbid_csv_polling_as_realtime") is not True:
        raise ValueError("manifest 必须显式禁止 CSV 轮询伪装实时订阅")

    methods = proposed.get("methods")
    if not isinstance(methods, Sequence) or not methods:
        raise ValueError("manifest.proposed_extension.methods 不能为空")
    for idx, item in enumerate(methods):
        if not isinstance(item, Mapping):
            raise ValueError(f"manifest.proposed_extension.methods[{idx}] 必须为对象")
        name = _require_str(item, "name", f"manifest.proposed_extension.methods[{idx}]")
        if not BRIDGE_METHOD_NAME_RE.match(name):
            raise ValueError(f"拟议方法名不符合上游 AgentBridge 正则：{name}")
        _validate_interface_status(item.get("interface_status"), f"proposed method {name}")


def _validate_subscription_lifecycle_fixture(
    sub_fixture: Mapping[str, object],
) -> BridgeSubscription:
    """校验订阅、常规拉取、历史查询与独立释放样例的跨字段一致性。"""
    sub_block = sub_fixture["subscribe"]
    assert isinstance(sub_block, Mapping)
    sub = parse_bridge_subscription(sub_block["response"])  # type: ignore[arg-type]
    if not any(d.chart_visible for d in sub.channel_descriptors):
        raise ValueError("订阅样例须包含至少一个图表可见通道")
    if not any(not d.chart_visible for d in sub.channel_descriptors):
        raise ValueError("订阅样例须包含至少一个隐藏通道")

    pull_block = sub_fixture["pull"]
    assert isinstance(pull_block, Mapping)
    tracker = BridgeContinuationTracker(sub)
    pull_outcome = tracker.apply_pull_envelope(pull_block["response"])  # type: ignore[arg-type]
    if not pull_outcome.ok or pull_outcome.outcome_kind != "batches":
        raise ValueError(f"常规拉取样例校验失败：{pull_outcome.reason}")

    hq = sub_fixture["history_query"]
    assert isinstance(hq, Mapping)
    hq_req = hq["request"]
    hq_res = hq["response"]["result"]  # type: ignore[index]
    assert isinstance(hq_req, Mapping) and isinstance(hq_res, Mapping)
    if hq_req.get("method") != "lab.history.query":
        raise ValueError("history_query.request.method 必须为 lab.history.query")
    if hq_res.get("session_id") != sub.session.session_id:
        raise ValueError("history_query.response.result.session_id 必须与订阅会话一致")
    if hq_res.get("subscription_id") != sub.subscription_id:
        raise ValueError("history_query.response.result.subscription_id 必须与订阅标识一致")
    if hq_res.get("history_revision") != sub.history_revision:
        raise ValueError("history_query.response.result.history_revision 必须与订阅一致")
    _validate_clock_contract(
        _require_str(hq_res, "clock_source", "history_query.result"),
        hq_res.get("time_source_role"),
        _require_str(hq_res, "time_unit", "history_query.result"),
        "history_query.result",
    )

    unsub = sub_fixture["unsubscribe"]
    assert isinstance(unsub, Mapping)
    unsub_req = unsub["request"]
    unsub_res = unsub["response"]["result"]  # type: ignore[index]
    assert isinstance(unsub_req, Mapping) and isinstance(unsub_res, Mapping)
    if unsub_req.get("method") != "lab.unsubscribe":
        raise ValueError("unsubscribe.request.method 必须为 lab.unsubscribe")
    if unsub_res.get("subscription_id") != sub.subscription_id:
        raise ValueError("unsubscribe.response.result.subscription_id 必须与订阅一致")
    if unsub_res.get("released") is not True:
        raise ValueError("unsubscribe.response.result.released 必须为 true")
    if unsub_res.get("other_consumers_affected") is not False:
        raise ValueError("释放订阅不得影响其他消费者")
    if unsub_res.get("sampling_stopped") is not False:
        raise ValueError("释放订阅不得停止上游原有采样")
    return sub


def _build_replayed_tracker(
    rt_sub: BridgeSubscription,
    steps_by_id: Mapping[str, Mapping[str, object]],
    step_ids: Sequence[str],
) -> BridgeContinuationTracker:
    """按指定步骤顺序预热续读跟踪器。"""
    tracker = BridgeContinuationTracker(rt_sub)
    for step_id in step_ids:
        outcome = tracker.apply_pull_envelope(steps_by_id[step_id]["response"])  # type: ignore[arg-type]
        if not outcome.ok:
            raise ValueError(f"预热步骤 {step_id} 失败：{outcome.reason}")
    return tracker


def _validate_error_case_entry(
    entry: Mapping[str, object],
    rt_sub: BridgeSubscription,
    steps_by_id: Mapping[str, Mapping[str, object]],
    all_step_ids: Sequence[str],
) -> None:
    """校验单条共享错误或旧版能力样例的显式状态标记与分类一致性。"""
    case_id = _require_str(entry, "case_id", "errors_and_legacy.case")
    _validate_interface_status(entry.get("interface_status"), f"error case {case_id}")
    req = entry.get("request")
    resp = entry.get("response")
    exp = entry.get("expected")
    valid_parts = (
        isinstance(req, Mapping) and isinstance(resp, Mapping) and isinstance(exp, Mapping)
    )
    if not valid_parts:
        raise ValueError(f"错误样例 {case_id} 缺少 request/response/expected 对象")

    if req.get("method") == "capabilities":
        cap = evaluate_bridge_capabilities(resp)
        if cap.realtime_supported != exp.get("realtime_supported"):
            raise ValueError(f"能力样例 {case_id} 的 realtime_supported 与预期不一致")
        if cap.outcome_kind != exp.get("outcome_kind"):
            raise ValueError(f"能力样例 {case_id} 的 outcome_kind 与预期不一致")
        if cap.can_masquerade_via_csv:
            raise ValueError(f"能力样例 {case_id} 不得允许 CSV 伪装实时订阅")
        return

    tracker = _build_replayed_tracker(rt_sub, steps_by_id, all_step_ids)
    outcome = tracker.apply_pull_envelope(resp)
    if outcome.outcome_kind != exp.get("outcome_kind"):
        raise ValueError(f"错误样例 {case_id} 分类与预期不一致：{outcome.outcome_kind}")
    expected_boundary = exp.get("boundary_kind")
    actual_boundary = None if outcome.boundary is None else outcome.boundary.kind
    if expected_boundary is not None and actual_boundary != expected_boundary:
        raise ValueError(f"错误样例 {case_id} 的边界类型与预期不一致")


def _validate_negative_case_entry(
    entry: Mapping[str, object],
    rt_sub: BridgeSubscription,
    steps_by_id: Mapping[str, Mapping[str, object]],
) -> None:
    """校验单条共享负例/边界用例（与 Node 校验器保持完全一致）。"""
    case_id = _require_str(entry, "case_id", "negative_contract_cases.case")
    _validate_interface_status(entry.get("interface_status"), f"negative case {case_id}")
    setup_ids = entry.get("setup_step_ids", [])
    assert isinstance(setup_ids, list)
    tracker = _build_replayed_tracker(rt_sub, steps_by_id, setup_ids)

    replay_id = entry.get("replay_step_id")
    envelope = (
        steps_by_id[str(replay_id)]["response"]
        if isinstance(replay_id, str)
        else entry["response"]
    )
    assert isinstance(envelope, Mapping)
    outcome = tracker.apply_pull_envelope(envelope)
    exp = entry["expected"]
    assert isinstance(exp, Mapping)

    if outcome.ok != exp["ok"] or outcome.outcome_kind != exp["outcome_kind"]:
        raise ValueError(f"负例 {case_id} 的 ok/outcome_kind 与预期不一致：{outcome}")
    if outcome.error_code != exp["error_code"]:
        raise ValueError(f"负例 {case_id} 的 error_code 与预期不一致：{outcome.error_code}")
    if tracker.current_cursor != exp["current_cursor"]:
        raise ValueError(f"负例 {case_id} 的 current_cursor 与预期不一致：{tracker.current_cursor}")
    if list(tracker.accepted_batch_seqs) != exp["accepted_batch_seqs"]:
        raise ValueError(f"负例 {case_id} 的 accepted_batch_seqs 与预期不一致")
    if tracker.retransmit_count != exp["retransmit_count"]:
        raise ValueError(f"负例 {case_id} 的 retransmit_count 与预期不一致")
    if "state" in exp and tracker.state != exp["state"]:
        raise ValueError(f"负例 {case_id} 的 state 与预期不一致：{tracker.state}")


def validate_bridge_contract_bundle(bundle: BridgeContractBundle) -> None:
    """校验共享契约样例包的完整性、显式现状/拟议标记、时间来源、重传、错误与共享负例。"""
    _validate_manifest(bundle.manifest)

    sub_fixture = thaw_value(bundle.subscription_and_pull)
    assert isinstance(sub_fixture, dict)
    _validate_subscription_lifecycle_fixture(sub_fixture)

    rt_fixture = thaw_value(bundle.retransmit_and_same_timestamp)
    assert isinstance(rt_fixture, dict)
    rt_sub = parse_bridge_subscription(rt_fixture["subscribe_response"])
    pull_steps = rt_fixture["pull_sequence"]
    steps_by_id = {step["step_id"]: step for step in pull_steps}
    all_step_ids = [step["step_id"] for step in pull_steps]

    tracker = _build_replayed_tracker(rt_sub, steps_by_id, all_step_ids)
    expected = rt_fixture["expected"]
    if list(tracker.accepted_batch_seqs) != expected["accepted_batch_seqs"]:
        raise ValueError("重传样例接受的批次序号与预期不一致")
    if list(tracker.retransmitted_batch_seqs) != expected["retransmitted_batch_seqs"]:
        raise ValueError("重传样例识别的重传批次序号与预期不一致")
    conflict = tracker.apply_pull_envelope(rt_fixture["conflicting_retransmit_case"]["response"])
    if conflict.ok or conflict.outcome_kind != "conflict":
        raise ValueError("同序号篡改样本反例必须触发 conflict")

    err_fixture = thaw_value(bundle.errors_and_legacy)
    assert isinstance(err_fixture, dict)
    for entry in err_fixture["cases"]:
        _validate_error_case_entry(entry, rt_sub, steps_by_id, all_step_ids)

    neg_fixture = thaw_value(bundle.negative_contract_cases)
    assert isinstance(neg_fixture, dict)
    for entry in neg_fixture["cases"]:
        _validate_negative_case_entry(entry, rt_sub, steps_by_id)
