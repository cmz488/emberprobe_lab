"""EmberProbe 现有 MCP 与 Agent Bridge 复用的 Lab 计算转发服务与客户端（T19 / A3 / A4）。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any

from emberlab.bridge import DEFAULT_PROBE_TIMEOUT_S, BridgeDescriptor, EmberProbeBridgeProbe
from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT
from emberlab.doctor import CheckResult
from emberlab.isolation import redact_mapping, redact_text
from emberlab.kernel_backend import (
    DEFAULT_EXECUTE_TIMEOUT_S,
    DEFAULT_START_TIMEOUT_S,
    DEFAULT_STOP_TIMEOUT_S,
    BackendNotRunningError,
    BackendOperationError,
    BackendStatus,
    BackendStopResult,
    KernelBackendError,
    KernelExecutionError,
    KernelInterruptResult,
    KernelRestartResult,
    ProjectAuthorizationError,
    get_backend_status,
    interrupt_kernel,
    restart_kernel,
    start_backend,
    stop_backend,
    validate_authorized_project,
)
from emberlab.live_stream import BridgeRpcClient, HttpBridgeRpcClient
from emberlab.run_store import (
    FigureArtifact,
    RunEvent,
    RunMode,
    RunStatus,
    RunSummary,
    SolidifiedRunResult,
    get_run_record,
    list_runs,
    submit_script,
    submit_snippet,
    validate_run_id,
    validate_submission,
)

MCP_COMPUTE_SCHEMA_VERSION = 1
DEFAULT_OUTPUT_PREVIEW_CHARS = 4_000
MIN_OUTPUT_PREVIEW_CHARS = 256
MAX_OUTPUT_PREVIEW_CHARS = 16_000
DEFAULT_RESULTS_LIMIT = 20
MAX_RESULTS_LIMIT = 100
MAX_MCP_TIMEOUT_S = 600.0
DEFAULT_MCP_RPC_TIMEOUT_S = 95.0

PROPOSED_COMPUTE_BRIDGE_METHODS: tuple[str, ...] = (
    "lab.status",
    "lab.start",
    "lab.execute",
    "lab.results",
    "lab.interrupt",
    "lab.restart",
    "lab.stop",
)

MCP_TOOL_TO_BRIDGE_METHOD: Mapping[str, str] = MappingProxyType(
    {
        "lab_status": "lab.status",
        "lab_start": "lab.start",
        "lab_execute": "lab.execute",
        "lab_results": "lab.results",
        "lab_interrupt": "lab.interrupt",
        "lab_restart": "lab.restart",
        "lab_stop": "lab.stop",
    }
)

BRIDGE_METHOD_TO_MCP_TOOL: Mapping[str, str] = MappingProxyType(
    {method: tool for tool, method in MCP_TOOL_TO_BRIDGE_METHOD.items()}
)


@dataclass(frozen=True)
class LabMcpToolSpec:
    """单个复用现有 EmberProbe MCP 暴露的 Lab 工具契约说明。

    注：idempotent 严格对齐上游 MCP annotations.idempotentHint（仅只读无副作用方法为 True，
    超时可安全重试）；repeatable_state_call 表示领域重复调用是否安全（如 lab_start/lab_stop
    返回 already_running/already_stopped，但超时后仍须先查 lab_status）。
    """

    name: str
    bridge_method: str
    title: str
    description: str
    read_only: bool
    idempotent: bool
    repeatable_state_call: bool
    allowed_params: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的工具目录条目。"""
        return {
            "name": self.name,
            "bridge_method": self.bridge_method,
            "title": self.title,
            "description": self.description,
            "read_only": self.read_only,
            "idempotent": self.idempotent,
            "repeatable_state_call": self.repeatable_state_call,
            "allowed_params": list(self.allowed_params),
        }


