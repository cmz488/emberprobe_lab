"""EmberProbe Lab 环境与工作区诊断。"""

from __future__ import annotations

import importlib.metadata
import platform
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from emberlab.channels import validate_channels_toml_data
from emberlab.isolation import (
    BoundaryViolationError,
    ResourceLimitError,
    validate_limits_config,
    validate_project_paths,
)
from emberlab.project import PROJECT_DIR_NAME, PROJECT_SUBDIRS

CheckStatus = Literal["ok", "warn", "error"]

MIN_PYTHON_VERSION = (3, 12)
SUPPORTED_SCHEMA_VERSION = 1

# 按 v0.1 规格声明的核心运行依赖：(发行包名, 能力说明)
REQUIRED_DEPENDENCIES: tuple[tuple[str, str], ...] = (
    ("numpy", "数组与窗口数值计算"),
    ("scipy", "系统辨识与科学计算"),
    ("ipykernel", "持久化 Jupyter Kernel 运行时"),
    ("jupyter-client", "Kernel 连接与消息通信"),
    ("httpx", "EmberProbe Agent Bridge HTTP 通信"),
    ("pydantic", "契约与配置结构校验"),
    ("matplotlib", "静态图表与分析报告出图"),
    ("pyarrow", "Parquet 数值记录读写"),
)

REQUIRED_PATH_KEYS = ("scripts_dir", "algorithms_dir", "experiments_dir", "runs_dir")


@dataclass(frozen=True)
class CheckResult:
    """单项诊断结果。"""

    name: str
    status: CheckStatus
    summary: str
    missing: tuple[str, ...] = ()
    remediation: tuple[str, ...] = ()
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典结构。"""
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "missing": list(self.missing),
            "remediation": list(self.remediation),
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class DiagnosticReport:
    """环境与工作区诊断汇总报告。"""

    workspace: Path
    platform: str
    python_version: str
    offline_ready: bool
    online_ready: bool
    checks: tuple[CheckResult, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典结构。"""
        return {
            "workspace": str(self.workspace),
            "platform": self.platform,
            "python_version": self.python_version,
            "offline_ready": self.offline_ready,
            "online_ready": self.online_ready,
            "checks": [item.to_dict() for item in self.checks],
        }


class RuntimeProbe(Protocol):
    """本机运行环境只读探针边界。"""

    def python_version_info(self) -> tuple[int, int, int]:
        """返回当前 Python 主次修订版本号。"""

    def package_version(self, distribution_name: str) -> str | None:
        """返回指定发行包的已安装版本，未安装返回 None。"""

    def platform_label(self) -> str:
        """返回操作系统与架构标识。"""


class BridgeProbe(Protocol):
    """EmberProbe 工作区 Bridge 只读探针边界。"""

    def check(self, workspace: Path) -> CheckResult:
        """检查指定工作区的 EmberProbe Agent Bridge 连接状态。"""


class SystemRuntimeProbe:
    """基于当前 Python 解释器的真实环境探针。"""

    def python_version_info(self) -> tuple[int, int, int]:
        """读取 sys.version_info 的主次修订版本。"""
        info = sys.version_info
        return (info.major, info.minor, info.micro)

    def package_version(self, distribution_name: str) -> str | None:
        """通过 importlib.metadata 查询发行包版本。"""
        try:
            return importlib.metadata.version(distribution_name)
        except importlib.metadata.PackageNotFoundError:
            return None

    def platform_label(self) -> str:
        """组合操作系统与平台信息。"""
        return f"{platform.system()} {platform.release()} ({platform.machine()})"


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔类型的整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _check_python(runtime: RuntimeProbe) -> CheckResult:
    """校验 Python 版本是否满足 >= 3.12。"""
    major, minor, micro = runtime.python_version_info()
    version_text = f"{major}.{minor}.{micro}"
    if (major, minor) >= MIN_PYTHON_VERSION:
        return CheckResult(
            name="python",
            status="ok",
            summary=f"Python {version_text} 满足 >=3.12 要求。",
            details={"version": version_text, "minimum": "3.12"},
        )
    return CheckResult(
        name="python",
        status="error",
        summary=f"当前 Python {version_text} 低于最低要求 3.12。",
        missing=("python>=3.12",),
        remediation=(
            "安装受支持的 Python 版本：uv python install 3.12",
            "重新同步虚拟环境：uv sync --python 3.12",
        ),
        details={"version": version_text, "minimum": "3.12"},
    )


