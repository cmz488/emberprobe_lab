"""报告离线复核的内部核验组件：证据防伪装、留出门禁、链路溯源与闭环重算（零私有外部依赖）。"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from emberlab.damping import (
    DampingModel,
    DampingUncertainty,
    PhysicalConstraints,
    evaluate_physical_damping,
)
from emberlab.identification import FirstOrderModel
from emberlab.pid import (
    PIDSimulationResult,
    resimulate_pid_closed_loop,
    resolve_pid_time_grid,
)
from emberlab.replay import ReplayToleranceConfig
from emberlab.report_models import (
    SIMULATION_NOT_MEASUREMENT_NOTICE,
    VALID_EVIDENCE_ORIGINS,
    ReportEvidenceOrigin,
    ReportVerificationCheck,
    RetestRequirement,
    _has_simulation_marker,
    build_damping_retest_requirements,
    build_damping_unverified_evidence,
    build_first_order_retest_requirements,
    build_first_order_unverified_evidence,
    build_layer_descriptions,
    build_replay_retest_requirements,
)

VALID_EVIDENCE_LAYERS = frozenset(
    {"measured", "fitted", "holdout_prediction", "control_simulation"}
)
_OVERLAP_REASON_TOKENS = frozenset(
    {
        "interval_overlap",
        "window_range_overlap",
        "same_io_validation",
        "same_window_snapshot",
        "duplicate_sample_data",
    }
)
VALID_OVERLAP_SCOPES = frozenset(
    {
        "none",
        "same_io_validation",
        "same_window_snapshot",
        "same_run",
        "same_dataset",
        "same_session",
        "same_source_ref",
        "duplicate_samples",
    }
)
VALID_CANDIDATE_GENERATION_STAGES = frozenset(
    {"baseline", "imc_anchor", "lhs_explore", "local_refine", "random_bounded", "external"}
)
_CAND_ORDER_RE = re.compile(r"^cand-(\d+)$")
_BASELINE_ONLY_SUMMARY = "仅执行基线闭环仿真，尚未运行自动候选搜索。"
_UNVERIFIED_FORBIDDEN_PHRASES = (
    "已完成",
    "已实测",
    "已通过",
    "实测通过",
    "无需补测",
    "不需要补测",
    "可当实测",
    "当作实测",
)
_UNVERIFIED_NEGATION_TOKENS = ("未", "尚未", "缺少", "不等同", "不得", "禁止", "拒绝")
_RETEST_FORBIDDEN_PHRASES = (
    "无需补测",
    "不需要补测",
    "已完成实测",
    "实测已完成",
    "已实测通过",
    "已通过验证无需",
)

_SIM_SCAN_KEYS = frozenset(
    {
        "source_id",
        "source_ref",
        "fit_source_ref",
        "validation_source_ref",
        "dataset_id",
        "fit_dataset_id",
        "validation_dataset_id",
        "firmware",
        "fit_firmware",
        "session_id",
        "fit_session_id",
        "validation_session_id",
        "hardware_evidence_ref",
    }
)


def fail_check(
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    check_id: str,
    category: str,
    msg: str,
) -> bool:
    """记录单条失败核验并返回 False。"""
    mismatches.append(msg)
    checks.append(ReportVerificationCheck(check_id, category, False, msg))
    return False


def to_float_array(raw: object) -> np.ndarray | None:
    """将 JSON 数值列表转换为只读一维 float64 数组，含非有限值则返回 None。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        return None
    if any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in raw):
        return None
    arr = np.asarray(raw, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        return None
    arr.flags.writeable = False
    return arr


def within_tol(
    expected: float,
    observed: float,
    tol: ReplayToleranceConfig,
    field_path: str,
) -> tuple[bool, float, float | None, float, float]:
    """按预登记绝对/相对容差比较两个有限浮点数。"""
    ft = tol.resolve_field(field_path)
    abs_diff = abs(expected - observed)
    scale = max(abs(expected), abs(observed))
    rel_diff = (abs_diff / scale) if scale > 0.0 else (0.0 if abs_diff == 0.0 else None)
    passed = abs_diff <= max(ft.abs_tol, ft.rel_tol * scale)
    return (passed, abs_diff, rel_diff, ft.abs_tol, ft.rel_tol)


def record_numeric_check(
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    check_id: str,
    category: str,
    expected: object,
    observed: object,
    tol: ReplayToleranceConfig,
) -> bool:
    """比较单个数值字段的报告声明值与独立复算值。"""
    if expected is None and observed is None:
        checks.append(ReportVerificationCheck(check_id, category, True, "双方均为 None。"))
        return True
    if (
        isinstance(expected, bool)
        or isinstance(observed, bool)
        or not isinstance(expected, (int, float))
        or not isinstance(observed, (int, float))
    ):
        msg = f"{check_id} 类型或空值不一致（报告={expected!r}，复算={observed!r}）。"
        mismatches.append(msg)
        checks.append(ReportVerificationCheck(check_id, category, False, msg, expected, observed))
        return False
    exp_f, obs_f = float(expected), float(observed)
    if not (math.isfinite(exp_f) and math.isfinite(obs_f)):
        msg = f"{check_id} 存在非有限数值（报告={exp_f}，复算={obs_f}）。"
        mismatches.append(msg)
        checks.append(ReportVerificationCheck(check_id, category, False, msg, exp_f, obs_f))
        return False
    passed, abs_d, rel_d, a_tol, r_tol = within_tol(exp_f, obs_f, tol, check_id)
    detail = (
        f"一致（abs_diff={abs_d:.3e} <= tol）"
        if passed
        else f"超出容差：报告={exp_f:.6g}，复算={obs_f:.6g}，abs_diff={abs_d:.3e}"
    )
    if not passed:
        mismatches.append(f"{check_id}：{detail}")
    checks.append(
        ReportVerificationCheck(
            check_id=check_id,
            category=category,
            passed=passed,
            detail=detail,
            expected=exp_f,
            observed=obs_f,
            abs_diff=abs_d,
            rel_diff=rel_d,
            abs_tol=a_tol,
            rel_tol=r_tol,
        )
    )
    return passed


def check_series_match(
    reported_raw: object,
    recomputed: np.ndarray,
    check_id: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    require_present: bool = False,
) -> bool:
    """校验报告保存的曲线数组与独立前向复算曲线在容差内逐点一致。"""
    if reported_raw is None:
        if require_present:
            return fail_check(checks, mismatches, check_id, "metrics", f"{check_id} 曲线数组缺失。")
        return True
    reported = to_float_array(reported_raw)
    if reported is None or reported.size != recomputed.size:
        return fail_check(
            checks, mismatches, check_id, "metrics", f"{check_id} 曲线长度或有限性与复算不一致。"
        )
    max_diff = float(np.max(np.abs(reported - recomputed)))
    scale = float(np.max(np.abs(recomputed))) if recomputed.size else 0.0
    ft = tol.resolve_field(check_id)
    passed = max_diff <= max(ft.abs_tol, ft.rel_tol * scale)
    detail = f"曲线最大偏差 {max_diff:.3e}" + ("（容差内）" if passed else "（超出容差）")
    if not passed:
        mismatches.append(f"{check_id}：{detail}")
    checks.append(ReportVerificationCheck(check_id, "metrics", passed, detail, abs_diff=max_diff))
    return passed


def _scan_mapping_for_sim_markers(
    node: Mapping[str, Any],
    stack: list[object],
) -> bool:
    """检查单个映射中的来源与固件字段是否含仿真标记，并将子容器压栈。"""
    if node.get("source_kind") == "simulation":
        return True
    for key, val in node.items():
        if key in _SIM_SCAN_KEYS and isinstance(val, str) and _has_simulation_marker(val):
            return True
        if isinstance(val, (Mapping, list)):
            stack.append(val)
    return False


def payload_contains_simulation_markers(payload: Mapping[str, Any]) -> bool:
    """全报告显式栈扫描所有嵌套数据块（含 session/estimation/identification/holdout）仿真特征。"""
    stack: list[object] = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping) and _scan_mapping_for_sim_markers(current, stack):
            return True
        if isinstance(current, list):
            stack.extend(item for item in current if isinstance(item, (Mapping, list)))
    return False


