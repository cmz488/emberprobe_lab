"""环境诊断与离线能力公开接口测试。"""

from pathlib import Path

import emberlab


def test_diagnose_reports_offline_ready_without_hardware_bridge(tmp_path: Path) -> None:
    """已初始化且环境齐全时，即使未连接 EmberProbe 硬件，离线能力也应就绪。"""
    emberlab.init_project(tmp_path)

    report = emberlab.diagnose(tmp_path)

    assert report.workspace == tmp_path.resolve()
    assert report.offline_ready is True
    assert report.online_ready is False

    checks = {item.name: item for item in report.checks}
    assert checks["python"].status == "ok"
    assert checks["dependencies"].status == "ok"
    assert checks["project"].status == "ok"
    assert checks["workspace_bridge"].status == "warn"
    assert checks["workspace_bridge"].remediation


class _FakeRuntimeProbe:
    """用于测试环境边界条件的假运行环境探针。"""

    def __init__(self, version: tuple[int, int, int], packages: dict[str, str]) -> None:
        self._version = version
        self._packages = packages

    def python_version_info(self) -> tuple[int, int, int]:
        return self._version

    def package_version(self, distribution_name: str) -> str | None:
        return self._packages.get(distribution_name)

    def platform_label(self) -> str:
        return "TestOS 1.0 (x86_64)"


class _ConnectedBridgeProbe:
    """模拟已就绪的 EmberProbe Bridge 探针。"""

    def check(self, workspace: Path) -> emberlab.CheckResult:
        return emberlab.CheckResult(
            name="workspace_bridge",
            status="ok",
            summary="已连接到 EmberProbe Agent Bridge。",
            details={"workspace": str(workspace)},
        )


def test_diagnose_reports_outdated_python_and_missing_dependencies(tmp_path: Path) -> None:
    """Python 低于 3.12 或缺少核心依赖时应标记离线不可用并给出缺项与纠正提示。"""
    emberlab.init_project(tmp_path)
    fake_runtime = _FakeRuntimeProbe(
        version=(3, 11, 9),
        packages={
            "scipy": "1.14.0",
            "ipykernel": "6.29.0",
            "jupyter-client": "8.6.0",
            "httpx": "0.27.0",
            "pydantic": "2.9.0",
            "matplotlib": "3.9.0",
        },
    )

    report = emberlab.diagnose(tmp_path, runtime=fake_runtime, bridge=_ConnectedBridgeProbe())

    assert report.offline_ready is False
    assert report.online_ready is False

    checks = {item.name: item for item in report.checks}
    assert checks["python"].status == "error"
    assert "python>=3.12" in checks["python"].missing
    assert any("3.12" in tip for tip in checks["python"].remediation)

    assert checks["dependencies"].status == "error"
    assert set(checks["dependencies"].missing) == {"numpy", "pyarrow"}
    assert any("uv sync" in tip for tip in checks["dependencies"].remediation)


def test_diagnose_reports_uninitialized_and_corrupted_project_configs(tmp_path: Path) -> None:
    """未初始化或 TOML 损坏时应报告缺项与修复建议。"""
    uninit_report = emberlab.diagnose(tmp_path)
    assert uninit_report.offline_ready is False
    uninit_project = {item.name: item for item in uninit_report.checks}["project"]
    assert uninit_project.status == "error"
    assert "emberlab/" in uninit_project.missing
    assert any("emberlab init" in tip for tip in uninit_project.remediation)

    emberlab.init_project(tmp_path)
    (tmp_path / "emberlab" / "lab.toml").write_text("[project\nbroken =", encoding="utf-8")

    broken_report = emberlab.diagnose(tmp_path)
    assert broken_report.offline_ready is False
    broken_project = {item.name: item for item in broken_report.checks}["project"]
    assert broken_project.status == "error"
    assert "lab.toml" in broken_project.missing
    assert any("TOML" in tip for tip in broken_project.remediation)


