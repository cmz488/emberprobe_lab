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
from emberlab._release_evidence_checks import _scan_sensitive_leaks
from emberlab.release_evidence import (
    EXPECTED_FIXED_CASE_IDS,
    REQUIRED_CRITERIA_IDS,
    compare_cross_platform_replays,
    expected_fixed_replay_specs,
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
    ci_job_name: str | None = None,
) -> dict[str, Any]:
    """构造绑定仓库真实固定录制样本的单平台脱敏证据样例。"""
    specs = expected_fixed_replay_specs()
    t_spec = specs["temperature_stats_replay"]
    d_spec = specs["mechanical_damping_report_replay"]
    p_spec = specs["thermal_pid_report_replay"]
    sha_script = "c" * 64
    resolved_job = (
        ci_job_name
        if ci_job_name is not None
        else (f"test-and-smoke ({os_name})" if exec_env == "ci_github_actions" else None)
    )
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
        "ci_run_url": ci_run_url if exec_env == "ci_github_actions" else None,
        "ci_job_name": resolved_job,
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
                "case_id": t_spec.case_id,
                "dataset_id": t_spec.dataset_id,
                "session_id": t_spec.session_id,
                "firmware": t_spec.firmware,
                "evidence_origin": t_spec.evidence_origin,
                "recording_canonical_sha256": t_spec.recording_canonical_sha256,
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
                    "moving_avg_last_c": 28.0,
                    "temperature_max_c": 30.0,
                    "temperature_mean_c": 25.0,
                    "temperature_min_c": 20.0,
                    "temperature_std_c": 3.7416573867739413,
                    "temperature_valid_count": 6.0,
                    "voltage_invalid_count": 1.0,
                    "voltage_mean_v": 3.3,
                    "voltage_missing_count": 1.0,
                    "voltage_valid_count": 4.0,
                },
            },
            {
                "case_id": d_spec.case_id,
                "dataset_id": d_spec.dataset_id,
                "session_id": d_spec.session_id,
                "firmware": d_spec.firmware,
                "evidence_origin": d_spec.evidence_origin,
                "recording_canonical_sha256": d_spec.recording_canonical_sha256,
                "auxiliary_recording_canonical_sha256": None,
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
                "ranking_verified": None,
                "candidate_ranking": [],
                "numeric_outputs": {
                    "damped_freq_hz": 2.1461611647832393,
                    "damping_ratio": 0.04689186424650234,
                    "fit_rmse": 0.640975302148642,
                    "natural_freq_hz": 2.1485246030744243,
                    "ready_for_tuning": 0.0,
                },
            },
            {
                "case_id": p_spec.case_id,
                "dataset_id": p_spec.dataset_id,
                "session_id": p_spec.session_id,
                "firmware": p_spec.firmware,
                "evidence_origin": p_spec.evidence_origin,
                "recording_canonical_sha256": p_spec.recording_canonical_sha256,
                "auxiliary_recording_canonical_sha256": (
                    p_spec.auxiliary_recording_canonical_sha256
                ),
                "script_sha256": sha_script,
                "snapshot_code_sha256": sha_script,
                "parent_run_id": f"run-parent-{os_name.lower()}-3",
                "replay_run_id": f"run-replay-{os_name.lower()}-3",
                "parent_dir_sha256_unchanged": True,
                "replay_verdict": "matched",
                "within_tolerance": True,
                "code_executed": True,
                "hardware_access_allowed": False,
                "blocked_hardware_attempts": 0,
                "report_offline_verify_passed": True,
                "ranking_verified": True,
                "candidate_ranking": ["baseline", "cand-010", "cand-002"],
                "numeric_outputs": {
                    "baseline_iae": 438.18424667645104,
                    "best_candidate_iae": 18.860462008009748,
                    "candidate_count": 11.0,
                    "holdout_bias": 0.023547067001113673,
                    "holdout_r2": 0.9998046662898146,
                    "holdout_rmse": 0.0950342534028087,
                    "model_gain": 0.8004427907759966,
                    "model_tau": 2.203480471733748,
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
    """Linux 与 Windows 使用仓库绑定固定录制且数值在容差内时核对通过。"""
    linux_ev = parse_platform_replay_evidence(
        _make_platform_doc(os_name="Linux", platform_label="Linux 6.8 (x86_64)", machine="x86_64")
    )
    win_doc = _make_platform_doc(
        os_name="Windows", platform_label="Windows 10 (AMD64)", machine="AMD64"
    )
    win_doc["replays"][2]["numeric_outputs"]["holdout_rmse"] += 1e-12
    win_ev = parse_platform_replay_evidence(win_doc)

    result = compare_cross_platform_replays(linux_ev, win_ev)
    assert result.passed is True
    assert result.hardware_executed is False
    assert result.hardware_verified is False
    assert [c.case_id for c in result.cases] == list(EXPECTED_FIXED_CASE_IDS)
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
            "both_sides_arbitrary_sha_not_matching_repo_sample",
            lambda l_doc, w_doc: (
                l_doc["replays"][0].__setitem__("recording_canonical_sha256", "a" * 64),
                w_doc["replays"][0].__setitem__("recording_canonical_sha256", "a" * 64),
            ),
        ),
        (
            "both_sides_arbitrary_case_id_rejected",
            lambda l_doc, w_doc: (
                l_doc["replays"][0].__setitem__("case_id", "c1"),
                w_doc["replays"][0].__setitem__("case_id", "c1"),
            ),
        ),
        (
            "both_sides_wrong_dataset_metadata_rejected",
            lambda l_doc, w_doc: (
                l_doc["replays"][0].__setitem__("dataset_id", "fake-dataset"),
                w_doc["replays"][0].__setitem__("dataset_id", "fake-dataset"),
            ),
        ),
        (
            "aux_recording_sha_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][2].__setitem__(
                "auxiliary_recording_canonical_sha256", "e" * 64
            ),
        ),
        (
            "script_sha_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][0].__setitem__("script_sha256", "d" * 64),
        ),
        (
            "git_commit_sha_mismatch",
            lambda l_doc, w_doc: (
                l_doc.__setitem__("git_commit_sha", "1111111"),
                w_doc.__setitem__("git_commit_sha", "2222222"),
            ),
        ),
        (
            "package_version_mismatch",
            lambda l_doc, w_doc: w_doc.__setitem__("package_version", "0.2.0"),
        ),
        (
            "python_minor_version_mismatch",
            lambda l_doc, w_doc: w_doc.__setitem__("python_version", "3.13.1"),
        ),
        (
            "ci_run_url_mismatch",
            lambda l_doc, w_doc: w_doc.__setitem__(
                "ci_run_url", "https://github.com/cmz488/emberprobe_lab/actions/runs/888"
            ),
        ),
        (
            "ci_run_url_forged_domain",
            lambda l_doc, w_doc: (
                l_doc.__setitem__("ci_run_url", "https://example.com/fake/run/1"),
                w_doc.__setitem__("ci_run_url", "https://example.com/fake/run/1"),
            ),
        ),
        (
            "ci_missing_job_name",
            lambda l_doc, w_doc: w_doc.__setitem__("ci_job_name", None),
        ),
        (
            "numeric_drift",
            lambda l_doc, w_doc: w_doc["replays"][0]["numeric_outputs"].__setitem__(
                "temperature_mean_c", 26.5
            ),
        ),
        (
            "ranking_mismatch",
            lambda l_doc, w_doc: w_doc["replays"][2].__setitem__(
                "candidate_ranking", ["cand-010", "baseline", "cand-002"]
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
    """跨平台比对必须 fail-closed 拒收同平台伪装、假样本 SHA、来源失配、数值漂移与泄漏。"""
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
    temp_sha = expected_fixed_replay_specs()["temperature_stats_replay"].recording_canonical_sha256
    assert temp_sha in md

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
    assert cli_doc["software_verification_passed"] is True
    assert cli_doc["release_ready"] is False
    assert cli_doc["release_status"] == "release_blocked_unverified_hardware"
    assert cli_doc["issues"] == []
    assert out_json.is_file() and out_md.is_file()

    proc_gate = _run_cli(
        "verify-release",
        str(bundle_path),
        "--require-release-ready",
        "--json",
        cwd=tmp_path,
    )
    assert proc_gate.returncode == 1
    gate_doc = json.loads(proc_gate.stdout)
    assert gate_doc["software_verification_passed"] is True
    assert gate_doc["release_ready"] is False
    assert gate_doc["release_status"] == "release_blocked_unverified_hardware"
    assert gate_doc["issues"] == []


def test_release_evidence_negative_self_tests_block_all_spoofing_vectors() -> None:
    """10 组防伪造、仓库样本绑定与来源一致性负例必须全部拦截。"""
    bundle_doc = _make_honest_bundle()
    results = verify_release_evidence_t24.run_negative_self_tests(bundle_doc)
    assert len(results) == 10
    assert all(item["rejected_as_expected"] for item in results)


def test_release_evidence_rejects_text_only_hardware_and_release_ready_spoofing(
    tmp_path: Path,
) -> None:
    """仅改写声明文字（哪怕硬件/固件描述逼真）绝不可绕过门禁开放 release_ready=True。"""
    bundle_doc = _make_honest_bundle()
    for entry in bundle_doc["criteria"]:
        if entry["hardware_required"]:
            entry["hardware_status"] = "verified"
            entry["hardware_platforms_covered"] = ["Linux"]
            entry["hardware_profile"] = "STM32F407VGT6 + NTC-10k + CMSIS-DAP"
            entry["firmware_info"] = "realistic-looking.elf@deadbeefcafebabe"
            entry["unverified_gaps"] = []
    bundle_doc["claimed_release_ready"] = True
    bundle_doc["claimed_all_criteria_passed"] = True
    bundle_doc["claimed_release_status"] = "release_ready"

    report = verify_release_evidence_bundle(parse_release_evidence_bundle(bundle_doc))
    assert report.software_verification_passed is False
    assert report.release_ready is False
    assert report.all_criteria_passed is False
    assert report.release_status == "release_blocked_verification_failed"
    assert report.hardware_platforms_covered == ()
    assert any("不接受纯文本声明" in msg for msg in report.issues)

    # CLI 无论是否启用 --require-release-ready 均必须返回退出码 1。
    spoofed = tmp_path / "spoofed_bundle.json"
    spoofed.write_text(json.dumps(bundle_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    assert _run_cli("verify-release", str(spoofed), "--json", cwd=tmp_path).returncode == 1
    assert (
        _run_cli(
            "verify-release", str(spoofed), "--require-release-ready", "--json", cwd=tmp_path
        ).returncode
        == 1
    )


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
    assert [r.case_id for r in parsed.replays] == list(EXPECTED_FIXED_CASE_IDS)
    for rec in parsed.replays:
        assert rec.parent_dir_sha256_unchanged is True
        assert rec.replay_verdict == "matched"
        assert rec.hardware_access_allowed is False
        assert rec.blocked_hardware_attempts == 0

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
    assert _scan_sensitive_leaks(payload, "local_replay") == []


def test_repo_t24_evidence_bundle_is_present_consistent_and_blocks_release() -> None:
    """核对仓库固化的双平台 CI 证据与 A1–A14 汇总包真实存在、自洽且强制禁止标为已发布。"""
    linux_path = REPO_ROOT / "docs" / "evidence" / "t24-replay-linux-ci.json"
    win_path = REPO_ROOT / "docs" / "evidence" / "t24-replay-windows-ci.json"
    bundle_path = REPO_ROOT / "docs" / "evidence" / "t24-v0.1-evidence-bundle.json"
    assert linux_path.is_file()
    assert win_path.is_file()
    assert bundle_path.is_file()

    bundle = load_release_evidence_bundle(bundle_path)
    assert bundle.linux_replay == emberlab.load_platform_replay_evidence(linux_path)
    assert bundle.windows_replay == emberlab.load_platform_replay_evidence(win_path)
    report = verify_release_evidence_bundle(bundle)
    assert report.software_verification_passed is True
    assert report.cross_platform_passed is True
    assert report.release_ready is False
    assert report.all_criteria_passed is False
    assert report.release_status == "release_blocked_unverified_hardware"
    assert report.hardware_platforms_covered == ()
    assert report.issues == ()

    for entry in bundle.criteria:
        for ref in entry.evidence_refs:
            assert (REPO_ROOT / ref).exists(), f"{entry.criterion_id} 引用路径不存在：{ref}"


def test_replay_guard_assertion_helper_fails_closed() -> None:
    """三组重放共用守卫断言遇到任意异常标志必须抛错并使验证脚本非零退出。"""
    verify_cross_platform_t24._assert_replay_guard_fields(
        "ok_case",
        replay_verdict="matched",
        within_tolerance=True,
        code_executed=True,
        hardware_access_allowed=False,
        blocked_hardware_attempts=0,
    )
    bad_kwargs_list: list[dict[str, Any]] = [
        {"replay_verdict": "mismatch"},
        {"within_tolerance": False},
        {"code_executed": False},
        {"hardware_access_allowed": True},
        {"blocked_hardware_attempts": 1},
    ]
    for override in bad_kwargs_list:
        kwargs: dict[str, Any] = {
            "replay_verdict": "matched",
            "within_tolerance": True,
            "code_executed": True,
            "hardware_access_allowed": False,
            "blocked_hardware_attempts": 0,
            **override,
        }
        with pytest.raises(AssertionError):
            verify_cross_platform_t24._assert_replay_guard_fields("bad_case", **kwargs)


def test_rmtree_with_retry_recovers_from_transient_lock_and_raises_on_persistent_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟 Windows backend.log 短时占用：重试后成功删除；持续占用超时后显式报错。"""
    target = tmp_path / "locked_dir"
    (target / ".runtime").mkdir(parents=True)
    (target / ".runtime" / "backend.log").write_text("log", encoding="utf-8")

    real_once = verify_cross_platform_t24._try_rmtree_once
    attempts = {"count": 0}

    def _flaky_once(path: Path) -> OSError | None:
        attempts["count"] += 1
        if attempts["count"] <= 3:
            return PermissionError("[WinError 32] file in use: backend.log")
        return real_once(path)

    monkeypatch.setattr(verify_cross_platform_t24, "_try_rmtree_once", _flaky_once)
    monkeypatch.setattr(verify_cross_platform_t24.time, "sleep", lambda _s: None)
    verify_cross_platform_t24._rmtree_with_retry(target, timeout_s=2.0)
    assert not target.exists()
    assert attempts["count"] == 4

    stuck = tmp_path / "stuck_dir"
    stuck.mkdir()
    monkeypatch.setattr(
        verify_cross_platform_t24,
        "_try_rmtree_once",
        lambda _p: PermissionError("[WinError 32] permanently locked"),
    )
    with pytest.raises(PermissionError, match="permanently locked"):
        verify_cross_platform_t24._rmtree_with_retry(stuck, timeout_s=0.01)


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
