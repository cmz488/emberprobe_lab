"""领域数据对象、录制样例读取与数据源协议。"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

SUPPORTED_RECORDING_SCHEMA_VERSION = 1

SampleValue = int | float | bool

FLOAT_VALUE_TYPES = frozenset({"float", "float32", "float64", "f32", "f64"})
INTEGER_VALUE_TYPES = frozenset(
    {
        "int",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "i8",
        "i16",
        "i32",
        "i64",
        "u8",
        "u16",
        "u32",
        "u64",
    }
)
BOOL_VALUE_TYPES = frozenset({"bool"})

QualityFlag = Literal[
    "valid",
    "missing",
    "discontinuous",
    "stale",
    "insufficient",
    "invalid",
]


def _validate_finite_number(value: object, label: str) -> float:
    """校验非布尔有限数值并返回浮点数，溢出时抛出 ValueError。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label}必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label}超出有限浮点范围") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{label}必须为有限数值：{value}")
    return numeric


def _validate_sample_value(value: object) -> SampleValue | None:
    """校验并保留原始样本值类型（bool、int 或有限 float）。"""
    if value is None:
        return None
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"样本浮点值必须为有限数值：{value}")
        return value
    raise ValueError(f"样本数值必须为 int、float、bool 或 None：{value}")


@dataclass(frozen=True)
class SessionBoundary:
    """记录采样断点、会话切换或观测边界事件，区分设备时间与宿主接收时间。"""

    kind: str
    timestamp: float | None = None
    reason: str = ""
    batch_seq: int | None = None
    received_at: float | None = None

    def __post_init__(self) -> None:
        """校验边界设备时间戳、宿主接收时间与批次序号类型。"""
        if self.timestamp is not None:
            ts = _validate_finite_number(self.timestamp, "边界时间戳")
            object.__setattr__(self, "timestamp", ts)
        if self.received_at is not None:
            recv = _validate_finite_number(self.received_at, "边界宿主接收时间")
            object.__setattr__(self, "received_at", recv)
        if self.batch_seq is not None and (
            isinstance(self.batch_seq, bool) or not isinstance(self.batch_seq, int)
        ):
            raise ValueError(f"边界批次序号必须为整数或 None：{self.batch_seq}")

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "kind": self.kind,
            "timestamp": self.timestamp,
            "received_at": self.received_at,
            "reason": self.reason,
            "batch_seq": self.batch_seq,
        }


@dataclass(frozen=True)
class Session:
    """描述一次数据观测的来源、时钟与身份边界。"""

    session_id: str
    source_id: str
    source_kind: str
    version: str
    clock_source: str
    time_unit: str
    status: str
    firmware: str | None = None
    boundaries: tuple[SessionBoundary, ...] = ()

    def __post_init__(self) -> None:
        """将边界序列规整为不可变元组。"""
        object.__setattr__(self, "boundaries", tuple(self.boundaries))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "session_id": self.session_id,
            "source_id": self.source_id,
            "source_kind": self.source_kind,
            "version": self.version,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "status": self.status,
            "firmware": self.firmware,
            "boundaries": [item.to_dict() for item in self.boundaries],
        }


@dataclass(frozen=True)
class Channel:
    """由稳定标识引用的观测量定义，附带显示名、类型、单位与可选期望采样间隔。"""

    channel_id: str
    name: str
    variable: str
    value_type: str
    unit: str | None = None
    quantity: str | None = None
    observed_since: float | None = None
    expected_interval: float | None = None

    def __post_init__(self) -> None:
        """校验观测起点与期望采样间隔。"""
        if self.observed_since is not None:
            obs = _validate_finite_number(self.observed_since, "通道 observed_since")
            object.__setattr__(self, "observed_since", obs)
        if self.expected_interval is not None:
            interval = _validate_finite_number(self.expected_interval, "通道 expected_interval")
            if interval <= 0.0:
                raise ValueError(f"通道 expected_interval 必须为正数：{interval}")
            object.__setattr__(self, "expected_interval", interval)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "channel_id": self.channel_id,
            "name": self.name,
            "variable": self.variable,
            "value_type": self.value_type,
            "unit": self.unit,
            "quantity": self.quantity,
            "observed_since": self.observed_since,
            "expected_interval": self.expected_interval,
        }


