"""录制样例与数据源加载接缝测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import emberlab


def test_sample_recording_loads_with_session_channels_units_and_validity() -> None:
    """内置录制样例应可复用加载，保留会话、时间戳、单位与有效性信息。"""
    sample_path = emberlab.sample_recording_path()
    assert sample_path.is_file()

    dataset = emberlab.load_recording(sample_path)
    source = emberlab.RecordingSource(dataset)

    assert source.source_ref == str(sample_path.resolve())
    assert source.session.session_id == "rec-thermal-001"
    assert source.session.source_kind == "recording"
    assert source.session.clock_source == "device_monotonic"
    assert source.session.time_unit == "s"
    assert source.session.firmware == "stm32f4-thermal-demo@0.1.0"

    assert "temperature" in source.channels
    assert "voltage" in source.channels
    assert source.channels["temperature"].unit == "degC"
    assert source.channels["temperature"].value_type == "float64"
    assert source.channels["voltage"].unit == "V"

    batches = source.read_batches()
    assert len(batches) >= 2
    assert all(batch.session_id == source.session.session_id for batch in batches)

    temp_samples = [
        sample
        for batch in batches
        for sample in batch.samples
        if sample.channel_id == "temperature"
    ]
    voltage_samples = [
        sample
        for batch in batches
        for sample in batch.samples
        if sample.channel_id == "voltage"
    ]
    assert len(temp_samples) >= 6
    assert all(sample.valid and not sample.missing for sample in temp_samples)
    assert any(sample.missing for sample in voltage_samples)
    assert any((not sample.valid) and (not sample.missing) for sample in voltage_samples)


def test_load_recording_preserves_same_timestamp_valid_samples(tmp_path: Path) -> None:
    """同批次中相同时间戳的合法样本不得被静默去重。"""
    payload = {
        "schema_version": 1,
        "dataset_id": "dup-ts-case",
        "session": {
            "session_id": "sess-dup-01",
            "source_id": "recording://dup-ts",
            "source_kind": "recording",
            "version": "1",
            "clock_source": "host_wall",
            "time_unit": "s",
            "status": "closed",
        },
        "channels": [
            {
                "channel_id": "current",
                "name": "电机相电流",
                "variable": "motor.ia",
                "value_type": "float64",
                "unit": "A",
            }
        ],
        "batches": [
            {
                "batch_seq": 1,
                "session_id": "sess-dup-01",
                "received_at": 1.005,
                "samples": [
                    {
                        "channel_id": "current",
                        "timestamp": 1.0,
                        "value": 1.25,
                        "valid": True,
                        "missing": False,
                    },
                    {
                        "channel_id": "current",
                        "timestamp": 1.0,
                        "value": 1.50,
                        "valid": True,
                        "missing": False,
                    },
                ],
            }
        ],
    }
    recording_file = tmp_path / "dup_ts.json"
    recording_file.write_text(json.dumps(payload), encoding="utf-8")

    dataset = emberlab.load_recording(recording_file)
    samples = dataset.batches[0].samples
    assert len(samples) == 2
    assert [sample.timestamp for sample in samples] == [1.0, 1.0]
    assert [sample.value for sample in samples] == [1.25, 1.50]


def test_load_recording_rejects_unknown_channel_and_session_mismatch(tmp_path: Path) -> None:
    """录制文件中引用未声明通道或批次会话不匹配时应明确报错。"""
    bad_channel_file = tmp_path / "bad_channel.json"
    bad_channel_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dataset_id": "bad-ch",
                "session": {
                    "session_id": "sess-01",
                    "source_id": "recording://bad",
                    "source_kind": "recording",
                    "version": "1",
                    "clock_source": "device_monotonic",
                    "time_unit": "s",
                    "status": "closed",
                },
                "channels": [
                    {
                        "channel_id": "temp",
                        "name": "温度",
                        "variable": "sensor.temp",
                        "value_type": "float64",
                        "unit": "degC",
                    }
                ],
                "batches": [
                    {
                        "batch_seq": 1,
                        "session_id": "sess-01",
                        "samples": [
                            {
                                "channel_id": "undeclared",
                                "timestamp": 0.1,
                                "value": 1.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="未声明通道|undeclared"):
        emberlab.load_recording(bad_channel_file)

    bad_session_file = tmp_path / "bad_session.json"
    bad_session_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dataset_id": "bad-sess",
                "session": {
                    "session_id": "sess-01",
                    "source_id": "recording://bad-sess",
                    "source_kind": "recording",
                    "version": "1",
                    "clock_source": "device_monotonic",
                    "time_unit": "s",
                    "status": "closed",
                },
                "channels": [
                    {
                        "channel_id": "temp",
                        "name": "温度",
                        "variable": "sensor.temp",
                        "value_type": "float64",
                        "unit": "degC",
                    }
                ],
                "batches": [
                    {
                        "batch_seq": 1,
                        "session_id": "sess-other",
                        "samples": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="会话|session"):
        emberlab.load_recording(bad_session_file)


def test_load_recording_preserves_bool_and_large_int64_values_losslessly(tmp_path: Path) -> None:
    """布尔通道与超出 float64 精确整数范围的 64 位整数应无损往返。"""
    large_int = 9007199254740993  # 2**53 + 1
    payload = {
        "schema_version": 1,
        "dataset_id": "typed-values-case",
        "session": {
            "session_id": "sess-typed-01",
            "source_id": "recording://typed",
            "source_kind": "recording",
            "version": "1",
            "clock_source": "device_monotonic",
            "time_unit": "s",
            "status": "closed",
        },
        "channels": [
            {
                "channel_id": "enabled",
                "name": "使能标志",
                "variable": "ctrl.enabled",
                "value_type": "bool",
                "unit": None,
            },
            {
                "channel_id": "encoder_ticks",
                "name": "编码器累计脉冲",
                "variable": "encoder.ticks",
                "value_type": "int64",
                "unit": "tick",
            },
        ],
        "batches": [
            {
                "batch_seq": 1,
                "session_id": "sess-typed-01",
                "received_at": 0.11,
                "samples": [
                    {
                        "channel_id": "enabled",
                        "timestamp": 0.0,
                        "value": True,
                        "valid": True,
                        "missing": False,
                        "host_received_at": 0.01,
                    },
                    {
                        "channel_id": "enabled",
                        "timestamp": 0.1,
                        "value": False,
                        "valid": True,
                        "missing": False,
                        "host_received_at": 0.11,
                    },
                    {
                        "channel_id": "encoder_ticks",
                        "timestamp": 0.0,
                        "value": large_int,
                        "valid": True,
                        "missing": False,
                        "host_received_at": 0.01,
                    },
                    {
                        "channel_id": "encoder_ticks",
                        "timestamp": 0.1,
                        "value": large_int + 1,
                        "valid": True,
                        "missing": False,
                        "host_received_at": 0.11,
                    },
                ],
            }
        ],
    }
    typed_file = tmp_path / "typed.json"
    typed_file.write_text(json.dumps(payload), encoding="utf-8")

    dataset = emberlab.load_recording(typed_file)
    stream = emberlab.DataStream(emberlab.RecordingSource(dataset))
    window = stream.freeze_window()

    enabled_np = window.to_numpy("enabled")
    assert enabled_np["values"].dtype == bool
    assert enabled_np["values"].tolist() == [True, False]
    assert enabled_np["host_received_at"].tolist() == [0.01, 0.11]

    ticks_np = window.to_numpy("encoder_ticks")
    assert ticks_np["values"].dtype.kind in ("i", "O")
    assert int(ticks_np["values"][0]) == large_int
    assert int(ticks_np["values"][1]) == large_int + 1

