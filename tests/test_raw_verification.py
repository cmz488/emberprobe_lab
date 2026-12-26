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
    mcu: str | None = None,
    sensor: str | None = None,
    firmware: str | None = "demo.elf@abc123",
    operating_condition: str | None = "常温稳态与阶跃测试",
    clock_source: str = "host_monotonic_aligned",
    time_source_role: str = "host_received",
    time_unit: str = "ms",
) -> HardwareCaptureProfile:
    """构造测试用硬件与工况档案。"""
    return HardwareCaptureProfile(
        evidence_origin=origin,  # type: ignore[arg-type]
        mcu=mcu,
        sensor=sensor,
        probe="CMSIS-DAP" if origin == "real_hardware_paired" else None,
        firmware=firmware,
        upstream_build=UpstreamBuildRecord(
            repo="BakeSheep/EmberProbe-MCU-Flash-Debug",
            baseline_commit=UPSTREAM_BASELINE_COMMIT,
            version_label="v0.9.7 beta",
            patch_or_commit="upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch",
            diff_from_official_release="正式版尚未包含 lab.* 独立订阅接口",
        ),
        sampling_conditions=SamplingConditionRecord(
            operating_condition=operating_condition,
            configured_interval_ms=5.0,
            clock_source=clock_source,
            time_source_role=time_source_role,
            time_unit=time_unit,
        ),
    )


def _make_layout(
    *,
    chart_watch: tuple[str, ...] = ("temp_c", "hidden_pwm"),
    curve_visibility: dict[str, bool] | None = None,
) -> ChartLayoutSnapshot:
    """构造测试用 Live Watch 图表布局快照。"""
    return ChartLayoutSnapshot(
        panel_ids=(1,),
        focused_panel_id=1,
        chart_watch_names=chart_watch,
        sidebar_watch_names=(),
        curve_visibility={"hidden_pwm": True} if curve_visibility is None else curve_visibility,
    )


