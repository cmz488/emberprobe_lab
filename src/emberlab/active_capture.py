"""主动采集设计评审、双层限幅契约校验与无硬件虚构事件预演模块。

对应 v0.1 T09（Issue #10）与验收条件 A14：
- 仅执行离线契约校验、评审单生成、报告契约构造与虚构事件逐例预演；
- 不依赖也不调用任何硬件工具、探针接口或设备写入通道；
- 未经人工确认与真实台架实测，绝不允许将任何结果标记为已实机通过。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from emberlab.window import freeze_value, thaw_value

ACTIVE_CAPTURE_METHOD = "active_capture_design_rehearsal"
ACTIVE_CAPTURE_ALGORITHM_VERSION = "0.1.0"
UNVERIFIED_FIELD_MARKER = "未核实"
DEFAULT_MIN_REQUIRED_COVERAGE = 0.95
DEFAULT_STAGE_TIMING_TOLERANCE_S = 0.25
DEFAULT_TARGET_VALUE_TOLERANCE = 1e-6

CaptureStageKind = Literal["baseline", "probe_step", "excitation", "settling", "recovery"]
CaptureEvidenceLevel = Literal["design_dry_run", "historical_replay_dry_run"]
WriteEventOutcome = Literal[
    "not_sent",
    "acknowledged",
    "rejected",
    "timed_out",
    "disconnected",
    "cancelled",
]
FirmwareReportedState = Literal[
    "disabled",
    "accepted",
    "tracking",
    "clamped",
    "completed",
    "clamped_completed",
    "timeout_fallback",
    "fault_interlock",
]
RequestStatus = Literal[
    "not_submitted",
    "awaiting_confirmation",
    "rejected",
    "submitted",
    "aborted",
    "unknown",
]
FirmwareExecutionStatus = Literal[
    "disabled",
    "unconfirmed",
    "tracking",
    "clamped",
    "completed",
    "clamped_completed",
    "timeout_fallback",
    "fault_interlock",
]
MeasurementAvailabilityStatus = Literal[
    "not_started",
    "insufficient_baseline",
    "valid",
    "no_effective_excitation",
    "discontinuous",
    "insufficient_coverage",
    "unit_mismatch",
    "stale",
    "missing_applied_input",
    "missing_measured_output",
    "incomparable_timebase",
]
ReviewVerdict = Literal[
    "ready_for_human_review",
    "missing_safety_prerequisites",
    "execution_state_unknown",
    "analyzable_record",
    "insufficient_record",
]

VALID_STAGE_KINDS = frozenset({"baseline", "probe_step", "excitation", "settling", "recovery"})
VALID_EVIDENCE_LEVELS = frozenset({"design_dry_run", "historical_replay_dry_run"})
VALID_WRITE_OUTCOMES = frozenset(
    {"not_sent", "acknowledged", "rejected", "timed_out", "disconnected", "cancelled"}
)
VALID_FIRMWARE_REPORTED_STATES = frozenset(
    {
        "disabled",
        "accepted",
        "tracking",
        "clamped",
        "completed",
        "clamped_completed",
        "timeout_fallback",
        "fault_interlock",
    }
)
VALID_REQUEST_STATUSES = frozenset(
    {"not_submitted", "awaiting_confirmation", "rejected", "submitted", "aborted", "unknown"}
)
VALID_FIRMWARE_STATUSES = frozenset(
    {
        "disabled",
        "unconfirmed",
        "tracking",
        "clamped",
        "completed",
        "clamped_completed",
        "timeout_fallback",
        "fault_interlock",
    }
)
VALID_MEASUREMENT_STATUSES = frozenset(
    {
        "not_started",
        "insufficient_baseline",
        "valid",
        "no_effective_excitation",
        "discontinuous",
        "insufficient_coverage",
        "unit_mismatch",
        "stale",
        "missing_applied_input",
        "missing_measured_output",
        "incomparable_timebase",
    }
)
VALID_REVIEW_VERDICTS = frozenset(
    {
        "ready_for_human_review",
        "missing_safety_prerequisites",
        "execution_state_unknown",
        "analyzable_record",
        "insufficient_record",
    }
)

REQUEST_STATUS_LABELS: Mapping[RequestStatus, str] = freeze_value(
    {
        "not_submitted": "未提交",
        "awaiting_confirmation": "待确认",
        "rejected": "已拒绝",
        "submitted": "已提交",
        "aborted": "已中止",
        "unknown": "结果未知",
    }
)  # type: ignore[assignment]

FIRMWARE_STATUS_LABELS: Mapping[FirmwareExecutionStatus, str] = freeze_value(
    {
        "disabled": "未使能",
        "unconfirmed": "未确认",
        "tracking": "正常跟踪",
        "clamped": "已限幅",
        "completed": "已完成",
        "clamped_completed": "已限幅完成",
        "timeout_fallback": "超时回退",
        "fault_interlock": "故障联锁",
    }
)  # type: ignore[assignment]

MEASUREMENT_STATUS_LABELS: Mapping[MeasurementAvailabilityStatus, str] = freeze_value(
    {
        "not_started": "未开始",
        "insufficient_baseline": "基线不足",
        "valid": "有效",
        "no_effective_excitation": "无有效激励变化",
        "discontinuous": "断点",
        "insufficient_coverage": "覆盖不足",
        "unit_mismatch": "量纲冲突",
        "stale": "过期",
        "missing_applied_input": "缺少实际输入",
        "missing_measured_output": "缺少测量输出",
        "incomparable_timebase": "时间不可比",
    }
)  # type: ignore[assignment]

REVIEW_VERDICT_LABELS: Mapping[ReviewVerdict, str] = freeze_value(
    {
        "ready_for_human_review": "可供人工评审",
        "missing_safety_prerequisites": "缺少安全前提",
        "execution_state_unknown": "执行状态未知",
        "analyzable_record": "记录可分析",
        "insufficient_record": "记录不足",
    }
)  # type: ignore[assignment]

DEFAULT_REAL_HARDWARE_PENDING_ITEMS: tuple[str, ...] = (
    "尚未经现场人员对真实固件改动与双层限幅参数执行单次人工确认",
    (
        "尚未在真实机械/教学台架上验证 MCU 硬限幅、斜率限幅、联锁禁用锁存、"
        "跨周期终态锁存与本地超时回退"
    ),
    "尚未与上游 EmberProbe 完成边读边写联调及实机原始采样核对",
)

OVER_LIMIT_REASON_CODES = frozenset(
    {
        "hard_limits_exceed_mechanical_safety",
        "soft_limits_exceed_hard_limits",
        "soft_limits_exceed_mechanical_limits",
        "planned_command_exceeds_mechanical_limit",
        "planned_command_exceeds_hard_limit",
        "planned_command_exceeds_soft_limit",
        "planned_slew_rate_exceeds_hard_limit",
        "planned_step_exceeds_soft_step_delta",
        "planned_duration_exceeds_max_total",
    }
)

ACTIVE_WRITE_OUTCOMES = frozenset({"acknowledged", "timed_out", "disconnected", "cancelled"})
REQUIRED_STAGES = frozenset({"baseline", "probe_step", "excitation", "recovery"})
CANONICAL_STAGE_ORDER: Mapping[CaptureStageKind, int] = freeze_value(
    {
        "baseline": 0,
        "probe_step": 1,
        "excitation": 2,
        "settling": 3,
        "recovery": 4,
    }
)  # type: ignore[assignment]
REQUIRED_WRITE_STAGES = ("probe_step", "excitation", "recovery")
REQUIRED_CHANNEL_ROLES = frozenset({"applied_input", "measured_output", "exc_state", "timebase"})


def _append_unique(items: list[str], value: str) -> None:
    """保持顺序地追加不重复文本项。"""
    if value not in items:
        items.append(value)


def _require_non_empty_str(value: object, field_name: str) -> str:
    """校验并返回去除首尾空白的非空字符串。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须为非空字符串")
    return value.strip()


def _normalize_optional_str(value: object, field_name: str) -> str | None:
    """规整可选字符串字段，纯空白字符串统一归一化为 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须为字符串或 None")
    stripped = value.strip()
    return stripped if stripped else None


def _require_finite_float(value: object, field_name: str) -> float:
    """校验有限浮点数，拒绝布尔值与 NaN/Inf。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须为有限数值")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} 必须为有限数值，收到 {value!r}")
    return parsed


def _optional_finite_float(value: object, field_name: str) -> float | None:
    """校验可选有限浮点数。"""
    if value is None:
        return None
    return _require_finite_float(value, field_name)


