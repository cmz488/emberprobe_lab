"""脱离设备与重启后端后的离线持久化运行重放、完整性核验与容差比对（T21 / A7 / A9）。"""

from __future__ import annotations

import contextlib
import json
import math
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pyarrow.parquet as pq

from emberlab.data import load_recording
from emberlab.isolation import (
    BoundaryViolationError,
    ExecutionPolicy,
    ResourceLimitError,
    SanitizedAuditLogger,
    load_execution_policy,
    redact_external_path,
    redact_text,
)
from emberlab.kernel_backend import (
    DEFAULT_EXECUTE_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    KernelExecutionError,
    _request_backend,
    _require_live_record,
    start_backend,
)
from emberlab.run_store import (
    INTEGRITY_MANIFEST_FILENAME,
    CodeSnapshotInfo,
    ConfigSnapshotInfo,
    DependencySnapshotInfo,
    InputSnapshotInfo,
    PreparedRun,
    RunEvent,
    SolidifiedRunResult,
    _allocate_run_dir,
    _atomic_write_bytes,
    _atomic_write_json,
    _deserialize_solidified_run,
    _load_run_from_dir,
    _resolve_safe_run_subpath,
    _sha256_file,
    _snapshot_dependencies,
    _utc_now_iso,
    finalize_solidified_run,
    validate_run_id,
    write_run_integrity_manifest,
)

REPLAY_SCHEMA_VERSION = 1
REPLAY_REPORT_FILENAME = "replay_report.json"
DEFAULT_REPLAY_ABS_TOL = 1e-9
DEFAULT_REPLAY_REL_TOL = 1e-6
_PREVIEW_MAX_CHARS = 400
_NON_FINITE_WRAPPER_RE = re.compile(
    r"^(?:np\.)?float\d*\(\s*([+-]?(?:inf(?:inity)?|nan))\s*\)$",
    re.IGNORECASE,
)
_STDOUT_NUM_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s,;(\[{]))"
    r"(?:([A-Za-z_][A-Za-z0-9_.-]*)\s*[:=]\s*)?"
    r"([+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|inf(?:inity)?|nan))"
    r"(?=$|[\s,;)\]}%])",
    re.IGNORECASE | re.MULTILINE,
)

ReplayVerdict = Literal[
    "matched",
    "tolerance_exceeded",
    "failure_reproduced",
    "execution_diverged",
    "incomplete_parent_preserved",
    "missing_materials",
    "tampered",
    "inspect_only",
]


def _validate_non_negative_tol(value: object, label: str) -> float:
    """校验容差参数为非负有限浮点数，拒绝布尔值与 NaN/Inf。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为非负有限数值：{value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0:
        raise ValueError(f"{label} 必须为非负有限数值：{value!r}")
    return num


def _is_numeric_scalar(value: object) -> bool:
    """判断值是否为非布尔型的 int 或 float 数值。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_float_scalar_text(text: str | None) -> tuple[bool, float | None]:
    """解析表达式结果文本中的数值（含 inf/-inf/nan 与 numpy 包装），返回 (是否数值, 值)。"""
    if text is None or not text.strip():
        return (False, None)
    stripped = text.strip()
    try:
        return (True, float(stripped))
    except ValueError:
        pass
    matched = _NON_FINITE_WRAPPER_RE.fullmatch(stripped)
    if matched is not None:
        return (True, float(matched.group(1)))
    return (False, None)


@dataclass(frozen=True)
class FieldTolerance:
    """单个结果字段的预登记绝对与相对容差配置。"""

    abs_tol: float = DEFAULT_REPLAY_ABS_TOL
    rel_tol: float = DEFAULT_REPLAY_REL_TOL

    def __post_init__(self) -> None:
        """校验单字段容差合法性。"""
        object.__setattr__(self, "abs_tol", _validate_non_negative_tol(self.abs_tol, "abs_tol"))
        object.__setattr__(self, "rel_tol", _validate_non_negative_tol(self.rel_tol, "rel_tol"))

    def to_dict(self) -> dict[str, float]:
        """转换为可 JSON 序列化的容差字典。"""
        return {"abs_tol": self.abs_tol, "rel_tol": self.rel_tol}


def _coerce_field_tolerance(
    key: str,
    item: object,
    default_abs: float,
    default_rel: float,
) -> FieldTolerance:
    """将单字段容差条目规整为 FieldTolerance。"""
    if isinstance(item, FieldTolerance):
        return item
    if isinstance(item, Mapping):
        return FieldTolerance(
            abs_tol=float(item.get("abs_tol", default_abs)),
            rel_tol=float(item.get("rel_tol", default_rel)),
        )
    raise ValueError(f"field_tolerances[{key!r}] 必须为 FieldTolerance 或字典。")


@dataclass(frozen=True)
class ReplayToleranceConfig:
    """离线重放预登记容差与比对规则配置。"""

    abs_tol: float = DEFAULT_REPLAY_ABS_TOL
    rel_tol: float = DEFAULT_REPLAY_REL_TOL
    field_tolerances: Mapping[str, FieldTolerance] = field(default_factory=dict)
    strict_stdout: bool = False
    strict_figures: bool = False

    def __post_init__(self) -> None:
        """校验全局与单字段容差配置并归一化映射。"""
        abs_t = _validate_non_negative_tol(self.abs_tol, "abs_tol")
        rel_t = _validate_non_negative_tol(self.rel_tol, "rel_tol")
        object.__setattr__(self, "abs_tol", abs_t)
        object.__setattr__(self, "rel_tol", rel_t)
        normalized: dict[str, FieldTolerance] = {}
        for key, item in self.field_tolerances.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("field_tolerances 的字段键必须为非空字符串。")
            normalized[key.strip()] = _coerce_field_tolerance(key, item, abs_t, rel_t)
        object.__setattr__(self, "field_tolerances", normalized)

    def resolve_field(self, field_path: str) -> FieldTolerance:
        """按完整字段路径或去掉 custom_result. 前缀后的短名解析生效容差。"""
        if field_path in self.field_tolerances:
            return self.field_tolerances[field_path]
        prefix = "custom_result."
        if field_path.startswith(prefix):
            short_key = field_path[len(prefix) :]
            if short_key in self.field_tolerances:
                return self.field_tolerances[short_key]
        return FieldTolerance(abs_tol=self.abs_tol, rel_tol=self.rel_tol)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的容差配置字典。"""
        return {
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
            "field_tolerances": {k: v.to_dict() for k, v in self.field_tolerances.items()},
            "strict_stdout": self.strict_stdout,
            "strict_figures": self.strict_figures,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, object] | None) -> ReplayToleranceConfig:
        """从 JSON/TOML 字典解析预登记容差配置。"""
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ValueError("tolerance 配置必须为字典对象。")
        raw_fields = data.get("field_tolerances")
        if raw_fields is not None and not isinstance(raw_fields, Mapping):
            raise ValueError("tolerance.field_tolerances 必须为字典对象。")
        return cls(
            abs_tol=data.get("abs_tol", DEFAULT_REPLAY_ABS_TOL),  # type: ignore[arg-type]
            rel_tol=data.get("rel_tol", DEFAULT_REPLAY_REL_TOL),  # type: ignore[arg-type]
            field_tolerances=dict(raw_fields or {}),  # type: ignore[arg-type]
            strict_stdout=bool(data.get("strict_stdout", False)),
            strict_figures=bool(data.get("strict_figures", False)),
        )


@dataclass(frozen=True)
class ReplayMissingItem:
    """单条缺失持久材料的定位与原因记录。"""

    category: str
    path: str
    required: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "category": self.category,
            "path": self.path,
            "required": self.required,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReplayTamperItem:
    """单条完整性校验失败或篡改证据记录。"""

    category: str
    path: str
    expected: str | None
    actual: str | None
    reason: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "category": self.category,
            "path": self.path,
            "expected": self.expected,
            "actual": self.actual,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReplayMaterialCheck:
    """父运行持久材料的完整性与防篡改核验报告（纯只读，不执行代码）。"""

    parent_run_id: str
    parent_status: str
    parent_dir: Path
    complete: bool
    intact: bool
    executable: bool
    missing_items: tuple[ReplayMissingItem, ...]
    tampered_items: tuple[ReplayTamperItem, ...]
    warnings: tuple[str, ...]
    checked_files: tuple[str, ...]
    summary: str
    integrity_manifest_present: bool = True
    integrity_verified: bool = True

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的材料核验字典。"""
        return {
            "parent_run_id": self.parent_run_id,
            "parent_status": self.parent_status,
            "parent_dir": str(self.parent_dir),
            "complete": self.complete,
            "intact": self.intact,
            "executable": self.executable,
            "integrity_manifest_present": self.integrity_manifest_present,
            "integrity_verified": self.integrity_verified,
            "missing_items": [item.to_dict() for item in self.missing_items],
            "tampered_items": [item.to_dict() for item in self.tampered_items],
            "warnings": list(self.warnings),
            "checked_files": list(self.checked_files),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class NumericComparisonItem:
    """单个数值结果字段的重放容差比对明细。"""

    field_path: str
    parent_value: float
    replay_value: float
    abs_diff: float
    rel_diff: float | None
    abs_tol: float
    rel_tol: float
    within_tolerance: bool

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "field_path": self.field_path,
            "parent_value": self.parent_value,
            "replay_value": self.replay_value,
            "abs_diff": self.abs_diff,
            "rel_diff": self.rel_diff,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
            "within_tolerance": self.within_tolerance,
        }


@dataclass(frozen=True)
class ValueDifferenceItem:
    """单条非数值差异、结构差异或超容差明细。"""

    field_path: str
    kind: str
    parent_value: object
    replay_value: object
    reason: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "field_path": self.field_path,
            "kind": self.kind,
            "parent_value": self.parent_value,
            "replay_value": self.replay_value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReplayDiffReport:
    """父运行与重放运行之间的数据区间、配置、版本、数值与产物差异报告。"""

    parent_run_id: str
    replay_run_id: str
    tolerance: ReplayToleranceConfig
    within_tolerance: bool
    status_matched: bool
    parent_status: str
    replay_status: str
    input_diff: dict[str, object]
    config_diff: dict[str, object]
    version_diff: dict[str, object]
    numeric_comparisons: tuple[NumericComparisonItem, ...]
    value_differences: tuple[ValueDifferenceItem, ...]
    text_diff: dict[str, object]
    figure_diff: dict[str, object]
    summary: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的差异报告字典。"""
        return {
            "parent_run_id": self.parent_run_id,
            "replay_run_id": self.replay_run_id,
            "tolerance": self.tolerance.to_dict(),
            "within_tolerance": self.within_tolerance,
            "status_matched": self.status_matched,
            "parent_status": self.parent_status,
            "replay_status": self.replay_status,
            "input_diff": dict(self.input_diff),
            "config_diff": dict(self.config_diff),
            "version_diff": dict(self.version_diff),
            "numeric_comparisons": [item.to_dict() for item in self.numeric_comparisons],
            "value_differences": [item.to_dict() for item in self.value_differences],
            "text_diff": dict(self.text_diff),
            "figure_diff": dict(self.figure_diff),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class OfflineGuardReport:
    """离线重放硬件、Bridge 与采集零调用守卫证明。"""

    hardware_access_allowed: bool = False
    bridge_calls_allowed: bool = False
    capture_actions_allowed: bool = False
    hardware_access_detected: bool = False
    blocked_attempts: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "hardware_access_allowed": self.hardware_access_allowed,
            "bridge_calls_allowed": self.bridge_calls_allowed,
            "capture_actions_allowed": self.capture_actions_allowed,
            "hardware_access_detected": self.hardware_access_detected,
            "blocked_attempts": [dict(item) for item in self.blocked_attempts],
        }


@dataclass(frozen=True)
class ParentEvidenceSummary:
    """父运行保留的只读证据摘要（含完成、取消、超时与失败回溯）。"""

    run_id: str
    status: str
    mode: str
    experiment_name: str
    created_at: str
    finished_at: str | None
    code_sha256: str
    dataset_id: str | None
    error: KernelExecutionError | None
    stdout_preview: str
    stderr_preview: str
    events_count: int

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的父运行证据摘要字典。"""
        return {
            "run_id": self.run_id,
            "status": self.status,
            "mode": self.mode,
            "experiment_name": self.experiment_name,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "code_sha256": self.code_sha256,
            "dataset_id": self.dataset_id,
            "error": self.error.to_dict() if self.error is not None else None,
            "stdout_preview": self.stdout_preview,
            "stderr_preview": self.stderr_preview,
            "events_count": self.events_count,
        }


