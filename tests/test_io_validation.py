"""实验运行 I/O 校验、单位换算、时间对齐与降级接缝测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import emberlab


def _make_io_source() -> emberlab.RecordingSource:
    """构造含原始整型 PWM 输入与 ADC 温度输出的录制数据源。"""
    session = emberlab.Session(
        session_id="sess-io-001",
        source_id="recording://io-demo",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        firmware="stm32f4-heater@0.1.0",
    )
    ch_in = emberlab.Channel(
        channel_id="pwm_raw",
        name="PWM 原始计数值",
        variable="ctrl.ccr1",
        value_type="int32",
        unit=None,
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_out = emberlab.Channel(
        channel_id="temp_adc",
        name="NTC 原始 ADC",
        variable="sensor.ntc_adc",
        value_type="int32",
        unit=None,
        observed_since=0.0,
        expected_interval=0.1,
    )
    batch = emberlab.Batch(
        batch_seq=1,
        session_id="sess-io-001",
        received_at=0.25,
        samples=(
            emberlab.Sample(channel_id="pwm_raw", timestamp=0.0, value=200),
            emberlab.Sample(channel_id="temp_adc", timestamp=0.0, value=1000),
            emberlab.Sample(channel_id="pwm_raw", timestamp=0.1, value=400),
            emberlab.Sample(channel_id="temp_adc", timestamp=0.1, value=1100),
            emberlab.Sample(channel_id="pwm_raw", timestamp=0.2, value=600),
            emberlab.Sample(channel_id="temp_adc", timestamp=0.2, value=1200),
        ),
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="io-demo-v1",
        source_ref="memory://io-demo",
        session=session,
        channels={"pwm_raw": ch_in, "temp_adc": ch_out},
        batches=(batch,),
    )
    return emberlab.RecordingSource(dataset)


def test_validate_io_applies_toml_scaling_preserves_raw_values_and_snapshots_declaration(
    tmp_path: Path,
) -> None:
    """TOML 映射应支持按别名与变量路径匹配、执行比例偏移换算并完整保留原值与声明快照。"""
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.pwm_raw]\n"
            'variable = "ctrl.ccr1"\n'
            'name = "加热器占空比"\n'
            'quantity = "duty_cycle"\n'
            'unit = "%"\n'
            "scale = 0.1\n"
            "offset = 0.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n'
            'evidence = "tim1_arr_1000"\n\n'
            "[channels.temp_out]\n"
            'variable = "sensor.ntc_adc"\n'
            'name = "加热块温度"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            "scale = 0.05\n"
            "offset = -25.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
            'evidence = "ntc_cal_2026"\n'
        ),
        encoding="utf-8",
    )

    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(_make_io_source(), name="io-scaling-check")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
        operating_condition={"ambient_c": 25.0},
    )

    assert result.status == "ready"
    assert result.plant_io_ready is True
    assert result.degraded is False
    assert result.reference_only is False
    assert result.run_id == run.run_id
    assert result.window_snapshot_id == window.snapshot_id
    assert result.channel_map_ref == cmap.source_ref
    assert result.loop_mode == "open_loop"
    assert result.operating_condition["ambient_c"] == 25.0
    assert result.alignment.method == "exact"
    assert result.missing_intervals == ()
    assert result.timestamps.tolist() == pytest.approx([0.0, 0.1, 0.2])
    assert result.timestamps.flags.writeable is False

    assert result.actual_input is not None
    assert result.actual_input.channel_id == "pwm_raw"
    assert result.actual_input.unit == "%"
    assert result.actual_input.quantity == "duty_cycle"
    assert result.actual_input.declaration.alias == "pwm_raw"
    assert result.actual_input.declaration.variable == "ctrl.ccr1"
    assert result.actual_input.declaration.scale == pytest.approx(0.1)
    assert result.actual_input.declaration.offset == pytest.approx(0.0)
    assert result.actual_input.declaration.confirmation_status == "confirmed"
    assert result.actual_input.raw_values == (200, 400, 600)
    assert result.actual_input.physical_values.tolist() == pytest.approx([20.0, 40.0, 60.0])
    assert result.actual_input.physical_values.flags.writeable is False
    assert result.actual_input.source_timestamps.tolist() == pytest.approx([0.0, 0.1, 0.2])
    assert result.actual_input.interpolated_mask.tolist() == [False, False, False]

    assert result.output.channel_id == "temp_adc"
    assert result.output.unit == "degC"
    assert result.output.quantity == "temperature"
    assert result.output.declaration.alias == "temp_out"
    assert result.output.declaration.variable == "sensor.ntc_adc"
    assert result.output.declaration.scale == pytest.approx(0.05)
    assert result.output.declaration.offset == pytest.approx(-25.0)
    assert result.output.raw_values == (1000, 1100, 1200)
    assert result.output.physical_values.tolist() == pytest.approx([25.0, 30.0, 35.0])
    assert result.output.interpolated_mask.tolist() == [False, False, False]

    assert result in run.io_validations
    serialized = json.loads(json.dumps(result.to_dict(), ensure_ascii=False))
    assert serialized["status"] == "ready"
    assert serialized["plant_io_ready"] is True
    assert serialized["actual_input"]["raw_values"] == [200, 400, 600]
    assert serialized["actual_input"]["physical_values"] == pytest.approx([20.0, 40.0, 60.0])
    assert serialized["output"]["declaration"]["alias"] == "temp_out"


def test_validate_io_rejects_variable_path_mismatch_between_window_and_toml(
    tmp_path: Path,
) -> None:
    """别名相同但 TOML 变量路径与录制通道不一致时必须报错拒绝静默误映射。"""
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.pwm_raw]\n"
            'variable = "ctrl.wrong_symbol"\n'
            'unit = "%"\n'
            'confirmation_status = "confirmed"\n'
        ),
        encoding="utf-8",
    )

    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(_make_io_source(), name="mismatch-check")
    window = run.freeze_window()

    with pytest.raises(ValueError, match="变量路径|variable"):
        run.validate_io(
            window,
            input_channel="pwm_raw",
            output_channel="temp_adc",
            channel_map=cmap,
        )


def _confirmed_io_map(
    tmp_path: Path,
    *,
    u_var: str = "ctrl.u",
    y_var: str = "sensor.y",
) -> emberlab.ChannelMap:
    """构造已确认的 u/y 双通道 TOML 映射表。"""
    toml_path = tmp_path / "confirmed_io.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            f'variable = "{u_var}"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            "scale = 1.0\n"
            "offset = 0.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            f'variable = "{y_var}"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            "scale = 1.0\n"
            "offset = 0.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    return emberlab.load_channel_map(toml_path)


def test_validate_io_nearest_alignment_traces_source_timestamps_and_reports_unmatched_gap(
    tmp_path: Path,
) -> None:
    """最近邻对齐应记录源时间戳与无损原值，并将超出容差的基准点计入缺失区间。"""
    session = emberlab.Session(
        session_id="sess-nearest",
        source_id="recording://nearest",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="int32",
        unit="V",
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="nearest-demo",
        source_ref="memory://nearest",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-nearest",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="u", timestamp=0.01, value=10),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=1.5),
                    emberlab.Sample(channel_id="u", timestamp=0.11, value=20),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=0.3, value=4.5),
                    emberlab.Sample(channel_id="u", timestamp=0.305, value=40),
                ),
            ),
        ),
    )

    cmap = _confirmed_io_map(tmp_path)
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="nearest-check")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="nearest",
        anchor="output",
        tolerance=0.02,
    )

    assert result.alignment.method == "nearest"
    assert result.alignment.anchor_channel == "y"
    assert result.alignment.tolerance == pytest.approx(0.02)
    assert result.alignment.matched_count == 3
    assert result.alignment.dropped_count == 1
    assert result.alignment.interpolated_count == 0
    assert result.timestamps.tolist() == pytest.approx([0.0, 0.1, 0.3])

    assert result.actual_input is not None
    assert result.actual_input.raw_values == (10, 20, 40)
    assert result.actual_input.physical_values.tolist() == pytest.approx([10.0, 20.0, 40.0])
    assert result.actual_input.source_timestamps.tolist() == pytest.approx([0.01, 0.11, 0.305])
    assert result.actual_input.interpolated_mask.tolist() == [False, False, False]

    unmatched = [m for m in result.missing_intervals if m.reason == "unmatched_alignment"]
    assert len(unmatched) == 1
    assert unmatched[0].start_time == pytest.approx(0.2)
    assert unmatched[0].end_time == pytest.approx(0.2)
    assert "u" in unmatched[0].channel_ids


def test_validate_io_linear_alignment_marks_interpolated_points_and_never_crosses_discontinuity(
    tmp_path: Path,
) -> None:
    """线性插值应显式标记插值点，且禁止跨越采样断点做静默插值。"""
    import math

    session = emberlab.Session(
        session_id="sess-linear",
        source_id="recording://linear",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="linear-demo",
        source_ref="memory://linear",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-linear",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=0.05, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.25, value=3.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-linear",
                discontinuous=True,
                boundary_reason="buffer_overflow",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.4, value=50.0),
                    emberlab.Sample(channel_id="y", timestamp=0.4, value=5.0),
                ),
            ),
        ),
    )

    cmap = _confirmed_io_map(tmp_path)
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="linear-check")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        anchor="output",
    )

    assert result.alignment.method == "linear"
    assert result.alignment.matched_count == 4
    assert result.alignment.dropped_count == 1
    assert result.alignment.interpolated_count == 1
    assert result.timestamps.tolist() == pytest.approx([0.0, 0.05, 0.1, 0.4])

    assert result.actual_input is not None
    assert result.actual_input.physical_values.tolist() == pytest.approx([10.0, 15.0, 20.0, 50.0])
    assert result.actual_input.interpolated_mask.tolist() == [False, True, False, False]
    assert result.actual_input.raw_values == (10.0, None, 20.0, 50.0)
    assert math.isnan(float(result.actual_input.source_timestamps[1]))
    assert float(result.actual_input.source_timestamps[0]) == pytest.approx(0.0)

    assert "discontinuous" in result.quality_flags
    reasons = {m.reason for m in result.missing_intervals}
    assert "discontinuous" in reasons
    assert "unmatched_alignment" in reasons


def test_validate_io_reports_explicit_missing_invalid_and_inferred_timestamp_gaps(
    tmp_path: Path,
) -> None:
    """显式缺失、无效样本与按期望采样间隔推算的时间戳缺口均应出现在 missing_intervals 中。"""
    session = emberlab.Session(
        session_id="sess-gaps",
        source_id="recording://gaps",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=0.0,
        expected_interval=0.1,
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="gaps-demo",
        source_ref="memory://gaps",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-gaps",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(
                        channel_id="u", timestamp=0.1, value=None, valid=False, missing=True
                    ),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=1.0),
                    emberlab.Sample(
                        channel_id="y", timestamp=0.2, value=-999.0, valid=False, missing=False
                    ),
                    emberlab.Sample(channel_id="u", timestamp=0.3, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.3, value=3.0),
                    emberlab.Sample(channel_id="u", timestamp=0.6, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.6, value=6.0),
                ),
            ),
        ),
    )

    cmap = _confirmed_io_map(tmp_path)
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="gaps-check")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
    )

    assert result.timestamps.tolist() == pytest.approx([0.0, 0.3, 0.6])
    reasons = {m.reason for m in result.missing_intervals}
    assert "explicit_missing" in reasons
    assert "invalid_sample" in reasons
    assert "timestamp_gap" in reasons

    gaps = [m for m in result.missing_intervals if m.reason == "timestamp_gap"]
    assert any(
        g.start_time == pytest.approx(0.3)
        and g.end_time == pytest.approx(0.6)
        and g.missing_count_known is True
        and g.missing_count == 2
        for g in gaps
    )
    assert "missing" in result.quality_flags
    assert "invalid" in result.quality_flags


def test_validate_io_degrades_when_actual_input_missing_or_only_reference_present(
    tmp_path: Path,
) -> None:
    """缺失实际输入或仅有参考指令时必须明确降级，不能将参考指令冒充对象实际输入。"""
    session = emberlab.Session(
        session_id="sess-ref-only",
        source_id="recording://ref-only",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_ref = emberlab.Channel(
        channel_id="setpoint",
        name="目标温度设定值",
        variable="ctrl.temp_ref",
        value_type="float64",
        unit="degC",
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="实测温度",
        variable="sensor.temp_c",
        value_type="float64",
        unit="degC",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="ref-only-demo",
        source_ref="memory://ref-only",
        session=session,
        channels={"setpoint": ch_ref, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-ref-only",
                samples=(
                    emberlab.Sample(channel_id="setpoint", timestamp=0.0, value=40.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=25.0),
                    emberlab.Sample(channel_id="setpoint", timestamp=0.1, value=40.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=27.0),
                ),
            ),
        ),
    )
    toml_path = tmp_path / "ref_only.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.setpoint]\n"
            'variable = "ctrl.temp_ref"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            'confirmation_status = "confirmed"\n'
            'role = "reference_command"\n\n'
            "[channels.y]\n"
            'variable = "sensor.temp_c"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="ref-only-check")
    window = run.freeze_window()

    # 场景 1：仅测量输出、无实际输入也无参考指令（例如自由衰减记录）
    output_only = run.validate_io(
        window,
        output_channel="y",
        channel_map=cmap,
    )
    assert output_only.status == "degraded"
    assert output_only.degraded is True
    assert output_only.plant_io_ready is False
    assert output_only.reference_only is False
    assert output_only.actual_input is None
    assert output_only.reference is None
    assert "missing_actual_input" in output_only.degradation_reasons
    assert any("实际输入" in msg for msg in output_only.limitations)

    # 场景 2：显式仅提供参考指令（闭环参考）
    ref_only = run.validate_io(
        window,
        output_channel="y",
        reference_channel="setpoint",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    assert ref_only.status == "degraded"
    assert ref_only.degraded is True
    assert ref_only.plant_io_ready is False
    assert ref_only.reference_only is True
    assert ref_only.actual_input is None
    assert ref_only.reference is not None
    assert ref_only.reference.channel_id == "setpoint"
    assert "reference_only_input" in ref_only.degradation_reasons
    assert any("参考指令" in msg for msg in ref_only.limitations)

    # 场景 3：将声明为 reference_command 的通道误传为 input_channel，禁止冒充实际输入
    misused_ref = run.validate_io(
        window,
        input_channel="setpoint",
        output_channel="y",
        channel_map=cmap,
        loop_mode="closed_loop",
    )
    assert misused_ref.status == "degraded"
    assert misused_ref.degraded is True
    assert misused_ref.plant_io_ready is False
    assert misused_ref.reference_only is True
    assert misused_ref.actual_input is None
    assert misused_ref.reference is not None
    assert misused_ref.reference.channel_id == "setpoint"
    assert "reference_cannot_substitute_plant_input" in misused_ref.degradation_reasons
    assert any("参考指令" in msg and "实际输入" in msg for msg in misused_ref.limitations)


def test_validate_io_degrades_on_unknown_unit_or_unconfirmed_declaration(
    tmp_path: Path,
) -> None:
    """通道存在未知单位或未确认声明时应保留原始状态、显式降级并报告限制。"""
    toml_path = tmp_path / "partial.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.pwm_raw]\n"
            'variable = "ctrl.ccr1"\n'
            'quantity = "duty_cycle"\n'
            "scale = 0.1\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.temp_adc]\n"
            'variable = "sensor.ntc_adc"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            "scale = 0.05\n"
            "offset = -25.0\n"
            'confirmation_status = "suggested"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(_make_io_source(), name="unknown-unit-check")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
    )

    assert result.status == "degraded"
    assert result.degraded is True
    assert result.plant_io_ready is False
    assert result.actual_input is not None
    assert result.actual_input.unit is None
    assert result.output.declaration.confirmation_status == "suggested"
    assert "unknown_unit" in result.degradation_reasons
    assert "unconfirmed_channel_declaration" in result.degradation_reasons
    assert any("单位" in msg for msg in result.limitations)
    assert any("确认" in msg for msg in result.limitations)


def test_validate_io_rejects_foreign_window_and_invalid_alignment_options(
    tmp_path: Path,
) -> None:
    """跨运行窗口、缺失 nearest 容差及非法 max_gap 均应拒绝执行。"""
    run_a = emberlab.create_run(_make_io_source(), name="run-a")
    run_b = emberlab.create_run(_make_io_source(), name="run-b")
    foreign_window = run_b.freeze_window()
    own_window = run_a.freeze_window()

    with pytest.raises(ValueError, match="窗口|不属于"):
        run_a.validate_io(foreign_window, output_channel="temp_adc")

    with pytest.raises(ValueError, match="tolerance"):
        run_a.validate_io(
            own_window,
            input_channel="pwm_raw",
            output_channel="temp_adc",
            alignment="nearest",
        )

    with pytest.raises(ValueError, match="max_gap"):
        run_a.validate_io(
            own_window,
            input_channel="pwm_raw",
            output_channel="temp_adc",
            alignment="linear",
            max_gap=0.0,
        )


def test_validate_io_linear_respects_max_gap_and_explicit_missing_barrier(
    tmp_path: Path,
) -> None:
    """线性插值应受 max_gap 约束，且不得跨越显式缺失样本执行插值。"""
    session = emberlab.Session(
        session_id="sess-linear-barriers",
        source_id="recording://linear-barriers",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="int32",
        unit=None,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="linear-barriers",
        source_ref="memory://linear-barriers",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-linear-barriers",
                samples=(
                    # 0.0 -> 0.1 跨度 0.1 <= max_gap=0.15，允许在 t=0.05 插值
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=0.05, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=30),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                    # 0.1 -> 0.2 之间 t=0.15 显式缺失，禁止在 t=0.12 插值
                    emberlab.Sample(channel_id="y", timestamp=0.12, value=2.4),
                    emberlab.Sample(
                        channel_id="u", timestamp=0.15, value=None, valid=False, missing=True
                    ),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=50),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=4.0),
                    # 0.2 -> 0.5 跨度 0.3 > max_gap=0.15，禁止在 t=0.35 插值
                    emberlab.Sample(channel_id="y", timestamp=0.35, value=7.0),
                    emberlab.Sample(channel_id="u", timestamp=0.5, value=90),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=10.0),
                ),
            ),
        ),
    )

    toml_path = tmp_path / "scaled_linear.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            "scale = 0.5\n"
            "offset = 5.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="linear-barriers")
    window = run.freeze_window()

    result = run.validate_io(
        window,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        anchor="output",
        max_gap=0.15,
    )

    assert result.timestamps.tolist() == pytest.approx([0.0, 0.05, 0.1, 0.2, 0.5])
    assert result.alignment.interpolated_count == 1
    assert result.alignment.dropped_count == 2
    assert result.actual_input is not None
    # physical = raw * 0.5 + 5.0 -> 10->10.0, 30->20.0 (midpoint=15.0), 50->30.0, 90->50.0
    assert result.actual_input.physical_values.tolist() == pytest.approx(
        [10.0, 15.0, 20.0, 30.0, 50.0]
    )
    assert result.actual_input.interpolated_mask.tolist() == [False, True, False, False, False]
    unmatched_times = [
        m.start_time for m in result.missing_intervals if m.reason == "unmatched_alignment"
    ]
    assert unmatched_times == pytest.approx([0.12, 0.35])
