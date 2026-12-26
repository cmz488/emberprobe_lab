"""v0.1 T11 上游最小增量补丁、许可保留、证据文档与开发副本真实回环集成测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_DIR = REPO_ROOT / "upstream" / "emberprobe-48c61bce"
PATCH_PATH = UPSTREAM_DIR / "0001-t11-lab-independent-stream-subscription.patch"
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


def _extract_patch_targets(patch_text: str) -> set[str]:
    """解析 unified diff 中所有目标文件路径。"""
    targets: set[str] = set()
    for line in patch_text.splitlines():
        if line.startswith("+++ b/"):
            targets.add(line[len("+++ b/") :].strip())
    return targets


def test_t11_upstream_patch_is_minimal_and_preserves_license() -> None:
    """确认补丁最小化、保留上游 MIT 许可、不包含完整第三方仓库且声明版本差异。"""
    assert PATCH_PATH.is_file(), "缺少 T11 上游最小增量补丁文件"
    assert LICENSE_PATH.is_file(), "缺少上游 MIT LICENSE 副本"
    assert README_PATH.is_file(), "缺少上游补丁说明文档"

    license_text = LICENSE_PATH.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "EmberProbe contributors" in license_text

    patch_text = PATCH_PATH.read_text(encoding="utf-8")
    header_lines = [
        line for line in patch_text.splitlines() if line.startswith(("--- ", "+++ "))
    ]
    assert all("/tmp/" not in line for line in header_lines), "补丁头不得硬编码本机临时目录路径"
    targets = _extract_patch_targets(patch_text)
    assert targets == EXPECTED_PATCH_FILES
    assert "--- /dev/null\n+++ b/src/services/labStreamService.js" in patch_text
    assert "--- /dev/null\n+++ b/test/lab-stream-service.test.js" in patch_text

    # 确认目录内仅含最小补丁、许可与说明，未提交完整第三方仓库。
    entries = {item.name for item in UPSTREAM_DIR.iterdir()}
    assert entries == {
        "0001-t11-lab-independent-stream-subscription.patch",
        "LICENSE",
        "README.md",
    }

    readme_text = README_PATH.read_text(encoding="utf-8")
    assert UPSTREAM_BASELINE_COMMIT in readme_text
    assert "v0.9.7 beta" in readme_text
    assert "正式版" in readme_text


def test_t11_evidence_records_build_version_diff_and_scope() -> None:
    """确认证据记录显式注明构建版本、与正式版差异、无硬件范围及全部验收场景。"""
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
    assert data["hardware_executed"] is False
    assert data["hardware_verified"] is False
    assert data["real_credentials_used"] is False
    assert data["permissions_modified"] is False
    assert data["build_info"]["upstream_baseline_commit"] == UPSTREAM_BASELINE_COMMIT
    assert data["build_info"]["build_version_label"] == "v0.9.7 beta"
    assert all(item["passed"] is True for item in data["scenarios"])
    assert len(data["scenarios"]) == 3


def test_t11_real_dev_copy_loopback_integration() -> None:
    """若本地存在隔离上游开发副本，执行真实 HTTP AgentBridge 与采样管线联调验证。"""
    dev_dir = Path(os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", "/tmp/ep-t11-brief.Mpw9XSLg/dev"))
    if not (dev_dir / "src" / "services" / "labStreamService.js").is_file():
        pytest.skip("CI 或离线环境未挂载本地上游开发副本，跳过实时回环集成验证")

    script_path = REPO_ROOT / "scripts" / "verify_upstream_t11.py"
    spec = importlib.util.spec_from_file_location("verify_upstream_t11", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run_verification = module.run_verification

    base_candidate = Path(
        os.environ.get("EMBERPROBE_UPSTREAM_BASE_DIR", "/tmp/ep-upstream.UQUIFTBO/base")
    )
    base_dir = base_candidate if base_candidate.is_dir() else None
    report = run_verification(dev_dir, base_dir)
    assert report["hardware_executed"] is False
    assert all(item["passed"] is True for item in report["scenarios"])
    if base_dir is not None:
        assert report["patch_reproducibility"]["git_apply_clean"] is True