def test_diagnose_reports_online_ready_when_bridge_connected(tmp_path: Path) -> None:
    """环境齐全且工作区 Bridge 可达时，离线与在线能力均应就绪。"""
    emberlab.init_project(tmp_path)

    report = emberlab.diagnose(tmp_path, bridge=_ConnectedBridgeProbe())

    assert report.offline_ready is True
    assert report.online_ready is True


def test_diagnose_rejects_file_path_as_workspace(tmp_path: Path) -> None:
    """工作区路径指向普通文件时应给出目录错误而非建议对其执行 init。"""
    file_path = tmp_path / "sample.csv"
    file_path.write_text("t,y\n0,1\n", encoding="utf-8")

    report = emberlab.diagnose(file_path)

    assert report.offline_ready is False
    project_check = {item.name: item for item in report.checks}["project"]
    assert project_check.status == "error"
    assert "目录" in project_check.summary
    assert all("emberlab init" not in tip for tip in project_check.remediation)


def test_diagnose_handles_non_utf8_and_invalid_schema_configs(tmp_path: Path) -> None:
    """非 UTF-8 编码、错误字段类型与不兼容 schema_version 均应输出结构化错误而非崩溃。"""
    emberlab.init_project(tmp_path)
    (tmp_path / "emberlab" / "lab.toml").write_bytes(b"\xff\xfe[project]\n")

    non_utf8_report = emberlab.diagnose(tmp_path)
    assert non_utf8_report.offline_ready is False
    non_utf8_project = {item.name: item for item in non_utf8_report.checks}["project"]
    assert non_utf8_project.status == "error"
    assert "lab.toml" in non_utf8_project.missing
    assert "UTF-8" in non_utf8_project.summary
    assert non_utf8_project.remediation

    emberlab.init_project(tmp_path, force=True)
    (tmp_path / "emberlab" / "channels.toml").write_text(
        "schema_version = 1\nchannels = 4\n",
        encoding="utf-8",
    )
    bad_channels_report = emberlab.diagnose(tmp_path)
    assert bad_channels_report.offline_ready is False
    bad_channels = {item.name: item for item in bad_channels_report.checks}["project"]
    assert bad_channels.status == "error"
    assert "channels.toml:channels" in bad_channels.missing

    emberlab.init_project(tmp_path, force=True)
    (tmp_path / "emberlab" / "lab.toml").write_text(
        '[project]\nschema_version = 2\nname = "demo"\n[cache]\nmax_memory_mb = 256\n[paths]\n',
        encoding="utf-8",
    )
    bad_version_report = emberlab.diagnose(tmp_path)
    assert bad_version_report.offline_ready is False
    bad_version = {item.name: item for item in bad_version_report.checks}["project"]
    assert bad_version.status == "error"
    assert "lab.toml:project.schema_version" in bad_version.missing


def test_doctor_subprocess_without_httpx_reports_structured_json(tmp_path: Path) -> None:
    """运行环境无法导入 httpx 时，doctor --json 应返回结构化缺项而非抛 ModuleNotFoundError。"""
    import json
    import os
    import subprocess
    import sys

    emberlab.init_project(tmp_path)
    script = (
        "import importlib.abc, importlib.metadata, sys\n"
        "class _BlockHttpx(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'httpx' or fullname.startswith('httpx.'):\n"
        "            raise ModuleNotFoundError(\"No module named 'httpx'\")\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockHttpx())\n"
        "_orig_version = importlib.metadata.version\n"
        "def _patched_version(name):\n"
        "    if name == 'httpx':\n"
        "        raise importlib.metadata.PackageNotFoundError(name)\n"
        "    return _orig_version(name)\n"
        "importlib.metadata.version = _patched_version\n"
        "from emberlab.cli import main\n"
        "raise SystemExit(main(['doctor', sys.argv[1], '--json']))\n"
    )
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )

    assert proc.returncode == 1
    assert "ModuleNotFoundError" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["offline_ready"] is False
    checks = {item["name"]: item for item in payload["checks"]}
    assert checks["dependencies"]["status"] == "error"
    assert "httpx" in checks["dependencies"]["missing"]
    assert checks["workspace_bridge"]["status"] == "warn"
    assert checks["workspace_bridge"]["remediation"]


