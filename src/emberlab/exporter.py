"""无需 AI 的后台任务与固化运行结果导出模块（JSON / Markdown / CSV，含错误与过期明确提示）。"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from emberlab.background_tasks import (
    BackgroundTaskDetail,
    BackgroundTaskResult,
    atomic_write_bytes,
    get_background_task,
    get_background_task_results,
    utc_now_iso,
)
from emberlab.kernel_backend import (
    ProjectAuthorizationError,
    runtime_dir_path,
    validate_authorized_project,
)
from emberlab.run_store import (
    SolidifiedRunResult,
    _is_path_within,
    get_run_record,
)

EXPORT_SCHEMA_VERSION = 1
ExportFormat = Literal["json", "markdown", "csv"]
AlertSeverity = Literal["error", "warning", "info"]

FORMAT_ALIASES: dict[str, ExportFormat] = {
    "json": "json",
    "markdown": "markdown",
    "md": "markdown",
    "csv": "csv",
}

UNVERIFIED_HARDWARE_NOTICE = (
    "本导出仅反映已记录的运行与任务证据；若数据源为本地回环、契约夹具或离线录制，"
    "模拟与回环绝不等于真实 MCU 实机验收通过（hardware_verified=false）。"
)


@dataclass(frozen=True)
class ExportAlert:
    """导出报告中的显式错误、过期、断点或未实机验证提示条目。"""

    severity: AlertSeverity
    code: str
    title: str
    message: str
    details: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的告警字典。"""
        return {
            "severity": self.severity,
            "code": self.code,
            "title": self.title,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ExportResult:
    """无 AI 导出操作的返回摘要，包含产物路径、告警列表与错误/过期标记。"""

    schema_version: int = EXPORT_SCHEMA_VERSION
    target_kind: Literal["task", "run"] = "task"
    target_id: str = ""
    format: ExportFormat = "markdown"
    output_path: Path = Path(".")
    size_bytes: int = 0
    exported_at: str = ""
    ai_used: bool = False
    has_error: bool = False
    has_stale_data: bool = False
    pending_reconfirm: bool = False
    result_count: int = 0
    alerts: tuple[ExportAlert, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的导出摘要字典。"""
        return {
            "schema_version": self.schema_version,
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "format": self.format,
            "output_path": str(self.output_path),
            "size_bytes": self.size_bytes,
            "exported_at": self.exported_at,
            "ai_used": self.ai_used,
            "has_error": self.has_error,
            "has_stale_data": self.has_stale_data,
            "pending_reconfirm": self.pending_reconfirm,
            "result_count": self.result_count,
            "alerts": [item.to_dict() for item in self.alerts],
            "summary": self.summary,
        }


def normalize_export_format(fmt: str) -> ExportFormat:
    """规范化导出格式名称（支持 json / markdown / md / csv）。"""
    key = fmt.strip().lower() if isinstance(fmt, str) else ""
    resolved = FORMAT_ALIASES.get(key)
    if resolved is None:
        raise ValueError(f"不支持的导出格式：{fmt!r}（仅支持 json、markdown/md、csv）")
    return resolved


def _validate_export_output_path(workspace: Path, output_path: Path | str) -> Path:
    """校验导出目标路径安全，禁止覆盖 .runtime 目录或写入符号链接目标。"""
    candidate = Path(output_path).expanduser()
    if candidate.is_symlink():
        raise ProjectAuthorizationError(
            f"拒绝写入符号链接导出目标：{candidate}",
            code="EXPORT_SYMLINK_REJECTED",
        )
    resolved = candidate.resolve()
    runtime_dir = runtime_dir_path(workspace)
    if _is_path_within(resolved, runtime_dir):
        raise ProjectAuthorizationError(
            f"禁止将导出文件写入工程运行态目录：{resolved}",
            code="EXPORT_PATH_FORBIDDEN",
        )
    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"导出目标路径不能为已有目录：{resolved}")
    return resolved


def _collect_task_alerts(
    detail: BackgroundTaskDetail,
    results: Sequence[BackgroundTaskResult],
) -> tuple[ExportAlert, ...]:
    """根据后台任务状态、质量与结果生成不可遗漏的告警提示列表。"""
    alerts: list[ExportAlert] = []
    if detail.state == "failed" or detail.error is not None or detail.last_error is not None:
        err_msg = detail.last_error or (
            f"{detail.error.ename}: {detail.error.evalue}" if detail.error else "任务执行失败"
        )
        lvst = detail.last_valid_sample_time
        lvra = detail.last_valid_result_at
        tail = (
            f"此前最后有效结果时间：{lvra}（最后有效样本时间：{lvst}）。"
            if lvra is not None
            else "任务失败前未产生任何有效结果。"
        )
        alerts.append(
            ExportAlert(
                severity="error",
                code="TASK_ERROR",
                title="错误提示：后台任务发生异常",
                message=f"{err_msg}。{tail}",
                details={
                    "state": detail.state,
                    "last_valid_sample_time": lvst,
                    "last_valid_result_at": lvra,
                },
            )
        )

    stale_in_results = any(item.is_stale or "stale" in item.quality_flags for item in results)
    if detail.is_stale or "stale" in detail.quality_flags or stale_in_results:
        reason = detail.stale_reason or "数据长时间未更新或已发生断点/暂停"
        alerts.append(
            ExportAlert(
                severity="warning",
                code="STALE_DATA",
                title="过期数据提示：结果已过期",
                message=(
                    f"{reason}。最后有效样本时间={detail.last_valid_sample_time}，"
                    f"最后有效结果时间={detail.last_valid_result_at}；"
                    "当前结果已过期，请勿直接作为实时有效结论使用。"
                ),
                details={
                    "stale_reason": reason,
                    "last_valid_sample_time": detail.last_valid_sample_time,
                    "last_valid_result_at": detail.last_valid_result_at,
                },
            )
        )

    if detail.state == "awaiting_reconfirm" or detail.pending_confirmation is not None:
        pending = detail.pending_confirmation or {}
        trigger = str(pending.get("trigger") or detail.pause_reason or "session_boundary")
        alerts.append(
            ExportAlert(
                severity="warning",
                code="AWAITING_RECONFIRM",
                title="待确认提示：跨会话或断连边界需人工核对",
                message=(
                    f"触发原因={trigger}；未确认前不自动拼接旧段与新段数据。"
                    f"请核对后执行 emberlab tasks {detail.workspace} "
                    f"--task-id {detail.task_id} --action confirm-recovery "
                    "--confirmed-by <姓名> --expected-session-id <新会话ID>。"
                ),
                details=dict(pending),
            )
        )

    has_gap = (
        bool(detail.skipped_ranges)
        or bool(detail.gap_events)
        or "discontinuous" in detail.quality_flags
        or "missing" in detail.quality_flags
    )
    if has_gap:
        alerts.append(
            ExportAlert(
                severity="warning",
                code="DATA_DISCONTINUOUS_OR_MISSING",
                title="数据完整性提示：存在断点、缺口或跳过窗口",
                message=(
                    f"共记录 {len(detail.gap_events)} 次缺口事件、"
                    f"{len(detail.skipped_ranges)} 段跳过范围"
                    "（未知缺失样本数保持为空，不伪造数值）。"
                ),
                details={
                    "gap_event_count": len(detail.gap_events),
                    "skipped_range_count": len(detail.skipped_ranges),
                },
            )
        )

    if not results and detail.raw_result is None:
        alerts.append(
            ExportAlert(
                severity="warning",
                code="NO_VALID_RESULTS",
                title="无有效结果提示",
                message="该后台任务尚未产出任何窗口分析结果。",
            )
        )

    alerts.append(
        ExportAlert(
            severity="info",
            code="HARDWARE_UNVERIFIED",
            title="实机验证状态说明",
            message=UNVERIFIED_HARDWARE_NOTICE,
            details={"hardware_verified": False},
        )
    )
    return tuple(alerts)


def _collect_run_alerts(record: SolidifiedRunResult) -> tuple[ExportAlert, ...]:
    """根据固化运行状态与输入质量生成显式错误与证据告警。"""
    alerts: list[ExportAlert] = []
    if record.status in ("failed", "timeout", "interrupted") or record.error is not None:
        err_desc = (
            f"{record.error.ename}: {record.error.evalue}"
            if record.error is not None
            else record.summary
        )
        alerts.append(
            ExportAlert(
                severity="error",
                code="RUN_ERROR",
                title=f"错误提示：运行状态为 {record.status}",
                message=f"运行 {record.run_id} 未正常完成：{err_desc}",
                details={"status": record.status},
            )
        )

    if record.input.present and record.input.missing_count > 0:
        alerts.append(
            ExportAlert(
                severity="warning",
                code="INPUT_HAS_MISSING_SAMPLES",
                title="输入质量提示：存在缺失样本",
                message=(
                    f"输入数据集 {record.input.dataset_id} 共 {record.input.sample_count} 点，"
                    f"含 {record.input.missing_count} 个缺失点。"
                ),
            )
        )

    alerts.append(
        ExportAlert(
            severity="info",
            code="HARDWARE_UNVERIFIED",
            title="实机验证状态说明",
            message=UNVERIFIED_HARDWARE_NOTICE,
            details={"hardware_verified": False},
        )
    )
    return tuple(alerts)


def _render_alerts_markdown(alerts: Sequence[ExportAlert]) -> list[str]:
    """将告警列表渲染为顶部醒目的 Markdown 提示区块。"""
    lines = ["## 状态与告警提示", ""]
    severity_tag = {"error": "错误提示", "warning": "告警提示", "info": "说明"}
    for alert in alerts:
        tag = severity_tag.get(alert.severity, alert.severity.upper())
        lines.append(f"- **[{tag} | {alert.code}] {alert.title}**：{alert.message}")
    lines.append("")
    return lines


def _format_optional_range(time_range: tuple[float, float] | None) -> str:
    """将可选时间区间元组渲染为易读文本。"""
    if time_range is None:
        return "-"
    return f"[{time_range[0]}, {time_range[1]}]"


def _render_task_results_section(
    detail: BackgroundTaskDetail,
    results: Sequence[BackgroundTaskResult],
) -> list[str]:
    """将后台任务的窗口结果明细或通用隔离任务输出渲染为 Markdown 区块。"""
    lines = ["## 窗口分析结果明细", ""]
    if not results and detail.raw_result is not None:
        lines.extend(
            [
                "通用隔离任务执行输出：",
                "",
                "```json",
                json.dumps(dict(detail.raw_result), ensure_ascii=False, indent=2),
                "```",
                "",
            ]
        )
        return lines
    if not results:
        lines.extend(["当前任务暂无已产出的窗口结果。", ""])
        return lines

    lines.append(
        "| 序号 | 结果 ID | 分段 | 会话 | 时间区间 | 有效/总样本 "
        "| 覆盖率 | 质量标记 | 过期 | 自定义输出 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for res in results:
        cov_text = (
            f"{res.coverage:.4f}"
            if res.coverage is not None and res.coverage_computable
            else "不可计算"
        )
        custom_text = (
            json.dumps(dict(res.custom_output), ensure_ascii=False)
            if res.custom_output is not None
            else "-"
        )
        tr_text = _format_optional_range(res.time_range)
        lines.append(
            f"| {res.sequence} | `{res.result_id}` | `{res.segment_id}` | `{res.session_id}` | "
            f"{tr_text} | {res.valid_count}/{res.sample_count} | "
            f"{cov_text} | `{','.join(res.quality_flags) or '-'}` | "
            f"{'是' if res.is_stale else '否'} | `{custom_text}` |"
        )
    lines.append("")
    return lines


def _render_task_markdown(
    detail: BackgroundTaskDetail,
    results: Sequence[BackgroundTaskResult],
    alerts: Sequence[ExportAlert],
    exported_at: str,
) -> str:
    """渲染无需 AI 即可直接阅读复核的后台任务中文 Markdown 报告。"""
    lines: list[str] = [
        f"# EmberProbe Lab 后台任务导出报告：{detail.name}（{detail.task_id}）",
        "",
        f"- 导出时间：`{exported_at}` | 导出方式：本地无 AI 独立导出（`ai_used=false`）",
        f"- 工程：`{detail.project_name}`（`{detail.workspace}`）",
        f"- 模式与策略：`kind={detail.kind}` | `mode={detail.mode or '-'}` | "
        f"`source_kind={detail.source_kind or '-'}` | "
        f"`gap_policy={detail.gap_policy or '-'}` | `batch_size={detail.batch_size or '-'}`",
        f"- 当前状态：`{detail.state}` | 暂停原因：`{detail.pause_reason or '-'}` | "
        f"是否过期：`{'是 (STALE)' if detail.is_stale else '否'}`",
        f"- 代码快照：`{detail.source_script_path or '<snippet>'}` -> "
        f"`{detail.code_snapshot_file}`（`sha256={detail.code_sha256 or '-'}`）",
        f"- 会话与分段：`session_id={detail.session_id or '-'}` | "
        f"`firmware={detail.firmware or '-'}` | "
        f"`segment={detail.segment_id or '-'}`（总段数 {detail.segment_count}）",
        f"- 质量标记：`{', '.join(detail.quality_flags) or '-'}` | "
        f"最后有效样本时间：`{detail.last_valid_sample_time}` | "
        f"最后有效结果时间：`{detail.last_valid_result_at or '-'}`",
        "",
    ]
    lines.extend(_render_alerts_markdown(alerts))

    if detail.error is not None:
        lines.extend(
            [
                "## 错误详情与异常堆栈",
                "",
                f"- 异常类型：`{detail.error.ename}`",
                f"- 异常信息：{detail.error.evalue}",
                f"- 发生时间：`{detail.error.occurred_at or '-'}`",
                "",
            ]
        )
        if detail.error.traceback:
            lines.append("```text")
            lines.extend(detail.error.traceback)
            lines.append("```")
            lines.append("")

    if detail.skipped_ranges:
        lines.extend(["## 跳过范围记录", ""])
        for item in detail.skipped_ranges:
            lines.append(
                f"- `{item.get('gap_id')}`（段 `{item.get('segment_id')}`）："
                f"缺口序号 `{item.get('missing_seq_range')}`，"
                f"缺失样本数 `{item.get('missing_sample_count')}`（None 表示未知），"
                f"原因：{item.get('reason')}"
            )
        lines.append("")

    lines.extend(_render_task_results_section(detail, results))
    lines.extend(["## 审计事件轨迹", ""])
    for ev in detail.events:
        lines.append(f"- `{ev.timestamp}` [{ev.actor}] `{ev.kind}`：{ev.message}")
    lines.append("")
    return "\n".join(lines)


def _merge_mapping_keys(target: list[str], mapping: Mapping[str, object] | None) -> None:
    """将映射顶层键按顺序去重追加至列表。"""
    if mapping is None:
        return
    for key in mapping:
        skey = str(key)
        if skey not in target:
            target.append(skey)


def _flatten_custom_keys(results: Sequence[BackgroundTaskResult]) -> list[str]:
    """收集全部窗口结果 custom_output 中的顶层键名（按首次出现顺序）。"""
    keys: list[str] = []
    for item in results:
        _merge_mapping_keys(keys, item.custom_output)
    return keys


def _encode_csv_cell(value: object) -> str:
    """将任意标量或复合值编码为 CSV 安全字符串。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _render_task_csv(
    detail: BackgroundTaskDetail,
    results: Sequence[BackgroundTaskResult],
    alerts: Sequence[ExportAlert],
) -> str:
    """将后台任务结果与完整告警码、待确认、错误和过期状态编码为 UTF-8 CSV。"""
    custom_keys = _flatten_custom_keys(results)
    base_fields = [
        "task_id",
        "task_name",
        "task_state",
        "has_error",
        "error_summary",
        "task_is_stale",
        "stale_reason",
        "pending_reconfirm",
        "task_alert_codes",
        "hardware_verified",
        "ai_used",
        "sequence",
        "result_id",
        "segment_id",
        "session_id",
        "time_start",
        "time_end",
        "sample_count",
        "valid_count",
        "missing_count",
        "coverage",
        "quality_flags",
        "result_is_stale",
        "last_valid_sample_time",
        "last_valid_result_at",
        "code_sha256",
    ]
    fieldnames = base_fields + [f"metric_{k}" for k in custom_keys]
    has_err = detail.state == "failed" or detail.error is not None or detail.last_error is not None
    err_text = detail.last_error or (
        f"{detail.error.ename}: {detail.error.evalue}" if detail.error else ""
    )
    alert_codes_str = ";".join(alert.code for alert in alerts)
    pending_reconfirm = (
        detail.state == "awaiting_reconfirm" or detail.pending_confirmation is not None
    )

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    if not results:
        writer.writerow(
            {
                "task_id": detail.task_id,
                "task_name": detail.name,
                "task_state": detail.state,
                "has_error": has_err,
                "error_summary": err_text,
                "task_is_stale": detail.is_stale,
                "stale_reason": detail.stale_reason or "",
                "pending_reconfirm": pending_reconfirm,
                "task_alert_codes": alert_codes_str,
                "hardware_verified": False,
                "ai_used": False,
                "sequence": "",
                "result_id": "",
                "segment_id": detail.segment_id or "",
                "session_id": detail.session_id or "",
                "time_start": "",
                "time_end": "",
                "sample_count": 0,
                "valid_count": 0,
                "missing_count": 0,
                "coverage": "",
                "quality_flags": ",".join(detail.quality_flags),
                "result_is_stale": detail.is_stale,
                "last_valid_sample_time": _encode_csv_cell(detail.last_valid_sample_time),
                "last_valid_result_at": detail.last_valid_result_at or "",
                "code_sha256": detail.code_sha256,
            }
        )
        return buf.getvalue()

    for res in results:
        row: dict[str, object] = {
            "task_id": detail.task_id,
            "task_name": detail.name,
            "task_state": detail.state,
            "has_error": has_err,
            "error_summary": err_text,
            "task_is_stale": detail.is_stale,
            "stale_reason": detail.stale_reason or "",
            "pending_reconfirm": pending_reconfirm,
            "task_alert_codes": alert_codes_str,
            "hardware_verified": False,
            "ai_used": False,
            "sequence": res.sequence,
            "result_id": res.result_id,
            "segment_id": res.segment_id,
            "session_id": res.session_id,
            "time_start": "" if res.time_range is None else res.time_range[0],
            "time_end": "" if res.time_range is None else res.time_range[1],
            "sample_count": res.sample_count,
            "valid_count": res.valid_count,
            "missing_count": res.missing_count,
            "coverage": "" if res.coverage is None else res.coverage,
            "quality_flags": ",".join(res.quality_flags),
            "result_is_stale": res.is_stale or detail.is_stale,
            "last_valid_sample_time": _encode_csv_cell(res.last_valid_sample_time),
            "last_valid_result_at": res.last_valid_result_at or "",
            "code_sha256": detail.code_sha256,
        }
        custom = res.custom_output or {}
        for key in custom_keys:
            row[f"metric_{key}"] = _encode_csv_cell(custom.get(key))
        writer.writerow(row)
    return buf.getvalue()


def _render_run_markdown(
    record: SolidifiedRunResult,
    alerts: Sequence[ExportAlert],
    exported_at: str,
) -> str:
    """将 T15 固化运行记录渲染为无需 AI 可直接复核的中文 Markdown 报告。"""
    lines = [
        f"# EmberProbe Lab 固化运行导出报告：{record.experiment_name}（{record.run_id}）",
        "",
        f"- 导出时间：`{exported_at}` | 导出方式：本地无 AI 独立导出（`ai_used=false`）",
        f"- 工程：`{record.project_name}`（`{record.workspace}`）",
        f"- 模式与状态：`mode={record.mode}` | `status={record.status}`",
        f"- 代码快照：`{record.code.source_path or '<snippet>'}` -> `{record.code.snapshot_file}` "
        f"（`sha256={record.code.sha256}`）",
        f"- 运行时间：`{record.started_at}` -> `{record.finished_at or '-'}`"
        f"（耗时 {record.duration_ms} ms）",
        "",
    ]
    lines.extend(_render_alerts_markdown(alerts))
    if record.error is not None:
        lines.extend(
            [
                "## 错误详情与异常堆栈",
                "",
                f"- 异常：`{record.error.ename}: {record.error.evalue}`",
                "",
            ]
        )
        if record.error.traceback:
            lines.append("```text")
            lines.extend(record.error.traceback)
            lines.append("```")
            lines.append("")
    if record.custom_result is not None:
        lines.extend(
            [
                "## 自定义分析结果",
                "",
                "```json",
                json.dumps(record.custom_result, ensure_ascii=False, indent=2),
                "```",
                "",
            ]
        )
    if record.stdout:
        lines.extend(["## 标准输出", "", "```text", record.stdout.rstrip("\n"), "```", ""])
    return "\n".join(lines)


def _render_run_csv(
    record: SolidifiedRunResult,
    alerts: Sequence[ExportAlert],
) -> str:
    """将固化运行摘要、完整告警码与自定义指标渲染为单行 UTF-8 CSV。"""
    custom = record.custom_result or {}
    custom_keys = [str(k) for k in custom]
    fieldnames = [
        "run_id",
        "experiment_name",
        "mode",
        "status",
        "has_error",
        "error_summary",
        "run_alert_codes",
        "hardware_verified",
        "ai_used",
        "dataset_id",
        "sample_count",
        "valid_count",
        "missing_count",
        "code_sha256",
        "finished_at",
    ] + [f"metric_{k}" for k in custom_keys]

    has_err = record.status in ("failed", "timeout", "interrupted") or record.error is not None
    err_text = f"{record.error.ename}: {record.error.evalue}" if record.error else ""
    row: dict[str, object] = {
        "run_id": record.run_id,
        "experiment_name": record.experiment_name,
        "mode": record.mode,
        "status": record.status,
        "has_error": has_err,
        "error_summary": err_text,
        "run_alert_codes": ";".join(alert.code for alert in alerts),
        "hardware_verified": False,
        "ai_used": False,
        "dataset_id": record.input.dataset_id or "",
        "sample_count": record.input.sample_count,
        "valid_count": record.input.valid_count,
        "missing_count": record.input.missing_count,
        "code_sha256": record.code.sha256,
        "finished_at": record.finished_at or "",
    }
    for key in custom_keys:
        row[f"metric_{key}"] = _encode_csv_cell(custom.get(key))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerow(row)
    return buf.getvalue()


def export_task_results(
    workspace: Path | str,
    task_id: str,
    *,
    output_path: Path | str,
    fmt: str = "markdown",
    limit: int | None = None,
) -> ExportResult:
    """无需 AI 导出指定后台任务状态、窗口结果与错误/过期提示（在线/离线通用）。"""
    resolved_ws, _project_name = validate_authorized_project(workspace)
    resolved_fmt = normalize_export_format(fmt)
    target = _validate_export_output_path(resolved_ws, output_path)
    detail = get_background_task(resolved_ws, task_id)
    results = get_background_task_results(resolved_ws, task_id, limit=limit)
    alerts = _collect_task_alerts(detail, results)
    exported_at = utc_now_iso()

    has_error = any(item.code == "TASK_ERROR" for item in alerts)
    has_stale = any(item.code == "STALE_DATA" for item in alerts)
    pending_reconfirm = any(item.code == "AWAITING_RECONFIRM" for item in alerts)

    if resolved_fmt == "json":
        payload = {
            "export_schema_version": EXPORT_SCHEMA_VERSION,
            "target_kind": "task",
            "exported_at": exported_at,
            "ai_used": False,
            "hardware_verified": False,
            "has_error": has_error,
            "has_stale_data": has_stale,
            "pending_reconfirm": pending_reconfirm,
            "alerts": [item.to_dict() for item in alerts],
            "task": detail.to_dict(),
            "results": [item.to_dict() for item in results],
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    elif resolved_fmt == "markdown":
        content = _render_task_markdown(detail, results, alerts, exported_at)
    else:
        content = _render_task_csv(detail, results, alerts)

    target.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    atomic_write_bytes(target, raw)

    flags_note: list[str] = []
    if has_error:
        flags_note.append("含错误提示")
    if has_stale:
        flags_note.append("含过期数据提示")
    if pending_reconfirm:
        flags_note.append("含待人工确认恢复提示")
    flag_text = "（" + "、".join(flags_note) + "）" if flags_note else ""
    summary = (
        f"已无 AI 导出后台任务 {detail.task_id}（{resolved_fmt}，{len(results)} 条结果）至 "
        f"{target}{flag_text}。"
    )
    return ExportResult(
        target_kind="task",
        target_id=detail.task_id,
        format=resolved_fmt,
        output_path=target,
        size_bytes=len(raw),
        exported_at=exported_at,
        ai_used=False,
        has_error=has_error,
        has_stale_data=has_stale,
        pending_reconfirm=pending_reconfirm,
        result_count=len(results),
        alerts=alerts,
        summary=summary,
    )


def export_run_results(
    workspace: Path | str,
    run_id: str,
    *,
    output_path: Path | str,
    fmt: str = "markdown",
) -> ExportResult:
    """无需 AI 导出指定固化运行记录与错误/质量提示（在线/离线通用，不执行代码）。"""
    resolved_ws, _project_name = validate_authorized_project(workspace)
    resolved_fmt = normalize_export_format(fmt)
    target = _validate_export_output_path(resolved_ws, output_path)
    record = get_run_record(resolved_ws, run_id)
    alerts = _collect_run_alerts(record)
    exported_at = utc_now_iso()
    has_error = any(item.code == "RUN_ERROR" for item in alerts)

    if resolved_fmt == "json":
        payload = {
            "export_schema_version": EXPORT_SCHEMA_VERSION,
            "target_kind": "run",
            "exported_at": exported_at,
            "ai_used": False,
            "hardware_verified": False,
            "has_error": has_error,
            "has_stale_data": False,
            "pending_reconfirm": False,
            "alerts": [item.to_dict() for item in alerts],
            "run": record.to_dict(),
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    elif resolved_fmt == "markdown":
        content = _render_run_markdown(record, alerts, exported_at)
    else:
        content = _render_run_csv(record, alerts)

    target.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    atomic_write_bytes(target, raw)

    summary = (
        f"已无 AI 导出固化运行 {record.run_id}（{resolved_fmt}）至 {target}"
        + ("（含错误提示）。" if has_error else "。")
    )
    return ExportResult(
        target_kind="run",
        target_id=record.run_id,
        format=resolved_fmt,
        output_path=target,
        size_bytes=len(raw),
        exported_at=exported_at,
        ai_used=False,
        has_error=has_error,
        has_stale_data=False,
        pending_reconfirm=False,
        result_count=1,
        alerts=alerts,
        summary=summary,
    )


__all__ = [
    "EXPORT_SCHEMA_VERSION",
    "UNVERIFIED_HARDWARE_NOTICE",
    "AlertSeverity",
    "ExportAlert",
    "ExportFormat",
    "ExportResult",
    "export_run_results",
    "export_task_results",
    "normalize_export_format",
]
