"""emberlab CLI 的变量查验、后台任务接管控制与无 AI 结果导出子命令实现。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from emberlab.background_tasks import (
    DEFAULT_TASK_POLL_INTERVAL_S,
    DEFAULT_TASK_PULL_TIMEOUT_MS,
    BackgroundTaskControlResult,
    BackgroundTaskDetail,
    BackgroundTaskResult,
    BackgroundTaskSummary,
    confirm_background_task_recovery,
    get_background_task,
    get_background_task_results,
    list_background_tasks,
    pause_background_task,
    resume_background_task,
    stop_background_task,
    submit_background_task,
)
from emberlab.exporter import (
    ExportResult,
    export_run_results,
    export_task_results,
)
from emberlab.kernel_backend import KernelBackendError
from emberlab.live_stream import RealtimeCapabilityError
from emberlab.variable_inspection import VariableInspectionReport, inspect_workspace_variables

TASK_STATE_LABELS = {
    "running": "运行中 (running)",
    "paused": "已暂停 (paused)",
    "awaiting_reconfirm": "待人工核对恢复 (awaiting_reconfirm)",
    "stopped": "已停止 (stopped)",
    "completed": "已完成 (completed)",
    "failed": "已失败 (failed)",
}


def _add_ws_and_json(parser: argparse.ArgumentParser, help_text: str) -> None:
    """为子命令统一添加工作区位置参数与 --json 输出开关。"""
    parser.add_argument("workspace", nargs="?", default=".", help=help_text)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结构化结果",
    )


def register_takeover_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """向 emberlab 顶层解析器注册 inspect-vars、tasks 与 export 子命令。"""
    _register_inspect_vars_parser(subparsers)
    _register_tasks_parser(subparsers)
    _register_export_parser(subparsers)


def _register_inspect_vars_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """注册只读变量查验子命令 emberlab inspect-vars。"""
    parser = subparsers.add_parser(
        "inspect-vars",
        help="只读调用现有 EmberProbe Bridge 工具与 channels.toml 查验变量、采样与历史状态",
    )
    _add_ws_and_json(parser, "已初始化的工程工作区目录（默认当前目录）")
    parser.add_argument(
        "--variables",
        nargs="+",
        default=None,
        help="可选：限定查验的变量路径列表",
    )
    parser.add_argument(
        "--no-read",
        action="store_true",
        help="仅查询元数据与历史状态，不调用 variables.read 读取当前值",
    )
    parser.add_argument(
        "--bridge-instance",
        default=None,
        help="可选：显式指定当前工作区对应的 EmberProbe Bridge 实例 ID",
    )


def _register_tasks_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """注册后台任务查询、提交与人工接管控制子命令 emberlab tasks。"""
    tasks_parser = subparsers.add_parser(
        "tasks",
        help="提交、查询、暂停、恢复、确认分段恢复与停止工程后台分析任务（离线只读可用）",
    )
    task_sub = tasks_parser.add_subparsers(dest="tasks_action", required=True)

    list_p = task_sub.add_parser("list", help="列出工程全部后台分析任务（含错误与过期提示）")
    _add_ws_and_json(list_p, "已初始化的工程工作区目录（默认当前目录）")

    show_p = task_sub.add_parser("show", help="查看指定后台任务的完整状态、快照、错误与过期提示")
    _add_ws_and_json(show_p, "已初始化的工程工作区目录（默认当前目录）")
    show_p.add_argument("--task-id", required=True, help="目标后台任务标识")

    res_p = task_sub.add_parser("results", help="查看指定后台任务的窗口分析结果列表")
    _add_ws_and_json(res_p, "已初始化的工程工作区目录（默认当前目录）")
    res_p.add_argument("--task-id", required=True, help="目标后台任务标识")
    res_p.add_argument("--limit", type=int, default=None, help="可选：仅返回末尾 N 条结果")

    sub_p = task_sub.add_parser("submit", help="提交工程内脚本为独立后台分析任务并固化快照")
    _add_ws_and_json(sub_p, "已初始化的工程工作区目录（默认当前目录）")
    sub_p.add_argument("-s", "--script", required=True, help="工程工作区内的分析脚本路径")
    sub_p.add_argument(
        "--mode",
        choices=("snapshot", "rolling", "cumulative"),
        default="rolling",
        help="任务分析模式（默认 rolling）",
    )
    sub_p.add_argument("--name", default=None, help="可选：任务显示名称")
    sub_p.add_argument(
        "--channels",
        nargs="+",
        default=None,
        help="实时订阅通道/变量路径列表（bridge_live 模式必填）",
    )
    sub_p.add_argument("--input", default=None, help="可选：工程内录制 JSON 输入路径")
    sub_p.add_argument(
        "--policy",
        choices=("latest", "complete", "stop"),
        default="latest",
        help="缺口处理策略（默认 latest）",
    )
    sub_p.add_argument("--batch-size", type=int, default=1, help="批量处理粒度（默认 1）")
    sub_p.add_argument("--window-size", type=int, default=None, help="可选：滚动窗口样本数上限")
    sub_p.add_argument(
        "--stale-after",
        type=float,
        default=None,
        help="可选：超过指定秒数无新有效数据时标记结果过期",
    )
    sub_p.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_TASK_POLL_INTERVAL_S,
        help="后台轮询间隔秒数",
    )
    sub_p.add_argument(
        "--pull-timeout-ms",
        type=int,
        default=DEFAULT_TASK_PULL_TIMEOUT_MS,
        help="单次长轮询超时毫秒数",
    )
    sub_p.add_argument("--bridge-instance", default=None, help="可选：EmberProbe Bridge 实例 ID")
    sub_p.add_argument("--expected-session", default=None, help="可选：期望绑定的实时会话 ID")
    sub_p.add_argument("--config", default=None, help="可选：JSON 对象字符串或工程内配置文件路径")
    sub_p.add_argument(
        "--auto-start",
        action="store_true",
        help="若工程后端尚未运行，提交前先按需启动",
    )

    pause_p = task_sub.add_parser("pause", help="暂停指定后台任务（不影响其他并行任务）")
    _add_ws_and_json(pause_p, "已初始化的工程工作区目录（默认当前目录）")
    pause_p.add_argument("--task-id", required=True, help="目标后台任务标识")
    pause_p.add_argument("--reason", default="人工 CLI 暂停任务", help="暂停原因说明")

    resume_p = task_sub.add_parser("resume", help="恢复手动暂停的后台任务")
    _add_ws_and_json(resume_p, "已初始化的工程工作区目录（默认当前目录）")
    resume_p.add_argument("--task-id", required=True, help="目标后台任务标识")

    confirm_p = task_sub.add_parser(
        "confirm-recovery",
        help="人工核对断连/会话或固件切换边界后显式确认开启新分段恢复任务",
    )
    _add_ws_and_json(confirm_p, "已初始化的工程工作区目录（默认当前目录）")
    confirm_p.add_argument("--task-id", required=True, help="目标后台任务标识")
    confirm_p.add_argument("--by", required=True, dest="confirmed_by", help="确认人标识")
    confirm_p.add_argument("--note", default="", help="核对备注说明")
    confirm_p.add_argument(
        "--expected-session",
        required=True,
        help="人工核对后显式确认的新会话 ID（必填）",
    )
    confirm_p.add_argument(
        "--expected-firmware",
        default=None,
        help="期望恢复的新固件标识（固件变更时必填）",
    )
    confirm_p.add_argument("--bridge-instance", default=None, help="可选：Bridge 实例 ID")

    stop_p = task_sub.add_parser("stop", help="停止指定后台任务并释放订阅（不影响其他任务）")
    _add_ws_and_json(stop_p, "已初始化的工程工作区目录（默认当前目录）")
    stop_p.add_argument("--task-id", required=True, help="目标后台任务标识")
    stop_p.add_argument("--reason", default="人工 CLI 停止任务", help="停止原因说明")


def _register_export_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """注册无需 AI 的结果导出子命令 emberlab export。"""
    export_p = subparsers.add_parser(
        "export",
        help="无需 AI 导出后台任务或固化运行结果（支持 json / markdown / csv，含错误与过期提示）",
    )
    _add_ws_and_json(export_p, "已初始化的工程工作区目录（默认当前目录）")
    target_grp = export_p.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--task-id", default=None, help="导出指定后台任务结果")
    target_grp.add_argument("--run-id", default=None, help="导出指定固化运行结果")
    export_p.add_argument(
        "--format",
        choices=("json", "markdown", "md", "csv"),
        default="markdown",
        dest="export_format",
        help="导出文件格式（默认 markdown）",
    )
    export_p.add_argument("-o", "--output", required=True, help="导出产物输出文件路径")
    export_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="可选：导出任务时仅保留末尾 N 条结果",
    )


def _print_cli_error(exc: Exception, *, as_json: bool) -> int:
    """将异常按文本或 JSON 输出至 stderr 并返回退出码 1。"""
    if isinstance(exc, KernelBackendError):
        code = exc.code
    elif isinstance(exc, RealtimeCapabilityError):
        code = exc.diagnostic.code
    else:
        code = "INVALID_ARGUMENT"
    if as_json:
        payload = {"ok": False, "error": {"code": code, "message": str(exc)}}
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"错误 [{code}]：{exc}", file=sys.stderr)
    return 1


def _format_inspect_vars_text(report: VariableInspectionReport) -> str:
    """将变量只读查验报告渲染为清晰的中文终端输出。"""
    conn = "已连接" if report.bridge_connected else "未连接（离线降级）"
    rt = "支持实时增量订阅" if report.realtime_capable else "无实时订阅接口"
    lines = [
        f"变量只读查验：{report.project_name} ({report.workspace})",
        f"Bridge 状态：{conn} | 实时能力：{rt} | 采样活动：{report.sampling_active}",
        f"已调用只读方法：{', '.join(report.invoked_readonly_methods) or '无'}",
        "",
    ]
    for item in report.variables:
        unit_text = item.unit or "未知单位"
        hist_text = (
            f"最早时间={item.earliest_available_time}"
            if item.has_history
            else "无历史记录"
        )
        lines.append(
            f"- {item.variable} | 类型={item.value_type or '未知'} | "
            f"当前值={item.current_value} | 单位={unit_text}({item.confirmation_status}) | "
            f"图表可见={item.chart_visible} | 历史={hist_text}"
        )
        for warn in item.warnings:
            lines.append(f"  [提示] {warn}")
    for warn in report.warnings:
        lines.append(f"[总告警] {warn}")
    lines.append(report.summary)
    return "\n".join(lines)


def _format_task_summary_line(item: BackgroundTaskSummary) -> str:
    """将单条后台任务摘要渲染为突出错误与过期标记的列表行。"""
    flags: list[str] = []
    if item.has_error:
        flags.append("【错误】")
    if item.is_stale:
        flags.append("【过期】")
    if item.pending_reconfirm:
        flags.append("【待人工确认】")
    prefix = "".join(flags)
    line = (
        f"- {prefix}{item.task_id} | {item.name} | {item.state} | {item.mode}/{item.gap_policy} | "
        f"结果={item.result_count} | 脚本={item.source_script_path} ({item.code_sha256[:12]})"
    )
    if item.last_error:
        line += f"\n  [错误提示] {item.last_error}"
    if item.is_stale:
        line += (
            f"\n  [过期提示] {item.stale_reason or '结果已过期'} "
            f"(最后有效样本={item.last_valid_sample_time}, "
            f"最后有效结果={item.last_valid_result_at})"
        )
    return line


def _format_task_detail_text(detail: BackgroundTaskDetail) -> str:
    """将后台任务完整详情渲染为中文终端报告，醒目标注错误与过期数据提示。"""
    state_label = TASK_STATE_LABELS.get(detail.state, detail.state)
    lines = [
        f"任务：{detail.name} ({detail.task_id})",
        f"工程：{detail.project_name} ({detail.workspace})",
        (
            f"状态：{state_label} | 模式：{detail.mode} | 数据源：{detail.source_kind} | "
            f"策略：{detail.gap_policy}(batch={detail.batch_size})"
        ),
        (
            f"代码快照：{detail.source_script_path} -> {detail.code_snapshot_file} "
            f"(sha256={detail.code_sha256[:12]}...)"
        ),
        (
            f"会话与分段：session={detail.session_id or '-'} | "
            f"firmware={detail.firmware or '-'} | "
            f"segment={detail.segment_id or '-'} (共 {detail.segment_count} 段)"
        ),
        (
            f"结果数：{detail.result_count} | "
            f"质量标记：{', '.join(detail.quality_flags) or '-'} | "
            f"最后有效样本={detail.last_valid_sample_time} | "
            f"最后有效结果={detail.last_valid_result_at or '-'}"
        ),
    ]
    if detail.is_stale:
        lines.append(
            f"[过期数据提示] {detail.stale_reason or '数据已过期，禁止直接当作当前有效结论'} "
            f"(最后有效样本={detail.last_valid_sample_time}, "
            f"最后有效结果={detail.last_valid_result_at})"
        )
    if detail.pending_confirmation is not None:
        trig = detail.pending_confirmation.get("trigger")
        lines.append(
            f"[待确认恢复] 触发原因={trig}，请人工核对后执行 "
            f"emberlab tasks confirm-recovery {detail.workspace} "
            f"--task-id {detail.task_id} --by <姓名> --expected-session <新会话ID>"
        )
    if detail.error is not None or detail.last_error:
        err_msg = detail.last_error or (
            f"{detail.error.ename}: {detail.error.evalue}" if detail.error else ""
        )
        lines.append(f"[错误提示] {err_msg}")
    if detail.latest_result is not None and detail.latest_result.custom_output is not None:
        lines.append(
            "最新自定义输出："
            + json.dumps(dict(detail.latest_result.custom_output), ensure_ascii=False)
        )
    lines.append(f"说明：{detail.summary}")
    return "\n".join(lines)


def _format_task_results_text(
    task_id: str,
    results: Sequence[BackgroundTaskResult],
) -> str:
    """将后台任务窗口结果列表渲染为中文终端视图。"""
    if not results:
        return f"任务 {task_id} 暂无窗口分析结果。"
    lines = [f"任务 {task_id} 共返回 {len(results)} 条结果："]
    for res in results:
        stale_tag = "【过期】" if res.is_stale else ""
        out_text = (
            json.dumps(dict(res.custom_output), ensure_ascii=False)
            if res.custom_output is not None
            else "-"
        )
        lines.append(
            f"- #{res.sequence} {stale_tag}{res.result_id} | seg={res.segment_id} | "
            f"range={res.time_range} | valid={res.valid_count}/{res.sample_count} | "
            f"flags={','.join(res.quality_flags) or '-'} | output={out_text}"
        )
    return "\n".join(lines)


def _format_control_result_text(result: BackgroundTaskControlResult) -> str:
    """将后台任务控制结果渲染为中文状态变化说明。"""
    lines = [
        f"任务 {result.task_id} 控制动作：{result.action}",
        f"状态变化：{result.previous_state} -> {result.state}",
        f"影响说明：{result.impact_summary}",
    ]
    if result.confirmation is not None:
        lines.append(
            f"分段恢复记录：{result.confirmation.get('previous_segment_id')} -> "
            f"{result.confirmation.get('new_segment_id')} "
            f"(silent_stitching_occurred={result.confirmation.get('silent_stitching_occurred')})"
        )
    return "\n".join(lines)


def _format_export_text(result: ExportResult) -> str:
    """将无 AI 导出结果与全部告警提示渲染为中文输出。"""
    lines = [
        result.summary,
        f"产物路径：{result.output_path} "
        f"({result.size_bytes} bytes, format={result.format}, ai_used=false)",
    ]
    for alert in result.alerts:
        lines.append(f"[{alert.severity.upper()} | {alert.code}] {alert.title}：{alert.message}")
    return "\n".join(lines)


def run_inspect_vars(args: argparse.Namespace) -> int:
    """执行 emberlab inspect-vars 子命令。"""
    try:
        report = inspect_workspace_variables(
            Path(args.workspace),
            variables=args.variables,
            read_values=not args.no_read,
            instance=args.bridge_instance,
        )
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_cli_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_inspect_vars_text(report))
    return 0


def _run_tasks_submit(
    args: argparse.Namespace,
    parse_config: Callable[[str | None, Path], dict[str, object] | None],
    resolve_path: Callable[[Path, str], Path],
) -> int:
    """执行 emberlab tasks submit 子命令。"""
    ws = Path(args.workspace)
    cfg = parse_config(args.config, ws)
    script_path = resolve_path(ws, args.script)
    input_path = (
        resolve_path(ws, args.input)
        if args.input is not None and str(args.input).strip()
        else None
    )
    detail = submit_background_task(
        ws,
        script_path,
        mode=args.mode,
        name=args.name,
        channels=args.channels,
        input_path=input_path,
        gap_policy=args.policy,
        batch_size=args.batch_size,
        window_size=args.window_size,
        stale_after_s=args.stale_after,
        poll_interval_s=args.poll_interval,
        pull_timeout_ms=args.pull_timeout_ms,
        bridge_instance=args.bridge_instance,
        expected_session_id=args.expected_session,
        config=cfg,
        auto_start=args.auto_start,
    )
    if args.as_json:
        print(json.dumps(detail.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_task_detail_text(detail))
    return 1 if detail.state == "failed" else 0


def _emit_tasks_list(ws: Path, *, as_json: bool) -> int:
    """渲染并输出工程全部后台任务摘要列表。"""
    items = list_background_tasks(ws)
    if as_json:
        print(json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("当前工程尚无后台分析任务。")
        return 0
    lines = [f"共找到 {len(items)} 个后台分析任务："]
    lines.extend(_format_task_summary_line(item) for item in items)
    print("\n".join(lines))
    return 0


def _emit_task_control(res: BackgroundTaskControlResult, *, as_json: bool) -> int:
    """按 JSON 或文本渲染任务控制动作响应。"""
    if as_json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_control_result_text(res))
    return 0


def _run_tasks_control(ws: Path, args: argparse.Namespace) -> int:
    """分发暂停、恢复、确认分段恢复与停止控制命令。"""
    action = args.tasks_action
    if action == "pause":
        res = pause_background_task(ws, args.task_id, reason=args.reason, actor="human_cli")
        return _emit_task_control(res, as_json=args.as_json)
    if action == "resume":
        res = resume_background_task(ws, args.task_id, actor="human_cli")
        return _emit_task_control(res, as_json=args.as_json)
    if action == "confirm-recovery":
        res = confirm_background_task_recovery(
            ws,
            args.task_id,
            confirmed_by=args.confirmed_by,
            note=args.note,
            expected_session_id=args.expected_session,
            expected_firmware=args.expected_firmware,
            bridge_instance=args.bridge_instance,
        )
        return _emit_task_control(res, as_json=args.as_json)
    res = stop_background_task(ws, args.task_id, reason=args.reason, actor="human_cli")
    return _emit_task_control(res, as_json=args.as_json)


def _dispatch_tasks_action(
    args: argparse.Namespace,
    parse_config: Callable[[str | None, Path], dict[str, object] | None],
    resolve_path: Callable[[Path, str], Path],
) -> int:
    """按 tasks 子动作分发查询、提交与控制请求。"""
    ws = Path(args.workspace)
    action = args.tasks_action
    if action == "list":
        return _emit_tasks_list(ws, as_json=args.as_json)
    if action == "show":
        detail = get_background_task(ws, args.task_id)
        output = (
            json.dumps(detail.to_dict(), ensure_ascii=False, indent=2)
            if args.as_json
            else _format_task_detail_text(detail)
        )
        print(output)
        return 0
    if action == "results":
        results = get_background_task_results(ws, args.task_id, limit=args.limit)
        output = (
            json.dumps([item.to_dict() for item in results], ensure_ascii=False, indent=2)
            if args.as_json
            else _format_task_results_text(args.task_id, results)
        )
        print(output)
        return 0
    if action == "submit":
        return _run_tasks_submit(args, parse_config, resolve_path)
    return _run_tasks_control(ws, args)


def run_tasks(
    args: argparse.Namespace,
    parse_config: Callable[[str | None, Path], dict[str, object] | None],
    resolve_path: Callable[[Path, str], Path],
) -> int:
    """执行 emberlab tasks 子命令并统一格式化异常输出。"""
    try:
        return _dispatch_tasks_action(args, parse_config, resolve_path)
    except (KernelBackendError, RealtimeCapabilityError, ValueError, OSError) as exc:
        return _print_cli_error(exc, as_json=args.as_json)


def run_export(args: argparse.Namespace) -> int:
    """执行 emberlab export 无 AI 导出子命令。"""
    ws = Path(args.workspace)
    try:
        if args.task_id:
            result = export_task_results(
                ws,
                args.task_id,
                output_path=Path(args.output),
                fmt=args.export_format,
                limit=args.limit,
            )
        else:
            result = export_run_results(
                ws,
                args.run_id,
                output_path=Path(args.output),
                fmt=args.export_format,
            )
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_cli_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_export_text(result))
    return 0
