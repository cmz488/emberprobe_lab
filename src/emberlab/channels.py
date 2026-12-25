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
ALLOWED_TOP_LEVEL_KEYS = frozenset({"schema_version", "channels"})
ALLOWED_DECLARATION_KEYS = frozenset(
    {
        "variable",
        "name",
        "quantity",
        "unit",
        "scale",
        "offset",
        "confirmation_status",
        "role",
        "description",
        "evidence",
    }
)


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_finite_float(value: object, field_name: str, *, allow_zero: bool = True) -> float:
    """校验并返回有限浮点数，捕获超大整数溢出并按需拒绝零值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须为有限数值：{value}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} 超出有限浮点范围：{value}") from exc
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
        """校验版本号、规范化别名键并冻结通道声明映射。"""
        if not _is_strict_int(self.schema_version) or (
            self.schema_version != SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION
        ):
            raise ValueError(
                f"channels.toml 的 schema_version 必须为 {SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION}"
            )
        normalized: dict[str, ChannelDeclaration] = {}
        for raw_key, decl in self.channels.items():
            key = str(raw_key).strip()
            if not key:
                raise ValueError("通道声明 alias 不能为空")
            if key != decl.alias:
                raise ValueError(f"通道映射键 {key} 与声明 alias {decl.alias} 不一致")
            if key in normalized:
                raise ValueError(f"通道别名重复或冲突：{key}")
            normalized[key] = decl
        object.__setattr__(self, "channels", MappingProxyType(normalized))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "schema_version": self.schema_version,
            "source_ref": self.source_ref,
            "channels": {alias: decl.to_dict() for alias, decl in self.channels.items()},
        }


def _parse_declaration_entry(alias: str, raw: object) -> ChannelDeclaration:
    """解析单条 [channels.<alias>] 配置表为 ChannelDeclaration，拒绝未知键与嵌套子表。"""
    normalized_alias = alias.strip()
    if not normalized_alias:
        raise ValueError("通道声明 alias 必须为非空字符串")
    if not isinstance(raw, Mapping):
        raise ValueError(f"channels.{normalized_alias} 必须为配置表")

    unknown_keys = sorted(str(key) for key in raw if key not in ALLOWED_DECLARATION_KEYS)
    if unknown_keys:
        raise ValueError(
            f"channels.{normalized_alias} 包含未知字段：{', '.join(unknown_keys)}"
        )

    variable = raw.get("variable")
    if not isinstance(variable, str) or not variable.strip():
        raise ValueError(f"channels.{normalized_alias} 缺少非空字符串字段：variable")

    raw_status = raw.get("confirmation_status", "unconfirmed")
    if not isinstance(raw_status, str) or raw_status not in VALID_CONFIRMATION_STATUSES:
        raise ValueError(f"channels.{normalized_alias}.confirmation_status 非法：{raw_status}")

    raw_role = raw.get("role", "unknown")
    if not isinstance(raw_role, str) or raw_role not in VALID_SIGNAL_ROLES:
        raise ValueError(f"channels.{normalized_alias}.role 非法：{raw_role}")

    return ChannelDeclaration(
        alias=normalized_alias,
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

    unknown_top = sorted(str(key) for key in data if key not in ALLOWED_TOP_LEVEL_KEYS)
    for key in unknown_top:
        missing.append(f"channels.toml:{key}")
        errors.append(f"channels.toml 包含未知顶层字段：{key}")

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

    seen_aliases: set[str] = set()
    for raw_alias, entry in channels_sec.items():
        try:
            decl = _parse_declaration_entry(str(raw_alias), entry)
            if decl.alias in seen_aliases:
                raise ValueError(f"通道别名重复或冲突：{decl.alias}")
            seen_aliases.add(decl.alias)
        except ValueError as exc:
            missing.append(f"channels.toml:channels.{raw_alias}")
            errors.append(str(exc))

    return (missing, errors)


def parse_channel_map(
    data: Mapping[str, object],
    *,
    source_ref: str = "memory://channels.toml",
) -> ChannelMap:
    """将已解析的 TOML 字典转换为不可变 ChannelMap，统一规范化别名键并拦截冲突。"""
    unknown_top = sorted(str(key) for key in data if key not in ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(f"channels.toml 包含未知顶层字段：{', '.join(unknown_top)}")

    schema_ver = data.get("schema_version")
    if not _is_strict_int(schema_ver) or schema_ver != SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION:
        raise ValueError(
            f"channels.toml 的 schema_version 必须为 {SUPPORTED_CHANNEL_MAP_SCHEMA_VERSION}"
        )

    channels_sec = data.get("channels")
    if not isinstance(channels_sec, Mapping):
        raise ValueError("channels.toml 的 [channels] 必须为配置表")

    declarations: dict[str, ChannelDeclaration] = {}
    for raw_alias, entry in channels_sec.items():
        decl = _parse_declaration_entry(str(raw_alias), entry)
        if decl.alias in declarations:
            raise ValueError(f"通道别名重复或冲突：{decl.alias}")
        declarations[decl.alias] = decl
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
