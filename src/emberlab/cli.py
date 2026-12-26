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
from emberlab.raw_verification import (
    RawAcceptanceReport,
    load_verification_bundle,
    render_raw_verification_markdown,
    verify_bundle,
)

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


def main(argv: Sequence[str] | None = None) -> int:
    """emberlab 命令行主入口，返回进程退出码。"""
    _configure_stdio_utf8()
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "init":
        return _run_init(args)
    if args.command == "verify-raw":
        return _run_verify_raw(args)
    return _run_doctor(args)


if __name__ == "__main__":
    raise SystemExit(main())