def check_evidence_anti_spoofing(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[ReportEvidenceOrigin, bool]:
    """强校验报告证据来源合法性、真机证据引用、布尔自洽与全报告防模拟伪装。"""
    ev = payload.get("evidence")
    if not isinstance(ev, Mapping):
        fail_check(checks, mismatches, "evidence.present", "evidence", "报告缺少 evidence 声明。")
        return ("recorded_unverified_hardware", False)

    origin_raw = ev.get("evidence_origin")
    hw_measured_raw = ev.get("hardware_measured")
    hw_written = bool(ev.get("hardware_written", False))
    hw_ref_raw = ev.get("hardware_evidence_ref")

    if hw_written:
        fail_check(
            checks,
            mismatches,
            "evidence.hardware_written",
            "evidence",
            "报告非法声明 hardware_written=True，违反 v0.1 不自动写硬件边界。",
        )
    else:
        checks.append(
            ReportVerificationCheck(
                "evidence.hardware_written", "evidence", True, "确认 hardware_written=False。"
            )
        )

    origin_valid = isinstance(origin_raw, str) and origin_raw in VALID_EVIDENCE_ORIGINS
    if not origin_valid:
        fail_check(
            checks,
            mismatches,
            "evidence.origin_valid",
            "evidence",
            f"未知或非法的 evidence_origin：{origin_raw!r}。",
        )
    if not isinstance(hw_measured_raw, bool):
        fail_check(
            checks,
            mismatches,
            "evidence.hardware_measured_type",
            "evidence",
            f"hardware_measured 必须为布尔值，实际为 {hw_measured_raw!r}。",
        )

    hw_measured = bool(hw_measured_raw)
    expected_hw = origin_raw == "real_hardware_measurement"
    if origin_valid and isinstance(hw_measured_raw, bool) and hw_measured != expected_hw:
        fail_check(
            checks,
            mismatches,
            "evidence.origin_hardware_sync",
            "evidence",
            f"evidence_origin={origin_raw!r} 与 hardware_measured={hw_measured} 矛盾。",
        )

    hw_ref = hw_ref_raw.strip() if isinstance(hw_ref_raw, str) else ""
    if (origin_raw == "real_hardware_measurement" or hw_measured) and not hw_ref:
        fail_check(
            checks,
            mismatches,
            "evidence.hardware_evidence_ref",
            "evidence",
            "声明真实硬件实测时必须提供非空可追溯的 hardware_evidence_ref。",
        )

    has_sim = payload_contains_simulation_markers(payload)
    if has_sim and (origin_raw != "simulated_recording" or hw_measured):
        fail_check(
            checks,
            mismatches,
            "evidence.anti_spoofing",
            "evidence",
            "检测到仿真或内置样例标识，evidence_origin 必须为 'simulated_recording' 且 "
            "hardware_measured=False，禁止伪装为真机实测或降级标为未核验录制。",
        )
    elif origin_valid and hw_measured == expected_hw:
        checks.append(
            ReportVerificationCheck(
                "evidence.anti_spoofing",
                "evidence",
                True,
                f"证据来源与全报告元数据一致（origin={origin_raw}, "
                f"hardware_measured={hw_measured}）。",
            )
        )

    safe_origin: ReportEvidenceOrigin = (
        origin_raw  # type: ignore[assignment]
        if origin_valid
        else "recorded_unverified_hardware"
    )
    return (safe_origin, hw_measured)


def _expected_evidence_layers(payload: Mapping[str, Any]) -> set[str]:
    """根据报告实际数据块独立推导应声明的证据层集合。"""
    expected: set[str] = {"measured"}
    kind = payload.get("report_kind")
    primary = (
        payload.get("estimation")
        if kind == "damping_analysis"
        else payload.get("identification")
    )
    if (
        isinstance(primary, Mapping)
        and primary.get("identifiable") is True
        and primary.get("fitted_output") is not None
    ):
        expected.add("fitted")
    hv = payload.get("holdout_validation")
    if isinstance(hv, Mapping) and hv.get("predicted_output") is not None:
        expected.add("holdout_prediction")
    if kind == "first_order_pid_comparison":
        tuning = payload.get("pid_tuning")
        base = payload.get("pid_baseline")
        has_sim = (isinstance(tuning, Mapping) and tuning.get("status") == "completed") or (
            isinstance(base, Mapping) and base.get("status") == "completed"
        )
        if has_sim:
            expected.add("control_simulation")
    return expected


def _requires_nonempty_unverified(
    payload: Mapping[str, Any],
    origin: ReportEvidenceOrigin,
    hw_measured: bool,
) -> bool:
    """判断当前报告是否存在尚未实机或离线验证的证据，要求 unverified_evidence 非空。"""
    if not hw_measured or origin in ("simulated_recording", "recorded_unverified_hardware"):
        return True
    hv = payload.get("holdout_validation")
    if not isinstance(hv, Mapping) or hv.get("status") != "validated":
        return True
    if payload.get("report_kind") == "damping_analysis":
        est = payload.get("estimation")
        return not isinstance(est, Mapping) or est.get("physical_damping") is None
    if payload.get("pid_tuning") is not None or payload.get("pid_baseline") is not None:
        return True
    return False


def _verify_layer_descriptions_block(
    ev: Mapping[str, Any],
    origin: ReportEvidenceOrigin,
    expected_layers: set[str],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 layer_descriptions 键集与逐层含义文本均与规范定义严格一致。"""
    desc = ev.get("layer_descriptions")
    if not isinstance(desc, Mapping):
        return fail_check(
            checks,
            mismatches,
            "evidence.layer_descriptions.type",
            "evidence",
            "缺少合法的 layer_descriptions 字典。",
        )
    desc_keys = {str(k) for k in desc}
    if desc_keys != expected_layers:
        return fail_check(
            checks,
            mismatches,
            "evidence.layer_descriptions.keys",
            "evidence",
            f"layer_descriptions 键集与证据层不一致"
            f"（报告={sorted(desc_keys)}，期望={sorted(expected_layers)}）。",
        )
    expected_desc = build_layer_descriptions(origin, sorted(expected_layers))
    for layer in sorted(expected_layers):
        val = desc.get(layer)
        if not isinstance(val, str) or val != expected_desc[layer]:
            return fail_check(
                checks,
                mismatches,
                f"evidence.layer_descriptions.{layer}",
                "evidence",
                f"证据层 {layer} 的描述被篡改或为空。",
            )
    return True


def _derive_expected_unverified_entries(
    payload: Mapping[str, Any],
    origin: ReportEvidenceOrigin,
    hw_measured: bool,
) -> tuple[str, ...]:
    """根据报告实际状态调用 report_models 单一真源推导规范未验证证据条目。"""
    eff_hw = hw_measured and origin == "real_hardware_measurement"
    hv = payload.get("holdout_validation")
    hv_map = hv if isinstance(hv, Mapping) else None
    hv_status = str(hv_map.get("status")) if hv_map is not None and hv_map.get("status") else None
    has_replay = payload.get("replay_reference") is not None

    if payload.get("report_kind") == "damping_analysis":
        est = payload.get("estimation")
        has_phys = isinstance(est, Mapping) and est.get("physical_damping") is not None
        return build_damping_unverified_evidence(
            hardware_measured=eff_hw,
            has_physical_damping=has_phys,
            holdout_status=hv_status,
            has_replay_ref=has_replay,
        )

    hv_ready = bool(hv_map.get("ready_for_tuning")) if hv_map is not None else False
    raw_br = hv_map.get("tuning_block_reasons") if hv_map is not None else ()
    br_list = (
        [str(x) for x in raw_br]
        if isinstance(raw_br, Sequence) and not isinstance(raw_br, (str, bytes))
        else []
    )
    hv_reasons = ", ".join(br_list) or (hv_status or "")
    return build_first_order_unverified_evidence(
        hardware_measured=eff_hw,
        holdout_status=hv_status,
        holdout_ready=hv_ready,
        holdout_block_reasons=hv_reasons,
        has_pid_tuning=payload.get("pid_tuning") is not None,
        has_pid_baseline=payload.get("pid_baseline") is not None,
        has_replay_ref=has_replay,
    )


def _check_single_unverified_entry(
    entry: str,
    idx: int,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验单条未验证证据非误导性肯定表述且含明确未验证否定语义。"""
    bad_hit = next((p for p in _UNVERIFIED_FORBIDDEN_PHRASES if p in entry), None)
    if bad_hit is not None:
        return fail_check(
            checks,
            mismatches,
            f"evidence.unverified_misleading_{idx}",
            "evidence",
            f"unverified_evidence[{idx}] 包含与未验证声明矛盾的肯定表述：{bad_hit!r}。",
        )
    if not any(tok in entry for tok in _UNVERIFIED_NEGATION_TOKENS):
        return fail_check(
            checks,
            mismatches,
            f"evidence.unverified_negation_{idx}",
            "evidence",
            f"unverified_evidence[{idx}] 缺少明确未验证语义词（未/尚未/缺少/不等同/不得/禁止）。",
        )
    return True


def _verify_unverified_evidence_block(
    ev: Mapping[str, Any],
    payload: Mapping[str, Any],
    origin: ReportEvidenceOrigin,
    hw_measured: bool,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验 unverified_evidence 完整保留规范未验证条目、无重复且无误导肯定表述。"""
    raw_unv = ev.get("unverified_evidence")
    valid_unv = (
        isinstance(raw_unv, Sequence)
        and not isinstance(raw_unv, (str, bytes))
        and all(isinstance(x, str) and len(x.strip()) >= 8 for x in raw_unv)
    )
    if not valid_unv:
        return fail_check(
            checks,
            mismatches,
            "evidence.unverified_type",
            "evidence",
            "unverified_evidence 必须为包含有效说明（每条 >= 8 字符）的字符串列表。",
        )

    items = [str(x).strip() for x in raw_unv]
    ok = True
    if len(set(items)) != len(items):
        ok = fail_check(
            checks,
            mismatches,
            "evidence.unverified_duplicate",
            "evidence",
            "unverified_evidence 存在重复条目。",
        )
    for idx, entry in enumerate(items):
        ok = _check_single_unverified_entry(entry, idx, checks, mismatches) and ok

    expected_entries = _derive_expected_unverified_entries(payload, origin, hw_measured)
    present_set = set(items)
    expected_set = set(expected_entries)
    for idx, exp_entry in enumerate(expected_entries):
        if exp_entry not in present_set:
            ok = fail_check(
                checks,
                mismatches,
                f"evidence.unverified_canonical_{idx}",
                "evidence",
                f"unverified_evidence 缺少规范未验证声明：{exp_entry}",
            )
    extra_entries = [x for x in items if x not in expected_set]
    if extra_entries:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.unverified_extra",
            "evidence",
            f"unverified_evidence 包含非规范额外条目（禁止注入自定义误导声明）："
            f"{extra_entries[0]!r}",
        )
    return ok


def check_evidence_layers_consistency(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    origin: ReportEvidenceOrigin | None = None,
    hw_measured: bool | None = None,
) -> bool:
    """双向核对 evidence_layers_present、layer_descriptions、防误导声明与未验证据列表。"""
    ev = payload.get("evidence")
    if not isinstance(ev, Mapping):
        return False
    raw_layers = ev.get("evidence_layers_present")
    if not isinstance(raw_layers, Sequence) or isinstance(raw_layers, (str, bytes)):
        return fail_check(
            checks, mismatches, "evidence.layers_type", "evidence", "缺少 evidence_layers_present。"
        )

    ok = True
    str_layers = [item for item in raw_layers if isinstance(item, str)]
    if len(str_layers) != len(raw_layers):
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layers_item_type",
            "evidence",
            "evidence_layers_present 包含非字符串元素。",
        )
    declared = set(str_layers)
    if len(declared) != len(str_layers):
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layers_duplicate",
            "evidence",
            "evidence_layers_present 存在重复证据层声明。",
        )
    unknown = declared - VALID_EVIDENCE_LAYERS
    if unknown:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layers_unknown",
            "evidence",
            f"evidence_layers_present 包含未知证据层：{sorted(unknown)}。",
        )

    expected = _expected_evidence_layers(payload)
    if declared != expected:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layers_exact",
            "evidence",
            f"evidence_layers_present 与报告实际数据块不一致"
            f"（报告={sorted(declared)}，期望={sorted(expected)}）。",
        )
    eff_origin: ReportEvidenceOrigin = (
        origin if origin is not None else "recorded_unverified_hardware"
    )
    ok = _verify_layer_descriptions_block(ev, eff_origin, expected, checks, mismatches) and ok

    notice = ev.get("simulation_not_equal_measurement_notice")
    if notice != SIMULATION_NOT_MEASUREMENT_NOTICE:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.notice",
            "evidence",
            "simulation_not_equal_measurement_notice 被篡改或缺失，不得弱化模拟不等于实测声明。",
        )

    eff_hw = bool(ev.get("hardware_measured")) if hw_measured is None else hw_measured
    ok = (
        _verify_unverified_evidence_block(ev, payload, eff_origin, eff_hw, checks, mismatches)
        and ok
    )
    return ok


def _derive_damping_required_retests(
    payload: Mapping[str, Any],
    hw_measured: bool,
) -> list[RetestRequirement]:
    """根据阻尼报告实际内容独立推导必需补测项列表。"""
    items: list[RetestRequirement] = []
    if not hw_measured:
        items.append(
            RetestRequirement(
                code="damping_real_hardware_measurement",
                priority="required",
                category="真机实测证据",
                reason="当前阻尼报告未附真实硬件实测证明。",
                suggested_action="在真实机械教学台采集自由衰减记录并附真机采集证明。",
            )
        )
    est = payload.get("estimation")
    if isinstance(est, Mapping) and est.get("identifiable") is not True:
        items.append(
            RetestRequirement(
                code="damping_unidentifiable",
                priority="required",
                category="自由衰减可辨识性",
                reason="自由衰减记录不可辨识，无法给出可靠阻尼比与频率估计。",
                suggested_action="确保开环无外激、无断点与已确认单位，补采欠阻尼自由衰减。",
            )
        )
    if isinstance(est, Mapping) and est.get("physical_damping") is None:
        items.append(
            RetestRequirement(
                code="damping_physical_constraints",
                priority="required",
                category="物理约束标定",
                reason="缺少已校准质量/转动惯量与坐标约束，有量纲物理阻尼已拒绝推算。",
                suggested_action="补充已校准质量/转动惯量与运动坐标约束后复算。",
            )
        )
    sens = est.get("interval_sensitivity") if isinstance(est, Mapping) else None
    if isinstance(sens, Mapping) and sens.get("status") == "insufficient":
        items.append(
            RetestRequirement(
                code="damping_interval_sensitivity",
                priority="required",
                category="区间敏感性",
                reason="自由衰减区间敏感性评估证据不足。",
                suggested_action="补采更长衰减区间并分组核查非线性阻尼。",
            )
        )
    hv = payload.get("holdout_validation")
    if not isinstance(hv, Mapping):
        items.append(
            RetestRequirement(
                code="damping_independent_holdout",
                priority="required",
                category="独立复现验证",
                reason="缺少独立自由衰减留出验证记录。",
                suggested_action="采集独立释放记录并执行留出验证。",
            )
        )
    elif hv.get("status") != "validated":
        items.append(
            RetestRequirement(
                code="damping_holdout_failed",
                priority="required",
                category="独立复现验证",
                reason=f"自由衰减独立留出验证未通过（status={hv.get('status')!r}）。",
                suggested_action="核查释放工况与零漂并重新采集独立留出验证记录。",
            )
        )
    return items


def _derive_first_order_required_retests(
    payload: Mapping[str, Any],
    hw_measured: bool,
) -> list[RetestRequirement]:
    """根据一阶模型与 PID 报告实际内容独立推导必需补测项列表。"""
    items: list[RetestRequirement] = []
    if not hw_measured:
        items.append(
            RetestRequirement(
                code="plant_real_hardware_measurement",
                priority="required",
                category="真机实测证据",
                reason="当前一阶辨识与留出验证输入未附带真机硬件实测证明。",
                suggested_action="在真实受控教学对象采集开环阶跃拟合段与独立留出验证段实测记录。",
            )
        )
    ident = payload.get("identification")
    if isinstance(ident, Mapping) and ident.get("identifiable") is not True:
        items.append(
            RetestRequirement(
                code="first_order_unidentifiable",
                priority="required",
                category="系统辨识",
                reason="一阶对象模型不可辨识，已阻断留出验证与 PID 整定。",
                suggested_action="补测带明确激励、已确认单位且无断点的开环阶跃响应。",
            )
        )
    hv = payload.get("holdout_validation")
    if not isinstance(hv, Mapping):
        items.append(
            RetestRequirement(
                code="missing_holdout_validation",
                priority="required",
                category="独立留出验证",
                reason="缺少独立留出验证结果，禁止进入 PID 参数整定。",
                suggested_action="采集独立运行激励响应记录并完成预登记阈值留出验证。",
            )
        )
    elif not bool(hv.get("ready_for_tuning")):
        items.append(
            RetestRequirement(
                code="holdout_validation_blocked",
                priority="required",
                category="独立留出验证",
                reason="留出验证未通过整定门禁。",
                suggested_action="排查模型失配、区间重叠或数据质量问题后重新采集独立验证集。",
            )
        )
    tuning = payload.get("pid_tuning")
    rec_st = tuning.get("recommendation_status") if isinstance(tuning, Mapping) else None
    if rec_st in ("blocked", "no_feasible_candidate"):
        items.append(
            RetestRequirement(
                code=f"pid_tuning_{rec_st}",
                priority="required",
                category="PID 整定与对照",
                reason=f"PID 整定结论为 {rec_st}，未能给出可推荐候选。",
                suggested_action="检查硬约束、搜索范围与基线定义，或补测更宽工况数据后重新整定。",
            )
        )
    return items


def _index_retest_items_strict(
    raw: Sequence[Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> dict[str, Mapping[str, Any]]:
    """索引并校验 retest_requirements 无重复 code、字段非空壳且不含“无需补测”等矛盾表述。"""
    by_code: dict[str, Mapping[str, Any]] = {}
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.item_{idx}",
                "evidence",
                f"retest_requirements[{idx}] 非字典。",
            )
            continue
        code = item.get("code")
        prio = item.get("priority")
        empty_fields = [
            f
            for f in ("category", "reason", "suggested_action")
            if not isinstance(item.get(f), str) or not str(item.get(f)).strip()
        ]
        if (
            not isinstance(code, str)
            or not code.strip()
            or prio not in ("required", "recommended")
            or empty_fields
        ):
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.item_{idx}.schema",
                "evidence",
                f"retest_requirements[{idx}] 缺少有效字段或存在空壳说明（{empty_fields}）。",
            )
            continue
        if code in by_code:
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.{code}.duplicate",
                "evidence",
                f"retest_requirements 存在重复补测项 code：{code}。",
            )
            continue
        combined_text = f"{item.get('reason', '')} {item.get('suggested_action', '')}"
        bad_hit = next((p for p in _RETEST_FORBIDDEN_PHRASES if p in combined_text), None)
        if bad_hit is not None:
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.{code}.misleading",
                "evidence",
                f"补测项 {code} 包含与补测需求矛盾的表述：{bad_hit!r}。",
            )
            continue
        by_code[code] = item
    return by_code


def _as_str_tuple(raw: object) -> tuple[str, ...]:
    """将 JSON 列表安全提取为字符串元组。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    return tuple(str(item) for item in raw)


def _derive_replay_retests_from_payload(
    payload: Mapping[str, Any],
) -> tuple[RetestRequirement, ...]:
    """从报告内嵌 replay_reference 字典推导规范重放补测项。"""
    raw = payload.get("replay_reference")
    if not isinstance(raw, Mapping):
        return ()
    raw_missing = raw.get("missing_items")
    missing_paths = (
        [str(i.get("path")) for i in raw_missing if isinstance(i, Mapping)]
        if isinstance(raw_missing, Sequence) and not isinstance(raw_missing, (str, bytes))
        else []
    )
    raw_tampered = raw.get("tampered_items")
    tampered_cnt = (
        len(raw_tampered)
        if isinstance(raw_tampered, Sequence) and not isinstance(raw_tampered, (str, bytes))
        else 0
    )
    return build_replay_retest_requirements(
        parent_run_id=str(raw.get("parent_run_id") or ""),
        materials_complete=bool(raw.get("materials_complete", True)),
        missing_paths=missing_paths,
        materials_intact=bool(raw.get("materials_intact", True)),
        tampered_count=tampered_cnt,
        integrity_manifest_present=bool(raw.get("integrity_manifest_present", True)),
        within_tolerance=raw.get("within_tolerance")
        if isinstance(raw.get("within_tolerance"), bool)
        else None,
        verdict=str(raw.get("verdict") or ""),
    )


def _derive_canonical_retests(
    payload: Mapping[str, Any],
    *,
    origin: ReportEvidenceOrigin,
    hw_measured: bool,
) -> tuple[RetestRequirement, ...]:
    """调用 report_models 单一真源完整推导报告规范补测需求元组（含内嵌重放项）。"""
    eff_hw = hw_measured and origin == "real_hardware_measurement"
    hv = payload.get("holdout_validation")
    hv_map = hv if isinstance(hv, Mapping) else None
    hv_status = str(hv_map.get("status")) if hv_map is not None and hv_map.get("status") else None

    if payload.get("report_kind") == "damping_analysis":
        est = payload.get("estimation")
        est_map = est if isinstance(est, Mapping) else {}
        sens = est_map.get("interval_sensitivity")
        sens_map = sens if isinstance(sens, Mapping) else None
        base_items = build_damping_retest_requirements(
            hardware_measured=eff_hw,
            identifiable=est_map.get("identifiable") is True,
            rejection_reasons=_as_str_tuple(est_map.get("rejection_reasons")),
            has_physical_damping=est_map.get("physical_damping") is not None,
            physical_rejection_reasons=_as_str_tuple(
                est_map.get("physical_damping_rejection_reasons")
            ),
            sensitivity_status=str(sens_map.get("status")) if sens_map else None,
            sensitivity_summary=str(sens_map.get("summary") or "") if sens_map else "",
            holdout_status=hv_status,
            holdout_rejection_reasons=_as_str_tuple(
                hv_map.get("rejection_reasons") if hv_map else ()
            ),
        )
    else:
        ident = payload.get("identification")
        ident_map = ident if isinstance(ident, Mapping) else {}
        tuning = payload.get("pid_tuning")
        t_map = tuning if isinstance(tuning, Mapping) else None
        base_items = build_first_order_retest_requirements(
            hardware_measured=eff_hw,
            identifiable=ident_map.get("identifiable") is True,
            rejection_reasons=_as_str_tuple(ident_map.get("rejection_reasons")),
            holdout_status=hv_status,
            holdout_ready=bool(hv_map.get("ready_for_tuning")) if hv_map else False,
            holdout_block_reasons=_as_str_tuple(
                hv_map.get("tuning_block_reasons") if hv_map else ()
            ),
            holdout_remediations=_as_str_tuple(
                hv_map.get("remediation_suggestions") if hv_map else ()
            ),
            tuning_rec_status=(
                str(t_map.get("recommendation_status"))
                if t_map and t_map.get("recommendation_status")
                else None
            ),
            tuning_no_rec_reason=(
                str(t_map.get("no_recommendation_reason"))
                if t_map and t_map.get("no_recommendation_reason")
                else None
            ),
            tuning_remediations=_as_str_tuple(
                t_map.get("remediation_suggestions") if t_map else ()
            ),
        )

    merged: list[RetestRequirement] = list(base_items)
    seen = {item.code for item in merged}
    for extra in _derive_replay_retests_from_payload(payload):
        if extra.code not in seen:
            seen.add(extra.code)
            merged.append(extra)
    return tuple(merged)


def verify_required_retests(
    payload: Mapping[str, Any],
    *,
    origin: ReportEvidenceOrigin,
    hw_measured: bool,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[RetestRequirement, ...]:
    """调用单源规范生成器逐字段精确核验 retest_requirements，拦截缺项、多余项与文本改写。"""
    derived = _derive_canonical_retests(payload, origin=origin, hw_measured=hw_measured)
    raw = payload.get("retest_requirements")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        fail_check(
            checks,
            mismatches,
            "evidence.retest_requirements.type",
            "evidence",
            "retest_requirements 缺失或非列表。",
        )
        return derived

    by_code = _index_retest_items_strict(raw, checks, mismatches)
    expected_codes = {req.code for req in derived}
    extra_codes = sorted(set(by_code) - expected_codes)
    if extra_codes:
        fail_check(
            checks,
            mismatches,
            "evidence.retest_requirements.extra",
            "evidence",
            f"retest_requirements 包含非规范额外补测项：{extra_codes}。",
        )

    for req in derived:
        entry = by_code.get(req.code)
        if entry is None:
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.{req.code}",
                "evidence",
                f"报告遗漏了规范补测需求：{req.code}（priority={req.priority!r}）。",
            )
            continue
        actual_tuple = (
            entry.get("priority"),
            entry.get("category"),
            entry.get("reason"),
            entry.get("suggested_action"),
        )
        expected_tuple = (req.priority, req.category, req.reason, req.suggested_action)
        if actual_tuple != expected_tuple:
            fail_check(
                checks,
                mismatches,
                f"evidence.retest_requirements.{req.code}.content",
                "evidence",
                f"补测项 {req.code} 的优先级或说明文本与规范推导不一致，禁止弱化或改写补测要求。",
            )
    return derived


def _is_valid_optional_threshold(
    thresholds: Mapping[str, Any],
    key: str,
    *,
    strict_positive: bool = False,
    max_val: float | None = None,
) -> bool:
    """校验可选阈值字段：缺失或 None 合法，非 None 时必须为有限数值且满足范围要求。"""
    if key not in thresholds or thresholds[key] is None:
        return True
    val = thresholds[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    fval = float(val)
    if not math.isfinite(fval):
        return False
    if strict_positive and fval <= 0.0:
        return False
    if max_val is not None and fval > max_val:
        return False
    return True


def _validate_thresholds_schema(
    thresholds: object,
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> Mapping[str, Any] | None:
    """强校验留出验证 thresholds 必填项与可选字段类型、有限性及合法范围。"""
    if not isinstance(thresholds, Mapping):
        fail_check(checks, mismatches, f"{prefix}.thresholds", "gate", "缺少留出验证 thresholds。")
        return None
    max_rmse = thresholds.get("max_rmse")
    max_bias = thresholds.get("max_abs_bias")
    min_cnt = thresholds.get("min_sample_count")
    unit = thresholds.get("unit")
    source = thresholds.get("source")

    bad_rmse = (
        isinstance(max_rmse, bool)
        or not isinstance(max_rmse, (int, float))
        or not math.isfinite(float(max_rmse))
        or float(max_rmse) <= 0.0
    )
    bad_bias = (
        isinstance(max_bias, bool)
        or not isinstance(max_bias, (int, float))
        or not math.isfinite(float(max_bias))
        or float(max_bias) < 0.0
    )
    bad_cnt = isinstance(min_cnt, bool) or not isinstance(min_cnt, int) or min_cnt < 2
    bad_meta = (
        not isinstance(unit, str)
        or not unit.strip()
        or not isinstance(source, str)
        or not source.strip()
    )
    if bad_rmse or bad_bias or bad_cnt or bad_meta:
        fail_check(
            checks,
            mismatches,
            f"{prefix}.thresholds.schema",
            "gate",
            "留出验证 thresholds 缺少必填项"
            "（max_rmse/max_abs_bias/min_sample_count/unit/source）。",
        )
        return None

    bad_opt = (
        not _is_valid_optional_threshold(thresholds, "max_abs_error", strict_positive=True)
        or not _is_valid_optional_threshold(thresholds, "min_r2", max_val=1.0)
        or not _is_valid_optional_threshold(thresholds, "min_dynamic_std", strict_positive=True)
    )
    if bad_opt:
        fail_check(
            checks,
            mismatches,
            f"{prefix}.thresholds.optional_schema",
            "gate",
            "留出验证可选阈值（max_abs_error/min_r2/min_dynamic_std）类型或范围非法。",
        )
        return None
    return thresholds


def _evaluate_thresholds_expected(
    thresholds: Mapping[str, Any],
    calc: Mapping[str, float | None],
    sample_count: int,
) -> tuple[dict[str, tuple[bool, float]], bool]:
    """按已校验预登记阈值计算各项 (预期 passed, 预期 threshold 值) 与样本数是否达标。"""
    expected: dict[str, tuple[bool, float]] = {}
    max_rmse = float(thresholds["max_rmse"])
    max_bias = float(thresholds["max_abs_bias"])
    expected["rmse"] = (
        calc.get("rmse") is not None and float(calc["rmse"]) <= max_rmse,  # type: ignore[arg-type]
        max_rmse,
    )
    expected["abs_bias"] = (
        calc.get("abs_bias") is not None and float(calc["abs_bias"]) <= max_bias,  # type: ignore[arg-type]
        max_bias,
    )
    max_abs = thresholds.get("max_abs_error")
    if max_abs is not None:
        lim = float(max_abs)
        expected["max_abs_error"] = (
            calc.get("max_abs_error") is not None and float(calc["max_abs_error"]) <= lim,  # type: ignore[arg-type]
            lim,
        )
    min_r2 = thresholds.get("min_r2")
    if min_r2 is not None:
        lim = float(min_r2)
        r2_val = calc.get("r2")
        expected["r2"] = (r2_val is not None and float(r2_val) >= lim, lim)
    count_ok = sample_count >= int(thresholds["min_sample_count"])
    return (expected, count_ok)


def _index_threshold_checks_strict(
    raw_list: Sequence[Any],
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[dict[str, Mapping[str, Any]], bool]:
    """将 threshold_checks 索引为名称映射，拦截非字典元素、缺名称与重复名称。"""
    by_name: dict[str, Mapping[str, Any]] = {}
    ok = True
    for idx, item in enumerate(raw_list):
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold_checks.item_{idx}",
                "gate",
                f"threshold_checks[{idx}] 缺少有效 name 字段。",
            )
            continue
        name = item["name"]
        if name in by_name:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold_checks.{name}.duplicate",
                "gate",
                f"threshold_checks 存在重复阈值项：{name}。",
            )
            continue
        by_name[name] = item
    return (by_name, ok)


def _verify_threshold_checks_entries(
    hv: Mapping[str, Any],
    expected: Mapping[str, tuple[bool, float]],
    calc: Mapping[str, float | None],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验 threshold_checks 名称集与期望严格相等且每项 observed/threshold/passed 一致。"""
    raw_list = hv.get("threshold_checks")
    if not isinstance(raw_list, Sequence) or isinstance(raw_list, (str, bytes)) or not raw_list:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.threshold_checks.present",
            "gate",
            "留出验证缺少非空 threshold_checks 明细，无法核验阈值判定。",
        )

    by_name, ok = _index_threshold_checks_strict(raw_list, prefix, checks, mismatches)
    extra_names = sorted(set(by_name) - set(expected))
    if extra_names:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.threshold_checks.extra",
            "gate",
            f"threshold_checks 包含未在 thresholds 中登记的多余或未知项：{extra_names}。",
        )

    for name, (exp_pass, exp_thresh) in expected.items():
        entry = by_name.get(name)
        if entry is None:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold_checks.{name}.missing",
                "gate",
                f"threshold_checks 缺少必备预登记阈值项：{name}。",
            )
            continue
        raw_pass = entry.get("passed")
        if not isinstance(raw_pass, bool) or raw_pass != exp_pass:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold_checks.{name}.passed",
                "gate",
                f"阈值项 {name} 的 passed 结论不一致"
                f"（报告={raw_pass!r}，复算={exp_pass}）。",
            )
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"{prefix}.threshold_checks.{name}.threshold",
                category="gate",
                expected=entry.get("threshold"),
                observed=exp_thresh,
                tol=tol,
            )
            and ok
        )
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"{prefix}.threshold_checks.{name}.observed",
                category="gate",
                expected=entry.get("observed"),
                observed=calc.get(name),
                tol=tol,
            )
            and ok
        )
    return ok


def _verify_dynamic_evidence_block(
    hv: Mapping[str, Any],
    score_y_meas: np.ndarray,
    score_y_pred: np.ndarray,
    thresholds: Mapping[str, Any],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[bool, bool]:
    """独立复算留出计分区间的 dynamic_evidence（总体标准差、已校验动态门槛与 passed）。"""
    pred_std = float(np.std(score_y_pred, ddof=0))
    meas_std = float(np.std(score_y_meas, ddof=0))
    min_dyn = thresholds.get("min_dynamic_std")
    dyn_floor = float(min_dyn) if min_dyn is not None else float(thresholds["max_rmse"])
    exp_pass = pred_std > dyn_floor and meas_std > dyn_floor

    raw_dyn = hv.get("dynamic_evidence")
    if not isinstance(raw_dyn, Mapping):
        if hv.get("status") == "validated" or hv.get("ready_for_tuning"):
            fail_check(
                checks,
                mismatches,
                f"{prefix}.dynamic_evidence.missing",
                "gate",
                "留出验证声明 validated/放行，但缺少 dynamic_evidence 动态证据。",
            )
            return (False, exp_pass)
        return (True, exp_pass)

    ok = True
    ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"{prefix}.dynamic_evidence.predicted_std",
            category="gate",
            expected=raw_dyn.get("predicted_std"),
            observed=pred_std,
            tol=tol,
        )
        and ok
    )
    ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"{prefix}.dynamic_evidence.measured_std",
            category="gate",
            expected=raw_dyn.get("measured_std"),
            observed=meas_std,
            tol=tol,
        )
        and ok
    )
    ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"{prefix}.dynamic_evidence.threshold",
            category="gate",
            expected=raw_dyn.get("threshold"),
            observed=dyn_floor,
            tol=tol,
        )
        and ok
    )
    rep_dyn_pass = raw_dyn.get("passed")
    if not isinstance(rep_dyn_pass, bool) or rep_dyn_pass != exp_pass:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.dynamic_evidence.passed",
            "gate",
            f"dynamic_evidence.passed 不一致（报告={rep_dyn_pass!r}，复算={exp_pass}）。",
        )
    return (ok, exp_pass)


def _parse_interval(raw: object) -> tuple[float, float] | None:
    """将二元有限数值区间解析为 (lo, hi)，非法返回 None。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) != 2:
        return None
    a, b = raw[0], raw[1]
    if isinstance(a, bool) or isinstance(b, bool):
        return None
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        return None
    fa, fb = float(a), float(b)
    if not (math.isfinite(fa) and math.isfinite(fb)) or fa > fb:
        return None
    return (fa, fb)


def _intervals_overlap(a: tuple[float, float] | None, b: tuple[float, float] | None) -> bool:
    """判断两个闭区间是否存在重叠或端点相接。"""
    if a is None or b is None:
        return False
    return max(a[0], b[0]) <= min(a[1], b[1])


def _intervals_close(
    a: tuple[float, float] | None,
    b: tuple[float, float] | None,
    tol: ReplayToleranceConfig,
) -> bool:
    """判断两个可选闭区间在容差范围内是否一致。"""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return (
        within_tol(a[0], b[0], tol, "interval.start")[0]
        and within_tol(a[1], b[1], tol, "interval.end")[0]
    )


def _range_from_timestamps_field(
    block: Mapping[str, Any] | None,
) -> tuple[float, float] | None:
    """从数据块实际 timestamps 数组独立推导 (t_min, t_max) 真实时间范围。"""
    if not isinstance(block, Mapping):
        return None
    arr = to_float_array(block.get("timestamps"))
    if arr is None or arr.size == 0:
        return None
    return (float(np.min(arr)), float(np.max(arr)))


def _span_covers_range(
    span: tuple[float, float] | None,
    inner: tuple[float, float] | None,
    tol: ReplayToleranceConfig,
) -> bool:
    """判断有效跨度 span 是否完整覆盖对齐时间区间 inner。"""
    if span is None or inner is None:
        return False
    eps = max(float(tol.abs_tol), 1e-9)
    return span[0] <= inner[0] + eps and span[1] >= inner[1] - eps


def _validate_overlap_schema_and_ranges(
    ov: Mapping[str, Any],
    hv: Mapping[str, Any],
    primary: Mapping[str, Any] | None,
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[
    bool,
    set[str],
    tuple[float, float] | None,
    tuple[float, float] | None,
    tuple[float, float] | None,
    tuple[float, float] | None,
]:
    """强校验 overlap 必需字段非空，并由实际 timestamps 独立核验拟合/留出时间范围与跨度。"""
    ok = True
    required_bools = (
        "independent_runs",
        "same_source_stream",
        "overlap_detected",
        "leakage_detected",
    )
    for bkey in required_bools:
        if not isinstance(ov.get(bkey), bool):
            ok = fail_check(
                checks, mismatches, f"{prefix}.overlap.{bkey}", "gate", f"overlap.{bkey} 非布尔。"
            )
    scope = ov.get("overlap_scope")
    if not isinstance(scope, str) or scope not in VALID_OVERLAP_SCOPES:
        ok = fail_check(
            checks, mismatches, f"{prefix}.overlap.scope", "gate", f"overlap_scope 非法：{scope!r}"
        )
    summary = ov.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        ok = fail_check(
            checks, mismatches, f"{prefix}.overlap.summary", "gate", "overlap.summary 缺失或为空。"
        )
    raw_reasons = ov.get("reasons")
    if not isinstance(raw_reasons, Sequence) or isinstance(raw_reasons, (str, bytes)):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.reasons",
            "gate",
            "overlap.reasons 缺失或非列表。",
        )
        reasons_set: set[str] = set()
    else:
        reasons_set = {str(r) for r in raw_reasons if str(r).strip()}

    true_fit = _range_from_timestamps_field(primary)
    true_val = _range_from_timestamps_field(hv)
    hv_fit = _parse_interval(hv.get("fit_time_range"))
    hv_val = _parse_interval(hv.get("validation_time_range"))
    ov_fit = _parse_interval(ov.get("fit_time_range"))
    ov_val = _parse_interval(ov.get("validation_time_range"))
    ov_fit_span = _parse_interval(ov.get("fit_effective_span"))
    ov_val_span = _parse_interval(ov.get("validation_effective_span"))

    if true_fit is None or hv_fit is None or not _intervals_close(hv_fit, true_fit, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.true_fit_range",
            "gate",
            f"holdout.fit_time_range ({hv_fit}) 缺失或与拟合 timestamps 范围 ({true_fit}) 不一致。",
        )
    if true_val is None or hv_val is None or not _intervals_close(hv_val, true_val, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.true_val_range",
            "gate",
            f"holdout.validation_time_range ({hv_val}) 缺失或与留出 timestamps 范围 "
            f"({true_val}) 不一致。",
        )
    if ov_fit is None or not _intervals_close(ov_fit, hv_fit, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.fit_time_range",
            "gate",
            f"overlap.fit_time_range ({ov_fit}) 缺失或与 holdout.fit_time_range "
            f"({hv_fit}) 不一致。",
        )
    if ov_val is None or not _intervals_close(ov_val, hv_val, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.validation_time_range",
            "gate",
            f"overlap.validation_time_range ({ov_val}) 缺失或与 holdout.validation_time_range "
            f"({hv_val}) 不一致。",
        )
    if not _span_covers_range(ov_fit_span, true_fit, tol) or not _span_covers_range(
        ov_val_span, true_val, tol
    ):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.effective_spans",
            "gate",
            "overlap 缺少非空且覆盖真实时间戳范围的 fit_effective_span / "
            "validation_effective_span。",
        )
    raw_interval = ov.get("overlap_interval")
    if raw_interval is not None and _parse_interval(raw_interval) is None:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.interval_format",
            "gate",
            f"overlap.overlap_interval 格式非法：{raw_interval!r}。",
        )
    return (ok, reasons_set, true_fit, true_val, ov_fit_span, ov_val_span)


def _check_nonempty_session_dict(
    sess: object,
    check_id: str,
    label: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> Mapping[str, Any] | None:
    """校验会话字典存在且含非空字符串 session_id/source_id/source_kind。"""
    if not isinstance(sess, Mapping):
        fail_check(checks, mismatches, check_id, "gate", f"{label} 缺失或非字典。")
        return None
    for skey in ("session_id", "source_id", "source_kind"):
        val = sess.get(skey)
        if not isinstance(val, str) or not val.strip():
            fail_check(
                checks,
                mismatches,
                f"{check_id}.{skey}",
                "gate",
                f"{label}.{skey} 缺失或为空。",
            )
            return None
    return sess


def _verify_fit_session_sync(
    hv: Mapping[str, Any],
    primary: Mapping[str, Any],
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验 holdout.fit_session、validation_session 与主拟合块 session 均存在且一致。"""
    hv_fs = _check_nonempty_session_dict(
        hv.get("fit_session"),
        f"{prefix}.overlap.fit_session",
        "holdout.fit_session",
        checks,
        mismatches,
    )
    pri_s = _check_nonempty_session_dict(
        primary.get("session"),
        f"{prefix}.overlap.primary_session",
        "主拟合块 session",
        checks,
        mismatches,
    )
    hv_vs = _check_nonempty_session_dict(
        hv.get("validation_session"),
        f"{prefix}.overlap.validation_session",
        "holdout.validation_session",
        checks,
        mismatches,
    )
    if hv_fs is None or pri_s is None or hv_vs is None:
        return False
    ok = True
    for skey in ("session_id", "source_id", "source_kind"):
        if hv_fs.get(skey) != pri_s.get(skey):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.fit_session.{skey}",
                "gate",
                f"holdout.fit_session.{skey} 与主拟合块 session.{skey} 不一致。",
            )
    return ok


def _verify_hv_matches_primary_fit(
    hv: Mapping[str, Any],
    primary: Mapping[str, Any] | None,
    true_fit: tuple[float, float] | None,
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验 holdout 顶层与主拟合块溯源字段非空且严格一致，禁止置空或伪造。"""
    if not isinstance(primary, Mapping):
        return fail_check(
            checks, mismatches, f"{prefix}.overlap.primary_missing", "gate", "缺少主拟合块数据。"
        )
    ok = True
    nonempty_pairs = (
        ("fit_run_id", "run_id"),
        ("fit_io_validation_id", "io_validation_id"),
        ("fit_window_snapshot_id", "window_snapshot_id"),
        ("fit_source_ref", "source_ref"),
    )
    for hv_key, pri_key in nonempty_pairs:
        hv_v = hv.get(hv_key)
        pri_v = primary.get(pri_key)
        if not isinstance(hv_v, str) or not hv_v.strip() or hv_v != pri_v:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.{hv_key}_sync",
                "gate",
                f"holdout.{hv_key} ({hv_v!r}) 缺失或与主拟合块 {pri_key} ({pri_v!r}) 不一致。",
            )
    for val_key in (
        "run_id",
        "validation_io_id",
        "validation_window_snapshot_id",
        "validation_source_ref",
    ):
        v = hv.get(val_key)
        if not isinstance(v, str) or not v.strip():
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.{val_key}_present",
                "gate",
                f"holdout.{val_key} 缺失或为空。",
            )
    if hv.get("fit_dataset_id") != primary.get("dataset_id"):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.fit_dataset_id_sync",
            "gate",
            f"holdout.fit_dataset_id ({hv.get('fit_dataset_id')!r}) 与主拟合块 dataset_id "
            f"({primary.get('dataset_id')!r}) 不一致。",
        )
    pri_r = _parse_interval(primary.get("time_range"))
    if pri_r is None or not _intervals_close(pri_r, true_fit, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.primary_time_range",
            "gate",
            f"主拟合块 time_range ({pri_r}) 缺失或与实际 timestamps 范围 ({true_fit}) 不一致。",
        )
    return _verify_fit_session_sync(hv, primary, prefix, checks, mismatches) and ok


def _infer_same_stream_and_overlap(
    hv: Mapping[str, Any],
    true_fit: tuple[float, float] | None,
    true_val: tuple[float, float] | None,
    ov_fit_span: tuple[float, float] | None,
    ov_val_span: tuple[float, float] | None,
) -> tuple[bool, bool, bool]:
    """直接从 holdout 非空顶层溯源与真实时间戳范围独立推导同流与重叠。"""
    fit_run = hv.get("fit_run_id")
    val_run = hv.get("run_id")
    indep_runs = (fit_run != val_run) if (fit_run is not None and val_run is not None) else True
    same_io = (
        isinstance(hv.get("fit_io_validation_id"), str)
        and hv.get("fit_io_validation_id") == hv.get("validation_io_id")
    )
    same_win = (
        isinstance(hv.get("fit_window_snapshot_id"), str)
        and hv.get("fit_window_snapshot_id") == hv.get("validation_window_snapshot_id")
    )
    fit_ds = hv.get("fit_dataset_id")
    val_ds = hv.get("validation_dataset_id")
    same_ds = fit_ds is not None and val_ds is not None and fit_ds == val_ds

    fs = hv.get("fit_session") if isinstance(hv.get("fit_session"), Mapping) else {}
    vs = hv.get("validation_session") if isinstance(hv.get("validation_session"), Mapping) else {}
    same_sess = (
        fs.get("session_id") is not None
        and fs.get("session_id") == vs.get("session_id")
        and fs.get("source_id") == vs.get("source_id")
    )
    both_rec = fs.get("source_kind") == "recording" and vs.get("source_kind") == "recording"
    f_ref = str(hv.get("fit_source_ref") or "").strip()
    v_ref = str(hv.get("validation_source_ref") or "").strip()
    same_ref = bool(f_ref) and f_ref == v_ref and (
        both_rec or fs.get("session_id") == vs.get("session_id")
    )
    same_rec_src = (
        both_rec and fs.get("source_id") is not None and fs.get("source_id") == vs.get("source_id")
    )
    same_stream = (
        same_io
        or same_win
        or (not indep_runs)
        or same_ds
        or same_sess
        or same_ref
        or same_rec_src
    )

    hv_fit_r = _parse_interval(hv.get("fit_time_range"))
    hv_val_r = _parse_interval(hv.get("validation_time_range"))
    ranges_hit = (
        _intervals_overlap(true_fit, true_val)
        or _intervals_overlap(hv_fit_r, hv_val_r)
        or _intervals_overlap(ov_fit_span, ov_val_span)
    )
    inferred_ov = same_io or same_win or (same_stream and ranges_hit)
    return (indep_runs, same_stream, inferred_ov)


def _interval_intersection(
    a: tuple[float, float] | None,
    b: tuple[float, float] | None,
) -> tuple[float, float] | None:
    """计算两个闭区间的交集，不相交返回 None。"""
    if a is None or b is None:
        return None
    lo = max(a[0], b[0])
    hi = min(a[1], b[1])
    return (lo, hi) if lo <= hi else None


def _has_duplicate_measured_series(
    primary: Mapping[str, Any] | None,
    hv: Mapping[str, Any],
) -> bool:
    """检测拟合与留出的实测时间轴与输出数组是否完全重合（抵御全字段溯源改写）。"""
    if not isinstance(primary, Mapping):
        return False
    p_ts = to_float_array(primary.get("timestamps"))
    v_ts = to_float_array(hv.get("timestamps"))
    p_y = to_float_array(primary.get("measured_output"))
    v_y = to_float_array(hv.get("measured_output"))
    if p_ts is None or v_ts is None or p_y is None or v_y is None:
        return False
    if p_ts.size < 2 or p_ts.shape != v_ts.shape or p_y.shape != v_y.shape:
        return False
    return bool(
        np.allclose(p_ts, v_ts, rtol=1e-9, atol=1e-9)
        and np.allclose(p_y, v_y, rtol=1e-9, atol=1e-9)
    )


def _find_input_ref_by_role(payload: Mapping[str, Any], role: str) -> Mapping[str, Any] | None:
    """从 reproducibility.input_refs 中按 role 查找对应输入溯源记录。"""
    repro = payload.get("reproducibility")
    refs = repro.get("input_refs") if isinstance(repro, Mapping) else None
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return None
    for item in refs:
        if isinstance(item, Mapping) and item.get("role") == role:
            return item
    return None


def _verify_input_ref_matches_holdout(
    payload: Mapping[str, Any],
    hv: Mapping[str, Any],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 reproducibility.input_refs 中的留出记录与 holdout_validation 溯源一致。"""
    role = (
        "free_decay_holdout"
        if payload.get("report_kind") == "damping_analysis"
        else "first_order_holdout"
    )
    ref = _find_input_ref_by_role(payload, role)
    if ref is None:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.input_ref_missing",
            "gate",
            f"reproducibility.input_refs 缺少 {role} 留出输入溯源记录。",
        )
    vs = hv.get("validation_session") if isinstance(hv.get("validation_session"), Mapping) else {}
    pairs = (
        ("dataset_id", hv.get("validation_dataset_id")),
        ("source_ref", hv.get("validation_source_ref")),
        ("source_id", vs.get("source_id")),
        ("source_kind", vs.get("source_kind")),
        ("session_id", vs.get("session_id")),
        ("firmware", vs.get("firmware")),
    )
    ok = True
    for rkey, hv_val in pairs:
        if ref.get(rkey) != hv_val:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.input_ref.{rkey}",
                "gate",
                f"input_refs[{role}].{rkey} ({ref.get(rkey)!r}) 与 holdout 留出溯源 "
                f"({hv_val!r}) 不一致。",
            )
    ref_r = _parse_interval(ref.get("time_range"))
    hv_r = _parse_interval(hv.get("validation_time_range"))
    if not _intervals_close(ref_r, hv_r, tol):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.input_ref.time_range",
            "gate",
            f"input_refs[{role}].time_range ({ref_r}) 与 holdout.validation_time_range "
            f"({hv_r}) 不一致。",
        )
    return ok


def _verify_first_order_input_summary_sync(
    payload: Mapping[str, Any],
    hv: Mapping[str, Any],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对一阶 PID 报告 input_summary 的留出溯源字段与 holdout_validation 一致。"""
    inp = payload.get("input_summary")
    if not isinstance(inp, Mapping):
        return fail_check(
            checks, mismatches, f"{prefix}.overlap.input_summary", "gate", "缺少 input_summary。"
        )
    vs = hv.get("validation_session") if isinstance(hv.get("validation_session"), Mapping) else {}
    ok = True
    for ikey, hv_val in (
        ("validation_run_id", hv.get("run_id")),
        ("validation_dataset_id", hv.get("validation_dataset_id")),
        ("validation_session_id", vs.get("session_id")),
    ):
        if inp.get(ikey) != hv_val:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.input_summary.{ikey}",
                "gate",
                f"input_summary.{ikey} ({inp.get(ikey)!r}) 与 holdout ({hv_val!r}) 不一致。",
            )
    if not _intervals_close(
        _parse_interval(inp.get("validation_time_range")),
        _parse_interval(hv.get("validation_time_range")),
        tol,
    ):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.input_summary.validation_time_range",
            "gate",
            "input_summary.validation_time_range 与 holdout.validation_time_range 不一致。",
        )
    return ok


