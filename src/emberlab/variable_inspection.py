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
from emberlab.kernel_backend import validate_authorized_project
from emberlab.live_stream import BridgeRpcClient, HttpBridgeRpcClient

VARIABLE_INSPECTION_SCHEMA_VERSION = 1

READONLY_BRIDGE_METHODS: tuple[str, ...] = (
    "capabilities",
    "variables.list",
    "variables.read",
    "watch.list",
    "chart.panels.list",
    "chart.history.status",
    "sampling.status",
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
        return _first_non_empty_str(item, ("variable", "path", "name", "symbol", "channel_id"))
    return None


def _extract_result_payload(envelope: Mapping[str, object]) -> tuple[bool, Any, str | None]:
    """解析 Bridge RPC 响应信封，返回 (是否成功, result 载荷, 错误描述)。"""
    if envelope.get("ok") is True:
        return (True, envelope.get("result"), None)
    err = envelope.get("error")
    if isinstance(err, Mapping):
        code = str(err.get("code") or "BRIDGE_ERROR")
        msg = str(err.get("message") or "调用失败")
        return (False, None, f"{code}: {msg}")
    return (False, None, "Bridge 返回未知错误格式")


def _safe_rpc_call(
    client: BridgeRpcClient,
    method: str,
    params: Mapping[str, object] | None,
    *,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
) -> tuple[bool, Any]:
    """调用单个只读 Bridge 方法并记录调用轨迹与降级提示。"""
    if method not in READONLY_BRIDGE_METHODS:
        raise ValueError(f"变量查验仅允许调用只读方法，拒绝方法：{method}")
    invoked.append(method)
    try:
        envelope = client.call(method, params or {}, timeout_s=timeout_s)
    except Exception as exc:
        warnings.append(f"只读方法 {method} 调用异常：{exc}")
        return (False, None)
    ok, result, err_text = _extract_result_payload(envelope)
    if not ok:
        warnings.append(f"只读方法 {method} 不可用或返回错误（{err_text}）")
        return (False, None)
    return (True, result)


def _parse_variables_list(payload: Any) -> dict[str, dict[str, Any]]:
    """解析 variables.list 返回的可查询变量元数据表。"""
    raw_items: Any = payload
    if isinstance(payload, Mapping):
        raw_items = (
            payload.get("variables")
            or payload.get("items")
            or payload.get("symbols")
            or []
        )
    if not isinstance(raw_items, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw_items:
        name = _extract_variable_name(entry)
        if name is None:
            continue
        meta = dict(entry) if isinstance(entry, Mapping) else {"variable": name}
        indexed[name] = meta
    return indexed


def _extract_list_by_keys(payload: Any, list_keys: tuple[str, ...]) -> list[Any]:
    """从列表或映射的候选键中提取列表字段。"""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, Mapping):
        return []
    for key in list_keys:
        if key in payload and isinstance(payload[key], list):
            return list(payload[key])
    return []


def _parse_name_set(payload: Any, list_keys: tuple[str, ...]) -> set[str]:
    """解析包含变量名列表的响应结构为集合。"""
    raw_items = _extract_list_by_keys(payload, list_keys)
    names: set[str] = set()
    for item in raw_items:
        name = _extract_variable_name(item)
        if name is not None:
            names.add(name)
    return names


def _add_extracted_names(raw: object, target: set[str]) -> None:
    """将列表中的变量标识提取并并入目标集合。"""
    if not isinstance(raw, list):
        return
    for entry in raw:
        name = _extract_variable_name(entry)
        if name is not None:
            target.add(name)


def _collect_panel_variables(panel: object, target: set[str]) -> None:
    """从单个图表面板条目中提取可见通道对应的变量路径。"""
    if not isinstance(panel, Mapping):
        return
    for key in ("channels", "series", "variables", "items"):
        _add_extracted_names(panel.get(key), target)


def _parse_chart_panels(payload: Any) -> set[str]:
    """解析 chart.panels.list 响应，汇总当前图表已显示的变量集合。"""
    panels: Any = payload.get("panels", []) if isinstance(payload, Mapping) else payload
    if not isinstance(panels, list):
        return set()
    visible: set[str] = set()
    for panel in panels:
        _collect_panel_variables(panel, visible)
    return visible


def _parse_history_status(payload: Any) -> tuple[dict[str, dict[str, Any]], int | None]:
    """解析 chart.history.status 响应，返回各变量历史观测摘要及历史代次。"""
    if not isinstance(payload, Mapping):
        return ({}, None)
    revision = _first_int(payload, ("history_revision", "historyRevision"))
    raw_items = payload.get("series") or payload.get("channels") or payload.get("variables") or []
    if not isinstance(raw_items, list):
        return ({}, revision)
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        name = _extract_variable_name(entry)
        if name is not None:
            indexed[name] = dict(entry)
    return (indexed, revision)


def _parse_read_values(payload: Any) -> dict[str, dict[str, Any]]:
    """解析 variables.read 响应，统一为变量路径到读数详情的映射。"""
    if isinstance(payload, list):
        return _parse_variables_list(payload)
    if not isinstance(payload, Mapping):
        return {}
    raw_list = payload.get("readings") or payload.get("items")
    if isinstance(raw_list, list):
        return _parse_variables_list(raw_list)
    raw_map = payload.get("values")
    if isinstance(raw_map, Mapping):
        return {
            str(k): (dict(v) if isinstance(v, Mapping) else {"value": v, "ok": True})
            for k, v in raw_map.items()
        }
    return {}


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
            "details": dict(self.details),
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
) -> tuple[str, ...]:
    """为单个变量生成明确的单位、确认状态、观测历史与读数告警。"""
    item_warnings: list[str] = []
    if decl is None or decl.unit is None:
        item_warnings.append("未在 channels.toml 登记物理单位，严禁凭变量名猜测单位。")
    if decl is not None and decl.confirmation_status != "confirmed":
        item_warnings.append(
            f"channels.toml 声明状态为 {decl.confirmation_status}，物理换算尚未人工确认。"
        )
    if not has_history and earliest_time is None:
        item_warnings.append("当前未检测到可用历史观测记录（注意区分从未观测与测量值为 0）。")
    if watched and not chart_visible and not has_history:
        item_warnings.append("变量仅处于侧栏 Watch 状态且无图表历史归档。")
    if read_error is not None:
        item_warnings.append(f"实时读取失败：{read_error}")
    return tuple(item_warnings)


