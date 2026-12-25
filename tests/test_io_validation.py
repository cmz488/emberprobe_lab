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
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=29.0),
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

    # 场景 3：将声明为 reference_command 的通道误传为 input_channel，禁止冒充实际输入且不得截断输出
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
    assert misused_ref.reference is None
    assert misused_ref.timestamps.tolist() == pytest.approx([0.0, 0.1, 0.2])
    assert misused_ref.missing_intervals == ()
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
    # 按 physical = raw * 0.5 + 5.0 换算：10->10.0，30->20.0（中点 15.0），50->30.0，90->50.0
    assert result.actual_input.physical_values.tolist() == pytest.approx(
        [10.0, 15.0, 20.0, 30.0, 50.0]
    )
    assert result.actual_input.interpolated_mask.tolist() == [False, True, False, False, False]
    unmatched = [m for m in result.missing_intervals if m.reason == "unmatched_alignment"]
    assert len(unmatched) == 2
    assert [m.start_time for m in unmatched] == pytest.approx([0.12, 0.35])
    assert all(m.channel_ids == ("u",) for m in unmatched)


def test_validate_io_empty_and_unselected_discontinuous_batches_block_linear_nearest_and_gaps(
    tmp_path: Path,
) -> None:
    """空断点批次、仅含未选通道样本的断点批次及无定位信息断点均不得跨段插值、匹配或误报 gap。"""
    session = emberlab.Session(
        session_id="sess-empty-disc",
        source_id="recording://empty-disc",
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
        expected_interval=0.5,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=0.0,
        expected_interval=0.5,
    )
    ch_z = emberlab.Channel(
        channel_id="z",
        name="无关通道",
        variable="aux.z",
        value_type="float64",
        unit="V",
    )
    cmap = _confirmed_io_map(tmp_path)

    # 场景 1：空断点批次（batch2 samples=()）
    ds_empty = emberlab.RecordedDataset(
        dataset_id="empty-disc",
        source_ref="memory://empty-disc",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-empty-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-empty-disc",
                discontinuous=True,
                boundary_reason="empty_gap",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=3,
                session_id="sess-empty-disc",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=10.0),
                ),
            ),
        ),
    )
    run_empty = emberlab.create_run(emberlab.RecordingSource(ds_empty), name="empty-disc")
    win_empty = run_empty.freeze_window()

    lin_res = run_empty.validate_io(
        win_empty,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert lin_res.timestamps.tolist() == pytest.approx([0.0, 1.0])
    assert lin_res.actual_input is not None
    assert lin_res.actual_input.physical_values.tolist() == pytest.approx([10.0, 20.0])
    assert lin_res.alignment.interpolated_count == 0
    assert lin_res.status == "degraded"
    assert lin_res.plant_io_ready is False
    assert "discontinuous_window" in lin_res.degradation_reasons
    assert all(m.reason != "timestamp_gap" for m in lin_res.missing_intervals)

    near_res = run_empty.validate_io(
        win_empty,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="nearest",
        tolerance=0.6,
        loop_mode="open_loop",
    )
    assert near_res.timestamps.tolist() == pytest.approx([0.0, 0.5, 1.0])
    assert near_res.actual_input is not None
    # t=0.5 在 batch3（seg1），只能匹配同段 batch3 的 u@1.0，不得跨过 batch2 匹配 batch1 的 u@0.0
    assert near_res.actual_input.source_timestamps.tolist() == pytest.approx([0.0, 1.0, 1.0])

    # 场景 2：断点批次仅含未选通道 z 的样本（带 timestamp=0.4），冻结窗口仅选 u/y
    ds_unsel = emberlab.RecordedDataset(
        dataset_id="unsel-disc",
        source_ref="memory://unsel-disc",
        session=session,
        channels={"u": ch_u, "y": ch_y, "z": ch_z},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-empty-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-empty-disc",
                discontinuous=True,
                boundary_reason="unselected_ch_disc",
                samples=(emberlab.Sample(channel_id="z", timestamp=0.4, value=99.0),),
            ),
            emberlab.Batch(
                batch_seq=3,
                session_id="sess-empty-disc",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=10.0),
                ),
            ),
        ),
    )
    run_unsel = emberlab.create_run(emberlab.RecordingSource(ds_unsel), name="unsel-disc")
    win_unsel = run_unsel.freeze_window(channels=["u", "y"])
    unsel_res = run_unsel.validate_io(
        win_unsel,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert unsel_res.timestamps.tolist() == pytest.approx([0.0, 1.0])
    assert unsel_res.alignment.interpolated_count == 0
    assert unsel_res.status == "degraded"
    assert unsel_res.plant_io_ready is False

    # 场景 3：无法在 batch_seqs 定位且无 timestamp 的会话级断点 -> 保守禁止跨点匹配与插值并降级
    unloc_session = emberlab.Session(
        session_id="sess-unloc",
        source_id="recording://unloc",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=(
            emberlab.SessionBoundary(kind="discontinuous", batch_seq=999, reason="unknown_pos"),
        ),
    )
    ds_unloc = emberlab.RecordedDataset(
        dataset_id="unloc-disc",
        source_ref="memory://unloc",
        session=unloc_session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-unloc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=10.0),
                ),
            ),
        ),
    )
    run_unloc = emberlab.create_run(emberlab.RecordingSource(ds_unloc), name="unloc-disc")
    win_unloc = run_unloc.freeze_window()
    unloc_lin = run_unloc.validate_io(
        win_unloc,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert unloc_lin.timestamps.tolist() == pytest.approx([0.0, 1.0])
    assert unloc_lin.alignment.interpolated_count == 0
    assert "unlocated_discontinuity" in unloc_lin.degradation_reasons
    assert unloc_lin.plant_io_ready is False


@pytest.mark.parametrize(
    "bad_input_role",
    ["disturbance", "measured_output", "internal", "unknown"],
)
def test_validate_io_enforces_role_whitelist_and_excludes_rejected_input_from_alignment(
    tmp_path: Path,
    bad_input_role: str,
) -> None:
    """非法 input 角色不得被接收为 actual_input，也不得参与对齐截断输出或污染缺失区间。"""
    session = emberlab.Session(
        session_id="sess-roles",
        source_id="recording://roles",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_bad = emberlab.Channel(
        channel_id="bad_u",
        name="非对象输入",
        variable="ctrl.bad_u",
        value_type="float64",
        unit="V",
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="实测输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
    )
    dataset = emberlab.RecordedDataset(
        dataset_id="roles-demo",
        source_ref="memory://roles",
        session=session,
        channels={"bad_u": ch_bad, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-roles",
                samples=(
                    # bad_u 仅有 t=0.0，缺少 t=0.1；被拒绝后不得把 y@0.1 截断
                    emberlab.Sample(channel_id="bad_u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                ),
            ),
        ),
    )
    toml_path = tmp_path / f"role_{bad_input_role}.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.bad_u]\n"
            'variable = "ctrl.bad_u"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            'confirmation_status = "confirmed"\n'
            f'role = "{bad_input_role}"\n\n'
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
    run = emberlab.create_run(emberlab.RecordingSource(dataset), name="role-check")
    win = run.freeze_window()

    res = run.validate_io(
        win,
        input_channel="bad_u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert res.status == "degraded"
    assert res.plant_io_ready is False
    assert res.actual_input is None
    assert "invalid_input_role" in res.degradation_reasons
    assert res.timestamps.tolist() == pytest.approx([0.0, 0.1])
    assert res.missing_intervals == ()


def test_validate_io_rejects_duplicate_channel_roles_and_degrades_invalid_output_or_ref_role(
    tmp_path: Path,
) -> None:
    """同一通道不得兼任多角色；output 为 reference_command/plant_input 或 ref 角色非法时须降级。"""
    toml_path = tmp_path / "roles_mixed.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.pwm_raw]\n"
            'variable = "ctrl.ccr1"\n'
            'quantity = "duty_cycle"\n'
            'unit = "%"\n'
            "scale = 0.1\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.temp_adc]\n"
            'variable = "sensor.ntc_adc"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            "scale = 0.05\n"
            "offset = -25.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "reference_command"\n'
        ),
        encoding="utf-8",
    )
    cmap = emberlab.load_channel_map(toml_path)
    run = emberlab.create_run(_make_io_source(), name="dup-role-check")
    win = run.freeze_window()

    with pytest.raises(ValueError, match="兼任|重复|同一通道"):
        run.validate_io(
            win,
            input_channel="pwm_raw",
            output_channel="pwm_raw",
            channel_map=cmap,
            loop_mode="open_loop",
        )

    out_ref_res = run.validate_io(
        win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert out_ref_res.status == "degraded"
    assert out_ref_res.plant_io_ready is False
    assert "invalid_output_role" in out_ref_res.degradation_reasons

    # 将 plant_input 传给 reference_channel 应被拒绝并降级
    bad_ref_res = run.validate_io(
        win,
        output_channel="temp_adc",
        reference_channel="pwm_raw",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert bad_ref_res.status == "degraded"
    assert bad_ref_res.reference is None
    assert "invalid_reference_role" in bad_ref_res.degradation_reasons


def test_validate_io_preserves_duplicate_timestamps_in_same_and_cross_segments(
    tmp_path: Path,
) -> None:
    """同段与跨段重复时间戳应按主序与连续段完整配对，不静默丢弃或复用首条。"""
    session = emberlab.Session(
        session_id="sess-dup-ts",
        source_id="recording://dup-ts",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
    )
    ch_y = emberlab.Channel(
        channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
    )
    cmap = _confirmed_io_map(tmp_path)

    # 同段两条 t=0.1 合法样本 + 跨段 t=0.1 样本
    ds = emberlab.RecordedDataset(
        dataset_id="dup-ts",
        source_ref="memory://dup-ts",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-dup-ts",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-dup-ts",
                discontinuous=True,
                boundary_reason="reset_clock",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=30.0),
                ),
            ),
        ),
    )
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="dup-ts")
    win = run.freeze_window()

    for mode, extra in (
        ("exact", {}),
        ("nearest", {"tolerance": 0.01}),
        ("linear", {}),
    ):
        res = run.validate_io(
            win,
            input_channel="u",
            output_channel="y",
            channel_map=cmap,
            alignment=mode,  # type: ignore[arg-type]
            loop_mode="open_loop",
            **extra,
        )
        assert res.timestamps.tolist() == pytest.approx([0.1, 0.1, 0.1])
        assert res.actual_input is not None
        assert res.actual_input.raw_values == (1.0, 2.0, 3.0)
        assert res.output.raw_values == (10.0, 20.0, 30.0)
        assert res.alignment.dropped_count == 0

    # 重复时间戳数量不一致（y 有 2 条，u 仅有 1 条）不得复用 u 首条
    ds_mismatch = emberlab.RecordedDataset(
        dataset_id="dup-ts-mismatch",
        source_ref="memory://dup-ts-mismatch",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-dup-ts",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                ),
            ),
        ),
    )
    run_mm = emberlab.create_run(emberlab.RecordingSource(ds_mismatch), name="dup-mismatch")
    win_mm = run_mm.freeze_window()
    mm_res = run_mm.validate_io(
        win_mm,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert mm_res.timestamps.tolist() == pytest.approx([0.1])
    assert mm_res.actual_input is not None
    assert mm_res.actual_input.raw_values == (1.0,)
    assert mm_res.alignment.dropped_count == 1
    assert any(m.reason == "unmatched_alignment" for m in mm_res.missing_intervals)


def test_validate_io_reports_leading_trailing_gaps_coverage_provenance_and_metadata_conflicts(
    tmp_path: Path,
) -> None:
    """窗口首尾缺失、覆盖率、非 anchor 丢点、元数据冲突及 loop_mode 未知均须如实报告。"""
    session = emberlab.Session(
        session_id="sess-edge-gaps",
        source_id="recording://edge-gaps",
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
        quantity="voltage",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        quantity="angular_velocity",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ds = emberlab.RecordedDataset(
        dataset_id="edge-gaps",
        source_ref="memory://edge-gaps",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-edge-gaps",
                samples=(
                    # 窗口 [0.0, 0.4]：首部 0.0/0.1 与尾部 0.4 缺失；u@0.35 未被 anchor 消费
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=0.3, value=1.5),
                    emberlab.Sample(channel_id="y", timestamp=0.3, value=3.0),
                    emberlab.Sample(channel_id="u", timestamp=0.35, value=1.8),
                ),
            ),
        ),
    )
    cmap = _confirmed_io_map(tmp_path)
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="edge-gaps")
    win = run.freeze_window(start_time=0.0, end_time=0.4)

    res = run.validate_io(
        win,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        anchor="output",
        loop_mode="open_loop",
    )
    assert res.coverage_computable is True
    assert res.valid_fraction == pytest.approx(1.0)
    # 5 个网格槽（0.0, 0.1, 0.2, 0.3, 0.4）中 y 覆盖 2 槽，u 覆盖 3 槽（0.35 舍入到 0.4）或 2 槽
    assert res.coverage is not None and 0.0 < res.coverage < 1.0
    # 非 anchor 通道 u@0.35 未落在 anchor 时间戳上，应计入 dropped_count
    assert res.alignment.dropped_count == 1
    assert res.alignment.tolerance is None
    assert res.alignment.max_gap is None

    y_gaps = [
        m for m in res.missing_intervals if m.reason == "timestamp_gap" and m.channel_ids == ("y",)
    ]
    assert sum(m.missing_count or 0 for m in y_gaps) == 3

    payload = json.loads(json.dumps(res.to_dict(), ensure_ascii=False))
    assert payload["validation_id"] == res.validation_id
    assert payload["created_at"] == res.created_at
    assert payload["algorithm_version"] == res.algorithm_version
    assert payload["window_selection"]["start_time"] == pytest.approx(0.0)
    assert payload["window_time_range"] == pytest.approx([0.2, 0.35])
    assert payload["boundaries"] == []
    assert payload["channel_definitions"]["y"]["expected_interval"] == pytest.approx(0.1)
    assert payload["coverage_computable"] is True
    assert payload["valid_fraction"] == pytest.approx(1.0)
    assert payload["output"]["declaration_source"] == "channel_map_alias"

    # loop_mode="unknown" 应降级并报告限制
    unk_loop = run.validate_io(
        win,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="unknown",
    )
    assert unk_loop.status == "degraded"
    assert unk_loop.plant_io_ready is False
    assert "unknown_loop_mode" in unk_loop.degradation_reasons

    # TOML unit 与 Window Channel unit 冲突时必须检测并降级
    conflict_toml = tmp_path / "conflict.toml"
    conflict_toml.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'quantity = "current"\n'
            'unit = "A"\n'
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
    conflict_res = run.validate_io(
        win,
        input_channel="u",
        output_channel="y",
        channel_map=emberlab.load_channel_map(conflict_toml),
        loop_mode="open_loop",
    )
    assert conflict_res.status == "degraded"
    assert conflict_res.plant_io_ready is False
    assert "channel_metadata_conflict" in conflict_res.degradation_reasons


