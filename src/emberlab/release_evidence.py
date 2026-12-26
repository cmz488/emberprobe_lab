"""v0.1 跨平台安装启动、固定录制重放与 A1–A14 发布证据只读核对模块（T24 / Issue #25）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from emberlab.data import (
    sample_mechanical_decay_recording_path,
    sample_recording_path,
    sample_thermal_step_fit_recording_path,
    sample_thermal_step_holdout_recording_path,
)

RELEASE_EVIDENCE_SCHEMA_VERSION = 1
DEFAULT_CROSS_PLATFORM_ABS_TOL = 1e-9
DEFAULT_CROSS_PLATFORM_REL_TOL = 1e-6

# 逐项对齐 docs/specs/v0.1-mvp.md 验收矩阵：编号 -> (标题, 是否要求实机硬件验证, 关联票据)
CRITERION_SPECS: dict[str, tuple[str, bool, tuple[str, ...]]] = {
    "A1": ("实机接入", True, ("T01", "T10", "T11", "T12", "T13")),
    "A2": ("原始数据", True, ("T02", "T03", "T10", "T12", "T13")),
    "A3": ("在线计算", True, ("T16", "T19", "T20", "T23")),
    "A4": ("人工接管", True, ("T14", "T15", "T16", "T19", "T20")),
    "A5": ("故障处理", True, ("T10", "T11", "T17", "T23")),
    "A6": ("基础计算", False, ("T02", "T15", "T22")),
    "A7": ("重放", True, ("T15", "T21", "T22")),
    "A8": ("隔离", False, ("T18",)),
    "A9": ("跨平台", True, ("T01", "T21", "T24")),
    "A10": ("实测辨识", True, ("T03", "T04", "T22")),
    "A11": ("阻尼分析", True, ("T05", "T22")),
    "A12": ("独立验证", True, ("T06", "T22")),
    "A13": ("整定与复现", True, ("T07", "T08", "T22")),
    "A14": ("主动采集设计", False, ("T09",)),
}

REQUIRED_CRITERIA_IDS: tuple[str, ...] = tuple(CRITERION_SPECS.keys())
EXPECTED_FIXED_CASE_IDS: tuple[str, ...] = (
    "temperature_stats_replay",
    "mechanical_damping_report_replay",
    "thermal_pid_report_replay",
)
VALID_CI_SOFTWARE_STATUSES = frozenset({"passed", "failed", "not_applicable"})
VALID_HARDWARE_STATUSES = frozenset({"verified", "unverified", "not_required", "failed"})
VALID_RELEASE_STATUSES = frozenset(
    {
        "release_ready",
        "release_blocked_unverified_hardware",
        "release_blocked_verification_failed",
    }
)
VALID_EXECUTION_ENVIRONMENTS = frozenset({"ci_github_actions", "local_isolated"})


def canonical_json_sha256(path: Path) -> str:
    """计算 JSON 文件键排序并紧凑序列化后的跨平台规范 SHA-256。"""
    parsed = json.loads(path.read_text(encoding="utf-8"))
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalized_text_sha256(text: str) -> str:
    """将换行统一为 LF 后计算跨平台 SHA-256。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FixedReplayCaseSpec:
    """绑定仓库固定录制样本的预期身份、规范 SHA-256 与输出指标约束。"""

    case_id: str
    dataset_id: str
    session_id: str
    firmware: str
    evidence_origin: str
    recording_canonical_sha256: str
    auxiliary_recording_canonical_sha256: str | None
    expected_numeric_keys: tuple[str, ...]
    requires_report_verify: bool
    requires_ranking: bool


def _build_case_spec(
    case_id: str,
    primary_path: Path,
    *,
    auxiliary_path: Path | None,
    expected_numeric_keys: tuple[str, ...],
    requires_report_verify: bool,
    requires_ranking: bool,
) -> FixedReplayCaseSpec:
    """从仓库内置固定录制文件实时提取元数据与规范 SHA-256 绑定规格。"""
    doc = json.loads(primary_path.read_text(encoding="utf-8"))
    return FixedReplayCaseSpec(
        case_id=case_id,
        dataset_id=str(doc["dataset_id"]),
        session_id=str(doc["session"]["session_id"]),
        firmware=str(doc["session"]["firmware"]),
        evidence_origin="simulated_recording",
        recording_canonical_sha256=canonical_json_sha256(primary_path),
        auxiliary_recording_canonical_sha256=(
            canonical_json_sha256(auxiliary_path) if auxiliary_path is not None else None
        ),
        expected_numeric_keys=expected_numeric_keys,
        requires_report_verify=requires_report_verify,
        requires_ranking=requires_ranking,
    )


