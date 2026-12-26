"""T24 / Issue #25 双平台固定录制比对与 A1–A14 发布证据汇总核对脚本（零硬件）。"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from emberlab.release_evidence import (
    RELEASE_EVIDENCE_SCHEMA_VERSION,
    load_platform_replay_evidence,
    parse_release_evidence_bundle,
    render_release_evidence_markdown,
    verify_release_evidence_bundle,
)

UPSTREAM_BUILD_CANONICAL: dict[str, Any] = {
    "repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
    "baseline_commit": "48c61bceabec9080f1e44303199e3cc0ba06beb1",
    "version_label": "EmberProbe v0.9.7 beta + T11/T19 最小增量补丁",
    "patches": [
        "upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch",
        "upstream/emberprobe-48c61bce-t19/0002-t19-mcp-lab-compute-forwarding.patch",
    ],
    "diff_from_official_release": (
        "上游基线 48c61bce 及正式发布版均不包含 T11 独立实时订阅路由"
        "（lab.subscribe / lab.pull / lab.history.query / lab.unsubscribe）"
        "及 T19 现有 MCP 计算转发工具（lab_status / lab_start / lab_execute / "
        "lab_results / lab_interrupt / lab_restart / lab_stop）；未向上游仓库提交 PR。"
    ),
    "upstream_pr_submitted": False,
}

UPSTREAM_REF_T11 = "48c61bce (v0.9.7 beta) + 0001-t11 补丁（正式版缺 lab.* 流路由）"
UPSTREAM_REF_T11_T19 = (
    "48c61bce (v0.9.7 beta) + 0001-t11 + 0002-t19 补丁（正式版缺流与 MCP 计算路由）"
)
UPSTREAM_REF_NONE = "离线核心能力不依赖上游补丁；实机接入依赖 48c61bce + T11/T19"

COMPATIBILITY_NOTES_CANONICAL: tuple[str, ...] = (
    "上游正式版差异：BakeSheep/EmberProbe-MCU-Flash-Debug 基线 48c61bce 与正式版均未包含"
    " T11 实时流路由及 T19 MCP 计算转发工具，仅在本地隔离开发副本补丁中验证，且未向上游提交 PR。",
    "非图表隐藏通道归档差异：上游公开 variables.exportCsv 独立归档覆盖图表监视通道"
    "（含已显示与隐藏曲线）；非图表隐藏通道当前仅能经同源 lab.history.query 辅助对照，"
    "不构成独立 A2 归档。",
    "跨平台任务暂停语义：Linux 采用 SIGSTOP/SIGCONT 抢占式暂停（preemptive_signal）；"
    "Windows 采用检查点协作式暂停（cooperative_checkpoint），非协作死循环须通过 stop 终止。",
    "跨平台内存与子进程清理机制：Linux 采用 RLIMIT_AS/RLIMIT_CPU + PR_SET_PDEATHSIG；"
    "Windows 采用 64 位 Win32 Job Object（JOB_OBJECT_LIMIT_PROCESS_MEMORY + KILL_ON_JOB_CLOSE）。",
    "跨平台内核中断机制：Linux 通过信号中断前台计算；"
    "Windows 通过内核内本地回环令牌中断通道唤醒主线程。",
    "运行期隔离边界：PEP 578 sys.addaudithook 与独立子进程用于约束 Python 层文件/进程/硬件访问，"
    "不等同于操作系统级容器、seccomp 或独立网络命名空间强沙箱。",
    "T18 通用任务离线边界：不带 --mode 的 T18 通用隔离任务仅在线可查；"
    "需离线接管与无 AI 导出时须使用 T16 持久化流任务"
    "（--mode snapshot|rolling|cumulative）或 T15 固化运行（--run-id）。",
)


def build_canonical_criteria_entries() -> list[dict[str, Any]]:
    """构建当前仓库状态下的 A1–A14 逐项证据清单（如实区分普通 CI 与未验证实机项）。"""
    return [
        {
            "criterion_id": "A1",
            "title": "实机接入",
            "related_tickets": ["T01", "T10", "T11", "T12", "T13"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实 MCU、普通传感器与实机探针；仅开发副本回环）",
            "firmware_info": "合成回环固件夹具（非真实 MCU 刷写 ELF）",
            "upstream_build_ref": UPSTREAM_REF_T11,
            "compatibility_differences": [
                "正式版无 lab.* 独立订阅接口，缺能力时显式降级为离线录制模式",
                "本地开发副本回环在 Linux 执行，CI 仅执行契约与补丁指纹校验",
            ],
            "evidence_refs": [
                "docs/evidence/t01-cross-platform-smoke.md",
                "docs/evidence/t11-upstream-subscription.md",
                "docs/evidence/t13-raw-sample-verification.md",
                "tests/test_bridge_contract.py",
                "tests/test_live_stream.py",
                "tests/test_raw_verification.py",
            ],
            "unverified_gaps": [
                "真实 MCU + 普通传感器在真实 VS Code + 兼容 EmberProbe 下的"
                "连续采样接入与图表布局不变实机验收。"
            ],
        },
        {
            "criterion_id": "A2",
            "title": "原始数据",
            "related_tickets": ["T02", "T03", "T10", "T12", "T13"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实 MCU 与上游实机导出 CSV 归档）",
            "firmware_info": "合成回环样本与内置教学录制样例（非实机固件采集）",
            "upstream_build_ref": UPSTREAM_REF_T11,
            "compatibility_differences": [
                "上游 variables.exportCsv 覆盖图表监视通道；"
                "非图表隐藏通道仅支持同源辅助对照，不可单独通过独立 A2",
            ],
            "evidence_refs": [
                "docs/evidence/t13-raw-sample-verification.md",
                "docs/evidence/t13-raw-verification-loopback.json",
                "docs/design/raw-sample-verification.md",
                "tests/test_raw_verification.py",
                "tests/test_window_freeze.py",
            ],
            "unverified_gaps": [
                "真实 MCU 连续采样下冻结共同区间与上游独立原始 CSV 归档的逐点零未解释丢样核对。"
            ],
        },
        {
            "criterion_id": "A3",
            "title": "在线计算",
            "related_tickets": ["T16", "T19", "T20", "T23"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实 MCU、VS Code 宿主与外部 Coding Agent UI 会话）",
            "firmware_info": "合成回环固件 t23_bench_synthetic.elf@555555555555",
            "upstream_build_ref": UPSTREAM_REF_T11_T19,
            "compatibility_differences": [
                "上游正式版不含 T19 7 个 MCP 计算转发工具，"
                "未安装 Lab 时返回 LAB_NOT_INSTALLED 且上游功能可用",
            ],
            "evidence_refs": [
                "docs/evidence/t16-parallel-background-tasks.md",
                "docs/evidence/t19-mcp-compute-submission.md",
                "docs/evidence/t20-analysis-skill-takeover.md",
                "docs/evidence/t23-online-analysis-and-benchmark.md",
                "tests/test_online_verification.py",
            ],
            "unverified_gaps": [
                "真实 MCU 采样结束前经真实 VS Code EmberProbe MCP 与外部 Agent UI "
                "观察至少 2 个不同窗口更新（含前台忙、关面板与退对话）。"
            ],
        },
        {
            "criterion_id": "A4",
            "title": "人工接管",
            "related_tickets": ["T14", "T15", "T16", "T19", "T20"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实硬件在线采样会话的跨宿主人工接管）",
            "firmware_info": "离线录制与本地回环会话（非实机固件会话）",
            "upstream_build_ref": UPSTREAM_REF_T11_T19,
            "compatibility_differences": [
                "Linux 后台任务暂停为 SIGSTOP/SIGCONT 抢占式，Windows 为检查点协作式",
                "Windows 前台计算中断通过内核内回环令牌通道唤醒主线程",
                "不带 --mode 的 T18 通用任务仅在线可查，"
                "离线导出须用 T16 持久化流任务或 T15 固化运行",
            ],
            "evidence_refs": [
                "docs/evidence/t14-persistent-kernel.md",
                "docs/evidence/t15-script-submission-and-solidification.md",
                "docs/evidence/t16-parallel-background-tasks.md",
                "docs/evidence/t20-analysis-skill-takeover.md",
                "tests/test_persistent_kernel_cli.py",
                "tests/test_analysis_skill_takeover.py",
            ],
            "unverified_gaps": [
                "真实 MCU 在线采样场景下外部 AI 退出后由人工无 AI 接管真实硬件会话并持续导出。"
            ],
        },
        {
            "criterion_id": "A5",
            "title": "故障处理",
            "related_tickets": ["T10", "T11", "T17", "T23"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实探针物理断连、重刷固件与三态真机性能台架）",
            "firmware_info": "合成回环会话与 ELF 切换夹具",
            "upstream_build_ref": UPSTREAM_REF_T11_T19,
            "compatibility_differences": [
                "三态性能阈值按规格保持 deferred_until_real_hardware_baseline（不自定未实测阈值）",
                "跨未校准时钟域端到端延迟统一置 null，仅比较同源可验证分段延迟",
            ],
            "evidence_refs": [
                "docs/evidence/t17-backlog-gap-session-switch.md",
                "docs/evidence/t23-online-analysis-and-benchmark.md",
                "docs/evidence/t23-online-benchmark-loopback.json",
                "tests/test_stream_resilience.py",
                "tests/test_online_verification.py",
            ],
            "unverified_gaps": [
                "真实探针物理断连、重刷固件、慢消费者真实积压与 Lab 退出时的"
                "上游零阻塞及三态真机性能基线实测。"
            ],
        },
        {
            "criterion_id": "A6",
            "title": "基础计算",
            "related_tickets": ["T02", "T15", "T22"],
            "ci_software_status": "passed",
            "hardware_required": False,
            "hardware_status": "not_required",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "参考数据与预登记容差验证（不要求独立实机；实测对象归 A10/A11）",
            "firmware_info": "内置教学录制样例（stm32f4-thermal-demo@0.1.0 等）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "Linux 与 Windows 双平台 NumPy/SciPy 数值结果在 1e-9 绝对 / 1e-6 相对容差内一致",
            ],
            "evidence_refs": [
                "docs/evidence/t15-script-submission-and-solidification.md",
                "docs/evidence/t22-report-replay-verification.md",
                "tests/test_experiment_run.py",
                "tests/test_preprocessing_and_custom_analysis.py",
            ],
            "unverified_gaps": [],
        },
        {
            "criterion_id": "A7",
            "title": "重放",
            "related_tickets": ["T15", "T21", "T22"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "未实机覆盖（已完成离线录制运行停机清缓存重放，尚无实机运行记录重放）"
            ),
            "firmware_info": "内置教学录制样例（非真实 MCU 实测保存运行）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "离线重放子进程使用闭包固化 PEP 578 审计钩子阻断 Python 层网络与硬件访问，"
                "但不等同 OS 级容器强沙箱",
                "Windows 路径已归一化为 POSIX 相对路径并完成跨工作区重放验证",
            ],
            "evidence_refs": [
                "docs/evidence/t21-offline-replay.md",
                "docs/evidence/t21-replay-verification.json",
                "docs/evidence/t22-report-replay-verification.md",
                "tests/test_offline_replay.py",
                "scripts/verify_cross_platform_t24.py",
            ],
            "unverified_gaps": [
                "保存真实 MCU 在线实测运行记录，断开真实硬件并重启后端后的 A7 实机离线重放验收。"
            ],
        },
        {
            "criterion_id": "A8",
            "title": "隔离",
            "related_tickets": ["T18"],
            "ci_software_status": "passed",
            "hardware_required": False,
            "hardware_status": "not_required",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "双隔离临时工程多进程软件验证（未触及真实设备与真实 EmberProbe 凭据）"
            ),
            "firmware_info": "不涉及真实固件",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "Linux 使用 RLIMIT_AS/RLIMIT_CPU + PR_SET_PDEATHSIG + SIGSTOP；"
                "Windows 使用 Win32 Job Object + 协作检查点暂停",
                "不包含操作系统级容器/seccomp/独立用户强沙箱、网络出站隔离或文件系统总磁盘配额",
            ],
            "evidence_refs": [
                "docs/evidence/t18-execution-isolation.md",
                "docs/evidence/t18-isolation-verification.json",
                "tests/test_execution_isolation.py",
            ],
            "unverified_gaps": [
                "真实 VS Code + EmberProbe 真实多工作区凭据联调与 OS 级容器强沙箱"
                "（不在 v0.1 进程隔离范围内）。"
            ],
        },
        {
            "criterion_id": "A9",
            "title": "跨平台",
            "related_tickets": ["T01", "T21", "T24"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "普通 CI 双平台（Linux + Windows）安装、启动与同一固定录制重放已通过；"
                "实机覆盖平台数=0"
            ),
            "firmware_info": (
                "固定录制样例（recorded_temperature_run / mechanical_free_decay / thermal_step）"
            ),
            "upstream_build_ref": UPSTREAM_REF_T11_T19,
            "compatibility_differences": [
                "已验证 Linux 与 Windows 同一固定录制规范 SHA-256、脚本 SHA-256、"
                "数值指标与 PID 排名一致",
                "两平台普通 CI 覆盖均不等同于任一平台的真机实测覆盖",
            ],
            "evidence_refs": [
                ".github/workflows/ci.yml",
                "docs/evidence/t01-cross-platform-smoke.md",
                "docs/evidence/t24-cross-platform-evidence.md",
                "docs/evidence/t24-replay-linux-ci.json",
                "docs/evidence/t24-replay-windows-ci.json",
                "docs/evidence/t24-v0.1-evidence-bundle.json",
                "scripts/verify_cross_platform_t24.py",
                "tests/test_release_evidence_t24.py",
            ],
            "unverified_gaps": [
                "Linux 或 Windows 至少一个真实桌面宿主 + 真实 MCU 台架的实机端到端覆盖"
                "（未实测平台严禁标为实机通过）。"
            ],
        },
        {
            "criterion_id": "A10",
            "title": "实测辨识",
            "related_tickets": ["T03", "T04", "T22"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": "未实机覆盖（无真实普通教学对象输入输出实测记录）",
            "firmware_info": "内置热过程仿真阶跃录制（recorded_thermal_step_fit.json）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "模拟录制已显式标注 evidence_origin=simulated_recording，"
                "报告校验器拒绝将其伪装为真机实测",
            ],
            "evidence_refs": [
                "docs/evidence/t22-report-replay-verification.md",
                "tests/test_io_validation.py",
                "tests/test_first_order_identification.py",
            ],
            "unverified_gaps": [
                "真实普通教学对象（如热过程/电机台架）输入输出实测记录的一阶模型辨识与单位核验。"
            ],
        },
        {
            "criterion_id": "A11",
            "title": "阻尼分析",
            "related_tickets": ["T05", "T22"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "未实机覆盖（已知真值与内置机械仿真衰减已通过，缺真实机械教学台衰减采样）"
            ),
            "firmware_info": "内置机械自由衰减仿真录制（recorded_mechanical_free_decay.json）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "缺少校准质量与运动坐标约束时强制拒绝推算有量纲物理阻尼系数，"
                "且禁止自由衰减结果进入 PID 整定",
            ],
            "evidence_refs": [
                "docs/evidence/t22-report-replay-verification.md",
                "tests/test_damping_estimation.py",
                "tests/test_reports_and_replay.py",
            ],
            "unverified_gaps": [
                "真实机械教学台架自由衰减实测记录的阻尼比与固有频率核查。"
            ],
        },
        {
            "criterion_id": "A12",
            "title": "独立验证",
            "related_tickets": ["T06", "T22"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "未实机覆盖（内置热过程留出仿真记录验证通过，缺真实对象留出实测数据）"
            ),
            "firmware_info": "内置热过程独立留出录制（recorded_thermal_step_holdout.json）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "区间泄漏、同源重叠、验证失败与证据不足均硬阻断进入 PID 整定",
            ],
            "evidence_refs": [
                "docs/evidence/t22-report-replay-verification.md",
                "tests/test_model_validation.py",
                "tests/test_reports_and_replay.py",
            ],
            "unverified_gaps": [
                "至少一个真实受控教学对象模型在独立实测留出记录上通过预登记误差阈值验证。"
            ],
        },
        {
            "criterion_id": "A13",
            "title": "整定与复现",
            "related_tickets": ["T07", "T08", "T22"],
            "ci_software_status": "passed",
            "hardware_required": True,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "未实机覆盖（已基于内置仿真模型完成候选整定、仿真对照与双平台离线重放，零设备写入）"
            ),
            "firmware_info": "仿真模型对照与离线重放（禁止自动应用 PID 参数到 MCU）",
            "upstream_build_ref": UPSTREAM_REF_NONE,
            "compatibility_differences": [
                "Linux 与 Windows 双平台复算候选指标与排名顺序完全一致，"
                "并强制 hardware_accessed=false",
            ],
            "evidence_refs": [
                "docs/evidence/t22-report-replay-verification.md",
                "docs/evidence/t22-report-replay-verification.json",
                "tests/test_pid_baseline.py",
                "tests/test_pid_tuning.py",
                "tests/test_reports_and_replay.py",
            ],
            "unverified_gaps": [
                "基于通过 A12 实机独立验证的真实对象模型生成候选、"
                "离线重放并在人工确认边界下评估台架表现。"
            ],
        },
        {
            "criterion_id": "A14",
            "title": "主动采集设计",
            "related_tickets": ["T09"],
            "ci_software_status": "passed",
            "hardware_required": False,
            "hardware_status": "unverified",
            "ci_platforms_covered": ["Linux", "Windows"],
            "hardware_platforms_covered": [],
            "hardware_profile": (
                "仅完成方法设计、双层限幅规范、报告契约、Skill 与 17/17 虚构事件桌面预演"
                "（零硬件调用）"
            ),
            "firmware_info": "虚构固件安全契约预演（未修改真实固件）",
            "upstream_build_ref": (
                "不调用上游硬件写接口；实机边读边写须复用上游 variables_write 且经人工确认"
            ),
            "compatibility_differences": [
                "按 v0.1 规格仅交付无硬件设计评审与桌面预演；"
                "未经人工确认与实机台架验证严禁标为已实机通过",
            ],
            "evidence_refs": [
                "docs/design/emberprobe-active-capture/method.md",
                "docs/design/emberprobe-active-capture/SKILL.md",
                "docs/evidence/t09-active-capture-rehearsal.md",
                "tests/test_active_capture_rehearsal.py",
            ],
            "unverified_gaps": [
                "现场人员单次人工确认及真实教学台架上的 MCU 硬限幅、斜率限幅、"
                "联锁禁用锁存与超时回退实机验证。"
            ],
        },
    ]


def build_release_bundle_dict(
    linux_doc: dict[str, Any],
    windows_doc: dict[str, Any],
) -> dict[str, Any]:
    """根据双平台脱敏重放证据与仓库现状组装标准 v0.1 首版证据汇总包字典。"""
    return {
        "schema_version": RELEASE_EVIDENCE_SCHEMA_VERSION,
        "ticket": "v0.1-T24",
        "issue": "#25",
        "generated_at": datetime.now(UTC).isoformat(),
        "claimed_release_ready": False,
        "claimed_release_status": "release_blocked_unverified_hardware",
        "claimed_all_criteria_passed": False,
        "upstream_build": copy.deepcopy(UPSTREAM_BUILD_CANONICAL),
        "linux_replay": copy.deepcopy(linux_doc),
        "windows_replay": copy.deepcopy(windows_doc),
        "criteria": build_canonical_criteria_entries(),
        "compatibility_notes": list(COMPATIBILITY_NOTES_CANONICAL),
    }


def _mutate_and_expect_reject(
    base_doc: dict[str, Any],
    case_name: str,
    mutator: Any,
) -> dict[str, Any]:
    """对合法汇总包施加单点篡改，验证核对器 fail-closed 拒收。"""
    mutated = copy.deepcopy(base_doc)
    mutator(mutated)
    try:
        bundle = parse_release_evidence_bundle(mutated)
        report = verify_release_evidence_bundle(bundle)
        rejected = not report.software_verification_passed
        issues = list(report.issues)
    except ValueError as exc:
        rejected = True
        issues = [str(exc)]
    return {"case": case_name, "rejected_as_expected": rejected, "issues": issues}


def run_negative_self_tests(base_doc: dict[str, Any]) -> list[dict[str, Any]]:
    """执行 10 组防伪造、仓库样本绑定与来源一致性负例自检，确认全部精准拒收。"""
    def _claim_release_ready_with_realistic_text(d: dict[str, Any]) -> None:
        for entry in d["criteria"]:
            if entry["hardware_required"]:
                entry["hardware_status"] = "verified"
                entry["hardware_platforms_covered"] = ["Linux"]
                entry["hardware_profile"] = "STM32F407VGT6 + NTC-10k + CMSIS-DAP"
                entry["firmware_info"] = "realistic_bench.elf@deadbeefcafebabe"
                entry["unverified_gaps"] = []
        d["claimed_release_ready"] = True
        d["claimed_all_criteria_passed"] = True
        d["claimed_release_status"] = "release_ready"

    def _spoof_a1_hardware(d: dict[str, Any]) -> None:
        d["criteria"][0]["hardware_status"] = "verified"
        d["criteria"][0]["hardware_platforms_covered"] = ["Linux"]
        d["criteria"][0]["hardware_profile"] = "STM32F407VGT6 + NTC-10k"
        d["criteria"][0]["firmware_info"] = "real_bench.elf@1234567890abcdef"
        d["criteria"][0]["unverified_gaps"] = []

    def _same_os_linux(d: dict[str, Any]) -> None:
        d["windows_replay"]["os_name"] = "Linux"

    def _sha_mismatch(d: dict[str, Any]) -> None:
        d["windows_replay"]["replays"][0]["recording_canonical_sha256"] = "0" * 64

    def _both_sides_fake_sha(d: dict[str, Any]) -> None:
        d["linux_replay"]["replays"][0]["recording_canonical_sha256"] = "a" * 64
        d["windows_replay"]["replays"][0]["recording_canonical_sha256"] = "a" * 64

    def _commit_sha_mismatch(d: dict[str, Any]) -> None:
        d["linux_replay"]["git_commit_sha"] = "1111111"
        d["windows_replay"]["git_commit_sha"] = "2222222"

    def _ci_run_url_mismatch(d: dict[str, Any]) -> None:
        d["linux_replay"]["execution_environment"] = "ci_github_actions"
        d["windows_replay"]["execution_environment"] = "ci_github_actions"
        d["linux_replay"]["ci_run_url"] = "https://github.com/cmz488/emberprobe_lab/actions/runs/1"
        d["windows_replay"]["ci_run_url"] = (
            "https://github.com/cmz488/emberprobe_lab/actions/runs/2"
        )
        d["linux_replay"]["ci_job_name"] = "test-and-smoke (Linux)"
        d["windows_replay"]["ci_job_name"] = "test-and-smoke (Windows)"

    def _numeric_drift(d: dict[str, Any]) -> None:
        d["windows_replay"]["replays"][0]["numeric_outputs"]["temperature_mean_c"] += 0.5

    def _drop_a14(d: dict[str, Any]) -> None:
        d["criteria"] = [c for c in d["criteria"] if c["criterion_id"] != "A14"]

    def _leak_local_path(d: dict[str, Any]) -> None:
        d["linux_replay"]["platform_label"] = "Linux /home/alice/secret"

    cases = [
        ("realistic_text_release_ready_spoof_rejected", _claim_release_ready_with_realistic_text),
        ("spoofed_a1_hardware_text_rejected", _spoof_a1_hardware),
        ("same_os_masquerade_rejected", _same_os_linux),
        ("recording_sha256_mismatch_rejected", _sha_mismatch),
        ("both_sides_fake_repo_sha_rejected", _both_sides_fake_sha),
        ("commit_sha_mismatch_rejected", _commit_sha_mismatch),
        ("ci_run_url_mismatch_rejected", _ci_run_url_mismatch),
        ("cross_platform_numeric_drift_rejected", _numeric_drift),
        ("missing_a14_criterion_rejected", _drop_a14),
        ("sensitive_local_path_leak_rejected", _leak_local_path),
    ]
    return [_mutate_and_expect_reject(base_doc, name, fn) for name, fn in cases]


def _configure_stdio_utf8() -> None:
    """将标准输出与错误流切换为 UTF-8，避免 Windows 终端乱码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    """加载 Linux 与 Windows 重放证据，生成并核对 A1–A14 发布汇总包与报告。"""
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(
        description="EmberProbe Lab T24 跨平台复核与 A1–A14 发布证据汇总核对脚本"
    )
    parser.add_argument("--linux", type=Path, required=True, help="Linux 平台脱敏重放证据 JSON")
    parser.add_argument("--windows", type=Path, required=True, help="Windows 平台脱敏重放证据 JSON")
    parser.add_argument(
        "--bundle-output",
        type=Path,
        default=None,
        help="可选：写出标准 v0.1 汇总证据包 JSON（供 emberlab verify-release 直接核对）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="可选：写出核对结果报告 JSON（含负例对照）",
    )
    parser.add_argument("--markdown", type=Path, default=None, help="可选：写出中文 Markdown 报告")
    parser.add_argument(
        "--require-release-ready",
        action="store_true",
        help="启用首版发布签收门禁（未真机通过时返回退出码 1）",
    )
    args = parser.parse_args()

    linux_ev = load_platform_replay_evidence(args.linux)
    windows_ev = load_platform_replay_evidence(args.windows)
    bundle_doc = build_release_bundle_dict(linux_ev.to_dict(), windows_ev.to_dict())
    bundle = parse_release_evidence_bundle(bundle_doc)
    report = verify_release_evidence_bundle(bundle)
    negatives = run_negative_self_tests(bundle_doc)
    all_negatives_rejected = all(item["rejected_as_expected"] for item in negatives)

    if args.bundle_output is not None:
        args.bundle_output.parent.mkdir(parents=True, exist_ok=True)
        args.bundle_output.write_text(
            json.dumps(bundle_doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )

    out_payload = {
        "report": report.to_dict(),
        "negative_controls": negatives,
        "all_negative_controls_rejected": all_negatives_rejected,
    }
    rendered = json.dumps(out_payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    if args.markdown is not None:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(render_release_evidence_markdown(report), encoding="utf-8")

    print(rendered, end="")
    if not report.software_verification_passed or not all_negatives_rejected:
        return 1
    if args.require_release_ready and not report.release_ready:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
