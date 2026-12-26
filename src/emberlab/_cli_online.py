"""emberlab CLI 的 T23 实机在线分析与三态性能对照只读核对子命令（verify-online）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from emberlab.online_verification import (
    OnlineAcceptanceReport,
    load_online_verification_bundle,
    render_online_verification_markdown,
    verify_online_bundle,
)


def register_online_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """向 emberlab 顶层解析器注册只读核对子命令 emberlab verify-online。"""
    parser = subparsers.add_parser(
        "verify-online",
        help="只读核对在线分析时间线、故障隔离与三态性能对照资料包（A3/A5，不操作硬件）",
    )
    parser.add_argument(
        "bundle",
        help="在线分析验收资料包清单 JSON 路径（online_verification_bundle.json）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结构化核对报告",
    )
    parser.add_argument(
        "--output",
        default="",
        help="可选：将结构化 JSON 核对报告写入指定路径",
    )
    parser.add_argument(
        "--markdown",
        default="",
        help="可选：将中文 Markdown 核对报告写入指定路径",
    )
    parser.add_argument(
        "--require-hardware",
        action="store_true",
        help="启用真机验收门禁：若缺少真实 MCU/普通传感器实测验证则返回非零退出码",
    )


def _format_verify_online_text(report: OnlineAcceptanceReport) -> str:
    """将在线分析与三态性能对照核对结论渲染为简洁中文终端摘要。"""
    hw_label = "已真机通过" if report.hardware_verified else "未真机验证（hardware_verified=false）"
    sw_label = "通过" if report.software_verification_passed else "失败"
    lines = [
        f"EmberProbe Lab 在线分析与三态性能对照核对（{report.ticket} / {report.issue}）",
        f"证据来源：{report.evidence_origin} | 软件核对：{sw_label} | 真机验收：{hw_label}",
        f"A3 时间线：passed={report.a3.passed}, hardware={report.a3.hardware_status}, "
        f"updates_before_end={report.a3.updates_before_sampling_end}, "
        f"distinct_windows={report.a3.distinct_window_ids_before_end}",
        f"A5 故障隔离：passed={report.a5.passed}, hardware={report.a5.hardware_status}, "
        f"upstream_blocked={report.a5.upstream_blocked_anywhere}, "
        f"silent_stitching={report.a5.silent_stitching_detected}",
        f"三态基准：passed={report.benchmark.passed}, "
        f"parity={report.benchmark.condition_parity_verified}, "
        f"clock_ok={report.benchmark.clock_discipline_verified}, "
        f"thresholds_enforced={report.benchmark.thresholds_enforced}",
    ]
    if report.issues:
        lines.append("检出问题：" + "；".join(report.issues))
    if report.pending_real_hardware_items:
        lines.append("待补齐真机项：" + "；".join(report.pending_real_hardware_items))
    return "\n".join(lines)


def run_verify_online(args: argparse.Namespace) -> int:
    """执行 emberlab verify-online 子命令（严格只读，绝不访问真实设备）。"""
    try:
        bundle = load_online_verification_bundle(Path(args.bundle))
        report = verify_online_bundle(bundle)
    except ValueError as exc:
        if args.as_json:
            payload = {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}
            print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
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
        md_path.write_text(render_online_verification_markdown(report), encoding="utf-8")

    if args.as_json:
        print(json_text)
    else:
        print(_format_verify_online_text(report))

    if args.require_hardware:
        return 0 if report.hardware_verified else 1
    return 0 if report.software_verification_passed else 1