def test_validate_io_input_validation_anchor_input_no_map_and_operating_condition_safety(
    tmp_path: Path,
) -> None:
    """空/非字符串通道、anchor='input'、无映射回退、非法工况与超大整数溢出均须正确处理。"""
    run = emberlab.create_run(_make_io_source(), name="param-safety")
    win = run.freeze_window()

    with pytest.raises(ValueError, match="output_channel"):
        run.validate_io(win, output_channel="")

    with pytest.raises(ValueError, match="input_channel"):
        run.validate_io(win, output_channel="temp_adc", input_channel="")

    with pytest.raises(ValueError, match="reference_channel"):
        run.validate_io(win, output_channel="temp_adc", reference_channel=123)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="anchor"):
        run.validate_io(win, output_channel="temp_adc", anchor="input")

    with pytest.raises(ValueError, match="tolerance"):
        run.validate_io(
            win,
            input_channel="pwm_raw",
            output_channel="temp_adc",
            alignment="nearest",
            tolerance=-0.1,
        )

    with pytest.raises(ValueError, match="tolerance|范围|有限"):
        run.validate_io(
            win,
            input_channel="pwm_raw",
            output_channel="temp_adc",
            alignment="nearest",
            tolerance=10**400,
        )

    with pytest.raises(ValueError, match="operating_condition"):
        run.validate_io(
            win,
            output_channel="temp_adc",
            operating_condition={"bad_set": {1, 2}},
        )

    with pytest.raises(ValueError, match="对齐方式|alignment"):
        run.validate_io(win, output_channel="temp_adc", alignment="cubic")  # type: ignore[arg-type]

    # anchor="input" 但输入角色未通过白名单时，应回退输出基准并显式记录原因
    fallback_res = run.validate_io(
        win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=None,
        anchor="input",
        loop_mode="open_loop",
    )
    assert fallback_res.alignment.anchor_channel == "temp_adc"
    assert "anchor_fallback_to_output" in fallback_res.degradation_reasons

    # nearest 等距双候选歧义应记录 ambiguous_alignment 而非静默猜测
    tie_session = emberlab.Session(
        session_id="sess-tie",
        source_id="recording://tie",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    tie_ds = emberlab.RecordedDataset(
        dataset_id="tie-demo",
        source_ref="memory://tie",
        session=tie_session,
        channels={
            "u": emberlab.Channel(
                channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
            ),
            "y": emberlab.Channel(
                channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-tie",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.09, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.10, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=0.11, value=9.0),
                ),
            ),
        ),
    )
    tie_run = emberlab.create_run(emberlab.RecordingSource(tie_ds), name="tie-check")
    tie_res = tie_run.validate_io(
        tie_run.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=_confirmed_io_map(tmp_path),
        alignment="nearest",
        tolerance=0.02,
        loop_mode="open_loop",
    )
    assert tie_res.alignment.matched_count == 0
    assert any(m.reason == "ambiguous_alignment" for m in tie_res.missing_intervals)

    with pytest.raises(ValueError, match="通道"):
        run.validate_io(win, output_channel="nonexistent")

    # channel_map=None 回退为 window_metadata（未确认、降级）
    no_map_res = run.validate_io(
        win,
        output_channel="temp_adc",
        channel_map=None,
        loop_mode="open_loop",
    )
    assert no_map_res.output.declaration_source == "window_metadata"
    assert no_map_res.status == "degraded"
    assert "unconfirmed_channel_declaration" in no_map_res.degradation_reasons

    # anchor="input" 正常使用实际输入时间轴
    toml_path = tmp_path / "ok_io.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.pwm_raw]\n"
            'variable = "ctrl.ccr1"\n'
            'quantity = "duty_cycle"\n'
            'unit = "%"\n'
            "scale = 0.1\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.temp_adc]\n"
            'variable = "sensor.ntc_adc"\n'
            'quantity = "temperature"\n'
            'unit = "degC"\n'
            "scale = 0.05\n"
            "offset = -25.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    anchor_in_res = run.validate_io(
        win,
        input_channel="pwm_raw",
        output_channel="temp_adc",
        channel_map=emberlab.load_channel_map(toml_path),
        anchor="input",
        loop_mode="open_loop",
    )
    assert anchor_in_res.alignment.anchor_channel == "pwm_raw"
    assert anchor_in_res.status == "ready"
    assert anchor_in_res.plant_io_ready is True
    assert hasattr(emberlab, "DeclarationSource")


