"""辨识与 PID 整定报告的数据模型、证据分级声明、补测需求与可复算清单（v0.1 T22）。"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from emberlab.data import Session
from emberlab.window import freeze_value, thaw_value

REPORT_SCHEMA_VERSION = 1
REPORT_ALGORITHM_VERSION = "0.1.0"

SIMULATION_NOT_MEASUREMENT_NOTICE = (
    "模拟数据、内置教学录制样本与控制闭环仿真预测均不等同于真实 MCU 硬件实测表现；"
    "所有 PID 候选推荐仅代表指定模型与仿真场景下的预测结果，禁止未经人工确认直接应用到 MCU。"
)

ReportKind = Literal["damping_analysis", "first_order_pid_comparison"]
ReportEvidenceOrigin = Literal[
    "real_hardware_measurement",
    "simulated_recording",
    "recorded_unverified_hardware",
]
SeriesEvidenceLayer = Literal[
    "measured",
    "fitted",
    "holdout_prediction",
    "control_simulation",
]
ReportStatus = Literal["complete", "partial", "blocked", "failed"]
RetestPriority = Literal["required", "recommended"]
ReportVerificationVerdict = Literal[
    "verified",
    "mismatch",
    "replay_failed",
    "incomplete_evidence",
]

VALID_EVIDENCE_ORIGINS = frozenset(
    {"real_hardware_measurement", "simulated_recording", "recorded_unverified_hardware"}
)


def build_layer_descriptions(
    origin: ReportEvidenceOrigin,
    layers: Sequence[str],
) -> dict[str, str]:
    """为报告包含的每个证据层生成不产生歧义的中文含义说明（构建与复核共用单一真源）。"""
    measured_desc = (
        "真实 MCU 硬件实测观测序列（附真机证据引用）。"
        if origin == "real_hardware_measurement"
        else (
            "内置教学/模拟录制观测序列（用于算法与离线重放核验，不等同于真实硬件实测）。"
            if origin == "simulated_recording"
            else "录制数据观测序列（尚未附真机采集证明，不得标为已真机实测）。"
        )
    )
    catalog: dict[str, str] = {
        "measured": measured_desc,
        "fitted": "基于拟合区间参数估计得到的模型拟合输出与拟合残差（仅反映拟合段）。",
        "holdout_prediction": "在未参与拟合的独立留出区间上的前向预测输出与验证残差。",
        "control_simulation": (
            "基于已验证模型与离散并联 PID 约定的闭环控制仿真预测（非实测，不写硬件）。"
        ),
    }
    return {str(layer): catalog[str(layer)] for layer in layers if str(layer) in catalog}


def build_damping_unverified_evidence(
    *,
    hardware_measured: bool,
    has_physical_damping: bool,
    holdout_status: str | None,
    has_replay_ref: bool,
) -> tuple[str, ...]:
    """生成阻尼报告的规范未验证证据条目（构建与离线复核共用单一真源）。"""
    items: list[str] = []
    if not hardware_measured:
        items.append(
            "缺少真实机械教学台与真实 MCU 传感器的实机自由衰减采样记录"
            "（模拟或未核验录制不等于实测）。"
        )
    if not has_physical_damping:
        items.append(
            "尚未提供已校准质量/转动惯量与运动坐标约束，"
            "有量纲物理阻尼系数与刚度未验证且已拒绝推算。"
        )
    if holdout_status is None:
        items.append("当前阻尼估计尚未经独立自由衰减复现记录留出验证（status='unvalidated'）。")
    elif holdout_status != "validated":
        items.append(f"自由衰减独立留出验证未通过（status='{holdout_status}'）。")
    if not has_replay_ref:
        items.append(
            "当前报告对象尚未关联 T21 持久化运行离线重放记录（可经 emberlab report verify 补齐）。"
        )
    return tuple(items)


def build_first_order_unverified_evidence(
    *,
    hardware_measured: bool,
    holdout_status: str | None,
    holdout_ready: bool,
    holdout_block_reasons: str,
    has_pid_tuning: bool,
    has_pid_baseline: bool,
    has_replay_ref: bool,
) -> tuple[str, ...]:
    """生成一阶模型 PID 报告的规范未验证证据条目（构建与离线复核共用单一真源）。"""
    items: list[str] = []
    if not hardware_measured:
        items.append(
            "缺少真实 MCU 与普通传感器对象实测输入输出记录（内置仿真/教学录制不等于实测）。"
        )
    if holdout_status is None:
        items.append("模型尚未经独立留出数据验证，禁止进入 PID 参数整定。")
    elif not holdout_ready:
        items.append(
            f"模型未通过独立留出整定门禁（status='{holdout_status}'，"
            f"reasons={holdout_block_reasons}）。"
        )
    if has_pid_tuning:
        items.append(
            "PID 基线与候选响应均为指定一阶模型与场景下的控制仿真预测，"
            "尚未在真实 MCU 闭环台架验证（hardware_written=False）。"
        )
    elif has_pid_baseline:
        items.append("仅完成 PID 基线闭环仿真，尚未运行自动候选搜索且未在真实硬件闭环验证。")
    if not has_replay_ref:
        items.append(
            "当前报告对象尚未关联 T21 持久化运行离线重放记录（可经 emberlab report verify 补齐）。"
        )
    return tuple(items)


def build_damping_retest_requirements(
    *,
    hardware_measured: bool,
    identifiable: bool,
    rejection_reasons: Sequence[str],
    has_physical_damping: bool,
    physical_rejection_reasons: Sequence[str],
    sensitivity_status: str | None,
    sensitivity_summary: str,
    holdout_status: str | None,
    holdout_rejection_reasons: Sequence[str],
) -> tuple[RetestRequirement, ...]:
    """生成阻尼报告的规范补测需求元组（构建与离线复核共用单一真源）。"""
    items: list[RetestRequirement] = []
    if not hardware_measured:
        items.append(
            RetestRequirement(
                code="damping_real_hardware_measurement",
                priority="required",
                category="真机实测证据",
                reason="当前阻尼报告并非基于带真机证明的真实硬件实测记录。",
                suggested_action=(
                    "在真实机械教学台上通过 EmberProbe 采集自由衰减原始记录并附真机采集证明。"
                ),
            )
        )
    if not identifiable:
        reasons = ", ".join(rejection_reasons) or "unidentifiable"
        items.append(
            RetestRequirement(
                code="damping_unidentifiable",
                priority="required",
                category="自由衰减可辨识性",
                reason=f"当前记录不可辨识（{reasons}），无法给出可靠阻尼比与频率估计。",
                suggested_action=(
                    "确保开环无外部激励、消除断点与单位缺失，补采至少 2–3 个清晰欠阻尼衰减周期。"
                ),
            )
        )
    if not has_physical_damping:
        reasons = ", ".join(physical_rejection_reasons) or "missing_physical_constraints"
        items.append(
            RetestRequirement(
                code="damping_physical_constraints",
                priority="required",
                category="物理约束标定",
                reason=f"缺少已校准物理约束（{reasons}），仅支持无量纲阻尼比与频率。",
                suggested_action=(
                    "独立称重/标定等效质量或转动惯量及运动坐标标定依据后重新计算有量纲阻尼系数。"
                ),
            )
        )
    if sensitivity_status in ("sensitive", "insufficient"):
        items.append(
            RetestRequirement(
                code="damping_interval_sensitivity",
                priority="recommended" if sensitivity_status == "sensitive" else "required",
                category="区间敏感性",
                reason=sensitivity_summary,
                suggested_action=(
                    "按不同初始释放幅值与更长衰减区间分组复测，核查是否存在库仑摩擦或非线性阻尼。"
                ),
            )
        )
    if holdout_status is None:
        items.append(
            RetestRequirement(
                code="damping_independent_holdout",
                priority="required",
                category="独立复现验证",
                reason="仅有单次拟合记录，拟合误差低不能单独证明阻尼参数可复现。",
                suggested_action=(
                    "采集另一次独立自由衰减释放记录并调用 validate_model 核验预测误差。"
                ),
            )
        )
    elif holdout_status != "validated":
        reasons = ", ".join(holdout_rejection_reasons) or holdout_status
        items.append(
            RetestRequirement(
                code="damping_holdout_failed",
                priority="required",
                category="独立复现验证",
                reason=f"独立复现验证未通过（{reasons}）。",
                suggested_action="核查释放工况、传感器零漂与非线性阻尼并重新采集独立验证记录。",
            )
        )
    return tuple(items)


def build_first_order_retest_requirements(
    *,
    hardware_measured: bool,
    identifiable: bool,
    rejection_reasons: Sequence[str],
    holdout_status: str | None,
    holdout_ready: bool,
    holdout_block_reasons: Sequence[str],
    holdout_remediations: Sequence[str],
    tuning_rec_status: str | None,
    tuning_no_rec_reason: str | None,
    tuning_remediations: Sequence[str],
) -> tuple[RetestRequirement, ...]:
    """生成一阶模型 PID 报告的规范补测需求元组（构建与离线复核共用单一真源）。"""
    items: list[RetestRequirement] = []
    if not hardware_measured:
        items.append(
            RetestRequirement(
                code="plant_real_hardware_measurement",
                priority="required",
                category="真机实测证据",
                reason="当前一阶辨识与留出验证输入未附带真机硬件实测证明。",
                suggested_action="使用真实受控教学对象采集开环阶跃拟合段与独立留出验证段实测记录。",
            )
        )
    if not identifiable:
        reasons = ", ".join(rejection_reasons) or "unidentifiable"
        items.append(
            RetestRequirement(
                code="first_order_unidentifiable",
                priority="required",
                category="系统辨识",
                reason=f"一阶对象模型不可辨识（{reasons}），已阻断留出验证与 PID 整定。",
                suggested_action="补测带明确实际输入激励、已确认单位且无断点的开环阶跃或多阶跃响应。",
            )
        )
    if holdout_status is None:
        items.append(
            RetestRequirement(
                code="missing_holdout_validation",
                priority="required",
                category="独立留出验证",
                reason="缺少独立留出验证结果，拟合误差低不能单独作为模型通过依据。",
                suggested_action="采集另一独立运行的激励响应记录并完成预登记阈值留出验证。",
            )
        )
    elif not holdout_ready:
        reasons = ", ".join(holdout_block_reasons) or holdout_status
        suggestion = (
            "；".join(holdout_remediations)
            or "排查模型失配、区间重叠或数据质量问题后重新采集独立验证集。"
        )
        items.append(
            RetestRequirement(
                code="holdout_validation_blocked",
                priority="required",
                category="独立留出验证",
                reason=f"留出验证未放行整定（{reasons}）。",
                suggested_action=suggestion,
            )
        )
    if tuning_rec_status in ("blocked", "no_feasible_candidate", "no_improvement"):
        suggestion = (
            "；".join(tuning_remediations)
            or "检查硬约束、搜索范围与基线定义，或补测更宽工况的实测数据后重新整定。"
        )
        prio: RetestPriority = (
            "required" if tuning_rec_status != "no_improvement" else "recommended"
        )
        items.append(
            RetestRequirement(
                code=f"pid_tuning_{tuning_rec_status}",
                priority=prio,
                category="PID 整定与对照",
                reason=tuning_no_rec_reason or f"整定状态：{tuning_rec_status}。",
                suggested_action=suggestion,
            )
        )
    return tuple(items)


def build_replay_retest_requirements(
    *,
    parent_run_id: str,
    materials_complete: bool,
    missing_paths: Sequence[str],
    materials_intact: bool,
    tampered_count: int,
    integrity_manifest_present: bool,
    within_tolerance: bool | None,
    verdict: str,
) -> tuple[RetestRequirement, ...]:
    """根据 T21 重放摘要状态生成规范补测/修复需求元组（构建与复核共用单一真源）。"""
    items: list[RetestRequirement] = []
    if not materials_complete or missing_paths:
        paths = ", ".join(missing_paths) or "持久材料"
        items.append(
            RetestRequirement(
                code="replay_missing_materials",
                priority="required",
                category="离线重放材料",
                reason=f"父运行 {parent_run_id} 缺少重放材料（{paths}），无法完成完整复现。",
                suggested_action="补充持久化输入与配置快照或重新采集并固化完整运行记录后再复核。",
            )
        )
    if not materials_intact or tampered_count > 0:
        items.append(
            RetestRequirement(
                code="replay_integrity_failed",
                priority="required",
                category="完整性防篡改",
                reason=f"父运行 {parent_run_id} 完整性校验失败，已阻断重放。",
                suggested_action="排查磁盘记录篡改来源，使用未篡改原始运行重新执行离线重放。",
            )
        )
    if not integrity_manifest_present:
        items.append(
            RetestRequirement(
                code="replay_legacy_missing_integrity_manifest",
                priority="recommended",
                category="完整性清单",
                reason=(
                    "父运行缺少 integrity.json，旧记录无法验证 results.json 与 "
                    "metadata.json 防篡改。"
                ),
                suggested_action="使用当前版本重新固化运行记录以生成完整 integrity.json 校验链。",
            )
        )
    if within_tolerance is False or verdict in ("tolerance_exceeded", "execution_diverged"):
        items.append(
            RetestRequirement(
                code="replay_divergence",
                priority="required",
                category="离线重放一致性",
                reason=f"重放结论为 {verdict}，指标或输出超出预登记容差。",
                suggested_action=(
                    "核对 diff 中的依赖版本、随机种子与输入差异，修复非确定性后重新重放。"
                ),
            )
        )
    return tuple(items)

_SIM_MARKER_RE = re.compile(
    r"(?:^|[/\\:@._-])(?:sim|simulation|synthetic|fixture|samples|mock|fake|rehearsal|demo)"
    r"(?:$|[/\\:@._-])|^memory://",
    re.IGNORECASE,
)


_RUN_INPUT_PATH_RE = re.compile(
    r".*[/\\]runs[/\\]([A-Za-z0-9._-]+)[/\\]input[/\\]([^/\\]+)$"
)

_TRANSIENT_ID_KEYS = frozenset(
    {
        "run_id",
        "fit_run_id",
        "validation_run_id",
        "estimation_run_id",
        "pid_tuning_run_id",
        "estimation_id",
        "identification_id",
        "validation_id",
        "model_validation_id",
        "io_validation_id",
        "fit_io_validation_id",
        "validation_io_id",
        "window_snapshot_id",
        "fit_window_snapshot_id",
        "validation_window_snapshot_id",
        "tuning_id",
        "simulation_id",
    }
)


def _canonical_id_token(raw_id: str, id_table: dict[str, str]) -> str:
    """按首次出现顺序为运行期随机标识分配保等价关系的确定性令牌。"""
    existing = id_table.get(raw_id)
    if existing is not None:
        return existing
    token = f"<id-{len(id_table) + 1}>"
    id_table[raw_id] = token
    return token


def _normalize_transient_scalar(
    key: str,
    value: object,
    *,
    id_table: dict[str, str],
    scope_tag: str = "",
) -> object:
    """将运行期随机 UUID、墙钟时间戳和含 run_id 的临时副本路径归一化为保等价确定性标记。"""
    if key == "created_at" and value is not None:
        return "<deterministic>"
    if key == "simulation_id" and isinstance(value, str):
        return f"<sim:{scope_tag}>" if scope_tag else _canonical_id_token(value, id_table)
    if key in _TRANSIENT_ID_KEYS and isinstance(value, str) and value:
        return _canonical_id_token(value, id_table)
    if key in ("source_ref", "fit_source_ref", "validation_source_ref") and isinstance(value, str):
        matched = _RUN_INPUT_PATH_RE.match(value)
        if matched is not None:
            run_tok = _canonical_id_token(matched.group(1), id_table)
            return f"run-input://{run_tok}/{matched.group(2)}"
    return value


def _canonicalize_obj(
    obj: object,
    *,
    id_table: dict[str, str],
    scope_tag: str = "",
) -> object:
    """递归归一化报告字典中的运行期瞬态字段，保留跨块 ID 等价关系与全部数值/曲线/排序。"""
    if isinstance(obj, list):
        return [_canonicalize_obj(item, id_table=id_table, scope_tag=scope_tag) for item in obj]
    if not isinstance(obj, Mapping):
        return obj
    cand_tag = str(obj["candidate_id"]) if isinstance(obj.get("candidate_id"), str) else scope_tag
    result: dict[str, object] = {}
    for key, val in obj.items():
        if isinstance(val, (Mapping, list)):
            result[str(key)] = _canonicalize_obj(val, id_table=id_table, scope_tag=cand_tag)
        else:
            result[str(key)] = _normalize_transient_scalar(
                str(key), val, id_table=id_table, scope_tag=cand_tag
            )
    return result


def canonicalize_report_dict(payload: Mapping[str, object]) -> dict[str, object]:
    """将报告字典转为不含随机 UUID 与墙钟时间戳且保同链路等价关系的确定性重放字典。"""
    id_table: dict[str, str] = {}
    normalized = _canonicalize_obj(payload, id_table=id_table)
    assert isinstance(normalized, dict)
    kind = str(normalized.get("report_kind") or "report")
    exp = str(normalized.get("experiment_name") or "default")
    normalized["report_id"] = f"rpt-{kind}-{exp}"
    return normalized


def utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def clean_finite_float(value: object) -> float | None:
    """将有限数值规整为 float，非有限或空值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def append_unique_str(items: list[str], value: str) -> None:
    """按插入顺序追加不重复的非空字符串。"""
    text = value.strip()
    if text and text not in items:
        items.append(text)