def _verify_first_order_quality_summary_sync(
    payload: Mapping[str, Any],
    ov: Mapping[str, Any],
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对一阶 PID 报告 quality_summary 的重叠/泄漏布尔与 overlap 块一致。"""
    qual = payload.get("quality_summary")
    if not isinstance(qual, Mapping):
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.quality_summary",
            "gate",
            "缺少 quality_summary。",
        )
    ok = True
    for qkey in ("overlap_detected", "leakage_detected"):
        if qual.get(qkey) is not (ov.get(qkey) is True):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.quality_summary.{qkey}",
                "gate",
                f"quality_summary.{qkey} ({qual.get(qkey)!r}) 与 overlap.{qkey} "
                f"({ov.get(qkey)!r}) 不一致。",
            )
    return ok


def _verify_holdout_summary_and_manifest_sync(
    payload: Mapping[str, Any] | None,
    hv: Mapping[str, Any],
    ov: Mapping[str, Any],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """交叉核对 holdout 留出溯源与顶层 input_summary、quality_summary 及 reproducibility。"""
    if not isinstance(payload, Mapping):
        return True
    ok = True
    repro = payload.get("reproducibility")
    run_ids = repro.get("run_ids") if isinstance(repro, Mapping) else None
    if not isinstance(run_ids, Mapping) or run_ids.get("validation_run_id") != hv.get("run_id"):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.manifest_val_run_id",
            "gate",
            "reproducibility.run_ids.validation_run_id 与 holdout.run_id 不一致。",
        )

    ok = _verify_input_ref_matches_holdout(payload, hv, prefix, tol, checks, mismatches) and ok
    if payload.get("report_kind") != "first_order_pid_comparison":
        return ok
    ok = _verify_first_order_input_summary_sync(payload, hv, prefix, tol, checks, mismatches) and ok
    ok = _verify_first_order_quality_summary_sync(payload, ov, prefix, checks, mismatches) and ok
    return ok


def _verify_overlap_interval_numeric(
    ov: Mapping[str, Any],
    true_fit: tuple[float, float] | None,
    true_val: tuple[float, float] | None,
    ov_fit_span: tuple[float, float] | None,
    ov_val_span: tuple[float, float] | None,
    *,
    inferred_ov: bool,
    ov_det: bool,
    scope: str,
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 overlap.overlap_interval 数值与真实拟合/留出区间交集在容差内一致。"""
    parsed_iv = _parse_interval(ov.get("overlap_interval"))
    if not ov_det:
        if parsed_iv is not None:
            return fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.interval_unexpected",
                "gate",
                f"overlap_detected=False 但 overlap_interval 非空：{parsed_iv}。",
            )
        return True
    if inferred_ov and parsed_iv is None:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.interval_missing",
            "gate",
            "存在推导重叠区间但 overlap.overlap_interval 为空。",
        )
    if parsed_iv is None:
        return True
    if scope == "duplicate_samples":
        if not _span_covers_range(true_val, parsed_iv, tol):
            return fail_check(
                checks,
                mismatches,
                f"{prefix}.overlap.interval_dup_bounds",
                "gate",
                f"duplicate_samples 的 overlap_interval ({parsed_iv}) 超出留出真实范围 "
                f"({true_val})。",
            )
        return True
    aligned_ix = _interval_intersection(true_fit, true_val)
    span_ix = _interval_intersection(ov_fit_span, ov_val_span)
    matches_ix = (aligned_ix is not None and _intervals_close(parsed_iv, aligned_ix, tol)) or (
        span_ix is not None and _intervals_close(parsed_iv, span_ix, tol)
    )
    if not matches_ix:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.interval_value",
            "gate",
            f"overlap.overlap_interval ({parsed_iv}) 与真实区间交集 "
            f"(aligned={aligned_ix}, span={span_ix}) 不一致。",
        )
    return True