def _confirmed_ior_map(tmp_path: Path) -> emberlab.ChannelMap:
    """构造含 u（plant_input）、y（measured_output）、r（reference_command）的已确认映射。"""
    toml_path = tmp_path / "confirmed_ior.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n\n'
            "[channels.r]\n"
            'variable = "ctrl.ref"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "reference_command"\n'
        ),
        encoding="utf-8",
    )
    return emberlab.load_channel_map(toml_path)


def test_validate_io_sparse_reference_does_not_truncate_primary_and_dropped_row_attribution(
    tmp_path: Path,
) -> None:
    """稀疏 reference 不得截断 y/u 主数据；主行因 u 失配丢弃时不得把已匹配的 r 标成失配。"""
    import math

    session = emberlab.Session(
        session_id="sess-ref-aux",
        source_id="recording://ref-aux",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    channels = {
        "u": emberlab.Channel(
            channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
        ),
        "y": emberlab.Channel(
            channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
        ),
        "r": emberlab.Channel(
            channel_id="r", name="参考", variable="ctrl.ref", value_type="float64", unit="rad/s"
        ),
    }
    cmap = _confirmed_ior_map(tmp_path)

    # 复现 A：y/u 在 0.0, 0.1, 0.2，r 仅在 0.0 -> 主数据 3 行完整保留，r 后两位置 NaN/invalid
    ds_sparse_ref = emberlab.RecordedDataset(
        dataset_id="sparse-ref",
        source_ref="memory://sparse-ref",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-ref-aux",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=3.0),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=30.0),
                ),
            ),
        ),
    )
    run_a = emberlab.create_run(emberlab.RecordingSource(ds_sparse_ref), name="sparse-ref")
    res_a = run_a.validate_io(
        run_a.freeze_window(),
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert res_a.timestamps.tolist() == pytest.approx([0.0, 0.1, 0.2])
    assert res_a.output.raw_values == (1.0, 2.0, 3.0)
    assert res_a.actual_input is not None
    assert res_a.actual_input.raw_values == (10.0, 20.0, 30.0)
    assert res_a.reference is not None
    assert res_a.reference.raw_values == (5.0, None, None)
    assert res_a.reference.valid_mask.tolist() == [True, False, False]
    assert math.isnan(float(res_a.reference.physical_values[1]))
    assert math.isnan(float(res_a.reference.physical_values[2]))
    assert res_a.alignment.matched_count == 3
    assert res_a.alignment.dropped_count == 0
    assert res_a.alignment.dropped_row_count == 0
    assert [(m.reason, m.channel_ids, m.start_time) for m in res_a.missing_intervals] == [
        ("unmatched_alignment", ("r",), pytest.approx(0.1)),
        ("unmatched_alignment", ("r",), pytest.approx(0.2)),
    ]

    # 复现 B：y/r 在 0.0, 0.1, 0.2，u 仅在 0.1 -> 0.0 与 0.2 行因 u 失配被丢弃，r 不得标成失配
    ds_u_sparse = emberlab.RecordedDataset(
        dataset_id="u-sparse",
        source_ref="memory://u-sparse",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-ref-aux",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="r", timestamp=0.1, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=3.0),
                    emberlab.Sample(channel_id="r", timestamp=0.2, value=5.0),
                ),
            ),
        ),
    )
    run_b = emberlab.create_run(emberlab.RecordingSource(ds_u_sparse), name="u-sparse")
    res_b = run_b.validate_io(
        run_b.freeze_window(),
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert res_b.timestamps.tolist() == pytest.approx([0.1])
    assert res_b.alignment.matched_count == 1
    assert res_b.alignment.dropped_row_count == 2
    assert res_b.alignment.dropped_count == 4
    # 单样本 matched_count < 2 必须降级，不能报告 ready
    assert res_b.status == "degraded"
    assert res_b.plant_io_ready is False
    assert "insufficient_aligned_samples" in res_b.degradation_reasons

    unmatched_b = [m for m in res_b.missing_intervals if m.reason == "unmatched_alignment"]
    row_dropped_b = [m for m in res_b.missing_intervals if m.reason == "row_dropped"]
    assert [(m.channel_ids, m.start_time) for m in unmatched_b] == [
        (("u",), pytest.approx(0.0)),
        (("u",), pytest.approx(0.2)),
    ]
    assert sorted((m.channel_ids, round(m.start_time or 0.0, 4)) for m in row_dropped_b) == [
        (("r",), 0.0),
        (("r",), 0.2),
        (("y",), 0.0),
        (("y",), 0.2),
    ]


def test_validate_io_backfills_omitted_toml_unit_and_quantity_from_window_channel(
    tmp_path: Path,
) -> None:
    """TOML 命中但省略 unit/quantity 时应从窗口回填；冲突仍降级；双方均为 None 才报未知单位。"""
    session = emberlab.Session(
        session_id="sess-backfill",
        source_id="recording://backfill",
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
        quantity="voltage",
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        quantity="angular_velocity",
    )
    ds = emberlab.RecordedDataset(
        dataset_id="backfill",
        source_ref="memory://backfill",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-backfill",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=4.0),
                ),
            ),
        ),
    )

    # TOML 省略 unit 与 quantity，仅确认角色与状态 -> 应从窗口 Channel 回填
    omit_toml = tmp_path / "omit_unit_qty.toml"
    omit_toml.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n'
        ),
        encoding="utf-8",
    )
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="backfill-check")
    res = run.validate_io(
        run.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=emberlab.load_channel_map(omit_toml),
        loop_mode="open_loop",
    )
    assert res.status == "ready"
    assert res.plant_io_ready is True
    assert res.actual_input is not None
    assert res.actual_input.unit == "V"
    assert res.actual_input.quantity == "voltage"
    assert res.output.unit == "rad/s"
    assert res.output.quantity == "angular_velocity"


