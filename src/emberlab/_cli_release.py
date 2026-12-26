"""emberlab CLI 的 T24 跨平台与 A1–A14 发布证据只读核对子命令（verify-release）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from emberlab.release_evidence import (
    DEFAULT_CROSS_PLATFORM_ABS_TOL,
    DEFAULT_CROSS_PLATFORM_REL_TOL,
    ReleaseEvidenceReport,
    load_release_evidence_bundle,
    render_release_evidence_markdown,
    verify_release_evidence_bundle,
)


def register_release_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """向 emberlab 顶层解析器注册只读发布证据核对子命令 emberlab verify-release。"""
    parser = subparsers.add_parser(
        "verify-release",
        help="只读核对 Linux/Windows 固定录制重放一致性与 A1–A14 发布门禁（禁止将未实测标为通过）",
    )
    parser.add_argument(
        "bundle",
        help="v0.1 首版证据汇总包 JSON 路径（如 docs/evidence/t24-v0.1-evidence-summary.json）",
    )
    parser.add_argument(
        "--abs-tol",
        type=float,
        default=DEFAULT_CROSS_PLATFORM_ABS_TOL,
        help="跨平台数值绝对容差（默认 1e-9）",
    )
    parser.add_argument(
        "--rel-tol",
        type=float,
        default=DEFAULT_CROSS_PLATFORM_REL_TOL,
        help="跨平台数值相对容差（默认 1e-6）",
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
        "--require-release-ready",
        action="store_true",
        help="启用首版发布签收门禁：任一实机验收项未验证或核对失败时返回退出码 1",
    )


def _format_verify_release_text(report: ReleaseEvidenceReport) -> str:
    """将发布证据核对结论渲染为简洁中文终端摘要。"""
    rel_label = (
        "可发布通过"
        if report.release_ready
        else f"禁止标为已发布通过（{report.release_status}）"
    )
    sw_label = "通过" if report.software_verification_passed else "失败"
    hw_plats = ", ".join(report.hardware_platforms_covered) or "无"
    ci_plats = ", ".join(report.ci_platforms_covered) or "无"
    lines = [
        f"EmberProbe Lab v0.1 首版证据核对（{report.ticket} / {report.issue}）",
        f"软件与跨平台核对：{sw_label} | 发布门禁：{rel_label}",
        f"普通 CI 覆盖平台：{ci_plats} | 真实硬件覆盖平台：{hw_plats}",
        f"跨平台固定录制比对：passed={report.cross_platform_passed}，"
        f"cases={len(report.cross_platform.cases)}",
        f"未实机验证条目数：{len(report.unverified_criteria_ids)} "
        f"({', '.join(report.unverified_criteria_ids) or '无'})",
    ]
    if report.issues:
        lines.append("检出问题：" + "；".join(report.issues))
    return "\n".join(lines)


def run_verify_release(args: argparse.Namespace) -> int:
    """执行 emberlab verify-release 子命令（严格只读，绝不访问真实设备）。"""
    try:
        bundle = load_release_evidence_bundle(Path(args.bundle))
        report = verify_release_evidence_bundle(
            bundle,
            abs_tol=args.abs_tol,
            rel_tol=args.rel_tol,
        )
    except (ValueError, OSError, json.JSONDecodeError) as exc:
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
        md_path.write_text(render_release_evidence_markdown(report), encoding="utf-8")

    if args.as_json:
        print(json_text)
    else:
        print(_format_verify_release_text(report))

    if args.require_release_ready:
        return 0 if report.release_ready else 1
    return 0 if report.software_verification_passed else 1