def _make_paired_stream(
    *,
    clock_source: str = "host_monotonic_aligned",
    time_unit: str = "ms",
    batches: tuple[Batch, ...] | None = None,
    session_boundaries: tuple[SessionBoundary, ...] = (),
) -> DataStream:
    """构造含显示与隐藏通道的测试 DataStream。"""
    session = Session(
        session_id="sess-test-01",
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
            session_id="sess-test-01",
            samples=(
                Sample("temp_c", 1735171200005.1254, 24.5),
                Sample("hidden_pwm", 1735171200005.1254, 120),
                Sample("fault_flag", 1735171200005.1254, False),
                Sample("temp_c", 1735171200010.0, 25.0),
                Sample("hidden_pwm", 1735171200010.0, 125),
                Sample("fault_flag", 1735171200010.0, True),
            ),
        ),
        Batch(
            batch_seq=2,
            session_id="sess-test-01",
            samples=(
                # 同时间戳双样本，验证不得被按时间折叠。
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


def test_parse_upstream_csv_archive_supports_bom_microseconds_same_ts_and_empty_cells() -> None:
    """确认公开 CSV 解析器处理 UTF-8 BOM、亚毫秒 ISO、同时间戳多行、空单元格与缺失标记。"""
    csv_text = (
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\r\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\r\n"
        "2024-12-26T00:00:00.010Z,25.0,,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.5,130,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.75,131,0\r\n"
        "2024-12-26T00:00:00.020Z,-,132,0\r\n"
    )
    archive = parse_upstream_csv_archive(csv_text)
    assert archive.source_kind == "upstream_export_csv"
    assert archive.timestamp_precision == pytest.approx(0.001)
    assert archive.observed_timestamp_precision == pytest.approx(0.001)
    assert archive.total_rows == 5

    temp = archive.resolve_channel(channel_id="temp_c", variable="sensor.temp_c")
    assert temp is not None
    assert temp.sample_count == 5
    assert temp.samples[0].timestamp == pytest.approx(1735171200005.125)
    assert temp.samples[2].timestamp == temp.samples[3].timestamp == pytest.approx(1735171200015.25)
    assert temp.samples[4].missing is True and temp.samples[4].valid is False

    pwm = archive.resolve_channel(channel_id="hidden_pwm", variable="ctrl.hidden_pwm")
    assert pwm is not None
    # 第 2 行为空单元格，不得伪造为 0，仅记入 empty_cell_timestamps。
    assert pwm.sample_count == 4
    assert len(pwm.empty_cell_timestamps) == 1
    assert pwm.empty_cell_timestamps[0] == pytest.approx(1735171200010.0)


def test_parse_upstream_csv_archive_rejects_ambiguous_or_malformed_input() -> None:
    """确认 CSV 归档遇到多列歧义、缺 time 首列或非法时间时 fail-closed 报错。"""
    ambiguous_csv = "time,sensor.x [f32],sensor.x [u32]\n2024-12-26T00:00:00.005Z,1.0,1\n"
    archive = parse_upstream_csv_archive(ambiguous_csv)
    with pytest.raises(ValueError, match="匹配到多个归档列"):
        archive.resolve_channel(channel_id="x", variable="sensor.x")

    with pytest.raises(ValueError, match="首列必须为 time"):
        parse_upstream_csv_archive("ts,a\n1.0,2.0\n")

    with pytest.raises(ValueError, match="ISO 时间戳非法"):
        parse_upstream_csv_archive("time,a\n2024-12-26T00:00:00.005,2.0\n")


def test_verify_raw_acceptance_passes_csv_sub_us_rounding_same_ts_and_bool_encoding() -> None:
    """验证亚微秒舍入容差、同时间戳重复样本、CSV 布尔 0/1 与精确整数的完整通过路径。"""
    stream = _make_paired_stream()
    window = stream.freeze_window()
    csv_text = (
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\r\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\r\n"
        "2024-12-26T00:00:00.010Z,25.0,125,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.5,130,1\r\n"
        "2024-12-26T00:00:00.015250Z,25.75,131,0\r\n"
    )
    archive = parse_upstream_csv_archive(csv_text)
    report = verify_raw_acceptance(
        window=window,
        archive=archive,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )

    assert report.software_verification_passed is True
    assert report.a1.passed is True
    assert report.a2.passed is True
    assert report.a2.total_unexplained_drops == 0
    assert report.a2.all_same_timestamp_preserved is True
    assert report.a2.all_time_precision_passed is True
    expected_dt = abs(1735171200005.1254 - 1735171200005.125)
    assert report.a2.channel_results["temp_c"].max_abs_time_diff == pytest.approx(
        expected_dt, abs=1e-9
    )
    assert report.a2.channel_results["temp_c"].same_timestamp_samples_lab == 2
    assert report.a2.channel_results["temp_c"].same_timestamp_samples_archive == 2

    # 离线夹具严禁标为真机通过。
    assert report.hardware_executed is False
    assert report.hardware_verified is False
    assert report.a1.hardware_status == "unverified"
    assert report.a2.hardware_status == "unverified"
    assert report.overall_status == "software_verified_hardware_unverified"
    assert len(report.pending_real_hardware_items) >= 1


def test_a1_rejects_layout_mutation_missing_hidden_channel_or_ui_dependency() -> None:
    """确认图表布局变化、缺少隐藏通道或未声明 independent_of_chart_ui 时 A1 失败。"""
    stream = _make_paired_stream()
    window = stream.freeze_window()
    layout_before = _make_layout()
    layout_mutated = _make_layout(
        chart_watch=("temp_c", "hidden_pwm", "fault_flag"),
        curve_visibility={"hidden_pwm": False},
    )
    diff = check_chart_layout_invariance(layout_before, layout_mutated)
    assert diff.unchanged is False
    assert len(diff.differences) == 2

    a1_mutated = verify_a1_continuity(
        window,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        layout_before=layout_before,
        layout_after=layout_mutated,
    )
    assert a1_mutated.passed is False

    a1_no_hidden = verify_a1_continuity(
        window,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": True, "fault_flag": True},
        layout_before=layout_before,
        layout_after=layout_before,
    )
    assert a1_no_hidden.passed is False
    assert a1_no_hidden.hidden_channels == ()

    a1_ui_dep = verify_a1_continuity(
        window,
        capture_profile=_make_profile("offline_fixture"),
        channel_visibility={"temp_c": True, "hidden_pwm": False, "fault_flag": False},
        layout_before=layout_before,
        layout_after=layout_before,
        independent_of_chart_ui=False,
    )
    assert a1_ui_dep.passed is False


def test_a2_catches_unexplained_drop_same_ts_collapse_value_and_time_source_mismatch() -> None:
    """确认未解释丢样、同时间戳折叠、数值偏差、时钟来源不匹配与非法补零均判失败。"""
    full_csv = (
        "time,sensor.temp_c [f32],ctrl.hidden_pwm [u32]\n"
        "2024-12-26T00:00:00.005Z,24.5,120\n"
        "2024-12-26T00:00:00.010Z,25.0,125\n"
        "2024-12-26T00:00:00.015Z,25.5,130\n"
        "2024-12-26T00:00:00.015Z,25.75,131\n"
    )
    archive = parse_upstream_csv_archive(full_csv)
    profile = _make_profile("offline_fixture")
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}
    cfg = RawComparisonConfig(common_channels=("temp_c", "hidden_pwm"))

    # 1. 折叠同时间戳第二点 -> 失败并报 same_timestamp_preserved=False 与 1 条未解释丢样。
    collapsed_stream = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.0, 24.5),
                    Sample("hidden_pwm", 1735171200005.0, 120),
                    Sample("temp_c", 1735171200010.0, 25.0),
                    Sample("hidden_pwm", 1735171200010.0, 125),
                    Sample("temp_c", 1735171200015.0, 25.5),
                    Sample("hidden_pwm", 1735171200015.0, 130),
                ),
            ),
        )
    )
    a2_collapsed = verify_a2_raw_points(
        collapsed_stream.freeze_window(),
        archive,
        capture_profile=profile,
        channel_visibility=vis,
        config=cfg,
    )
    assert a2_collapsed.passed is False
    assert a2_collapsed.total_unexplained_drops == 2
    assert a2_collapsed.all_same_timestamp_preserved is False

    # 2. 时钟来源不一致（Lab 为 device_monotonic vs Archive 为 host_monotonic_aligned）-> 失败。
    device_clock_stream = _make_paired_stream(
        clock_source="device_monotonic",
        time_unit="ms",
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.0, 24.5),
                    Sample("hidden_pwm", 1735171200005.0, 120),
                    Sample("temp_c", 1735171200010.0, 25.0),
                    Sample("hidden_pwm", 1735171200010.0, 125),
                    Sample("temp_c", 1735171200015.0, 25.5),
                    Sample("hidden_pwm", 1735171200015.0, 130),
                    Sample("temp_c", 1735171200015.0, 25.75),
                    Sample("hidden_pwm", 1735171200015.0, 131),
                ),
            ),
        ),
    )
    a2_clock = verify_a2_raw_points(
        device_clock_stream.freeze_window(),
        archive,
        capture_profile=profile,
        channel_visibility=vis,
        config=cfg,
    )
    assert a2_clock.passed is False
    assert a2_clock.time_source_match is False

    # 3. 归档标记缺失（"-"）而 Lab 伪造 0.0 -> 判 validity_mismatch 失败。
    missing_csv = (
        "time,sensor.temp_c [f32]\n"
        "2024-12-26T00:00:00.005Z,24.5\n"
        "2024-12-26T00:00:00.010Z,-\n"
    )
    fab_stream = _make_paired_stream(
        batches=(
            Batch(
                batch_seq=1,
                session_id="sess-test-01",
                samples=(
                    Sample("temp_c", 1735171200005.0, 24.5),
                    Sample("temp_c", 1735171200010.0, 0.0),
                ),
            ),
        )
    )
    a2_fab = verify_a2_raw_points(
        fab_stream.freeze_window(),
        parse_upstream_csv_archive(missing_csv),
        capture_profile=profile,
        channel_visibility=vis,
        config=RawComparisonConfig(common_channels=("temp_c",)),
    )
    assert a2_fab.passed is False
    assert a2_fab.total_validity_mismatches == 1


