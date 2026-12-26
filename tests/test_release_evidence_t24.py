"""v0.1 T24 跨平台安装启动、固定录制重放与 A1–A14 发布门禁测试套件。"""

from __future__ import annotations

import copy
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import emberlab
from emberlab.release_evidence import (
    REQUIRED_CRITERIA_IDS,
    compare_cross_platform_replays,
    load_release_evidence_bundle,
    parse_platform_replay_evidence,
    parse_release_evidence_bundle,
    render_release_evidence_markdown,
    verify_release_evidence_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_cross_platform_t24  # noqa: E402
import verify_release_evidence_t24  # noqa: E402


def _emberlab_exe() -> Path:
    """定位当前虚拟环境内的 emberlab CLI 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """以真实独立子进程执行 emberlab CLI。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60.0,
        check=False,
    )


def _make_platform_doc(
    *,
    os_name: str,
    platform_label: str,
    machine: str,
    exec_env: str = "ci_github_actions",
    ci_run_url: str | None = "https://github.com/cmz488/emberprobe_lab/actions/runs/999",
) -> dict[str, Any]:
    """构造单平台脱敏安装、启动与固定录制离线重放测试样例。"""
    sha_rec = "a" * 64
    sha_aux = "b" * 64
    sha_script = "c" * 64
    return {
        "schema_version": 1,
        "generated_at": "2026-12-26T12:00:00+00:00",
        "os_name": os_name,
        "platform_label": platform_label,
        "machine": machine,
        "python_version": "3.12.12",
        "package_name": "emberprobe-lab",
        "package_version": "0.1.0",
        "git_commit_sha": "1234567890abcdef1234567890abcdef12345678",
        "execution_environment": exec_env,
        "ci_run_url": ci_run_url,
        "ci_job_url": None,
        "hardware_executed": False,
        "hardware_verified": False,
        "real_credentials_used": False,
        "isolated_temp_projects_only": True,
        "install_and_start": {
            "version_returncode": 0,
            "cli_version_output": "emberlab 0.1.0",
            "doctor_before_init_returncode": 1,
            "doctor_before_init_offline_ready": False,
            "init_returncode": 0,
            "doctor_after_init_returncode": 0,
            "doctor_after_init_offline_ready": True,
            "doctor_after_init_online_ready": False,
            "start_returncode": 0,
            "start_backend_state": "running",
            "start_kernel_state": "idle",
            "status_returncode": 0,
            "status_backend_state": "running",
            "status_kernel_generation": 1,
            "stop_returncode": 0,
            "stop_new_state": "stopped",
        },
        "replays": [
            {
                "case_id": "temperature_stats_replay",
                "dataset_id": "sample-thermal-recording-v1",
                "session_id": "rec-thermal-001",
                "firmware": "stm32f4-thermal-demo@0.1.0",
                "evidence_origin": "simulated_recording",
                "recording_canonical_sha256": sha_rec,
                "auxiliary_recording_canonical_sha256": None,
                "script_sha256": sha_script,
                "snapshot_code_sha256": sha_script,
                "parent_run_id": f"run-parent-{os_name.lower()}-1",
                "replay_run_id": f"run-replay-{os_name.lower()}-1",
                "parent_dir_sha256_unchanged": True,
                "replay_verdict": "matched",
                "within_tolerance": True,
                "code_executed": True,
                "hardware_access_allowed": False,
                "blocked_hardware_attempts": 0,
                "report_offline_verify_passed": None,
                "ranking_verified": None,
                "candidate_ranking": [],
                "numeric_outputs": {
                    "temperature_mean_c": 25.0,
                    "temperature_valid_count": 6.0,
                },
            },
            {
                "case_id": "thermal_pid_report_replay",
                "dataset_id": "sample-thermal-step-fit-v1",
                "session_id": "rec-thermal-step-fit-001",
                "firmware": "stm32f4-thermal-bench@0.2.0",
                "evidence_origin": "simulated_recording",
                "recording_canonical_sha256": sha_rec,
                "auxiliary_recording_canonical_sha256": sha_aux,
                "script_sha256": sha_script,
                "snapshot_code_sha256": sha_script,
                "parent_run_id": f"run-parent-{os_name.lower()}-2",
                "replay_run_id": f"run-replay-{os_name.lower()}-2",
                "parent_dir_sha256_unchanged": True,
                "replay_verdict": "matched",
                "within_tolerance": True,
                "code_executed": True,
                "hardware_access_allowed": False,
                "blocked_hardware_attempts": 0,
                "report_offline_verify_passed": True,
                "ranking_verified": True,
                "candidate_ranking": ["cand-003", "cand-001", "baseline"],
                "numeric_outputs": {
                    "model_gain": 1.25,
                    "holdout_rmse": 0.12,
                },
            },
        ],
        "passed": True,
    }


