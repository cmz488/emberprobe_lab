"""辨识与 PID 整定报告离线复算、候选排序复核与 T21 重放校验（零硬件调用）。"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from emberlab.damping import (
    DampingModel,
    DampingUncertainty,
    PhysicalConstraints,
    _evaluate_physical_damping,
    evaluate_free_decay,
)
from emberlab.identification import FirstOrderModel, simulate_first_order_zoh
from emberlab.pid import (
    MetricEvaluationConfig,
    PIDControllerDefinition,
    PIDInitialState,
    PIDLimits,
    PIDScenario,
    PIDSimulationResult,
    _run_closed_loop_simulation,
    evaluate_pid_response,
)
from emberlab.pid_tuning import (
    ObjectivePriority,
    PIDHardConstraints,
    PIDObjectiveConfig,
    rank_pid_candidates,
)
from emberlab.replay import (
    ReplayRunResult,
    ReplayToleranceConfig,
    compare_run_records,
    inspect_replay_materials,
    replay_run,
)
from emberlab.report_models import (
    REPORT_SCHEMA_VERSION,
    AnalysisReport,
    ReplayReferenceSummary,
    ReportEvidenceOrigin,
    ReportKind,
    ReportReplayVerificationResult,
    ReportVerificationCheck,
    ReportVerificationVerdict,
    RetestRequirement,
    _has_simulation_marker,
    append_unique_str,
)
from emberlab.run_store import SolidifiedRunResult, get_run_record


def _within_tol(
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


def _record_numeric_check(
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    check_id: str,
    category: str,
    expected: object,
    observed: object,
    tol: ReplayToleranceConfig,
) -> bool:
    """比较单个数值字段的报告声明值与独立复算值，记录检查项与不匹配说明。"""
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
    passed, abs_d, rel_d, a_tol, r_tol = _within_tol(exp_f, obs_f, tol, check_id)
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


def _fail_check(
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    check_id: str,
    category: str,
    msg: str,
) -> bool:
    """记录单条失败核验并返回 False，减少重复分支嵌套。"""
    mismatches.append(msg)
    checks.append(ReportVerificationCheck(check_id, category, False, msg))
    return False


def _check_series_match(
    reported_raw: object,
    recomputed: np.ndarray,
    check_id: str,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
    *,
    require_present: bool = False,
) -> bool:
    """校验报告保存的拟合、预测或仿真曲线数组与独立前向复算曲线在容差内一致。"""
    if reported_raw is None:
        if require_present:
            return _fail_check(
                checks, mismatches, check_id, "metrics", f"{check_id} 曲线数组缺失。"
            )
        return True
    reported = _to_float_array(reported_raw)
    if reported is None or reported.size != recomputed.size:
        return _fail_check(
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


def _compute_error_metrics(y_meas: np.ndarray, y_pred: np.ndarray) -> dict[str, float | None]:
    """独立复算 RMSE、偏差、绝对偏差、最大绝对误差与 R²。"""
    residuals = y_meas - y_pred
    rmse = float(np.sqrt(np.mean(residuals**2)))
    bias = float(np.mean(residuals))
    abs_bias = abs(bias)
    max_abs = float(np.max(np.abs(residuals)))
    ss_tot = float(np.sum((y_meas - float(np.mean(y_meas))) ** 2))
    r2 = (1.0 - float(np.sum(residuals**2)) / ss_tot) if ss_tot > 0.0 else None
    return {
        "rmse": rmse,
        "bias": bias,
        "abs_bias": abs_bias,
        "max_abs_error": max_abs,
        "r2": r2,
    }


def _to_float_array(raw: object) -> np.ndarray | None:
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


def _declared_layers(payload: Mapping[str, Any]) -> set[str]:
    """安全提取报告 evidence 中声明的证据层级集合。"""
    ev = payload.get("evidence")
    if not isinstance(ev, Mapping):
        return set()
    raw = ev.get("evidence_layers_present")
    return {str(i) for i in raw} if isinstance(raw, Sequence) else set()


def _check_evidence_anti_spoofing(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[ReportEvidenceOrigin, bool]:
    """核验报告证据声明未被篡改，禁止模拟数据伪装为真机实测或宣称硬件写入。"""
    ev = payload.get("evidence")
    if not isinstance(ev, Mapping):
        _fail_check(checks, mismatches, "evidence.present", "evidence", "报告缺少 evidence 声明。")
        return ("recorded_unverified_hardware", False)

    origin_raw = str(ev.get("evidence_origin") or "recorded_unverified_hardware")
    hw_measured = bool(ev.get("hardware_measured", False))
    hw_written = bool(ev.get("hardware_written", False))
    if hw_written:
        _fail_check(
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

    has_sim = _payload_contains_simulation_markers(payload)
    if (origin_raw == "real_hardware_measurement" or hw_measured) and has_sim:
        _fail_check(
            checks,
            mismatches,
            "evidence.anti_spoofing",
            "evidence",
            "检测到仿真或内置样例标识，报告却宣称真机实测，已拦截模拟伪装为实测。",
        )
    else:
        checks.append(
            ReportVerificationCheck(
                "evidence.anti_spoofing",
                "evidence",
                True,
                f"证据来源声明与输入元数据一致（origin={origin_raw}, "
                f"hardware_measured={hw_measured}）。",
            )
        )
    origin: ReportEvidenceOrigin = (
        origin_raw
        if origin_raw
        in ("real_hardware_measurement", "simulated_recording", "recorded_unverified_hardware")
        else "recorded_unverified_hardware"
    )
    return (origin, hw_measured)


def _collect_input_ref_markers(repro: object) -> tuple[bool, list[str | None]]:
    """从可复算清单的 input_refs 中抽取仿真标识，返回 (是否明确仿真源, 候选字符串列表)。"""
    if not isinstance(repro, Mapping):
        return (False, [])
    refs = repro.get("input_refs")
    if not isinstance(refs, Sequence):
        return (False, [])
    markers: list[str | None] = []
    for ref in refs:
        if not isinstance(ref, Mapping):
            continue
        if ref.get("source_kind") == "simulation":
            return (True, markers)
        markers.extend(
            str(ref.get(k)) if ref.get(k) is not None else None
            for k in ("source_id", "source_ref", "dataset_id", "firmware", "session_id")
        )
    return (False, markers)


def _payload_contains_simulation_markers(payload: Mapping[str, Any]) -> bool:
    """扫描报告输入与可复算引用中是否存在仿真源、夹具或内置样例特征。"""
    is_sim, candidates = _collect_input_ref_markers(payload.get("reproducibility"))
    if is_sim:
        return True
    inp = payload.get("input_summary")
    if isinstance(inp, Mapping):
        keys = (
            "dataset_id",
            "session_id",
            "firmware",
            "source_ref",
            "fit_dataset_id",
            "fit_session_id",
            "validation_dataset_id",
            "validation_session_id",
        )
        candidates.extend(str(inp.get(k)) if inp.get(k) is not None else None for k in keys)
    return any(_has_simulation_marker(item) for item in candidates)


def _verify_single_figure(
    base: Path,
    item: Mapping[str, Any],
    idx: int,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验单张登记静态图的路径安全性、存在性、字节大小与 SHA-256。"""
    rel = str(item.get("rel_path") or "")
    expected_sha = str(item.get("sha256") or "")
    expected_size = item.get("size_bytes")
    fig_id = str(item.get("figure_id") or f"figure_{idx}")
    rel_path = Path(rel)
    if not rel or rel_path.is_absolute() or ".." in rel_path.parts:
        return _fail_check(
            checks, mismatches, f"figure.{fig_id}", "figures", f"静态图 {fig_id} 路径越界：{rel}"
        )
    raw_target = base / rel_path
    target = raw_target.resolve()
    if raw_target.is_symlink() or not target.is_relative_to(base) or not target.is_file():
        return _fail_check(
            checks,
            mismatches,
            f"figure.{fig_id}",
            "figures",
            f"静态图 {fig_id} 缺失、为符号链接或路径越界：{rel}",
        )
    raw_bytes = target.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    size_mismatch = isinstance(expected_size, int) and len(raw_bytes) != expected_size
    if actual_sha != expected_sha or size_mismatch:
        return _fail_check(
            checks,
            mismatches,
            f"figure.{fig_id}",
            "figures",
            f"静态图 {fig_id} 校验失败（expected={expected_sha[:12]}, actual={actual_sha[:12]}）。",
        )
    checks.append(
        ReportVerificationCheck(
            f"figure.{fig_id}", "figures", True, f"静态图 {rel} 存在且 SHA-256 校验通过。"
        )
    )
    return True


