"""TOML 通道声明解析与工程配置校验接缝测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import emberlab


def test_load_channel_map_preserves_declaration_fields_and_does_not_infer_unknown_unit(
    tmp_path: Path,
) -> None:
    """通道声明应保留变量路径、量纲、单位、比例、偏移、确认状态与依据，且不猜测未知单位。"""
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.heater_pwm]\n"
            'variable = "ctrl.pwm_duty"\n'
            'name = "加热器实际占空比"\n'
            'quantity = "duty_cycle"\n'
            'unit = "%"\n'
            "scale = 0.1\n"
            "offset = -5.0\n"
            'confirmation_status = "confirmed"\n'
            'role = "plant_input"\n'
            'description = "定时器 CCR 实际输出占空比"\n'
            'evidence = "src/heater.c:42"\n\n'
            "[channels.temp_raw]\n"
            'variable = "sensor.temp_degc_adc"\n'
        ),
        encoding="utf-8",
    )

    channel_map = emberlab.load_channel_map(toml_path)

    assert channel_map.schema_version == 1
    assert channel_map.source_ref == str(toml_path.resolve())
    assert set(channel_map.channels.keys()) == {"heater_pwm", "temp_raw"}

    heater = channel_map.channels["heater_pwm"]
    assert heater.alias == "heater_pwm"
    assert heater.variable == "ctrl.pwm_duty"
    assert heater.name == "加热器实际占空比"
    assert heater.quantity == "duty_cycle"
    assert heater.unit == "%"
    assert heater.scale == pytest.approx(0.1)
    assert heater.offset == pytest.approx(-5.0)
    assert heater.confirmation_status == "confirmed"
    assert heater.role == "plant_input"
    assert heater.description == "定时器 CCR 实际输出占空比"
    assert heater.evidence == "src/heater.c:42"

    # 即使变量名包含 degc，未声明单位时也必须保持未知 None，确认状态默认为未确认。
    temp = channel_map.channels["temp_raw"]
    assert temp.alias == "temp_raw"
    assert temp.variable == "sensor.temp_degc_adc"
    assert temp.name == "temp_raw"
    assert temp.quantity is None
    assert temp.unit is None
    assert temp.scale == pytest.approx(1.0)
    assert temp.offset == pytest.approx(0.0)
    assert temp.confirmation_status == "unconfirmed"
    assert temp.role == "unknown"

    with pytest.raises(TypeError):
        channel_map.channels["new_ch"] = heater  # type: ignore[index]

    serialized = json.loads(json.dumps(channel_map.to_dict(), ensure_ascii=False))
    assert serialized["channels"]["heater_pwm"]["confirmation_status"] == "confirmed"
    assert serialized["channels"]["temp_raw"]["unit"] is None


@pytest.mark.parametrize(
    ("toml_text", "match_pattern"),
    [
        ("schema_version = 2\n[channels]\n", "schema_version"),
        ('schema_version = 1\n[channels.u]\nunit = "V"\n', "variable"),
        ('schema_version = 1\n[channels.u]\nvariable = "a.b"\nscale = 0.0\n', "scale"),
        ('schema_version = 1\n[channels.u]\nvariable = "a.b"\nscale = true\n', "scale"),
        ('schema_version = 1\n[channels.u]\nvariable = "a.b"\noffset = nan\n', "offset"),
        (
            'schema_version = 1\n[channels.u]\nvariable = "a.b"\nconfirmation_status = "guessed"\n',
            "confirmation_status",
        ),
        (
            'schema_version = 1\n[channels.u]\nvariable = "a.b"\nrole = "actuator"\n',
            "role",
        ),
    ],
)
def test_load_channel_map_rejects_invalid_declarations(
    tmp_path: Path,
    toml_text: str,
    match_pattern: str,
) -> None:
    """非法版本、缺失变量路径、零比例、非有限偏移或非法枚举状态必须报错。"""
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(toml_text, encoding="utf-8")

    with pytest.raises(ValueError, match=match_pattern):
        emberlab.load_channel_map(toml_path)


def test_diagnose_validates_channel_declarations_in_channels_toml(tmp_path: Path) -> None:
    """工程 diagnose 应检查 channels.toml 中的通道声明结构并在非法时标记离线不可用。"""
    emberlab.init_project(tmp_path)
    channels_path = tmp_path / "emberlab" / "channels.toml"
    channels_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.bad_input]\n"
            'variable = "ctrl.u"\n'
            "scale = 0.0\n"
        ),
        encoding="utf-8",
    )

    report = emberlab.diagnose(tmp_path)
    assert report.offline_ready is False
    project_check = {item.name: item for item in report.checks}["project"]
    assert project_check.status == "error"
    assert "scale" in project_check.summary


@pytest.mark.parametrize(
    ("toml_text", "match_pattern"),
    [
        (
            'schema_version = 1\n[channels.u]\nvariable = "ctrl.u"\nscal = 0.1\n',
            "未知字段|scal",
        ),
        (
            'schema_version = 1\n[channels.u]\nvariable = "ctrl.u"\nroles = "reference_command"\n',
            "未知字段|roles",
        ),
        (
            'schema_version = 1\n[channels.u]\nvariable = "ctrl.u"\n[channels.u.extra]\na = 1\n',
            "未知字段|extra",
        ),
        (
            'schema_version = 1\n[channels." u "]\nvariable = "a"\n[channels.u]\nvariable = "b"\n',
            "重复|冲突|alias",
        ),
        (
            'schema_version = 1\n[channels."   "]\nvariable = "a"\n',
            "alias",
        ),
    ],
)
def test_load_channel_map_rejects_unknown_keys_subtables_and_whitespace_alias_collisions(
    tmp_path: Path,
    toml_text: str,
    match_pattern: str,
) -> None:
    """未知键、拼写错误、嵌套子表及去空白后冲突的别名均必须报错拒绝。"""
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(toml_text, encoding="utf-8")

    with pytest.raises(ValueError, match=match_pattern):
        emberlab.load_channel_map(toml_path)


def test_diagnose_rejects_unknown_key_and_huge_int_overflow_in_channels_toml(
    tmp_path: Path,
) -> None:
    """未知键与超大整数溢出在 diagnose 与 parse_channel_map 中应转为 ValueError/错误报告。"""
    emberlab.init_project(tmp_path)
    channels_path = tmp_path / "emberlab" / "channels.toml"
    channels_path.write_text(
        (
            "schema_version = 1\n\n"
            "[channels.u]\n"
            'variable = "ctrl.u"\n'
            'roles = "reference_command"\n'
        ),
        encoding="utf-8",
    )

    report = emberlab.diagnose(tmp_path)
    assert report.offline_ready is False
    project_check = {item.name: item for item in report.checks}["project"]
    assert project_check.status == "error"
    assert "roles" in project_check.summary

    with pytest.raises(ValueError, match="scale|范围|有限"):
        emberlab.parse_channel_map(
            {
                "schema_version": 1,
                "channels": {"u": {"variable": "ctrl.u", "scale": 10**400}},
            }
        )

    with pytest.raises(ValueError, match="offset|范围|有限"):
        emberlab.parse_channel_map(
            {
                "schema_version": 1,
                "channels": {"u": {"variable": "ctrl.u", "offset": 10**400}},
            }
        )


def test_parse_channel_map_normalizes_padded_alias_key() -> None:
    """带前后空白的单一合法别名应统一规整为去空白后的键名。"""
    cmap = emberlab.parse_channel_map(
        {
            "schema_version": 1,
            "channels": {
                " u_in ": {
                    "variable": "ctrl.u",
                    "unit": "V",
                    "confirmation_status": "confirmed",
                    "role": "plant_input",
                }
            },
        }
    )
    assert list(cmap.channels.keys()) == ["u_in"]
    assert cmap.channels["u_in"].alias == "u_in"


def test_channel_map_and_diagnose_reject_unknown_top_level_section(tmp_path: Path) -> None:
    """channels.toml 顶层未知字段或未知 section 必须报错且被 diagnose 拦截。"""
    toml_text = (
        "schema_version = 1\n\n"
        "[channels]\n\n"
        "[extra_section]\n"
        "foo = 1\n"
    )
    toml_path = tmp_path / "channels.toml"
    toml_path.write_text(toml_text, encoding="utf-8")

    with pytest.raises(ValueError, match="未知顶层|extra_section"):
        emberlab.load_channel_map(toml_path)

    emberlab.init_project(tmp_path)
    (tmp_path / "emberlab" / "channels.toml").write_text(toml_text, encoding="utf-8")
    report = emberlab.diagnose(tmp_path)
    assert report.offline_ready is False
    project_check = {item.name: item for item in report.checks}["project"]
    assert project_check.status == "error"
    assert "extra_section" in project_check.summary
