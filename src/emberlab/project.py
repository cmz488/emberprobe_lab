"""EmberProbe Lab 工程目录初始化。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR_NAME = "emberlab"
PROJECT_SUBDIRS = ("scripts", "algorithms", "experiments", "runs")


@dataclass(frozen=True)
class InitResult:
    """工程初始化结果，记录目标路径及创建或跳过的相对条目。"""

    workspace: Path
    project_dir: Path
    created: tuple[str, ...]
    skipped: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典结构。"""
        return {
            "workspace": str(self.workspace),
            "project_dir": str(self.project_dir),
            "created": list(self.created),
            "skipped": list(self.skipped),
        }


def _render_lab_toml(project_name: str) -> str:
    """生成默认 lab.toml 文本内容。"""
    encoded_name = json.dumps(project_name, ensure_ascii=False)
    return (
        "[project]\n"
        "schema_version = 1\n"
        f"name = {encoded_name}\n\n"
        "[cache]\n"
        "max_memory_mb = 256\n\n"
        "[paths]\n"
        'scripts_dir = "scripts"\n'
        'algorithms_dir = "algorithms"\n'
        'experiments_dir = "experiments"\n'
        'runs_dir = "runs"\n'
    )


def _render_channels_toml() -> str:
    """生成默认 channels.toml 文本内容。"""
    return (
        "schema_version = 1\n\n"
        "# 在 [channels.<alias>] 下登记变量路径、量纲、单位、比例与偏移。\n"
        "[channels]\n"
    )


def init_project(workspace: Path | str, *, force: bool = False) -> InitResult:
    """在工作区初始化 emberlab 目录骨架与默认配置文件。"""
    workspace_path = Path(workspace).expanduser().resolve()
    if workspace_path.exists() and not workspace_path.is_dir():
        raise ValueError(f"工作区路径不是目录: {workspace_path}")

    project_dir = workspace_path / PROJECT_DIR_NAME
    if project_dir.exists() and not project_dir.is_dir():
        raise ValueError(f"工程配置路径不是目录: {project_dir}")

    created: list[str] = []
    skipped: list[str] = []

    project_dir.mkdir(parents=True, exist_ok=True)
    for subdir in PROJECT_SUBDIRS:
        target = project_dir / subdir
        rel = f"{PROJECT_DIR_NAME}/{subdir}"
        if target.exists():
            skipped.append(rel)
            continue
        target.mkdir(parents=True, exist_ok=True)
        created.append(rel)

    files = {
        "lab.toml": _render_lab_toml(workspace_path.name),
        "channels.toml": _render_channels_toml(),
    }
    for filename, content in files.items():
        target = project_dir / filename
        rel = f"{PROJECT_DIR_NAME}/{filename}"
        if target.exists() and not force:
            skipped.append(rel)
            continue
        target.write_text(content, encoding="utf-8")
        created.append(rel)

    return InitResult(
        workspace=workspace_path,
        project_dir=project_dir,
        created=tuple(created),
        skipped=tuple(skipped),
    )