def _has_simulation_marker(text: str | None) -> bool:
    """判断标识字符串是否包含仿真、内置样例或测试夹具特征。"""
    if not text:
        return False
    return _SIM_MARKER_RE.search(text.strip()) is not None


def _session_is_simulated(session: Session) -> bool:
    """判断单个观测会话是否属于仿真源、内置样例或测试夹具。"""
    if session.source_kind == "simulation":
        return True
    markers = (session.source_id, session.firmware, session.session_id)
    return any(_has_simulation_marker(item) for item in markers)


def infer_evidence_origin(
    sessions: Sequence[Session],
    source_refs: Sequence[str | None] = (),
    dataset_ids: Sequence[str | None] = (),
) -> ReportEvidenceOrigin:
    """从会话、数据源引用和数据集标识自动推断证据来源，永不自动升格为真机实测。"""
    if any(_session_is_simulated(item) for item in sessions):
        return "simulated_recording"
    if any(_has_simulation_marker(ref) for ref in source_refs):
        return "simulated_recording"
    if any(_has_simulation_marker(ds_id) for ds_id in dataset_ids):
        return "simulated_recording"
    return "recorded_unverified_hardware"


def resolve_evidence_origin(
    requested: ReportEvidenceOrigin | None,
    sessions: Sequence[Session],
    source_refs: Sequence[str | None] = (),
    dataset_ids: Sequence[str | None] = (),
    *,
    hardware_evidence_ref: str | None = None,
) -> tuple[ReportEvidenceOrigin, bool]:
    """核验并确定最终证据来源与 hardware_measured 标志，严禁模拟数据伪装为真实实测。"""
    if requested is not None and requested not in VALID_EVIDENCE_ORIGINS:
        raise ValueError(f"不支持的 evidence_origin：{requested!r}")

    inferred = infer_evidence_origin(sessions, source_refs, dataset_ids)
    if requested is None:
        return (inferred, False)

    if requested == "real_hardware_measurement":
        if inferred == "simulated_recording":
            raise ValueError(
                "检测到仿真源、内置样例或测试夹具特征，禁止将模拟数据伪装为真实硬件实测"
                "（evidence_origin='real_hardware_measurement'）。"
            )
        ref = hardware_evidence_ref.strip() if isinstance(hardware_evidence_ref, str) else ""
        if not ref:
            raise ValueError(
                "声明 evidence_origin='real_hardware_measurement' 时必须提供可追溯的真机采集"
                "证据引用 hardware_evidence_ref。"
            )
        return ("real_hardware_measurement", True)

    if requested == "recorded_unverified_hardware" and inferred == "simulated_recording":
        raise ValueError(
            "检测到仿真源、内置样例或测试夹具特征，不得弱化标记为未核验录制数据；"
            "请保留默认推断或显式使用 evidence_origin='simulated_recording'。"
        )
    return (requested, False)


