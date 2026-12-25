"""TOML 通道声明模型、解析与结构校验。"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION = 1

ConfirmationStatus = Literal["confirmed", "suggested", "unconfirmed"]
SignalRole = Literal[
    "plant_input",
    "measured_output",
    "reference_command",
    "disturbance",
    "internal",
    "unknown",
]

VALID_CONFIRMATION_STATUSES = frozenset({"confirmed", "suggested", "unconfirmed"})
VALID_SIGNAL_ROLES = frozenset(
    {"plant_input", "measured_output", "reference_command", "disturbance", "internal", "unknown"}
)


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_finite_float(value: object, field_name: str, *, allow_zero: bool = True) -> float:
    """校验并返回有限浮点数，按需拒绝零值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须为有限数值：{value}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} 必须为有限数值：{value}")
    if not allow_zero and numeric == 0.0:
        raise ValueError(f"{field_name} 不能为 0")
    return numeric


def _parse_optional_text(value: object, field_name: str) -> str | None:
    """解析可选字符串字段，空白文本归一为 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须为字符串或省略")
    cleaned = value.strip()
    return cleaned if cleaned else None


@dataclass(frozen=True)
class ChannelDeclaration:
    """单条通道物理映射声明，保留变量路径、量纲、单位、比例、偏移与确认状态。"""

    alias: str
    variable: str
    name: str = ""
    quantity: str | None = None
    unit: str | None = None
    scale: float = 1.0
    offset: float = 0.0
    confirmation_status: ConfirmationStatus = "unconfirmed"
    role: SignalRole = "unknown"
    description: str = ""
    evidence: str | None = None

    def __post_init__(self) -> None:
        """校验通道声明各字段合法性并规整默认值。"""
        if not isinstance(self.alias, str) or not self.alias.strip():
            raise ValueError("通道声明 alias 必须为非空字符串")
        if not isinstance(self.variable, str) or not self.variable.strip():
            raise ValueError(f"通道 {self.alias} 缺少非空 variable 路径")
        alias = self.alias.strip()
        variable = self.variable.strip()
        name = _parse_optional_text(self.name, f"channels.{alias}.name") or alias
        quantity = _parse_optional_text(self.quantity, f"channels.{alias}.quantity")
        unit = _parse_optional_text(self.unit, f"channels.{alias}.unit")
        scale = _parse_finite_float(self.scale, f"channels.{alias}.scale", allow_zero=False)
        offset = _parse_finite_float(self.offset, f"channels.{alias}.offset", allow_zero=True)
        if self.confirmation_status not in VALID_CONFIRMATION_STATUSES:
            raise ValueError(
                f"channels.{alias}.confirmation_status 非法：{self.confirmation_status}"
            )
        if self.role not in VALID_SIGNAL_ROLES:
            raise ValueError(f"channels.{alias}.role 非法：{self.role}")
        description = _parse_optional_text(self.description, f"channels.{alias}.description") or ""
        evidence = _parse_optional_text(self.evidence, f"channels.{alias}.evidence")

        object.__setattr__(self, "alias", alias)
        object.__setattr__(self, "variable", variable)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "quantity", quantity)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "scale", scale)
        object.__setattr__(self, "offset", offset)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "evidence", evidence)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "alias": self.alias,
            "variable": self.variable,
            "name": self.name,
            "quantity": self.quantity,
            "unit": self.unit,
            "scale": self.scale,
            "offset": self.offset,
            "confirmation_status": self.confirmation_status,
            "role": self.role,
            "description": self.description,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class ChannelMap:
    """不可变 TOML 通道映射表快照。"""

    schema_version: int
    source_ref: str
    channels: Mapping[str, ChannelDeclaration]

    def __post_init__(self) -> None:
        """校验版本号并冻结通道声明映射。"""
        if not _is_strict_int(self.schema_version) or (
            self.schema_version != SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION
        ):
            raise ValueError(
                f"channels.toml 的 schema_version 必须为 {SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION}"
            )
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "schema_version": self.schema_version,
            "source_ref": self.source_ref,
            "channels": {alias: decl.to_dict() for alias, decl in self.channels.items()},
        }


def _parse_declaration_entry(alias: str, raw: object) -> ChannelDeclaration:
    """解析单条 [channels.<alias>] 配置表为 ChannelDeclaration。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"channels.{alias} 必须为配置表")
    variable = raw.get("variable")
    if not isinstance(variable, str) or not variable.strip():
        raise ValueError(f"channels.{alias} 缺少非空字符串字段：variable")

    raw_status = raw.get("confirmation_status", "unconfirmed")
    if not isinstance(raw_status, str) or raw_status not in VALID_CONFIRMATION_STATUSES:
        raise ValueError(f"channels.{alias}.confirmation_status 非法：{raw_status}")

    raw_role = raw.get("role", "unknown")
    if not isinstance(raw_role, str) or raw_role not in VALID_SIGNAL_ROLES:
        raise ValueError(f"channels.{alias}.role 非法：{raw_role}")

    return ChannelDeclaration(
        alias=alias,
        variable=variable,
        name=raw.get("name", "") if raw.get("name") is not None else "",
        quantity=raw.get("quantity"),
        unit=raw.get("unit"),
        scale=raw.get("scale", 1.0),
        offset=raw.get("offset", 0.0),
        confirmation_status=raw_status,  # type: ignore[arg-type]
        role=raw_role,  # type: ignore[arg-type]
        description=raw.get("description", "") if raw.get("description") is not None else "",
        evidence=raw.get("evidence"),
    )


