"""基于现有 EmberProbe Bridge 只读工具与工程 channels.toml 的变量查验模块。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from emberlab.bridge import DEFAULT_PROBE_TIMEOUT_S, BridgeDescriptor, EmberProbeBridgeProbe
from emberlab.bridge_contract import (
    BridgeRealtimeCapability,
    evaluate_bridge_capabilities,
)
from emberlab.channels import ChannelDeclaration, ChannelMap, load_channel_map
from emberlab.doctor import CheckResult
from emberlab.isolation import redact_mapping, redact_text
from emberlab.kernel_backend import (
    ProjectAuthorizationError,
    validate_authorized_project,
)
from emberlab.live_stream import BridgeRpcClient, HttpBridgeRpcClient
from emberlab.run_store import _is_path_within

VARIABLE_INSPECTION_SCHEMA_VERSION = 1
VARIABLES_LIST_PAGE_SIZE = 200
VARIABLES_LIST_MAX_PAGES = 50

READONLY_BRIDGE_METHODS: tuple[str, ...] = (
    "capabilities",
    "variables.list",
    "variables.read",
    "watch.list",
    "chart.panels.list",
    "chart.history.status",
    "sampling.status",
    "debug.status",
)


def _utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间戳。"""
    return datetime.now(UTC).isoformat()