@dataclass(frozen=True)
class EvidenceDeclaration:
    """报告顶层证据来源与真机声明，明确区分模拟、未核验录制、拟合、预测与仿真。"""

    evidence_origin: ReportEvidenceOrigin
    hardware_measured: bool
    hardware_written: bool
    hardware_evidence_ref: str | None
    evidence_layers_present: tuple[SeriesEvidenceLayer, ...]
    layer_descriptions: Mapping[str, str]
    simulation_not_equal_measurement_notice: str = SIMULATION_NOT_MEASUREMENT_NOTICE
    unverified_evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """冻结嵌套映射与序列，并拦截非法硬件写入声明。"""
        if self.hardware_written:
            raise ValueError(
                "v0.1 报告生成与离线重放严禁向硬件写入（hardware_written 须为 False）。"
            )
        object.__setattr__(self, "evidence_layers_present", tuple(self.evidence_layers_present))
        object.__setattr__(
            self,
            "layer_descriptions",
            freeze_value(dict(self.layer_descriptions)),
        )
        object.__setattr__(self, "unverified_evidence", tuple(self.unverified_evidence))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的证据声明字典。"""
        return {
            "evidence_origin": self.evidence_origin,
            "hardware_measured": self.hardware_measured,
            "hardware_written": self.hardware_written,
            "hardware_evidence_ref": self.hardware_evidence_ref,
            "evidence_layers_present": list(self.evidence_layers_present),
            "layer_descriptions": thaw_value(self.layer_descriptions),
            "simulation_not_equal_measurement_notice": self.simulation_not_equal_measurement_notice,
            "unverified_evidence": list(self.unverified_evidence),
        }


@dataclass(frozen=True)
class RetestRequirement:
    """证据不足、验证失败或缺少物理约束时的结构化补测需求项。"""

    code: str
    priority: RetestPriority
    category: str
    reason: str
    suggested_action: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的补测需求字典。"""
        return {
            "code": self.code,
            "priority": self.priority,
            "category": self.category,
            "reason": self.reason,
            "suggested_action": self.suggested_action,
        }


