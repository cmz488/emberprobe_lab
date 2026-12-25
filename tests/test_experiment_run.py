"""公开实验运行与可追溯统计分析接缝测试。"""

from __future__ import annotations

import json
import math

import pytest

import emberlab


def _make_246_source(*, unit: str | None = "V") -> emberlab.RecordingSource:
    """构造仅含 2、4、6 三个有效样本的数据源。"""
    session = emberlab.Session(
        session_id="sess-246",
        source_id="recording://demo-246",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="open",
    )
    channel = emberlab.Channel(
        channel_id="signal",
        name="演示量",
        variable="demo.x",
        value_type="float64",
        unit=unit,
    )
    batch = emberlab.Batch(
        batch_seq=1,
        session_id="sess-246",
        received_at=2.01,
        samples=(
            emberlab.Sample(channel_id="signal", timestamp=0.0, value=2.0),
            emberlab.Sample(channel_id="signal", timestamp=1.0, value=4.0),
            emberlab.Sample(channel_id="signal", timestamp=2.0, value=6.0),
        ),
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="demo-246",
        source_ref="memory://demo-246",
        session=session,
        channels={"signal": channel},
        batches=(batch,),
    )
    return emberlab.RecordingSource(dataset)


def test_window_246_mean_4_and_after_appending_8_old_snapshot_unchanged_latest3_mean_6() -> None:
    """核心验收：2/4/6 均值为 4；加入 8 后旧快照均值仍为 4，最近三值均值为 6。"""
    source = _make_246_source()
    experiment = emberlab.Experiment(name="rolling-mean-check", channels=("signal",))
    run = experiment.create_run(source)

    snapshot_246 = run.freeze_window()
    before_result = run.compute_statistics(snapshot_246)
    assert before_result.statistics["signal"].mean == pytest.approx(4.0)
    assert before_result.statistics["signal"].std == pytest.approx(2.0)
    assert before_result.statistics["signal"].min == pytest.approx(2.0)
    assert before_result.statistics["signal"].max == pytest.approx(6.0)
    assert before_result.sample_count == 3
    assert before_result.time_range == (0.0, 2.0)

    run.append_batch(
        emberlab.Batch(
            batch_seq=2,
            session_id="sess-246",
            received_at=3.01,
            samples=(emberlab.Sample(channel_id="signal", timestamp=3.0, value=8.0),),
        )
    )

    rechecked_old = run.compute_statistics(snapshot_246)
    latest_three = run.freeze_window(last_n=3)
    latest_result = run.compute_statistics(latest_three)

    assert rechecked_old.window_snapshot_id == snapshot_246.snapshot_id
    assert rechecked_old.statistics["signal"].mean == pytest.approx(4.0)
    assert rechecked_old.sample_count == 3
    assert rechecked_old.time_range == (0.0, 2.0)

    assert latest_result.window_snapshot_id == latest_three.snapshot_id
    assert latest_result.window_snapshot_id != snapshot_246.snapshot_id
    assert latest_result.statistics["signal"].mean == pytest.approx(6.0)
    assert latest_result.statistics["signal"].std == pytest.approx(2.0)
    assert latest_result.statistics["signal"].min == pytest.approx(4.0)
    assert latest_result.statistics["signal"].max == pytest.approx(8.0)
    assert latest_result.sample_count == 3
    assert latest_result.time_range == (1.0, 3.0)