@lru_cache(maxsize=1)
def expected_fixed_replay_specs() -> dict[str, FixedReplayCaseSpec]:
    """返回绑定当前仓库固定录制样本的三组标准跨平台重放规格。"""
    specs = (
        _build_case_spec(
            "temperature_stats_replay",
            sample_recording_path(),
            auxiliary_path=None,
            expected_numeric_keys=(
                "moving_avg_last_c",
                "temperature_max_c",
                "temperature_mean_c",
                "temperature_min_c",
                "temperature_std_c",
                "temperature_valid_count",
                "voltage_invalid_count",
                "voltage_mean_v",
                "voltage_missing_count",
                "voltage_valid_count",
            ),
            requires_report_verify=False,
            requires_ranking=False,
        ),
        _build_case_spec(
            "mechanical_damping_report_replay",
            sample_mechanical_decay_recording_path(),
            auxiliary_path=None,
            expected_numeric_keys=(
                "damped_freq_hz",
                "damping_ratio",
                "fit_rmse",
                "natural_freq_hz",
                "ready_for_tuning",
            ),
            requires_report_verify=True,
            requires_ranking=False,
        ),
        _build_case_spec(
            "thermal_pid_report_replay",
            sample_thermal_step_fit_recording_path(),
            auxiliary_path=sample_thermal_step_holdout_recording_path(),
            expected_numeric_keys=(
                "baseline_iae",
                "best_candidate_iae",
                "candidate_count",
                "holdout_bias",
                "holdout_r2",
                "holdout_rmse",
                "model_gain",
                "model_tau",
            ),
            requires_report_verify=True,
            requires_ranking=True,
        ),
    )
    return {spec.case_id: spec for spec in specs}


@dataclass(frozen=True)
class InstallStartChecks:
    """单平台真实安装、诊断与持久化后端启停校验记录。"""

    version_returncode: int
    cli_version_output: str
    doctor_before_init_returncode: int
    doctor_before_init_offline_ready: bool
    init_returncode: int
    doctor_after_init_returncode: int
    doctor_after_init_offline_ready: bool
    doctor_after_init_online_ready: bool
    start_returncode: int
    start_backend_state: str
    start_kernel_state: str
    status_returncode: int
    status_backend_state: str
    status_kernel_generation: int
    stop_returncode: int
    stop_new_state: str

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "version_returncode": self.version_returncode,
            "cli_version_output": self.cli_version_output,
            "doctor_before_init_returncode": self.doctor_before_init_returncode,
            "doctor_before_init_offline_ready": self.doctor_before_init_offline_ready,
            "init_returncode": self.init_returncode,
            "doctor_after_init_returncode": self.doctor_after_init_returncode,
            "doctor_after_init_offline_ready": self.doctor_after_init_offline_ready,
            "doctor_after_init_online_ready": self.doctor_after_init_online_ready,
            "start_returncode": self.start_returncode,
            "start_backend_state": self.start_backend_state,
            "start_kernel_state": self.start_kernel_state,
            "status_returncode": self.status_returncode,
            "status_backend_state": self.status_backend_state,
            "status_kernel_generation": self.status_kernel_generation,
            "stop_returncode": self.stop_returncode,
            "stop_new_state": self.stop_new_state,
        }


@dataclass(frozen=True)
class FixedRecordingReplayRecord:
    """单份固定录制在隔离工程内固化并离线重放的可核验结果。"""

    case_id: str
    dataset_id: str
    session_id: str
    firmware: str
    evidence_origin: str
    recording_canonical_sha256: str
    auxiliary_recording_canonical_sha256: str | None
    script_sha256: str
    snapshot_code_sha256: str
    parent_run_id: str
    replay_run_id: str
    parent_dir_sha256_unchanged: bool
    replay_verdict: str
    within_tolerance: bool
    code_executed: bool
    hardware_access_allowed: bool
    blocked_hardware_attempts: int
    report_offline_verify_passed: bool | None
    ranking_verified: bool | None
    candidate_ranking: tuple[str, ...]
    numeric_outputs: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "case_id": self.case_id,
            "dataset_id": self.dataset_id,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "evidence_origin": self.evidence_origin,
            "recording_canonical_sha256": self.recording_canonical_sha256,
            "auxiliary_recording_canonical_sha256": self.auxiliary_recording_canonical_sha256,
            "script_sha256": self.script_sha256,
            "snapshot_code_sha256": self.snapshot_code_sha256,
            "parent_run_id": self.parent_run_id,
            "replay_run_id": self.replay_run_id,
            "parent_dir_sha256_unchanged": self.parent_dir_sha256_unchanged,
            "replay_verdict": self.replay_verdict,
            "within_tolerance": self.within_tolerance,
            "code_executed": self.code_executed,
            "hardware_access_allowed": self.hardware_access_allowed,
            "blocked_hardware_attempts": self.blocked_hardware_attempts,
            "report_offline_verify_passed": self.report_offline_verify_passed,
            "ranking_verified": self.ranking_verified,
            "candidate_ranking": list(self.candidate_ranking),
            "numeric_outputs": dict(sorted(self.numeric_outputs.items())),
        }


