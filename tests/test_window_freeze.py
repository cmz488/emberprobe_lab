"""数据流与冻结窗口不可变快照接缝测试。"""

from __future__ import annotations

import numpy as np
import pytest

import emberlab


def _make_sequence_source() -> emberlab.RecordingSource:
    """构造含 2、4、6 初始序列的内存录制数据源。"""
    session = emberlab.Session(
        session_id="sess-seq-01",
        source_id="recording://seq-demo",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="open",
    )
    channel = emberlab.Channel(
        channel_id="signal",
        name="测试信号",
        variable="demo.signal",
        value_type="float64",
        unit="V",
    )
    batch = emberlab.Batch(
        batch_seq=1,
        session_id="sess-seq-01",
        received_at=2.01,
        samples=(
            emberlab.Sample(channel_id="signal", timestamp=0.0, value=2.0),
            emberlab.Sample(channel_id="signal", timestamp=1.0, value=4.0),
            emberlab.Sample(channel_id="signal", timestamp=2.0, value=6.0),
        ),
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="seq-demo",
        source_ref="memory://seq-demo",
        session=session,
        channels={"signal": channel},
        batches=(batch,),
    )
    return emberlab.RecordingSource(dataset)


def test_frozen_window_remains_immutable_when_new_samples_arrive() -> None:
    """冻结 2、4、6 后追加 8，旧快照与 NumPy 视图均不变，新窗口取最近三值。"""
    stream = emberlab.DataStream(_make_sequence_source())

    first = stream.freeze_window(channels=["signal"])
    stream.append_batch(
        emberlab.Batch(
            batch_seq=2,
            session_id="sess-seq-01",
            received_at=3.01,
            samples=(emberlab.Sample(channel_id="signal", timestamp=3.0, value=8.0),),
        )
    )
    latest_three = stream.freeze_window(channels=["signal"], last_n=3)

    assert first.frozen is True
    assert first.snapshot_id != latest_three.snapshot_id
    assert first.sample_count == 3
    assert first.time_range == (0.0, 2.0)
    assert first.batch_seqs == (1,)

    first_np = first.to_numpy("signal")
    assert np.array_equal(first_np["values"], np.array([2.0, 4.0, 6.0]))
    assert np.array_equal(first_np["timestamps"], np.array([0.0, 1.0, 2.0]))
    assert first_np["values"].flags.writeable is False
    with pytest.raises(ValueError):
        first_np["values"][0] = 999.0

    assert latest_three.sample_count == 3
    assert latest_three.time_range == (1.0, 3.0)
    assert latest_three.batch_seqs == (1, 2)
    latest_np = latest_three.to_numpy("signal")
    assert np.array_equal(latest_np["values"], np.array([4.0, 6.0, 8.0]))
    assert np.array_equal(latest_np["timestamps"], np.array([1.0, 2.0, 3.0]))


def test_freeze_window_slices_time_range_and_preserves_quality_masks() -> None:
    """按时间区间与通道冻结录制数据时，应保留原始精度、缺失及无效标记。"""
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    temp_window = stream.freeze_window(channels=["temperature"], start_time=0.1, end_time=0.3)
    assert temp_window.sample_count == 3
    assert temp_window.valid_count == 3
    assert temp_window.missing_count == 0
    assert temp_window.coverage == pytest.approx(1.0)
    assert temp_window.coverage_computable is True
    assert temp_window.quality_flags == ("valid",)
    assert np.array_equal(
        temp_window.to_numpy("temperature")["values"],
        np.array([22.0, 24.0, 26.0]),
    )

    volt_window = stream.freeze_window(channels=["voltage"])
    assert volt_window.sample_count == 6
    assert volt_window.valid_count == 4
    assert volt_window.missing_count == 1
    assert "missing" in volt_window.quality_flags
    assert "invalid" in volt_window.quality_flags
    assert volt_window.coverage == pytest.approx(4 / 6)

    raw_volt = volt_window.to_numpy("voltage")
    assert np.isnan(raw_volt["values"][2])
    assert raw_volt["missing"][2]
    assert raw_volt["values"][3] == -1.0
    assert not raw_volt["valid"][3]
    assert not raw_volt["missing"][3]

    valid_only = volt_window.to_numpy("voltage", valid_only=True)
    assert np.array_equal(valid_only["values"], np.array([3.3, 3.28, 3.32, 3.3]))