def _check_dependencies(runtime: RuntimeProbe) -> CheckResult:
    """逐项核对核心依赖是否已安装。"""
    installed: dict[str, str] = {}
    missing: list[str] = []
    for dist_name, _purpose in REQUIRED_DEPENDENCIES:
        ver = runtime.package_version(dist_name)
        if ver is None:
            missing.append(dist_name)
        else:
            installed[dist_name] = ver

    if not missing:
        return CheckResult(
            name="dependencies",
            status="ok",
            summary=f"已安装全部 {len(installed)} 项核心依赖。",
            details={"installed": installed},
        )
    missing_text = ", ".join(missing)
    return CheckResult(
        name="dependencies",
        status="error",
        summary=f"缺少 {len(missing)} 项核心依赖：{missing_text}。",
        missing=tuple(missing),
        remediation=(
            "在工程目录执行 uv sync --locked 安装锁定的依赖集合。",
            f"如使用 pip 安装，请补装缺失包：pip install {' '.join(missing)}",
        ),
        details={"installed": installed, "missing": missing},
    )


def _check_project_structure(project_dir: Path) -> list[str]:
    """检查工程目录骨架与配置文件是否存在，返回缺失相对路径列表。"""
    missing: list[str] = []
    for subdir in PROJECT_SUBDIRS:
        if not (project_dir / subdir).is_dir():
            missing.append(f"{PROJECT_DIR_NAME}/{subdir}/")
    for filename in ("lab.toml", "channels.toml"):
        if not (project_dir / filename).is_file():
            missing.append(f"{PROJECT_DIR_NAME}/{filename}")
    return missing


def _read_toml_file(path: Path) -> tuple[dict[str, object] | None, str | None]:
    """按 UTF-8 读取并解析 TOML 文件，失败时返回带文件名的错误描述。"""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return (None, f"{path.name} 不是有效的 UTF-8 文本：{exc}")
    except OSError as exc:
        return (None, f"{path.name} 读取失败：{exc}")

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        return (None, f"{path.name} TOML 语法解析失败：{exc}")
    return (data, None)


def _validate_lab_paths(
    paths_sec: object,
    *,
    workspace: Path | None = None,
) -> tuple[list[str], list[str]]:
    """校验 lab.toml 的 [paths] 配置段及工程路径归属边界。"""
    if not isinstance(paths_sec, dict):
        return (["lab.toml:paths"], ["lab.toml 缺少或类型错误的 [paths] 配置段"])
    missing: list[str] = []
    errors: list[str] = []
    for key in REQUIRED_PATH_KEYS:
        value = paths_sec.get(key)
        if not isinstance(value, str) or not value.strip():
            missing.append(f"lab.toml:paths.{key}")
            errors.append(f"lab.toml 的 paths.{key} 必须为非空字符串")
    if missing or workspace is None:
        return (missing, errors)
    try:
        validate_project_paths(workspace, paths_sec)
    except BoundaryViolationError as exc:
        return (["lab.toml:paths"], [str(exc)])
    return (missing, errors)


def _validate_lab_limits(limits_sec: object) -> tuple[list[str], list[str]]:
    """校验 lab.toml 可选 [limits] 资源配额段。"""
    if limits_sec is None:
        return ([], [])
    try:
        validate_limits_config(limits_sec)
    except ResourceLimitError as exc:
        return (["lab.toml:limits"], [str(exc)])
    return ([], [])


def _validate_lab_config(
    data: dict[str, object],
    *,
    workspace: Path | None = None,
) -> tuple[list[str], list[str]]:
    """校验 lab.toml 的必需配置段类型、路径边界、资源配额与 schema_version。"""
    missing: list[str] = []
    errors: list[str] = []

    project_sec = data.get("project")
    if not isinstance(project_sec, dict):
        missing.append("lab.toml:project")
        errors.append("lab.toml 缺少或类型错误的 [project] 配置段")
    else:
        schema_ver = project_sec.get("schema_version")
        if not _is_strict_int(schema_ver) or schema_ver != SUPPORTED_SCHEMA_VERSION:
            missing.append("lab.toml:project.schema_version")
            errors.append(f"lab.toml 的 project.schema_version 必须为 {SUPPORTED_SCHEMA_VERSION}")
        name = project_sec.get("name")
        if not isinstance(name, str) or not name.strip():
            missing.append("lab.toml:project.name")
            errors.append("lab.toml 的 project.name 必须为非空字符串")

    cache_sec = data.get("cache")
    if not isinstance(cache_sec, dict):
        missing.append("lab.toml:cache")
        errors.append("lab.toml 缺少或类型错误的 [cache] 配置段")
    else:
        max_mb = cache_sec.get("max_memory_mb")
        if not _is_strict_int(max_mb) or max_mb <= 0:
            missing.append("lab.toml:cache.max_memory_mb")
            errors.append("lab.toml 的 cache.max_memory_mb 必须为正整数")

    paths_missing, paths_errors = _validate_lab_paths(data.get("paths"), workspace=workspace)
    missing.extend(paths_missing)
    errors.extend(paths_errors)
    lim_missing, lim_errors = _validate_lab_limits(data.get("limits"))
    missing.extend(lim_missing)
    errors.extend(lim_errors)
    return (missing, errors)