@dataclass(frozen=True)
class PlatformReplayEvidence:
    """单个操作系统平台上的脱敏安装、启动与固定录制离线重放证据。"""

    schema_version: int
    generated_at: str
    os_name: str
    platform_label: str
    machine: str
    python_version: str
    package_name: str
    package_version: str
    git_commit_sha: str
    execution_environment: str
    ci_run_url: str | None
    ci_job_name: str | None
    hardware_executed: bool
    hardware_verified: bool
    real_credentials_used: bool
    isolated_temp_projects_only: bool
    install_and_start: InstallStartChecks
    replays: tuple[FixedRecordingReplayRecord, ...]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "os_name": self.os_name,
            "platform_label": self.platform_label,
            "machine": self.machine,
            "python_version": self.python_version,
            "package_name": self.package_name,
            "package_version": self.package_version,
            "git_commit_sha": self.git_commit_sha,
            "execution_environment": self.execution_environment,
            "ci_run_url": self.ci_run_url,
            "ci_job_name": self.ci_job_name,
            "hardware_executed": self.hardware_executed,
            "hardware_verified": self.hardware_verified,
            "real_credentials_used": self.real_credentials_used,
            "isolated_temp_projects_only": self.isolated_temp_projects_only,
            "install_and_start": self.install_and_start.to_dict(),
            "replays": [item.to_dict() for item in self.replays],
            "passed": self.passed,
        }


@dataclass(frozen=True)
class MetricComparisonRow:
    """Linux 与 Windows 在同一固定录制重放中的单项数值误差比对。"""

    case_id: str
    metric: str
    linux_value: float
    windows_value: float
    abs_diff: float
    rel_diff: float
    abs_tol: float
    rel_tol: float
    within_tolerance: bool

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "case_id": self.case_id,
            "metric": self.metric,
            "linux_value": self.linux_value,
            "windows_value": self.windows_value,
            "abs_diff": self.abs_diff,
            "rel_diff": self.rel_diff,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
            "within_tolerance": self.within_tolerance,
        }


