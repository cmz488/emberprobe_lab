"""v0.1 T13 真机原始样本核对、公开归档解析、实测资料包入口与回环回归测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path
from types import ModuleType

import pytest

from emberlab import (
    UPSTREAM_BASELINE_COMMIT,
    ArchiveChannelSeries,
    ArchiveSample,
    Batch,
    Channel,
    ChartLayoutSnapshot,
    DataStream,
    HardwareCaptureProfile,
    RawComparisonConfig,
    RecordedDataset,
    RecordingSource,
    Sample,
    SamplingConditionRecord,
    Session,
    SessionBoundary,
    UpstreamBuildRecord,
    UpstreamRawArchive,
    archive_from_recorded_dataset,
    check_chart_layout_invariance,
    load_verification_bundle,
    parse_upstream_csv_archive,
    parse_upstream_history_query_archive,
    render_raw_verification_markdown,
    verify_a1_continuity,
    verify_a2_raw_points,
    verify_bundle,
    verify_raw_acceptance,
)
from emberlab.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_MD_PATH = REPO_ROOT / "docs" / "evidence" / "t13-raw-sample-verification.md"
EVIDENCE_JSON_PATH = REPO_ROOT / "docs" / "evidence" / "t13-raw-verification-loopback.json"
RUNBOOK_MD_PATH = REPO_ROOT / "docs" / "design" / "raw-sample-verification.md"


def _load_t13_verifier() -> ModuleType:
    """动态加载 scripts/verify_raw_samples_t13.py 以便单元测试与本地回环复用。"""
    script_path = REPO_ROOT / "scripts" / "verify_raw_samples_t13.py"
    spec = importlib.util.spec_from_file_location("verify_raw_samples_t13", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_profile(
    origin: str = "offline_fixture",
    *,
    mcu: str | None = "STM32F407VGT6",
    sensor: str | None = "NTC-10k 加热块温度传感器",
    probe: str | None = "CMSIS-DAP",
    firmware: str | None = "thermal_bench.elf@a1b2c3d4e5f6",
    repo: str = "BakeSheep/EmberProbe-MCU-Flash-Debug",
    baseline_commit: str = UPSTREAM_BASELINE_COMMIT,
    version_label: str = "v0.9.7 beta",
    patch_or_commit: str | None = (
        "upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"
    ),
    diff_from_official: str = "正式版尚未包含 lab.* 独立订阅接口",
    operating_condition: str | None = "常温 24.5 degC 起始阶跃加热",
    configured_interval_ms: float | None = 5.0,
    clock_source: str = "host_monotonic_aligned",
    time_source_role: str = "host_received",
    time_unit: str = "ms",
    host_os: str | None = "Linux 6.12 x86_64",
    vscode_version: str | None = "1.96.2",
    emberlab_version: str | None = "0.1.0",
) -> HardwareCaptureProfile:
    """构造测试用硬件与工况档案（offline_fixture 默认清空真实硬件字段）。"""
    is_real = origin == "real_hardware_paired"
    return HardwareCaptureProfile(
        evidence_origin=origin,  # type: ignore[arg-type]
        mcu=mcu if is_real else None,
        sensor=sensor if is_real else None,
        probe=probe if is_real else None,
        firmware=firmware,
        upstream_build=UpstreamBuildRecord(
            repo=repo,
            baseline_commit=baseline_commit,
            version_label=version_label,
            patch_or_commit=patch_or_commit,
            diff_from_official_release=diff_from_official,
        ),
        sampling_conditions=SamplingConditionRecord(
            operating_condition=operating_condition,
            configured_interval_ms=configured_interval_ms,
            clock_source=clock_source,
            time_source_role=time_source_role,
            time_unit=time_unit,
            host_os=host_os,
            vscode_version=vscode_version,
            emberlab_version=emberlab_version,
        ),
    )


def _make_layout(
    *,
    chart_watch: tuple[str, ...] = ("sensor.temp_c", "ctrl.hidden_pwm"),
    curve_visibility: dict[str, bool] | None = None,
) -> ChartLayoutSnapshot:
    """构造测试用 Live Watch 图表布局快照（按稳定变量名登记）。"""
    return ChartLayoutSnapshot(
        panel_ids=(1,),
        focused_panel_id=1,
        chart_watch_names=chart_watch,
        sidebar_watch_names=(),
        curve_visibility={"ctrl.hidden_pwm": True}
        if curve_visibility is None
        else curve_visibility,
    )


def _make_paired_stream(
    *,
    session_id: str = "sess-test-01",
    clock_source: str = "host_monotonic_aligned",
    time_unit: str = "ms",
    batches: tuple[Batch, ...] | None = None,
    session_boundaries: tuple[SessionBoundary, ...] = (),
) -> DataStream:
    """构造含显示与隐藏通道的测试 DataStream。"""
    session = Session(
        session_id=session_id,
        source_id="test://stream",
        source_kind="bridge_live",
        version="1",
        clock_source=clock_source,
        time_unit=time_unit,
        status="active",
        firmware="bench.elf@123456",
        boundaries=session_boundaries,
    )
    channels = {
        "temp_c": Channel(
            channel_id="temp_c",
            name="温度",
            variable="sensor.temp_c",
            value_type="f32",
            unit="degC",
            observed_since=1735171200000.0,
            expected_interval=5.0,
        ),
        "hidden_pwm": Channel(
            channel_id="hidden_pwm",
            name="隐藏占空比",
            variable="ctrl.hidden_pwm",
            value_type="u32",
            observed_since=1735171200000.0,
            expected_interval=5.0,
        ),
        "fault_flag": Channel(
            channel_id="fault_flag",
            name="故障标志",
            variable="ctrl.fault_flag",
            value_type="bool",
            observed_since=1735171200000.0,
        ),
    }
    default_batches = (
        Batch(
            batch_seq=1,
            session_id=session_id,
            samples=(
                Sample("temp_c", 1735171200005.1254, 24.5),
                Sample("hidden_pwm", 1735171200005.1254, 120),
                Sample("fault_flag", 1735171200005.1254, False),
                Sample("temp_c", 1735171200010.250, 25.0),
                Sample("hidden_pwm", 1735171200010.250, 125),
                Sample("fault_flag", 1735171200010.250, True),
            ),
        ),
        Batch(
            batch_seq=2,
            session_id=session_id,
            samples=(
                Sample("temp_c", 1735171200015.250, 25.5),
                Sample("temp_c", 1735171200015.250, 25.75),
                Sample("hidden_pwm", 1735171200015.250, 130),
                Sample("hidden_pwm", 1735171200015.250, 131),
                Sample("fault_flag", 1735171200015.250, True),
                Sample("fault_flag", 1735171200015.250, False),
            ),
        ),
    )
    ds = RecordedDataset(
        dataset_id="ds-t13-test",
        source_ref="memory://ds-t13-test",
        session=session,
        channels=channels,
        batches=default_batches if batches is None else batches,
    )
    return DataStream(RecordingSource(ds))


def _matching_csv_text() -> str:
    """返回与 _make_paired_stream 精确对应的 6 位微秒精度公开 CSV 文本。"""
    return (
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\r\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\r\n"
        "2024-12-26T00:00:00.010250Z,25.0,125,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.5,130,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.75,131,0\r\n"
    )


def test_parse_upstream_csv_archive_supports_bom_microseconds_blank_lines_and_empty_cells() -> None:
    """确认公开 CSV 解析器处理 BOM、亚毫秒 ISO、纯空白行跳过、同时间戳多行与空单元格。"""
    csv_text = (
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\r\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\r\n"
        "\r\n"
        "   ,   ,   ,   \r\n"
        "2024-12-26T00:00:00.010250Z,25.0,,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.5,130,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.75,131,0\r\n"
        "2024-12-26T00:00:00.020500Z,-,132,0\r\n"
    )
    archive = parse_upstream_csv_archive(csv_text, session_id="sess-test-01")
    assert archive.source_kind == "upstream_export_csv"
    assert archive.independence_kind == "independent_upstream_export"
    assert archive.timestamp_precision == pytest.approx(0.001)
    assert archive.observed_timestamp_precision == pytest.approx(0.001)
    assert archive.total_rows == 5

    temp = archive.resolve_channel(channel_id="temp_c", variable="sensor.temp_c")
    assert temp is not None and temp.sample_count == 5
    assert temp.samples[4].missing is True and temp.samples[4].valid is False

    pwm = archive.resolve_channel(channel_id="hidden_pwm", variable="ctrl.hidden_pwm")
    assert pwm is not None and pwm.sample_count == 4
    assert len(pwm.empty_cell_timestamps) == 1


@pytest.mark.parametrize(
    ("iso_ts", "expected_ms"),
    [
        ("2024-12-26T00:00:00Z", 1000.0),
        ("2024-12-26T00:00:00.5Z", 100.0),
        ("2024-12-26T00:00:00.12Z", 10.0),
        ("2024-12-26T00:00:00.123Z", 1.0),
        ("2024-12-26T00:00:00.1234Z", 0.1),
        ("2024-12-26T00:00:00.12345Z", 0.01),
        ("2024-12-26T00:00:00.123456Z", 0.001),
    ],
)
def test_csv_iso_precision_exact_digits_mixed_and_reject_over_6_digits(
    iso_ts: str,
    expected_ms: float,
) -> None:
    """验证 ISO 精确小数位分辨率计算、拒绝 >6 位静默截断、混合精度取最粗值与显式覆盖告警。"""
    csv_text = f"time,sensor.temp_c [f32]\n{iso_ts},24.5\n"
    arch = parse_upstream_csv_archive(csv_text, session_id="sess-test-01")
    assert arch.observed_timestamp_precision == pytest.approx(expected_ms)
    assert arch.timestamp_precision == pytest.approx(expected_ms)

    # 超过 6 位小数必须报错，禁止静默截断纳秒级时间戳。
    with pytest.raises(ValueError, match="超过微秒 6 位上限"):
        parse_upstream_csv_archive(
            "time,sensor.temp_c [f32]\n2024-12-26T00:00:00.005000900Z,24.5\n"
        )


def test_csv_mixed_precision_takes_coarsest_and_reports_optimistic_declaration() -> None:
    """确认混合精度 CSV 取最粗观测分辨率，过度乐观的显式精度声明被记录且不收窄默认容差。"""
    mixed_csv = (
        "time,sensor.temp_c [f32],ctrl.hidden_pwm [u32]\n"
        "2024-12-26T00:00:00.5Z,24.5,120\n"
        "2024-12-26T00:00:01.123456Z,25.0,125\n"
    )
    arch = parse_upstream_csv_archive(
        mixed_csv,
        session_id="sess-test-01",
        timestamp_precision=0.001,
    )
    assert arch.observed_timestamp_precision == pytest.approx(100.0)
    assert arch.timestamp_precision == pytest.approx(0.001)

    stream = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200500.0, 24.5),
                    Sample("hidden_pwm", 1735171200500.0, 120),
                    Sample("temp_c", 1735171201123.456, 25.0),
                    Sample("hidden_pwm", 1735171201123.456, 125),
                ),
            ),
        )
    )
    a2 = verify_a2_raw_points(
        stream.freeze_window(),
        arch,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        config=RawComparisonConfig(common_channels=("temp_c", "hidden_pwm")),
    )
    assert a2.precision_declaration_consistent is False
    assert a2.effective_time_tol == pytest.approx(100.0)


def test_parse_csv_and_history_query_reject_alias_collision_malformed_and_bad_values() -> None:
    """确认别名碰撞、非空行列数不符与 lab.history.query 字符串样本值均 fail-closed 报错。"""
    # channel_id 与 variable 碰撞两列，必须报错不得静默选裸列名。
    collision_csv = "time,temp_c,sensor.temp_c [f32]\n2024-12-26T00:00:00.005Z,1.0,2.0\n"
    arch_col = parse_upstream_csv_archive(collision_csv)
    with pytest.raises(ValueError, match="匹配到多个归档列"):
        arch_col.resolve_channel(channel_id="temp_c", variable="sensor.temp_c")

    with pytest.raises(ValueError, match="列数"):
        parse_upstream_csv_archive("time,a,b\n2024-12-26T00:00:00.005Z,1.0\n")

    with pytest.raises(ValueError, match="必须为 bool、int、有限 float 或 None"):
        parse_upstream_history_query_archive(
            {
                "ok": True,
                "result": {
                    "clock_source": "host_monotonic_aligned",
                    "time_source_role": "host_received",
                    "time_unit": "ms",
                    "batches": [
                        {
                            "batch_seq": 1,
                            "samples": [
                                {
                                    "channel_id": "motor_speed",
                                    "timestamp": 1000.0,
                                    "value": "not-a-number",
                                    "valid": True,
                                    "missing": False,
                                }
                            ],
                        }
                    ],
                },
            }
        )


def test_truncated_csv_and_history_query_cannot_pass_a2_or_hardware_verified() -> None:
    """阻断项 1：history_truncated=True（CSV 与 history.query）必须使 A2 失败且禁止真机通过。"""
    stream = _make_paired_stream()
    window = stream.freeze_window()
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    real_profile = _make_profile("real_hardware_paired")

    trunc_csv = (
        "time,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\n"
        "2024-12-26T00:00:00.010250Z,25.0,125,1\n"
    )
    arch_csv = parse_upstream_csv_archive(
        trunc_csv,
        session_id="sess-test-01",
        history_truncated=True,
    )
    rep_csv = verify_raw_acceptance(
        window=window,
        archive=arch_csv,
        capture_profile=real_profile,
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
        config=RawComparisonConfig(start_time=1735171200005.0, end_time=1735171200016.0),
    )
    assert rep_csv.a2.passed is False
    assert rep_csv.hardware_verified is False
    assert "insufficient" in rep_csv.a2.quality_flags
    assert "valid" not in rep_csv.a2.quality_flags

    hq_trunc = parse_upstream_history_query_archive(
        {
            "ok": True,
            "result": {
                "session_id": "sess-test-01",
                "clock_source": "host_monotonic_aligned",
                "time_source_role": "host_received",
                "time_unit": "ms",
                "truncated": True,
                "batches": [
                    {
                        "batch_seq": 1,
                        "samples": [
                            {
                                "channel_id": "temp_c",
                                "timestamp": 1735171200005.1254,
                                "value": 24.5,
                            },
                            {
                                "channel_id": "temp_c",
                                "timestamp": 1735171200010.250,
                                "value": 25.0,
                            },
                        ],
                    }
                ],
            },
        }
    )
    rep_hq = verify_raw_acceptance(
        window=window,
        archive=hq_trunc,
        capture_profile=real_profile,
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert rep_hq.a2.passed is False
    assert rep_hq.hardware_verified is False
    assert "insufficient" in rep_hq.a2.quality_flags
    assert "valid" not in rep_hq.a2.quality_flags


def test_session_id_mismatch_or_missing_fails_a2_and_hardware_gate() -> None:
    """阻断项 2：归档 session_id 不一致或缺失必须使 A2 失败且不得 hardware_verified。"""
    window = _make_paired_stream(session_id="sess-1").freeze_window()
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    real_profile = _make_profile("real_hardware_paired")

    for bad_sid in ("sess-OTHER", None):
        arch = parse_upstream_csv_archive(_matching_csv_text(), session_id=bad_sid)
        rep = verify_raw_acceptance(
            window=window,
            archive=arch,
            capture_profile=real_profile,
            channel_visibility=vis,
            layout_before=_make_layout(),
            layout_after=_make_layout(),
        )
        assert rep.a2.session_id_match is False
        assert rep.a2.passed is False
        assert rep.hardware_verified is False
        assert "invalid" in rep.a2.quality_flags
        assert "valid" not in rep.a2.quality_flags


def test_archive_independence_blocks_same_source_and_self_comparison(tmp_path: Path) -> None:
    """阻断项 3：同文件/同内容自比拒收，lab.history.query 与无证明 recorded_json 仅作辅助对照。"""
    rec_payload = {
        "schema_version": 1,
        "dataset_id": "self-rec",
        "session": {
            "session_id": "sess-self-1",
            "source_id": "bridge://local",
            "source_kind": "bridge_live",
            "version": "1",
            "clock_source": "host_monotonic_aligned",
            "time_unit": "ms",
            "status": "active",
            "firmware": "bench.elf@a1b2c3d4e5f6",
            "boundaries": [],
        },
        "channels": [
            {
                "channel_id": "temp_c",
                "name": "温度",
                "variable": "sensor.temp_c",
                "value_type": "f32",
            },
            {
                "channel_id": "hidden_pwm",
                "name": "隐藏PWM",
                "variable": "ctrl.hidden_pwm",
                "value_type": "u32",
            },
        ],
        "batches": [
            {
                "batch_seq": 1,
                "session_id": "sess-self-1",
                "samples": [
                    {
                        "channel_id": "temp_c",
                        "timestamp": 1735171200005.0,
                        "value": 24.5,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "hidden_pwm",
                        "timestamp": 1735171200005.0,
                        "value": 100,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "temp_c",
                        "timestamp": 1735171200010.0,
                        "value": 25.0,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "hidden_pwm",
                        "timestamp": 1735171200010.0,
                        "value": 110,
                        "valid": True,
                        "missing": False,
                    },
                ],
            }
        ],
    }
    rec_a = tmp_path / "lab_recording.json"
    rec_b = tmp_path / "copied_same_content.json"
    raw_json = json.dumps(rec_payload)
    rec_a.write_text(raw_json, encoding="utf-8")
    rec_b.write_text(raw_json, encoding="utf-8")

    # 1. 同路径自比与同内容副本自比均被 self_comparison_rejected 拦截。
    for archive_file in ("lab_recording.json", "copied_same_content.json"):
        bundle_path = tmp_path / f"bundle_{archive_file}.json"
        bundle_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "bundle_id": "self-compare-check",
                    "capture_profile": _make_profile("real_hardware_paired").to_dict(),
                    "lab_source": {
                        "recording_path": "lab_recording.json",
                        "independent_of_chart_ui": True,
                        "time_source_role": "host_received",
                        "channel_visibility": {"temp_c": True, "hidden_pwm": False},
                    },
                    "layout_check": {
                        "before": _make_layout().to_dict(),
                        "after": _make_layout().to_dict(),
                    },
                    "upstream_archive": {
                        "format": "recorded_json",
                        "path": archive_file,
                        "time_source_role": "host_received",
                        "independent_source_proof": "claimed-independent-recorder",
                    },
                }
            ),
            encoding="utf-8",
        )
        rep = verify_bundle(load_verification_bundle(bundle_path))
        assert rep.a2.archive_independence == "self_comparison_rejected"
        assert rep.a2.independent_archive_verified is False
        assert rep.a2.passed is False
        assert rep.hardware_verified is False
        assert "invalid" in rep.a2.quality_flags

    # 2. lab.history.query 即使逐点一致，也只能是 same_source_auxiliary，绝不通过独立 A2/真机。
    hq_payload = {
        "ok": True,
        "result": {
            "session_id": "sess-self-1",
            "clock_source": "host_monotonic_aligned",
            "time_source_role": "host_received",
            "time_unit": "ms",
            "truncated": False,
            "batches": rec_payload["batches"],
        },
    }
    hq_path = tmp_path / "hq.json"
    hq_path.write_text(json.dumps(hq_payload), encoding="utf-8")
    hq_bundle = tmp_path / "bundle_hq.json"
    hq_bundle.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bundle_id": "hq-aux-check",
                "capture_profile": _make_profile("real_hardware_paired").to_dict(),
                "lab_source": {
                    "recording_path": "lab_recording.json",
                    "independent_of_chart_ui": True,
                    "time_source_role": "host_received",
                    "channel_visibility": {"temp_c": True, "hidden_pwm": False},
                },
                "layout_check": {
                    "before": _make_layout().to_dict(),
                    "after": _make_layout().to_dict(),
                },
                "upstream_archive": {
                    "format": "lab_history_query",
                    "path": "hq.json",
                },
            }
        ),
        encoding="utf-8",
    )
    rep_hq = verify_bundle(load_verification_bundle(hq_bundle))
    assert rep_hq.a2.archive_independence == "same_source_auxiliary"
    assert rep_hq.a2.independent_archive_verified is False
    assert rep_hq.a2.point_comparison_passed is True
    assert rep_hq.a2.passed is False
    assert rep_hq.hardware_verified is False
    assert "insufficient" in rep_hq.a2.quality_flags
    assert "valid" not in rep_hq.a2.quality_flags


def test_boundary_pairwise_matching_csv_limitation_and_unmarked_gap_gate() -> None:
    """阻断项 4：断点须逐条比对、CSV 无法独立验证 Lab 断点、未标记大间隔判失败且不含 valid。"""
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    real_profile = _make_profile("real_hardware_paired")

    # 1. Lab 边界 t=10 reason=lab_reason vs 独立归档边界 t=5 reason=arch_reason -> 失败。
    lab_b_stream = _make_paired_stream(
        batches=(
            Batch(batch_seq=1, session_id="sess-test-01", samples=(Sample("temp_c", 5.0, 20.0),)),
            Batch(
                batch_seq=2,
                session_id="sess-test-01",
                discontinuous=True,
                boundary_reason="lab_reason",
                samples=(Sample("temp_c", 10.0, 21.0),),
            ),
        )
    )
    arch_b_ds = RecordedDataset(
        dataset_id="arch-b",
        source_ref="memory://arch-b-independent",
        session=lab_b_stream.session,
        channels=lab_b_stream.channels,
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                discontinuous=True,
                boundary_reason="arch_reason",
                samples=(Sample("temp_c", 5.0, 20.0), Sample("temp_c", 10.0, 21.0)),
            ),
        ),
    )
    a2_mismatch = verify_a2_raw_points(
        lab_b_stream.freeze_window(),
        archive_from_recorded_dataset(
            arch_b_ds,
            time_source_role="host_received",
            independent_source_proof="independent-logic-analyzer",
        ),
        capture_profile=real_profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2_mismatch.passed is False
    assert a2_mismatch.all_boundaries_preserved is False
    assert "discontinuous" in a2_mismatch.quality_flags
    assert "invalid" in a2_mismatch.quality_flags
    assert "valid" not in a2_mismatch.quality_flags

    # 2. Lab 有断点而 CSV 不携带断点元数据 -> 判边界证据不足失败。
    csv_no_b = parse_upstream_csv_archive(
        "time,sensor.temp_c [f32]\n5.0,20.0\n10.0,21.0\n",
        session_id="sess-test-01",
    )
    a2_csv_b = verify_a2_raw_points(
        lab_b_stream.freeze_window(),
        csv_no_b,
        capture_profile=real_profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2_csv_b.passed is False
    assert a2_csv_b.channel_results["temp_c"].boundary_check.archive_lacks_boundary_metadata is True
    assert "discontinuous" in a2_csv_b.quality_flags
    assert "insufficient" in a2_csv_b.quality_flags
    assert "valid" not in a2_csv_b.quality_flags

    # 3. 未标记大间隔（5ms -> 105ms，expected_interval=5ms，无断点）-> 判失败且不含 valid。
    gap_stream = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(Sample("temp_c", 5.0, 20.0), Sample("temp_c", 105.0, 25.0)),
            ),
        )
    )
    gap_csv = parse_upstream_csv_archive(
        "time,sensor.temp_c [f32]\n5.0,20.0\n105.0,25.0\n",
        session_id="sess-test-01",
    )
    a2_unmarked = verify_a2_raw_points(
        gap_stream.freeze_window(),
        gap_csv,
        capture_profile=real_profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2_unmarked.passed is False
    assert a2_unmarked.channel_results["temp_c"].boundary_check.unmarked_gap_intervals == (
        (5.0, 105.0),
    )
    assert "discontinuous" in a2_unmarked.quality_flags
    assert "invalid" in a2_unmarked.quality_flags
    assert "valid" not in a2_unmarked.quality_flags


def test_symmetric_common_interval_catches_one_sided_head_and_tail_drops() -> None:
    """阻断项 5：自动与显式区间均对称切分并拦截单边首/尾丢样，对称内部子区间则正常通过。"""
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    real_profile = _make_profile("real_hardware_paired")

    # Lab 缺首部 t=5（仅有 10, 15, 20），归档有 5, 10, 15, 20。
    lab_no_head = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 10.0, 2.0),
                    Sample("temp_c", 15.0, 3.0),
                    Sample("temp_c", 20.0, 4.0),
                ),
            ),
        )
    ).freeze_window()
    arch_full = parse_upstream_csv_archive(
        "time,sensor.temp_c [f32]\n5.0,1.0\n10.0,2.0\n15.0,3.0\n20.0,4.0\n",
        session_id="sess-test-01",
    )
    for cfg in (
        RawComparisonConfig(common_channels=("temp_c",)),
        RawComparisonConfig(common_channels=("temp_c",), start_time=10.0, end_time=20.0),
    ):
        a2 = verify_a2_raw_points(
            lab_no_head,
            arch_full,
            capture_profile=real_profile,
            channel_visibility=vis,
            config=cfg,
        )
        assert a2.passed is False
        assert a2.any_one_sided_edge_excluded is True
        assert a2.channel_results["temp_c"].archive_excluded_before_count == 1
        assert "missing" in a2.quality_flags
        assert "valid" not in a2.quality_flags

    # Lab 缺尾部 t=20（仅有 5, 10, 15），归档有 5, 10, 15, 20。
    lab_no_tail = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 5.0, 1.0),
                    Sample("temp_c", 10.0, 2.0),
                    Sample("temp_c", 15.0, 3.0),
                ),
            ),
        )
    ).freeze_window()
    for cfg in (
        RawComparisonConfig(common_channels=("temp_c",)),
        RawComparisonConfig(common_channels=("temp_c",), start_time=5.0, end_time=15.0),
    ):
        a2_tail = verify_a2_raw_points(
            lab_no_tail,
            arch_full,
            capture_profile=real_profile,
            channel_visibility=vis,
            config=cfg,
        )
        assert a2_tail.passed is False
        assert a2_tail.channel_results["temp_c"].archive_excluded_after_count == 1
        assert "missing" in a2_tail.quality_flags

    # 双方均包含 [0, 5, 10, 15, 20]，显式冻结对称内部子区间 [5, 15] -> 两侧各排除 1/1 -> 通过。
    both_full_lab = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 0.0, 0.0),
                    Sample("temp_c", 5.0, 1.0),
                    Sample("temp_c", 10.0, 2.0),
                    Sample("temp_c", 15.0, 3.0),
                    Sample("temp_c", 20.0, 4.0),
                ),
            ),
        )
    ).freeze_window()
    both_full_arch = parse_upstream_csv_archive(
        "time,sensor.temp_c [f32]\n0.0,0.0\n5.0,1.0\n10.0,2.0\n15.0,3.0\n20.0,4.0\n",
        session_id="sess-test-01",
    )
    a2_sym = verify_a2_raw_points(
        both_full_lab,
        both_full_arch,
        capture_profile=real_profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",), start_time=5.0, end_time=15.0),
    )
    assert a2_sym.passed is True
    assert a2_sym.any_one_sided_edge_excluded is False
    assert a2_sym.quality_flags == ("valid",)


def test_extra_sample_quality_flags_never_valid_or_empty() -> None:
    """阻断项 7：额外重复样本导致失败时，通道与 A2 质量标记均含 invalid、绝不含 valid 且不为空。"""
    lab_extra = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.1254, 24.5),
                    Sample("temp_c", 1735171200005.1254, 24.5),
                    Sample("temp_c", 1735171200010.250, 25.0),
                    Sample("temp_c", 1735171200015.250, 25.5),
                    Sample("temp_c", 1735171200015.250, 25.75),
                ),
            ),
        )
    ).freeze_window()
    arch = parse_upstream_csv_archive(_matching_csv_text(), session_id="sess-test-01")
    a2 = verify_a2_raw_points(
        lab_extra,
        arch,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2.passed is False
    assert a2.total_unexplained_extras == 1
    assert a2.channel_results["temp_c"].quality_flags == ("invalid",)
    assert a2.quality_flags == ("invalid",)


def test_a1_visibility_cross_checks_layout_and_catches_swaps_and_alias_collisions() -> None:
    """阻断项 9：A1 交叉校验 channel_visibility 与布局快照，拦截显示/隐藏互换与别名碰撞。"""
    window = _make_paired_stream().freeze_window()
    layout = _make_layout()

    # 互换显示与隐藏声明 -> 必须与布局不一致而失败。
    a1_swapped = verify_a1_continuity(
        window,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": False, "hidden_pwm": True, "fault_flag": False},
        layout_before=layout,
        layout_after=layout,
    )
    assert a1_swapped.visibility_matches_layout is False
    assert a1_swapped.passed is False

    # 布局中同时出现 channel_id 与 variable 发生别名碰撞 -> fail-closed 失败。
    collide_layout = _make_layout(chart_watch=("temp_c", "sensor.temp_c", "ctrl.hidden_pwm"))
    a1_collide = verify_a1_continuity(
        window,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        layout_before=collide_layout,
        layout_after=collide_layout,
    )
    assert a1_collide.visibility_matches_layout is False
    assert a1_collide.passed is False

    diff = check_chart_layout_invariance(layout, collide_layout)
    assert diff.unchanged is False


@pytest.mark.parametrize(
    "omitted_kwarg",
    [
        {"mcu": None},
        {"sensor": None},
        {"probe": None},
        {"firmware": None},
        {"repo": ""},
        {"baseline_commit": ""},
        {"version_label": ""},
        {"patch_or_commit": None},
        {"diff_from_official": ""},
        {"operating_condition": None},
        {"configured_interval_ms": None},
        {"host_os": None},
        {"vscode_version": None},
        {"emberlab_version": None},
    ],
)
def test_real_hardware_metadata_gate_requires_all_14_fields(
    omitted_kwarg: dict[str, object],
) -> None:
    """阻断项 8：逐项省略 14 个真机必填字段之一，均须阻止 hardware_verified。"""
    window = _make_paired_stream().freeze_window()
    arch = parse_upstream_csv_archive(_matching_csv_text(), session_id="sess-test-01")
    profile = _make_profile("real_hardware_paired", **omitted_kwarg)  # type: ignore[arg-type]
    rep = verify_raw_acceptance(
        window=window,
        archive=arch,
        capture_profile=profile,
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )
    assert rep.hardware_verified is False
    assert rep.a1.hardware_status == "failed"
    assert len(rep.a1.missing_metadata_fields) >= 1


def test_complete_real_hardware_paired_independent_csv_passes_and_offline_stays_unverified() -> (
    None
):
    """确认仅独立 CSV + 一致会话 + 全部 14 项真实档案通过真机门禁；离线夹具永不标真机通过。"""
    window = _make_paired_stream().freeze_window()
    arch = parse_upstream_csv_archive(_matching_csv_text(), session_id="sess-test-01")
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}

    rep_real = verify_raw_acceptance(
        window=window,
        archive=arch,
        capture_profile=_make_profile("real_hardware_paired"),
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )
    assert rep_real.hardware_executed is True
    assert rep_real.hardware_verified is True
    assert rep_real.a1.hardware_status == "passed"
    assert rep_real.a2.hardware_status == "passed"
    assert rep_real.a2.quality_flags == ("valid",)
    assert rep_real.overall_status == "hardware_verified"
    expected_dt = abs(1735171200005.1254 - 1735171200005.125)
    assert rep_real.a2.channel_results["temp_c"].max_abs_time_diff == pytest.approx(
        expected_dt, abs=1e-9
    )
    md = render_raw_verification_markdown(rep_real)
    assert "STM32F407VGT6" in md and "hardware_verified = true" in md

    rep_off = verify_raw_acceptance(
        window=window,
        archive=arch,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )
    assert rep_off.software_verification_passed is True
    assert rep_off.hardware_executed is False
    assert rep_off.hardware_verified is False
    assert rep_off.a1.hardware_status == "unverified"
    assert rep_off.a2.hardware_status == "unverified"
    assert rep_off.overall_status == "software_verified_hardware_unverified"


def test_bundle_loader_strict_booleans_and_cli_verify_raw(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证资料包严格拒绝字符串布尔值（如 'false'）及 CLI 导出与 --require-hardware 门禁。"""
    rec_payload = {
        "schema_version": 1,
        "dataset_id": "cli-bundle-rec",
        "session": {
            "session_id": "sess-cli-01",
            "source_id": "bridge://local",
            "source_kind": "bridge_live",
            "version": "1",
            "clock_source": "host_monotonic_aligned",
            "time_unit": "ms",
            "status": "active",
            "firmware": "demo.elf@112233",
            "boundaries": [],
        },
        "channels": [
            {
                "channel_id": "temp_c",
                "name": "温度",
                "variable": "sensor.temp_c",
                "value_type": "f32",
                "unit": "degC",
            },
            {
                "channel_id": "hidden_pwm",
                "name": "隐藏PWM",
                "variable": "ctrl.hidden_pwm",
                "value_type": "u32",
            },
        ],
        "batches": [
            {
                "batch_seq": 1,
                "session_id": "sess-cli-01",
                "samples": [
                    {
                        "channel_id": "temp_c",
                        "timestamp": 1735171200005.125,
                        "value": 24.5,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "hidden_pwm",
                        "timestamp": 1735171200005.125,
                        "value": 100,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "temp_c",
                        "timestamp": 1735171200010.250,
                        "value": 25.0,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "hidden_pwm",
                        "timestamp": 1735171200010.250,
                        "value": 110,
                        "valid": True,
                        "missing": False,
                    },
                ],
            }
        ],
    }
    (tmp_path / "lab_recording.json").write_text(json.dumps(rec_payload), encoding="utf-8")
    (tmp_path / "upstream_archive.csv").write_text(
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32]\r\n"
        "2024-12-26T00:00:00.005125Z,24.5,100\r\n"
        "2024-12-26T00:00:00.010250Z,25.0,110\r\n",
        encoding="utf-8",
    )

    valid_bundle = {
        "schema_version": 1,
        "bundle_id": "bundle-cli-test",
        "capture_profile": _make_profile("offline_fixture").to_dict(),
        "lab_source": {
            "recording_path": "lab_recording.json",
            "independent_of_chart_ui": True,
            "time_source_role": "host_received",
            "channel_visibility": {"temp_c": True, "hidden_pwm": False},
        },
        "layout_check": {
            "before": _make_layout().to_dict(),
            "after": _make_layout().to_dict(),
        },
        "upstream_archive": {
            "format": "emberprobe_csv",
            "path": "upstream_archive.csv",
            "session_id": "sess-cli-01",
            "clock_source": "host_monotonic_aligned",
            "time_source_role": "host_received",
            "time_unit": "ms",
            "timestamp_precision": 0.001,
            "history_truncated": False,
        },
    }
    bundle_path = tmp_path / "verification_bundle.json"
    bundle_path.write_text(json.dumps(valid_bundle), encoding="utf-8")

    # 字符串 "false" 必须被严格布尔校验拒绝，不得静默强转为 True。
    bad_bundle = json.loads(json.dumps(valid_bundle))
    bad_bundle["lab_source"]["independent_of_chart_ui"] = "false"
    bad_path = tmp_path / "bad_bool_bundle.json"
    bad_path.write_text(json.dumps(bad_bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="必须为严格布尔值"):
        load_verification_bundle(bad_path)

    out_json = tmp_path / "report.json"
    out_md = tmp_path / "report.md"
    code_sw = cli_main(
        [
            "verify-raw",
            str(bundle_path),
            "--json",
            "--output",
            str(out_json),
            "--markdown",
            str(out_md),
        ]
    )
    assert code_sw == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["software_verification_passed"] is True
    assert captured["hardware_verified"] is False
    assert out_json.is_file() and out_md.is_file()

    assert cli_main(["verify-raw", str(bundle_path), "--require-hardware"]) == 1
    capsys.readouterr()


def test_explicit_non_independent_csv_archive_cannot_bypass_gate() -> None:
    """复审阻断 1：CSV 归档显式标为 auxiliary/self_rejected 时必须拒收，未知标记报错。"""
    window = _make_paired_stream().freeze_window()
    base_arch = parse_upstream_csv_archive(_matching_csv_text(), session_id="sess-test-01")
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    real_profile = _make_profile("real_hardware_paired")

    with pytest.raises(ValueError, match="不支持的归档独立性标记"):
        UpstreamRawArchive(
            source_kind="upstream_export_csv",
            source_ref="mem://bad-tag",
            clock_source=base_arch.clock_source,
            time_source_role=base_arch.time_source_role,
            time_unit=base_arch.time_unit,
            timestamp_precision=base_arch.timestamp_precision,
            observed_timestamp_precision=base_arch.observed_timestamp_precision,
            channels=base_arch.channels,
            session_id="sess-test-01",
            independence_kind="forged_kind",  # type: ignore[arg-type]
        )

    for forced_kind, expected_flag in (
        ("same_source_auxiliary", "insufficient"),
        ("self_comparison_rejected", "invalid"),
    ):
        forged_arch = UpstreamRawArchive(
            source_kind="upstream_export_csv",
            source_ref=f"mem://forged-{forced_kind}",
            clock_source=base_arch.clock_source,
            time_source_role=base_arch.time_source_role,
            time_unit=base_arch.time_unit,
            timestamp_precision=base_arch.timestamp_precision,
            observed_timestamp_precision=base_arch.observed_timestamp_precision,
            channels=base_arch.channels,
            session_id="sess-test-01",
            independence_kind=forced_kind,  # type: ignore[arg-type]
        )
        rep = verify_raw_acceptance(
            window=window,
            archive=forged_arch,
            capture_profile=real_profile,
            channel_visibility=vis,
            layout_before=_make_layout(),
            layout_after=_make_layout(),
        )
        assert rep.a2.archive_independence == forced_kind
        assert rep.a2.independent_archive_verified is False
        assert rep.a2.passed is False
        assert rep.hardware_verified is False
        assert expected_flag in rep.a2.quality_flags
        assert "valid" not in rep.a2.quality_flags


def test_missing_or_directory_lab_recording_raises_value_error_and_cli_exits_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """复审阻断 2：缺失或为目录的 recording_path 转为 ValueError，CLI 返回非零且无 traceback。"""
    (tmp_path / "upstream_archive.csv").write_text(
        "time,sensor.temp_c [f32]\n2024-12-26T00:00:00.005125Z,24.5\n",
        encoding="utf-8",
    )
    dir_target = tmp_path / "is_a_dir"
    dir_target.mkdir()

    for bad_rel in ("missing_lab.json", "is_a_dir"):
        bundle_path = tmp_path / f"bundle_{bad_rel}.json"
        bundle_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "bundle_id": "missing-rec-test",
                    "capture_profile": _make_profile("offline_fixture").to_dict(),
                    "lab_source": {
                        "recording_path": bad_rel,
                        "independent_of_chart_ui": True,
                        "time_source_role": "host_received",
                        "channel_visibility": {"temp_c": True, "hidden_pwm": False},
                    },
                    "layout_check": {
                        "before": _make_layout().to_dict(),
                        "after": _make_layout().to_dict(),
                    },
                    "upstream_archive": {
                        "format": "emberprobe_csv",
                        "path": "upstream_archive.csv",
                        "session_id": "sess-1",
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="无法读取 Lab 录制文件"):
            load_verification_bundle(bundle_path)

        exit_code = cli_main(["verify-raw", str(bundle_path)])
        assert exit_code == 1
        err_text = capsys.readouterr().err
        assert "无法读取 Lab 录制文件" in err_text
        assert "Traceback" not in err_text


def test_offline_u64_exact_int_precision_and_off_by_one_value_mismatch() -> None:
    """复审阻断 3.1：超出 float64 精确整数范围的 u64 精确匹配通过，差 1 必报 value_mismatch。"""
    big_max = 18446744073709551615
    big_2p53_p1 = 9007199254740993
    session = Session(
        session_id="sess-u64",
        source_id="test://u64",
        source_kind="bridge_live",
        version="1",
        clock_source="host_monotonic_aligned",
        time_unit="ms",
        status="active",
        firmware="bench.elf@123456",
    )
    channels = {
        "ticks": Channel("ticks", "64位计数", "sys.ticks", "uint64"),
        "hidden_cnt": Channel("hidden_cnt", "隐藏计数", "sys.hidden_cnt", "uint64"),
    }
    stream = DataStream(
        RecordingSource(
            RecordedDataset(
                dataset_id="ds-u64",
                source_ref="memory://ds-u64",
                session=session,
                channels=channels,
                batches=(
                    Batch(
                        batch_seq=1,
                        session_id="sess-u64",
                        samples=(
                            Sample("ticks", 1735171200005.125, big_2p53_p1),
                            Sample("hidden_cnt", 1735171200005.125, big_max),
                            Sample("ticks", 1735171200010.250, big_max),
                            Sample("hidden_cnt", 1735171200010.250, big_2p53_p1),
                        ),
                    ),
                ),
            )
        )
    )
    window = stream.freeze_window()
    csv_exact = (
        "time,sys.ticks [uint64],sys.hidden_cnt [uint64]\n"
        f"2024-12-26T00:00:00.005125Z,{big_2p53_p1},{big_max}\n"
        f"2024-12-26T00:00:00.010250Z,{big_max},{big_2p53_p1}\n"
    )
    arch_exact = parse_upstream_csv_archive(csv_exact, session_id="sess-u64")
    assert arch_exact.channels["sys.ticks [uint64]"].samples[0].value == big_2p53_p1
    assert arch_exact.channels["sys.ticks [uint64]"].samples[1].value == big_max

    a2_ok = verify_a2_raw_points(
        window,
        arch_exact,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"ticks": True, "hidden_cnt": False},
    )
    assert a2_ok.passed is True
    assert a2_ok.quality_flags == ("valid",)

    # 仅差 1（float64 会舍入相等）必须被精确整数比对抓出 value_mismatch。
    csv_off1 = (
        "time,sys.ticks [uint64],sys.hidden_cnt [uint64]\n"
        f"2024-12-26T00:00:00.005125Z,{big_2p53_p1 - 1},{big_max}\n"
        f"2024-12-26T00:00:00.010250Z,{big_max - 1},{big_2p53_p1}\n"
    )
    a2_bad = verify_a2_raw_points(
        window,
        parse_upstream_csv_archive(csv_off1, session_id="sess-u64"),
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"ticks": True, "hidden_cnt": False},
    )
    assert a2_bad.passed is False
    assert a2_bad.total_value_mismatches == 2
    assert "invalid" in a2_bad.quality_flags
    assert "valid" not in a2_bad.quality_flags


