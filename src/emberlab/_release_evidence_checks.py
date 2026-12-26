"""v0.1 跨平台复核与 A1–A14 发布门禁 fail-closed 解析、交叉核对与渲染实现。"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from emberlab.release_evidence import (
    CRITERION_SPECS,
    DEFAULT_CROSS_PLATFORM_ABS_TOL,
    DEFAULT_CROSS_PLATFORM_REL_TOL,
    EXPECTED_FIXED_CASE_IDS,
    RELEASE_EVIDENCE_SCHEMA_VERSION,
    REQUIRED_CRITERIA_IDS,
    VALID_CI_SOFTWARE_STATUSES,
    VALID_EXECUTION_ENVIRONMENTS,
    VALID_HARDWARE_STATUSES,
    VALID_RELEASE_STATUSES,
    CriterionEvidenceEntry,
    CrossPlatformCaseComparison,
    CrossPlatformComparisonResult,
    FixedRecordingReplayRecord,
    FixedReplayCaseSpec,
    InstallStartChecks,
    MetricComparisonRow,
    PlatformReplayEvidence,
    ReleaseEvidenceBundle,
    ReleaseEvidenceReport,
    UpstreamBuildSummary,
    expected_fixed_replay_specs,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
CI_RUN_URL_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/\d+$"
)
SENSITIVE_REPLAY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer_token", re.compile(r"Bearer\s+\S+", re.IGNORECASE)),
    ("github_token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]+")),
    ("linux_home_path", re.compile(r"/home/[^\s\"']+")),
    ("macos_user_path", re.compile(r"/Users/[^\s\"']+")),
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[^\s\"']+")),
    ("windows_temp_path", re.compile(r"(AppData\\Local\\Temp|[A-Za-z]:\\Windows\\Temp)", re.I)),
    ("github_runner_win_path", re.compile(r"[A-Za-z]:\\a\\[^\s\"']+")),
    ("tmp_path_leak", re.compile(r"/tmp/[^\s\"']+")),
)


def _req_dict(mapping: dict[str, Any], key: str, ctx: str) -> dict[str, Any]:
    """读取必填字典字段。"""
    value = mapping.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"{ctx}.{key} 必须为 JSON 对象。")
    return value


def _req_str(mapping: dict[str, Any], key: str, ctx: str) -> str:
    """读取必填非空字符串字段。"""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{ctx}.{key} 必须为非空字符串。")
    return value.strip()


def _opt_str(mapping: dict[str, Any], key: str, ctx: str) -> str | None:
    """读取可选字符串字段。"""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{ctx}.{key} 若提供则必须为非空字符串。")
    return value.strip()


def _req_bool(mapping: dict[str, Any], key: str, ctx: str) -> bool:
    """读取严格布尔字段。"""
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{ctx}.{key} 必须为严格布尔值。")
    return value


def _opt_bool(mapping: dict[str, Any], key: str, ctx: str) -> bool | None:
    """读取可选严格布尔字段。"""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{ctx}.{key} 若提供则必须为严格布尔值。")
    return value


def _req_int(mapping: dict[str, Any], key: str, ctx: str) -> int:
    """读取严格整数字段（拒绝布尔值）。"""
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{ctx}.{key} 必须为整数。")
    return value


def _req_str_tuple(
    mapping: dict[str, Any],
    key: str,
    ctx: str,
    *,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    """读取字符串列表字段并转为不可变元组。"""
    raw = mapping.get(key)
    if not isinstance(raw, list):
        raise ValueError(f"{ctx}.{key} 必须为字符串数组。")
    result: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{ctx}.{key}[{idx}] 必须为非空字符串。")
        result.append(item.strip())
    if not allow_empty and not result:
        raise ValueError(f"{ctx}.{key} 不能为空数组。")
    return tuple(result)


def _req_numeric_map(mapping: dict[str, Any], key: str, ctx: str) -> dict[str, float]:
    """读取有限数值字典字段（拒绝布尔、NaN 与 Inf）。"""
    raw = _req_dict(mapping, key, ctx)
    if not raw:
        raise ValueError(f"{ctx}.{key} 不能为空。")
    parsed: dict[str, float] = {}
    for k, val in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise ValueError(f"{ctx}.{key} 存在非法键名。")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{ctx}.{key}.{k} 必须为有限数值。")
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"{ctx}.{key}.{k} 必须为有限数值。")
        parsed[k] = fval
    return parsed


def _parse_install_start(raw: dict[str, Any], ctx: str) -> InstallStartChecks:
    """解析单平台安装、诊断与启停字段。"""
    return InstallStartChecks(
        version_returncode=_req_int(raw, "version_returncode", ctx),
        cli_version_output=_req_str(raw, "cli_version_output", ctx),
        doctor_before_init_returncode=_req_int(raw, "doctor_before_init_returncode", ctx),
        doctor_before_init_offline_ready=_req_bool(raw, "doctor_before_init_offline_ready", ctx),
        init_returncode=_req_int(raw, "init_returncode", ctx),
        doctor_after_init_returncode=_req_int(raw, "doctor_after_init_returncode", ctx),
        doctor_after_init_offline_ready=_req_bool(raw, "doctor_after_init_offline_ready", ctx),
        doctor_after_init_online_ready=_req_bool(raw, "doctor_after_init_online_ready", ctx),
        start_returncode=_req_int(raw, "start_returncode", ctx),
        start_backend_state=_req_str(raw, "start_backend_state", ctx),
        start_kernel_state=_req_str(raw, "start_kernel_state", ctx),
        status_returncode=_req_int(raw, "status_returncode", ctx),
        status_backend_state=_req_str(raw, "status_backend_state", ctx),
        status_kernel_generation=_req_int(raw, "status_kernel_generation", ctx),
        stop_returncode=_req_int(raw, "stop_returncode", ctx),
        stop_new_state=_req_str(raw, "stop_new_state", ctx),
    )


def _parse_replay_record(raw: dict[str, Any], ctx: str) -> FixedRecordingReplayRecord:
    """解析单条固定录制离线重放结果。"""
    rec_sha = _req_str(raw, "recording_canonical_sha256", ctx)
    if not SHA256_RE.match(rec_sha):
        raise ValueError(f"{ctx}.recording_canonical_sha256 必须为 64 位小写十六进制 SHA-256。")
    aux_sha = _opt_str(raw, "auxiliary_recording_canonical_sha256", ctx)
    if aux_sha is not None and not SHA256_RE.match(aux_sha):
        raise ValueError(f"{ctx}.auxiliary_recording_canonical_sha256 必须为合法 SHA-256。")
    script_sha = _req_str(raw, "script_sha256", ctx)
    if not SHA256_RE.match(script_sha):
        raise ValueError(f"{ctx}.script_sha256 必须为合法 SHA-256。")
    snap_sha = _req_str(raw, "snapshot_code_sha256", ctx)
    if not SHA256_RE.match(snap_sha):
        raise ValueError(f"{ctx}.snapshot_code_sha256 必须为合法 SHA-256。")
    return FixedRecordingReplayRecord(
        case_id=_req_str(raw, "case_id", ctx),
        dataset_id=_req_str(raw, "dataset_id", ctx),
        session_id=_req_str(raw, "session_id", ctx),
        firmware=_req_str(raw, "firmware", ctx),
        evidence_origin=_req_str(raw, "evidence_origin", ctx),
        recording_canonical_sha256=rec_sha,
        auxiliary_recording_canonical_sha256=aux_sha,
        script_sha256=script_sha,
        snapshot_code_sha256=snap_sha,
        parent_run_id=_req_str(raw, "parent_run_id", ctx),
        replay_run_id=_req_str(raw, "replay_run_id", ctx),
        parent_dir_sha256_unchanged=_req_bool(raw, "parent_dir_sha256_unchanged", ctx),
        replay_verdict=_req_str(raw, "replay_verdict", ctx),
        within_tolerance=_req_bool(raw, "within_tolerance", ctx),
        code_executed=_req_bool(raw, "code_executed", ctx),
        hardware_access_allowed=_req_bool(raw, "hardware_access_allowed", ctx),
        blocked_hardware_attempts=_req_int(raw, "blocked_hardware_attempts", ctx),
        report_offline_verify_passed=_opt_bool(raw, "report_offline_verify_passed", ctx),
        ranking_verified=_opt_bool(raw, "ranking_verified", ctx),
        candidate_ranking=_req_str_tuple(raw, "candidate_ranking", ctx, allow_empty=True),
        numeric_outputs=_req_numeric_map(raw, "numeric_outputs", ctx),
    )


def parse_platform_replay_evidence(
    raw: dict[str, Any],
    *,
    ctx: str = "platform_replay",
) -> PlatformReplayEvidence:
    """严格解析单平台安装、启动与固定录制重放证据字典。"""
    schema_version = _req_int(raw, "schema_version", ctx)
    if schema_version != RELEASE_EVIDENCE_SCHEMA_VERSION:
        raise ValueError(f"{ctx}.schema_version 不支持：{schema_version}")
    exec_env = _req_str(raw, "execution_environment", ctx)
    if exec_env not in VALID_EXECUTION_ENVIRONMENTS:
        raise ValueError(f"{ctx}.execution_environment 非法：{exec_env}")
    commit_sha = _req_str(raw, "git_commit_sha", ctx)
    if not COMMIT_SHA_RE.match(commit_sha):
        raise ValueError(f"{ctx}.git_commit_sha 格式非法：{commit_sha}")
    replays_raw = raw.get("replays")
    if not isinstance(replays_raw, list) or not replays_raw:
        raise ValueError(f"{ctx}.replays 必须为非空数组。")
    replays: list[FixedRecordingReplayRecord] = []
    for idx, entry in enumerate(replays_raw):
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx}.replays[{idx}] 必须为 JSON 对象。")
        replays.append(_parse_replay_record(entry, f"{ctx}.replays[{idx}]"))
    return PlatformReplayEvidence(
        schema_version=schema_version,
        generated_at=_req_str(raw, "generated_at", ctx),
        os_name=_req_str(raw, "os_name", ctx),
        platform_label=_req_str(raw, "platform_label", ctx),
        machine=_req_str(raw, "machine", ctx),
        python_version=_req_str(raw, "python_version", ctx),
        package_name=_req_str(raw, "package_name", ctx),
        package_version=_req_str(raw, "package_version", ctx),
        git_commit_sha=commit_sha,
        execution_environment=exec_env,
        ci_run_url=_opt_str(raw, "ci_run_url", ctx),
        ci_job_name=_opt_str(raw, "ci_job_name", ctx),
        hardware_executed=_req_bool(raw, "hardware_executed", ctx),
        hardware_verified=_req_bool(raw, "hardware_verified", ctx),
        real_credentials_used=_req_bool(raw, "real_credentials_used", ctx),
        isolated_temp_projects_only=_req_bool(raw, "isolated_temp_projects_only", ctx),
        install_and_start=_parse_install_start(
            _req_dict(raw, "install_and_start", ctx), f"{ctx}.install_and_start"
        ),
        replays=tuple(replays),
        passed=_req_bool(raw, "passed", ctx),
    )


def _parse_upstream_build(raw: dict[str, Any], ctx: str) -> UpstreamBuildSummary:
    """解析上游构建与正式版差异说明。"""
    baseline = _req_str(raw, "baseline_commit", ctx)
    if not COMMIT_SHA_RE.match(baseline):
        raise ValueError(f"{ctx}.baseline_commit 必须为合法 Git 提交哈希。")
    return UpstreamBuildSummary(
        repo=_req_str(raw, "repo", ctx),
        baseline_commit=baseline,
        version_label=_req_str(raw, "version_label", ctx),
        patches=_req_str_tuple(raw, "patches", ctx, allow_empty=True),
        diff_from_official_release=_req_str(raw, "diff_from_official_release", ctx),
        upstream_pr_submitted=_req_bool(raw, "upstream_pr_submitted", ctx),
    )


def _parse_criterion_entry(raw: dict[str, Any], ctx: str) -> CriterionEvidenceEntry:
    """解析单条 A1–A14 验收证据条目。"""
    cid = _req_str(raw, "criterion_id", ctx)
    ci_status = _req_str(raw, "ci_software_status", ctx)
    if ci_status not in VALID_CI_SOFTWARE_STATUSES:
        raise ValueError(f"{ctx}.ci_software_status 非法：{ci_status}")
    hw_status = _req_str(raw, "hardware_status", ctx)
    if hw_status not in VALID_HARDWARE_STATUSES:
        raise ValueError(f"{ctx}.hardware_status 非法：{hw_status}")
    return CriterionEvidenceEntry(
        criterion_id=cid,
        title=_req_str(raw, "title", ctx),
        related_tickets=_req_str_tuple(raw, "related_tickets", ctx, allow_empty=False),
        ci_software_status=ci_status,
        hardware_required=_req_bool(raw, "hardware_required", ctx),
        hardware_status=hw_status,
        ci_platforms_covered=_req_str_tuple(raw, "ci_platforms_covered", ctx, allow_empty=True),
        hardware_platforms_covered=_req_str_tuple(
            raw, "hardware_platforms_covered", ctx, allow_empty=True
        ),
        hardware_profile=_req_str(raw, "hardware_profile", ctx),
        firmware_info=_req_str(raw, "firmware_info", ctx),
        upstream_build_ref=_req_str(raw, "upstream_build_ref", ctx),
        compatibility_differences=_req_str_tuple(
            raw, "compatibility_differences", ctx, allow_empty=True
        ),
        evidence_refs=_req_str_tuple(raw, "evidence_refs", ctx, allow_empty=False),
        unverified_gaps=_req_str_tuple(raw, "unverified_gaps", ctx, allow_empty=True),
    )


def parse_release_evidence_bundle(raw: dict[str, Any]) -> ReleaseEvidenceBundle:
    """严格解析 v0.1 首版证据汇总包。"""
    ctx = "bundle"
    schema_version = _req_int(raw, "schema_version", ctx)
    if schema_version != RELEASE_EVIDENCE_SCHEMA_VERSION:
        raise ValueError(f"{ctx}.schema_version 不支持：{schema_version}")
    claimed_status = _req_str(raw, "claimed_release_status", ctx)
    if claimed_status not in VALID_RELEASE_STATUSES:
        raise ValueError(f"{ctx}.claimed_release_status 非法：{claimed_status}")
    criteria_raw = raw.get("criteria")
    if not isinstance(criteria_raw, list) or not criteria_raw:
        raise ValueError(f"{ctx}.criteria 必须为非空数组。")
    criteria: list[CriterionEvidenceEntry] = []
    for idx, entry in enumerate(criteria_raw):
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx}.criteria[{idx}] 必须为 JSON 对象。")
        criteria.append(_parse_criterion_entry(entry, f"{ctx}.criteria[{idx}]"))
    return ReleaseEvidenceBundle(
        schema_version=schema_version,
        ticket=_req_str(raw, "ticket", ctx),
        issue=_req_str(raw, "issue", ctx),
        generated_at=_req_str(raw, "generated_at", ctx),
        claimed_release_ready=_req_bool(raw, "claimed_release_ready", ctx),
        claimed_release_status=claimed_status,
        claimed_all_criteria_passed=_req_bool(raw, "claimed_all_criteria_passed", ctx),
        upstream_build=_parse_upstream_build(
            _req_dict(raw, "upstream_build", ctx), f"{ctx}.upstream_build"
        ),
        linux_replay=parse_platform_replay_evidence(
            _req_dict(raw, "linux_replay", ctx), ctx=f"{ctx}.linux_replay"
        ),
        windows_replay=parse_platform_replay_evidence(
            _req_dict(raw, "windows_replay", ctx), ctx=f"{ctx}.windows_replay"
        ),
        criteria=tuple(criteria),
        compatibility_notes=_req_str_tuple(raw, "compatibility_notes", ctx, allow_empty=True),
    )


def _match_sensitive_patterns(text: str, field_path: str) -> list[str]:
    """检查单个字符串是否包含未脱敏路径或令牌特征。"""
    hits: list[str] = []
    for label, pattern in SENSITIVE_REPLAY_PATTERNS:
        if pattern.search(text):
            hits.append(f"{field_path} 检出未脱敏敏感模式（{label}）。")
    return hits


def _expand_sensitive_node(
    path: str,
    cur: Any,
    stack: list[tuple[str, Any]],
) -> list[str]:
    """展开单个节点：复合结构压栈，字符串执行脱敏模式匹配。"""
    if isinstance(cur, dict):
        stack.extend((f"{path}.{k}", v) for k, v in cur.items())
        return []
    if isinstance(cur, (list, tuple)):
        stack.extend((f"{path}[{i}]", v) for i, v in enumerate(cur))
        return []
    if isinstance(cur, str):
        return _match_sensitive_patterns(cur, path)
    return []


def _scan_sensitive_leaks(obj: Any, prefix: str) -> list[str]:
    """用显式栈扫描序列化结构中的未脱敏本地路径或凭据片段。"""
    leaks: list[str] = []
    stack: list[tuple[str, Any]] = [(prefix, obj)]
    while stack:
        path, cur = stack.pop()
        leaks.extend(_expand_sensitive_node(path, cur, stack))
    return leaks


def _validate_install_and_start(label: str, checks: InstallStartChecks) -> list[str]:
    """核对单平台的安装、诊断与持久化后端启停结果。"""
    issues: list[str] = []
    if checks.version_returncode != 0:
        issues.append(f"{label} emberlab --version 退出码异常：{checks.version_returncode}")
    if checks.doctor_before_init_returncode != 1 or checks.doctor_before_init_offline_ready:
        issues.append(f"{label} 初始化前 doctor 未按预期报未就绪。")
    if checks.init_returncode != 0:
        issues.append(f"{label} emberlab init 失败（returncode={checks.init_returncode}）。")
    if checks.doctor_after_init_returncode != 0 or not checks.doctor_after_init_offline_ready:
        issues.append(f"{label} 初始化后 doctor 离线检查未通过。")
    if checks.doctor_after_init_online_ready:
        issues.append(f"{label} 无硬件临时工作区不应误报 online_ready=true。")
    if (
        checks.start_returncode != 0
        or checks.start_backend_state != "running"
        or checks.start_kernel_state != "idle"
    ):
        issues.append(f"{label} emberlab start 未正常启动持久化 Kernel 后端。")
    if (
        checks.status_returncode != 0
        or checks.status_backend_state != "running"
        or checks.status_kernel_generation < 1
    ):
        issues.append(f"{label} emberlab status 状态校验失败。")
    if checks.stop_returncode != 0 or checks.stop_new_state != "stopped":
        issues.append(f"{label} emberlab stop 未正常停机。")
    return issues


def _validate_replay_against_repo_spec(
    label: str,
    rec: FixedRecordingReplayRecord,
    spec: FixedReplayCaseSpec,
) -> list[str]:
    """将单条重放记录严格绑定至仓库实际固定录制样本的规范 SHA-256 与元数据。"""
    issues: list[str] = []
    if rec.recording_canonical_sha256 != spec.recording_canonical_sha256:
        issues.append(
            f"{label}.{rec.case_id} 主录制规范 SHA-256 与仓库固定样本不匹配"
            f"（实得 {rec.recording_canonical_sha256}，预期 {spec.recording_canonical_sha256}）。"
        )
    if rec.auxiliary_recording_canonical_sha256 != spec.auxiliary_recording_canonical_sha256:
        issues.append(
            f"{label}.{rec.case_id} 辅助留出录制规范 SHA-256 与仓库固定样本不匹配。"
        )
    if rec.dataset_id != spec.dataset_id:
        issues.append(
            f"{label}.{rec.case_id} dataset_id={rec.dataset_id!r} 与固定样本"
            f"（{spec.dataset_id!r}）不符。"
        )
    if rec.session_id != spec.session_id:
        issues.append(
            f"{label}.{rec.case_id} session_id={rec.session_id!r} 与固定样本"
            f"（{spec.session_id!r}）不符。"
        )
    if rec.firmware != spec.firmware:
        issues.append(
            f"{label}.{rec.case_id} firmware={rec.firmware!r} 与固定样本"
            f"（{spec.firmware!r}）不符。"
        )
    if rec.evidence_origin != spec.evidence_origin:
        issues.append(
            f"{label}.{rec.case_id} evidence_origin={rec.evidence_origin!r} 必须为"
            f" {spec.evidence_origin!r}。"
        )
    if set(rec.numeric_outputs.keys()) != set(spec.expected_numeric_keys):
        issues.append(f"{label}.{rec.case_id} 数值输出键集与固定样本预期不一致。")
    if spec.requires_report_verify and rec.report_offline_verify_passed is not True:
        issues.append(f"{label}.{rec.case_id} 缺少通过的 report_offline_verify_passed=true。")
    if spec.requires_ranking and (
        rec.ranking_verified is not True or len(rec.candidate_ranking) < 2
    ):
        issues.append(f"{label}.{rec.case_id} 缺少有效的 PID 候选排序复核记录。")
    return issues


def _validate_single_replay_record(
    label: str,
    rec: FixedRecordingReplayRecord,
    specs: dict[str, FixedReplayCaseSpec],
) -> list[str]:
    """核对单平台上单条固定录制离线重放记录的完整性、仓库样本绑定与隔离红线。"""
    issues: list[str] = []
    if rec.parent_run_id == rec.replay_run_id:
        issues.append(f"{label}.{rec.case_id} 重放未生成独立子 run_id。")
    if not rec.parent_dir_sha256_unchanged:
        issues.append(f"{label}.{rec.case_id} 重放后父运行目录 SHA-256 发生变更。")
    if rec.replay_verdict != "matched" or not rec.within_tolerance or not rec.code_executed:
        issues.append(f"{label}.{rec.case_id} 离线重放未匹配或未执行代码。")
    if rec.hardware_access_allowed or rec.blocked_hardware_attempts != 0:
        issues.append(f"{label}.{rec.case_id} 离线重放未维持零硬件访问守卫。")
    if rec.snapshot_code_sha256 != rec.script_sha256:
        issues.append(f"{label}.{rec.case_id} 固化代码快照 SHA-256 与固定脚本不一致。")
    if rec.report_offline_verify_passed is False:
        issues.append(f"{label}.{rec.case_id} 离线报告复核未通过。")
    if rec.ranking_verified is False:
        issues.append(f"{label}.{rec.case_id} PID 候选排序复核未通过。")
    spec = specs.get(rec.case_id)
    if spec is None:
        issues.append(f"{label} 包含未登记的固定重放用例：{rec.case_id}")
    else:
        issues.extend(_validate_replay_against_repo_spec(label, rec, spec))
    return issues


def _validate_provenance_fields(label: str, evidence: PlatformReplayEvidence) -> list[str]:
    """核对单平台来源元数据（CI 链接格式、作业名与本地隔离约束）。"""
    issues: list[str] = []
    if evidence.execution_environment == "ci_github_actions":
        if not evidence.ci_run_url or not CI_RUN_URL_RE.match(evidence.ci_run_url):
            issues.append(f"{label} 声明 CI 来源但缺少合法 GitHub Actions ci_run_url。")
        if not evidence.ci_job_name:
            issues.append(f"{label} 声明 CI 来源但缺少 ci_job_name。")
        return issues
    if evidence.ci_run_url is not None or evidence.ci_job_name is not None:
        issues.append(f"{label} 声明 local_isolated 时不应伪造 ci_run_url 或 ci_job_name。")
    return issues


def _validate_platform_evidence(
    evidence: PlatformReplayEvidence,
    expected_os: str,
    specs: dict[str, FixedReplayCaseSpec],
) -> list[str]:
    """核对单个平台证据的基本身份、来源、无硬件边界、脱敏状态及固定用例绑定。"""
    label = f"{expected_os}({evidence.os_name})"
    issues: list[str] = []
    if evidence.os_name != expected_os:
        issues.append(f"期望平台 {expected_os}，实际收到 {evidence.os_name}（拒绝同平台顶替）。")
    if evidence.package_name != "emberprobe-lab":
        issues.append(f"{label} 包名错误：{evidence.package_name}")
    if not evidence.passed:
        issues.append(f"{label} 平台验证标记为未通过（passed=false）。")
    if evidence.hardware_executed or evidence.hardware_verified:
        issues.append(f"{label} 无硬件离线重放禁止声明 hardware_executed/hardware_verified=true。")
    if evidence.real_credentials_used or not evidence.isolated_temp_projects_only:
        issues.append(f"{label} 违反零真实凭据或隔离临时工程红线。")
    issues.extend(_validate_provenance_fields(label, evidence))
    issues.extend(_validate_install_and_start(label, evidence.install_and_start))

    seen_cases: set[str] = set()
    for rec in evidence.replays:
        if rec.case_id in seen_cases:
            issues.append(f"{label} 存在重复的重放用例：{rec.case_id}")
        seen_cases.add(rec.case_id)
        issues.extend(_validate_single_replay_record(label, rec, specs))

    expected_set = set(EXPECTED_FIXED_CASE_IDS)
    if seen_cases != expected_set:
        missing = sorted(expected_set - seen_cases)
        extra = sorted(seen_cases - expected_set)
        issues.append(f"{label} 固定重放用例集合不匹配（缺失 {missing}，多余 {extra}）。")
    issues.extend(_scan_sensitive_leaks(evidence.to_dict(), label))
    return issues


def _python_minor(version: str) -> str:
    """提取 Python 版本号的主次版本（如 3.12）。"""
    parts = version.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else version


def _validate_cross_platform_provenance(
    linux_ev: PlatformReplayEvidence,
    win_ev: PlatformReplayEvidence,
) -> list[str]:
    """核对 Linux 与 Windows 双平台证据来自同一代码提交、同一包版本与一致运行来源。"""
    issues: list[str] = []
    if linux_ev.git_commit_sha != win_ev.git_commit_sha:
        issues.append(
            f"双平台 git_commit_sha 不一致：Linux={linux_ev.git_commit_sha} vs "
            f"Windows={win_ev.git_commit_sha}"
        )
    if linux_ev.package_version != win_ev.package_version:
        issues.append(
            f"双平台 package_version 不一致：Linux={linux_ev.package_version} vs "
            f"Windows={win_ev.package_version}"
        )
    if linux_ev.install_and_start.cli_version_output != win_ev.install_and_start.cli_version_output:
        issues.append("双平台 emberlab --version 输出不一致。")
    if _python_minor(linux_ev.python_version) != _python_minor(win_ev.python_version):
        issues.append(
            f"双平台 Python 主次版本不一致：Linux={linux_ev.python_version} vs "
            f"Windows={win_ev.python_version}"
        )
    both_ci = (
        linux_ev.execution_environment == "ci_github_actions"
        and win_ev.execution_environment == "ci_github_actions"
    )
    if both_ci and linux_ev.ci_run_url != win_ev.ci_run_url:
        issues.append(
            f"双平台 CI 来源未指向同一 GitHub Actions Run："
            f"Linux={linux_ev.ci_run_url} vs Windows={win_ev.ci_run_url}"
        )
    return issues


def _compare_numeric_outputs(
    case_id: str,
    linux_nums: dict[str, float],
    win_nums: dict[str, float],
    abs_tol: float,
    rel_tol: float,
) -> tuple[list[MetricComparisonRow], list[str]]:
    """逐项比对双平台在同一固定录制重放中的数值输出与预登记容差。"""
    rows: list[MetricComparisonRow] = []
    issues: list[str] = []
    linux_keys = set(linux_nums.keys())
    win_keys = set(win_nums.keys())
    if linux_keys != win_keys:
        missing_w = sorted(linux_keys - win_keys)
        missing_l = sorted(win_keys - linux_keys)
        issues.append(
            f"{case_id} 双平台输出指标键集不一致（Win 缺 {missing_w}，Linux 缺 {missing_l}）。"
        )
    for metric in sorted(linux_keys & win_keys):
        lv = linux_nums[metric]
        wv = win_nums[metric]
        abs_diff = abs(lv - wv)
        scale = max(abs(lv), abs(wv), 1.0)
        rel_diff = abs_diff / scale
        ok = abs_diff <= max(abs_tol, rel_tol * max(abs(lv), abs(wv)))
        rows.append(
            MetricComparisonRow(
                case_id=case_id,
                metric=metric,
                linux_value=lv,
                windows_value=wv,
                abs_diff=abs_diff,
                rel_diff=rel_diff,
                abs_tol=abs_tol,
                rel_tol=rel_tol,
                within_tolerance=ok,
            )
        )
        if not ok:
            issues.append(
                f"{case_id}.{metric} 跨平台数值超出容差：Linux={lv} vs Windows={wv} "
                f"(abs_diff={abs_diff:.3e})"
            )
    return (rows, issues)


def _compare_case_pair(
    linux_rec: FixedRecordingReplayRecord,
    win_rec: FixedRecordingReplayRecord,
    abs_tol: float,
    rel_tol: float,
) -> CrossPlatformCaseComparison:
    """比对双平台在同一固定录制用例上的 SHA-256、排序与数值一致性。"""
    case_id = linux_rec.case_id
    issues: list[str] = []
    rec_match = linux_rec.recording_canonical_sha256 == win_rec.recording_canonical_sha256
    if not rec_match:
        issues.append(f"{case_id} 双平台固定录制规范 SHA-256 不一致。")
    aux_match = (
        linux_rec.auxiliary_recording_canonical_sha256
        == win_rec.auxiliary_recording_canonical_sha256
    )
    if not aux_match:
        issues.append(f"{case_id} 双平台辅助留出录制规范 SHA-256 不一致。")
    script_match = linux_rec.script_sha256 == win_rec.script_sha256
    if not script_match:
        issues.append(f"{case_id} 双平台固定脚本 SHA-256 不一致。")
    if linux_rec.dataset_id != win_rec.dataset_id or linux_rec.session_id != win_rec.session_id:
        issues.append(f"{case_id} 双平台录制 dataset_id/session_id 不一致。")
    rank_match = linux_rec.candidate_ranking == win_rec.candidate_ranking
    if not rank_match:
        issues.append(
            f"{case_id} 双平台候选排序不一致：{linux_rec.candidate_ranking} vs "
            f"{win_rec.candidate_ranking}"
        )
    rows, metric_issues = _compare_numeric_outputs(
        case_id, linux_rec.numeric_outputs, win_rec.numeric_outputs, abs_tol, rel_tol
    )
    issues.extend(metric_issues)
    all_ok = all(r.within_tolerance for r in rows) and not metric_issues
    return CrossPlatformCaseComparison(
        case_id=case_id,
        dataset_id=linux_rec.dataset_id,
        recording_sha256_matched=rec_match,
        recording_canonical_sha256=linux_rec.recording_canonical_sha256,
        auxiliary_recording_sha256_matched=aux_match,
        auxiliary_recording_canonical_sha256=linux_rec.auxiliary_recording_canonical_sha256,
        script_sha256_matched=script_match,
        script_sha256=linux_rec.script_sha256,
        ranking_matched=rank_match,
        linux_candidate_ranking=linux_rec.candidate_ranking,
        windows_candidate_ranking=win_rec.candidate_ranking,
        all_metrics_within_tolerance=all_ok,
        metric_comparisons=tuple(rows),
        issues=tuple(issues),
    )


def compare_cross_platform_replays(
    linux_evidence: PlatformReplayEvidence,
    windows_evidence: PlatformReplayEvidence,
    *,
    abs_tol: float = DEFAULT_CROSS_PLATFORM_ABS_TOL,
    rel_tol: float = DEFAULT_CROSS_PLATFORM_REL_TOL,
) -> CrossPlatformComparisonResult:
    """核对 Linux 与 Windows 双平台来源、安装启动与绑定仓库固定样本的 SHA 与数值一致性。"""
    specs = expected_fixed_replay_specs()
    issues: list[str] = []
    issues.extend(_validate_platform_evidence(linux_evidence, "Linux", specs))
    issues.extend(_validate_platform_evidence(windows_evidence, "Windows", specs))
    issues.extend(_validate_cross_platform_provenance(linux_evidence, windows_evidence))

    linux_map = {rec.case_id: rec for rec in linux_evidence.replays}
    win_map = {rec.case_id: rec for rec in windows_evidence.replays}
    if set(linux_map.keys()) != set(win_map.keys()):
        issues.append(
            f"双平台重放用例集合不一致：Linux={sorted(linux_map)} vs Windows={sorted(win_map)}"
        )

    comparisons: list[CrossPlatformCaseComparison] = []
    for case_id in EXPECTED_FIXED_CASE_IDS:
        if case_id in linux_map and case_id in win_map:
            comp = _compare_case_pair(linux_map[case_id], win_map[case_id], abs_tol, rel_tol)
            comparisons.append(comp)
            issues.extend(comp.issues)

    if len(comparisons) != len(EXPECTED_FIXED_CASE_IDS):
        issues.append("双平台未完整覆盖全部 3 组固定录制重放用例。")

    return CrossPlatformComparisonResult(
        passed=not issues,
        linux_os=linux_evidence.os_name,
        windows_os=windows_evidence.os_name,
        linux_platform=linux_evidence.platform_label,
        windows_platform=windows_evidence.platform_label,
        linux_python_version=linux_evidence.python_version,
        windows_python_version=windows_evidence.python_version,
        linux_package_version=linux_evidence.package_version,
        windows_package_version=windows_evidence.package_version,
        git_commit_sha=linux_evidence.git_commit_sha,
        linux_execution_environment=linux_evidence.execution_environment,
        windows_execution_environment=windows_evidence.execution_environment,
        linux_ci_run_url=linux_evidence.ci_run_url,
        windows_ci_run_url=windows_evidence.ci_run_url,
        linux_ci_job_name=linux_evidence.ci_job_name,
        windows_ci_job_name=windows_evidence.ci_job_name,
        hardware_executed=linux_evidence.hardware_executed or windows_evidence.hardware_executed,
        hardware_verified=linux_evidence.hardware_verified and windows_evidence.hardware_verified,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
        cases=tuple(comparisons),
        issues=tuple(issues),
    )


def _validate_criterion_entry(entry: CriterionEvidenceEntry) -> list[str]:
    """按 v0.1 规格核对单条 A1–A14 验收项，严格禁止纯声明式文本宣称实机通过。"""
    issues: list[str] = []
    spec = CRITERION_SPECS.get(entry.criterion_id)
    if spec is None:
        return [f"未知的验收编号：{entry.criterion_id}"]
    _, spec_hw_required, _ = spec
    if entry.hardware_required != spec_hw_required:
        issues.append(
            f"{entry.criterion_id} hardware_required={entry.hardware_required} 与规格定义"
            f"（{spec_hw_required}）不符。"
        )
    if entry.hardware_required and entry.hardware_status == "not_required":
        issues.append(f"{entry.criterion_id} 规格要求实机验证，禁止标为 not_required。")
    if entry.hardware_status == "verified":
        issues.append(
            f"{entry.criterion_id} 在离线汇总包中声称 hardware_status='verified'；"
            "本离线核对器不接受纯文本声明作为实机签收凭据，须由独立实机资料包"
            "（verify-raw / verify-online --require-hardware）与人工台架复核完成。"
        )
    if entry.hardware_status == "unverified" and not entry.unverified_gaps:
        issues.append(f"{entry.criterion_id} 标记为 unverified 但未列出具体未验证缺口。")
    if entry.hardware_platforms_covered:
        issues.append(
            f"{entry.criterion_id} 在离线软件汇总包中声明了实机覆盖平台"
            f" {list(entry.hardware_platforms_covered)}，缺少可核验独立实机资料包，已拒收。"
        )
    return issues


def _validate_criteria_matrix(
    criteria: tuple[CriterionEvidenceEntry, ...],
) -> tuple[list[str], list[str], list[str], set[str], set[str]]:
    """核对 A1–A14 覆盖完整性并汇总未验证项、覆盖平台与软件失败项。"""
    issues: list[str] = []
    seen_ids: list[str] = [c.criterion_id for c in criteria]
    if len(seen_ids) != len(set(seen_ids)):
        issues.append("criteria 列表中存在重复的验收编号。")
    missing = [cid for cid in REQUIRED_CRITERIA_IDS if cid not in set(seen_ids)]
    extra = [cid for cid in seen_ids if cid not in CRITERION_SPECS]
    if missing:
        issues.append(f"缺少必填验收项：{', '.join(missing)}")
    if extra:
        issues.append(f"存在非法的验收编号：{', '.join(extra)}")

    unverified_ids: list[str] = []
    unverified_summary: list[str] = []
    ci_platforms: set[str] = set()
    hw_platforms: set[str] = set()
    for entry in criteria:
        issues.extend(_validate_criterion_entry(entry))
        ci_platforms.update(entry.ci_platforms_covered)
        hw_platforms.update(entry.hardware_platforms_covered)
        if entry.ci_software_status != "passed":
            issues.append(f"{entry.criterion_id} 软件/CI 状态未通过：{entry.ci_software_status}")
        if entry.hardware_status == "unverified":
            unverified_ids.append(entry.criterion_id)
            unverified_summary.extend(
                f"[{entry.criterion_id} {entry.title}] {gap}" for gap in entry.unverified_gaps
            )
    return (issues, unverified_ids, unverified_summary, ci_platforms, hw_platforms)


def _check_claimed_release_honesty(
    bundle: ReleaseEvidenceBundle,
    *,
    actual_release_ready: bool,
    actual_release_status: str,
    actual_all_passed: bool,
) -> list[str]:
    """拦截任何企图通过改写声明字段绕过实机发布门禁的行为。"""
    issues: list[str] = []
    if bundle.claimed_release_ready != actual_release_ready:
        issues.append(
            f"声明的 claimed_release_ready={bundle.claimed_release_ready} 与离线发布门禁结论"
            f"（{actual_release_ready}）冲突；无独立实机签收凭据时禁止标为已发布通过。"
        )
    if bundle.claimed_all_criteria_passed != actual_all_passed:
        issues.append(
            f"声明的 claimed_all_criteria_passed={bundle.claimed_all_criteria_passed} 与核对结论"
            f"（{actual_all_passed}）冲突。"
        )
    if bundle.claimed_release_status != actual_release_status:
        issues.append(
            f"声明的 claimed_release_status={bundle.claimed_release_status!r} 与核对结论"
            f"（{actual_release_status!r}）不一致。"
        )
    return issues


def verify_release_evidence_bundle(
    bundle: ReleaseEvidenceBundle,
    *,
    abs_tol: float = DEFAULT_CROSS_PLATFORM_ABS_TOL,
    rel_tol: float = DEFAULT_CROSS_PLATFORM_REL_TOL,
) -> ReleaseEvidenceReport:
    """只读执行双平台固定样本核对、A1–A14 完整性核对与离线发布阻断门禁。"""
    cross = compare_cross_platform_replays(
        bundle.linux_replay,
        bundle.windows_replay,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    issues: list[str] = list(cross.issues)
    crit_issues, unverified_ids, unverified_summary, ci_plats, _ = _validate_criteria_matrix(
        bundle.criteria
    )
    issues.extend(crit_issues)
    if bundle.upstream_build.upstream_pr_submitted:
        issues.append("本任务禁止向上游提交 PR，upstream_pr_submitted 不应为 true。")

    # 离线软件汇总核对器不接受纯声明式 JSON 文本开放实机发布，恒定阻断发布就绪标记。
    pre_claim_sw_ok = cross.passed and not issues
    actual_release_ready = False
    actual_all_passed = False
    actual_status = (
        "release_blocked_unverified_hardware"
        if pre_claim_sw_ok
        else "release_blocked_verification_failed"
    )

    honesty_issues = _check_claimed_release_honesty(
        bundle,
        actual_release_ready=actual_release_ready,
        actual_release_status=actual_status,
        actual_all_passed=actual_all_passed,
    )
    issues.extend(honesty_issues)
    if honesty_issues:
        actual_status = "release_blocked_verification_failed"

    software_ok = cross.passed and not issues
    return ReleaseEvidenceReport(
        schema_version=RELEASE_EVIDENCE_SCHEMA_VERSION,
        ticket=bundle.ticket,
        issue=bundle.issue,
        verified_at=datetime.now(UTC).isoformat(),
        software_verification_passed=software_ok,
        cross_platform_passed=cross.passed,
        all_criteria_passed=False,
        release_ready=False,
        release_status=actual_status,
        ci_platforms_covered=tuple(sorted(ci_plats | {"Linux", "Windows"}))
        if cross.passed
        else tuple(sorted(ci_plats)),
        hardware_platforms_covered=(),
        unverified_criteria_ids=tuple(unverified_ids),
        cross_platform=cross,
        upstream_build=bundle.upstream_build,
        criteria=bundle.criteria,
        unverified_evidence_summary=tuple(unverified_summary),
        compatibility_notes=bundle.compatibility_notes,
        issues=tuple(issues),
    )


def _render_cross_platform_section(cross: CrossPlatformComparisonResult) -> list[str]:
    """渲染双平台安装、启动与固定录制重放比对小节（含完整 64 位 SHA-256）。"""
    lines = [
        "## 1. 跨平台安装、启动与同一固定录制离线重放核对（Linux / Windows）",
        "",
        "| 维度 | Linux | Windows | 核对结论 |",
        "| --- | --- | --- | --- |",
        f"| 操作系统与架构 | `{cross.linux_platform}` | "
        f"`{cross.windows_platform}` | 双平台独立执行 |",
        f"| Python / 包版本 | `{cross.linux_python_version}` / `{cross.linux_package_version}` | "
        f"`{cross.windows_python_version}` / `{cross.windows_package_version}` | 锁定环境一致 |",
        f"| 同一 Git 提交 SHA | `{cross.git_commit_sha}` | `{cross.git_commit_sha}` | 完全一致 |",
        f"| 执行来源 | `{cross.linux_execution_environment}` "
        f"(`{cross.linux_ci_job_name or '-'}`) | "
        f"`{cross.windows_execution_environment}` (`{cross.windows_ci_job_name or '-'}`) | "
        "仅普通 CI / 隔离测试（非真机） |",
        f"| CI Run 链接 | {cross.linux_ci_run_url or '本地隔离运行'} | "
        f"{cross.windows_ci_run_url or '本地隔离运行'} | 脱敏保留证据 |",
        "",
        "### 固定录制完整 64 位规范 SHA-256 与数值一致性明细",
        "",
        "| 用例 | 数据集 | 主录制完整规范 SHA-256 | 辅助留出完整规范 SHA-256 | "
        "脚本 SHA-256 | SHA/排序/容差 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for case in cross.cases:
        all_ok = (
            case.recording_sha256_matched
            and case.auxiliary_recording_sha256_matched
            and case.script_sha256_matched
            and case.ranking_matched
            and case.all_metrics_within_tolerance
        )
        aux_cell = (
            f"`{case.auxiliary_recording_canonical_sha256}`"
            if case.auxiliary_recording_canonical_sha256
            else "—"
        )
        lines.append(
            f"| `{case.case_id}` | `{case.dataset_id}` | "
            f"`{case.recording_canonical_sha256}` | {aux_cell} | "
            f"`{case.script_sha256}` | {'全部一致' if all_ok else '存在差异'} |"
        )
    lines.extend(
        [
            "",
            "| 用例 | 指标 | Linux 实测值 | Windows 实测值 | 绝对差 | 容差内 |",
            "| --- | --- | ---: | ---: | ---: | --- |",
        ]
    )
    for case in cross.cases:
        for row in case.metric_comparisons:
            lines.append(
                f"| `{row.case_id}` | `{row.metric}` | `{row.linux_value:.12g}` | "
                f"`{row.windows_value:.12g}` | `{row.abs_diff:.3e}` | "
                f"{'是' if row.within_tolerance else '否'} |"
            )
    lines.append("")
    return lines


def _render_criteria_section(criteria: tuple[CriterionEvidenceEntry, ...]) -> list[str]:
    """渲染 A1–A14 逐项验收证据与实测缺口总表。"""
    lines = [
        "## 2. A1–A14 逐项验收核对总表（区分普通 CI 与实机覆盖）",
        "",
        "| 编号 | 验收项 | 关联票据 | 普通 CI / 软件 | 需实机 | 实机状态 | "
        "实机覆盖平台 | 硬件 / 固件 / 上游构建 | 兼容性差异 | 未验证缺口 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in criteria:
        hw_plats = ", ".join(c.hardware_platforms_covered) if c.hardware_platforms_covered else "无"
        compat = "；".join(c.compatibility_differences) if c.compatibility_differences else "无"
        gaps = "；".join(c.unverified_gaps) if c.unverified_gaps else "无"
        hw_fw = f"{c.hardware_profile} / {c.firmware_info} / {c.upstream_build_ref}"
        lines.append(
            f"| **{c.criterion_id}** | {c.title} | {', '.join(c.related_tickets)} | "
            f"`{c.ci_software_status}` | {'是' if c.hardware_required else '否'} | "
            f"`{c.hardware_status}` | {hw_plats} | {hw_fw} | {compat} | {gaps} |"
        )
    lines.append("")
    return lines


def render_release_evidence_markdown(report: ReleaseEvidenceReport) -> str:
    """将 v0.1 跨平台与 A1–A14 发布门禁核对结果渲染为中文 Markdown 报告。"""
    hw_plats = ", ".join(report.hardware_platforms_covered) or "无（0 个平台完成实机验收）"
    ci_plats = ", ".join(report.ci_platforms_covered) or "无"
    release_banner = (
        "**禁止标为已发布通过（`release_ready = false`，"
        f"`release_status = {report.release_status}`）："
        "尚有实机证据未验证，模拟与 CI 回环不等于真机实测；"
        "本离线核对器仅作 A1–A14 软件汇总与未实机阻断，不接受纯文本声明开放发布**"
    )
    sw_flag = str(report.software_verification_passed).lower()
    cp_flag = str(report.cross_platform_passed).lower()
    lines = [
        f"# EmberProbe Lab v0.1 跨平台复核与首版证据汇总报告（{report.ticket} / {report.issue}）",
        "",
        f"> **发布门禁结论**：{release_banner}",
        "",
        f"- **软件与跨平台核对**：`software_verification_passed = {sw_flag}`，"
        f"`cross_platform_passed = {cp_flag}`",
        f"- **发布就绪门禁**：`release_ready = {str(report.release_ready).lower()}`，"
        f"`all_criteria_passed = {str(report.all_criteria_passed).lower()}`",
        f"- **普通 CI 覆盖平台**：{ci_plats}",
        f"- **真实硬件覆盖平台**：{hw_plats}",
        f"- **上游基线与构建**：`{report.upstream_build.repo}` @ "
        f"`{report.upstream_build.baseline_commit}`（`{report.upstream_build.version_label}`）",
        f"- **与上游正式版差异**：{report.upstream_build.diff_from_official_release}",
        "- **离线核对可信边界**：JSON 中的 `ci_run_url` 与 `git_commit_sha` "
        "在本工具内执行格式与双平台一致性核对，权威 CI 运行记录以 GitHub Actions 页面为准；"
        "真机签收须另行通过独立实机资料包（`verify-raw` / `verify-online --require-hardware`）"
        "与人工台架复核完成。",
        "",
    ]
    lines.extend(_render_cross_platform_section(report.cross_platform))
    lines.extend(_render_criteria_section(report.criteria))

    lines.append("## 3. 明确列出的未验证证据（模拟、回环与普通 CI 均不等于实测）")
    lines.append("")
    if report.unverified_evidence_summary:
        for idx, item in enumerate(report.unverified_evidence_summary, start=1):
            lines.append(f"{idx}. {item}")
    else:
        lines.append("无。")
    lines.append("")

    if report.compatibility_notes:
        lines.append("## 4. 跨平台与上游兼容性差异汇总")
        lines.append("")
        for note in report.compatibility_notes:
            lines.append(f"- {note}")
        lines.append("")

    if report.issues:
        lines.append("## 5. 核对检出问题")
        lines.append("")
        for issue in report.issues:
            lines.append(f"- {issue}")
        lines.append("")
    return "\n".join(lines)
