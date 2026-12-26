"""emberlab CLI 的变量只读查验（inspect-vars）与无 AI 结果导出（export）子命令。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from emberlab.exporter import (
    ExportResult,
    export_run_results,
    export_task_results,
)
from emberlab.isolation import redact_text
from emberlab.kernel_backend import KernelBackendError
from emberlab.live_stream import RealtimeCapabilityError
from emberlab.variable_inspection import VariableInspectionReport, inspect_workspace_variables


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
    """向 emberlab 顶层解析器注册 inspect-vars 与 export 子命令（复用统一 tasks 命令）。"""
    _register_inspect_vars_parser(subparsers)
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
        action="extend",
        nargs="+",
        default=None,
        help="可选：限定查验的变量路径列表（支持空格分隔或重复传参）",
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
    """将脱敏异常按文本或 JSON 输出至 stderr 并返回退出码 1。"""
    if isinstance(exc, KernelBackendError):
        code = exc.code
    elif isinstance(exc, RealtimeCapabilityError):
        code = exc.diagnostic.code
    else:
        code = "INVALID_ARGUMENT"
    safe_msg = redact_text(str(exc))
    if as_json:
        payload = {"ok": False, "error": {"code": code, "message": safe_msg}}
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"错误 [{code}]：{safe_msg}", file=sys.stderr)
    return 1


def _format_inspect_vars_text(report: VariableInspectionReport) -> str:
    """将变量只读查验报告渲染为清晰的中文终端输出。"""
    conn = "已连接" if report.bridge_connected else "未连接（离线降级）"
    rt = "支持实时增量订阅" if report.realtime_capable else "无实时订阅接口"
    lines = [
        f"变量只读查验：{report.project_name} ({report.workspace})",
        f"Bridge 状态：{conn} | 实时能力：{rt} | 采样活动：{report.sampling_active}",
        f"活动会话：{report.active_session_id or '-'} | 固件：{report.firmware or '未提供'}",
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


def _format_export_text(result: ExportResult) -> str:
    """将无 AI 导出结果与全部告警提示渲染为中文输出。"""
    lines = [
        result.summary,
        (
            f"产物路径：{result.output_path} "
            f"({result.size_bytes} bytes, format={result.format}, ai_used=false)"
        ),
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