def test_offline_same_ts_collapse_value_mismatch_clock_and_missing_zero_fabrication() -> None:
    """复审阻断 3.2/3.3：离线回归覆盖同时间戳折叠、数值偏差、时钟源失配与缺失伪造 0.0。"""
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    profile = _make_profile("offline_fixture")
    arch = parse_upstream_csv_archive(_matching_csv_text(), session_id="sess-test-01")
    cfg = RawComparisonConfig(common_channels=("temp_c", "hidden_pwm"))

    # 1. 同时间戳折叠（Lab 仅 1 点 vs 归档 2 点）-> 失败、same_ts=False、含 missing+invalid。
    collapsed = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.125, 24.5),
                    Sample("hidden_pwm", 1735171200005.125, 120),
                    Sample("temp_c", 1735171200010.250, 25.0),
                    Sample("hidden_pwm", 1735171200010.250, 125),
                    Sample("temp_c", 1735171200015.250, 25.5),
                    Sample("hidden_pwm", 1735171200015.250, 130),
                ),
            ),
        )
    )
    a2_col = verify_a2_raw_points(
        collapsed.freeze_window(),
        arch,
        capture_profile=profile,
        channel_visibility=vis,
        config=cfg,
    )
    assert a2_col.passed is False
    assert a2_col.all_same_timestamp_preserved is False
    assert a2_col.total_unexplained_drops == 2
    assert "missing" in a2_col.quality_flags
    assert "invalid" in a2_col.quality_flags
    assert "valid" not in a2_col.quality_flags

    # 2. 数值偏差 + 时钟来源不一致 -> 分别失败且不含 valid。
    perturbed = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.125, 99.5),
                    Sample("hidden_pwm", 1735171200005.125, 120),
                    Sample("temp_c", 1735171200010.250, 25.0),
                    Sample("hidden_pwm", 1735171200010.250, 125),
                    Sample("temp_c", 1735171200015.250, 25.5),
                    Sample("hidden_pwm", 1735171200015.250, 130),
                    Sample("temp_c", 1735171200015.250, 25.75),
                    Sample("hidden_pwm", 1735171200015.250, 131),
                ),
            ),
        )
    )
    a2_val = verify_a2_raw_points(
        perturbed.freeze_window(),
        arch,
        capture_profile=profile,
        channel_visibility=vis,
        config=cfg,
    )
    assert a2_val.passed is False
    assert a2_val.total_value_mismatches == 1
    assert "invalid" in a2_val.quality_flags
    assert "valid" not in a2_val.quality_flags

    dev_clock = _make_paired_stream(clock_source="device_monotonic", time_unit="ms")
    a2_clk = verify_a2_raw_points(
        dev_clock.freeze_window(),
        arch,
        capture_profile=profile,
        channel_visibility=vis,
        config=cfg,
    )
    assert a2_clk.passed is False
    assert a2_clk.time_source_match is False
    assert "invalid" in a2_clk.quality_flags

    # 3. 归档标记缺失 '-' 而 Lab 伪造 0.0 -> 判 validity_mismatch 失败。
    missing_csv = (
        "time,sensor.temp_c [f32]\n"
        "2024-12-26T00:00:00.005125Z,24.5\n"
        "2024-12-26T00:00:00.010250Z,-\n"
    )
    fab_stream = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.125, 24.5),
                    Sample("temp_c", 1735171200010.250, 0.0),
                ),
            ),
        )
    )
    a2_fab = verify_a2_raw_points(
        fab_stream.freeze_window(),
        parse_upstream_csv_archive(missing_csv, session_id="sess-test-01"),
        capture_profile=profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2_fab.passed is False
    assert a2_fab.total_validity_mismatches == 1
    assert "invalid" in a2_fab.quality_flags
    assert "valid" not in a2_fab.quality_flags


def test_offline_high_rate_2khz_lookahead_and_bracketed_discontinuity_drop() -> None:
    """复审阻断 3.4：2 kHz 高频宽 time_tol=1.0 不误合并且检出 0.5ms 丢样；断点框定记已解释。"""
    session = Session(
        session_id="s-2khz",
        source_id="test://2khz",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="ms",
        status="closed",
    )
    channels = {"sig": Channel("sig", "信号", "sig", "f32", expected_interval=0.5)}
    arch_samples = (
        ArchiveSample(0.0, 1.0, row_index=1),
        ArchiveSample(0.5, 2.0, row_index=2),
        ArchiveSample(1.0, 3.0, row_index=3),
        ArchiveSample(1.5, 4.0, row_index=4),
    )
    arch = UpstreamRawArchive(
        source_kind="upstream_export_csv",
        source_ref="mem://2khz-independent.csv",
        clock_source="device_monotonic",
        time_source_role="device_sampling",
        time_unit="ms",
        timestamp_precision=0.001,
        observed_timestamp_precision=0.001,
        channels={"sig": ArchiveChannelSeries("sig", "sig", "f32", arch_samples)},
        session_id="s-2khz",
        independence_kind="independent_upstream_export",
        supports_boundaries=True,
        boundaries=(
            SessionBoundary(kind="discontinuous", timestamp=1.0, reason="backlog_dropped"),
        ),
    )
    profile = _make_profile(
        "offline_fixture",
        clock_source="device_monotonic",
        time_source_role="device_sampling",
        time_unit="ms",
    )

    # 无断点时丢 0.5 ms：宽 time_tol=1.0 不误合并，精确报 1 条 unexplained_drop。
    lab_unmarked = DataStream(
        RecordingSource(
            RecordedDataset(
                dataset_id="lab-2khz",
                source_ref="memory://lab-2khz",
                session=session,
                channels=channels,
                batches=(
                    Batch(
                        batch_seq=1,
                        session_id="s-2khz",
                        samples=(
                            Sample("sig", 0.0, 1.0),
                            Sample("sig", 1.0, 3.0),
                            Sample("sig", 1.5, 4.0),
                        ),
                    ),
                ),
            )
        )
    )
    a2_unmarked = verify_a2_raw_points(
        lab_unmarked.freeze_window(),
        arch,
        capture_profile=profile,
        channel_visibility={"sig": True},
        config=RawComparisonConfig(common_channels=("sig",), time_tol=1.0),
    )
    res_u = a2_unmarked.channel_results["sig"]
    assert res_u.passed is False
    assert res_u.same_timestamp_groups_lab == 0
    assert res_u.same_timestamp_groups_archive == 0
    assert res_u.unexplained_drop_count == 1
    assert res_u.discrepancies[0].timestamp == pytest.approx(0.5)
    assert "missing" in a2_unmarked.quality_flags
    assert "valid" not in a2_unmarked.quality_flags

    # Lab 在 t=1.0 显式标记匹配断点，[0.0, 1.0] 内 0.5 ms 丢样归为 explained_drops=1。
    lab_bracketed = DataStream(
        RecordingSource(
            RecordedDataset(
                dataset_id="lab-2khz-gap",
                source_ref="memory://lab-2khz-gap",
                session=session,
                channels=channels,
                batches=(
                    Batch(batch_seq=1, session_id="s-2khz", samples=(Sample("sig", 0.0, 1.0),)),
                    Batch(
                        batch_seq=2,
                        session_id="s-2khz",
                        discontinuous=True,
                        boundary_reason="backlog_dropped",
                        samples=(Sample("sig", 1.0, 3.0), Sample("sig", 1.5, 4.0)),
                    ),
                ),
            )
        )
    )
    a2_gap = verify_a2_raw_points(
        lab_bracketed.freeze_window(),
        arch,
        capture_profile=profile,
        channel_visibility={"sig": True},
        config=RawComparisonConfig(common_channels=("sig",), time_tol=0.01),
    )
    assert a2_gap.total_unexplained_drops == 0
    assert a2_gap.total_explained_drops == 1
    assert a2_gap.all_boundaries_preserved is True
    assert "discontinuous" in a2_gap.quality_flags
    assert "missing" in a2_gap.quality_flags
    assert "valid" not in a2_gap.quality_flags


def test_t13_verifier_rejects_invalid_paths_and_has_no_hardcoded_tmp_dirs(tmp_path: Path) -> None:
    """确认 T13 回环脚本拒绝无效显式路径，且仓库任何源码/脚本/测试/文档不硬编码本机临时副本目录。"""
    verifier = _load_t13_verifier()
    with pytest.raises(ValueError, match="EMBERPROBE_UPSTREAM_DEV_DIR"):
        verifier.resolve_upstream_paths("", "")
    with pytest.raises(ValueError, match="无效的上游开发副本目录"):
        verifier.resolve_upstream_paths(tmp_path / "missing-dir", "")

    fake_base = tmp_path / "fake-base"
    fake_base.mkdir()
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.verify_baseline_identity(fake_base)

    forbidden_fragments = ("t11-final.", "ep-upstream.")
    check_files = [
        REPO_ROOT / "src" / "emberlab" / "raw_archive.py",
        REPO_ROOT / "src" / "emberlab" / "raw_verification.py",
        REPO_ROOT / "scripts" / "upstream_t13_harness.cjs",
        REPO_ROOT / "scripts" / "verify_raw_samples_t13.py",
        RUNBOOK_MD_PATH,
        EVIDENCE_MD_PATH,
        EVIDENCE_JSON_PATH,
    ]
    for path in check_files:
        text = path.read_text(encoding="utf-8")
        for frag in forbidden_fragments:
            assert frag not in text, f"{path} 不得硬编码临时副本路径片段 {frag!r}"


def test_t13_evidence_and_runbook_are_complete_and_honest() -> None:
    """确认 T13 操作说明与回环证据齐全、区分独立归档与同源辅助，且标明未真机验收。"""
    assert RUNBOOK_MD_PATH.is_file()
    assert EVIDENCE_MD_PATH.is_file()
    assert EVIDENCE_JSON_PATH.is_file()

    md_text = EVIDENCE_MD_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in md_text
    assert re.search(r"hardware_executed\s*=\s*false", md_text)
    assert re.search(r"hardware_verified\s*=\s*false", md_text)
    assert "same_source_auxiliary" in md_text

    data = json.loads(EVIDENCE_JSON_PATH.read_text(encoding="utf-8"))
    assert data["ticket"] == "v0.1-T13"
    assert data["issue"] == "#14"
    assert data["verification_origin"] == "local_dev_copy_loopback"
    assert data["hardware_executed"] is False
    assert data["hardware_verified"] is False
    assert data["a1_hardware_status"] == "unverified"
    assert data["a2_hardware_status"] == "unverified"
    assert data["software_verification_passed"] is True
    assert data["private_archive_layout_used"] is False
    assert data["independent_chart_csv_verification"]["a2"]["independent_archive_verified"] is True
    assert (
        data["same_source_history_query_auxiliary_check"]["a2"]["archive_independence"]
        == "same_source_auxiliary"
    )
    assert data["same_source_history_query_auxiliary_check"]["a2"]["passed"] is False
    assert len(data["negative_controls"]) == 9
    assert all(item["rejected_as_expected"] is True for item in data["negative_controls"])


def test_t13_real_dev_copy_loopback_integration() -> None:
    """显式设置 EMBERPROBE_UPSTREAM_DEV_DIR 时运行真实开发副本 T13 回环；CI 未设置时跳过。"""
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", "").strip()
    raw_base = os.environ.get("EMBERPROBE_UPSTREAM_BASE_DIR", "").strip()
    if not raw_dev and not raw_base:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_DEV_DIR，CI/离线环境跳过本地开发副本回环验证")
    if not raw_dev and raw_base:
        pytest.fail("已设置 EMBERPROBE_UPSTREAM_BASE_DIR 但未设置 EMBERPROBE_UPSTREAM_DEV_DIR")

    verifier = _load_t13_verifier()
    dev_dir, base_dir = verifier.resolve_upstream_paths(raw_dev, raw_base or None)
    payload, _markdown = verifier.run_t13_loopback_verification(dev_dir, base_dir)
    assert payload["software_verification_passed"] is True
    assert payload["hardware_executed"] is False
    assert payload["hardware_verified"] is False
    assert (
        payload["independent_chart_csv_verification"]["a2"]["independent_archive_verified"]
        is True
    )
    assert payload["same_source_history_query_auxiliary_check"]["a2"]["passed"] is False
    assert all(item["rejected_as_expected"] is True for item in payload["negative_controls"])
    if base_dir is not None:
        assert payload["baseline_identity"]["verified"] is True
        assert payload["baseline_identity"]["baseline_lacks_lab_routes"] is True