def test_validate_io_isolates_discontinuity_timestamps_bad_ts_and_gaps_per_segment_on_clock_reset(
    tmp_path: Path,
) -> None:
    """时钟重置导致多段重叠时间轴时，断点时间戳、bad_ts 与段内缺口必须严格按段隔离。"""
    session = emberlab.Session(
        session_id="sess-clk-reset",
        source_id="recording://clk-reset",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ch_u = emberlab.Channel(
        channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
    )
    ch_y = emberlab.Channel(
        channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
    )
    cmap = _confirmed_io_map(tmp_path)

    # 场景 1：seg1 断点时间戳 0.05 与 seg0 区间 (0.0, 0.1) 重叠，不得阻塞 seg0 的 linear 与 nearest
    ds_overlap = emberlab.RecordedDataset(
        dataset_id="clk-overlap",
        source_ref="memory://clk-overlap",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-clk-reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=0.06, value=6.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=10.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-clk-reset",
                discontinuous=True,
                boundary_reason="clock_reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.05, value=50.0),
                    emberlab.Sample(channel_id="y", timestamp=0.05, value=500.0),
                    emberlab.Sample(channel_id="u", timestamp=0.15, value=60.0),
                    emberlab.Sample(channel_id="y", timestamp=0.15, value=600.0),
                ),
            ),
        ),
    )
    run_ov = emberlab.create_run(emberlab.RecordingSource(ds_overlap), name="clk-overlap")
    win_ov = run_ov.freeze_window()
    lin_ov = run_ov.validate_io(
        win_ov,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert lin_ov.alignment.interpolated_count == 1
    assert lin_ov.actual_input is not None
    # 找到 seg0 的 y=6.0（t=0.06）对应线性插值结果 1.6
    idx_06 = lin_ov.output.raw_values.index(6.0)
    assert float(lin_ov.actual_input.physical_values[idx_06]) == pytest.approx(1.6)
    assert bool(lin_ov.actual_input.interpolated_mask[idx_06]) is True

    near_ov = run_ov.validate_io(
        win_ov,
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="nearest",
        tolerance=0.05,
        loop_mode="open_loop",
    )
    assert near_ov.actual_input is not None
    idx_near_06 = near_ov.output.raw_values.index(6.0)
    # 必须匹配 seg0 的 u@0.1（2.0），不得跨段匹配 seg1 的 u@0.05（50.0）
    assert near_ov.actual_input.raw_values[idx_near_06] == pytest.approx(2.0)

    # 场景 2：seg1 的显式 missing 样本不得阻塞 seg0 同时间戳的线性插值
    ds_bad_seg = emberlab.RecordedDataset(
        dataset_id="bad-seg",
        source_ref="memory://bad-seg",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-clk-reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=20.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=10.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-clk-reset",
                discontinuous=True,
                boundary_reason="reset",
                samples=(),
            ),
            emberlab.Batch(
                batch_seq=3,
                session_id="sess-clk-reset",
                samples=(
                    emberlab.Sample(
                        channel_id="u", timestamp=0.5, value=None, valid=False, missing=True
                    ),
                ),
            ),
        ),
    )
    run_bad = emberlab.create_run(emberlab.RecordingSource(ds_bad_seg), name="bad-seg")
    res_bad = run_bad.validate_io(
        run_bad.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert res_bad.timestamps.tolist() == pytest.approx([0.0, 0.5, 1.0])
    assert res_bad.actual_input is not None
    assert res_bad.actual_input.physical_values.tolist() == pytest.approx([10.0, 15.0, 20.0])

    # 场景 3：seg0 0.0->1.0 存在段内缺口，seg1 有交错时间戳 0.5 时仍须报告 seg0 的 timestamp_gap
    ch_u_grid = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=0.0,
        expected_interval=0.5,
    )
    ch_y_grid = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=0.0,
        expected_interval=0.5,
    )
    ds_seg_gap = emberlab.RecordedDataset(
        dataset_id="seg-gap",
        source_ref="memory://seg-gap",
        session=session,
        channels={"u": ch_u_grid, "y": ch_y_grid},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-clk-reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=2.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-clk-reset",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.5, value=9.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=9.0),
                ),
            ),
        ),
    )
    run_gap = emberlab.create_run(emberlab.RecordingSource(ds_seg_gap), name="seg-gap")
    res_gap = run_gap.validate_io(
        run_gap.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    seg_gaps = [m for m in res_gap.missing_intervals if m.reason == "timestamp_gap"]
    assert sorted((m.channel_ids, m.start_time, m.end_time, m.missing_count) for m in seg_gaps) == [
        (("u",), pytest.approx(0.0), pytest.approx(1.0), 1),
        (("y",), pytest.approx(0.0), pytest.approx(1.0), 1),
    ]

    # 场景 4：超大整数样本换算溢出时应保留原值并优雅降级，不崩溃
    ds_huge = emberlab.RecordedDataset(
        dataset_id="huge-raw",
        source_ref="memory://huge-raw",
        session=session,
        channels={
            "u": emberlab.Channel(
                channel_id="u", name="输入", variable="ctrl.u", value_type="int64", unit="V"
            ),
            "y": emberlab.Channel(
                channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-clk-reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10**400),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                ),
            ),
        ),
    )
    run_huge = emberlab.create_run(emberlab.RecordingSource(ds_huge), name="huge-raw")
    res_huge = run_huge.validate_io(
        run_huge.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert res_huge.status == "degraded"
    assert "scaling_overflow" in res_huge.degradation_reasons
    assert res_huge.actual_input is not None
    assert res_huge.actual_input.raw_values[0] == 10**400
    assert res_huge.actual_input.valid_mask.tolist() == [False, True]


def test_validate_io_discontinuous_edge_gaps_respect_segment_bounds_last_n_and_grid_phase(
    tmp_path: Path,
) -> None:
    """断点后无样本不得跨断点报尾缺口；last_n 不回溯 observed_since；边界缺口按网格相位计数。"""
    session = emberlab.Session(
        session_id="sess-edge-disc",
        source_id="recording://edge-disc",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    cmap = _confirmed_io_map(tmp_path)

    # 复现 1：时钟跳变，u 仅在 seg0 [0.0, 0.1]，batch2 断点后仅 y 有 [100.0, 100.1]
    ch_u1 = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_y1 = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ds1 = emberlab.RecordedDataset(
        dataset_id="tail-cross-1",
        source_ref="memory://tail-cross-1",
        session=session,
        channels={"u": ch_u1, "y": ch_y1},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-edge-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-edge-disc",
                discontinuous=True,
                boundary_reason="clock_reset",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=100.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=100.1, value=11.0),
                ),
            ),
        ),
    )
    run1 = emberlab.create_run(emberlab.RecordingSource(ds1), name="tail-cross-1")
    res1 = run1.validate_io(
        run1.freeze_window(start_time=0.0, end_time=100.1),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    u_gaps1 = [
        m for m in res1.missing_intervals if m.reason == "timestamp_gap" and m.channel_ids == ("u",)
    ]
    assert u_gaps1 == []

    # 复现 2：前向断点 u 仅在 seg0，断点@5.0 后仅 y 有样本，u 不得报跨断点缺口且保留失配
    ch_u2 = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=0.0,
        expected_interval=0.5,
    )
    ch_y2 = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=0.0,
        expected_interval=0.5,
    )
    ds2 = emberlab.RecordedDataset(
        dataset_id="tail-cross-2",
        source_ref="memory://tail-cross-2",
        session=session,
        channels={"u": ch_u2, "y": ch_y2},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-edge-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.5, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=3.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-edge-disc",
                discontinuous=True,
                boundary_reason="gap",
                samples=(
                    emberlab.Sample(channel_id="y", timestamp=5.0, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=5.5, value=5.5),
                    emberlab.Sample(channel_id="y", timestamp=6.0, value=6.0),
                ),
            ),
        ),
    )
    run2 = emberlab.create_run(emberlab.RecordingSource(ds2), name="tail-cross-2")
    res2 = run2.validate_io(
        run2.freeze_window(end_time=6.0),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert [
        m for m in res2.missing_intervals if m.reason == "timestamp_gap" and m.channel_ids == ("u",)
    ] == []
    u_unmatched2 = [
        m.start_time
        for m in res2.missing_intervals
        if m.reason == "unmatched_alignment" and m.channel_ids == ("u",)
    ]
    assert u_unmatched2 == pytest.approx([5.0, 5.5, 6.0])

    # 复现 3：last_n 窗口叠加 observed_since 与断点，不得报被 last_n 排除的虚假前导缺口
    ds_lastn = emberlab.RecordedDataset(
        dataset_id="lastn-disc",
        source_ref="memory://lastn-disc",
        session=session,
        channels={"u": ch_u2, "y": ch_y2},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-edge-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.5, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=2.0),
                    emberlab.Sample(channel_id="u", timestamp=1.0, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=3.0),
                    emberlab.Sample(channel_id="u", timestamp=1.5, value=4.0),
                    emberlab.Sample(channel_id="y", timestamp=1.5, value=4.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-edge-disc",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=5.0, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=5.0, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=5.5, value=6.0),
                    emberlab.Sample(channel_id="y", timestamp=5.5, value=6.0),
                    emberlab.Sample(channel_id="u", timestamp=6.0, value=7.0),
                    emberlab.Sample(channel_id="y", timestamp=6.0, value=7.0),
                    emberlab.Sample(channel_id="u", timestamp=6.5, value=8.0),
                    emberlab.Sample(channel_id="y", timestamp=6.5, value=8.0),
                ),
            ),
        ),
    )
    run_lastn = emberlab.create_run(emberlab.RecordingSource(ds_lastn), name="lastn-disc")
    res_lastn = run_lastn.validate_io(
        run_lastn.freeze_window(last_n=6),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert [m for m in res_lastn.missing_intervals if m.reason == "timestamp_gap"] == []

    # 复现 4（P3 网格相位 + 后续段起点）：start_time=5.0、首样本 5.5 -> 报 5.0->5.5 count=1
    ds_seg1_lead = emberlab.RecordedDataset(
        dataset_id="seg1-lead",
        source_ref="memory://seg1-lead",
        session=session,
        channels={"u": ch_u2, "y": ch_y2},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-edge-disc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-edge-disc",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=5.5, value=5.0),
                    emberlab.Sample(channel_id="y", timestamp=5.5, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=6.0, value=6.0),
                    emberlab.Sample(channel_id="y", timestamp=6.0, value=6.0),
                ),
            ),
        ),
    )
    run_s1 = emberlab.create_run(emberlab.RecordingSource(ds_seg1_lead), name="seg1-lead")
    res_s1 = run_s1.validate_io(
        run_s1.freeze_window(start_time=5.0, end_time=6.0),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    s1_gaps = [m for m in res_s1.missing_intervals if m.reason == "timestamp_gap"]
    assert sorted((m.channel_ids, m.start_time, m.end_time, m.missing_count) for m in s1_gaps) == [
        (("u",), pytest.approx(5.0), pytest.approx(5.5), 1),
        (("y",), pytest.approx(5.0), pytest.approx(5.5), 1),
    ]


def test_validate_io_dedup_is_segment_scoped_and_preserves_observed_endpoint_unmatched(
    tmp_path: Path,
) -> None:
    """跨段同时间戳显式缺失不得吞掉本段失配；中段缺口端点也不得吞掉端点重复时间戳失配。"""
    session = emberlab.Session(
        session_id="sess-dedup-scope",
        source_id="recording://dedup-scope",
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
    cmap = _confirmed_io_map(tmp_path)

    # 场景 A：seg0 中 y@0.5 缺 u，seg1 中 u@0.5 显式 missing -> 两者均须保留
    ds_cross = emberlab.RecordedDataset(
        dataset_id="dedup-cross",
        source_ref="memory://dedup-cross",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-dedup-scope",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-dedup-scope",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(
                        channel_id="u", timestamp=0.5, value=None, valid=False, missing=True
                    ),
                ),
            ),
        ),
    )
    run_c = emberlab.create_run(emberlab.RecordingSource(ds_cross), name="dedup-cross")
    res_c = run_c.validate_io(
        run_c.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert any(
        m.reason == "unmatched_alignment"
        and m.channel_ids == ("u",)
        and m.start_time == pytest.approx(0.5)
        for m in res_c.missing_intervals
    )
    assert any(
        m.reason == "explicit_missing"
        and m.channel_ids == ("u",)
        and m.start_time == pytest.approx(0.5)
        for m in res_c.missing_intervals
    )

    # 场景 B：u 有中段缺口 0.0->0.2，y 在 0.0 有重复样本 -> u@0.0 失配不得被端点吞掉
    ds_endpt = emberlab.RecordedDataset(
        dataset_id="dedup-endpt",
        source_ref="memory://dedup-endpt",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-dedup-scope",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=11.0),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=20.0),
                ),
            ),
        ),
    )
    run_e = emberlab.create_run(emberlab.RecordingSource(ds_endpt), name="dedup-endpt")
    res_e = run_e.validate_io(
        run_e.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert any(
        m.reason == "unmatched_alignment"
        and m.channel_ids == ("u",)
        and m.start_time == pytest.approx(0.0)
        for m in res_e.missing_intervals
    )
    assert any(
        m.reason == "timestamp_gap"
        and m.channel_ids == ("u",)
        and m.start_time == pytest.approx(0.0)
        and m.end_time == pytest.approx(0.2)
        for m in res_e.missing_intervals
    )


def test_validate_io_auxiliary_reference_metadata_coverage_and_extra_samples_do_not_block_primary(
    tmp_path: Path,
) -> None:
    """可选辅助 reference 的未知单位/未确认/无间隔/高频额外样本不得阻断主 I/O 就绪与覆盖率。"""
    session = emberlab.Session(
        session_id="sess-aux-iso",
        source_id="recording://aux-iso",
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
        quantity="voltage",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        quantity="angular_velocity",
        observed_since=0.0,
        expected_interval=0.1,
    )
    ch_r = emberlab.Channel(
        channel_id="r",
        name="参考",
        variable="ctrl.ref",
        value_type="float64",
        unit=None,
    )
    ds = emberlab.RecordedDataset(
        dataset_id="aux-iso",
        source_ref="memory://aux-iso",
        session=session,
        channels={"u": ch_u, "y": ch_y, "r": ch_r},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-aux-iso",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=5.0),
                    emberlab.Sample(channel_id="r", timestamp=0.05, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="r", timestamp=0.1, value=5.0),
                ),
            ),
        ),
    )
    toml_path = tmp_path / "aux_iso.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n\n'
            "[channels.r]\n"
            'variable = "ctrl.ref"\n'
            'confirmation_status = "unconfirmed"\n'
            'role = "reference_command"\n'
        ),
        encoding="utf-8",
    )
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="aux-iso")
    res = run.validate_io(
        run.freeze_window(),
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=emberlab.load_channel_map(toml_path),
        alignment="exact",
        loop_mode="open_loop",
    )
    assert res.status == "ready"
    assert res.plant_io_ready is True
    assert res.degradation_reasons == ()
    assert res.coverage_computable is True
    assert res.coverage == pytest.approx(1.0)
    assert res.valid_fraction == pytest.approx(1.0)
    assert res.alignment.dropped_count == 0
    assert res.alignment.auxiliary_unmatched_count == 1
    assert any("r" in msg and "单位" in msg for msg in res.limitations)
    assert any("r" in msg and "确认" in msg for msg in res.limitations)
    assert any("r" in msg and "额外" in msg for msg in res.limitations)