def _make_honest_bundle() -> dict[str, Any]:
    """构造如实标注未实机验证状态的合法 A1–A14 汇总包。"""
    linux_doc = _make_platform_doc(
        os_name="Linux",
        platform_label="Linux 6.8 (x86_64)",
        machine="x86_64",
    )
    win_doc = _make_platform_doc(
        os_name="Windows",
        platform_label="Windows 10 (AMD64)",
        machine="AMD64",
    )
    return verify_release_evidence_t24.build_release_bundle_dict(linux_doc, win_doc)


def test_cross_platform_comparison_accepts_matching_linux_and_windows() -> None:
    """Linux 与 Windows 使用同一固定录制且数值在容差内时核对通过。"""
    linux_ev = parse_platform_replay_evidence(
        _make_platform_doc(os_name="Linux", platform_label="Linux 6.8 (x86_64)", machine="x86_64")
    )
    win_doc = _make_platform_doc(
        os_name="Windows", platform_label="Windows 10 (AMD64)", machine="AMD64"
    )
    win_doc["replays"][1]["numeric_outputs"]["holdout_rmse"] += 1e-12
    win_ev = parse_platform_replay_evidence(win_doc)

    result = compare_cross_platform_replays(linux_ev, win_ev)
    assert result.passed is True
    assert result.hardware_executed is False
    assert result.hardware_verified is False
    assert len(result.cases) == 2
    assert all(case.recording_sha256_matched for case in result.cases)
    assert all(case.all_metrics_within_tolerance for case in result.cases)


@pytest.mark.parametrize(
    ("mutator_name", "mutate"),
    [
        ("same_os_linux_pair", lambda l_doc, w_doc: w_doc.__setitem__("os_name", "Linux")),
        (
            "recording_sha_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][0].__setitem__(
                "recording_canonical_sha256", "f" * 64
            ),
        ),
        (
            "aux_recording_sha_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][1].__setitem__(
                "auxiliary_recording_canonical_sha256", "e" * 64
            ),
        ),
        (
            "script_sha_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][0].__setitem__("script_sha256", "d" * 64),
        ),
        (
            "numeric_drift",
            lambda l_doc, w_doc: w_doc["replays"][0]["numeric_outputs"].__setitem__(
                "temperature_mean_c", 26.5
            ),
        ),
        (
            "ranking_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][1].__setitem__(
                "candidate_ranking", ["cand-001", "cand-003", "baseline"]
            ),
        ),
        (
            "hardware_access_allowed_in_offline_replay",
            lambda l_doc, w_doc: l_doc["replays"][0].__setitem__("hardware_access_allowed", True),
        ),
        (
            "claim_hardware_verified_on_ci_replay",
            lambda l_doc, w_doc: l_doc.__setitem__("hardware_verified", True),
        ),
        (
            "install_start_failed",
            lambda l_doc, w_doc: w_doc["install_and_start"].__setitem__("start_returncode", 1),
        ),
        (
            "parent_dir_mutated",
            lambda l_doc, w_doc: w_doc["replays"][0].__setitem__(
                "parent_dir_sha256_unchanged", False
            ),
        ),
        (
            "path_leak_linux_home",
            lambda l_doc, w_doc: l_doc.__setitem__("platform_label", "Linux /home/dev/work"),
        ),
        (
            "path_leak_windows_user",
            lambda l_doc, w_doc: w_doc.__setitem__(
                "platform_label", r"Windows C:\Users\runner\work"
            ),
        ),
        (
            "token_leak_bearer",
            lambda l_doc, w_doc: l_doc.__setitem__("platform_label", "Linux Bearer secret123"),
        ),
    ],
)
def test_cross_platform_comparison_rejects_tampering_and_leaks(
    mutator_name: str,
    mutate: Any,
) -> None:
    """跨平台比对必须 fail-closed 拒收同平台伪装、SHA/数值漂移、硬件越界与路径凭据泄漏。"""
    linux_doc = _make_platform_doc(
        os_name="Linux", platform_label="Linux 6.8 (x86_64)", machine="x86_64"
    )
    win_doc = _make_platform_doc(
        os_name="Windows", platform_label="Windows 10 (AMD64)", machine="AMD64"
    )
    mutate(linux_doc, win_doc)

    result = compare_cross_platform_replays(
        parse_platform_replay_evidence(linux_doc),
        parse_platform_replay_evidence(win_doc),
    )
    assert result.passed is False, f"{mutator_name} 应被拒收"
    assert result.issues