def verify_holdout_overlap_consistency(
    hv: Mapping[str, Any],
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    primary: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
    tol: ReplayToleranceConfig | None = None,
) -> tuple[bool, bool]:
    """独立从实际 timestamps、主拟合块、顶层清单与实测数组推导重叠与泄漏。"""
    eff_tol = tol if tol is not None else ReplayToleranceConfig()
    ov = hv.get("overlap")
    if not isinstance(ov, Mapping):
        fail_check(checks, mismatches, f"{prefix}.overlap.missing", "gate", "缺少 overlap 对象。")
        return (False, True)

    ok, reasons_set, true_fit, true_val, ov_fit_span, ov_val_span = (
        _validate_overlap_schema_and_ranges(ov, hv, primary, prefix, eff_tol, checks, mismatches)
    )
    ok = (
        _verify_hv_matches_primary_fit(hv, primary, true_fit, prefix, eff_tol, checks, mismatches)
        and ok
    )
    ok = (
        _verify_holdout_summary_and_manifest_sync(
            payload, hv, ov, prefix, eff_tol, checks, mismatches
        )
        and ok
    )

    indep_runs, inferred_stream, inferred_ov = _infer_same_stream_and_overlap(
        hv, true_fit, true_val, ov_fit_span, ov_val_span
    )
    dup_series = _has_duplicate_measured_series(primary, hv)
    if dup_series:
        inferred_stream = True
        inferred_ov = True

    if isinstance(ov.get("independent_runs"), bool) and ov["independent_runs"] != indep_runs:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.independent_runs_sync",
            "gate",
            f"overlap.independent_runs ({ov['independent_runs']}) 与 run_id 推导 "
            f"({indep_runs}) 不一致。",
        )
    if inferred_stream and ov.get("same_source_stream") is not True:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.same_source_stream_sync",
            "gate",
            "顶层溯源或重复实测序列指示拟合与留出同源，但 overlap.same_source_stream=False。",
        )

    ov_det = ov.get("overlap_detected") is True
    leak_det = ov.get("leakage_detected") is True
    if ov_det and not leak_det:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.bool_sync",
            "gate",
            "overlap_detected=True 时 leakage_detected 必须同步为 True。",
        )

    scope = str(ov.get("overlap_scope") or "none")
    has_ov_evidence = (
        ov.get("overlap_interval") is not None
        or inferred_ov
        or bool(reasons_set & _OVERLAP_REASON_TOKENS)
    )
    has_leak_evidence = has_ov_evidence or bool(reasons_set) or scope not in ("", "none")

    if has_ov_evidence and not ov_det:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.contradicted",
            "gate",
            "真实时间戳/实测序列/溯源证据指示区间重叠或同窗复用，但 overlap_detected=False。",
        )
    if has_leak_evidence and not leak_det:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.leakage_contradicted",
            "gate",
            "真实时间戳/实测序列/溯源/范围证据指示数据泄漏，但 leakage_detected=False。",
        )
    ok = (
        _verify_overlap_interval_numeric(
            ov,
            true_fit,
            true_val,
            ov_fit_span,
            ov_val_span,
            inferred_ov=inferred_ov,
            ov_det=ov_det,
            scope=scope,
            prefix=prefix,
            tol=eff_tol,
            checks=checks,
            mismatches=mismatches,
        )
        and ok
    )

    blocked = ov_det or leak_det or has_leak_evidence
    if blocked and (hv.get("status") == "validated" or hv.get("ready_for_tuning")):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.blocked_gate",
            "gate",
            "存在重叠或泄漏证据，严禁声明 status='validated' 或 ready_for_tuning=True。",
        )
    return (ok, blocked)


