"""v0.1 T11 上游最小增量补丁、许可保留、证据文档与开发副本真实回环集成测试。"""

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
UPSTREAM_DIR = REPO_ROOT / "upstream" / "emberprobe-48c61bce"
PATCH_PATH = UPSTREAM_DIR / "0001-t11-lab-independent-stream-subscription.patch"
MANIFEST_PATH = UPSTREAM_DIR / "baseline-manifest.json"
LICENSE_PATH = UPSTREAM_DIR / "LICENSE"
README_PATH = UPSTREAM_DIR / "README.md"
EVIDENCE_MD_PATH = REPO_ROOT / "docs" / "evidence" / "t11-upstream-subscription.md"
EVIDENCE_JSON_PATH = REPO_ROOT / "docs" / "evidence" / "t11-upstream-verification.json"

EXPECTED_PATCH_FILES = frozenset(
    {
        "scripts/test-groups.js",
        "src/composition.js",
        "src/mainViewProvider.js",
        "src/services/agentRoutes.js",
        "src/services/batchedFrameDelivery.js",
        "src/services/chartHistoryFeed.js",
        "src/services/elfViewController.js",
        "src/services/labStreamService.js",
        "src/services/liveWatchController.js",
        "src/services/samplingSessionLauncher.js",
        "test/agent-routes.test.js",
        "test/lab-stream-service.test.js",
    }
)


def _load_verifier_module() -> ModuleType:
    """动态加载 scripts/verify_upstream_t11.py 以便单元测试与回环集成复用。"""
    script_path = REPO_ROOT / "scripts" / "verify_upstream_t11.py"
    spec = importlib.util.spec_from_file_location("verify_upstream_t11", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _extract_patch_targets(patch_text: str) -> set[str]:
    """解析 unified diff 中所有目标文件路径。"""
    targets: set[str] = set()
    for line in patch_text.splitlines():
        if line.startswith("+++ b/"):
            targets.add(line[len("+++ b/") :].strip())
    return targets


def test_t11_upstream_patch_is_minimal_whitespace_clean_and_preserves_license() -> None:
    """确认补丁最小化、无尾随空白、保留上游 MIT 许可与基线指纹清单且不含第三方仓库。"""
    assert PATCH_PATH.is_file(), "缺少 T11 上游最小增量补丁文件"
    assert MANIFEST_PATH.is_file(), "缺少上游 48c61bce 基线 SHA-256 指纹清单"
    assert LICENSE_PATH.is_file(), "缺少上游 MIT LICENSE 副本"
    assert README_PATH.is_file(), "缺少上游补丁说明文档"

    license_text = LICENSE_PATH.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "EmberProbe contributors" in license_text

    patch_text = PATCH_PATH.read_text(encoding="utf-8")
    lines = patch_text.splitlines()
    header_lines = [line for line in lines if line.startswith(("--- ", "+++ "))]
    assert all("/tmp/" not in line for line in header_lines), "补丁头不得硬编码本机临时目录路径"
    trailing_ws = [idx + 1 for idx, line in enumerate(lines) if line.endswith((" ", "\t"))]
    assert trailing_ws == [], f"补丁不得包含尾随空白行：{trailing_ws}"

    targets = _extract_patch_targets(patch_text)
    assert targets == EXPECTED_PATCH_FILES
    assert "--- /dev/null\n+++ b/src/services/labStreamService.js" in patch_text
    assert "--- /dev/null\n+++ b/test/lab-stream-service.test.js" in patch_text

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["upstream_baseline_commit"] == UPSTREAM_BASELINE_COMMIT
    assert manifest["package_version"] == "0.9.7"
    assert "package.json" in manifest["files_sha256"]

    # 确认目录内仅含最小补丁、指纹清单、许可与说明，未提交完整第三方仓库。
    entries = {item.name for item in UPSTREAM_DIR.iterdir()}
    assert entries == {
        "0001-t11-lab-independent-stream-subscription.patch",
        "LICENSE",
        "README.md",
        "baseline-manifest.json",
    }

    readme_text = README_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in readme_text
    assert "v0.9.7 beta" in readme_text
    assert "--dev-dir" in readme_text and "--base-dir" in readme_text


def test_t11_verifier_rejects_missing_invalid_or_unverified_paths(tmp_path: Path) -> None:
    """确认验证脚本拒绝缺失/无效显式路径，且不会把任意目录误认作 48c61bce 基线。"""
    verifier = _load_verifier_module()

    with pytest.raises(ValueError, match="EMBERPROBE_UPSTREAM_DEV_DIR"):
        verifier.resolve_upstream_paths("", "")

    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValueError, match="无效的上游开发副本目录"):
        verifier.resolve_upstream_paths(missing, "")

    fake_dev = tmp_path / "fake-dev"
    (fake_dev / "src" / "services").mkdir(parents=True)
    (fake_dev / "package.json").write_text('{"version":"0.9.7"}', encoding="utf-8")
    (fake_dev / "src" / "services" / "labStreamService.js").write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="显式指定的上游基线目录不存在"):
        verifier.resolve_upstream_paths(fake_dev, missing)

    fake_base = tmp_path / "fake-base"
    fake_base.mkdir()
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.resolve_upstream_paths(fake_dev, fake_base)
    with pytest.raises(ValueError, match="基线目录缺少预期文件"):
        verifier.verify_patch_reproducibility(fake_base)