def test_run_from_sample_recording_selects_channel_freezes_interval_and_traces_input() -> None:
    """从内置录制样例创建运行，选择通道冻结区间并核对统计量与完整追溯信息。"""
    sample_path = emberlab.sample_recording_path()
    dataset = emberlab.load_recording(sample_path)
    source = emberlab.RecordingSource(dataset)

    run = emberlab.create_run(source, name="thermal-first-run", channels=["temperature"])
    window = run.freeze_window(start_time=0.0, end_time=0.2)
    result = run.compute_statistics(window)

    stats = result.statistics["temperature"]
    assert stats.unit == "degC"
    assert stats.count == 3
    assert stats.valid_count == 3
    assert stats.missing_count == 0
    assert stats.invalid_count == 0
    assert stats.mean == pytest.approx(22.0)
    assert stats.min == pytest.approx(20.0)
    assert stats.max == pytest.approx(24.0)
    assert stats.std == pytest.approx(2.0)
    assert stats.quality_flags == ("valid",)

    assert result.run_id == run.run_id
    assert result.experiment_name == "thermal-first-run"
    assert result.dataset_id == "sample-thermal-recording-v1"
    assert result.source_ref == str(sample_path.resolve())
    assert result.session_id == "rec-thermal-001"
    assert result.session.source_id == "recording://samples/recorded_temperature_run"
    assert result.session.firmware == "stm32f4-thermal-demo@0.1.0"
    assert result.clock_source == "device_monotonic"
    assert result.time_unit == "s"
    assert result.window_snapshot_id == window.snapshot_id
    assert result.channel_definitions["temperature"].variable == "sensor.temperature_c"
    assert result.selection["channels"] == ("temperature",)
    assert result.time_range == (0.0, 0.2)
    assert result.batch_seqs == (1,)
    assert result.valid_fraction == pytest.approx(1.0)
    assert result.coverage == pytest.approx(1.0)
    assert result.coverage_computable is True
    assert window in run.windows
    assert result in run.results

    serialized = json.loads(json.dumps(result.to_dict(), ensure_ascii=False))
    assert serialized["run_id"] == run.run_id
    assert serialized["dataset_id"] == "sample-thermal-recording-v1"
    assert serialized["session"]["firmware"] == "stm32f4-thermal-demo@0.1.0"
    assert serialized["window_snapshot_id"] == window.snapshot_id
    assert serialized["statistics"]["temperature"]["mean"] == pytest.approx(22.0)


def test_statistics_excludes_missing_and_invalid_samples_and_reports_limitations() -> None:
    """缺失、无效、空区间、单样本及未知单位场景均应如实报告限制而非伪造结果。"""
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="quality-check")

    volt_window = run.freeze_window(channels=["voltage"])
    volt_result = run.compute_statistics(volt_window)
    volt_stats = volt_result.statistics["voltage"]
    assert volt_stats.unit == "V"
    assert volt_stats.count == 6
    assert volt_stats.valid_count == 4
    assert volt_stats.missing_count == 1
    assert volt_stats.invalid_count == 1
    assert volt_stats.mean == pytest.approx(3.30)
    assert volt_stats.min == pytest.approx(3.28)
    assert volt_stats.max == pytest.approx(3.32)
    assert volt_stats.std == pytest.approx(math.sqrt(0.0008 / 3))
    assert "missing" in volt_result.quality_flags
    assert "invalid" in volt_result.quality_flags
    assert any("缺失" in msg or "无效" in msg for msg in volt_stats.diagnostics)

    empty_window = run.freeze_window(channels=["temperature"], start_time=10.0, end_time=20.0)
    empty_result = run.compute_statistics(empty_window)
    empty_stats = empty_result.statistics["temperature"]
    assert empty_stats.count == 0
    assert empty_stats.mean is None
    assert empty_stats.std is None
    assert empty_stats.min is None
    assert empty_stats.max is None
    assert "insufficient" in empty_result.quality_flags
    assert empty_result.valid_fraction is None
    assert empty_result.coverage == pytest.approx(0.0)
    assert empty_result.coverage_computable is True

    single_window = run.freeze_window(channels=["temperature"], start_time=0.0, end_time=0.0)
    single_result = run.compute_statistics(single_window)
    single_stats = single_result.statistics["temperature"]
    assert single_stats.valid_count == 1
    assert single_stats.mean == pytest.approx(20.0)
    assert single_stats.std is None
    assert any("标准差" in msg or "样本" in msg for msg in single_stats.diagnostics)

    unknown_unit_run = emberlab.create_run(_make_246_source(unit=None), name="no-unit")
    unknown_unit_result = unknown_unit_run.compute_statistics(unknown_unit_run.freeze_window())
    unknown_stats = unknown_unit_result.statistics["signal"]
    assert unknown_stats.unit is None
    assert unknown_stats.mean == pytest.approx(4.0)
    assert unknown_unit_result.valid_fraction == pytest.approx(1.0)
    assert unknown_unit_result.coverage is None
    assert unknown_unit_result.coverage_computable is False
    assert any("单位" in msg for msg in unknown_stats.diagnostics)
    assert any("采样间隔" in msg or "覆盖率" in msg for msg in unknown_stats.diagnostics)