MCP_LAB_TOOL_CATALOG: tuple[LabMcpToolSpec, ...] = (
    LabMcpToolSpec(
        name="lab_status",
        bridge_method="lab.status",
        title="Query EmberProbe Lab status",
        description="查询选中授权工程的 Lab 后端与持久化 Kernel 状态（只读，不自动启动）。",
        read_only=True,
        idempotent=True,
        repeatable_state_call=True,
        allowed_params=(),
    ),
    LabMcpToolSpec(
        name="lab_start",
        bridge_method="lab.start",
        title="Start EmberProbe Lab backend",
        description=(
            "在选中授权工程手动或按需启动（重复调用复用原实例并返回 already_running=true；"
            "属状态变更操作，超时须先查 lab_status）。"
        ),
        read_only=False,
        idempotent=False,
        repeatable_state_call=True,
        allowed_params=("timeoutSeconds",),
    ),
    LabMcpToolSpec(
        name="lab_execute",
        bridge_method="lab.execute",
        title="Execute Lab snippet or script",
        description=(
            "在选中授权工程提交临时代码片段或工程内正式脚本，默认按需启动并返回可追踪的执行标识、"
            "摘要、产物与错误。"
        ),
        read_only=False,
        idempotent=False,
        repeatable_state_call=False,
        allowed_params=(
            "code",
            "scriptPath",
            "experimentName",
            "inputPath",
            "config",
            "selection",
            "autoStart",
            "timeoutSeconds",
            "maxPreviewChars",
        ),
    ),
    LabMcpToolSpec(
        name="lab_results",
        bridge_method="lab.results",
        title="Read Lab run summaries and artifacts",
        description=(
            "只读查询选中授权工程的固化运行摘要列表或单次运行的详细结果、错误、日志与图表产物引用"
            "（离线可读，不执行代码）。"
        ),
        read_only=True,
        idempotent=True,
        repeatable_state_call=True,
        allowed_params=("runId", "limit", "maxPreviewChars"),
    ),
    LabMcpToolSpec(
        name="lab_interrupt",
        bridge_method="lab.interrupt",
        title="Interrupt Lab foreground execution",
        description=(
            "仅中断选中授权工程持久化 Kernel 的前台计算，"
            "保留该工程交互变量，不影响其他工程。"
        ),
        read_only=False,
        idempotent=False,
        repeatable_state_call=False,
        allowed_params=(),
    ),
    LabMcpToolSpec(
        name="lab_restart",
        bridge_method="lab.restart",
        title="Restart Lab persistent Kernel",
        description=(
            "仅重置选中授权工程的持久化 Kernel，"
            "清空该工程交互变量并保留后端与已落盘记录，不影响其他工程。"
        ),
        read_only=False,
        idempotent=False,
        repeatable_state_call=False,
        allowed_params=("timeoutSeconds",),
    ),
    LabMcpToolSpec(
        name="lab_stop",
        bridge_method="lab.stop",
        title="Stop Lab project backend",
        description=(
            "仅停止选中授权工程的 Lab 后端与持久化 Kernel 并清理运行态与凭据"
            "（重复调用返回 already_stopped=true；超时须先查 lab_status），不影响其他工程。"
        ),
        read_only=False,
        idempotent=False,
        repeatable_state_call=True,
        allowed_params=("timeoutSeconds",),
    ),
)

_ALLOWED_PARAMS_BY_METHOD: Mapping[str, frozenset[str]] = MappingProxyType(
    {spec.bridge_method: frozenset(spec.allowed_params) for spec in MCP_LAB_TOOL_CATALOG}
)


@dataclass(frozen=True)
class LabMcpError:
    """MCP/Bridge 计算转发层返回的结构化错误对象（不含任何敏感凭据）。"""

    code: str
    message: str
    category: str = "lab_runtime"
    retryable: bool = False
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的错误字典。"""
        return {
            "code": self.code,
            "message": self.message,
            "category": self.category,
            "retryable": self.retryable,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class LabMcpStatusResult:
    """lab.status 与 lab.start 返回的无凭据后端状态快照。"""

    schema_version: int
    lab_installed: bool
    authorized: bool
    on_demand_available: bool
    backend: BackendStatus

    def to_dict(self) -> dict[str, object]:
        """转换为与上游 MCP 兼容的扁平状态字典。"""
        data = self.backend.to_dict()
        data["schema_version"] = self.schema_version
        data["lab_installed"] = self.lab_installed
        data["authorized"] = self.authorized
        data["on_demand_available"] = self.on_demand_available
        return data


@dataclass(frozen=True)
class LabMcpInputSummary:
    """提交或结果查询中返回的输入数据集轻量摘要。"""

    present: bool
    dataset_id: str | None = None
    session_id: str | None = None
    firmware: str | None = None
    clock_source: str | None = None
    time_unit: str | None = None
    channels: tuple[str, ...] = ()
    time_range: tuple[float, float] | None = None
    sample_count: int = 0
    valid_count: int = 0
    missing_count: int = 0
    boundaries_count: int = 0

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "present": self.present,
            "dataset_id": self.dataset_id,
            "session_id": self.session_id,
            "firmware": self.firmware,
            "clock_source": self.clock_source,
            "time_unit": self.time_unit,
            "channels": list(self.channels),
            "time_range": list(self.time_range) if self.time_range is not None else None,
            "sample_count": self.sample_count,
            "valid_count": self.valid_count,
            "missing_count": self.missing_count,
            "boundaries_count": self.boundaries_count,
        }


@dataclass(frozen=True)
class LabMcpExecuteArtifacts:
    """固化运行的产物文件相对路径与摘要引用集合。"""

    run_dir: str
    metadata_file: str
    results_file: str
    code_snapshot_file: str
    code_sha256: str
    source_path: str | None
    config_file: str
    dependencies_file: str
    stdout_file: str
    stderr_file: str
    execution_log_file: str
    input_manifest_file: str | None = None
    input_recording_file: str | None = None
    input_parquet_file: str | None = None
    figures: tuple[FigureArtifact, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的产物索引字典。"""
        return {
            "run_dir": self.run_dir,
            "metadata_file": self.metadata_file,
            "results_file": self.results_file,
            "code_snapshot_file": self.code_snapshot_file,
            "code_sha256": self.code_sha256,
            "source_path": self.source_path,
            "config_file": self.config_file,
            "dependencies_file": self.dependencies_file,
            "stdout_file": self.stdout_file,
            "stderr_file": self.stderr_file,
            "execution_log_file": self.execution_log_file,
            "input_manifest_file": self.input_manifest_file,
            "input_recording_file": self.input_recording_file,
            "input_parquet_file": self.input_parquet_file,
            "figures": [item.to_dict() for item in self.figures],
        }