@dataclass(frozen=True)
class ReportFigureRecord:
    """报告导出的单张静态图元数据与内容哈希。"""

    figure_id: str
    filename: str
    rel_path: str
    title: str
    description: str
    evidence_layers: tuple[SeriesEvidenceLayer, ...]
    sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        """规整证据层序列为不可变元组。"""
        object.__setattr__(self, "evidence_layers", tuple(self.evidence_layers))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的静态图元数据字典。"""
        return {
            "figure_id": self.figure_id,
            "filename": self.filename,
            "rel_path": self.rel_path,
            "title": self.title,
            "description": self.description,
            "evidence_layers": list(self.evidence_layers),
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class ReproducibilityManifest:
    """报告对应的可复算清单，保留算法版本、输入、配置、代码与依赖快照信息。"""

    schema_version: int
    report_kind: ReportKind
    report_algorithm_version: str
    algorithm_versions: Mapping[str, str]
    run_ids: Mapping[str, str | None]
    input_refs: tuple[Mapping[str, object], ...]
    config_snapshot: Mapping[str, object]
    code_snapshot: Mapping[str, object] | None
    dependency_snapshot: Mapping[str, object] | None
    hardware_written: bool
    recompute_steps: tuple[str, ...]

    def __post_init__(self) -> None:
        """深度冻结清单内所有嵌套字典与元组。"""
        object.__setattr__(self, "algorithm_versions", freeze_value(dict(self.algorithm_versions)))
        object.__setattr__(self, "run_ids", freeze_value(dict(self.run_ids)))
        object.__setattr__(
            self,
            "input_refs",
            tuple(freeze_value(dict(item)) for item in self.input_refs),
        )
        object.__setattr__(self, "config_snapshot", freeze_value(dict(self.config_snapshot)))
        object.__setattr__(
            self,
            "code_snapshot",
            freeze_value(dict(self.code_snapshot)) if self.code_snapshot is not None else None,
        )
        object.__setattr__(
            self,
            "dependency_snapshot",
            (
                freeze_value(dict(self.dependency_snapshot))
                if self.dependency_snapshot is not None
                else None
            ),
        )
        object.__setattr__(self, "recompute_steps", tuple(self.recompute_steps))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的可复算清单字典。"""
        return {
            "schema_version": self.schema_version,
            "report_kind": self.report_kind,
            "report_algorithm_version": self.report_algorithm_version,
            "algorithm_versions": thaw_value(self.algorithm_versions),
            "run_ids": thaw_value(self.run_ids),
            "input_refs": [thaw_value(item) for item in self.input_refs],
            "config_snapshot": thaw_value(self.config_snapshot),
            "code_snapshot": (
                thaw_value(self.code_snapshot) if self.code_snapshot is not None else None
            ),
            "dependency_snapshot": (
                thaw_value(self.dependency_snapshot)
                if self.dependency_snapshot is not None
                else None
            ),
            "hardware_written": self.hardware_written,
            "recompute_steps": list(self.recompute_steps),
        }


