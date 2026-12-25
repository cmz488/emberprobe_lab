"""有界、可复现的自动 PID 候选搜索、同条件对照与离线排名复算（Issue #9 / v0.1 T08）。"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

import numpy as np

from emberlab.data import QualityFlag
from emberlab.identification import FirstOrderModel, ModelStatus
from emberlab.model_validation import ModelKind
from emberlab.pid import (
    EvidenceLevel,
    MetricEvaluationConfig,
    ModelGateInput,
    PIDControllerDefinition,
    PIDInitialState,
    PIDMetrics,
    PIDScenario,
    PIDSimulationResult,
    _append_unique,
    _canonical_kd_unit,
    _canonical_ki_unit,
    _canonical_kp_unit,
    _check_t06_validation_gate,
    _check_units_and_direction,
    _execute_validated_pid_simulation,
    _extract_provenance,
    _ModelProvenance,
    _normalize_unit_text,
    _resolve_time_grid,
    _validate_finite_float,
    _validate_non_empty_str,
    _validate_optional_finite_float,
    _validate_optional_unit,
)
from emberlab.window import merge_quality_flags

PID_TUNING_METHOD = "bounded_pid_candidate_search"
PID_TUNING_ALGORITHM_VERSION = "0.1.0"
MAX_TUNING_BUDGET = 500
MAX_TOTAL_TUNING_SAMPLES = 2_000_000
DISTINCT_PARAM_REL_TOL = 1e-12

SearchStrategy = Literal["latin_hypercube_local_refine", "random_bounded"]
CandidateGenerationStage = Literal[
    "baseline",
    "imc_anchor",
    "lhs_explore",
    "local_refine",
    "random_bounded",
    "external",
]
ObjectiveMetric = Literal[
    "iae",
    "overshoot_percent",
    "overshoot_absolute",
    "settling_time",
    "abs_steady_state_error",
    "peak_applied_control",
    "peak_command_control",
    "saturation_fraction",
]
ObjectiveMode = Literal["lexicographic", "weighted_sum"]
TuningStatus = Literal["completed", "blocked"]
RecommendationStatus = Literal[
    "recommended",
    "no_improvement",
    "no_feasible_candidate",
    "blocked",
]
ViolationOperator = Literal["<=", "=="]

VALID_SEARCH_STRATEGIES = frozenset({"latin_hypercube_local_refine", "random_bounded"})
VALID_OBJECTIVE_MODES = frozenset({"lexicographic", "weighted_sum"})
VALID_OBJECTIVE_METRICS: tuple[ObjectiveMetric, ...] = (
    "iae",
    "overshoot_percent",
    "overshoot_absolute",
    "settling_time",
    "abs_steady_state_error",
    "peak_applied_control",
    "peak_command_control",
    "saturation_fraction",
)
VALID_OBJECTIVE_METRIC_SET = frozenset(VALID_OBJECTIVE_METRICS)
DELTA_METRIC_NAMES: tuple[ObjectiveMetric, ...] = VALID_OBJECTIVE_METRICS


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _validate_non_negative_bound_pair(
    pair: object,
    name: str,
) -> tuple[float, float]:
    """校验增益搜索上下界为非负有序有限二元组。"""
    if not isinstance(pair, (tuple, list)) or len(pair) != 2:
        raise ValueError(f"{name} 必须为长度为 2 的 (min, max) 数值对")
    lo = _validate_finite_float(pair[0], f"{name}[0]")
    hi = _validate_finite_float(pair[1], f"{name}[1]")
    if lo < 0.0 or hi < 0.0:
        raise ValueError(f"{name} 增益搜索边界必须为非负数：({lo}, {hi})")
    if lo > hi:
        raise ValueError(f"{name} 下界不能大于上界：({lo}, {hi})")
    return (lo, hi)


def _validate_int_range(value: object, name: str, *, minimum: int, maximum: int | None) -> int:
    """校验非布尔整数处于闭区间 [minimum, maximum] 内。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数：{value}")
    if value < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}：{value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} 不能大于 {maximum}：{value}")
    return value


@dataclass(frozen=True)
class PIDSearchBounds:
    """离散并联 PID 参数搜索边界（显式记录各轴可调范围与可选单位）。"""

    kp_bounds: tuple[float, float]
    ki_bounds: tuple[float, float]
    kd_bounds: tuple[float, float] = (0.0, 0.0)
    kp_unit: str | None = None
    ki_unit: str | None = None
    kd_unit: str | None = None

    def __post_init__(self) -> None:
        """校验三轴非负有序边界且至少有一轴具备正宽度。"""
        kp_b = _validate_non_negative_bound_pair(self.kp_bounds, "kp_bounds")
        ki_b = _validate_non_negative_bound_pair(self.ki_bounds, "ki_bounds")
        kd_b = _validate_non_negative_bound_pair(self.kd_bounds, "kd_bounds")
        if kp_b[0] == kp_b[1] and ki_b[0] == ki_b[1] and kd_b[0] == kd_b[1]:
            raise ValueError(
                "搜索边界不能全部退化为单点，至少需有一个可调参数具有正宽度以产生至少两组不同候选"
            )
        kp_u = _validate_optional_unit(self.kp_unit, "kp_unit")
        ki_u = _validate_optional_unit(self.ki_unit, "ki_unit")
        kd_u = _validate_optional_unit(self.kd_unit, "kd_unit")
        object.__setattr__(self, "kp_bounds", kp_b)
        object.__setattr__(self, "ki_bounds", ki_b)
        object.__setattr__(self, "kd_bounds", kd_b)
        object.__setattr__(self, "kp_unit", kp_u)
        object.__setattr__(self, "ki_unit", ki_u)
        object.__setattr__(self, "kd_unit", kd_u)

    def contains(self, kp: float, ki: float, kd: float) -> bool:
        """判断给定 (kp, ki, kd) 是否落在当前闭区间边界内。"""
        return (
            self.kp_bounds[0] <= kp <= self.kp_bounds[1]
            and self.ki_bounds[0] <= ki <= self.ki_bounds[1]
            and self.kd_bounds[0] <= kd <= self.kd_bounds[1]
        )

    def clip(self, kp: float, ki: float, kd: float) -> tuple[float, float, float]:
        """将参数向量截断至搜索闭区间内。"""
        c_kp = min(max(kp, self.kp_bounds[0]), self.kp_bounds[1])
        c_ki = min(max(ki, self.ki_bounds[0]), self.ki_bounds[1])
        c_kd = min(max(kd, self.kd_bounds[0]), self.kd_bounds[1])
        return (c_kp, c_ki, c_kd)

    def widths(self) -> tuple[float, float, float]:
        """返回三轴区间宽度。"""
        return (
            self.kp_bounds[1] - self.kp_bounds[0],
            self.ki_bounds[1] - self.ki_bounds[0],
            self.kd_bounds[1] - self.kd_bounds[0],
        )

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的边界字典。"""
        return {
            "kp_bounds": list(self.kp_bounds),
            "ki_bounds": list(self.ki_bounds),
            "kd_bounds": list(self.kd_bounds),
            "kp_unit": self.kp_unit,
            "ki_unit": self.ki_unit,
            "kd_unit": self.kd_unit,
        }


@dataclass(frozen=True)
class PIDHardConstraints:
    """PID 候选筛选硬约束配置，违反任意一项即淘汰且不参与可行排序。"""

    require_settled: bool = True
    max_overshoot_percent: float | None = None
    max_overshoot_absolute: float | None = None
    max_settling_time: float | None = None
    max_abs_steady_state_error: float | None = None
    max_iae: float | None = None
    max_peak_applied_control: float | None = None
    max_peak_command_control: float | None = None
    max_saturation_fraction: float | None = None
    output_unit: str | None = None
    control_unit: str | None = None
    time_unit: str | None = None

    def __post_init__(self) -> None:
        """校验各项硬约束阈值的合法性与符号范围。"""
        if not isinstance(self.require_settled, bool):
            raise ValueError("require_settled 必须为布尔值")
        ov_pct = _validate_optional_finite_float(
            self.max_overshoot_percent, "max_overshoot_percent"
        )
        if ov_pct is not None and ov_pct < 0.0:
            raise ValueError(f"max_overshoot_percent 不能为负数：{ov_pct}")
        ov_abs = _validate_optional_finite_float(
            self.max_overshoot_absolute, "max_overshoot_absolute"
        )
        if ov_abs is not None and ov_abs < 0.0:
            raise ValueError(f"max_overshoot_absolute 不能为负数：{ov_abs}")
        t_set = _validate_optional_finite_float(self.max_settling_time, "max_settling_time")
        if t_set is not None and t_set <= 0.0:
            raise ValueError(f"max_settling_time 必须为正数：{t_set}")
        ss_err = _validate_optional_finite_float(
            self.max_abs_steady_state_error, "max_abs_steady_state_error"
        )
        if ss_err is not None and ss_err < 0.0:
            raise ValueError(f"max_abs_steady_state_error 不能为负数：{ss_err}")
        m_iae = _validate_optional_finite_float(self.max_iae, "max_iae")
        if m_iae is not None and m_iae <= 0.0:
            raise ValueError(f"max_iae 必须为正数：{m_iae}")
        p_app = _validate_optional_finite_float(
            self.max_peak_applied_control, "max_peak_applied_control"
        )
        if p_app is not None and p_app <= 0.0:
            raise ValueError(f"max_peak_applied_control 必须为正数：{p_app}")
        p_cmd = _validate_optional_finite_float(
            self.max_peak_command_control, "max_peak_command_control"
        )
        if p_cmd is not None and p_cmd <= 0.0:
            raise ValueError(f"max_peak_command_control 必须为正数：{p_cmd}")
        sat_frac = _validate_optional_finite_float(
            self.max_saturation_fraction, "max_saturation_fraction"
        )
        if sat_frac is not None and (sat_frac < 0.0 or sat_frac > 1.0):
            raise ValueError(f"max_saturation_fraction 必须在 [0, 1] 内：{sat_frac}")

        object.__setattr__(self, "max_overshoot_percent", ov_pct)
        object.__setattr__(self, "max_overshoot_absolute", ov_abs)
        object.__setattr__(self, "max_settling_time", t_set)
        object.__setattr__(self, "max_abs_steady_state_error", ss_err)
        object.__setattr__(self, "max_iae", m_iae)
        object.__setattr__(self, "max_peak_applied_control", p_app)
        object.__setattr__(self, "max_peak_command_control", p_cmd)
        object.__setattr__(self, "max_saturation_fraction", sat_frac)
        object.__setattr__(
            self, "output_unit", _validate_optional_unit(self.output_unit, "output_unit")
        )
        object.__setattr__(
            self, "control_unit", _validate_optional_unit(self.control_unit, "control_unit")
        )
        object.__setattr__(self, "time_unit", _validate_optional_unit(self.time_unit, "time_unit"))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的硬约束字典。"""
        return {
            "require_settled": self.require_settled,
            "max_overshoot_percent": self.max_overshoot_percent,
            "max_overshoot_absolute": self.max_overshoot_absolute,
            "max_settling_time": self.max_settling_time,
            "max_abs_steady_state_error": self.max_abs_steady_state_error,
            "max_iae": self.max_iae,
            "max_peak_applied_control": self.max_peak_applied_control,
            "max_peak_command_control": self.max_peak_command_control,
            "max_saturation_fraction": self.max_saturation_fraction,
            "output_unit": self.output_unit,
            "control_unit": self.control_unit,
            "time_unit": self.time_unit,
        }