def test_compute_statistics_rejects_foreign_window_and_unowned_channel() -> None:
    """跨运行的窗口或窗口外通道不得静默计算统计量。"""
    run_a = emberlab.create_run(_make_246_source(), name="run-a")
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    run_b = emberlab.create_run(emberlab.RecordingSource(dataset), name="run-b")

    foreign_window = run_b.freeze_window(channels=["temperature"])
    with pytest.raises(ValueError, match="窗口|运行|会话"):
        run_a.compute_statistics(foreign_window)

    own_window = run_a.freeze_window(channels=["signal"])
    with pytest.raises(ValueError, match="通道|channel"):
        run_a.compute_statistics(own_window, channels=["temperature"])


def test_subset_channel_statistics_isolates_quality_flags_from_other_channels() -> None:
    """多通道窗口按单通道统计时，不被未选通道的缺失或无效标记污染。"""
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="multi-channel-subset")

    both_window = run.freeze_window(channels=["temperature", "voltage"])
    assert "missing" in both_window.quality_flags
    assert "invalid" in both_window.quality_flags

    temp_only_result = run.compute_statistics(both_window, channels=["temperature"])
    assert temp_only_result.channels == ("temperature",)
    assert temp_only_result.selection["channels"] == ("temperature",)
    assert temp_only_result.window_selection["channels"] == ("temperature", "voltage")
    assert temp_only_result.quality_flags == ("valid",)
    assert temp_only_result.sample_count == 6
    assert temp_only_result.valid_count == 6
    assert temp_only_result.missing_count == 0
    assert temp_only_result.statistics["temperature"].mean == pytest.approx(25.0)
    assert temp_only_result.statistics["temperature"].coverage == pytest.approx(1.0)


def test_channel_statistics_reports_inferred_timestamp_gap_coverage_and_diagnostic() -> None:
    """存在未记录时间戳缺口时，单通道统计对象应报告覆盖率、预期/覆盖点数及诊断说明。"""
    session = emberlab.Session(
        session_id="sess-ch-gap",
        source_id="recording://ch-gap",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch = emberlab.Channel(
        channel_id="temp",
        name="温度",
        variable="sensor.temp",
        value_type="float64",
        unit="degC",
        observed_since=0.0,
        expected_interval=0.1,
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="ch-gap",
        source_ref="memory://ch-gap",
        session=session,
        channels={"temp": ch},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-ch-gap",
                samples=(
                    emberlab.Sample(channel_id="temp", timestamp=0.0, value=20.0),
                    emberlab.Sample(channel_id="temp", timestamp=0.1, value=22.0),
                    emberlab.Sample(channel_id="temp", timestamp=0.4, value=28.0),
                ),
            ),
        ),
    )
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="gap-diag")
    result = run.compute_statistics(run.freeze_window())
    stat = result.statistics["temp"]

    assert stat.missing_count == 0
    assert stat.valid_fraction == pytest.approx(1.0)
    assert stat.coverage_computable is True
    assert stat.expected_sample_count == 5
    assert stat.covered_sample_count == 3
    assert stat.coverage == pytest.approx(3 / 5)
    assert "missing" in stat.quality_flags
    assert any("缺口" in msg or "覆盖" in msg for msg in stat.diagnostics)