def test_a2_high_rate_signal_lookahead_and_boundary_explanation_scope() -> None:
    """确认宽 time_tol 不误合并高频相邻点，且仅被已记录断点框定的丢样可标记为已解释。"""
    # 2 kHz 信号（0.5 ms 间隔），故意设宽 time_tol=1.0 ms 并丢掉中间点 0.5 ms。
    archive_ds = RecordedDataset(
        dataset_id="arch-2khz",
        source_ref="memory://arch-2khz",
        session=Session(
            session_id="s1",
            source_id="arch",
            source_kind="recording",
            version="1",
            clock_source="device_monotonic",
            time_unit="ms",
            status="closed",
        ),
        channels={
            "sig": Channel("sig", "信号", "sig", "f32", expected_interval=0.5),
        },
        batches=(
            Batch(
                batch_seq=1,
                session_id="s1",
                samples=(
                    Sample("sig", 0.0, 1.0),
                    Sample("sig", 0.5, 2.0),
                    Sample("sig", 1.0, 3.0),
                    Sample("sig", 1.5, 4.0),
                ),
            ),
        ),
    )
    lab_ds = RecordedDataset(
        dataset_id="lab-2khz",
        source_ref="memory://lab-2khz",
        session=archive_ds.session,
        channels=archive_ds.channels,
        batches=(
            Batch(
                batch_seq=1,
                session_id="s1",
                samples=(
                    Sample("sig", 0.0, 1.0),
                    Sample("sig", 1.0, 3.0),
                    Sample("sig", 1.5, 4.0),
                ),
            ),
        ),
    )
    a2 = verify_a2_raw_points(
        DataStream(RecordingSource(lab_ds)).freeze_window(),
        archive_from_recorded_dataset(archive_ds),
        capture_profile=_make_profile(
            "offline_fixture",
            clock_source="device_monotonic",
            time_source_role="device_sampling",
            time_unit="ms",
        ),
        channel_visibility={"sig": True},
        config=RawComparisonConfig(common_channels=("sig",), time_tol=1.0),
    )
    res = a2.channel_results["sig"]
    assert res.passed is False
    assert res.same_timestamp_groups_lab == 0
    assert res.same_timestamp_groups_archive == 0
    assert res.unexplained_drop_count == 1
    assert res.discrepancies[0].timestamp == pytest.approx(0.5)

    # 若 Lab 在 t=1.0 明确标记 discontinuous，框定区间 [0.0, 1.0] 内的 0.5 丢样记为已解释。
    lab_gap_ds = RecordedDataset(
        dataset_id="lab-2khz-gap",
        source_ref="memory://lab-2khz-gap",
        session=archive_ds.session,
        channels=archive_ds.channels,
        batches=(
            Batch(batch_seq=1, session_id="s1", samples=(Sample("sig", 0.0, 1.0),)),
            Batch(
                batch_seq=2,
                session_id="s1",
                discontinuous=True,
                boundary_reason="backlog_dropped",
                samples=(Sample("sig", 1.0, 3.0), Sample("sig", 1.5, 4.0)),
            ),
        ),
    )
    a2_gap = verify_a2_raw_points(
        DataStream(RecordingSource(lab_gap_ds)).freeze_window(),
        archive_from_recorded_dataset(archive_ds),
        capture_profile=_make_profile(
            "offline_fixture",
            clock_source="device_monotonic",
            time_source_role="device_sampling",
            time_unit="ms",
        ),
        channel_visibility={"sig": True},
        config=RawComparisonConfig(common_channels=("sig",), time_tol=0.01),
    )
    assert a2_gap.total_unexplained_drops == 0
    assert a2_gap.total_explained_drops == 1
    assert "discontinuous" in a2_gap.quality_flags


