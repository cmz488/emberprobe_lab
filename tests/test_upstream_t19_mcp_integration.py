"""v0.1 T19 上游最小增量补丁、许可保留、证据文档与开发副本真实回环集成测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path
from types import ModuleType

import pytest

from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_DIR = REPO_ROOT / "upstream" / "emberprobe-48c61bce-t19"
PATCH_PATH = UPSTREAM_DIR / "0002-t19-mcp-lab-compute-forwarding.patch"
MANIFEST_PATH = UPSTREAM_DIR / "baseline-manifest.json"
LICENSE_PATH = UPSTREAM_DIR / "LICENSE"
README_PATH = UPSTREAM_DIR / "README.md"
EVIDENCE_MD_PATH = REPO_ROOT / "docs" / "evidence" / "t19-mcp-compute-submission.md"
EVIDENCE_JSON_PATH = REPO_ROOT / "docs" / "evidence" / "t19-mcp-loopback.json"

EXPECTED_PATCH_FILES = frozenset(
    {
        "scripts/test-groups.js",
        "src/agent/client.js",
        "src/composition.js",
        "src/mainViewProvider.js",
        "src/mcp/tools.js",
        "src/services/agentRoutes.js",
        "src/services/labComputeService.js",
        "test/agent-routes.test.js",
        "test/lab-compute-service.test.js",
    }
)


def _load_verifier_module() -> ModuleType:
    """动态加载 scripts/verify_mcp_compute_t19.py 以便单测与回环集成复用。"""
    script_path = REPO_ROOT / "scripts" / "verify_mcp_compute_t19.py"
    spec = importlib.util.spec_from_file_location("verify_mcp_compute_t19", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _extract_patch_targets(patch_text: str) -> set[str]:
    """解析 unified diff 中的全部目标文件路径。"""
    return {
        line[len("+++ b/") :].strip()
        for line in patch_text.splitlines()
        if line.startswith("+++ b/")
    }


def test_t19_upstream_patch_is_minimal_whitespace_clean_and_preserves_license() -> None:
    """确认 T19 补丁最小化、无尾随空白、保留 MIT 许可与基线指纹且不夹带第三方仓库。"""
    assert PATCH_PATH.is_file(), "缺少 T19 上游最小增量补丁文件"
    assert MANIFEST_PATH.is_file(), "缺少 T19 上游 48c61bce 基线指纹清单"
    assert LICENSE_PATH.is_file(), "缺少上游 MIT LICENSE 副本"
    assert README_PATH.is_file(), "缺少 T19 上游补丁说明文档"

    license_text = LICENSE_PATH.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "EmberProbe contributors" in license_text

    patch_text = PATCH_PATH.read_text(encoding="utf-8")
    lines = patch_text.splitlines()
    header_lines = [line for line in lines if line.startswith(("--- ", "+++ "))]
    assert all("/tmp/" not in line for line in header_lines), "补丁头不得硬编码临时路径"
    trailing_ws = [idx + 1 for idx, line in enumerate(lines) if line.endswith((" ", "\t"))]
    assert trailing_ws == [], f"补丁包含尾随空白行：{trailing_ws}"

    targets = _extract_patch_targets(patch_text)
    assert targets == EXPECTED_PATCH_FILES
    assert "--- /dev/null\n+++ b/src/services/labComputeService.js" in patch_text
    assert "--- /dev/null\n+++ b/test/lab-compute-service.test.js" in patch_text

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["upstream_baseline_commit"] == UPSTREAM_BASELINE_COMMIT
    assert manifest["package_version"] == "0.9.7"
    assert "src/mcp/tools.js" in manifest["files_sha256"]

    entries = {item.name for item in UPSTREAM_DIR.iterdir()}
    assert entries == {
        "0002-t19-mcp-lab-compute-forwarding.patch",
        "LICENSE",
        "README.md",
        "baseline-manifest.json",
    }

    readme_text = README_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in readme_text
    assert "v0.9.7 beta" in readme_text
    assert "0001-t11-lab-independent-stream-subscription.patch" in readme_text
    assert "0002-t19-mcp-lab-compute-forwarding.patch" in readme_text
    assert "--dev-dir" in readme_text and "--base-dir" in readme_text


def test_t19_verifier_rejects_missing_invalid_or_unverified_paths(tmp_path: Path) -> None:
    """确认 T19 验证脚本对缺失/无效开发副本或基线路径严格 fail-closed 报错。"""
    verifier = _load_verifier_module()

    with pytest.raises(ValueError, match="EMBERPROBE_UPSTREAM_T19_DEV_DIR"):
        verifier.resolve_upstream_paths("", "")

    missing = tmp_path / "missing-dir"
    with pytest.raises(ValueError, match="无效的上游开发副本目录"):
        verifier.resolve_upstream_paths(missing, "")

    fake_dev = tmp_path / "fake-dev"
    (fake_dev / "src" / "services").mkdir(parents=True)
    (fake_dev / "package.json").write_text('{"version":"0.9.7"}', encoding="utf-8")
    (fake_dev / "src" / "services" / "labStreamService.js").write_text("", encoding="utf-8")
    (fake_dev / "src" / "services" / "labComputeService.js").write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="显式指定的上游基线目录不存在"):
        verifier.resolve_upstream_paths(fake_dev, missing)

    fake_base = tmp_path / "fake-base"
    fake_base.mkdir()
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.resolve_upstream_paths(fake_dev, fake_base)
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.verify_patch_reproducibility(fake_base)


def test_t19_evidence_records_build_version_diff_origin_and_unverified_scope() -> None:
    """确认 T19 证据文档与回环 JSON 明确区分来源、版本差异与未验证真机项。"""
    assert EVIDENCE_MD_PATH.is_file(), "缺少 T19 Markdown 证据记录"
    assert EVIDENCE_JSON_PATH.is_file(), "缺少 T19 JSON 自动化回环验证证据"

    md_text = EVIDENCE_MD_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in md_text
    assert "v0.9.7 beta" in md_text
    assert "未验证证据" in md_text
    assert re.search(r"hardware_executed\s*=\s*false", md_text)

    data = json.loads(EVIDENCE_JSON_PATH.read_text(encoding="utf-8"))
    assert data["ticket"] == "v0.1-T19"
    assert data["issue"] == "#20"
    assert data["verification_origin"] == "local_dev_copy_loopback"
    assert data["hardware_executed"] is False
    assert data["hardware_verified"] is False
    assert data["real_credentials_used"] is False
    assert data["permissions_modified"] is False
    assert data["build_info"]["upstream_baseline_commit"] == UPSTREAM_BASELINE_COMMIT
    assert data["build_info"]["build_version_label"] == "v0.9.7 beta"
    assert all(item["passed"] is True for item in data["scenarios"])
    assert len(data["scenarios"]) == 3
    repro = data["patch_reproducibility"]
    assert repro is not None
    assert repro["git_apply_clean"] is True
    assert repro["stacked_with_t11"] is True
    assert repro["baseline_identity"]["verified"] is True
    assert "test/lab-stream-service.test.js" in repro["upstream_tests_passed"]
    assert "test/lab-compute-service.test.js" in repro["upstream_tests_passed"]


def test_t19_real_dev_copy_loopback_integration() -> None:
    """显式设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR 时运行真实开发副本回环；CI 离线环境跳过。"""
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_T19_DEV_DIR", "").strip()
    raw_base = os.environ.get("EMBERPROBE_UPSTREAM_T19_BASE_DIR", "").strip()
    if not raw_dev and not raw_base:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR，CI/离线环境跳过开发副本回环验证")
    if not raw_dev and raw_base:
        pytest.fail(
            "已设置 EMBERPROBE_UPSTREAM_T19_BASE_DIR 但未设置 EMBERPROBE_UPSTREAM_T19_DEV_DIR"
        )

    verifier = _load_verifier_module()
    dev_dir, base_dir = verifier.resolve_upstream_paths(raw_dev, raw_base or None)
    report = verifier.run_verification(dev_dir, base_dir)
    assert report["hardware_executed"] is False
    assert report["verification_origin"] == "local_dev_copy_loopback"
    assert all(item["passed"] is True for item in report["scenarios"])
    if base_dir is not None:
        assert report["patch_reproducibility"]["git_apply_clean"] is True
        assert report["patch_reproducibility"]["baseline_identity"]["verified"] is True