def test_compute_statistics_rejects_cloned_window_with_forged_snapshot_id() -> None:
    """伪造相同 snapshot_id 与 session_id 的克隆窗口不得通过归属校验。"""
    from dataclasses import replace

    run = emberlab.create_run(_make_246_source(), name="forged-check")
    own_window = run.freeze_window(channels=["signal"])
    forged_window = replace(own_window, source_ref="memory://tampered")

    with pytest.raises(ValueError, match="窗口|不属于"):
        run.compute_statistics(forged_window)


@pytest.mark.parametrize("value_type", ["float64", "int64"])
def test_compute_statistics_handles_huge_int_overflow_for_mixed_and_all_unconvertible(
    value_type: str,
) -> None:
    """float64/int64 通道含超大整数样本时，统计接口不抛 OverflowError 且数量、诊断与原值一致。"""
    session = emberlab.Session(
        session_id=f"sess-huge-{value_type}",
        source_id="recording://huge",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch = emberlab.Channel(
        channel_id="x",
        name="大整数通道",
        variable="demo.huge",
        value_type=value_type,
        unit="V",
    )

    # 场景 1：混合样本 [10**400, 2] -> 原值保留，1 条参与浮点统计，均值=2.0，无 std
    ds_mixed = emberlab.RecordedDataset(
        dataset_id=f"huge-mixed-{value_type}",
        source_ref="memory://huge-mixed",
        session=session,
        channels={"x": ch},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session.session_id,
                samples=(
                    emberlab.Sample(channel_id="x", timestamp=0.0, value=10**400),
                    emberlab.Sample(channel_id="x", timestamp=0.1, value=2),
                ),
            ),
        ),
    )
    run_mixed = emberlab.create_run(emberlab.RecordingSource(ds_mixed), name="huge-mixed")
    win_mixed = run_mixed.freeze_window()
    assert win_mixed.series["x"].raw_values == (10**400, 2)

    res_mixed = run_mixed.compute_statistics(win_mixed)
    stat_mixed = res_mixed.statistics["x"]
    assert stat_mixed.count == 2
    assert stat_mixed.valid_count == 1
    assert stat_mixed.invalid_count == 1
    assert stat_mixed.mean == pytest.approx(2.0)
    assert stat_mixed.min == pytest.approx(2.0)
    assert stat_mixed.max == pytest.approx(2.0)
    assert stat_mixed.std is None
    assert stat_mixed.valid_fraction == pytest.approx(0.5)
    assert "invalid" in stat_mixed.quality_flags
    assert "valid" not in stat_mixed.quality_flags
    assert res_mixed.valid_count == 1
    assert res_mixed.valid_fraction == pytest.approx(0.5)
    assert "invalid" in res_mixed.quality_flags
    assert any("float64" in msg or "溢出" in msg or "超出" in msg for msg in stat_mixed.diagnostics)
    assert any("标准差" in msg for msg in stat_mixed.diagnostics)

    # 场景 2：全部不可换算 [10**400] -> valid_count=0，统计量为 None，标记 insufficient/invalid
    ds_all = emberlab.RecordedDataset(
        dataset_id=f"huge-all-{value_type}",
        source_ref="memory://huge-all",
        session=session,
        channels={"x": ch},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id=session.session_id,
                samples=(emberlab.Sample(channel_id="x", timestamp=0.0, value=10**400),),
            ),
        ),
    )
    run_all = emberlab.create_run(emberlab.RecordingSource(ds_all), name="huge-all")
    res_all = run_all.compute_statistics(run_all.freeze_window())
    stat_all = res_all.statistics["x"]
    assert stat_all.count == 1
    assert stat_all.valid_count == 0
    assert stat_all.invalid_count == 1
    assert stat_all.mean is None
    assert stat_all.std is None
    assert stat_all.min is None
    assert stat_all.max is None
    assert "invalid" in stat_all.quality_flags
    assert "insufficient" in stat_all.quality_flags
    assert "invalid" in res_all.quality_flags
    assert "insufficient" in res_all.quality_flags


