"""EmberProbe Lab 命令行入口（emberlab）。"""

from __future__ import annotations

import argparse
import codeop
import importlib.metadata
import json
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from emberlab._cli_online import register_online_subcommands, run_verify_online
from emberlab._cli_release import register_release_subcommands, run_verify_release
from emberlab._cli_takeover import (
    register_takeover_subcommands,
    run_export,
    run_inspect_vars,
)
from emberlab.background_tasks import (
    confirm_background_task_recovery,
    get_background_task,
    get_background_task_results,
    list_background_tasks,
    pause_background_task,
    resume_background_task,
    stop_background_task,
    submit_background_task,
)
from emberlab.doctor import CheckResult, DiagnosticReport, diagnose
from emberlab.isolation import AuditEvent
from emberlab.kernel_backend import (
    DEFAULT_START_TIMEOUT_S,
    DEFAULT_STOP_TIMEOUT_S,
    BackendStatus,
    BackendStopResult,
    KernelBackendError,
    KernelExecutionResult,
    KernelInterruptResult,
    KernelRestartResult,
    PersistentKernelClient,
    ProjectAuthorizationError,
    connect_kernel,
    control_project_task,
    get_audit_log,
    get_backend_status,
    interrupt_kernel,
    restart_kernel,
    runtime_dir_path,
    start_backend,
    stop_backend,
    submit_project_task,
)
from emberlab.mcp_bridge import run_mcp_dispatch_stdio
from emberlab.project import InitResult, init_project
from emberlab.raw_verification import (
    RawAcceptanceReport,
    load_verification_bundle,
    render_raw_verification_markdown,
    verify_bundle,
)
from emberlab.replay import (
    DEFAULT_REPLAY_ABS_TOL,
    DEFAULT_REPLAY_REL_TOL,
    ReplayRunResult,
    ReplayToleranceConfig,
    replay_run,
)
from emberlab.report_models import ExportedReportBundle, ReportReplayVerificationResult
from emberlab.run_store import (
    RunSummary,
    SolidifiedRunResult,
    _is_path_within,
    get_run_record,
    list_runs,
    submit_script,
    submit_snippet,
)

STATUS_LABELS = {
    "ok": "OK",
    "warn": "WARN",
    "error": "ERROR",
}

BACKEND_STATE_LABELS = {
    "running": "运行中",
    "stopped": "已停止",
    "stale": "状态文件已失效",
}

KERNEL_STATE_LABELS = {
    "idle": "空闲 (idle)",
    "busy": "计算中 (busy)",
    "restarting": "重置中 (restarting)",
    "stopped": "已停止 (stopped)",
    "dead": "已异常退出 (dead)",
}