@dataclass(frozen=True)
class ReplayReferenceSummary:
    """引用 T21 run_store 与 replay 公开接口产出的父子运行及差异报告摘要。"""

    parent_run_id: str
    replay_run_id: str | None
    verdict: str
    parent_status: str
    replay_status: str | None
    code_executed: bool
    within_tolerance: bool | None
    materials_complete: bool
    materials_intact: bool
    integrity_manifest_present: bool
    integrity_verified: bool
    hardware_access_allowed: bool
    blocked_hardware_attempts: int
    numeric_comparison_count: int
    value_difference_count: int
    input_diff: Mapping[str, object] | None
    config_diff: Mapping[str, object] | None
    version_diff: Mapping[str, object] | None
    figure_diff: Mapping[str, object] | None
    missing_items: tuple[Mapping[str, object], ...] = ()
    tampered_items: tuple[Mapping[str, object], ...] = ()
    value_differences: tuple[Mapping[str, object], ...] = ()
    warnings: tuple[str, ...] = ()
    summary: str = ""

    def __post_init__(self) -> None:
        """冻结全部差异字典与条目序列。"""
        for attr in ("input_diff", "config_diff", "version_diff", "figure_diff"):
            val = getattr(self, attr)
            object.__setattr__(self, attr, freeze_value(dict(val)) if val is not None else None)
        for attr in ("missing_items", "tampered_items", "value_differences"):
            items = getattr(self, attr)
            object.__setattr__(self, attr, tuple(freeze_value(dict(i)) for i in items))
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的重放对照引用字典。"""
        return {
            "parent_run_id": self.parent_run_id,
            "replay_run_id": self.replay_run_id,
            "verdict": self.verdict,
            "parent_status": self.parent_status,
            "replay_status": self.replay_status,
            "code_executed": self.code_executed,
            "within_tolerance": self.within_tolerance,
            "materials_complete": self.materials_complete,
            "materials_intact": self.materials_intact,
            "integrity_manifest_present": self.integrity_manifest_present,
            "integrity_verified": self.integrity_verified,
            "hardware_access_allowed": self.hardware_access_allowed,
            "blocked_hardware_attempts": self.blocked_hardware_attempts,
            "numeric_comparison_count": self.numeric_comparison_count,
            "value_difference_count": self.value_difference_count,
            "input_diff": thaw_value(self.input_diff) if self.input_diff is not None else None,
            "config_diff": thaw_value(self.config_diff) if self.config_diff is not None else None,
            "version_diff": (
                thaw_value(self.version_diff) if self.version_diff is not None else None
            ),
            "figure_diff": thaw_value(self.figure_diff) if self.figure_diff is not None else None,
            "missing_items": [thaw_value(i) for i in self.missing_items],
            "tampered_items": [thaw_value(i) for i in self.tampered_items],
            "value_differences": [thaw_value(i) for i in self.value_differences],
            "warnings": list(self.warnings),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class CandidateTableRow:
    """PID 基线与候选参数的统一对照表行，保留单位、排序、约束违反与淘汰原因。"""

    candidate_id: str
    is_baseline: bool
    generation_stage: str
    evaluation_order: int
    kp: float
    kp_unit: str
    ki: float
    ki_unit: str
    kd: float
    kd_unit: str
    simulation_status: str
    stability_status: str
    feasible: bool
    rank: int | None
    rank_with_baseline: int | None
    beats_baseline: bool
    overshoot_percent: float | None
    overshoot_absolute: float | None
    settled: bool
    settling_time: float | None
    settling_status_reason: str | None
    steady_state_error: float | None
    abs_steady_state_error: float | None
    iae: float | None
    peak_applied_control: float | None
    peak_command_control: float | None
    saturation_fraction: float | None
    objective_score: float | None
    objective_values: Mapping[str, float | None]
    metric_deltas_vs_baseline: Mapping[str, float | None]
    constraint_violations: tuple[Mapping[str, object], ...]
    elimination_reasons: tuple[str, ...]
    improvement_summary: str

    def __post_init__(self) -> None:
        """冻结映射与违约序列。"""
        object.__setattr__(self, "objective_values", freeze_value(dict(self.objective_values)))
        object.__setattr__(
            self,
            "metric_deltas_vs_baseline",
            freeze_value(dict(self.metric_deltas_vs_baseline)),
        )
        object.__setattr__(
            self,
            "constraint_violations",
            tuple(freeze_value(dict(item)) for item in self.constraint_violations),
        )
        object.__setattr__(self, "elimination_reasons", tuple(self.elimination_reasons))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的候选表行字典。"""
        return {
            "candidate_id": self.candidate_id,
            "is_baseline": self.is_baseline,
            "generation_stage": self.generation_stage,
            "evaluation_order": self.evaluation_order,
            "kp": self.kp,
            "kp_unit": self.kp_unit,
            "ki": self.ki,
            "ki_unit": self.ki_unit,
            "kd": self.kd,
            "kd_unit": self.kd_unit,
            "simulation_status": self.simulation_status,
            "stability_status": self.stability_status,
            "feasible": self.feasible,
            "rank": self.rank,
            "rank_with_baseline": self.rank_with_baseline,
            "beats_baseline": self.beats_baseline,
            "overshoot_percent": self.overshoot_percent,
            "overshoot_absolute": self.overshoot_absolute,
            "settled": self.settled,
            "settling_time": self.settling_time,
            "settling_status_reason": self.settling_status_reason,
            "steady_state_error": self.steady_state_error,
            "abs_steady_state_error": self.abs_steady_state_error,
            "iae": self.iae,
            "peak_applied_control": self.peak_applied_control,
            "peak_command_control": self.peak_command_control,
            "saturation_fraction": self.saturation_fraction,
            "objective_score": self.objective_score,
            "objective_values": thaw_value(self.objective_values),
            "metric_deltas_vs_baseline": thaw_value(self.metric_deltas_vs_baseline),
            "constraint_violations": [thaw_value(item) for item in self.constraint_violations],
            "elimination_reasons": list(self.elimination_reasons),
            "improvement_summary": self.improvement_summary,
        }