def test_release_evidence_blocks_release_when_hardware_unverified_and_renders_markdown(
    tmp_path: Path,
) -> None:
    """无实机证据时：如实核对返回 software_passed=True 且强制 release_ready=False。"""
    bundle_doc = _make_honest_bundle()
    bundle = parse_release_evidence_bundle(bundle_doc)
    report = verify_release_evidence_bundle(bundle)

    assert report.software_verification_passed is True
    assert report.cross_platform_passed is True
    assert report.release_ready is False
    assert report.all_criteria_passed is False
    assert report.release_status == "release_blocked_unverified_hardware"
    assert report.ci_platforms_covered == ("Linux", "Windows")
    assert report.hardware_platforms_covered == ()
    assert set(c.criterion_id for c in report.criteria) == set(REQUIRED_CRITERIA_IDS)
    assert "A1" in report.unverified_criteria_ids
    assert "A14" in report.unverified_criteria_ids
    assert report.issues == ()

    md = render_release_evidence_markdown(report)
    assert "禁止标为已发布通过" in md
    assert "A1" in md and "A14" in md

    # 通过真实 CLI 验证 verify-release 与 --require-release-ready 退出码门禁。
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    out_json = tmp_path / "report.json"
    out_md = tmp_path / "report.md"

    proc_sw = _run_cli(
        "verify-release",
        str(bundle_path),
        "--output",
        str(out_json),
        "--markdown",
        str(out_md),
        "--json",
        cwd=tmp_path,
    )
    assert proc_sw.returncode == 0, proc_sw.stderr
    cli_doc = json.loads(proc_sw.stdout)
    assert cli_doc["release_ready"] is False
    assert cli_doc["release_status"] == "release_blocked_unverified_hardware"
    assert out_json.is_file() and out_md.is_file()

    proc_gate = _run_cli(
        "verify-release",
        str(bundle_path),
        "--require-release-ready",
        "--json",
        cwd=tmp_path,
    )
    assert proc_gate.returncode == 1


def test_release_evidence_negative_self_tests_block_all_spoofing_vectors() -> None:
    """7 组防伪造与一致性负例（含伪称已发布、伪造 A1 实机与缺项）必须全部拦截。"""
    bundle_doc = _make_honest_bundle()
    results = verify_release_evidence_t24.run_negative_self_tests(bundle_doc)
    assert len(results) == 7
    assert all(item["rejected_as_expected"] for item in results)


def test_release_evidence_allows_release_ready_only_with_complete_real_hardware() -> None:
    """仅当 A1–A14 全部非占位真实硬件证据齐备且双平台一致时才允许 release_ready=True。"""
    bundle_doc = _make_honest_bundle()
    for entry in bundle_doc["criteria"]:
        if entry["hardware_required"]:
            entry["hardware_status"] = "verified"
            entry["hardware_platforms_covered"] = ["Linux"]
            entry["hardware_profile"] = "STM32F407VGT6 + NTC-10k + CMSIS-DAP"
            entry["firmware_info"] = "thermal_bench.elf@9f86d081884c7d65"
            entry["unverified_gaps"] = []
    bundle_doc["claimed_release_ready"] = True
    bundle_doc["claimed_all_criteria_passed"] = True
    bundle_doc["claimed_release_status"] = "release_ready"

    report = verify_release_evidence_bundle(parse_release_evidence_bundle(bundle_doc))
    assert report.software_verification_passed is True
    assert report.release_ready is True
    assert report.all_criteria_passed is True
    assert report.release_status == "release_ready"
    assert report.hardware_platforms_covered == ("Linux",)