@dataclass(frozen=True)
class Sample:
    """单条通道采样记录，保留原始值类型并区分设备采样、探针读取与宿主接收时间。"""

    channel_id: str
    timestamp: float
    value: SampleValue | None
    valid: bool = True
    missing: bool = False
    host_received_at: float | None = None
    probe_read_at: float | None = None

    def __post_init__(self) -> None:
        """校验时间戳、原始值类型及有效性组合约束。"""
        ts = _validate_finite_number(self.timestamp, "样本时间戳")
        val = _validate_sample_value(self.value)
        host_ts = (
            None
            if self.host_received_at is None
            else _validate_finite_number(self.host_received_at, "宿主接收时间")
        )
        probe_ts = (
            None
            if self.probe_read_at is None
            else _validate_finite_number(self.probe_read_at, "探针读取时间")
        )
        if not isinstance(self.valid, bool) or not isinstance(self.missing, bool):
            raise ValueError("样本 valid 与 missing 必须为布尔值")
        if self.missing and self.valid:
            raise ValueError("缺失样本（missing=True）不能同时标记为 valid=True")
        if self.valid and val is None:
            raise ValueError("有效样本（valid=True）必须携带非空值")

        object.__setattr__(self, "timestamp", ts)
        object.__setattr__(self, "value", val)
        object.__setattr__(self, "host_received_at", host_ts)
        object.__setattr__(self, "probe_read_at", probe_ts)


@dataclass(frozen=True)
class Batch:
    """一次交付的样本集合，保留序号、会话与订阅归属、游标、时钟来源及断点标记。"""

    batch_seq: int
    session_id: str
    samples: tuple[Sample, ...]
    received_at: float | None = None
    discontinuous: bool = False
    boundary_reason: str | None = None
    subscription_id: str | None = None
    cursor: str | None = None
    clock_source: str | None = None
    time_unit: str | None = None

    def __post_init__(self) -> None:
        """校验批次序号、接收时间与可选契约元数据，并冻结样本元组。"""
        if isinstance(self.batch_seq, bool) or not isinstance(self.batch_seq, int):
            raise ValueError(f"批次序号必须为整数：{self.batch_seq}")
        if self.received_at is not None:
            recv = _validate_finite_number(self.received_at, "批次接收时间")
            object.__setattr__(self, "received_at", recv)
        for field_name in ("subscription_id", "cursor", "clock_source", "time_unit"):
            raw = getattr(self, field_name)
            if raw is None:
                continue
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"批次字段 {field_name} 必须为非空字符串或 None")
            object.__setattr__(self, field_name, raw.strip())
        object.__setattr__(self, "samples", tuple(self.samples))


def _canonical_digest_value(
    value: SampleValue | None,
    value_type: str | None,
) -> tuple[str, str]:
    """按通道 value_type 规范化样本值的摘要编码，消除跨语言 JSON 精确整值浮点等价差异。"""
    if value is None:
        return ("null", "null")
    if isinstance(value, bool):
        return ("bool", "true" if value else "false")
    if value_type in FLOAT_VALUE_TYPES and isinstance(value, float):
        numeric = 0.0 if value == 0.0 else value
        return ("float", repr(numeric))
    if value_type in FLOAT_VALUE_TYPES and isinstance(value, int):
        if abs(value) <= 2**53:
            numeric = float(value)
            return ("float", repr(0.0 if numeric == 0.0 else numeric))
        return ("int", str(value))
    if value_type in INTEGER_VALUE_TYPES and isinstance(value, int):
        return ("int", str(value))
    if (
        value_type in INTEGER_VALUE_TYPES
        and isinstance(value, float)
        and math.isfinite(value)
        and abs(value) <= 2**53
        and value.is_integer()
    ):
        return ("int", str(int(value)))
    return (type(value).__name__, repr(value))