@dataclass(frozen=True)
class DampingReport:
    """独立自由衰减阻尼分析报告（A6 / A7 / A11），严禁直接进入 PID 整定。"""

    schema_version: int
    report_kind: Literal["damping_analysis"]
    report_id: str
    title: str
    created_at: str
    status: ReportStatus
    experiment_name: str
    ready_for_tuning: bool
    evidence: EvidenceDeclaration
    input_summary: Mapping[str, object]
    quality_summary: Mapping[str, object]
    assumptions: tuple[str, ...]
    estimation: Mapping[str, object]
    holdout_validation: Mapping[str, object] | None
    failure_reasons: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    retest_requirements: tuple[RetestRequirement, ...]
    reproducibility: ReproducibilityManifest
    replay_reference: ReplayReferenceSummary | None
    figures: tuple[ReportFigureRecord, ...] = ()
    summary: str = ""

    def __post_init__(self) -> None:
        """强制冻结嵌套结构并确保自由衰减报告 ready_for_tuning 恒为 False。"""
        if self.ready_for_tuning:
            raise ValueError("自由衰减阻尼分析报告不能作为完整受控对象模型进入 PID 整定。")
        object.__setattr__(self, "input_summary", freeze_value(dict(self.input_summary)))
        object.__setattr__(self, "quality_summary", freeze_value(dict(self.quality_summary)))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "estimation", freeze_value(dict(self.estimation)))
        object.__setattr__(
            self,
            "holdout_validation",
            (
                freeze_value(dict(self.holdout_validation))
                if self.holdout_validation is not None
                else None
            ),
        )
        object.__setattr__(self, "failure_reasons", tuple(self.failure_reasons))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "retest_requirements", tuple(self.retest_requirements))
        object.__setattr__(self, "figures", tuple(self.figures))

    def to_dict(self) -> dict[str, object]:
        """转换为严格 JSON 兼容的完整阻尼分析报告字典。"""
        return {
            "schema_version": self.schema_version,
            "report_kind": self.report_kind,
            "report_id": self.report_id,
            "title": self.title,
            "created_at": self.created_at,
            "status": self.status,
            "experiment_name": self.experiment_name,
            "ready_for_tuning": self.ready_for_tuning,
            "evidence": self.evidence.to_dict(),
            "input_summary": thaw_value(self.input_summary),
            "quality_summary": thaw_value(self.quality_summary),
            "assumptions": list(self.assumptions),
            "estimation": thaw_value(self.estimation),
            "holdout_validation": (
                thaw_value(self.holdout_validation)
                if self.holdout_validation is not None
                else None
            ),
            "failure_reasons": list(self.failure_reasons),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "retest_requirements": [item.to_dict() for item in self.retest_requirements],
            "reproducibility": self.reproducibility.to_dict(),
            "replay_reference": (
                self.replay_reference.to_dict() if self.replay_reference is not None else None
            ),
            "figures": [fig.to_dict() for fig in self.figures],
            "summary": self.summary,
        }

    def to_replayable_dict(self) -> dict[str, object]:
        """转换为适合持久化固化与 T21 确定性离线重放比对的报告字典。"""
        return canonicalize_report_dict(self.to_dict())