def test_discontinuous_batch_marks_window_discontinuous_and_coverage_uncomputable() -> None:
    """窗口包含采样断点批次时应标记 discontinuous，并将覆盖率记为不可计算。"""
    stream = emberlab.DataStream(_make_sequence_source())
    stream.append_batch(
        emberlab.Batch(
            batch_seq=2,
            session_id="sess-seq-01",
            received_at=5.02,
            discontinuous=True,
            boundary_reason="probe_reset",
            samples=(emberlab.Sample(channel_id="signal", timestamp=5.0, value=10.0),),
        )
    )

    window = stream.freeze_window(channels=["signal"])
    assert "discontinuous" in window.quality_flags
    assert window.coverage is None
    assert window.coverage_computable is False
    assert any(
        b.kind == "discontinuous" and b.reason == "probe_reset" and b.batch_seq == 2
        for b in window.boundaries
    )


def test_stream_and_window_reject_invalid_queries_and_cross_session_batch() -> None:
    """跨会话批次、未声明通道及非法窗口参数应显式抛出 ValueError。"""
    stream = emberlab.DataStream(_make_sequence_source())

    with pytest.raises(ValueError, match="会话|session"):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-other-99",
                samples=(emberlab.Sample(channel_id="signal", timestamp=3.0, value=8.0),),
            )
        )

    with pytest.raises(ValueError, match="通道|channel"):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-seq-01",
                samples=(emberlab.Sample(channel_id="unknown", timestamp=3.0, value=8.0),),
            )
        )

    with pytest.raises(ValueError, match="通道|channel"):
        stream.freeze_window(channels=["missing_channel"])

    with pytest.raises(ValueError, match="通道|channel"):
        stream.freeze_window(channels=[])

    with pytest.raises(ValueError, match="时间|time"):
        stream.freeze_window(channels=["signal"], start_time=2.0, end_time=1.0)

    with pytest.raises(ValueError, match="last_n"):
        stream.freeze_window(channels=["signal"], last_n=0)


def test_retransmitted_batch_is_idempotent_and_conflicting_seq_raises() -> None:
    """序号 10、11、11、12 的相同重传仅计入一次，同序号内容冲突应抛错。"""
    session = emberlab.Session(
        session_id="sess-retransmit",
        source_id="recording://retransmit",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="open",
    )
    channel = emberlab.Channel(
        channel_id="sig",
        name="信号",
        variable="demo.sig",
        value_type="float64",
        unit="V",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="retransmit",
        source_ref="memory://retransmit",
        session=session,
        channels={"sig": channel},
        batches=(
            emberlab.Batch(
                batch_seq=10,
                session_id="sess-retransmit",
                samples=(emberlab.Sample(channel_id="sig", timestamp=0.0, value=2.0),),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))
    batch_11 = emberlab.Batch(
        batch_seq=11,
        session_id="sess-retransmit",
        received_at=1.01,
        samples=(
            emberlab.Sample(channel_id="sig", timestamp=1.0, value=4.0, host_received_at=1.01),
        ),
    )
    batch_11_retransmit = emberlab.Batch(
        batch_seq=11,
        session_id="sess-retransmit",
        received_at=1.50,
        samples=(
            emberlab.Sample(channel_id="sig", timestamp=1.0, value=4.0, host_received_at=1.50),
        ),
    )
    batch_12 = emberlab.Batch(
        batch_seq=12,
        session_id="sess-retransmit",
        samples=(emberlab.Sample(channel_id="sig", timestamp=2.0, value=6.0),),
    )

    stream.append_batch(batch_11)
    stream.append_batch(batch_11_retransmit)
    stream.append_batch(batch_12)

    window = stream.freeze_window()
    assert window.sample_count == 3
    assert window.batch_seqs == (10, 11, 12)
    assert np.array_equal(window.to_numpy("sig")["values"], np.array([2.0, 4.0, 6.0]))

    with pytest.raises(ValueError, match="冲突|重复|batch_seq"):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=11,
                session_id="sess-retransmit",
                samples=(emberlab.Sample(channel_id="sig", timestamp=1.0, value=99.0),),
            )
        )