@dataclass(frozen=True)
class LabMcpExecuteResult:
    """lab.execute 与单条 lab.results 返回的可追踪执行摘要、产物与错误结构。"""

    schema_version: int
    run_id: str
    execution_id: str | None
    mode: RunMode
    status: RunStatus
    auto_started: bool
    workspace: str
    project_name: str
    experiment_name: str
    backend_id: str
    kernel_id: str
    kernel_generation: int
    execution_count: int | None
    created_at: str
    started_at: str
    finished_at: str | None
    duration_ms: float | None
    summary: str
    stdout_preview: str
    stderr_preview: str
    stdout_truncated: bool
    stderr_truncated: bool
    output_truncated: bool
    result_text: str | None
    custom_result: dict[str, object] | None
    error: KernelExecutionError | None
    input: LabMcpInputSummary
    artifacts: LabMcpExecuteArtifacts
    events: tuple[RunEvent, ...]

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的执行结果字典。"""
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "mode": self.mode,
            "status": self.status,
            "auto_started": self.auto_started,
            "workspace": self.workspace,
            "project_name": self.project_name,
            "experiment_name": self.experiment_name,
            "backend_id": self.backend_id,
            "kernel_id": self.kernel_id,
            "kernel_generation": self.kernel_generation,
            "execution_count": self.execution_count,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
            "stdout_preview": self.stdout_preview,
            "stderr_preview": self.stderr_preview,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "output_truncated": self.output_truncated,
            "result_text": self.result_text,
            "custom_result": dict(self.custom_result) if self.custom_result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
            "input": self.input.to_dict(),
            "artifacts": self.artifacts.to_dict(),
            "events": [ev.to_dict() for ev in self.events],
        }


@dataclass(frozen=True)
class LabMcpResultsListResult:
    """lab.results 省略 runId 时返回的工程运行摘要列表。"""

    schema_version: int
    workspace: str
    project_name: str
    total_count: int
    returned_count: int
    runs: tuple[RunSummary, ...]
    summary: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的摘要列表字典。"""
        return {
            "schema_version": self.schema_version,
            "workspace": self.workspace,
            "project_name": self.project_name,
            "total_count": self.total_count,
            "returned_count": self.returned_count,
            "runs": [item.to_dict() for item in self.runs],
            "summary": self.summary,
        }


@dataclass(frozen=True)
class LabMcpDispatchResponse:
    """Lab MCP 转发单次调用的统一信封响应。"""

    ok: bool
    method: str
    result: dict[str, object] | None = None
    error: LabMcpError | None = None

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的信封字典。"""
        if self.ok:
            return {"ok": True, "method": self.method, "result": self.result}
        err = self.error or LabMcpError(code="LAB_BRIDGE_FAILED", message="未知转发错误。")
        return {"ok": False, "method": self.method, "error": err.to_dict()}


@dataclass(frozen=True)
class BridgeComputeCapability:
    """评估 EmberProbe Bridge 是否支持 T19 Lab 计算转发接口的结果。"""

    compute_supported: bool
    bridge_protocol: int | None
    present_compute_methods: tuple[str, ...]
    missing_compute_methods: tuple[str, ...]
    upstream_methods_available: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        """转换为可 JSON 序列化的能力评估字典。"""
        return {
            "compute_supported": self.compute_supported,
            "bridge_protocol": self.bridge_protocol,
            "present_compute_methods": list(self.present_compute_methods),
            "missing_compute_methods": list(self.missing_compute_methods),
            "upstream_methods_available": self.upstream_methods_available,
            "reason": self.reason,
        }


def mcp_compute_contract_dir() -> Path:
    """返回随包分发的 T19 MCP 计算跨语言契约样例目录路径。"""
    return Path(str(resources.files("emberlab.contracts.mcp_compute_v1")))


def load_mcp_compute_contract_bundle() -> dict[str, Any]:
    """加载 T19 MCP 计算跨语言契约清单与共享测试夹具。"""
    base = mcp_compute_contract_dir()
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    cases = json.loads((base / "compute_contract_cases.json").read_text(encoding="utf-8"))
    return {"base_dir": str(base), "manifest": manifest, "cases": cases}


def _is_strict_int(value: object) -> bool:
    """判断值是否为非布尔整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _preview_text(text: str, max_chars: int) -> tuple[str, bool]:
    """按字符上限截断输出预览，返回 (预览文本, 是否截断)。"""
    if len(text) <= max_chars:
        return (text, False)
    omitted = len(text) - max_chars
    return (f"{text[:max_chars]}... [已省略 {omitted} 字符，完整内容见日志文件]", True)


def _parse_timeout_param(params: Mapping[str, Any], default: float) -> float:
    """解析并校验可选 timeoutSeconds 参数。"""
    raw = params.get("timeoutSeconds")
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("timeoutSeconds 必须为有限正数。")
    val = float(raw)
    if not math.isfinite(val) or val <= 0 or val > MAX_MCP_TIMEOUT_S:
        raise ValueError(f"timeoutSeconds 必须位于 (0, {MAX_MCP_TIMEOUT_S}] 范围内。")
    return val


def _parse_preview_chars(params: Mapping[str, Any]) -> int:
    """解析并校验可选 maxPreviewChars 参数。"""
    raw = params.get("maxPreviewChars")
    if raw is None:
        return DEFAULT_OUTPUT_PREVIEW_CHARS
    if not _is_strict_int(raw):
        raise ValueError("maxPreviewChars 必须为整数。")
    val = int(raw)
    if val < MIN_OUTPUT_PREVIEW_CHARS or val > MAX_OUTPUT_PREVIEW_CHARS:
        raise ValueError(
            f"maxPreviewChars 必须位于 [{MIN_OUTPUT_PREVIEW_CHARS}, {MAX_OUTPUT_PREVIEW_CHARS}]。"
        )
    return val