def _assemble_inspected_variable(
    name: str,
    *,
    var_meta: Mapping[str, Any] | None,
    read_meta: Mapping[str, Any] | None,
    hist_meta: Mapping[str, Any] | None,
    decl: ChannelDeclaration | None,
    watched: bool,
    chart_visible: bool,
) -> InspectedVariable:
    """将多源只读信息合并为单条不可变 InspectedVariable。"""
    v_meta = var_meta or {}
    r_meta = read_meta or {}
    h_meta = hist_meta or {}

    value_type = _first_non_empty_str(v_meta, ("value_type", "valueType", "type"))
    address = _first_non_empty_str(v_meta, ("address", "addr"))

    read_ok: bool | None = None
    read_error: str | None = None
    current_value: Any = None
    if read_meta is not None:
        raw_ok = r_meta.get("ok")
        read_error = _first_non_empty_str(r_meta, ("error", "message"))
        read_ok = bool(raw_ok) if isinstance(raw_ok, bool) else (read_error is None)
        current_value = r_meta.get("value")

    earliest = _first_number(
        h_meta,
        ("earliest_available_time", "earliestTime", "observed_since", "observedSince"),
    )
    latest = _first_number(h_meta, ("latest_available_time", "latestTime"))
    sample_count = _first_int(h_meta, ("sample_count", "sampleCount", "count"))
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


def _query_bridge_readonly_state(
    client: BridgeRpcClient,
    *,
    requested_names: tuple[str, ...],
    read_values: bool,
    timeout_s: float,
    invoked: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """批量调用现有 EmberProbe Bridge 只读方法收集变量、观察、图表、历史与采样状态。"""
    cap_ok, cap_payload = _safe_rpc_call(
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

    _, var_list_payload = _safe_rpc_call(
        client, "variables.list", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, watch_payload = _safe_rpc_call(
        client, "watch.list", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, panels_payload = _safe_rpc_call(
        client, "chart.panels.list", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, hist_payload = _safe_rpc_call(
        client, "chart.history.status", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )
    _, samp_payload = _safe_rpc_call(
        client, "sampling.status", {}, timeout_s=timeout_s, invoked=invoked, warnings=warnings
    )

    listed_vars = _parse_variables_list(var_list_payload)
    watched_set = _parse_name_set(watch_payload, ("items", "watches", "variables"))
    visible_set = _parse_chart_panels(panels_payload)
    history_map, history_rev = _parse_history_status(hist_payload)

    read_targets = requested_names or tuple(listed_vars.keys())
    read_map: dict[str, dict[str, Any]] = {}
    if read_values and read_targets:
        read_ok, read_payload = _safe_rpc_call(
            client,
            "variables.read",
            {"variables": list(read_targets)},
            timeout_s=timeout_s,
            invoked=invoked,
            warnings=warnings,
        )
        if read_ok:
            read_map = _parse_read_values(read_payload)

    return {
        "connected": cap_ok or bool(listed_vars) or samp_payload is not None,
        "capability": capability,
        "listed_vars": listed_vars,
        "watched_set": watched_set,
        "visible_set": visible_set,
        "history_map": history_map,
        "history_rev": history_rev,
        "sampling_payload": samp_payload if isinstance(samp_payload, Mapping) else {},
        "read_map": read_map,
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
            "watched_set": set(),
            "visible_set": set(),
            "history_map": {},
            "history_rev": None,
            "sampling_payload": {},
            "read_map": {},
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
    """在授权工程内只读查验变量、采样状态、历史边界与 channels.toml 物理声明。"""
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

    target_names = _collect_target_variable_names(
        requested,
        bridge_state["listed_vars"],
        bridge_state["watched_set"],
        bridge_state["visible_set"],
        bridge_state["history_map"],
        decl_by_var,
    )
    inspected_items = tuple(
        _assemble_inspected_variable(
            name,
            var_meta=bridge_state["listed_vars"].get(name),
            read_meta=bridge_state["read_map"].get(name),
            hist_meta=bridge_state["history_map"].get(name),
            decl=decl_by_var.get(name),
            watched=name in bridge_state["watched_set"],
            chart_visible=name in bridge_state["visible_set"],
        )
        for name in target_names
    )

    samp = bridge_state["sampling_payload"]
    raw_active = samp.get("running") if "running" in samp else samp.get("active")
    sampling_active = bool(raw_active) if isinstance(raw_active, bool) else None
    active_session_id = _first_non_empty_str(samp, ("session_id", "sessionId"))
    firmware = _first_non_empty_str(samp, ("firmware", "firmwareVersion", "elfHash"))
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
        firmware=firmware,
        history_revision=bridge_state["history_rev"],
        invoked_readonly_methods=tuple(invoked),
        hardware_write_attempted=False,
        variables=inspected_items,
        warnings=tuple(warnings),
        summary=summary,
        details=details,
    )
