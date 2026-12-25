"""工程初始化公开接口测试。"""

import tomllib
from pathlib import Path

import emberlab


def test_init_project_creates_workspace_layout_and_valid_configs(tmp_path: Path) -> None:
    """初始化空工作区后应生成标准目录骨架与可解析的默认配置。"""
    result = emberlab.init_project(tmp_path)

    project_root = tmp_path / "emberlab"
    assert result.workspace == tmp_path.resolve()
    assert result.project_dir == project_root.resolve()
    assert (project_root / "lab.toml").is_file()
    assert (project_root / "channels.toml").is_file()
    for subdir in ("scripts", "algorithms", "experiments", "runs"):
        assert (project_root / subdir).is_dir()

    lab_config = tomllib.loads((project_root / "lab.toml").read_text(encoding="utf-8"))
    assert lab_config["project"]["schema_version"] == 1
    assert lab_config["project"]["name"] == tmp_path.name
    assert lab_config["cache"]["max_memory_mb"] == 256
    assert lab_config["paths"]["runs_dir"] == "runs"

    channels_config = tomllib.loads((project_root / "channels.toml").read_text(encoding="utf-8"))
    assert channels_config["schema_version"] == 1
    assert channels_config["channels"] == {}

    assert "emberlab/lab.toml" in result.created
    assert "emberlab/channels.toml" in result.created
    assert result.skipped == ()


def test_init_project_preserves_existing_configs_unless_forced(tmp_path: Path) -> None:
    """重复初始化默认保留已有配置，仅在 force=True 时覆盖。"""
    emberlab.init_project(tmp_path)
    lab_file = tmp_path / "emberlab" / "lab.toml"
    custom_text = '[project]\nschema_version = 1\nname = "custom-rig"\n'
    lab_file.write_text(custom_text, encoding="utf-8")

    second = emberlab.init_project(tmp_path)
    assert lab_file.read_text(encoding="utf-8") == custom_text
    assert "emberlab/lab.toml" in second.skipped
    assert second.created == ()

    forced = emberlab.init_project(tmp_path, force=True)
    assert "emberlab/lab.toml" in forced.created
    assert "custom-rig" not in lab_file.read_text(encoding="utf-8")


def test_init_project_rejects_file_as_workspace(tmp_path: Path) -> None:
    """工作区路径指向已存在的普通文件时应抛出 ValueError。"""
    not_a_dir = tmp_path / "firmware.elf"
    not_a_dir.write_bytes(b"ELF")

    try:
        emberlab.init_project(not_a_dir)
    except ValueError as exc:
        assert "目录" in str(exc) or "directory" in str(exc).lower()
    else:
        raise AssertionError("预期抛出 ValueError")