def test_validate_io_huge_int_on_float64_channel_freezes_and_degrades_gracefully(
    tmp_path: Path,
) -> None:
    """float64 通道携带超大整数样本时，freeze_window 与 validate_io 均不得抛 OverflowError。"""
    session = emberlab.Session(
        session_id="sess-f64-huge",
        source_id="recording://f64-huge",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ds = emberlab.RecordedDataset(
        dataset_id="f64-huge",
        source_ref="memory://f64-huge",
        session=session,
        channels={
            "u": emberlab.Channel(
                channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
            ),
            "y": emberlab.Channel(
                channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-f64-huge",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=10**400),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                ),
            ),
        ),
    )
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="f64-huge")
    win = run.freeze_window()
    res = run.validate_io(
        win,
        input_channel="u",
        output_channel="y",
        channel_map=_confirmed_io_map(tmp_path),
        loop_mode="open_loop",
    )
    assert res.status == "degraded"
    assert "scaling_overflow" in res.degradation_reasons
    assert "invalid" in res.quality_flags
    assert "valid" not in res.quality_flags
    assert res.valid_fraction == pytest.approx(1.0)
    assert res.physical_valid_fraction == pytest.approx(0.75)
    assert res.actual_input is not None
    assert res.actual_input.raw_values[0] == 10**400
    assert res.actual_input.valid_mask.tolist() == [False, True]