def test_t11_evidence_records_build_version_diff_origin_and_scope() -> None:
    """确认证据记录显式区分 CI 与本地回环来源，注明构建版本、与正式版差异及无硬件范围。"""
    assert EVIDENCE_MD_PATH.is_file(), "缺少 T11 Markdown 证据记录"
    assert EVIDENCE_JSON_PATH.is_file(), "缺少 T11 JSON 自动化验证证据"

    md_text = EVIDENCE_MD_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in md_text
    assert "v0.9.7 beta" in md_text
    assert "与正式版差异" in md_text
    assert "实测范围" in md_text
    assert re.search(r"hardware_executed\s*=\s*false", md_text)

    data = json.loads(EVIDENCE_JSON_PATH.read_text(encoding="utf-8"))
    assert data["ticket"] == "v0.1-T11"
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
    assert repro["baseline_identity"]["verified"] is True
    assert repro["baseline_identity"]["expected_commit"] == UPSTREAM_BASELINE_COMMIT


def test_t11_real_dev_copy_loopback_integration() -> None:
    """显式设置 EMBERPROBE_UPSTREAM_DEV_DIR 时执行真实回环验证；未设置时仅在 CI/离线环境跳过。

    若显式设置了无效的 EMBERPROBE_UPSTREAM_DEV_DIR 或 EMBERPROBE_UPSTREAM_BASE_DIR，
    本测试必须报错失败，严禁静默跳过或忽略无效基线路径。
    """
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", "").strip()
    raw_base = os.environ.get("EMBERPROBE_UPSTREAM_BASE_DIR", "").strip()
    if not raw_dev and not raw_base:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_DEV_DIR，CI/离线环境跳过本地开发副本回环验证")
    if not raw_dev and raw_base:
        pytest.fail("已设置 EMBERPROBE_UPSTREAM_BASE_DIR 但未设置 EMBERPROBE_UPSTREAM_DEV_DIR")

    verifier = _load_verifier_module()
    dev_dir, base_dir = verifier.resolve_upstream_paths(raw_dev, raw_base or None)
    report = verifier.run_verification(dev_dir, base_dir)
    assert report["hardware_executed"] is False
    assert report["verification_origin"] == "local_dev_copy_loopback"
    assert all(item["passed"] is True for item in report["scenarios"])
    if base_dir is not None:
        assert report["patch_reproducibility"]["git_apply_clean"] is True
        assert report["patch_reproducibility"]["baseline_identity"]["verified"] is True
