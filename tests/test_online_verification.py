"""v0.1 T23 实机在线分析时间线、故障隔离、三态性能对照与只读核对测试（A3 / A5）。"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT
from emberlab.online_verification import (
    DEFAULT_THRESHOLD_POLICY,
    ONLINE_VERIFICATION_SCHEMA_VERSION,
    load_online_verification_bundle,
    render_online_verification_markdown,
    verify_online_bundle,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DESIGN_DOC_PATH = REPO_ROOT / "docs" / "design" / "online-analysis-verification.md"
EVIDENCE_MD_PATH = REPO_ROOT / "docs" / "evidence" / "t23-online-analysis-and-benchmark.md"
EVIDENCE_JSON_PATH = REPO_ROOT / "docs" / "evidence" / "t23-online-benchmark-loopback.json"


def _emberlab_exe() -> Path:
    """定位当前虚拟环境内的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _load_t23_verifier() -> ModuleType:
    """动态加载 scripts/verify_online_analysis_t23.py 模块。"""
    script_path = REPO_ROOT / "scripts" / "verify_online_analysis_t23.py"
    spec = importlib.util.spec_from_file_location("verify_online_analysis_t23", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_valid_bundle_dict(*, origin: str = "real_hardware_paired") -> dict[str, Any]:
    """构造满足全部 A3/A5 与三态基准严格核对规则的只读资料包字典（测试夹具）。"""
    is_real = origin == "real_hardware_paired"
    load_base = {
        "firmware": "thermal_bench.elf@a1b2c3d4e5f6",
        "channels": ["motor_speed", "hidden_curve_var", "motor_current", "fault_flag"],
        "configured_interval_ms": 5.0,
        "configured_rate_hz": 200.0,
        "duration_s": 2.0,
        "upstream_emitted_frames": 400,
        "upstream_emitted_samples": 1600,
        "upstream_effective_throughput_sps": 800.0,
        "upstream_archive_rows_written": 400,
        "upstream_sampling_blocked": False,
        "upstream_backpressured": False,
        "gap_count": 0,
        "missing_sample_count": 0,
        "duplicate_batch_count": 0,
        "duplicate_sample_count": 0,
        "backlog_max_depth": 0,
        "backlog_evicted_batches": 0,
        "backlog_evicted_samples": 0,
        "upstream_rss_mb_peak": 82.5,
        "upstream_cpu_time_s": 0.08,
        "upstream_cpu_percent": 4.0,
    }
    uncal_seg = {
        "segment_name": "device_to_host_uncalibrated",
        "clock_source": "device_vs_host_uncalibrated",
        "time_source_role": "cross_clock_uncalibrated",
        "clock_calibrated": False,
        "cross_clock_domain": True,
        "sample_count": 0,
        "min_ms": None,
        "p50_ms": None,
        "p95_ms": None,
        "p99_ms": None,
        "max_ms": None,
        "notes": "时钟未校准，不计算跨时钟绝对延迟。",
    }
    delivery_seg = {
        "segment_name": "upstream_frame_delivery_ms",
        "clock_source": "host_monotonic_hrtime",
        "time_source_role": "host_monotonic",
        "clock_calibrated": True,
        "cross_clock_domain": False,
        "sample_count": 400,
        "min_ms": 0.02,
        "p50_ms": 0.05,
        "p95_ms": 0.12,
        "p99_ms": 0.18,
        "max_ms": 0.25,
    }
    return {
        "schema_version": ONLINE_VERIFICATION_SCHEMA_VERSION,
        "bundle_id": "unit-test-online-bundle-001",
        "capture_profile": {
            "evidence_origin": origin,
            "mcu": "STM32F407VGT6" if is_real else None,
            "sensor": "NTC-10k 温度传感器" if is_real else None,
            "probe": "CMSIS-DAP" if is_real else None,
            "firmware": "thermal_bench.elf@a1b2c3d4e5f6",
            "upstream_build": {
                "repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
                "baseline_commit": UPSTREAM_BASELINE_COMMIT,
                "version_label": "v0.9.7 beta",
                "patch_or_commit": "t11+t19-dev-patch",
                "diff_from_official_release": "正式版未包含 lab.* 独立订阅与计算转发路由",
            },
            "sampling_conditions": {
                "operating_condition": "常温 25 degC 阶跃测试工况",
                "configured_interval_ms": 5.0,
                "clock_source": "host_monotonic_aligned",
                "time_source_role": "host_received",
                "time_unit": "ms",
                "host_os": "Linux 6.12 x86_64",
                "vscode_version": "1.96.2",
                "emberlab_version": "0.1.0",
            },
        },
        "timeline": {
            "sampling_started_at": "2026-12-26T08:00:00+00:00",
            "sampling_ended_at": "2026-12-26T08:00:30+00:00",
            "sampling_started_mono_s": 100.0,
            "sampling_ended_mono_s": 130.0,
            "timeline_clock_source": "host_wall_utc+host_monotonic",
            "sample_clock_source": "host_monotonic_aligned",
            "sample_time_source_role": "host_received",
            "sample_time_unit": "ms",
            "live_subscription_used": True,
            "csv_polling_masquerade": False,
            "mcp_window_updates": [
                {
                    "update_index": 1,
                    "observed_at": "2026-12-26T08:00:05+00:00",
                    "observed_mono_s": 105.0,
                    "produced_at": "2026-12-26T08:00:04+00:00",
                    "observation_clock_source": "host_wall_utc+host_monotonic",
                    "via_mcp_tool": "lab_execute",
                    "mcp_run_id": "run-1",
                    "task_id": "task-a3",
                    "window_snapshot_id": "win-001",
                    "result_sequence": 1,
                    "sample_time_range": [1798272000005.0, 1798272000005.0],
                    "sample_clock_source": "host_monotonic_aligned",
                    "sample_time_unit": "ms",
                    "sample_count": 4,
                    "quality_flags": ["valid"],
                    "sampling_active_at_observation": True,
                    "phase": "initial_online",
                },
                {
                    "update_index": 2,
                    "observed_at": "2026-12-26T08:00:10+00:00",
                    "observed_mono_s": 110.0,
                    "produced_at": "2026-12-26T08:00:09+00:00",
                    "observation_clock_source": "host_wall_utc+host_monotonic",
                    "via_mcp_tool": "lab_execute",
                    "mcp_run_id": "run-2",
                    "task_id": "task-a3",
                    "window_snapshot_id": "win-002",
                    "result_sequence": 2,
                    "sample_time_range": [1798272000005.0, 1798272000010.0],
                    "sample_clock_source": "host_monotonic_aligned",
                    "sample_time_unit": "ms",
                    "sample_count": 4,
                    "quality_flags": ["valid"],
                    "sampling_active_at_observation": True,
                    "phase": "initial_online",
                },
                {
                    "update_index": 3,
                    "observed_at": "2026-12-26T08:00:16+00:00",
                    "observed_mono_s": 116.0,
                    "produced_at": "2026-12-26T08:00:14+00:00",
                    "observation_clock_source": "host_wall_utc+host_monotonic",
                    "via_mcp_tool": "lab_execute",
                    "mcp_run_id": "run-3",
                    "task_id": "task-a3",
                    "window_snapshot_id": "win-003",
                    "result_sequence": 3,
                    "sample_time_range": [1798272000005.0, 1798272000015.0],
                    "sample_clock_source": "host_monotonic_aligned",
                    "sample_time_unit": "ms",
                    "sample_count": 6,
                    "quality_flags": ["valid"],
                    "sampling_active_at_observation": True,
                    "phase": "foreground_busy",
                },
                {
                    "update_index": 4,
                    "observed_at": "2026-12-26T08:00:20+00:00",
                    "observed_mono_s": 120.0,
                    "produced_at": "2026-12-26T08:00:19+00:00",
                    "observation_clock_source": "host_wall_utc+host_monotonic",
                    "via_mcp_tool": "lab_execute",
                    "mcp_run_id": "run-4",
                    "task_id": "task-a3",
                    "window_snapshot_id": "win-004",
                    "result_sequence": 4,
                    "sample_time_range": [1798272000010.0, 1798272000020.0],
                    "sample_clock_source": "host_monotonic_aligned",
                    "sample_time_unit": "ms",
                    "sample_count": 6,
                    "quality_flags": ["valid"],
                    "sampling_active_at_observation": True,
                    "phase": "panel_closed",
                },
                {
                    "update_index": 5,
                    "observed_at": "2026-12-26T08:00:27+00:00",
                    "observed_mono_s": 127.0,
                    "produced_at": "2026-12-26T08:00:24+00:00",
                    "observation_clock_source": "host_wall_utc+host_monotonic",
                    "via_mcp_tool": "lab_execute",
                    "mcp_run_id": "run-5",
                    "task_id": "task-a3",
                    "window_snapshot_id": "win-005",
                    "result_sequence": 5,
                    "sample_time_range": [1798272000015.0, 1798272000025.0],
                    "sample_clock_source": "host_monotonic_aligned",
                    "sample_time_unit": "ms",
                    "sample_count": 6,
                    "quality_flags": ["valid"],
                    "sampling_active_at_observation": True,
                    "phase": "after_dialog_exit",
                },
            ],
            "foreground_busy": {
                "phase": "foreground_busy",
                "started_at": "2026-12-26T08:00:12+00:00",
                "ended_at": "2026-12-26T08:00:16+00:00",
                "started_mono_s": 112.0,
                "ended_mono_s": 116.0,
                "updates_during_phase": 1,
                "observed_window_ids": ["win-003"],
            },
            "panel_closed": {
                "phase": "panel_closed",
                "started_at": "2026-12-26T08:00:17+00:00",
                "ended_at": "2026-12-26T08:00:21+00:00",
                "started_mono_s": 117.0,
                "ended_mono_s": 121.0,
                "updates_during_phase": 1,
                "observed_window_ids": ["win-004"],
                "independent_of_chart_ui": True,
            },
            "dialog_exit": {
                "phase": "dialog_exit",
                "started_at": "2026-12-26T08:00:22+00:00",
                "ended_at": "2026-12-26T08:00:28+00:00",
                "started_mono_s": 122.0,
                "ended_mono_s": 128.0,
                "updates_during_phase": 1,
                "observed_window_ids": ["win-005"],
                "reconnected_at": "2026-12-26T08:00:26+00:00",
            },
        },
        "fault_scenarios": [
            {
                "scenario_id": "backlog_gap",
                "injected": True,
                "fault_located": True,
                "stale_marked": False,
                "upstream_sampling_blocked": False,
                "upstream_sampling_continued": True,
                "upstream_samples_during_or_after_fault": 20,
                "last_valid_sample_time_preserved": True,
                "silent_stitching_occurred": False,
                "gap_policy": "latest",
                "missing_sample_count": None,
            },
            {
                "scenario_id": "disconnect_recovery",
                "injected": True,
                "fault_located": True,
                "stale_marked": True,
                "upstream_sampling_blocked": False,
                "upstream_sampling_continued": True,
                "upstream_samples_during_or_after_fault": 12,
                "last_valid_sample_time_preserved": True,
                "silent_stitching_occurred": False,
                "unconfirmed_resume_rejected": True,
                "previous_segment": "seg-001",
                "confirmed_recovery_new_segment": "seg-002",
                "new_segment_result_count": 2,
            },
            {
                "scenario_id": "task_exception",
                "injected": True,
                "fault_located": True,
                "stale_marked": True,
                "upstream_sampling_blocked": False,
                "upstream_sampling_continued": True,
                "upstream_samples_during_or_after_fault": 12,
                "last_valid_sample_time_preserved": True,
                "silent_stitching_occurred": False,
                "sibling_task_unaffected": True,
            },
            {
                "scenario_id": "lab_exit",
                "injected": True,
                "fault_located": True,
                "stale_marked": True,
                "upstream_sampling_blocked": False,
                "upstream_sampling_continued": True,
                "upstream_samples_during_or_after_fault": 16,
                "last_valid_sample_time_preserved": True,
                "silent_stitching_occurred": False,
                "subscription_released": True,
                "orphan_workers_remaining": 0,
                "sampling_stopped_by_lab": False,
            },
        ],
        "benchmark": {
            "threshold_policy": DEFAULT_THRESHOLD_POLICY,
            "enforced_thresholds": {},
            "clock_domains": [
                {
                    "clock_source": "host_monotonic_hrtime",
                    "time_source_role": "host_monotonic",
                    "time_unit": "ms",
                    "calibrated_against_device": False,
                }
            ],
            "lab_disabled": {
                **load_base,
                "state_name": "lab_disabled",
                "lab_received_batches": 0,
                "lab_received_samples": 0,
                "lab_effective_throughput_sps": 0.0,
                "lab_processed_windows": 0,
                "latency_segments": [delivery_seg, uncal_seg],
                "lab_backend_rss_mb_peak": 0.0,
                "lab_worker_rss_mb_peak": 0.0,
                "total_lab_rss_mb_peak": 0.0,
                "lab_total_cpu_time_s": 0.0,
                "lab_total_cpu_percent": 0.0,
            },
            "subscribe_only": {
                **load_base,
                "state_name": "subscribe_only",
                "lab_received_batches": 400,
                "lab_received_samples": 1600,
                "lab_effective_throughput_sps": 800.0,
                "lab_processed_windows": 0,
                "latency_segments": [delivery_seg, uncal_seg],
                "lab_backend_rss_mb_peak": 95.0,
                "lab_worker_rss_mb_peak": 0.0,
                "total_lab_rss_mb_peak": 95.0,
                "lab_total_cpu_time_s": 0.09,
                "lab_total_cpu_percent": 4.5,
            },
            "analysis_running": {
                **load_base,
                "state_name": "analysis_running",
                "lab_received_batches": 400,
                "lab_received_samples": 1600,
                "lab_effective_throughput_sps": 800.0,
                "lab_processed_windows": 40,
                "latency_segments": [delivery_seg, uncal_seg],
                "lab_backend_rss_mb_peak": 210.0,
                "lab_worker_rss_mb_peak": 120.0,
                "total_lab_rss_mb_peak": 330.0,
                "lab_total_cpu_time_s": 0.25,
                "lab_total_cpu_percent": 12.5,
            },
        },
    }


def _write_bundle(tmp_path: Path, payload: dict[str, Any], name: str = "bundle.json") -> Path:
    """将资料包字典落盘为 JSON 文件。"""
    target = tmp_path / name
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _strip_optional_load_state_fields(d: dict[str, Any]) -> None:
    """删除三态中大量必填性能指标并置空 firmware，验证解析器绝不静默放行。"""
    st = d["benchmark"]["analysis_running"]
    st["firmware"] = ""
    for key in (
        "upstream_rss_mb_peak",
        "upstream_cpu_time_s",
        "gap_count",
        "backlog_max_depth",
        "duplicate_batch_count",
        "upstream_sampling_blocked",
    ):
        st.pop(key, None)


def _delete_latency_bool_and_set_numeric(d: dict[str, Any]) -> None:
    """删除分段延迟的两个布尔开关并填入数值 p50_ms，验证解析器 fail-closed。"""
    seg = d["benchmark"]["analysis_running"]["latency_segments"][1]
    seg.pop("clock_calibrated", None)
    seg.pop("cross_clock_domain", None)
    seg["p50_ms"] = 2.5


def test_valid_real_hardware_bundle_passes_all_gates_and_cli(tmp_path: Path) -> None:
    """确认完整的真机实测资料包通过全部软件与真机门禁且 CLI 退出码为 0。"""
    bundle_path = _write_bundle(tmp_path, _sample_valid_bundle_dict(origin="real_hardware_paired"))
    report = verify_online_bundle(load_online_verification_bundle(bundle_path))
    assert report.software_verification_passed is True
    assert report.hardware_executed is True
    assert report.hardware_verified is True
    assert report.overall_status == "hardware_verified"
    assert report.a3.hardware_status == "passed"
    assert report.a5.hardware_status == "passed"
    assert report.benchmark.thresholds_enforced is False
    assert report.pending_real_hardware_items == ()

    out_json = tmp_path / "rep.json"
    out_md = tmp_path / "rep.md"
    proc = subprocess.run(
        [
            str(_emberlab_exe()),
            "verify-online",
            str(bundle_path),
            "--require-hardware",
            "--json",
            "--output",
            str(out_json),
            "--markdown",
            str(out_md),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_json.is_file() and out_md.is_file()
    md = render_online_verification_markdown(report)
    assert "hardware_verified = true" in md
    assert DEFAULT_THRESHOLD_POLICY in md


def test_loopback_origin_never_passes_hardware_gate(tmp_path: Path) -> None:
    """确认本地开发副本回环来源永不通过真机验收，且 --require-hardware 返回退出码 1。"""
    bundle_path = _write_bundle(
        tmp_path,
        _sample_valid_bundle_dict(origin="local_dev_copy_loopback"),
    )
    report = verify_online_bundle(load_online_verification_bundle(bundle_path))
    assert report.software_verification_passed is True
    assert report.hardware_executed is False
    assert report.hardware_verified is False
    assert report.overall_status == "software_verified_hardware_unverified"
    assert report.a3.hardware_status == "unverified"
    assert report.a5.hardware_status == "unverified"
    assert len(report.pending_real_hardware_items) >= 3

    sw = subprocess.run(
        [str(_emberlab_exe()), "verify-online", str(bundle_path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    hw = subprocess.run(
        [str(_emberlab_exe()), "verify-online", str(bundle_path), "--require-hardware", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert sw.returncode == 0
    assert hw.returncode == 1


@pytest.mark.parametrize(
    ("case_name", "mutator", "expected_error_fragment"),
    [
        (
            "latency_missing_booleans_with_numeric",
            _delete_latency_bool_and_set_numeric,
            "缺少必填字段",
        ),
        (
            "latency_empty_clock_source",
            lambda d: d["benchmark"]["analysis_running"]["latency_segments"][0].update(
                {"clock_source": ""}
            ),
            "clock_source",
        ),
        (
            "latency_unknown_time_role",
            lambda d: d["benchmark"]["analysis_running"]["latency_segments"][0].update(
                {"time_source_role": "unknown"}
            ),
            "未知或空时钟标识",
        ),
        (
            "benchmark_empty_clock_domains",
            lambda d: d["benchmark"].update({"clock_domains": []}),
            "clock_domains 必须为非空数组",
        ),
        (
            "load_state_missing_required_metrics",
            _strip_optional_load_state_fields,
            "缺少必填字段",
        ),
        (
            "load_state_empty_firmware",
            lambda d: d["benchmark"]["lab_disabled"].update({"firmware": "   "}),
            "firmware",
        ),
        (
            "backlog_gap_missing_policy",
            lambda d: d["fault_scenarios"][0].pop("gap_policy"),
            "gap_policy",
        ),
        (
            "backlog_gap_missing_sample_count_field",
            lambda d: d["fault_scenarios"][0].pop("missing_sample_count"),
            "missing_sample_count",
        ),
    ],
)
def test_schema_parse_mutations_rejected_fail_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Any,
    expected_error_fragment: str,
) -> None:
    """确认缺失必填性能/时钟/故障字段或空时钟来源在加载阶段直接 fail-closed 报错。"""
    payload = copy.deepcopy(_sample_valid_bundle_dict(origin="real_hardware_paired"))
    mutator(payload)
    bundle_path = _write_bundle(tmp_path, payload, f"parse_{case_name}.json")
    with pytest.raises(ValueError, match=expected_error_fragment):
        load_online_verification_bundle(bundle_path)


@pytest.mark.parametrize(
    ("case_name", "mutator", "expected_issue_fragment"),
    [
        (
            "spoofed_placeholder_mcu",
            lambda d: d["capture_profile"].update({"mcu": "mock-mcu"}),
            "缺少或含占位必填档案",
        ),
        (
            "uncalibrated_cross_clock_numeric",
            lambda d: d["benchmark"]["analysis_running"]["latency_segments"][1].update(
                {"p50_ms": 2.5}
            ),
            "跨越未校准时钟域却输出了数值延迟",
        ),
        (
            "undeclared_segment_clock_source",
            lambda d: d["benchmark"]["analysis_running"]["latency_segments"][0].update(
                {"clock_source": "undeclared_clock"}
            ),
            "未在 benchmark.clock_domains 中声明",
        ),
        (
            "non_monotonic_latency_quantiles",
            lambda d: d["benchmark"]["analysis_running"]["latency_segments"][0].update(
                {"p50_ms": 0.2, "p95_ms": 0.1}
            ),
            "不满足单调顺序",
        ),
        (
            "throughput_inconsistent_with_samples_duration",
            lambda d: d["benchmark"]["analysis_running"].update(
                {"upstream_effective_throughput_sps": 10.0}
            ),
            "samples/duration",
        ),
        (
            "lab_received_exceeds_upstream_emitted",
            lambda d: d["benchmark"]["subscribe_only"].update({"lab_received_samples": 9999}),
            "超过上游发射样本数",
        ),
        (
            "total_lab_rss_inconsistent_with_components",
            lambda d: d["benchmark"]["analysis_running"].update({"total_lab_rss_mb_peak": 50.0}),
            "backend+worker",
        ),
        (
            "custom_invented_thresholds",
            lambda d: d["benchmark"].update({"enforced_thresholds": {"max_cpu_percent": 15.0}}),
            "自定性能验收阈值",
        ),
        (
            "condition_parity_mismatch",
            lambda d: d["benchmark"]["subscribe_only"].update({"configured_interval_ms": 20.0}),
            "目标采样间隔不一致",
        ),
        (
            "only_one_update_before_sampling_end",
            lambda d: d["timeline"].update(
                {"mcp_window_updates": d["timeline"]["mcp_window_updates"][:1]}
            ),
            "不足 2 次",
        ),
        (
            "bogus_mcp_tool_name",
            lambda d: d["timeline"]["mcp_window_updates"][0].update({"via_mcp_tool": "lab_bogus"}),
            "非法的 MCP 工具",
        ),
        (
            "duplicate_window_snapshot_id",
            lambda d: d["timeline"]["mcp_window_updates"][1].update(
                {"window_snapshot_id": "win-001"}
            ),
            "重复 window_snapshot_id",
        ),
        (
            "phase_timestamp_in_2020_outside_sampling",
            lambda d: d["timeline"]["foreground_busy"].update(
                {"started_at": "2020-01-01T00:00:00+00:00", "ended_at": "2020-01-01T00:01:00+00:00"}
            ),
            "越出采样窗口",
        ),
        (
            "phase_fake_window_id",
            lambda d: d["timeline"]["panel_closed"].update(
                {"observed_window_ids": ["not-a-real-window"]}
            ),
            "不存在的窗口标识",
        ),
        (
            "phase_inflated_update_count_999",
            lambda d: d["timeline"]["foreground_busy"].update({"updates_during_phase": 999}),
            "updates_during_phase",
        ),
        (
            "dialog_reconnect_in_2030",
            lambda d: d["timeline"]["dialog_exit"].update(
                {"reconnected_at": "2030-01-01T00:00:00+00:00"}
            ),
            "重连时间必须位于",
        ),
        (
            "csv_polling_masquerade",
            lambda d: d["timeline"].update({"csv_polling_masquerade": True}),
            "禁止使用 CSV",
        ),
        (
            "panel_closed_not_independent",
            lambda d: d["timeline"]["panel_closed"].update({"independent_of_chart_ui": False}),
            "independent_of_chart_ui = true",
        ),
        (
            "upstream_blocked_during_fault",
            lambda d: d["fault_scenarios"][0].update({"upstream_sampling_blocked": True}),
            "上游原采样被阻塞",
        ),
        (
            "backlog_gap_trivial_single_sample",
            lambda d: d["fault_scenarios"][0].update(
                {"upstream_samples_during_or_after_fault": 1}
            ),
            "至少须为 2",
        ),
        (
            "disconnect_recovery_same_segment_seg001",
            lambda d: d["fault_scenarios"][1].update({"confirmed_recovery_new_segment": "seg-001"}),
            "不得与故障前分段",
        ),
        (
            "disconnect_recovery_zero_new_segment_results",
            lambda d: d["fault_scenarios"][1].update({"new_segment_result_count": 0}),
            "新分段至少产出 1 条",
        ),
        (
            "silent_stitching_detected",
            lambda d: d["fault_scenarios"][1].update({"silent_stitching_occurred": True}),
            "静默拼接",
        ),
        (
            "orphan_workers_remaining",
            lambda d: d["fault_scenarios"][3].update({"orphan_workers_remaining": 1}),
            "孤儿工作子进程",
        ),
        (
            "missing_fault_scenario",
            lambda d: d["fault_scenarios"].pop(),
            "缺少必填故障注入场景",
        ),
    ],
)
def test_negative_controls_fail_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Any,
    expected_issue_fragment: str,
) -> None:
    """确认全部伪造实机、跨时钟、阶段造假、非法工具、同分段伪恢复与自定阈值均 fail-closed 拒收。"""
    payload = copy.deepcopy(_sample_valid_bundle_dict(origin="real_hardware_paired"))
    mutator(payload)
    bundle_path = _write_bundle(tmp_path, payload, f"{case_name}.json")
    report = verify_online_bundle(load_online_verification_bundle(bundle_path))
    assert report.software_verification_passed is False
    assert report.hardware_verified is False
    assert any(expected_issue_fragment in item for item in report.issues), report.issues


def test_t23_end_to_end_loopback_via_actual_t16_to_t20_interfaces() -> None:
    """通过真实 T16/T17/T18/T19/T20 接口在跨平台 CI 执行完整无硬件端到端回环验证。"""
    verifier = _load_t23_verifier()
    result = verifier.run_verification(
        dev_dir=None,
        base_dir=None,
        burst_frames=24,
        interval_ms=5.0,
    )
    assert result["software_verification_passed"] is True
    assert result["hardware_executed"] is False
    assert result["hardware_verified"] is False
    assert result["a3_hardware_status"] == "unverified"
    assert result["a5_hardware_status"] == "unverified"
    assert result["real_credentials_used"] is False
    assert result["cli_verify_online_sw_exit_code"] == 0
    assert result["cli_verify_online_require_hardware_exit_code"] == 1
    assert result["a3_interface_checks"]["distinct_mcp_client_processes"] is True
    assert result["a3_interface_checks"]["offline_export_ai_used"] is False
    assert (
        result["a5_interface_checks"]["dual_project_cross_task_rejected_code"] == "TASK_NOT_FOUND"
    )
    assert len(result["negative_controls"]) == 7
    assert all(item["rejected_as_expected"] is True for item in result["negative_controls"])

    rep = result["acceptance_report"]
    assert rep["a3"]["updates_before_sampling_end"] >= 2
    assert rep["a3"]["foreground_busy_continued"] is True
    assert rep["a3"]["panel_closed_continued"] is True
    assert rep["a3"]["dialog_exit_continued"] is True
    assert rep["a5"]["upstream_blocked_anywhere"] is False
    assert rep["a5"]["silent_stitching_detected"] is False
    disc = next(s for s in rep["fault_scenarios"] if s["scenario_id"] == "disconnect_recovery")
    assert disc["details"]["transport_disconnect_pause_reason"] == "transport_disconnected"
    assert disc["details"]["transport_recovery_segment"] == "seg-002"
    assert disc["details"]["firmware_recovery_segment"] == "seg-003"
    assert rep["benchmark"]["condition_parity_verified"] is True
    assert rep["benchmark"]["clock_discipline_verified"] is True
    assert rep["benchmark"]["thresholds_enforced"] is False


def test_t23_evidence_docs_and_json_consistency() -> None:
    """确认 T23 设计手册、证据文档与结构化 JSON 均齐全且明确标注未验证实机范围。"""
    assert DESIGN_DOC_PATH.is_file(), "缺少 T23 在线分析只读核对设计手册"
    assert EVIDENCE_MD_PATH.is_file(), "缺少 T23 验证证据 Markdown 文档"
    assert EVIDENCE_JSON_PATH.is_file(), "缺少 T23 回环基准证据 JSON"

    md_text = EVIDENCE_MD_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in md_text
    assert re.search(r"hardware_executed\s*=\s*false", md_text)
    assert re.search(r"hardware_verified\s*=\s*false", md_text)
    assert "未验证" in md_text
    assert "/home/" not in md_text

    raw_json = EVIDENCE_JSON_PATH.read_text(encoding="utf-8")
    assert "/home/" not in raw_json
    data = json.loads(raw_json)
    assert data["ticket"] == "v0.1-T23"
    assert data["issue"] == "#24"
    assert data["verification_origin"] == "local_dev_copy_loopback"
    assert data["hardware_executed"] is False
    assert data["hardware_verified"] is False
    assert data["a3_hardware_status"] == "unverified"
    assert data["a5_hardware_status"] == "unverified"
    assert data["software_verification_passed"] is True
    assert data["a3_interface_checks"]["distinct_mcp_client_processes"] is True
    assert data["acceptance_report"]["benchmark"]["thresholds_enforced"] is False
    assert data["acceptance_report"]["benchmark"]["threshold_policy"] == DEFAULT_THRESHOLD_POLICY
    assert len(data["negative_controls"]) == 7


def test_t23_real_upstream_dev_copy_integration() -> None:
    """设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR 时运行真实隔离上游开发副本全流程回环。"""
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_T19_DEV_DIR", "").strip()
    raw_base = os.environ.get("EMBERPROBE_UPSTREAM_T19_BASE_DIR", "").strip()
    if not raw_dev and not raw_base:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR，CI/离线环境跳过开发副本回环验证")
    verifier = _load_t23_verifier()
    dev_dir, base_dir = verifier.resolve_upstream_paths(raw_dev, raw_base or None)
    assert dev_dir is not None
    result = verifier.run_verification(
        dev_dir=dev_dir,
        base_dir=base_dir,
        burst_frames=40,
        interval_ms=5.0,
    )
    assert result["verification_origin"] == "local_dev_copy_loopback"
    assert result["hardware_executed"] is False
    assert result["hardware_verified"] is False
    assert result["software_verification_passed"] is True
    assert result["a3_interface_checks"]["distinct_mcp_client_processes"] is True