def test_validate_io_auxiliary_reference_overflow_and_interpolation_are_isolated_from_primary(
    tmp_path: Path,
) -> None:
    """辅助参考的直接溢出与线性插值溢出不阻断主 I/O；仅参考模式溢出仍降级；插值计数分主辅。"""
    session = emberlab.Session(
        session_id="sess-aux-ovf",
        source_id="recording://aux-ovf",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    channels = {
        "u": emberlab.Channel(
            channel_id="u",
            name="输入",
            variable="ctrl.u",
            value_type="float64",
            unit="V",
            quantity="voltage",
            observed_since=0.0,
            expected_interval=0.1,
        ),
        "y": emberlab.Channel(
            channel_id="y",
            name="输出",
            variable="sensor.y",
            value_type="float64",
            unit="rad/s",
            quantity="angular_velocity",
            observed_since=0.0,
            expected_interval=0.1,
        ),
        "r": emberlab.Channel(
            channel_id="r",
            name="参考",
            variable="ctrl.ref",
            value_type="float64",
            unit="rad/s",
            quantity="angular_velocity",
        ),
    }
    toml_path = tmp_path / "ref_scale2.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'quantity = "voltage"\n'
            'unit = "V"\n'
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n\n'
            "[channels.r]\n"
            'variable = "ctrl.ref"\n'
            'quantity = "angular_velocity"\n'
            'unit = "rad/s"\n'
            "scale = 2.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "reference_command"\n'
        ),
        encoding="utf-8",
    )
    cmap = emberlab.load_channel_map(toml_path)

    # 场景 1：直接匹配时 r@0.0 = 1e308 * 2.0 溢出 -> 主 I/O 仍 ready，r 标无效并记录限制
    ds_direct = emberlab.RecordedDataset(
        dataset_id="aux-direct-ovf",
        source_ref="memory://aux-direct-ovf",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-aux-ovf",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=1e308),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="r", timestamp=0.1, value=5.0),
                ),
            ),
        ),
    )
    run_d = emberlab.create_run(emberlab.RecordingSource(ds_direct), name="aux-direct-ovf")
    win_d = run_d.freeze_window()
    res_d = run_d.validate_io(
        win_d,
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert res_d.status == "ready"
    assert res_d.plant_io_ready is True
    assert res_d.degradation_reasons == ()
    assert res_d.quality_flags == ("valid",)
    assert res_d.reference is not None
    assert res_d.reference.valid_mask.tolist() == [False, True]
    assert res_d.reference.raw_values == (1e308, 5.0)
    assert any("参考" in msg and "溢出" in msg for msg in res_d.limitations)

    # 仅参考输入模式下同样数据仍降级并含 scaling_overflow
    res_ref_only = run_d.validate_io(
        win_d,
        output_channel="y",
        reference_channel="r",
        channel_map=cmap,
        alignment="exact",
        loop_mode="open_loop",
    )
    assert res_ref_only.status == "degraded"
    assert "scaling_overflow" in res_ref_only.degradation_reasons

    # 场景 2：线性插值时 r 左端点 1e308 * 2.0 溢出 -> 主 I/O 仍 ready
    ds_lin_ovf = emberlab.RecordedDataset(
        dataset_id="aux-lin-ovf",
        source_ref="memory://aux-lin-ovf",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-aux-ovf",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=1e308),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=30.0),
                    emberlab.Sample(channel_id="r", timestamp=0.2, value=5.0),
                ),
            ),
        ),
    )
    run_lo = emberlab.create_run(emberlab.RecordingSource(ds_lin_ovf), name="aux-lin-ovf")
    res_lo = run_lo.validate_io(
        run_lo.freeze_window(),
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=cmap,
        alignment="linear",
        loop_mode="open_loop",
    )
    assert res_lo.status == "ready"
    assert res_lo.plant_io_ready is True
    assert res_lo.reference is not None
    assert res_lo.reference.valid_mask.tolist() == [False, False, True]
    assert any(
        m.reason == "scaling_overflow" and m.channel_ids == ("r",)
        for m in res_lo.missing_intervals
    )

    # 场景 3：仅辅助参考通道线性插值 -> interpolated_count==0，auxiliary_interpolated_count==1
    ds_lin_ref = emberlab.RecordedDataset(
        dataset_id="aux-lin-interp",
        source_ref="memory://aux-lin-interp",
        session=session,
        channels=channels,
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-aux-ovf",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=10.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=20.0),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=30.0),
                    emberlab.Sample(channel_id="r", timestamp=0.2, value=7.0),
                ),
            ),
        ),
    )
    run_li = emberlab.create_run(emberlab.RecordingSource(ds_lin_ref), name="aux-lin-interp")
    res_li = run_li.validate_io(
        run_li.freeze_window(),
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=_confirmed_ior_map(tmp_path),
        alignment="linear",
        loop_mode="open_loop",
    )
    assert res_li.alignment.interpolated_count == 0
    assert res_li.alignment.auxiliary_interpolated_count == 1
    assert res_li.output.interpolated_mask.tolist() == [False, False, False]
    assert res_li.actual_input is not None
    assert res_li.actual_input.interpolated_mask.tolist() == [False, False, False]
    assert res_li.reference is not None
    assert res_li.reference.interpolated_mask.tolist() == [False, True, False]
    assert any("辅助参考通道" in msg and "插值点" in msg for msg in res_li.limitations)


def test_validate_io_discontinuous_leading_gap_matches_grid_phase_without_observed_since(
    tmp_path: Path,
) -> None:
    """observed_since=None 时，断点窗口前导缺口网格相位须与无断点路径完全一致。"""
    session = emberlab.Session(
        session_id="sess-phase",
        source_id="recording://phase",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    cmap = _confirmed_io_map(tmp_path)

    # 场景 1：start_time=0.0，interval=0.2，首样本 0.35/0.55，obs=None -> 仅缺 1 槽（0.15->0.35）
    ch_u = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=None,
        expected_interval=0.2,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=None,
        expected_interval=0.2,
    )
    b1 = emberlab.Batch(
        batch_seq=1,
        session_id="sess-phase",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=0.35, value=1.0),
            emberlab.Sample(channel_id="y", timestamp=0.35, value=1.0),
            emberlab.Sample(channel_id="u", timestamp=0.55, value=2.0),
            emberlab.Sample(channel_id="y", timestamp=0.55, value=2.0),
        ),
    )
    b2 = emberlab.Batch(
        batch_seq=2,
        session_id="sess-phase",
        discontinuous=True,
        boundary_reason="reset",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=3.0, value=3.0),
            emberlab.Sample(channel_id="y", timestamp=3.0, value=3.0),
            emberlab.Sample(channel_id="u", timestamp=3.2, value=4.0),
            emberlab.Sample(channel_id="y", timestamp=3.2, value=4.0),
        ),
    )
    ds_disc = emberlab.RecordedDataset(
        dataset_id="phase-disc",
        source_ref="memory://phase-disc",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(b1, b2),
    )
    run_disc = emberlab.create_run(emberlab.RecordingSource(ds_disc), name="phase-disc")
    res_disc = run_disc.validate_io(
        run_disc.freeze_window(start_time=0.0, end_time=3.3),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    u_gaps = [
        (m.start_time, m.end_time, m.missing_count)
        for m in res_disc.missing_intervals
        if m.reason == "timestamp_gap" and m.channel_ids == ("u",)
    ]
    assert u_gaps == [(pytest.approx(0.15), pytest.approx(0.35), 1)]

    # 无断点对照：相同首段样本的前导缺口完全一致
    ds_nodisc = emberlab.RecordedDataset(
        dataset_id="phase-nodisc",
        source_ref="memory://phase-nodisc",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(b1,),
    )
    run_nd = emberlab.create_run(emberlab.RecordingSource(ds_nodisc), name="phase-nodisc")
    res_nd = run_nd.validate_io(
        run_nd.freeze_window(start_time=0.0, end_time=0.55),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    u_gaps_nd = [
        (m.start_time, m.end_time, m.missing_count)
        for m in res_nd.missing_intervals
        if m.reason == "timestamp_gap" and m.channel_ids == ("u",)
    ]
    assert u_gaps_nd == u_gaps

    # 场景 2：不应报前导缺口（start_time=0.0，interval=0.5，首样本 0.3，obs=None）
    ch_u5 = emberlab.Channel(
        channel_id="u",
        name="输入",
        variable="ctrl.u",
        value_type="float64",
        unit="V",
        observed_since=None,
        expected_interval=0.5,
    )
    ch_y5 = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        observed_since=None,
        expected_interval=0.5,
    )
    ds_nolead = emberlab.RecordedDataset(
        dataset_id="phase-nolead",
        source_ref="memory://phase-nolead",
        session=session,
        channels={"u": ch_u5, "y": ch_y5},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-phase",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.3, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.3, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=1.3, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=1.3, value=2.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-phase",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=5.0, value=3.0),
                    emberlab.Sample(channel_id="y", timestamp=5.0, value=3.0),
                    emberlab.Sample(channel_id="u", timestamp=5.5, value=4.0),
                    emberlab.Sample(channel_id="y", timestamp=5.5, value=4.0),
                ),
            ),
        ),
    )
    run_nl = emberlab.create_run(emberlab.RecordingSource(ds_nolead), name="phase-nolead")
    res_nl = run_nl.validate_io(
        run_nl.freeze_window(start_time=0.0, end_time=6.0),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    u_gaps_nl = [
        (m.start_time, m.end_time, m.missing_count)
        for m in res_nl.missing_intervals
        if m.reason == "timestamp_gap" and m.channel_ids == ("u",)
    ]
    # 无前导缺口，仅中段 0.3->1.3 (1) 与末段尾缺口 5.5->6.0 (1)
    assert u_gaps_nl == [
        (pytest.approx(0.3), pytest.approx(1.3), 1),
        (pytest.approx(5.5), pytest.approx(6.0), 1),
    ]


def test_validate_io_out_of_order_batches_reference_only_diagnostics_and_cross_seg_invalid(
    tmp_path: Path,
) -> None:
    """乱序到达断点批次不跨段误报缺口；仅参考/非法输入+参考诊断一致；跨段 invalid 与端点保真。"""
    session = emberlab.Session(
        session_id="sess-r4-misc",
        source_id="recording://r4-misc",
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
    cmap = _confirmed_io_map(tmp_path)

    # 1. 乱序到达批次 [2(discontinuous), 1] 不得归入同段产生 998 槽伪缺口
    ds_ooo = emberlab.RecordedDataset(
        dataset_id="ooo-batches",
        source_ref="memory://ooo-batches",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-r4-misc",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=100.0, value=10.0),
                    emberlab.Sample(channel_id="y", timestamp=100.0, value=10.0),
                    emberlab.Sample(channel_id="u", timestamp=100.1, value=11.0),
                    emberlab.Sample(channel_id="y", timestamp=100.1, value=11.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-r4-misc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                ),
            ),
        ),
    )
    run_ooo = emberlab.create_run(emberlab.RecordingSource(ds_ooo), name="ooo-batches")
    res_ooo = run_ooo.validate_io(
        run_ooo.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    assert [m for m in res_ooo.missing_intervals if m.reason == "timestamp_gap"] == []
    assert any("乱序" in msg for msg in res_ooo.limitations)

    # 2. 仅参考输入且参考未确认/未知单位时，limitations 不得自相矛盾地写“未阻断主输入输出就绪判定”
    ch_r = emberlab.Channel(
        channel_id="r", name="参考", variable="ctrl.ref", value_type="float64", unit=None
    )
    ds_ref = emberlab.RecordedDataset(
        dataset_id="ref-diag",
        source_ref="memory://ref-diag",
        session=session,
        channels={"u": ch_u, "y": ch_y, "r": ch_r},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-r4-misc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="r", timestamp=0.0, value=5.0),
                    emberlab.Sample(channel_id="u", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.1, value=2.0),
                    emberlab.Sample(channel_id="r", timestamp=0.1, value=5.0),
                ),
            ),
        ),
    )
    ref_toml = tmp_path / "ref_unconf.toml"
    ref_toml.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'unit = "V"\n'
            'confirmation_status = "confirmed"\n'
            'role = "unknown"\n\n'
            "[channels.y]\n"
            'variable = "sensor.y"\n'
            'unit = "rad/s"\n'
            'confirmation_status = "confirmed"\n'
            'role = "measured_output"\n\n'
            "[channels.r]\n"
            'variable = "ctrl.ref"\n'
            'confirmation_status = "unconfirmed"\n'
            'role = "reference_command"\n'
        ),
        encoding="utf-8",
    )
    cmap_ref = emberlab.load_channel_map(ref_toml)
    run_ref = emberlab.create_run(emberlab.RecordingSource(ds_ref), name="ref-diag")
    win_ref = run_ref.freeze_window()

    res_ro = run_ref.validate_io(
        win_ref,
        output_channel="y",
        reference_channel="r",
        channel_map=cmap_ref,
        loop_mode="closed_loop",
    )
    assert "unknown_unit" in res_ro.degradation_reasons
    assert "unconfirmed_channel_declaration" in res_ro.degradation_reasons
    assert all("未阻断" not in msg for msg in res_ro.limitations)

    # 非法输入角色 + 合法参考通道在闭环下须包含 reference_only_input 与闭环提示
    res_inv_u = run_ref.validate_io(
        win_ref,
        input_channel="u",
        output_channel="y",
        reference_channel="r",
        channel_map=cmap_ref,
        loop_mode="closed_loop",
    )
    assert res_inv_u.reference_only is True
    assert "invalid_input_role" in res_inv_u.degradation_reasons
    assert "reference_only_input" in res_inv_u.degradation_reasons
    assert any("闭环" in msg for msg in res_inv_u.limitations)

    # 3. 跨段 invalid_sample 与断点路径段内缺口端点重复时间戳均不得被吞掉
    ds_inv_cross = emberlab.RecordedDataset(
        dataset_id="inv-cross",
        source_ref="memory://inv-cross",
        session=session,
        channels={"u": ch_u, "y": ch_y},
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-r4-misc",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.0),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=1.5),
                    emberlab.Sample(channel_id="u", timestamp=0.2, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.2, value=2.0),
                    emberlab.Sample(channel_id="y", timestamp=0.5, value=5.0),
                ),
            ),
            emberlab.Batch(
                batch_seq=2,
                session_id="sess-r4-misc",
                discontinuous=True,
                boundary_reason="reset",
                samples=(
                    emberlab.Sample(
                        channel_id="u", timestamp=0.5, value=-1.0, valid=False, missing=False
                    ),
                ),
            ),
        ),
    )
    run_ic = emberlab.create_run(emberlab.RecordingSource(ds_inv_cross), name="inv-cross")
    res_ic = run_ic.validate_io(
        run_ic.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        loop_mode="open_loop",
    )
    u_unmatched = [
        m.start_time
        for m in res_ic.missing_intervals
        if m.reason == "unmatched_alignment" and m.channel_ids == ("u",)
    ]
    assert pytest.approx(0.0) in u_unmatched
    assert pytest.approx(0.5) in u_unmatched
    assert any(
        m.reason == "invalid_sample"
        and m.channel_ids == ("u",)
        and m.start_time == pytest.approx(0.5)
        for m in res_ic.missing_intervals
    )