def test_hardware_acceptance_gating_rejects_placeholder_and_accepts_complete_real_evidence() -> (
    None
):
    """确认 real_hardware_paired 拒绝占位元数据，仅真实完整成对证据且 A1/A2 通过时签收真机通过。"""
    stream = _make_paired_stream()
    window = stream.freeze_window()
    csv_text = (
        "time,sensor.temp_c [f32],ctrl.hidden_pwm [u32],ctrl.fault_flag [u8]\n"
        "2024-12-26T00:00:00.005125Z,24.5,120,0\n"
        "2024-12-26T00:00:00.010Z,25.0,125,1\n"
        "2024-12-26T00:00:00.015250Z,25.5,130,1\n"
        "2024-12-26T00:00:00.015250Z,25.75,131,0\n"
    )
    archive = parse_upstream_csv_archive(csv_text)
    vis = {"temp_c": True, "hidden_pwm": False, "fault_flag": False}

    placeholder_profile = _make_profile(
        "real_hardware_paired",
        mcu="TBD",
        sensor="未核实",
        firmware="bench.elf@1234",
        operating_condition="空载测试",
    )
    rep_bad = verify_raw_acceptance(
        window=window,
        archive=archive,
        capture_profile=placeholder_profile,
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )
    assert rep_bad.hardware_verified is False
    assert rep_bad.a1.hardware_status == "failed"
    assert "mcu" in rep_bad.a1.missing_metadata_fields
    assert "sensor" in rep_bad.a1.missing_metadata_fields

    real_profile = _make_profile(
        "real_hardware_paired",
        mcu="STM32F407VGT6",
        sensor="NTC-10k 加热块温度传感器",
        firmware="thermal_bench.elf@a1b2c3d4e5f6",
        operating_condition="常温 24.5 degC 起始阶跃加热",
    )
    rep_ok = verify_raw_acceptance(
        window=window,
        archive=archive,
        capture_profile=real_profile,
        channel_visibility=vis,
        layout_before=_make_layout(),
        layout_after=_make_layout(),
    )
    assert rep_ok.hardware_executed is True
    assert rep_ok.hardware_verified is True
    assert rep_ok.a1.hardware_status == "passed"
    assert rep_ok.a2.hardware_status == "passed"
    assert rep_ok.overall_status == "hardware_verified"
    assert rep_ok.pending_real_hardware_items == ()
    md = render_raw_verification_markdown(rep_ok)
    assert "STM32F407VGT6" in md and "hardware_verified = true" in md