def _parse_results_limit(params: Mapping[str, Any]) -> int:
    """解析并校验可选 limit 参数。"""
    raw = params.get("limit")
    if raw is None:
        return DEFAULT_RESULTS_LIMIT
    if not _is_strict_int(raw):
        raise ValueError("limit 必须为整数。")
    val = int(raw)
    if val < 1 or val > MAX_RESULTS_LIMIT:
        raise ValueError(f"limit 必须位于 [1, {MAX_RESULTS_LIMIT}] 范围内。")
    return val


def _parse_optional_nonempty_str(params: Mapping[str, Any], key: str) -> str | None:
    """解析可选的非空字符串参数，类型错误或空白时抛出 ValueError。"""
    if key not in params or params[key] is None:
        return None
    raw = params[key]
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{key} 必须为非空字符串。")
    return raw


def _parse_optional_mapping(params: Mapping[str, Any], key: str) -> dict[str, object] | None:
    """解析可选的 JSON 对象字典参数。"""
    if key not in params or params[key] is None:
        return None
    raw = params[key]
    if not isinstance(raw, Mapping):
        raise ValueError(f"{key} 必须为 JSON 对象。")
    return dict(raw)


def _validate_method_params(method: str, params: Mapping[str, Any]) -> None:
    """校验参数键严格属于白名单且禁止通过参数覆盖选中工作区。"""
    allowed = _ALLOWED_PARAMS_BY_METHOD[method]
    unknown = sorted(key for key in params if key not in allowed)
    if unknown:
        raise ValueError(f"方法 {method} 包含未允许的参数字段：{', '.join(unknown)}")


def _build_execute_result(
    record: SolidifiedRunResult,
    *,
    auto_started: bool,
    max_preview_chars: int,
) -> LabMcpExecuteResult:
    """将固化运行记录组装为紧凑、可追踪且无敏感凭据的 MCP 执行结果。"""
    stdout_preview, stdout_cut = _preview_text(record.stdout, max_preview_chars)
    stderr_preview, stderr_cut = _preview_text(record.stderr, max_preview_chars)
    inp = record.input
    input_summary = LabMcpInputSummary(
        present=inp.present,
        dataset_id=inp.dataset_id,
        session_id=inp.session_id,
        firmware=inp.firmware,
        clock_source=inp.clock_source,
        time_unit=inp.time_unit,
        channels=inp.channels,
        time_range=inp.time_range,
        sample_count=inp.sample_count,
        valid_count=inp.valid_count,
        missing_count=inp.missing_count,
        boundaries_count=len(inp.boundaries),
    )
    artifacts = LabMcpExecuteArtifacts(
        run_dir=str(record.run_dir),
        metadata_file="metadata.json",
        results_file="results.json",
        code_snapshot_file=record.code.snapshot_file,
        code_sha256=record.code.sha256,
        source_path=record.code.source_path,
        config_file=record.config.config_file,
        dependencies_file=record.dependencies.snapshot_file,
        stdout_file="logs/stdout.txt",
        stderr_file="logs/stderr.txt",
        execution_log_file="logs/execution.json",
        input_manifest_file=inp.manifest_file,
        input_recording_file=inp.recording_file,
        input_parquet_file=inp.parquet_file,
        figures=record.figures,
    )
    return LabMcpExecuteResult(
        schema_version=MCP_COMPUTE_SCHEMA_VERSION,
        run_id=record.run_id,
        execution_id=record.execution_id,
        mode=record.mode,
        status=record.status,
        auto_started=auto_started,
        workspace=str(record.workspace),
        project_name=record.project_name,
        experiment_name=record.experiment_name,
        backend_id=record.backend_id,
        kernel_id=record.kernel_id,
        kernel_generation=record.kernel_generation,
        execution_count=record.execution_count,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        duration_ms=record.duration_ms,
        summary=record.summary,
        stdout_preview=stdout_preview,
        stderr_preview=stderr_preview,
        stdout_truncated=stdout_cut,
        stderr_truncated=stderr_cut,
        output_truncated=bool(record.truncated or stdout_cut or stderr_cut),
        result_text=record.result_text,
        custom_result=record.custom_result,
        error=record.error,
        input=input_summary,
        artifacts=artifacts,
        events=record.events,
    )


def _handle_status(workspace: Path) -> dict[str, object]:
    """处理 lab.status：仅查询授权工程后端与 Kernel 状态，不按需启动。"""
    status = get_backend_status(workspace)
    return LabMcpStatusResult(
        schema_version=MCP_COMPUTE_SCHEMA_VERSION,
        lab_installed=True,
        authorized=True,
        on_demand_available=True,
        backend=status,
    ).to_dict()


def _handle_start(workspace: Path, params: Mapping[str, Any]) -> dict[str, object]:
    """处理 lab.start：在授权工程启动或幂等复用持久化 Kernel 后端。"""
    timeout_s = _parse_timeout_param(params, DEFAULT_START_TIMEOUT_S)
    status = start_backend(workspace, timeout_s=timeout_s)
    return LabMcpStatusResult(
        schema_version=MCP_COMPUTE_SCHEMA_VERSION,
        lab_installed=True,
        authorized=True,
        on_demand_available=True,
        backend=status,
    ).to_dict()