def validate_channels_toml_data(data: Mapping[str, object]) -> tuple[list[str], list[str]]:
    """校验已解析的 channels.toml 字典，返回 (缺项标识列表, 错误说明列表)。"""
    missing: list[str] = []
    errors: list[str] = []

    schema_ver = data.get("schema_version")
    if not _is_strict_int(schema_ver) or schema_ver != SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION:
        missing.append("channels.toml:schema_version")
        errors.append(
            f"channels.toml 的 schema_version 必须为 {SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION}"
        )

    channels_sec = data.get("channels")
    if not isinstance(channels_sec, Mapping):
        missing.append("channels.toml:channels")
        errors.append("channels.toml 的 [channels] 必须为配置表")
        return (missing, errors)

    for alias, entry in channels_sec.items():
        try:
            _parse_declaration_entry(str(alias), entry)
        except ValueError as exc:
            missing.append(f"channels.toml:channels.{alias}")
            errors.append(str(exc))

    return (missing, errors)


def parse_channel_map(
    data: Mapping[str, object],
    *,
    source_ref: str = "memory://channels.toml",
) -> ChannelMap:
    """将已解析的 TOML 字典转换为不可变 ChannelMap。"""
    schema_ver = data.get("schema_version")
    if not _is_strict_int(schema_ver) or schema_ver != SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION:
        raise ValueError(
            f"channels.toml 的 schema_version 必须为 {SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION}"
        )

    channels_sec = data.get("channels")
    if not isinstance(channels_sec, Mapping):
        raise ValueError("channels.toml 的 [channels] 必须为配置表")

    declarations = {
        str(alias): _parse_declaration_entry(str(alias), entry)
        for alias, entry in channels_sec.items()
    }
    return ChannelMap(
        schema_version=schema_ver,
        source_ref=source_ref,
        channels=declarations,
    )


def load_channel_map(path: Path | str) -> ChannelMap:
    """按 UTF-8 加载并校验 channels.toml，返回不可变通道映射表。"""
    file_path = Path(path).expanduser().resolve()
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"通道映射文件读取失败（{file_path}）：{exc}") from exc

    try:
        payload = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"通道映射文件 TOML 解析失败（{file_path}）：{exc}") from exc

    return parse_channel_map(payload, source_ref=str(file_path))
