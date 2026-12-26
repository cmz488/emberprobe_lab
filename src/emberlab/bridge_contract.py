"""EmberProbe Agent Bridge 增量续读契约样例加载、能力识别与续读状态校验。"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from emberlab.bridge import DEFAULT_PROBE_TIMEOUT_S, BridgeDescriptor
from emberlab.data import (
    BOOL_VALUE_TYPES,
    FLOAT_VALUE_TYPES,
    INTEGER_VALUE_TYPES,
    Batch,
    Channel,
    RecordedDataset,
    RecordingSource,
    Sample,
    Session,
    SessionBoundary,
    batch_payload_signature,
)
from emberlab.window import (
    CacheBudgetExceededError,
    DataStream,
    freeze_value,
    thaw_value,
)

BRIDGE_CONTRACT_SCHEMA_VERSION = 1
UPSTREAM_BASELINE_COMMIT = "48c61bceabec9080f1e44303199e3cc0ba06beb1"
BRIDGE_METHOD_NAME_RE = re.compile(r"^[a-z][a-zA-Z0-9.]*$")
DEFAULT_TRACKER_MAX_HISTORY = 4_096
DEFAULT_TRACKER_MAX_BOUNDARIES = 1_024
ESTIMATED_TRACKER_HISTORY_ENTRY_BYTES = 224
ESTIMATED_TRACKER_CURSOR_BYTES = 96
ESTIMATED_TRACKER_SEQ_BYTES = 32
ESTIMATED_TRACKER_BOUNDARY_BASE_BYTES = 96


def _utf8_len(value: str | None) -> int:
    """计算可选字符串的 UTF-8 实际字节长度。"""
    return 0 if value is None else len(value.encode("utf-8"))


def _mapping_utf8_bytes(mapping: Mapping[str, object]) -> int:
    """估算浅层或嵌套映射中所有字符串键值的 UTF-8 字节开销。"""
    total = 32
    for key, val in mapping.items():
        total += _utf8_len(str(key))
        if isinstance(val, str):
            total += _utf8_len(val)
        elif isinstance(val, Mapping):
            total += _mapping_utf8_bytes(val)
    return total


def subscription_metadata_bytes(subscription: BridgeSubscription) -> int:
    """按实际 UTF-8 长度估算订阅握手静态元数据（会话、通道、拒绝原因与初始游标）的字节开销。"""
    session = subscription.session
    total = (
        96
        + _utf8_len(subscription.subscription_id)
        + _utf8_len(subscription.consumer_id)
        + _utf8_len(subscription.initial_cursor)
        + _utf8_len(session.session_id)
        + _utf8_len(session.source_id)
        + _utf8_len(session.source_kind)
        + _utf8_len(session.version)
        + _utf8_len(session.clock_source)
        + _utf8_len(session.time_unit)
        + _utf8_len(session.status)
        + _utf8_len(session.firmware)
    )
    for boundary in session.boundaries:
        total += ESTIMATED_TRACKER_BOUNDARY_BASE_BYTES + _utf8_len(boundary.kind) + _utf8_len(
            boundary.reason
        )
    for desc in subscription.channel_descriptors:
        ch = desc.channel
        total += (
            64
            + _utf8_len(ch.channel_id)
            + _utf8_len(ch.name)
            + _utf8_len(ch.variable)
            + _utf8_len(ch.value_type)
            + _utf8_len(ch.unit)
            + _utf8_len(ch.quantity)
        )
    for rejected in subscription.rejected_channels:
        total += _mapping_utf8_bytes(rejected)
    return total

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
_StagedCommit = tuple[
    list[_StagedBatch],
    list[int],
    dict[str, int],
    dict[tuple[str, str, int], str],
    int | None,
    int,
]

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
        """冻结订阅内的通道映射与拒绝列表，并强制要求独立于图表 UI。"""
        if self.independent_of_chart_ui is not True:
            raise ContractValidationError(
                "CHART_DEPENDENT_SUBSCRIPTION_REJECTED",
                "独立订阅必须声明 independent_of_chart_ui=true。",
            )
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
class BridgeHistoryQueryPage:
    """单次 lab.history.query 成功响应的结构化视图。"""

    session_id: str
    subscription_id: str
    history_revision: int
    clock_source: str
    time_source_role: ClockSourceRole
    time_unit: str
    earliest_available_time: float | None
    latest_available_time: float | None
    truncated: bool
    batches: tuple[Batch, ...]
    interface_status: InterfaceStatus = "proposed"

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的历史查询响应摘要。"""
        return {
            "interface_status": self.interface_status,
            "session_id": self.session_id,
            "subscription_id": self.subscription_id,
            "history_revision": self.history_revision,
            "clock_source": self.clock_source,
            "time_source_role": self.time_source_role,
            "time_unit": self.time_unit,
            "earliest_available_time": self.earliest_available_time,
            "latest_available_time": self.latest_available_time,
            "truncated": self.truncated,
            "batch_seqs": [batch.batch_seq for batch in self.batches],
            "batch_count": len(self.batches),
            "sample_count": sum(len(batch.samples) for batch in self.batches),
        }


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
    earliest_available_cursor: str | None = None
    latest_available_cursor: str | None = None
    current_session_id: str | None = None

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
            "earliest_available_cursor": self.earliest_available_cursor,
            "latest_available_cursor": self.latest_available_cursor,
            "current_session_id": self.current_session_id,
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