def test_real_cli_cross_platform_install_start_and_fixed_recording_replay() -> None:
    """在当前操作系统执行真实安装、启动、固定录制固化与脱机重放端到端验证。"""
    payload = verify_cross_platform_t24.run_cross_platform_verification()
    parsed = parse_platform_replay_evidence(payload)

    assert parsed.passed is True
    assert parsed.os_name == platform.system()
    assert parsed.hardware_executed is False
    assert parsed.hardware_verified is False
    assert parsed.real_credentials_used is False
    assert parsed.isolated_temp_projects_only is True
    assert parsed.install_and_start.init_returncode == 0
    assert parsed.install_and_start.start_backend_state == "running"
    assert parsed.install_and_start.stop_new_state == "stopped"
    assert [r.case_id for r in parsed.replays] == [
        "temperature_stats_replay",
        "mechanical_damping_report_replay",
        "thermal_pid_report_replay",
    ]
    for rec in parsed.replays:
        assert rec.parent_dir_sha256_unchanged is True
        assert rec.replay_verdict == "matched"
        assert rec.hardware_access_allowed is False
        assert rec.blocked_hardware_attempts == 0

    # 与固定样例规范 SHA-256 精确一致。
    assert parsed.replays[0].recording_canonical_sha256 == emberlab.canonical_json_sha256(
        emberlab.sample_recording_path()
    )
    assert parsed.replays[1].recording_canonical_sha256 == emberlab.canonical_json_sha256(
        emberlab.sample_mechanical_decay_recording_path()
    )
    assert parsed.replays[2].recording_canonical_sha256 == emberlab.canonical_json_sha256(
        emberlab.sample_thermal_step_fit_recording_path()
    )
    assert parsed.replays[2].auxiliary_recording_canonical_sha256 == emberlab.canonical_json_sha256(
        emberlab.sample_thermal_step_holdout_recording_path()
    )
    from emberlab._release_evidence_checks import _scan_sensitive_leaks

    assert _scan_sensitive_leaks(payload, "local_replay") == []


def test_repo_t24_evidence_bundle_if_present_is_consistent_and_blocks_release() -> None:
    """若仓库已固化 T24 首版证据汇总包，核对全部引用路径真实存在且强制禁止标为已发布。"""
    bundle_path = REPO_ROOT / "docs" / "evidence" / "t24-v0.1-evidence-bundle.json"
    if not bundle_path.is_file():
        pytest.skip("尚未固化双平台 CI 汇总包 t24-v0.1-evidence-bundle.json")

    bundle = load_release_evidence_bundle(bundle_path)
    report = verify_release_evidence_bundle(bundle)
    assert report.software_verification_passed is True
    assert report.cross_platform_passed is True
    assert report.release_ready is False
    assert report.release_status == "release_blocked_unverified_hardware"

    for entry in bundle.criteria:
        for ref in entry.evidence_refs:
            assert (REPO_ROOT / ref).exists(), f"{entry.criterion_id} 引用路径不存在：{ref}"


def test_parse_rejects_malformed_bundle_fail_closed() -> None:
    """解析器对缺失或非法布尔/SHA/状态字段必须严格抛 ValueError。"""
    bad = copy.deepcopy(_make_honest_bundle())
    bad["claimed_release_ready"] = "false"
    with pytest.raises(ValueError, match="严格布尔值"):
        parse_release_evidence_bundle(bad)

    bad_sha = copy.deepcopy(_make_honest_bundle())
    bad_sha["linux_replay"]["replays"][0]["recording_canonical_sha256"] = "not-a-sha"
    with pytest.raises(ValueError, match="SHA-256"):
        parse_release_evidence_bundle(bad_sha)