def test_multichannel_window_with_empty_channel_reports_missing_and_insufficient() -> None:
    """多通道窗口中只要存在空通道，窗口质量不得标为 valid。"""
    session = emberlab.Session(
        session_id="sess-staggered",
        source_id="recording://staggered",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    channels = {
        "ch_a": emberlab.Channel(
            channel_id="ch_a", name="A", variable="a", value_type="float64", unit="V"
        ),
        "ch_b": emberlab.Channel(
            channel_id="ch_b", name="B", variable="b", value_type="float64", unit="V"
        ),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id="staggered",
        source_ref="memory://staggered",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-staggered",
                samples=(emberlab.Sample(channel_id="ch_a", timestamp=0.0, value=1.0),),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-staggered",
                samples=(emberlab.Sample(channel_id="ch_b", timestamp=5.0, value=2.0),),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))
    window = stream.freeze_window(channels=["ch_a", "ch_b"], start_time=0.0, end_time=1.0)

    assert window.series["ch_a"].sample_count == 1
    assert window.series["ch_b"].sample_count == 0
    assert "valid" not in window.quality_flags
    assert "missing" in window.quality_flags
    assert "insufficient" in window.quality_flags


def test_empty_discontinuous_batches_and_empty_window_preserve_discontinuous_flag() -> None:
    """首部、中部、尾部空断点批次及空区间断点均应被保留，不被静默吞掉。"""
    session = emberlab.Session(
        session_id="sess-gaps",
        source_id="recording://gaps",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=(
            emberlab.SessionBoundary(kind="discontinuous", timestamp=15.0, reason="session_gap"),
        ),
    )
    channel = emberlab.Channel(
        channel_id="sig", name="信号", variable="sig", value_type="float64", unit="V"
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="gaps",
        source_ref="memory://gaps",
        session=session,
        channels={"sig": channel},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-gaps",
                received_at=0.0,
                discontinuous=True,
                boundary_reason="leading_gap",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-gaps",
                received_at=1.0,
                samples=(emberlab.Sample(channel_id="sig", timestamp=1.0, value=10.0),),
            ),
            emberlab.Batch(
                batch_seq=3,
                session_id="sess-gaps",
                received_at=2.0,
                discontinuous=True,
                boundary_reason="middle_gap",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=4,
                session_id="sess-gaps",
                received_at=3.0,
                samples=(emberlab.Sample(channel_id="sig", timestamp=3.0, value=20.0),),
            ),
            emberlab.Batch(
                batch_seq=5,
                session_id="sess-gaps",
                received_at=4.0,
                discontinuous=True,
                boundary_reason="trailing_gap",
                samples=(),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    full_win = stream.freeze_window()
    reasons = {b.reason for b in full_win.boundaries}
    assert {"leading_gap", "middle_gap", "trailing_gap", "session_gap"}.issubset(reasons)
    assert "discontinuous" in full_win.quality_flags

    empty_gap_win = stream.freeze_window(start_time=10.0, end_time=20.0)
    assert empty_gap_win.sample_count == 0
    assert "discontinuous" in empty_gap_win.quality_flags
    assert "missing" in empty_gap_win.quality_flags
    assert "insufficient" in empty_gap_win.quality_flags
    assert any(b.reason == "session_gap" for b in empty_gap_win.boundaries)


def test_coverage_distinguishes_valid_fraction_and_detects_unrecorded_timestamp_gaps() -> None:
    """无期望采样周期时覆盖率不可计算；声明采样周期时应识别未记录时间戳缺口。"""
    session = emberlab.Session(
        session_id="sess-cov",
        source_id="recording://cov",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_known = emberlab.Channel(
        channel_id="known_rate",
        name="定频通道",
        variable="s.known",
        value_type="float64",
        unit="V",
        expected_interval=0.1,
    )
    ch_unknown = emberlab.Channel(
        channel_id="unknown_rate",
        name="未知频通道",
        variable="s.unknown",
        value_type="float64",
        unit="V",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="cov",
        source_ref="memory://cov",
        session=session,
        channels={"known_rate": ch_known, "unknown_rate": ch_unknown},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-cov",
                samples=(
                    emberlab.Sample(channel_id="known_rate", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="known_rate", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="known_rate", timestamp=0.4, value=3.0),
                    emberlab.Sample(channel_id="unknown_rate", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="unknown_rate", timestamp=0.4, value=3.0),
                ),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    gap_win = stream.freeze_window(channels=["known_rate"])
    assert gap_win.valid_fraction == pytest.approx(1.0)
    assert gap_win.coverage_computable is True
    assert gap_win.coverage == pytest.approx(3 / 5)
    assert "missing" in gap_win.quality_flags

    unknown_win = stream.freeze_window(channels=["unknown_rate"])
    assert unknown_win.valid_fraction == pytest.approx(1.0)
    assert unknown_win.coverage is None
    assert unknown_win.coverage_computable is False


def test_window_metadata_and_batch_seqs_are_deeply_immutable_and_order_independent() -> None:
    """冻结窗口 selection 与 to_dict 不可反向修改原窗口，batch_seqs 与通道顺序无关。"""
    session = emberlab.Session(
        session_id="sess-order",
        source_id="recording://order",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=[],  # type: ignore[arg-type]
    )
    assert isinstance(session.boundaries, tuple)

    channels = {
        "a": emberlab.Channel(channel_id="a", name="A", variable="a", value_type="float64"),
        "b": emberlab.Channel(channel_id="b", name="B", variable="b", value_type="float64"),
    }
    dataset = emberlab.RecordedDataset(
        dataset_id="order",
        source_ref="memory://order",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-order",
                samples=[emberlab.Sample(channel_id="b", timestamp=0.0, value=1.0)],  # type: ignore[arg-type]
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-order",
                samples=(
                    emberlab.Sample(channel_id="a", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="b", timestamp=0.1, value=3.0),
                ),
            ),
        ),
    )
    assert isinstance(dataset.batches[0].samples, tuple)

    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))
    win_ab = stream.freeze_window(channels=["a", "b"])
    win_ba = stream.freeze_window(channels=["b", "a"])

    assert win_ab.batch_seqs == (1, 2)
    assert win_ba.batch_seqs == (1, 2)
    assert isinstance(win_ab.selection["channels"], tuple)

    exported = win_ab.to_dict()
    exported["selection"]["channels"].append("tampered")  # type: ignore[index]
    assert win_ab.selection["channels"] == ("a", "b")