@dataclass(frozen=True)
class CrossPlatformCaseComparison:
    """单个固定录制用例在 Linux 与 Windows 间的 SHA 与数值一致性核对结果。"""

    case_id: str
    dataset_id: str
    recording_sha256_matched: bool
    recording_canonical_sha256: str
    auxiliary_recording_sha256_matched: bool
    auxiliary_recording_canonical_sha256: str | None
    script_sha256_matched: bool
    script_sha256: str
    ranking_matched: bool
    linux_candidate_ranking: tuple[str, ...]
    windows_candidate_ranking: tuple[str, ...]
    all_metrics_within_tolerance: bool
    metric_comparisons: tuple[MetricComparisonRow, ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "case_id": self.case_id,
            "dataset_id": self.dataset_id,
            "recording_sha256_matched": self.recording_sha256_matched,
            "recording_canonical_sha256": self.recording_canonical_sha256,
            "auxiliary_recording_sha256_matched": self.auxiliary_recording_sha256_matched,
            "auxiliary_recording_canonical_sha256": self.auxiliary_recording_canonical_sha256,
            "script_sha256_matched": self.script_sha256_matched,
            "script_sha256": self.script_sha256,
            "ranking_matched": self.ranking_matched,
            "linux_candidate_ranking": list(self.linux_candidate_ranking),
            "windows_candidate_ranking": list(self.windows_candidate_ranking),
            "all_metrics_within_tolerance": self.all_metrics_within_tolerance,
            "metric_comparisons": [row.to_dict() for row in self.metric_comparisons],
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class CrossPlatformComparisonResult:
    """Linux 与 Windows 双平台安装、启动及固定录制重放综合比对结论。"""

    passed: bool
    linux_os: str
    windows_os: str
    linux_platform: str
    windows_platform: str
    linux_python_version: str
    windows_python_version: str
    linux_package_version: str
    windows_package_version: str
    git_commit_sha: str
    linux_execution_environment: str
    windows_execution_environment: str
    linux_ci_run_url: str | None
    windows_ci_run_url: str | None
    linux_ci_job_name: str | None
    windows_ci_job_name: str | None
    hardware_executed: bool
    hardware_verified: bool
    abs_tol: float
    rel_tol: float
    cases: tuple[CrossPlatformCaseComparison, ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "passed": self.passed,
            "linux_os": self.linux_os,
            "windows_os": self.windows_os,
            "linux_platform": self.linux_platform,
            "windows_platform": self.windows_platform,
            "linux_python_version": self.linux_python_version,
            "windows_python_version": self.windows_python_version,
            "linux_package_version": self.linux_package_version,
            "windows_package_version": self.windows_package_version,
            "git_commit_sha": self.git_commit_sha,
            "linux_execution_environment": self.linux_execution_environment,
            "windows_execution_environment": self.windows_execution_environment,
            "linux_ci_run_url": self.linux_ci_run_url,
            "windows_ci_run_url": self.windows_ci_run_url,
            "linux_ci_job_name": self.linux_ci_job_name,
            "windows_ci_job_name": self.windows_ci_job_name,
            "hardware_executed": self.hardware_executed,
            "hardware_verified": self.hardware_verified,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
            "cases": [item.to_dict() for item in self.cases],
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class UpstreamBuildSummary:
    """上游 EmberProbe 基线、叠加补丁与正式版差异说明。"""

    repo: str
    baseline_commit: str
    version_label: str
    patches: tuple[str, ...]
    diff_from_official_release: str
    upstream_pr_submitted: bool

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "repo": self.repo,
            "baseline_commit": self.baseline_commit,
            "version_label": self.version_label,
            "patches": list(self.patches),
            "diff_from_official_release": self.diff_from_official_release,
            "upstream_pr_submitted": self.upstream_pr_submitted,
        }


@dataclass(frozen=True)
class CriterionEvidenceEntry:
    """单条 v0.1 验收标准（A1–A14）的 CI 软件状态、实机覆盖、固件与未验证缺口记录。"""

    criterion_id: str
    title: str
    related_tickets: tuple[str, ...]
    ci_software_status: str
    hardware_required: bool
    hardware_status: str
    ci_platforms_covered: tuple[str, ...]
    hardware_platforms_covered: tuple[str, ...]
    hardware_profile: str
    firmware_info: str
    upstream_build_ref: str
    compatibility_differences: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    unverified_gaps: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "criterion_id": self.criterion_id,
            "title": self.title,
            "related_tickets": list(self.related_tickets),
            "ci_software_status": self.ci_software_status,
            "hardware_required": self.hardware_required,
            "hardware_status": self.hardware_status,
            "ci_platforms_covered": list(self.ci_platforms_covered),
            "hardware_platforms_covered": list(self.hardware_platforms_covered),
            "hardware_profile": self.hardware_profile,
            "firmware_info": self.firmware_info,
            "upstream_build_ref": self.upstream_build_ref,
            "compatibility_differences": list(self.compatibility_differences),
            "evidence_refs": list(self.evidence_refs),
            "unverified_gaps": list(self.unverified_gaps),
        }


@dataclass(frozen=True)
class ReleaseEvidenceBundle:
    """v0.1 首版跨平台与 A1–A14 汇总证据包（只读核对输入）。"""

    schema_version: int
    ticket: str
    issue: str
    generated_at: str
    claimed_release_ready: bool
    claimed_release_status: str
    claimed_all_criteria_passed: bool
    upstream_build: UpstreamBuildSummary
    linux_replay: PlatformReplayEvidence
    windows_replay: PlatformReplayEvidence
    criteria: tuple[CriterionEvidenceEntry, ...]
    compatibility_notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "schema_version": self.schema_version,
            "ticket": self.ticket,
            "issue": self.issue,
            "generated_at": self.generated_at,
            "claimed_release_ready": self.claimed_release_ready,
            "claimed_release_status": self.claimed_release_status,
            "claimed_all_criteria_passed": self.claimed_all_criteria_passed,
            "upstream_build": self.upstream_build.to_dict(),
            "linux_replay": self.linux_replay.to_dict(),
            "windows_replay": self.windows_replay.to_dict(),
            "criteria": [item.to_dict() for item in self.criteria],
            "compatibility_notes": list(self.compatibility_notes),
        }