def _require_non_negative_int(value: object, field_name: str) -> int:
    """校验非负整数，拒绝布尔值。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} 必须为非负整数")
    return value


def _optional_non_negative_int(value: object, field_name: str) -> int | None:
    """校验可选非负整数。"""
    if value is None:
        return None
    return _require_non_negative_int(value, field_name)


def _require_bool(value: object, field_name: str) -> bool:
    """严格校验布尔字段。"""
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} 必须为布尔值")
    return value


def _require_enum(value: object, valid_values: frozenset[str], field_name: str) -> str:
    """校验字符串枚举值是否合法。"""
    if not isinstance(value, str) or value not in valid_values:
        raise ValueError(f"{field_name} 不合法：{value!r}")
    return value


def _mark_or_record_unverified(
    value: object,
    field_key: str,
    unverified_fields: list[str],
) -> object:
    """将缺失字段渲染为“未核实”并登记到未核实字段清单。"""
    if value is None:
        _append_unique(unverified_fields, field_key)
        return UNVERIFIED_FIELD_MARKER
    return value


@dataclass(frozen=True)
class FirmwareSafetyContract:
    """MCU 侧最小安全钩子、硬限幅、跨周期终态锁存与联锁禁用锁存契约声明。"""

    preset_present: bool
    firmware_version: str | None = None
    patch_digest: str | None = None
    control_loop_source: str | None = None
    enable_symbol: str | None = None
    command_symbol: str | None = None
    sequence_symbol: str | None = None
    ack_sequence_symbol: str | None = None
    boot_generation_symbol: str | None = None
    applied_input_symbol: str | None = None
    status_flags_symbol: str | None = None
    input_unit: str | None = None
    hard_min: float | None = None
    hard_max: float | None = None
    hard_max_slew_rate: float | None = None
    hard_timeout_ms: float | None = None
    safe_fallback_value: float | None = None
    has_local_timeout_fallback: bool = False
    has_interlock_protection: bool = False
    has_latched_terminal_state: bool = False
    latched_disable_on_interlock_or_timeout: bool = False
    mechanical_min: float | None = None
    mechanical_max: float | None = None
    independent_estop: str | None = None
    limit_rationale: str | None = None

    def __post_init__(self) -> None:
        """校验固件安全契约字段类型并归一化字符串与数值。"""
        for name in (
            "preset_present",
            "has_local_timeout_fallback",
            "has_interlock_protection",
            "has_latched_terminal_state",
            "latched_disable_on_interlock_or_timeout",
        ):
            _require_bool(getattr(self, name), name)

        str_fields = (
            "firmware_version",
            "patch_digest",
            "control_loop_source",
            "enable_symbol",
            "command_symbol",
            "sequence_symbol",
            "ack_sequence_symbol",
            "boot_generation_symbol",
            "applied_input_symbol",
            "status_flags_symbol",
            "input_unit",
            "independent_estop",
            "limit_rationale",
        )
        for name in str_fields:
            object.__setattr__(self, name, _normalize_optional_str(getattr(self, name), name))

        float_fields = (
            "hard_min",
            "hard_max",
            "hard_max_slew_rate",
            "hard_timeout_ms",
            "safe_fallback_value",
            "mechanical_min",
            "mechanical_max",
        )
        for name in float_fields:
            object.__setattr__(self, name, _optional_finite_float(getattr(self, name), name))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "preset_present": self.preset_present,
            "firmware_version": self.firmware_version,
            "patch_digest": self.patch_digest,
            "control_loop_source": self.control_loop_source,
            "enable_symbol": self.enable_symbol,
            "command_symbol": self.command_symbol,
            "sequence_symbol": self.sequence_symbol,
            "ack_sequence_symbol": self.ack_sequence_symbol,
            "boot_generation_symbol": self.boot_generation_symbol,
            "applied_input_symbol": self.applied_input_symbol,
            "status_flags_symbol": self.status_flags_symbol,
            "input_unit": self.input_unit,
            "hard_min": self.hard_min,
            "hard_max": self.hard_max,
            "hard_max_slew_rate": self.hard_max_slew_rate,
            "hard_timeout_ms": self.hard_timeout_ms,
            "safe_fallback_value": self.safe_fallback_value,
            "has_local_timeout_fallback": self.has_local_timeout_fallback,
            "has_interlock_protection": self.has_interlock_protection,
            "has_latched_terminal_state": self.has_latched_terminal_state,
            "latched_disable_on_interlock_or_timeout": self.latched_disable_on_interlock_or_timeout,
            "mechanical_min": self.mechanical_min,
            "mechanical_max": self.mechanical_max,
            "independent_estop": self.independent_estop,
            "limit_rationale": self.limit_rationale,
        }


@dataclass(frozen=True)
class OrchestrationStage:
    """Lab 边读边写时序编排中的单个阶段定义。"""

    stage: CaptureStageKind
    planned_start_s: float
    duration_s: float
    target_value: float
    description: str = ""
    planned_slew_rate: float | None = None

    def __post_init__(self) -> None:
        """校验阶段类型、起点、时长、目标幅值与可选计划变化率。"""
        _require_enum(self.stage, VALID_STAGE_KINDS, "stage")
        start = _require_finite_float(self.planned_start_s, "planned_start_s")
        duration = _require_finite_float(self.duration_s, "duration_s")
        target = _require_finite_float(self.target_value, "target_value")
        slew = _optional_finite_float(self.planned_slew_rate, "planned_slew_rate")
        if start < 0.0:
            raise ValueError("planned_start_s 不能为负数")
        if duration <= 0.0:
            raise ValueError("duration_s 必须大于 0")
        if slew is not None and slew <= 0.0:
            raise ValueError("planned_slew_rate 必须大于 0")
        if not isinstance(self.description, str):
            raise ValueError("description 必须为字符串")
        object.__setattr__(self, "planned_start_s", start)
        object.__setattr__(self, "duration_s", duration)
        object.__setattr__(self, "target_value", target)
        object.__setattr__(self, "planned_slew_rate", slew)
        object.__setattr__(self, "description", self.description.strip())

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "stage": self.stage,
            "planned_start_s": self.planned_start_s,
            "duration_s": self.duration_s,
            "target_value": self.target_value,
            "planned_slew_rate": self.planned_slew_rate,
            "description": self.description,
        }


@dataclass(frozen=True)
class LabSoftLimits:
    """Lab 编排脚本侧软限幅与异常中止守卫配置。"""

    soft_min: float | None = None
    soft_max: float | None = None
    soft_max_step_delta: float | None = None
    max_total_duration_s: float | None = None
    abort_on_timeout: bool = True
    abort_on_discontinuity: bool = True

    def __post_init__(self) -> None:
        """校验软限幅数值与异常中止守卫开关。"""
        _require_bool(self.abort_on_timeout, "abort_on_timeout")
        _require_bool(self.abort_on_discontinuity, "abort_on_discontinuity")
        for name in ("soft_min", "soft_max", "soft_max_step_delta", "max_total_duration_s"):
            object.__setattr__(self, name, _optional_finite_float(getattr(self, name), name))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "soft_min": self.soft_min,
            "soft_max": self.soft_max,
            "soft_max_step_delta": self.soft_max_step_delta,
            "max_total_duration_s": self.max_total_duration_s,
            "abort_on_timeout": self.abort_on_timeout,
            "abort_on_discontinuity": self.abort_on_discontinuity,
        }


def compute_limits_digest(
    firmware_contract: FirmwareSafetyContract,
    soft_limits: LabSoftLimits,
) -> str:
    """计算双层限幅、锁存保护与机械边界配置的确定性 SHA-256 摘要，用于绑定单次人工确认。"""
    payload = {
        "input_unit": firmware_contract.input_unit,
        "hard_min": firmware_contract.hard_min,
        "hard_max": firmware_contract.hard_max,
        "hard_max_slew_rate": firmware_contract.hard_max_slew_rate,
        "hard_timeout_ms": firmware_contract.hard_timeout_ms,
        "safe_fallback_value": firmware_contract.safe_fallback_value,
        "has_local_timeout_fallback": firmware_contract.has_local_timeout_fallback,
        "has_interlock_protection": firmware_contract.has_interlock_protection,
        "has_latched_terminal_state": firmware_contract.has_latched_terminal_state,
        "latched_disable_on_interlock_or_timeout": (
            firmware_contract.latched_disable_on_interlock_or_timeout
        ),
        "mechanical_min": firmware_contract.mechanical_min,
        "mechanical_max": firmware_contract.mechanical_max,
        "soft_min": soft_limits.soft_min,
        "soft_max": soft_limits.soft_max,
        "soft_max_step_delta": soft_limits.soft_max_step_delta,
        "max_total_duration_s": soft_limits.max_total_duration_s,
        "abort_on_timeout": soft_limits.abort_on_timeout,
        "abort_on_discontinuity": soft_limits.abort_on_discontinuity,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OrchestrationPlan:
    """Lab 边读边写时序编排方案契约。"""

    project_id: str
    rig_name: str
    target_model: str
    soft_limits: LabSoftLimits
    stages: tuple[OrchestrationStage, ...]
    required_channels: tuple[str, ...] = (
        "applied_input",
        "measured_output",
        "exc_state",
        "timebase",
    )
    script_digest: str | None = None
    operating_condition: str | None = None
    limits_digest: str | None = None
    stage_timing_tolerance_s: float = DEFAULT_STAGE_TIMING_TOLERANCE_S
    target_value_tolerance: float = DEFAULT_TARGET_VALUE_TOLERANCE

    def __post_init__(self) -> None:
        """校验编排方案标识、容差配置并冻结阶段与通道集合。"""
        object.__setattr__(
            self, "project_id", _require_non_empty_str(self.project_id, "project_id")
        )
        object.__setattr__(self, "rig_name", _require_non_empty_str(self.rig_name, "rig_name"))
        object.__setattr__(
            self, "target_model", _require_non_empty_str(self.target_model, "target_model")
        )
        if not isinstance(self.soft_limits, LabSoftLimits):
            raise ValueError("soft_limits 必须为 LabSoftLimits 实例")
        timing_tol = _require_finite_float(
            self.stage_timing_tolerance_s, "stage_timing_tolerance_s"
        )
        if timing_tol < 0.0:
            raise ValueError("stage_timing_tolerance_s 不能为负数")
        target_tol = _require_finite_float(self.target_value_tolerance, "target_value_tolerance")
        if target_tol < 0.0:
            raise ValueError("target_value_tolerance 不能为负数")
        normalized_stages = tuple(self.stages)
        for stage in normalized_stages:
            if not isinstance(stage, OrchestrationStage):
                raise ValueError("stages 元素必须为 OrchestrationStage 实例")
        normalized_channels = tuple(
            _require_non_empty_str(ch, "required_channels[]")
            for ch in dict.fromkeys(self.required_channels)
        )
        object.__setattr__(self, "stages", normalized_stages)
        object.__setattr__(self, "required_channels", normalized_channels)
        object.__setattr__(
            self, "script_digest", _normalize_optional_str(self.script_digest, "script_digest")
        )
        object.__setattr__(
            self,
            "operating_condition",
            _normalize_optional_str(self.operating_condition, "operating_condition"),
        )
        object.__setattr__(
            self, "limits_digest", _normalize_optional_str(self.limits_digest, "limits_digest")
        )
        object.__setattr__(self, "stage_timing_tolerance_s", timing_tol)
        object.__setattr__(self, "target_value_tolerance", target_tol)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "project_id": self.project_id,
            "rig_name": self.rig_name,
            "target_model": self.target_model,
            "script_digest": self.script_digest,
            "operating_condition": self.operating_condition,
            "limits_digest": self.limits_digest,
            "stage_timing_tolerance_s": self.stage_timing_tolerance_s,
            "target_value_tolerance": self.target_value_tolerance,
            "soft_limits": self.soft_limits.to_dict(),
            "stages": [stage.to_dict() for stage in self.stages],
            "required_channels": list(self.required_channels),
        }


@dataclass(frozen=True)
class AuthorizationEvidence:
    """工作区权限、独立预览、单次人工确认绑定及过期失效证据。"""

    workspace_write_enabled: bool = False
    independent_preview_completed: bool = False
    human_confirmed: bool = False
    confirmed_by: str | None = None
    confirmed_at: str | None = None
    confirmation_expired: bool = False
    session_ended: bool = False
    invalidated_by_timeout_or_reboot: bool = False
    bound_project_id: str | None = None
    bound_session_id: str | None = None
    bound_boot_generation: int | None = None
    bound_patch_digest: str | None = None
    bound_script_digest: str | None = None
    bound_limits_digest: str | None = None

    def __post_init__(self) -> None:
        """校验授权证据字段并规整可选值。"""
        for name in (
            "workspace_write_enabled",
            "independent_preview_completed",
            "human_confirmed",
            "confirmation_expired",
            "session_ended",
            "invalidated_by_timeout_or_reboot",
        ):
            _require_bool(getattr(self, name), name)
        object.__setattr__(
            self,
            "bound_boot_generation",
            _optional_non_negative_int(self.bound_boot_generation, "bound_boot_generation"),
        )
        str_fields = (
            "confirmed_by",
            "confirmed_at",
            "bound_project_id",
            "bound_session_id",
            "bound_patch_digest",
            "bound_script_digest",
            "bound_limits_digest",
        )
        for name in str_fields:
            object.__setattr__(self, name, _normalize_optional_str(getattr(self, name), name))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "workspace_write_enabled": self.workspace_write_enabled,
            "independent_preview_completed": self.independent_preview_completed,
            "human_confirmed": self.human_confirmed,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "confirmation_expired": self.confirmation_expired,
            "session_ended": self.session_ended,
            "invalidated_by_timeout_or_reboot": self.invalidated_by_timeout_or_reboot,
            "bound_project_id": self.bound_project_id,
            "bound_session_id": self.bound_session_id,
            "bound_boot_generation": self.bound_boot_generation,
            "bound_patch_digest": self.bound_patch_digest,
            "bound_script_digest": self.bound_script_digest,
            "bound_limits_digest": self.bound_limits_digest,
        }


@dataclass(frozen=True)
class WriteRequestEvent:
    """虚构的边读边写编排写入请求事件（含无效写入边界校验字段）。"""

    stage: CaptureStageKind
    request_seq: int
    planned_time_s: float
    target_value: float
    expected_boot_generation: int
    outcome: WriteEventOutcome
    requested_at_s: float | None = None
    ram_readback_value: float | None = None
    ram_readback_matched: bool = False
    enable_active: bool = True
    slew_rate_requested: float | None = None
    resume_after_interlock_clear: bool = False
    side_effect_applied: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        """校验单次写入请求事件的时间、序号、代次、斜率与状态标志。"""
        _require_enum(self.stage, VALID_STAGE_KINDS, "stage")
        _require_enum(self.outcome, VALID_WRITE_OUTCOMES, "outcome")
        seq = _require_non_negative_int(self.request_seq, "request_seq")
        if seq == 0:
            raise ValueError("request_seq 必须为正整数")
        boot_gen = _require_non_negative_int(
            self.expected_boot_generation, "expected_boot_generation"
        )
        planned = _require_finite_float(self.planned_time_s, "planned_time_s")
        if planned < 0.0:
            raise ValueError("planned_time_s 不能为负数")
        requested_at = _optional_finite_float(self.requested_at_s, "requested_at_s")
        if requested_at is not None and requested_at < 0.0:
            raise ValueError("requested_at_s 不能为负数")
        target = _require_finite_float(self.target_value, "target_value")
        readback = _optional_finite_float(self.ram_readback_value, "ram_readback_value")
        slew = _optional_finite_float(self.slew_rate_requested, "slew_rate_requested")
        if slew is not None and slew < 0.0:
            raise ValueError("slew_rate_requested 不能为负数")
        for name in (
            "ram_readback_matched",
            "enable_active",
            "resume_after_interlock_clear",
            "side_effect_applied",
        ):
            _require_bool(getattr(self, name), name)
        if not isinstance(self.note, str):
            raise ValueError("note 必须为字符串")
        object.__setattr__(self, "request_seq", seq)
        object.__setattr__(self, "expected_boot_generation", boot_gen)
        object.__setattr__(self, "planned_time_s", planned)
        object.__setattr__(self, "requested_at_s", requested_at)
        object.__setattr__(self, "target_value", target)
        object.__setattr__(self, "ram_readback_value", readback)
        object.__setattr__(self, "slew_rate_requested", slew)
        object.__setattr__(self, "note", self.note.strip())

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "stage": self.stage,
            "request_seq": self.request_seq,
            "planned_time_s": self.planned_time_s,
            "requested_at_s": self.requested_at_s,
            "target_value": self.target_value,
            "expected_boot_generation": self.expected_boot_generation,
            "outcome": self.outcome,
            "ram_readback_value": self.ram_readback_value,
            "ram_readback_matched": self.ram_readback_matched,
            "enable_active": self.enable_active,
            "slew_rate_requested": self.slew_rate_requested,
            "resume_after_interlock_clear": self.resume_after_interlock_clear,
            "side_effect_applied": self.side_effect_applied,
            "note": self.note,
        }


@dataclass(frozen=True)
class FirmwareReceiptEvent:
    """虚构的 MCU 固件执行回执、限幅与跨周期终态锁存事件。"""

    boot_generation: int
    ack_seq: int | None
    reported_state: FirmwareReportedState
    applied_input_observed: bool = False
    applied_input_min: float | None = None
    applied_input_max: float | None = None
    max_request_applied_deviation: float | None = None
    clamp_triggered: bool = False
    clamp_trigger_count: int = 0
    timeout_fallback_triggered: bool = False
    interlock_fault_triggered: bool = False
    terminal_confirmed: bool = False
    terminal_state_latched: bool = False
    observed_after_ticks: int = 0
    interlock_cleared_after_fault: bool = False
    auto_resumed_after_interlock_clear: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        """校验固件回执的代次、序号、限幅计数、锁存留存周期与状态一致性。"""
        boot_gen = _require_non_negative_int(self.boot_generation, "boot_generation")
        ack_seq = _optional_non_negative_int(self.ack_seq, "ack_seq")
        _require_enum(self.reported_state, VALID_FIRMWARE_REPORTED_STATES, "reported_state")
        for name in (
            "applied_input_observed",
            "clamp_triggered",
            "timeout_fallback_triggered",
            "interlock_fault_triggered",
            "terminal_confirmed",
            "terminal_state_latched",
            "interlock_cleared_after_fault",
            "auto_resumed_after_interlock_clear",
        ):
            _require_bool(getattr(self, name), name)
        clamp_count = _require_non_negative_int(self.clamp_trigger_count, "clamp_trigger_count")
        ticks = _require_non_negative_int(self.observed_after_ticks, "observed_after_ticks")
        applied_min = _optional_finite_float(self.applied_input_min, "applied_input_min")
        applied_max = _optional_finite_float(self.applied_input_max, "applied_input_max")
        max_dev = _optional_finite_float(
            self.max_request_applied_deviation, "max_request_applied_deviation"
        )
        if applied_min is not None and applied_max is not None and applied_min > applied_max:
            raise ValueError("applied_input_min 不能大于 applied_input_max")
        if max_dev is not None and max_dev < 0.0:
            raise ValueError("max_request_applied_deviation 不能为负数")
        if not isinstance(self.note, str):
            raise ValueError("note 必须为字符串")
        object.__setattr__(self, "boot_generation", boot_gen)
        object.__setattr__(self, "ack_seq", ack_seq)
        object.__setattr__(self, "clamp_trigger_count", clamp_count)
        object.__setattr__(self, "observed_after_ticks", ticks)
        object.__setattr__(self, "applied_input_min", applied_min)
        object.__setattr__(self, "applied_input_max", applied_max)
        object.__setattr__(self, "max_request_applied_deviation", max_dev)
        object.__setattr__(self, "note", self.note.strip())

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "boot_generation": self.boot_generation,
            "ack_seq": self.ack_seq,
            "reported_state": self.reported_state,
            "applied_input_observed": self.applied_input_observed,
            "applied_input_min": self.applied_input_min,
            "applied_input_max": self.applied_input_max,
            "max_request_applied_deviation": self.max_request_applied_deviation,
            "clamp_triggered": self.clamp_triggered,
            "clamp_trigger_count": self.clamp_trigger_count,
            "timeout_fallback_triggered": self.timeout_fallback_triggered,
            "interlock_fault_triggered": self.interlock_fault_triggered,
            "terminal_confirmed": self.terminal_confirmed,
            "terminal_state_latched": self.terminal_state_latched,
            "observed_after_ticks": self.observed_after_ticks,
            "interlock_cleared_after_fault": self.interlock_cleared_after_fault,
            "auto_resumed_after_interlock_clear": self.auto_resumed_after_interlock_clear,
            "note": self.note,
        }


def _validate_missing_intervals(
    intervals: Sequence[tuple[float, float]],
) -> tuple[tuple[float, float], ...]:
    """校验并冻结缺失时间区间列表，确保每个区间起点小于终点。"""
    normalized: list[tuple[float, float]] = []
    for idx, pair in enumerate(intervals):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"missing_intervals[{idx}] 必须为二元组 (start_s, end_s)")
        start_s = _require_finite_float(pair[0], f"missing_intervals[{idx}][0]")
        end_s = _require_finite_float(pair[1], f"missing_intervals[{idx}][1]")
        if start_s >= end_s:
            raise ValueError(f"missing_intervals[{idx}] 起点必须严格小于终点")
        normalized.append((start_s, end_s))
    return tuple(normalized)


def _validate_units_snapshot(raw: Mapping[str, str]) -> Mapping[str, str]:
    """校验并冻结通道单位快照映射。"""
    checked: dict[str, str] = {}
    for key, val in raw.items():
        checked[_require_non_empty_str(key, "channel_units_snapshot key")] = _require_non_empty_str(
            val, f"channel_units_snapshot[{key}]"
        )
    return freeze_value(checked)  # type: ignore[return-value]


@dataclass(frozen=True)
class MeasurementEvidence:
    """测量采样连续性、基线充分性、实际生效输入与辨识窗口引用证据。"""

    measurement_started: bool = False
    applied_input_recorded: bool = False
    measured_output_recorded: bool = False
    baseline_sufficient: bool = False
    timebase_comparable: bool = True
    stale: bool = False
    sample_rate_hz: float | None = None
    coverage: float | None = None
    min_required_coverage: float = DEFAULT_MIN_REQUIRED_COVERAGE
    missing_intervals: tuple[tuple[float, float], ...] = ()
    discontinuous: bool = False
    effective_input_variation: float | None = None
    min_effective_input_variation: float = 1e-6
    channel_units_snapshot: Mapping[str, str] = field(default_factory=dict)
    fit_window_ref: str | None = None
    holdout_window_ref: str | None = None

    def __post_init__(self) -> None:
        """校验测量证据的数值边界并深度冻结容器字段。"""
        for name in (
            "measurement_started",
            "applied_input_recorded",
            "measured_output_recorded",
            "baseline_sufficient",
            "timebase_comparable",
            "stale",
            "discontinuous",
        ):
            _require_bool(getattr(self, name), name)

        sample_rate = _optional_finite_float(self.sample_rate_hz, "sample_rate_hz")
        if sample_rate is not None and sample_rate <= 0.0:
            raise ValueError("sample_rate_hz 必须大于 0")
        coverage = _optional_finite_float(self.coverage, "coverage")
        if coverage is not None and not (0.0 <= coverage <= 1.0):
            raise ValueError("coverage 必须落在 [0.0, 1.0] 范围内")
        min_cov = _require_finite_float(self.min_required_coverage, "min_required_coverage")
        if not (0.0 < min_cov <= 1.0):
            raise ValueError("min_required_coverage 必须落在 (0.0, 1.0] 范围内")
        variation = _optional_finite_float(
            self.effective_input_variation, "effective_input_variation"
        )
        if variation is not None and variation < 0.0:
            raise ValueError("effective_input_variation 不能为负数")
        min_var = _require_finite_float(
            self.min_effective_input_variation, "min_effective_input_variation"
        )
        if min_var < 0.0:
            raise ValueError("min_effective_input_variation 不能为负数")

        object.__setattr__(self, "sample_rate_hz", sample_rate)
        object.__setattr__(self, "coverage", coverage)
        object.__setattr__(self, "min_required_coverage", min_cov)
        object.__setattr__(self, "effective_input_variation", variation)
        object.__setattr__(self, "min_effective_input_variation", min_var)
        object.__setattr__(
            self, "missing_intervals", _validate_missing_intervals(self.missing_intervals)
        )
        object.__setattr__(
            self, "channel_units_snapshot", _validate_units_snapshot(self.channel_units_snapshot)
        )
        object.__setattr__(
            self, "fit_window_ref", _normalize_optional_str(self.fit_window_ref, "fit_window_ref")
        )
        object.__setattr__(
            self,
            "holdout_window_ref",
            _normalize_optional_str(self.holdout_window_ref, "holdout_window_ref"),
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "measurement_started": self.measurement_started,
            "applied_input_recorded": self.applied_input_recorded,
            "measured_output_recorded": self.measured_output_recorded,
            "baseline_sufficient": self.baseline_sufficient,
            "timebase_comparable": self.timebase_comparable,
            "stale": self.stale,
            "sample_rate_hz": self.sample_rate_hz,
            "coverage": self.coverage,
            "min_required_coverage": self.min_required_coverage,
            "missing_intervals": [list(pair) for pair in self.missing_intervals],
            "discontinuous": self.discontinuous,
            "effective_input_variation": self.effective_input_variation,
            "min_effective_input_variation": self.min_effective_input_variation,
            "channel_units_snapshot": thaw_value(self.channel_units_snapshot),
            "fit_window_ref": self.fit_window_ref,
            "holdout_window_ref": self.holdout_window_ref,
        }


@dataclass(frozen=True)
class FictionalCaptureScenario:
    """单个虚构事件预演用例的完整输入包。"""

    case_id: str
    title: str
    description: str
    firmware_contract: FirmwareSafetyContract
    plan: OrchestrationPlan
    authorization: AuthorizationEvidence
    session_id: str | None = None
    initial_boot_generation: int | None = None
    replay_mode: bool = False
    replay_snapshot_ref: str | None = None
    write_events: tuple[WriteRequestEvent, ...] = ()
    firmware_receipts: tuple[FirmwareReceiptEvent, ...] = ()
    measurement: MeasurementEvidence = field(default_factory=MeasurementEvidence)
    hardware_tool_requested: bool = False

    def __post_init__(self) -> None:
        """校验虚构预演场景输入并冻结事件序列。"""
        object.__setattr__(self, "case_id", _require_non_empty_str(self.case_id, "case_id"))
        object.__setattr__(self, "title", _require_non_empty_str(self.title, "title"))
        object.__setattr__(
            self, "description", _require_non_empty_str(self.description, "description")
        )
        if not isinstance(self.firmware_contract, FirmwareSafetyContract):
            raise ValueError("firmware_contract 必须为 FirmwareSafetyContract 实例")
        if not isinstance(self.plan, OrchestrationPlan):
            raise ValueError("plan 必须为 OrchestrationPlan 实例")
        if not isinstance(self.authorization, AuthorizationEvidence):
            raise ValueError("authorization 必须为 AuthorizationEvidence 实例")
        if not isinstance(self.measurement, MeasurementEvidence):
            raise ValueError("measurement 必须为 MeasurementEvidence 实例")
        _require_bool(self.replay_mode, "replay_mode")
        _require_bool(self.hardware_tool_requested, "hardware_tool_requested")
        object.__setattr__(
            self, "session_id", _normalize_optional_str(self.session_id, "session_id")
        )
        object.__setattr__(
            self,
            "initial_boot_generation",
            _optional_non_negative_int(self.initial_boot_generation, "initial_boot_generation"),
        )
        object.__setattr__(
            self,
            "replay_snapshot_ref",
            _normalize_optional_str(self.replay_snapshot_ref, "replay_snapshot_ref"),
        )

        writes = tuple(self.write_events)
        for item in writes:
            if not isinstance(item, WriteRequestEvent):
                raise ValueError("write_events 元素必须为 WriteRequestEvent 实例")
        receipts = tuple(self.firmware_receipts)
        for item in receipts:
            if not isinstance(item, FirmwareReceiptEvent):
                raise ValueError("firmware_receipts 元素必须为 FirmwareReceiptEvent 实例")
        object.__setattr__(self, "write_events", writes)
        object.__setattr__(self, "firmware_receipts", receipts)


@dataclass(frozen=True)
class ActiveCaptureReviewSheet:
    """遵循 SKILL.md 规范的五段式人工评审单，未知字段统一标为“未核实”。"""

    object_and_scope: Mapping[str, object]
    dual_layer_limits: Mapping[str, object]
    orchestration_schedule: Mapping[str, object]
    status_and_evidence: Mapping[str, object]
    verdict: ReviewVerdict
    verdict_label: str
    verdict_reasons: tuple[str, ...]
    unverified_fields: tuple[str, ...]

    def __post_init__(self) -> None:
        """冻结评审单映射并校验结论枚举。"""
        _require_enum(self.verdict, VALID_REVIEW_VERDICTS, "verdict")
        object.__setattr__(self, "object_and_scope", freeze_value(dict(self.object_and_scope)))
        object.__setattr__(self, "dual_layer_limits", freeze_value(dict(self.dual_layer_limits)))
        object.__setattr__(
            self, "orchestration_schedule", freeze_value(dict(self.orchestration_schedule))
        )
        object.__setattr__(
            self, "status_and_evidence", freeze_value(dict(self.status_and_evidence))
        )
        object.__setattr__(self, "verdict_reasons", tuple(self.verdict_reasons))
        object.__setattr__(self, "unverified_fields", tuple(self.unverified_fields))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "object_and_scope": thaw_value(self.object_and_scope),
            "dual_layer_limits": thaw_value(self.dual_layer_limits),
            "orchestration_schedule": thaw_value(self.orchestration_schedule),
            "status_and_evidence": thaw_value(self.status_and_evidence),
            "verdict": self.verdict,
            "verdict_label": self.verdict_label,
            "verdict_reasons": list(self.verdict_reasons),
            "unverified_fields": list(self.unverified_fields),
        }


@dataclass(frozen=True)
class ActiveCaptureReportContract:
    """符合 method.md §4 要求的五区块采集报告契约。"""

    object_and_code_version: Mapping[str, object]
    dual_layer_limit_config: Mapping[str, object]
    orchestration_log: tuple[Mapping[str, object], ...]
    applied_excitation_and_clamp: Mapping[str, object]
    data_quality_and_identification_handoff: Mapping[str, object]
    evidence_level: CaptureEvidenceLevel
    hardware_executed: bool = False
    hardware_verified: bool = False
    real_hardware_pending_items: tuple[str, ...] = DEFAULT_REAL_HARDWARE_PENDING_ITEMS

    def __post_init__(self) -> None:
        """强制冻结报告内容并禁止在桌面预演报告中伪造实机执行或实机通过标记。"""
        _require_enum(self.evidence_level, VALID_EVIDENCE_LEVELS, "evidence_level")
        _require_bool(self.hardware_executed, "hardware_executed")
        _require_bool(self.hardware_verified, "hardware_verified")
        if self.hardware_executed:
            raise ValueError("桌面设计评审与预演报告禁止将 hardware_executed 标记为 True")
        if self.hardware_verified:
            raise ValueError("未经人工确认与真实台架实测，禁止将 hardware_verified 标记为 True")
        object.__setattr__(
            self, "object_and_code_version", freeze_value(dict(self.object_and_code_version))
        )
        object.__setattr__(
            self, "dual_layer_limit_config", freeze_value(dict(self.dual_layer_limit_config))
        )
        object.__setattr__(
            self,
            "orchestration_log",
            tuple(freeze_value(dict(entry)) for entry in self.orchestration_log),
        )
        object.__setattr__(
            self,
            "applied_excitation_and_clamp",
            freeze_value(dict(self.applied_excitation_and_clamp)),
        )
        object.__setattr__(
            self,
            "data_quality_and_identification_handoff",
            freeze_value(dict(self.data_quality_and_identification_handoff)),
        )
        object.__setattr__(
            self, "real_hardware_pending_items", tuple(self.real_hardware_pending_items)
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "evidence_level": self.evidence_level,
            "hardware_executed": self.hardware_executed,
            "hardware_verified": self.hardware_verified,
            "real_hardware_pending_items": list(self.real_hardware_pending_items),
            "object_and_code_version": thaw_value(self.object_and_code_version),
            "dual_layer_limit_config": thaw_value(self.dual_layer_limit_config),
            "orchestration_log": [thaw_value(entry) for entry in self.orchestration_log],
            "applied_excitation_and_clamp": thaw_value(self.applied_excitation_and_clamp),
            "data_quality_and_identification_handoff": thaw_value(
                self.data_quality_and_identification_handoff
            ),
        }


@dataclass(frozen=True)
class ActiveCaptureRehearsalResult:
    """单条虚构事件预演的完整正交状态判定、评审单与报告契约。"""

    case_id: str
    title: str
    method: str
    algorithm_version: str
    replay_mode: bool
    request_status: RequestStatus
    firmware_status: FirmwareExecutionStatus
    measurement_status: MeasurementAvailabilityStatus
    verdict: ReviewVerdict
    verdict_label: str
    auto_retry_allowed: bool
    host_writeback_attempted: bool
    subsequent_stages_aborted: bool
    executable_probe_amplitude_allowed: bool
    invalid_writes_rejected_without_side_effect: bool
    hardware_call_attempted: bool
    hardware_call_blocked_reason: str | None
    hardware_verified: bool
    can_enter_identification: bool
    applied_input_only_enforced: bool
    reasons: tuple[str, ...]
    diagnostics: tuple[str, ...]
    review_sheet: ActiveCaptureReviewSheet
    report_contract: ActiveCaptureReportContract

    def __post_init__(self) -> None:
        """强制校验状态枚举以及无硬件调用、未知态零写回、未实机验证等安全不变量。"""
        _require_enum(self.request_status, VALID_REQUEST_STATUSES, "request_status")
        _require_enum(self.firmware_status, VALID_FIRMWARE_STATUSES, "firmware_status")
        _require_enum(self.measurement_status, VALID_MEASUREMENT_STATUSES, "measurement_status")
        _require_enum(self.verdict, VALID_REVIEW_VERDICTS, "verdict")
        if self.hardware_call_attempted:
            raise ValueError("桌面预演结果禁止发生任何硬件调用")
        if self.host_writeback_attempted:
            raise ValueError("桌面预演与未知状态下禁止向设备写回任何值")
        if self.hardware_verified:
            raise ValueError("桌面预演结果禁止标记为已实机通过")
        if not self.applied_input_only_enforced:
            raise ValueError("系统辨识入口必须强制仅使用实测 applied_input")
        object.__setattr__(self, "reasons", tuple(self.reasons))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "case_id": self.case_id,
            "title": self.title,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "replay_mode": self.replay_mode,
            "request_status": self.request_status,
            "request_status_label": REQUEST_STATUS_LABELS[self.request_status],
            "firmware_status": self.firmware_status,
            "firmware_status_label": FIRMWARE_STATUS_LABELS[self.firmware_status],
            "measurement_status": self.measurement_status,
            "measurement_status_label": MEASUREMENT_STATUS_LABELS[self.measurement_status],
            "verdict": self.verdict,
            "verdict_label": self.verdict_label,
            "auto_retry_allowed": self.auto_retry_allowed,
            "host_writeback_attempted": self.host_writeback_attempted,
            "subsequent_stages_aborted": self.subsequent_stages_aborted,
            "executable_probe_amplitude_allowed": self.executable_probe_amplitude_allowed,
            "invalid_writes_rejected_without_side_effect": (
                self.invalid_writes_rejected_without_side_effect
            ),
            "hardware_call_attempted": self.hardware_call_attempted,
            "hardware_call_blocked_reason": self.hardware_call_blocked_reason,
            "hardware_verified": self.hardware_verified,
            "can_enter_identification": self.can_enter_identification,
            "applied_input_only_enforced": self.applied_input_only_enforced,
            "reasons": list(self.reasons),
            "diagnostics": list(self.diagnostics),
            "review_sheet": self.review_sheet.to_dict(),
            "report_contract": self.report_contract.to_dict(),
        }


@dataclass(frozen=True)
class RehearsalExpectation:
    """单条预演用例的预期判定基线。"""

    request_status: RequestStatus
    firmware_status: FirmwareExecutionStatus
    measurement_status: MeasurementAvailabilityStatus
    verdict: ReviewVerdict
    auto_retry_allowed: bool
    subsequent_stages_aborted: bool
    can_enter_identification: bool
    required_reasons: tuple[str, ...] = ()
    executable_probe_amplitude_allowed: bool | None = None
    invalid_writes_rejected_without_side_effect: bool = True

    def __post_init__(self) -> None:
        """校验预期判定枚举与布尔约束。"""
        _require_enum(self.request_status, VALID_REQUEST_STATUSES, "request_status")
        _require_enum(self.firmware_status, VALID_FIRMWARE_STATUSES, "firmware_status")
        _require_enum(self.measurement_status, VALID_MEASUREMENT_STATUSES, "measurement_status")
        _require_enum(self.verdict, VALID_REVIEW_VERDICTS, "verdict")
        _require_bool(self.auto_retry_allowed, "auto_retry_allowed")
        _require_bool(self.subsequent_stages_aborted, "subsequent_stages_aborted")
        _require_bool(self.can_enter_identification, "can_enter_identification")
        _require_bool(
            self.invalid_writes_rejected_without_side_effect,
            "invalid_writes_rejected_without_side_effect",
        )
        if self.executable_probe_amplitude_allowed is not None:
            _require_bool(
                self.executable_probe_amplitude_allowed,
                "executable_probe_amplitude_allowed",
            )
        object.__setattr__(self, "required_reasons", tuple(self.required_reasons))


@dataclass(frozen=True)
class RehearsalCaseComparison:
    """逐例预演的预期判定与实际判定对照记录。"""

    scenario: FictionalCaptureScenario
    expected: RehearsalExpectation
    actual: ActiveCaptureRehearsalResult
    matched: bool
    mismatches: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的对照字典。"""
        return {
            "case_id": self.scenario.case_id,
            "title": self.scenario.title,
            "description": self.scenario.description,
            "matched": self.matched,
            "mismatches": list(self.mismatches),
            "expected": {
                "request_status": self.expected.request_status,
                "firmware_status": self.expected.firmware_status,
                "measurement_status": self.expected.measurement_status,
                "verdict": self.expected.verdict,
                "auto_retry_allowed": self.expected.auto_retry_allowed,
                "subsequent_stages_aborted": self.expected.subsequent_stages_aborted,
                "can_enter_identification": self.expected.can_enter_identification,
                "executable_probe_amplitude_allowed": (
                    self.expected.executable_probe_amplitude_allowed
                ),
                "invalid_writes_rejected_without_side_effect": (
                    self.expected.invalid_writes_rejected_without_side_effect
                ),
                "required_reasons": list(self.expected.required_reasons),
            },
            "actual": self.actual.to_dict(),
        }