def test_empty_discontinuous_batch_does_not_mix_host_received_at_into_device_time() -> None:
    """空断点批次只有宿主 received_at 时不得写入设备 timestamp，且不参与设备时间区间比较。"""
    session = emberlab.Session(
        session_id="sess-clock-sep",
        source_id="recording://clock-sep",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    channel = emberlab.Channel(
        channel_id="sig", name="信号", variable="sig", value_type="float64", unit="V"
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="clock-sep",
        source_ref="memory://clock-sep",
        session=session,
        channels={"sig": channel},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-clock-sep",
                received_at=1700000000.0,
                discontinuous=True,
                boundary_reason="boot_gap",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-clock-sep",
                received_at=1700000001.0,
                samples=(emberlab.Sample(channel_id="sig", timestamp=10.0, value=1.0),),
            ),
            emberlab.Batch(
                batch_seq=3,
                session_id="sess-clock-sep",
                received_at=1700000001.5,
                discontinuous=True,
                boundary_reason="mid_gap",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=4,
                session_id="sess-clock-sep",
                received_at=1700000002.0,
                samples=(emberlab.Sample(channel_id="sig", timestamp=10.2, value=2.0),),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    # 窗口跨度覆盖 batch 2..4，中间空断点 batch 3 保留，timestamp 为 None 且 received_at 独立。
    win_mid = stream.freeze_window(start_time=10.0, end_time=10.2)
    mid_bounds = [b for b in win_mid.boundaries if b.reason == "mid_gap"]
    assert len(mid_bounds) == 1
    assert mid_bounds[0].timestamp is None
    assert mid_bounds[0].received_at == pytest.approx(1700000001.5)
    assert all(b.reason != "boot_gap" for b in win_mid.boundaries)

    # 拿宿主 Unix 时间去筛选设备时间轴时，不得误命中仅有 received_at 的空断点批次。
    win_unix = stream.freeze_window(start_time=1699999999.0, end_time=1700000005.0)
    assert win_unix.sample_count == 0
    assert win_unix.boundaries == ()


def test_coverage_respects_sampling_phase_offset_from_window_start() -> None:
    """等间隔样本相位不从窗口起点开始时，不应被误判为覆盖率不足或缺失。"""
    session = emberlab.Session(
        session_id="sess-phase",
        source_id="recording://phase",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch = emberlab.Channel(
        channel_id="sig",
        name="相位偏移信号",
        variable="s.phase",
        value_type="float64",
        unit="V",
        observed_since=0.05,
        expected_interval=0.1,
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="phase",
        source_ref="memory://phase",
        session=session,
        channels={"sig": ch},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-phase",
                samples=(
                    emberlab.Sample(channel_id="sig", timestamp=0.05, value=1.0),
                    emberlab.Sample(channel_id="sig", timestamp=0.15, value=2.0),
                ),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))
    win = stream.freeze_window(start_time=0.0, end_time=0.2)
    assert win.coverage_computable is True
    assert win.coverage == pytest.approx(1.0)
    assert win.quality_flags == ("valid",)


def test_timeless_session_boundary_linked_by_batch_seq_is_preserved_in_bounded_window() -> None:
    """timestamp=None 但 batch_seq 命中当前窗口批次的会话边界，不得在限定窗口中被静默丢弃。"""
    session = emberlab.Session(
        session_id="sess-bseq-bound",
        source_id="recording://bseq",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=(
            emberlab.SessionBoundary(
                kind="discontinuous",
                timestamp=None,
                reason="firmware_glitch_no_ts",
                batch_seq=2,
            ),
        ),
    )
    ch = emberlab.Channel(channel_id="sig", name="信号", variable="sig", value_type="float64")
    dataset = emberlab.RecordedDataset(
        dataset_id="bseq",
        source_ref="memory://bseq",
        session=session,
        channels={"sig": ch},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-bseq-bound",
                samples=(emberlab.Sample(channel_id="sig", timestamp=0.0, value=1.0),),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-bseq-bound",
                samples=(emberlab.Sample(channel_id="sig", timestamp=1.0, value=2.0),),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    win_b2 = stream.freeze_window(start_time=0.5, end_time=1.5)
    assert any(b.reason == "firmware_glitch_no_ts" for b in win_b2.boundaries)
    assert "discontinuous" in win_b2.quality_flags

    win_b1 = stream.freeze_window(start_time=0.0, end_time=0.5)
    assert all(b.reason != "firmware_glitch_no_ts" for b in win_b1.boundaries)


def test_dedup_history_uses_compact_digest_and_respects_max_entries() -> None:
    """批次去重应采用紧凑摘要而非整批样本副本，并支持有界容量淘汰。"""
    source = _make_sequence_source()
    stream = emberlab.DataStream(source, max_dedup_entries=2)
    stream.append_batch(
        emberlab.Batch(
            batch_seq=2,
            session_id="sess-seq-01",
            samples=(emberlab.Sample(channel_id="signal", timestamp=3.0, value=8.0),),
        )
    )
    stream.append_batch(
        emberlab.Batch(
            batch_seq=3,
            session_id="sess-seq-01",
            samples=(emberlab.Sample(channel_id="signal", timestamp=4.0, value=10.0),),
        )
    )
    # 近期窗口内的 batch 3 重传仍幂等去重，且去重摘要记录数不超过上限 2。
    stream.append_batch(
        emberlab.Batch(
            batch_seq=3,
            session_id="sess-seq-01",
            samples=(emberlab.Sample(channel_id="signal", timestamp=4.0, value=10.0),),
        )
    )
    assert stream.dedup_entry_count == 2
    assert stream.freeze_window().sample_count == 5

    # batch 1 已被淘汰（水位线=1）：无论是相同内容重传还是冲突内容，均不得静默重新计入。
    with pytest.raises(ValueError, match="水位线|淘汰|batch_seq"):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-seq-01",
                received_at=2.01,
                samples=(
                    emberlab.Sample(channel_id="signal", timestamp=0.0, value=2.0),
                    emberlab.Sample(channel_id="signal", timestamp=1.0, value=4.0),
                    emberlab.Sample(channel_id="signal", timestamp=2.0, value=6.0),
                ),
            )
        )
    with pytest.raises(ValueError, match="水位线|淘汰|batch_seq"):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-seq-01",
                samples=(emberlab.Sample(channel_id="signal", timestamp=0.0, value=999.0),),
            )
        )
    assert stream.freeze_window().sample_count == 5