def _first_non_empty_str(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    """按候选键顺序提取首个非空字符串字段。"""
    for key in keys:
        raw = mapping.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _first_number(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    """按候选键顺序提取首个非布尔数值字段。"""
    for key in keys:
        raw = mapping.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    return None


def _first_int(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    """按候选键顺序提取首个非布尔整数字段。"""
    for key in keys:
        raw = mapping.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def _extract_variable_name(item: object) -> str | None:
    """从字符串或字典条目中提取变量路径标识。"""
    if isinstance(item, str) and item.strip():
        return item.strip()
    if isinstance(item, Mapping):
        return _first_non_empty_str(
            item,
            ("requestedName", "name", "variable", "path", "symbol", "channel_id"),
        )
    return None


def _extract_result_payload(
    envelope: Mapping[str, object],
) -> tuple[bool, Any, str | None, str | None]:
    """解析 Bridge RPC 响应信封，返回 (是否成功, result, 错误码, 错误描述)。"""
    if envelope.get("ok") is True:
        return (True, envelope.get("result"), None, None)
    err = envelope.get("error")
    if isinstance(err, Mapping):
        code = str(err.get("code") or "BRIDGE_ERROR")
        msg = str(err.get("message") or "调用失败")
        return (False, None, code, f"{code}: {msg}")
    return (False, None, "BRIDGE_ERROR", "Bridge 返回未知错误格式")


def _safe_rpc_call(
    client: BridgeRpcClient,
    method: str,
    params: Mapping[str, object] | None,
    *,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
    suppress_error_codes: tuple[str, ...] = (),
) -> tuple[bool, Any, str | None]:
    """调用单个只读 Bridge 方法并记录调用轨迹与降级提示，返回 (成功, 结果, 错误码)。"""
    if method not in READONLY_BRIDGE_METHODS:
        raise ValueError(f"变量查验仅允许调用只读方法，拒绝方法：{method}")
    invoked.append(method)
    try:
        envelope = client.call(method, params or {}, timeout_s=timeout_s)
    except Exception as exc:
        warnings.append(f"只读方法 {method} 调用异常：{redact_text(str(exc))}")
        return (False, None, "RPC_EXCEPTION")
    ok, result, err_code, err_text = _extract_result_payload(envelope)
    if not ok:
        if err_code not in suppress_error_codes:
            warnings.append(f"只读方法 {method} 不可用或返回错误（{redact_text(str(err_text))}）")
        return (False, None, err_code)
    return (True, result, None)


def _add_extracted_names(raw: object, target: set[str]) -> None:
    """将列表中的变量标识提取并并入目标集合。"""
    if not isinstance(raw, list):
        return
    for entry in raw:
        name = _extract_variable_name(entry)
        if name is not None:
            target.add(name)


def _extract_symbol_list(payload: Any) -> list[Any]:
    """从 variables.list 响应中优先提取上游 symbols 列表，兼容旧版 variables/items。"""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, Mapping):
        return []
    for key in ("symbols", "variables", "items"):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return candidate
    return []


def _parse_variables_list(payload: Any) -> dict[str, dict[str, Any]]:
    """解析单页 variables.list（优先上游 symbols，兼容 variables/items）。"""
    indexed: dict[str, dict[str, Any]] = {}
    for entry in _extract_symbol_list(payload):
        name = _extract_variable_name(entry)
        if name is None:
            continue
        meta = dict(entry) if isinstance(entry, Mapping) else {"name": name}
        indexed[name] = meta
    return indexed


def _fetch_all_listed_variables(
    client: BridgeRpcClient,
    *,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
    page_size: int = VARIABLES_LIST_PAGE_SIZE,
    max_pages: int = VARIABLES_LIST_MAX_PAGES,
) -> tuple[dict[str, dict[str, Any]], dict[str, object]]:
    """按上游 {start, count, nextStart} 分页拉取全部 variables.list 符号并去重。"""
    merged: dict[str, dict[str, Any]] = {}
    start = 0
    pages_fetched = 0
    reported_total: int | None = None
    truncated = False

    while pages_fetched < max_pages:
        ok, payload, _ = _safe_rpc_call(
            client,
            "variables.list",
            {"start": start, "count": page_size},
            timeout_s=timeout_s,
            invoked=invoked,
            warnings=warnings,
        )
        if not ok or payload is None:
            break
        pages_fetched += 1
        page_vars = _parse_variables_list(payload)
        for name, meta in page_vars.items():
            merged.setdefault(name, meta)
        if not isinstance(payload, Mapping):
            break
        page_total = _first_int(payload, ("total",))
        if page_total is not None:
            reported_total = page_total
        next_start = _first_int(payload, ("nextStart", "next_start"))
        if next_start is None or next_start <= start:
            break
        start = next_start
    else:
        truncated = True
        warnings.append(
            f"variables.list 分页已达上限（最多 {max_pages} 页，已拉取 {len(merged)} 个符号），"
            "剩余符号未完全拉取，请指定目标变量列表进一步查验。"
        )

    meta_out: dict[str, object] = {
        "pages_fetched": pages_fetched,
        "listed_count": len(merged),
        "reported_total": reported_total,
        "truncated": truncated,
    }
    return (merged, meta_out)


def _parse_watch_list(payload: Any) -> tuple[set[str], set[str], str | None]:
    """解析上游 watch.list（sidebar + chart.variables，并兼容旧 items/watches/variables）。"""
    sidebar_vars: set[str] = set()
    chart_vars: set[str] = set()
    chart_panel_id: str | None = None

    if isinstance(payload, list):
        _add_extracted_names(payload, sidebar_vars)
        return (sidebar_vars, chart_vars, chart_panel_id)
    if not isinstance(payload, Mapping):
        return (sidebar_vars, chart_vars, chart_panel_id)

    for key in ("sidebar", "items", "watches", "variables"):
        _add_extracted_names(payload.get(key), sidebar_vars)

    raw_chart = payload.get("chart")
    if isinstance(raw_chart, Mapping):
        chart_panel_id = _first_non_empty_str(raw_chart, ("panelId", "panel_id", "id"))
        _add_extracted_names(raw_chart.get("variables"), chart_vars)
        _add_extracted_names(raw_chart.get("channels"), chart_vars)
    return (sidebar_vars, chart_vars, chart_panel_id)


def _collect_legacy_panel_variables(panel: Mapping[str, Any], target: set[str]) -> None:
    """兼容从单个图表面板条目提取旧版 channels/series/variables 字段。"""
    for key in ("channels", "series", "variables", "items"):
        _add_extracted_names(panel.get(key), target)


def _inspect_panel_entry(
    panel: object,
    panel_visibility: dict[str, bool],
    ready_panel_ids: list[str],
    visible: set[str],
) -> None:
    """提取单个面板条目的可见性、就绪状态与兼容旧版通道列表。"""
    if not isinstance(panel, Mapping):
        return
    pid = _first_non_empty_str(panel, ("panelId", "panel_id", "id"))
    is_vis = panel.get("visible")
    if pid is not None and isinstance(is_vis, bool):
        panel_visibility[pid] = is_vis
    if pid is not None and panel.get("ready") is True:
        ready_panel_ids.append(pid)
    _collect_legacy_panel_variables(panel, visible)


def _parse_chart_panels(
    payload: Any,
    *,
    chart_watch_vars: set[str],
    chart_panel_id: str | None,
) -> tuple[set[str], dict[str, object]]:
    """解析上游 chart.panels.list（focusedPanelId + panels 元数据），汇总可见图表变量集合。"""
    visible: set[str] = set()
    focused_id: str | None = None
    panel_visibility: dict[str, bool] = {}
    ready_panel_ids: list[str] = []
    panels: Any = payload

    if isinstance(payload, Mapping):
        focused_id = _first_non_empty_str(payload, ("focusedPanelId", "focused_panel_id"))
        panels = payload.get("panels", [])

    if isinstance(panels, list):
        for panel in panels:
            _inspect_panel_entry(panel, panel_visibility, ready_panel_ids, visible)

    chart_panel_hidden = (
        chart_panel_id is not None and panel_visibility.get(chart_panel_id) is False
    )
    if chart_watch_vars and not chart_panel_hidden:
        visible.update(chart_watch_vars)

    meta: dict[str, object] = {
        "focused_panel_id": focused_id,
        "panel_count": len(panels) if isinstance(panels, list) else 0,
        "ready_panel_ids": ready_panel_ids,
        "chart_panel_id": chart_panel_id,
    }
    return (visible, meta)


def _parse_scope_history_entry(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """解析上游 scope 级 chart.history.status 聚合响应为逐变量历史视图。"""
    raw_vars = payload.get("variables")
    if not isinstance(raw_vars, list):
        return {}
    rows = _first_int(payload, ("rows", "sample_count", "sampleCount", "count"))
    first_ts = _first_number(
        payload,
        ("firstTimestampMs", "earliest_available_time", "earliestTime"),
    )
    last_ts = _first_number(
        payload,
        ("lastTimestampMs", "latest_available_time", "latestTime"),
    )
    has_scope_stats = any(
        key in payload for key in ("rows", "firstTimestampMs", "lastTimestampMs", "active", "bytes")
    )
    if not has_scope_stats:
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw_vars:
        name = _extract_variable_name(entry)
        if name is None:
            continue
        indexed[name] = {
            "variable": name,
            "earliest_available_time": first_ts,
            "latest_available_time": last_ts,
            "sample_count": rows,
            "has_history": bool((rows is not None and rows > 0) or first_ts is not None),
        }
    return indexed


def _parse_history_status(
    payload: Any,
) -> tuple[dict[str, dict[str, Any]], int | None, dict[str, object]]:
    """解析上游 scope 级 chart.history.status，同时兼容旧版逐序列列表结构。"""
    if not isinstance(payload, Mapping):
        return ({}, None, {})
    revision = _first_int(payload, ("historyRevision", "history_revision"))
    meta: dict[str, object] = {
        "panel_id": _first_non_empty_str(payload, ("panelId", "panel_id")),
        "active": payload.get("active") if isinstance(payload.get("active"), bool) else None,
        "rows": _first_int(payload, ("rows",)),
        "bytes": _first_int(payload, ("bytes",)),
        "limit_reached": (
            payload.get("limitReached") if isinstance(payload.get("limitReached"), bool) else None
        ),
        "error": payload.get("error"),
    }
    scope_indexed = _parse_scope_history_entry(payload)
    if scope_indexed:
        meta["scope_level"] = True
        if "firstTimestampMs" in payload or "lastTimestampMs" in payload:
            meta["time_unit"] = "ms"
        return (scope_indexed, revision, meta)

    raw_items = payload.get("series") or payload.get("channels") or payload.get("variables") or []
    if not isinstance(raw_items, list):
        return ({}, revision, meta)
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        name = _extract_variable_name(entry)
        if name is not None:
            indexed[name] = dict(entry)
    return (indexed, revision, meta)


def _parse_sampling_status(payload: Mapping[str, Any]) -> tuple[bool | None, dict[str, object]]:
    """解析真实上游 sampling.status（仅提取 running 与模式元信息，不伪造 session 或 firmware）。"""
    raw_active = payload.get("running") if "running" in payload else payload.get("active")
    sampling_active = bool(raw_active) if isinstance(raw_active, bool) else None
    meta: dict[str, object] = {}
    for key in ("mode", "source", "key", "intervalMs", "starting", "canRead", "canWrite"):
        if key in payload:
            meta[key] = payload[key]
    return (sampling_active, meta)


def _parse_debug_status(payload: Any) -> tuple[str | None, dict[str, object]]:
    """解析真实上游 debug.status（从 session.id 提取活动调试会话，无会话时保持 None）。"""
    if not isinstance(payload, Mapping):
        return (None, {})
    session_obj = payload.get("session")
    session_id = (
        _first_non_empty_str(session_obj, ("id", "session_id", "sessionId"))
        if isinstance(session_obj, Mapping)
        else None
    )
    meta: dict[str, object] = {}
    if isinstance(payload.get("state"), str):
        meta["state"] = payload["state"]
    if isinstance(payload.get("paused"), bool):
        meta["paused"] = payload["paused"]
    if isinstance(session_obj, Mapping):
        meta["session_name"] = _first_non_empty_str(session_obj, ("name",))
    if isinstance(payload.get("sessions"), list):
        meta["session_count"] = len(payload["sessions"])
    return (session_id, meta)


def _format_variable_error_entry(entry: Mapping[str, Any]) -> tuple[str | None, str]:
    """将上游 variableErrors 单条失败记录格式化为 (变量名, 脱敏错误说明)。"""
    name = _first_non_empty_str(entry, ("requestedName", "name", "variable"))
    raw_err = entry.get("error")
    if isinstance(raw_err, Mapping):
        code = _first_non_empty_str(raw_err, ("code",)) or "READ_ERROR"
        msg = _first_non_empty_str(raw_err, ("message",)) or "读取失败"
        return (name, redact_text(f"{code}: {msg}"))
    if isinstance(raw_err, str) and raw_err.strip():
        return (name, redact_text(raw_err.strip()))
    fallback = _first_non_empty_str(entry, ("message", "code")) or "读取失败"
    return (name, redact_text(fallback))


def _extract_warning_text(item: object) -> str | None:
    """从单条字符串或字典告警中提取脱敏文本。"""
    if isinstance(item, str) and item.strip():
        return redact_text(item.strip())
    if isinstance(item, Mapping):
        text = _first_non_empty_str(item, ("message", "warning", "code"))
        return None if text is None else redact_text(text)
    return None


def _parse_read_warnings(raw_warnings: object) -> list[str]:
    """提取并脱敏 variables.read 响应顶层 warnings 列表。"""
    if isinstance(raw_warnings, str) and raw_warnings.strip():
        return [redact_text(raw_warnings.strip())]
    if not isinstance(raw_warnings, list):
        return []
    out: list[str] = []
    for item in raw_warnings:
        text = _extract_warning_text(item)
        if text is not None:
            out.append(text)
    return out


def _parse_variable_errors(raw_errors: object) -> dict[str, str]:
    """解析 variables.read 响应中的 variableErrors 列表为变量名到错误说明的映射。"""
    if not isinstance(raw_errors, list):
        return {}
    errors: dict[str, str] = {}
    for entry in raw_errors:
        if not isinstance(entry, Mapping):
            continue
        err_name, err_text = _format_variable_error_entry(entry)
        if err_name is not None:
            errors[err_name] = err_text
    return errors


def _parse_read_response(
    payload: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], list[str], bool]:
    """解析上游 variables.read 响应，提取读数、variableErrors、warnings 与 partial。"""
    if isinstance(payload, list):
        return (_parse_variables_list(payload), {}, [], False)
    if not isinstance(payload, Mapping):
        return ({}, {}, [], False)

    read_map: dict[str, dict[str, Any]] = {}
    raw_list = payload.get("readings") or payload.get("items")
    if isinstance(raw_list, list):
        read_map = _parse_variables_list(raw_list)
    elif isinstance(payload.get("values"), Mapping):
        raw_map = payload["values"]
        read_map = {
            str(k): (dict(v) if isinstance(v, Mapping) else {"value": v, "ok": True})
            for k, v in raw_map.items()
        }

    read_errors = _parse_variable_errors(payload.get("variableErrors"))
    top_warnings = _parse_read_warnings(payload.get("warnings"))
    is_partial = bool(payload.get("partial") is True or read_errors)
    return (read_map, read_errors, top_warnings, is_partial)


@dataclass(frozen=True)
class InspectedVariable:
    """单个被查验变量的 Bridge 状态与 channels.toml 物理声明综合视图。"""

    variable: str
    value_type: str | None = None
    address: str | None = None
    current_value: Any = None
    read_ok: bool | None = None
    read_error: str | None = None
    watched: bool = False
    chart_visible: bool = False
    has_history: bool = False
    earliest_available_time: float | None = None
    latest_available_time: float | None = None
    history_sample_count: int | None = None
    channel_declared: bool = False
    channel_alias: str | None = None
    quantity: str | None = None
    unit: str | None = None
    scale: float | None = None
    offset: float | None = None
    role: str = "unknown"
    confirmation_status: str = "unconfirmed"
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """导出可 JSON 序列化的变量查验结果字典。"""
        return {
            "variable": self.variable,
            "value_type": self.value_type,
            "address": self.address,
            "current_value": self.current_value,
            "read_ok": self.read_ok,
            "read_error": self.read_error,
            "watched": self.watched,
            "chart_visible": self.chart_visible,
            "has_history": self.has_history,
            "earliest_available_time": self.earliest_available_time,
            "latest_available_time": self.latest_available_time,
            "history_sample_count": self.history_sample_count,
            "channel_declared": self.channel_declared,
            "channel_alias": self.channel_alias,
            "quantity": self.quantity,
            "unit": self.unit,
            "scale": self.scale,
            "offset": self.offset,
            "role": self.role,
            "confirmation_status": self.confirmation_status,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class VariableInspectionReport:
    """授权工程的变量查验总报告（合并现有 Bridge 只读工具与 channels.toml）。"""

    schema_version: int = VARIABLE_INSPECTION_SCHEMA_VERSION
    workspace: Path = Path(".")
    project_name: str = ""
    inspected_at: str = ""
    bridge_connected: bool = False
    bridge_source_ref: str | None = None
    realtime_capable: bool = False
    capability: BridgeRealtimeCapability | None = None
    sampling_active: bool | None = None
    active_session_id: str | None = None
    firmware: str | None = None
    history_revision: int | None = None
    invoked_readonly_methods: tuple[str, ...] = ()
    hardware_write_attempted: bool = False
    variables: tuple[InspectedVariable, ...] = ()
    warnings: tuple[str, ...] = ()
    summary: str = ""
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """强制锁定只读查验红线，禁止写硬件。"""
        if self.hardware_write_attempted:
            raise ValueError("变量查验严禁触发任何硬件写入调用")

    def to_dict(self) -> dict[str, object]:
        """导出脱敏后的可 JSON 序列化变量查验报告。"""
        return {
            "schema_version": self.schema_version,
            "workspace": str(self.workspace),
            "project_name": self.project_name,
            "inspected_at": self.inspected_at,
            "bridge_connected": self.bridge_connected,
            "bridge_source_ref": self.bridge_source_ref,
            "realtime_capable": self.realtime_capable,
            "capability": None if self.capability is None else self.capability.to_dict(),
            "sampling_active": self.sampling_active,
            "active_session_id": self.active_session_id,
            "firmware": self.firmware,
            "history_revision": self.history_revision,
            "invoked_readonly_methods": list(self.invoked_readonly_methods),
            "hardware_write_attempted": self.hardware_write_attempted,
            "variables": [item.to_dict() for item in self.variables],
            "warnings": list(self.warnings),
            "summary": self.summary,
            "details": redact_mapping(dict(self.details)),
        }


def _load_project_channel_map(
    workspace: Path,
    warnings: list[str],
) -> tuple[ChannelMap | None, dict[str, ChannelDeclaration]]:
    """只读加载工程 channels.toml 并建立变量路径到声明的索引。"""
    channels_path = workspace / "emberlab" / "channels.toml"
    if not channels_path.is_file():
        warnings.append("工程缺少 emberlab/channels.toml，物理单位与换算状态均保持未知。")
        return (None, {})
    try:
        cmap = load_channel_map(channels_path)
    except ValueError as exc:
        warnings.append(f"加载 channels.toml 失败（{exc}），物理单位按未知处理。")
        return (None, {})
    by_var = {decl.variable: decl for decl in cmap.channels.values()}
    return (cmap, by_var)


def _validate_descriptor_workspace(workspace: Path, descriptor: BridgeDescriptor) -> None:
    """校验显式传入的 BridgeDescriptor 归属于当前授权工程工作区，拒绝跨工程查验。"""
    matched = descriptor.matched_root.strip() if isinstance(descriptor.matched_root, str) else ""
    if not matched:
        raise ProjectAuthorizationError(
            "显式传入的 BridgeDescriptor 缺少 matched_root 工作区归属声明，已拒绝查验。",
            code="BRIDGE_WORKSPACE_MISMATCH",
        )
    matched_path = Path(matched).expanduser().resolve()
    ws_path = workspace.expanduser().resolve()
    if not (_is_path_within(ws_path, matched_path) or _is_path_within(matched_path, ws_path)):
        raise ProjectAuthorizationError(
            f"BridgeDescriptor 工作区 ({matched_path}) 与当前授权工程 ({ws_path}) 不匹配，"
            "已拒绝跨工程变量查验。",
            code="BRIDGE_WORKSPACE_MISMATCH",
        )


def _resolve_rpc_client(
    workspace: Path,
    *,
    rpc_client: BridgeRpcClient | None,
    descriptor: BridgeDescriptor | None,
    probe: EmberProbeBridgeProbe | None,
    instance: str | None,
    timeout_s: float,
    warnings: list[str],
) -> tuple[BridgeRpcClient | None, bool, str | None, dict[str, object]]:
    """解析只读变量查验使用的 BridgeRpcClient，返回 (客户端, 是否需关闭, 来源引用, 详情)。"""
    if rpc_client is not None:
        return (rpc_client, False, rpc_client.source_ref, {"source": "explicit_rpc_client"})
    if descriptor is not None:
        _validate_descriptor_workspace(workspace, descriptor)
        client = HttpBridgeRpcClient(descriptor, timeout_s=timeout_s)
        return (client, True, descriptor.endpoint, {"source": descriptor.source})

    active_probe = probe or EmberProbeBridgeProbe(timeout_s=timeout_s, instance=instance)
    located = active_probe.locate(workspace)
    if isinstance(located, CheckResult):
        warnings.append(f"未连接 EmberProbe Bridge：{located.summary}")
        return (None, False, None, {"bridge_check": located.to_dict()})

    client = HttpBridgeRpcClient(located, timeout_s=timeout_s)
    return (client, True, located.endpoint, {"source": located.source})


def _build_variable_warnings(
    *,
    decl: ChannelDeclaration | None,
    watched: bool,
    chart_visible: bool,
    has_history: bool,
    earliest_time: float | None,
    read_error: str | None,
    history_panel_closed: bool,
) -> tuple[str, ...]:
    """为单个变量生成明确的单位、确认状态、观测历史与读数告警。"""
    item_warnings: list[str] = []
    if decl is None or decl.unit is None:
        item_warnings.append("未在 channels.toml 登记物理单位，严禁凭变量名猜测单位。")
    if decl is not None and decl.confirmation_status != "confirmed":
        item_warnings.append(
            f"channels.toml 声明状态为 {decl.confirmation_status}，物理换算尚未人工确认。"
        )
    if history_panel_closed and not has_history:
        item_warnings.append(
            "焦点 Live Watch 面板未打开（LIVE_PANEL_NOT_OPEN），无法经焦点面板核查归档历史。"
        )
    elif not has_history and earliest_time is None:
        item_warnings.append("当前未检测到可用历史观测记录（注意区分从未观测与测量值为 0）。")
    if watched and not chart_visible and not has_history:
        item_warnings.append("变量仅处于侧栏 Watch 状态且无图表历史归档。")
    if read_error is not None:
        item_warnings.append(f"实时读取失败：{read_error}")
    return tuple(item_warnings)


def _resolve_read_outcome(
    read_meta: Mapping[str, Any] | None,
    variable_error: str | None,
) -> tuple[bool | None, str | None, Any]:
    """合并 variables.read 读数与 variableErrors，明确区分读取成功、读取失败与未读取。"""
    if variable_error is not None:
        return (False, variable_error, None)
    if read_meta is None:
        return (None, None, None)
    raw_ok = read_meta.get("ok")
    inline_err = _first_non_empty_str(read_meta, ("error", "message"))
    if inline_err is not None:
        inline_err = redact_text(inline_err)
    read_ok = bool(raw_ok) if isinstance(raw_ok, bool) else (inline_err is None)
    val = read_meta.get("value")
    if val is None and "valueText" in read_meta:
        val = read_meta.get("valueText")
    return (read_ok, inline_err, val)


def _assemble_inspected_variable(
    name: str,
    *,
    var_meta: Mapping[str, Any] | None,
    read_meta: Mapping[str, Any] | None,
    variable_error: str | None,
    hist_meta: Mapping[str, Any] | None,
    decl: ChannelDeclaration | None,
    watched: bool,
    chart_visible: bool,
    history_panel_closed: bool,
) -> InspectedVariable:
    """将多源只读信息合并为单条不可变 InspectedVariable。"""
    v_meta = var_meta or {}
    r_meta = read_meta or {}
    h_meta = hist_meta or {}

    value_type = _first_non_empty_str(v_meta, ("type", "value_type", "valueType"))
    if value_type is None:
        value_type = _first_non_empty_str(r_meta, ("type", "value_type", "valueType"))
    address = _first_non_empty_str(v_meta, ("address", "addr"))
    if address is None:
        address = _first_non_empty_str(r_meta, ("address", "addr"))

    read_ok, read_error, current_value = _resolve_read_outcome(read_meta, variable_error)

    earliest = _first_number(
        h_meta,
        ("earliest_available_time", "earliestTime", "firstTimestampMs", "observed_since"),
    )
    latest = _first_number(
        h_meta,
        ("latest_available_time", "latestTime", "lastTimestampMs"),
    )
    sample_count = _first_int(h_meta, ("sample_count", "sampleCount", "rows", "count"))
    has_history = bool(
        (sample_count is not None and sample_count > 0)
        or (earliest is not None)
        or bool(h_meta.get("hasHistory") or h_meta.get("has_history"))
    )
    item_warnings = _build_variable_warnings(
        decl=decl,
        watched=watched,
        chart_visible=chart_visible,
        has_history=has_history,
        earliest_time=earliest,
        read_error=read_error,
        history_panel_closed=history_panel_closed,
    )
    return InspectedVariable(
        variable=name,
        value_type=value_type,
        address=address,
        current_value=current_value,
        read_ok=read_ok,
        read_error=read_error,
        watched=watched,
        chart_visible=chart_visible,
        has_history=has_history,
        earliest_available_time=earliest,
        latest_available_time=latest,
        history_sample_count=sample_count,
        channel_declared=decl is not None,
        channel_alias=None if decl is None else decl.alias,
        quantity=None if decl is None else decl.quantity,
        unit=None if decl is None else decl.unit,
        scale=None if decl is None else decl.scale,
        offset=None if decl is None else decl.offset,
        role="unknown" if decl is None else decl.role,
        confirmation_status="unconfirmed" if decl is None else decl.confirmation_status,
        warnings=item_warnings,
    )


def _read_target_variables(
    client: BridgeRpcClient,
    *,
    read_targets: tuple[str, ...],
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], bool]:
    """执行只读 variables.read 并透传顶层 warnings 与 partial/variableErrors 告警。"""
    if not read_targets:
        return ({}, {}, False)
    read_ok, read_payload, _ = _safe_rpc_call(
        client,
        "variables.read",
        {"variables": list(read_targets)},
        timeout_s=timeout_s,
        invoked=invoked,
        warnings=warnings,
    )
    if not read_ok:
        return ({}, {}, False)
    read_map, read_errors, top_warnings, is_partial = _parse_read_response(read_payload)
    for item_warn in top_warnings:
        warnings.append(f"上游 variables.read 告警：{item_warn}")
    if read_errors:
        failed_list = ", ".join(f"{k} ({v})" for k, v in read_errors.items())
        warnings.append(f"variables.read 部分变量读取失败：{failed_list}")
    return (read_map, read_errors, is_partial)


def _query_bridge_readonly_state(
    client: BridgeRpcClient,
    *,
    requested_names: tuple[str, ...],
    read_values: bool,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """批量调用现有 EmberProbe Bridge 只读方法收集变量、观察、图表、历史、采样与调试会话状态。"""
    cap_ok, cap_payload, _ = _safe_rpc_call(
        client, "capabilities", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    capability: BridgeRealtimeCapability | None = None
    if cap_ok and isinstance(cap_payload, Mapping):
        capability = evaluate_bridge_capabilities({"ok": True, "result": cap_payload})
        if not capability.realtime_supported:
            warnings.append(
                "当前 EmberProbe Bridge 缺少拟议实时订阅方法（"
                + ", ".join(capability.missing_realtime_methods)
                + "），严禁通过反复 CSV 导出伪装实时流，仅支持离线录制或快照分析。"
            )

    listed_vars, list_meta = _fetch_all_listed_variables(
        client, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, watch_payload, _ = _safe_rpc_call(
        client, "watch.list", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, panels_payload, _ = _safe_rpc_call(
        client, "chart.panels.list", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _hist_ok, hist_payload, hist_err_code = _safe_rpc_call(
        client,
        "chart.history.status",
        {},
        timeout_s=timeout_s,
        invoked=invoked,
        warnings=warnings,
        suppress_error_codes=("LIVE_PANEL_NOT_OPEN",),
    )
    history_panel_closed = hist_err_code == "LIVE_PANEL_NOT_OPEN"
    if history_panel_closed:
        warnings.append(
            "当前未打开就绪的焦点 Live Watch 面板（LIVE_PANEL_NOT_OPEN），"
            "无法通过焦点面板查询波形归档历史；独立订阅能力不受图表关闭影响。"
        )
    _, samp_payload, _ = _safe_rpc_call(
        client, "sampling.status", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, debug_payload, _ = _safe_rpc_call(
        client,
        "debug.status",
        {},
        timeout_s=timeout_s,
        invoked=invoked,
        warnings=warnings,
        suppress_error_codes=("METHOD_NOT_FOUND",),
    )

    sidebar_vars, chart_watch_vars, chart_panel_id = _parse_watch_list(watch_payload)
    watched_set = sidebar_vars | chart_watch_vars
    visible_set, panels_meta = _parse_chart_panels(
        panels_payload,
        chart_watch_vars=chart_watch_vars,
        chart_panel_id=chart_panel_id,
    )
    history_map, history_rev, history_meta = _parse_history_status(hist_payload)

    read_targets = requested_names or tuple(listed_vars.keys())
    read_map, read_errors, read_partial = (
        _read_target_variables(
            client,
            read_targets=read_targets,
            timeout_s=timeout_s,
            invoked=invoked,
            warnings=warnings,
        )
        if read_values
        else ({}, {}, False)
    )

    return {
        "connected": cap_ok or bool(listed_vars) or samp_payload is not None,
        "capability": capability,
        "listed_vars": listed_vars,
        "list_meta": list_meta,
        "watched_set": watched_set,
        "visible_set": visible_set,
        "history_map": history_map,
        "history_rev": history_rev,
        "history_panel_closed": history_panel_closed,
        "history_err_code": hist_err_code,
        "panels_meta": panels_meta,
        "history_meta": history_meta,
        "sampling_payload": samp_payload if isinstance(samp_payload, Mapping) else {},
        "debug_payload": debug_payload if isinstance(debug_payload, Mapping) else {},
        "read_map": read_map,
        "read_errors": read_errors,
        "read_partial": read_partial,
    }


def _append_unique(target: list[str], source: Sequence[str]) -> None:
    """按原顺序将未出现的变量名追加至列表。"""
    for name in source:
        if name not in target:
            target.append(name)


def _collect_target_variable_names(
    requested: tuple[str, ...],
    listed_vars: Mapping[str, Any],
    watched_set: set[str],
    visible_set: set[str],
    history_map: Mapping[str, Any],
    read_errors: Mapping[str, str],
    decl_by_var: Mapping[str, ChannelDeclaration],
) -> list[str]:
    """按调用请求或全量去重汇总需要输出查验结果的变量路径列表。"""
    if requested:
        return list(dict.fromkeys(requested))
    ordered: list[str] = []
    sources = (
        list(decl_by_var.keys()),
        list(listed_vars.keys()),
        sorted(watched_set),
        sorted(visible_set),
        list(history_map.keys()),
        list(read_errors.keys()),
    )
    for source in sources:
        _append_unique(ordered, source)
    return ordered


def _query_bridge_if_available(
    client: BridgeRpcClient | None,
    *,
    should_close: bool,
    requested_names: tuple[str, ...],
    read_values: bool,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """在存在可用客户端时执行只读查验并在结束后按需关闭连接。"""
    if client is None:
        return {
            "connected": False,
            "capability": None,
            "listed_vars": {},
            "list_meta": {},
            "watched_set": set(),
            "visible_set": set(),
            "history_map": {},
            "history_rev": None,
            "history_panel_closed": False,
            "history_err_code": None,
            "panels_meta": {},
            "history_meta": {},
            "sampling_payload": {},
            "debug_payload": {},
            "read_map": {},
            "read_errors": {},
            "read_partial": False,
        }
    try:
        return _query_bridge_readonly_state(
            client,
            requested_names=requested_names,
            read_values=read_values,
            timeout_s=timeout_s,
            invoked=invoked,
            warnings=warnings,
        )
    finally:
        if should_close:
            client.close()


def _attach_inspection_details(
    details: dict[str, object],
    bridge_state: Mapping[str, Any],
    sampling_meta: Mapping[str, object],
    debug_meta: Mapping[str, object],
) -> None:
    """将分页、图表、历史、采样、调试会话与部分读取错误元数据写入报告 details。"""
    if bridge_state["list_meta"]:
        details["variables_list"] = bridge_state["list_meta"]
    if bridge_state["panels_meta"]:
        details["chart_panels"] = bridge_state["panels_meta"]
    if bridge_state["history_meta"]:
        details["chart_history"] = bridge_state["history_meta"]
    if bridge_state["history_err_code"]:
        details["history_status_error"] = bridge_state["history_err_code"]
    if sampling_meta:
        details["sampling_status"] = dict(sampling_meta)
    if debug_meta:
        details["debug_status"] = dict(debug_meta)
    if bridge_state["read_partial"]:
        details["read_partial"] = True
        details["variable_errors"] = dict(bridge_state["read_errors"])


def inspect_workspace_variables(
    workspace: Path | str,
    *,
    variables: Sequence[str] | None = None,
    read_values: bool = True,
    rpc_client: BridgeRpcClient | None = None,
    descriptor: BridgeDescriptor | None = None,
    probe: EmberProbeBridgeProbe | None = None,
    instance: str | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
) -> VariableInspectionReport:
    """在授权工程内只读查验变量、采样状态、调试会话、历史边界与 channels.toml 物理声明。"""
    resolved_ws, project_name = validate_authorized_project(workspace)
    requested = tuple(
        item.strip() for item in (variables or ()) if isinstance(item, str) and item.strip()
    )
    warnings: list[str] = []
    invoked: list[str] = []
    _cmap, decl_by_var = _load_project_channel_map(resolved_ws, warnings)

    client, should_close, source_ref, details = _resolve_rpc_client(
        resolved_ws,
        rpc_client=rpc_client,
        descriptor=descriptor,
        probe=probe,
        instance=instance,
        timeout_s=timeout_s,
        warnings=warnings,
    )
    bridge_state = _query_bridge_if_available(
        client,
        should_close=should_close,
        requested_names=requested,
        read_values=read_values,
        timeout_s=timeout_s,
        invoked=invoked,
        warnings=warnings,
    )

    sampling_active, sampling_meta = _parse_sampling_status(bridge_state["sampling_payload"])
    active_session_id, debug_meta = _parse_debug_status(bridge_state["debug_payload"])
    _attach_inspection_details(details, bridge_state, sampling_meta, debug_meta)

    target_names = _collect_target_variable_names(
        requested,
        bridge_state["listed_vars"],
        bridge_state["watched_set"],
        bridge_state["visible_set"],
        bridge_state["history_map"],
        bridge_state["read_errors"],
        decl_by_var,
    )
    inspected_items = tuple(
        _assemble_inspected_variable(
            name,
            var_meta=bridge_state["listed_vars"].get(name),
            read_meta=bridge_state["read_map"].get(name),
            variable_error=bridge_state["read_errors"].get(name),
            hist_meta=bridge_state["history_map"].get(name),
            decl=decl_by_var.get(name),
            watched=name in bridge_state["watched_set"],
            chart_visible=name in bridge_state["visible_set"],
            history_panel_closed=bool(bridge_state["history_panel_closed"]),
        )
        for name in target_names
    )

    capability: BridgeRealtimeCapability | None = bridge_state["capability"]
    realtime_capable = bool(capability is not None and capability.realtime_supported)

    conn_text = "已连接 Bridge" if bridge_state["connected"] else "离线/未连接 Bridge"
    rt_text = "支持实时增量订阅" if realtime_capable else "无实时增量订阅接口"
    summary = (
        f"变量只读查验完成（{conn_text}，{rt_text}）："
        f"共查验 {len(inspected_items)} 个变量，告警 {len(warnings)} 条。"
    )
    return VariableInspectionReport(
        workspace=resolved_ws,
        project_name=project_name,
        inspected_at=_utc_now_iso(),
        bridge_connected=bool(bridge_state["connected"]),
        bridge_source_ref=source_ref,
        realtime_capable=realtime_capable,
        capability=capability,
        sampling_active=sampling_active,
        active_session_id=active_session_id,
        firmware=None,
        history_revision=bridge_state["history_rev"],
        invoked_readonly_methods=tuple(invoked),
        hardware_write_attempted=False,
        variables=inspected_items,
        warnings=tuple(warnings),
        summary=summary,
        details=details,
    )