def _validate_channels_config(data: dict[str, object]) -> tuple[list[str], list[str]]:
    """校验 channels.toml 的 schema_version、[channels] 表类型及通道条目。"""
    return validate_channels_toml_data(data)


def _check_project_configs(project_dir: Path) -> tuple[list[str], list[str]]:
    """逐个读取并校验已存在的工程 TOML 配置文件。"""
    missing: list[str] = []
    errors: list[str] = []
    workspace = project_dir.parent
    validators = (
        ("lab.toml", lambda data: _validate_lab_config(data, workspace=workspace)),
        ("channels.toml", _validate_channels_config),
    )
    for filename, validator in validators:
        file_path = project_dir / filename
        if not file_path.is_file():
            continue
        data, read_err = _read_toml_file(file_path)
        if read_err is not None or data is None:
            missing.append(filename)
            errors.append(read_err or f"{filename} 读取失败")
            continue
        sec_missing, sec_errors = validator(data)
        missing.extend(sec_missing)
        errors.extend(sec_errors)
    return (missing, errors)


def _check_project(workspace: Path) -> CheckResult:
    """汇总工程目录结构检查与 TOML 配置文件检查结果。"""
    if workspace.exists() and not workspace.is_dir():
        return CheckResult(
            name="project",
            status="error",
            summary=f"指定的工作区路径不是目录：{workspace}",
            missing=("workspace_dir",),
            remediation=("请传入嵌入式工程或实验目录路径后重试。",),
            details={"workspace": str(workspace)},
        )

    project_dir = workspace / PROJECT_DIR_NAME
    if not project_dir.is_dir():
        return CheckResult(
            name="project",
            status="error",
            summary="当前工作区尚未初始化 emberlab 工程目录。",
            missing=(f"{PROJECT_DIR_NAME}/",),
            remediation=(f"运行初始化命令：emberlab init {workspace}",),
            details={"project_dir": str(project_dir)},
        )

    missing_items = _check_project_structure(project_dir)
    cfg_missing, errors = _check_project_configs(project_dir)
    missing_items.extend(cfg_missing)

    if not missing_items and not errors:
        return CheckResult(
            name="project",
            status="ok",
            summary="工程目录与默认 TOML 配置有效。",
            details={"project_dir": str(project_dir)},
        )

    remediation = [f"运行 emberlab init {workspace} 补齐缺失目录与默认配置。"]
    if errors:
        remediation.append("请以 UTF-8 保存并按错误提示修复 TOML 语法、字段类型或版本号后重试。")
    summary = (
        "；".join(errors)
        if errors
        else f"工程目录缺少 {len(missing_items)} 项必需文件或目录。"
    )
    return CheckResult(
        name="project",
        status="error",
        summary=summary,
        missing=tuple(missing_items),
        remediation=tuple(remediation),
        details={"project_dir": str(project_dir), "errors": errors},
    )


def _skipped_bridge_for_missing_httpx() -> CheckResult:
    """构造缺少 httpx 时跳过在线探活的结构化诊断结果。"""
    return CheckResult(
        name="workspace_bridge",
        status="warn",
        summary="缺少 httpx 依赖，已跳过 EmberProbe 工作区在线探活。",
        missing=("httpx",),
        remediation=(
            "执行 uv sync --locked 安装缺失依赖后重新运行 emberlab doctor。",
            "补装依赖前离线与在线分析均不可用。",
        ),
        details={"code": "BRIDGE_DEPENDENCY_MISSING"},
    )


def diagnose(
    workspace: Path | str,
    *,
    runtime: RuntimeProbe | None = None,
    bridge: BridgeProbe | None = None,
) -> DiagnosticReport:
    """执行只读环境、工程配置与 EmberProbe 工作区连接诊断。"""
    workspace_path = Path(workspace).expanduser().resolve()
    active_runtime = runtime or SystemRuntimeProbe()

    python_check = _check_python(active_runtime)
    deps_check = _check_dependencies(active_runtime)
    project_check = _check_project(workspace_path)

    if bridge is not None:
        bridge_check = bridge.check(workspace_path)
    elif "httpx" in deps_check.missing:
        bridge_check = _skipped_bridge_for_missing_httpx()
    else:
        from emberlab.bridge import EmberProbeBridgeProbe

        bridge_check = EmberProbeBridgeProbe().check(workspace_path)

    offline_ready = (
        python_check.status == "ok"
        and deps_check.status == "ok"
        and project_check.status == "ok"
    )
    online_ready = offline_ready and bridge_check.status == "ok"
    major, minor, micro = active_runtime.python_version_info()

    return DiagnosticReport(
        workspace=workspace_path,
        platform=active_runtime.platform_label(),
        python_version=f"{major}.{minor}.{micro}",
        offline_ready=offline_ready,
        online_ready=online_ready,
        checks=(python_check, deps_check, project_check, bridge_check),
    )