def _resolve_execute_mode_and_source(
    params: Mapping[str, Any],
) -> tuple[RunMode, str | None, str | None]:
    """强制校验 code 与 scriptPath 严格二选一，返回 (mode, code, script_path)。"""
    code = _parse_optional_nonempty_str(params, "code")
    script_path = _parse_optional_nonempty_str(params, "scriptPath")
    if code is not None and script_path is not None:
        raise ValueError("code 与 scriptPath 互斥，不能同时提供。")
    if code is None and script_path is None:
        raise ValueError("必须提供 code（代码片段）或 scriptPath（工程内脚本路径）之一。")
    return ("snippet", code, None) if code is not None else ("script", None, script_path)


def _ensure_backend_for_execute(workspace: Path, *, auto_start: bool) -> bool:
    """在执行前按需启动或核验后端，返回本次调用是否实际触发了新启动。"""
    status = get_backend_status(workspace)
    if status.running:
        return False
    if not auto_start:
        raise BackendNotRunningError(
            "选中工程的 Lab 后端尚未运行，请先调用 lab_start 或保持 autoStart=true 按需启动。",
            code="BACKEND_NOT_RUNNING",
            details={"workspace": str(workspace)},
        )
    started = start_backend(workspace, timeout_s=DEFAULT_START_TIMEOUT_S)
    return not started.already_running


def _handle_execute(workspace: Path, params: Mapping[str, Any]) -> dict[str, object]:
    """处理 lab.execute：先验边界再按需启动，提交片段或脚本并返回可追踪摘要与产物。"""
    mode, code, script_path = _resolve_execute_mode_and_source(params)
    experiment_name = _parse_optional_nonempty_str(params, "experimentName")
    input_path = _parse_optional_nonempty_str(params, "inputPath")
    config = _parse_optional_mapping(params, "config")
    selection = _parse_optional_mapping(params, "selection")
    raw_auto = params.get("autoStart", True)
    if not isinstance(raw_auto, bool):
        raise ValueError("autoStart 必须为布尔值。")
    timeout_s = (
        None
        if params.get("timeoutSeconds") is None
        else _parse_timeout_param(params, DEFAULT_EXECUTE_TIMEOUT_S)
    )
    max_preview = _parse_preview_chars(params)

    # 先校验授权与文件边界，防止越界脚本或未授权目录触发按需启动后端。
    validated = validate_submission(
        workspace,
        mode=mode,
        code=code,
        script_path=script_path,
        experiment_name=experiment_name,
        input_path=input_path,
        config=config,
        selection=selection,
    )
    auto_started = _ensure_backend_for_execute(validated.workspace, auto_start=raw_auto)

    if mode == "snippet":
        assert code is not None
        record = submit_snippet(
            validated.workspace,
            code,
            experiment_name=experiment_name,
            input_path=input_path,
            config=config,
            selection=selection,
            auto_start=raw_auto,
            timeout_s=timeout_s,
        )
    else:
        assert script_path is not None
        record = submit_script(
            validated.workspace,
            script_path,
            experiment_name=experiment_name,
            input_path=input_path,
            config=config,
            selection=selection,
            auto_start=raw_auto,
            timeout_s=timeout_s,
        )
    return _build_execute_result(
        record,
        auto_started=auto_started,
        max_preview_chars=max_preview,
    ).to_dict()


def _sanitize_error_details(details: Mapping[str, object]) -> dict[str, object]:
    """过滤并脱敏错误详情中的敏感字段与凭据文本，防止凭据或令牌经 MCP/Bridge 泄露。"""
    forbidden = ("token", "secret", "authorization", "password")
    cleaned: dict[str, object] = {}
    for key, val in details.items():
        if any(word in str(key).lower() for word in forbidden):
            continue
        cleaned[str(key)] = val
    return redact_mapping(cleaned)


def _load_single_run_for_mcp(workspace: Path, safe_id: str) -> SolidifiedRunResult:
    """只读读取单条固化运行记录，将缺失与损坏分别映射为明确错误码。"""
    try:
        return get_run_record(workspace, safe_id)
    except ValueError as exc:
        code = "RUN_NOT_FOUND" if "不存在" in str(exc) else "RUN_RECORD_CORRUPTED"
        raise BackendOperationError(
            str(exc),
            code=code,
            details={"run_id": safe_id, "workspace": str(workspace)},
        ) from exc


def _handle_results(workspace: Path, params: Mapping[str, Any]) -> dict[str, object]:
    """处理 lab.results：严格只读查询运行列表或单次固化运行摘要与产物（离线可用）。"""
    run_id = _parse_optional_nonempty_str(params, "runId")
    max_preview = _parse_preview_chars(params)
    limit = _parse_results_limit(params)
    ws_resolved, project_name = validate_authorized_project(workspace)

    if run_id is not None:
        safe_id = validate_run_id(run_id)
        record = _load_single_run_for_mcp(ws_resolved, safe_id)
        return _build_execute_result(
            record,
            auto_started=False,
            max_preview_chars=max_preview,
        ).to_dict()

    all_runs = list_runs(ws_resolved)
    sliced = all_runs[:limit]
    summary = (
        f"共找到 {len(all_runs)} 条固化运行记录，已返回最近 {len(sliced)} 条。"
        if all_runs
        else "当前工程尚无固化运行记录。"
    )
    return LabMcpResultsListResult(
        schema_version=MCP_COMPUTE_SCHEMA_VERSION,
        workspace=str(ws_resolved),
        project_name=project_name,
        total_count=len(all_runs),
        returned_count=len(sliced),
        runs=sliced,
        summary=summary,
    ).to_dict()