def verify_holdout_thresholds_and_gate(
    hv: Mapping[str, Any],
    calc: Mapping[str, float | None],
    score_y_meas: np.ndarray,
    score_y_pred: np.ndarray,
    *,
    prefix: str,
    is_first_order: bool,
    top_ready: bool | None,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    primary: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> bool:
    """全面核验留出验证阈值、threshold_checks、overlap、dynamic_evidence 与门禁自洽性。"""
    thresholds = _validate_thresholds_schema(hv.get("thresholds"), prefix, checks, mismatches)
    if thresholds is None:
        return False

    expected_map, count_ok = _evaluate_thresholds_expected(
        thresholds, calc, int(score_y_meas.size)
    )
    ok = _verify_threshold_checks_entries(
        hv, expected_map, calc, prefix, tol, checks, mismatches
    )

    ov_ok, overlap_blocked = verify_holdout_overlap_consistency(
        hv, prefix, checks, mismatches, primary=primary, payload=payload, tol=tol
    )
    ok = ok and ov_ok

    dyn_ok, dyn_passed = _verify_dynamic_evidence_block(
        hv, score_y_meas, score_y_pred, thresholds, prefix, tol, checks, mismatches
    )
    ok = ok and dyn_ok

    all_thresh_pass = count_ok and all(flag for flag, _lim in expected_map.values())
    can_validate = all_thresh_pass and (not overlap_blocked) and dyn_passed
    hv_status = str(hv.get("status") or "")
    hv_ready = bool(hv.get("ready_for_tuning", False))

    if not can_validate and hv_status == "validated":
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.status_gate",
            "gate",
            "留出阈值、重叠/泄漏或动态证据未通过，报告却声明 status='validated'。",
        )
    if not can_validate and hv_ready:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.ready_gate",
            "gate",
            "留出验证未通过门禁条件，报告却声明 ready_for_tuning=True。",
        )
    if not is_first_order and hv_ready:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.free_decay_gate",
            "gate",
            "自由衰减留出验证严禁设置 ready_for_tuning=True。",
        )
    if is_first_order and top_ready is not None and top_ready != hv_ready:
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.top_ready_sync",
            "gate",
            f"顶层 model_ready_for_tuning ({top_ready}) 与 "
            f"holdout.ready_for_tuning ({hv_ready}) 不一致。",
        )
    if ok:
        checks.append(
            ReportVerificationCheck(
                f"{prefix}.threshold_gate",
                "gate",
                True,
                f"留出阈值、重叠与动态证据门禁自洽校验通过（can_validate={can_validate}）。",
            )
        )
    return ok


