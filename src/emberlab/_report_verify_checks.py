"""报告离线复核的内部核验组件：证据防伪装、留出门禁、链路溯源与闭环重算（零私有外部依赖）。"""

from __future__ import annotations

import math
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
    VALID_EVIDENCE_ORIGINS,
    ReportEvidenceOrigin,
    ReportVerificationCheck,
    _has_simulation_marker,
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
    if (origin_raw == "real_hardware_measurement" or hw_measured) and has_sim:
        fail_check(
            checks,
            mismatches,
            "evidence.anti_spoofing",
            "evidence",
            "检测到仿真或内置样例标识，报告却宣称真机实测，已拦截模拟伪装为实测。",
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


def check_evidence_layers_consistency(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对 evidence_layers_present 与报告实际数据块严格一致。"""
    ev = payload.get("evidence")
    if not isinstance(ev, Mapping):
        return False
    raw_layers = ev.get("evidence_layers_present")
    if not isinstance(raw_layers, Sequence) or isinstance(raw_layers, (str, bytes)):
        return fail_check(
            checks, mismatches, "evidence.layers_type", "evidence", "缺少 evidence_layers_present。"
        )
    layers = {str(item) for item in raw_layers}
    kind = payload.get("report_kind")
    ok = True

    primary = (
        payload.get("estimation")
        if kind == "damping_analysis"
        else payload.get("identification")
    )
    has_fitted = isinstance(primary, Mapping) and primary.get("fitted_output") is not None
    if "fitted" in layers and not has_fitted:
        ok = fail_check(
            checks, mismatches, "evidence.layer.fitted", "evidence", "声明 fitted 层但无拟合曲线。"
        )

    hv = payload.get("holdout_validation")
    has_holdout_pred = isinstance(hv, Mapping) and hv.get("predicted_output") is not None
    if "holdout_prediction" in layers and not has_holdout_pred:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layer.holdout",
            "evidence",
            "声明 holdout_prediction 层但缺少留出预测曲线。",
        )

    if kind == "damping_analysis" and "control_simulation" in layers:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layer.damping_no_sim",
            "evidence",
            "独立阻尼报告严禁声明 control_simulation 证据层。",
        )

    tuning = payload.get("pid_tuning")
    base = payload.get("pid_baseline")
    has_ctrl_sim = (isinstance(tuning, Mapping) and tuning.get("status") == "completed") or (
        isinstance(base, Mapping) and base.get("status") == "completed"
    )
    if kind == "first_order_pid_comparison" and "control_simulation" in layers and not has_ctrl_sim:
        ok = fail_check(
            checks,
            mismatches,
            "evidence.layer.control_sim",
            "evidence",
            "声明 control_simulation 层但缺少已完成的 PID 仿真数据。",
        )
    return ok


def _validate_thresholds_schema(
    thresholds: object,
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> Mapping[str, Any] | None:
    """强校验留出验证 thresholds 必含 max_rmse、max_abs_bias、min_sample_count、unit、source。"""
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
    return thresholds


def _evaluate_thresholds_expected(
    thresholds: Mapping[str, Any],
    calc: Mapping[str, float | None],
    sample_count: int,
) -> tuple[dict[str, tuple[bool, float]], bool]:
    """按预登记阈值计算各项 (预期 passed, 预期 threshold 值) 与样本数是否达标。"""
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
    if isinstance(max_abs, (int, float)) and not isinstance(max_abs, bool):
        lim = float(max_abs)
        expected["max_abs_error"] = (
            calc.get("max_abs_error") is not None and float(calc["max_abs_error"]) <= lim,  # type: ignore[arg-type]
            lim,
        )
    min_r2 = thresholds.get("min_r2")
    if isinstance(min_r2, (int, float)) and not isinstance(min_r2, bool):
        lim = float(min_r2)
        r2_val = calc.get("r2")
        expected["r2"] = (r2_val is not None and float(r2_val) >= lim, lim)
    count_ok = sample_count >= int(thresholds["min_sample_count"])
    return (expected, count_ok)


def _verify_threshold_checks_entries(
    hv: Mapping[str, Any],
    expected: Mapping[str, tuple[bool, float]],
    calc: Mapping[str, float | None],
    prefix: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """强校验 threshold_checks 非空、覆盖必备阈值项且 observed/threshold/passed 均与复算一致。"""
    raw_list = hv.get("threshold_checks")
    if not isinstance(raw_list, Sequence) or isinstance(raw_list, (str, bytes)) or not raw_list:
        return fail_check(
            checks,
            mismatches,
            f"{prefix}.threshold_checks.present",
            "gate",
            "留出验证缺少非空 threshold_checks 明细，无法核验阈值判定。",
        )

    by_name: dict[str, Mapping[str, Any]] = {}
    for item in raw_list:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
            by_name[item["name"]] = item

    ok = True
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
        if bool(entry.get("passed")) != exp_pass:
            ok = fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold_checks.{name}.passed",
                "gate",
                f"阈值项 {name} 的 passed 结论不一致"
                f"（报告={entry.get('passed')}，复算={exp_pass}）。",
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
    """独立复算留出计分区间的 dynamic_evidence（总体标准差、动态门槛与 passed）。"""
    pred_std = float(np.std(score_y_pred, ddof=0))
    meas_std = float(np.std(score_y_meas, ddof=0))
    min_dyn = thresholds.get("min_dynamic_std")
    dyn_floor = (
        float(min_dyn)
        if isinstance(min_dyn, (int, float)) and not isinstance(min_dyn, bool)
        else float(thresholds["max_rmse"])
    )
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

    ov = hv.get("overlap")
    if (
        not isinstance(ov, Mapping)
        or not isinstance(ov.get("overlap_detected"), bool)
        or not isinstance(ov.get("leakage_detected"), bool)
    ):
        ok = fail_check(
            checks,
            mismatches,
            f"{prefix}.overlap.missing",
            "gate",
            "留出验证缺少合法的 overlap（overlap_detected/leakage_detected 布尔字段）。",
        )
        overlap_blocked = True
    else:
        overlap_blocked = bool(ov["overlap_detected"]) or bool(ov["leakage_detected"])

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