def _handle_interrupt(workspace: Path) -> dict[str, object]:
    """处理 lab.interrupt：仅中断选中工程的前台计算。"""
    result: KernelInterruptResult = interrupt_kernel(workspace)
    payload = result.to_dict()
    payload["schema_version"] = MCP_COMPUTE_SCHEMA_VERSION
    return payload


def _handle_restart(workspace: Path, params: Mapping[str, Any]) -> dict[str, object]:
    """处理 lab.restart：仅重置选中工程的持久化 Kernel。"""
    timeout_s = _parse_timeout_param(params, DEFAULT_START_TIMEOUT_S)
    result: KernelRestartResult = restart_kernel(workspace, timeout_s=timeout_s)
    payload = result.to_dict()
    payload["schema_version"] = MCP_COMPUTE_SCHEMA_VERSION
    return payload


def _handle_stop(workspace: Path, params: Mapping[str, Any]) -> dict[str, object]:
    """处理 lab.stop：仅关闭选中工程的后端与持久化 Kernel。"""
    timeout_s = _parse_timeout_param(params, DEFAULT_STOP_TIMEOUT_S)
    result: BackendStopResult = stop_backend(workspace, timeout_s=timeout_s)
    payload = result.to_dict()
    payload["schema_version"] = MCP_COMPUTE_SCHEMA_VERSION
    return payload


def _classify_exception(exc: Exception) -> LabMcpError:
    """将内部异常映射为无凭据的结构化 LabMcpError。"""
    safe_msg = redact_text(str(exc))
    if isinstance(exc, ProjectAuthorizationError):
        return LabMcpError(
            code=exc.code,
            message=safe_msg,
            category="lab_authorization",
            retryable=False,
            details=_sanitize_error_details(exc.details),
        )
    if isinstance(exc, BackendNotRunningError):
        return LabMcpError(
            code="BACKEND_NOT_RUNNING",
            message=safe_msg,
            category="lab_state",
            retryable=False,
            details=_sanitize_error_details(exc.details),
        )
    if isinstance(exc, KernelBackendError):
        retryable = exc.code in ("KERNEL_BUSY", "START_LOCK_TIMEOUT", "BACKEND_TIMEOUT")
        return LabMcpError(
            code=exc.code,
            message=safe_msg,
            category="lab_runtime",
            retryable=retryable,
            details=_sanitize_error_details(exc.details),
        )
    if isinstance(exc, ValueError):
        return LabMcpError(
            code="INVALID_PARAMS",
            message=safe_msg,
            category="input",
            retryable=False,
        )
    return LabMcpError(
        code="LAB_BRIDGE_FAILED",
        message=safe_msg,
        category="lab_runtime",
        retryable=False,
    )


def _execute_method(workspace: Path, method: str, params: Mapping[str, Any]) -> dict[str, object]:
    """按已校验方法名分派到对应共享服务函数。"""
    if method == "lab.status":
        return _handle_status(workspace)
    if method == "lab.start":
        return _handle_start(workspace, params)
    if method == "lab.execute":
        return _handle_execute(workspace, params)
    if method == "lab.results":
        return _handle_results(workspace, params)
    if method == "lab.interrupt":
        return _handle_interrupt(workspace)
    if method == "lab.restart":
        return _handle_restart(workspace, params)
    return _handle_stop(workspace, params)


def dispatch_lab_bridge_call(
    workspace: Path | str,
    method: str,
    params: Mapping[str, Any] | None = None,
) -> LabMcpDispatchResponse:
    """面向 EmberProbe Agent Bridge 的统一 Lab 计算转发入口（仅作用于选中工程）。"""
    if method not in _ALLOWED_PARAMS_BY_METHOD:
        return LabMcpDispatchResponse(
            ok=False,
            method=str(method),
            error=LabMcpError(
                code="METHOD_NOT_FOUND",
                message=f"不支持的 Lab 计算转发方法：{method}",
                category="input",
                retryable=False,
            ),
        )
    if params is not None and not isinstance(params, Mapping):
        return LabMcpDispatchResponse(
            ok=False,
            method=method,
            error=LabMcpError(
                code="INVALID_PARAMS",
                message="params 必须为 JSON 对象。",
                category="input",
                retryable=False,
            ),
        )
    payload = dict(params) if params is not None else {}
    try:
        _validate_method_params(method, payload)
        result = _execute_method(Path(workspace), method, payload)
    except Exception as exc:
        return LabMcpDispatchResponse(ok=False, method=method, error=_classify_exception(exc))
    return LabMcpDispatchResponse(ok=True, method=method, result=result)