def _require_str(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> str:
    """读取并校验非空字符串字段。"""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractValidationError(code, f"{ctx} 缺少非空字符串字段：{key}")
    return value.strip()


def _optional_str(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> str | None:
    """读取可选字符串字段，空白或 None 归一为 None。"""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为字符串或 null")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _require_int(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> int:
    """读取并校验非布尔整数。"""
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为整数")
    return value


def _optional_int(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> int | None:
    """读取可选非布尔整数。"""
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为整数或 null")
    return value


def _optional_float(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> float | None:
    """读取可选非布尔有限数值并转为 float，超大整数溢出时 fail-closed 抛校验异常。"""
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为数值或 null")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ContractValidationError(code, f"{ctx}.{key} 超出有限浮点范围") from exc
    if not math.isfinite(numeric):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为有限数值")
    return numeric


def _require_bool(
    mapping: Mapping[str, object], key: str, ctx: str, *, code: str = "INVALID_PULL_RESPONSE"
) -> bool:
    """读取并校验布尔字段。"""
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ContractValidationError(code, f"{ctx}.{key} 必须为布尔值")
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


def _validate_sample_value_for_channel(value: object, channel: Channel, ctx: str) -> None:
    """按通道声明的 value_type 校验原始样本值类型，拒绝 bool 冒充数值或整数通道小数。"""
    if value is None:
        return
    vtype = channel.value_type
    if vtype in BOOL_VALUE_TYPES:
        if not isinstance(value, bool):
            raise ContractValidationError(
                "INVALID_SAMPLE_VALUE_TYPE",
                f"{ctx} 的布尔通道 {channel.channel_id} 不接受非布尔值：{value!r}",
            )
        return
    if vtype in FLOAT_VALUE_TYPES:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ContractValidationError(
                "INVALID_SAMPLE_VALUE_TYPE",
                f"{ctx} 的浮点通道 {channel.channel_id} 不接受 {type(value).__name__}：{value!r}",
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ContractValidationError(
                "INVALID_SAMPLE_VALUE_TYPE", f"{ctx} 的浮点值必须有限：{value!r}"
            )
        return
    if vtype in INTEGER_VALUE_TYPES:
        if isinstance(value, bool):
            raise ContractValidationError(
                "INVALID_SAMPLE_VALUE_TYPE",
                f"{ctx} 的整数通道 {channel.channel_id} 不接受布尔值：{value!r}",
            )
        if isinstance(value, int):
            return
        exact_int_float = (
            isinstance(value, float)
            and math.isfinite(value)
            and abs(value) <= 2**53
            and value.is_integer()
        )
        if not exact_int_float:
            raise ContractValidationError(
                "INVALID_SAMPLE_VALUE_TYPE",
                f"{ctx} 的整数通道 {channel.channel_id} 不接受非整数值：{value!r}",
            )


def assert_not_legacy_realtime_masquerade(method: str) -> None:
    """拒绝将旧版快照方法（variables.exportCsv / variables.sample）伪装为实时订阅流。"""
    if method in LEGACY_SNAPSHOT_METHODS:
        raise ValueError(
            f"禁止使用旧版快照方法 {method} 伪装实时订阅；"
            "缺少增量订阅能力时须显式报告 capability_missing，并允许使用合法离线录制数据。"
        )


def _invalid_capability(reason: str, *, error_code: str = "INVALID_CAPABILITIES_RESPONSE") -> (
    BridgeRealtimeCapability
):
    """构造畸形 capabilities 响应的 fail-closed 降级结果。"""
    return BridgeRealtimeCapability(
        realtime_supported=False,
        interface_status="baseline_48c61bce",
        outcome_kind="invalid_response",
        bridge_protocol=None,
        present_methods=(),
        missing_realtime_methods=PROPOSED_REALTIME_METHODS,
        legacy_snapshot_methods=(),
        error_code=error_code,
        can_masquerade_via_csv=False,
        offline_recording_allowed=True,
        reason=reason,
    )


def evaluate_bridge_capabilities(envelope: Mapping[str, object]) -> BridgeRealtimeCapability:
    """根据 Bridge capabilities 响应判断是否支持完整拟议实时订阅能力，畸形载荷 fail-closed。"""
    if not isinstance(envelope, Mapping):
        return _invalid_capability("capabilities 响应必须为 JSON 对象。")

    if envelope.get("ok") is not True:
        err = envelope.get("error")
        raw_code = err.get("code") if isinstance(err, Mapping) else None
        code = (
            raw_code.strip()
            if isinstance(raw_code, str) and raw_code.strip()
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
        return _invalid_capability(
            "capabilities 响应缺少 result 对象。", error_code="INVALID_RESPONSE"
        )

    raw_protocol = result.get("protocol")
    bad_protocol = raw_protocol is not None and (
        isinstance(raw_protocol, bool) or not isinstance(raw_protocol, int)
    )
    if bad_protocol:
        return _invalid_capability("capabilities.result.protocol 必须为整数或 null。")
    raw_methods = result.get("methods")
    if not isinstance(raw_methods, (list, tuple)):
        return _invalid_capability("capabilities.result.methods 必须为字符串数组。")
    if any(not isinstance(item, str) or not item.strip() for item in raw_methods):
        return _invalid_capability("capabilities.result.methods 包含非字符串或空方法名。")

    methods = tuple(item.strip() for item in raw_methods)
    method_set = set(methods)
    missing = tuple(name for name in PROPOSED_REALTIME_METHODS if name not in method_set)
    legacy_snapshots = tuple(name for name in LEGACY_SNAPSHOT_METHODS if name in method_set)

    if not missing:
        return BridgeRealtimeCapability(
            realtime_supported=True,
            interface_status="proposed",
            outcome_kind="supported",
            bridge_protocol=raw_protocol,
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
        bridge_protocol=raw_protocol,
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
    """从错误详情中提取并校验可选时钟来源、角色与时间单位，区分类型错误与取值错误。"""
    clock_source = _optional_str(
        details, "clock_source", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    time_unit = _optional_str(details, "time_unit", "error.details", code="INVALID_ERROR_ENVELOPE")
    role_raw = _optional_str(
        details, "time_source_role", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    if clock_source is None:
        return (None, None)
    role = _validate_clock_contract(clock_source, role_raw, time_unit, "error.details")
    return (clock_source, role)


def _parse_classified_error_details(
    err: Mapping[str, object],
    code: str,
    message: str,
    rule: _ErrorRule,
    *,
    method: str | None,
    context: Mapping[str, object],
) -> BridgeContinuationOutcome:
    """在受控异常处理内解析已知错误码的详情字段并构造分类结果。"""
    outcome_kind, iface_status, retry_safe, need_resub, need_reconfirm, boundary_kind = rule
    raw_details = err.get("details")
    if raw_details is not None and not isinstance(raw_details, Mapping):
        raise ContractValidationError("INVALID_ERROR_ENVELOPE", "error.details 必须为对象或 null")
    details: Mapping[str, object] = raw_details if isinstance(raw_details, Mapping) else {}

    clock_source, time_source_role = _extract_error_clock(details)
    session_id = _optional_str(
        details, "session_id", "error.details", code="INVALID_ERROR_ENVELOPE"
    ) or _optional_str(context, "session_id", "context", code="INVALID_ERROR_ENVELOPE")
    sub_id = _optional_str(
        details, "subscription_id", "error.details", code="INVALID_ERROR_ENVELOPE"
    ) or _optional_str(context, "subscription_id", "context", code="INVALID_ERROR_ENVELOPE")
    cursor = (
        _optional_str(details, "requested_cursor", "error.details", code="INVALID_ERROR_ENVELOPE")
        or _optional_str(details, "cursor", "error.details", code="INVALID_ERROR_ENVELOPE")
        or _optional_str(context, "cursor", "context", code="INVALID_ERROR_ENVELOPE")
    )
    history_rev = _optional_int(
        details, "current_history_revision", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    if history_rev is None:
        history_rev = _optional_int(
            details, "history_revision", "error.details", code="INVALID_ERROR_ENVELOPE"
        )
    if history_rev is not None and history_rev < 0:
        raise ContractValidationError(
            "INVALID_ERROR_ENVELOPE", "错误详情中的 history_revision 不能为负数"
        )
    missing_count = _optional_int(
        details, "missing_sample_count", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    if missing_count is not None and missing_count < 0:
        raise ContractValidationError(
            "INVALID_ERROR_ENVELOPE", "错误详情中的 missing_sample_count 不能为负数"
        )
    if outcome_kind == "timeout":
        missing_count = None

    received_ms = _optional_float(
        details, "cleared_at_host_ms", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    reason_text = (
        _optional_str(details, "reason", "error.details", code="INVALID_ERROR_ENVELOPE")
        or message
    )
    boundary = None
    if boundary_kind is not None:
        boundary = SessionBoundary(
            kind=boundary_kind, timestamp=None, received_at=received_ms, reason=reason_text
        )

    effective_method = method or _optional_str(
        details, "method", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    reason = (
        f"旧版 Bridge 不支持方法 {effective_method}，实时能力缺失且禁止用 CSV 伪装。"
        if code == "METHOD_NOT_FOUND" and effective_method
        else message
    )
    earliest_cursor = _optional_str(
        details, "earliest_available_cursor", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    latest_cursor = _optional_str(
        details, "latest_available_cursor", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
    current_session = _optional_str(
        details, "current_session_id", "error.details", code="INVALID_ERROR_ENVELOPE"
    )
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
        earliest_available_cursor=earliest_cursor,
        latest_available_cursor=latest_cursor,
        current_session_id=current_session,
    )


def classify_bridge_error(
    envelope: Mapping[str, object],
    *,
    method: str | None = None,
    context: Mapping[str, object] | None = None,
) -> BridgeContinuationOutcome:
    """将 Bridge 错误响应归一化为可区分的续读失败类型，畸形错误体返回 invalid_response。"""
    if not isinstance(envelope, Mapping) or not isinstance(envelope.get("error"), Mapping):
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind="invalid_response",
            interface_status="baseline_48c61bce",
            error_code="INVALID_ERROR_ENVELOPE",
            reason="Bridge 错误响应缺少 error 对象。",
        )

    err = envelope["error"]
    assert isinstance(err, Mapping)
    try:
        code = _optional_str(err, "code", "error", code="INVALID_ERROR_ENVELOPE") or "UNKNOWN_ERROR"
        message = (
            _optional_str(err, "message", "error", code="INVALID_ERROR_ENVELOPE")
            or "Bridge 返回错误"
        )
        rule = _ERROR_CODE_RULES.get(code)
        if rule is None:
            return BridgeContinuationOutcome(
                ok=False,
                outcome_kind="invalid_response",
                interface_status="baseline_48c61bce",
                error_code=code,
                reason=message,
            )
        return _parse_classified_error_details(
            err, code, message, rule, method=method, context=context or {}
        )
    except ContractValidationError as exc:
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind="invalid_response",
            interface_status="baseline_48c61bce",
            error_code=exc.error_code,
            reason=str(exc),
        )
    except ValueError as exc:
        return BridgeContinuationOutcome(
            ok=False,
            outcome_kind="invalid_response",
            interface_status="baseline_48c61bce",
            error_code="INVALID_ERROR_ENVELOPE",
            reason=str(exc),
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
    """解析并校验拟议 lab.subscribe 响应中的会话、订阅、游标、时间来源与 UI 独立性。"""
    if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.subscribe 响应 ok 必须为 true")
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.subscribe 响应缺少 result 对象")

    iface_status = _validate_interface_status(
        result.get("interface_status"), "lab.subscribe.result"
    )
    raw_session = result.get("session")
    if not isinstance(raw_session, Mapping):
        raise ContractValidationError("INVALID_PULL_RESPONSE", "lab.subscribe.result 缺少 session")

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
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "lab.subscribe.result 必须包含非空 channels 数组"
        )

    descriptors: list[BridgeChannelDescriptor] = []
    channels_map: dict[str, Channel] = {}
    for idx, entry in enumerate(raw_channels):
        desc = _parse_channel_descriptor(entry, f"subscribe.channels[{idx}]")
        if desc.channel.channel_id in channels_map:
            raise ContractValidationError(
                "INVALID_PULL_RESPONSE", f"订阅通道标识重复：{desc.channel.channel_id}"
            )
        descriptors.append(desc)
        channels_map[desc.channel.channel_id] = desc.channel

    raw_rejected = result.get("rejected_channels", [])
    if not isinstance(raw_rejected, (list, tuple)):
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "subscribe.rejected_channels 必须为数组"
        )
    rejected = tuple(item for item in raw_rejected if isinstance(item, Mapping))

    history_revision = _require_int(result, "history_revision", "lab.subscribe.result")
    if history_revision < 0:
        raise ContractValidationError(
            "INVALID_PULL_RESPONSE", "lab.subscribe.result.history_revision 不能为负数"
        )
    independent_ui = _require_bool(result, "independent_of_chart_ui", "lab.subscribe.result")
    if not independent_ui:
        raise ContractValidationError(
            "CHART_DEPENDENT_SUBSCRIPTION_REJECTED",
            "独立订阅必须声明 independent_of_chart_ui=true，不得依赖图表显示或关闭状态。",
        )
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
        independent_of_chart_ui=independent_ui,
        interface_status=iface_status,
    )


def _parse_wire_sample(raw: object, ctx: str, channels: Mapping[str, Channel]) -> Sample:
    """解析单条 Bridge 批次样本，按通道 value_type 严格校验类型并保留原始值。"""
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
    value = raw.get("value")
    _validate_sample_value_for_channel(value, channels[channel_id], ctx)
    return Sample(
        channel_id=channel_id,
        timestamp=ts,
        value=value,  # type: ignore[arg-type]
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
    """解析并校验单条 Bridge 交付批次，严格绑定会话、订阅、时钟来源、时间单位与样本类型。"""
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
    if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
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


def parse_bridge_history_query_response(
    envelope: Mapping[str, object],
    channels: Mapping[str, Channel],
) -> BridgeHistoryQueryPage:
    """解析并严格校验单次 lab.history.query 成功响应。"""
    if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
        raise ContractValidationError(
            "INVALID_HISTORY_RESPONSE", "lab.history.query 成功响应 ok 必须为 true"
        )
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ContractValidationError(
            "INVALID_HISTORY_RESPONSE", "lab.history.query 响应缺少 result 对象"
        )

    iface_status = _validate_interface_status(
        result.get("interface_status"), "lab.history.query.result"
    )
    session_id = _require_str(
        result, "session_id", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    subscription_id = _require_str(
        result, "subscription_id", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    history_revision = _require_int(
        result, "history_revision", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    if history_revision < 0:
        raise ContractValidationError(
            "INVALID_HISTORY_RESPONSE", "lab.history.query.result.history_revision 不能为负数"
        )

    clock_source = _require_str(
        result, "clock_source", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    time_unit = _require_str(
        result, "time_unit", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    time_source_role = _validate_clock_contract(
        clock_source, result.get("time_source_role"), time_unit, "lab.history.query.result"
    )
    earliest = _optional_float(
        result,
        "earliest_available_time",
        "lab.history.query.result",
        code="INVALID_HISTORY_RESPONSE",
    )
    latest = _optional_float(
        result,
        "latest_available_time",
        "lab.history.query.result",
        code="INVALID_HISTORY_RESPONSE",
    )
    if earliest is not None and latest is not None and earliest > latest:
        raise ContractValidationError(
            "INVALID_HISTORY_RESPONSE",
            "lab.history.query.result.earliest_available_time 不能晚于 latest_available_time",
        )
    truncated = _require_bool(
        result, "truncated", "lab.history.query.result", code="INVALID_HISTORY_RESPONSE"
    )
    raw_batches = result.get("batches")
    if not isinstance(raw_batches, (list, tuple)):
        raise ContractValidationError(
            "INVALID_HISTORY_RESPONSE", "lab.history.query.result 缺少 batches 数组"
        )
    batches = tuple(
        _parse_wire_batch(
            item,
            f"lab.history.query.batches[{idx}]",
            channels,
            expected_session_id=session_id,
            expected_subscription_id=subscription_id,
            expected_clock_source=clock_source,
            expected_time_source_role=time_source_role,
            expected_time_unit=time_unit,
        )
        for idx, item in enumerate(raw_batches)
    )
    return BridgeHistoryQueryPage(
        session_id=session_id,
        subscription_id=subscription_id,
        history_revision=history_revision,
        clock_source=clock_source,
        time_source_role=time_source_role,
        time_unit=time_unit,
        earliest_available_time=earliest,
        latest_available_time=latest,
        truncated=truncated,
        batches=batches,
        interface_status=iface_status,
    )


class BridgeContinuationTracker:
    """按契约校验单个订阅的逐批游标链、时钟单位绑定、有界幂等重传去重与错误边界。"""

    def __init__(
        self,
        subscription: BridgeSubscription,
        *,
        max_history_entries: int = DEFAULT_TRACKER_MAX_HISTORY,
        max_boundaries: int = DEFAULT_TRACKER_MAX_BOUNDARIES,
        max_retained_batches: int | None = None,
    ) -> None:
        if isinstance(max_history_entries, bool) or not isinstance(max_history_entries, int):
            raise ValueError(f"max_history_entries 必须为正整数：{max_history_entries}")
        if max_history_entries <= 0:
            raise ValueError(f"max_history_entries 必须为正整数：{max_history_entries}")
        if isinstance(max_boundaries, bool) or not isinstance(max_boundaries, int):
            raise ValueError(f"max_boundaries 必须为正整数：{max_boundaries}")
        if max_boundaries <= 0:
            raise ValueError(f"max_boundaries 必须为正整数：{max_boundaries}")
        resolved_retained = (
            max_history_entries if max_retained_batches is None else max_retained_batches
        )
        invalid_retained = (
            isinstance(resolved_retained, bool)
            or not isinstance(resolved_retained, int)
            or resolved_retained < 0
        )
        if invalid_retained:
            raise ValueError(f"max_retained_batches 必须为非负整数或 None：{max_retained_batches}")

        self._subscription = subscription
        self._max_history_entries = max_history_entries
        self._max_boundaries = max_boundaries
        self._max_retained_batches = resolved_retained
        self._current_cursor = subscription.initial_cursor
        self._next_rank = 1
        self._cursor_ranks: dict[str, int] = {subscription.initial_cursor: 0}
        self._cursor_order: deque[str] = deque([subscription.initial_cursor])
        self._cursor_str_bytes = _utf8_len(subscription.initial_cursor)
        self._batch_cursors: dict[tuple[str, str, int], str] = {}
        self._highest_accepted_seq: int | None = None
        self._history_revision = subscription.history_revision
        self._seen_digests: dict[tuple[str, str, int], str] = {}
        self._history_key_order: deque[tuple[str, str, int]] = deque()
        self._history_key_str_bytes = 0
        self._accepted_batches: deque[Batch] = deque(maxlen=resolved_retained)
        self._accepted_batch_seqs: deque[int] = deque(maxlen=max_history_entries)
        self._retransmitted_batch_seqs: deque[int] = deque(maxlen=max_history_entries)
        self._boundaries: deque[SessionBoundary] = deque(maxlen=max_boundaries)
        self._boundaries_bytes = 0
        self._total_accepted_batches = 0
        self._retransmit_count = 0
        self._evicted_history_count = 0
        self._evicted_cursor_count = 0
        self._evicted_boundary_count = 0
        self._evicted_seq_watermark: int | None = None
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
        """按签发顺序返回本订阅当前保留的逐批游标链。"""
        return tuple(self._cursor_order)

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
        """返回当前保留窗口内已计入的唯一批次序号序列。"""
        return tuple(self._accepted_batch_seqs)

    @property
    def highest_accepted_seq(self) -> int | None:
        """返回已确认接受的最大批次序号，尚未收到批次时为 None。"""
        return self._highest_accepted_seq

    @property
    def total_accepted_batches(self) -> int:
        """返回本订阅累计接受的唯一批次总数（淘汰后仍保持精确）。"""
        return self._total_accepted_batches

    @property
    def retransmitted_batch_seqs(self) -> tuple[int, ...]:
        """返回当前保留窗口内已识别为幂等重传的批次序号序列。"""
        return tuple(self._retransmitted_batch_seqs)

    @property
    def retransmit_count(self) -> int:
        """返回累计识别出的幂等重传批次数（淘汰后仍保持精确）。"""
        return self._retransmit_count

    @property
    def dedup_entry_count(self) -> int:
        """返回当前保留在去重表中的批次摘要数。"""
        return len(self._seen_digests)

    @property
    def evicted_history_count(self) -> int:
        """返回因历史元数据预算淘汰的去重记录数。"""
        return self._evicted_history_count

    @property
    def evicted_cursor_count(self) -> int:
        """返回因游标链预算淘汰的历史游标数。"""
        return self._evicted_cursor_count

    @property
    def evicted_boundary_count(self) -> int:
        """返回因边界预算淘汰的历史边界事件数。"""
        return self._evicted_boundary_count

    @property
    def evicted_seq_watermark(self) -> int | None:
        """返回已被去重历史淘汰的最大批次序号水位线。"""
        return self._evicted_seq_watermark

    @property
    def accepted_batches(self) -> tuple[Batch, ...]:
        """返回当前保留的已接受唯一批次列表。"""
        return tuple(self._accepted_batches)

    @property
    def boundaries(self) -> tuple[SessionBoundary, ...]:
        """返回续读期间当前保留的断点与边界列表。"""
        return tuple(self._boundaries)

    @staticmethod
    def _retained_batch_bytes(batch: Batch) -> int:
        """估算跟踪器保留单条批次对象（含变长字符串）的字节数。"""
        base = (
            96
            + _utf8_len(batch.session_id)
            + _utf8_len(batch.subscription_id)
            + _utf8_len(batch.cursor)
            + _utf8_len(batch.boundary_reason)
        )
        return base + sum(128 + _utf8_len(sample.channel_id) for sample in batch.samples)

    @property
    def estimated_metadata_bytes(self) -> int:
        """按实际 UTF-8 长度返回跟踪器保留的游标链、去重表、序号日志与边界估算总字节数。"""
        history_bytes = (
            len(self._seen_digests) * ESTIMATED_TRACKER_HISTORY_ENTRY_BYTES
            + self._history_key_str_bytes
        )
        cursor_bytes = (
            len(self._cursor_order) * ESTIMATED_TRACKER_CURSOR_BYTES + self._cursor_str_bytes
        )
        seq_bytes = len(self._retransmitted_batch_seqs) * ESTIMATED_TRACKER_SEQ_BYTES
        batch_bytes = sum(self._retained_batch_bytes(batch) for batch in self._accepted_batches)
        return history_bytes + cursor_bytes + seq_bytes + self._boundaries_bytes + batch_bytes

    @staticmethod
    def _boundary_bytes(boundary: SessionBoundary) -> int:
        """估算单条边界对象占用的确定性字节数。"""
        return (
            ESTIMATED_TRACKER_BOUNDARY_BASE_BYTES
            + _utf8_len(boundary.kind)
            + _utf8_len(boundary.reason)
        )

    def _record_boundary(self, boundary: SessionBoundary) -> None:
        """按有界上限记录会话或续读边界，超出时淘汰最旧边界并累计计数。"""
        if len(self._boundaries) == self._max_boundaries:
            evicted = self._boundaries.popleft()
            self._boundaries_bytes -= self._boundary_bytes(evicted)
            self._evicted_boundary_count += 1
        self._boundaries.append(boundary)
        self._boundaries_bytes += self._boundary_bytes(boundary)

    def _pop_oldest_history_entry(self) -> bool:
        """弹出最旧一条去重与批次游标记录并同步实际字节计费与淘汰水位线。"""
        if not self._history_key_order:
            return False
        evicted_key = self._history_key_order.popleft()
        self._seen_digests.pop(evicted_key, None)
        self._batch_cursors.pop(evicted_key, None)
        self._history_key_str_bytes -= _utf8_len(evicted_key[0]) + _utf8_len(evicted_key[1])
        self._evicted_history_count += 1
        self._advance_evicted_watermark(evicted_key[2])
        return True

    def _pop_oldest_cursor_entry(self) -> bool:
        """弹出最旧一条非当前游标并同步实际 UTF-8 字节计费。"""
        if len(self._cursor_order) <= 1 or self._cursor_order[0] == self._current_cursor:
            return False
        oldest_cursor = self._cursor_order.popleft()
        self._cursor_ranks.pop(oldest_cursor, None)
        self._cursor_str_bytes -= _utf8_len(oldest_cursor)
        self._evicted_cursor_count += 1
        return True

    def evict_oldest_metadata_entry(self) -> bool:
        """在总字节预算压力下淘汰最旧的非必需元数据，始终保留当前游标与最小水位线。"""
        if self._boundaries:
            evicted = self._boundaries.popleft()
            self._boundaries_bytes -= self._boundary_bytes(evicted)
            self._evicted_boundary_count += 1
            return True
        if self._retransmitted_batch_seqs:
            self._retransmitted_batch_seqs.popleft()
            return True
        if len(self._cursor_order) > 1 and self._pop_oldest_cursor_entry():
            return True
        if len(self._history_key_order) > 1:
            return self._pop_oldest_history_entry()
        return False

    def clear_retained_metadata(self) -> None:
        """关闭订阅时清理跟踪器保留的内部映射与队列，释放大对象内存。"""
        self._seen_digests.clear()
        self._batch_cursors.clear()
        self._history_key_order.clear()
        self._history_key_str_bytes = 0
        self._cursor_ranks.clear()
        self._cursor_order.clear()
        self._cursor_str_bytes = 0
        self._accepted_batches.clear()
        self._accepted_batch_seqs.clear()
        self._retransmitted_batch_seqs.clear()
        self._boundaries.clear()
        self._boundaries_bytes = 0

    def _advance_evicted_watermark(self, seq: int) -> None:
        """推进已淘汰历史批次序号水位线。"""
        if self._evicted_seq_watermark is None or seq > self._evicted_seq_watermark:
            self._evicted_seq_watermark = seq

    def tighten_metadata_limits(
        self,
        *,
        max_history_entries: int | None = None,
        max_boundaries: int | None = None,
    ) -> None:
        """在不放宽既有上限的前提下收紧历史去重、游标链与边界元数据预算。"""
        if max_history_entries is not None and max_history_entries < self._max_history_entries:
            if isinstance(max_history_entries, bool) or max_history_entries <= 0:
                raise ValueError(f"max_history_entries 必须为正整数：{max_history_entries}")
            self._max_history_entries = max_history_entries
            self._accepted_batch_seqs = deque(
                self._accepted_batch_seqs, maxlen=max_history_entries
            )
            self._retransmitted_batch_seqs = deque(
                self._retransmitted_batch_seqs, maxlen=max_history_entries
            )
            if self._max_retained_batches > max_history_entries:
                self._max_retained_batches = max_history_entries
                self._accepted_batches = deque(
                    self._accepted_batches, maxlen=max_history_entries
                )
        if max_boundaries is not None and max_boundaries < self._max_boundaries:
            if isinstance(max_boundaries, bool) or max_boundaries <= 0:
                raise ValueError(f"max_boundaries 必须为正整数：{max_boundaries}")
            overflow = max(0, len(self._boundaries) - max_boundaries)
            self._evicted_boundary_count += overflow
            self._max_boundaries = max_boundaries
            self._boundaries = deque(self._boundaries, maxlen=max_boundaries)
            self._boundaries_bytes = sum(self._boundary_bytes(b) for b in self._boundaries)
        self._trim_history_metadata()

    def _trim_history_metadata(self) -> None:
        """淘汰超出上限的去重摘要与旧游标，保证长时间持续拉取元数据有界。"""
        while len(self._history_key_order) > self._max_history_entries:
            self._pop_oldest_history_entry()

        max_cursors = self._max_history_entries + 1
        while len(self._cursor_order) > max_cursors:
            if not self._pop_oldest_cursor_entry():
                break

    def _reject(
        self,
        error_code: str,
        reason: str,
        *,
        outcome_kind: BridgeOutcomeKind = "invalid_response",
        page: BridgePullPage | None = None,
    ) -> BridgeContinuationOutcome:
        """构造不改变当前状态、游标与边界的原子拒绝结果。"""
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
        """处理 Bridge 失败响应：先校验错误体与订阅身份归属，异常时绝不污染状态与边界。"""
        context = {
            "session_id": self._subscription.session.session_id,
            "subscription_id": self._subscription.subscription_id,
            "cursor": self._current_cursor,
        }
        outcome = classify_bridge_error(envelope, method="lab.pull", context=context)
        if outcome.outcome_kind == "invalid_response":
            return outcome

        err_obj = envelope.get("error")
        details = err_obj.get("details") if isinstance(err_obj, Mapping) else None
        if isinstance(details, Mapping):
            err_sub = details.get("subscription_id")
            if err_sub is not None and err_sub != self._subscription.subscription_id:
                return self._reject(
                    "SUBSCRIPTION_MISMATCH",
                    f"错误响应归属订阅 {err_sub} 与当前订阅不匹配，已忽略且不改变状态。",
                )
            err_sess = details.get("session_id")
            if err_sess is not None and err_sess != self._subscription.session.session_id:
                return self._reject(
                    "SESSION_IDENTITY_MISMATCH",
                    f"错误响应归属会话 {err_sess} 与当前订阅会话不匹配，已忽略且不改变状态。",
                )

        if outcome.boundary is not None:
            self._record_boundary(outcome.boundary)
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
            self._record_boundary(boundary)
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
            self._record_boundary(boundary)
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

    def _lookup_digest(
        self,
        key: tuple[str, str, int],
        staged_digests: Mapping[tuple[str, str, int], str],
    ) -> str | None:
        """在页内暂存增量与历史去重表中查找批次摘要。"""
        if key in staged_digests:
            return staged_digests[key]
        return self._seen_digests.get(key)

    def _lookup_rank(self, cursor: str, staged_ranks: Mapping[str, int]) -> int | None:
        """在页内暂存增量与历史游标链中查找游标序位。"""
        if cursor in staged_ranks:
            return staged_ranks[cursor]
        return self._cursor_ranks.get(cursor)

    def _lookup_batch_cursor(
        self,
        key: tuple[str, str, int],
        staged_batch_cursors: Mapping[tuple[str, str, int], str],
    ) -> str | None:
        """在页内暂存增量与历史记录中查找批次原签发游标。"""
        if key in staged_batch_cursors:
            return staged_batch_cursors[key]
        return self._batch_cursors.get(key)

    def _stage_retransmit_batch(
        self,
        *,
        batch: Batch,
        key: tuple[str, str, int],
        digest: str,
        existing_digest: str,
        page: BridgePullPage,
        staged_ranks: Mapping[str, int],
        staged_batch_cursors: Mapping[tuple[str, str, int], str],
        req_rank: int,
        prev_rank: int,
    ) -> int | BridgeContinuationOutcome:
        """校验单条重传批次的载荷摘要、原签发游标及页内游标单调性。"""
        if existing_digest != digest:
            return self._reject(
                "BATCH_PAYLOAD_CONFLICT",
                f"重复批次序号 batch_seq={batch.batch_seq} 载荷与既有记录冲突，已拒绝提交。",
                outcome_kind="conflict",
                page=page,
            )
        batch_cursor = batch.cursor or ""
        if self._lookup_batch_cursor(key, staged_batch_cursors) != batch_cursor:
            return self._reject(
                "INVALID_BATCH_CURSOR",
                f"重传批次 batch_seq={batch.batch_seq} 的游标 {batch_cursor} 与原签发游标不一致。",
                page=page,
            )
        rank = self._lookup_rank(batch_cursor, staged_ranks)
        if rank is None or rank <= req_rank or rank < prev_rank:
            return self._reject(
                "INVALID_BATCH_CURSOR",
                f"重传批次 batch_seq={batch.batch_seq} 的游标顺序倒退或早于请求游标。",
                page=page,
            )
        return rank

    def _stage_new_batch(
        self,
        *,
        batch: Batch,
        page: BridgePullPage,
        staged_ranks: Mapping[str, int],
        staged_highest: int | None,
        reached_current: bool,
    ) -> BridgeContinuationOutcome | None:
        """校验单条新批次的桥接状态、序号连续性与游标唯一性。"""
        if not reached_current:
            return self._reject(
                "INVALID_CURSOR_TRANSITION",
                f"旧游标 {page.requested_cursor} 未桥接当前游标 {self._current_cursor}。",
                page=page,
            )
        if (
            self._evicted_seq_watermark is not None
            and batch.batch_seq <= self._evicted_seq_watermark
        ):
            return self._reject(
                "BATCH_SEQ_EVICTED",
                f"批次序号 batch_seq={batch.batch_seq} 低于已淘汰历史水位线 "
                f"{self._evicted_seq_watermark}，无法判定重传或冲突，已 fail-closed 拒绝。",
                page=page,
            )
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
        batch_cursor = batch.cursor or ""
        if self._lookup_rank(batch_cursor, staged_ranks) is not None:
            return self._reject(
                "INVALID_BATCH_CURSOR",
                f"新批次 batch_seq={batch.batch_seq} 复用了历史游标 {batch_cursor}。",
                page=page,
            )
        return None

    def _stage_one_batch(
        self,
        batch: Batch,
        page: BridgePullPage,
        state: dict[str, Any],
    ) -> BridgeContinuationOutcome | None:
        """原子暂存单条批次（区分重传与新批），仅增量记录本页变更。"""
        sub_id = batch.subscription_id or self._subscription.subscription_id
        batch_cursor = batch.cursor or ""
        key = (batch.session_id, sub_id, batch.batch_seq)
        digest = batch_payload_signature(batch, self._subscription.channels)
        existing = self._lookup_digest(key, state["new_digests"])
        if existing is not None:
            result = self._stage_retransmit_batch(
                batch=batch,
                key=key,
                digest=digest,
                existing_digest=existing,
                page=page,
                staged_ranks=state["new_ranks"],
                staged_batch_cursors=state["new_batch_cursors"],
                req_rank=state["req_rank"],
                prev_rank=state["prev_rank"],
            )
            if isinstance(result, BridgeContinuationOutcome):
                return result
            state["prev_rank"] = result
            state["reached_current"] = state["reached_current"] or (
                batch_cursor == self._current_cursor
            )
            state["retransmits"].append(batch.batch_seq)
            return None

        new_err = self._stage_new_batch(
            batch=batch,
            page=page,
            staged_ranks=state["new_ranks"],
            staged_highest=state["highest"],
            reached_current=state["reached_current"],
        )
        if new_err is not None:
            return new_err
        new_rank = state["next_rank"]
        state["next_rank"] = new_rank + 1
        state["new_ranks"][batch_cursor] = new_rank
        state["new_batch_cursors"][key] = batch_cursor
        state["highest"] = batch.batch_seq
        state["new_digests"][key] = digest
        state["prev_rank"] = new_rank
        state["reached_current"] = True
        state["new_items"].append((key, digest, batch))
        return None

    def _validate_page_batches(
        self, page: BridgePullPage
    ) -> _StagedCommit | BridgeContinuationOutcome:
        """先原子校验整页批次的序号连续性、逐批游标链、重传幂等与页尾 next_cursor。"""
        if not page.batches:
            if page.next_cursor != page.requested_cursor:
                return self._reject(
                    "INVALID_CURSOR_TRANSITION", "空批次响应不得漂移游标。", page=page
                )
            return ([], [], {}, {}, self._highest_accepted_seq, self._next_rank)

        if page.batches[-1].cursor != page.next_cursor:
            return self._reject(
                "INVALID_BATCH_CURSOR",
                f"末批游标 {page.batches[-1].cursor} 与 next_cursor={page.next_cursor} 不一致。",
                page=page,
            )

        req_rank = self._cursor_ranks[page.requested_cursor]
        state: dict[str, Any] = {
            "new_digests": {},
            "new_ranks": {},
            "new_batch_cursors": {},
            "highest": self._highest_accepted_seq,
            "next_rank": self._next_rank,
            "req_rank": req_rank,
            "prev_rank": req_rank,
            "reached_current": page.requested_cursor == self._current_cursor,
            "new_items": [],
            "retransmits": [],
        }
        for batch in page.batches:
            err = self._stage_one_batch(batch, page, state)
            if err is not None:
                return err

        return (
            state["new_items"],
            state["retransmits"],
            state["new_ranks"],
            state["new_batch_cursors"],
            state["highest"],
            state["next_rank"],
        )

    def _commit_staged_page(
        self,
        page: BridgePullPage,
        staged: _StagedCommit,
    ) -> tuple[tuple[Batch, ...], tuple[int, ...]]:
        """提交通过原子校验的整页增量并按上限裁剪历史元数据。"""
        (
            new_items,
            retransmits,
            staged_new_ranks,
            staged_new_batch_cursors,
            staged_highest,
            staged_next_rank,
        ) = staged
        accepted_batches: list[Batch] = []
        for key, digest, batch in new_items:
            self._seen_digests[key] = digest
            self._history_key_order.append(key)
            self._history_key_str_bytes += _utf8_len(key[0]) + _utf8_len(key[1])
            if self._max_retained_batches > 0:
                self._accepted_batches.append(batch)
            self._accepted_batch_seqs.append(batch.batch_seq)
            self._total_accepted_batches += 1
            accepted_batches.append(batch)
        self._retransmit_count += len(retransmits)
        self._retransmitted_batch_seqs.extend(retransmits)
        for cursor_str, rank in staged_new_ranks.items():
            self._cursor_ranks[cursor_str] = rank
            self._cursor_order.append(cursor_str)
            self._cursor_str_bytes += _utf8_len(cursor_str)
        self._batch_cursors.update(staged_new_batch_cursors)
        self._highest_accepted_seq = staged_highest
        self._next_rank = staged_next_rank
        # 仅当本页包含新批次时推进当前游标；纯重传严禁把 current_cursor 向后倒退。
        if new_items:
            self._current_cursor = page.next_cursor
        self._trim_history_metadata()
        return (tuple(accepted_batches), tuple(retransmits))

    def consume_pull_envelope(
        self,
        envelope: Mapping[str, object],
        *,
        pre_commit_check: Callable[[tuple[Batch, ...]], None] | None = None,
    ) -> tuple[BridgeContinuationOutcome, tuple[Batch, ...]]:
        """消费一次 lab.pull 响应，支持提交前原子校验并返回归一化结果与新接受批次。"""
        if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
            return (self._apply_error(envelope), ())

        if self._state != "active":
            need_reconfirm = self._state == "reconfirm_required"
            outcome = BridgeContinuationOutcome(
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
            return (outcome, ())

        try:
            page = parse_bridge_pull_response(envelope, self._subscription.channels)
        except ContractValidationError as exc:
            return (self._reject(exc.error_code, str(exc)), ())
        except ValueError as exc:
            return (self._reject("INVALID_PULL_RESPONSE", str(exc)), ())

        mismatch = self._check_page_identity(page)
        if mismatch is not None:
            return (mismatch, ())

        if page.poll_status == "timeout":
            timeout_outcome = BridgeContinuationOutcome(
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
            return (timeout_outcome, ())

        validated = self._validate_page_batches(page)
        if isinstance(validated, BridgeContinuationOutcome):
            return (validated, ())

        if pre_commit_check is not None:
            candidate_batches = tuple(item[2] for item in validated[0])
            try:
                pre_commit_check(candidate_batches)
            except CacheBudgetExceededError as exc:
                return (
                    self._reject(
                        "CACHE_BUDGET_EXCEEDED",
                        str(exc),
                        outcome_kind="capacity_exceeded",
                        page=page,
                    ),
                    (),
                )
            except ValueError as exc:
                return (
                    self._reject(
                        "STREAM_COMMIT_CONFLICT",
                        str(exc),
                        outcome_kind="conflict",
                        page=page,
                    ),
                    (),
                )

        accepted_batches, retransmits = self._commit_staged_page(page, validated)
        accepted_seqs = tuple(batch.batch_seq for batch in accepted_batches)

        if page.poll_status == "session_ended":
            self._state = "ended"
            ended_outcome = BridgeContinuationOutcome(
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
                accepted_batch_seqs=accepted_seqs,
                retransmitted_batch_seqs=retransmits,
                reason="上游观测会话已正常结束（如有尾批已先原子提交）。",
            )
            return (ended_outcome, accepted_batches)

        batches_outcome = BridgeContinuationOutcome(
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
            accepted_batch_seqs=accepted_seqs,
            retransmitted_batch_seqs=retransmits,
            retry_same_cursor_safe=False,
            reason="已接收并幂等校验本轮增量批次。",
        )
        return (batches_outcome, accepted_batches)

    def apply_pull_envelope(self, envelope: Mapping[str, object]) -> BridgeContinuationOutcome:
        """消费一次 lab.pull 响应（成功或失败），执行游标链、时钟绑定与幂等去重校验。"""
        outcome, _batches = self.consume_pull_envelope(envelope)
        return outcome

    def _validate_recovery_batch(
        self,
        batch: Batch,
        *,
        expected_highest: int | None,
        allow_gap: bool,
        staged_digests: Mapping[tuple[str, str, int], str],
        staged_cursors: Mapping[str, int],
    ) -> tuple[tuple[str, str, int], str, str] | None:
        """校验单条补读或跳缺口恢复批次的身份、序号连续性与幂等摘要，重传返回 None。"""
        sub = self._subscription
        if batch.session_id != sub.session.session_id:
            raise ValueError("恢复批次会话标识与当前订阅不匹配，禁止跨会话静默拼接")
        if batch.subscription_id not in (None, sub.subscription_id):
            raise ValueError("恢复批次订阅标识与当前订阅不匹配")
        if batch.clock_source not in (None, sub.session.clock_source):
            raise ValueError("恢复批次时钟来源与当前订阅不一致")
        if batch.time_unit not in (None, sub.session.time_unit):
            raise ValueError("恢复批次时间单位与当前订阅不一致")

        batch_cursor = batch.cursor or f"recovered:{sub.subscription_id}:seq{batch.batch_seq}"
        key = (batch.session_id, sub.subscription_id, batch.batch_seq)
        digest = batch_payload_signature(batch, sub.channels)
        existing = self._lookup_digest(key, staged_digests)
        if existing is not None:
            if existing != digest:
                raise ValueError(f"恢复批次 batch_seq={batch.batch_seq} 与既有批次载荷冲突")
            return None

        if (
            self._evicted_seq_watermark is not None
            and batch.batch_seq <= self._evicted_seq_watermark
        ):
            raise ValueError(
                f"恢复批次 batch_seq={batch.batch_seq} 低于已淘汰水位线 "
                f"{self._evicted_seq_watermark}"
            )
        if expected_highest is not None and batch.batch_seq <= expected_highest:
            raise ValueError(
                f"恢复批次序号 {batch.batch_seq} 倒退于已接收最大序号 {expected_highest}"
            )
        is_seq_gap = (
            not allow_gap
            and expected_highest is not None
            and batch.batch_seq != expected_highest + 1
        )
        if is_seq_gap:
            raise ValueError(
                f"补读批次序号 {batch.batch_seq} 未连续衔接预期序号 {expected_highest + 1}"
            )
        if self._lookup_rank(batch_cursor, staged_cursors) is not None:
            raise ValueError(f"恢复批次 batch_seq={batch.batch_seq} 复用了历史游标 {batch_cursor}")
        return (key, digest, batch_cursor)

    def _mark_gap_head_batch(
        self, batch: Batch, batch_cursor: str, gap_boundary: SessionBoundary | None
    ) -> tuple[Batch, str]:
        """为同会话显式跳缺口后的首条批次补齐 discontinuous 标记与摘要。"""
        if batch.discontinuous:
            return (batch, batch_payload_signature(batch, self._subscription.channels))
        reason = gap_boundary.reason if gap_boundary is not None else "latest_gap_skipped"
        marked = Batch(
            batch_seq=batch.batch_seq,
            session_id=batch.session_id,
            samples=batch.samples,
            received_at=batch.received_at,
            discontinuous=True,
            boundary_reason=batch.boundary_reason or reason,
            subscription_id=batch.subscription_id or self._subscription.subscription_id,
            cursor=batch_cursor,
            clock_source=batch.clock_source or self._subscription.session.clock_source,
            time_unit=batch.time_unit or self._subscription.session.time_unit,
        )
        return (marked, batch_payload_signature(marked, self._subscription.channels))

    def commit_recovered_batches(
        self,
        batches: Sequence[Batch],
        *,
        allow_gap: bool = False,
        gap_boundary: SessionBoundary | None = None,
        pre_commit_check: Callable[[tuple[Batch, ...]], None] | None = None,
    ) -> tuple[Batch, ...]:
        """在显式策略（Complete 补读或同会话 Latest 跳缺口）下原子提交恢复批次并推进游标链。"""
        if self._state not in ("active", "resubscribe_required"):
            raise ValueError(
                f"当前续读状态为 {self._state}，会话或历史已失效，必须经人工确认后开启新分段"
            )
        if allow_gap and gap_boundary is None:
            raise ValueError("显式跳缺口提交必须附带 gap_boundary 断点记录")
        if not batches:
            return ()

        staged_items: list[tuple[tuple[str, str, int], str, Batch, str]] = []
        staged_digests: dict[tuple[str, str, int], str] = {}
        staged_ranks: dict[str, int] = {}
        highest = self._highest_accepted_seq
        next_rank = self._next_rank

        for idx, batch in enumerate(batches):
            is_gap_head = allow_gap and idx == 0
            checked = self._validate_recovery_batch(
                batch,
                expected_highest=highest,
                allow_gap=is_gap_head,
                staged_digests=staged_digests,
                staged_cursors=staged_ranks,
            )
            if checked is None:
                continue
            key, digest, batch_cursor = checked
            effective = batch
            if is_gap_head:
                effective, digest = self._mark_gap_head_batch(batch, batch_cursor, gap_boundary)
            staged_digests[key] = digest
            staged_ranks[batch_cursor] = next_rank
            next_rank += 1
            highest = effective.batch_seq
            staged_items.append((key, digest, effective, batch_cursor))

        candidate_batches = tuple(item[2] for item in staged_items)
        if pre_commit_check is not None and candidate_batches:
            pre_commit_check(candidate_batches)

        if gap_boundary is not None:
            self._record_boundary(gap_boundary)
        for key, digest, effective, batch_cursor in staged_items:
            self._seen_digests[key] = digest
            self._history_key_order.append(key)
            self._history_key_str_bytes += _utf8_len(key[0]) + _utf8_len(key[1])
            if self._max_retained_batches > 0:
                self._accepted_batches.append(effective)
            self._accepted_batch_seqs.append(effective.batch_seq)
            self._total_accepted_batches += 1
            self._cursor_ranks[batch_cursor] = staged_ranks[batch_cursor]
            self._cursor_order.append(batch_cursor)
            self._cursor_str_bytes += _utf8_len(batch_cursor)
            self._batch_cursors[key] = batch_cursor

        if staged_items:
            self._highest_accepted_seq = highest
            self._next_rank = next_rank
            self._current_cursor = staged_items[-1][3]
            self._state = "active"
            self._trim_history_metadata()
        return candidate_batches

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
        return _invalid_capability(
            f"Bridge capabilities 返回非 JSON 响应（HTTP {response.status_code}）。",
            error_code="BRIDGE_RESPONSE_INVALID",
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


def _assert_capability_case_expected(
    case_id: str, cap: BridgeRealtimeCapability, exp: Mapping[str, object]
) -> None:
    """逐字段核对能力样例的预期值，与 Node 校验器保持完全一致。"""
    if cap.realtime_supported != exp.get("realtime_supported"):
        raise ValueError(f"能力样例 {case_id} 的 realtime_supported 与预期不一致")
    if cap.outcome_kind != exp.get("outcome_kind"):
        raise ValueError(f"能力样例 {case_id} 的 outcome_kind 与预期不一致")
    if cap.can_masquerade_via_csv is not False or cap.offline_recording_allowed is not True:
        raise ValueError(f"能力样例 {case_id} 违反旧版禁伪装或离线回放允许红线")
    if "error_code" in exp and cap.error_code != exp["error_code"]:
        raise ValueError(f"能力样例 {case_id} 的 error_code 与预期不一致")
    if "missing_realtime_methods" in exp and list(cap.missing_realtime_methods) != exp[
        "missing_realtime_methods"
    ]:
        raise ValueError(f"能力样例 {case_id} 的 missing_realtime_methods 与预期不一致")
    if "legacy_snapshot_methods" in exp and list(cap.legacy_snapshot_methods) != exp[
        "legacy_snapshot_methods"
    ]:
        raise ValueError(f"能力样例 {case_id} 的 legacy_snapshot_methods 与预期不一致")


def _validate_error_case_entry(
    entry: Mapping[str, object],
    rt_sub: BridgeSubscription,
    steps_by_id: Mapping[str, Mapping[str, object]],
    all_step_ids: Sequence[str],
) -> None:
    """逐字段校验共享错误或旧版能力样例，确保 Python 与 Node 断言完全一致。"""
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
        _assert_capability_case_expected(case_id, evaluate_bridge_capabilities(resp), exp)
        return

    tracker = _build_replayed_tracker(rt_sub, steps_by_id, all_step_ids)
    before_cursor = tracker.current_cursor
    outcome = tracker.apply_pull_envelope(resp)
    if outcome.ok != exp["ok"] or outcome.outcome_kind != exp["outcome_kind"]:
        raise ValueError(f"错误样例 {case_id} 的 ok/outcome_kind 与预期不一致：{outcome}")
    if outcome.error_code != exp.get("error_code"):
        raise ValueError(f"错误样例 {case_id} 的 error_code 与预期不一致：{outcome.error_code}")
    if outcome.missing_sample_count != exp.get("missing_sample_count"):
        raise ValueError(f"错误样例 {case_id} 的 missing_sample_count 与预期不一致")
    if outcome.retry_same_cursor_safe != exp["retry_same_cursor_safe"]:
        raise ValueError(f"错误样例 {case_id} 的 retry_same_cursor_safe 与预期不一致")
    if outcome.requires_resubscribe != exp["requires_resubscribe"]:
        raise ValueError(f"错误样例 {case_id} 的 requires_resubscribe 与预期不一致")
    if outcome.requires_user_reconfirm != exp["requires_user_reconfirm"]:
        raise ValueError(f"错误样例 {case_id} 的 requires_user_reconfirm 与预期不一致")
    if outcome.can_masquerade_via_csv is not False:
        raise ValueError(f"错误样例 {case_id} 不得允许 CSV 伪装实时订阅")
    if "offline_recording_allowed" in exp and (
        outcome.offline_recording_allowed != exp["offline_recording_allowed"]
    ):
        raise ValueError(f"错误样例 {case_id} 的 offline_recording_allowed 与预期不一致")
    expected_boundary = exp.get("boundary_kind")
    actual_boundary = None if outcome.boundary is None else outcome.boundary.kind
    if expected_boundary is not None and actual_boundary != expected_boundary:
        raise ValueError(f"错误样例 {case_id} 的边界类型与预期不一致")
    if exp.get("cursor_unchanged") and tracker.current_cursor != before_cursor:
        raise ValueError(f"错误样例 {case_id} 不得改变游标")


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
    if "boundary_count" in exp and len(tracker.boundaries) != exp["boundary_count"]:
        raise ValueError(f"负例 {case_id} 的 boundary_count 与预期不一致")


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