def _verify_model_dicts_equal(
    expected: Mapping[str, Any] | None,
    observed: Mapping[str, Any] | None,
    *,
    num_keys: Sequence[str],
    str_keys: Sequence[str],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对两处同链路模型字典的数值参数与单位字段严格一致。"""
    if expected is None and observed is None:
        return True
    if not isinstance(expected, Mapping) or not isinstance(observed, Mapping):
        return fail_check(
            checks, mismatches, f"{prefix}.model_present", "lineage", "链路模型缺失。"
        )
    ok = True
    for k in num_keys:
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"{prefix}.model.{k}",
                category="lineage",
                expected=observed.get(k),
                observed=expected.get(k),
                tol=tol,
            )
            and ok
        )
    for k in str_keys:
        if observed.get(k) != expected.get(k):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.model.{k}",
                "lineage",
                f"链路模型字段 {k} 不一致"
                f"（期望={expected.get(k)!r}，实际={observed.get(k)!r}）。",
            )
    return ok


def _check_id_match(
    actual: object,
    expected: object,
    check_id: str,
    label: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对两个同链路溯源标识字符串完全相等且非空。"""
    if not actual or actual != expected:
        return fail_check(
            checks,
            mismatches,
            check_id,
            "lineage",
            f"{label} 链路不一致（期望={expected!r}，实际={actual!r}）。",
        )
    return True


def verify_damping_chain_provenance(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对阻尼报告 estimation 与可选 holdout_validation 的同链路 ID 与模型一致性。"""
    est = payload.get("estimation")
    hv = payload.get("holdout_validation")
    if not isinstance(est, Mapping) or not isinstance(hv, Mapping):
        return True
    ok = True
    ok = (
        _check_id_match(
            hv.get("identification_id"),
            est.get("estimation_id"),
            "lineage.damping.estimation_id",
            "holdout.identification_id",
            checks,
            mismatches,
        )
        and ok
    )
    ok = (
        _check_id_match(
            hv.get("fit_run_id"),
            est.get("run_id"),
            "lineage.damping.fit_run_id",
            "holdout.fit_run_id",
            checks,
            mismatches,
        )
        and ok
    )
    if hv.get("model_kind") != "free_decay_damping":
        ok = fail_check(
            checks,
            mismatches,
            "lineage.damping.model_kind",
            "lineage",
            f"阻尼留出验证 model_kind 应为 'free_decay_damping'，实际为 {hv.get('model_kind')!r}。",
        )
    if est.get("model") is not None or hv.get("model") is not None:
        ok = (
            _verify_model_dicts_equal(
                est.get("model"),
                hv.get("model"),
                num_keys=(
                    "damping_ratio",
                    "decay_rate",
                    "damped_angular_frequency",
                    "natural_angular_frequency",
                    "amplitude",
                    "phase",
                    "equilibrium_offset",
                    "reference_time",
                ),
                str_keys=("output_unit", "time_unit", "frequency_unit"),
                prefix="lineage.damping.holdout",
                tol=tol,
                checks=checks,
                mismatches=mismatches,
            )
            and ok
        )
    return ok


def _verify_pid_sim_lineage(
    sim_raw: Mapping[str, Any],
    ident: Mapping[str, Any],
    hv: Mapping[str, Any] | None,
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对单条 PID 仿真记录与顶层一阶辨识及留出验证的 ID、门禁状态与模型一致。"""
    ok = True
    ok = (
        _check_id_match(
            sim_raw.get("identification_id"),
            ident.get("identification_id"),
            f"{prefix}.identification_id",
            f"{prefix}.identification_id",
            checks,
            mismatches,
        )
        and ok
    )
    ok = (
        _check_id_match(
            sim_raw.get("fit_run_id"),
            ident.get("run_id"),
            f"{prefix}.fit_run_id",
            f"{prefix}.fit_run_id",
            checks,
            mismatches,
        )
        and ok
    )
    if isinstance(hv, Mapping):
        ok = (
            _check_id_match(
                sim_raw.get("model_validation_id"),
                hv.get("validation_id"),
                f"{prefix}.model_validation_id",
                f"{prefix}.model_validation_id",
                checks,
                mismatches,
            )
            and ok
        )
        ok = (
            _check_id_match(
                sim_raw.get("validation_run_id"),
                hv.get("run_id"),
                f"{prefix}.validation_run_id",
                f"{prefix}.validation_run_id",
                checks,
                mismatches,
            )
            and ok
        )
        if sim_raw.get("model_status") != hv.get("status"):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.model_status",
                "lineage",
                f"{prefix}.model_status 与留出验证 status 不一致。",
            )
        if bool(sim_raw.get("model_ready_for_tuning")) != bool(hv.get("ready_for_tuning")):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.model_ready_for_tuning",
                "lineage",
                f"{prefix}.model_ready_for_tuning 与留出验证不一致。",
            )
    if sim_raw.get("status") == "completed":
        ok = (
            _verify_model_dicts_equal(
                ident.get("model"),
                sim_raw.get("model"),
                num_keys=(
                    "gain",
                    "time_constant",
                    "baseline_input",
                    "baseline_output",
                    "steady_state_offset",
                    "initial_output",
                ),
                str_keys=(
                    "gain_unit",
                    "time_constant_unit",
                    "input_unit",
                    "output_unit",
                    "time_unit",
                ),
                prefix=prefix,
                tol=tol,
                checks=checks,
                mismatches=mismatches,
            )
            and ok
        )
    return ok


def _verify_tuning_candidates_lineage(
    tuning: Mapping[str, Any],
    ident: Mapping[str, Any],
    hv: Mapping[str, Any] | None,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 pid_tuning 内部基线与全部候选仿真记录的同链路溯源标识与模型一致。"""
    ok = _verify_pid_sim_lineage(
        tuning, ident, hv, "lineage.pid_tuning", tol, checks, mismatches
    )
    b_entry = tuning.get("baseline")
    if isinstance(b_entry, Mapping) and isinstance(b_entry.get("simulation"), Mapping):
        ok = (
            _verify_pid_sim_lineage(
                b_entry["simulation"],
                ident,
                hv,
                "lineage.pid_tuning.baseline",
                tol,
                checks,
                mismatches,
            )
            and ok
        )
    raw_cands = tuning.get("candidates")
    if not isinstance(raw_cands, Sequence):
        return ok
    for idx, item in enumerate(raw_cands):
        if isinstance(item, Mapping) and isinstance(item.get("simulation"), Mapping):
            cid = str(item.get("candidate_id") or f"cand_{idx}")
            ok = (
                _verify_pid_sim_lineage(
                    item["simulation"],
                    ident,
                    hv,
                    f"lineage.pid_tuning.{cid}",
                    tol,
                    checks,
                    mismatches,
                )
                and ok
            )
    return ok


def verify_first_order_chain_provenance(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对一阶 PID 报告全链路 identification -> holdout -> baseline/tuning -> 各仿真一致性。"""
    ident = payload.get("identification")
    if not isinstance(ident, Mapping):
        return False
    hv_raw = payload.get("holdout_validation")
    hv = hv_raw if isinstance(hv_raw, Mapping) else None
    ok = True

    if hv is not None:
        ok = (
            _check_id_match(
                hv.get("identification_id"),
                ident.get("identification_id"),
                "lineage.holdout.identification_id",
                "holdout.identification_id",
                checks,
                mismatches,
            )
            and ok
        )
        ok = (
            _check_id_match(
                hv.get("fit_run_id"),
                ident.get("run_id"),
                "lineage.holdout.fit_run_id",
                "holdout.fit_run_id",
                checks,
                mismatches,
            )
            and ok
        )
        if hv.get("model_kind") != "first_order_io":
            ok = fail_check(
                checks,
                mismatches,
                "lineage.holdout.model_kind",
                "lineage",
                f"一阶留出验证 model_kind 非法：{hv.get('model_kind')!r}。",
            )
        if ident.get("model") is not None or hv.get("model") is not None:
            ok = (
                _verify_model_dicts_equal(
                    ident.get("model"),
                    hv.get("model"),
                    num_keys=(
                        "gain",
                        "time_constant",
                        "baseline_input",
                        "baseline_output",
                        "steady_state_offset",
                        "initial_output",
                    ),
                    str_keys=(
                        "gain_unit",
                        "time_constant_unit",
                        "input_unit",
                        "output_unit",
                        "time_unit",
                    ),
                    prefix="lineage.holdout",
                    tol=tol,
                    checks=checks,
                    mismatches=mismatches,
                )
                and ok
            )

    base = payload.get("pid_baseline")
    if isinstance(base, Mapping):
        ok = (
            _verify_pid_sim_lineage(
                base, ident, hv, "lineage.pid_baseline", tol, checks, mismatches
            )
            and ok
        )

    tuning = payload.get("pid_tuning")
    if isinstance(tuning, Mapping):
        ok = _verify_tuning_candidates_lineage(tuning, ident, hv, tol, checks, mismatches) and ok
    return ok


def verify_damping_physical_damping(
    est: Mapping[str, Any],
    model_raw: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """调用公开 evaluate_physical_damping 独立复算有量纲阻尼系数、刚度与拒绝原因。"""
    unc_raw = est.get("uncertainty")
    if not isinstance(unc_raw, Mapping):
        return fail_check(
            checks, mismatches, "damping.uncertainty", "metrics", "可辨识阻尼报告缺少 uncertainty。"
        )
    cfg = est.get("config") if isinstance(est.get("config"), Mapping) else {}
    raw_c = cfg.get("physical_constraints")
    constraints = (
        PhysicalConstraints(
            coordinate_kind=raw_c.get("coordinate_kind", "unknown"),
            inertia_value=raw_c.get("inertia_value"),
            inertia_unit=raw_c.get("inertia_unit"),
            inertia_std_error=raw_c.get("inertia_std_error"),
            calibrated=bool(raw_c.get("calibrated", False)),
            coordinate_calibrated=bool(raw_c.get("coordinate_calibrated", False)),
            evidence=raw_c.get("evidence"),
        )
        if isinstance(raw_c, Mapping)
        else None
    )
    ci_z = unc_raw["damping_ratio_ci_95"]
    ci_fd = unc_raw["damped_frequency_ci_95"]
    ci_fn = unc_raw["natural_frequency_ci_95"]
    expected_phys, expected_reasons, _notes = evaluate_physical_damping(
        model=DampingModel(
            damping_ratio=float(model_raw["damping_ratio"]),
            damping_ratio_unit=str(model_raw["damping_ratio_unit"]),
            decay_rate=float(model_raw["decay_rate"]),
            decay_rate_unit=str(model_raw["decay_rate_unit"]),
            damped_angular_frequency=float(model_raw["damped_angular_frequency"]),
            damped_frequency=float(model_raw["damped_frequency"]),
            natural_angular_frequency=float(model_raw["natural_angular_frequency"]),
            natural_frequency=float(model_raw["natural_frequency"]),
            frequency_unit=str(model_raw["frequency_unit"]),
            angular_frequency_unit=str(model_raw["angular_frequency_unit"]),
            amplitude=float(model_raw["amplitude"]),
            phase=float(model_raw["phase"]),
            equilibrium_offset=float(model_raw["equilibrium_offset"]),
            linear_drift_rate=float(model_raw.get("linear_drift_rate", 0.0)),
            linear_drift_unit=str(model_raw.get("linear_drift_unit", "")),
            reference_time=float(model_raw["reference_time"]),
            output_unit=str(model_raw["output_unit"]),
            time_unit=str(model_raw["time_unit"]),
        ),
        uncertainty=DampingUncertainty(
            damping_ratio_std_error=float(unc_raw["damping_ratio_std_error"]),
            decay_rate_std_error=float(unc_raw["decay_rate_std_error"]),
            damped_angular_frequency_std_error=float(unc_raw["damped_angular_frequency_std_error"]),
            damped_frequency_std_error=float(unc_raw["damped_frequency_std_error"]),
            natural_angular_frequency_std_error=float(
                unc_raw["natural_angular_frequency_std_error"]
            ),
            natural_frequency_std_error=float(unc_raw["natural_frequency_std_error"]),
            damping_ratio_ci_95=(float(ci_z[0]), float(ci_z[1])),
            damped_frequency_ci_95=(float(ci_fd[0]), float(ci_fd[1])),
            natural_frequency_ci_95=(float(ci_fn[0]), float(ci_fn[1])),
            residual_std=float(unc_raw["residual_std"]),
            jacobian_condition_number=float(unc_raw["jacobian_condition_number"]),
            degrees_of_freedom=int(unc_raw["degrees_of_freedom"]),
            basis=str(unc_raw["basis"]),
        ),
        output_unit=str(est.get("output_unit") or ""),
        time_unit=str(est.get("time_unit") or "s"),
        constraints=constraints,
    )
    rep_phys = est.get("physical_damping")
    rep_reasons = tuple(str(r) for r in (est.get("physical_damping_rejection_reasons") or ()))

    if expected_phys is None:
        ok = True
        if rep_phys is not None:
            ok = fail_check(
                checks,
                mismatches,
                "damping.physical.unexpected",
                "metrics",
                "物理约束不完备或未标定，报告却包含非空 physical_damping。",
            )
        if set(rep_reasons) != set(expected_reasons):
            ok = fail_check(
                checks,
                mismatches,
                "damping.physical.rejection_reasons",
                "metrics",
                f"物理阻尼拒绝原因不一致（报告={list(rep_reasons)}，复算={list(expected_reasons)}）。",
            )
        if ok:
            checks.append(
                ReportVerificationCheck(
                    "damping.physical_constraints",
                    "metrics",
                    True,
                    "物理约束缺失/未标定拒绝项与复算完全一致。",
                )
            )
        return ok

    if not isinstance(rep_phys, Mapping):
        return fail_check(
            checks,
            mismatches,
            "damping.physical.missing",
            "metrics",
            "已提供完备校准物理约束，但报告缺少 physical_damping 有量纲估计。",
        )

    ok = True
    if rep_reasons:
        ok = fail_check(
            checks,
            mismatches,
            "damping.physical.spurious_reasons",
            "metrics",
            f"物理约束完备时不应存在拒绝原因：{list(rep_reasons)}。",
        )
    for field_name in (
        "damping_coefficient",
        "damping_coefficient_std_error",
        "stiffness",
        "stiffness_std_error",
        "inertia_value_si",
    ):
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"damping.physical.{field_name}",
                category="metrics",
                expected=rep_phys.get(field_name),
                observed=getattr(expected_phys, field_name),
                tol=tol,
            )
            and ok
        )
    unit_keys = (
        "coordinate_kind",
        "damping_coefficient_unit",
        "stiffness_unit",
        "inertia_unit_si",
    )
    for unit_key in unit_keys:
        if rep_phys.get(unit_key) != getattr(expected_phys, unit_key):
            ok = fail_check(
                checks,
                mismatches,
                f"damping.physical.{unit_key}",
                "metrics",
                f"物理阻尼字段 {unit_key} 不一致（报告={rep_phys.get(unit_key)!r}，"
                f"复算={getattr(expected_phys, unit_key)!r}）。",
            )
    return ok