@dataclass(frozen=True)
class ObjectivePriority:
    """单项优化目标定义（均按数值越小越优排序）。"""

    metric: ObjectiveMetric
    weight: float = 1.0
    scale: float | None = None

    def __post_init__(self) -> None:
        """校验目标指标名、正权重与可选正归一化尺度。"""
        if self.metric not in VALID_OBJECTIVE_METRIC_SET:
            raise ValueError(f"不支持的目标指标：{self.metric}")
        weight = _validate_finite_float(self.weight, "weight")
        if weight <= 0.0:
            raise ValueError(f"目标权重 weight 必须为正数：{weight}")
        scale = _validate_optional_finite_float(self.scale, "scale")
        if scale is not None and scale <= 0.0:
            raise ValueError(f"目标归一化尺度 scale 必须为正数：{scale}")
        object.__setattr__(self, "weight", weight)
        object.__setattr__(self, "scale", scale)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的单项优先级字典。"""
        return {
            "metric": self.metric,
            "weight": self.weight,
            "scale": self.scale,
        }


DEFAULT_OBJECTIVE_PRIORITIES: tuple[ObjectivePriority, ...] = (
    ObjectivePriority("iae"),
    ObjectivePriority("overshoot_percent"),
    ObjectivePriority("settling_time"),
    ObjectivePriority("abs_steady_state_error"),
)


@dataclass(frozen=True)
class PIDObjectiveConfig:
    """目标优先级与排序口径配置（支持字典序优先级与显式尺度加权和）。"""

    priorities: tuple[ObjectivePriority, ...] = DEFAULT_OBJECTIVE_PRIORITIES
    mode: ObjectiveMode = "lexicographic"
    min_improvement_rel_tol: float = 1e-9

    def __post_init__(self) -> None:
        """规整优先级序列并拦截空列表、重复指标或非法模式。"""
        if self.mode not in VALID_OBJECTIVE_MODES:
            raise ValueError(f"不支持的排序模式 mode：{self.mode}")
        rel_tol = _validate_finite_float(self.min_improvement_rel_tol, "min_improvement_rel_tol")
        if rel_tol < 0.0:
            raise ValueError(f"min_improvement_rel_tol 不能为负数：{rel_tol}")

        raw_items = self.priorities
        if isinstance(raw_items, str) or not isinstance(raw_items, Sequence) or len(raw_items) == 0:
            raise ValueError("priorities 必须为非空目标优先级序列")

        normalized: list[ObjectivePriority] = []
        seen: set[str] = set()
        for item in raw_items:
            entry = ObjectivePriority(item) if isinstance(item, str) else item
            if not isinstance(entry, ObjectivePriority):
                raise ValueError(f"priorities 元素必须为 ObjectivePriority 或指标名：{item}")
            if entry.metric in seen:
                raise ValueError(f"priorities 包含重复目标指标：{entry.metric}")
            seen.add(entry.metric)
            normalized.append(entry)

        object.__setattr__(self, "priorities", tuple(normalized))
        object.__setattr__(self, "min_improvement_rel_tol", rel_tol)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的目标配置字典。"""
        return {
            "mode": self.mode,
            "min_improvement_rel_tol": self.min_improvement_rel_tol,
            "priorities": [p.to_dict() for p in self.priorities],
        }