def test_validate_io_out_of_order_empty_discontinuity_permutations_and_out_of_range_counterexample(
    tmp_path: Path,
) -> None:
    """乱序到达的空断点须按逻辑 batch_seq 范围收集：范围内全排列均隔离，范围外不误降级。"""
    import itertools

    session = emberlab.Session(
        session_id="sess-ooo-empty",
        source_id="recording://ooo-empty",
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
        expected_interval=1.0,
    )
    ch_y = emberlab.Channel(
        channel_id="y",
        name="输出",
        variable="sensor.y",
        value_type="float64",
        unit="rad/s",
        expected_interval=1.0,
    )
    cmap = _confirmed_io_map(tmp_path)

    b1 = emberlab.Batch(
        batch_seq=1,
        session_id="sess-ooo-empty",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
            emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
            emberlab.Sample(channel_id="y", timestamp=1.0, value=1.0),
        ),
    )
    b2 = emberlab.Batch(
        batch_seq=2,
        session_id="sess-ooo-empty",
        discontinuous=True,
        boundary_reason="reset",
        samples=(),
    )
    b3 = emberlab.Batch(
        batch_seq=3,
        session_id="sess-ooo-empty",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=2.0, value=30.0),
            emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
        ),
    )

    # 6 种到达排列 × 3 种窗口（无界、时间限定、last_n）均须捕获 batch 2 断点且不跨段插值
    for perm in itertools.permutations((b1, b2, b3)):
        ds = emberlab.RecordedDataset(
            dataset_id="ooo-perm",
            source_ref="memory://ooo-perm",
            session=session,
            channels={"u": ch_u, "y": ch_y},
            batches=perm,
        )
        run = emberlab.create_run(emberlab.RecordingSource(ds), name="ooo-perm")
        for win_kw in ({}, {"start_time": 0.0, "end_time": 2.0}, {"last_n": 3}):
            win = run.freeze_window(**win_kw)
            res = run.validate_io(
                win,
                input_channel="u",
                output_channel="y",
                channel_map=cmap,
                alignment="linear",
                max_gap=3.0,
                loop_mode="open_loop",
            )
            assert set(win.spanned_batch_seqs) == {1, 2, 3}
            assert [b.batch_seq for b in win.boundaries] == [2]
            assert res.status == "degraded"
            assert res.plant_io_ready is False
            assert res.actual_input is not None
            assert res.actual_input.physical_values.tolist() == pytest.approx([10.0, 30.0])
            assert res.actual_input.interpolated_mask.tolist() == [False, False]

    # exact/nearest/linear 正例 [1,3,2] 不跨断点，反例 [1,4,3]/[1,3,4] 不因范围外空断点误降级
    b4 = emberlab.Batch(
        batch_seq=4,
        session_id="sess-ooo-empty",
        discontinuous=True,
        boundary_reason="unrelated",
        samples=(),
    )
    cases = (
        (
            "exact",
            1.0,
            {},
            (
                emberlab.Sample(channel_id="u", timestamp=1.0, value=30.0),
                emberlab.Sample(channel_id="u", timestamp=2.0, value=40.0),
                emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
            ),
            [10.0, 40.0],
            [10.0, 30.0, 40.0],
        ),
        (
            "nearest",
            1.75,
            {"tolerance": 0.5},
            (
                emberlab.Sample(channel_id="u", timestamp=2.0, value=30.0),
                emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
            ),
            [10.0, 30.0],
            [10.0, 30.0, 30.0],
        ),
        (
            "linear",
            1.0,
            {"max_gap": 3.0},
            (
                emberlab.Sample(channel_id="u", timestamp=2.0, value=30.0),
                emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
            ),
            [10.0, 30.0],
            [10.0, 20.0, 30.0],
        ),
    )
    for method, y_mid_ts, extra_kw, c_samples, exp_disc, exp_clean in cases:
        ba = emberlab.Batch(
            batch_seq=1,
            session_id="sess-ooo-empty",
            samples=(
                emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
                emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                emberlab.Sample(channel_id="y", timestamp=y_mid_ts, value=1.0),
            ),
        )
        bc = emberlab.Batch(batch_seq=3, session_id="sess-ooo-empty", samples=c_samples)

        for disc_order in ((ba, b2, bc), (ba, bc, b2)):
            ds_d = emberlab.RecordedDataset(
                dataset_id=f"ooo-{method}-d",
                source_ref="memory://ooo-d",
                session=session,
                channels={"u": ch_u, "y": ch_y},
                batches=disc_order,
            )
            run_d = emberlab.create_run(emberlab.RecordingSource(ds_d), name="ooo-d")
            res_d = run_d.validate_io(
                run_d.freeze_window(start_time=0.0, end_time=2.0),
                input_channel="u",
                output_channel="y",
                channel_map=cmap,
                alignment=method,  # type: ignore[arg-type]
                loop_mode="open_loop",
                **extra_kw,
            )
            assert res_d.status == "degraded"
            assert res_d.plant_io_ready is False
            assert res_d.actual_input is not None
            assert res_d.actual_input.physical_values.tolist() == pytest.approx(exp_disc)

        for clean_order in ((ba, b4, bc), (ba, bc, b4)):
            ds_c = emberlab.RecordedDataset(
                dataset_id=f"ooo-{method}-c",
                source_ref="memory://ooo-c",
                session=session,
                channels={"u": ch_u, "y": ch_y},
                batches=clean_order,
            )
            run_c = emberlab.create_run(emberlab.RecordingSource(ds_c), name="ooo-c")
            win_c = run_c.freeze_window(start_time=0.0, end_time=2.0)
            res_c = run_c.validate_io(
                win_c,
                input_channel="u",
                output_channel="y",
                channel_map=cmap,
                alignment=method,  # type: ignore[arg-type]
                loop_mode="open_loop",
                **extra_kw,
            )
            assert win_c.boundaries == ()
            assert win_c.spanned_batch_seqs == (1, 3)
            assert res_c.status == "ready"
            assert res_c.plant_io_ready is True
            assert res_c.actual_input is not None
            assert res_c.actual_input.physical_values.tolist() == pytest.approx(exp_clean)