def verify_pid_entry_grid_and_resimulate(
    entry: Mapping[str, Any],
    sim: PIDSimulationResult,
    plant_model: FirstOrderModel | None,
    *,
    require_parameters_block: bool,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验候选参数块必含增益键，重建时间网格并重算 setpoint/output/control 全轨迹。"""
    cid = str(entry.get("candidate_id") or "candidate")
    ok = True
    params = entry.get("parameters")
    ctrl_raw = entry.get("controller")

    if require_parameters_block and not isinstance(params, Mapping):
        ok = fail_check(
            checks,
            mismatches,
            f"pid.{cid}.params.present",
            "metrics",
            f"候选 {cid} 缺少 parameters。",
        )
    if not isinstance(ctrl_raw, Mapping):
        ok = fail_check(
            checks,
            mismatches,
            f"pid.{cid}.ctrl.present",
            "metrics",
            f"候选 {cid} 缺少 controller。",
        )

    for gain_key in ("kp", "ki", "kd"):
        sim_val = getattr(sim.controller, gain_key)
        if require_parameters_block and isinstance(params, Mapping):
            ok = (
                record_numeric_check(
                    checks,
                    mismatches,
                    check_id=f"pid.{cid}.params.{gain_key}",
                    category="metrics",
                    expected=params.get(gain_key),
                    observed=sim_val,
                    tol=tol,
                )
                and ok
            )
        if isinstance(ctrl_raw, Mapping):
            ok = (
                record_numeric_check(
                    checks,
                    mismatches,
                    check_id=f"pid.{cid}.ctrl.{gain_key}",
                    category="metrics",
                    expected=ctrl_raw.get(gain_key),
                    observed=sim_val,
                    tol=tol,
                )
                and ok
            )

    use_model = plant_model or sim.model
    if sim.status != "completed" or use_model is None:
        return ok

    exp_ts, exp_step_idx, exp_duration, _grid_diags = resolve_pid_time_grid(
        sim.scenario, sim.controller
    )
    ok = (
        check_series_match(
            sim.timestamps.tolist() if sim.timestamps is not None else None,
            exp_ts,
            f"pid.{cid}.grid.timestamps",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    if sim.step_index != exp_step_idx:
        ok = fail_check(
            checks,
            mismatches,
            f"pid.{cid}.grid.step_index",
            "metrics",
            f"候选 {cid} step_index 不一致（报告={sim.step_index}，复算={exp_step_idx}）。",
        )
    if sim.sample_count != int(exp_ts.size):
        ok = fail_check(
            checks,
            mismatches,
            f"pid.{cid}.grid.sample_count",
            "metrics",
            f"候选 {cid} sample_count 不一致（报告={sim.sample_count}，复算={int(exp_ts.size)}）。",
        )
    ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"pid.{cid}.grid.effective_duration",
            category="metrics",
            expected=sim.effective_duration,
            observed=exp_duration,
            tol=tol,
        )
        and ok
    )
    ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"pid.{cid}.grid.effective_step_time",
            category="metrics",
            expected=sim.effective_step_time,
            observed=float(exp_ts[exp_step_idx]),
            tol=tol,
        )
        and ok
    )

    arrays, _resolved, _aw, overflow, _diags = resimulate_pid_closed_loop(
        model=use_model,
        controller=sim.controller,
        scenario=sim.scenario,
        initial_state=sim.initial_state_request,
        timestamps=exp_ts,
        step_index=exp_step_idx,
    )
    if overflow is not None:
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.resim_overflow",
            "metrics",
            f"候选 {cid} 独立闭环重算发生数值溢出（step={overflow}）。",
        )
    for trace_key in ("setpoint", "predicted_output", "control_output", "command_output"):
        rep_arr = getattr(sim, trace_key)
        raw_list = rep_arr.tolist() if rep_arr is not None else None
        ok = (
            check_series_match(
                raw_list,
                arrays[trace_key],
                f"pid.{cid}.resim.{trace_key}",
                tol,
                checks,
                mismatches,
                require_present=True,
            )
            and ok
        )
    return ok


def _check_config_pair(
    snap: Mapping[str, Any],
    snap_key: str,
    block_val: object,
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对可复算配置快照中的子项与报告正文对应配置块完全一致。"""
    if snap_key not in snap:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.{snap_key}.missing",
            "config_snapshot",
            f"reproducibility.config_snapshot 缺少必需配置键 {snap_key}。",
        )
    if snap[snap_key] != block_val:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.{snap_key}.mismatch",
            "config_snapshot",
            f"配置块与 reproducibility.config_snapshot.{snap_key} 不一致，疑似事后改写配置。",
        )
    return True