def batch_payload_signature(
    batch: Batch,
    channels: Mapping[str, Channel] | None = None,
) -> str:
    """生成用于幂等重传判定与冲突检查的紧凑 SHA-256 批次内容摘要。"""
    hasher = hashlib.sha256()
    header = json.dumps(
        [
            batch.session_id,
            batch.subscription_id,
            batch.batch_seq,
            batch.discontinuous,
            batch.boundary_reason,
            batch.clock_source,
            batch.time_unit,
            len(batch.samples),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    hasher.update(header.encode("utf-8"))
    for sample in batch.samples:
        channel = None if channels is None else channels.get(sample.channel_id)
        value_type = None if channel is None else channel.value_type
        type_tag, norm_value = _canonical_digest_value(sample.value, value_type)
        ts = 0.0 if sample.timestamp == 0.0 else sample.timestamp
        probe_ts = (
            None
            if sample.probe_read_at is None
            else repr(0.0 if sample.probe_read_at == 0.0 else sample.probe_read_at)
        )
        row = json.dumps(
            [
                sample.channel_id,
                repr(ts),
                type_tag,
                norm_value,
                sample.valid,
                sample.missing,
                probe_ts,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        hasher.update(b"\n")
        hasher.update(row.encode("utf-8"))
    return hasher.hexdigest()


@dataclass(frozen=True)
class RecordedDataset:
    """可复用的离线录制数据集。"""

    dataset_id: str
    source_ref: str
    session: Session
    channels: Mapping[str, Channel]
    batches: tuple[Batch, ...]
    schema_version: int = SUPPORTED_RECORDING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        """冻结通道映射与批次序列。"""
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))
        object.__setattr__(self, "batches", tuple(self.batches))


class Source(Protocol):
    """统一数据源接缝，供录制回放与后续实时订阅源共用。"""

    @property
    def dataset_id(self) -> str | None:
        """返回稳定的数据集标识，实时流无数据集时可为 None。"""

    @property
    def source_ref(self) -> str:
        """返回数据源的可追溯引用标识。"""

    @property
    def session(self) -> Session:
        """返回当前数据源所属观测会话。"""

    @property
    def channels(self) -> Mapping[str, Channel]:
        """返回数据源声明的只读通道定义表。"""

    def read_batches(self) -> tuple[Batch, ...]:
        """按交付顺序返回可用数据批次。"""


class RecordingSource:
    """基于离线录制数据集的数据源适配器。"""

    def __init__(self, dataset: RecordedDataset) -> None:
        self._dataset = dataset

    @property
    def dataset(self) -> RecordedDataset:
        """返回底层录制数据集对象。"""
        return self._dataset

    @property
    def dataset_id(self) -> str:
        """返回录制数据集稳定标识。"""
        return self._dataset.dataset_id

    @property
    def source_ref(self) -> str:
        """返回录制数据源引用路径或标识。"""
        return self._dataset.source_ref

    @property
    def session(self) -> Session:
        """返回录制数据的观测会话信息。"""
        return self._dataset.session

    @property
    def channels(self) -> Mapping[str, Channel]:
        """返回录制数据的通道定义。"""
        return self._dataset.channels

    def read_batches(self) -> tuple[Batch, ...]:
        """按录制顺序返回全部批次。"""
        return self._dataset.batches


def sample_recording_path() -> Path:
    """返回内置可复用录制样例文件的绝对路径。"""
    resource = resources.files("emberlab.samples").joinpath("recorded_temperature_run.json")
    return Path(str(resource)).resolve()


def sample_mechanical_decay_recording_path() -> Path:
    """返回内置机械教学台自由衰减仿真录制样例文件的绝对路径（不替代真实硬件台架实测）。"""
    resource = resources.files("emberlab.samples").joinpath("recorded_mechanical_free_decay.json")
    return Path(str(resource)).resolve()


def sample_thermal_step_fit_recording_path() -> Path:
    """返回内置一阶热过程拟合仿真录制样例文件的绝对路径（不替代真实硬件台架实测）。"""
    resource = resources.files("emberlab.samples").joinpath("recorded_thermal_step_fit.json")
    return Path(str(resource)).resolve()


def sample_thermal_step_holdout_recording_path() -> Path:
    """返回内置一阶热过程独立留出仿真录制样例文件的绝对路径（不替代真实硬件台架实测）。"""
    resource = resources.files("emberlab.samples").joinpath("recorded_thermal_step_holdout.json")
    return Path(str(resource)).resolve()


def _require_non_empty_str(mapping: Mapping[str, object], key: str, context: str) -> str:
    """校验并返回字典中的非空字符串字段。"""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context} 缺少非空字符串字段：{key}")
    return value.strip()


def _optional_str(mapping: Mapping[str, object], key: str, context: str) -> str | None:
    """读取可选字符串字段，空白字符串视为未知 None。"""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{context} 的 {key} 必须为字符串或 null")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _require_int(mapping: Mapping[str, object], key: str, context: str) -> int:
    """校验并返回非布尔整数。"""
    value = mapping.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{context} 的 {key} 必须为整数")
    return value


def _require_bool(
    mapping: Mapping[str, object],
    key: str,
    context: str,
    *,
    default: bool | None = None,
) -> bool:
    """校验并返回布尔字段。"""
    if key not in mapping and default is not None:
        return default
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{context} 的 {key} 必须为布尔值")
    return value


def _optional_float(mapping: Mapping[str, object], key: str, context: str) -> float | None:
    """校验并返回可选有限浮点数。"""
    value = mapping.get(key)
    if value is None:
        return None
    return _validate_finite_number(value, f"{context} 的 {key}")


def _parse_sample_value(mapping: Mapping[str, object], ctx: str) -> SampleValue | None:
    """解析单条样本原始值，保留 bool、int 与有限 float 类型。"""
    value = mapping.get("value")
    if value is None:
        return None
    try:
        return _validate_sample_value(value)
    except ValueError as exc:
        raise ValueError(f"{ctx} 的 value 非法：{exc}") from exc


def _parse_boundaries(raw: object) -> tuple[SessionBoundary, ...]:
    """解析会话边界事件列表。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("session.boundaries 必须为数组")
    items: list[SessionBoundary] = []
    for idx, entry in enumerate(raw):
        ctx = f"session.boundaries[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx} 必须为对象")
        seq = entry.get("batch_seq")
        if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool)):
            raise ValueError(f"{ctx}.batch_seq 必须为整数或 null")
        items.append(
            SessionBoundary(
                kind=_require_non_empty_str(entry, "kind", ctx),
                timestamp=_optional_float(entry, "timestamp", ctx),
                reason=_optional_str(entry, "reason", ctx) or "",
                batch_seq=seq,
                received_at=_optional_float(entry, "received_at", ctx),
            )
        )
    return tuple(items)


def _parse_session(raw: object) -> Session:
    """解析并校验录制数据的 session 字段。"""
    if not isinstance(raw, dict):
        raise ValueError("录制数据缺少对象字段：session")
    return Session(
        session_id=_require_non_empty_str(raw, "session_id", "session"),
        source_id=_require_non_empty_str(raw, "source_id", "session"),
        source_kind=_require_non_empty_str(raw, "source_kind", "session"),
        version=_require_non_empty_str(raw, "version", "session"),
        clock_source=_require_non_empty_str(raw, "clock_source", "session"),
        time_unit=_require_non_empty_str(raw, "time_unit", "session"),
        status=_require_non_empty_str(raw, "status", "session"),
        firmware=_optional_str(raw, "firmware", "session"),
        boundaries=_parse_boundaries(raw.get("boundaries")),
    )


def _parse_channels(raw: object) -> dict[str, Channel]:
    """解析并校验通道定义表，确保通道标识唯一。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError("录制数据必须包含非空数组字段：channels")
    channels: dict[str, Channel] = {}
    for idx, entry in enumerate(raw):
        ctx = f"channels[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx} 必须为对象")
        channel_id = _require_non_empty_str(entry, "channel_id", ctx)
        if channel_id in channels:
            raise ValueError(f"通道标识重复：{channel_id}")
        channels[channel_id] = Channel(
            channel_id=channel_id,
            name=_require_non_empty_str(entry, "name", ctx),
            variable=_require_non_empty_str(entry, "variable", ctx),
            value_type=_require_non_empty_str(entry, "value_type", ctx),
            unit=_optional_str(entry, "unit", ctx),
            quantity=_optional_str(entry, "quantity", ctx),
            observed_since=_optional_float(entry, "observed_since", ctx),
            expected_interval=_optional_float(entry, "expected_interval", ctx),
        )
    return channels