@dataclass(frozen=True)
class FirstOrderPIDReport:
    """独立一阶模型辨识、留出验证与 PID 参数整定对照报告（A6 / A7 / A12 / A13）。"""

    schema_version: int
    report_kind: Literal["first_order_pid_comparison"]
    report_id: str
    title: str
    created_at: str
    status: ReportStatus
    experiment_name: str
    model_ready_for_tuning: bool
    recommendation_status: str
    recommended_candidate_id: str | None
    best_feasible_candidate_id: str | None
    no_recommendation_reason: str | None
    evidence: EvidenceDeclaration
    input_summary: Mapping[str, object]
    quality_summary: Mapping[str, object]
    assumptions: tuple[str, ...]
    identification: Mapping[str, object]
    holdout_validation: Mapping[str, object] | None
    pid_baseline: Mapping[str, object] | None
    pid_tuning: Mapping[str, object] | None
    candidate_table: tuple[CandidateTableRow, ...]
    failure_reasons: tuple[str, ...]
    diagnostics: tuple[str, ...]
    limitations: tuple[str, ...]
    retest_requirements: tuple[RetestRequirement, ...]
    reproducibility: ReproducibilityManifest
    replay_reference: ReplayReferenceSummary | None
    figures: tuple[ReportFigureRecord, ...] = ()
    summary: str = ""

    def __post_init__(self) -> None:
        """深度冻结全部嵌套载荷，确保报告实例不可原地篡改。"""
        object.__setattr__(self, "input_summary", freeze_value(dict(self.input_summary)))
        object.__setattr__(self, "quality_summary", freeze_value(dict(self.quality_summary)))
        object.__setattr__(self, "assumptions", tuple(self.assumptions))
        object.__setattr__(self, "identification", freeze_value(dict(self.identification)))
        object.__setattr__(
            self,
            "holdout_validation",
            (
                freeze_value(dict(self.holdout_validation))
                if self.holdout_validation is not None
                else None
            ),
        )
        object.__setattr__(
            self,
            "pid_baseline",
            freeze_value(dict(self.pid_baseline)) if self.pid_baseline is not None else None,
        )
        object.__setattr__(
            self,
            "pid_tuning",
            freeze_value(dict(self.pid_tuning)) if self.pid_tuning is not None else None,
        )
        object.__setattr__(self, "candidate_table", tuple(self.candidate_table))
        object.__setattr__(self, "failure_reasons", tuple(self.failure_reasons))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "retest_requirements", tuple(self.retest_requirements))
        object.__setattr__(self, "figures", tuple(self.figures))

    def to_dict(self) -> dict[str, object]:
        """转换为严格 JSON 兼容的完整一阶模型 PID 对照报告字典。"""
        return {
            "schema_version": self.schema_version,
            "report_kind": self.report_kind,
            "report_id": self.report_id,
            "title": self.title,
            "created_at": self.created_at,
            "status": self.status,
            "experiment_name": self.experiment_name,
            "model_ready_for_tuning": self.model_ready_for_tuning,
            "recommendation_status": self.recommendation_status,
            "recommended_candidate_id": self.recommended_candidate_id,
            "best_feasible_candidate_id": self.best_feasible_candidate_id,
            "no_recommendation_reason": self.no_recommendation_reason,
            "evidence": self.evidence.to_dict(),
            "input_summary": thaw_value(self.input_summary),
            "quality_summary": thaw_value(self.quality_summary),
            "assumptions": list(self.assumptions),
            "identification": thaw_value(self.identification),
            "holdout_validation": (
                thaw_value(self.holdout_validation)
                if self.holdout_validation is not None
                else None
            ),
            "pid_baseline": (
                thaw_value(self.pid_baseline) if self.pid_baseline is not None else None
            ),
            "pid_tuning": thaw_value(self.pid_tuning) if self.pid_tuning is not None else None,
            "candidate_table": [row.to_dict() for row in self.candidate_table],
            "failure_reasons": list(self.failure_reasons),
            "diagnostics": list(self.diagnostics),
            "limitations": list(self.limitations),
            "retest_requirements": [item.to_dict() for item in self.retest_requirements],
            "reproducibility": self.reproducibility.to_dict(),
            "replay_reference": (
                self.replay_reference.to_dict() if self.replay_reference is not None else None
            ),
            "figures": [fig.to_dict() for fig in self.figures],
            "summary": self.summary,
        }

    def to_replayable_dict(self) -> dict[str, object]:
        """转换为适合持久化固化与 T21 确定性离线重放比对的报告字典。"""
        return canonicalize_report_dict(self.to_dict())


