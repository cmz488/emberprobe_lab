"""EmberProbe Lab 命令行入口（emberlab）。"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from emberlab.doctor import CheckResult, DiagnosticReport, diagnose
from emberlab.project import InitResult, init_project

STATUS_LABELS = {
    "ok": "OK",
    "warn": "WARN",
    "error": "ERROR",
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


def _build_parser() -> argparse.ArgumentParser:
    """构建 emberlab 顶层与子命令解析器。"""
    parser = argparse.ArgumentParser(
        prog="emberlab",
        description="EmberProbe Lab 工程初始化与环境诊断工具",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"emberlab {_package_version()}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="在指定工作区初始化 emberlab 工程目录")
    init_parser.add_argument(
        "workspace",
        nargs="?",
        default=".",
        help="嵌入式工程或实验工作区目录（默认当前目录）",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="覆盖已有的 lab.toml 与 channels.toml 默认配置",
    )
    init_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出初始化结果",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="检查 Python、依赖、工程配置及 EmberProbe 连接",
    )
    doctor_parser.add_argument(
        "workspace",
        nargs="?",
        default=".",
        help="要诊断的工作区目录（默认当前目录）",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出诊断报告",
    )
    return parser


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


def _run_init(args: argparse.Namespace) -> int:
    """执行 emberlab init 子命令。"""
    try:
        result = init_project(Path(args.workspace), force=args.force)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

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


def main(argv: Sequence[str] | None = None) -> int:
    """emberlab 命令行主入口，返回进程退出码。"""
    _configure_stdio_utf8()
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "init":
        return _run_init(args)
    return _run_doctor(args)


if __name__ == "__main__":
    raise SystemExit(main())