def _verify_figures_on_disk(
    payload: Mapping[str, Any],
    report_dir: Path | None,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool | None:
    """当从导出目录文件复核时强制要求静态图清单非空并逐张核验存在性与 SHA-256。"""
    if report_dir is None:
        return None
    raw_figs = payload.get("figures")
    if (
        not isinstance(raw_figs, Sequence)
        or isinstance(raw_figs, (str, bytes))
        or len(raw_figs) == 0
    ):
        return _fail_check(
            checks,
            mismatches,
            "figures.present",
            "figures",
            "已导出报告缺少静态图登记（figures 为空），请勿删除静态图或以 --no-figures 绕过校验。",
        )
    base = report_dir.resolve()
    all_ok = True
    for idx, item in enumerate(raw_figs):
        if not isinstance(item, Mapping):
            all_ok = _fail_check(
                checks, mismatches, f"figure.item_{idx}", "figures", "静态图条目格式非法。"
            )
            continue
        all_ok = _verify_single_figure(base, item, idx, checks, mismatches) and all_ok
    return all_ok


def _evaluate_holdout_thresholds(
    thresholds: Mapping[str, Any],
    calc: Mapping[str, float | None],
    sample_count: int,
) -> dict[str, bool]:
    """按预登记阈值字典独立核算各项留出验证指标是否通过。"""
    results: dict[str, bool] = {}
    max_rmse = thresholds.get("max_rmse")
    if isinstance(max_rmse, (int, float)) and calc.get("rmse") is not None:
        results["rmse"] = float(calc["rmse"]) <= float(max_rmse)  # type: ignore[arg-type]
    max_bias = thresholds.get("max_abs_bias")
    if isinstance(max_bias, (int, float)) and calc.get("abs_bias") is not None:
        results["abs_bias"] = float(calc["abs_bias"]) <= float(max_bias)  # type: ignore[arg-type]
    max_abs = thresholds.get("max_abs_error")
    if isinstance(max_abs, (int, float)) and calc.get("max_abs_error") is not None:
        results["max_abs_error"] = float(calc["max_abs_error"]) <= float(max_abs)  # type: ignore[arg-type]
    min_r2 = thresholds.get("min_r2")
    if isinstance(min_r2, (int, float)):
        r2_val = calc.get("r2")
        results["r2"] = (r2_val is not None) and (float(r2_val) >= float(min_r2))
    min_cnt = thresholds.get("min_sample_count")
    if isinstance(min_cnt, int) and not isinstance(min_cnt, bool):
        results["sample_count"] = sample_count >= min_cnt
    return results


def _verify_threshold_checks_list(
    hv: Mapping[str, Any],
    expected_map: Mapping[str, bool],
    prefix: str,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核对报告 threshold_checks 列表中各条 passed 判定与独立复算一致。"""
    raw_checks = hv.get("threshold_checks")
    if not isinstance(raw_checks, Sequence):
        return True
    ok = True
    for item in raw_checks:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "")
        if name in expected_map and bool(item.get("passed")) != expected_map[name]:
            ok = _fail_check(
                checks,
                mismatches,
                f"{prefix}.threshold.{name}",
                "gate",
                f"留出阈值核查 {name} 结论篡改（报告 passed={item.get('passed')}，"
                f"复算={expected_map[name]}）。",
            )
    return ok


def _verify_holdout_thresholds_and_gate(
    hv: Mapping[str, Any],
    calc: Mapping[str, float | None],
    sample_count: int,
    *,
    prefix: str,
    is_first_order: bool,
    top_ready: bool | None,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """独立复算留出验证预登记阈值、重叠/泄漏门禁与 status/ready_for_tuning 自洽性。"""
    ok = True
    thresholds = hv.get("thresholds")
    if not isinstance(thresholds, Mapping):
        return _fail_check(checks, mismatches, f"{prefix}.thresholds", "gate", "缺少留出阈值配置。")

    expected_map = _evaluate_holdout_thresholds(thresholds, calc, sample_count)
    all_thresh_pass = all(expected_map.values()) if expected_map else False
    ok = _verify_threshold_checks_list(hv, expected_map, prefix, checks, mismatches) and ok

    ov = hv.get("overlap") if isinstance(hv.get("overlap"), Mapping) else {}
    overlap_blocked = bool(ov.get("overlap_detected", False)) or bool(
        ov.get("leakage_detected", False)
    )
    hv_status = str(hv.get("status") or "")
    hv_ready = bool(hv.get("ready_for_tuning", False))

    if (not all_thresh_pass or overlap_blocked) and hv_status == "validated":
        ok = _fail_check(
            checks,
            mismatches,
            f"{prefix}.status_gate",
            "gate",
            "留出验证存在超阈值误差或区间重叠/泄漏，报告却声明 status='validated'。",
        )
    if (not all_thresh_pass or overlap_blocked) and hv_ready:
        ok = _fail_check(
            checks,
            mismatches,
            f"{prefix}.ready_gate",
            "gate",
            "留出验证未通过阈值或重叠检查，报告却放行 ready_for_tuning=True。",
        )
    if not is_first_order and hv_ready:
        ok = _fail_check(
            checks,
            mismatches,
            f"{prefix}.free_decay_gate",
            "gate",
            "自由衰减留出验证严禁设置 ready_for_tuning=True。",
        )
    if is_first_order and top_ready is not None and top_ready != hv_ready:
        return _fail_check(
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
                f"留出阈值与门禁自洽校验通过（thresholds_passed={all_thresh_pass}, "
                f"overlap_blocked={overlap_blocked}）。",
            )
        )
    return ok


def _rebuild_damping_model(raw: Mapping[str, Any]) -> DampingModel:
    """从 JSON 字典重建 DampingModel，供离线复算有量纲物理阻尼复用。"""
    return DampingModel(
        damping_ratio=float(raw["damping_ratio"]),
        damping_ratio_unit=str(raw["damping_ratio_unit"]),
        decay_rate=float(raw["decay_rate"]),
        decay_rate_unit=str(raw["decay_rate_unit"]),
        damped_angular_frequency=float(raw["damped_angular_frequency"]),
        damped_frequency=float(raw["damped_frequency"]),
        natural_angular_frequency=float(raw["natural_angular_frequency"]),
        natural_frequency=float(raw["natural_frequency"]),
        frequency_unit=str(raw["frequency_unit"]),
        angular_frequency_unit=str(raw["angular_frequency_unit"]),
        amplitude=float(raw["amplitude"]),
        phase=float(raw["phase"]),
        equilibrium_offset=float(raw["equilibrium_offset"]),
        linear_drift_rate=float(raw.get("linear_drift_rate", 0.0)),
        linear_drift_unit=str(raw.get("linear_drift_unit", "")),
        reference_time=float(raw["reference_time"]),
        output_unit=str(raw["output_unit"]),
        time_unit=str(raw["time_unit"]),
    )


def _rebuild_damping_uncertainty(raw: Mapping[str, Any]) -> DampingUncertainty:
    """从 JSON 字典重建 DampingUncertainty。"""
    ci_z = raw["damping_ratio_ci_95"]
    ci_fd = raw["damped_frequency_ci_95"]
    ci_fn = raw["natural_frequency_ci_95"]
    return DampingUncertainty(
        damping_ratio_std_error=float(raw["damping_ratio_std_error"]),
        decay_rate_std_error=float(raw["decay_rate_std_error"]),
        damped_angular_frequency_std_error=float(raw["damped_angular_frequency_std_error"]),
        damped_frequency_std_error=float(raw["damped_frequency_std_error"]),
        natural_angular_frequency_std_error=float(raw["natural_angular_frequency_std_error"]),
        natural_frequency_std_error=float(raw["natural_frequency_std_error"]),
        damping_ratio_ci_95=(float(ci_z[0]), float(ci_z[1])),
        damped_frequency_ci_95=(float(ci_fd[0]), float(ci_fd[1])),
        natural_frequency_ci_95=(float(ci_fn[0]), float(ci_fn[1])),
        residual_std=float(raw["residual_std"]),
        jacobian_condition_number=float(raw["jacobian_condition_number"]),
        degrees_of_freedom=int(raw["degrees_of_freedom"]),
        basis=str(raw["basis"]),
    )


def _rebuild_physical_constraints(raw: object) -> PhysicalConstraints | None:
    """从可选 JSON 字典重建 PhysicalConstraints。"""
    if not isinstance(raw, Mapping):
        return None
    return PhysicalConstraints(
        coordinate_kind=raw.get("coordinate_kind", "unknown"),
        inertia_value=raw.get("inertia_value"),
        inertia_unit=raw.get("inertia_unit"),
        inertia_std_error=raw.get("inertia_std_error"),
        calibrated=bool(raw.get("calibrated", False)),
        coordinate_calibrated=bool(raw.get("coordinate_calibrated", False)),
        evidence=raw.get("evidence"),
    )


def _verify_damping_physical_damping(
    est: Mapping[str, Any],
    model_raw: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """调用 _evaluate_physical_damping 独立复算有量纲物理阻尼系数、刚度与拒绝原因。"""
    unc_raw = est.get("uncertainty")
    if not isinstance(unc_raw, Mapping):
        return _fail_check(
            checks, mismatches, "damping.uncertainty", "metrics", "可辨识阻尼报告缺少 uncertainty。"
        )
    cfg = est.get("config") if isinstance(est.get("config"), Mapping) else {}
    constraints = _rebuild_physical_constraints(cfg.get("physical_constraints"))
    expected_phys, expected_reasons, _notes = _evaluate_physical_damping(
        model=_rebuild_damping_model(model_raw),
        uncertainty=_rebuild_damping_uncertainty(unc_raw),
        output_unit=str(est.get("output_unit") or ""),
        time_unit=str(est.get("time_unit") or "s"),
        constraints=constraints,
    )
    rep_phys = est.get("physical_damping")
    rep_reasons = tuple(str(r) for r in (est.get("physical_damping_rejection_reasons") or ()))

    if expected_phys is None:
        ok = True
        if rep_phys is not None:
            ok = _fail_check(
                checks,
                mismatches,
                "damping.physical.unexpected",
                "metrics",
                "物理约束不完备或未标定，报告却包含非空 physical_damping。",
            )
        if set(rep_reasons) != set(expected_reasons):
            ok = _fail_check(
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
        return _fail_check(
            checks,
            mismatches,
            "damping.physical.missing",
            "metrics",
            "已提供完备校准物理约束，但报告缺少 physical_damping 有量纲估计。",
        )

    ok = True
    if rep_reasons:
        ok = _fail_check(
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
            _record_numeric_check(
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
            ok = _fail_check(
                checks,
                mismatches,
                f"damping.physical.{unit_key}",
                "metrics",
                f"物理阻尼字段 {unit_key} 不一致（报告={rep_phys.get(unit_key)!r}，"
                f"复算={getattr(expected_phys, unit_key)!r}）。",
            )
    return ok


def _verify_missing_damping_holdout(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """当阻尼报告不含 holdout_validation 时，核查顶层状态与证据层声明不矛盾。"""
    ok = True
    if payload.get("status") == "complete":
        ok = _fail_check(
            checks,
            mismatches,
            "damping.holdout.missing_for_complete",
            "gate",
            "缺少 holdout_validation 独立复现验证，阻尼报告不得声明 status='complete'。",
        )
    if "holdout_prediction" in _declared_layers(payload):
        ok = _fail_check(
            checks,
            mismatches,
            "damping.holdout.layer_mismatch",
            "evidence",
            "报告声明了 holdout_prediction 证据层，但 holdout_validation 缺失。",
        )
    return ok


def _verify_damping_metrics(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """独立复算阻尼拟合曲线、残差、物理约束及可选留出验证，并校验状态自洽。"""
    ok = True
    if payload.get("ready_for_tuning") is not False:
        ok = _fail_check(
            checks,
            mismatches,
            "damping.ready_for_tuning",
            "gate",
            "自由衰减阻尼报告非法标记 ready_for_tuning=True。",
        )
    else:
        checks.append(
            ReportVerificationCheck(
                "damping.ready_for_tuning",
                "gate",
                True,
                "确认自由衰减阻尼报告 ready_for_tuning=False。",
            )
        )

    est = payload.get("estimation")
    if not isinstance(est, Mapping):
        return _fail_check(checks, mismatches, "damping.estimation", "metrics", "缺少 estimation。")

    identifiable = bool(est.get("identifiable", False))
    model = est.get("model")
    has_model = isinstance(model, Mapping)
    if identifiable != has_model:
        return _fail_check(
            checks,
            mismatches,
            "damping.identifiable_model_sync",
            "metrics",
            f"阻尼报告内部不一致：identifiable={identifiable}，但 model 是否存在={has_model}。",
        )
    if not identifiable:
        if payload.get("status") != "failed":
            ok = _fail_check(
                checks,
                mismatches,
                "damping.failed_status",
                "gate",
                f"不可辨识阻尼报告状态应为 'failed'，实际为 {payload.get('status')!r}。",
            )
        checks.append(
            ReportVerificationCheck(
                "damping.unidentifiable_preserved",
                "metrics",
                True,
                "不可辨识阻尼路径已保留失败原因与原始输入，无伪造模型参数。",
            )
        )
        return ok

    assert isinstance(model, Mapping)
    ts = _to_float_array(est.get("timestamps"))
    y_meas = _to_float_array(est.get("measured_output"))
    fit_m = est.get("fit_metrics")
    if ts is None or y_meas is None or not isinstance(fit_m, Mapping):
        return _fail_check(
            checks,
            mismatches,
            "damping.fit_inputs",
            "metrics",
            "阻尼报告缺少可供离线复算的完整时间轴、实测输出或 fit_metrics。",
        )

    recomp_y = evaluate_free_decay(
        ts,
        reference_time=float(model["reference_time"]),
        amplitude=float(model["amplitude"]),
        decay_rate=float(model["decay_rate"]),
        damped_angular_frequency=float(model["damped_angular_frequency"]),
        phase=float(model["phase"]),
        equilibrium_offset=float(model["equilibrium_offset"]),
        linear_drift_rate=float(model.get("linear_drift_rate", 0.0)),
    )
    ok = (
        _check_series_match(
            est.get("fitted_output"),
            recomp_y,
            "damping.fit.curve",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    ok = (
        _check_series_match(
            est.get("residuals"),
            y_meas - recomp_y,
            "damping.fit.residuals",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    calc = _compute_error_metrics(y_meas, recomp_y)
    for key in ("rmse", "bias", "max_abs_error", "r2"):
        ok = (
            _record_numeric_check(
                checks,
                mismatches,
                check_id=f"damping.fit.{key}",
                category="metrics",
                expected=fit_m.get(key),
                observed=calc[key],
                tol=tol,
            )
            and ok
        )

    ok = _verify_damping_physical_damping(est, model, tol, checks, mismatches) and ok
    ok = _verify_damping_holdout(payload, model, tol, checks, mismatches) and ok
    return ok


def _verify_damping_holdout(
    payload: Mapping[str, Any],
    model: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """核验阻尼报告留出验证的存在性、预测曲线、残差、指标与阈值自洽性。"""
    hv = payload.get("holdout_validation")
    if hv is None:
        return _verify_missing_damping_holdout(payload, checks, mismatches)
    if not isinstance(hv, Mapping):
        return _fail_check(checks, mismatches, "damping.holdout", "metrics", "holdout 格式非法。")
    if not isinstance(hv.get("metrics"), Mapping):
        if hv.get("status") == "validated":
            return _fail_check(
                checks,
                mismatches,
                "damping.holdout.metrics",
                "metrics",
                "validated 但缺少 metrics。",
            )
        return True

    ts = _to_float_array(hv.get("timestamps"))
    y_meas = _to_float_array(hv.get("measured_output"))
    if ts is None or y_meas is None:
        return _fail_check(
            checks,
            mismatches,
            "damping.holdout.inputs",
            "metrics",
            "留出验证缺少时间轴或实测输出。",
        )
    recomp = evaluate_free_decay(
        ts,
        reference_time=float(model["reference_time"]),
        amplitude=float(model["amplitude"]),
        decay_rate=float(model["decay_rate"]),
        damped_angular_frequency=float(model["damped_angular_frequency"]),
        phase=float(model["phase"]),
        equilibrium_offset=float(model["equilibrium_offset"]),
        linear_drift_rate=float(model.get("linear_drift_rate", 0.0)),
    )
    ok = _check_series_match(
        hv.get("predicted_output"),
        recomp,
        "damping.holdout.curve",
        tol,
        checks,
        mismatches,
        require_present=True,
    )
    ok = (
        _check_series_match(
            hv.get("residuals"),
            y_meas - recomp,
            "damping.holdout.residuals",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    calc = _compute_error_metrics(y_meas, recomp)
    hm = hv["metrics"]
    for key in ("rmse", "abs_bias", "max_abs_error"):
        ok = (
            _record_numeric_check(
                checks,
                mismatches,
                check_id=f"damping.holdout.{key}",
                category="metrics",
                expected=hm.get(key),
                observed=calc[key],
                tol=tol,
            )
            and ok
        )
    ok = (
        _verify_holdout_thresholds_and_gate(
            hv,
            calc,
            int(y_meas.size),
            prefix="damping.holdout",
            is_first_order=False,
            top_ready=None,
            checks=checks,
            mismatches=mismatches,
        )
        and ok
    )
    return ok


def _rebuild_controller(raw: Mapping[str, Any]) -> PIDControllerDefinition:
    """从 JSON 字典重建不可变 PIDControllerDefinition。"""
    lim_raw = raw.get("limits") if isinstance(raw.get("limits"), Mapping) else {}
    limits = PIDLimits(
        u_min=lim_raw.get("u_min"),
        u_max=lim_raw.get("u_max"),
        integrator_min=lim_raw.get("integrator_min"),
        integrator_max=lim_raw.get("integrator_max"),
        unit=lim_raw.get("unit"),
    )
    return PIDControllerDefinition(
        kp=float(raw["kp"]),
        ki=float(raw["ki"]),
        kd=float(raw["kd"]),
        sample_time=float(raw["sample_time"]),
        time_unit=str(raw["time_unit"]),
        input_unit=str(raw["input_unit"]),
        output_unit=str(raw["output_unit"]),
        direction=raw.get("direction", "direct"),
        form=raw.get("form", "parallel"),
        integrator_method=raw.get("integrator_method", "backward_euler"),
        derivative_source=raw.get("derivative_source", "measurement"),
        derivative_filter_tau=float(raw.get("derivative_filter_tau", 0.0)),
        limits=limits,
        anti_windup=raw.get("anti_windup", "conditional_integration"),
        back_calculation_gain=raw.get("back_calculation_gain"),
        kp_unit=raw.get("kp_unit"),
        ki_unit=raw.get("ki_unit"),
        kd_unit=raw.get("kd_unit"),
    )


def _rebuild_scenario(raw: Mapping[str, Any]) -> PIDScenario:
    """从 JSON 字典重建 PIDScenario。"""
    return PIDScenario(
        setpoint_initial=float(raw["setpoint_initial"]),
        setpoint_target=float(raw["setpoint_target"]),
        duration=float(raw["duration"]),
        setpoint_unit=str(raw["setpoint_unit"]),
        time_unit=str(raw["time_unit"]),
        start_time=float(raw.get("start_time", 0.0)),
        step_time=float(raw.get("step_time", 0.0)),
        grid_alignment=raw.get("grid_alignment", "strict"),
        name=str(raw.get("name", "step_response")),
    )


def _rebuild_initial_state(raw: Mapping[str, Any]) -> PIDInitialState:
    """从 JSON 字典重建 PIDInitialState。"""
    return PIDInitialState(
        initial_output=float(raw["initial_output"]),
        control_bias=float(raw.get("control_bias", 0.0)),
        initial_integrator=float(raw.get("initial_integrator", 0.0)),
        previous_error=raw.get("previous_error"),
        previous_measurement=raw.get("previous_measurement"),
        initial_derivative_filter_state=float(raw.get("initial_derivative_filter_state", 0.0)),
        output_unit=raw.get("output_unit"),
        input_unit=raw.get("input_unit"),
    )


def _rebuild_eval_config(raw: Mapping[str, Any]) -> MetricEvaluationConfig:
    """从 JSON 字典重建 MetricEvaluationConfig。"""
    return MetricEvaluationConfig(
        settling_band_fraction=float(raw.get("settling_band_fraction", 0.02)),
        settling_band_absolute=raw.get("settling_band_absolute"),
        steady_state_window_fraction=float(raw.get("steady_state_window_fraction", 0.1)),
        steady_state_window_samples=raw.get("steady_state_window_samples"),
        iae_method=raw.get("iae_method", "trapezoidal"),
        min_settling_hold_samples=int(raw.get("min_settling_hold_samples", 2)),
    )


def _rebuild_first_order_model(raw: Mapping[str, Any] | None) -> FirstOrderModel | None:
    """从 JSON 字典重建 FirstOrderModel。"""
    if not isinstance(raw, Mapping):
        return None
    return FirstOrderModel(
        gain=float(raw["gain"]),
        gain_unit=str(raw["gain_unit"]),
        time_constant=float(raw["time_constant"]),
        time_constant_unit=str(raw["time_constant_unit"]),
        baseline_input=float(raw["baseline_input"]),
        baseline_output=float(raw["baseline_output"]),
        steady_state_offset=float(raw["steady_state_offset"]),
        initial_output=float(raw["initial_output"]),
        input_unit=str(raw["input_unit"]),
        output_unit=str(raw["output_unit"]),
        time_unit=str(raw["time_unit"]),
    )


def _rebuild_simulation(raw: Mapping[str, Any]) -> PIDSimulationResult:
    """从报告保留的仿真轨迹字典重建只读 PIDSimulationResult，供公开 rank_pid_candidates 复算。"""
    ts = _to_float_array(raw.get("timestamps"))
    sp = _to_float_array(raw.get("setpoint"))
    y_pred = _to_float_array(raw.get("predicted_output"))
    u_cmd = _to_float_array(raw.get("command_output"))
    u_app = _to_float_array(raw.get("control_output"))
    return PIDSimulationResult(
        simulation_id=str(raw["simulation_id"]),
        run_id=str(raw["run_id"]),
        experiment_name=str(raw["experiment_name"]),
        method=str(raw["method"]),
        algorithm_version=str(raw["algorithm_version"]),
        evidence_level="control_simulation",
        hardware_written=False,
        model_validation_id=raw.get("model_validation_id"),
        identification_id=str(raw["identification_id"]),
        fit_run_id=str(raw["fit_run_id"]),
        validation_run_id=raw.get("validation_run_id"),
        model_status=raw["model_status"],
        model_kind=raw["model_kind"],
        model_ready_for_tuning=bool(raw["model_ready_for_tuning"]),
        model=_rebuild_first_order_model(raw.get("model")),
        controller=_rebuild_controller(raw["controller"]),
        scenario=_rebuild_scenario(raw["scenario"]),
        initial_state_request=_rebuild_initial_state(raw["initial_state_request"]),
        resolved_initial_state=None,
        evaluation_config=_rebuild_eval_config(raw["evaluation_config"]),
        effective_duration=raw.get("effective_duration"),
        step_index=raw.get("step_index"),
        effective_step_time=raw.get("effective_step_time"),
        sample_count=int(raw.get("sample_count", 0)),
        status=raw["status"],
        stability_status=raw["stability_status"],
        settled=bool(raw.get("settled", False)),
        rejection_reasons=tuple(str(r) for r in raw.get("rejection_reasons", [])),
        metrics=None,
        saturation=None,
        timestamps=ts,
        setpoint=sp,
        predicted_output=y_pred,
        error=None,
        proportional_term=None,
        integral_term=None,
        derivative_term=None,
        command_output=u_cmd,
        control_output=u_app,
        saturated=None,
        saturated_high=None,
        saturated_low=None,
        quality_flags=tuple(raw.get("quality_flags", ())),
        assumptions=tuple(str(a) for a in raw.get("assumptions", [])),
        diagnostics=tuple(str(d) for d in raw.get("diagnostics", [])),
        limitations=tuple(str(item) for item in raw.get("limitations", [])),
        remediation_suggestions=tuple(str(s) for s in raw.get("remediation_suggestions", [])),
        created_at=str(raw.get("created_at") or ""),
    )


def _rebuild_constraints(raw: Mapping[str, Any]) -> PIDHardConstraints:
    """从 JSON 字典重建 PIDHardConstraints。"""
    return PIDHardConstraints(
        require_settled=bool(raw.get("require_settled", True)),
        max_overshoot_percent=raw.get("max_overshoot_percent"),
        max_overshoot_absolute=raw.get("max_overshoot_absolute"),
        max_settling_time=raw.get("max_settling_time"),
        max_abs_steady_state_error=raw.get("max_abs_steady_state_error"),
        max_iae=raw.get("max_iae"),
        max_peak_applied_control=raw.get("max_peak_applied_control"),
        max_peak_command_control=raw.get("max_peak_command_control"),
        max_saturation_fraction=raw.get("max_saturation_fraction"),
        output_unit=raw.get("output_unit"),
        control_unit=raw.get("control_unit"),
        time_unit=raw.get("time_unit"),
    )


def _rebuild_objectives(raw: Mapping[str, Any]) -> PIDObjectiveConfig:
    """从 JSON 字典重建 PIDObjectiveConfig。"""
    priorities = tuple(
        ObjectivePriority(
            metric=item["metric"],
            weight=float(item.get("weight", 1.0)),
            scale=item.get("scale"),
        )
        for item in raw.get("priorities", [])
    )
    return PIDObjectiveConfig(
        priorities=priorities,
        mode=raw.get("mode", "lexicographic"),
        min_improvement_rel_tol=float(raw.get("min_improvement_rel_tol", 1e-9)),
    )


def _verify_missing_first_order_holdout(
    payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """当一阶报告缺少 holdout_validation 时，严禁放行整定、推荐或标为 complete。"""
    ok = True
    if bool(payload.get("model_ready_for_tuning", False)):
        ok = _fail_check(
            checks,
            mismatches,
            "holdout.missing_for_ready",
            "gate",
            "缺少 holdout_validation 留出验证，model_ready_for_tuning 必须为 False。",
        )
    if payload.get("status") == "complete":
        ok = _fail_check(
            checks,
            mismatches,
            "holdout.missing_for_complete",
            "gate",
            "缺少 holdout_validation 留出验证，报告状态不得为 'complete'。",
        )
    if payload.get("recommendation_status") != "blocked":
        ok = _fail_check(
            checks,
            mismatches,
            "holdout.missing_blocks_recommendation",
            "gate",
            "缺少 holdout_validation 时 recommendation_status 必须为 'blocked'。",
        )
    if "holdout_prediction" in _declared_layers(payload):
        ok = _fail_check(
            checks,
            mismatches,
            "holdout.layer_mismatch",
            "evidence",
            "报告声明了 holdout_prediction 证据层，但 holdout_validation 缺失。",
        )
    return ok


def _verify_first_order_fit_and_holdout(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """复算一阶模型拟合段与独立留出验证段预测曲线、残差、误差与门禁自洽性。"""
    ok = True
    ident = payload.get("identification")
    if not isinstance(ident, Mapping):
        return _fail_check(
            checks, mismatches, "first_order.identification", "metrics", "缺少 identification。"
        )

    identifiable = bool(ident.get("identifiable", False))
    model_raw = ident.get("model")
    has_model = isinstance(model_raw, Mapping)
    if identifiable != has_model:
        return _fail_check(
            checks,
            mismatches,
            "first_order.identifiable_model_sync",
            "metrics",
            f"一阶辨识内部不一致：identifiable={identifiable}，model 是否存在={has_model}。",
        )

    if not identifiable:
        if payload.get("recommendation_status") == "recommended" or payload.get(
            "model_ready_for_tuning"
        ):
            return _fail_check(
                checks,
                mismatches,
                "first_order.gate",
                "gate",
                "一阶模型不可辨识却放行整定或输出推荐候选，违反门禁。",
            )
        checks.append(
            ReportVerificationCheck(
                "first_order.unidentifiable_gate",
                "gate",
                True,
                "不可辨识一阶模型已正确阻断整定并保留失败原因。",
            )
        )
        return ok

    assert isinstance(model_raw, Mapping)
    ts = _to_float_array(ident.get("timestamps"))
    u_meas = _to_float_array(ident.get("measured_input"))
    y_meas = _to_float_array(ident.get("measured_output"))
    fit_m = ident.get("fit_metrics")
    if ts is None or u_meas is None or y_meas is None or not isinstance(fit_m, Mapping):
        return _fail_check(
            checks,
            mismatches,
            "first_order.fit_inputs",
            "metrics",
            "一阶辨识报告缺少离线复算所需的拟合段输入、输出或 fit_metrics。",
        )

    y_fit = simulate_first_order_zoh(
        ts,
        u_meas,
        gain=float(model_raw["gain"]),
        time_constant=float(model_raw["time_constant"]),
        steady_state_offset=float(model_raw["steady_state_offset"]),
        initial_output=float(model_raw["initial_output"]),
        baseline_input=float(model_raw["baseline_input"]),
        baseline_output=float(model_raw["baseline_output"]),
    )
    ok = (
        _check_series_match(
            ident.get("fitted_output"),
            y_fit,
            "first_order.fit.curve",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    ok = (
        _check_series_match(
            ident.get("residuals"),
            y_meas - y_fit,
            "first_order.fit.residuals",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    calc = _compute_error_metrics(y_meas, y_fit)
    for key in ("rmse", "bias", "max_abs_error", "r2"):
        ok = (
            _record_numeric_check(
                checks,
                mismatches,
                check_id=f"first_order.fit.{key}",
                category="metrics",
                expected=fit_m.get(key),
                observed=calc[key],
                tol=tol,
            )
            and ok
        )

    return _verify_first_order_holdout(payload, model_raw, tol, checks, mismatches) and ok


def _verify_first_order_holdout(
    payload: Mapping[str, Any],
    model_raw: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """复算一阶模型留出预测曲线、残差、误差指标与预登记阈值/重叠门禁。"""
    ready = bool(payload.get("model_ready_for_tuning", False))
    if not ready and payload.get("recommendation_status") == "recommended":
        return _fail_check(
            checks,
            mismatches,
            "holdout.gate_consistency",
            "gate",
            "模型未通过整定门禁（model_ready_for_tuning=False），但报告仍输出 recommended。",
        )

    hv = payload.get("holdout_validation")
    if hv is None:
        return _verify_missing_first_order_holdout(payload, checks, mismatches)
    if not isinstance(hv, Mapping):
        return _fail_check(
            checks, mismatches, "holdout.type", "metrics", "holdout_validation 非法。"
        )
    if not isinstance(hv.get("metrics"), Mapping):
        if hv.get("status") == "validated" or hv.get("ready_for_tuning") or ready:
            return _fail_check(
                checks,
                mismatches,
                "holdout.missing_metrics",
                "gate",
                "留出验证缺少 metrics，却声称 validated 或放行整定。",
            )
        return True

    ts = _to_float_array(hv.get("timestamps"))
    u_meas = _to_float_array(hv.get("measured_input"))
    y_meas = _to_float_array(hv.get("measured_output"))
    if ts is None or u_meas is None or y_meas is None:
        return _fail_check(
            checks, mismatches, "holdout.inputs", "metrics", "留出验证缺少时间轴、输入或输出。"
        )

    y0 = hv.get("resolved_initial_output")
    init_y = float(y0) if isinstance(y0, (int, float)) else float(y_meas[0])
    y_pred = simulate_first_order_zoh(
        ts,
        u_meas,
        gain=float(model_raw["gain"]),
        time_constant=float(model_raw["time_constant"]),
        steady_state_offset=float(model_raw["steady_state_offset"]),
        initial_output=init_y,
        baseline_input=float(model_raw["baseline_input"]),
        baseline_output=float(model_raw["baseline_output"]),
    )
    ok = _check_series_match(
        hv.get("predicted_output"),
        y_pred,
        "first_order.holdout.curve",
        tol,
        checks,
        mismatches,
        require_present=True,
    )
    ok = (
        _check_series_match(
            hv.get("residuals"),
            y_meas - y_pred,
            "first_order.holdout.residuals",
            tol,
            checks,
            mismatches,
            require_present=True,
        )
        and ok
    )
    hm = hv["metrics"]
    start_idx = 1 if bool(hm.get("excluded_initial_sample", False)) else 0
    calc = _compute_error_metrics(y_meas[start_idx:], y_pred[start_idx:])
    for key in ("rmse", "bias", "abs_bias", "max_abs_error", "r2"):
        ok = (
            _record_numeric_check(
                checks,
                mismatches,
                check_id=f"first_order.holdout.{key}",
                category="metrics",
                expected=hm.get(key),
                observed=calc[key],
                tol=tol,
            )
            and ok
        )
    ok = (
        _verify_holdout_thresholds_and_gate(
            hv,
            calc,
            int(y_meas[start_idx:].size),
            prefix="first_order.holdout",
            is_first_order=True,
            top_ready=ready,
            checks=checks,
            mismatches=mismatches,
        )
        and ok
    )
    return ok


def _verify_entry_controller_and_resimulate(
    entry: Mapping[str, Any],
    sim: PIDSimulationResult,
    plant_model: FirstOrderModel | None,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """校验候选控制器参数三方一致，并用声明模型与控制器独立重算闭环轨迹防参数篡改。"""
    cid = str(entry.get("candidate_id") or "candidate")
    ok = True
    params = entry.get("parameters") if isinstance(entry.get("parameters"), Mapping) else {}
    ctrl_raw = entry.get("controller") if isinstance(entry.get("controller"), Mapping) else {}
    for gain_key in ("kp", "ki", "kd"):
        sim_val = getattr(sim.controller, gain_key)
        if gain_key in params:
            ok = (
                _record_numeric_check(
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
        if gain_key in ctrl_raw:
            ok = (
                _record_numeric_check(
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
    if (
        sim.status != "completed"
        or use_model is None
        or sim.timestamps is None
        or sim.step_index is None
    ):
        return ok

    arrays, _resolved, _aw, overflow, _diags = _run_closed_loop_simulation(
        model=use_model,
        controller=sim.controller,
        scenario=sim.scenario,
        initial_state=sim.initial_state_request,
        timestamps=sim.timestamps,
        step_index=sim.step_index,
    )
    if overflow is not None:
        return _fail_check(
            checks,
            mismatches,
            f"pid.{cid}.resim_overflow",
            "metrics",
            f"候选 {cid} 使用声明模型与控制器独立重算发生数值溢出（step={overflow}）。",
        )
    for trace_key in ("predicted_output", "control_output", "command_output"):
        rep_arr = getattr(sim, trace_key)
        raw_list = rep_arr.tolist() if rep_arr is not None else None
        ok = (
            _check_series_match(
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


def _compare_candidate_row(
    row: Mapping[str, Any],
    recomp: Any,
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[bool, bool]:
    """比对单个候选表行的控制器参数、单位、指标与排名，返回 (metrics_ok, ranking_ok)。"""
    cid = str(row.get("candidate_id") or "")
    metrics_ok = True
    ranking_ok = True

    for gain_key, unit_key in (("kp", "kp_unit"), ("ki", "ki_unit"), ("kd", "kd_unit")):
        passed = _record_numeric_check(
            checks,
            mismatches,
            check_id=f"pid.{cid}.table.{gain_key}",
            category="metrics",
            expected=row.get(gain_key),
            observed=getattr(recomp.controller, gain_key),
            tol=tol,
        )
        metrics_ok = metrics_ok and passed
        if str(row.get(unit_key) or "") != str(getattr(recomp.controller, unit_key) or ""):
            metrics_ok = _fail_check(
                checks,
                mismatches,
                f"pid.{cid}.table.{unit_key}",
                "metrics",
                f"候选 {cid} 增益单位 {unit_key} 不一致。",
            )

    if bool(row.get("feasible")) != bool(recomp.feasible):
        ranking_ok = _fail_check(
            checks,
            mismatches,
            f"pid.{cid}.feasible",
            "ranking",
            f"候选 {cid} 可行性不一致（报告={row.get('feasible')}，复算={recomp.feasible}）。",
        )
    if row.get("rank") != recomp.rank or row.get("rank_with_baseline") != recomp.rank_with_baseline:
        ranking_ok = _fail_check(
            checks,
            mismatches,
            f"pid.{cid}.rank",
            "ranking",
            f"候选 {cid} 排名不一致（报告 rank={row.get('rank')}/{row.get('rank_with_baseline')}，"
            f"复算={recomp.rank}/{recomp.rank_with_baseline}）。",
        )
    if bool(row.get("beats_baseline", False)) != bool(recomp.beats_baseline):
        ranking_ok = _fail_check(
            checks,
            mismatches,
            f"pid.{cid}.beats_baseline",
            "ranking",
            f"候选 {cid} beats_baseline 标志与复算不一致。",
        )

    rm = recomp.metrics
    metric_pairs = (
        ("overshoot_percent", rm.overshoot_percent if rm else None),
        ("overshoot_absolute", rm.overshoot_absolute if rm else None),
        ("settling_time", rm.settling_time if rm else None),
        ("steady_state_error", rm.steady_state_error if rm else None),
        ("abs_steady_state_error", rm.abs_steady_state_error if rm else None),
        ("iae", rm.iae if rm else None),
        ("peak_applied_control", rm.peak_applied_control if rm else None),
        ("peak_command_control", rm.peak_command_control if rm else None),
        ("saturation_fraction", recomp.saturation_fraction),
    )
    for key, expected_val in metric_pairs:
        passed = _record_numeric_check(
            checks,
            mismatches,
            check_id=f"pid.{cid}.{key}",
            category="metrics",
            expected=row.get(key),
            observed=expected_val,
            tol=tol,
        )
        metrics_ok = metrics_ok and passed

    recomp_settled = rm.settled if rm else False
    if bool(row.get("settled")) != bool(recomp_settled):
        metrics_ok = _fail_check(
            checks,
            mismatches,
            f"pid.{cid}.settled",
            "metrics",
            f"候选 {cid} 稳定入带标记不一致（报告={row.get('settled')}，复算={recomp_settled}）。",
        )
    return (metrics_ok, ranking_ok)


def _verify_pid_baseline_only(
    payload: Mapping[str, Any],
    base_sim_raw: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """当报告仅含独立基线仿真时，重算闭环轨迹与五项指标并核对候选表基线行。"""
    if base_sim_raw.get("status") != "completed":
        return True
    sim = _rebuild_simulation(base_sim_raw)
    ident = payload.get("identification")
    plant_model = _rebuild_first_order_model(
        ident.get("model") if isinstance(ident, Mapping) else None
    )
    if (
        sim.timestamps is None
        or sim.setpoint is None
        or sim.predicted_output is None
        or sim.control_output is None
        or sim.step_index is None
    ):
        return _fail_check(
            checks, mismatches, "pid.baseline.trace", "metrics", "PID 基线仿真缺少完整轨迹。"
        )

    ok = _verify_entry_controller_and_resimulate(
        {"candidate_id": "baseline", "controller": base_sim_raw.get("controller")},
        sim,
        plant_model,
        tol,
        checks,
        mismatches,
    )
    recomp = evaluate_pid_response(
        timestamps=sim.timestamps,
        setpoint=sim.setpoint,
        predicted_output=sim.predicted_output,
        control_output=sim.control_output,
        command_output=sim.command_output,
        step_index=sim.step_index,
        output_unit=sim.controller.output_unit,
        control_unit=sim.controller.input_unit,
        time_unit=sim.controller.time_unit,
        config=sim.evaluation_config,
    )
    raw_metrics = base_sim_raw.get("metrics")
    rep_metrics = raw_metrics if isinstance(raw_metrics, Mapping) else {}
    for key in (
        "overshoot_percent",
        "overshoot_absolute",
        "settling_time",
        "steady_state_error",
        "iae",
        "peak_applied_control",
    ):
        ok = (
            _record_numeric_check(
                checks,
                mismatches,
                check_id=f"pid.baseline.{key}",
                category="metrics",
                expected=rep_metrics.get(key),
                observed=getattr(recomp, key),
                tol=tol,
            )
            and ok
        )
    table = payload.get("candidate_table")
    if isinstance(table, Sequence) and len(table) == 1 and isinstance(table[0], Mapping):
        for gain_key in ("kp", "ki", "kd"):
            ok = (
                _record_numeric_check(
                    checks,
                    mismatches,
                    check_id=f"pid.baseline.table.{gain_key}",
                    category="metrics",
                    expected=table[0].get(gain_key),
                    observed=getattr(sim.controller, gain_key),
                    tol=tol,
                )
                and ok
            )
    return ok


def _has_pid_tuning_claims(payload: Mapping[str, Any]) -> bool:
    """判断报告顶层或候选表是否声明了已执行自动 PID 整定或产生推荐结果。"""
    rec_status = str(payload.get("recommendation_status") or "")
    if rec_status in ("recommended", "no_improvement", "no_feasible_candidate"):
        return True
    if payload.get("recommended_candidate_id") is not None:
        return True
    if payload.get("best_feasible_candidate_id") is not None:
        return True
    table = payload.get("candidate_table")
    if isinstance(table, Sequence) and len(table) > 1:
        return True
    if isinstance(table, Sequence) and any(
        isinstance(r, Mapping) and not bool(r.get("is_baseline")) for r in table
    ):
        return True
    return False


def _verify_missing_pid_tuning(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[bool, bool | None]:
    """当 pid_tuning 缺失或未完成时，拦截悬空的推荐/候选表声明并校验可选独立基线。"""
    if _has_pid_tuning_claims(payload):
        _fail_check(
            checks,
            mismatches,
            "pid.tuning.missing_for_claims",
            "ranking",
            "报告声明了 PID 整定推荐或非基线候选表，但 pid_tuning 缺失或未完成，无法离线复算。",
        )
        return (False, False)

    base_only = payload.get("pid_baseline")
    if isinstance(base_only, Mapping):
        return (_verify_pid_baseline_only(payload, base_only, tol, checks, mismatches), None)

    table = payload.get("candidate_table")
    if isinstance(table, Sequence) and len(table) > 0:
        _fail_check(
            checks,
            mismatches,
            "pid.candidate_table.orphan",
            "ranking",
            "报告缺少 pid_tuning 与 pid_baseline，但 candidate_table 非空。",
        )
        return (False, False)
    if "control_simulation" in _declared_layers(payload):
        _fail_check(
            checks,
            mismatches,
            "pid.control_sim.layer_mismatch",
            "evidence",
            "报告声明了 control_simulation 证据层，但缺少 PID 仿真或整定数据。",
        )
        return (False, None)
    return (True, None)


def _verify_pid_tuning_and_ranking(
    payload: Mapping[str, Any],
    tol: ReplayToleranceConfig,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[bool, bool | None]:
    """重跑闭环轨迹并调用公开 rank_pid_candidates 离线复算全部候选参数、指标、排序与推荐。"""
    tuning = payload.get("pid_tuning")
    if not isinstance(tuning, Mapping) or tuning.get("status") != "completed":
        return _verify_missing_pid_tuning(payload, tol, checks, mismatches)

    base_entry = tuning.get("baseline")
    raw_cands = tuning.get("candidates")
    if not isinstance(base_entry, Mapping) or not isinstance(raw_cands, Sequence):
        _fail_check(
            checks,
            mismatches,
            "pid.tuning.inputs",
            "ranking",
            "PID 整定报告缺少基线或候选轨迹数据，无法离线复算排序。",
        )
        return (False, False)

    ident = payload.get("identification")
    plant_model = _rebuild_first_order_model(
        ident.get("model") if isinstance(ident, Mapping) else None
    )
    base_sim = _rebuild_simulation(base_entry["simulation"])
    metrics_ok = _verify_entry_controller_and_resimulate(
        base_entry, base_sim, plant_model, tol, checks, mismatches
    )

    cand_pairs_list: list[tuple[str, PIDSimulationResult]] = []
    for item in raw_cands:
        if not isinstance(item, Mapping) or not isinstance(item.get("simulation"), Mapping):
            continue
        c_sim = _rebuild_simulation(item["simulation"])
        metrics_ok = (
            _verify_entry_controller_and_resimulate(
                item, c_sim, plant_model, tol, checks, mismatches
            )
            and metrics_ok
        )
        cand_pairs_list.append((str(item["candidate_id"]), c_sim))

    raw_scales = tuning.get("resolved_objective_scales")
    scales = (
        {k: float(v) for k, v in raw_scales.items()}
        if isinstance(raw_scales, Mapping) and raw_scales
        else None
    )
    summary = rank_pid_candidates(
        baseline_simulation=base_sim,
        candidate_simulations=tuple(cand_pairs_list),
        constraints=_rebuild_constraints(tuning["hard_constraints"]),
        objectives=_rebuild_objectives(tuning["objective_config"]),
        evaluation_config=_rebuild_eval_config(tuning["evaluation_config"]),
        resolved_scales=scales,  # type: ignore[arg-type]
    )

    ranking_ok = True
    if payload.get("recommendation_status") != summary.recommendation_status:
        ranking_ok = _fail_check(
            checks,
            mismatches,
            "pid.recommendation_status",
            "ranking",
            f"推荐结论不一致（报告={payload.get('recommendation_status')}，"
            f"复算={summary.recommendation_status}）。",
        )
    if payload.get("recommended_candidate_id") != summary.recommended_candidate_id:
        ranking_ok = _fail_check(
            checks,
            mismatches,
            "pid.recommended_candidate",
            "ranking",
            f"推荐候选 ID 不一致（报告={payload.get('recommended_candidate_id')}，"
            f"复算={summary.recommended_candidate_id}）。",
        )
    if payload.get("best_feasible_candidate_id") != summary.best_feasible_candidate_id:
        ranking_ok = _fail_check(
            checks,
            mismatches,
            "pid.best_feasible_candidate",
            "ranking",
            f"最优可行候选 ID 不一致（报告={payload.get('best_feasible_candidate_id')}，"
            f"复算={summary.best_feasible_candidate_id}）。",
        )

    recomp_by_id = {summary.baseline.candidate_id: summary.baseline}
    for cand in summary.candidates:
        recomp_by_id[cand.candidate_id] = cand

    table_rows = payload.get("candidate_table")
    row_count = len(table_rows) if isinstance(table_rows, Sequence) else 0
    if not isinstance(table_rows, Sequence) or row_count != len(recomp_by_id):
        _fail_check(
            checks,
            mismatches,
            "pid.candidate_table.count",
            "ranking",
            f"候选对照表行数与仿真候选数不一致（表={row_count}，复算={len(recomp_by_id)}）。",
        )
        return (False, False)

    for row in table_rows:
        if not isinstance(row, Mapping):
            continue
        cid = str(row.get("candidate_id") or "")
        if cid not in recomp_by_id:
            ranking_ok = _fail_check(
                checks, mismatches, f"pid.{cid}.exists", "ranking", f"候选表包含未知 ID：{cid}"
            )
            continue
        m_ok, r_ok = _compare_candidate_row(row, recomp_by_id[cid], tol, checks, mismatches)
        metrics_ok = metrics_ok and m_ok
        ranking_ok = ranking_ok and r_ok

    if ranking_ok:
        checks.append(
            ReportVerificationCheck(
                "pid.ranking_order",
                "ranking",
                True,
                f"全部 {len(recomp_by_id)} 组方案（基线+候选）控制器参数、轨迹、可行性、"
                "排名与推荐结论复算完全一致。",
            )
        )
    return (metrics_ok, ranking_ok)


def summarize_replay_result(replay_result: ReplayRunResult) -> ReplayReferenceSummary:
    """将 T21 ReplayRunResult 规整为报告可嵌入的不可变父子运行与差异对照摘要。"""
    mat = replay_result.materials
    diff = replay_result.diff
    guard = replay_result.offline_guard
    return ReplayReferenceSummary(
        parent_run_id=replay_result.parent_run_id,
        replay_run_id=replay_result.replay_run_id,
        verdict=replay_result.verdict,
        parent_status=replay_result.parent_status,
        replay_status=replay_result.replay_status,
        code_executed=replay_result.code_executed,
        within_tolerance=replay_result.within_tolerance,
        materials_complete=mat.complete,
        materials_intact=mat.intact,
        integrity_manifest_present=mat.integrity_manifest_present,
        integrity_verified=mat.integrity_verified,
        hardware_access_allowed=guard.hardware_access_allowed,
        blocked_hardware_attempts=len(guard.blocked_attempts),
        numeric_comparison_count=len(diff.numeric_comparisons) if diff is not None else 0,
        value_difference_count=len(diff.value_differences) if diff is not None else 0,
        input_diff=diff.input_diff if diff is not None else None,
        config_diff=diff.config_diff if diff is not None else None,
        version_diff=diff.version_diff if diff is not None else None,
        figure_diff=diff.figure_diff if diff is not None else None,
        missing_items=tuple(item.to_dict() for item in mat.missing_items),
        tampered_items=tuple(item.to_dict() for item in mat.tampered_items),
        value_differences=(
            tuple(item.to_dict() for item in diff.value_differences) if diff is not None else ()
        ),
        warnings=mat.warnings,
        summary=replay_result.summary,
    )


def summarize_existing_replay_pair(
    workspace: Path | str,
    parent: SolidifiedRunResult,
    child: SolidifiedRunResult,
    *,
    tolerance: ReplayToleranceConfig | None = None,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
) -> ReplayReferenceSummary:
    """复用 T21 inspect_replay_materials 与 compare_run_records 核对既有父子运行记录。"""
    if child.parent_run_id != parent.run_id:
        raise ValueError(
            f"子运行 {child.run_id} 的 parent_run_id ({child.parent_run_id}) "
            f"与目标父运行 {parent.run_id} 不一致。"
        )
    materials = inspect_replay_materials(
        workspace,
        parent.run_id,
        require_input=require_input,
        require_integrity_manifest=require_integrity_manifest,
    )
    diff = compare_run_records(parent, child, tolerance=tolerance)
    meta = child.replay_metadata if isinstance(child.replay_metadata, Mapping) else {}
    default_verdict = "matched" if diff.within_tolerance else "tolerance_exceeded"
    verdict = str(meta.get("verdict") or default_verdict)
    code_executed = bool(meta.get("code_executed", True))
    blocked = int(meta.get("blocked_hardware_attempts", 0) or 0)
    return ReplayReferenceSummary(
        parent_run_id=parent.run_id,
        replay_run_id=child.run_id,
        verdict=verdict,
        parent_status=parent.status,
        replay_status=child.status,
        code_executed=code_executed,
        within_tolerance=diff.within_tolerance,
        materials_complete=materials.complete,
        materials_intact=materials.intact,
        integrity_manifest_present=materials.integrity_manifest_present,
        integrity_verified=materials.integrity_verified,
        hardware_access_allowed=False,
        blocked_hardware_attempts=blocked,
        numeric_comparison_count=len(diff.numeric_comparisons),
        value_difference_count=len(diff.value_differences),
        input_diff=diff.input_diff,
        config_diff=diff.config_diff,
        version_diff=diff.version_diff,
        figure_diff=diff.figure_diff,
        missing_items=tuple(item.to_dict() for item in materials.missing_items),
        tampered_items=tuple(item.to_dict() for item in materials.tampered_items),
        value_differences=tuple(item.to_dict() for item in diff.value_differences),
        warnings=materials.warnings,
        summary=diff.summary,
    )


def _extract_report_from_run_record(record: SolidifiedRunResult) -> dict[str, Any]:
    """从固化运行的 custom_result 提取结构化报告载荷，缺失或类型不对时显式报错。"""
    custom = record.custom_result
    if not isinstance(custom, Mapping):
        raise ValueError(f"运行 {record.run_id} 的 custom_result 为空，未固化结构化辨识/整定报告。")
    if custom.get("report_kind") in ("damping_analysis", "first_order_pid_comparison"):
        return dict(custom)
    nested = custom.get("report")
    if isinstance(nested, Mapping) and nested.get("report_kind") in (
        "damping_analysis",
        "first_order_pid_comparison",
    ):
        return dict(nested)
    raise ValueError(
        f"运行 {record.run_id} 的 custom_result 不包含合法的阻尼或一阶 PID 报告结构"
        "（缺少 report_kind）。"
    )


def _compare_parent_child_ranking(
    parent_payload: Mapping[str, Any],
    child_payload: Mapping[str, Any],
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> bool:
    """比对父运行与 T21 重放子运行产出的报告类型、推荐结论与候选排名序列。"""
    if parent_payload.get("report_kind") != child_payload.get("report_kind"):
        return _fail_check(
            checks, mismatches, "replay.report_kind", "replay", "重放报告类型与父运行不一致。"
        )

    if parent_payload.get("report_kind") != "first_order_pid_comparison":
        checks.append(
            ReportVerificationCheck(
                "replay.report_kind", "replay", True, "父子运行均为独立阻尼分析报告。"
            )
        )
        return True

    p_order = [
        (r.get("candidate_id"), r.get("feasible"), r.get("rank"), r.get("rank_with_baseline"))
        for r in (parent_payload.get("candidate_table") or [])
        if isinstance(r, Mapping)
    ]
    c_order = [
        (r.get("candidate_id"), r.get("feasible"), r.get("rank"), r.get("rank_with_baseline"))
        for r in (child_payload.get("candidate_table") or [])
        if isinstance(r, Mapping)
    ]
    same_rec = (
        parent_payload.get("recommendation_status") == child_payload.get("recommendation_status")
        and parent_payload.get("recommended_candidate_id")
        == child_payload.get("recommended_candidate_id")
    )
    if p_order != c_order or not same_rec:
        return _fail_check(
            checks,
            mismatches,
            "replay.candidate_ranking",
            "replay",
            "父运行与离线重放子运行的候选排序或推荐结论不一致。",
        )
    checks.append(
        ReportVerificationCheck(
            "replay.candidate_ranking",
            "replay",
            True,
            f"父子运行全部 {len(p_order)} 组候选可行性、排序顺序与推荐结论完全一致。",
        )
    )
    return True


def _retest_from_replay_ref(replay_ref: ReplayReferenceSummary) -> list[RetestRequirement]:
    """根据 T21 重放材料缺失、篡改或差异状态生成明确补测/修复需求。"""
    items: list[RetestRequirement] = []
    if not replay_ref.materials_complete or replay_ref.missing_items:
        paths = ", ".join(str(i.get("path")) for i in replay_ref.missing_items) or "持久材料"
        items.append(
            RetestRequirement(
                code="replay_missing_materials",
                priority="required",
                category="离线重放材料",
                reason=(
                    f"父运行 {replay_ref.parent_run_id} 缺少重放材料（{paths}），"
                    "无法完成完整复现。"
                ),
                suggested_action="补充持久化输入与配置快照或重新采集并固化完整运行记录后再复核。",
            )
        )
    if not replay_ref.materials_intact or replay_ref.tampered_items:
        items.append(
            RetestRequirement(
                code="replay_integrity_failed",
                priority="required",
                category="完整性防篡改",
                reason=f"父运行 {replay_ref.parent_run_id} 完整性校验失败，已阻断重放。",
                suggested_action="排查磁盘记录篡改来源，使用未篡改原始运行重新执行离线重放。",
            )
        )
    if not replay_ref.integrity_manifest_present:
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
    if replay_ref.within_tolerance is False or replay_ref.verdict in (
        "tolerance_exceeded",
        "execution_diverged",
    ):
        items.append(
            RetestRequirement(
                code="replay_divergence",
                priority="required",
                category="离线重放一致性",
                reason=f"重放结论为 {replay_ref.verdict}，指标或输出超出预登记容差。",
                suggested_action=(
                    "核对 diff 中的依赖版本、随机种子与输入差异，修复非确定性后重新重放。"
                ),
            )
        )
    return items


def _parse_existing_retests(payload: Mapping[str, Any]) -> list[RetestRequirement]:
    """从报告 JSON 载荷恢复已有补测需求列表。"""
    raw = payload.get("retest_requirements")
    if not isinstance(raw, Sequence):
        return []
    result: list[RetestRequirement] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        result.append(
            RetestRequirement(
                code=str(item.get("code") or "unspecified"),
                priority="required" if item.get("priority") == "required" else "recommended",
                category=str(item.get("category") or "补测"),
                reason=str(item.get("reason") or ""),
                suggested_action=str(item.get("suggested_action") or ""),
            )
        )
    return result


def _merge_retests(
    base: Sequence[RetestRequirement],
    extra: Sequence[RetestRequirement],
) -> tuple[RetestRequirement, ...]:
    """按 code 去重并保序合并补测需求条目。"""
    merged: list[RetestRequirement] = []
    seen: set[str] = set()
    for item in (*base, *extra):
        if item.code not in seen:
            seen.add(item.code)
            merged.append(item)
    return tuple(merged)


def _run_t21_replay_check(
    *,
    workspace: Path | str,
    parent_run_id: str,
    replay_run_id: str | None,
    run_replay: bool,
    tolerance: ReplayToleranceConfig,
    require_input: bool,
    require_integrity_manifest: bool,
    auto_start: bool,
    timeout_s: float | None,
    checks: list[ReportVerificationCheck],
    mismatches: list[str],
) -> tuple[dict[str, Any], ReplayReferenceSummary, bool]:
    """调用 run_store 与 replay 公开接口执行或核对父子运行重放，返回三元组。"""
    if run_replay and replay_run_id is not None:
        raise ValueError("run_replay=True 与 replay_run_id 不能同时指定。")
    parent_record = get_run_record(workspace, parent_run_id)
    parent_payload = _extract_report_from_run_record(parent_record)

    child_record: SolidifiedRunResult | None = None
    if run_replay:
        replay_res = replay_run(
            workspace,
            parent_run_id,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
            auto_start=auto_start,
            timeout_s=timeout_s,
        )
        replay_ref = summarize_replay_result(replay_res)
        child_record = replay_res.replay_run
    elif replay_run_id is not None:
        child_record = get_run_record(workspace, replay_run_id)
        replay_ref = summarize_existing_replay_pair(
            workspace,
            parent_record,
            child_record,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
        )
    else:
        materials = inspect_replay_materials(
            workspace,
            parent_run_id,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
        )
        replay_ref = ReplayReferenceSummary(
            parent_run_id=parent_record.run_id,
            replay_run_id=None,
            verdict="inspect_only",
            parent_status=parent_record.status,
            replay_status=None,
            code_executed=False,
            within_tolerance=None,
            materials_complete=materials.complete,
            materials_intact=materials.intact,
            integrity_manifest_present=materials.integrity_manifest_present,
            integrity_verified=materials.integrity_verified,
            hardware_access_allowed=False,
            blocked_hardware_attempts=0,
            numeric_comparison_count=0,
            value_difference_count=0,
            input_diff=None,
            config_diff=None,
            version_diff=None,
            figure_diff=None,
            missing_items=tuple(i.to_dict() for i in materials.missing_items),
            tampered_items=tuple(i.to_dict() for i in materials.tampered_items),
            warnings=materials.warnings,
            summary=materials.summary,
        )

    replay_ok = (
        replay_ref.materials_complete
        and replay_ref.materials_intact
        and not replay_ref.hardware_access_allowed
        and replay_ref.blocked_hardware_attempts == 0
    )
    if replay_ref.replay_run_id is not None:
        replay_ok = (
            replay_ok
            and replay_ref.verdict == "matched"
            and replay_ref.within_tolerance is True
        )

    if not replay_ok:
        _fail_check(
            checks,
            mismatches,
            "replay.t21_verdict",
            "replay",
            f"T21 离线重放校验未通过：verdict={replay_ref.verdict}，{replay_ref.summary}",
        )
    else:
        child_tag = replay_ref.replay_run_id or "inspect_only"
        checks.append(
            ReportVerificationCheck(
                "replay.t21_verdict",
                "replay",
                True,
                f"T21 重放校验通过（verdict={replay_ref.verdict}，"
                f"parent={replay_ref.parent_run_id}，child={child_tag}）。",
            )
        )

    if child_record is not None and child_record.status == "completed" and replay_ref.code_executed:
        child_payload = _extract_report_from_run_record(child_record)
        rank_same = _compare_parent_child_ranking(
            parent_payload, child_payload, checks, mismatches
        )
        replay_ok = replay_ok and rank_same

    return (parent_payload, replay_ref, replay_ok)


def _load_report_payload(
    report_or_path: AnalysisReport | Mapping[str, Any] | Path | str,
) -> tuple[dict[str, Any], Path | None]:
    """加载报告对象、字典或已导出 JSON 文件，返回 (字典载荷, 所在目录或 None)。"""
    if isinstance(report_or_path, (Path, str)):
        path = Path(report_or_path).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"报告文件不存在：{report_or_path}")
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"报告 JSON 顶层必须为对象：{report_or_path}")
        return (loaded, path.parent)
    if isinstance(report_or_path, Mapping):
        return (dict(report_or_path), None)
    return (report_or_path.to_dict(), None)


def _resolve_verification_verdict(
    *,
    passed: bool,
    replay_verified: bool | None,
    has_required_retests: bool,
) -> ReportVerificationVerdict:
    """汇总数值、排序、图表与重放结果对应的最终复核结论。"""
    if replay_verified is False:
        return "replay_failed"
    if not passed:
        return "mismatch"
    if has_required_retests:
        return "incomplete_evidence"
    return "verified"


def _collect_unverified_evidence(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """提取报告中的未验证证据列表并确保不遗漏非真机声明。"""
    ev = payload.get("evidence")
    items: list[str] = []
    if isinstance(ev, Mapping) and isinstance(ev.get("unverified_evidence"), Sequence):
        for entry in ev["unverified_evidence"]:
            append_unique_str(items, str(entry))
    return tuple(items)


def _verify_payload_core(
    payload: Mapping[str, Any],
    *,
    report_dir: Path | None,
    tolerance: ReplayToleranceConfig,
    replay_ref: ReplayReferenceSummary | None,
    replay_verified: bool | None,
    pre_checks: Sequence[ReportVerificationCheck] = (),
    pre_mismatches: Sequence[str] = (),
) -> ReportReplayVerificationResult:
    """对单份阻尼或一阶 PID 报告字典执行全套离线数值、排序、图表与防伪装核验。"""
    kind_raw = payload.get("report_kind")
    if kind_raw not in ("damping_analysis", "first_order_pid_comparison"):
        raise ValueError(f"不支持或缺失的 report_kind：{kind_raw!r}")
    report_kind: ReportKind = kind_raw
    report_id = str(payload.get("report_id") or "unknown-report")

    checks: list[ReportVerificationCheck] = list(pre_checks)
    mismatches: list[str] = list(pre_mismatches)
    origin, hw_measured = _check_evidence_anti_spoofing(payload, checks, mismatches)

    ranking_ok: bool | None = None
    if report_kind == "damping_analysis":
        metrics_ok = _verify_damping_metrics(payload, tolerance, checks, mismatches)
    else:
        fo_ok = _verify_first_order_fit_and_holdout(payload, tolerance, checks, mismatches)
        pid_m_ok, ranking_ok = _verify_pid_tuning_and_ranking(
            payload, tolerance, checks, mismatches
        )
        metrics_ok = fo_ok and pid_m_ok

    figs_ok = _verify_figures_on_disk(payload, report_dir, checks, mismatches)
    passed = (
        len(mismatches) == 0
        and metrics_ok
        and (ranking_ok is not False)
        and (figs_ok is not False)
        and (replay_verified is not False)
    )

    retests = _parse_existing_retests(payload)
    if replay_ref is not None:
        retests = list(_merge_retests(retests, _retest_from_replay_ref(replay_ref)))
    has_req_retest = any(item.priority == "required" for item in retests)
    verdict = _resolve_verification_verdict(
        passed=passed,
        replay_verified=replay_verified,
        has_required_retests=has_req_retest,
    )
    summary = (
        f"离线复核完成（verdict={verdict}，passed={passed}）："
        f"检查 {len(checks)} 项，偏差 {len(mismatches)} 项，"
        f"待补测项 {len(retests)} 项，未访问任何硬件。"
    )
    return ReportReplayVerificationResult(
        schema_version=REPORT_SCHEMA_VERSION,
        verdict=verdict,
        report_kind=report_kind,
        report_id=report_id,
        passed=passed,
        metrics_verified=metrics_ok,
        ranking_verified=ranking_ok,
        figures_verified=figs_ok,
        replay_verified=replay_verified,
        hardware_accessed=False,
        evidence_origin=origin,
        hardware_measured=hw_measured,
        checks=tuple(checks),
        mismatches=tuple(mismatches),
        retest_requirements=tuple(retests),
        unverified_evidence=_collect_unverified_evidence(payload),
        replay_reference=replay_ref,
        summary=summary,
    )


def verify_damping_report(
    report_or_path: AnalysisReport | Mapping[str, Any] | Path | str,
    *,
    tolerance: ReplayToleranceConfig | None = None,
) -> ReportReplayVerificationResult:
    """纯离线复核独立阻尼分析报告（零硬件调用）。"""
    payload, report_dir = _load_report_payload(report_or_path)
    if payload.get("report_kind") != "damping_analysis":
        raise ValueError(
            f"期望阻尼分析报告（damping_analysis），实际为 {payload.get('report_kind')!r}"
        )
    return _verify_payload_core(
        payload,
        report_dir=report_dir,
        tolerance=tolerance or ReplayToleranceConfig(),
        replay_ref=None,
        replay_verified=None,
    )


def verify_first_order_pid_report(
    report_or_path: AnalysisReport | Mapping[str, Any] | Path | str,
    *,
    tolerance: ReplayToleranceConfig | None = None,
) -> ReportReplayVerificationResult:
    """纯离线复核一阶模型与 PID 对照报告（独立复算轨迹、指标与候选排序，零硬件调用）。"""
    payload, report_dir = _load_report_payload(report_or_path)
    if payload.get("report_kind") != "first_order_pid_comparison":
        actual = payload.get("report_kind")
        raise ValueError(
            f"期望一阶模型 PID 对照报告（first_order_pid_comparison），实际为 {actual!r}"
        )
    return _verify_payload_core(
        payload,
        report_dir=report_dir,
        tolerance=tolerance or ReplayToleranceConfig(),
        replay_ref=None,
        replay_verified=None,
    )


def verify_report_offline(
    report_or_path: AnalysisReport | Mapping[str, Any] | Path | str | None = None,
    *,
    tolerance: ReplayToleranceConfig | None = None,
    workspace: Path | str | None = None,
    parent_run_id: str | None = None,
    replay_run_id: str | None = None,
    run_replay: bool = False,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
    auto_start: bool = True,
    timeout_s: float | None = None,
) -> ReportReplayVerificationResult:
    """统一离线复核入口：支持单报告文件/对象复算，或复用 T21 run_store/replay 复核父子运行。"""
    tol = tolerance or ReplayToleranceConfig()
    pre_checks: list[ReportVerificationCheck] = []
    pre_mismatches: list[str] = []
    replay_ref: ReplayReferenceSummary | None = None
    replay_verified: bool | None = None
    report_dir: Path | None = None

    if workspace is not None and parent_run_id is not None:
        run_payload, replay_ref, replay_verified = _run_t21_replay_check(
            workspace=workspace,
            parent_run_id=parent_run_id,
            replay_run_id=replay_run_id,
            run_replay=run_replay,
            tolerance=tol,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
            auto_start=auto_start,
            timeout_s=timeout_s,
            checks=pre_checks,
            mismatches=pre_mismatches,
        )
        if report_or_path is None:
            payload = run_payload
        else:
            payload, report_dir = _load_report_payload(report_or_path)
    elif report_or_path is not None:
        payload, report_dir = _load_report_payload(report_or_path)
    else:
        raise ValueError("必须提供 report_or_path，或同时提供 workspace 与 parent_run_id。")

    return _verify_payload_core(
        payload,
        report_dir=report_dir,
        tolerance=tol,
        replay_ref=replay_ref,
        replay_verified=replay_verified,
        pre_checks=pre_checks,
        pre_mismatches=pre_mismatches,
    )