@dataclass(frozen=True)
class ReleaseEvidenceReport:
    """v0.1 首版跨平台与 A1–A14 发布门禁核对结果。"""

    schema_version: int
    ticket: str
    issue: str
    verified_at: str
    software_verification_passed: bool
    cross_platform_passed: bool
    all_criteria_passed: bool
    release_ready: bool
    release_status: str
    ci_platforms_covered: tuple[str, ...]
    hardware_platforms_covered: tuple[str, ...]
    unverified_criteria_ids: tuple[str, ...]
    cross_platform: CrossPlatformComparisonResult
    upstream_build: UpstreamBuildSummary
    criteria: tuple[CriterionEvidenceEntry, ...]
    unverified_evidence_summary: tuple[str, ...]
    compatibility_notes: tuple[str, ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化字典。"""
        return {
            "schema_version": self.schema_version,
            "ticket": self.ticket,
            "issue": self.issue,
            "verified_at": self.verified_at,
            "software_verification_passed": self.software_verification_passed,
            "cross_platform_passed": self.cross_platform_passed,
            "all_criteria_passed": self.all_criteria_passed,
            "release_ready": self.release_ready,
            "release_status": self.release_status,
            "ci_platforms_covered": list(self.ci_platforms_covered),
            "hardware_platforms_covered": list(self.hardware_platforms_covered),
            "unverified_criteria_ids": list(self.unverified_criteria_ids),
            "cross_platform": self.cross_platform.to_dict(),
            "upstream_build": self.upstream_build.to_dict(),
            "criteria": [item.to_dict() for item in self.criteria],
            "unverified_evidence_summary": list(self.unverified_evidence_summary),
            "compatibility_notes": list(self.compatibility_notes),
            "issues": list(self.issues),
        }


from emberlab._release_evidence_checks import (  # noqa: E402
    compare_cross_platform_replays,
    parse_platform_replay_evidence,
    parse_release_evidence_bundle,
    render_release_evidence_markdown,
    verify_release_evidence_bundle,
)


def load_platform_replay_evidence(path: Path) -> PlatformReplayEvidence:
    """从 JSON 文件加载单平台安装启动与固定录制重放证据。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"平台重放证据顶层必须为 JSON 对象：{path.name}")
    return parse_platform_replay_evidence(raw)


def load_release_evidence_bundle(path: Path) -> ReleaseEvidenceBundle:
    """从 JSON 文件加载 v0.1 首版证据汇总包。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"发布证据汇总包顶层必须为 JSON 对象：{path.name}")
    return parse_release_evidence_bundle(raw)


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间戳。"""
    return datetime.now(UTC).isoformat()


__all__ = [
    "CRITERION_SPECS",
    "DEFAULT_CROSS_PLATFORM_ABS_TOL",
    "DEFAULT_CROSS_PLATFORM_REL_TOL",
    "EXPECTED_FIXED_CASE_IDS",
    "RELEASE_EVIDENCE_SCHEMA_VERSION",
    "REQUIRED_CRITERIA_IDS",
    "VALID_CI_SOFTWARE_STATUSES",
    "VALID_EXECUTION_ENVIRONMENTS",
    "VALID_HARDWARE_STATUSES",
    "VALID_RELEASE_STATUSES",
    "CriterionEvidenceEntry",
    "CrossPlatformCaseComparison",
    "CrossPlatformComparisonResult",
    "FixedRecordingReplayRecord",
    "FixedReplayCaseSpec",
    "InstallStartChecks",
    "MetricComparisonRow",
    "PlatformReplayEvidence",
    "ReleaseEvidenceBundle",
    "ReleaseEvidenceReport",
    "UpstreamBuildSummary",
    "canonical_json_sha256",
    "compare_cross_platform_replays",
    "expected_fixed_replay_specs",
    "load_platform_replay_evidence",
    "load_release_evidence_bundle",
    "normalized_text_sha256",
    "parse_platform_replay_evidence",
    "parse_release_evidence_bundle",
    "render_release_evidence_markdown",
    "utc_now_iso",
    "verify_release_evidence_bundle",
]