def test_validate_io_retains_explicit_session_boundary_for_absent_batch_in_logical_seq_span(
    tmp_path: Path,
) -> None:
    """显式会话断点指向缺失批次时，限定窗口须按逻辑序号范围保留断点且不伪造收到批次。"""
    ch_u = emberlab.Channel(
        channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
    )
    ch_y = emberlab.Channel(
        channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
    )
    cmap = _confirmed_io_map(tmp_path)

    ba = emberlab.Batch(
        batch_seq=1,
        session_id="sess-absent-b",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=0.0, value=10.0),
            emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
            emberlab.Sample(channel_id="y", timestamp=1.0, value=1.0),
        ),
    )
    bc = emberlab.Batch(
        batch_seq=3,
        session_id="sess-absent-b",
        samples=(
            emberlab.Sample(channel_id="u", timestamp=2.0, value=30.0),
            emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
        ),
    )

    # 正例：batch 2 缺失，但会话边界声明 batch_seq=2 断点 -> 所有窗口与到达顺序均须隔离
    sess_absent = emberlab.Session(
        session_id="sess-absent-b",
        source_id="recording://absent-b",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=(
            emberlab.SessionBoundary(kind="discontinuous", batch_seq=2, reason="reset"),
        ),
    )
    for order in ((ba, bc), (bc, ba)):
        ds = emberlab.RecordedDataset(
            dataset_id="absent-b",
            source_ref="memory://absent-b",
            session=sess_absent,
            channels={"u": ch_u, "y": ch_y},
            batches=order,
        )
        run = emberlab.create_run(emberlab.RecordingSource(ds), name="absent-b")
        expected_seqs = tuple(b.batch_seq for b in order)
        for win_kw in ({}, {"start_time": 0.0, "end_time": 2.0}, {"last_n": 3}):
            win = run.freeze_window(**win_kw)
            res = run.validate_io(
                win,
                input_channel="u",
                output_channel="y",
                channel_map=cmap,
                alignment="linear",
                max_gap=3.0,
                loop_mode="open_loop",
            )
            assert win.batch_seqs == expected_seqs
            assert win.spanned_batch_seqs == expected_seqs
            assert [b.batch_seq for b in win.boundaries] == [2]
            assert res.status == "degraded"
            assert res.plant_io_ready is False
            assert res.actual_input is not None
            assert res.actual_input.physical_values.tolist() == pytest.approx([10.0, 30.0])

    # 对照：范围外会话断点 batch_seq=4 在限定窗口不误降级，在无界窗口仍保留降级
    sess_outside = emberlab.Session(
        session_id="sess-absent-b",
        source_id="recording://outside-b",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
        boundaries=(
            emberlab.SessionBoundary(kind="discontinuous", batch_seq=4, reason="after_window"),
        ),
    )
    ds_out = emberlab.RecordedDataset(
        dataset_id="outside-b",
        source_ref="memory://outside-b",
        session=sess_outside,
        channels={"u": ch_u, "y": ch_y},
        batches=(ba, bc),
    )
    run_out = emberlab.create_run(emberlab.RecordingSource(ds_out), name="outside-b")
    for win_kw in ({"start_time": 0.0, "end_time": 2.0}, {"last_n": 3}):
        win_o = run_out.freeze_window(**win_kw)
        res_o = run_out.validate_io(
            win_o,
            input_channel="u",
            output_channel="y",
            channel_map=cmap,
            alignment="linear",
            max_gap=3.0,
            loop_mode="open_loop",
        )
        assert win_o.boundaries == ()
        assert res_o.status == "ready"
        assert res_o.plant_io_ready is True
        assert res_o.actual_input is not None
        assert res_o.actual_input.physical_values.tolist() == pytest.approx([10.0, 20.0, 30.0])

    res_unbounded = run_out.validate_io(
        run_out.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=cmap,
        alignment="linear",
        max_gap=3.0,
        loop_mode="open_loop",
    )
    assert res_unbounded.status == "degraded"
    assert res_unbounded.plant_io_ready is False


@pytest.mark.parametrize(
    ("left_val", "right_val", "expected_mid"),
    [
        (1e308, -1e308, 0.0),
        (-1e308, 1e308, 0.0),
        (1e308, 1e308, 1e308),
    ],
)
def test_validate_io_linear_interpolation_avoids_opposite_sign_overflow(
    tmp_path: Path,
    left_val: float,
    right_val: float,
    expected_mid: float,
) -> None:
    """有限异号与同号大数端点的线性插值不得在中间差值溢出为 inf，序列化结果应为有限值。"""
    session = emberlab.Session(
        session_id="sess-lin-huge",
        source_id="recording://lin-huge",
        source_kind="recording",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="closed",
    )
    ds = emberlab.RecordedDataset(
        dataset_id="lin-huge",
        source_ref="memory://lin-huge",
        session=session,
        channels={
            "u": emberlab.Channel(
                channel_id="u", name="输入", variable="ctrl.u", value_type="float64", unit="V"
            ),
            "y": emberlab.Channel(
                channel_id="y", name="输出", variable="sensor.y", value_type="float64", unit="rad/s"
            ),
        },
        batches=(
            emberlab.Batch(
                batch_seq=1,
                session_id="sess-lin-huge",
                samples=(
                    emberlab.Sample(channel_id="u", timestamp=0.0, value=left_val),
                    emberlab.Sample(channel_id="y", timestamp=0.0, value=0.0),
                    emberlab.Sample(channel_id="y", timestamp=1.0, value=1.0),
                    emberlab.Sample(channel_id="u", timestamp=2.0, value=right_val),
                    emberlab.Sample(channel_id="y", timestamp=2.0, value=2.0),
                ),
            ),
        ),
    )
    run = emberlab.create_run(emberlab.RecordingSource(ds), name="lin-huge")
    res = run.validate_io(
        run.freeze_window(),
        input_channel="u",
        output_channel="y",
        channel_map=_confirmed_io_map(tmp_path),
        alignment="linear",
        max_gap=3.0,
        loop_mode="open_loop",
    )
    assert res.status == "ready"
    assert res.plant_io_ready is True
    assert res.quality_flags == ("valid",)
    assert res.physical_valid_fraction == pytest.approx(1.0)
    assert res.actual_input is not None
    assert res.actual_input.valid_mask.tolist() == [True, True, True]
    assert res.actual_input.physical_values.tolist() == pytest.approx(
        [left_val, expected_mid, right_val]
    )
    serialized_vals = res.to_dict()["actual_input"]["physical_values"]
    assert serialized_vals == [left_val, expected_mid, right_val]
