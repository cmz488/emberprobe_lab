"""独立阻尼分析报告、一阶模型 PID 对照报告与离线复核结果的中文 Markdown 渲染器。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from emberlab.report_models import (
    CandidateTableRow,
    DampingReport,
    EvidenceDeclaration,
    FirstOrderPIDReport,
    ReplayReferenceSummary,
    ReportFigureRecord,
    ReportReplayVerificationResult,
    ReproducibilityManifest,
    RetestRequirement,
)

ORIGIN_LABELS = {
    "real_hardware_measurement": "真实硬件实测（已附真机证据引用）",
    "simulated_recording": "模拟/内置教学录制样本（非真实 MCU 实测）",
    "recorded_unverified_hardware": "录制数据（尚未附真机硬件采集证明）",
}

LAYER_LABELS = {
    "measured": "实测/录制观测序列",
    "fitted": "模型拟合曲线与拟合残差",
    "holdout_prediction": "独立留出验证预测与残差",
    "control_simulation": "PID 闭环控制仿真预测（非实测）",
}


def _fmt_num(value: object, digits: int = 4) -> str:
    """将可选数值格式化为紧凑可读文本，空值显示 `-`。"""
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.{digits}g}"
    return str(value)


def _fmt_range(value: object, unit: str = "") -> str:
    """将二元区间格式化为 `[lo, hi] unit`。"""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 2:
        suffix = f" {unit}" if unit else ""
        return f"[{_fmt_num(value[0])}, {_fmt_num(value[1])}]{suffix}"
    return "-"


def _render_evidence_section(evidence: EvidenceDeclaration) -> list[str]:
    """渲染证据来源声明、数据层级区分与未验证证据清单。"""
    origin_text = ORIGIN_LABELS.get(evidence.evidence_origin, evidence.evidence_origin)
    layers_text = "、".join(
        f"`{layer}`（{LAYER_LABELS.get(layer, layer)}）"
        for layer in evidence.evidence_layers_present
    )
    lines = [
        "## 证据来源与分级声明",
        "",
        f"> **重要声明**：{evidence.simulation_not_equal_measurement_notice}",
        "",
        "| 证据项 | 值 |",
        "| --- | --- |",
        f"| 证据来源 (`evidence_origin`) | `{evidence.evidence_origin}`（{origin_text}） |",
        f"| 是否真实 MCU 硬件实测 (`hardware_measured`) | `{evidence.hardware_measured}` |",
        f"| 是否向硬件写入 (`hardware_written`) | `{evidence.hardware_written}` |",
        f"| 真机证据引用 (`hardware_evidence_ref`) | `{evidence.hardware_evidence_ref or '-'}` |",
        f"| 包含的数据/计算层级 | {layers_text or '-'} |",
        "",
    ]
    if evidence.unverified_evidence:
        lines.append("### 明确列出的未验证证据")
        lines.append("")
        for idx, item in enumerate(evidence.unverified_evidence, start=1):
            lines.append(f"{idx}. {item}")
        lines.append("")
    return lines


def _render_retest_section(items: Sequence[RetestRequirement]) -> list[str]:
    """渲染结构化补测需求表。"""
    lines = ["## 补测需求与后续动作", ""]
    if not items:
        lines.append("当前无额外补测阻塞项（仍须遵守上述未验证证据与人工确认边界）。")
        lines.append("")
        return lines
    lines.extend(
        [
            "| 编号 | 优先级 | 类别 | 原因 | 建议补测/核查动作 |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for item in items:
        lines.append(
            f"| `{item.code}` | `{item.priority}` | {item.category} | "
            f"{item.reason} | {item.suggested_action} |"
        )
    lines.append("")
    return lines


def _render_figures_section(figures: Sequence[ReportFigureRecord]) -> list[str]:
    """渲染静态图表产物清单与 Markdown 图片引用。"""
    lines = ["## 静态图表产物", ""]
    if not figures:
        lines.append("本次导出未附带静态图表。")
        lines.append("")
        return lines
    for fig in figures:
        layers = ", ".join(f"`{item}`" for item in fig.evidence_layers)
        lines.extend(
            [
                f"### {fig.title}",
                "",
                f"- 文件：`{fig.rel_path}`（SHA-256：`{fig.sha256[:16]}...`，"
                f"{fig.size_bytes} 字节）",
                f"- 证据层：{layers}",
                f"- 说明：{fig.description}",
                "",
                f"![{fig.title}]({fig.rel_path})",
                "",
            ]
        )
    return lines


def _render_replay_section(replay_ref: ReplayReferenceSummary | None) -> list[str]:
    """渲染 T21 离线重放父子运行与差异对照摘要。"""
    lines = ["## T21 离线重放与差异对照", ""]
    if replay_ref is None:
        lines.append(
            "本次报告尚未关联 T21 持久化运行离线重放记录；"
            "可通过 `emberlab report verify` 关联复核。"
        )
        lines.append("")
        return lines
    parent_cell = f"`{replay_ref.parent_run_id}`（状态：`{replay_ref.parent_status}`）"
    child_cell = f"`{replay_ref.replay_run_id or '-'}`（状态：`{replay_ref.replay_status or '-'}`）"
    mat_cell = f"`{replay_ref.materials_complete}` / `{replay_ref.materials_intact}`"
    int_cell = (
        f"present=`{replay_ref.integrity_manifest_present}`, "
        f"verified=`{replay_ref.integrity_verified}`"
    )
    guard_cell = (
        f"hardware_allowed=`{replay_ref.hardware_access_allowed}`, "
        f"blocked_attempts=`{replay_ref.blocked_hardware_attempts}`"
    )
    diff_cell = (
        f"`{replay_ref.numeric_comparison_count}` / `{replay_ref.value_difference_count}`"
    )
    lines.extend(
        [
            "| 重放核对项 | 结果 |",
            "| --- | --- |",
            f"| 父运行标识 (`parent_run_id`) | {parent_cell} |",
            f"| 重放运行标识 (`replay_run_id`) | {child_cell} |",
            f"| 重放结论 (`verdict`) | `{replay_ref.verdict}` |",
            f"| 数值容差判定 (`within_tolerance`) | `{replay_ref.within_tolerance}` |",
            f"| 是否执行固化快照代码 (`code_executed`) | `{replay_ref.code_executed}` |",
            f"| 持久材料完整/防篡改 (`complete`/`intact`) | {mat_cell} |",
            f"| 完整性清单 (`integrity.json`) | {int_cell} |",
            f"| 离线硬件守卫 | {guard_cell} |",
            f"| 数值核对项 / 差异项 | {diff_cell} |",
            "",
        ]
    )
    if replay_ref.missing_items:
        lines.append("**缺失持久材料**：")
        for item in replay_ref.missing_items:
            lines.append(f"- `[{item.get('category')}]` `{item.get('path')}`：{item.get('reason')}")
        lines.append("")
    if replay_ref.tampered_items:
        lines.append("**篡改或完整性异常**：")
        for item in replay_ref.tampered_items:
            lines.append(f"- `[{item.get('category')}]` `{item.get('path')}`：{item.get('reason')}")
        lines.append("")
    if replay_ref.value_differences:
        lines.append("**重放差异明细**：")
        for item in replay_ref.value_differences[:12]:
            lines.append(
                f"- `{item.get('field_path')}` (`{item.get('kind')}`)：{item.get('reason')}"
            )
        lines.append("")
    if replay_ref.summary:
        lines.append(f"说明：{replay_ref.summary}")
        lines.append("")
    return lines


def _render_reproducibility_section(manifest: ReproducibilityManifest) -> list[str]:
    """渲染可复算清单（算法版本、运行标识、输入引用、代码与依赖快照）。"""
    lines = [
        "## 可复算清单",
        "",
        f"- 报告协议版本：`schema_version={manifest.schema_version}` | "
        f"报告算法版本：`{manifest.report_algorithm_version}` | "
        f"hardware_written=`{manifest.hardware_written}`",
        "- 算法版本："
        + "，".join(f"`{k}={v}`" for k, v in manifest.algorithm_versions.items()),
        "- 运行标识："
        + "，".join(f"`{k}={v or '-'}`" for k, v in manifest.run_ids.items()),
        "",
    ]
    if manifest.input_refs:
        lines.append("### 输入数据引用")
        lines.append("")
        for ref in manifest.input_refs:
            role = ref.get("role", "input")
            ds_id = ref.get("dataset_id") or "-"
            sess_id = ref.get("session_id") or "-"
            tr = _fmt_range(ref.get("time_range"), str(ref.get("time_unit") or ""))
            lines.append(
                f"- `{role}`：dataset=`{ds_id}`，session=`{sess_id}`，"
                f"source=`{ref.get('source_ref') or '-'}`，区间={tr}"
            )
        lines.append("")
    if manifest.code_snapshot:
        lines.append(
            f"- 固化代码快照：`{manifest.code_snapshot.get('snapshot_file')}` "
            f"(sha256=`{str(manifest.code_snapshot.get('sha256', ''))[:16]}...`)"
        )
    if manifest.dependency_snapshot:
        lines.append(
            f"- 依赖环境快照：Python `{manifest.dependency_snapshot.get('python_version')}`，"
            f"平台 `{manifest.dependency_snapshot.get('platform')}`，"
            f"包版本 `{manifest.dependency_snapshot.get('emberprobe_lab_version')}`"
        )
    if manifest.recompute_steps:
        lines.append("")
        lines.append("### 离线复算步骤")
        lines.append("")
        for idx, step in enumerate(manifest.recompute_steps, start=1):
            lines.append(f"{idx}. {step}")
    lines.append("")
    return lines


def _render_bullets(heading: str, items: Sequence[str], empty_text: str) -> list[str]:
    """渲染统一格式的二级标题无序列表。"""
    lines = [f"## {heading}", ""]
    if not items:
        lines.append(empty_text)
        lines.append("")
        return lines
    for item in items:
        lines.append(f"- {item}")
    lines.append("")
    return lines


def _render_damping_model_section(est: Mapping[str, object]) -> list[str]:
    """渲染阻尼估计的无量纲参数、拟合误差、物理约束判定与区间敏感性表。"""
    lines = ["## 阻尼估计结果（拟合层）", ""]
    model = est.get("model")
    if not isinstance(model, Mapping):
        lines.append("本次自由衰减记录**不可辨识**，未生成阻尼比与频率模型参数。")
        lines.append("")
        return lines

    unc = est.get("uncertainty") if isinstance(est.get("uncertainty"), Mapping) else {}
    fit_m = est.get("fit_metrics") if isinstance(est.get("fit_metrics"), Mapping) else {}
    f_unit = str(model.get("frequency_unit") or "Hz")
    w_unit = str(model.get("angular_frequency_unit") or "rad/s")
    d_unit = str(model.get("decay_rate_unit") or "1/s")
    out_unit = str(model.get("output_unit") or "")

    lines.extend(
        [
            "| 参数 | 估计值 | 单位 | 标准误 | 95% 置信区间 |",
            "| --- | --- | --- | --- | --- |",
            f"| 阻尼比 (`zeta`) | {_fmt_num(model.get('damping_ratio'), 5)} | "
            f"{model.get('damping_ratio_unit')} | {_fmt_num(unc.get('damping_ratio_std_error'))} | "
            f"{_fmt_range(unc.get('damping_ratio_ci_95'))} |",
            f"| 阻尼振荡频率 (`f_d`) | {_fmt_num(model.get('damped_frequency'), 5)} | "
            f"{f_unit} | {_fmt_num(unc.get('damped_frequency_std_error'))} | "
            f"{_fmt_range(unc.get('damped_frequency_ci_95'), f_unit)} |",
            f"| 固有频率 (`f_n`) | {_fmt_num(model.get('natural_frequency'), 5)} | "
            f"{f_unit} | {_fmt_num(unc.get('natural_frequency_std_error'))} | "
            f"{_fmt_range(unc.get('natural_frequency_ci_95'), f_unit)} |",
            f"| 阻尼角频率 (`omega_d`) / 固有角频率 (`omega_n`) | "
            f"{_fmt_num(model.get('damped_angular_frequency'), 5)} / "
            f"{_fmt_num(model.get('natural_angular_frequency'), 5)} | {w_unit} | - | - |",
            f"| 衰减率 (`sigma`) | {_fmt_num(model.get('decay_rate'), 5)} | {d_unit} | "
            f"{_fmt_num(unc.get('decay_rate_std_error'))} | - |",
            "",
            f"- 拟合指标（仅拟合区间，非留出验证）：RMSE={_fmt_num(fit_m.get('rmse'))} {out_unit}，"
            f"偏差={_fmt_num(fit_m.get('bias'))} {out_unit}，"
            f"最大绝对误差={_fmt_num(fit_m.get('max_abs_error'))} {out_unit}，"
            f"R²={_fmt_num(fit_m.get('r2'), 5)}",
            f"- 可用振荡周期 / 总周期：{_fmt_num(est.get('usable_cycles'))} / "
            f"{_fmt_num(est.get('total_cycles'))} | 初始 SNR：{_fmt_num(est.get('initial_snr'))}",
            "",
        ]
    )

    phys = est.get("physical_damping")
    lines.append("### 有量纲物理阻尼系数判定")
    lines.append("")
    if isinstance(phys, Mapping):
        lines.append(
            f"- 阻尼系数：`{_fmt_num(phys.get('damping_coefficient'), 5)}` "
            f"{phys.get('damping_coefficient_unit')}（标准误 "
            f"{_fmt_num(phys.get('damping_coefficient_std_error'))}）；"
            f"刚度：`{_fmt_num(phys.get('stiffness'), 5)}` {phys.get('stiffness_unit')}；"
            f"标定依据：{phys.get('evidence')}"
        )
    else:
        reasons = est.get("physical_damping_rejection_reasons") or []
        lines.append(
            "- **未输出有量纲物理阻尼系数**（拒绝原因："
            + (", ".join(f"`{r}`" for r in reasons) if reasons else "缺少校准物理约束")
            + "）。"
        )
    lines.append("")

    sens = est.get("interval_sensitivity")
    if isinstance(sens, Mapping):
        lines.extend(
            [
                "### 区间敏感性分析",
                "",
                f"- 状态：`{sens.get('status')}` | 独立可辨识子区间数："
                f"`{sens.get('distinct_identifiable_count')}` | "
                f"阻尼比相对离散度：`{_fmt_num(sens.get('damping_ratio_relative_spread'))}` | "
                f"固有频率相对离散度：`{_fmt_num(sens.get('natural_frequency_relative_spread'))}`",
                f"- 摘要：{sens.get('summary')}",
                "",
            ]
        )
    return lines


def render_damping_report_markdown(report: DampingReport) -> str:
    """将独立自由衰减阻尼分析报告渲染为完整中文 Markdown。"""
    est = report.estimation
    inp = report.input_summary
    qual = report.quality_summary
    lines = [
        f"# {report.title}",
        "",
        f"- 报告标识：`{report.report_id}` | 类型：`{report.report_kind}` | "
        f"状态：`{report.status}` | 生成时间：`{report.created_at}`",
        f"- 实验名称：`{report.experiment_name}` | "
        f"允许直接进入 PID 整定：`{report.ready_for_tuning}`（自由衰减分析恒禁止直接整定）",
        "",
    ]
    lines.extend(_render_evidence_section(report.evidence))
    ds_sess = f"`{inp.get('dataset_id') or '-'}` / `{inp.get('session_id') or '-'}`"
    fw_clk = f"`{inp.get('firmware') or '-'}` / `{inp.get('clock_source') or '-'}`"
    out_ch = f"`{inp.get('output_channel_id')}`（`{inp.get('output_unit') or '未知'}`）"
    span_txt = _fmt_range(inp.get("time_range"), str(inp.get("time_unit") or ""))
    lines.extend(
        [
            "## 输入与数据质量摘要",
            "",
            "| 字段 | 值 |",
            "| --- | --- |",
            f"| 数据集 / 会话 | {ds_sess} |",
            f"| 固件 / 时钟来源 | {fw_clk} |",
            f"| 输出通道与单位 | {out_ch} |",
            f"| 有效区间与样本数 | {span_txt}，共 `{inp.get('sample_count')}` 点 |",
            f"| 质量标记 (`quality_flags`) | `{', '.join(qual.get('quality_flags', [])) or '-'}` |",
            f"| 缺失区间数 | `{qual.get('missing_interval_count', 0)}` |",
            "",
        ]
    )
    lines.extend(_render_bullets("模型假设", report.assumptions, "无额外声明假设。"))
    lines.extend(_render_damping_model_section(est))

    if report.holdout_validation is not None:
        hv = report.holdout_validation
        hm = hv.get("metrics") if isinstance(hv.get("metrics"), Mapping) else {}
        lines.extend(
            [
                "## 独立留出复现验证（留出预测层）",
                "",
                f"- 验证状态：`{hv.get('status')}` | "
                f"留出数据集：`{hv.get('validation_dataset_id') or '-'}`",
                f"- 验证误差：RMSE={_fmt_num(hm.get('rmse'))} {hm.get('unit') or ''}，"
                f"|偏差|={_fmt_num(hm.get('abs_bias'))} {hm.get('unit') or ''}，"
                f"R²={_fmt_num(hm.get('r2'), 5)}",
                "",
            ]
        )

    lines.extend(
        _render_bullets("失败原因与阻断明细", report.failure_reasons, "无阻断性失败原因。")
    )
    diag_lim = [*report.diagnostics, *report.limitations]
    lines.extend(_render_bullets("诊断与局限说明", diag_lim, "无。"))
    lines.extend(_render_retest_section(report.retest_requirements))
    lines.extend(_render_figures_section(report.figures))
    lines.extend(_render_replay_section(report.replay_reference))
    lines.extend(_render_reproducibility_section(report.reproducibility))
    return "\n".join(lines).rstrip() + "\n"


def _format_settling_cell(row: CandidateTableRow, time_unit: str) -> str:
    """格式化候选表中的调节时间单元格，未入带明确标出未稳定原因。"""
    if row.settled and row.settling_time is not None:
        return f"{_fmt_num(row.settling_time)} {time_unit}"
    reason = row.settling_status_reason or "unsettled"
    return f"未稳定 (`{reason}`)"


def _render_candidate_table(
    rows: Sequence[CandidateTableRow],
    *,
    time_unit: str,
    output_unit: str,
    control_unit: str,
) -> list[str]:
    """渲染 PID 基线与全部候选参数的完整 Markdown 对照表。"""
    lines = ["## PID 候选参数对照表（控制仿真层 · 非实测）", ""]
    if not rows:
        lines.append("本次报告未产生可对照的 PID 仿真候选（可能因模型未通过验证门禁而阻断）。")
        lines.append("")
        return lines
    lines.extend(
        [
            "| 候选 ID | 来源阶段 | 可行 / 排名 | Kp | Ki | Kd | 超调 (%) | "
            f"调节时间 ({time_unit}) | 稳态误差 ({output_unit}) | IAE | "
            f"峰值控制量 ({control_unit}) | 饱和占比 | 淘汰/违约原因 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        role_tag = f"**{row.candidate_id}** (基线)" if row.is_baseline else row.candidate_id
        rank_text = (
            f"可行 / #{row.rank}"
            if (row.feasible and row.rank is not None)
            else ("可行 (基线)" if row.feasible else "淘汰")
        )
        elim = "；".join(row.elimination_reasons) if row.elimination_reasons else "-"
        sat_pct = (
            f"{row.saturation_fraction * 100.0:.1f}%"
            if row.saturation_fraction is not None
            else "-"
        )
        lines.append(
            f"| {role_tag} | `{row.generation_stage}` | {rank_text} | "
            f"{_fmt_num(row.kp, 5)} {row.kp_unit} | {_fmt_num(row.ki, 5)} {row.ki_unit} | "
            f"{_fmt_num(row.kd, 5)} {row.kd_unit} | {_fmt_num(row.overshoot_percent, 4)} | "
            f"{_format_settling_cell(row, time_unit)} | {_fmt_num(row.steady_state_error, 4)} | "
            f"{_fmt_num(row.iae, 4)} | {_fmt_num(row.peak_applied_control, 4)} | "
            f"{sat_pct} | {elim} |"
        )
    lines.append("")
    return lines


def _render_first_order_sections(report: FirstOrderPIDReport) -> list[str]:
    """渲染一阶模型辨识与独立留出验证核心章节。"""
    ident = report.identification
    model = ident.get("model") if isinstance(ident.get("model"), Mapping) else None
    fit_m = ident.get("fit_metrics") if isinstance(ident.get("fit_metrics"), Mapping) else {}
    unc = ident.get("uncertainty") if isinstance(ident.get("uncertainty"), Mapping) else {}
    lines = ["## 一阶系统辨识结果（拟合层）", ""]
    if model is None:
        lines.append("本次一阶模型**不可辨识**，未生成模型参数并已阻断后续整定。")
        lines.append("")
    else:
        lines.extend(
            [
                "| 参数 | 估计值 | 单位 | 标准误 | 95% 置信区间 |",
                "| --- | --- | --- | --- | --- |",
                f"| 静态增益 (`K`) | {_fmt_num(model.get('gain'), 5)} | {model.get('gain_unit')} | "
                f"{_fmt_num(unc.get('gain_std_error'))} | {_fmt_range(unc.get('gain_ci_95'))} |",
                f"| 时间常数 (`tau`) | {_fmt_num(model.get('time_constant'), 5)} | "
                f"{model.get('time_constant_unit')} | "
                f"{_fmt_num(unc.get('time_constant_std_error'))} | "
                f"{_fmt_range(unc.get('time_constant_ci_95'))} |",
                "",
                f"- 拟合指标（仅拟合区间）：RMSE={_fmt_num(fit_m.get('rmse'))} "
                f"{fit_m.get('unit') or ''}，偏差={_fmt_num(fit_m.get('bias'))}，"
                f"最大绝对误差={_fmt_num(fit_m.get('max_abs_error'))}，"
                f"R²={_fmt_num(fit_m.get('r2'), 5)}",
                "",
            ]
        )

    lines.append("## 独立留出验证结果（留出预测层）")
    lines.append("")
    hv = report.holdout_validation
    if not isinstance(hv, Mapping):
        lines.append("尚未提供独立留出验证结果，模型状态未验证，禁止进入 PID 参数整定。")
        lines.append("")
        return lines

    hm = hv.get("metrics") if isinstance(hv.get("metrics"), Mapping) else {}
    ov = hv.get("overlap") if isinstance(hv.get("overlap"), Mapping) else {}
    lines.extend(
        [
            f"- 验证状态：`{hv.get('status')}` | "
            f"允许进入整定 (`ready_for_tuning`)：`{hv.get('ready_for_tuning')}`",
            f"- 独立性/重叠核查：overlap=`{ov.get('overlap_detected')}`，"
            f"leakage=`{ov.get('leakage_detected')}`（{ov.get('summary') or '-'}）",
            f"- 留出误差：RMSE={_fmt_num(hm.get('rmse'))} {hm.get('unit') or ''}，"
            f"|偏差|={_fmt_num(hm.get('abs_bias'))} {hm.get('unit') or ''}，"
            f"最大绝对误差={_fmt_num(hm.get('max_abs_error'))}，"
            f"R²={_fmt_num(hm.get('r2'), 5)}",
            "",
        ]
    )
    return lines


def render_first_order_pid_report_markdown(report: FirstOrderPIDReport) -> str:
    """将独立一阶模型辨识与 PID 对照报告渲染为完整中文 Markdown。"""
    inp = report.input_summary
    qual = report.quality_summary
    ident = report.identification
    time_unit = str(ident.get("time_unit") or "s")
    out_unit = str(ident.get("output_unit") or "")
    in_unit = str(ident.get("input_unit") or "")

    lines = [
        f"# {report.title}",
        "",
        f"- 报告标识：`{report.report_id}` | 类型：`{report.report_kind}` | "
        f"状态：`{report.status}` | 生成时间：`{report.created_at}`",
        f"- 实验名称：`{report.experiment_name}` | "
        f"模型通过整定门禁：`{report.model_ready_for_tuning}` | "
        f"推荐结论：`{report.recommendation_status}`",
        f"- 推荐候选：`{report.recommended_candidate_id or '-'}` | "
        f"最优可行候选：`{report.best_feasible_candidate_id or '-'}`",
    ]
    if report.no_recommendation_reason:
        lines.append(f"- 未推荐原因：{report.no_recommendation_reason}")
    lines.append("")

    lines.extend(_render_evidence_section(report.evidence))
    fit_ds = f"`{inp.get('fit_dataset_id') or '-'}` / `{inp.get('fit_session_id') or '-'}`"
    val_ds = (
        f"`{inp.get('validation_dataset_id') or '-'}` / "
        f"`{inp.get('validation_session_id') or '-'}`"
    )
    lines.extend(
        [
            "## 输入与数据质量摘要",
            "",
            "| 字段 | 值 |",
            "| --- | --- |",
            f"| 拟合数据集 / 会话 | {fit_ds} |",
            f"| 留出数据集 / 会话 | {val_ds} |",
            f"| 实际输入通道 | `{inp.get('input_channel_id') or '-'}`（`{in_unit or '未知'}`） |",
            f"| 测量输出通道 | `{inp.get('output_channel_id') or '-'}`（`{out_unit or '未知'}`） |",
            f"| 拟合区间与样本数 | {_fmt_range(inp.get('fit_time_range'), time_unit)}，"
            f"共 `{inp.get('fit_sample_count')}` 点 |",
            f"| 质量标记 (`quality_flags`) | `{', '.join(qual.get('quality_flags', [])) or '-'}` |",
            "",
        ]
    )
    lines.extend(_render_bullets("模型与整定假设", report.assumptions, "无额外声明假设。"))
    lines.extend(_render_first_order_sections(report))
    lines.extend(
        _render_candidate_table(
            report.candidate_table,
            time_unit=time_unit,
            output_unit=out_unit or "y",
            control_unit=in_unit or "u",
        )
    )
    lines.extend(
        _render_bullets("失败原因与阻断明细", report.failure_reasons, "无阻断性失败原因。")
    )
    diag_lim = [*report.diagnostics, *report.limitations]
    lines.extend(_render_bullets("诊断与局限说明", diag_lim, "无。"))
    lines.extend(_render_retest_section(report.retest_requirements))
    lines.extend(_render_figures_section(report.figures))
    lines.extend(_render_replay_section(report.replay_reference))
    lines.extend(_render_reproducibility_section(report.reproducibility))
    return "\n".join(lines).rstrip() + "\n"


def render_report_verification_markdown(result: ReportReplayVerificationResult) -> str:
    """将离线报告复核与重放核对结果渲染为中文 Markdown。"""
    lines = [
        f"# 辨识与整定报告离线复核结果（{result.report_kind}）",
        "",
        f"- 报告标识：`{result.report_id}` | 复核结论：`{result.verdict}` | "
        f"通过：`{result.passed}`",
        f"- 指标复算：`{result.metrics_verified}` | 候选排序复核：`{result.ranking_verified}` | "
        f"静态图校验：`{result.figures_verified}` | T21 重放校验：`{result.replay_verified}`",
        f"- 证据来源：`{result.evidence_origin}` | 真实硬件实测：`{result.hardware_measured}` | "
        f"离线复核硬件访问：`{result.hardware_accessed}`",
        "",
        "## 核验检查明细",
        "",
        "| 检查项 | 类别 | 结果 | 详情 |",
        "| --- | --- | --- | --- |",
    ]
    for chk in result.checks:
        status = "PASS" if chk.passed else "FAIL"
        lines.append(f"| `{chk.check_id}` | `{chk.category}` | **{status}** | {chk.detail} |")
    lines.append("")

    if result.mismatches:
        lines.extend(_render_bullets("发现的偏差与失败项", result.mismatches, "无。"))
    lines.extend(_render_retest_section(result.retest_requirements))
    if result.unverified_evidence:
        lines.extend(_render_bullets("未验证证据清单", result.unverified_evidence, "无。"))
    lines.extend(_render_replay_section(result.replay_reference))
    lines.append(f"说明：{result.summary}")
    lines.append("")
    return "\n".join(lines)