def evaluate_compute_bridge_capabilities(
    capabilities_envelope: Mapping[str, Any],
) -> BridgeComputeCapability:
    """根据 Bridge capabilities 响应评估是否具备全部 T19 Lab 计算转发接口。"""
    is_ok = isinstance(capabilities_envelope, Mapping) and capabilities_envelope.get("ok") is True
    if not is_ok:
        return BridgeComputeCapability(
            compute_supported=False,
            bridge_protocol=None,
            present_compute_methods=(),
            missing_compute_methods=PROPOSED_COMPUTE_BRIDGE_METHODS,
            upstream_methods_available=False,
            reason="Bridge capabilities 响应失败或格式无效。",
        )
    result = capabilities_envelope.get("result")
    if not isinstance(result, Mapping):
        return BridgeComputeCapability(
            compute_supported=False,
            bridge_protocol=None,
            present_compute_methods=(),
            missing_compute_methods=PROPOSED_COMPUTE_BRIDGE_METHODS,
            upstream_methods_available=False,
            reason="Bridge capabilities 缺少 result 对象。",
        )
    raw_proto = result.get("protocol")
    protocol = int(raw_proto) if _is_strict_int(raw_proto) else None
    raw_methods = result.get("methods")
    if not isinstance(raw_methods, Sequence) or isinstance(raw_methods, (str, bytes)):
        return BridgeComputeCapability(
            compute_supported=False,
            bridge_protocol=protocol,
            present_compute_methods=(),
            missing_compute_methods=PROPOSED_COMPUTE_BRIDGE_METHODS,
            upstream_methods_available=False,
            reason="Bridge capabilities 缺少有效的 methods 列表。",
        )
    methods_set = {str(item) for item in raw_methods if isinstance(item, str)}
    present = tuple(m for m in PROPOSED_COMPUTE_BRIDGE_METHODS if m in methods_set)
    missing = tuple(m for m in PROPOSED_COMPUTE_BRIDGE_METHODS if m not in methods_set)
    upstream_ok = "config.get" in methods_set or "variables.list" in methods_set
    if not missing:
        reason = "EmberProbe Agent Bridge 已注册全部 7 个 Lab 计算转发方法。"
    else:
        reason = (
            f"当前 EmberProbe Agent Bridge（基线 {UPSTREAM_BASELINE_COMMIT[:8]} 或旧版）"
            f"缺少 Lab 计算转发方法：{', '.join(missing)}；上游基础调试与采样功能不受影响。"
        )
    return BridgeComputeCapability(
        compute_supported=len(missing) == 0,
        bridge_protocol=protocol,
        present_compute_methods=present,
        missing_compute_methods=missing,
        upstream_methods_available=upstream_ok,
        reason=reason,
    )