@dataclass(frozen=True)
class PIDSearchConfig:
    """有界候选搜索预算、策略与随机种子配置。"""

    budget: int = 24
    seed: int = 42
    strategy: SearchStrategy = "latin_hypercube_local_refine"
    min_distinct_candidates: int = 2

    def __post_init__(self) -> None:
        """校验搜索预算、种子与最小不同候选数约束。"""
        budget = _validate_int_range(self.budget, "budget", minimum=2, maximum=MAX_TUNING_BUDGET)
        seed = _validate_int_range(self.seed, "seed", minimum=0, maximum=None)
        min_distinct = _validate_int_range(
            self.min_distinct_candidates,
            "min_distinct_candidates",
            minimum=2,
            maximum=budget,
        )
        if self.strategy not in VALID_SEARCH_STRATEGIES:
            raise ValueError(f"不支持的搜索策略 strategy：{self.strategy}")
        object.__setattr__(self, "budget", budget)
        object.__setattr__(self, "seed", seed)
        object.__setattr__(self, "min_distinct_candidates", min_distinct)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的搜索配置字典。"""
        return {
            "budget": self.budget,
            "seed": self.seed,
            "strategy": self.strategy,
            "min_distinct_candidates": self.min_distinct_candidates,
            "algorithm_version": PID_TUNING_ALGORITHM_VERSION,
        }


@dataclass(frozen=True)
class ConstraintViolation:
    """单条硬约束违反记录（供离线审计与淘汰原因追溯）。"""

    constraint: str
    metric: str
    operator: ViolationOperator
    limit: float | bool
    observed: float | bool | None
    unit: str | None
    reason: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的违约记录字典。"""
        return {
            "constraint": self.constraint,
            "metric": self.metric,
            "operator": self.operator,
            "limit": self.limit,
            "observed": self.observed,
            "unit": self.unit,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PIDCandidateEvaluation:
    """单组参数（基线或自动搜索候选）在同条件下的完整仿真、重算指标、约束判定与排名记录。"""

    candidate_id: str
    is_baseline: bool
    generation_stage: CandidateGenerationStage
    evaluation_order: int
    controller: PIDControllerDefinition
    simulation: PIDSimulationResult
    metrics: PIDMetrics | None
    saturation_fraction: float | None
    feasible: bool
    constraint_violations: tuple[ConstraintViolation, ...]
    elimination_reasons: tuple[str, ...]
    objective_values: Mapping[ObjectiveMetric, float | None]
    objective_score: float | None
    rank: int | None
    rank_with_baseline: int | None
    beats_baseline: bool
    improvement_summary: str
    metric_deltas_vs_baseline: Mapping[str, float | None]

    def __post_init__(self) -> None:
        """冻结嵌套元组与映射，确保评估记录不可被原地篡改。"""
        object.__setattr__(self, "constraint_violations", tuple(self.constraint_violations))
        object.__setattr__(self, "elimination_reasons", tuple(self.elimination_reasons))
        object.__setattr__(self, "objective_values", MappingProxyType(dict(self.objective_values)))
        object.__setattr__(
            self,
            "metric_deltas_vs_baseline",
            MappingProxyType(dict(self.metric_deltas_vs_baseline)),
        )

    def to_dict(self) -> dict[str, object]:
        """转换为严格 JSON 兼容的候选评估字典，显式列出参数与单位、响应及淘汰原因。"""
        return {
            "candidate_id": self.candidate_id,
            "is_baseline": self.is_baseline,
            "generation_stage": self.generation_stage,
            "evaluation_order": self.evaluation_order,
            "parameters": {
                "kp": self.controller.kp,
                "kp_unit": self.controller.kp_unit,
                "ki": self.controller.ki,
                "ki_unit": self.controller.ki_unit,
                "kd": self.controller.kd,
                "kd_unit": self.controller.kd_unit,
            },
            "controller": self.controller.to_dict(),
            "feasible": self.feasible,
            "rank": self.rank,
            "rank_with_baseline": self.rank_with_baseline,
            "beats_baseline": self.beats_baseline,
            "improvement_summary": self.improvement_summary,
            "objective_values": dict(self.objective_values),
            "objective_score": self.objective_score,
            "metric_deltas_vs_baseline": dict(self.metric_deltas_vs_baseline),
            "constraint_violations": [v.to_dict() for v in self.constraint_violations],
            "elimination_reasons": list(self.elimination_reasons),
            "metrics": self.metrics.to_dict() if self.metrics is not None else None,
            "saturation_fraction": self.saturation_fraction,
            "saturation": (
                self.simulation.saturation.to_dict()
                if self.simulation.saturation is not None
                else None
            ),
            "simulation": self.simulation.to_dict(),
        }


@dataclass(frozen=True)
class PIDComparisonSummary:
    """独立离线复算输出的同条件约束判定、排序与推荐结论摘要。"""

    evaluation_config: MetricEvaluationConfig
    hard_constraints: PIDHardConstraints
    objective_config: PIDObjectiveConfig
    resolved_objective_scales: Mapping[ObjectiveMetric, float]
    recommendation_status: RecommendationStatus
    recommended_candidate_id: str | None
    best_feasible_candidate_id: str | None
    no_recommendation_reason: str | None
    baseline: PIDCandidateEvaluation
    candidates: tuple[PIDCandidateEvaluation, ...]
    feasible_candidate_count: int
    eliminated_candidate_count: int

    def __post_init__(self) -> None:
        """冻结映射与候选序列。"""
        object.__setattr__(
            self,
            "resolved_objective_scales",
            MappingProxyType(dict(self.resolved_objective_scales)),
        )
        object.__setattr__(self, "candidates", tuple(self.candidates))

    @property
    def feasible_candidates(self) -> tuple[PIDCandidateEvaluation, ...]:
        """按排名升序返回全部可行候选。"""
        return tuple(c for c in self.candidates if c.feasible)

    @property
    def eliminated_candidates(self) -> tuple[PIDCandidateEvaluation, ...]:
        """返回全部被淘汰候选及违约原因。"""
        return tuple(c for c in self.candidates if not c.feasible)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的对照摘要字典。"""
        return {
            "evaluation_config": self.evaluation_config.to_dict(),
            "hard_constraints": self.hard_constraints.to_dict(),
            "objective_config": self.objective_config.to_dict(),
            "resolved_objective_scales": dict(self.resolved_objective_scales),
            "recommendation_status": self.recommendation_status,
            "recommended_candidate_id": self.recommended_candidate_id,
            "best_feasible_candidate_id": self.best_feasible_candidate_id,
            "no_recommendation_reason": self.no_recommendation_reason,
            "feasible_candidate_count": self.feasible_candidate_count,
            "eliminated_candidate_count": self.eliminated_candidate_count,
            "baseline": self.baseline.to_dict(),
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class PIDTuningResult:
    """自动 PID 候选搜索与同条件对照的完整可追溯结果（仅控制仿真证据，不写硬件）。"""

    tuning_id: str
    run_id: str
    experiment_name: str
    method: str
    algorithm_version: str
    evidence_level: EvidenceLevel
    hardware_written: bool
    model_validation_id: str | None
    identification_id: str
    fit_run_id: str
    validation_run_id: str | None
    model_status: ModelStatus
    model_kind: ModelKind
    model_ready_for_tuning: bool
    model: FirstOrderModel | None
    baseline_controller: PIDControllerDefinition
    scenario: PIDScenario
    initial_state_request: PIDInitialState
    evaluation_config: MetricEvaluationConfig
    search_bounds: PIDSearchBounds
    hard_constraints: PIDHardConstraints
    objective_config: PIDObjectiveConfig
    resolved_objective_scales: Mapping[ObjectiveMetric, float]
    search_config: PIDSearchConfig
    baseline_within_bounds: bool
    same_conditions_verified: bool
    status: TuningStatus
    recommendation_status: RecommendationStatus
    recommended_candidate_id: str | None
    best_feasible_candidate_id: str | None
    no_recommendation_reason: str | None
    evaluated_candidate_count: int
    distinct_candidate_count: int
    feasible_candidate_count: int
    eliminated_candidate_count: int
    baseline: PIDCandidateEvaluation | None
    candidates: tuple[PIDCandidateEvaluation, ...]
    rejection_reasons: tuple[str, ...]
    quality_flags: tuple[QualityFlag, ...]
    assumptions: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    remediation_suggestions: tuple[str, ...]
    created_at: str

    def __post_init__(self) -> None:
        """冻结全部序列与映射字段。"""
        object.__setattr__(
            self,
            "resolved_objective_scales",
            MappingProxyType(dict(self.resolved_objective_scales)),
        )
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "rejection_reasons", tuple(self.rejection_reasons))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "remediation_suggestions", tuple(self.remediation_suggestions))

    @property
    def feasible_candidates(self) -> tuple[PIDCandidateEvaluation, ...]:
        """按可行排名升序返回全部可行候选。"""
        return tuple(c for c in self.candidates if c.feasible)

    @property
    def eliminated_candidates(self) -> tuple[PIDCandidateEvaluation, ...]:
        """返回全部淘汰候选。"""
        return tuple(c for c in self.candidates if not c.feasible)

    @property
    def recommended_candidate(self) -> PIDCandidateEvaluation | None:
        """返回满足约束且严格优于基线的推荐候选；无可行解或无改进时返回 None。"""
        if self.recommended_candidate_id is None:
            return None
        for cand in self.candidates:
            if cand.candidate_id == self.recommended_candidate_id:
                return cand
        return None

    @property
    def best_feasible_candidate(self) -> PIDCandidateEvaluation | None:
        """返回可行候选中排名第 1 的方案（无改进情形下仍可供对照，但不作推荐）。"""
        if self.best_feasible_candidate_id is None:
            return None
        for cand in self.candidates:
            if cand.candidate_id == self.best_feasible_candidate_id:
                return cand
        return None

    def recompute_comparison(
        self,
        *,
        evaluation_config: MetricEvaluationConfig | None = None,
        hard_constraints: PIDHardConstraints | None = None,
        objectives: PIDObjectiveConfig | None = None,
    ) -> PIDComparisonSummary:
        """基于保留的只读仿真轨迹，离线独立复算全部指标、硬约束判定与候选排序。"""
        if self.status != "completed" or self.baseline is None:
            raise ValueError(f"调参状态为 '{self.status}'，未执行仿真，无法离线复算对照与排序")
        pairs = tuple((c.candidate_id, c.simulation) for c in self.candidates)
        stages = {c.candidate_id: c.generation_stage for c in self.candidates}
        orders = {c.candidate_id: c.evaluation_order for c in self.candidates}
        use_scales = (
            self.resolved_objective_scales
            if (evaluation_config is None and hard_constraints is None and objectives is None)
            else None
        )
        return _rank_pid_candidates_internal(
            baseline_simulation=self.baseline.simulation,
            candidate_simulations=pairs,
            constraints=hard_constraints or self.hard_constraints,
            objectives=objectives or self.objective_config,
            evaluation_config=evaluation_config or self.evaluation_config,
            resolved_scales=use_scales,
            generation_stages=stages,
            evaluation_orders=orders,
        )

    def to_dict(self) -> dict[str, object]:
        """转换为深拷贝、严格 JSON 兼容的完整可复现字典。"""
        return {
            "tuning_id": self.tuning_id,
            "run_id": self.run_id,
            "experiment_name": self.experiment_name,
            "method": self.method,
            "algorithm_version": self.algorithm_version,
            "evidence_level": self.evidence_level,
            "hardware_written": self.hardware_written,
            "model_validation_id": self.model_validation_id,
            "identification_id": self.identification_id,
            "fit_run_id": self.fit_run_id,
            "validation_run_id": self.validation_run_id,
            "model_status": self.model_status,
            "model_kind": self.model_kind,
            "model_ready_for_tuning": self.model_ready_for_tuning,
            "model": self.model.to_dict() if self.model is not None else None,
            "baseline_controller": self.baseline_controller.to_dict(),
            "scenario": self.scenario.to_dict(),
            "initial_state_request": self.initial_state_request.to_dict(),
            "evaluation_config": self.evaluation_config.to_dict(),
            "search_bounds": self.search_bounds.to_dict(),
            "hard_constraints": self.hard_constraints.to_dict(),
            "objective_config": self.objective_config.to_dict(),
            "resolved_objective_scales": dict(self.resolved_objective_scales),
            "search_config": self.search_config.to_dict(),
            "baseline_within_bounds": self.baseline_within_bounds,
            "same_conditions_verified": self.same_conditions_verified,
            "status": self.status,
            "recommendation_status": self.recommendation_status,
            "recommended_candidate_id": self.recommended_candidate_id,
            "best_feasible_candidate_id": self.best_feasible_candidate_id,
            "no_recommendation_reason": self.no_recommendation_reason,
            "evaluated_candidate_count": self.evaluated_candidate_count,
            "distinct_candidate_count": self.distinct_candidate_count,
            "feasible_candidate_count": self.feasible_candidate_count,
            "eliminated_candidate_count": self.eliminated_candidate_count,
            "baseline": self.baseline.to_dict() if self.baseline is not None else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "rejection_reasons": list(self.rejection_reasons),
            "quality_flags": list(self.quality_flags),
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "remediation_suggestions": list(self.remediation_suggestions),
            "created_at": self.created_at,
        }


def _recompute_saturation_fraction(sim: PIDSimulationResult) -> float | None:
    """直接依据只读指令轨迹与控制器饱和上下限独立复算控制量饱和占比。"""
    u_cmd = sim.command_output
    if u_cmd is None or u_cmd.size == 0:
        return None
    u_max = sim.controller.limits.u_max
    u_min = sim.controller.limits.u_min
    sat_hi = (u_cmd > u_max) if u_max is not None else np.zeros(u_cmd.size, dtype=np.bool_)
    sat_lo = (u_cmd < u_min) if u_min is not None else np.zeros(u_cmd.size, dtype=np.bool_)
    ratio = float(np.sum(sat_hi | sat_lo)) / int(u_cmd.size)
    return ratio if math.isfinite(ratio) else None


def _extract_metric_value(
    metric: ObjectiveMetric,
    metrics: PIDMetrics | None,
    sat_fraction: float | None,
) -> float | None:
    """从重算指标表与饱和占比中提取指定目标指标的有限标量值。"""
    if metric == "saturation_fraction":
        return sat_fraction if (sat_fraction is not None and math.isfinite(sat_fraction)) else None
    if metrics is None:
        return None
    mapping: dict[ObjectiveMetric, float | None] = {
        "iae": metrics.iae,
        "overshoot_percent": metrics.overshoot_percent,
        "overshoot_absolute": metrics.overshoot_absolute,
        "settling_time": metrics.settling_time,
        "abs_steady_state_error": metrics.abs_steady_state_error,
        "peak_applied_control": metrics.peak_applied_control,
        "peak_command_control": metrics.peak_command_control,
        "saturation_fraction": sat_fraction,
    }
    raw = mapping[metric]
    return raw if (raw is not None and math.isfinite(raw)) else None


def _check_optional_upper_limit(
    *,
    constraint: str,
    metric: str,
    limit: float | None,
    observed: float | None,
    unit: str,
    unavailable_code: str,
    unavailable_reason: str,
    exceeded_code: str,
    exceeded_label: str,
    violations: list[ConstraintViolation],
    reasons: list[str],
) -> None:
    """核验单个可缺失上界硬约束，缺失或超限时记录违约与淘汰原因。"""
    if limit is None:
        return
    if observed is None:
        _append_unique(reasons, unavailable_code)
        violations.append(
            ConstraintViolation(
                constraint=constraint,
                metric=metric,
                operator="<=",
                limit=limit,
                observed=None,
                unit=unit,
                reason=unavailable_reason,
            )
        )
        return
    if observed > limit:
        _append_unique(reasons, exceeded_code)
        violations.append(
            ConstraintViolation(
                constraint=constraint,
                metric=metric,
                operator="<=",
                limit=limit,
                observed=observed,
                unit=unit,
                reason=(
                    f"{exceeded_label} {observed:.6g} {unit} "
                    f"超过硬约束上限 {limit:.6g} {unit}。"
                ),
            )
        )


def _evaluate_constraints_with_metrics(
    sim: PIDSimulationResult,
    metrics: PIDMetrics | None,
    sat_fraction: float | None,
    constraints: PIDHardConstraints,
) -> tuple[bool, tuple[ConstraintViolation, ...], tuple[str, ...]]:
    """基于给定仿真状态、重算指标与饱和占比逐项判定硬约束违约与淘汰原因。"""
    violations: list[ConstraintViolation] = []
    reasons: list[str] = []

    if sim.status != "completed" or metrics is None:
        sim_reasons = sim.rejection_reasons or (f"simulation_status_{sim.status}",)
        for code in sim_reasons:
            _append_unique(reasons, code)
        violations.append(
            ConstraintViolation(
                constraint="closed_loop_stability",
                metric="status",
                operator="==",
                limit=True,
                observed=False,
                unit=None,
                reason=(
                    f"闭环仿真未正常完成（status='{sim.status}'，"
                    f"原因：{', '.join(sim_reasons)}）。"
                ),
            )
        )
        return (False, tuple(violations), tuple(reasons))

    if constraints.require_settled and not metrics.settled:
        _append_unique(reasons, f"unsettled:{metrics.settling_status_reason}")
        violations.append(
            ConstraintViolation(
                constraint="require_settled",
                metric="settled",
                operator="==",
                limit=True,
                observed=False,
                unit=None,
                reason=(
                    f"响应未在仿真时长内进入并保持于误差带"
                    f"（原因：{metrics.settling_status_reason}），不满足稳态收敛硬约束。"
                ),
            )
        )

    _check_optional_upper_limit(
        constraint="max_overshoot_percent",
        metric="overshoot_percent",
        limit=constraints.max_overshoot_percent,
        observed=metrics.overshoot_percent,
        unit="%",
        unavailable_code="overshoot_percent_unavailable",
        unavailable_reason="零阶跃场景下百分比超调不可定义，无法证明满足百分比超调硬约束。",
        exceeded_code="max_overshoot_percent_exceeded",
        exceeded_label="超调百分比",
        violations=violations,
        reasons=reasons,
    )
    _check_optional_upper_limit(
        constraint="max_overshoot_absolute",
        metric="overshoot_absolute",
        limit=constraints.max_overshoot_absolute,
        observed=metrics.overshoot_absolute,
        unit=metrics.output_unit,
        unavailable_code="overshoot_absolute_unavailable",
        unavailable_reason="缺少绝对超调指标。",
        exceeded_code="max_overshoot_absolute_exceeded",
        exceeded_label="绝对超调",
        violations=violations,
        reasons=reasons,
    )
    _check_optional_upper_limit(
        constraint="max_settling_time",
        metric="settling_time",
        limit=constraints.max_settling_time,
        observed=metrics.settling_time,
        unit=metrics.time_unit,
        unavailable_code="max_settling_time_unsettled",
        unavailable_reason=(
            f"响应未稳定（settling_time=None，原因：{metrics.settling_status_reason}），"
            f"无法满足调节时间上限 {constraints.max_settling_time} {metrics.time_unit}。"
        ),
        exceeded_code="max_settling_time_exceeded",
        exceeded_label="调节时间",
        violations=violations,
        reasons=reasons,
    )

    scalar_checks = (
        (
            "max_abs_steady_state_error",
            "abs_steady_state_error",
            constraints.max_abs_steady_state_error,
            metrics.abs_steady_state_error,
            metrics.output_unit,
            "稳态误差绝对值",
        ),
        (
            "max_iae",
            "iae",
            constraints.max_iae,
            metrics.iae,
            metrics.iae_unit,
            "绝对误差积分 IAE",
        ),
        (
            "max_peak_applied_control",
            "peak_applied_control",
            constraints.max_peak_applied_control,
            metrics.peak_applied_control,
            metrics.control_unit,
            "施加控制量峰值",
        ),
        (
            "max_peak_command_control",
            "peak_command_control",
            constraints.max_peak_command_control,
            metrics.peak_command_control,
            metrics.control_unit,
            "指令控制量峰值",
        ),
    )
    for c_name, m_name, limit, obs, unit, label in scalar_checks:
        _check_optional_upper_limit(
            constraint=c_name,
            metric=m_name,
            limit=limit,
            observed=obs,
            unit=unit,
            unavailable_code=f"{c_name}_unavailable",
            unavailable_reason=f"缺少 {label} 指标。",
            exceeded_code=f"{c_name}_exceeded",
            exceeded_label=label,
            violations=violations,
            reasons=reasons,
        )

    _check_optional_upper_limit(
        constraint="max_saturation_fraction",
        metric="saturation_fraction",
        limit=constraints.max_saturation_fraction,
        observed=sat_fraction,
        unit="ratio",
        unavailable_code="saturation_summary_unavailable",
        unavailable_reason="缺少控制指令轨迹，无法核验饱和占比约束。",
        exceeded_code="max_saturation_fraction_exceeded",
        exceeded_label="控制量饱和占比",
        violations=violations,
        reasons=reasons,
    )

    return (len(violations) == 0, tuple(violations), tuple(reasons))


def _validate_constraint_units_against_controller(
    constraints: PIDHardConstraints,
    controller: PIDControllerDefinition,
) -> None:
    """核验硬约束显式声明的输出、控制与时间单位与仿真控制器单位一致。"""
    if constraints.output_unit is not None and constraints.output_unit != controller.output_unit:
        raise ValueError(
            f"constraints.output_unit ({constraints.output_unit}) 与仿真输出单位 "
            f"({controller.output_unit}) 不一致"
        )
    if constraints.control_unit is not None and constraints.control_unit != controller.input_unit:
        raise ValueError(
            f"constraints.control_unit ({constraints.control_unit}) 与仿真控制单位 "
            f"({controller.input_unit}) 不一致"
        )
    if constraints.time_unit is not None and constraints.time_unit != controller.time_unit:
        raise ValueError(
            f"constraints.time_unit ({constraints.time_unit}) 与仿真时间单位 "
            f"({controller.time_unit}) 不一致"
        )


def evaluate_pid_constraints(
    simulation: PIDSimulationResult,
    constraints: PIDHardConstraints,
    *,
    evaluation_config: MetricEvaluationConfig | None = None,
) -> tuple[bool, tuple[ConstraintViolation, ...], tuple[str, ...]]:
    """独立核验单次 PID 仿真是否满足全部稳定性与硬约束条件。"""
    if not isinstance(simulation, PIDSimulationResult):
        raise ValueError("simulation 必须为 PIDSimulationResult 实例")
    if not isinstance(constraints, PIDHardConstraints):
        raise ValueError("constraints 必须为 PIDHardConstraints 实例")
    _validate_constraint_units_against_controller(constraints, simulation.controller)
    metrics = (
        simulation.recompute_metrics(config=evaluation_config)
        if simulation.status == "completed"
        else None
    )
    sat_fraction = _recompute_saturation_fraction(simulation)
    return _evaluate_constraints_with_metrics(simulation, metrics, sat_fraction, constraints)


def _check_same_conditions(
    baseline: PIDSimulationResult,
    candidate_id: str,
    candidate: PIDSimulationResult,
) -> None:
    """核验候选仿真与基线仿真使用完全相同的模型、验证来源、场景、初态与控制器结构约定。"""
    if candidate.status == "blocked":
        raise ValueError(f"候选 {candidate_id} 仿真状态为 'blocked'，不能参与同条件排序")
    if candidate.evidence_level != "control_simulation" or candidate.hardware_written:
        raise ValueError(f"候选 {candidate_id} 违反控制仿真证据级别或硬件只读不变量")

    b_ctrl = baseline.controller
    c_ctrl = candidate.controller
    same_structural_controller = (
        c_ctrl.form == b_ctrl.form
        and c_ctrl.sample_time == b_ctrl.sample_time
        and c_ctrl.time_unit == b_ctrl.time_unit
        and c_ctrl.input_unit == b_ctrl.input_unit
        and c_ctrl.output_unit == b_ctrl.output_unit
        and c_ctrl.direction == b_ctrl.direction
        and c_ctrl.integrator_method == b_ctrl.integrator_method
        and c_ctrl.derivative_source == b_ctrl.derivative_source
        and c_ctrl.derivative_filter_tau == b_ctrl.derivative_filter_tau
        and c_ctrl.limits == b_ctrl.limits
        and c_ctrl.anti_windup == b_ctrl.anti_windup
        and c_ctrl.back_calculation_gain == b_ctrl.back_calculation_gain
    )
    same_context = (
        candidate.model_validation_id == baseline.model_validation_id
        and candidate.identification_id == baseline.identification_id
        and candidate.model == baseline.model
        and candidate.model_status == baseline.model_status
        and candidate.model_kind == baseline.model_kind
        and candidate.model_ready_for_tuning == baseline.model_ready_for_tuning
        and candidate.scenario == baseline.scenario
        and candidate.initial_state_request == baseline.initial_state_request
        and candidate.evaluation_config == baseline.evaluation_config
        and candidate.effective_duration == baseline.effective_duration
        and candidate.step_index == baseline.step_index
        and candidate.effective_step_time == baseline.effective_step_time
    )
    if not (same_structural_controller and same_context):
        raise ValueError(
            f"候选 {candidate_id} 与基线未处于同条件（模型、场景、初态或控制器离散约定不一致），"
            "拒绝跨条件混排"
        )


def _resolve_single_objective_scale(
    *,
    prio: ObjectivePriority,
    explicit_scales: Mapping[ObjectiveMetric, float] | None,
    baseline_metrics: PIDMetrics | None,
    baseline_sat_fraction: float | None,
    fallback: float,
) -> float:
    """解析单个目标指标的确定性正归一化尺度。"""
    metric = prio.metric
    if explicit_scales is not None and metric in explicit_scales:
        scale_val = _validate_finite_float(explicit_scales[metric], f"scale[{metric}]")
        if scale_val <= 0.0:
            raise ValueError(f"显式目标尺度 scale[{metric}] 必须为正数：{scale_val}")
        return scale_val
    if prio.scale is not None:
        return prio.scale
    base_val = _extract_metric_value(metric, baseline_metrics, baseline_sat_fraction)
    if base_val is not None and base_val > 0.0:
        return base_val
    return fallback


def _resolve_objective_scales(
    *,
    baseline_sim: PIDSimulationResult,
    baseline_metrics: PIDMetrics | None,
    baseline_sat_fraction: float | None,
    constraints: PIDHardConstraints,
    objectives: PIDObjectiveConfig,
    explicit_scales: Mapping[ObjectiveMetric, float] | None,
) -> dict[ObjectiveMetric, float]:
    """解析加权和模式下各目标的确定性归一化尺度（仅依赖显式值、基线或场景常量，独立于候选池）。"""
    sp_diff = (
        baseline_sim.scenario.setpoint_target - baseline_sim.initial_state_request.initial_output
    )
    step_amp = max(abs(sp_diff), 1.0)
    eff_dur = baseline_sim.effective_duration or baseline_sim.scenario.duration
    u_lim_mag = max(
        abs(baseline_sim.controller.limits.u_max or 0.0),
        abs(baseline_sim.controller.limits.u_min or 0.0),
        1.0,
    )
    fallbacks: dict[ObjectiveMetric, float] = {
        "overshoot_percent": (
            constraints.max_overshoot_percent
            if constraints.max_overshoot_percent and constraints.max_overshoot_percent > 0.0
            else 100.0
        ),
        "overshoot_absolute": (
            constraints.max_overshoot_absolute
            if constraints.max_overshoot_absolute and constraints.max_overshoot_absolute > 0.0
            else step_amp
        ),
        "settling_time": constraints.max_settling_time or eff_dur,
        "abs_steady_state_error": (
            constraints.max_abs_steady_state_error
            if constraints.max_abs_steady_state_error
            and constraints.max_abs_steady_state_error > 0.0
            else step_amp
        ),
        "iae": constraints.max_iae or (step_amp * eff_dur),
        "peak_applied_control": constraints.max_peak_applied_control or u_lim_mag,
        "peak_command_control": constraints.max_peak_command_control or u_lim_mag,
        "saturation_fraction": (
            constraints.max_saturation_fraction
            if constraints.max_saturation_fraction and constraints.max_saturation_fraction > 0.0
            else 1.0
        ),
    }

    return {
        prio.metric: _resolve_single_objective_scale(
            prio=prio,
            explicit_scales=explicit_scales,
            baseline_metrics=baseline_metrics,
            baseline_sat_fraction=baseline_sat_fraction,
            fallback=fallbacks[prio.metric],
        )
        for prio in objectives.priorities
    }


def _compute_objective_score(
    objective_values: Mapping[ObjectiveMetric, float | None],
    objectives: PIDObjectiveConfig,
    resolved_scales: Mapping[ObjectiveMetric, float],
) -> float | None:
    """在 weighted_sum 模式下计算加权分值；lexicographic 模式或存在缺失指标时返回 None。"""
    if objectives.mode != "weighted_sum":
        return None
    total = 0.0
    for prio in objectives.priorities:
        val = objective_values[prio.metric]
        if val is None or not math.isfinite(val):
            return None
        total += prio.weight * (val / resolved_scales[prio.metric])
    return total if math.isfinite(total) else None


def _snap_to_baseline_tolerance(
    value: float | None,
    baseline_value: float | None,
    rel_tol: float,
) -> float | None:
    """将落入基线相对容差带内的数值锚定至基线值，保证排序与基线判定共享严格弱序。"""
    if value is None or baseline_value is None or rel_tol <= 0.0:
        return value
    tol = rel_tol * max(1.0, abs(baseline_value))
    if abs(value - baseline_value) <= tol:
        return baseline_value
    return value


def _effective_objective_tuple(
    *,
    objective_values: Mapping[ObjectiveMetric, float | None],
    objective_score: float | None,
    objectives: PIDObjectiveConfig,
    base_feasible: bool,
    base_obj_vals: Mapping[ObjectiveMetric, float | None] | None,
    base_score: float | None,
) -> tuple[tuple[int, float], ...]:
    """构造基线容差锚定后的有效目标比较向量，确保排序与 beats_baseline 完全一致。"""
    rel_tol = objectives.min_improvement_rel_tol if base_feasible else 0.0
    if objectives.mode == "weighted_sum":
        eff_score = _snap_to_baseline_tolerance(
            objective_score,
            base_score if base_feasible else None,
            rel_tol,
        )
        return ((1, 0.0),) if eff_score is None else ((0, eff_score),)

    terms: list[tuple[int, float]] = []
    for prio in objectives.priorities:
        raw_val = objective_values[prio.metric]
        ref_val = (
            base_obj_vals[prio.metric]
            if (base_feasible and base_obj_vals is not None)
            else None
        )
        eff_val = _snap_to_baseline_tolerance(raw_val, ref_val, rel_tol)
        terms.append((1, 0.0) if eff_val is None else (0, eff_val))
    return tuple(terms)


def _raw_objective_tuple(
    *,
    objective_values: Mapping[ObjectiveMetric, float | None],
    objective_score: float | None,
    objectives: PIDObjectiveConfig,
) -> tuple[tuple[int, float], ...]:
    """构造未锚定原始目标向量，用于全部优先级均与基线容差持平时的确定性破平。"""
    if objectives.mode == "weighted_sum":
        return ((1, 0.0),) if objective_score is None else ((0, objective_score),)
    return tuple(
        (1, 0.0) if objective_values[p.metric] is None else (0, float(objective_values[p.metric]))
        for p in objectives.priorities
    )


def _objective_sort_key(
    *,
    objective_values: Mapping[ObjectiveMetric, float | None],
    objective_score: float | None,
    objectives: PIDObjectiveConfig,
    controller: PIDControllerDefinition,
    is_baseline: bool,
    base_feasible: bool = False,
    base_obj_vals: Mapping[ObjectiveMetric, float | None] | None = None,
    base_score: float | None = None,
) -> tuple[object, ...]:
    """构造严格弱序且确定性破平的排序键（容差锚定主序，持平时基线优先再按原始值破平）。"""
    eff_key = _effective_objective_tuple(
        objective_values=objective_values,
        objective_score=objective_score,
        objectives=objectives,
        base_feasible=base_feasible,
        base_obj_vals=base_obj_vals,
        base_score=base_score,
    )
    raw_key = _raw_objective_tuple(
        objective_values=objective_values,
        objective_score=objective_score,
        objectives=objectives,
    )
    tie_breaker = (0 if is_baseline else 1, raw_key, controller.kp, controller.ki, controller.kd)
    return (eff_key, tie_breaker)


def _compare_candidate_against_baseline(
    *,
    cand_feasible: bool,
    cand_obj_vals: Mapping[ObjectiveMetric, float | None],
    cand_score: float | None,
    cand_reasons: tuple[str, ...],
    base_feasible: bool,
    base_obj_vals: Mapping[ObjectiveMetric, float | None],
    base_score: float | None,
    objectives: PIDObjectiveConfig,
) -> tuple[bool, str]:
    """按与排序完全一致的容差锚定比较口径判定候选是否优于基线并生成中文摘要。"""
    if not cand_feasible:
        joined = ", ".join(cand_reasons) if cand_reasons else "unknown"
        return (False, f"违反硬约束已淘汰：{joined}")
    if not base_feasible:
        return (True, "基线不满足硬约束，该候选满足全部硬约束（仅代表当前模型与场景仿真预测）。")

    rel_tol = objectives.min_improvement_rel_tol
    if objectives.mode == "weighted_sum":
        eff_cand = _snap_to_baseline_tolerance(cand_score, base_score, rel_tol)
        if eff_cand is None:
            return (False, "候选加权目标分值不可计算，无法证明优于基线。")
        if base_score is None:
            return (True, "候选获得有限加权目标分值而基线不可计算，优于基线。")
        if eff_cand < base_score:
            return (
                True,
                f"加权目标分值由基线 {base_score:.6g} 降至 {cand_score:.6g}，优于基线。",
            )
        if eff_cand > base_score:
            return (
                False,
                f"加权目标分值 {cand_score:.6g} 高于基线 {base_score:.6g}，未优于基线。",
            )
        return (False, "加权目标分值与基线在容差内持平，无显著改进证据。")

    for prio in objectives.priorities:
        metric = prio.metric
        c_val = cand_obj_vals[metric]
        b_val = base_obj_vals[metric]
        eff_c = _snap_to_baseline_tolerance(c_val, b_val, rel_tol)
        if eff_c is None and b_val is None:
            continue
        if eff_c is not None and b_val is None:
            return (True, f"在优先级目标 {metric} 上获得有效值 {c_val:.6g}，优于基线。")
        if eff_c is None and b_val is not None:
            return (False, f"在优先级目标 {metric} 上无有效值，劣于基线 {b_val:.6g}。")
        assert eff_c is not None and b_val is not None
        if eff_c < b_val:
            return (
                True,
                f"在优先级目标 {metric} 上由基线 {b_val:.6g} 降至 {c_val:.6g}，优于基线。",
            )
        if eff_c > b_val:
            return (
                False,
                f"在优先级目标 {metric} 上为 {c_val:.6g}，高于基线 {b_val:.6g}，未优于基线。",
            )

    return (False, "在全部声明目标上与基线处于容差内持平，无显著改进证据。")


def _compute_metric_deltas(
    cand_metrics: PIDMetrics | None,
    cand_sat_fraction: float | None,
    base_metrics: PIDMetrics | None,
    base_sat_fraction: float | None,
    *,
    is_baseline: bool,
) -> dict[str, float | None]:
    """计算相对基线的各指标差值（candidate - baseline，负值表示数值下降）。"""
    deltas: dict[str, float | None] = {}
    for metric in DELTA_METRIC_NAMES:
        c_val = _extract_metric_value(metric, cand_metrics, cand_sat_fraction)
        if is_baseline:
            deltas[metric] = 0.0 if c_val is not None else None
            continue
        b_val = _extract_metric_value(metric, base_metrics, base_sat_fraction)
        if c_val is None or b_val is None:
            deltas[metric] = None
        else:
            deltas[metric] = c_val - b_val
    return deltas


def _check_constraints_and_bounds_units(
    *,
    model: FirstOrderModel,
    constraints: PIDHardConstraints,
    bounds: PIDSearchBounds | None,
    reasons: list[str],
    diagnostics: list[str],
    remediations: list[str],
) -> None:
    """核验硬约束和搜索边界显式声明的物理单位与已验证模型一致。"""
    constraint_checks = (
        (
            constraints.output_unit,
            model.output_unit,
            "constraint_output_unit_mismatch",
            "硬约束输出单位",
            "对象输出单位",
        ),
        (
            constraints.control_unit,
            model.input_unit,
            "constraint_control_unit_mismatch",
            "硬约束控制量单位",
            "对象输入单位",
        ),
        (
            constraints.time_unit,
            model.time_unit,
            "constraint_time_unit_mismatch",
            "硬约束时间单位",
            "对象时间单位",
        ),
    )
    for actual, expected, code, actual_label, expected_label in constraint_checks:
        if actual is not None and actual != expected:
            _append_unique(reasons, code)
            diagnostics.append(
                f"{actual_label} ({actual}) 与{expected_label} ({expected}) 不一致。"
            )
            _append_unique(remediations, f"统一硬约束单位为 {expected} 后重新整定。")

    if bounds is None:
        return
    exp_kp_u = _canonical_kp_unit(model.input_unit, model.output_unit)
    exp_ki_u = _canonical_ki_unit(model.input_unit, model.output_unit, model.time_unit)
    exp_kd_u = _canonical_kd_unit(model.input_unit, model.output_unit, model.time_unit)
    bound_checks = (
        (bounds.kp_unit, exp_kp_u, "kp_unit"),
        (bounds.ki_unit, exp_ki_u, "ki_unit"),
        (bounds.kd_unit, exp_kd_u, "kd_unit"),
    )
    for actual, expected, field_name in bound_checks:
        if actual is not None and _normalize_unit_text(actual) != _normalize_unit_text(expected):
            _append_unique(reasons, "search_bounds_unit_mismatch")
            diagnostics.append(
                f"搜索边界 {field_name} ({actual}) 与模型推导增益单位 ({expected}) 不一致。"
            )
            _append_unique(remediations, f"将搜索边界 {field_name} 修正为 {expected}。")


def _rank_pid_candidates_internal(
    *,
    baseline_simulation: PIDSimulationResult,
    candidate_simulations: Sequence[tuple[str, PIDSimulationResult]],
    constraints: PIDHardConstraints,
    objectives: PIDObjectiveConfig,
    evaluation_config: MetricEvaluationConfig | None,
    resolved_scales: Mapping[ObjectiveMetric, float] | None,
    generation_stages: Mapping[str, CandidateGenerationStage] | None = None,
    evaluation_orders: Mapping[str, int] | None = None,
) -> PIDComparisonSummary:
    """独立复算基线与所有同条件候选的指标、硬约束、排序与推荐结论。"""
    if not isinstance(baseline_simulation, PIDSimulationResult):
        raise ValueError("baseline_simulation 必须为 PIDSimulationResult 实例")
    if baseline_simulation.status == "blocked":
        raise ValueError("baseline_simulation 状态为 'blocked'，无法进行同条件对照排名")
    if (
        baseline_simulation.evidence_level != "control_simulation"
        or baseline_simulation.hardware_written
    ):
        raise ValueError("baseline_simulation 违反控制仿真证据级别或硬件只读不变量")
    if (
        baseline_simulation.model is None
        or baseline_simulation.model_status != "validated"
        or baseline_simulation.model_kind != "first_order_io"
        or not baseline_simulation.model_ready_for_tuning
    ):
        raise ValueError("baseline_simulation 未绑定通过 T06 门禁的完整一阶验证模型")
    if not isinstance(constraints, PIDHardConstraints):
        raise ValueError("constraints 必须为 PIDHardConstraints 实例")
    if not isinstance(objectives, PIDObjectiveConfig):
        raise ValueError("objectives 必须为 PIDObjectiveConfig 实例")
    if not candidate_simulations:
        raise ValueError("candidate_simulations 不能为空")

    eval_cfg = (
        evaluation_config
        if evaluation_config is not None
        else baseline_simulation.evaluation_config
    )
    if not isinstance(eval_cfg, MetricEvaluationConfig):
        raise ValueError("evaluation_config 必须为 MetricEvaluationConfig 实例")

    _validate_constraint_units_against_controller(constraints, baseline_simulation.controller)

    base_metrics = (
        baseline_simulation.recompute_metrics(config=eval_cfg)
        if baseline_simulation.status == "completed"
        else None
    )
    base_sat = _recompute_saturation_fraction(baseline_simulation)
    base_feasible, base_violations, base_reasons = _evaluate_constraints_with_metrics(
        baseline_simulation, base_metrics, base_sat, constraints
    )
    scales = _resolve_objective_scales(
        baseline_sim=baseline_simulation,
        baseline_metrics=base_metrics,
        baseline_sat_fraction=base_sat,
        constraints=constraints,
        objectives=objectives,
        explicit_scales=resolved_scales,
    )
    base_obj_vals = {
        p.metric: _extract_metric_value(p.metric, base_metrics, base_sat)
        for p in objectives.priorities
    }
    base_score = _compute_objective_score(base_obj_vals, objectives, scales)
    base_deltas = _compute_metric_deltas(
        base_metrics, base_sat, base_metrics, base_sat, is_baseline=True
    )

    seen_ids: set[str] = set()
    raw_entries: list[dict[str, object]] = []
    for idx, pair in enumerate(candidate_simulations, start=1):
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("candidate_simulations 每项必须为 (candidate_id, PIDSimulationResult)")
        cid_raw, cand_sim = pair
        cid = _validate_non_empty_str(cid_raw, f"candidate_simulations[{idx - 1}][0]")
        if cid == "baseline" or cid in seen_ids:
            raise ValueError(f"候选标识重复或与基线冲突：{cid}")
        if not isinstance(cand_sim, PIDSimulationResult):
            raise ValueError(f"候选 {cid} 必须提供 PIDSimulationResult 实例")
        _check_same_conditions(baseline_simulation, cid, cand_sim)
        seen_ids.add(cid)

        cand_metrics = (
            cand_sim.recompute_metrics(config=eval_cfg)
            if cand_sim.status == "completed"
            else None
        )
        cand_sat = _recompute_saturation_fraction(cand_sim)
        feasible, violations, reasons = _evaluate_constraints_with_metrics(
            cand_sim, cand_metrics, cand_sat, constraints
        )
        obj_vals = {
            p.metric: _extract_metric_value(p.metric, cand_metrics, cand_sat)
            for p in objectives.priorities
        }
        score = _compute_objective_score(obj_vals, objectives, scales)
        beats, summary = _compare_candidate_against_baseline(
            cand_feasible=feasible,
            cand_obj_vals=obj_vals,
            cand_score=score,
            cand_reasons=reasons,
            base_feasible=base_feasible,
            base_obj_vals=base_obj_vals,
            base_score=base_score,
            objectives=objectives,
        )
        deltas = _compute_metric_deltas(
            cand_metrics, cand_sat, base_metrics, base_sat, is_baseline=False
        )
        raw_entries.append(
            {
                "candidate_id": cid,
                "generation_stage": (
                    generation_stages[cid]
                    if generation_stages is not None and cid in generation_stages
                    else "external"
                ),
                "evaluation_order": (
                    evaluation_orders[cid]
                    if evaluation_orders is not None and cid in evaluation_orders
                    else idx
                ),
                "simulation": cand_sim,
                "metrics": cand_metrics,
                "sat_fraction": cand_sat,
                "feasible": feasible,
                "violations": violations,
                "reasons": reasons,
                "obj_vals": obj_vals,
                "score": score,
                "beats_baseline": beats,
                "summary": summary,
                "deltas": deltas,
            }
        )

    feasible_entries = [e for e in raw_entries if bool(e["feasible"])]
    eliminated_entries = [e for e in raw_entries if not bool(e["feasible"])]

    feasible_entries.sort(
        key=lambda e: _objective_sort_key(
            objective_values=e["obj_vals"],  # type: ignore[arg-type]
            objective_score=e["score"],  # type: ignore[arg-type]
            objectives=objectives,
            controller=e["simulation"].controller,  # type: ignore[attr-defined]
            is_baseline=False,
            base_feasible=base_feasible,
            base_obj_vals=base_obj_vals,
            base_score=base_score,
        )
    )
    eliminated_entries.sort(
        key=lambda e: (
            len(e["violations"]),  # type: ignore[arg-type]
            int(e["evaluation_order"]),  # type: ignore[arg-type]
        )
    )

    cand_rank_map = {
        str(e["candidate_id"]): rank for rank, e in enumerate(feasible_entries, start=1)
    }

    combined_pool: list[tuple[tuple[object, ...], str]] = []
    if base_feasible:
        combined_pool.append(
            (
                _objective_sort_key(
                    objective_values=base_obj_vals,
                    objective_score=base_score,
                    objectives=objectives,
                    controller=baseline_simulation.controller,
                    is_baseline=True,
                    base_feasible=True,
                    base_obj_vals=base_obj_vals,
                    base_score=base_score,
                ),
                "baseline",
            )
        )
    for entry in feasible_entries:
        combined_pool.append(
            (
                _objective_sort_key(
                    objective_values=entry["obj_vals"],  # type: ignore[arg-type]
                    objective_score=entry["score"],  # type: ignore[arg-type]
                    objectives=objectives,
                    controller=entry["simulation"].controller,  # type: ignore[attr-defined]
                    is_baseline=False,
                    base_feasible=base_feasible,
                    base_obj_vals=base_obj_vals,
                    base_score=base_score,
                ),
                str(entry["candidate_id"]),
            )
        )
    combined_pool.sort(key=lambda item: item[0])
    combined_rank_map = {cid: rank for rank, (_, cid) in enumerate(combined_pool, start=1)}

    base_summary = (
        "基线参考方案（满足全部硬约束）。"
        if base_feasible
        else f"基线参考方案（违反硬约束：{', '.join(base_reasons)}）。"
    )
    baseline_eval = PIDCandidateEvaluation(
        candidate_id="baseline",
        is_baseline=True,
        generation_stage="baseline",
        evaluation_order=0,
        controller=baseline_simulation.controller,
        simulation=baseline_simulation,
        metrics=base_metrics,
        saturation_fraction=base_sat,
        feasible=base_feasible,
        constraint_violations=base_violations,
        elimination_reasons=base_reasons,
        objective_values=base_obj_vals,
        objective_score=base_score,
        rank=None,
        rank_with_baseline=combined_rank_map.get("baseline"),
        beats_baseline=False,
        improvement_summary=base_summary,
        metric_deltas_vs_baseline=base_deltas,
    )

    ordered_evals: list[PIDCandidateEvaluation] = []
    for entry in feasible_entries + eliminated_entries:
        cid = str(entry["candidate_id"])
        sim = entry["simulation"]
        assert isinstance(sim, PIDSimulationResult)
        ordered_evals.append(
            PIDCandidateEvaluation(
                candidate_id=cid,
                is_baseline=False,
                generation_stage=entry["generation_stage"],  # type: ignore[arg-type]
                evaluation_order=int(entry["evaluation_order"]),  # type: ignore[arg-type]
                controller=sim.controller,
                simulation=sim,
                metrics=entry["metrics"],  # type: ignore[arg-type]
                saturation_fraction=entry["sat_fraction"],  # type: ignore[arg-type]
                feasible=bool(entry["feasible"]),
                constraint_violations=entry["violations"],  # type: ignore[arg-type]
                elimination_reasons=entry["reasons"],  # type: ignore[arg-type]
                objective_values=entry["obj_vals"],  # type: ignore[arg-type]
                objective_score=entry["score"],  # type: ignore[arg-type]
                rank=cand_rank_map.get(cid),
                rank_with_baseline=combined_rank_map.get(cid),
                beats_baseline=bool(entry["beats_baseline"]),
                improvement_summary=str(entry["summary"]),
                metric_deltas_vs_baseline=entry["deltas"],  # type: ignore[arg-type]
            )
        )

    best_feasible_id = feasible_entries[0]["candidate_id"] if feasible_entries else None
    assert best_feasible_id is None or isinstance(best_feasible_id, str)
    if not feasible_entries:
        rec_status: RecommendationStatus = "no_feasible_candidate"
        rec_id: str | None = None
        no_rec_reason: str | None = (
            "全部搜索候选均未通过稳定性或硬约束筛选，无可行解；不强行推荐参数。"
        )
    elif ordered_evals[0].beats_baseline:
        rec_status = "recommended"
        rec_id = ordered_evals[0].candidate_id
        no_rec_reason = None
    else:
        rec_status = "no_improvement"
        rec_id = None
        top_cand = ordered_evals[0]
        no_rec_reason = (
            f"共找到 {len(feasible_entries)} 组可行候选，但在当前目标优先级下均未显著优于基线"
            f"（最优候选 {top_cand.candidate_id}：{top_cand.improvement_summary}），"
            "建议保留基线方案，不强行推荐。"
        )

    return PIDComparisonSummary(
        evaluation_config=eval_cfg,
        hard_constraints=constraints,
        objective_config=objectives,
        resolved_objective_scales=scales,
        recommendation_status=rec_status,
        recommended_candidate_id=rec_id,
        best_feasible_candidate_id=best_feasible_id,
        no_recommendation_reason=no_rec_reason,
        baseline=baseline_eval,
        candidates=tuple(ordered_evals),
        feasible_candidate_count=len(feasible_entries),
        eliminated_candidate_count=len(eliminated_entries),
    )


def rank_pid_candidates(
    *,
    baseline_simulation: PIDSimulationResult,
    candidate_simulations: Sequence[tuple[str, PIDSimulationResult]],
    constraints: PIDHardConstraints,
    objectives: PIDObjectiveConfig,
    evaluation_config: MetricEvaluationConfig | None = None,
    resolved_scales: Mapping[ObjectiveMetric, float] | None = None,
) -> PIDComparisonSummary:
    """公开离线复算入口：同条件核验、指标重算、硬约束淘汰与目标优先级排名。"""
    return _rank_pid_candidates_internal(
        baseline_simulation=baseline_simulation,
        candidate_simulations=candidate_simulations,
        constraints=constraints,
        objectives=objectives,
        evaluation_config=evaluation_config,
        resolved_scales=resolved_scales,
    )


def _is_distinct_param(
    candidate: tuple[float, float, float],
    existing: Sequence[tuple[float, float, float]],
) -> bool:
    """按相对容差判断 (kp, ki, kd) 与已有集合中每组参数均不重复。"""
    for ref in existing:
        same_all = all(
            math.isclose(c_val, r_val, rel_tol=DISTINCT_PARAM_REL_TOL, abs_tol=1e-15)
            for c_val, r_val in zip(candidate, ref, strict=True)
        )
        if same_all:
            return False
    return True


def _propose_imc_anchors(
    model: FirstOrderModel,
    ts: float,
    bounds: PIDSearchBounds,
) -> list[tuple[float, float, float]]:
    """基于一阶对象内模控制（IMC-PI）解析律生成截断到搜索边界内的保守/均衡锚点。"""
    abs_k = abs(model.gain)
    tau = model.time_constant
    if abs_k <= 0.0 or tau <= 0.0:
        return []
    kd_mid = bounds.kd_bounds[0]
    anchors: list[tuple[float, float, float]] = []
    for lambda_val in (max(0.75 * tau, 4.0 * ts), max(0.30 * tau, 2.0 * ts)):
        kp_raw = tau / (abs_k * lambda_val)
        ki_raw = 1.0 / (abs_k * lambda_val)
        anchors.append(bounds.clip(kp_raw, ki_raw, kd_mid))
    return anchors


def _sample_latin_hypercube(
    bounds: PIDSearchBounds,
    count: int,
    rng: np.random.Generator,
) -> list[tuple[float, float, float]]:
    """在搜索边界内按拉丁超立方分层抽样生成 count 组均匀覆盖参数。"""
    if count <= 0:
        return []
    axes = (bounds.kp_bounds, bounds.ki_bounds, bounds.kd_bounds)
    columns: list[np.ndarray] = []
    for lo, hi in axes:
        if hi == lo:
            columns.append(np.full(count, lo, dtype=np.float64))
            continue
        strata = (np.arange(count, dtype=np.float64) + rng.random(count)) / float(count)
        rng.shuffle(strata)
        columns.append(lo + strata * (hi - lo))
    return [
        bounds.clip(float(columns[0][i]), float(columns[1][i]), float(columns[2][i]))
        for i in range(count)
    ]


def _sample_uniform_point(
    bounds: PIDSearchBounds,
    rng: np.random.Generator,
) -> tuple[float, float, float]:
    """在搜索边界内独立均匀采样单组参数。"""
    axes = (bounds.kp_bounds, bounds.ki_bounds, bounds.kd_bounds)
    vals = [
        lo if hi == lo else float(lo + rng.random() * (hi - lo))
        for lo, hi in axes
    ]
    return bounds.clip(vals[0], vals[1], vals[2])


def _sample_local_perturbation(
    center: tuple[float, float, float],
    bounds: PIDSearchBounds,
    radius_fraction: float,
    rng: np.random.Generator,
) -> tuple[float, float, float]:
    """在优良中心附近按边界宽度比例生成有界局部扰动候选。"""
    widths = bounds.widths()
    vals: list[float] = []
    for c_val, width in zip(center, widths, strict=True):
        if width == 0.0:
            vals.append(c_val)
        else:
            step = float(rng.normal(0.0, radius_fraction * width))
            vals.append(c_val + step)
    return bounds.clip(vals[0], vals[1], vals[2])


def _build_candidate_controller(
    baseline: PIDControllerDefinition,
    kp: float,
    ki: float,
    kd: float,
) -> PIDControllerDefinition:
    """沿用基线控制器的全部结构约定与单位，仅替换 (kp, ki, kd)。"""
    return PIDControllerDefinition(
        kp=kp,
        ki=ki,
        kd=kd,
        sample_time=baseline.sample_time,
        time_unit=baseline.time_unit,
        input_unit=baseline.input_unit,
        output_unit=baseline.output_unit,
        direction=baseline.direction,
        form=baseline.form,
        integrator_method=baseline.integrator_method,
        derivative_source=baseline.derivative_source,
        derivative_filter_tau=baseline.derivative_filter_tau,
        limits=baseline.limits,
        anti_windup=baseline.anti_windup,
        back_calculation_gain=baseline.back_calculation_gain,
        kp_unit=baseline.kp_unit,
        ki_unit=baseline.ki_unit,
        kd_unit=baseline.kd_unit,
    )


def _select_refinement_centers(
    evaluated: Sequence[tuple[tuple[float, float, float], PIDSimulationResult]],
    *,
    constraints: PIDHardConstraints,
    objectives: PIDObjectiveConfig,
    scales: Mapping[ObjectiveMetric, float],
) -> list[tuple[float, float, float]]:
    """从第一阶段评估结果中选出至多 2 组最优（或违约最轻）中心点用于局部细化。"""
    scored: list[tuple[tuple[object, ...], tuple[float, float, float]]] = []
    for params, sim in evaluated:
        sat_frac = _recompute_saturation_fraction(sim)
        feasible, violations, _ = _evaluate_constraints_with_metrics(
            sim, sim.metrics, sat_frac, constraints
        )
        obj_vals = {
            p.metric: _extract_metric_value(p.metric, sim.metrics, sat_frac)
            for p in objectives.priorities
        }
        score = _compute_objective_score(obj_vals, objectives, scales)
        obj_key = _objective_sort_key(
            objective_values=obj_vals,
            objective_score=score,
            objectives=objectives,
            controller=sim.controller,
            is_baseline=False,
        )
        tier = 0 if feasible else (1 if sim.status == "completed" else 2)
        scored.append(((tier, len(violations), obj_key), params))
    scored.sort(key=lambda item: item[0])
    return [params for _, params in scored[:2]]


def _draw_distinct_point(
    *,
    existing: Sequence[tuple[float, float, float]],
    bounds: PIDSearchBounds,
    rng: np.random.Generator,
    proposal_fn: object,
    max_attempts: int = 64,
) -> tuple[float, float, float] | None:
    """在有界重试次数内获取不与已有参数集合重复的候选点。"""
    for _ in range(max_attempts):
        cand = proposal_fn()  # type: ignore[operator]
        if _is_distinct_param(cand, existing):
            return cand
    for _ in range(max_attempts):
        fallback = _sample_uniform_point(bounds, rng)
        if _is_distinct_param(fallback, existing):
            return fallback
    # 极端窄区间回退到边界端点，确保仍能产生不同候选
    lo_pt = (bounds.kp_bounds[0], bounds.ki_bounds[0], bounds.kd_bounds[0])
    hi_pt = (bounds.kp_bounds[1], bounds.ki_bounds[1], bounds.kd_bounds[1])
    for corner in (lo_pt, hi_pt):
        if _is_distinct_param(corner, existing):
            return corner
    return None


def _make_blocked_tuning_result(
    *,
    run_id: str,
    experiment_name: str,
    prov: _ModelProvenance,
    baseline_controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    evaluation_config: MetricEvaluationConfig,
    search_bounds: PIDSearchBounds,
    hard_constraints: PIDHardConstraints,
    objective_config: PIDObjectiveConfig,
    search_config: PIDSearchConfig,
    reasons: Sequence[str],
    diagnostics: Sequence[str],
    remediations: Sequence[str],
) -> PIDTuningResult:
    """构造被 T06 门禁、单位或方向核验阻断的结构化整定结果。"""
    return PIDTuningResult(
        tuning_id=f"tune-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=PID_TUNING_METHOD,
        algorithm_version=PID_TUNING_ALGORITHM_VERSION,
        evidence_level="control_simulation",
        hardware_written=False,
        model_validation_id=prov.model_validation_id,
        identification_id=prov.identification_id,
        fit_run_id=prov.fit_run_id,
        validation_run_id=prov.validation_run_id,
        model_status=prov.model_status,
        model_kind=prov.model_kind,
        model_ready_for_tuning=prov.model_ready_for_tuning,
        model=prov.model,
        baseline_controller=baseline_controller,
        scenario=scenario,
        initial_state_request=initial_state,
        evaluation_config=evaluation_config,
        search_bounds=search_bounds,
        hard_constraints=hard_constraints,
        objective_config=objective_config,
        resolved_objective_scales={},
        search_config=search_config,
        baseline_within_bounds=search_bounds.contains(
            baseline_controller.kp, baseline_controller.ki, baseline_controller.kd
        ),
        same_conditions_verified=False,
        status="blocked",
        recommendation_status="blocked",
        recommended_candidate_id=None,
        best_feasible_candidate_id=None,
        no_recommendation_reason=(
            f"整定前置门禁未通过（{', '.join(reasons)}），未执行候选搜索，不推荐参数。"
        ),
        evaluated_candidate_count=0,
        distinct_candidate_count=0,
        feasible_candidate_count=0,
        eliminated_candidate_count=0,
        baseline=None,
        candidates=(),
        rejection_reasons=tuple(reasons),
        quality_flags=merge_quality_flags(prov.quality_flags, ("invalid",)),
        assumptions=(
            "PID 候选整定仅在通过 T06 独立留出验证的完整一阶输入输出模型上执行。",
            "本结果仅代表离线控制仿真预演，不执行硬件写入，也不替代真实台架闭环验证。",
        ),
        diagnostics=tuple(diagnostics),
        limitations=(
            "未满足 T06 验证门禁、单位一致性或负反馈方向前提，未产生任何候选。",
        ),
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
    )


def _validate_tuning_inputs(
    *,
    baseline_controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    search_bounds: PIDSearchBounds,
    hard_constraints: PIDHardConstraints,
    objectives: PIDObjectiveConfig,
    search_config: PIDSearchConfig,
    eval_cfg: MetricEvaluationConfig,
    model: FirstOrderModel | None,
) -> None:
    """校验全部配置参数类型及抗积分饱和策略与搜索空间兼容性。"""
    if not isinstance(baseline_controller, PIDControllerDefinition):
        raise ValueError("baseline_controller 必须为 PIDControllerDefinition 实例")
    if not isinstance(scenario, PIDScenario):
        raise ValueError("scenario 必须为 PIDScenario 实例")
    if not isinstance(initial_state, PIDInitialState):
        raise ValueError("initial_state 必须为 PIDInitialState 实例")
    if not isinstance(search_bounds, PIDSearchBounds):
        raise ValueError("search_bounds 必须为 PIDSearchBounds 实例")
    if not isinstance(hard_constraints, PIDHardConstraints):
        raise ValueError("hard_constraints 必须为 PIDHardConstraints 实例")
    if not isinstance(objectives, PIDObjectiveConfig):
        raise ValueError("objectives 必须为 PIDObjectiveConfig 实例")
    if not isinstance(search_config, PIDSearchConfig):
        raise ValueError("search_config 必须为 PIDSearchConfig 实例")
    if not isinstance(eval_cfg, MetricEvaluationConfig):
        raise ValueError("evaluation 必须为 MetricEvaluationConfig 实例")
    if model is not None and not isinstance(model, FirstOrderModel):
        raise ValueError("model 必须为 FirstOrderModel 或 None")

    has_u_sat = (
        baseline_controller.limits.u_min is not None
        or baseline_controller.limits.u_max is not None
    )
    if (
        baseline_controller.anti_windup == "integrator_clamp"
        and has_u_sat
        and search_bounds.ki_bounds[1] > 0.0
        and (
            baseline_controller.limits.integrator_min is None
            or baseline_controller.limits.integrator_max is None
        )
    ):
        raise ValueError(
            "搜索边界允许 ki > 0 且存在控制量饱和时，anti_windup='integrator_clamp' "
            "必须同时设置 limits.integrator_min 与 limits.integrator_max"
        )


def _run_random_bounded_loop(
    *,
    budget: int,
    search_bounds: PIDSearchBounds,
    rng: np.random.Generator,
    seen_params: list[tuple[float, float, float]],
    eval_fn: object,
) -> None:
    """按均匀随机策略在有界搜索空间内采样并评估不重复候选。"""
    for _ in range(budget):
        pt = _draw_distinct_point(
            existing=seen_params,
            bounds=search_bounds,
            rng=rng,
            proposal_fn=lambda: _sample_uniform_point(search_bounds, rng),
        )
        if pt is None:
            break
        eval_fn(pt, "random_bounded")  # type: ignore[operator]


def _search_and_evaluate_candidates(
    *,
    run_id: str,
    experiment_name: str,
    prov: _ModelProvenance,
    plant_model: FirstOrderModel,
    baseline_controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    eval_cfg: MetricEvaluationConfig,
    timestamps: np.ndarray,
    step_index: int,
    effective_duration: float,
    grid_diags: Sequence[str],
    search_bounds: PIDSearchBounds,
    constraints: PIDHardConstraints,
    obj_cfg: PIDObjectiveConfig,
    resolved_scales: Mapping[ObjectiveMetric, float],
    search_config: PIDSearchConfig,
) -> list[tuple[str, CandidateGenerationStage, int, PIDSimulationResult]]:
    """按声明的搜索策略与种子在有界空间内自动生成不重复候选并执行同条件仿真。"""
    rng = np.random.default_rng(search_config.seed)
    base_params = (baseline_controller.kp, baseline_controller.ki, baseline_controller.kd)
    seen_params: list[tuple[float, float, float]] = [base_params]
    records: list[tuple[str, CandidateGenerationStage, int, PIDSimulationResult]] = []
    evaluated_pairs: list[tuple[tuple[float, float, float], PIDSimulationResult]] = []

    def _eval_one(params: tuple[float, float, float], stage: CandidateGenerationStage) -> None:
        """在固定模型与场景下仿真单组候选参数并登记记录。"""
        order = len(records) + 1
        cid = f"cand-{order:03d}"
        cand_ctrl = _build_candidate_controller(baseline_controller, *params)
        sim = _execute_validated_pid_simulation(
            run_id=run_id,
            experiment_name=experiment_name,
            prov=prov,
            plant_model=plant_model,
            controller=cand_ctrl,
            scenario=scenario,
            initial_state=initial_state,
            eval_cfg=eval_cfg,
            timestamps=timestamps,
            step_index=step_index,
            effective_duration=effective_duration,
            base_diagnostics=grid_diags,
        )
        seen_params.append(params)
        records.append((cid, stage, order, sim))
        evaluated_pairs.append((params, sim))

    if search_config.strategy == "random_bounded":
        _run_random_bounded_loop(
            budget=search_config.budget,
            search_bounds=search_bounds,
            rng=rng,
            seen_params=seen_params,
            eval_fn=_eval_one,
        )
        return records

    n_explore = (
        search_config.budget
        if search_config.budget <= 4
        else max(2, int(round(search_config.budget * 0.7)))
    )
    max_anchors = min(2, max(0, n_explore - 2))
    anchors = _propose_imc_anchors(plant_model, baseline_controller.sample_time, search_bounds)
    anchors_used = 0
    for anchor in anchors[:max_anchors]:
        if _is_distinct_param(anchor, seen_params):
            _eval_one(anchor, "imc_anchor")
            anchors_used += 1

    lhs_points = _sample_latin_hypercube(search_bounds, n_explore - anchors_used, rng)
    for raw_pt in lhs_points:
        chosen = (
            raw_pt
            if _is_distinct_param(raw_pt, seen_params)
            else _draw_distinct_point(
                existing=seen_params,
                bounds=search_bounds,
                rng=rng,
                proposal_fn=lambda: _sample_uniform_point(search_bounds, rng),
            )
        )
        if chosen is not None:
            _eval_one(chosen, "lhs_explore")

    refine_count = search_config.budget - len(records)
    if refine_count <= 0 or not evaluated_pairs:
        return records

    centers = _select_refinement_centers(
        evaluated_pairs,
        constraints=constraints,
        objectives=obj_cfg,
        scales=resolved_scales,
    )
    for r_idx in range(refine_count):
        center = centers[r_idx % len(centers)]
        radius = 0.15 if r_idx < max(1, refine_count // 2) else 0.06
        pt = _draw_distinct_point(
            existing=seen_params,
            bounds=search_bounds,
            rng=rng,
            proposal_fn=lambda c=center, rad=radius: _sample_local_perturbation(
                c, search_bounds, rad, rng
            ),
        )
        if pt is None:
            break
        _eval_one(pt, "local_refine")
    return records


def tune_pid_candidates(
    *,
    run_id: str,
    experiment_name: str,
    model_validation: ModelGateInput,
    baseline_controller: PIDControllerDefinition,
    scenario: PIDScenario,
    initial_state: PIDInitialState,
    search_bounds: PIDSearchBounds,
    hard_constraints: PIDHardConstraints | None = None,
    objectives: PIDObjectiveConfig | None = None,
    search_config: PIDSearchConfig | None = None,
    evaluation: MetricEvaluationConfig | None = None,
    model: FirstOrderModel | None = None,
) -> PIDTuningResult:
    """在通过 T06 门禁的已验证模型上执行有界、可复现自动 PID 候选搜索与同条件对照。"""
    constraints = hard_constraints if hard_constraints is not None else PIDHardConstraints()
    obj_cfg = objectives if objectives is not None else PIDObjectiveConfig()
    s_cfg = search_config if search_config is not None else PIDSearchConfig()
    eval_cfg = evaluation if evaluation is not None else MetricEvaluationConfig()

    _validate_tuning_inputs(
        baseline_controller=baseline_controller,
        scenario=scenario,
        initial_state=initial_state,
        search_bounds=search_bounds,
        hard_constraints=constraints,
        objectives=obj_cfg,
        search_config=s_cfg,
        eval_cfg=eval_cfg,
        model=model,
    )

    prov = _extract_provenance(model_validation)
    plant_model, reasons, diagnostics, remediations = _check_t06_validation_gate(
        model_validation, model
    )
    if plant_model is not None:
        _check_units_and_direction(
            plant_model,
            baseline_controller,
            scenario,
            initial_state,
            reasons,
            diagnostics,
            remediations,
        )
        _check_constraints_and_bounds_units(
            model=plant_model,
            constraints=constraints,
            bounds=search_bounds,
            reasons=reasons,
            diagnostics=diagnostics,
            remediations=remediations,
        )

    if reasons or plant_model is None:
        return _make_blocked_tuning_result(
            run_id=run_id,
            experiment_name=experiment_name,
            prov=prov,
            baseline_controller=baseline_controller,
            scenario=scenario,
            initial_state=initial_state,
            evaluation_config=eval_cfg,
            search_bounds=search_bounds,
            hard_constraints=constraints,
            objective_config=obj_cfg,
            search_config=s_cfg,
            reasons=reasons,
            diagnostics=diagnostics,
            remediations=remediations,
        )

    timestamps, step_index, effective_duration, grid_diags = _resolve_time_grid(
        scenario, baseline_controller
    )
    diagnostics.extend(grid_diags)
    total_samples = (s_cfg.budget + 1) * int(timestamps.size)
    if total_samples > MAX_TOTAL_TUNING_SAMPLES:
        raise ValueError(
            f"本次整定总仿真点数 {total_samples} 超过预算上限 {MAX_TOTAL_TUNING_SAMPLES}，"
            "请缩小 budget、缩短 duration 或增大 sample_time"
        )

    baseline_sim = _execute_validated_pid_simulation(
        run_id=run_id,
        experiment_name=experiment_name,
        prov=prov,
        plant_model=plant_model,
        controller=baseline_controller,
        scenario=scenario,
        initial_state=initial_state,
        eval_cfg=eval_cfg,
        timestamps=timestamps,
        step_index=step_index,
        effective_duration=effective_duration,
        base_diagnostics=grid_diags,
    )

    baseline_within_bounds = search_bounds.contains(
        baseline_controller.kp, baseline_controller.ki, baseline_controller.kd
    )
    if not baseline_within_bounds:
        diagnostics.append("基线参数位于当前搜索边界之外；基线仍按同条件纳入对照基准。")

    resolved_scales = _resolve_objective_scales(
        baseline_sim=baseline_sim,
        baseline_metrics=baseline_sim.metrics,
        baseline_sat_fraction=_recompute_saturation_fraction(baseline_sim),
        constraints=constraints,
        objectives=obj_cfg,
        explicit_scales=None,
    )

    candidate_records = _search_and_evaluate_candidates(
        run_id=run_id,
        experiment_name=experiment_name,
        prov=prov,
        plant_model=plant_model,
        baseline_controller=baseline_controller,
        scenario=scenario,
        initial_state=initial_state,
        eval_cfg=eval_cfg,
        timestamps=timestamps,
        step_index=step_index,
        effective_duration=effective_duration,
        grid_diags=grid_diags,
        search_bounds=search_bounds,
        constraints=constraints,
        obj_cfg=obj_cfg,
        resolved_scales=resolved_scales,
        search_config=s_cfg,
    )

    distinct_count = len(candidate_records)
    if distinct_count < s_cfg.min_distinct_candidates:
        raise ValueError(
            f"在当前极窄搜索边界内仅生成 {distinct_count} 组不重复候选，"
            f"少于要求的最小不同候选数 {s_cfg.min_distinct_candidates}"
        )
    if distinct_count < s_cfg.budget:
        diagnostics.append(
            f"搜索边界极窄，已生成 {distinct_count}/{s_cfg.budget} 组不重复候选后停止采样。"
        )

    sim_pairs = tuple((cid, sim) for cid, _, _, sim in candidate_records)
    stages_map = {cid: stage for cid, stage, _, _ in candidate_records}
    orders_map = {cid: order for cid, _, order, _ in candidate_records}

    summary = _rank_pid_candidates_internal(
        baseline_simulation=baseline_sim,
        candidate_simulations=sim_pairs,
        constraints=constraints,
        objectives=obj_cfg,
        evaluation_config=eval_cfg,
        resolved_scales=resolved_scales,
        generation_stages=stages_map,
        evaluation_orders=orders_map,
    )

    if summary.recommendation_status == "no_feasible_candidate":
        diagnostics.append(
            f"已评估 {distinct_count} 组有界候选，可行解为 0；全部候选均因不稳定或违反硬约束淘汰。"
        )
        _append_unique(
            remediations,
            "请核查硬约束阈值是否过严、仿真时长是否足以入带、或扩大搜索边界后重新搜索。",
        )
    elif summary.recommendation_status == "no_improvement":
        diagnostics.append(
            f"已评估 {distinct_count} 组候选（{summary.feasible_candidate_count} 组可行），"
            "但在声明目标优先级下未找到优于基线的方案，维持基线不变。"
        )
        _append_unique(
            remediations,
            "当前基线在声明目标下已具优势；如需进一步探索，可调整搜索边界、增加预算或复核目标优先级。",
        )
    else:
        assert summary.recommended_candidate_id is not None
        diagnostics.append(
            f"已评估 {distinct_count} 组候选（{summary.feasible_candidate_count} 组可行），"
            f"推荐候选 {summary.recommended_candidate_id}（仅代表当前模型与场景仿真预测）。"
        )

    assumptions = (
        f"基线与全部 {distinct_count} 组候选均在已验证一阶模型"
        f"（K={plant_model.gain:.6g} {plant_model.gain_unit}，"
        f"tau={plant_model.time_constant:.6g} {plant_model.time_constant_unit}）"
        "与同一场景、初态、采样周期及离散并联 PID 约定下同条件仿真。",
        f"搜索采用策略 '{s_cfg.strategy}'（预算={s_cfg.budget}，种子={s_cfg.seed}，"
        f"算法版本={PID_TUNING_ALGORITHM_VERSION}），结果完全确定性可复现。",
        "所有参数排名与推荐仅属 control_simulation 证据级别，不替代实机闭环测试。",
    )
    limitations = (
        "仿真预测依赖所固定一阶线性模型在有效工况内的准确性，未包含未建模延迟、量化或外部扰动。",
        "严禁将候选参数自动写入 MCU；实机试参须人工审阅并在双层安全限幅保护下进行。",
    )

    return PIDTuningResult(
        tuning_id=f"tune-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        experiment_name=experiment_name,
        method=PID_TUNING_METHOD,
        algorithm_version=PID_TUNING_ALGORITHM_VERSION,
        evidence_level="control_simulation",
        hardware_written=False,
        model_validation_id=prov.model_validation_id,
        identification_id=prov.identification_id,
        fit_run_id=prov.fit_run_id,
        validation_run_id=prov.validation_run_id,
        model_status=prov.model_status,
        model_kind=prov.model_kind,
        model_ready_for_tuning=prov.model_ready_for_tuning,
        model=plant_model,
        baseline_controller=baseline_controller,
        scenario=scenario,
        initial_state_request=initial_state,
        evaluation_config=eval_cfg,
        search_bounds=search_bounds,
        hard_constraints=constraints,
        objective_config=obj_cfg,
        resolved_objective_scales=summary.resolved_objective_scales,
        search_config=s_cfg,
        baseline_within_bounds=baseline_within_bounds,
        same_conditions_verified=True,
        status="completed",
        recommendation_status=summary.recommendation_status,
        recommended_candidate_id=summary.recommended_candidate_id,
        best_feasible_candidate_id=summary.best_feasible_candidate_id,
        no_recommendation_reason=summary.no_recommendation_reason,
        evaluated_candidate_count=distinct_count,
        distinct_candidate_count=distinct_count,
        feasible_candidate_count=summary.feasible_candidate_count,
        eliminated_candidate_count=summary.eliminated_candidate_count,
        baseline=summary.baseline,
        candidates=summary.candidates,
        rejection_reasons=(),
        quality_flags=prov.quality_flags,
        assumptions=assumptions,
        diagnostics=tuple(diagnostics),
        limitations=limitations,
        remediation_suggestions=tuple(remediations),
        created_at=_utc_now_iso(),
    )
