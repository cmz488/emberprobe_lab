"""EmberProbe Lab 环境与工作区诊断。"""

from __future__ import annotations

import importlib.metadata
import platform
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from emberlab.project import PROJECT_DIR_NAME, PROJECT_SUBDIRS

CheckStatus = Literal["ok", "warn", "error"]

MIN_PYTHON_VERSION = (3, 12)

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


def _validate_toml_file(
    path: Path,
    required_keys: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """解析 TOML 文件并校验顶层必需键，返回 (缺失项, 错因)。"""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return (path.name, f"{path.name} 解析失败：{exc}")

    for key in required_keys:
        if key not in data:
            return (f"{path.name}:{key}", f"{path.name} 缺少必需配置段 [{key}]")
    return (None, None)


def _check_project(workspace: Path) -> CheckResult:
    """检查工作区是否完成 emberlab 初始化及配置文件是否有效。"""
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

    missing_items: list[str] = []
    errors: list[str] = []

    for subdir in PROJECT_SUBDIRS:
        if not (project_dir / subdir).is_dir():
            missing_items.append(f"{PROJECT_DIR_NAME}/{subdir}/")

    config_specs = (
        ("lab.toml", ("project", "cache", "paths")),
        ("channels.toml", ("schema_version", "channels")),
    )
    for filename, required_keys in config_specs:
        file_path = project_dir / filename
        if not file_path.is_file():
            missing_items.append(f"{PROJECT_DIR_NAME}/{filename}")
            continue
        missing_key, error_msg = _validate_toml_file(file_path, required_keys)
        if missing_key:
            missing_items.append(missing_key)
        if error_msg:
            errors.append(error_msg)

    if not missing_items and not errors:
        return CheckResult(
            name="project",
            status="ok",
            summary="工程目录与默认 TOML 配置有效。",
            details={"project_dir": str(project_dir)},
        )

    remediation = [f"运行 emberlab init {workspace} 补齐缺失目录与默认配置。"]
    if errors:
        remediation.append("按错误提示修复 TOML 语法或必需配置段后重新执行 emberlab doctor。")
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


def diagnose(
    workspace: Path | str,
    *,
    runtime: RuntimeProbe | None = None,
    bridge: BridgeProbe | None = None,
) -> DiagnosticReport:
    """执行只读环境、工程配置与 EmberProbe 工作区连接诊断。"""
    from emberlab.bridge import EmberProbeBridgeProbe

    workspace_path = Path(workspace).expanduser().resolve()
    active_runtime = runtime or SystemRuntimeProbe()
    active_bridge = bridge or EmberProbeBridgeProbe()

    python_check = _check_python(active_runtime)
    deps_check = _check_dependencies(active_runtime)
    project_check = _check_project(workspace_path)
    bridge_check = active_bridge.check(workspace_path)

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