def _configure_stdio_utf8() -> None:
    """将标准输出与错误流切换为 UTF-8，避免 Windows 终端编码异常。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _package_version() -> str:
    """读取当前安装的 emberprobe-lab 版本号。"""
    try:
        return importlib.metadata.version("emberprobe-lab")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _add_workspace_and_json_args(parser: argparse.ArgumentParser, help_text: str) -> None:
    """为子命令统一添加可选工作区位置参数与 --json 输出开关。"""
    parser.add_argument("workspace", nargs="?", default=".", help=help_text)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结构化结果",
    )


def _build_parser() -> argparse.ArgumentParser:
    """构建 emberlab 顶层与全部子命令解析器。"""
    parser = argparse.ArgumentParser(
        prog="emberlab",
        description="EmberProbe Lab 工程初始化、环境诊断与持久化 Kernel 管理工具",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"emberlab {_package_version()}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="在指定工作区初始化 emberlab 工程目录")
    _add_workspace_and_json_args(init_parser, "嵌入式工程或实验工作区目录（默认当前目录）")
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="覆盖已有的 lab.toml 与 channels.toml 默认配置",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="检查 Python、依赖、工程配置及 EmberProbe 连接",
    )
    _add_workspace_and_json_args(doctor_parser, "要诊断的工作区目录（默认当前目录）")

    start_parser = subparsers.add_parser("start", help="启动或复用当前工程的后端与持久化 Kernel")
    _add_workspace_and_json_args(start_parser, "已初始化的工程工作区目录（默认当前目录）")
    start_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_START_TIMEOUT_S,
        help="等待后端与持久化 Kernel 启动就绪的超时秒数",
    )

    status_parser = subparsers.add_parser("status", help="查询当前工程后端与持久化 Kernel 状态")
    _add_workspace_and_json_args(status_parser, "已初始化的工程工作区目录（默认当前目录）")

    stop_parser = subparsers.add_parser("stop", help="停止当前工程后端与持久化 Kernel")
    _add_workspace_and_json_args(stop_parser, "已初始化的工程工作区目录（默认当前目录）")
    stop_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_STOP_TIMEOUT_S,
        help="等待后端进程退出的超时秒数",
    )

    connect_parser = subparsers.add_parser(
        "connect",
        help="连接当前工程的持久化 Kernel 执行代码片段或进入交互会话",
    )
    _add_workspace_and_json_args(connect_parser, "已初始化的工程工作区目录（默认当前目录）")
    connect_parser.add_argument(
        "-c",
        "--code",
        default=None,
        help="执行单段 Python 代码（传 '-' 从标准输入读取整段代码）；省略则进入交互会话",
    )
    connect_parser.add_argument(
        "--script",
        default=None,
        help="提交并执行当前工程受控目录内的 Python 脚本路径（与 -c 互斥）",
    )
    connect_parser.add_argument(
        "--artifact",
        default=None,
        help="可选：将执行脱敏记录写入工程 runs 目录内的产物路径",
    )
    connect_parser.add_argument(
        "--auto-start",
        action="store_true",
        help="若工程后端尚未运行，连接前先按需启动",
    )
    connect_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="单次代码执行超时秒数（省略时自动按工程配额与默认值取较小值）",
    )

    tasks_parser = subparsers.add_parser(
        "tasks",
        help="提交、查询或控制当前工程隔离后台任务（通用隔离任务与快照/滚动/累积分析任务）",
    )
    _add_workspace_and_json_args(tasks_parser, "已初始化的工程工作区目录（默认当前目录）")
    tasks_parser.add_argument(
        "--submit-code",
        default=None,
        help="提交一段代码作为工程隔离后台任务",
    )
    tasks_parser.add_argument(
        "--submit-script",
        default=None,
        help="提交工程内受控脚本作为后台任务",
    )
    tasks_parser.add_argument(
        "--mode",
        choices=("snapshot", "rolling", "cumulative"),
        default=None,
        help="可选：以快照、滚动或累积流式分析模式提交后台任务（接入 T17 策略与 T15 快照）",
    )
    tasks_parser.add_argument("--name", default=None, help="可选：后台分析任务显示名称")
    tasks_parser.add_argument(
        "--channels",
        default=None,
        help="可选：逗号分隔的实时或录制通道标识列表（如 temp,current）",
    )
    tasks_parser.add_argument(
        "--input",
        default=None,
        help="可选：工程内录制 JSON 数据路径（省略时连接当前工程实时 Bridge）",
    )
    tasks_parser.add_argument(
        "--gap-policy",
        choices=("latest", "complete", "stop"),
        default="latest",
        help="实时流缺失处理策略（默认 latest）",
    )
    tasks_parser.add_argument(
        "--batch-size",
        type=int,
        default=1,
        help="每批处理组包含的批次数（默认 1）",
    )
    tasks_parser.add_argument(
        "--window-size",
        type=int,
        default=None,
        help="可选：单次冻结窗口最大样本数",
    )
    tasks_parser.add_argument(
        "--start-time",
        type=float,
        default=None,
        help="可选：快照固定输入范围起始时间",
    )
    tasks_parser.add_argument(
        "--end-time",
        type=float,
        default=None,
        help="可选：快照固定输入范围结束时间",
    )
    tasks_parser.add_argument(
        "--batch-interval",
        type=float,
        default=0.0,
        help="可选：录制源批次推进间隔秒数（默认 0.0）",
    )
    tasks_parser.add_argument(
        "--stale-after",
        type=float,
        default=None,
        help="可选：实时结果过期判定阈值秒数",
    )
    tasks_parser.add_argument(
        "--config",
        default=None,
        help="可选：JSON 对象字符串，或工程内 JSON/TOML 配置文件路径",
    )
    tasks_parser.add_argument(
        "--artifact",
        default=None,
        help="可选：指定工程 runs 目录内的任务产物路径",
    )
    tasks_parser.add_argument("--task-id", default=None, help="要查询或控制的单工程任务标识")
    tasks_parser.add_argument(
        "--action",
        choices=("get", "results", "pause", "resume", "confirm-recovery", "stop"),
        default=None,
        help="对指定 --task-id 执行的操作",
    )
    tasks_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="配合 --action results 使用，返回末尾最多 N 条结果",
    )
    tasks_parser.add_argument("--reason", default=None, help="暂停或停止原因说明")
    tasks_parser.add_argument("--actor", default="human", help="操作者标识（默认 human）")
    tasks_parser.add_argument("--confirmed-by", default=None, help="跨会话恢复确认人标识")
    tasks_parser.add_argument(
        "--expected-session-id",
        default=None,
        help="人工核对的目标会话标识（提交实时任务或确认恢复时使用）",
    )
    tasks_parser.add_argument(
        "--expected-firmware",
        default=None,
        help="固件变化时人工核对的目标固件版本",
    )
    tasks_parser.add_argument("--note", default="", help="确认恢复备注")
    tasks_parser.add_argument("--bridge-instance", default=None, help="可选：显式 Bridge 实例 ID")
    tasks_parser.add_argument(
        "--auto-start",
        action="store_true",
        help="提交任务时若工程后端未运行则先按需启动",
    )

    audit_parser = subparsers.add_parser(
        "audit",
        help="查看当前工程最近的安全拒绝与生命周期脱敏审计日志",
    )
    _add_workspace_and_json_args(audit_parser, "已初始化的工程工作区目录（默认当前目录）")
    audit_parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="最多返回的最近审计事件条数（默认 50）",
    )

    interrupt_parser = subparsers.add_parser(
        "interrupt",
        help="中断当前工程持久化 Kernel 正在运行的前台计算",
    )
    _add_workspace_and_json_args(interrupt_parser, "已初始化的工程工作区目录（默认当前目录）")

    restart_parser = subparsers.add_parser(
        "restart",
        help="重置当前工程持久化 Kernel，清空交互变量并保留工程后端",
    )
    _add_workspace_and_json_args(restart_parser, "已初始化的工程工作区目录（默认当前目录）")
    restart_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_START_TIMEOUT_S,
        help="等待新 Kernel 启动就绪的超时秒数",
    )

    submit_parser = subparsers.add_parser(
        "submit",
        help="在授权工程持久化 Kernel 中提交临时代码或正式脚本并固化完整运行记录",
    )
    _add_workspace_and_json_args(submit_parser, "已初始化的工程工作区目录（默认当前目录）")
    src_group = submit_parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument(
        "-c",
        "--code",
        default=None,
        help="提交临时 Python 代码片段（传 '-' 从标准输入读取整段代码）",
    )
    src_group.add_argument(
        "-s",
        "--script",
        default=None,
        help="提交工程工作区内的正式 Python 脚本路径",
    )
    submit_parser.add_argument(
        "--input",
        default=None,
        help="可选：录制数据 JSON 路径，提交时将固化原副本与 Parquet 数值存档",
    )
    submit_parser.add_argument(
        "--config",
        default=None,
        help="可选：JSON 对象字符串，或指向 JSON/TOML 配置文件的路径",
    )
    submit_parser.add_argument(
        "--name",
        default=None,
        help="可选：本次运行的实验名称",
    )
    submit_parser.add_argument(
        "--auto-start",
        action="store_true",
        help="若工程后端尚未运行，提交前先按需启动",
    )
    submit_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="单次脚本或代码执行超时秒数（省略时遵循工程上限默认）",
    )

    runs_parser = subparsers.add_parser(
        "runs",
        help="只读列出工程内固化运行记录或查看指定运行详情（离线可用，不执行代码）",
    )
    _add_workspace_and_json_args(runs_parser, "已初始化的工程工作区目录（默认当前目录）")
    runs_parser.add_argument(
        "--run-id",
        default=None,
        help="可选：查看指定 run_id 的完整固化快照与日志摘要",
    )

    replay_parser = subparsers.add_parser(
        "replay",
        help="脱离设备从持久副本离线重放既有固化运行，产生关联新运行并按容差比对差异",
    )
    replay_parser.add_argument(
        "workspace",
        nargs="?",
        default=None,
        help="工程工作区目录（省略时默认当前目录）；仅传单个位置参数且未传 --run-id 时视为 run_id",
    )
    replay_parser.add_argument(
        "run_id_pos",
        nargs="?",
        default=None,
        help="可选位置参数：要重放的父运行标识 run_id",
    )
    replay_parser.add_argument(
        "--run-id",
        dest="run_id",
        default=None,
        help="要重放的父运行标识 run_id",
    )
    replay_parser.add_argument(
        "--abs-tol",
        type=float,
        default=DEFAULT_REPLAY_ABS_TOL,
        help="预登记数值绝对容差（默认 1e-9）",
    )
    replay_parser.add_argument(
        "--rel-tol",
        type=float,
        default=DEFAULT_REPLAY_REL_TOL,
        help="预登记数值相对容差（默认 1e-6）",
    )
    replay_parser.add_argument(
        "--tolerance",
        default=None,
        help="可选：预登记容差配置（JSON 对象字符串或工程内 JSON/TOML 文件）",
    )
    replay_parser.add_argument(
        "--require-input",
        action="store_true",
        help="要求父运行必须包含持久化录制输入副本，缺失则列缺并阻断",
    )
    replay_parser.add_argument(
        "--require-integrity",
        action="store_true",
        help="要求父运行必须包含 integrity.json 完整性清单，旧运行缺少时拒绝重放",
    )
    replay_parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="仅只读检视父运行持久材料与证据完整性，不执行代码且不创建新运行",
    )
    replay_parser.add_argument(
        "--reexecute-incomplete",
        action="store_true",
        help="对 interrupted/timeout 父运行强制重新执行，而非仅保留未完成证据",
    )
    replay_parser.add_argument(
        "--strict-stdout",
        action="store_true",
        help="将标准输出差异纳入容差判定",
    )
    replay_parser.add_argument(
        "--strict-figures",
        action="store_true",
        help="将静态图表字节哈希差异纳入容差判定",
    )
    replay_parser.add_argument(
        "--name",
        default=None,
        help="可选：为重放产生的新运行指定实验名称",
    )
    replay_parser.add_argument(
        "--auto-start",
        action="store_true",
        default=True,
        help="若后端已停止则先按需启动隔离后端（默认开启）",
    )
    replay_parser.add_argument(
        "--no-auto-start",
        action="store_false",
        dest="auto_start",
        help="后端未运行时直接返回错误，不自动启动",
    )
    replay_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="单次重放执行超时秒数（省略时遵循工程上限默认）",
    )
    replay_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结构化重放与差异报告",
    )

    verify_parser = subparsers.add_parser(
        "verify-raw",
        help="只读核对实测资料包的显示/隐藏通道持续更新、图表布局与上游独立原始归档（A1/A2）",
    )
    verify_parser.add_argument(
        "bundle",
        help="实测资料包清单 JSON 路径（verification_bundle.json）",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出核对报告",
    )
    verify_parser.add_argument(
        "--output",
        default="",
        help="可选：将结构化 JSON 报告写入指定路径",
    )
    verify_parser.add_argument(
        "--markdown",
        default="",
        help="可选：将中文 Markdown 差异与质量报告写入指定路径",
    )
    verify_parser.add_argument(
        "--require-hardware",
        action="store_true",
        help="启用真机验收门禁：若缺少真实 MCU/普通传感器成对验证则返回非零退出码",
    )

    mcp_dispatch_parser = subparsers.add_parser(
        "mcp-dispatch",
        help="供现有 EmberProbe Agent Bridge 调用的 Lab 计算转发子命令（从 stdin 读取 JSON 参数）",
    )
    mcp_dispatch_parser.add_argument(
        "--workspace",
        required=True,
        help="由 EmberProbe Bridge 锁定的选中授权工程路径",
    )
    mcp_dispatch_parser.add_argument(
        "--method",
        required=True,
        help="目标 Lab Bridge 方法名（如 lab.status / lab.execute）",
    )
    _add_report_subparser(subparsers)
    register_takeover_subcommands(subparsers)
    register_online_subcommands(subparsers)
    register_release_subcommands(subparsers)
    return parser


def _add_report_common_replay_args(parser: argparse.ArgumentParser) -> None:
    """为 report export/verify 子命令添加共享的容差与重放边界参数。"""
    parser.add_argument(
        "--abs-tol",
        type=float,
        default=DEFAULT_REPLAY_ABS_TOL,
        help="数值绝对容差",
    )
    parser.add_argument(
        "--rel-tol",
        type=float,
        default=DEFAULT_REPLAY_REL_TOL,
        help="数值相对容差",
    )
    parser.add_argument(
        "--tolerance",
        default=None,
        help="可选：预登记容差配置（JSON 或工程内文件）",
    )
    parser.add_argument(
        "--require-input",
        action="store_true",
        help="要求父运行具备固化输入副本",
    )
    parser.add_argument(
        "--require-integrity",
        action="store_true",
        help="要求父运行具备 integrity.json 完整性清单",
    )
    parser.add_argument(
        "--auto-start",
        action="store_true",
        default=True,
        help="按需启动后端",
    )
    parser.add_argument(
        "--no-auto-start",
        action="store_false",
        dest="auto_start",
        help="禁止自动启动后端",
    )
    parser.add_argument("--timeout", type=float, default=None, help="重放执行超时秒数")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结果",
    )


def _add_report_subparser(subparsers: Any) -> None:
    """注册 emberlab report 子命令（export 导出与 verify 离线重放复核）。"""
    report_parser = subparsers.add_parser(
        "report",
        help="导出独立阻尼报告或一阶模型 PID 对照报告，并离线重放复核指标与候选排序",
    )
    rep_sub = report_parser.add_subparsers(dest="report_action", required=True)

    exp_parser = rep_sub.add_parser(
        "export",
        help="从工程固化运行或已有报告 JSON 导出中文 Markdown、结构化 JSON 与静态图",
    )
    exp_parser.add_argument(
        "workspace", nargs="?", default=".", help="工程工作区目录（默认当前目录）"
    )
    src_grp = exp_parser.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--run-id", default=None, help="从授权工程指定固化运行导出报告")
    src_grp.add_argument("--from-json", default=None, help="从已导出的报告 JSON 文件重新渲染导出")
    exp_parser.add_argument("--output-dir", default=None, help="报告产物输出目录")
    exp_parser.add_argument("--replay-run-id", default=None, help="可选：关联既有 T21 重放子运行")
    exp_parser.add_argument(
        "--with-replay",
        action="store_true",
        help="导出前先复用 T21 离线重放接口执行重放并附加父子运行差异报告",
    )
    exp_parser.add_argument("--no-figures", action="store_true", help="跳过静态图表重新生成")
    _add_report_common_replay_args(exp_parser)

    ver_parser = rep_sub.add_parser(
        "verify",
        help="脱离硬件离线复算阻尼/一阶/PID 指标与候选排序，并可选复用 T21 复核父子重放差异",
    )
    ver_parser.add_argument(
        "workspace",
        nargs="?",
        default=".",
        help="工程工作区目录（使用 --run-id 时生效）",
    )
    ver_parser.add_argument("--report", default=None, help="要离线复核的报告 JSON 文件路径")
    ver_parser.add_argument("--run-id", default=None, help="要复核的父运行标识 run_id")
    ver_parser.add_argument("--replay-run-id", default=None, help="可选：关联既有 T21 重放子运行")
    ver_parser.add_argument(
        "--run-replay", action="store_true", help="执行 T21 离线重放并比对父子报告"
    )
    ver_parser.add_argument("--output", default="", help="可选：将复核结果 JSON 写入指定路径")
    ver_parser.add_argument(
        "--markdown", default="", help="可选：将复核结果中文 Markdown 写入指定路径"
    )
    ver_parser.add_argument(
        "--require-complete-evidence",
        action="store_true",
        help="若存在必需补测项（incomplete_evidence）则返回非零退出码",
    )
    _add_report_common_replay_args(ver_parser)


def _print_error(exc: Exception, *, as_json: bool) -> int:
    """按文本或 JSON 格式将错误输出到 stderr 并返回退出码 1。"""
    code = exc.code if isinstance(exc, KernelBackendError) else "INVALID_ARGUMENT"
    if as_json:
        payload = {"ok": False, "error": {"code": code, "message": str(exc)}}
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"错误：{exc}", file=sys.stderr)
    return 1


def _format_init_text(result: InitResult) -> str:
    """将初始化结果渲染为简洁的中文文本。"""
    lines = [
        f"已初始化工程目录：{result.project_dir}",
        f"工作区：{result.workspace}",
    ]
    if result.created:
        lines.append("已创建：" + ", ".join(result.created))
    if result.skipped:
        lines.append("已保留：" + ", ".join(result.skipped))
    return "\n".join(lines)


def _format_check_lines(check: CheckResult) -> list[str]:
    """渲染单项诊断结果及其缺项与纠正提示。"""
    label = STATUS_LABELS.get(check.status, check.status.upper())
    lines = [f"[{label}] {check.name}: {check.summary}"]
    if check.missing:
        lines.append("  缺项：" + ", ".join(check.missing))
    for tip in check.remediation:
        lines.append(f"  建议：{tip}")
    return lines


def _format_doctor_text(report: DiagnosticReport) -> str:
    """将诊断报告渲染为便于人工排查的中文文本。"""
    offline_text = "就绪" if report.offline_ready else "未就绪"
    online_text = "已连接" if report.online_ready else "未连接（可离线使用）"
    lines = [
        f"EmberProbe Lab 环境诊断 ({report.platform})",
        f"工作区：{report.workspace}",
        f"Python：{report.python_version}",
        f"离线能力：{offline_text} | 在线工作区连接：{online_text}",
        "",
    ]
    for check in report.checks:
        lines.extend(_format_check_lines(check))
    return "\n".join(lines)


def _format_backend_status_text(status: BackendStatus) -> str:
    """将工程后端与持久化 Kernel 状态渲染为中文说明。"""
    state_label = BACKEND_STATE_LABELS.get(status.state, status.state)
    kernel_label = KERNEL_STATE_LABELS.get(status.kernel_state, status.kernel_state)
    lines = [
        f"工程：{status.project_name} ({status.workspace})",
        f"后端状态：{state_label} | Kernel 状态：{kernel_label}",
    ]
    if status.backend_id:
        lines.append(f"后端标识：{status.backend_id} (PID {status.pid})")
    if status.kernel_id:
        lines.append(
            f"Kernel 标识：{status.kernel_id} (PID {status.kernel_pid}，"
            f"代次 {status.kernel_generation}，已执行 {status.execution_count} 次)"
        )
    if status.active_execution_id:
        lines.append(f"活动前台执行：{status.active_execution_id}")
    if status.last_state_change:
        lines.append(f"最近状态变化：{status.last_state_change}")
    if status.summary:
        lines.append(f"说明：{status.summary}")
    return "\n".join(lines)


def _format_stop_text(result: BackendStopResult) -> str:
    """将停止工程后端结果渲染为中文状态变化说明。"""
    prev_label = BACKEND_STATE_LABELS.get(result.previous_state, result.previous_state)
    lines = [
        f"工作区：{result.workspace}",
        f"状态变化：{prev_label} -> 已停止",
    ]
    if result.previous_backend_id:
        lines.append(
            f"原后端：{result.previous_backend_id} (PID {result.previous_pid}，"
            f"Kernel PID {result.previous_kernel_pid})"
        )
    lines.append(f"影响说明：{result.impact_summary}")
    for warn in result.warnings:
        lines.append(f"警告：{warn}")
    return "\n".join(lines)


def _format_interrupt_text(result: KernelInterruptResult) -> str:
    """将中断前台计算结果渲染为中文状态变化说明。"""
    prev_label = KERNEL_STATE_LABELS.get(result.previous_kernel_state, result.previous_kernel_state)
    curr_label = KERNEL_STATE_LABELS.get(result.kernel_state, result.kernel_state)
    action_text = "已发送中断信号" if result.interrupted else "无需中断（当前空闲）"
    lines = [
        f"工作区：{result.workspace}",
        f"后端：{result.backend_id} | Kernel：{result.kernel_id} (代次 {result.kernel_generation})",
        f"中断动作：{action_text} | Kernel 状态：{prev_label} -> {curr_label}",
        f"影响说明：{result.impact_summary}",
    ]
    return "\n".join(lines)


def _format_restart_text(result: KernelRestartResult) -> str:
    """将重置持久化 Kernel 结果渲染为中文状态变化说明。"""
    lines = [
        f"工作区：{result.workspace}",
        f"后端：{result.backend_id}（保持运行）",
        f"Kernel 变更：{result.previous_kernel_id} (代次 {result.previous_kernel_generation}，"
        f"PID {result.previous_kernel_pid}) -> {result.kernel_id} "
        f"(代次 {result.kernel_generation}，PID {result.kernel_pid})",
        f"影响说明：{result.impact_summary}",
    ]
    return "\n".join(lines)


def _emit_execution_text(result: KernelExecutionResult) -> None:
    """将单次代码执行结果的标准输出、返回值与异常渲染到终端。"""
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)
    if result.result_text is not None:
        print(result.result_text)
    if result.error is not None:
        if result.error.traceback:
            print("\n".join(result.error.traceback), file=sys.stderr)
        else:
            print(f"{result.error.ename}: {result.error.evalue}", file=sys.stderr)
    if result.status != "ok":
        print(f"执行状态：{result.status}（{result.summary}）", file=sys.stderr)


def _execution_exit_code(status: str) -> int:
    """将执行状态映射为 CLI 退出码。"""
    if status == "ok":
        return 0
    if status == "interrupted":
        return 130
    return 1


def _run_init(args: argparse.Namespace) -> int:
    """执行 emberlab init 子命令。"""
    try:
        result = init_project(Path(args.workspace), force=args.force)
    except ValueError as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_init_text(result))
    return 0


def _run_doctor(args: argparse.Namespace) -> int:
    """执行 emberlab doctor 子命令。"""
    report = diagnose(Path(args.workspace))
    if args.as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_doctor_text(report))
    return 0 if report.offline_ready else 1


def _format_verify_raw_text(report: RawAcceptanceReport) -> str:
    """将原始样本核对结果渲染为简洁的中文终端摘要。"""
    hw_label = "已真机通过" if report.hardware_verified else "未真机验证（hardware_verified=false）"
    sw_label = "通过" if report.software_verification_passed else "失败"
    lines = [
        f"EmberProbe Lab 原始样本核对（{report.ticket} / {report.issue}）",
        f"证据来源：{report.evidence_origin} | 软件核对：{sw_label} | 真机验收：{hw_label}",
        f"A1 状态：passed={report.a1.passed}, hardware={report.a1.hardware_status}, "
        f"layout_unchanged={report.a1.layout_diff.unchanged}",
        f"A2 状态：passed={report.a2.passed}, hardware={report.a2.hardware_status}, "
        f"unexplained_drops={report.a2.total_unexplained_drops}, "
        f"same_ts_preserved={report.a2.all_same_timestamp_preserved}",
    ]
    if report.pending_real_hardware_items:
        lines.append("待补齐真机项：" + "；".join(report.pending_real_hardware_items))
    return "\n".join(lines)


def _run_verify_raw(args: argparse.Namespace) -> int:
    """执行 emberlab verify-raw 子命令（严格只读，不调用硬件设备）。"""
    try:
        bundle = load_verification_bundle(Path(args.bundle))
        report = verify_bundle(bundle)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(report.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json_text + "\n", encoding="utf-8")
    if args.markdown:
        md_path = Path(args.markdown).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_raw_verification_markdown(report), encoding="utf-8")

    if args.as_json:
        print(json_text)
    else:
        print(_format_verify_raw_text(report))

    if args.require_hardware:
        return 0 if report.hardware_verified else 1
    return 0 if report.software_verification_passed else 1


def _run_start(args: argparse.Namespace) -> int:
    """执行 emberlab start 子命令。"""
    try:
        status = start_backend(Path(args.workspace), timeout_s=args.timeout)
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_backend_status_text(status))
    return 0


def _run_status(args: argparse.Namespace) -> int:
    """执行 emberlab status 子命令。"""
    try:
        status = get_backend_status(Path(args.workspace))
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_backend_status_text(status))
    return 0


def _run_stop(args: argparse.Namespace) -> int:
    """执行 emberlab stop 子命令。"""
    try:
        result = stop_backend(Path(args.workspace), timeout_s=args.timeout)
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_stop_text(result))
    return 0


def _run_interrupt(args: argparse.Namespace) -> int:
    """执行 emberlab interrupt 子命令。"""
    try:
        result = interrupt_kernel(Path(args.workspace))
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_interrupt_text(result))
    return 0


def _run_restart(args: argparse.Namespace) -> int:
    """执行 emberlab restart 子命令。"""
    try:
        result = restart_kernel(Path(args.workspace), timeout_s=args.timeout)
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_restart_text(result))
    return 0


def _handle_repl_command(
    client: PersistentKernelClient,
    stripped: str,
    timeout_s: float | None,
) -> bool:
    """处理交互会话内的单行控制指令或代码执行，返回 False 表示退出会话。"""
    if stripped in (":quit", ":exit"):
        return False
    if stripped == ":status":
        print(_format_backend_status_text(client.status()))
        return True
    if stripped == ":interrupt":
        print(_format_interrupt_text(client.interrupt()))
        return True
    if stripped == ":restart":
        print(_format_restart_text(client.restart()))
        return True
    result = client.execute(stripped, timeout_s=timeout_s)
    _emit_execution_text(result)
    return True


def _read_repl_line(is_tty: bool, *, continuation: bool = False) -> str | None:
    """读取交互会话的一行输入，EOF 时返回 None。"""
    if is_tty:
        prompt = "......> " if continuation else "emberlab> "
        try:
            return input(prompt)
        except EOFError:
            return None
    line = sys.stdin.readline()
    return None if line == "" else line.rstrip("\r\n")


def _is_source_complete(source: str) -> bool:
    """判断缓冲代码是否已构成完整语句或显式语法错误（不完整返回 False）。"""
    try:
        return codeop.compile_command(source, symbol="exec") is not None
    except (SyntaxError, OverflowError, ValueError):
        return True


def _flush_repl_buffer(
    client: PersistentKernelClient,
    buffer: list[str],
    timeout_s: float | None,
) -> None:
    """提交当前交互缓冲区中的多行代码并清空缓冲。"""
    if not buffer:
        return
    code = "\n".join(buffer)
    buffer.clear()
    try:
        result = client.execute(code, timeout_s=timeout_s)
    except KernelBackendError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return
    _emit_execution_text(result)


def _process_repl_line(
    client: PersistentKernelClient,
    buffer: list[str],
    raw: str,
    timeout_s: float | None,
) -> bool:
    """处理单行交互输入（控制指令、单行语句或多行复合语句缓冲）。"""
    stripped = raw.strip()
    if not buffer and not stripped:
        return True
    if not buffer and stripped.startswith(":"):
        try:
            return _handle_repl_command(client, stripped, timeout_s)
        except KernelBackendError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return True
    if buffer and not stripped:
        _flush_repl_buffer(client, buffer, timeout_s)
        return True

    buffer.append(raw)
    if _is_source_complete("\n".join(buffer)):
        _flush_repl_buffer(client, buffer, timeout_s)
    return True


def _run_repl_session(client: PersistentKernelClient, timeout_s: float | None) -> int:
    """运行持久化 Kernel 交互连接会话，支持多行语句，退出时仅断开终端而不停止后端。"""
    status = client.status()
    print(
        f"已连接到工程持久化 Kernel：{status.project_name} | "
        f"后端 {status.backend_id} | Kernel {status.kernel_id} (代次 {status.kernel_generation})"
    )
    print(
        "提示：输入 Python 语句执行（多行块以空行结束），"
        "或使用 :status / :interrupt / :restart / :quit；断开终端不停止后端。"
    )

    is_tty = bool(sys.stdin.isatty())
    buffer: list[str] = []
    while True:
        try:
            raw = _read_repl_line(is_tty, continuation=bool(buffer))
        except KeyboardInterrupt:
            buffer.clear()
            print(
                "\n提示：已取消当前输入；如需中断 Kernel 计算请输入 :interrupt，"
                "退出请输入 :quit。"
            )
            continue
        if raw is None:
            _flush_repl_buffer(client, buffer, timeout_s)
            break
        if not _process_repl_line(client, buffer, raw, timeout_s):
            break

    print("已断开终端连接，工程后端与持久化 Kernel 仍在后台运行，可随时重新连接。")
    return 0


def _execute_connect_session(args: argparse.Namespace) -> int:
    """在建立持久化 Kernel 连接后分派交互会话、受控脚本或单次代码执行。"""
    with connect_kernel(Path(args.workspace), auto_start=args.auto_start) as client:
        if args.script is None and args.code is None:
            return _run_repl_session(client, args.timeout)
        if args.script is not None:
            result = client.execute_script(
                args.script,
                timeout_s=args.timeout,
                artifact_path=args.artifact,
            )
        else:
            snippet = sys.stdin.read() if args.code == "-" else args.code
            result = client.execute(
                snippet,
                timeout_s=args.timeout,
                artifact_path=args.artifact,
            )

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        _emit_execution_text(result)
    return _execution_exit_code(result.status)


def _run_connect(args: argparse.Namespace) -> int:
    """执行 emberlab connect 子命令（单次代码片段、受控脚本或交互连接会话）。"""
    if args.code is not None and args.script is not None:
        return _print_error(
            ValueError("-c/--code 与 --script 不能同时指定。"),
            as_json=args.as_json,
        )
    if args.code is None and args.script is None and args.as_json:
        return _print_error(
            ValueError("交互会话模式不支持 --json，请通过 -c/--code 或 --script 提交执行。"),
            as_json=True,
        )

    try:
        return _execute_connect_session(args)
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)


def _format_task_dict_text(payload: dict[str, object]) -> str:
    """将单条任务或控制结果字典渲染为简洁中文说明。"""
    task_data = payload["task"] if isinstance(payload.get("task"), dict) else payload
    tid = task_data.get("task_id", "")
    state = task_data.get("state") or task_data.get("status") or ""
    mode = task_data.get("mode")
    kind = task_data.get("kind", "")
    header = f"任务标识：{tid} | 状态：{state} | 类型：{kind}"
    if mode:
        header += f" | 模式：{mode}"
    lines = [header]
    if task_data.get("script_path") or task_data.get("source_script_path"):
        lines.append(f"脚本：{task_data.get('script_path') or task_data.get('source_script_path')}")
    if task_data.get("artifact_path"):
        lines.append(f"产物：{task_data['artifact_path']}")
    if task_data.get("result_count") is not None:
        lines.append(f"结果数：{task_data['result_count']}")
    if task_data.get("is_stale"):
        lines.append(
            f"[过期数据提示] {task_data.get('stale_reason') or '结果已过期'} "
            f"(最后有效样本={task_data.get('last_valid_sample_time')}, "
            f"最后有效结果={task_data.get('last_valid_result_at')})"
        )
    if task_data.get("pending_confirmation") is not None or state == "awaiting_reconfirm":
        lines.append(
            "[待确认恢复] 检测到断连或会话/固件切换边界，"
            "请人工核对后使用 --action confirm-recovery 确认开启独立分段。"
        )
    if task_data.get("last_error"):
        lines.append(f"[错误提示] {task_data['last_error']}")
    impact = payload.get("impact_summary") or task_data.get("summary")
    if impact:
        lines.append(f"说明：{impact}")
    return "\n".join(lines)


def _format_audit_text(events: tuple[AuditEvent, ...]) -> str:
    """将脱敏审计事件列表渲染为简洁中文文本。"""
    if not events:
        return "当前工程暂无审计事件记录。"
    return "\n".join(
        f"[{ev.timestamp}] {ev.outcome.upper()} {ev.event_type} ({ev.code}) "
        f"target={ev.target} | {ev.summary}"
        for ev in events
    )


def _parse_channels_arg(raw: str | None) -> list[str] | None:
    """将逗号分隔通道参数解析为非空通道列表。"""
    if raw is None or not raw.strip():
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _dispatch_task_submit_cli(ws: Path, args: argparse.Namespace) -> dict[str, object]:
    """根据是否指定 --mode 分发 T16 流式任务提交或 T18 通用隔离任务提交。"""
    if args.mode is None:
        task = submit_project_task(
            ws,
            code=args.submit_code,
            script_path=args.submit_script,
            artifact_path=args.artifact,
            auto_start=args.auto_start,
        )
        return task.to_dict()
    cfg = _parse_cli_config(args.config, ws)
    input_arg = (
        _resolve_cli_workspace_path(ws, args.input)
        if args.input is not None and str(args.input).strip()
        else None
    )
    script_arg = (
        _resolve_cli_workspace_path(ws, args.submit_script)
        if args.submit_script is not None
        else None
    )
    detail = submit_background_task(
        ws,
        script_path=script_arg,
        code=args.submit_code,
        mode=args.mode,
        name=args.name,
        channels=_parse_channels_arg(args.channels),
        input_path=input_arg,
        gap_policy=args.gap_policy,
        batch_size=args.batch_size,
        window_size=args.window_size,
        start_time=args.start_time,
        end_time=args.end_time,
        batch_interval_s=args.batch_interval,
        stale_after_s=args.stale_after,
        bridge_instance=args.bridge_instance,
        expected_session_id=args.expected_session_id,
        config=cfg,
        auto_start=args.auto_start,
    )
    return detail.to_dict()


def _dispatch_task_by_id_cli(ws: Path, args: argparse.Namespace) -> dict[str, object]:
    """按 --action 分发单个任务的查询、结果读取、暂停、恢复、确认恢复或停止。"""
    action = args.action or "get"
    task_id = str(args.task_id)
    if action == "results":
        items = get_background_task_results(ws, task_id, limit=args.limit)
        return {"task_id": task_id, "results": [item.to_dict() for item in items]}
    if action == "get":
        return get_background_task(ws, task_id).to_dict()
    if action == "confirm-recovery":
        res = confirm_background_task_recovery(
            ws,
            task_id,
            confirmed_by=str(args.confirmed_by or ""),
            expected_session_id=str(args.expected_session_id or ""),
            note=str(args.note or ""),
            expected_firmware=args.expected_firmware,
            bridge_instance=args.bridge_instance,
        )
        return res.to_dict()
    if args.reason is not None or args.actor != "human":
        if action == "pause":
            return pause_background_task(
                ws, task_id, reason=args.reason or "人工请求暂停任务", actor=args.actor
            ).to_dict()
        if action == "resume":
            return resume_background_task(ws, task_id, actor=args.actor).to_dict()
        return stop_background_task(
            ws, task_id, reason=args.reason or "人工请求停止任务", actor=args.actor
        ).to_dict()
    return control_project_task(ws, task_id, action).to_dict()


def _dispatch_tasks_action(args: argparse.Namespace) -> dict[str, object] | list[dict[str, object]]:
    """根据子命令参数执行后台任务提交、查询、结果读取、控制或列表。"""
    ws = Path(args.workspace)
    if args.submit_code is not None or args.submit_script is not None:
        return _dispatch_task_submit_cli(ws, args)
    if args.task_id:
        return _dispatch_task_by_id_cli(ws, args)
    return [item.to_dict() for item in list_background_tasks(ws)]


def _format_task_list_line(item: dict[str, object]) -> str:
    """将统一任务列表中的单条摘要格式化为带错误/过期/待确认标记的文本行。"""
    tags: list[str] = []
    if item.get("has_error") or item.get("last_error"):
        tags.append("【错误】")
    if item.get("is_stale"):
        tags.append("【过期】")
    if item.get("pending_reconfirm") or item.get("state") == "awaiting_reconfirm":
        tags.append("【待确认】")
    prefix = "".join(tags)
    mode_tag = f"/{item['mode']}" if item.get("mode") else ""
    state = item.get("state") or item.get("status")
    art = item.get("artifact_path") or ""
    return f"{prefix}{item['task_id']} [{state}] {item['kind']}{mode_tag} -> {art}"


def _print_tasks_text_output(payload: dict[str, object] | list[dict[str, object]]) -> None:
    """以简洁中文文本打印任务列表、结果列表或单任务详情。"""
    if isinstance(payload, list):
        if not payload:
            print("当前工程暂无隔离后台任务。")
            return
        for item in payload:
            print(_format_task_list_line(item))
        return
    if "results" in payload and isinstance(payload["results"], list):
        print(f"任务 {payload['task_id']} 共返回 {len(payload['results'])} 条结果。")
        return
    print(_format_task_dict_text(payload))


def _run_tasks(args: argparse.Namespace) -> int:
    """执行 emberlab tasks 子命令。"""
    if args.submit_code is not None and args.submit_script is not None:
        return _print_error(
            ValueError("--submit-code 与 --submit-script 不能同时指定。"),
            as_json=args.as_json,
        )
    try:
        payload = _dispatch_tasks_action(args)
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_error(exc, as_json=args.as_json)

    is_submit = args.submit_code is not None or args.submit_script is not None
    exit_code = (
        1
        if is_submit and isinstance(payload, dict) and payload.get("state") == "failed"
        else 0
    )
    if args.as_json:
        output = {"tasks": payload} if isinstance(payload, list) else payload
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return exit_code
    _print_tasks_text_output(payload)
    return exit_code


def _run_audit(args: argparse.Namespace) -> int:
    """执行 emberlab audit 子命令，输出脱敏审计日志。"""
    try:
        events = get_audit_log(Path(args.workspace), limit=args.limit)
    except (KernelBackendError, ValueError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(
            json.dumps(
                {"events": [ev.to_dict() for ev in events]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(_format_audit_text(events))
    return 0


def _resolve_cli_workspace_path(workspace: Path, raw_path: str) -> Path:
    """将 CLI 相对路径优先按工作区解析、其次按当前目录解析，返回规范绝对路径。"""
    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    ws_candidate = workspace.expanduser().resolve() / candidate
    if ws_candidate.exists():
        return ws_candidate.resolve()
    cwd_candidate = Path.cwd() / candidate
    if cwd_candidate.exists():
        return cwd_candidate.resolve()
    return ws_candidate.resolve()


def _parse_cli_config(raw: str | None, workspace: Path) -> dict[str, object] | None:
    """解析 --config 参数（JSON 对象字符串，或位于当前授权工程内的 JSON/TOML 文件）。"""
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--config JSON 解析失败：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--config 必须为 JSON 对象。")
        return parsed

    ws_resolved = workspace.expanduser().resolve()
    cfg_path = _resolve_cli_workspace_path(ws_resolved, stripped)
    if not _is_path_within(cfg_path, ws_resolved):
        raise ProjectAuthorizationError(
            f"拒绝读取工程工作区之外的配置文件：{raw}",
            code="CONFIG_OUT_OF_WORKSPACE",
        )
    if _is_path_within(cfg_path, runtime_dir_path(ws_resolved)):
        raise ProjectAuthorizationError(
            f"禁止将运行态目录文件作为配置文件：{raw}",
            code="CONFIG_PATH_FORBIDDEN",
        )
    if not cfg_path.is_file():
        raise ValueError(f"--config 既不是 JSON 对象字符串，也不是工程内存在的文件：{raw}")
    text = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() == ".toml":
        return dict(tomllib.loads(text))
    parsed_file = json.loads(text)
    if not isinstance(parsed_file, dict):
        raise ValueError(f"配置文件顶层必须为对象：{cfg_path}")
    return parsed_file


def _solidified_exit_code(status: str) -> int:
    """将固化运行状态映射为 CLI 退出码。"""
    if status == "completed":
        return 0
    if status == "interrupted":
        return 130
    return 1


def _format_solidified_run_text(result: SolidifiedRunResult) -> str:
    """将单次固化运行摘要、输出、产物与异常渲染为中文文本。"""
    lines = [
        f"运行标识：{result.run_id} | 模式：{result.mode} | 状态：{result.status}",
        f"实验名称：{result.experiment_name} | 固化目录：{result.run_dir}",
        f"代码快照：{result.code.snapshot_file} (sha256={result.code.sha256[:12]}...)",
    ]
    if result.parent_run_id:
        lines.append(f"父运行标识：{result.parent_run_id}")
    if result.code.source_path:
        lines.append(f"原脚本路径：{result.code.source_path}")
    if result.input.present:
        lines.append(
            f"输入数据集：{result.input.dataset_id} | 会话：{result.input.session_id} | "
            f"样本数：{result.input.sample_count}"
        )
    if result.stdout:
        lines.append("标准输出：\n" + result.stdout.rstrip("\n"))
    if result.stderr:
        lines.append("标准错误：\n" + result.stderr.rstrip("\n"))
    if result.result_text is not None:
        lines.append(f"表达式结果：{result.result_text}")
    if result.custom_result is not None:
        lines.append(
            "自定义结果：" + json.dumps(result.custom_result, ensure_ascii=False)
        )
    if result.figures:
        lines.append("图表产物：" + ", ".join(fig.path for fig in result.figures))
    if result.error is not None:
        lines.append(f"异常：{result.error.ename}: {result.error.evalue}")
    lines.append(f"说明：{result.summary}")
    return "\n".join(lines)


def _format_runs_list_text(items: Sequence[RunSummary]) -> str:
    """将固化运行列表渲染为紧凑中文表格文本。"""
    if not items:
        return "当前工程尚无固化运行记录。"
    lines = [f"共找到 {len(items)} 条固化运行记录（按时间倒序）："]
    for item in items:
        src = item.source_path or "<snippet>"
        parent_tag = f" | parent={item.parent_run_id}" if item.parent_run_id else ""
        lines.append(
            f"- {item.run_id} | {item.status} | {item.mode} | {item.experiment_name} | "
            f"{src} | sha256={item.code_sha256[:12]}{parent_tag}"
        )
    return "\n".join(lines)


def _run_submit(args: argparse.Namespace) -> int:
    """执行 emberlab submit 子命令，提交临时片段或正式脚本并固化运行。"""
    try:
        ws = Path(args.workspace)
        cfg = _parse_cli_config(args.config, ws)
        input_arg = (
            _resolve_cli_workspace_path(ws, args.input)
            if args.input is not None and str(args.input).strip()
            else None
        )
        if args.code is not None:
            snippet = sys.stdin.read() if args.code == "-" else args.code
            result = submit_snippet(
                ws,
                snippet,
                experiment_name=args.name,
                input_path=input_arg,
                config=cfg,
                auto_start=args.auto_start,
                timeout_s=args.timeout,
            )
        else:
            resolved_script = _resolve_cli_workspace_path(ws, args.script)
            result = submit_script(
                ws,
                resolved_script,
                experiment_name=args.name,
                input_path=input_arg,
                config=cfg,
                auto_start=args.auto_start,
                timeout_s=args.timeout,
            )
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_solidified_run_text(result))
    return _solidified_exit_code(result.status)


def _run_single_record(workspace: Path, run_id: str, *, as_json: bool) -> int:
    """只读读取并输出单个固化运行详情。"""
    try:
        record = get_run_record(workspace, run_id)
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_error(exc, as_json=as_json)
    if as_json:
        print(json.dumps(record.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_solidified_run_text(record))
    return 0


def _run_runs(args: argparse.Namespace) -> int:
    """执行 emberlab runs 子命令（严格只读，离线可用，不自动执行代码）。"""
    ws = Path(args.workspace)
    if args.run_id:
        return _run_single_record(ws, args.run_id, as_json=args.as_json)
    try:
        items = list_runs(ws)
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=2))
    else:
        print(_format_runs_list_text(items))
    return 0


def _resolve_replay_cli_target(args: argparse.Namespace) -> tuple[Path, str]:
    """解析 emberlab replay 的工作区与目标 run_id，兼容单参数与 --run-id 用法。"""
    if args.run_id is not None:
        if args.run_id_pos is not None:
            raise ValueError("请勿同时通过位置参数与 --run-id 指定父运行标识。")
        return (Path(args.workspace or "."), str(args.run_id))
    if args.workspace is not None and args.run_id_pos is not None:
        return (Path(args.workspace), str(args.run_id_pos))
    if args.workspace is not None:
        return (Path("."), str(args.workspace))
    raise ValueError("请指定要重放的父运行标识 run_id。")


def _build_replay_tolerance(args: argparse.Namespace, ws: Path) -> ReplayToleranceConfig:
    """结合 --tolerance 配置与命令行开关构造预登记容差对象。"""
    if args.tolerance is not None and str(args.tolerance).strip():
        raw_tol = _parse_cli_config(args.tolerance, ws) or {}
        if args.strict_stdout:
            raw_tol["strict_stdout"] = True
        if args.strict_figures:
            raw_tol["strict_figures"] = True
        return ReplayToleranceConfig.from_mapping(raw_tol)
    return ReplayToleranceConfig(
        abs_tol=args.abs_tol,
        rel_tol=args.rel_tol,
        strict_stdout=args.strict_stdout,
        strict_figures=args.strict_figures,
    )


def _replay_exit_code(result: ReplayRunResult) -> int:
    """将离线重放结果结论映射为一致的 CLI 退出码。"""
    if result.verdict == "matched":
        return 0
    if result.verdict == "inspect_only":
        return 0 if result.materials.executable else 1
    if result.replay_status == "interrupted":
        return 130
    return 1


def _format_replay_text(result: ReplayRunResult) -> str:
    """将离线重放结论、父子标识、缺项/篡改明细与容差差异渲染为中文文本。"""
    lines = [
        f"重放结论：{result.verdict} | "
        f"父运行：{result.parent_run_id}（状态：{result.parent_status}）",
        f"新运行标识：{result.replay_run_id or '<未创建>'} | "
        f"重放状态：{result.replay_status or '<未执行>'} | 已执行代码：{result.code_executed}",
        f"离线守卫：hardware_allowed={result.offline_guard.hardware_access_allowed} | "
        f"blocked_attempts={len(result.offline_guard.blocked_attempts)}",
    ]
    if result.materials.missing_items:
        lines.append("缺失材料：")
        for item in result.materials.missing_items:
            lines.append(f"  - [{item.category}] {item.path}：{item.reason}")
    if result.materials.tampered_items:
        lines.append("篡改/完整性异常：")
        for item in result.materials.tampered_items:
            lines.append(f"  - [{item.category}] {item.path}：{item.reason}")
    if result.materials.warnings:
        lines.append("完整性与环境提示：")
        for warn in result.materials.warnings:
            lines.append(f"  - {warn}")
    if result.diff is not None:
        lines.append(
            f"容差比对：within_tolerance={result.diff.within_tolerance} | "
            f"数值项={len(result.diff.numeric_comparisons)} | "
            f"差异项={len(result.diff.value_differences)}"
        )
        for diff_item in result.diff.value_differences[:10]:
            lines.append(f"  - {diff_item.field_path} ({diff_item.kind})：{diff_item.reason}")
    lines.append(f"说明：{result.summary}")
    return "\n".join(lines)


def _run_replay(args: argparse.Namespace) -> int:
    """执行 emberlab replay 子命令，脱离设备从持久副本创建重放运行并输出差异报告。"""
    try:
        ws, parent_run_id = _resolve_replay_cli_target(args)
        tol = _build_replay_tolerance(args, ws)
        result = replay_run(
            ws,
            parent_run_id,
            tolerance=tol,
            require_input=args.require_input,
            require_integrity_manifest=args.require_integrity,
            inspect_only=args.inspect_only,
            reexecute_incomplete=args.reexecute_incomplete,
            experiment_name=args.name,
            auto_start=args.auto_start,
            timeout_s=args.timeout,
        )
    except (KernelBackendError, ValueError, OSError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_replay_text(result))
    return _replay_exit_code(result)


def _format_report_export_text(bundle: ExportedReportBundle) -> str:
    """将报告导出结果渲染为简洁中文终端摘要。"""
    lines = [
        f"已导出报告：{bundle.report_id}（类型：{bundle.report_kind}）",
        f"输出目录：{bundle.output_dir}",
        f"Markdown：{bundle.markdown_path}",
        f"JSON：{bundle.json_path}",
        f"静态图数量：{len(bundle.figures)}",
    ]
    for fig in bundle.figures:
        lines.append(f"  - {fig.rel_path} ({fig.title})")
    if bundle.replay_reference is not None:
        rr = bundle.replay_reference
        lines.append(
            f"关联 T21 重放：parent={rr.parent_run_id} | child={rr.replay_run_id or '-'} | "
            f"verdict={rr.verdict} | within_tolerance={rr.within_tolerance}"
        )
    return "\n".join(lines)


def _format_report_verify_text(result: ReportReplayVerificationResult) -> str:
    """将报告离线复核结果渲染为简洁中文终端摘要。"""
    lines = [
        f"报告离线复核：{result.report_id}（类型：{result.report_kind}）",
        f"结论：{result.verdict} | 通过：{result.passed} | 硬件访问：{result.hardware_accessed}",
        f"指标复算：{result.metrics_verified} | 排序复核：{result.ranking_verified} | "
        f"静态图：{result.figures_verified} | T21 重放：{result.replay_verified}",
        f"证据来源：{result.evidence_origin} | 真机实测：{result.hardware_measured}",
    ]
    if result.mismatches:
        lines.append("偏差与失败项：")
        for item in result.mismatches:
            lines.append(f"  - {item}")
    if result.retest_requirements:
        lines.append(f"补测需求（{len(result.retest_requirements)} 项）：")
        for req in result.retest_requirements:
            lines.append(f"  - [{req.priority}] {req.code}：{req.reason}")
    lines.append(f"说明：{result.summary}")
    return "\n".join(lines)


def _build_report_tolerance(args: argparse.Namespace, ws: Path) -> ReplayToleranceConfig:
    """为 emberlab report 子命令解析预登记容差配置。"""
    if args.tolerance is not None and str(args.tolerance).strip():
        raw_tol = _parse_cli_config(args.tolerance, ws) or {}
        return ReplayToleranceConfig.from_mapping(raw_tol)
    return ReplayToleranceConfig(abs_tol=args.abs_tol, rel_tol=args.rel_tol)


def _execute_report_export(args: argparse.Namespace) -> ExportedReportBundle:
    """按 --from-json 或 --run-id 执行报告导出并返回产物清单。"""
    from emberlab.reports import export_report, export_report_from_run

    ws = Path(args.workspace)
    if args.from_json is not None:
        if args.with_replay or args.replay_run_id is not None:
            raise ValueError("--from-json 模式不能与 --with-replay 或 --replay-run-id 同时使用。")
        if not args.output_dir:
            raise ValueError("--from-json 模式必须显式提供 --output-dir。")
        src_path = Path(args.from_json).expanduser().resolve()
        payload = json.loads(src_path.read_text(encoding="utf-8"))
        return export_report(
            payload,
            Path(args.output_dir),
            include_figures=not args.no_figures,
        )
    tol = _build_report_tolerance(args, ws)
    return export_report_from_run(
        ws,
        str(args.run_id),
        output_dir=Path(args.output_dir) if args.output_dir else None,
        replay_run_id=args.replay_run_id,
        run_replay=args.with_replay,
        tolerance=tol,
        require_input=args.require_input,
        require_integrity_manifest=args.require_integrity,
        include_figures=not args.no_figures,
        auto_start=args.auto_start,
        timeout_s=args.timeout,
    )


def _run_report_export(args: argparse.Namespace) -> int:
    """执行 emberlab report export 子命令。"""
    try:
        bundle = _execute_report_export(args)
    except (KernelBackendError, ValueError, OSError, json.JSONDecodeError) as exc:
        return _print_error(exc, as_json=args.as_json)

    if args.as_json:
        print(json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_report_export_text(bundle))
    return 0


def _run_report_verify(args: argparse.Namespace) -> int:
    """执行 emberlab report verify 子命令（纯离线零硬件调用）。"""
    from emberlab.report_render import render_report_verification_markdown
    from emberlab.report_verify import verify_report_offline

    try:
        ws = Path(args.workspace)
        tol = _build_report_tolerance(args, ws)
        result = verify_report_offline(
            Path(args.report) if args.report else None,
            tolerance=tol,
            workspace=ws if args.run_id else None,
            parent_run_id=args.run_id,
            replay_run_id=args.replay_run_id,
            run_replay=args.run_replay,
            require_input=args.require_input,
            require_integrity_manifest=args.require_integrity,
            auto_start=args.auto_start,
            timeout_s=args.timeout,
        )
    except (KernelBackendError, ValueError, OSError, json.JSONDecodeError) as exc:
        return _print_error(exc, as_json=args.as_json)

    json_text = json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json_text + "\n", encoding="utf-8")
    if args.markdown:
        md_path = Path(args.markdown).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_report_verification_markdown(result), encoding="utf-8")

    if args.as_json:
        print(json_text)
    else:
        print(_format_report_verify_text(result))

    if args.require_complete_evidence:
        return 0 if result.verdict == "verified" else 1
    return 0 if result.passed else 1


def _run_report(args: argparse.Namespace) -> int:
    """分发 emberlab report 子命令。"""
    if args.report_action == "export":
        return _run_report_export(args)
    return _run_report_verify(args)


def _run_mcp_dispatch(args: argparse.Namespace) -> int:
    """执行 emberlab mcp-dispatch 子命令，面向现有 EmberProbe Bridge 转发单次计算请求。"""
    raw = sys.stdin.read()
    sys.stdout.write(run_mcp_dispatch_stdio(args.workspace, args.method, raw) + "\n")
    sys.stdout.flush()
    return 0


COMMAND_DISPATCH = {
    "init": _run_init,
    "doctor": _run_doctor,
    "start": _run_start,
    "status": _run_status,
    "stop": _run_stop,
    "connect": _run_connect,
    "tasks": _run_tasks,
    "audit": _run_audit,
    "interrupt": _run_interrupt,
    "restart": _run_restart,
    "submit": _run_submit,
    "runs": _run_runs,
    "replay": _run_replay,
    "report": _run_report,
    "inspect-vars": run_inspect_vars,
    "export": run_export,
    "verify-raw": _run_verify_raw,
    "verify-online": run_verify_online,
    "verify-release": run_verify_release,
    "mcp-dispatch": _run_mcp_dispatch,
}


def main(argv: Sequence[str] | None = None) -> int:
    """emberlab 命令行主入口，返回进程退出码。"""
    _configure_stdio_utf8()
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handler = COMMAND_DISPATCH[args.command]
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