def test_coverage_uses_observed_since_as_lower_bound_and_detects_missing_leading_samples() -> None:
    """窗口早于 observed_since 时不统计观测前槽位；首样本晚于 observed_since 时应计入前导缺失。"""
    session = emberlab.Session(
        session_id="sess-obs-bound",
        source_id="recording://obs-bound",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_late_start = emberlab.Channel(
        channel_id="late_obs",
        name="延后观测通道",
        variable="s.late",
        value_type="float64",
        unit="V",
        observed_since=10.0,
        expected_interval=1.0,
    )
    ch_missing_head = emberlab.Channel(
        channel_id="missing_head",
        name="前导缺样通道",
        variable="s.head",
        value_type="float64",
        unit="V",
        observed_since=0.0,
        expected_interval=0.1,
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="obs-bound",
        source_ref="memory://obs-bound",
        session=session,
        channels={"late_obs": ch_late_start, "missing_head": ch_missing_head},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-obs-bound",
                samples=(
                    emberlab.Sample(channel_id="late_obs", timestamp=10.0, value=1.0),
                    emberlab.Sample(channel_id="late_obs", timestamp=11.0, value=2.0),
                    emberlab.Sample(channel_id="late_obs", timestamp=12.0, value=3.0),
                    emberlab.Sample(channel_id="missing_head", timestamp=0.2, value=5.0),
                    emberlab.Sample(channel_id="missing_head", timestamp=0.3, value=6.0),
                ),
            ),
        ),
    )
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))

    # 窗口 [0, 12] 早于 observed_since=10.0，仅统计 10/11/12 三个观测后槽位 -> 覆盖率 1.0。
    win_before = stream.freeze_window(channels=["late_obs"], start_time=0.0, end_time=12.0)
    assert win_before.coverage_computable is True
    assert win_before.coverage == pytest.approx(1.0)
    assert win_before.quality_flags == ("valid",)

    # 未传时间界时从 observed_since=0.0 起应期望 0.0/0.1/0.2/0.3 共 4 槽 -> 覆盖率 2/4。
    win_missing_head = stream.freeze_window(channels=["missing_head"])
    assert win_missing_head.coverage_computable is True
    assert win_missing_head.coverage == pytest.approx(2 / 4)
    assert "missing" in win_missing_head.quality_flags