AnalysisReport = DampingReport | FirstOrderPIDReport


@dataclass(frozen=True)
class ExportedReportBundle:
    """报告导出产物清单（Markdown、JSON 及全部静态图）。"""

    report_kind: ReportKind
    report_id: str
    output_dir: Path
    json_path: Path
    markdown_path: Path
    figures: tuple[ReportFigureRecord, ...]
    json_sha256: str
    markdown_sha256: str
    replay_reference: ReplayReferenceSummary | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的导出结果字典。"""
        return {
            "report_kind": self.report_kind,
            "report_id": self.report_id,
            "output_dir": str(self.output_dir),
            "json_path": str(self.json_path),
            "markdown_path": str(self.markdown_path),
            "json_sha256": self.json_sha256,
            "markdown_sha256": self.markdown_sha256,
            "figures": [fig.to_dict() for fig in self.figures],
            "replay_reference": (
                self.replay_reference.to_dict() if self.replay_reference is not None else None
            ),
        }


@dataclass(frozen=True)
class ReportVerificationCheck:
    """离线复核单条指标、排序、图表或重放检查明细。"""

    check_id: str
    category: str
    passed: bool
    detail: str
    expected: object = None
    observed: object = None
    abs_diff: float | None = None
    rel_diff: float | None = None
    abs_tol: float | None = None
    rel_tol: float | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的单项核验记录字典。"""
        return {
            "check_id": self.check_id,
            "category": self.category,
            "passed": self.passed,
            "detail": self.detail,
            "expected": self.expected,
            "observed": self.observed,
            "abs_diff": self.abs_diff,
            "rel_diff": self.rel_diff,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
        }


@dataclass(frozen=True)
class ReportReplayVerificationResult:
    """辨识/阻尼/PID 报告离线复核与 T21 重放校验总结果。"""

    schema_version: int
    verdict: ReportVerificationVerdict
    report_kind: ReportKind
    report_id: str
    passed: bool
    metrics_verified: bool
    ranking_verified: bool | None
    figures_verified: bool | None
    replay_verified: bool | None
    hardware_accessed: bool
    evidence_origin: ReportEvidenceOrigin
    hardware_measured: bool
    checks: tuple[ReportVerificationCheck, ...] = field(default_factory=tuple)
    mismatches: tuple[str, ...] = field(default_factory=tuple)
    retest_requirements: tuple[RetestRequirement, ...] = field(default_factory=tuple)
    unverified_evidence: tuple[str, ...] = field(default_factory=tuple)
    replay_reference: ReplayReferenceSummary | None = None
    summary: str = ""

    def __post_init__(self) -> None:
        """规整全部序列为不可变元组并断言离线复核不访问硬件。"""
        if self.hardware_accessed:
            raise ValueError("离线报告复核严禁访问硬件设备。")
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "mismatches", tuple(self.mismatches))
        object.__setattr__(self, "retest_requirements", tuple(self.retest_requirements))
        object.__setattr__(self, "unverified_evidence", tuple(self.unverified_evidence))

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的复核结果字典。"""
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "report_kind": self.report_kind,
            "report_id": self.report_id,
            "passed": self.passed,
            "metrics_verified": self.metrics_verified,
            "ranking_verified": self.ranking_verified,
            "figures_verified": self.figures_verified,
            "replay_verified": self.replay_verified,
            "hardware_accessed": self.hardware_accessed,
            "evidence_origin": self.evidence_origin,
            "hardware_measured": self.hardware_measured,
            "checks": [item.to_dict() for item in self.checks],
            "mismatches": list(self.mismatches),
            "retest_requirements": [item.to_dict() for item in self.retest_requirements],
            "unverified_evidence": list(self.unverified_evidence),
            "replay_reference": (
                self.replay_reference.to_dict() if self.replay_reference is not None else None
            ),
            "summary": self.summary,
        }