def verify_config_snapshot_consistency(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """交叉核对报告内各项配置块与 reproducibility.config_snapshot 严格一致。"""
    repro = payload.get("reproducibility")
    snap = repro.get("config_snapshot") if isinstance(repro, Mapping) else None
    if not isinstance(snap, Mapping):
        return fail_check(
            checks,
            mismatches,
            "config_snapshot.present",
            "config_snapshot",
            "缺少 reproducibility.config_snapshot，无法校验配置防篡改。",
        )

    hv = payload.get("holdout_validation")
    hv_thresh = hv.get("thresholds") if isinstance(hv, Mapping) else None
    ok = _check_config_pair(
        snap, "holdout_thresholds", hv_thresh, "config_snapshot", checks, mismatches
    )

    if payload.get("report_kind") == "damping_analysis":
        est = payload.get("estimation")
        est_cfg = est.get("config") if isinstance(est, Mapping) else None
        ok = (
            _check_config_pair(
                snap, "damping_config", est_cfg, "config_snapshot", checks, mismatches
            )
            and ok
        )
        return ok

    ident = payload.get("identification")
    id_cfg = ident.get("config") if isinstance(ident, Mapping) else None
    ok = (
        _check_config_pair(
            snap, "identification_config", id_cfg, "config_snapshot", checks, mismatches
        )
        and ok
    )

    tuning = payload.get("pid_tuning")
    t_map = tuning if isinstance(tuning, Mapping) else None
    pairs = (
        ("pid_hard_constraints", t_map.get("hard_constraints") if t_map else None),
        ("pid_objective_config", t_map.get("objective_config") if t_map else None),
        ("pid_search_config", t_map.get("search_config") if t_map else None),
    )
    for snap_key, block_val in pairs:
        ok = (
            _check_config_pair(snap, snap_key, block_val, "config_snapshot", checks, mismatches)
            and ok
        )
    if ok:
        checks.append(
            ReportVerificationCheck(
                "config_snapshot.consistency",
                "config_snapshot",
                True,
                "报告全部配置块与 reproducibility.config_snapshot 交叉校验一致。",
            )
        )
    return ok


def _check_numeric_mapping_match(
    reported: object,
    expected: Mapping[Any, float | None],
    prefix: str,
    category: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对报告数值字典的键集与逐项数值均与复算字典一致。"""
    if not isinstance(reported, Mapping):
        return fail_check(checks, mismatches, f"{prefix}.type", category, f"{prefix} 必须为字典。")
    rep_keys = {str(k) for k in reported}
    exp_keys = {str(k) for k in expected}
    if rep_keys != exp_keys:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.keys",
            category,
            f"{prefix} 键集不一致（报告={sorted(rep_keys)}，复算={sorted(exp_keys)}）。",
        )
    ok = True
    for k, exp_v in expected.items():
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"{prefix}.{k}",
                category=category,
                expected=reported.get(str(k)),
                observed=exp_v,
                tol=tol,
            )
            and ok
        )
    return ok


def _check_str_sequence_match(
    reported: object,
    expected: Sequence[str],
    check_id: str,
    category: str,
    label: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对报告字符串列表与复算序列完全一致。"""
    if not isinstance(reported, Sequence) or isinstance(reported, (str, bytes)):
        return fail_check(checks, mismatches, check_id, category, f"{label} 必须为列表。")
    rep_list = [str(x) for x in reported]
    exp_list = [str(x) for x in expected]
    if rep_list != exp_list:
        return fail_check(
            checks,
            mismatches,
            check_id,
            category,
            f"{label} 不一致（报告={rep_list!r}，复算={exp_list!r}）。",
        )
    return True


def _check_violations_match(
    reported: object,
    expected: Sequence[Mapping[str, Any]],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对约束违约列表的长度、字段文本及观测/限值与复算一致。"""
    if not isinstance(reported, Sequence) or isinstance(reported, (str, bytes)):
        return fail_check(
            checks, mismatches, f"{prefix}.type", "ranking", "constraint_violations 必须为列表。"
        )
    if len(reported) != len(expected):
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.len",
            "ranking",
            f"constraint_violations 数量不一致（报告={len(reported)}，复算={len(expected)}）。",
        )
    ok = True
    for idx, (rep_item, exp_item) in enumerate(zip(reported, expected, strict=True)):
        if not isinstance(rep_item, Mapping):
            ok = fail_check(
                checks, mismatches, f"{prefix}.{idx}", "ranking", f"违约项[{idx}]非字典。"
            )
            continue
        ok = _compare_single_violation(
            rep_item, exp_item, f"{prefix}.{idx}", tol, checks, mismatches
        ) and ok
    return ok


def _compare_violation_scalar(
    rep_v: object,
    exp_v: object,
    check_id: str,
    key: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """比对违约项中的单值字段（布尔、字符串、空值或有限数值）。"""
    if isinstance(exp_v, (bool, str)) or exp_v is None:
        same_type = (type(rep_v) is bool) == (type(exp_v) is bool)
        if not same_type or rep_v != exp_v:
            return fail_check(
                checks,
                mismatches,
                check_id,
                "ranking",
                f"违约项 {key} 不一致（报告={rep_v!r}，复算={exp_v!r}）。",
            )
        return True
    return record_numeric_check(
        checks,
        mismatches,
        check_id=check_id,
        category="ranking",
        expected=rep_v,
        observed=exp_v,
        tol=tol,
    )


def _compare_single_violation(
    rep_item: Mapping[str, Any],
    exp_item: Mapping[str, Any],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """比对单条硬约束违约字典的编码/指标/规则/单位/消息与观测/限值字段。"""
    ok = True
    for skey in ("code", "metric", "rule", "unit", "message"):
        if rep_item.get(skey) != exp_item.get(skey):
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.{skey}",
                "ranking",
                f"违约项 {skey} 不一致（报告={rep_item.get(skey)!r}，"
                f"复算={exp_item.get(skey)!r}）。",
            )
    for nkey in ("observed", "limit"):
        ok = (
            _compare_violation_scalar(
                rep_item.get(nkey),
                exp_item.get(nkey),
                f"{prefix}.{nkey}",
                nkey,
                tol,
                checks,
                mismatches,
            )
            and ok
        )
    return ok


def _verify_raw_tuning_entry_sync(
    raw_entry: Mapping[str, Any],
    recomp: Any,
    cid: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 pid_tuning 内候选条目自身字段与复算结果一致。"""
    ok = True
    if raw_entry.get("is_baseline") is not bool(recomp.is_baseline):
        ok = fail_check(
            checks, mismatches, f"pid.{cid}.entry.is_baseline", "ranking",
            f"pid_tuning.{cid}.is_baseline 不一致。",
        )
    if raw_entry.get("feasible") is not bool(recomp.feasible):
        ok = fail_check(
            checks, mismatches, f"pid.{cid}.entry.feasible", "ranking",
            f"pid_tuning.{cid}.feasible 不一致。",
        )
    if raw_entry.get("rank") != recomp.rank or (
        raw_entry.get("rank_with_baseline") != recomp.rank_with_baseline
    ):
        ok = fail_check(
            checks, mismatches, f"pid.{cid}.entry.rank", "ranking",
            f"pid_tuning.{cid}.rank 不一致。",
        )
    if raw_entry.get("beats_baseline") is not bool(recomp.beats_baseline):
        ok = fail_check(
            checks, mismatches, f"pid.{cid}.entry.beats_baseline", "ranking",
            f"pid_tuning.{cid}.beats_baseline 不一致。",
        )
    if raw_entry.get("improvement_summary") != recomp.improvement_summary:
        ok = fail_check(
            checks, mismatches, f"pid.{cid}.entry.improvement_summary", "ranking",
            f"pid_tuning.{cid}.improvement_summary 与复算不一致。",
        )
    ok = (
        _check_str_sequence_match(
            raw_entry.get("elimination_reasons"),
            recomp.elimination_reasons,
            f"pid.{cid}.entry.elimination_reasons",
            "ranking",
            f"pid_tuning.{cid}.elimination_reasons",
            checks,
            mismatches,
        )
        and ok
    )
    exp_viols = [v.to_dict() for v in recomp.constraint_violations]
    ok = (
        _check_violations_match(
            raw_entry.get("constraint_violations"),
            exp_viols,
            f"pid.{cid}.entry.constraint_violations",
            tol,
            checks,
            mismatches,
        )
        and ok
    )
    return ok


def _allowed_stages_for_strategy(strategy: object) -> frozenset[str]:
    """根据 search_config.strategy 返回非基线候选允许的生成阶段枚举集合。"""
    if strategy == "random_bounded":
        return frozenset({"random_bounded", "external"})
    if strategy == "latin_hypercube_local_refine":
        return frozenset({"imc_anchor", "lhs_explore", "local_refine", "external"})
    return VALID_CANDIDATE_GENERATION_STAGES - {"baseline"}


def _verify_single_stage_value(
    stage: object,
    *,
    cid: str,
    is_baseline: bool,
    strategy: object,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验单个候选的 generation_stage 属于合法枚举并与基线角色和搜索策略一致。"""
    if not isinstance(stage, str) or stage not in VALID_CANDIDATE_GENERATION_STAGES:
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.generation_stage.enum",
            "ranking",
            f"候选表 {cid} generation_stage 非法或缺失：{stage!r}。",
        )
    if is_baseline and stage != "baseline":
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.generation_stage.baseline",
            "ranking",
            f"基线候选表行 generation_stage 必须为 'baseline'，实际={stage!r}。",
        )
    if not is_baseline and stage not in _allowed_stages_for_strategy(strategy):
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.generation_stage.strategy",
            "ranking",
            f"非基线候选 {cid} generation_stage={stage!r} 与搜索策略 {strategy!r} 不符。",
        )
    return True


def _verify_single_order_value(
    order: object,
    *,
    cid: str,
    is_baseline: bool,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验单个候选的 evaluation_order 为合法整数并与基线角色及 cand-NNN 编号一致。"""
    if isinstance(order, bool) or not isinstance(order, int) or order < 0:
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.evaluation_order.type",
            "ranking",
            f"候选表 {cid} evaluation_order 必须为非负整数，实际={order!r}。",
        )
    if is_baseline and order != 0:
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.evaluation_order.baseline",
            "ranking",
            f"基线行 evaluation_order 必须为 0，实际={order!r}。",
        )
    if not is_baseline and order < 1:
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.evaluation_order.positive",
            "ranking",
            f"非基线候选 {cid} evaluation_order 必须 >= 1，实际={order!r}。",
        )
    matched_cid = _CAND_ORDER_RE.match(cid)
    if not is_baseline and matched_cid is not None and order != int(matched_cid.group(1)):
        return fail_check(
            checks,
            mismatches,
            f"pid.{cid}.table.evaluation_order.cid_sync",
            "ranking",
            f"候选 {cid} 的 evaluation_order={order} 与候选编号不符。",
        )
    return True


def _verify_stage_and_order_fields(
    row: Mapping[str, Any],
    raw_entry: Mapping[str, Any] | None,
    *,
    cid: str,
    is_baseline: bool,
    strategy: object,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验候选表行与 pid_tuning 条目的 generation_stage 和 evaluation_order 合法性及一致性。"""
    ok = _verify_single_stage_value(
        row.get("generation_stage"),
        cid=cid,
        is_baseline=is_baseline,
        strategy=strategy,
        checks=checks,
        mismatches=mismatches,
    )
    ok = (
        _verify_single_order_value(
            row.get("evaluation_order"),
            cid=cid,
            is_baseline=is_baseline,
            checks=checks,
            mismatches=mismatches,
        )
        and ok
    )
    if isinstance(raw_entry, Mapping):
        if "generation_stage" not in raw_entry or row.get("generation_stage") != raw_entry.get(
            "generation_stage"
        ):
            ok = fail_check(
                checks,
                mismatches,
                f"pid.{cid}.table.generation_stage",
                "ranking",
                f"候选表 {cid} generation_stage 与 pid_tuning 不一致或缺失。",
            )
        if "evaluation_order" not in raw_entry or row.get("evaluation_order") != raw_entry.get(
            "evaluation_order"
        ):
            ok = fail_check(
                checks,
                mismatches,
                f"pid.{cid}.table.evaluation_order",
                "ranking",
                f"候选表 {cid} evaluation_order 与 pid_tuning 不一致或缺失。",
            )
    return ok


def verify_tuning_evaluation_orders(
    raw_cands: Sequence[Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对全部非基线候选的 evaluation_order 严格构成连续唯一序列 1..N。"""
    orders: list[int] = []
    for idx, item in enumerate(raw_cands):
        if not isinstance(item, Mapping):
            continue
        order = item.get("evaluation_order")
        if isinstance(order, bool) or not isinstance(order, int):
            return fail_check(
                checks,
                mismatches,
                f"pid.cand_{idx}.evaluation_order.missing",
                "ranking",
                f"pid_tuning.candidates[{idx}] 缺少整数 evaluation_order。",
            )
        orders.append(order)
    expected = list(range(1, len(orders) + 1))
    if sorted(orders) != expected:
        return fail_check(
            checks,
            mismatches,
            "pid.candidates.evaluation_order.sequence",
            "ranking",
            f"非基线候选 evaluation_order 必须唯一连续覆盖 1..{len(orders)}，"
            f"实际={sorted(orders)}。",
        )
    return True


def verify_candidate_row_extended(
    row: Mapping[str, Any],
    recomp: Any,
    raw_entry: Mapping[str, Any] | None,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    strategy: object = None,
) -> tuple[bool, bool]:
    """核对候选表行的扩展元数据、状态、文本说明、目标值、差值、违约与淘汰原因。"""
    cid = str(row.get("candidate_id") or "")
    metrics_ok = True
    ranking_ok = True
    rm = recomp.metrics

    if row.get("is_baseline") is not bool(recomp.is_baseline):
        ranking_ok = fail_check(
            checks, mismatches, f"pid.{cid}.table.is_baseline", "ranking",
            f"候选表 {cid} is_baseline 不一致（报告={row.get('is_baseline')!r}，"
            f"复算={recomp.is_baseline}）。",
        )
    if row.get("simulation_status") != recomp.simulation.status:
        metrics_ok = fail_check(
            checks, mismatches, f"pid.{cid}.table.simulation_status", "metrics",
            f"候选表 {cid} simulation_status 不一致。",
        )
    if row.get("stability_status") != recomp.simulation.stability_status:
        metrics_ok = fail_check(
            checks, mismatches, f"pid.{cid}.table.stability_status", "metrics",
            f"候选表 {cid} stability_status 不一致。",
        )
    exp_reason = rm.settling_status_reason if rm is not None else None
    if row.get("settling_status_reason") != exp_reason:
        metrics_ok = fail_check(
            checks, mismatches, f"pid.{cid}.table.settling_status_reason", "metrics",
            f"候选表 {cid} settling_status_reason 不一致。",
        )
    if row.get("improvement_summary") != recomp.improvement_summary:
        ranking_ok = fail_check(
            checks, mismatches, f"pid.{cid}.table.improvement_summary", "ranking",
            f"候选表 {cid} improvement_summary 与复算不一致。",
        )

    ranking_ok = (
        record_numeric_check(
            checks,
            mismatches,
            check_id=f"pid.{cid}.table.objective_score",
            category="ranking",
            expected=row.get("objective_score"),
            observed=recomp.objective_score,
            tol=tol,
        )
        and ranking_ok
    )
    ranking_ok = (
        _check_numeric_mapping_match(
            row.get("objective_values"),
            recomp.objective_values,
            f"pid.{cid}.table.objective_values",
            "ranking",
            tol,
            checks,
            mismatches,
        )
        and ranking_ok
    )
    ranking_ok = (
        _check_numeric_mapping_match(
            row.get("metric_deltas_vs_baseline"),
            recomp.metric_deltas_vs_baseline,
            f"pid.{cid}.table.metric_deltas",
            "ranking",
            tol,
            checks,
            mismatches,
        )
        and ranking_ok
    )
    ranking_ok = (
        _check_str_sequence_match(
            row.get("elimination_reasons"),
            recomp.elimination_reasons,
            f"pid.{cid}.table.elimination_reasons",
            "ranking",
            f"候选表 {cid} elimination_reasons",
            checks,
            mismatches,
        )
        and ranking_ok
    )
    exp_viols = [v.to_dict() for v in recomp.constraint_violations]
    ranking_ok = (
        _check_violations_match(
            row.get("constraint_violations"),
            exp_viols,
            f"pid.{cid}.table.constraint_violations",
            tol,
            checks,
            mismatches,
        )
        and ranking_ok
    )

    ranking_ok = (
        _verify_stage_and_order_fields(
            row,
            raw_entry,
            cid=cid,
            is_baseline=bool(recomp.is_baseline),
            strategy=strategy,
            checks=checks,
            mismatches=mismatches,
        )
        and ranking_ok
    )
    if isinstance(raw_entry, Mapping):
        ranking_ok = (
            _verify_raw_tuning_entry_sync(raw_entry, recomp, cid, tol, checks, mismatches)
            and ranking_ok
        )
    return (metrics_ok, ranking_ok)


def _recompute_baseline_sat_fraction(
    sim: PIDSimulationResult,
    plant_model: FirstOrderModel | None,
) -> float | None:
    """调用公开 resimulate_pid_closed_loop 独立复算基线仿真的饱和占比。"""
    if plant_model is None or sim.timestamps is None or sim.step_index is None:
        return None
    arrays, _init, _aw, _div, _diag = resimulate_pid_closed_loop(
        model=plant_model,
        controller=sim.controller,
        scenario=sim.scenario,
        initial_state=sim.initial_state_request,
        timestamps=sim.timestamps,
        step_index=sim.step_index,
    )
    sat_arr = arrays.get("saturated")
    if sat_arr is None or sat_arr.size == 0:
        return 0.0
    return float(np.mean(sat_arr.astype(float)))


def verify_baseline_only_table(
    payload: Mapping[str, Any],
    sim: PIDSimulationResult,
    recomp: Any,
    plant_model: FirstOrderModel | None,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对仅基线仿真路径下的 candidate_table 完整表行与仿真/复算指标严格一致。"""
    table = payload.get("candidate_table")
    if not isinstance(table, Sequence) or len(table) != 1 or not isinstance(table[0], Mapping):
        return fail_check(
            checks,
            mismatches,
            "pid.baseline.table.count",
            "metrics",
            "仅基线仿真报告的 candidate_table 必须包含且仅包含 1 行基线记录。",
        )
    row = table[0]
    ok = True
    exp_feasible = sim.status == "completed" and bool(recomp.settled)
    exact_pairs = (
        ("candidate_id", "baseline"),
        ("is_baseline", True),
        ("generation_stage", "baseline"),
        ("evaluation_order", 0),
        ("simulation_status", sim.status),
        ("stability_status", sim.stability_status),
        ("feasible", exp_feasible),
        ("rank", None),
        ("rank_with_baseline", None),
        ("beats_baseline", False),
        ("settled", bool(recomp.settled)),
        ("settling_status_reason", recomp.settling_status_reason),
        ("objective_score", None),
        ("improvement_summary", _BASELINE_ONLY_SUMMARY),
    )
    for key, expected_val in exact_pairs:
        rep_val = row.get(key)
        same_type = (type(rep_val) is bool) == (type(expected_val) is bool)
        if not same_type or rep_val != expected_val:
            ok = fail_check(
                checks,
                mismatches,
                f"pid.baseline.table.{key}",
                "metrics",
                f"仅基线表行 {key} 不一致（报告={rep_val!r}，复算={expected_val!r}）。",
            )

    for gain_key, unit_key in (("kp", "kp_unit"), ("ki", "ki_unit"), ("kd", "kd_unit")):
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"pid.baseline.table.{gain_key}",
                category="metrics",
                expected=row.get(gain_key),
                observed=getattr(sim.controller, gain_key),
                tol=tol,
            )
            and ok
        )
        if str(row.get(unit_key) or "") != str(getattr(sim.controller, unit_key) or ""):
            ok = fail_check(
                checks,
                mismatches,
                f"pid.baseline.table.{unit_key}",
                "metrics",
                f"仅基线表行 {unit_key} 不一致。",
            )

    sat_frac = _recompute_baseline_sat_fraction(sim, plant_model)
    metric_pairs = (
        ("overshoot_percent", recomp.overshoot_percent),
        ("overshoot_absolute", recomp.overshoot_absolute),
        ("settling_time", recomp.settling_time),
        ("steady_state_error", recomp.steady_state_error),
        ("abs_steady_state_error", recomp.abs_steady_state_error),
        ("iae", recomp.iae),
        ("peak_applied_control", recomp.peak_applied_control),
        ("peak_command_control", recomp.peak_command_control),
        ("saturation_fraction", sat_frac),
    )
    for key, exp_val in metric_pairs:
        ok = (
            record_numeric_check(
                checks,
                mismatches,
                check_id=f"pid.baseline.table.{key}",
                category="metrics",
                expected=row.get(key),
                observed=exp_val,
                tol=tol,
            )
            and ok
        )

    ok = (
        _check_numeric_mapping_match(
            row.get("objective_values"), {}, "pid.baseline.table.objective_values",
            "metrics", tol, checks, mismatches,
        )
        and ok
    )
    ok = (
        _check_numeric_mapping_match(
            row.get("metric_deltas_vs_baseline"), {}, "pid.baseline.table.metric_deltas",
            "metrics", tol, checks, mismatches,
        )
        and ok
    )
    ok = (
        _check_violations_match(
            row.get("constraint_violations"), (), "pid.baseline.table.constraint_violations",
            tol, checks, mismatches,
        )
        and ok
    )
    ok = (
        _check_str_sequence_match(
            row.get("elimination_reasons"),
            sim.rejection_reasons,
            "pid.baseline.table.elimination_reasons",
            "metrics",
            "仅基线表行 elimination_reasons",
            checks,
            mismatches,
        )
        and ok
    )
    return ok