class EmberProbeMcpLabClient:
    """经现有 EmberProbe Agent Bridge 调用 Lab 计算工具的 Python 适配器客户端。"""

    def __init__(
        self,
        rpc: BridgeRpcClient,
        *,
        default_timeout_s: float = DEFAULT_MCP_RPC_TIMEOUT_S,
    ) -> None:
        self._rpc = rpc
        self._default_timeout_s = default_timeout_s

    @classmethod
    def from_descriptor(
        cls,
        descriptor: BridgeDescriptor,
        *,
        client_name: str = "emberlab-mcp-client",
        default_timeout_s: float = DEFAULT_MCP_RPC_TIMEOUT_S,
        transport: Any = None,
    ) -> EmberProbeMcpLabClient:
        """从已校验的 BridgeDescriptor 构造本地回环客户端。"""
        rpc = HttpBridgeRpcClient(
            descriptor,
            timeout_s=default_timeout_s,
            client_name=client_name,
            transport=transport,
        )
        return cls(rpc, default_timeout_s=default_timeout_s)

    @classmethod
    def from_workspace(
        cls,
        workspace: Path | str,
        *,
        env: Mapping[str, str] | None = None,
        registry_dir: Path | None = None,
        instance: str | None = None,
        probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        default_timeout_s: float = DEFAULT_MCP_RPC_TIMEOUT_S,
        transport: Any = None,
    ) -> EmberProbeMcpLabClient:
        """按上游注册表发现选中工作区对应的 EmberProbe Bridge 并构造客户端。"""
        probe = EmberProbeBridgeProbe(
            timeout_s=probe_timeout_s,
            env=env,
            registry_dir=registry_dir,
            instance=instance,
            transport=transport,
        )
        located = probe.locate(workspace)
        if isinstance(located, CheckResult):
            code = str(located.details.get("code") or "BRIDGE_UNAVAILABLE")
            raise BackendOperationError(located.summary, code=code, details=located.details)
        return cls.from_descriptor(
            located,
            default_timeout_s=default_timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        """释放底层 Bridge HTTP 客户端连接。"""
        self._rpc.close()

    def __enter__(self) -> EmberProbeMcpLabClient:
        """支持上下文管理器自动清理连接。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时关闭底层连接。"""
        self.close()

    def probe_compute_capability(self) -> BridgeComputeCapability:
        """查询目标 Bridge capabilities 并判断 T19 Lab 计算转发是否可用。"""
        envelope = self._rpc.call("capabilities", {}, timeout_s=10.0)
        return evaluate_compute_bridge_capabilities(envelope)

    def call_raw(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, object]:
        """调用底层 Bridge 方法并返回原始 JSON 响应信封。"""
        budget = self._default_timeout_s if timeout_s is None else timeout_s
        return self._rpc.call(method, params or {}, timeout_s=budget)

    def _call_checked(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """调用目标 Bridge 方法，失败时抛出携带原始错误码的 BackendOperationError。"""
        envelope = self.call_raw(method, params, timeout_s=timeout_s)
        if envelope.get("ok") is True and isinstance(envelope.get("result"), Mapping):
            return dict(envelope["result"])
        err = envelope.get("error") if isinstance(envelope.get("error"), Mapping) else {}
        code = str(err.get("code") or "BRIDGE_ERROR")
        message = str(err.get("message") or f"Bridge 调用 {method} 失败。")
        details = dict(err.get("details")) if isinstance(err.get("details"), Mapping) else {}
        raise BackendOperationError(message, code=code, details=details)

    def lab_status(self) -> dict[str, Any]:
        """经 Bridge 调用 lab.status 查询选中工程后端与 Kernel 状态。"""
        return self._call_checked("lab.status", {}, timeout_s=20.0)

    def lab_start(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """经 Bridge 调用 lab.start 在选中授权工程启动或复用 Lab。"""
        params: dict[str, object] = {}
        if timeout_seconds is not None:
            params["timeoutSeconds"] = timeout_seconds
        budget = (timeout_seconds or DEFAULT_START_TIMEOUT_S) + 15.0
        return self._call_checked("lab.start", params, timeout_s=budget)

    def lab_execute(
        self,
        *,
        code: str | None = None,
        script_path: str | None = None,
        experiment_name: str | None = None,
        input_path: str | None = None,
        config: Mapping[str, object] | None = None,
        selection: Mapping[str, object] | None = None,
        auto_start: bool = True,
        timeout_seconds: float | None = None,
        max_preview_chars: int | None = None,
    ) -> dict[str, Any]:
        """经 Bridge 调用 lab.execute 提交片段或脚本并取回可追踪摘要、产物与错误。"""
        params: dict[str, object] = {"autoStart": auto_start}
        if code is not None:
            params["code"] = code
        if script_path is not None:
            params["scriptPath"] = script_path
        if experiment_name is not None:
            params["experimentName"] = experiment_name
        if input_path is not None:
            params["inputPath"] = input_path
        if config is not None:
            params["config"] = dict(config)
        if selection is not None:
            params["selection"] = dict(selection)
        if timeout_seconds is not None:
            params["timeoutSeconds"] = timeout_seconds
        if max_preview_chars is not None:
            params["maxPreviewChars"] = max_preview_chars
        budget = (timeout_seconds or DEFAULT_EXECUTE_TIMEOUT_S) + 35.0
        return self._call_checked("lab.execute", params, timeout_s=budget)

    def lab_results(
        self,
        *,
        run_id: str | None = None,
        limit: int | None = None,
        max_preview_chars: int | None = None,
    ) -> dict[str, Any]:
        """经 Bridge 调用 lab.results 只读查询运行摘要列表或单次运行产物与错误。"""
        params: dict[str, object] = {}
        if run_id is not None:
            params["runId"] = run_id
        if limit is not None:
            params["limit"] = limit
        if max_preview_chars is not None:
            params["maxPreviewChars"] = max_preview_chars
        return self._call_checked("lab.results", params, timeout_s=20.0)

    def lab_interrupt(self) -> dict[str, Any]:
        """经 Bridge 调用 lab.interrupt 中断选中工程的前台计算。"""
        return self._call_checked("lab.interrupt", {}, timeout_s=20.0)

    def lab_restart(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """经 Bridge 调用 lab.restart 重置选中工程的持久化 Kernel。"""
        params: dict[str, object] = {}
        if timeout_seconds is not None:
            params["timeoutSeconds"] = timeout_seconds
        budget = (timeout_seconds or DEFAULT_START_TIMEOUT_S) + 15.0
        return self._call_checked("lab.restart", params, timeout_s=budget)

    def lab_stop(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """经 Bridge 调用 lab.stop 停止选中工程的后端与持久化 Kernel。"""
        params: dict[str, object] = {}
        if timeout_seconds is not None:
            params["timeoutSeconds"] = timeout_seconds
        budget = (timeout_seconds or DEFAULT_STOP_TIMEOUT_S) + 15.0
        return self._call_checked("lab.stop", params, timeout_s=budget)


def run_mcp_dispatch_stdio(workspace: Path | str, method: str, raw_stdin: str) -> str:
    """从标准输入 JSON 解析参数并执行单次 Bridge 转发，返回 UTF-8 JSON 信封字符串。"""
    stripped = raw_stdin.strip()
    if stripped:
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            resp = LabMcpDispatchResponse(
                ok=False,
                method=method,
                error=LabMcpError(
                    code="INVALID_JSON",
                    message=f"无法解析请求参数 JSON：{exc}",
                    category="input",
                    retryable=False,
                ),
            )
            return json.dumps(resp.to_dict(), ensure_ascii=False)
    else:
        parsed = {}

    response = dispatch_lab_bridge_call(workspace, method, parsed)
    return json.dumps(response.to_dict(), ensure_ascii=False, allow_nan=False)


def _main(argv: Sequence[str] | None = None) -> int:
    """python -m emberlab.mcp_bridge 独立转发入口，供上游 Bridge 无 shell 直接调用。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="EmberProbe Bridge 到 Lab 计算服务转发入口")
    parser.add_argument("--workspace", required=True, help="由 Bridge 锁定的选中工作区绝对路径")
    parser.add_argument("--method", required=True, help="目标 Lab Bridge 方法名（如 lab.execute）")
    args = parser.parse_args(list(argv) if argv is not None else None)
    raw = sys.stdin.read()
    sys.stdout.write(run_mcp_dispatch_stdio(args.workspace, args.method, raw) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