def _parse_sample(raw: object, ctx: str, channels: Mapping[str, Channel]) -> Sample:
    """解析并校验单条样本，保留同时间戳多样本且拒绝未声明通道。"""
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx} 必须为对象")
    channel_id = _require_non_empty_str(raw, "channel_id", ctx)
    if channel_id not in channels:
        raise ValueError(f"{ctx} 引用了未声明通道：{channel_id}")
    timestamp = _optional_float(raw, "timestamp", ctx)
    if timestamp is None:
        raise ValueError(f"{ctx} 缺少有效时间戳：timestamp")
    return Sample(
        channel_id=channel_id,
        timestamp=timestamp,
        value=_parse_sample_value(raw, ctx),
        valid=_require_bool(raw, "valid", ctx),
        missing=_require_bool(raw, "missing", ctx),
        host_received_at=_optional_float(raw, "host_received_at", ctx),
        probe_read_at=_optional_float(raw, "probe_read_at", ctx),
    )


def _parse_batches(
    raw: object,
    session_id: str,
    channels: Mapping[str, Channel],
) -> tuple[Batch, ...]:
    """解析原始交付批次日志：拒绝冲突重复序号，保留相同重传供 DataStream 幂等去重。"""
    if not isinstance(raw, list):
        raise ValueError("录制数据缺少数组字段：batches")
    batches: list[Batch] = []
    seen_sigs: dict[tuple[str | None, int], str] = {}
    for idx, entry in enumerate(raw):
        ctx = f"batches[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx} 必须为对象")
        batch_session = _require_non_empty_str(entry, "session_id", ctx)
        if batch_session != session_id:
            raise ValueError(
                f"{ctx} 的会话标识 {batch_session} 与数据集会话 {session_id} 不匹配"
            )
        raw_samples = entry.get("samples")
        if not isinstance(raw_samples, list):
            raise ValueError(f"{ctx} 缺少数组字段：samples")
        samples = tuple(
            _parse_sample(item, f"{ctx}.samples[{s_idx}]", channels)
            for s_idx, item in enumerate(raw_samples)
        )
        batch = Batch(
            batch_seq=_require_int(entry, "batch_seq", ctx),
            session_id=batch_session,
            samples=samples,
            received_at=_optional_float(entry, "received_at", ctx),
            discontinuous=_require_bool(entry, "discontinuous", ctx, default=False),
            boundary_reason=_optional_str(entry, "boundary_reason", ctx),
            subscription_id=_optional_str(entry, "subscription_id", ctx),
            cursor=_optional_str(entry, "cursor", ctx),
            clock_source=_optional_str(entry, "clock_source", ctx),
            time_unit=_optional_str(entry, "time_unit", ctx),
        )
        dedup_key = (batch.subscription_id, batch.batch_seq)
        sig = batch_payload_signature(batch, channels)
        if dedup_key in seen_sigs and seen_sigs[dedup_key] != sig:
            raise ValueError(f"{ctx} 的重复批次序号 {batch.batch_seq} 与先前内容冲突")
        seen_sigs[dedup_key] = sig
        batches.append(batch)
    return tuple(batches)


def load_recording(path: Path | str) -> RecordedDataset:
    """按 UTF-8 加载并校验 JSON 录制数据集（保留原始批次日志，由 DataStream 幂等去重）。"""
    file_path = Path(path).expanduser().resolve()
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"录制文件读取失败（{file_path}）：{exc}") from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"录制文件 JSON 解析失败（{file_path}）：{exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("录制文件顶层必须为 JSON 对象")

    schema_ver = _require_int(payload, "schema_version", "recording")
    if schema_ver != SUPPORTED_RECORDING_SCHEMA_VERSION:
        raise ValueError(
            f"不支持的录制格式版本：{schema_ver}（仅支持 {SUPPORTED_RECORDING_SCHEMA_VERSION}）"
        )

    dataset_id = _require_non_empty_str(payload, "dataset_id", "recording")
    session = _parse_session(payload.get("session"))
    channels = _parse_channels(payload.get("channels"))
    batches = _parse_batches(payload.get("batches"), session.session_id, channels)

    return RecordedDataset(
        dataset_id=dataset_id,
        source_ref=str(file_path),
        session=session,
        channels=channels,
        batches=batches,
        schema_version=schema_ver,
    )