@dataclass(frozen=True)
class ReplayRunResult:
    """离线重放单次执行的完整结构化结果与证据清单。"""

    schema_version: int
    verdict: ReplayVerdict
    parent_run_id: str
    replay_run_id: str | None
    replay_run_dir: Path | None
    parent_status: str
    replay_status: str | None
    code_executed: bool
    within_tolerance: bool | None
    materials: ReplayMaterialCheck
    parent_evidence: ParentEvidenceSummary
    diff: ReplayDiffReport | None
    offline_guard: OfflineGuardReport
    replay_run: SolidifiedRunResult | None
    summary: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的离线重放完整结果字典。"""
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "parent_run_id": self.parent_run_id,
            "replay_run_id": self.replay_run_id,
            "replay_run_dir": str(self.replay_run_dir) if self.replay_run_dir is not None else None,
            "parent_status": self.parent_status,
            "replay_status": self.replay_status,
            "code_executed": self.code_executed,
            "within_tolerance": self.within_tolerance,
            "materials": self.materials.to_dict(),
            "parent_evidence": self.parent_evidence.to_dict(),
            "diff": self.diff.to_dict() if self.diff is not None else None,
            "offline_guard": self.offline_guard.to_dict(),
            "replay_run": self.replay_run.to_dict() if self.replay_run is not None else None,
            "summary": self.summary,
        }


def _resolve_parent_run_dir(policy: ExecutionPolicy, parent_run_id: str) -> Path:
    """在 T18 授权工程边界内定位父运行目录，拒绝非法 ID、符号链接与越界目录。"""
    safe_id = validate_run_id(parent_run_id)
    runs_dir = policy.paths.runs_dir.resolve()
    candidate = runs_dir / safe_id
    if candidate.is_symlink():
        raise BoundaryViolationError(
            f"拒绝访问符号链接运行目录：{safe_id}",
            code="RUN_DIR_SYMLINK_REJECTED",
            details={"run_id": safe_id},
        )
    resolved = candidate.resolve(strict=False)
    if resolved.parent != runs_dir or not resolved.is_dir():
        raise ValueError(f"当前工程中不存在运行记录：{safe_id}")
    return resolved


def _read_raw_meta_and_results(
    run_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
    """只读解析 metadata.json 与可选 results.json，返回 (meta, results, results_missing)。"""
    meta_path = run_dir / "metadata.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        raise ValueError(f"运行记录缺少有效 metadata.json：{run_dir.name}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"运行记录 metadata.json 损坏：{exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError("运行记录 metadata.json 顶层必须为 JSON 对象。")

    res_path = run_dir / "results.json"
    if res_path.is_symlink():
        raise BoundaryViolationError(
            "拒绝读取符号链接 results.json。",
            code="RUN_ARTIFACT_SYMLINK_REJECTED",
        )
    if not res_path.is_file():
        return (meta, None, True)
    try:
        res_data = json.loads(res_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"运行记录 results.json 损坏：{exc}") from exc
    if not isinstance(res_data, dict):
        raise ValueError("运行记录 results.json 顶层必须为 JSON 对象。")
    return (meta, res_data, False)


def _check_hashed_file(
    run_dir: Path,
    rel_path: str,
    *,
    category: str,
    expected_sha256: str | None,
    expected_size: int | None,
    required: bool,
    missing_reason: str,
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    checked_files: list[str],
) -> Path | None:
    """安全解析运行内子路径并校验存在性、体积与 SHA-256 摘要。"""
    resolved = _resolve_safe_run_subpath(run_dir, rel_path, category, require_exists=False)
    if not resolved.is_file():
        missing_items.append(
            ReplayMissingItem(
                category=category,
                path=rel_path,
                required=required,
                reason=missing_reason,
            )
        )
        return None

    checked_files.append(rel_path)
    actual_size = resolved.stat().st_size
    actual_sha = _sha256_file(resolved)
    if expected_size is not None and actual_size != expected_size:
        tampered_items.append(
            ReplayTamperItem(
                category=category,
                path=rel_path,
                expected=f"size={expected_size}",
                actual=f"size={actual_size}",
                reason=f"{category} 文件体积与固化记录不一致，疑似被篡改。",
            )
        )
    if expected_sha256 is not None and actual_sha != expected_sha256:
        tampered_items.append(
            ReplayTamperItem(
                category=category,
                path=rel_path,
                expected=expected_sha256,
                actual=actual_sha,
                reason=f"{category} SHA-256 校验不匹配，疑似被篡改。",
            )
        )
    return resolved


def _resolve_integrity_manifest_path(
    run_dir: Path,
    declared: object,
    tampered_items: list[ReplayTamperItem],
) -> tuple[Path | None, bool]:
    """用 _resolve_safe_run_subpath 校验 artifacts.integrity_file，严禁读取运行目录外文件。"""
    if declared is None:
        default_path = run_dir / INTEGRITY_MANIFEST_FILENAME
        if default_path.is_symlink():
            tampered_items.append(
                ReplayTamperItem(
                    category="integrity_manifest",
                    path=INTEGRITY_MANIFEST_FILENAME,
                    expected="regular_file",
                    actual="symlink",
                    reason="integrity.json 为符号链接，已拒绝读取。",
                )
            )
            return (None, True)
        return (default_path if default_path.is_file() else None, False)

    if not isinstance(declared, str) or not declared.strip():
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=str(declared),
                expected=INTEGRITY_MANIFEST_FILENAME,
                actual=str(declared),
                reason="metadata.json 中的 artifacts.integrity_file 非法。",
            )
        )
        return (None, True)

    rel = declared.strip()
    try:
        resolved = _resolve_safe_run_subpath(
            run_dir,
            rel,
            "artifacts.integrity_file",
            require_exists=False,
        )
    except ValueError as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=rel,
                expected=INTEGRITY_MANIFEST_FILENAME,
                actual=rel,
                reason=f"artifacts.integrity_file 路径越界或非法，已拒绝读取：{exc}",
            )
        )
        return (None, True)

    norm_rel = Path(rel.replace("\\", "/")).as_posix()
    if norm_rel != INTEGRITY_MANIFEST_FILENAME:
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=rel,
                expected=INTEGRITY_MANIFEST_FILENAME,
                actual=norm_rel,
                reason="artifacts.integrity_file 仅允许指向运行目录根部 integrity.json。",
            )
        )
        return (None, True)

    if not resolved.is_file():
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=rel,
                expected="file_present",
                actual="missing",
                reason="metadata.json 声明了 integrity.json 但文件缺失，完整性链路已破坏。",
            )
        )
        return (None, True)
    return (resolved, False)


def _verify_integrity_manifest(
    run_dir: Path,
    meta: Mapping[str, Any],
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    warnings: list[str],
    checked_files: list[str],
    *,
    require_integrity_manifest: bool = False,
) -> bool:
    """校验 integrity.json 并严防路径越界，返回是否存在有效完整性清单。"""
    artifacts = meta.get("artifacts") if isinstance(meta.get("artifacts"), Mapping) else {}
    manifest_path, failed_resolve = _resolve_integrity_manifest_path(
        run_dir,
        artifacts.get("integrity_file"),
        tampered_items,
    )
    if failed_resolve:
        return False
    if manifest_path is None:
        warnings.append(
            "缺少完整性清单 integrity.json，旧运行无法校验 metadata.json 与 results.json "
            "数值的完整性与防篡改。"
        )
        if require_integrity_manifest:
            missing_items.append(
                ReplayMissingItem(
                    category="integrity_manifest",
                    path=INTEGRITY_MANIFEST_FILENAME,
                    required=True,
                    reason="已要求完整性清单校验，但父运行缺少 integrity.json。",
                )
            )
        return False

    checked_files.append(manifest_path.name)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=manifest_path.name,
                expected="valid_json",
                actual="corrupt",
                reason=f"integrity.json 无法解析：{exc}",
            )
        )
        return False
    files_map = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files_map, Mapping):
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=manifest_path.name,
                expected="files_mapping",
                actual=type(files_map).__name__,
                reason="integrity.json 缺少合法的 files 映射表。",
            )
        )
        return False
    for rel, entry in files_map.items():
        _verify_one_integrity_entry(
            run_dir,
            str(rel),
            entry,
            missing_items,
            tampered_items,
            checked_files,
        )
    return True


def _verify_one_integrity_entry(
    run_dir: Path,
    rel: str,
    entry: object,
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    checked_files: list[str],
) -> None:
    """校验 integrity.json 中的单个固化文件条目，拒绝越界路径。"""
    if not isinstance(entry, Mapping):
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=rel,
                expected="object",
                actual=type(entry).__name__,
                reason="integrity.json 条目格式损坏。",
            )
        )
        return
    exp_sha = str(entry["sha256"]) if isinstance(entry.get("sha256"), str) else None
    raw_sz = entry.get("size_bytes")
    exp_size = int(raw_sz) if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) else None
    try:
        _check_hashed_file(
            run_dir,
            rel,
            category="integrity_file",
            expected_sha256=exp_sha,
            expected_size=exp_size,
            required=True,
            missing_reason=f"完整性清单登记的文件缺失：{rel}",
            missing_items=missing_items,
            tampered_items=tampered_items,
            checked_files=checked_files,
        )
    except ValueError as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="integrity_manifest",
                path=rel,
                expected="safe_run_subpath",
                actual=rel,
                reason=f"integrity.json 包含越界或非法路径：{exc}",
            )
        )


def _cross_check_meta_and_results(
    run_dir: Path,
    safe_id: str,
    meta: Mapping[str, Any],
    results: Mapping[str, Any] | None,
    tampered_items: list[ReplayTamperItem],
) -> None:
    """交叉核对 metadata.json、results.json 与 logs/execution.json 的核心状态一致性。"""
    if str(meta.get("run_id") or "") != safe_id:
        tampered_items.append(
            ReplayTamperItem(
                category="metadata",
                path="metadata.json",
                expected=safe_id,
                actual=str(meta.get("run_id") or ""),
                reason="metadata.json 中的 run_id 与运行目录名不一致。",
            )
        )
    if results is None:
        return
    for key in ("run_id", "status", "execution_id", "experiment_name", "error"):
        if meta.get(key) != results.get(key):
            tampered_items.append(
                ReplayTamperItem(
                    category="results_consistency",
                    path="results.json",
                    expected=json.dumps(meta.get(key), ensure_ascii=False),
                    actual=json.dumps(results.get(key), ensure_ascii=False),
                    reason=f"metadata.json 与 results.json 的字段 {key} 不一致，疑似被篡改。",
                )
            )
    exec_log_path = run_dir / "logs" / "execution.json"
    if not exec_log_path.is_file() or exec_log_path.is_symlink():
        return
    try:
        exec_log = json.loads(exec_log_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        tampered_items.append(
            ReplayTamperItem(
                category="execution_log",
                path="logs/execution.json",
                expected="valid_json",
                actual="corrupt",
                reason="logs/execution.json 无法解析，疑似损坏或篡改。",
            )
        )
        return
    if not isinstance(exec_log, dict):
        return
    for key in ("run_id", "status", "execution_id"):
        if exec_log.get(key) != meta.get(key):
            tampered_items.append(
                ReplayTamperItem(
                    category="execution_log",
                    path="logs/execution.json",
                    expected=str(meta.get(key)),
                    actual=str(exec_log.get(key)),
                    reason=f"logs/execution.json 与 metadata.json 的字段 {key} 不一致。",
                )
            )


def _check_config_and_dep_materials(
    run_dir: Path,
    record: SolidifiedRunResult,
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    warnings: list[str],
    checked_files: list[str],
) -> None:
    """核验代码、配置、TOML 与依赖快照的存在性及哈希完整性。"""
    _check_hashed_file(
        run_dir,
        record.code.snapshot_file,
        category="code_snapshot",
        expected_sha256=record.code.sha256,
        expected_size=record.code.size_bytes,
        required=True,
        missing_reason="缺少固化的代码快照文件，禁止改读原脚本路径。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    cfg_path = _check_hashed_file(
        run_dir,
        record.config.config_file,
        category="config_snapshot",
        expected_sha256=record.config.config_sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少固化的用户配置快照 config.json。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    if cfg_path is not None:
        _verify_config_json_matches_meta(cfg_path, record, tampered_items)

    _check_hashed_file(
        run_dir,
        record.config.lab_toml_snapshot,
        category="lab_toml_snapshot",
        expected_sha256=record.config.lab_toml_sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少固化的工程配置快照 lab.toml。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    _check_hashed_file(
        run_dir,
        record.config.channels_toml_snapshot,
        category="channels_toml_snapshot",
        expected_sha256=record.config.channels_toml_sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少固化的通道映射快照 channels.toml。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    if record.config.experiment_toml_snapshot is not None:
        _check_hashed_file(
            run_dir,
            record.config.experiment_toml_snapshot,
            category="experiment_toml_snapshot",
            expected_sha256=record.config.experiment_toml_sha256,
            expected_size=None,
            required=True,
            missing_reason="缺少固化的实验配置快照 experiment.toml。",
            missing_items=missing_items,
            tampered_items=tampered_items,
            checked_files=checked_files,
        )
    _check_hashed_file(
        run_dir,
        record.dependencies.snapshot_file,
        category="dependencies_snapshot",
        expected_sha256=record.dependencies.sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少固化的运行环境与依赖版本清单 dependencies.json。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    if record.dependencies.lockfile_snapshot is not None:
        _check_hashed_file(
            run_dir,
            record.dependencies.lockfile_snapshot,
            category="lockfile_snapshot",
            expected_sha256=record.dependencies.lockfile_sha256,
            expected_size=None,
            required=True,
            missing_reason="原运行登记了 uv.lock 锁文件副本，但当前缺失。",
            missing_items=missing_items,
            tampered_items=tampered_items,
            checked_files=checked_files,
        )
    else:
        warnings.append(
            "原运行固化时未附带 uv.lock 锁文件，将仅依据 dependencies.json 核对依赖版本。"
        )


def _verify_config_json_matches_meta(
    cfg_path: Path,
    record: SolidifiedRunResult,
    tampered_items: list[ReplayTamperItem],
) -> None:
    """校验 snapshot/config.json 内容与 metadata.json 中的 user_config 一致。"""
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="config_snapshot",
                path=record.config.config_file,
                expected="valid_json",
                actual="corrupt",
                reason=f"config.json 无法解析：{exc}",
            )
        )
        return
    if parsed != record.config.user_config:
        tampered_items.append(
            ReplayTamperItem(
                category="config_snapshot",
                path=record.config.config_file,
                expected="matches_metadata_user_config",
                actual="diverged",
                reason="snapshot/config.json 与 metadata.json 中的 user_config 不一致。",
            )
        )


def _check_input_materials(
    run_dir: Path,
    record: SolidifiedRunResult,
    *,
    require_input: bool,
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    checked_files: list[str],
) -> None:
    """核验持久化录制输入 JSON、Parquet 存档与输入清单的完整性和一致性。"""
    inp = record.input
    if not inp.present:
        if require_input:
            missing_items.append(
                ReplayMissingItem(
                    category="input_dataset",
                    path="input/",
                    required=True,
                    reason="原运行未固化持久录制输入副本，且禁止用当前工作区数据顶替。",
                )
            )
        return

    rec_rel = inp.recording_file or "input/recording.json"
    pq_rel = inp.parquet_file or "input/data.parquet"
    man_rel = inp.manifest_file or "input/input_manifest.json"

    rec_path = _check_hashed_file(
        run_dir,
        rec_rel,
        category="input_recording",
        expected_sha256=inp.recording_sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少持久化录制输入副本 recording.json，禁止用当前目录数据顶替。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    pq_path = _check_hashed_file(
        run_dir,
        pq_rel,
        category="input_parquet",
        expected_sha256=inp.parquet_sha256,
        expected_size=None,
        required=True,
        missing_reason="缺少持久化数值存档 data.parquet，禁止用当前目录数据顶替。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    man_path = _check_hashed_file(
        run_dir,
        man_rel,
        category="input_manifest",
        expected_sha256=None,
        expected_size=None,
        required=True,
        missing_reason="缺少输入溯源清单 input_manifest.json。",
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )

    if rec_path is not None:
        _verify_recording_content(rec_path, rec_rel, record, tampered_items)
    if pq_path is not None:
        _verify_parquet_content(pq_path, pq_rel, record, tampered_items)
    if man_path is not None:
        _verify_input_manifest_content(man_path, man_rel, record, tampered_items)


def _verify_recording_content(
    rec_path: Path,
    rec_rel: str,
    record: SolidifiedRunResult,
    tampered_items: list[ReplayTamperItem],
) -> None:
    """校验持久化 recording.json 可正常解析且 dataset_id/session_id 与元数据一致。"""
    try:
        ds = load_recording(rec_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="input_recording",
                path=rec_rel,
                expected="valid_recording_schema",
                actual="invalid",
                reason=f"持久化录制副本解析失败：{exc}",
            )
        )
        return
    if record.input.dataset_id and ds.dataset_id != record.input.dataset_id:
        tampered_items.append(
            ReplayTamperItem(
                category="input_recording",
                path=rec_rel,
                expected=record.input.dataset_id,
                actual=ds.dataset_id,
                reason="recording.json 的 dataset_id 与 metadata.json 不一致。",
            )
        )
    if record.input.session_id and ds.session.session_id != record.input.session_id:
        tampered_items.append(
            ReplayTamperItem(
                category="input_recording",
                path=rec_rel,
                expected=record.input.session_id,
                actual=ds.session.session_id,
                reason="recording.json 的 session_id 与 metadata.json 不一致。",
            )
        )


def _verify_parquet_content(
    pq_path: Path,
    pq_rel: str,
    record: SolidifiedRunResult,
    tampered_items: list[ReplayTamperItem],
) -> None:
    """校验持久化 data.parquet 可读且行数与固化样本总数一致。"""
    try:
        table = pq.read_table(pq_path)
    except Exception as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="input_parquet",
                path=pq_rel,
                expected="valid_parquet",
                actual="corrupt",
                reason=f"持久化 Parquet 文件损坏或无法读取：{exc}",
            )
        )
        return
    if table.num_rows != record.input.sample_count:
        tampered_items.append(
            ReplayTamperItem(
                category="input_parquet",
                path=pq_rel,
                expected=str(record.input.sample_count),
                actual=str(table.num_rows),
                reason="data.parquet 行数与 metadata.json 登记的样本数不一致。",
            )
        )


def _verify_input_manifest_content(
    man_path: Path,
    man_rel: str,
    record: SolidifiedRunResult,
    tampered_items: list[ReplayTamperItem],
) -> None:
    """交叉核验 input_manifest.json 与 metadata.json 的输入摘要及哈希。"""
    try:
        manifest = json.loads(man_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        tampered_items.append(
            ReplayTamperItem(
                category="input_manifest",
                path=man_rel,
                expected="valid_json",
                actual="corrupt",
                reason=f"input_manifest.json 解析失败：{exc}",
            )
        )
        return
    if not isinstance(manifest, dict):
        tampered_items.append(
            ReplayTamperItem(
                category="input_manifest",
                path=man_rel,
                expected="json_object",
                actual=type(manifest).__name__,
                reason="input_manifest.json 顶层必须为对象。",
            )
        )
        return
    checks = (
        ("recording_sha256", record.input.recording_sha256),
        ("parquet_sha256", record.input.parquet_sha256),
        ("dataset_id", record.input.dataset_id),
        ("sample_count", record.input.sample_count),
    )
    for key, expected in checks:
        if expected is not None and manifest.get(key) != expected:
            tampered_items.append(
                ReplayTamperItem(
                    category="input_manifest",
                    path=man_rel,
                    expected=str(expected),
                    actual=str(manifest.get(key)),
                    reason=f"input_manifest.json 的字段 {key} 与 metadata.json 不一致。",
                )
            )


def _check_figure_materials(
    run_dir: Path,
    record: SolidifiedRunResult,
    missing_items: list[ReplayMissingItem],
    tampered_items: list[ReplayTamperItem],
    checked_files: list[str],
) -> None:
    """核验原运行已登记静态图表产物的存在性与哈希完整性。"""
    for fig in record.figures:
        _check_hashed_file(
            run_dir,
            fig.path,
            category="figure_artifact",
            expected_sha256=fig.sha256,
            expected_size=fig.size_bytes,
            required=False,
            missing_reason=f"原运行登记的图表产物缺失：{fig.path}",
            missing_items=missing_items,
            tampered_items=tampered_items,
            checked_files=checked_files,
        )


def _dedup_missing_items(items: list[ReplayMissingItem]) -> tuple[ReplayMissingItem, ...]:
    """按路径去重缺失条目，优先保留更具体的语义分类（非通用 integrity_file）。"""
    by_path: dict[str, ReplayMissingItem] = {}
    for item in items:
        existing = by_path.get(item.path)
        if existing is None or existing.category == "integrity_file":
            by_path[item.path] = item
    return tuple(by_path.values())


def _dedup_tamper_items(items: list[ReplayTamperItem]) -> tuple[ReplayTamperItem, ...]:
    """按路径去重篡改条目，优先保留更具体的语义分类。"""
    by_path: dict[str, ReplayTamperItem] = {}
    for item in items:
        existing = by_path.get(item.path)
        if existing is None or existing.category == "integrity_file":
            by_path[item.path] = item
    return tuple(by_path.values())


def _inspect_parent_run(
    policy: ExecutionPolicy,
    parent_run_id: str,
    *,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
) -> tuple[SolidifiedRunResult, ReplayMaterialCheck]:
    """在已校验的工程策略下加载父运行并完成全量只读材料与防篡改检查。"""
    safe_id = validate_run_id(parent_run_id)
    parent_dir = _resolve_parent_run_dir(policy, safe_id)
    meta, results, results_missing = _read_raw_meta_and_results(parent_dir)
    record = _load_run_from_dir(parent_dir)

    missing_items: list[ReplayMissingItem] = []
    tampered_items: list[ReplayTamperItem] = []
    warnings: list[str] = []
    checked_files: list[str] = ["metadata.json"]

    if results_missing:
        missing_items.append(
            ReplayMissingItem(
                category="results_json",
                path="results.json",
                required=True,
                reason="缺少父运行结果文件 results.json，无法作为完整基准比对。",
            )
        )
    else:
        checked_files.append("results.json")

    _cross_check_meta_and_results(parent_dir, safe_id, meta, results, tampered_items)
    has_integrity = _verify_integrity_manifest(
        parent_dir,
        meta,
        missing_items,
        tampered_items,
        warnings,
        checked_files,
        require_integrity_manifest=require_integrity_manifest,
    )
    _check_config_and_dep_materials(
        parent_dir,
        record,
        missing_items,
        tampered_items,
        warnings,
        checked_files,
    )
    _check_input_materials(
        parent_dir,
        record,
        require_input=require_input,
        missing_items=missing_items,
        tampered_items=tampered_items,
        checked_files=checked_files,
    )
    _check_figure_materials(parent_dir, record, missing_items, tampered_items, checked_files)

    dedup_missing = _dedup_missing_items(missing_items)
    dedup_tampered = _dedup_tamper_items(tampered_items)
    complete = not any(item.required for item in dedup_missing)
    intact = len(dedup_tampered) == 0
    executable = complete and intact
    integrity_verified = has_integrity and intact

    summary = _build_material_summary(
        safe_id,
        complete=complete,
        intact=intact,
        integrity_manifest_present=has_integrity,
        missing_items=dedup_missing,
        tampered_items=dedup_tampered,
    )
    check = ReplayMaterialCheck(
        parent_run_id=safe_id,
        parent_status=record.status,
        parent_dir=parent_dir,
        complete=complete,
        intact=intact,
        executable=executable,
        integrity_manifest_present=has_integrity,
        integrity_verified=integrity_verified,
        missing_items=dedup_missing,
        tampered_items=dedup_tampered,
        warnings=tuple(warnings),
        checked_files=tuple(dict.fromkeys(checked_files)),
        summary=summary,
    )
    return (record, check)


def _build_material_summary(
    parent_run_id: str,
    *,
    complete: bool,
    intact: bool,
    integrity_manifest_present: bool,
    missing_items: tuple[ReplayMissingItem, ...],
    tampered_items: tuple[ReplayTamperItem, ...],
) -> str:
    """生成父运行材料核验的中文结论摘要。"""
    if not intact:
        paths = ", ".join(item.path for item in tampered_items[:4])
        return (
            f"父运行 {parent_run_id} 检测到 {len(tampered_items)} 项篡改或一致性破坏"
            f"（{paths}），已禁止执行。"
        )
    if not complete:
        req = [item for item in missing_items if item.required]
        paths = ", ".join(item.path for item in req[:4])
        return (
            f"父运行 {parent_run_id} 缺少 {len(req)} 项必需持久材料"
            f"（{paths}），未用当前数据顶替。"
        )
    if not integrity_manifest_present:
        return (
            f"父运行 {parent_run_id} 快照与输入文件齐备，但缺少完整性清单 integrity.json，"
            "旧运行无法校验 metadata.json 与 results.json 的防篡改完整性。"
        )
    return f"父运行 {parent_run_id} 全部持久材料完整且哈希校验通过，可离线重放。"


def inspect_replay_materials(
    workspace: Path | str,
    parent_run_id: str,
    *,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
) -> ReplayMaterialCheck:
    """只读检视授权工程内指定运行的持久副本完整性与防篡改状态（不执行代码、不启动后端）。"""
    policy = load_execution_policy(workspace)
    _record, check = _inspect_parent_run(
        policy,
        parent_run_id,
        require_input=require_input,
        require_integrity_manifest=require_integrity_manifest,
    )
    return check


def _build_parent_evidence(record: SolidifiedRunResult) -> ParentEvidenceSummary:
    """抽取父运行的脱敏只读证据摘要。"""
    return ParentEvidenceSummary(
        run_id=record.run_id,
        status=record.status,
        mode=record.mode,
        experiment_name=record.experiment_name,
        created_at=record.created_at,
        finished_at=record.finished_at,
        code_sha256=record.code.sha256,
        dataset_id=record.input.dataset_id,
        error=record.error,
        stdout_preview=record.stdout[:_PREVIEW_MAX_CHARS],
        stderr_preview=record.stderr[:_PREVIEW_MAX_CHARS],
        events_count=len(record.events),
    )


def _compare_numeric_pair(
    field_path: str,
    parent_val: float,
    replay_val: float,
    tolerance: ReplayToleranceConfig,
    numeric_out: list[NumericComparisonItem],
    diffs_out: list[ValueDifferenceItem],
) -> None:
    """按预登记容差比对单个有限浮点/整数值对并记录精确差值。"""
    ftol = tolerance.resolve_field(field_path)
    pv = float(parent_val)
    rv = float(replay_val)
    if not (math.isfinite(pv) and math.isfinite(rv)):
        diffs_out.append(
            ValueDifferenceItem(
                field_path=field_path,
                kind="non_finite_value",
                parent_value=str(pv),
                replay_value=str(rv),
                reason=f"字段 {field_path} 存在非有限数值。",
            )
        )
        return
    abs_diff = abs(rv - pv)
    scale = max(abs(pv), abs(rv))
    rel_diff = (abs_diff / scale) if scale > 0.0 else 0.0
    threshold = max(ftol.abs_tol, ftol.rel_tol * scale)
    within = abs_diff <= threshold
    numeric_out.append(
        NumericComparisonItem(
            field_path=field_path,
            parent_value=pv,
            replay_value=rv,
            abs_diff=abs_diff,
            rel_diff=rel_diff,
            abs_tol=ftol.abs_tol,
            rel_tol=ftol.rel_tol,
            within_tolerance=within,
        )
    )
    if not within:
        diffs_out.append(
            ValueDifferenceItem(
                field_path=field_path,
                kind="numeric_out_of_tolerance",
                parent_value=pv,
                replay_value=rv,
                reason=(
                    f"字段 {field_path} 绝对差值 {abs_diff:.3e} 超过容差阈值 "
                    f"{threshold:.3e}（abs_tol={ftol.abs_tol:.3e}, rel_tol={ftol.rel_tol:.3e}）。"
                ),
            )
        )


def _enqueue_mapping_children(
    prefix: str,
    p_map: Mapping[str, object],
    r_map: Mapping[str, object],
    stack: list[tuple[str, object, object]],
    diffs_out: list[ValueDifferenceItem],
) -> None:
    """将两个字典的共有键压入比对栈，并将缺失键或多余键记为差异。"""
    p_keys = set(p_map.keys())
    r_keys = set(r_map.keys())
    for key in sorted(p_keys - r_keys):
        diffs_out.append(
            ValueDifferenceItem(
                field_path=f"{prefix}.{key}",
                kind="missing_key",
                parent_value=p_map[key],
                replay_value=None,
                reason=f"重放结果缺少键 {prefix}.{key}。",
            )
        )
    for key in sorted(r_keys - p_keys):
        diffs_out.append(
            ValueDifferenceItem(
                field_path=f"{prefix}.{key}",
                kind="extra_key",
                parent_value=None,
                replay_value=r_map[key],
                reason=f"重放结果多出未在父运行出现的键 {prefix}.{key}。",
            )
        )
    for key in sorted(p_keys & r_keys, reverse=True):
        stack.append((f"{prefix}.{key}", p_map[key], r_map[key]))


def _enqueue_sequence_children(
    prefix: str,
    p_seq: list[object],
    r_seq: list[object],
    stack: list[tuple[str, object, object]],
    diffs_out: list[ValueDifferenceItem],
) -> None:
    """将两个列表的对应元素压入比对栈，长度不等时记录结构差异。"""
    if len(p_seq) != len(r_seq):
        diffs_out.append(
            ValueDifferenceItem(
                field_path=prefix,
                kind="length_mismatch",
                parent_value=len(p_seq),
                replay_value=len(r_seq),
                reason=f"列表 {prefix} 长度不一致（原 {len(p_seq)} vs 重放 {len(r_seq)}）。",
            )
        )
        return
    for idx in range(len(p_seq) - 1, -1, -1):
        stack.append((f"{prefix}[{idx}]", p_seq[idx], r_seq[idx]))


def _compare_structured_values(
    root_path: str,
    parent_obj: object,
    replay_obj: object,
    tolerance: ReplayToleranceConfig,
    numeric_out: list[NumericComparisonItem],
    diffs_out: list[ValueDifferenceItem],
) -> None:
    """使用显式栈逐项比对嵌套字典、列表、数值与标量字段，保持扁平控制流。"""
    stack: list[tuple[str, object, object]] = [(root_path, parent_obj, replay_obj)]
    while stack:
        path, p_val, r_val = stack.pop()
        if _is_numeric_scalar(p_val) and _is_numeric_scalar(r_val):
            _compare_numeric_pair(
                path,
                float(p_val),  # type: ignore[arg-type]
                float(r_val),  # type: ignore[arg-type]
                tolerance,
                numeric_out,
                diffs_out,
            )
            continue
        if isinstance(p_val, Mapping) and isinstance(r_val, Mapping):
            _enqueue_mapping_children(path, p_val, r_val, stack, diffs_out)
            continue
        if isinstance(p_val, list) and isinstance(r_val, list):
            _enqueue_sequence_children(path, p_val, r_val, stack, diffs_out)
            continue
        if type(p_val) is not type(r_val) or p_val != r_val:
            diffs_out.append(
                ValueDifferenceItem(
                    field_path=path,
                    kind="value_mismatch",
                    parent_value=p_val,
                    replay_value=r_val,
                    reason=f"字段 {path} 值或类型不一致（原 {p_val!r} vs 重放 {r_val!r}）。",
                )
            )


def _build_input_diff(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
) -> dict[str, object]:
    """比对父运行与重放运行的数据区间、通道、样本数与输入哈希。"""
    p_in = parent.input
    r_in = replay.input
    mismatches: list[str] = []
    fields = (
        ("present", p_in.present, r_in.present),
        ("dataset_id", p_in.dataset_id, r_in.dataset_id),
        ("session_id", p_in.session_id, r_in.session_id),
        ("firmware", p_in.firmware, r_in.firmware),
        ("clock_source", p_in.clock_source, r_in.clock_source),
        ("time_unit", p_in.time_unit, r_in.time_unit),
        ("channels", list(p_in.channels), list(r_in.channels)),
        (
            "time_range",
            list(p_in.time_range) if p_in.time_range else None,
            list(r_in.time_range) if r_in.time_range else None,
        ),
        ("sample_count", p_in.sample_count, r_in.sample_count),
        ("valid_count", p_in.valid_count, r_in.valid_count),
        ("missing_count", p_in.missing_count, r_in.missing_count),
        ("recording_sha256", p_in.recording_sha256, r_in.recording_sha256),
        ("parquet_sha256", p_in.parquet_sha256, r_in.parquet_sha256),
    )
    for name, pv, rv in fields:
        if pv != rv:
            mismatches.append(name)
    return {
        "matched": len(mismatches) == 0,
        "mismatched_fields": mismatches,
        "parent_time_range": list(p_in.time_range) if p_in.time_range else None,
        "replay_time_range": list(r_in.time_range) if r_in.time_range else None,
        "parent_channels": list(p_in.channels),
        "replay_channels": list(r_in.channels),
        "parent_sample_count": p_in.sample_count,
        "replay_sample_count": r_in.sample_count,
        "recording_sha256_matched": p_in.recording_sha256 == r_in.recording_sha256,
        "parquet_sha256_matched": p_in.parquet_sha256 == r_in.parquet_sha256,
    }


def _build_config_diff(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
) -> dict[str, object]:
    """比对父运行与重放运行的代码快照、用户配置及工程 TOML 哈希。"""
    p_cfg = parent.config
    r_cfg = replay.config
    diffs: list[str] = []
    if parent.code.sha256 != replay.code.sha256:
        diffs.append("code_sha256")
    if p_cfg.config_sha256 != r_cfg.config_sha256:
        diffs.append("config_json")
    if p_cfg.lab_toml_sha256 != r_cfg.lab_toml_sha256:
        diffs.append("lab_toml")
    if p_cfg.channels_toml_sha256 != r_cfg.channels_toml_sha256:
        diffs.append("channels_toml")
    if p_cfg.experiment_toml_sha256 != r_cfg.experiment_toml_sha256:
        diffs.append("experiment_toml")
    return {
        "matched": len(diffs) == 0,
        "differences": diffs,
        "code_sha256_matched": parent.code.sha256 == replay.code.sha256,
        "user_config_matched": p_cfg.user_config == r_cfg.user_config,
        "lab_toml_matched": p_cfg.lab_toml_sha256 == r_cfg.lab_toml_sha256,
        "channels_toml_matched": p_cfg.channels_toml_sha256 == r_cfg.channels_toml_sha256,
        "experiment_toml_matched": p_cfg.experiment_toml_sha256 == r_cfg.experiment_toml_sha256,
    }


def _build_version_diff(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
) -> dict[str, object]:
    """比对父运行与重放运行的 Python、平台、核心依赖及锁文件版本差异（供跨平台追溯）。"""
    p_dep = parent.dependencies
    r_dep = replay.dependencies
    all_pkgs = sorted(set(p_dep.core_packages.keys()) | set(r_dep.core_packages.keys()))
    pkg_diffs = {
        pkg: {"parent": p_dep.core_packages.get(pkg), "replay": r_dep.core_packages.get(pkg)}
        for pkg in all_pkgs
        if p_dep.core_packages.get(pkg) != r_dep.core_packages.get(pkg)
    }
    return {
        "python_version": {"parent": p_dep.python_version, "replay": r_dep.python_version},
        "python_matched": p_dep.python_version == r_dep.python_version,
        "platform": {"parent": p_dep.platform, "replay": r_dep.platform},
        "platform_matched": p_dep.platform == r_dep.platform,
        "emberprobe_lab_version": {
            "parent": p_dep.emberprobe_lab_version,
            "replay": r_dep.emberprobe_lab_version,
        },
        "emberprobe_lab_matched": p_dep.emberprobe_lab_version == r_dep.emberprobe_lab_version,
        "core_packages_diff": pkg_diffs,
        "lockfile_sha256_matched": p_dep.lockfile_sha256 == r_dep.lockfile_sha256,
        "workspace_changed": str(parent.workspace) != str(replay.workspace),
    }


def _normalize_run_text(text: str, run: SolidifiedRunResult) -> str:
    """将文本中的工作区路径、运行目录与 run_id 统一替换为占位符，支持跨目录/跨平台比对。"""
    normalized = text
    for raw_val, token in (
        (str(run.workspace), "<WORKSPACE>"),
        (run.run_id, "<RUN_ID>"),
    ):
        if not raw_val:
            continue
        normalized = normalized.replace(raw_val, token)
        normalized = normalized.replace(raw_val.replace("\\", "\\\\"), token)
        normalized = normalized.replace(raw_val.replace("\\", "/"), token)
    if normalized.startswith(("PosixPath(", "WindowsPath(")) and "<RUN_ID>" in normalized:
        normalized = normalized.replace("PosixPath(", "Path(").replace("WindowsPath(", "Path(")
        normalized = normalized.replace("\\\\", "/").replace("\\", "/")
    return normalized


def _extract_stdout_numbers(text: str) -> tuple[str, list[tuple[str, float]]]:
    """抽取标准输出中的数值标记（含 inf/nan）并生成将数值替换为 <NUM> 的骨架文本。"""
    tokens: list[tuple[str, float]] = []

    def _replace(match: re.Match[str]) -> str:
        raw_label = match.group(1)
        raw_num = match.group(2)
        val = float(raw_num)
        idx = len(tokens)
        field_name = f"stdout.{raw_label}" if raw_label else f"stdout[{idx}]"
        tokens.append((field_name, val))
        if raw_label:
            return match.group(0)[: match.start(2) - match.start(0)] + "<NUM>"
        return "<NUM>"

    skeleton = _STDOUT_NUM_RE.sub(_replace, text)
    return (skeleton, tokens)


def _check_stdout_non_finite(
    p_tokens: list[tuple[str, float]],
    r_tokens: list[tuple[str, float]],
    diffs_out: list[ValueDifferenceItem],
) -> bool:
    """检查标准输出抽取到的数值标记是否包含非有限值（NaN/Inf）。"""
    found = False
    for name, val in p_tokens:
        if not math.isfinite(val):
            found = True
            diffs_out.append(
                ValueDifferenceItem(
                    field_path=name,
                    kind="non_finite_value",
                    parent_value=str(val),
                    replay_value=None,
                    reason=f"父运行标准输出包含非有限数值（{name}={val}），禁止静默判为一致。",
                )
            )
    for name, val in r_tokens:
        if not math.isfinite(val):
            found = True
            diffs_out.append(
                ValueDifferenceItem(
                    field_path=name,
                    kind="non_finite_value",
                    parent_value=None,
                    replay_value=str(val),
                    reason=f"重放标准输出包含非有限数值（{name}={val}），禁止静默判为一致。",
                )
            )
    return found


def _compare_stdout_with_policy(
    norm_p_out: str,
    norm_r_out: str,
    parent_stdout: str,
    replay_stdout: str,
    tolerance: ReplayToleranceConfig,
    numeric_out: list[NumericComparisonItem],
    diffs_out: list[ValueDifferenceItem],
) -> tuple[bool, bool]:
    """按默认数值容差解析或严格文本策略比对标准输出，返回 (stdout_matched, non_finite)。"""
    p_skel, p_tokens = _extract_stdout_numbers(norm_p_out)
    r_skel, r_tokens = _extract_stdout_numbers(norm_r_out)
    non_finite = _check_stdout_non_finite(p_tokens, r_tokens, diffs_out)
    if non_finite:
        return (False, True)
    if norm_p_out == norm_r_out:
        return (True, False)
    if tolerance.strict_stdout:
        diffs_out.append(
            ValueDifferenceItem(
                field_path="stdout",
                kind="stdout_mismatch",
                parent_value=parent_stdout[:_PREVIEW_MAX_CHARS],
                replay_value=replay_stdout[:_PREVIEW_MAX_CHARS],
                reason="严格 stdout 比对模式下标准输出与父运行不一致。",
            )
        )
        return (False, False)

    if p_skel == r_skel and len(p_tokens) == len(r_tokens) > 0:
        before = len(diffs_out)
        for (p_name, p_val), (_r_name, r_val) in zip(p_tokens, r_tokens, strict=True):
            _compare_numeric_pair(p_name, p_val, r_val, tolerance, numeric_out, diffs_out)
        return (len(diffs_out) == before, False)

    diffs_out.append(
        ValueDifferenceItem(
            field_path="stdout",
            kind="stdout_mismatch",
            parent_value=parent_stdout[:_PREVIEW_MAX_CHARS],
            replay_value=replay_stdout[:_PREVIEW_MAX_CHARS],
            reason="标准输出内容与父运行不一致（已归一化工作区与 run_id），不得静默判为一致。",
        )
    )
    return (False, False)


def _compare_result_text_value(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
    tolerance: ReplayToleranceConfig,
    numeric_out: list[NumericComparisonItem],
    diffs_out: list[ValueDifferenceItem],
) -> tuple[bool, bool]:
    """比对表达式结果文本，拦截 NaN/Inf 并支持数值容差与路径归一化文本比对。"""
    p_is_num, p_num = _parse_float_scalar_text(parent.result_text)
    r_is_num, r_num = _parse_float_scalar_text(replay.result_text)
    p_non_fin = p_is_num and p_num is not None and not math.isfinite(p_num)
    r_non_fin = r_is_num and r_num is not None and not math.isfinite(r_num)
    if p_non_fin or r_non_fin:
        diffs_out.append(
            ValueDifferenceItem(
                field_path="result_text",
                kind="non_finite_value",
                parent_value=parent.result_text,
                replay_value=replay.result_text,
                reason="表达式结果包含非有限数值（NaN/Inf），禁止静默判为容差内一致。",
            )
        )
        return (False, True)
    if p_is_num and r_is_num and p_num is not None and r_num is not None:
        before_diffs = len(diffs_out)
        _compare_numeric_pair("result_text", p_num, r_num, tolerance, numeric_out, diffs_out)
        return (len(diffs_out) == before_diffs, False)

    norm_p_res = (
        _normalize_run_text(parent.result_text, parent)
        if parent.result_text is not None
        else None
    )
    norm_r_res = (
        _normalize_run_text(replay.result_text, replay)
        if replay.result_text is not None
        else None
    )
    if norm_p_res == norm_r_res:
        return (True, False)
    diffs_out.append(
        ValueDifferenceItem(
            field_path="result_text",
            kind="text_mismatch",
            parent_value=parent.result_text,
            replay_value=replay.result_text,
            reason="表达式结果文本与父运行不一致。",
        )
    )
    return (False, False)


def _compare_result_text_and_streams(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
    tolerance: ReplayToleranceConfig,
    numeric_out: list[NumericComparisonItem],
    diffs_out: list[ValueDifferenceItem],
) -> dict[str, object]:
    """比对表达式结果文本及 stdout/stderr（检测非有限值并默认按容差校验 stdout 数值）。"""
    result_text_matched, res_non_finite = _compare_result_text_value(
        parent,
        replay,
        tolerance,
        numeric_out,
        diffs_out,
    )
    norm_p_out = _normalize_run_text(parent.stdout, parent)
    norm_r_out = _normalize_run_text(replay.stdout, replay)
    stdout_matched, out_non_finite = _compare_stdout_with_policy(
        norm_p_out,
        norm_r_out,
        parent.stdout,
        replay.stdout,
        tolerance,
        numeric_out,
        diffs_out,
    )
    stderr_matched = _normalize_run_text(parent.stderr, parent) == _normalize_run_text(
        replay.stderr,
        replay,
    )
    return {
        "result_text_matched": result_text_matched,
        "stdout_matched": stdout_matched,
        "stderr_matched": stderr_matched,
        "raw_stdout_identical": parent.stdout == replay.stdout,
        "non_finite_detected": res_non_finite or out_non_finite,
    }


def _compare_figures(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
    tolerance: ReplayToleranceConfig,
    diffs_out: list[ValueDifferenceItem],
) -> dict[str, object]:
    """比对父运行与重放运行的静态图表清单、标题与跨平台哈希差异。"""
    p_map = {fig.path: fig for fig in parent.figures}
    r_map = {fig.path: fig for fig in replay.figures}
    missing_figs = sorted(set(p_map.keys()) - set(r_map.keys()))
    extra_figs = sorted(set(r_map.keys()) - set(p_map.keys()))
    title_mismatches: list[str] = []
    hash_diffs: list[str] = []

    for path in missing_figs:
        diffs_out.append(
            ValueDifferenceItem(
                field_path=f"figures.{path}",
                kind="missing_figure",
                parent_value=path,
                replay_value=None,
                reason=f"重放运行缺少原运行产出的图表：{path}。",
            )
        )
    for path in sorted(set(p_map.keys()) & set(r_map.keys())):
        if p_map[path].title != r_map[path].title:
            title_mismatches.append(path)
            diffs_out.append(
                ValueDifferenceItem(
                    field_path=f"figures.{path}.title",
                    kind="figure_title_mismatch",
                    parent_value=p_map[path].title,
                    replay_value=r_map[path].title,
                    reason=f"图表 {path} 标题与父运行不一致。",
                )
            )
        if p_map[path].sha256 != r_map[path].sha256:
            hash_diffs.append(path)
        if tolerance.strict_figures and p_map[path].sha256 != r_map[path].sha256:
            diffs_out.append(
                ValueDifferenceItem(
                    field_path=f"figures.{path}.sha256",
                    kind="figure_hash_mismatch",
                    parent_value=p_map[path].sha256,
                    replay_value=r_map[path].sha256,
                    reason=f"严格图表比对模式下图表 {path} 字节哈希不一致。",
                )
            )

    return {
        "parent_figures": sorted(p_map.keys()),
        "replay_figures": sorted(r_map.keys()),
        "missing_figures": missing_figs,
        "extra_figures": extra_figs,
        "title_mismatches": title_mismatches,
        "hash_differences": hash_diffs,
    }


def compare_run_records(
    parent: SolidifiedRunResult,
    replay: SolidifiedRunResult,
    *,
    tolerance: ReplayToleranceConfig | None = None,
) -> ReplayDiffReport:
    """按预登记容差比对两次固化运行的状态、输入区间、配置、版本、结果与图表差异。"""
    tol = tolerance or ReplayToleranceConfig()
    numeric_items: list[NumericComparisonItem] = []
    value_diffs: list[ValueDifferenceItem] = []

    status_matched = parent.status == replay.status
    if not status_matched:
        value_diffs.append(
            ValueDifferenceItem(
                field_path="status",
                kind="status_mismatch",
                parent_value=parent.status,
                replay_value=replay.status,
                reason=f"运行状态不一致（原 {parent.status} vs 重放 {replay.status}）。",
            )
        )

    input_diff = _build_input_diff(parent, replay)
    config_diff = _build_config_diff(parent, replay)
    version_diff = _build_version_diff(parent, replay)

    if parent.custom_result is not None or replay.custom_result is not None:
        _compare_structured_values(
            "custom_result",
            parent.custom_result,
            replay.custom_result,
            tol,
            numeric_items,
            value_diffs,
        )

    text_diff = _compare_result_text_and_streams(
        parent,
        replay,
        tol,
        numeric_items,
        value_diffs,
    )
    figure_diff = _compare_figures(parent, replay, tol, value_diffs)

    all_num_ok = all(item.within_tolerance for item in numeric_items)
    within = (
        status_matched
        and bool(input_diff["matched"])
        and bool(config_diff["matched"])
        and all_num_ok
        and len(value_diffs) == 0
    )
    summary = (
        f"重放运行 {replay.run_id} 与父运行 {parent.run_id} 在预登记容差内一致"
        f"（共核对 {len(numeric_items)} 项数值）。"
        if within
        else (
            f"重放运行 {replay.run_id} 与父运行 {parent.run_id} 存在 "
            f"{len(value_diffs)} 项差异或超容差项。"
        )
    )
    return ReplayDiffReport(
        parent_run_id=parent.run_id,
        replay_run_id=replay.run_id,
        tolerance=tol,
        within_tolerance=within,
        status_matched=status_matched,
        parent_status=parent.status,
        replay_status=replay.status,
        input_diff=input_diff,
        config_diff=config_diff,
        version_diff=version_diff,
        numeric_comparisons=tuple(numeric_items),
        value_differences=tuple(value_diffs),
        text_diff=text_diff,
        figure_diff=figure_diff,
        summary=summary,
    )


def _copy_parent_snapshots_to_new_run(
    parent: SolidifiedRunResult,
    new_run_dir: Path,
    workspace: Path,
) -> tuple[CodeSnapshotInfo, ConfigSnapshotInfo, DependencySnapshotInfo, InputSnapshotInfo, str]:
    """仅从父运行目录的持久副本复制代码、配置与输入到新运行目录，绝不读取原路径。"""
    snap_dir = new_run_dir / "snapshot"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (new_run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (new_run_dir / "figures").mkdir(parents=True, exist_ok=True)

    src_code = _resolve_safe_run_subpath(
        parent.run_dir,
        parent.code.snapshot_file,
        "code.snapshot_file",
        require_exists=True,
    )
    code_bytes = src_code.read_bytes()
    _atomic_write_bytes(snap_dir / "code.py", code_bytes)
    code_text = code_bytes.decode("utf-8")
    code_info = CodeSnapshotInfo(
        mode=parent.code.mode,
        source_path=parent.code.source_path,
        snapshot_file="snapshot/code.py",
        sha256=parent.code.sha256,
        size_bytes=len(code_bytes),
    )

    config_info = _copy_parent_config_files(parent, snap_dir)
    dep_info = _snapshot_dependencies(workspace, snap_dir)
    input_info = _copy_parent_input_files(parent, new_run_dir)
    return (code_info, config_info, dep_info, input_info, code_text)


def _copy_parent_config_files(parent: SolidifiedRunResult, snap_dir: Path) -> ConfigSnapshotInfo:
    """从父运行快照复制 config.json、lab.toml、channels.toml 与可选 experiment.toml。"""
    src_cfg = _resolve_safe_run_subpath(
        parent.run_dir,
        parent.config.config_file,
        "config.config_file",
        require_exists=True,
    )
    shutil.copyfile(src_cfg, snap_dir / "config.json")

    src_lab = _resolve_safe_run_subpath(
        parent.run_dir,
        parent.config.lab_toml_snapshot,
        "config.lab_toml_snapshot",
        require_exists=True,
    )
    shutil.copyfile(src_lab, snap_dir / "lab.toml")

    src_ch = _resolve_safe_run_subpath(
        parent.run_dir,
        parent.config.channels_toml_snapshot,
        "config.channels_toml_snapshot",
        require_exists=True,
    )
    shutil.copyfile(src_ch, snap_dir / "channels.toml")

    exp_snap: str | None = None
    exp_sha: str | None = None
    if parent.config.experiment_toml_snapshot is not None:
        src_exp = _resolve_safe_run_subpath(
            parent.run_dir,
            parent.config.experiment_toml_snapshot,
            "config.experiment_toml_snapshot",
            require_exists=True,
        )
        shutil.copyfile(src_exp, snap_dir / "experiment.toml")
        exp_snap = "snapshot/experiment.toml"
        exp_sha = _sha256_file(snap_dir / "experiment.toml")

    return ConfigSnapshotInfo(
        user_config=dict(parent.config.user_config),
        config_file="snapshot/config.json",
        config_sha256=_sha256_file(snap_dir / "config.json"),
        lab_toml_snapshot="snapshot/lab.toml",
        lab_toml_sha256=_sha256_file(snap_dir / "lab.toml"),
        channels_toml_snapshot="snapshot/channels.toml",
        channels_toml_sha256=_sha256_file(snap_dir / "channels.toml"),
        experiment_toml_snapshot=exp_snap,
        experiment_toml_sha256=exp_sha,
    )


def _copy_parent_input_files(parent: SolidifiedRunResult, new_run_dir: Path) -> InputSnapshotInfo:
    """从父运行持久副本复制 recording.json、data.parquet 与 input_manifest.json。"""
    p_in = parent.input
    if not p_in.present:
        return InputSnapshotInfo(present=False, selection=dict(p_in.selection))

    in_dir = new_run_dir / "input"
    in_dir.mkdir(parents=True, exist_ok=True)
    src_rec = _resolve_safe_run_subpath(
        parent.run_dir,
        p_in.recording_file or "input/recording.json",
        "input.recording_file",
        require_exists=True,
    )
    src_pq = _resolve_safe_run_subpath(
        parent.run_dir,
        p_in.parquet_file or "input/data.parquet",
        "input.parquet_file",
        require_exists=True,
    )
    src_man = _resolve_safe_run_subpath(
        parent.run_dir,
        p_in.manifest_file or "input/input_manifest.json",
        "input.manifest_file",
        require_exists=True,
    )
    shutil.copyfile(src_rec, in_dir / "recording.json")
    shutil.copyfile(src_pq, in_dir / "data.parquet")
    shutil.copyfile(src_man, in_dir / "input_manifest.json")

    return InputSnapshotInfo(
        present=True,
        manifest_file="input/input_manifest.json",
        recording_file="input/recording.json",
        parquet_file="input/data.parquet",
        recording_sha256=_sha256_file(in_dir / "recording.json"),
        parquet_sha256=_sha256_file(in_dir / "data.parquet"),
        dataset_id=p_in.dataset_id,
        source_ref=f"replay://{parent.run_id}/input/recording.json",
        session_id=p_in.session_id,
        firmware=p_in.firmware,
        clock_source=p_in.clock_source,
        time_unit=p_in.time_unit,
        channels=p_in.channels,
        time_range=p_in.time_range,
        sample_count=p_in.sample_count,
        valid_count=p_in.valid_count,
        missing_count=p_in.missing_count,
        boundaries=p_in.boundaries,
        selection=dict(p_in.selection),
    )


def prepare_replay_run(
    policy: ExecutionPolicy,
    parent: SolidifiedRunResult,
    *,
    backend_id: str,
    kernel_id: str,
    kernel_generation: int,
    experiment_name: str | None = None,
) -> PreparedRun:
    """基于父运行持久副本创建独立的新重放运行目录，绝不修改父运行或访问原路径。"""
    run_id, run_dir = _allocate_run_dir(policy.paths.runs_dir)
    created_at = _utc_now_iso()
    exp_name = (
        experiment_name.strip()
        if isinstance(experiment_name, str) and experiment_name.strip()
        else parent.experiment_name
    )
    try:
        code_info, config_info, dep_info, input_info, code_text = _copy_parent_snapshots_to_new_run(
            parent,
            run_dir,
            policy.workspace,
        )
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise

    started_at = _utc_now_iso()
    events = (
        RunEvent(
            timestamp=created_at,
            kind="replay_created",
            message=f"已基于父运行 {parent.run_id} 分配离线重放标识 {run_id}。",
        ),
        RunEvent(
            timestamp=started_at,
            kind="replay_execution_started",
            message=(
                f"开始在离线隔离命名空间中重放固化快照"
                f"（Kernel {kernel_id} 代次 {kernel_generation}）。"
            ),
        ),
    )
    replay_meta: dict[str, object] = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "parent_run_id": parent.run_id,
        "code_origin": "parent_snapshot",
        "input_origin": "parent_persistent_copy" if input_info.present else "none",
        "offline_only": True,
        "report_file": REPLAY_REPORT_FILENAME,
    }
    return PreparedRun(
        run_id=run_id,
        run_dir=run_dir,
        workspace=policy.workspace,
        project_name=policy.project_name,
        experiment_name=exp_name,
        mode=parent.mode,
        code_text=code_text,
        script_abs_path=run_dir / "snapshot" / "code.py",
        backend_id=backend_id,
        kernel_id=kernel_id,
        kernel_generation=kernel_generation,
        created_at=created_at,
        started_at=started_at,
        code_info=code_info,
        config_info=config_info,
        dep_info=dep_info,
        input_info=input_info,
        events=events,
        parent_run_id=parent.run_id,
        replay_metadata=replay_meta,
    )


def _classify_executed_verdict(
    parent: SolidifiedRunResult,
    replay_run: SolidifiedRunResult,
    diff: ReplayDiffReport,
    blocked_attempts: tuple[dict[str, str], ...],
) -> tuple[ReplayVerdict, bool, str]:
    """根据父子状态、容差比对结果与离线硬件守卫记录判定最终重放结论。"""
    if blocked_attempts:
        ops = ", ".join(item.get("operation", "unknown") for item in blocked_attempts[:3])
        return (
            "execution_diverged",
            False,
            f"离线重放期间拦截到 {len(blocked_attempts)} 次硬件/Bridge/网络访问尝试"
            f"（{ops}），已阻断。",
        )
    if parent.status == "completed" and replay_run.status == "completed":
        if diff.within_tolerance:
            return ("matched", True, diff.summary)
        return ("tolerance_exceeded", False, diff.summary)
    if parent.status == "failed" and replay_run.status == "failed":
        p_ename = parent.error.ename if parent.error else None
        r_ename = replay_run.error.ename if replay_run.error else None
        if p_ename == r_ename:
            return (
                "failure_reproduced",
                True,
                f"离线重放复现了父运行 {parent.run_id} 的失败异常（{r_ename}），"
                "失败证据已独立保留。",
            )
        return (
            "execution_diverged",
            False,
            f"重放虽同样失败，但异常类型与父运行不一致（原 {p_ename} vs 重放 {r_ename}）。",
        )
    return (
        "execution_diverged",
        False,
        f"离线重放终态与父运行不一致（原 {parent.status} vs 重放 {replay_run.status}），"
        "证据已保留。",
    )


def finalize_executed_replay(
    prepared: PreparedRun,
    parent: SolidifiedRunResult,
    materials: ReplayMaterialCheck,
    exec_dict: Mapping[str, object],
    *,
    tolerance: ReplayToleranceConfig,
    blocked_attempts: tuple[dict[str, str], ...] = (),
) -> ReplayRunResult:
    """落盘已执行的离线重放运行、差异报告、离线守卫证明并更新完整性清单。"""
    provisional_meta = dict(prepared.replay_metadata or {})
    solidified = finalize_solidified_run(prepared, exec_dict, replay_metadata=provisional_meta)
    diff = compare_run_records(parent, solidified, tolerance=tolerance)
    verdict, within_tol, summary = _classify_executed_verdict(
        parent,
        solidified,
        diff,
        blocked_attempts,
    )
    guard_report = OfflineGuardReport(
        hardware_access_allowed=False,
        bridge_calls_allowed=False,
        capture_actions_allowed=False,
        hardware_access_detected=len(blocked_attempts) > 0,
        blocked_attempts=blocked_attempts,
    )
    parent_evidence = _build_parent_evidence(parent)
    final_replay_meta: dict[str, object] = {
        **provisional_meta,
        "verdict": verdict,
        "within_tolerance": within_tol,
        "code_executed": True,
        "hardware_access_detected": guard_report.hardware_access_detected,
        "blocked_hardware_attempts": len(blocked_attempts),
    }

    report_payload: dict[str, object] = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "verdict": verdict,
        "parent_run_id": parent.run_id,
        "replay_run_id": solidified.run_id,
        "parent_status": parent.status,
        "replay_status": solidified.status,
        "code_executed": True,
        "within_tolerance": within_tol,
        "materials": materials.to_dict(),
        "parent_evidence": parent_evidence.to_dict(),
        "diff": diff.to_dict(),
        "offline_guard": guard_report.to_dict(),
        "summary": summary,
    }
    _atomic_write_json(solidified.run_dir / REPLAY_REPORT_FILENAME, report_payload)

    meta_path = solidified.run_dir / "metadata.json"
    meta_doc = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_doc["replay"] = final_replay_meta
    _atomic_write_json(meta_path, meta_doc)
    write_run_integrity_manifest(solidified.run_dir)
    reloaded = _load_run_from_dir(solidified.run_dir)

    return ReplayRunResult(
        schema_version=REPLAY_SCHEMA_VERSION,
        verdict=verdict,
        parent_run_id=parent.run_id,
        replay_run_id=reloaded.run_id,
        replay_run_dir=reloaded.run_dir,
        parent_status=parent.status,
        replay_status=reloaded.status,
        code_executed=False if verdict in ("missing_materials", "tampered") else True,
        within_tolerance=within_tol,
        materials=materials,
        parent_evidence=parent_evidence,
        diff=diff,
        offline_guard=guard_report,
        replay_run=reloaded,
        summary=summary,
    )


def _record_local_replay_audit(
    policy: ExecutionPolicy,
    *,
    event_type: str,
    outcome: Literal["allowed", "rejected", "error", "lifecycle"],
    code: str,
    target: str,
    summary: str,
    details: Mapping[str, object] | None = None,
) -> None:
    """在离线无后端路径下向工程脱敏 audit.jsonl 追加重放审计事件。"""
    logger = SanitizedAuditLogger(
        runtime_dir=policy.runtime_dir,
        workspace=policy.workspace,
        backend_id="offline-replay",
        project_name=policy.project_name,
    )
    logger.record(
        event_type,
        outcome=outcome,
        code=code,
        target=target,
        summary=summary,
        details=details,
    )


def _write_placeholder_snapshots(
    policy: ExecutionPolicy,
    run_dir: Path,
    parent: SolidifiedRunResult,
    *,
    copy_intact: bool,
) -> tuple[CodeSnapshotInfo, ConfigSnapshotInfo, DependencySnapshotInfo, InputSnapshotInfo]:
    """为不执行代码的重放证据目录写入安全快照占位或保留的父副本（绝不覆盖父目录）。"""
    if copy_intact:
        code_info, cfg_info, dep_info, inp_info, _text = _copy_parent_snapshots_to_new_run(
            parent,
            run_dir,
            policy.workspace,
        )
        _copy_parent_partial_outputs(parent, run_dir)
        return (code_info, cfg_info, dep_info, inp_info)

    snap_dir = run_dir / "snapshot"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "figures").mkdir(parents=True, exist_ok=True)

    placeholder_code = (
        f"# 离线重放阻断占位：父运行 {parent.run_id} 存在材料缺失或篡改，未执行任何代码。\n"
    ).encode()
    _atomic_write_bytes(snap_dir / "code.py", placeholder_code)
    code_info = CodeSnapshotInfo(
        mode=parent.code.mode,
        source_path=parent.code.source_path,
        snapshot_file="snapshot/code.py",
        sha256=_sha256_file(snap_dir / "code.py"),
        size_bytes=len(placeholder_code),
    )
    cfg_sha = _atomic_write_json(snap_dir / "config.json", parent.config.user_config)
    shutil.copyfile(policy.project_dir / "lab.toml", snap_dir / "lab.toml")
    shutil.copyfile(policy.project_dir / "channels.toml", snap_dir / "channels.toml")
    cfg_info = ConfigSnapshotInfo(
        user_config=dict(parent.config.user_config),
        config_file="snapshot/config.json",
        config_sha256=cfg_sha,
        lab_toml_snapshot="snapshot/lab.toml",
        lab_toml_sha256=_sha256_file(snap_dir / "lab.toml"),
        channels_toml_snapshot="snapshot/channels.toml",
        channels_toml_sha256=_sha256_file(snap_dir / "channels.toml"),
    )
    dep_info = _snapshot_dependencies(policy.workspace, snap_dir)
    inp_info = InputSnapshotInfo(present=False, selection=dict(parent.input.selection))
    return (code_info, cfg_info, dep_info, inp_info)


def _copy_parent_partial_outputs(parent: SolidifiedRunResult, run_dir: Path) -> None:
    """保留未完成父运行已落盘的自定义结果与图表副本到新重放目录。"""
    from emberlab._run_runtime import CUSTOM_RESULT_FILENAME, FIGURE_META_FILENAME

    if parent.custom_result is not None:
        _atomic_write_json(run_dir / CUSTOM_RESULT_FILENAME, parent.custom_result)
    if not parent.figures:
        return
    meta_map: dict[str, dict[str, object]] = {}
    for fig in parent.figures:
        src = _resolve_safe_run_subpath(parent.run_dir, fig.path, "figure", require_exists=False)
        if not src.is_file():
            continue
        dst = run_dir / "figures" / src.name
        shutil.copyfile(src, dst)
        meta_map[src.name] = {"title": fig.title}
    if meta_map:
        _atomic_write_json(run_dir / FIGURE_META_FILENAME, meta_map)


def solidify_non_executing_replay(
    policy: ExecutionPolicy,
    parent: SolidifiedRunResult,
    materials: ReplayMaterialCheck,
    *,
    verdict: Literal["missing_materials", "tampered", "incomplete_parent_preserved"],
    tolerance: ReplayToleranceConfig,
    experiment_name: str | None = None,
) -> ReplayRunResult:
    """在阻断（缺失/篡改）或保留未完成父运行证据时，不执行代码并落盘独立重放记录。"""
    run_id, run_dir = _allocate_run_dir(policy.paths.runs_dir)
    created_at = _utc_now_iso()
    copy_intact = verdict == "incomplete_parent_preserved"
    exp_name = (
        experiment_name.strip()
        if isinstance(experiment_name, str) and experiment_name.strip()
        else parent.experiment_name
    )
    try:
        code_info, cfg_info, dep_info, inp_info = _write_placeholder_snapshots(
            policy,
            run_dir,
            parent,
            copy_intact=copy_intact,
        )
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise

    parent_evidence = _build_parent_evidence(parent)
    guard_report = OfflineGuardReport()
    exec_status, err_obj, summary = _build_non_exec_outcome(parent, materials, verdict)
    replay_meta: dict[str, object] = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "parent_run_id": parent.run_id,
        "verdict": verdict,
        "code_executed": False,
        "offline_only": True,
        "report_file": REPLAY_REPORT_FILENAME,
        "missing_count": len(materials.missing_items),
        "tampered_count": len(materials.tampered_items),
    }
    prepared = PreparedRun(
        run_id=run_id,
        run_dir=run_dir,
        workspace=policy.workspace,
        project_name=policy.project_name,
        experiment_name=exp_name,
        mode=parent.mode,
        code_text="",
        script_abs_path=None,
        backend_id="offline-replay",
        kernel_id="none",
        kernel_generation=0,
        created_at=created_at,
        started_at=created_at,
        code_info=code_info,
        config_info=cfg_info,
        dep_info=dep_info,
        input_info=inp_info,
        events=(
            RunEvent(
                timestamp=created_at,
                kind=f"replay_{verdict}",
                message=summary,
            ),
        ),
        parent_run_id=parent.run_id,
        replay_metadata=replay_meta,
    )
    exec_dict: dict[str, object] = {
        "execution_id": None,
        "status": exec_status,
        "execution_count": None,
        "stdout": parent.stdout if copy_intact else "",
        "stderr": parent.stderr if copy_intact else "",
        "result_text": parent.result_text if copy_intact else None,
        "error": err_obj,
        "kernel_id": "none",
        "kernel_generation": 0,
        "duration_ms": 0.0,
        "truncated": False,
        "summary": summary,
    }
    solidified = finalize_solidified_run(prepared, exec_dict, replay_metadata=replay_meta)
    diff = (
        compare_run_records(parent, solidified, tolerance=tolerance)
        if copy_intact
        else None
    )
    report_payload: dict[str, object] = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "verdict": verdict,
        "parent_run_id": parent.run_id,
        "replay_run_id": solidified.run_id,
        "parent_status": parent.status,
        "replay_status": solidified.status,
        "code_executed": False,
        "within_tolerance": diff.within_tolerance if diff is not None else False,
        "materials": materials.to_dict(),
        "parent_evidence": parent_evidence.to_dict(),
        "diff": diff.to_dict() if diff is not None else None,
        "offline_guard": guard_report.to_dict(),
        "summary": summary,
    }
    _atomic_write_json(solidified.run_dir / REPLAY_REPORT_FILENAME, report_payload)
    write_run_integrity_manifest(solidified.run_dir)
    reloaded = _load_run_from_dir(solidified.run_dir)

    _record_local_replay_audit(
        policy,
        event_type=f"replay_{verdict}",
        outcome="rejected" if verdict in ("missing_materials", "tampered") else "lifecycle",
        code=verdict.upper(),
        target=parent.run_id,
        summary=summary,
        details={
            "parent_run_id": parent.run_id,
            "replay_run_id": reloaded.run_id,
            "missing_count": len(materials.missing_items),
            "tampered_count": len(materials.tampered_items),
        },
    )
    return ReplayRunResult(
        schema_version=REPLAY_SCHEMA_VERSION,
        verdict=verdict,
        parent_run_id=parent.run_id,
        replay_run_id=reloaded.run_id,
        replay_run_dir=reloaded.run_dir,
        parent_status=parent.status,
        replay_status=reloaded.status,
        code_executed=False,
        within_tolerance=diff.within_tolerance if diff is not None else False,
        materials=materials,
        parent_evidence=parent_evidence,
        diff=diff,
        offline_guard=guard_report,
        replay_run=reloaded,
        summary=summary,
    )


def _build_non_exec_outcome(
    parent: SolidifiedRunResult,
    materials: ReplayMaterialCheck,
    verdict: Literal["missing_materials", "tampered", "incomplete_parent_preserved"],
) -> tuple[str, dict[str, object] | None, str]:
    """为非执行类重放（缺失、篡改或未完成父运行证据保留）映射终态与异常载荷。"""
    if verdict == "tampered":
        paths = ", ".join(item.path for item in materials.tampered_items)
        summary = f"父运行 {parent.run_id} 完整性校验失败（{paths}），已拒绝执行篡改代码或数据。"
        err = {
            "ename": "ReplayTamperDetectedError",
            "evalue": summary,
            "traceback": [],
        }
        return ("error", err, summary)
    if verdict == "missing_materials":
        req = [item.path for item in materials.missing_items if item.required]
        summary = (
            f"父运行 {parent.run_id} 缺少必需持久材料（{', '.join(req)}），"
            "已阻断重放且不以当前数据顶替。"
        )
        err = {
            "ename": "ReplayMaterialsMissingError",
            "evalue": summary,
            "traceback": [],
        }
        return ("error", err, summary)

    exec_status = parent.status if parent.status in ("interrupted", "timeout") else "error"
    err = parent.error.to_dict() if parent.error is not None else None
    summary = (
        f"父运行 {parent.run_id} 为未完成终态（{parent.status}），"
        "已在新重放运行中完整保留取消/超时证据，不将部分结果标为完成。"
    )
    return (exec_status, err, summary)


def _deserialize_replay_result(data: Mapping[str, Any]) -> ReplayRunResult:
    """将后端 POST /v1/runs/replay 返回的 JSON 字典反序列化为 ReplayRunResult。"""
    mat = data["materials"]
    materials = ReplayMaterialCheck(
        parent_run_id=str(mat["parent_run_id"]),
        parent_status=str(mat["parent_status"]),
        parent_dir=Path(str(mat["parent_dir"])),
        complete=bool(mat["complete"]),
        intact=bool(mat["intact"]),
        executable=bool(mat["executable"]),
        integrity_manifest_present=bool(mat.get("integrity_manifest_present", True)),
        integrity_verified=bool(mat.get("integrity_verified", True)),
        missing_items=tuple(
            ReplayMissingItem(
                category=str(i["category"]),
                path=str(i["path"]),
                required=bool(i["required"]),
                reason=str(i["reason"]),
            )
            for i in mat.get("missing_items", [])
        ),
        tampered_items=tuple(
            ReplayTamperItem(
                category=str(i["category"]),
                path=str(i["path"]),
                expected=i.get("expected"),
                actual=i.get("actual"),
                reason=str(i["reason"]),
            )
            for i in mat.get("tampered_items", [])
        ),
        warnings=tuple(str(w) for w in mat.get("warnings", [])),
        checked_files=tuple(str(f) for f in mat.get("checked_files", [])),
        summary=str(mat.get("summary") or ""),
    )
    pe = data["parent_evidence"]
    pe_err = pe.get("error")
    parent_evidence = ParentEvidenceSummary(
        run_id=str(pe["run_id"]),
        status=str(pe["status"]),
        mode=str(pe["mode"]),
        experiment_name=str(pe["experiment_name"]),
        created_at=str(pe["created_at"]),
        finished_at=str(pe["finished_at"]) if pe.get("finished_at") else None,
        code_sha256=str(pe["code_sha256"]),
        dataset_id=pe.get("dataset_id"),
        error=(
            KernelExecutionError(
                ename=str(pe_err["ename"]),
                evalue=str(pe_err["evalue"]),
                traceback=tuple(str(t) for t in pe_err.get("traceback", [])),
            )
            if isinstance(pe_err, Mapping)
            else None
        ),
        stdout_preview=str(pe.get("stdout_preview") or ""),
        stderr_preview=str(pe.get("stderr_preview") or ""),
        events_count=int(pe.get("events_count") or 0),
    )
    raw_diff = data.get("diff")
    diff = _deserialize_diff_report(raw_diff) if isinstance(raw_diff, Mapping) else None
    og = data.get("offline_guard") or {}
    guard = OfflineGuardReport(
        hardware_access_allowed=bool(og.get("hardware_access_allowed", False)),
        bridge_calls_allowed=bool(og.get("bridge_calls_allowed", False)),
        capture_actions_allowed=bool(og.get("capture_actions_allowed", False)),
        hardware_access_detected=bool(og.get("hardware_access_detected", False)),
        blocked_attempts=tuple(dict(item) for item in og.get("blocked_attempts", [])),
    )
    raw_run = data.get("replay_run")
    replay_run_obj = (
        _deserialize_solidified_run(raw_run) if isinstance(raw_run, Mapping) else None
    )
    raw_dir = data.get("replay_run_dir")
    return ReplayRunResult(
        schema_version=int(data.get("schema_version", REPLAY_SCHEMA_VERSION)),
        verdict=data["verdict"],
        parent_run_id=str(data["parent_run_id"]),
        replay_run_id=str(data["replay_run_id"]) if data.get("replay_run_id") else None,
        replay_run_dir=Path(str(raw_dir)) if raw_dir else None,
        parent_status=str(data["parent_status"]),
        replay_status=str(data["replay_status"]) if data.get("replay_status") else None,
        code_executed=bool(data["code_executed"]),
        within_tolerance=data.get("within_tolerance"),
        materials=materials,
        parent_evidence=parent_evidence,
        diff=diff,
        offline_guard=guard,
        replay_run=replay_run_obj,
        summary=str(data.get("summary") or ""),
    )


def _deserialize_diff_report(raw: Mapping[str, Any]) -> ReplayDiffReport:
    """将后端响应中的差异报告字典反序列化为 ReplayDiffReport。"""
    return ReplayDiffReport(
        parent_run_id=str(raw["parent_run_id"]),
        replay_run_id=str(raw["replay_run_id"]),
        tolerance=ReplayToleranceConfig.from_mapping(raw.get("tolerance")),
        within_tolerance=bool(raw["within_tolerance"]),
        status_matched=bool(raw["status_matched"]),
        parent_status=str(raw["parent_status"]),
        replay_status=str(raw["replay_status"]),
        input_diff=dict(raw.get("input_diff") or {}),
        config_diff=dict(raw.get("config_diff") or {}),
        version_diff=dict(raw.get("version_diff") or {}),
        numeric_comparisons=tuple(
            NumericComparisonItem(
                field_path=str(item["field_path"]),
                parent_value=float(item["parent_value"]),
                replay_value=float(item["replay_value"]),
                abs_diff=float(item["abs_diff"]),
                rel_diff=float(item["rel_diff"]) if item.get("rel_diff") is not None else None,
                abs_tol=float(item["abs_tol"]),
                rel_tol=float(item["rel_tol"]),
                within_tolerance=bool(item["within_tolerance"]),
            )
            for item in raw.get("numeric_comparisons", [])
        ),
        value_differences=tuple(
            ValueDifferenceItem(
                field_path=str(item["field_path"]),
                kind=str(item["kind"]),
                parent_value=item.get("parent_value"),
                replay_value=item.get("replay_value"),
                reason=str(item["reason"]),
            )
            for item in raw.get("value_differences", [])
        ),
        text_diff=dict(raw.get("text_diff") or {}),
        figure_diff=dict(raw.get("figure_diff") or {}),
        summary=str(raw.get("summary") or ""),
    )


def _validate_replay_timeout(policy: ExecutionPolicy, timeout_s: float | None) -> float | None:
    """按 T18 工程配额校验重放超时参数。"""
    if timeout_s is None:
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("timeout_s 必须为正有限数值")
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0:
        raise ValueError("timeout_s 必须为正有限数值")
    if val > policy.limits.max_execute_timeout_s:
        raise ResourceLimitError(
            f"重放超时 {val:.2f}s 超出工程上限 {policy.limits.max_execute_timeout_s:.2f}s。",
            code="RESOURCE_LIMIT_EXCEEDED",
            details={
                "limit_name": "max_execute_timeout_s",
                "observed": val,
                "limit": policy.limits.max_execute_timeout_s,
            },
        )
    return val


def replay_run(
    workspace: Path | str,
    parent_run_id: str,
    *,
    tolerance: ReplayToleranceConfig | None = None,
    require_input: bool = False,
    require_integrity_manifest: bool = False,
    inspect_only: bool = False,
    reexecute_incomplete: bool = False,
    experiment_name: str | None = None,
    auto_start: bool = True,
    timeout_s: float | None = None,
) -> ReplayRunResult:
    """脱离设备从持久副本离线重放指定父运行，保留父子标识、不覆盖旧记录并按容差判定。"""
    policy = load_execution_policy(workspace)
    tol = tolerance or ReplayToleranceConfig()
    validated_timeout = _validate_replay_timeout(policy, timeout_s)
    parent, materials = _inspect_parent_run(
        policy,
        parent_run_id,
        require_input=require_input,
        require_integrity_manifest=require_integrity_manifest,
    )

    if inspect_only:
        return ReplayRunResult(
            schema_version=REPLAY_SCHEMA_VERSION,
            verdict="inspect_only",
            parent_run_id=parent.run_id,
            replay_run_id=None,
            replay_run_dir=None,
            parent_status=parent.status,
            replay_status=None,
            code_executed=False,
            within_tolerance=None,
            materials=materials,
            parent_evidence=_build_parent_evidence(parent),
            diff=None,
            offline_guard=OfflineGuardReport(),
            replay_run=None,
            summary=materials.summary,
        )

    if not materials.intact:
        return solidify_non_executing_replay(
            policy,
            parent,
            materials,
            verdict="tampered",
            tolerance=tol,
            experiment_name=experiment_name,
        )
    if not materials.complete:
        return solidify_non_executing_replay(
            policy,
            parent,
            materials,
            verdict="missing_materials",
            tolerance=tol,
            experiment_name=experiment_name,
        )
    if parent.status in ("interrupted", "timeout", "running") and not reexecute_incomplete:
        return solidify_non_executing_replay(
            policy,
            parent,
            materials,
            verdict="incomplete_parent_preserved",
            tolerance=tol,
            experiment_name=experiment_name,
        )

    if auto_start:
        start_backend(policy.workspace, timeout_s=DEFAULT_START_TIMEOUT_S)
    _ws, _name, record = _require_live_record(policy.workspace)

    body: dict[str, object] = {
        "parent_run_id": parent.run_id,
        "tolerance": tol.to_dict(),
        "require_input": require_input,
        "require_integrity_manifest": require_integrity_manifest,
        "reexecute_incomplete": reexecute_incomplete,
    }
    if experiment_name is not None:
        body["experiment_name"] = experiment_name
    if validated_timeout is not None:
        body["timeout_s"] = validated_timeout

    http_timeout = (
        DEFAULT_EXECUTE_TIMEOUT_S if validated_timeout is None else validated_timeout
    ) + 15.0
    data = _request_backend(
        record,
        "POST",
        "/v1/runs/replay",
        json_body=body,
        timeout_s=http_timeout,
    )
    return _deserialize_replay_result(data)


def redact_replay_error(exc: Exception, workspace: Path | None = None) -> str:
    """对重放异常文本执行凭据与工程外路径脱敏。"""
    msg = str(exc)
    if workspace is not None:
        with contextlib.suppress(OSError):
            msg = msg.replace(str(workspace.expanduser().resolve()), "<WORKSPACE>")
    return redact_text(msg, workspace=workspace)


def format_redacted_target(raw_path: Path | str, workspace: Path) -> str:
    """脱敏工作区外路径供重放错误与审计使用。"""
    return redact_external_path(raw_path, workspace)
