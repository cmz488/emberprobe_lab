"""辨识与 PID 整定报告静态图表生成（基于 Matplotlib Agg，无 GUI 依赖）。"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from emberlab.report_models import (
    DampingReport,
    FirstOrderPIDReport,
    ReportEvidenceOrigin,
    ReportFigureRecord,
    SeriesEvidenceLayer,
)

DEFAULT_FIGURE_DPI = 130
MAX_PLOTTED_CANDIDATES = 4


def _ensure_mpl_config_dir() -> None:
    """将 Matplotlib 配置与缓存目录定向至系统临时目录，避免污染用户主目录。"""
    if os.environ.get("MPLCONFIGDIR"):
        return
    mpl_dir = Path(tempfile.gettempdir()) / "emberlab-mplconfig"
    mpl_dir.mkdir(parents=True, exist_ok=True)
    os.environ["MPLCONFIGDIR"] = str(mpl_dir)


def _create_figure(figsize: tuple[float, float]) -> Any:
    """延迟加载 Matplotlib Figure 并确保配置目录落在系统临时目录内。"""
    _ensure_mpl_config_dir()
    from matplotlib.figure import Figure

    return Figure(figsize=figsize)


def _measured_label(origin: ReportEvidenceOrigin) -> str:
    """根据证据来源生成不产生伪装歧义的观测数据图例标签。"""
    if origin == "real_hardware_measurement":
        return "Measured (Real Hardware)"
    if origin == "simulated_recording":
        return "Recorded Input (Simulated Sample - Not Real MCU)"
    return "Recorded Output (Unverified Hardware)"


def _origin_banner(origin: ReportEvidenceOrigin) -> str:
    """生成图底显式证据来源与非真机警示横幅。"""
    if origin == "real_hardware_measurement":
        return "Evidence: real_hardware_measurement | hardware_written=False"
    if origin == "simulated_recording":
        return "Evidence: simulated_recording (NOT Real MCU Measurement) | hardware_written=False"
    return "Evidence: recorded_unverified_hardware | hardware_written=False"


def _finite_pair(xv: object, yv: object) -> tuple[float, float] | None:
    """将一对候选坐标值转换为有限浮点二元组，非法或非有限时返回 None。"""
    if isinstance(xv, bool) or isinstance(yv, bool):
        return None
    if not isinstance(xv, (int, float)) or not isinstance(yv, (int, float)):
        return None
    xf, yf = float(xv), float(yv)
    return (xf, yf) if (np.isfinite(xf) and np.isfinite(yf)) else None


def _to_clean_xy(
    raw_x: object,
    raw_y: object,
) -> tuple[np.ndarray, np.ndarray] | None:
    """将 JSON 列表安全转换为等长且仅保留有限点的 (x, y) 浮点数组对。"""
    if not isinstance(raw_x, Sequence) or not isinstance(raw_y, Sequence):
        return None
    if len(raw_x) == 0 or len(raw_x) != len(raw_y):
        return None
    xs: list[float] = []
    ys: list[float] = []
    for xv, yv in zip(raw_x, raw_y, strict=True):
        pair = _finite_pair(xv, yv)
        if pair is not None:
            xs.append(pair[0])
            ys.append(pair[1])
    if not xs:
        return None
    return (np.asarray(xs, dtype=np.float64), np.asarray(ys, dtype=np.float64))


def _merge_layers(
    target: list[SeriesEvidenceLayer],
    items: Sequence[SeriesEvidenceLayer],
) -> None:
    """按顺序合并去重的证据层级标记。"""
    for item in items:
        if item not in target:
            target.append(item)


def _save_figure_record(
    fig: Any,
    figures_dir: Path,
    *,
    figure_id: str,
    filename: str,
    title: str,
    description: str,
    evidence_layers: Sequence[SeriesEvidenceLayer],
    rel_prefix: str = "figures",
) -> ReportFigureRecord:
    """通过 Agg 渲染器保存 PNG 并计算不可变 SHA-256 与体积记录。"""
    _ensure_mpl_config_dir()
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    figures_dir.mkdir(parents=True, exist_ok=True)
    target = figures_dir / filename
    FigureCanvasAgg(fig)
    fig.savefig(target, dpi=DEFAULT_FIGURE_DPI, bbox_inches="tight")
    raw = target.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return ReportFigureRecord(
        figure_id=figure_id,
        filename=filename,
        rel_path=f"{rel_prefix}/{filename}",
        title=title,
        description=description,
        evidence_layers=tuple(evidence_layers),
        sha256=digest,
        size_bytes=len(raw),
    )


def _plot_damping_primary(
    report: DampingReport,
    figures_dir: Path,
    *,
    rel_prefix: str,
) -> ReportFigureRecord:
    """绘制自由衰减主图：实测/录制衰减响应 vs 拟合曲线及拟合残差（含失败状态说明）。"""
    est = report.estimation
    origin = report.evidence.evidence_origin
    out_unit = str(est.get("output_unit") or "raw")
    time_unit = str(est.get("time_unit") or "s")

    fig = _create_figure(figsize=(8.6, 5.4))
    ax_top = fig.add_subplot(2, 1, 1)
    ax_bot = fig.add_subplot(2, 1, 2, sharex=ax_top)

    meas_xy = _to_clean_xy(est.get("timestamps"), est.get("measured_output"))
    fit_xy = _to_clean_xy(est.get("timestamps"), est.get("fitted_output"))
    res_xy = _to_clean_xy(est.get("timestamps"), est.get("residuals"))

    layers: list[SeriesEvidenceLayer] = ["measured"]
    if meas_xy is not None:
        ax_top.plot(
            meas_xy[0],
            meas_xy[1],
            color="#1f77b4",
            linewidth=1.5,
            label=_measured_label(origin),
        )
    else:
        ax_top.text(
            0.5,
            0.5,
            "No valid finite output samples available",
            ha="center",
            va="center",
            transform=ax_top.transAxes,
        )

    if fit_xy is not None:
        layers.append("fitted")
        ax_top.plot(
            fit_xy[0],
            fit_xy[1],
            color="#d62728",
            linestyle="--",
            linewidth=1.6,
            label="Fitted (Underdamped Free Decay)",
        )
    else:
        reasons = ", ".join(str(r) for r in report.failure_reasons) or "unidentifiable"
        ax_top.set_title(f"Free Decay Output (FIT BLOCKED: {reasons})", fontsize=10)

    if fit_xy is not None:
        ax_top.set_title("Free Decay Response: Observation vs Fitted Model", fontsize=11)
    ax_top.set_ylabel(f"Output ({out_unit})")
    ax_top.grid(True, alpha=0.3)
    if meas_xy is not None or fit_xy is not None:
        ax_top.legend(loc="best", fontsize=8)

    if res_xy is not None:
        ax_bot.axhline(0.0, color="#666666", linewidth=0.9, linestyle=":")
        ax_bot.plot(
            res_xy[0],
            res_xy[1],
            color="#2ca02c",
            linewidth=1.2,
            label="Fit Residual (Measured - Fitted)",
        )
        ax_bot.legend(loc="best", fontsize=8)
    else:
        ax_bot.text(
            0.5,
            0.5,
            "Residuals unavailable (estimation rejected / unidentifiable)",
            ha="center",
            va="center",
            transform=ax_bot.transAxes,
            fontsize=9,
        )
    ax_bot.set_xlabel(f"Time ({time_unit})")
    ax_bot.set_ylabel(f"Residual ({out_unit})")
    ax_bot.grid(True, alpha=0.3)

    fig.suptitle(_origin_banner(origin), fontsize=8.5, y=0.995)
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.96))
    return _save_figure_record(
        fig,
        figures_dir,
        figure_id="damping_fit_and_residuals",
        filename="damping_fit_and_residuals.png",
        title="自由衰减实测/拟合曲线与残差图",
        description="区分观测衰减曲线、欠阻尼拟合曲线与拟合残差；不可辨识时标注拒绝原因。",
        evidence_layers=layers,
        rel_prefix=rel_prefix,
    )


def _plot_sensitivity_panel(ax: Any, sensitivity: Mapping[str, object]) -> bool:
    """在指定子图上绘制各去重子区间的阻尼比敏感性柱状图，返回是否绘出有效条目。"""
    entries = sensitivity.get("entries")
    if not isinstance(entries, Sequence) or not entries:
        return False
    labels: list[str] = []
    zetas: list[float] = []
    colors: list[str] = []
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        zeta = item.get("damping_ratio")
        if isinstance(zeta, (int, float)) and np.isfinite(float(zeta)):
            labels.append(str(item.get("label") or "interval"))
            zetas.append(float(zeta))
            colors.append("#9467bd" if item.get("duplicate_of") else "#ff7f0e")
    if not zetas:
        return False
    positions = np.arange(len(labels))
    ax.bar(positions, zetas, color=colors, alpha=0.85)
    ax.set_xticks(positions)
    ax.set_xticklabels(labels, rotation=20, ha="right", fontsize=8)
    ax.set_ylabel("Damping Ratio zeta (1)")
    status = str(sensitivity.get("status") or "unknown")
    ax.set_title(f"Interval Sensitivity of Damping Ratio (status={status})", fontsize=10)
    ax.grid(True, axis="y", alpha=0.3)
    return True


def _plot_damping_holdout_panel(
    ax: Any,
    holdout: Mapping[str, object],
    origin: ReportEvidenceOrigin,
) -> bool:
    """在指定子图上绘制自由衰减独立复现留出验证的观测 vs 预测曲线。"""
    meas_xy = _to_clean_xy(holdout.get("timestamps"), holdout.get("measured_output"))
    pred_xy = _to_clean_xy(holdout.get("timestamps"), holdout.get("predicted_output"))
    if meas_xy is None and pred_xy is None:
        return False
    if meas_xy is not None:
        ax.plot(
            meas_xy[0],
            meas_xy[1],
            color="#1f77b4",
            linewidth=1.4,
            label=_measured_label(origin),
        )
    if pred_xy is not None:
        ax.plot(
            pred_xy[0],
            pred_xy[1],
            color="#e377c2",
            linestyle="--",
            linewidth=1.5,
            label="Holdout Prediction",
        )
    out_unit = str(holdout.get("output_unit") or "raw")
    time_unit = str(holdout.get("time_unit") or "s")
    status = str(holdout.get("status") or "unknown")
    ax.set_title(f"Holdout Free-Decay Verification (status={status})", fontsize=10)
    ax.set_xlabel(f"Time ({time_unit})")
    ax.set_ylabel(f"Output ({out_unit})")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=8)
    return True


def _plot_damping_secondary(
    report: DampingReport,
    figures_dir: Path,
    *,
    rel_prefix: str,
) -> ReportFigureRecord | None:
    """当存在区间敏感性或留出复现验证时绘制第二张对照图。"""
    sensitivity = report.estimation.get("interval_sensitivity")
    has_sens = isinstance(sensitivity, Mapping) and bool(sensitivity.get("entries"))
    holdout = report.holdout_validation
    has_holdout = isinstance(holdout, Mapping) and holdout.get("timestamps") is not None
    if not has_sens and not has_holdout:
        return None

    origin = report.evidence.evidence_origin
    n_rows = int(has_sens) + int(has_holdout)
    fig = _create_figure(figsize=(8.6, 3.3 * n_rows))
    layers: list[SeriesEvidenceLayer] = []
    slot = 1

    if has_sens and isinstance(sensitivity, Mapping):
        ax_s = fig.add_subplot(n_rows, 1, slot)
        if _plot_sensitivity_panel(ax_s, sensitivity):
            layers.append("fitted")
            slot += 1
        else:
            ax_s.text(0.5, 0.5, "No identifiable sub-intervals", ha="center", va="center")
            slot += 1

    if has_holdout and isinstance(holdout, Mapping):
        ax_h = fig.add_subplot(n_rows, 1, slot)
        if _plot_damping_holdout_panel(ax_h, holdout, origin):
            _merge_layers(layers, ("measured", "holdout_prediction"))

    if not layers:
        layers.append("fitted")
    fig.suptitle(_origin_banner(origin), fontsize=8.5, y=0.995)
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.95))
    return _save_figure_record(
        fig,
        figures_dir,
        figure_id="damping_sensitivity_and_holdout",
        filename="damping_sensitivity_and_holdout.png",
        title="阻尼区间敏感性与留出验证对照图",
        description="展示跨子区间阻尼比敏感性及（如有）独立留出复现预测与观测对照。",
        evidence_layers=layers,
        rel_prefix=rel_prefix,
    )


def render_damping_report_figures(
    report: DampingReport,
    figures_dir: Path,
    *,
    rel_prefix: str = "figures",
) -> tuple[ReportFigureRecord, ...]:
    """生成独立阻尼分析报告的全部静态图表文件并返回元数据。"""
    records: list[ReportFigureRecord] = [
        _plot_damping_primary(report, figures_dir, rel_prefix=rel_prefix)
    ]
    secondary = _plot_damping_secondary(report, figures_dir, rel_prefix=rel_prefix)
    if secondary is not None:
        records.append(secondary)
    return tuple(records)


def _plot_io_panel(
    ax_out: Any,
    ax_res: Any,
    payload: Mapping[str, object],
    *,
    origin: ReportEvidenceOrigin,
    pred_key: str,
    pred_label: str,
    title: str,
) -> list[SeriesEvidenceLayer]:
    """绘制单段（拟合或留出）一阶模型的实测输出、拟合/预测曲线与残差。"""
    out_unit = str(payload.get("output_unit") or "raw")
    time_unit = str(payload.get("time_unit") or "s")
    meas_xy = _to_clean_xy(payload.get("timestamps"), payload.get("measured_output"))
    pred_xy = _to_clean_xy(payload.get("timestamps"), payload.get(pred_key))
    res_xy = _to_clean_xy(payload.get("timestamps"), payload.get("residuals"))

    layers: list[SeriesEvidenceLayer] = []
    if meas_xy is not None:
        layers.append("measured")
        ax_out.plot(
            meas_xy[0],
            meas_xy[1],
            color="#1f77b4",
            linewidth=1.5,
            label=_measured_label(origin),
        )
    if pred_xy is not None:
        layers.append("fitted" if pred_key == "fitted_output" else "holdout_prediction")
        color = "#d62728" if pred_key == "fitted_output" else "#9467bd"
        ax_out.plot(
            pred_xy[0],
            pred_xy[1],
            color=color,
            linestyle="--",
            linewidth=1.6,
            label=pred_label,
        )
    if not layers:
        ax_out.text(0.5, 0.5, "No finite samples available", ha="center", va="center")
    ax_out.set_title(title, fontsize=10)
    ax_out.set_ylabel(f"Output ({out_unit})")
    ax_out.grid(True, alpha=0.3)
    if layers:
        ax_out.legend(loc="best", fontsize=8)

    if res_xy is not None:
        ax_res.axhline(0.0, color="#666666", linewidth=0.9, linestyle=":")
        ax_res.plot(res_xy[0], res_xy[1], color="#2ca02c", linewidth=1.2, label="Residual")
        ax_res.legend(loc="best", fontsize=8)
    else:
        ax_res.text(
            0.5,
            0.5,
            "Residuals unavailable",
            ha="center",
            va="center",
            transform=ax_res.transAxes,
            fontsize=9,
        )
    ax_res.set_xlabel(f"Time ({time_unit})")
    ax_res.set_ylabel(f"Residual ({out_unit})")
    ax_res.grid(True, alpha=0.3)
    return layers


def _plot_first_order_fit_and_holdout(
    report: FirstOrderPIDReport,
    figures_dir: Path,
    *,
    rel_prefix: str,
) -> ReportFigureRecord:
    """绘制一阶模型拟合段与独立留出验证段的观测/拟合/预测与残差对照图。"""
    origin = report.evidence.evidence_origin
    ident = report.identification
    val = report.holdout_validation
    has_val = isinstance(val, Mapping) and val.get("timestamps") is not None

    n_cols = 2 if has_val else 1
    fig = _create_figure(figsize=(6.4 * n_cols, 5.4))
    ax_fit_out = fig.add_subplot(2, n_cols, 1)
    ax_fit_res = fig.add_subplot(2, n_cols, 1 + n_cols, sharex=ax_fit_out)

    fit_status = str(ident.get("status") or "unknown")
    layers = _plot_io_panel(
        ax_fit_out,
        ax_fit_res,
        ident,
        origin=origin,
        pred_key="fitted_output",
        pred_label="Fitted (First-Order ZOH)",
        title=f"Fit Segment (status={fit_status})",
    )

    if has_val and isinstance(val, Mapping):
        ax_val_out = fig.add_subplot(2, n_cols, 2)
        ax_val_res = fig.add_subplot(2, n_cols, 4, sharex=ax_val_out)
        val_status = str(val.get("status") or "unknown")
        val_layers = _plot_io_panel(
            ax_val_out,
            ax_val_res,
            val,
            origin=origin,
            pred_key="predicted_output",
            pred_label="Holdout Prediction (Out-of-Sample)",
            title=f"Holdout Validation (status={val_status})",
        )
        _merge_layers(layers, val_layers)

    if not layers:
        layers = ["measured"]
    fig.suptitle(_origin_banner(origin), fontsize=8.5, y=0.995)
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.95))
    return _save_figure_record(
        fig,
        figures_dir,
        figure_id="first_order_fit_and_holdout",
        filename="first_order_fit_and_holdout.png",
        title="一阶模型拟合与独立留出验证对照图",
        description="区分拟合段观测/拟合曲线与独立留出验证段观测/预测曲线及残差。",
        evidence_layers=layers,
        rel_prefix=rel_prefix,
    )


def _select_candidates_for_plot(tuning: Mapping[str, object]) -> list[Mapping[str, object]]:
    """从整定候选列表中挑选代表性可行候选（无可行时挑选前若干淘汰候选供诊断对比）。"""
    raw_cands = tuning.get("candidates")
    if not isinstance(raw_cands, Sequence):
        return []
    cands = [item for item in raw_cands if isinstance(item, Mapping)]
    feasible = [item for item in cands if item.get("feasible") is True]
    feasible.sort(key=lambda item: int(item.get("rank") or 999999))
    if feasible:
        return feasible[:MAX_PLOTTED_CANDIDATES]
    return cands[: min(2, len(cands))]


def _plot_single_pid_trace(
    ax_y: Any,
    ax_u: Any,
    sim: Mapping[str, object],
    *,
    label: str,
    color: str,
    linestyle: str,
    linewidth: float,
) -> bool:
    """绘制单条 PID 闭环仿真输出响应与实际控制量轨迹。"""
    y_xy = _to_clean_xy(sim.get("timestamps"), sim.get("predicted_output"))
    u_xy = _to_clean_xy(sim.get("timestamps"), sim.get("control_output"))
    plotted = False
    if y_xy is not None:
        ax_y.plot(
            y_xy[0],
            y_xy[1],
            color=color,
            linestyle=linestyle,
            linewidth=linewidth,
            label=label,
        )
        plotted = True
    if u_xy is not None:
        ax_u.plot(
            u_xy[0],
            u_xy[1],
            color=color,
            linestyle=linestyle,
            linewidth=linewidth,
            label=label,
        )
        plotted = True
    return plotted


def _plot_pid_limits(ax_u: Any, controller: Mapping[str, object]) -> None:
    """在控制量轨迹子图上绘制饱和上下限参考线。"""
    limits = controller.get("limits")
    if not isinstance(limits, Mapping):
        return
    u_max = limits.get("u_max")
    u_min = limits.get("u_min")
    if isinstance(u_max, (int, float)) and np.isfinite(float(u_max)):
        ax_u.axhline(float(u_max), color="#8c564b", linestyle=":", linewidth=1.1, label="u_max")
    if isinstance(u_min, (int, float)) and np.isfinite(float(u_min)):
        ax_u.axhline(float(u_min), color="#7f7f7f", linestyle=":", linewidth=1.1, label="u_min")


def _extract_baseline_sim(report: FirstOrderPIDReport) -> Mapping[str, object] | None:
    """优先从 pid_tuning 提取基线仿真，否则回退至独立的 pid_baseline 仿真。"""
    if isinstance(report.pid_tuning, Mapping):
        base_eval = report.pid_tuning.get("baseline")
        if isinstance(base_eval, Mapping) and isinstance(base_eval.get("simulation"), Mapping):
            return base_eval["simulation"]
    if isinstance(report.pid_baseline, Mapping):
        return report.pid_baseline
    return None


def _plot_tuning_candidates(
    ax_y: Any,
    ax_u: Any,
    tuning: Mapping[str, object] | None,
) -> None:
    """在 PID 对比子图上绘制代表性候选闭环仿真轨迹。"""
    if not isinstance(tuning, Mapping):
        return
    palette = ("#d62728", "#2ca02c", "#9467bd", "#ff7f0e")
    for idx, cand in enumerate(_select_candidates_for_plot(tuning)):
        sim = cand.get("simulation")
        if not isinstance(sim, Mapping):
            continue
        cid = str(cand.get("candidate_id") or f"cand-{idx + 1}")
        rank = cand.get("rank")
        tag = f"{cid} (rank #{rank})" if rank is not None else f"{cid} (eliminated)"
        _plot_single_pid_trace(
            ax_y,
            ax_u,
            sim,
            label=f"{tag} [Sim]",
            color=palette[idx % len(palette)],
            linestyle="--",
            linewidth=1.5,
        )


def _plot_pid_comparison(
    report: FirstOrderPIDReport,
    figures_dir: Path,
    *,
    rel_prefix: str,
) -> ReportFigureRecord | None:
    """绘制同条件 PID 基线与候选闭环控制仿真响应与控制量饱和图。"""
    base_sim = _extract_baseline_sim(report)
    if base_sim is None:
        return None
    sp_xy = _to_clean_xy(base_sim.get("timestamps"), base_sim.get("setpoint"))
    has_base_trace = _to_clean_xy(base_sim.get("timestamps"), base_sim.get("predicted_output"))
    if sp_xy is None and has_base_trace is None:
        return None

    raw_ctrl = base_sim.get("controller")
    controller = raw_ctrl if isinstance(raw_ctrl, Mapping) else {}
    out_unit = str(controller.get("output_unit") or "y")
    in_unit = str(controller.get("input_unit") or "u")
    time_unit = str(controller.get("time_unit") or "s")

    fig = _create_figure(figsize=(8.8, 5.6))
    ax_y = fig.add_subplot(2, 1, 1)
    ax_u = fig.add_subplot(2, 1, 2, sharex=ax_y)

    if sp_xy is not None:
        ax_y.plot(
            sp_xy[0],
            sp_xy[1],
            color="#111111",
            linestyle=":",
            linewidth=1.3,
            label="Setpoint",
        )

    _plot_single_pid_trace(
        ax_y,
        ax_u,
        base_sim,
        label="Baseline [Control Simulation]",
        color="#1f77b4",
        linestyle="-",
        linewidth=1.8,
    )
    _plot_tuning_candidates(ax_y, ax_u, report.pid_tuning)

    _plot_pid_limits(ax_u, controller)
    rec_status = report.recommendation_status
    ax_y.set_title(
        f"PID Closed-Loop Control Simulation (NOT Real Measurement | rec={rec_status})",
        fontsize=10,
    )
    ax_y.set_ylabel(f"Predicted Output ({out_unit})")
    ax_y.grid(True, alpha=0.3)
    ax_y.legend(loc="best", fontsize=8)

    ax_u.set_xlabel(f"Time ({time_unit})")
    ax_u.set_ylabel(f"Applied Control ({in_unit})")
    ax_u.grid(True, alpha=0.3)
    ax_u.legend(loc="best", fontsize=8)

    fig.suptitle(
        f"Control Simulation Only | {_origin_banner(report.evidence.evidence_origin)}",
        fontsize=8.5,
        y=0.995,
    )
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.95))
    return _save_figure_record(
        fig,
        figures_dir,
        figure_id="pid_candidates_comparison",
        filename="pid_candidates_comparison.png",
        title="PID 基线与候选同条件控制仿真对照图",
        description="同模型与场景下的闭环控制仿真预测输出及控制量饱和曲线（非实机实测）。",
        evidence_layers=("control_simulation",),
        rel_prefix=rel_prefix,
    )


def render_first_order_pid_figures(
    report: FirstOrderPIDReport,
    figures_dir: Path,
    *,
    rel_prefix: str = "figures",
) -> tuple[ReportFigureRecord, ...]:
    """生成独立一阶模型辨识与 PID 对照报告的全部静态图表文件。"""
    records: list[ReportFigureRecord] = [
        _plot_first_order_fit_and_holdout(report, figures_dir, rel_prefix=rel_prefix)
    ]
    pid_fig = _plot_pid_comparison(report, figures_dir, rel_prefix=rel_prefix)
    if pid_fig is not None:
        records.append(pid_fig)
    return tuple(records)