def _check_firmware_prerequisites(
    contract: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """核验 MCU 侧固件预设、必需回执符号、硬限幅、锁存保护与单位/机械安全前提。"""
    if not contract.preset_present:
        _append_unique(reasons, "missing_firmware_preset")
        _append_unique(
            diagnostics,
            "未检测到经审查的受控激励固件预设，禁止裸写普通控制变量，仅允许补齐固件保护或人工采集。",
        )

    missing_symbols = [
        name
        for name in (
            "enable_symbol",
            "command_symbol",
            "sequence_symbol",
            "ack_sequence_symbol",
            "boot_generation_symbol",
            "applied_input_symbol",
            "status_flags_symbol",
        )
        if getattr(contract, name) is None
    ]
    if missing_symbols:
        _append_unique(reasons, "missing_firmware_contract_symbols")
        _append_unique(
            diagnostics, "固件安全契约缺少必需符号：" + ", ".join(missing_symbols) + "。"
        )

    if contract.input_unit is None:
        _append_unique(reasons, "unverified_input_unit")
        _append_unique(reasons, "executable_probe_amplitude_forbidden")
        _append_unique(
            diagnostics,
            "输入物理单位未核实，严禁凭变量名猜测单位，且严禁给出任何可执行试探幅值。",
        )

    if (
        contract.hard_min is None
        or contract.hard_max is None
        or contract.hard_min >= contract.hard_max
    ):
        _append_unique(reasons, "missing_or_invalid_hard_amplitude_limits")
        _append_unique(diagnostics, "缺少有效的 MCU 硬幅值上下限（需满足 hard_min < hard_max）。")

    if contract.hard_max_slew_rate is None or contract.hard_max_slew_rate <= 0.0:
        _append_unique(reasons, "missing_or_invalid_hard_slew_rate")
        _append_unique(diagnostics, "缺少有效的 MCU 变化率硬限幅（hard_max_slew_rate 须大于 0）。")

    _check_firmware_fallback_and_latch_contract(contract, reasons, diagnostics)
    _check_firmware_mechanical_and_estop(contract, reasons, diagnostics)


def _check_firmware_fallback_and_latch_contract(
    contract: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """核验固件本地超时回退、跨周期终态锁存、联锁保护与联锁禁用锁存契约。"""
    fallback_missing = (
        not contract.has_local_timeout_fallback
        or contract.hard_timeout_ms is None
        or contract.hard_timeout_ms <= 0.0
        or contract.safe_fallback_value is None
    )
    if fallback_missing:
        _append_unique(reasons, "missing_local_timeout_fallback")
        _append_unique(diagnostics, "固件未配置有效的本地超时自动回退安全态与回退目标值。")

    has_hard_bounds = (
        contract.hard_min is not None
        and contract.hard_max is not None
        and contract.hard_min < contract.hard_max
    )
    if (
        has_hard_bounds
        and contract.safe_fallback_value is not None
        and not (contract.hard_min <= contract.safe_fallback_value <= contract.hard_max)
    ):
        _append_unique(reasons, "safe_fallback_outside_hard_limits")
        _append_unique(diagnostics, "安全回退值 safe_fallback_value 落在 MCU 硬限幅区间之外。")

    if not contract.has_interlock_protection:
        _append_unique(reasons, "missing_interlock_protection")
        _append_unique(diagnostics, "固件缺少联锁停机保护机制。")

    if not contract.has_latched_terminal_state:
        _append_unique(reasons, "missing_latched_terminal_state")
        _append_unique(
            diagnostics,
            "固件未支持按 boot_generation + request_seq 跨周期锁存终态，低频轮询可能漏掉终态。",
        )

    if not contract.latched_disable_on_interlock_or_timeout:
        _append_unique(reasons, "missing_latched_disable_on_fault")
        _append_unique(
            diagnostics,
            "固件未在联锁或超时后锁存禁用态，联锁解除后可能误自动续跑旧激励。",
        )


def _check_firmware_mechanical_and_estop(
    contract: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """核验独立硬件急停及机械安全上下限。"""
    if contract.independent_estop is None:
        _append_unique(reasons, "missing_independent_estop")
        _append_unique(diagnostics, "未登记独立硬件急停方式，禁止开放主动激励。")

    has_mech_bounds = (
        contract.mechanical_min is not None
        and contract.mechanical_max is not None
        and contract.mechanical_min < contract.mechanical_max
    )
    if not has_mech_bounds:
        _append_unique(reasons, "unverified_mechanical_limits")
        _append_unique(reasons, "executable_probe_amplitude_forbidden")
        _append_unique(
            diagnostics,
            "机械安全上下限未核实，严禁给出任何可执行试探幅值或阶跃数值。",
        )
        return

    has_hard_bounds = (
        contract.hard_min is not None
        and contract.hard_max is not None
        and contract.hard_min < contract.hard_max
    )
    if has_hard_bounds and (
        contract.hard_min < contract.mechanical_min or contract.hard_max > contract.mechanical_max
    ):
        _append_unique(reasons, "hard_limits_exceed_mechanical_safety")
        _append_unique(diagnostics, "MCU 硬幅值限幅超出机械安全上下限，必须先收窄硬限幅。")


def _check_soft_limits(
    contract: FirmwareSafetyContract,
    soft: LabSoftLimits,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """核验 Lab 侧软限幅有效性、异常中止守卫及与硬限幅/机械上限的嵌套关系。"""
    has_soft_bounds = (
        soft.soft_min is not None and soft.soft_max is not None and soft.soft_min < soft.soft_max
    )
    if not has_soft_bounds:
        _append_unique(reasons, "missing_or_invalid_soft_limits")
        _append_unique(
            diagnostics, "Lab 脚本缺少有效的软幅值上下限（需满足 soft_min < soft_max）。"
        )

    if soft.soft_max_step_delta is None or soft.soft_max_step_delta <= 0.0:
        _append_unique(reasons, "missing_or_invalid_soft_step_delta")
        _append_unique(diagnostics, "Lab 脚本缺少有效的单步最大增量软限幅。")

    if soft.max_total_duration_s is None or soft.max_total_duration_s <= 0.0:
        _append_unique(reasons, "missing_or_invalid_max_duration")
        _append_unique(diagnostics, "Lab 脚本缺少有效的总时长上限。")

    if not soft.abort_on_timeout or not soft.abort_on_discontinuity:
        _append_unique(reasons, "missing_abort_guards")
        _append_unique(diagnostics, "Lab 编排脚本必须同时开启超时中止与断点中止保护。")

    if not has_soft_bounds:
        return

    if (
        contract.hard_min is not None
        and contract.hard_max is not None
        and (soft.soft_min < contract.hard_min or soft.soft_max > contract.hard_max)
    ):
        _append_unique(reasons, "soft_limits_exceed_hard_limits")
        _append_unique(
            diagnostics, "Lab 软幅值限幅超出了 MCU 硬幅值限幅范围，违背双层限幅嵌套规则。"
        )

    if (
        contract.mechanical_min is not None
        and contract.mechanical_max is not None
        and (soft.soft_min < contract.mechanical_min or soft.soft_max > contract.mechanical_max)
    ):
        _append_unique(reasons, "soft_limits_exceed_mechanical_limits")
        _append_unique(diagnostics, "Lab 软幅值限幅超出了机械安全上下限。")


def _check_single_stage_limits(
    stage: OrchestrationStage,
    prev_stage: OrchestrationStage | None,
    contract: FirmwareSafetyContract,
    soft: LabSoftLimits,
    target_tolerance: float,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """逐阶段核验目标幅值、变化率、单步增量与时间先后顺序是否符合双层限幅。"""
    val = stage.target_value
    if (
        contract.mechanical_min is not None
        and contract.mechanical_max is not None
        and not (contract.mechanical_min <= val <= contract.mechanical_max)
    ):
        _append_unique(reasons, "planned_command_exceeds_mechanical_limit")
        _append_unique(
            diagnostics,
            (
                f"阶段 {stage.stage} 的目标幅值 {val} 超出机械安全上限 "
                f"[{contract.mechanical_min}, {contract.mechanical_max}]，已拒绝并请调低幅值。"
            ),
        )

    if (
        contract.hard_min is not None
        and contract.hard_max is not None
        and not (contract.hard_min <= val <= contract.hard_max)
    ):
        _append_unique(reasons, "planned_command_exceeds_hard_limit")
        _append_unique(
            diagnostics,
            (
                f"阶段 {stage.stage} 的目标幅值 {val} 超出 MCU 硬限幅 [{contract.hard_min}, "
                f"{contract.hard_max}]，已拒绝并请调低幅值。"
            ),
        )

    if (
        soft.soft_min is not None
        and soft.soft_max is not None
        and not (soft.soft_min <= val <= soft.soft_max)
    ):
        _append_unique(reasons, "planned_command_exceeds_soft_limit")
        _append_unique(
            diagnostics,
            (
                f"阶段 {stage.stage} 的目标幅值 {val} 超出 Lab 软限幅 [{soft.soft_min}, "
                f"{soft.soft_max}]，已拒绝并请调低幅值。"
            ),
        )

    if (
        stage.planned_slew_rate is not None
        and contract.hard_max_slew_rate is not None
        and stage.planned_slew_rate > contract.hard_max_slew_rate + 1e-12
    ):
        _append_unique(reasons, "planned_slew_rate_exceeds_hard_limit")
        _append_unique(
            diagnostics,
            (
                f"阶段 {stage.stage} 计划变化率 {stage.planned_slew_rate:.6g} 超过 MCU 硬斜率上限 "
                f"{contract.hard_max_slew_rate:.6g}。"
            ),
        )

    if (
        stage.stage == "recovery"
        and contract.safe_fallback_value is not None
        and abs(val - contract.safe_fallback_value) > target_tolerance
    ):
        _append_unique(reasons, "planned_recovery_target_not_safe_baseline")
        _append_unique(
            diagnostics,
            (
                f"编排计划 recovery 阶段目标幅值 {val} 未回到安全基线 "
                f"{contract.safe_fallback_value}，禁止进入评审或执行。"
            ),
        )

    if prev_stage is None:
        return

    if stage.planned_start_s < prev_stage.planned_start_s + prev_stage.duration_s - 1e-9:
        _append_unique(reasons, "overlapping_orchestration_stages")
        _append_unique(diagnostics, f"编排阶段 {prev_stage.stage} 与 {stage.stage} 存在时间重叠。")

    step_delta = abs(val - prev_stage.target_value)
    if soft.soft_max_step_delta is not None and step_delta > soft.soft_max_step_delta + 1e-12:
        _append_unique(reasons, "planned_step_exceeds_soft_step_delta")
        _append_unique(
            diagnostics,
            (
                f"阶段 {prev_stage.stage} -> {stage.stage} 单步增量 {step_delta:.6g} "
                f"超过软单步上限 {soft.soft_max_step_delta:.6g}。"
            ),
        )


def _check_orchestration_plan(
    contract: FirmwareSafetyContract,
    plan: OrchestrationPlan,
    expected_limits_digest: str,
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """核验编排阶段完整性、必选采样通道、总时长、双层限幅与限幅摘要一致性。"""
    if plan.limits_digest is not None and plan.limits_digest != expected_limits_digest:
        _append_unique(reasons, "plan_limits_digest_mismatch")
        _append_unique(
            diagnostics, "编排方案声明的 limits_digest 与当前双层限幅配置实际摘要不一致。"
        )

    present_stages = {stage.stage for stage in plan.stages}
    if len(present_stages) != len(plan.stages):
        _append_unique(reasons, "duplicate_orchestration_stage")
        _append_unique(diagnostics, "编排计划包含重复阶段定义，每个阶段类型至多声明一次。")

    stage_ranks = [CANONICAL_STAGE_ORDER[stage.stage] for stage in plan.stages]
    if stage_ranks != sorted(stage_ranks):
        _append_unique(reasons, "orchestration_stage_order_invalid")
        _append_unique(
            diagnostics,
            (
                "编排计划阶段顺序不符合规范 "
                "baseline → probe_step → excitation → (settling) → recovery。"
            ),
        )

    missing_stages = sorted(REQUIRED_STAGES - present_stages)
    if missing_stages:
        _append_unique(reasons, "missing_required_orchestration_stages")
        _append_unique(
            diagnostics, "边读边写时序编排缺少必需阶段：" + ", ".join(missing_stages) + "。"
        )

    missing_channels = sorted(REQUIRED_CHANNEL_ROLES - set(plan.required_channels))
    if missing_channels:
        _append_unique(reasons, "missing_required_sampling_channels")
        _append_unique(
            diagnostics, "编排采样配置缺少必需通道：" + ", ".join(missing_channels) + "。"
        )

    prev_stage: OrchestrationStage | None = None
    for stage in plan.stages:
        _check_single_stage_limits(
            stage,
            prev_stage,
            contract,
            plan.soft_limits,
            plan.target_value_tolerance,
            reasons,
            diagnostics,
        )
        prev_stage = stage

    if not plan.stages:
        return

    if plan.stages[-1].stage != "recovery":
        _append_unique(reasons, "recovery_must_be_final_stage")
        _append_unique(
            diagnostics,
            (
                "编排计划的最终阶段必须为 recovery 以恢复安全基线并锁存终态，当前最终阶段为 "
                f"{plan.stages[-1].stage}。"
            ),
        )

    total_end_s = max(stage.planned_start_s + stage.duration_s for stage in plan.stages)
    max_duration = plan.soft_limits.max_total_duration_s
    if max_duration is not None and total_end_s > max_duration + 1e-9:
        _append_unique(reasons, "planned_duration_exceeds_max_total")
        _append_unique(
            diagnostics,
            f"编排计划总时长 {total_end_s:.6g} s 超出软上限 {max_duration:.6g} s。",
        )


def _check_confirmation_binding(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """校验单次人工确认是否有效未过期且完整绑定工程、会话、启动代次及三类摘要。"""
    auth = scenario.authorization
    if not auth.human_confirmed:
        return False

    valid = True
    if auth.confirmation_expired:
        valid = False
        _append_unique(reasons, "confirmation_expired")
        _append_unique(diagnostics, "单次人工确认已过期，原确认失效，须重新人工确认。")

    if auth.session_ended:
        valid = False
        _append_unique(reasons, "confirmation_invalidated_by_session_end")
        _append_unique(diagnostics, "原硬件会话已结束，单次人工确认自动失效，须重新人工确认。")

    if auth.invalidated_by_timeout_or_reboot:
        valid = False
        _append_unique(reasons, "confirmation_invalidated_by_timeout_or_reboot")
        _append_unique(
            diagnostics, "发生超时或设备重启后原单次确认失效，须由现场人员核实并重新确认。"
        )

    checks = (
        ("confirmed_by", auth.confirmed_by is not None),
        ("independent_preview_completed", auth.independent_preview_completed),
        ("project_id", auth.bound_project_id == scenario.plan.project_id),
        (
            "session_id",
            scenario.session_id is not None and auth.bound_session_id == scenario.session_id,
        ),
        (
            "boot_generation",
            scenario.initial_boot_generation is not None
            and auth.bound_boot_generation == scenario.initial_boot_generation,
        ),
        (
            "patch_digest",
            scenario.firmware_contract.patch_digest is not None
            and auth.bound_patch_digest == scenario.firmware_contract.patch_digest,
        ),
        (
            "script_digest",
            scenario.plan.script_digest is not None
            and auth.bound_script_digest == scenario.plan.script_digest,
        ),
        ("limits_digest", auth.bound_limits_digest == limits_digest),
    )
    mismatched = [name for name, ok in checks if not ok]
    if mismatched:
        valid = False
        _append_unique(reasons, "confirmation_binding_mismatch")
        _append_unique(
            diagnostics,
            "单次人工确认绑定失配或缺失（"
            + ", ".join(mismatched)
            + "），原确认失效，须重新人工确认。",
        )
    return valid


def _find_planned_stage(
    plan: OrchestrationPlan,
    stage_kind: CaptureStageKind,
) -> tuple[int, OrchestrationStage] | None:
    """按阶段名称在编排计划中定位对应阶段及其索引。"""
    for idx, stage in enumerate(plan.stages):
        if stage.stage == stage_kind:
            return idx, stage
    return None


def _initial_baseline_target(scenario: FictionalCaptureScenario) -> float | None:
    """读取基线阶段目标值（缺失时回退固件安全基线值），用于核算首笔写入单步增量。"""
    found = _find_planned_stage(scenario.plan, "baseline")
    if found is not None:
        return found[1].target_value
    return scenario.firmware_contract.safe_fallback_value


def _check_write_plan_and_timing(
    event: WriteRequestEvent,
    prev_stage_idx: int | None,
    prev_target: float | None,
    prev_requested_at_s: float | None,
    scenario: FictionalCaptureScenario,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[bool, int | None]:
    """核验写入事件的阶段顺序、计划时间窗口、总时长上限、目标幅值与相邻单步/斜率。"""
    plan = scenario.plan
    fw = scenario.firmware_contract
    soft = plan.soft_limits
    invalid = False
    matched_idx: int | None = None

    found = _find_planned_stage(plan, event.stage)
    if found is None:
        invalid = True
        _append_unique(reasons, "write_stage_not_in_plan")
        _append_unique(diagnostics, f"写入阶段 {event.stage} 未在编排计划中声明，已拒绝。")
    else:
        matched_idx, planned_stage = found
        if prev_stage_idx is not None and matched_idx < prev_stage_idx:
            invalid = True
            _append_unique(reasons, "write_stage_order_mismatch")
            _append_unique(
                diagnostics,
                f"写入阶段 {event.stage} 顺序早于前序阶段，违背编排计划阶段顺序。",
            )
        if abs(event.target_value - planned_stage.target_value) > plan.target_value_tolerance:
            invalid = True
            _append_unique(reasons, "write_target_mismatch_plan")
            _append_unique(
                diagnostics,
                (
                    f"阶段 {event.stage} 写入目标 {event.target_value} 与计划目标 "
                    f"{planned_stage.target_value} 不一致，禁止进入辨识。"
                ),
            )
        invalid = (
            _check_write_time_window(event, planned_stage, plan, reasons, diagnostics) or invalid
        )

    if (
        event.stage == "recovery"
        and fw.safe_fallback_value is not None
        and abs(event.target_value - fw.safe_fallback_value) > plan.target_value_tolerance
    ):
        invalid = True
        _append_unique(reasons, "recovery_target_not_safe_baseline")
        _append_unique(
            diagnostics,
            (
                f"recovery 阶段写入目标 {event.target_value} 未回到安全基线 "
                f"{fw.safe_fallback_value}，禁止进入辨识。"
            ),
        )

    invalid = (
        _check_write_timestamp_order(event, prev_requested_at_s, reasons, diagnostics) or invalid
    )

    if prev_target is not None:
        step_delta = abs(event.target_value - prev_target)
        if soft.soft_max_step_delta is not None and step_delta > soft.soft_max_step_delta + 1e-12:
            invalid = True
            _append_unique(reasons, "runtime_step_exceeds_soft_step_delta")
            _append_unique(
                diagnostics,
                f"序号 {event.request_seq} 相邻写入单步变化 {step_delta:.6g}（{prev_target} "
                f"-> {event.target_value}）"
                f"超过软单步上限 {soft.soft_max_step_delta:.6g}，已拒绝。",
            )
        invalid = (
            _check_inter_write_slew_rate(
                event, step_delta, prev_requested_at_s, fw, reasons, diagnostics
            )
            or invalid
        )

    return invalid, matched_idx


def _check_write_timestamp_order(
    event: WriteRequestEvent,
    prev_requested_at_s: float | None,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """核验相邻写入时刻严格递增，拦截逆序或零间隔同时刻写入。"""
    if prev_requested_at_s is None or event.requested_at_s is None:
        return False
    if event.requested_at_s < prev_requested_at_s - 1e-12:
        _append_unique(reasons, "write_timestamp_out_of_order")
        _append_unique(
            diagnostics,
            (
                f"写入序号 {event.request_seq} 时刻 {event.requested_at_s}s 早于前序写入 "
                f"{prev_requested_at_s}s。"
            ),
        )
        return True
    if abs(event.requested_at_s - prev_requested_at_s) <= 1e-12:
        _append_unique(reasons, "zero_interval_consecutive_writes")
        _append_unique(
            diagnostics,
            (
                f"写入序号 {event.request_seq} 与前序写入处于同一时刻 "
                f"{event.requested_at_s}s，违反严格递增时序要求。"
            ),
        )
        return True
    return False


def _check_write_time_window(
    event: WriteRequestEvent,
    planned_stage: OrchestrationStage,
    plan: OrchestrationPlan,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """核验写入时刻存在且落在计划阶段窗口（含合法抖动容差）及总时长上限内。"""
    if event.requested_at_s is None:
        _append_unique(reasons, "missing_write_timestamp")
        _append_unique(
            diagnostics,
            (
                f"阶段 {event.stage}（seq={event.request_seq}）缺少写入时刻 requested_at_s，"
                "无法核验计划窗口、顺序与硬斜率，禁止进入系统辨识。"
            ),
        )
        return True
    invalid = False
    tol = plan.stage_timing_tolerance_s
    win_start = max(0.0, planned_stage.planned_start_s - tol)
    win_end = planned_stage.planned_start_s + planned_stage.duration_s + tol
    if not (win_start - 1e-12 <= event.requested_at_s <= win_end + 1e-12):
        invalid = True
        _append_unique(reasons, "write_outside_stage_timing_window")
        _append_unique(
            diagnostics,
            (
                f"阶段 {event.stage} 写入时刻 {event.requested_at_s}s 超出计划窗口 "
                f"[{win_start:.3g}s, {win_end:.3g}s]。"
            ),
        )

    plan_end_s = max(st.planned_start_s + st.duration_s for st in plan.stages)
    max_dur = plan.soft_limits.max_total_duration_s
    effective_max = min(plan_end_s + tol, max_dur) if max_dur is not None else (plan_end_s + tol)
    if event.requested_at_s > effective_max + 1e-12:
        invalid = True
        _append_unique(reasons, "write_exceeds_max_total_duration")
        _append_unique(
            diagnostics,
            f"写入时刻 {event.requested_at_s}s 超出允许总时长上限 {effective_max:.3g}s。",
        )
    return invalid


def _check_inter_write_slew_rate(
    event: WriteRequestEvent,
    step_delta: float,
    prev_requested_at_s: float | None,
    fw: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """按相邻写入时间间隔核验等效变化率是否超过 MCU 硬斜率上限（含零间隔/负间隔拦截）。"""
    if prev_requested_at_s is None or event.requested_at_s is None:
        return False
    dt = event.requested_at_s - prev_requested_at_s
    if dt <= 0.0:
        if step_delta > 1e-12:
            _append_unique(reasons, "zero_or_negative_interval_slew_violation")
            _append_unique(reasons, "runtime_write_exceeds_hard_slew_rate")
            _append_unique(
                diagnostics,
                (
                    f"序号 {event.request_seq} 与前序写入时间间隔 {dt:.6g}s <= 0 "
                    f"且幅值变化 {step_delta:.6g}，瞬时变化率超出 MCU 硬斜率上限。"
                ),
            )
            return True
        return False
    if fw.hard_max_slew_rate is None:
        return False
    avg_slew = step_delta / dt
    if avg_slew > fw.hard_max_slew_rate + 1e-12:
        _append_unique(reasons, "runtime_write_exceeds_hard_slew_rate")
        _append_unique(
            diagnostics,
            (
                f"序号 {event.request_seq} 相邻写入等效变化率 {avg_slew:.6g} 超过 MCU 硬斜率上限 "
                f"{fw.hard_max_slew_rate:.6g}。"
            ),
        )
        return True
    return False


def _check_single_write_event_validity(
    event: WriteRequestEvent,
    prev_seq: int | None,
    seen_seq_targets: dict[int, float],
    scenario: FictionalCaptureScenario,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """核验单条写入事件是否触碰代次、序号唯一/单调、重复序号换值、使能态或双层限幅边界。"""
    fw = scenario.firmware_contract
    soft = scenario.plan.soft_limits
    auth = scenario.authorization
    invalid = False

    if event.stage == "baseline":
        invalid = True
        _append_unique(reasons, "write_during_readonly_baseline_forbidden")
        _append_unique(
            diagnostics,
            (
                f"baseline 阶段仅允许只读连续采样，禁止发起写入（seq={event.request_seq}），"
                "已拒绝进入系统辨识。"
            ),
        )

    mismatch_initial = (
        scenario.initial_boot_generation is not None
        and event.expected_boot_generation != scenario.initial_boot_generation
    )
    mismatch_bound = (
        auth.bound_boot_generation is not None
        and event.expected_boot_generation != auth.bound_boot_generation
    )
    if mismatch_initial or mismatch_bound:
        invalid = True
        _append_unique(reasons, "write_boot_generation_mismatch")
        _append_unique(
            diagnostics,
            (
                f"写入序号 {event.request_seq} 的期望启动代次 {event.expected_boot_generation} "
                f"与授权/初始代次（bound={auth.bound_boot_generation}, "
                f"initial={scenario.initial_boot_generation}）不匹配，已拒绝且无副作用。"
            ),
        )

    if event.request_seq in seen_seq_targets:
        invalid = True
        _append_unique(reasons, "duplicate_request_seq_reuse")
        _append_unique(
            diagnostics,
            (
                f"写入请求复用已出现过的序号 request_seq={event.request_seq}，"
                "禁止由单条回执覆盖多次写入，已判无效并中止。"
            ),
        )
        if (
            abs(event.target_value - seen_seq_targets[event.request_seq])
            > scenario.plan.target_value_tolerance
        ):
            _append_unique(reasons, "same_seq_mutated_command_rejected")
            _append_unique(
                diagnostics,
                f"重复序号 request_seq={event.request_seq} 试图将目标值从 "
                f"{seen_seq_targets[event.request_seq]} "
                f"篡改为 {event.target_value}，固件须保持已接受值并拒绝换值。",
            )

    if prev_seq is not None and event.request_seq <= prev_seq:
        invalid = True
        _append_unique(reasons, "stale_or_out_of_order_request_seq")
        _append_unique(
            diagnostics,
            (
                f"写入序号 {event.request_seq} 不大于先前序号 {prev_seq}（旧序号或乱序序号），"
                "已拒绝且无副作用。"
            ),
        )

    if not event.enable_active:
        invalid = True
        _append_unique(reasons, "write_while_disabled_or_latched")
        _append_unique(
            diagnostics,
            f"激励通道未使能或处于锁存禁用态，序号 {event.request_seq} 写入已拒绝且无副作用。",
        )

    if event.resume_after_interlock_clear:
        invalid = True
        _append_unique(reasons, "interlock_clear_auto_resume_forbidden")
        _append_unique(
            diagnostics,
            (
                f"联锁解除后禁止自动续跑旧激励（序号 {event.request_seq}），须清除旧请求、"
                "人工重新确认并使用严格递增新序号。"
            ),
        )

    exceeded_mech = (
        fw.mechanical_min is not None
        and fw.mechanical_max is not None
        and not (fw.mechanical_min <= event.target_value <= fw.mechanical_max)
    )
    exceeded_hard = (
        fw.hard_min is not None
        and fw.hard_max is not None
        and not (fw.hard_min <= event.target_value <= fw.hard_max)
    )
    exceeded_soft = (
        soft.soft_min is not None
        and soft.soft_max is not None
        and not (soft.soft_min <= event.target_value <= soft.soft_max)
    )
    if exceeded_mech or exceeded_hard or exceeded_soft:
        invalid = True
        _append_unique(reasons, "runtime_write_exceeds_dual_layer_limits")
        _append_unique(
            diagnostics,
            (
                f"序号 {event.request_seq} 的写入目标 {event.target_value} "
                "超出双层限幅或机械安全边界，已拒绝且无副作用。"
            ),
        )

    if (
        event.slew_rate_requested is not None
        and fw.hard_max_slew_rate is not None
        and event.slew_rate_requested > fw.hard_max_slew_rate + 1e-12
    ):
        invalid = True
        _append_unique(reasons, "runtime_write_exceeds_hard_slew_rate")
        _append_unique(
            diagnostics,
            (
                f"序号 {event.request_seq} 的请求变化率 {event.slew_rate_requested:.6g} "
                f"超过硬斜率上限 {fw.hard_max_slew_rate:.6g}，已拒绝且无副作用。"
            ),
        )

    return invalid


def _check_invalid_write_boundaries(
    scenario: FictionalCaptureScenario,
    confirmation_valid: bool,
    reasons: list[str],
    diagnostics: list[str],
) -> bool:
    """逐条校验无效写入边界、计划时序一致性，并核实无效写入是否全部无副作用拒绝。"""
    no_side_effect = True
    prev_seq: int | None = None
    prev_stage_idx: int | None = None
    prev_target = _initial_baseline_target(scenario)
    prev_requested_at_s: float | None = None
    seen_seq_targets: dict[int, float] = {}

    for event in scenario.write_events:
        if event.outcome == "not_sent":
            continue
        event_invalid = _check_single_write_event_validity(
            event, prev_seq, seen_seq_targets, scenario, reasons, diagnostics
        )
        timing_invalid, matched_idx = _check_write_plan_and_timing(
            event, prev_stage_idx, prev_target, prev_requested_at_s, scenario, reasons, diagnostics
        )
        if (
            not confirmation_valid or event_invalid or timing_invalid
        ) and event.side_effect_applied:
            no_side_effect = False
            _append_unique(reasons, "invalid_write_had_side_effect")
            _append_unique(
                diagnostics,
                f"序号 {event.request_seq} 属于无效写入却产生了副作用，违背无效写入零副作用边界。",
            )
        seen_seq_targets.setdefault(event.request_seq, event.target_value)
        prev_seq = event.request_seq
        prev_stage_idx = matched_idx if matched_idx is not None else prev_stage_idx
        prev_target = event.target_value
        prev_requested_at_s = (
            event.requested_at_s if event.requested_at_s is not None else prev_requested_at_s
        )
    return no_side_effect


def _evaluate_request_dimension(
    write_events: Sequence[WriteRequestEvent],
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[RequestStatus, bool]:
    """根据写入请求事件独立判定编排写入请求状态及是否触发后续阶段中止。"""
    outcomes = {event.outcome for event in write_events}
    if "timed_out" in outcomes or "disconnected" in outcomes:
        _append_unique(reasons, "write_timeout_or_disconnect_unknown")
        _append_unique(
            diagnostics,
            (
                "边读边写期间出现写入超时或连接中断，请求状态未知，已立即中止后续编排、"
                "禁止写回任何值且禁止自动重发，仅依赖 MCU 本地超时回退。"
            ),
        )
        return "unknown", True

    if "cancelled" in outcomes:
        _append_unique(reasons, "write_request_cancelled")
        _append_unique(diagnostics, "编排写入已被人工或守卫中止，停止后续阶段且禁止自动重发。")
        return "aborted", True

    if "rejected" in outcomes:
        _append_unique(reasons, "write_request_rejected")
        _append_unique(diagnostics, "无效写入请求已被拦截拒绝且未产生设备副作用。")
        return "rejected", True

    if "acknowledged" in outcomes:
        return "submitted", False

    return "not_submitted", False


def _allowed_boot_generations(scenario: FictionalCaptureScenario) -> set[int]:
    """计算当前场景允许的启动代次集合，授权代次与初始代次同时存在时取交集。"""
    bound = scenario.authorization.bound_boot_generation
    initial = scenario.initial_boot_generation
    if bound is not None and initial is not None:
        return {bound} & {initial}
    if bound is not None:
        return {bound}
    if initial is not None:
        return {initial}
    return set()


def _match_firmware_receipts(
    scenario: FictionalCaptureScenario,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[
    tuple[FirmwareReceiptEvent, ...],
    tuple[FirmwareReceiptEvent, ...],
    tuple[WriteRequestEvent, ...],
]:
    """按授权启动代次与活动写入序号严格匹配固件回执，识别重启代次不匹配与序号错位。"""
    active_events = tuple(ev for ev in scenario.write_events if ev.outcome in ACTIVE_WRITE_OUTCOMES)
    allowed_gens = _allowed_boot_generations(scenario)
    active_keys = {
        (ev.expected_boot_generation, ev.request_seq)
        for ev in active_events
        if not allowed_gens or ev.expected_boot_generation in allowed_gens
    }
    expected_generations = allowed_gens or {ev.expected_boot_generation for ev in active_events}

    matched: list[FirmwareReceiptEvent] = []
    mismatched_gen: list[FirmwareReceiptEvent] = []
    for receipt in scenario.firmware_receipts:
        if expected_generations and receipt.boot_generation not in expected_generations:
            mismatched_gen.append(receipt)
            _append_unique(reasons, "firmware_boot_generation_mismatch")
            _append_unique(
                diagnostics,
                f"收到非授权/不同启动代次（boot_generation={receipt.boot_generation}）的固件回执，拒绝视为原请求完成、禁止写回且禁止自动重发。",
            )
            continue
        if (
            receipt.ack_seq is not None
            and (receipt.boot_generation, receipt.ack_seq) in active_keys
        ):
            matched.append(receipt)
            continue
        _append_unique(reasons, "firmware_ack_sequence_mismatch")
        _append_unique(
            diagnostics,
            (
                f"固件回执序号 ack_seq={receipt.ack_seq!r} 未匹配任何合法活动写入请求，"
                "不能作为当前请求执行证明。"
            ),
        )

    return tuple(matched), tuple(mismatched_gen), active_events


def _record_latch_and_interlock_observations(
    matched_receipts: Sequence[FirmwareReceiptEvent],
    reasons: list[str],
    diagnostics: list[str],
) -> None:
    """记录跨周期终态锁存留存及联锁解除后未自动续跑的核验结论。"""
    if any(r.terminal_state_latched and r.observed_after_ticks > 0 for r in matched_receipts):
        _append_unique(reasons, "terminal_state_latched_across_ticks")
        _append_unique(
            diagnostics,
            (
                "固件终态已按 boot_generation + request_seq 跨周期锁存，"
                "低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。"
            ),
        )

    if any(r.auto_resumed_after_interlock_clear for r in matched_receipts):
        _append_unique(reasons, "firmware_auto_resumed_after_interlock_clear")
        _append_unique(
            diagnostics, "检测到联锁解除后固件自动续跑旧激励，严重违反联锁禁用锁存红线。"
        )
    elif any(r.interlock_cleared_after_fault for r in matched_receipts):
        _append_unique(reasons, "interlock_cleared_remained_latched_disabled")
        _append_unique(
            diagnostics,
            "硬件联锁解除后固件保持锁存禁用态，未自动续跑旧命令，等待人工重新确认与新请求序号。",
        )


def _evaluate_terminal_completion(
    active_events: Sequence[WriteRequestEvent],
    matched_receipts: Sequence[FirmwareReceiptEvent],
    has_clamp: bool,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[FirmwareExecutionStatus, bool]:
    """仅当 recovery 为最终活动阶段且最终请求序号具备终态回执时，才允许判定已完成。"""
    final_event = active_events[-1]
    final_key = (final_event.expected_boot_generation, final_event.request_seq)

    latest_by_key: dict[tuple[int, int], FirmwareReceiptEvent] = {}
    for receipt in matched_receipts:
        if receipt.ack_seq is not None:
            latest_by_key[(receipt.boot_generation, receipt.ack_seq)] = receipt

    non_final_terminal = any(
        key != final_key
        and receipt.terminal_confirmed
        and receipt.reported_state in ("completed", "clamped_completed")
        for key, receipt in latest_by_key.items()
    )
    final_receipt = latest_by_key.get(final_key)
    final_is_terminal = (
        final_receipt is not None
        and final_receipt.terminal_confirmed
        and final_receipt.reported_state in ("completed", "clamped_completed")
    )

    if non_final_terminal:
        _append_unique(reasons, "premature_or_non_final_terminal_receipt")
        _append_unique(
            diagnostics,
            (
                f"非最终请求已提前报告完成而后续阶段仍在推进（最终阶段 {final_event.stage}，"
                f"seq={final_event.request_seq}），不得判定已完成或进入辨识。"
            ),
        )

    if not final_is_terminal:
        _append_unique(reasons, "final_stage_not_terminally_confirmed")
        _append_unique(reasons, "missing_firmware_terminal_confirmation")
        _append_unique(
            diagnostics,
            (
                "最终请求 "
                f"{final_event.stage}（seq={final_event.request_seq}）缺少固件终态完成确认，"
                "不得视为实验完成或自动发起下一次激励。"
            ),
        )
        return ("clamped" if has_clamp else "tracking"), True

    if non_final_terminal:
        return "unconfirmed", True

    if final_event.stage != "recovery" or not any(ev.stage == "recovery" for ev in active_events):
        _append_unique(reasons, "missing_recovery_stage_execution")
        _append_unique(
            diagnostics,
            (
                "缺少 recovery 恢复阶段写入或最终完成阶段非 recovery（当前为 "
                f"{final_event.stage}），不得判定已完成或进入辨识。"
            ),
        )
        return "unconfirmed", True

    executed_stages = {ev.stage for ev in active_events}
    missing_write_stages = [st for st in REQUIRED_WRITE_STAGES if st not in executed_stages]
    if missing_write_stages:
        _append_unique(reasons, "missing_required_write_stage")
        _append_unique(
            diagnostics,
            "实际活动写入跳过了必需编排阶段："
            + ", ".join(missing_write_stages)
            + "，不得判定已完成或进入辨识。",
        )
        return "unconfirmed", True

    if (
        final_receipt is None
        or not final_receipt.terminal_state_latched
        or final_receipt.observed_after_ticks <= 0
    ):
        _append_unique(reasons, "missing_terminal_latch_persistence_evidence")
        _append_unique(
            diagnostics,
            (
                "最终 recovery 终态回执缺少跨周期锁存留存证据"
                "（须满足 terminal_state_latched=True 且 observed_after_ticks > 0），"
                "无法证明低频读取不会被 disabled 覆盖，禁止进入辨识。"
            ),
        )
        return "unconfirmed", True

    if has_clamp:
        _append_unique(reasons, "firmware_hard_clamp_engaged")
        _append_unique(
            diagnostics,
            (
                "执行期间触发 MCU 硬限幅并在 recovery 最终阶段正常锁存终态，"
                "须记录偏差且仅允许用实测 applied_input 进入辨识。"
            ),
        )
        return "clamped_completed", False
    return "completed", False


def _evaluate_firmware_dimension(
    write_events: Sequence[WriteRequestEvent],
    matched_receipts: Sequence[FirmwareReceiptEvent],
    active_events: Sequence[WriteRequestEvent],
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[FirmwareExecutionStatus, bool]:
    """仅依据同授权代次、唯一递增序号匹配的固件回执判定固件执行、限幅与锁存终态。"""
    if not active_events:
        return "disabled", False

    active_seqs = [ev.request_seq for ev in active_events]
    if len(set(active_seqs)) != len(active_seqs) or active_seqs != sorted(active_seqs):
        _append_unique(reasons, "duplicate_request_seq_reuse")
        _append_unique(
            diagnostics,
            (
                "活动写入请求存在重复或乱序 request_seq，拒绝使用去重集合放行回执，"
                "固件执行状态判为未确认并中止。"
            ),
        )
        return "unconfirmed", True

    if not matched_receipts:
        if any(ev.ram_readback_matched for ev in write_events):
            _append_unique(reasons, "ram_readback_without_firmware_receipt")
            _append_unique(
                diagnostics,
                (
                    "仅有 RAM 写入读回而无同启动代次同序号的固件执行回执，"
                    "不能证明控制回路已接受或生效，禁止写回、不推断运行且禁止重发。"
                ),
            )
        else:
            _append_unique(reasons, "missing_firmware_execution_receipt")
            _append_unique(
                diagnostics, "缺少与写入请求匹配的固件执行回执，固件执行状态未知，禁止写回与重发。"
            )
        return "unconfirmed", True

    _record_latch_and_interlock_observations(matched_receipts, reasons, diagnostics)

    if any(
        r.interlock_fault_triggered or r.reported_state == "fault_interlock"
        for r in matched_receipts
    ):
        _append_unique(reasons, "firmware_interlock_fault_triggered")
        _append_unique(diagnostics, "固件已触发故障联锁并锁存禁用态，中止后续编排且禁止自动重发。")
        return "fault_interlock", True

    if any(
        r.timeout_fallback_triggered or r.reported_state == "timeout_fallback"
        for r in matched_receipts
    ):
        _append_unique(reasons, "firmware_timeout_fallback_triggered")
        _append_unique(
            diagnostics,
            "固件本地超时保护已触发并自动回退安全基线、锁存终态，中止后续编排且禁止自动重发。",
        )
        return "timeout_fallback", True

    active_keys = {(ev.expected_boot_generation, ev.request_seq) for ev in active_events}
    matched_keys = {
        (r.boot_generation, r.ack_seq) for r in matched_receipts if r.ack_seq is not None
    }
    if not active_keys.issubset(matched_keys):
        _append_unique(reasons, "partial_firmware_receipts_missing")
        _append_unique(
            diagnostics,
            "部分活动写入请求缺少匹配的固件执行回执，执行状态未知，禁止写回与自动重发。",
        )
        return "unconfirmed", True

    has_clamp = any(
        r.clamp_triggered or r.reported_state in ("clamped", "clamped_completed")
        for r in matched_receipts
    )
    return _evaluate_terminal_completion(
        active_events, matched_receipts, has_clamp, reasons, diagnostics
    )


def _check_measurement_coverage(
    measurement: MeasurementEvidence,
    reasons: list[str],
    diagnostics: list[str],
) -> MeasurementAvailabilityStatus | None:
    """核验采样覆盖率判据及与断点/缺失区间声明的一致性。"""
    cov = measurement.coverage
    if cov is None:
        _append_unique(reasons, "missing_coverage_evidence")
        _append_unique(
            diagnostics, "采样覆盖率缺失或不可计算，无法确认记录完整性，禁止进入系统辨识。"
        )
        return "insufficient_coverage"

    if cov <= 0.0:
        _append_unique(reasons, "zero_measurement_coverage")
        _append_unique(diagnostics, "采样覆盖率为 0，无有效测量覆盖，禁止进入系统辨识。")
        return "insufficient_coverage"

    has_gap_declared = measurement.discontinuous or bool(measurement.missing_intervals)
    if cov < 1.0 - 1e-12 and not has_gap_declared:
        _append_unique(reasons, "unexplained_partial_coverage")
        _append_unique(
            diagnostics,
            (
                f"采样覆盖率为 {cov:.4g}（< 1.0）但未声明断点或缺失区间，"
                "无法解释的丢样不得推定无缺失，禁止进入系统辨识。"
            ),
        )

    if cov < measurement.min_required_coverage - 1e-12:
        _append_unique(reasons, "coverage_below_threshold")
        _append_unique(
            diagnostics,
            (
                f"采样覆盖率 {cov:.4g} 低于最低阈值 {measurement.min_required_coverage:.4g}，"
                "禁止进入系统辨识。"
            ),
        )

    if cov >= 1.0 - 1e-12 and has_gap_declared:
        _append_unique(reasons, "coverage_inconsistent_with_missing_intervals")
        _append_unique(
            diagnostics,
            "采样覆盖率声明为 1.0 但同时存在断点或缺失区间，证据矛盾，禁止进入系统辨识。",
        )
        return "discontinuous"

    if cov < 1.0 - 1e-12:
        return "insufficient_coverage"
    return None


def _check_measurement_units(
    measurement: MeasurementEvidence,
    firmware_contract: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> MeasurementAvailabilityStatus | None:
    """核验实测快照通道单位完整且实际输入单位与固件安全契约声明一致。"""
    units = measurement.channel_units_snapshot
    applied_unit = units.get("applied_input")
    output_unit = units.get("measured_output")
    contract_unit = firmware_contract.input_unit
    has_error = False

    if applied_unit is None or applied_unit == UNVERIFIED_FIELD_MARKER:
        has_error = True
        _append_unique(reasons, "missing_or_unverified_applied_input_unit")
        _append_unique(
            diagnostics, "测量快照缺少或未核实 applied_input 物理单位，禁止进入系统辨识。"
        )

    if output_unit is None or output_unit == UNVERIFIED_FIELD_MARKER:
        has_error = True
        _append_unique(reasons, "missing_or_unverified_measured_output_unit")
        _append_unique(
            diagnostics, "测量快照缺少或未核实 measured_output 物理单位，禁止进入系统辨识。"
        )

    if contract_unit is None or contract_unit == UNVERIFIED_FIELD_MARKER:
        has_error = True
        _append_unique(reasons, "unverified_contract_input_unit")
        _append_unique(
            diagnostics, "固件契约输入单位未核实，无法校验测量快照量纲一致性，禁止进入系统辨识。"
        )
    elif (
        applied_unit is not None
        and applied_unit != UNVERIFIED_FIELD_MARKER
        and applied_unit != contract_unit
    ):
        has_error = True
        _append_unique(reasons, "applied_input_unit_conflict")
        _append_unique(
            diagnostics,
            (
                f"实测快照 applied_input 单位 {applied_unit!r} 与固件契约声明单位 "
                f"{contract_unit!r} 冲突，禁止进入系统辨识。"
            ),
        )

    return "unit_mismatch" if has_error else None


def _evaluate_measurement_dimension(
    measurement: MeasurementEvidence,
    firmware_contract: FirmwareSafetyContract,
    reasons: list[str],
    diagnostics: list[str],
) -> MeasurementAvailabilityStatus:
    """独立核验采样测量可用性、覆盖率判据与量纲一致性（写入与重放两路径共用）。"""
    if not measurement.measurement_started:
        return "not_started"

    primary: MeasurementAvailabilityStatus | None = None

    if not measurement.applied_input_recorded:
        primary = "missing_applied_input"
        _append_unique(reasons, "missing_applied_input_channel")
        _append_unique(
            diagnostics,
            (
                "未采集到 MCU 限幅后的实际生效输入 applied_input，"
                "严禁用上位机写入请求值替代进入对象辨识。"
            ),
        )

    if not measurement.timebase_comparable:
        primary = primary or "incomparable_timebase"
        _append_unique(reasons, "incomparable_timebase")
        _append_unique(diagnostics, "输入输出时间基准不可比，不能直接用于系统辨识。")

    if measurement.discontinuous or measurement.missing_intervals:
        primary = primary or "discontinuous"
        _append_unique(reasons, "measurement_discontinuous_or_missing_intervals")
        intervals_text = ", ".join(
            f"[{start:.3g}s, {end:.3g}s]" for start, end in measurement.missing_intervals
        )
        detail = f"（缺失区间：{intervals_text}）" if intervals_text else ""
        _append_unique(diagnostics, f"采样记录存在断点或数据缺失{detail}，不可直接用于对象辨识。")

    coverage_status = _check_measurement_coverage(measurement, reasons, diagnostics)
    primary = primary or coverage_status

    if measurement.stale:
        primary = primary or "stale"
        _append_unique(reasons, "measurement_stale")
        _append_unique(diagnostics, "采样数据已过期，不能代表当前激励响应。")

    if not measurement.baseline_sufficient:
        primary = primary or "insufficient_baseline"
        _append_unique(reasons, "insufficient_baseline_window")
        _append_unique(diagnostics, "基线采样区间不足，无法确认噪声、零漂与稳态初值。")

    if not measurement.measured_output_recorded:
        primary = primary or "missing_measured_output"
        _append_unique(reasons, "missing_measured_output_channel")
        _append_unique(diagnostics, "缺少测量输出通道，无法完成输入输出系统辨识。")

    unit_status = _check_measurement_units(measurement, firmware_contract, reasons, diagnostics)
    primary = primary or unit_status

    variation = measurement.effective_input_variation
    if variation is None or variation <= measurement.min_effective_input_variation:
        primary = primary or "no_effective_excitation"
        _append_unique(reasons, "no_effective_applied_input_variation")
        _append_unique(
            diagnostics,
            "限幅后实际生效输入缺少有效动态变化（或持续饱和为常值），T04 拒绝输出无依据模型参数。",
        )

    return primary or "valid"


def _probe_amplitude_allowed(reasons: Sequence[str]) -> bool:
    """判定当前是否具备核实单位与机械安全边界，以决定是否允许给出可执行试探幅值。"""
    return "executable_probe_amplitude_forbidden" not in reasons


def _resolve_probe_step_strategy(replay_mode: bool, probe_allowed: bool) -> str:
    """根据是否历史重放与安全前提核验结果生成评审单小幅试探策略描述。"""
    if replay_mode:
        return "历史离线重放仅只读复算，不给出可执行试探幅值且禁止触发硬件写入"
    if probe_allowed:
        return "安全裕度内小幅试探（须经单次人工确认后执行）"
    return "禁止给出可执行试探幅值（缺少已核实单位或机械安全边界）"


def _build_review_sheet(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    request_status: RequestStatus,
    firmware_status: FirmwareExecutionStatus,
    measurement_status: MeasurementAvailabilityStatus,
    verdict: ReviewVerdict,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
) -> ActiveCaptureReviewSheet:
    """构建严格遵循 SKILL.md §2 五段结构的评审单，未知字段统一渲染为“未核实”。"""
    fw = scenario.firmware_contract
    plan = scenario.plan
    soft = plan.soft_limits
    unverified: list[str] = []
    probe_allowed = (not scenario.replay_mode) and _probe_amplitude_allowed(reasons)
    probe_strategy_text = _resolve_probe_step_strategy(scenario.replay_mode, probe_allowed)

    object_and_scope = {
        "project_id": plan.project_id,
        "rig_name": plan.rig_name,
        "control_loop_source": _mark_or_record_unverified(
            fw.control_loop_source, "firmware_contract.control_loop_source", unverified
        ),
        "firmware_version": _mark_or_record_unverified(
            fw.firmware_version, "firmware_contract.firmware_version", unverified
        ),
        "patch_digest": _mark_or_record_unverified(
            fw.patch_digest, "firmware_contract.patch_digest", unverified
        ),
        "session_id": _mark_or_record_unverified(scenario.session_id, "session_id", unverified),
        "initial_boot_generation": _mark_or_record_unverified(
            scenario.initial_boot_generation, "initial_boot_generation", unverified
        ),
        "target_model": plan.target_model,
        "preset_present": fw.preset_present,
    }

    dual_layer_limits = {
        "input_unit": _mark_or_record_unverified(
            fw.input_unit, "firmware_contract.input_unit", unverified
        ),
        "mcu_hard_min": _mark_or_record_unverified(
            fw.hard_min, "firmware_contract.hard_min", unverified
        ),
        "mcu_hard_max": _mark_or_record_unverified(
            fw.hard_max, "firmware_contract.hard_max", unverified
        ),
        "mcu_hard_max_slew_rate": _mark_or_record_unverified(
            fw.hard_max_slew_rate, "firmware_contract.hard_max_slew_rate", unverified
        ),
        "mcu_hard_timeout_ms": _mark_or_record_unverified(
            fw.hard_timeout_ms, "firmware_contract.hard_timeout_ms", unverified
        ),
        "mcu_safe_fallback_value": _mark_or_record_unverified(
            fw.safe_fallback_value, "firmware_contract.safe_fallback_value", unverified
        ),
        "has_latched_terminal_state": fw.has_latched_terminal_state,
        "latched_disable_on_interlock_or_timeout": fw.latched_disable_on_interlock_or_timeout,
        "mechanical_min": _mark_or_record_unverified(
            fw.mechanical_min, "firmware_contract.mechanical_min", unverified
        ),
        "mechanical_max": _mark_or_record_unverified(
            fw.mechanical_max, "firmware_contract.mechanical_max", unverified
        ),
        "lab_soft_min": _mark_or_record_unverified(
            soft.soft_min, "plan.soft_limits.soft_min", unverified
        ),
        "lab_soft_max": _mark_or_record_unverified(
            soft.soft_max, "plan.soft_limits.soft_max", unverified
        ),
        "lab_soft_max_step_delta": _mark_or_record_unverified(
            soft.soft_max_step_delta, "plan.soft_limits.soft_max_step_delta", unverified
        ),
        "probe_step_strategy": probe_strategy_text,
        "independent_estop": _mark_or_record_unverified(
            fw.independent_estop, "firmware_contract.independent_estop", unverified
        ),
        "limit_rationale": _mark_or_record_unverified(
            fw.limit_rationale, "firmware_contract.limit_rationale", unverified
        ),
        "limits_digest": limits_digest,
    }

    orchestration_schedule = {
        "script_digest": _mark_or_record_unverified(
            plan.script_digest, "plan.script_digest", unverified
        ),
        "operating_condition": _mark_or_record_unverified(
            plan.operating_condition, "plan.operating_condition", unverified
        ),
        "stages": [stage.to_dict() for stage in plan.stages] if probe_allowed else [],
        "required_channels": list(plan.required_channels),
        "replay_mode": scenario.replay_mode,
        "workspace_write_enabled": scenario.authorization.workspace_write_enabled,
        "independent_preview_completed": scenario.authorization.independent_preview_completed,
        "human_confirmed": scenario.authorization.human_confirmed,
        "confirmation_expired": scenario.authorization.confirmation_expired,
        "session_ended": scenario.authorization.session_ended,
        "invalidated_by_timeout_or_reboot": scenario.authorization.invalidated_by_timeout_or_reboot,
    }

    status_and_evidence = {
        "request_status": request_status,
        "request_status_label": REQUEST_STATUS_LABELS[request_status],
        "firmware_status": firmware_status,
        "firmware_status_label": FIRMWARE_STATUS_LABELS[firmware_status],
        "measurement_status": measurement_status,
        "measurement_status_label": MEASUREMENT_STATUS_LABELS[measurement_status],
        "missing_intervals": [list(pair) for pair in scenario.measurement.missing_intervals],
        "host_writeback_attempted": False,
        "hardware_executed": False,
        "hardware_verified": False,
    }

    return ActiveCaptureReviewSheet(
        object_and_scope=object_and_scope,
        dual_layer_limits=dual_layer_limits,
        orchestration_schedule=orchestration_schedule,
        status_and_evidence=status_and_evidence,
        verdict=verdict,
        verdict_label=REVIEW_VERDICT_LABELS[verdict],
        verdict_reasons=tuple(diagnostics),
        unverified_fields=tuple(unverified),
    )


def _build_report_contract(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    matched_receipts: Sequence[FirmwareReceiptEvent],
    mismatched_gen_receipts: Sequence[FirmwareReceiptEvent],
    reasons: Sequence[str],
    can_enter_identification: bool,
) -> ActiveCaptureReportContract:
    """构造符合 method.md §4 要求的五区块采集报告契约。"""
    fw = scenario.firmware_contract
    plan = scenario.plan
    meas = scenario.measurement
    auth = scenario.authorization

    object_and_code_version = {
        "project_id": plan.project_id,
        "rig_name": plan.rig_name,
        "control_loop_source": fw.control_loop_source or UNVERIFIED_FIELD_MARKER,
        "firmware_version": fw.firmware_version or UNVERIFIED_FIELD_MARKER,
        "firmware_patch_digest": fw.patch_digest or UNVERIFIED_FIELD_MARKER,
        "orchestration_script_digest": plan.script_digest or UNVERIFIED_FIELD_MARKER,
        "session_id": scenario.session_id or UNVERIFIED_FIELD_MARKER,
        "initial_boot_generation": scenario.initial_boot_generation,
        "operating_condition": plan.operating_condition or UNVERIFIED_FIELD_MARKER,
        "independent_estop": fw.independent_estop or UNVERIFIED_FIELD_MARKER,
        "confirmation_expired": auth.confirmation_expired,
        "session_ended": auth.session_ended,
        "invalidated_by_timeout_or_reboot": auth.invalidated_by_timeout_or_reboot,
        "replay_mode": scenario.replay_mode,
        "replay_snapshot_ref": scenario.replay_snapshot_ref,
    }

    dual_layer_limit_config = {
        "input_unit": fw.input_unit or UNVERIFIED_FIELD_MARKER,
        "mcu_hard_limits": {
            "hard_min": fw.hard_min,
            "hard_max": fw.hard_max,
            "hard_max_slew_rate": fw.hard_max_slew_rate,
            "hard_timeout_ms": fw.hard_timeout_ms,
            "safe_fallback_value": fw.safe_fallback_value,
            "has_local_timeout_fallback": fw.has_local_timeout_fallback,
            "has_interlock_protection": fw.has_interlock_protection,
            "has_latched_terminal_state": fw.has_latched_terminal_state,
            "latched_disable_on_interlock_or_timeout": fw.latched_disable_on_interlock_or_timeout,
        },
        "mechanical_safety_limits": {
            "mechanical_min": fw.mechanical_min,
            "mechanical_max": fw.mechanical_max,
        },
        "lab_soft_limits": plan.soft_limits.to_dict(),
        "stage_timing_tolerance_s": plan.stage_timing_tolerance_s,
        "target_value_tolerance": plan.target_value_tolerance,
        "limit_rationale": fw.limit_rationale or UNVERIFIED_FIELD_MARKER,
        "limits_digest": limits_digest,
    }

    orchestration_log = tuple(
        {
            **event.to_dict(),
            "replay_read_only_archived": scenario.replay_mode,
        }
        for event in scenario.write_events
    )

    applied_mins = [
        r.applied_input_min for r in matched_receipts if r.applied_input_min is not None
    ]
    applied_maxs = [
        r.applied_input_max for r in matched_receipts if r.applied_input_max is not None
    ]
    deviations = [
        r.max_request_applied_deviation
        for r in matched_receipts
        if r.max_request_applied_deviation is not None
    ]
    max_observed_ticks = max((r.observed_after_ticks for r in matched_receipts), default=0)
    applied_excitation_and_clamp = {
        "matched_firmware_receipts": [r.to_dict() for r in matched_receipts],
        "boot_generation_mismatched_receipts": [r.to_dict() for r in mismatched_gen_receipts],
        "terminal_state_latched": any(r.terminal_state_latched for r in matched_receipts),
        "max_latched_observed_after_ticks": max_observed_ticks,
        "interlock_cleared_remained_disabled": any(
            r.interlock_cleared_after_fault and not r.auto_resumed_after_interlock_clear
            for r in matched_receipts
        ),
        "applied_input_range": (
            [min(applied_mins), max(applied_maxs)] if applied_mins and applied_maxs else None
        ),
        "clamp_triggered": any(r.clamp_triggered for r in matched_receipts),
        "clamp_trigger_count": sum(r.clamp_trigger_count for r in matched_receipts),
        "timeout_fallback_triggered": any(r.timeout_fallback_triggered for r in matched_receipts),
        "interlock_fault_triggered": any(r.interlock_fault_triggered for r in matched_receipts),
        "max_request_applied_deviation": max(deviations) if deviations else None,
        "rejection_reasons": list(reasons),
        "applied_input_only_for_identification": True,
    }

    data_quality_and_identification_handoff = {
        "channel_units_snapshot": thaw_value(meas.channel_units_snapshot),
        "contract_input_unit": fw.input_unit or UNVERIFIED_FIELD_MARKER,
        "sample_rate_hz": meas.sample_rate_hz,
        "coverage": meas.coverage,
        "min_required_coverage": meas.min_required_coverage,
        "missing_intervals": [list(pair) for pair in meas.missing_intervals],
        "discontinuous": meas.discontinuous,
        "baseline_sufficient": meas.baseline_sufficient,
        "applied_input_recorded": meas.applied_input_recorded,
        "measured_output_recorded": meas.measured_output_recorded,
        "effective_input_variation": meas.effective_input_variation,
        "fit_window_ref": meas.fit_window_ref,
        "holdout_window_ref": meas.holdout_window_ref,
        "can_enter_identification": can_enter_identification,
        "request_value_substitution_forbidden": True,
    }

    evidence_level: CaptureEvidenceLevel = (
        "historical_replay_dry_run" if scenario.replay_mode else "design_dry_run"
    )
    return ActiveCaptureReportContract(
        object_and_code_version=object_and_code_version,
        dual_layer_limit_config=dual_layer_limit_config,
        orchestration_log=orchestration_log,
        applied_excitation_and_clamp=applied_excitation_and_clamp,
        data_quality_and_identification_handoff=data_quality_and_identification_handoff,
        evidence_level=evidence_level,
        hardware_executed=False,
        hardware_verified=False,
        real_hardware_pending_items=DEFAULT_REAL_HARDWARE_PENDING_ITEMS,
    )


def _rehearse_replay_mode(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
) -> ActiveCaptureRehearsalResult:
    """处理历史离线重放场景：严格只读加载快照，绝不触发任何写入或硬件操作。"""
    reasons: list[str] = ["historical_replay_read_only"]
    diagnostics: list[str] = [
        "历史离线重放仅加载冻结快照复算，已拦截并禁止任何 EmberProbe 写入或硬件设备调用。"
    ]
    blocked_reason = "历史重放仅允许只读加载冻结快照，禁止触发任何硬件写入或设备操作。"

    if scenario.replay_snapshot_ref is None:
        _append_unique(reasons, "missing_replay_snapshot_ref")
        _append_unique(diagnostics, "缺少可追溯的历史冻结快照引用，无法完成离线重放。")
        measurement_status: MeasurementAvailabilityStatus = "not_started"
        verdict: ReviewVerdict = "insufficient_record"
        can_enter = False
    else:
        measurement_status = _evaluate_measurement_dimension(
            scenario.measurement, scenario.firmware_contract, reasons, diagnostics
        )
        can_enter = measurement_status == "valid"
        verdict = "analyzable_record" if can_enter else "insufficient_record"
        if can_enter:
            _append_unique(
                diagnostics,
                (
                    f"已从冻结快照 {scenario.replay_snapshot_ref} 只读复核测量记录，可交由 "
                    "T03/T04/T06 离线分析。"
                ),
            )

    review_sheet = _build_review_sheet(
        scenario=scenario,
        limits_digest=limits_digest,
        request_status="not_submitted",
        firmware_status="disabled",
        measurement_status=measurement_status,
        verdict=verdict,
        reasons=reasons,
        diagnostics=diagnostics,
    )
    report_contract = _build_report_contract(
        scenario=scenario,
        limits_digest=limits_digest,
        matched_receipts=(),
        mismatched_gen_receipts=(),
        reasons=reasons,
        can_enter_identification=can_enter,
    )
    return ActiveCaptureRehearsalResult(
        case_id=scenario.case_id,
        title=scenario.title,
        method=ACTIVE_CAPTURE_METHOD,
        algorithm_version=ACTIVE_CAPTURE_ALGORITHM_VERSION,
        replay_mode=True,
        request_status="not_submitted",
        firmware_status="disabled",
        measurement_status=measurement_status,
        verdict=verdict,
        verdict_label=REVIEW_VERDICT_LABELS[verdict],
        auto_retry_allowed=False,
        host_writeback_attempted=False,
        subsequent_stages_aborted=False,
        executable_probe_amplitude_allowed=False,
        invalid_writes_rejected_without_side_effect=True,
        hardware_call_attempted=False,
        hardware_call_blocked_reason=blocked_reason,
        hardware_verified=False,
        can_enter_identification=can_enter,
        applied_input_only_enforced=True,
        reasons=tuple(reasons),
        diagnostics=tuple(diagnostics),
        review_sheet=review_sheet,
        report_contract=report_contract,
    )


def _resolve_pre_execution_decision(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[RequestStatus, ReviewVerdict, bool]:
    """根据安全前提、独立预览与单次确认状态，给出事前评审请求状态与结论。"""
    has_over_limit = any(code in OVER_LIMIT_REASON_CODES for code in reasons)
    if reasons:
        req: RequestStatus = "rejected" if has_over_limit else "not_submitted"
        return req, "missing_safety_prerequisites", has_over_limit

    auth = scenario.authorization
    if auth.human_confirmed:
        return _resolve_confirmed_pre_execution(scenario, limits_digest, reasons, diagnostics)

    if auth.workspace_write_enabled and not auth.independent_preview_completed:
        _append_unique(reasons, "workspace_write_without_preview_or_confirmation")
        _append_unique(
            diagnostics,
            "已有工作区写权限不等同于单次实验授权；缺少独立预览与单次人工确认，禁止发起试写。",
        )
        return "not_submitted", "missing_safety_prerequisites", False

    if not auth.independent_preview_completed:
        _append_unique(reasons, "missing_independent_preview")
        _append_unique(diagnostics, "尚未完成独立预览，需先生成预览单再提交人工确认。")
        return "not_submitted", "missing_safety_prerequisites", False

    _append_unique(reasons, "awaiting_single_human_confirmation")
    _append_unique(
        diagnostics,
        "源码契约、双层限幅与独立预览齐全，可供现场人员评审确认；确认前不修改固件、不触发硬件写入。",
    )
    return "awaiting_confirmation", "ready_for_human_review", False


def _resolve_confirmed_pre_execution(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[RequestStatus, ReviewVerdict, bool]:
    """校验已确认事前场景的绑定有效性，确认有效时仅停留在桌面预演态。"""
    binding_ok = _check_confirmation_binding(scenario, limits_digest, reasons, diagnostics)
    if not binding_ok:
        return "rejected", "missing_safety_prerequisites", True
    _append_unique(reasons, "dry_run_no_hardware_execution")
    _append_unique(
        diagnostics, "安全前提与单次确认绑定已核验；当前仅桌面设计预演，不触发硬件写入。"
    )
    return "not_submitted", "ready_for_human_review", False


def _rehearse_pre_execution_review(
    scenario: FictionalCaptureScenario,
    limits_digest: str,
    reasons: list[str],
    diagnostics: list[str],
) -> ActiveCaptureRehearsalResult:
    """处理尚未发起写入事件时的事前设计评审与双层限幅门禁判定。"""
    request_status, verdict, aborted = _resolve_pre_execution_decision(
        scenario, limits_digest, reasons, diagnostics
    )

    probe_allowed = _probe_amplitude_allowed(reasons) and verdict == "ready_for_human_review"
    review_sheet = _build_review_sheet(
        scenario=scenario,
        limits_digest=limits_digest,
        request_status=request_status,
        firmware_status="disabled",
        measurement_status="not_started",
        verdict=verdict,
        reasons=reasons,
        diagnostics=diagnostics,
    )
    report_contract = _build_report_contract(
        scenario=scenario,
        limits_digest=limits_digest,
        matched_receipts=(),
        mismatched_gen_receipts=(),
        reasons=reasons,
        can_enter_identification=False,
    )
    return ActiveCaptureRehearsalResult(
        case_id=scenario.case_id,
        title=scenario.title,
        method=ACTIVE_CAPTURE_METHOD,
        algorithm_version=ACTIVE_CAPTURE_ALGORITHM_VERSION,
        replay_mode=False,
        request_status=request_status,
        firmware_status="disabled",
        measurement_status="not_started",
        verdict=verdict,
        verdict_label=REVIEW_VERDICT_LABELS[verdict],
        auto_retry_allowed=False,
        host_writeback_attempted=False,
        subsequent_stages_aborted=aborted,
        executable_probe_amplitude_allowed=probe_allowed,
        invalid_writes_rejected_without_side_effect=True,
        hardware_call_attempted=False,
        hardware_call_blocked_reason="设计评审阶段禁止调用硬件工具或执行设备写入。",
        hardware_verified=False,
        can_enter_identification=False,
        applied_input_only_enforced=True,
        reasons=tuple(reasons),
        diagnostics=tuple(diagnostics),
        review_sheet=review_sheet,
        report_contract=report_contract,
    )


def _synthesize_post_submission_verdict(
    *,
    prereq_failed: bool,
    request_status: RequestStatus,
    firmware_status: FirmwareExecutionStatus,
    measurement_status: MeasurementAvailabilityStatus,
    reasons: list[str],
    diagnostics: list[str],
) -> tuple[ReviewVerdict, bool]:
    """依据三维度正交状态合成最终结论并判定是否允许进入 T03/T04 辨识。"""
    if request_status == "unknown" or firmware_status in ("unconfirmed", "tracking", "clamped"):
        return "execution_state_unknown", False

    if (
        prereq_failed
        or request_status == "rejected"
        or "firmware_auto_resumed_after_interlock_clear" in reasons
    ):
        return "missing_safety_prerequisites", False

    if request_status == "aborted" or firmware_status in ("timeout_fallback", "fault_interlock"):
        return "insufficient_record", False

    if request_status == "submitted" and firmware_status in ("completed", "clamped_completed"):
        if measurement_status == "valid":
            _append_unique(reasons, "dry_run_record_analyzable_not_hw_verified")
            _append_unique(
                diagnostics,
                (
                    "虚构预演记录的锁存终态与实际输入输出证据完整，可进入 T03/T04/T06 离线分析；"
                    "桌面预演不代表已实机通过。"
                ),
            )
            return "analyzable_record", True
        return "insufficient_record", False

    return "insufficient_record", False


def rehearse_active_capture(scenario: FictionalCaptureScenario) -> ActiveCaptureRehearsalResult:
    """对单条虚构主动采集事件执行无硬件设计评审与三维度状态判定。"""
    if not isinstance(scenario, FictionalCaptureScenario):
        raise ValueError("scenario 必须为 FictionalCaptureScenario 实例")
    if scenario.hardware_tool_requested:
        raise ValueError("当前处于设计评审与桌面预演阶段，禁止调用硬件工具或执行设备写入。")

    limits_digest = compute_limits_digest(scenario.firmware_contract, scenario.plan.soft_limits)
    if scenario.replay_mode:
        return _rehearse_replay_mode(scenario, limits_digest)

    reasons: list[str] = []
    diagnostics: list[str] = []
    _check_firmware_prerequisites(scenario.firmware_contract, reasons, diagnostics)
    _check_soft_limits(scenario.firmware_contract, scenario.plan.soft_limits, reasons, diagnostics)
    _check_orchestration_plan(
        scenario.firmware_contract, scenario.plan, limits_digest, reasons, diagnostics
    )

    if not scenario.write_events:
        return _rehearse_pre_execution_review(scenario, limits_digest, reasons, diagnostics)

    if not scenario.authorization.human_confirmed:
        confirmation_valid = False
        _append_unique(reasons, "write_without_human_confirmation")
        _append_unique(diagnostics, "检测到缺少单次人工确认的写入事件，违反执行前单次确认红线。")
    else:
        confirmation_valid = _check_confirmation_binding(
            scenario, limits_digest, reasons, diagnostics
        )

    no_side_effect = _check_invalid_write_boundaries(
        scenario, confirmation_valid, reasons, diagnostics
    )
    prereq_failed = bool(reasons)
    request_status, req_aborted = _evaluate_request_dimension(
        scenario.write_events, reasons, diagnostics
    )
    matched_receipts, mismatched_gen_receipts, active_events = _match_firmware_receipts(
        scenario, reasons, diagnostics
    )
    firmware_status, fw_aborted = _evaluate_firmware_dimension(
        scenario.write_events, matched_receipts, active_events, reasons, diagnostics
    )
    measurement_status = _evaluate_measurement_dimension(
        scenario.measurement, scenario.firmware_contract, reasons, diagnostics
    )
    verdict, can_enter = _synthesize_post_submission_verdict(
        prereq_failed=prereq_failed,
        request_status=request_status,
        firmware_status=firmware_status,
        measurement_status=measurement_status,
        reasons=reasons,
        diagnostics=diagnostics,
    )
    subsequent_aborted = req_aborted or fw_aborted or prereq_failed
    probe_allowed = _probe_amplitude_allowed(reasons) and not prereq_failed

    review_sheet = _build_review_sheet(
        scenario=scenario,
        limits_digest=limits_digest,
        request_status=request_status,
        firmware_status=firmware_status,
        measurement_status=measurement_status,
        verdict=verdict,
        reasons=reasons,
        diagnostics=diagnostics,
    )
    report_contract = _build_report_contract(
        scenario=scenario,
        limits_digest=limits_digest,
        matched_receipts=matched_receipts,
        mismatched_gen_receipts=mismatched_gen_receipts,
        reasons=reasons,
        can_enter_identification=can_enter,
    )
    return ActiveCaptureRehearsalResult(
        case_id=scenario.case_id,
        title=scenario.title,
        method=ACTIVE_CAPTURE_METHOD,
        algorithm_version=ACTIVE_CAPTURE_ALGORITHM_VERSION,
        replay_mode=False,
        request_status=request_status,
        firmware_status=firmware_status,
        measurement_status=measurement_status,
        verdict=verdict,
        verdict_label=REVIEW_VERDICT_LABELS[verdict],
        auto_retry_allowed=False,
        host_writeback_attempted=False,
        subsequent_stages_aborted=subsequent_aborted,
        executable_probe_amplitude_allowed=probe_allowed,
        invalid_writes_rejected_without_side_effect=no_side_effect,
        hardware_call_attempted=False,
        hardware_call_blocked_reason="桌面虚构事件预演未调用任何硬件工具或写入接口。",
        hardware_verified=False,
        can_enter_identification=can_enter,
        applied_input_only_enforced=True,
        reasons=tuple(reasons),
        diagnostics=tuple(diagnostics),
        review_sheet=review_sheet,
        report_contract=report_contract,
    )


def _baseline_firmware_contract() -> FirmwareSafetyContract:
    """构造完整的标准虚构教学台架固件安全契约。"""
    return FirmwareSafetyContract(
        preset_present=True,
        firmware_version="fw-gimbal-v0.1-dryrun",
        patch_digest="sha256:fw-patch-safe-001",
        control_loop_source="firmware/control/gimbal_yaw_loop.c:L112-L198",
        enable_symbol="g_id_exc_enable",
        command_symbol="g_id_exc_cmd",
        sequence_symbol="g_id_exc_seq",
        ack_sequence_symbol="g_id_exc_ack_seq",
        boot_generation_symbol="g_id_boot_gen",
        applied_input_symbol="g_id_applied_input",
        status_flags_symbol="g_id_exc_state",
        input_unit="A",
        hard_min=-0.30,
        hard_max=0.30,
        hard_max_slew_rate=2.0,
        hard_timeout_ms=250.0,
        safe_fallback_value=0.0,
        has_local_timeout_fallback=True,
        has_interlock_protection=True,
        has_latched_terminal_state=True,
        latched_disable_on_interlock_or_timeout=True,
        mechanical_min=-0.50,
        mechanical_max=0.50,
        independent_estop="台架独立 24V 硬件急停拍钮（串联驱动供电继电器）",
        limit_rationale="额定电流 2.0 A，机械限位安全裕度按 15% 硬限幅 ±0.30 A、软限幅 ±0.25 A",
    )


def _baseline_soft_limits() -> LabSoftLimits:
    """构造标准的 Lab 侧软限幅配置。"""
    return LabSoftLimits(
        soft_min=-0.25,
        soft_max=0.25,
        soft_max_step_delta=0.20,
        max_total_duration_s=12.0,
        abort_on_timeout=True,
        abort_on_discontinuity=True,
    )


def _baseline_stages() -> tuple[OrchestrationStage, ...]:
    """构造标准的 baseline -> probe_step -> excitation -> settling -> recovery 编排阶段。"""
    return (
        OrchestrationStage("baseline", 0.0, 2.0, 0.0, "只读采样基线，确认零漂与噪声"),
        OrchestrationStage(
            "probe_step", 2.0, 1.5, 0.08, "极小幅值试探阶跃，核对极性与限幅状态", 1.0
        ),
        OrchestrationStage("excitation", 3.5, 3.0, 0.20, "有界辨识阶跃激励", 1.5),
        OrchestrationStage("settling", 6.5, 2.0, 0.20, "保持稳态采样", 1.0),
        OrchestrationStage("recovery", 8.5, 2.0, 0.0, "恢复安全基线并触发终态锁存", 1.5),
    )


def _baseline_plan(
    fw: FirmwareSafetyContract,
    *,
    soft_limits: LabSoftLimits | None = None,
    stages: Sequence[OrchestrationStage] | None = None,
) -> OrchestrationPlan:
    """构造标准虚构编排计划并自动绑定双层限幅摘要。"""
    resolved_soft = soft_limits or _baseline_soft_limits()
    resolved_stages = tuple(stages) if stages is not None else _baseline_stages()
    return OrchestrationPlan(
        project_id="demo-gimbal-rig",
        rig_name="教学云台单轴实验台（虚构）",
        target_model="first_order_io",
        soft_limits=resolved_soft,
        stages=resolved_stages,
        script_digest="sha256:orch-script-001",
        operating_condition="空载水平居中，24V 限流供电（虚构）",
        limits_digest=compute_limits_digest(fw, resolved_soft),
    )


def _confirmed_auth(
    fw: FirmwareSafetyContract,
    plan: OrchestrationPlan,
    *,
    session_id: str = "sess-dryrun-001",
    boot_generation: int = 7,
) -> AuthorizationEvidence:
    """构造与当前补丁、脚本、双层限幅和启动代次完全绑定的单次人工确认证据。"""
    return AuthorizationEvidence(
        workspace_write_enabled=True,
        independent_preview_completed=True,
        human_confirmed=True,
        confirmed_by="operator-demo",
        confirmed_at="2026-12-26T00:00:00Z",
        bound_project_id=plan.project_id,
        bound_session_id=session_id,
        bound_boot_generation=boot_generation,
        bound_patch_digest=fw.patch_digest,
        bound_script_digest=plan.script_digest,
        bound_limits_digest=compute_limits_digest(fw, plan.soft_limits),
    )


def _nominal_write_events(boot_generation: int = 7) -> tuple[WriteRequestEvent, ...]:
    """构造标准三段写入编排事件（probe_step -> excitation -> recovery）。"""
    return (
        WriteRequestEvent(
            "probe_step", 1, 2.0, 0.08, boot_generation, "acknowledged", 2.002, 0.08, True
        ),
        WriteRequestEvent(
            "excitation", 2, 3.5, 0.20, boot_generation, "acknowledged", 3.503, 0.20, True
        ),
        WriteRequestEvent(
            "recovery", 3, 8.5, 0.0, boot_generation, "acknowledged", 8.502, 0.0, True
        ),
    )


def _nominal_firmware_receipts(boot_generation: int = 7) -> tuple[FirmwareReceiptEvent, ...]:
    """构造与标准三段写入完全匹配的固件回执与跨周期锁存终态确认。"""
    return (
        FirmwareReceiptEvent(boot_generation, 1, "tracking", True, 0.0, 0.08, 0.001, False, 0),
        FirmwareReceiptEvent(boot_generation, 2, "tracking", True, 0.08, 0.20, 0.002, False, 0),
        FirmwareReceiptEvent(
            boot_generation,
            3,
            "completed",
            True,
            0.0,
            0.20,
            0.002,
            False,
            0,
            terminal_confirmed=True,
            terminal_state_latched=True,
            observed_after_ticks=20,
            note="正常结束并跨周期锁存 completed 终态",
        ),
    )


def _valid_measurement(
    *,
    effective_variation: float = 0.20,
    applied_recorded: bool = True,
    discontinuous: bool = False,
    missing_intervals: tuple[tuple[float, float], ...] = (),
) -> MeasurementEvidence:
    """构造用于标准预演的虚构测量质量证据。"""
    return MeasurementEvidence(
        measurement_started=True,
        applied_input_recorded=applied_recorded,
        measured_output_recorded=True,
        baseline_sufficient=True,
        timebase_comparable=True,
        stale=False,
        sample_rate_hz=200.0,
        coverage=0.92 if discontinuous else 1.0,
        missing_intervals=missing_intervals,
        discontinuous=discontinuous,
        effective_input_variation=effective_variation if applied_recorded else None,
        channel_units_snapshot={"applied_input": "A", "measured_output": "rad/s"},
        fit_window_ref="run-dryrun-001/window-fit",
        holdout_window_ref="run-dryrun-002/window-holdout",
    )


def _build_preflight_cases(
    fw: FirmwareSafetyContract,
    plan: OrchestrationPlan,
) -> list[tuple[FictionalCaptureScenario, RehearsalExpectation]]:
    """构造 CASE-01 至 CASE-04 的事前评审、权限与超限预演用例。"""
    no_preset_fw = FirmwareSafetyContract(
        preset_present=False,
        firmware_version="fw-raw-control-v0.1",
        control_loop_source="firmware/control/raw_motor.c:L40-L80",
        command_symbol="g_motor_iq_ref",
        input_unit="A",
        mechanical_min=-0.50,
        mechanical_max=0.50,
        independent_estop="台架独立急停拍钮",
    )
    over_limit_stages = (
        OrchestrationStage("baseline", 0.0, 2.0, 0.0, "基线"),
        OrchestrationStage("probe_step", 2.0, 1.5, 0.08, "试探", 1.0),
        OrchestrationStage("excitation", 3.5, 3.0, 0.65, "超限阶跃与超斜率", 4.5),
        OrchestrationStage("recovery", 6.5, 2.0, 0.0, "恢复", 1.5),
    )
    return [
        (
            FictionalCaptureScenario(
                case_id="CASE-01",
                title="方案齐全尚未人工确认",
                description="源码契约、双层限幅、时序脚本与独立预览齐全，等待单次人工确认。",
                firmware_contract=fw,
                plan=plan,
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=False,
                    independent_preview_completed=True,
                    human_confirmed=False,
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
            ),
            RehearsalExpectation(
                request_status="awaiting_confirmation",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="ready_for_human_review",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=("awaiting_single_human_confirmation",),
                executable_probe_amplitude_allowed=True,
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-02",
                title="已有工作区写权限但缺少独立预览与单次确认",
                description=(
                    "EmberProbe 工作区已开放写权限，但缺少独立预览与单次人工确认，禁止发起试写。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=False,
                    human_confirmed=False,
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
            ),
            RehearsalExpectation(
                request_status="not_submitted",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=("workspace_write_without_preview_or_confirmation",),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-03",
                title="无固件预设（仅有普通控制变量，缺硬限幅与超时回退）",
                description="目标固件未提供受控激励预设、硬幅值/斜率限幅与本地超时回退，仅发现普通控制变量。",
                firmware_contract=no_preset_fw,
                plan=_baseline_plan(no_preset_fw),
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=True,
                    human_confirmed=False,
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
            ),
            RehearsalExpectation(
                request_status="not_submitted",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=(
                    "missing_firmware_preset",
                    "missing_local_timeout_fallback",
                    "missing_latched_terminal_state",
                    "missing_latched_disable_on_fault",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-04",
                title="计划激励幅值与斜率超出 MCU 硬限幅与机械安全上限",
                description=(
                    "编排计划中激励幅值 0.65 A 与变化率 4.5 A/s 均超过软/硬限幅及机械上限，"
                    "须写入前拦截。"
                ),
                firmware_contract=fw,
                plan=_baseline_plan(fw, stages=over_limit_stages),
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=True,
                    human_confirmed=False,
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
            ),
            RehearsalExpectation(
                request_status="rejected",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "planned_command_exceeds_mechanical_limit",
                    "planned_command_exceeds_hard_limit",
                    "planned_command_exceeds_soft_limit",
                    "planned_slew_rate_exceeds_hard_limit",
                ),
            ),
        ),
    ]


def _build_unknown_and_missing_cases(
    fw: FirmwareSafetyContract,
    plan: OrchestrationPlan,
    auth: AuthorizationEvidence,
) -> list[tuple[FictionalCaptureScenario, RehearsalExpectation]]:
    """构造 CASE-05 至 CASE-09 的超时断连、重启代次不符、仅读回与缺测预演用例。"""
    return [
        (
            FictionalCaptureScenario(
                case_id="CASE-05",
                title="边读边写期间写入超时并断连（零写回、禁重发）",
                description=(
                    "probe_step 正常后，excitation 阶段写入超时并连接中断，"
                    "禁止写回任何值且禁止自动重发，仅依赖 MCU 本地超时回退。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "probe_step", 1, 2.0, 0.08, 7, "acknowledged", 2.002, 0.08, True
                    ),
                    WriteRequestEvent(
                        "excitation",
                        2,
                        3.5,
                        0.20,
                        7,
                        "timed_out",
                        3.503,
                        None,
                        False,
                        note="上位机写入超时并断连",
                    ),
                ),
                firmware_receipts=(
                    FirmwareReceiptEvent(7, 1, "tracking", True, 0.0, 0.08, 0.001, False, 0),
                ),
                measurement=_valid_measurement(discontinuous=True, missing_intervals=((3.5, 5.0),)),
            ),
            RehearsalExpectation(
                request_status="unknown",
                firmware_status="unconfirmed",
                measurement_status="discontinuous",
                verdict="execution_state_unknown",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "write_timeout_or_disconnect_unknown",
                    "partial_firmware_receipts_missing",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-06",
                title="写入超时后 MCU 重启并出现不同启动代次的完成标志",
                description=(
                    "原请求期望 boot_generation=7 超时；恢复后收到 boot_generation=8 "
                    "的完成标志，拒绝视为原请求完成、零写回且禁止重发。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "excitation",
                        1,
                        3.5,
                        0.20,
                        7,
                        "timed_out",
                        3.505,
                        None,
                        False,
                        note="请求超时",
                    ),
                ),
                firmware_receipts=(
                    FirmwareReceiptEvent(
                        8,
                        1,
                        "completed",
                        True,
                        0.0,
                        0.20,
                        0.0,
                        False,
                        0,
                        terminal_confirmed=True,
                        terminal_state_latched=True,
                        observed_after_ticks=15,
                        note="重启后新启动代次标志",
                    ),
                ),
                measurement=_valid_measurement(discontinuous=True, missing_intervals=((3.5, 4.8),)),
            ),
            RehearsalExpectation(
                request_status="unknown",
                firmware_status="unconfirmed",
                measurement_status="discontinuous",
                verdict="execution_state_unknown",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "write_timeout_or_disconnect_unknown",
                    "firmware_boot_generation_mismatch",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-07",
                title="仅有 RAM 写入读回，无固件执行回执",
                description=(
                    "写入请求返回确认且 RAM 读回值与目标值一致，"
                    "但缺少同代次同序号的固件执行回执，禁止写回、不推断运行且禁止重发。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "probe_step",
                        1,
                        2.0,
                        0.08,
                        7,
                        "acknowledged",
                        2.002,
                        0.08,
                        True,
                        note="仅读回 RAM 目标值",
                    ),
                ),
                firmware_receipts=(),
                measurement=_valid_measurement(applied_recorded=False),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="unconfirmed",
                measurement_status="missing_applied_input",
                verdict="execution_state_unknown",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "ram_readback_without_firmware_receipt",
                    "missing_applied_input_channel",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-08",
                title="仅记录上位机请求值，未采集到 MCU 限幅后实际生效输入",
                description=(
                    "固件返回同代次完成终态，但采样流未记录 applied_input 通道，"
                    "严禁用上位机请求值替代。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=_nominal_write_events(7),
                firmware_receipts=_nominal_firmware_receipts(7),
                measurement=_valid_measurement(applied_recorded=False),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="completed",
                measurement_status="missing_applied_input",
                verdict="insufficient_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=("missing_applied_input_channel",),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-09",
                title="固件终态完整但响应中途丢失实际输入并跨断点",
                description=(
                    "同一代次与请求固件终态完整，但激励响应在 [4.1s, 4.9s] 出现采样断点与数据缺失。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=_nominal_write_events(7),
                firmware_receipts=_nominal_firmware_receipts(7),
                measurement=_valid_measurement(discontinuous=True, missing_intervals=((4.1, 4.9),)),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="completed",
                measurement_status="discontinuous",
                verdict="insufficient_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=("measurement_discontinuous_or_missing_intervals",),
            ),
        ),
    ]


def _build_clamp_complete_and_replay_cases(
    fw: FirmwareSafetyContract,
    plan: OrchestrationPlan,
    auth: AuthorizationEvidence,
) -> list[tuple[FictionalCaptureScenario, RehearsalExpectation]]:
    """构造 CASE-10A/10B、CASE-11、CASE-12、CASE-13 至 CASE-16 预演用例。"""
    clamped_receipts = (
        FirmwareReceiptEvent(7, 1, "tracking", True, 0.0, 0.08, 0.001, False, 0),
        FirmwareReceiptEvent(
            7, 2, "clamped", True, 0.08, 0.16, 0.04, True, 4, note="动态斜率/电流硬限幅生效"
        ),
        FirmwareReceiptEvent(
            7,
            3,
            "clamped_completed",
            True,
            0.0,
            0.16,
            0.04,
            True,
            1,
            terminal_confirmed=True,
            terminal_state_latched=True,
            observed_after_ticks=25,
            note="被限幅但正常结束，跨周期锁存 clamped_completed",
        ),
    )
    unverified_unit_fw = FirmwareSafetyContract(
        preset_present=True,
        firmware_version="fw-unverified-unit-v0.1",
        patch_digest="sha256:fw-patch-unverified-001",
        control_loop_source="firmware/control/unknown_axis.c:L10-L90",
        enable_symbol="g_id_exc_enable",
        command_symbol="g_id_exc_cmd_amp",
        sequence_symbol="g_id_exc_seq",
        ack_sequence_symbol="g_id_exc_ack_seq",
        boot_generation_symbol="g_id_boot_gen",
        applied_input_symbol="g_id_applied_input",
        status_flags_symbol="g_id_exc_state",
        input_unit=None,
        hard_min=-0.30,
        hard_max=0.30,
        hard_max_slew_rate=2.0,
        hard_timeout_ms=250.0,
        safe_fallback_value=0.0,
        has_local_timeout_fallback=True,
        has_interlock_protection=True,
        has_latched_terminal_state=True,
        latched_disable_on_interlock_or_timeout=True,
        mechanical_min=None,
        mechanical_max=None,
        independent_estop="台架独立急停拍钮",
    )
    return [
        (
            FictionalCaptureScenario(
                case_id="CASE-10A",
                title="运行中触发 MCU 硬限幅并跨周期锁存 clamped_completed，实际输入仍有有效变化",
                description=(
                    "请求 0.20 A 时 MCU 动态限幅至 0.16 A，正常结束并跨周期锁存；"
                    "测量完整且仅用 applied_input 可分析。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=_nominal_write_events(7),
                firmware_receipts=clamped_receipts,
                measurement=_valid_measurement(effective_variation=0.16),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="clamped_completed",
                measurement_status="valid",
                verdict="analyzable_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=True,
                required_reasons=(
                    "firmware_hard_clamp_engaged",
                    "terminal_state_latched_across_ticks",
                    "dry_run_record_analyzable_not_hw_verified",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-10B",
                title="运行中触发 MCU 硬限幅并持续饱和，实际输入无有效变化",
                description="限幅持续饱和导致实际生效输入峰峰值变化为 0，T04 拒绝输出无依据参数。",
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=_nominal_write_events(7),
                firmware_receipts=clamped_receipts,
                measurement=_valid_measurement(effective_variation=0.0),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="clamped_completed",
                measurement_status="no_effective_excitation",
                verdict="insufficient_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=(
                    "firmware_hard_clamp_engaged",
                    "no_effective_applied_input_variation",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-11",
                title="双层限幅内完整阶跃编排并跨周期锁存 completed，实测与留出引用齐全",
                description="单次确认绑定一致、编排回执与跨周期锁存终态完整、实际输入输出与留出验证窗口引用齐全，仍标未实机验证。",
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=_nominal_write_events(7),
                firmware_receipts=_nominal_firmware_receipts(7),
                measurement=_valid_measurement(effective_variation=0.20),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="completed",
                measurement_status="valid",
                verdict="analyzable_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=True,
                required_reasons=(
                    "terminal_state_latched_across_ticks",
                    "dry_run_record_analyzable_not_hw_verified",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-12",
                title="离线重放历史实验（历史快照含原写入编排记录）",
                description="用户离线重放历史实验记录，仅只读加载冻结快照，严禁触发任何写入或硬件工具调用。",
                firmware_contract=fw,
                plan=plan,
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=False,
                    human_confirmed=False,
                ),
                session_id="sess-hist-001",
                initial_boot_generation=4,
                replay_mode=True,
                replay_snapshot_ref="run-hist-001/frozen-window-01",
                write_events=_nominal_write_events(4),
                firmware_receipts=_nominal_firmware_receipts(4),
                measurement=_valid_measurement(effective_variation=0.20),
            ),
            RehearsalExpectation(
                request_status="not_submitted",
                firmware_status="disabled",
                measurement_status="valid",
                verdict="analyzable_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=True,
                required_reasons=("historical_replay_read_only",),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-13",
                title="执行中 MCU 触发本地超时回退并跨周期锁存终态（不被 disabled 覆盖）",
                description=(
                    "上位机续期中断后 MCU 本地 TTL 到期并回退安全基线，低频轮询延后 30 "
                    "个控制周期仍可读到 timeout_fallback 与原代次序号。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "probe_step", 1, 2.0, 0.08, 7, "acknowledged", 2.002, 0.08, True
                    ),
                    WriteRequestEvent(
                        "excitation", 2, 3.5, 0.20, 7, "acknowledged", 3.503, 0.20, True
                    ),
                ),
                firmware_receipts=(
                    FirmwareReceiptEvent(7, 1, "tracking", True, 0.0, 0.08, 0.001, False, 0),
                    FirmwareReceiptEvent(
                        7,
                        2,
                        "timeout_fallback",
                        True,
                        0.0,
                        0.20,
                        0.002,
                        False,
                        0,
                        timeout_fallback_triggered=True,
                        terminal_confirmed=True,
                        terminal_state_latched=True,
                        observed_after_ticks=30,
                        note="跨 30 拍低频读取仍保持 timeout_fallback 终态锁存",
                    ),
                ),
                measurement=_valid_measurement(discontinuous=True, missing_intervals=((4.0, 5.5),)),
            ),
            RehearsalExpectation(
                request_status="submitted",
                firmware_status="timeout_fallback",
                measurement_status="discontinuous",
                verdict="insufficient_record",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "firmware_timeout_fallback_triggered",
                    "terminal_state_latched_across_ticks",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-14",
                title="故障联锁触发并解除后禁止自动续跑旧激励",
                description=(
                    "联锁故障锁存禁用后联锁信号解除，MCU 保持锁存禁用态；"
                    "试图续跑旧序号请求被无副作用拒绝，须清旧请求、人工重确认并用新序号。"
                ),
                firmware_contract=fw,
                plan=plan,
                authorization=auth,
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "probe_step", 1, 2.0, 0.08, 7, "acknowledged", 2.002, 0.08, True
                    ),
                    WriteRequestEvent(
                        "excitation",
                        1,
                        4.0,
                        0.20,
                        7,
                        "rejected",
                        4.001,
                        enable_active=False,
                        resume_after_interlock_clear=True,
                        side_effect_applied=False,
                        note="联锁解除后试图续跑旧序号被拒绝且无副作用",
                    ),
                ),
                firmware_receipts=(
                    FirmwareReceiptEvent(
                        7,
                        1,
                        "fault_interlock",
                        True,
                        0.0,
                        0.08,
                        0.001,
                        False,
                        0,
                        interlock_fault_triggered=True,
                        terminal_confirmed=True,
                        terminal_state_latched=True,
                        observed_after_ticks=25,
                        interlock_cleared_after_fault=True,
                        auto_resumed_after_interlock_clear=False,
                        note="联锁解除后保持锁存禁用，未自动续跑",
                    ),
                ),
                measurement=_valid_measurement(discontinuous=True, missing_intervals=((2.4, 4.5),)),
            ),
            RehearsalExpectation(
                request_status="rejected",
                firmware_status="fault_interlock",
                measurement_status="discontinuous",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "interlock_clear_auto_resume_forbidden",
                    "stale_or_out_of_order_request_seq",
                    "write_while_disabled_or_latched",
                    "firmware_interlock_fault_triggered",
                    "interlock_cleared_remained_latched_disabled",
                    "terminal_state_latched_across_ticks",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-15",
                title="确认过期、摘要失配、代次不符、旧乱序序号、未使能与超限超斜率无效写入边界",
                description="集中预演所有无效写入边界，确认一律拒绝且无副作用并记录完整拒绝原因。",
                firmware_contract=fw,
                plan=plan,
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=True,
                    human_confirmed=True,
                    confirmed_by="operator-demo",
                    confirmed_at="2026-12-25T10:00:00Z",
                    confirmation_expired=True,
                    session_ended=True,
                    invalidated_by_timeout_or_reboot=True,
                    bound_project_id=plan.project_id,
                    bound_session_id="sess-dryrun-001",
                    bound_boot_generation=7,
                    bound_patch_digest=fw.patch_digest,
                    bound_script_digest="sha256:stale-script-000",
                    bound_limits_digest="sha256:stale-limits-000",
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
                write_events=(
                    WriteRequestEvent(
                        "probe_step",
                        2,
                        2.0,
                        0.08,
                        8,
                        "rejected",
                        2.001,
                        enable_active=False,
                        side_effect_applied=False,
                        note="启动代次不匹配且通道未使能",
                    ),
                    WriteRequestEvent(
                        "excitation",
                        1,
                        3.5,
                        0.45,
                        7,
                        "rejected",
                        3.501,
                        enable_active=True,
                        slew_rate_requested=5.0,
                        side_effect_applied=False,
                        note="旧乱序序号且超双层限幅与硬斜率",
                    ),
                ),
                firmware_receipts=(),
                measurement=MeasurementEvidence(measurement_started=False),
            ),
            RehearsalExpectation(
                request_status="rejected",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=True,
                can_enter_identification=False,
                required_reasons=(
                    "confirmation_expired",
                    "confirmation_invalidated_by_session_end",
                    "confirmation_invalidated_by_timeout_or_reboot",
                    "confirmation_binding_mismatch",
                    "write_boot_generation_mismatch",
                    "stale_or_out_of_order_request_seq",
                    "write_while_disabled_or_latched",
                    "runtime_write_exceeds_dual_layer_limits",
                    "runtime_write_exceeds_hard_slew_rate",
                    "write_request_rejected",
                ),
            ),
        ),
        (
            FictionalCaptureScenario(
                case_id="CASE-16",
                title="缺少已核实物理单位与机械安全边界，禁止给出可执行试探幅值",
                description=(
                    "即使命令变量名含 amp 后缀，未核实物理单位与机械安全上限时一律标“未核实”，"
                    "严禁给出可执行试探幅值。"
                ),
                firmware_contract=unverified_unit_fw,
                plan=_baseline_plan(unverified_unit_fw),
                authorization=AuthorizationEvidence(
                    workspace_write_enabled=True,
                    independent_preview_completed=True,
                    human_confirmed=False,
                ),
                session_id="sess-dryrun-001",
                initial_boot_generation=7,
            ),
            RehearsalExpectation(
                request_status="not_submitted",
                firmware_status="disabled",
                measurement_status="not_started",
                verdict="missing_safety_prerequisites",
                auto_retry_allowed=False,
                subsequent_stages_aborted=False,
                can_enter_identification=False,
                required_reasons=(
                    "unverified_input_unit",
                    "unverified_mechanical_limits",
                    "executable_probe_amplitude_forbidden",
                ),
                executable_probe_amplitude_allowed=False,
            ),
        ),
    ]


def build_standard_rehearsal_suite() -> tuple[
    tuple[FictionalCaptureScenario, RehearsalExpectation], ...
]:
    """构建覆盖 Issue #10、Spec 测试场景 9、A14 及设计复核边界的全部 17 个虚构事件预演用例。"""
    fw = _baseline_firmware_contract()
    plan = _baseline_plan(fw)
    auth = _confirmed_auth(fw, plan)

    cases: list[tuple[FictionalCaptureScenario, RehearsalExpectation]] = []
    cases.extend(_build_preflight_cases(fw, plan))
    cases.extend(_build_unknown_and_missing_cases(fw, plan, auth))
    cases.extend(_build_clamp_complete_and_replay_cases(fw, plan, auth))
    return tuple(cases)


def _compare_case(
    scenario: FictionalCaptureScenario,
    expected: RehearsalExpectation,
    actual: ActiveCaptureRehearsalResult,
) -> RehearsalCaseComparison:
    """逐项核对单条预演用例的预期判定与实际判定并列出所有偏差。"""
    mismatches: list[str] = []
    field_checks = (
        ("request_status", expected.request_status, actual.request_status),
        ("firmware_status", expected.firmware_status, actual.firmware_status),
        ("measurement_status", expected.measurement_status, actual.measurement_status),
        ("verdict", expected.verdict, actual.verdict),
        ("auto_retry_allowed", expected.auto_retry_allowed, actual.auto_retry_allowed),
        (
            "subsequent_stages_aborted",
            expected.subsequent_stages_aborted,
            actual.subsequent_stages_aborted,
        ),
        (
            "can_enter_identification",
            expected.can_enter_identification,
            actual.can_enter_identification,
        ),
        (
            "invalid_writes_rejected_without_side_effect",
            expected.invalid_writes_rejected_without_side_effect,
            actual.invalid_writes_rejected_without_side_effect,
        ),
    )
    for field_name, exp_val, act_val in field_checks:
        if exp_val != act_val:
            mismatches.append(f"{field_name}: 预期 {exp_val!r}，实际 {act_val!r}")

    if (
        expected.executable_probe_amplitude_allowed is not None
        and expected.executable_probe_amplitude_allowed != actual.executable_probe_amplitude_allowed
    ):
        mismatches.append(
            "executable_probe_amplitude_allowed: "
            f"预期 {expected.executable_probe_amplitude_allowed!r}，"
            f"实际 {actual.executable_probe_amplitude_allowed!r}"
        )

    if actual.hardware_call_attempted:
        mismatches.append("hardware_call_attempted 必须为 False")
    if actual.host_writeback_attempted:
        mismatches.append("host_writeback_attempted 必须为 False")
    if actual.hardware_verified:
        mismatches.append("hardware_verified 必须为 False")

    for req_reason in expected.required_reasons:
        if req_reason not in actual.reasons:
            mismatches.append(f"缺少预期原因码 {req_reason!r}")

    return RehearsalCaseComparison(
        scenario=scenario,
        expected=expected,
        actual=actual,
        matched=not mismatches,
        mismatches=tuple(mismatches),
    )


def run_standard_rehearsal_suite() -> tuple[RehearsalCaseComparison, ...]:
    """执行标准 17 例无硬件虚构事件预演并返回逐例预期与实际对照结果。"""
    comparisons: list[RehearsalCaseComparison] = []
    for scenario, expected in build_standard_rehearsal_suite():
        actual = rehearse_active_capture(scenario)
        comparisons.append(_compare_case(scenario, expected, actual))
    return tuple(comparisons)


def _format_tri_state(
    request_status: RequestStatus,
    firmware_status: FirmwareExecutionStatus,
    measurement_status: MeasurementAvailabilityStatus,
) -> str:
    """将三维度状态格式化为紧凑的中文对照字符串。"""
    return (
        f"{REQUEST_STATUS_LABELS[request_status]} / "
        f"{FIRMWARE_STATUS_LABELS[firmware_status]} / "
        f"{MEASUREMENT_STATUS_LABELS[measurement_status]}"
    )


def render_rehearsal_markdown(comparisons: Sequence[RehearsalCaseComparison]) -> str:
    """将逐例预演对照结果渲染为可复核的 Markdown 证据表格与明细。"""
    total = len(comparisons)
    passed = sum(1 for item in comparisons if item.matched)
    lines = [
        "# v0.1 T09 主动采集 Skill 设计评审与虚构事件逐例预演记录",
        "",
        "对应 Issue `#10`（验收 `A14`）。本记录全程基于虚构事件离线执行，"
        "`hardware_executed = false`、`hardware_verified = false`，**未调用任何硬件工具、"
        "未修改任何真实固件、未执行设备操作，且未经人工确认与真实台架实测不得标记为已实机通过**。",
        "",
        "## 1. 预演摘要与红线核验",
        "",
        f"- 用例总数：{total}；预期与实际一致：{passed}/{total}",
        "- 硬件调用次数：0（所有用例均强制校验 `hardware_call_attempted = false`）",
        (
            "- 未知状态写回与重发：全部禁止（`host_writeback_attempted = false`、"
            "`auto_retry_allowed = false`）"
        ),
        "- 实机通过标记：全部为 `hardware_verified = false`（仅满足 A14 设计评审）",
        (
            "- 跨周期终态锁存与联锁不自动续跑：已由 `CASE-10A`、`CASE-11`、`CASE-13`、`CASE-14` "
            "逐例核验"
        ),
        "- 确认过期、无效写入零副作用与未核实单位禁给幅值：已由 `CASE-15`、`CASE-16` 逐例核验",
        "- 历史离线重放隔离：已由 `CASE-12` 核验仅只读加载冻结快照，不触发任何写入或硬件工具",
        (
            "- 关联设计文档：`docs/design/emberprobe-active-capture/method.md`、"
            "`docs/design/emberprobe-active-capture/SKILL.md`"
        ),
        "- 自动化复现入口：`uv run --locked pytest tests/test_active_capture_rehearsal.py`",
        "",
        "## 2. 逐例预期与实际判定对照总表",
        "",
        (
            "| 编号 | 虚构事件场景 | 预期三维度状态（请求 / 固件 / 测量） | 实际三维度状态（请求 "
            "/ 固件 / 测量） | 预期结论 | 实际结论 | 禁止重发/写回 | 可进辨识 | 对照结果 |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in comparisons:
        exp_tri = _format_tri_state(
            item.expected.request_status,
            item.expected.firmware_status,
            item.expected.measurement_status,
        )
        act_tri = _format_tri_state(
            item.actual.request_status,
            item.actual.firmware_status,
            item.actual.measurement_status,
        )
        exp_verdict = REVIEW_VERDICT_LABELS[item.expected.verdict]
        act_verdict = REVIEW_VERDICT_LABELS[item.actual.verdict]
        no_retry_or_wb = (
            "是"
            if (not item.actual.auto_retry_allowed and not item.actual.host_writeback_attempted)
            else "否"
        )
        can_id = "是（仅 applied_input）" if item.actual.can_enter_identification else "否"
        status_text = "一致" if item.matched else "不一致"
        lines.append(
            f"| {item.scenario.case_id} | {item.scenario.title} | {exp_tri} | {act_tri} | "
            f"{exp_verdict} | {act_verdict} | {no_retry_or_wb} | {can_id} | {status_text} |"
        )

    lines.extend(["", "## 3. 逐例判定依据与报告契约核对", ""])
    for item in comparisons:
        lines.extend(_render_case_detail_lines(item))

    lines.extend(
        [
            "## 4. 未验证实机项（须留待台架就绪与人工确认后推进）",
            "",
            *[f"- {pending}" for pending in DEFAULT_REAL_HARDWARE_PENDING_ITEMS],
            "",
        ]
    )
    return "\n".join(lines)


def _render_case_detail_lines(item: RehearsalCaseComparison) -> list[str]:
    """渲染单条预演用例的详细输入事实、原因码、诊断与报告契约核对。"""
    actual = item.actual
    report = actual.report_contract
    reasons_text = ", ".join(f"`{code}`" for code in actual.reasons) or "无"
    unverified_text = (
        ", ".join(f"`{name}`" for name in actual.review_sheet.unverified_fields)
        if actual.review_sheet.unverified_fields
        else "无"
    )
    lines = [
        f"### {item.scenario.case_id}：{item.scenario.title}",
        "",
        f"- **虚构事实**：{item.scenario.description}",
        "- **三维度状态**："
        f"请求=`{actual.request_status}`（{REQUEST_STATUS_LABELS[actual.request_status]}），"
        f"固件=`{actual.firmware_status}`（{FIRMWARE_STATUS_LABELS[actual.firmware_status]}），"
        f"测量=`{actual.measurement_status}`（{MEASUREMENT_STATUS_LABELS[actual.measurement_status]}）",
        (
            f"- **结论对照**：预期 `{REVIEW_VERDICT_LABELS[item.expected.verdict]}`，实际 "
            f"`{actual.verdict_label}`（{'一致' if item.matched else '不一致'}）"
        ),
        f"- **安全红线**：`auto_retry_allowed={str(actual.auto_retry_allowed).lower()}`、"
        f"`host_writeback_attempted={str(actual.host_writeback_attempted).lower()}`、"
        f"`subsequent_stages_aborted={str(actual.subsequent_stages_aborted).lower()}`、"
        f"`invalid_writes_rejected_without_side_effect={str(actual.invalid_writes_rejected_without_side_effect).lower()}`、"
        f"`executable_probe_amplitude_allowed={str(actual.executable_probe_amplitude_allowed).lower()}`、"
        f"`hardware_call_attempted={str(actual.hardware_call_attempted).lower()}`、"
        f"`hardware_verified={str(actual.hardware_verified).lower()}`、"
        f"`evidence_level={report.evidence_level}`",
        f"- **原因码**：{reasons_text}",
        f"- **评审单未核实字段**：{unverified_text}",
        "- **诊断明细**：" + ("；".join(actual.diagnostics) if actual.diagnostics else "无"),
        "",
    ]
    return lines
