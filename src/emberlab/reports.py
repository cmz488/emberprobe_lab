"""独立阻尼分析报告与一阶模型 PID 对照报告的构建、导出与 T21 重放集成（v0.1 T22）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from emberlab.damping import DampingEstimationResult
from emberlab.data import Session
from emberlab.identification import FirstOrderIdentificationResult
from emberlab.model_validation import ModelValidationResult
from emberlab.pid import PIDSimulationResult
from emberlab.pid_tuning import PIDCandidateEvaluation, PIDTuningResult
from emberlab.project import PROJECT_DIR_NAME
from emberlab.replay import ReplayRunResult, ReplayToleranceConfig, replay_run
from emberlab.report_models import (
    REPORT_ALGORITHM_VERSION,
    REPORT_SCHEMA_VERSION,
    SIMULATION_NOT_MEASUREMENT_NOTICE,
    AnalysisReport,
    CandidateTableRow,
    DampingReport,
    EvidenceDeclaration,
    ExportedReportBundle,
    FirstOrderPIDReport,
    ReplayReferenceSummary,
    ReportEvidenceOrigin,
    ReportFigureRecord,
    ReportStatus,
    ReproducibilityManifest,
    RetestRequirement,
    SeriesEvidenceLayer,
    append_unique_str,
    build_damping_unverified_evidence,
    build_first_order_unverified_evidence,
    build_layer_descriptions,
    resolve_evidence_origin,
    utc_now_iso,
)
from emberlab.report_plots import (
    render_damping_report_figures,
    render_first_order_pid_figures,
)
from emberlab.report_render import (
    render_damping_report_markdown,
    render_first_order_pid_report_markdown,
)
from emberlab.report_verify import (
    _extract_report_from_run_record,
    _retest_from_replay_ref,
    summarize_existing_replay_pair,
    summarize_replay_result,
)
from emberlab.run_store import SolidifiedRunResult, get_run_record, validate_run_id

DEFAULT_REPORTS_DIRNAME = "reports"


def _atomic_write_text(path: Path, text: str) -> str:
    """原子写出 UTF-8 文本文件并返回内容 SHA-256。"""
    encoded = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return hashlib.sha256(encoded).hexdigest()


def _validate_export_filename(filename: str, label: str) -> str:
    """校验导出文件名为纯文件名（禁止目录分隔符、..、盘符与符号链接穿越）。"""
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError(f"{label} 必须为非空文件名：{filename!r}")
    cleaned = filename.strip()
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise ValueError(f"{label} 禁止包含路径分隔符、盘符或上级目录引用：{filename!r}")
    return cleaned


def _resolve_export_file_path(out_root: Path, filename: str, label: str) -> Path:
    """将已校验的纯文件名安全解析至导出根目录内并拒绝符号链接。"""
    safe_name = _validate_export_filename(filename, label)
    raw_target = out_root / safe_name
    if raw_target.is_symlink():
        raise ValueError(f"{label} 禁止写入符号链接：{filename!r}")
    resolved = raw_target.resolve()
    if resolved.parent != out_root:
        raise ValueError(f"{label} 解析路径越出导出目录：{filename!r}")
    return resolved


def _validate_export_output_dir(output_dir: Path) -> Path:
    """校验报告导出目录，禁止写入运行态 .runtime 或既有不可变固化运行目录内部。"""
    resolved = output_dir.expanduser().resolve()
    if ".runtime" in resolved.parts:
        raise ValueError(f"禁止将报告导出到运行态目录 .runtime：{output_dir}")
    for ancestor in (resolved, *resolved.parents):
        if (ancestor / "integrity.json").is_file() or (ancestor / "metadata.json").is_file():
            raise ValueError(
                f"禁止将报告直接写入不可变固化运行目录内部（防止破坏父运行完整性）：{output_dir}"
            )
    return resolved


def _add_retest(
    items: list[RetestRequirement],
    seen: set[str],
    *,
    code: str,
    priority: str,
    category: str,
    reason: str,
    suggested_action: str,
) -> None:
    """按 code 去重追加结构化补测需求项。"""
    if code in seen:
        return
    seen.add(code)
    items.append(
        RetestRequirement(
            code=code,
            priority="required" if priority == "required" else "recommended",
            category=category,
            reason=reason,
            suggested_action=suggested_action,
        )
    )


def _build_layer_descriptions(
    origin: ReportEvidenceOrigin,
    layers: Sequence[SeriesEvidenceLayer],
) -> dict[str, str]:
    """为报告包含的每个证据层生成不产生歧义的中文含义说明。"""
    return build_layer_descriptions(origin, layers)


def _extract_run_snapshots(
    run_record: SolidifiedRunResult | None,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """复用 run_store.SolidifiedRunResult 提取代码与依赖快照元数据。"""
    if run_record is None:
        return (None, None)
    return (run_record.code.to_dict(), run_record.dependencies.to_dict())


def _build_damping_retests_and_unverified(
    estimation: DampingEstimationResult,
    holdout_validation: ModelValidationResult | None,
    *,
    hardware_measured: bool,
    replay_ref: ReplayReferenceSummary | None,
) -> tuple[tuple[RetestRequirement, ...], tuple[str, ...]]:
    """汇总独立阻尼报告的补测需求清单与明确未验证证据。"""
    retests: list[RetestRequirement] = []
    seen: set[str] = set()
    unverified: list[str] = []

    if not hardware_measured:
        append_unique_str(
            unverified,
            "缺少真实机械教学台与真实 MCU 传感器的实机自由衰减采样记录"
            "（模拟或未核验录制不等于实测）。",
        )
        _add_retest(
            retests,
            seen,
            code="damping_real_hardware_measurement",
            priority="required",
            category="真机实测证据",
            reason="当前阻尼报告并非基于带真机证明的真实硬件实测记录。",
            suggested_action=(
                "在真实机械教学台上通过 EmberProbe 采集自由衰减原始记录并附真机采集证明。"
            ),
        )

    if not estimation.identifiable:
        reasons = ", ".join(estimation.rejection_reasons) or "unidentifiable"
        _add_retest(
            retests,
            seen,
            code="damping_unidentifiable",
            priority="required",
            category="自由衰减可辨识性",
            reason=f"当前记录不可辨识（{reasons}），无法给出可靠阻尼比与频率估计。",
            suggested_action=(
                "确保开环无外部激励、消除断点与单位缺失，补采至少 2–3 个清晰欠阻尼衰减周期。"
            ),
        )

    if estimation.physical_damping is None:
        reasons = (
            ", ".join(estimation.physical_damping_rejection_reasons)
            or "missing_physical_constraints"
        )
        append_unique_str(
            unverified,
            "尚未提供已校准质量/转动惯量与运动坐标约束，"
            "有量纲物理阻尼系数与刚度未验证且已拒绝推算。",
        )
        _add_retest(
            retests,
            seen,
            code="damping_physical_constraints",
            priority="required",
            category="物理约束标定",
            reason=f"缺少已校准物理约束（{reasons}），仅支持无量纲阻尼比与频率。",
            suggested_action=(
                "独立称重/标定等效质量或转动惯量及运动坐标标定依据后重新计算有量纲阻尼系数。"
            ),
        )

    sens = estimation.interval_sensitivity
    if sens is not None and sens.status in ("sensitive", "insufficient"):
        _add_retest(
            retests,
            seen,
            code="damping_interval_sensitivity",
            priority="recommended" if sens.status == "sensitive" else "required",
            category="区间敏感性",
            reason=sens.summary,
            suggested_action="按不同初始释放幅值与更长衰减区间分组复测，核查是否存在库仑摩擦或非线性阻尼。",
        )

    if holdout_validation is None:
        append_unique_str(
            unverified,
            "当前阻尼估计尚未经独立自由衰减复现记录留出验证（status='unvalidated'）。",
        )
        _add_retest(
            retests,
            seen,
            code="damping_independent_holdout",
            priority="required",
            category="独立复现验证",
            reason="仅有单次拟合记录，拟合误差低不能单独证明阻尼参数可复现。",
            suggested_action="采集另一次独立自由衰减释放记录并调用 validate_model 核验预测误差。",
        )
    elif holdout_validation.status != "validated":
        reasons = ", ".join(holdout_validation.rejection_reasons) or holdout_validation.status
        append_unique_str(
            unverified,
            f"自由衰减独立留出验证未通过（status='{holdout_validation.status}'）。",
        )
        _add_retest(
            retests,
            seen,
            code="damping_holdout_failed",
            priority="required",
            category="独立复现验证",
            reason=f"独立复现验证未通过（{reasons}）。",
            suggested_action="核查释放工况、传感器零漂与非线性阻尼并重新采集独立验证记录。",
        )

    if replay_ref is None:
        append_unique_str(
            unverified,
            "当前报告对象尚未关联 T21 持久化运行离线重放记录（可经 emberlab report verify 补齐）。",
        )
    else:
        for item in _retest_from_replay_ref(replay_ref):
            _add_retest(
                retests,
                seen,
                code=item.code,
                priority=item.priority,
                category=item.category,
                reason=item.reason,
                suggested_action=item.suggested_action,
            )

    unverified = build_damping_unverified_evidence(
        hardware_measured=hardware_measured,
        has_physical_damping=estimation.physical_damping is not None,
        holdout_status=holdout_validation.status if holdout_validation is not None else None,
        has_replay_ref=replay_ref is not None,
    )
    return (tuple(retests), unverified)


def _resolve_damping_report_status(
    estimation: DampingEstimationResult,
    holdout_validation: ModelValidationResult | None,
) -> ReportStatus:
    """根据自由衰减可辨识性、物理约束与独立留出验证计算阻尼报告状态。"""
    if not estimation.identifiable:
        return "failed"
    if holdout_validation is not None and holdout_validation.status == "failed":
        return "failed"
    if (
        holdout_validation is not None
        and holdout_validation.status == "validated"
        and estimation.physical_damping is not None
    ):
        return "complete"
    return "partial"


def build_damping_report(
    estimation: DampingEstimationResult,
    *,
    holdout_validation: ModelValidationResult | None = None,
    title: str | None = None,
    evidence_origin: ReportEvidenceOrigin | None = None,
    hardware_evidence_ref: str | None = None,
    run_record: SolidifiedRunResult | None = None,
    replay_result: ReplayRunResult | None = None,
    replay_reference: ReplayReferenceSummary | None = None,
) -> DampingReport:
    """基于已合并的 T05 阻尼估计与可选 T06 验证/T21 重放构建独立阻尼分析报告。"""
    if not isinstance(estimation, DampingEstimationResult):
        raise ValueError("estimation 必须为 DampingEstimationResult 实例。")
    if holdout_validation is not None:
        if not isinstance(holdout_validation, ModelValidationResult):
            raise ValueError("holdout_validation 必须为 ModelValidationResult 实例。")
        if holdout_validation.model_kind != "free_decay_damping":
            raise ValueError("阻尼报告仅接受 model_kind='free_decay_damping' 的验证结果。")
        if holdout_validation.identification_id != estimation.estimation_id:
            raise ValueError(
                "holdout_validation.identification_id 与 estimation.estimation_id 不一致。"
            )

    sessions: list[Session] = [estimation.session]
    source_refs: list[str | None] = [estimation.source_ref]
    dataset_ids: list[str | None] = [estimation.dataset_id]
    if holdout_validation is not None:
        sessions.append(holdout_validation.validation_session)
        source_refs.append(holdout_validation.validation_source_ref)
        dataset_ids.append(holdout_validation.validation_dataset_id)

    origin, hw_measured = resolve_evidence_origin(
        evidence_origin,
        sessions,
        source_refs,
        dataset_ids,
        hardware_evidence_ref=hardware_evidence_ref,
    )
    resolved_replay = (
        summarize_replay_result(replay_result) if replay_result is not None else replay_reference
    )
    retests, unverified = _build_damping_retests_and_unverified(
        estimation,
        holdout_validation,
        hardware_measured=hw_measured,
        replay_ref=resolved_replay,
    )

    layers: list[SeriesEvidenceLayer] = ["measured"]
    if estimation.identifiable and estimation.fitted_output is not None:
        layers.append("fitted")
    if holdout_validation is not None and holdout_validation.predicted_output is not None:
        layers.append("holdout_prediction")

    evidence = EvidenceDeclaration(
        evidence_origin=origin,
        hardware_measured=hw_measured,
        hardware_written=False,
        hardware_evidence_ref=hardware_evidence_ref.strip() if hardware_evidence_ref else None,
        evidence_layers_present=tuple(layers),
        layer_descriptions=_build_layer_descriptions(origin, layers),
        unverified_evidence=unverified,
    )

    failure_reasons: list[str] = []
    for item in estimation.rejection_reasons:
        append_unique_str(failure_reasons, item)
    if holdout_validation is not None:
        for item in holdout_validation.rejection_reasons:
            append_unique_str(failure_reasons, item)

    status = _resolve_damping_report_status(estimation, holdout_validation)

    input_summary: dict[str, object] = {
        "run_id": estimation.run_id,
        "estimation_id": estimation.estimation_id,
        "io_validation_id": estimation.io_validation_id,
        "window_snapshot_id": estimation.window_snapshot_id,
        "dataset_id": estimation.dataset_id,
        "source_ref": estimation.source_ref,
        "session_id": estimation.session.session_id,
        "firmware": estimation.session.firmware,
        "clock_source": estimation.session.clock_source,
        "time_unit": estimation.time_unit,
        "channel_map_ref": estimation.channel_map_ref,
        "loop_mode": estimation.loop_mode,
        "operating_condition": dict(estimation.operating_condition),
        "output_channel_id": estimation.output_channel_id,
        "output_unit": estimation.output_unit,
        "time_range": list(estimation.time_range) if estimation.time_range else None,
        "sample_count": estimation.sample_count,
    }
    quality_summary: dict[str, object] = {
        "quality_flags": list(estimation.quality_flags),
        "missing_interval_count": len(estimation.missing_intervals),
        "missing_intervals": [m.to_dict() for m in estimation.missing_intervals],
        "noise_std_estimate": estimation.noise_std_estimate,
        "initial_snr": estimation.initial_snr,
        "drift_rate_estimate": estimation.drift_rate_estimate,
        "total_cycles": estimation.total_cycles,
        "usable_cycles": estimation.usable_cycles,
    }

    input_refs: list[dict[str, object]] = [
        {
            "role": "free_decay_fit",
            "dataset_id": estimation.dataset_id,
            "source_ref": estimation.source_ref,
            "source_id": estimation.session.source_id,
            "source_kind": estimation.session.source_kind,
            "session_id": estimation.session.session_id,
            "firmware": estimation.session.firmware,
            "time_range": list(estimation.time_range) if estimation.time_range else None,
            "time_unit": estimation.time_unit,
            "recording_sha256": run_record.input.recording_sha256 if run_record else None,
            "parquet_sha256": run_record.input.parquet_sha256 if run_record else None,
        }
    ]
    if holdout_validation is not None:
        input_refs.append(
            {
                "role": "free_decay_holdout",
                "dataset_id": holdout_validation.validation_dataset_id,
                "source_ref": holdout_validation.validation_source_ref,
                "source_id": holdout_validation.validation_session.source_id,
                "source_kind": holdout_validation.validation_session.source_kind,
                "session_id": holdout_validation.validation_session.session_id,
                "firmware": holdout_validation.validation_session.firmware,
                "time_range": (
                    list(holdout_validation.validation_time_range)
                    if holdout_validation.validation_time_range
                    else None
                ),
                "time_unit": holdout_validation.time_unit,
            }
        )

    code_snap, dep_snap = _extract_run_snapshots(run_record)
    algo_versions = {"damping": estimation.algorithm_version}
    if holdout_validation is not None:
        algo_versions["model_validation"] = holdout_validation.algorithm_version

    manifest = ReproducibilityManifest(
        schema_version=REPORT_SCHEMA_VERSION,
        report_kind="damping_analysis",
        report_algorithm_version=REPORT_ALGORITHM_VERSION,
        algorithm_versions=algo_versions,
        run_ids={
            "estimation_run_id": estimation.run_id,
            "validation_run_id": holdout_validation.run_id if holdout_validation else None,
            "solidified_run_id": run_record.run_id if run_record else None,
            "replay_parent_run_id": resolved_replay.parent_run_id if resolved_replay else None,
            "replay_child_run_id": resolved_replay.replay_run_id if resolved_replay else None,
        },
        input_refs=tuple(input_refs),
        config_snapshot={
            "damping_config": estimation.config.to_dict(),
            "holdout_thresholds": (
                holdout_validation.thresholds.to_dict() if holdout_validation else None
            ),
        },
        code_snapshot=code_snap,
        dependency_snapshot=dep_snap,
        hardware_written=False,
        recompute_steps=(
            "使用报告内保留的 timestamps、measured_output 与 model 参数"
            "调用 evaluate_free_decay 复算拟合误差。",
            "若已绑定持久化运行，可执行 emberlab replay <workspace> <run_id> "
            "或 emberlab report verify 独立复核。",
        ),
    )

    report_id = f"rpt-damp-{uuid.uuid4().hex[:12]}"
    report_title = (
        title.strip()
        if title and title.strip()
        else f"自由衰减阻尼分析报告 · {estimation.experiment_name}"
    )
    summary = (
        f"阻尼分析报告（status={status}，identifiable={estimation.identifiable}，"
        f"ready_for_tuning=False，origin={origin}，补测需求={len(retests)} 项）。"
    )
    return DampingReport(
        schema_version=REPORT_SCHEMA_VERSION,
        report_kind="damping_analysis",
        report_id=report_id,
        title=report_title,
        created_at=utc_now_iso(),
        status=status,
        experiment_name=estimation.experiment_name,
        ready_for_tuning=False,
        evidence=evidence,
        input_summary=input_summary,
        quality_summary=quality_summary,
        assumptions=estimation.assumptions,
        estimation=estimation.to_dict(),
        holdout_validation=holdout_validation.to_dict() if holdout_validation else None,
        failure_reasons=tuple(failure_reasons),
        diagnostics=estimation.diagnostics,
        limitations=estimation.limitations,
        retest_requirements=retests,
        reproducibility=manifest,
        replay_reference=resolved_replay,
        summary=summary,
    )


def _candidate_eval_to_row(ev: PIDCandidateEvaluation) -> CandidateTableRow:
    """将 PIDCandidateEvaluation 转换为扁平化候选对照表行。"""
    m = ev.metrics
    return CandidateTableRow(
        candidate_id=ev.candidate_id,
        is_baseline=ev.is_baseline,
        generation_stage=ev.generation_stage,
        evaluation_order=ev.evaluation_order,
        kp=ev.controller.kp,
        kp_unit=ev.controller.kp_unit or "",
        ki=ev.controller.ki,
        ki_unit=ev.controller.ki_unit or "",
        kd=ev.controller.kd,
        kd_unit=ev.controller.kd_unit or "",
        simulation_status=ev.simulation.status,
        stability_status=ev.simulation.stability_status,
        feasible=ev.feasible,
        rank=ev.rank,
        rank_with_baseline=ev.rank_with_baseline,
        beats_baseline=ev.beats_baseline,
        overshoot_percent=m.overshoot_percent if m else None,
        overshoot_absolute=m.overshoot_absolute if m else None,
        settled=m.settled if m else False,
        settling_time=m.settling_time if m else None,
        settling_status_reason=m.settling_status_reason if m else None,
        steady_state_error=m.steady_state_error if m else None,
        abs_steady_state_error=m.abs_steady_state_error if m else None,
        iae=m.iae if m else None,
        peak_applied_control=m.peak_applied_control if m else None,
        peak_command_control=m.peak_command_control if m else None,
        saturation_fraction=ev.saturation_fraction,
        objective_score=ev.objective_score,
        objective_values={str(k): v for k, v in ev.objective_values.items()},
        metric_deltas_vs_baseline={str(k): v for k, v in ev.metric_deltas_vs_baseline.items()},
        constraint_violations=tuple(v.to_dict() for v in ev.constraint_violations),
        elimination_reasons=ev.elimination_reasons,
        improvement_summary=ev.improvement_summary,
    )


def _baseline_sim_to_row(sim: PIDSimulationResult) -> CandidateTableRow:
    """当仅有独立基线仿真时构造单行基线对照表项。"""
    m = sim.metrics
    sat_frac = sim.saturation.saturation_fraction if sim.saturation else None
    return CandidateTableRow(
        candidate_id="baseline",
        is_baseline=True,
        generation_stage="baseline",
        evaluation_order=0,
        kp=sim.controller.kp,
        kp_unit=sim.controller.kp_unit or "",
        ki=sim.controller.ki,
        ki_unit=sim.controller.ki_unit or "",
        kd=sim.controller.kd,
        kd_unit=sim.controller.kd_unit or "",
        simulation_status=sim.status,
        stability_status=sim.stability_status,
        feasible=sim.status == "completed" and sim.settled,
        rank=None,
        rank_with_baseline=None,
        beats_baseline=False,
        overshoot_percent=m.overshoot_percent if m else None,
        overshoot_absolute=m.overshoot_absolute if m else None,
        settled=m.settled if m else False,
        settling_time=m.settling_time if m else None,
        settling_status_reason=m.settling_status_reason if m else None,
        steady_state_error=m.steady_state_error if m else None,
        abs_steady_state_error=m.abs_steady_state_error if m else None,
        iae=m.iae if m else None,
        peak_applied_control=m.peak_applied_control if m else None,
        peak_command_control=m.peak_command_control if m else None,
        saturation_fraction=sat_frac,
        objective_score=None,
        objective_values={},
        metric_deltas_vs_baseline={},
        constraint_violations=(),
        elimination_reasons=sim.rejection_reasons,
        improvement_summary="仅执行基线闭环仿真，尚未运行自动候选搜索。",
    )


def _validate_first_order_chain(
    identification: FirstOrderIdentificationResult,
    holdout_validation: ModelValidationResult | None,
    pid_baseline: PIDSimulationResult | None,
    pid_tuning: PIDTuningResult | None,
) -> None:
    """校验一阶辨识、留出验证、基线仿真与自动整定属于同一模型链路，拒绝拼装伪报告。"""
    if not isinstance(identification, FirstOrderIdentificationResult):
        raise ValueError("identification 必须为 FirstOrderIdentificationResult 实例。")
    if holdout_validation is not None:
        if not isinstance(holdout_validation, ModelValidationResult):
            raise ValueError("holdout_validation 必须为 ModelValidationResult 实例。")
        if holdout_validation.model_kind != "first_order_io":
            raise ValueError("一阶模型 PID 报告仅接受 model_kind='first_order_io' 的验证结果。")
        if holdout_validation.identification_id != identification.identification_id:
            raise ValueError("holdout_validation.identification_id 与 identification 不一致。")
    if pid_baseline is not None:
        if not isinstance(pid_baseline, PIDSimulationResult):
            raise ValueError("pid_baseline 必须为 PIDSimulationResult 实例。")
        if pid_baseline.identification_id != identification.identification_id:
            raise ValueError("pid_baseline.identification_id 与 identification 不一致。")
        if (
            holdout_validation is not None
            and pid_baseline.model_validation_id is not None
            and pid_baseline.model_validation_id != holdout_validation.validation_id
        ):
            raise ValueError("pid_baseline.model_validation_id 与 holdout_validation 不一致。")
    if pid_tuning is not None:
        if not isinstance(pid_tuning, PIDTuningResult):
            raise ValueError("pid_tuning 必须为 PIDTuningResult 实例。")
        if pid_tuning.identification_id != identification.identification_id:
            raise ValueError("pid_tuning.identification_id 与 identification 不一致。")
        if (
            holdout_validation is not None
            and pid_tuning.model_validation_id is not None
            and pid_tuning.model_validation_id != holdout_validation.validation_id
        ):
            raise ValueError("pid_tuning.model_validation_id 与 holdout_validation 不一致。")


def _build_pid_retests_and_unverified(
    identification: FirstOrderIdentificationResult,
    holdout_validation: ModelValidationResult | None,
    pid_baseline: PIDSimulationResult | None,
    pid_tuning: PIDTuningResult | None,
    *,
    hardware_measured: bool,
    replay_ref: ReplayReferenceSummary | None,
) -> tuple[tuple[RetestRequirement, ...], tuple[str, ...]]:
    """汇总一阶模型与 PID 对照报告的补测需求与明确未验证证据清单。"""
    retests: list[RetestRequirement] = []
    seen: set[str] = set()
    unverified: list[str] = []

    if not hardware_measured:
        append_unique_str(
            unverified,
            "缺少真实 MCU 与普通传感器对象实测输入输出记录（内置仿真/教学录制不等于实测）。",
        )
        _add_retest(
            retests,
            seen,
            code="plant_real_hardware_measurement",
            priority="required",
            category="真机实测证据",
            reason="当前一阶辨识与留出验证输入未附带真机硬件实测证明。",
            suggested_action="使用真实受控教学对象采集开环阶跃拟合段与独立留出验证段实测记录。",
        )

    if not identification.identifiable:
        reasons = ", ".join(identification.rejection_reasons) or "unidentifiable"
        _add_retest(
            retests,
            seen,
            code="first_order_unidentifiable",
            priority="required",
            category="系统辨识",
            reason=f"一阶对象模型不可辨识（{reasons}），已阻断留出验证与 PID 整定。",
            suggested_action="补测带明确实际输入激励、已确认单位且无断点的开环阶跃或多阶跃响应。",
        )

    if holdout_validation is None:
        append_unique_str(unverified, "模型尚未经独立留出数据验证，禁止进入 PID 参数整定。")
        _add_retest(
            retests,
            seen,
            code="missing_holdout_validation",
            priority="required",
            category="独立留出验证",
            reason="缺少独立留出验证结果，拟合误差低不能单独作为模型通过依据。",
            suggested_action="采集另一独立运行的激励响应记录并完成预登记阈值留出验证。",
        )
    elif not holdout_validation.ready_for_tuning:
        reasons = ", ".join(holdout_validation.tuning_block_reasons) or holdout_validation.status
        suggestion = (
            "；".join(holdout_validation.remediation_suggestions)
            or "排查模型失配、区间重叠或数据质量问题后重新采集独立验证集。"
        )
        append_unique_str(
            unverified,
            f"模型未通过独立留出整定门禁（status='{holdout_validation.status}'，reasons={reasons}）。",
        )
        _add_retest(
            retests,
            seen,
            code="holdout_validation_blocked",
            priority="required",
            category="独立留出验证",
            reason=f"留出验证未放行整定（{reasons}）。",
            suggested_action=suggestion,
        )

    if pid_tuning is not None:
        append_unique_str(
            unverified,
            "PID 基线与候选响应均为指定一阶模型与场景下的控制仿真预测，"
            "尚未在真实 MCU 闭环台架验证（hardware_written=False）。",
        )
        if pid_tuning.recommendation_status in (
            "blocked",
            "no_feasible_candidate",
            "no_improvement",
        ):
            suggestion = (
                "；".join(pid_tuning.remediation_suggestions)
                or "检查硬约束、搜索范围与基线定义，或补测更宽工况的实测数据后重新整定。"
            )
            prio = (
                "required"
                if pid_tuning.recommendation_status != "no_improvement"
                else "recommended"
            )
            _add_retest(
                retests,
                seen,
                code=f"pid_tuning_{pid_tuning.recommendation_status}",
                priority=prio,
                category="PID 整定与对照",
                reason=(
                    pid_tuning.no_recommendation_reason
                    or f"整定状态：{pid_tuning.recommendation_status}。"
                ),
                suggested_action=suggestion,
            )
    elif pid_baseline is not None:
        append_unique_str(
            unverified,
            "仅完成 PID 基线闭环仿真，尚未运行自动候选搜索且未在真实硬件闭环验证。",
        )

    if replay_ref is None:
        append_unique_str(
            unverified,
            "当前报告对象尚未关联 T21 持久化运行离线重放记录（可经 emberlab report verify 补齐）。",
        )
    else:
        for item in _retest_from_replay_ref(replay_ref):
            _add_retest(
                retests,
                seen,
                code=item.code,
                priority=item.priority,
                category=item.category,
                reason=item.reason,
                suggested_action=item.suggested_action,
            )

    hv_block_reasons = (
        ", ".join(holdout_validation.tuning_block_reasons) or holdout_validation.status
        if holdout_validation is not None
        else ""
    )
    unverified = build_first_order_unverified_evidence(
        hardware_measured=hardware_measured,
        holdout_status=holdout_validation.status if holdout_validation is not None else None,
        holdout_ready=bool(holdout_validation.ready_for_tuning) if holdout_validation else False,
        holdout_block_reasons=hv_block_reasons,
        has_pid_tuning=pid_tuning is not None,
        has_pid_baseline=pid_baseline is not None,
        has_replay_ref=replay_ref is not None,
    )
    return (tuple(retests), unverified)


def _resolve_first_order_report_status(
    identification: FirstOrderIdentificationResult,
    holdout_validation: ModelValidationResult | None,
    pid_tuning: PIDTuningResult | None,
) -> tuple[ReportStatus, str, str | None, str | None, str | None]:
    """根据辨识、验证与整定状态计算报告总状态与推荐结论字段。"""
    if not identification.identifiable:
        return ("failed", "blocked", None, None, "一阶对象模型不可辨识，已阻断整定。")
    if holdout_validation is None:
        return ("partial", "blocked", None, None, "模型尚未经独立留出验证，禁止进入 PID 整定。")
    if not holdout_validation.ready_for_tuning:
        return (
            "blocked" if holdout_validation.status != "failed" else "failed",
            "blocked",
            None,
            None,
            f"留出验证未通过整定门禁（status={holdout_validation.status}）。",
        )
    if pid_tuning is None:
        return ("partial", "not_run", None, None, "模型已通过留出验证，尚未运行自动 PID 候选整定。")
    if pid_tuning.status == "blocked":
        return (
            "blocked",
            "blocked",
            None,
            None,
            pid_tuning.no_recommendation_reason or "PID 整定被门禁阻断。",
        )
    status: ReportStatus = (
        "complete"
        if pid_tuning.recommendation_status in ("recommended", "no_improvement")
        else "partial"
    )
    return (
        status,
        pid_tuning.recommendation_status,
        pid_tuning.recommended_candidate_id,
        pid_tuning.best_feasible_candidate_id,
        pid_tuning.no_recommendation_reason,
    )


def build_first_order_pid_report(
    identification: FirstOrderIdentificationResult,
    *,
    holdout_validation: ModelValidationResult | None = None,
    pid_baseline: PIDSimulationResult | None = None,
    pid_tuning: PIDTuningResult | None = None,
    title: str | None = None,
    evidence_origin: ReportEvidenceOrigin | None = None,
    hardware_evidence_ref: str | None = None,
    run_record: SolidifiedRunResult | None = None,
    replay_result: ReplayRunResult | None = None,
    replay_reference: ReplayReferenceSummary | None = None,
) -> FirstOrderPIDReport:
    """基于已合并的一阶辨识、留出验证、PID 基线/整定与 T21 重放构建独立 PID 对照报告。"""
    _validate_first_order_chain(identification, holdout_validation, pid_baseline, pid_tuning)

    sessions: list[Session] = [identification.session]
    source_refs: list[str | None] = [identification.source_ref]
    dataset_ids: list[str | None] = [identification.dataset_id]
    if holdout_validation is not None:
        sessions.append(holdout_validation.validation_session)
        source_refs.append(holdout_validation.validation_source_ref)
        dataset_ids.append(holdout_validation.validation_dataset_id)

    origin, hw_measured = resolve_evidence_origin(
        evidence_origin,
        sessions,
        source_refs,
        dataset_ids,
        hardware_evidence_ref=hardware_evidence_ref,
    )
    resolved_replay = (
        summarize_replay_result(replay_result) if replay_result is not None else replay_reference
    )
    retests, unverified = _build_pid_retests_and_unverified(
        identification,
        holdout_validation,
        pid_baseline,
        pid_tuning,
        hardware_measured=hw_measured,
        replay_ref=resolved_replay,
    )

    layers: list[SeriesEvidenceLayer] = ["measured"]
    if identification.identifiable and identification.fitted_output is not None:
        layers.append("fitted")
    if holdout_validation is not None and holdout_validation.predicted_output is not None:
        layers.append("holdout_prediction")
    if (pid_tuning is not None and pid_tuning.status == "completed") or (
        pid_baseline is not None and pid_baseline.status == "completed"
    ):
        layers.append("control_simulation")

    evidence = EvidenceDeclaration(
        evidence_origin=origin,
        hardware_measured=hw_measured,
        hardware_written=False,
        hardware_evidence_ref=hardware_evidence_ref.strip() if hardware_evidence_ref else None,
        evidence_layers_present=tuple(layers),
        layer_descriptions=_build_layer_descriptions(origin, layers),
        unverified_evidence=unverified,
    )

    candidate_rows: list[CandidateTableRow] = []
    if pid_tuning is not None and pid_tuning.baseline is not None:
        candidate_rows.append(_candidate_eval_to_row(pid_tuning.baseline))
        for cand in pid_tuning.candidates:
            candidate_rows.append(_candidate_eval_to_row(cand))
    elif pid_baseline is not None:
        candidate_rows.append(_baseline_sim_to_row(pid_baseline))

    status, rec_status, rec_id, best_id, no_rec_reason = _resolve_first_order_report_status(
        identification, holdout_validation, pid_tuning
    )
    ready_for_tuning = bool(holdout_validation.ready_for_tuning) if holdout_validation else False

    failure_reasons: list[str] = []
    assumptions: list[str] = []
    diagnostics: list[str] = []
    limitations: list[str] = []
    for src in (identification, holdout_validation, pid_baseline, pid_tuning):
        if src is None:
            continue
        for r in src.rejection_reasons:
            append_unique_str(failure_reasons, r)
        for a in src.assumptions:
            append_unique_str(assumptions, a)
        for d in src.diagnostics:
            append_unique_str(diagnostics, d)
        for item in src.limitations:
            append_unique_str(limitations, item)

    input_summary: dict[str, object] = {
        "fit_run_id": identification.run_id,
        "identification_id": identification.identification_id,
        "fit_dataset_id": identification.dataset_id,
        "fit_session_id": identification.session.session_id,
        "fit_source_ref": identification.source_ref,
        "fit_firmware": identification.session.firmware,
        "fit_time_range": list(identification.time_range) if identification.time_range else None,
        "fit_sample_count": identification.sample_count,
        "validation_run_id": holdout_validation.run_id if holdout_validation else None,
        "validation_dataset_id": (
            holdout_validation.validation_dataset_id if holdout_validation else None
        ),
        "validation_session_id": (
            holdout_validation.validation_session.session_id if holdout_validation else None
        ),
        "validation_time_range": (
            list(holdout_validation.validation_time_range)
            if (holdout_validation and holdout_validation.validation_time_range)
            else None
        ),
        "input_channel_id": identification.input_channel_id,
        "output_channel_id": identification.output_channel_id,
        "input_unit": identification.input_unit,
        "output_unit": identification.output_unit,
        "time_unit": identification.time_unit,
        "loop_mode": identification.loop_mode,
        "operating_condition": dict(identification.operating_condition),
    }
    all_flags: list[str] = []
    for flag in identification.quality_flags:
        append_unique_str(all_flags, flag)
    if holdout_validation is not None:
        for flag in holdout_validation.quality_flags:
            append_unique_str(all_flags, flag)
    quality_summary: dict[str, object] = {
        "quality_flags": all_flags,
        "fit_missing_interval_count": len(identification.missing_intervals),
        "validation_missing_interval_count": (
            len(holdout_validation.missing_intervals) if holdout_validation else None
        ),
        "overlap_detected": (
            holdout_validation.overlap.overlap_detected if holdout_validation else None
        ),
        "leakage_detected": (
            holdout_validation.overlap.leakage_detected if holdout_validation else None
        ),
    }

    input_refs: list[dict[str, object]] = [
        {
            "role": "first_order_fit",
            "dataset_id": identification.dataset_id,
            "source_ref": identification.source_ref,
            "source_id": identification.session.source_id,
            "source_kind": identification.session.source_kind,
            "session_id": identification.session.session_id,
            "firmware": identification.session.firmware,
            "time_range": list(identification.time_range) if identification.time_range else None,
            "time_unit": identification.time_unit,
            "recording_sha256": run_record.input.recording_sha256 if run_record else None,
            "parquet_sha256": run_record.input.parquet_sha256 if run_record else None,
        }
    ]
    if holdout_validation is not None:
        input_refs.append(
            {
                "role": "first_order_holdout",
                "dataset_id": holdout_validation.validation_dataset_id,
                "source_ref": holdout_validation.validation_source_ref,
                "source_id": holdout_validation.validation_session.source_id,
                "source_kind": holdout_validation.validation_session.source_kind,
                "session_id": holdout_validation.validation_session.session_id,
                "firmware": holdout_validation.validation_session.firmware,
                "time_range": (
                    list(holdout_validation.validation_time_range)
                    if holdout_validation.validation_time_range
                    else None
                ),
                "time_unit": holdout_validation.time_unit,
            }
        )

    algo_versions: dict[str, str] = {"first_order_identification": identification.algorithm_version}
    if holdout_validation is not None:
        algo_versions["model_validation"] = holdout_validation.algorithm_version
    if pid_baseline is not None:
        algo_versions["pid_baseline"] = pid_baseline.algorithm_version
    if pid_tuning is not None:
        algo_versions["pid_tuning"] = pid_tuning.algorithm_version

    code_snap, dep_snap = _extract_run_snapshots(run_record)
    manifest = ReproducibilityManifest(
        schema_version=REPORT_SCHEMA_VERSION,
        report_kind="first_order_pid_comparison",
        report_algorithm_version=REPORT_ALGORITHM_VERSION,
        algorithm_versions=algo_versions,
        run_ids={
            "fit_run_id": identification.run_id,
            "validation_run_id": holdout_validation.run_id if holdout_validation else None,
            "pid_tuning_run_id": pid_tuning.run_id if pid_tuning else None,
            "solidified_run_id": run_record.run_id if run_record else None,
            "replay_parent_run_id": resolved_replay.parent_run_id if resolved_replay else None,
            "replay_child_run_id": resolved_replay.replay_run_id if resolved_replay else None,
        },
        input_refs=tuple(input_refs),
        config_snapshot={
            "identification_config": identification.config.to_dict(),
            "holdout_thresholds": (
                holdout_validation.thresholds.to_dict() if holdout_validation else None
            ),
            "pid_search_config": pid_tuning.search_config.to_dict() if pid_tuning else None,
            "pid_hard_constraints": pid_tuning.hard_constraints.to_dict() if pid_tuning else None,
            "pid_objective_config": pid_tuning.objective_config.to_dict() if pid_tuning else None,
        },
        code_snapshot=code_snap,
        dependency_snapshot=dep_snap,
        hardware_written=False,
        recompute_steps=(
            "使用报告内保留的拟合与留出数据调用 simulate_first_order_zoh 复算模型误差。",
            "使用报告内保留的只读闭环仿真轨迹调用 rank_pid_candidates "
            "离线复算全部候选五项指标与排名。",
            "若已绑定持久化运行，可执行 emberlab replay <workspace> <run_id> "
            "或 emberlab report verify 复核父子差异。",
        ),
    )

    report_id = f"rpt-pid-{uuid.uuid4().hex[:12]}"
    report_title = (
        title.strip()
        if title and title.strip()
        else f"一阶模型辨识与 PID 参数整定对照报告 · {identification.experiment_name}"
    )
    summary = (
        f"一阶模型 PID 对照报告（status={status}，ready_for_tuning={ready_for_tuning}，"
        f"recommendation={rec_status}，候选行数={len(candidate_rows)}，"
        f"origin={origin}，补测需求={len(retests)} 项）。"
    )
    return FirstOrderPIDReport(
        schema_version=REPORT_SCHEMA_VERSION,
        report_kind="first_order_pid_comparison",
        report_id=report_id,
        title=report_title,
        created_at=utc_now_iso(),
        status=status,
        experiment_name=identification.experiment_name,
        model_ready_for_tuning=ready_for_tuning,
        recommendation_status=rec_status,
        recommended_candidate_id=rec_id,
        best_feasible_candidate_id=best_id,
        no_recommendation_reason=no_rec_reason,
        evidence=evidence,
        input_summary=input_summary,
        quality_summary=quality_summary,
        assumptions=tuple(assumptions),
        identification=identification.to_dict(),
        holdout_validation=holdout_validation.to_dict() if holdout_validation else None,
        pid_baseline=pid_baseline.to_dict() if pid_baseline else None,
        pid_tuning=pid_tuning.to_dict() if pid_tuning else None,
        candidate_table=tuple(candidate_rows),
        failure_reasons=tuple(failure_reasons),
        diagnostics=tuple(diagnostics),
        limitations=tuple(limitations),
        retest_requirements=retests,
        reproducibility=manifest,
        replay_reference=resolved_replay,
        summary=summary,
    )


def _parse_evidence_dict(raw: Mapping[str, Any]) -> EvidenceDeclaration:
    """从 JSON 字典恢复 EvidenceDeclaration。"""
    return EvidenceDeclaration(
        evidence_origin=raw["evidence_origin"],
        hardware_measured=bool(raw["hardware_measured"]),
        hardware_written=bool(raw.get("hardware_written", False)),
        hardware_evidence_ref=raw.get("hardware_evidence_ref"),
        evidence_layers_present=tuple(raw.get("evidence_layers_present", ())),
        layer_descriptions=dict(raw.get("layer_descriptions") or {}),
        simulation_not_equal_measurement_notice=str(
            raw.get("simulation_not_equal_measurement_notice") or SIMULATION_NOT_MEASUREMENT_NOTICE
        ),
        unverified_evidence=tuple(str(i) for i in raw.get("unverified_evidence", ())),
    )


def _parse_retests_list(raw: object) -> tuple[RetestRequirement, ...]:
    """从 JSON 列表恢复 RetestRequirement 元组。"""
    if not isinstance(raw, Sequence):
        return ()
    return tuple(
        RetestRequirement(
            code=str(item["code"]),
            priority=item["priority"],
            category=str(item["category"]),
            reason=str(item["reason"]),
            suggested_action=str(item["suggested_action"]),
        )
        for item in raw
        if isinstance(item, Mapping)
    )


def _parse_figures_list(raw: object) -> tuple[ReportFigureRecord, ...]:
    """从 JSON 列表恢复 ReportFigureRecord 元组。"""
    if not isinstance(raw, Sequence):
        return ()
    return tuple(
        ReportFigureRecord(
            figure_id=str(item["figure_id"]),
            filename=str(item["filename"]),
            rel_path=str(item["rel_path"]),
            title=str(item["title"]),
            description=str(item["description"]),
            evidence_layers=tuple(item.get("evidence_layers", ())),
            sha256=str(item["sha256"]),
            size_bytes=int(item["size_bytes"]),
        )
        for item in raw
        if isinstance(item, Mapping)
    )


def _parse_manifest_dict(raw: Mapping[str, Any]) -> ReproducibilityManifest:
    """从 JSON 字典恢复 ReproducibilityManifest。"""
    return ReproducibilityManifest(
        schema_version=int(raw.get("schema_version", REPORT_SCHEMA_VERSION)),
        report_kind=raw["report_kind"],
        report_algorithm_version=str(raw.get("report_algorithm_version", REPORT_ALGORITHM_VERSION)),
        algorithm_versions=dict(raw.get("algorithm_versions") or {}),
        run_ids=dict(raw.get("run_ids") or {}),
        input_refs=tuple(dict(i) for i in raw.get("input_refs", ()) if isinstance(i, Mapping)),
        config_snapshot=dict(raw.get("config_snapshot") or {}),
        code_snapshot=(
            dict(raw["code_snapshot"]) if isinstance(raw.get("code_snapshot"), Mapping) else None
        ),
        dependency_snapshot=(
            dict(raw["dependency_snapshot"])
            if isinstance(raw.get("dependency_snapshot"), Mapping)
            else None
        ),
        hardware_written=bool(raw.get("hardware_written", False)),
        recompute_steps=tuple(str(s) for s in raw.get("recompute_steps", ())),
    )


def _parse_replay_ref_dict(raw: Mapping[str, Any] | None) -> ReplayReferenceSummary | None:
    """从可选 JSON 字典恢复 ReplayReferenceSummary。"""
    if not isinstance(raw, Mapping):
        return None
    return ReplayReferenceSummary(
        parent_run_id=str(raw["parent_run_id"]),
        replay_run_id=raw.get("replay_run_id"),
        verdict=str(raw["verdict"]),
        parent_status=str(raw["parent_status"]),
        replay_status=raw.get("replay_status"),
        code_executed=bool(raw["code_executed"]),
        within_tolerance=raw.get("within_tolerance"),
        materials_complete=bool(raw["materials_complete"]),
        materials_intact=bool(raw["materials_intact"]),
        integrity_manifest_present=bool(raw.get("integrity_manifest_present", True)),
        integrity_verified=bool(raw.get("integrity_verified", True)),
        hardware_access_allowed=bool(raw.get("hardware_access_allowed", False)),
        blocked_hardware_attempts=int(raw.get("blocked_hardware_attempts", 0)),
        numeric_comparison_count=int(raw.get("numeric_comparison_count", 0)),
        value_difference_count=int(raw.get("value_difference_count", 0)),
        input_diff=raw.get("input_diff"),
        config_diff=raw.get("config_diff"),
        version_diff=raw.get("version_diff"),
        figure_diff=raw.get("figure_diff"),
        missing_items=tuple(raw.get("missing_items", ())),
        tampered_items=tuple(raw.get("tampered_items", ())),
        value_differences=tuple(raw.get("value_differences", ())),
        warnings=tuple(str(w) for w in raw.get("warnings", ())),
        summary=str(raw.get("summary") or ""),
    )


def _parse_candidate_rows(raw: object) -> tuple[CandidateTableRow, ...]:
    """从 JSON 列表恢复 CandidateTableRow 元组。"""
    if not isinstance(raw, Sequence):
        return ()
    return tuple(
        CandidateTableRow(
            candidate_id=str(item["candidate_id"]),
            is_baseline=bool(item["is_baseline"]),
            generation_stage=str(item["generation_stage"]),
            evaluation_order=int(item["evaluation_order"]),
            kp=float(item["kp"]),
            kp_unit=str(item.get("kp_unit") or ""),
            ki=float(item["ki"]),
            ki_unit=str(item.get("ki_unit") or ""),
            kd=float(item["kd"]),
            kd_unit=str(item.get("kd_unit") or ""),
            simulation_status=str(item["simulation_status"]),
            stability_status=str(item["stability_status"]),
            feasible=bool(item["feasible"]),
            rank=item.get("rank"),
            rank_with_baseline=item.get("rank_with_baseline"),
            beats_baseline=bool(item.get("beats_baseline", False)),
            overshoot_percent=item.get("overshoot_percent"),
            overshoot_absolute=item.get("overshoot_absolute"),
            settled=bool(item.get("settled", False)),
            settling_time=item.get("settling_time"),
            settling_status_reason=item.get("settling_status_reason"),
            steady_state_error=item.get("steady_state_error"),
            abs_steady_state_error=item.get("abs_steady_state_error"),
            iae=item.get("iae"),
            peak_applied_control=item.get("peak_applied_control"),
            peak_command_control=item.get("peak_command_control"),
            saturation_fraction=item.get("saturation_fraction"),
            objective_score=item.get("objective_score"),
            objective_values=dict(item.get("objective_values") or {}),
            metric_deltas_vs_baseline=dict(item.get("metric_deltas_vs_baseline") or {}),
            constraint_violations=tuple(item.get("constraint_violations", ())),
            elimination_reasons=tuple(str(r) for r in item.get("elimination_reasons", ())),
            improvement_summary=str(item.get("improvement_summary") or ""),
        )
        for item in raw
        if isinstance(item, Mapping)
    )


def report_from_dict(payload: Mapping[str, Any]) -> AnalysisReport:
    """将结构化报告 JSON 字典还原为强类型 DampingReport 或 FirstOrderPIDReport。"""
    kind = payload.get("report_kind")
    if kind == "damping_analysis":
        return DampingReport(
            schema_version=int(payload.get("schema_version", REPORT_SCHEMA_VERSION)),
            report_kind="damping_analysis",
            report_id=str(payload["report_id"]),
            title=str(payload["title"]),
            created_at=str(payload["created_at"]),
            status=payload["status"],
            experiment_name=str(payload["experiment_name"]),
            ready_for_tuning=bool(payload.get("ready_for_tuning", False)),
            evidence=_parse_evidence_dict(payload["evidence"]),
            input_summary=dict(payload.get("input_summary") or {}),
            quality_summary=dict(payload.get("quality_summary") or {}),
            assumptions=tuple(str(a) for a in payload.get("assumptions", ())),
            estimation=dict(payload["estimation"]),
            holdout_validation=(
                dict(payload["holdout_validation"])
                if isinstance(payload.get("holdout_validation"), Mapping)
                else None
            ),
            failure_reasons=tuple(str(r) for r in payload.get("failure_reasons", ())),
            diagnostics=tuple(str(d) for d in payload.get("diagnostics", ())),
            limitations=tuple(str(i) for i in payload.get("limitations", ())),
            retest_requirements=_parse_retests_list(payload.get("retest_requirements")),
            reproducibility=_parse_manifest_dict(payload["reproducibility"]),
            replay_reference=_parse_replay_ref_dict(payload.get("replay_reference")),
            figures=_parse_figures_list(payload.get("figures")),
            summary=str(payload.get("summary") or ""),
        )
    if kind == "first_order_pid_comparison":
        return FirstOrderPIDReport(
            schema_version=int(payload.get("schema_version", REPORT_SCHEMA_VERSION)),
            report_kind="first_order_pid_comparison",
            report_id=str(payload["report_id"]),
            title=str(payload["title"]),
            created_at=str(payload["created_at"]),
            status=payload["status"],
            experiment_name=str(payload["experiment_name"]),
            model_ready_for_tuning=bool(payload.get("model_ready_for_tuning", False)),
            recommendation_status=str(payload.get("recommendation_status") or "blocked"),
            recommended_candidate_id=payload.get("recommended_candidate_id"),
            best_feasible_candidate_id=payload.get("best_feasible_candidate_id"),
            no_recommendation_reason=payload.get("no_recommendation_reason"),
            evidence=_parse_evidence_dict(payload["evidence"]),
            input_summary=dict(payload.get("input_summary") or {}),
            quality_summary=dict(payload.get("quality_summary") or {}),
            assumptions=tuple(str(a) for a in payload.get("assumptions", ())),
            identification=dict(payload["identification"]),
            holdout_validation=(
                dict(payload["holdout_validation"])
                if isinstance(payload.get("holdout_validation"), Mapping)
                else None
            ),
            pid_baseline=(
                dict(payload["pid_baseline"])
                if isinstance(payload.get("pid_baseline"), Mapping)
                else None
            ),
            pid_tuning=(
                dict(payload["pid_tuning"])
                if isinstance(payload.get("pid_tuning"), Mapping)
                else None
            ),
            candidate_table=_parse_candidate_rows(payload.get("candidate_table")),
            failure_reasons=tuple(str(r) for r in payload.get("failure_reasons", ())),
            diagnostics=tuple(str(d) for d in payload.get("diagnostics", ())),
            limitations=tuple(str(i) for i in payload.get("limitations", ())),
            retest_requirements=_parse_retests_list(payload.get("retest_requirements")),
            reproducibility=_parse_manifest_dict(payload["reproducibility"]),
            replay_reference=_parse_replay_ref_dict(payload.get("replay_reference")),
            figures=_parse_figures_list(payload.get("figures")),
            summary=str(payload.get("summary") or ""),
        )
    raise ValueError(f"不支持的报告类型 report_kind：{kind!r}")


def _attach_run_and_replay_to_report(
    report: AnalysisReport,
    *,
    run_record: SolidifiedRunResult | None,
    replay_ref: ReplayReferenceSummary | None,
) -> AnalysisReport:
    """将固化运行快照元数据与 T21 重放父子对照附加到已有报告实例上。"""
    code_snap, dep_snap = _extract_run_snapshots(run_record)
    manifest = report.reproducibility
    new_run_ids = dict(manifest.run_ids)
    if run_record is not None:
        new_run_ids["solidified_run_id"] = run_record.run_id
    if replay_ref is not None:
        new_run_ids["replay_parent_run_id"] = replay_ref.parent_run_id
        new_run_ids["replay_child_run_id"] = replay_ref.replay_run_id

    updated_manifest = replace(
        manifest,
        run_ids=new_run_ids,
        code_snapshot=code_snap if code_snap is not None else manifest.code_snapshot,
        dependency_snapshot=dep_snap if dep_snap is not None else manifest.dependency_snapshot,
    )
    extra_retests = _retest_from_replay_ref(replay_ref) if replay_ref is not None else []
    merged_retests: list[RetestRequirement] = list(report.retest_requirements)
    seen = {item.code for item in merged_retests}
    for item in extra_retests:
        _add_retest(
            merged_retests,
            seen,
            code=item.code,
            priority=item.priority,
            category=item.category,
            reason=item.reason,
            suggested_action=item.suggested_action,
        )

    evidence = report.evidence
    if replay_ref is not None:
        filtered_unverified = tuple(
            item
            for item in evidence.unverified_evidence
            if "尚未关联 T21 持久化运行离线重放记录" not in item
        )
        evidence = replace(evidence, unverified_evidence=filtered_unverified)

    return replace(
        report,
        evidence=evidence,
        reproducibility=updated_manifest,
        replay_reference=replay_ref if replay_ref is not None else report.replay_reference,
        retest_requirements=tuple(merged_retests),
    )


def record_report_in_run(ctx: Any, report: AnalysisReport) -> Path:
    """在固化运行上下文中记录确定性可重放报告载荷，供 T21 离线重放与 CLI 导出复用。"""
    return ctx.record_result(report.to_replayable_dict())


def export_report(
    report: AnalysisReport | Mapping[str, Any],
    output_dir: Path | str,
    *,
    json_name: str = "report.json",
    markdown_name: str = "report.md",
    include_figures: bool = True,
) -> ExportedReportBundle:
    """将阻尼或一阶 PID 报告导出为不可变 JSON、中文 Markdown 与静态图产物包。"""
    typed = (
        report
        if isinstance(report, (DampingReport, FirstOrderPIDReport))
        else report_from_dict(report)
    )
    out_root = _validate_export_output_dir(Path(output_dir))
    out_root.mkdir(parents=True, exist_ok=True)

    figures: tuple[ReportFigureRecord, ...] = typed.figures
    if include_figures:
        figures_dir = out_root / "figures"
        figures = (
            render_damping_report_figures(typed, figures_dir)
            if isinstance(typed, DampingReport)
            else render_first_order_pid_figures(typed, figures_dir)
        )

    final_report = replace(typed, figures=figures)
    md_text = (
        render_damping_report_markdown(final_report)
        if isinstance(final_report, DampingReport)
        else render_first_order_pid_report_markdown(final_report)
    )
    json_text = (
        json.dumps(final_report.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )

    json_path = _resolve_export_file_path(out_root, json_name, "json_name")
    markdown_path = _resolve_export_file_path(out_root, markdown_name, "markdown_name")
    json_sha = _atomic_write_text(json_path, json_text)
    md_sha = _atomic_write_text(markdown_path, md_text)
    return ExportedReportBundle(
        report_kind=final_report.report_kind,
        report_id=final_report.report_id,
        output_dir=out_root,
        json_path=json_path,
        markdown_path=markdown_path,
        figures=figures,
        json_sha256=json_sha,
        markdown_sha256=md_sha,
        replay_reference=final_report.replay_reference,
    )


def _resolve_export_replay_ref(
    workspace: Path | str,
    safe_run_id: str,
    record: SolidifiedRunResult,
    *,
    replay_run_id: str | None,
    run_replay: bool,
    tolerance: ReplayToleranceConfig | None,
    require_input: bool,
    require_integrity_manifest: bool,
    auto_start: bool,
    timeout_s: float | None,
) -> ReplayReferenceSummary | None:
    """复用 T21 replay 与 run_store 公开接口解析导出报告要附带的重放父子对照摘要。"""
    if run_replay:
        replay_res = replay_run(
            workspace,
            safe_run_id,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
            auto_start=auto_start,
            timeout_s=timeout_s,
        )
        return summarize_replay_result(replay_res)
    if replay_run_id is not None:
        child_record = get_run_record(workspace, validate_run_id(replay_run_id))
        return summarize_existing_replay_pair(
            workspace,
            record,
            child_record,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
        )
    if record.parent_run_id is not None:
        parent_record = get_run_record(workspace, record.parent_run_id)
        return summarize_existing_replay_pair(
            workspace,
            parent_record,
            record,
            tolerance=tolerance,
            require_input=require_input,
            require_integrity_manifest=require_integrity_manifest,
        )
    return None


def export_report_from_run(
    workspace: Path | str,
    run_id: str,
    *,
    output_dir: Path | str | None = None,
    replay_run_id: str | None = None,
    run_replay: bool = False,
    tolerance: ReplayToleranceConfig | None = None,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
    include_figures: bool = True,
    auto_start: bool = True,
    timeout_s: float | None = None,
) -> ExportedReportBundle:
    """复用 run_store 与 replay 公开接口读取固化运行报告、可选关联重放并导出完整产物包。"""
    if run_replay and replay_run_id is not None:
        raise ValueError("run_replay=True 与 replay_run_id 不能同时指定。")
    safe_run_id = validate_run_id(run_id)
    record = get_run_record(workspace, safe_run_id)
    payload = _extract_report_from_run_record(record)
    report = report_from_dict(payload)
    replay_ref = _resolve_export_replay_ref(
        workspace,
        safe_run_id,
        record,
        replay_run_id=replay_run_id,
        run_replay=run_replay,
        tolerance=tolerance,
        require_input=require_input,
        require_integrity_manifest=require_integrity_manifest,
        auto_start=auto_start,
        timeout_s=timeout_s,
    )

    enriched = _attach_run_and_replay_to_report(
        report,
        run_record=record,
        replay_ref=replay_ref,
    )
    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else (record.workspace / PROJECT_DIR_NAME / DEFAULT_REPORTS_DIRNAME / enriched.report_id)
    )
    return export_report(enriched, target_dir, include_figures=include_figures)