def test_reusable_bundle_loader_and_cli_verify_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证可复用实测资料包入口与 emberlab verify-raw CLI 导出及真机门禁退出码。"""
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
    rec_path = tmp_path / "lab_recording.json"
    rec_path.write_text(json.dumps(rec_payload), encoding="utf-8")

    csv_path = tmp_path / "upstream_archive.csv"
    csv_path.write_text(
        "\ufefftime,sensor.temp_c [f32],ctrl.hidden_pwm [u32]\r\n"
        "2024-12-26T00:00:00.005Z,24.5,100\r\n"
        "2024-12-26T00:00:00.010Z,25.0,110\r\n",
        encoding="utf-8",
    )

    bundle_payload = {
        "schema_version": 1,
        "bundle_id": "bundle-cli-test",
        "capture_profile": {
            "evidence_origin": "offline_fixture",
            "mcu": None,
            "sensor": None,
            "probe": None,
            "firmware": "demo.elf@112233",
            "upstream_build": {
                "repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
                "baseline_commit": UPSTREAM_BASELINE_COMMIT,
                "version_label": "v0.9.7 beta",
                "diff_from_official_release": "开发补丁测试",
            },
            "sampling_conditions": {
                "operating_condition": "离线夹具回归",
                "configured_interval_ms": 5.0,
                "clock_source": "host_monotonic_aligned",
                "time_source_role": "host_received",
                "time_unit": "ms",
            },
        },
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
            "clock_source": "host_monotonic_aligned",
            "time_source_role": "host_received",
            "time_unit": "ms",
            "timestamp_precision": 0.001,
        },
    }
    bundle_path = tmp_path / "verification_bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload), encoding="utf-8")

    bundle = load_verification_bundle(bundle_path)
    report = verify_bundle(bundle)
    assert report.software_verification_passed is True
    assert report.hardware_verified is False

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

    # 启用 --require-hardware 时，无真机成对证据必须返回非零退出码。
    code_hw = cli_main(["verify-raw", str(bundle_path), "--require-hardware"])
    assert code_hw == 1
    capsys.readouterr()


def test_parse_upstream_history_query_archive_extracts_boundaries_and_truncation() -> None:
    """确认 lab.history.query 公开归档解析器保留断点边界、样本顺序与截断标记。"""
    payload = {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "session_id": "sess-hq-1",
            "subscription_id": "sub-1",
            "history_revision": 0,
            "clock_source": "host_monotonic_aligned",
            "time_source_role": "host_received",
            "time_unit": "ms",
            "truncated": True,
            "batches": [
                {
                    "batch_seq": 1,
                    "received_at": 1005.0,
                    "discontinuous": False,
                    "samples": [
                        {
                            "channel_id": "motor_current",
                            "timestamp": 1000.0,
                            "value": 1.25,
                            "valid": True,
                            "missing": False,
                        },
                    ],
                },
                {
                    "batch_seq": 2,
                    "received_at": 1030.0,
                    "discontinuous": True,
                    "boundary_reason": "backlog_dropped",
                    "samples": [
                        {
                            "channel_id": "motor_current",
                            "timestamp": 1025.0,
                            "value": 1.5,
                            "valid": True,
                            "missing": False,
                        },
                    ],
                },
            ],
        },
    }
    archive = parse_upstream_history_query_archive(payload)
    assert archive.history_truncated is True
    assert len(archive.boundaries) == 1
    assert archive.boundaries[0].kind == "discontinuous"
    assert archive.channels["motor_current"].sample_count == 2


def test_t13_verifier_rejects_missing_or_invalid_paths_and_has_no_hardcoded_tmp_dirs(
    tmp_path: Path,
) -> None:
    """确认 T13 回环脚本拒绝无效显式路径，且仓库任何源码/脚本/测试/文档不硬编码本机临时副本目录。"""
    verifier = _load_t13_verifier()
    with pytest.raises(ValueError, match="EMBERPROBE_UPSTREAM_DEV_DIR"):
        verifier.resolve_upstream_paths("", "")

    missing = tmp_path / "missing-dir"
    with pytest.raises(ValueError, match="无效的上游开发副本目录"):
        verifier.resolve_upstream_paths(missing, "")

    fake_base = tmp_path / "fake-base"
    fake_base.mkdir()
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.verify_baseline_identity(fake_base)

    # 扫描 T13 新增/相关文件，确认不存在硬编码的本机随机 /tmp 副本目录。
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
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for frag in forbidden_fragments:
            assert frag not in text, f"{path} 不得硬编码临时副本路径片段 {frag!r}"


def test_t13_evidence_and_runbook_are_complete_and_honest() -> None:
    """确认 T13 操作复现说明与回环证据文档齐全，且明确标注未通过真机验收。"""
    assert RUNBOOK_MD_PATH.is_file(), "缺少 T13 操作与复现说明文档"
    assert EVIDENCE_MD_PATH.is_file(), "缺少 T13 原始样本核对 Markdown 证据文档"
    assert EVIDENCE_JSON_PATH.is_file(), "缺少 T13 原始样本核对 JSON 回环证据"

    md_text = EVIDENCE_MD_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in md_text
    assert re.search(r"hardware_executed\s*=\s*false", md_text)
    assert re.search(r"hardware_verified\s*=\s*false", md_text)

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
    assert data["frozen_window_immutability_verified"] is True
    assert len(data["negative_controls"]) == 6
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
    assert payload["private_archive_layout_used"] is False
    assert all(item["rejected_as_expected"] is True for item in payload["negative_controls"])
    if base_dir is not None:
        assert payload["baseline_identity"]["verified"] is True
        assert payload["baseline_identity"]["baseline_lacks_lab_routes"] is True
