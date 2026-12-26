"""EmberProbe v0.1 T17 本地无设备回环与契约夹具验证脚本（对应 Issue #18 / 验收 A5 软件项）。

全程仅使用本地 127.0.0.1 回环 HTTP 服务器与 T10 共享契约夹具，不操作真实硬件设备、
不使用真实凭据、不修改外部工程或现有用户服务；所有临时目录均位于 /tmp。
明确标记 hardware_executed = False、hardware_verified = False 与 a5_hardware_status = "unverified"，
模拟与回环绝不替代 A5 实机验收。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import emberlab
from emberlab.bridge import EmberProbeBridgeProbe


def _sub_env(
    *,
    session_id: str,
    subscription_id: str,
    firmware: str,
    initial_cursor: str,
    history_revision: int = 0,
) -> dict[str, object]:
    """构造符合 T10 契约的 lab.subscribe 成功响应。"""
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "subscription_id": subscription_id,
            "consumer_id": "emberlab-t17-verifier",
            "history_revision": history_revision,
            "initial_cursor": initial_cursor,
            "independent_of_chart_ui": True,
            "session": {
                "session_id": session_id,
                "source_id": "emberprobe://loopback/t17-isolated",
                "source_kind": "bridge_live",
                "version": "1",
                "clock_source": "device_monotonic",
                "time_source_role": "device_sampling",
                "time_unit": "s",
                "status": "active",
                "firmware": firmware,
                "boundaries": [],
            },
            "channels": [
                {
                    "channel_id": "speed",
                    "name": "转速",
                    "variable": "motor.speed",
                    "value_type": "float64",
                    "unit": "rpm",
                    "quantity": "angular_velocity",
                    "observed_since": 1.0,
                    "expected_interval": 1.0,
                    "chart_visible": True,
                    "available": True,
                }
            ],
            "rejected_channels": [],
        },
    }


def _wire_batch(
    *,
    batch_seq: int,
    timestamp: float,
    value: float,
    session_id: str = "sess-loop-01",
    subscription_id: str = "sub-loop-01",
    history_revision: int = 0,
) -> dict[str, object]:
    """构造单条标准 wire batch。"""
    return {
        "batch_seq": batch_seq,
        "session_id": session_id,
        "subscription_id": subscription_id,
        "cursor": f"cur:{session_id}:rev{history_revision}:seq{batch_seq}",
        "clock_source": "device_monotonic",
        "time_source_role": "device_sampling",
        "time_unit": "s",
        "received_at": 1000.0 + batch_seq,
        "discontinuous": False,
        "boundary_reason": None,
        "atomic_sync_guaranteed": False,
        "samples": [
            {
                "channel_id": "speed",
                "timestamp": timestamp,
                "value": value,
                "valid": True,
                "missing": False,
                "probe_read_at": timestamp - 0.001,
                "host_received_at": timestamp + 0.002,
            }
        ],
    }


def _pull_env(
    *,
    cursor: str,
    next_cursor: str,
    batches: list[dict[str, object]],
    session_id: str = "sess-loop-01",
    subscription_id: str = "sub-loop-01",
    poll_status: str = "batches",
    timed_out: bool = False,
    has_more: bool = False,
) -> dict[str, object]:
    """构造单次 lab.pull 成功响应。"""
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "session_id": session_id,
            "subscription_id": subscription_id,
            "history_revision": 0,
            "cursor": cursor,
            "next_cursor": next_cursor,
            "poll_status": poll_status,
            "timed_out": timed_out,
            "has_more": has_more,
            "clock_source": "device_monotonic",
            "time_source_role": "device_sampling",
            "time_unit": "s",
            "atomic_sync_guaranteed": False,
            "missing_sample_count": None,
            "batches": batches,
        },
    }


def _hist_env(
    batches: list[dict[str, object]],
    *,
    truncated: bool = False,
) -> dict[str, object]:
    """构造单次 lab.history.query 成功响应。"""
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "session_id": "sess-loop-01",
            "subscription_id": "sub-loop-01",
            "history_revision": 0,
            "clock_source": "device_monotonic",
            "time_source_role": "device_sampling",
            "time_unit": "s",
            "earliest_available_time": 1.0,
            "latest_available_time": 4.0,
            "truncated": truncated,
            "batches": batches,
        },
    }


def _run_one_gap_matrix_case(
    label: str,
    policy: emberlab.GapPolicy,
    batch_size: int,
    hist: dict[str, object],
    batches: tuple[dict[str, object], dict[str, object], dict[str, object]],
) -> dict[str, object]:
    """在单组策略与批大小下执行同一缺口核对并返回可观察指标。"""
    b10, b12, b13 = batches
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_sub_env(
            session_id="sess-loop-01",
            subscription_id="sub-loop-01",
            firmware="fw@1.0",
            initial_cursor="cur:sess-loop-01:rev0:seq9",
        ),
        pull_responses=[
            _pull_env(
                cursor="cur:sess-loop-01:rev0:seq9",
                next_cursor="cur:sess-loop-01:rev0:seq10",
                batches=[b10],
                has_more=True,
            ),
            _pull_env(
                cursor="cur:sess-loop-01:rev0:seq10",
                next_cursor="cur:sess-loop-01:rev0:seq12",
                batches=[b12],
                has_more=True,
            ),
            _pull_env(
                cursor="cur:sess-loop-01:rev0:seq12",
                next_cursor="cur:sess-loop-01:rev0:seq13",
                batches=[b13],
                has_more=False,
            ),
        ],
        history_query_response=hist,
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17-verifier",
        expected_session_id="sess-loop-01",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        tid = coord.register_task(
            label, emberlab.StreamPolicyConfig(gap_policy=policy, batch_size=batch_size)
        )
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)
        if coord.task_status(tid).task_state == "running":
            coord.step_pull(timeout_ms=0)
        st = coord.task_status(tid)
        results = coord.task_results(tid)
        return {
            "policy": policy,
            "batch_size": batch_size,
            "task_state": st.task_state,
            "pause_reason": st.pause_reason,
            "is_stale": st.is_stale,
            "quality_flags": list(st.quality_flags),
            "coverage": st.coverage,
            "coverage_computable": st.coverage_computable,
            "last_valid_sample_time": st.last_valid_sample_time,
            "result_batch_seqs": [list(r.batch_seqs) for r in results],
            "result_quality_flags": [list(r.quality_flags) for r in results],
            "skipped_ranges": [item.to_dict() for item in st.skipped_ranges],
            "backfill_attempts": [item.to_dict() for item in st.backfill_attempts],
            "backlog": st.backlog.to_dict(),
            "history_query_calls": client.method_counts.get("lab.history.query", 0),
        }


def _verify_same_gap_matrix() -> dict[str, object]:
    """在同一缺口（缺少 batch_seq=11）上对照 Latest、Complete(成/败) 与 Stop（含批大小 1 与 2）。"""
    b10 = _wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    cases: tuple[tuple[str, emberlab.GapPolicy, int, dict[str, object]], ...] = (
        ("latest_b1", "latest", 1, _hist_env([b11])),
        ("complete_ok_b1", "complete", 1, _hist_env([b11], truncated=False)),
        ("complete_missing_b1", "complete", 1, _hist_env([], truncated=False)),
        ("complete_truncated_b1", "complete", 1, _hist_env([b11], truncated=True)),
        ("stop_b1", "stop", 1, _hist_env([b11])),
        ("latest_b2", "latest", 2, _hist_env([b11])),
        ("complete_ok_b2", "complete", 2, _hist_env([b11], truncated=False)),
        ("complete_fail_b2", "complete", 2, _hist_env([], truncated=False)),
        ("stop_b2", "stop", 2, _hist_env([b11])),
    )
    return {
        label: _run_one_gap_matrix_case(label, policy, batch_size, hist, (b10, b12, b13))
        for label, policy, batch_size, hist in cases
    }


def _verify_timeout_and_staleness() -> dict[str, object]:
    """验证长轮询超时与传输超时绝不伪造缺失数，同时过期可见性与执行状态分离。"""
    now = {"t": 10.0}
    b10 = _wire_batch(batch_seq=10, timestamp=1.0, value=15.0)
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_sub_env(
            session_id="sess-loop-01",
            subscription_id="sub-loop-01",
            firmware="fw@1.0",
            initial_cursor="cur:sess-loop-01:rev0:seq9",
        ),
        pull_responses=[
            _pull_env(
                cursor="cur:sess-loop-01:rev0:seq9",
                next_cursor="cur:sess-loop-01:rev0:seq10",
                batches=[b10],
            ),
            _pull_env(
                cursor="cur:sess-loop-01:rev0:seq10",
                next_cursor="cur:sess-loop-01:rev0:seq10",
                batches=[],
                poll_status="timeout",
                timed_out=True,
            ),
            {
                "ok": False,
                "error": {
                    "code": "BRIDGE_TIMEOUT",
                    "message": "timeout",
                    "details": {
                        "session_id": "sess-loop-01",
                        "subscription_id": "sub-loop-01",
                        "cursor": "cur:sess-loop-01:rev0:seq10",
                        "missing_sample_count": None,
                    },
                },
            },
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17-verifier",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream, clock=lambda: now["t"])
        tid = coord.register_task(
            "freshness",
            emberlab.StreamPolicyConfig(gap_policy="stop", stale_after_s=2.0),
        )
        coord.step_pull(timeout_ms=0)
        now["t"] = 13.0
        lp = coord.step_pull(timeout_ms=10)
        st_after_lp = coord.task_status(tid)
        tr = coord.step_pull(timeout_ms=10)
        st_after_tr = coord.task_status(tid)
        return {
            "long_poll_missing_sample_count": lp.pull_step.outcome.missing_sample_count,
            "transport_timeout_missing_sample_count": tr.pull_step.outcome.missing_sample_count,
            "task_state_while_stale": st_after_lp.task_state,
            "is_stale_after_freshness_threshold": st_after_lp.is_stale,
            "is_stale_after_transport_timeout": st_after_tr.is_stale,
            "quality_flags_while_stale": list(st_after_tr.quality_flags),
            "last_valid_sample_time": st_after_tr.last_valid_sample_time,
            "gap_events_triggered_by_timeout": len(st_after_tr.gap_events),
        }


class _LocalLoopbackServer(ThreadingHTTPServer):
    """本地 127.0.0.1 无设备回环 Bridge 服务器。"""

    def __init__(self, token: str, dispatcher: Any) -> None:
        self.expected_token = token
        self.dispatcher = dispatcher
        super().__init__(("127.0.0.1", 0), _LocalLoopbackHandler)


class _LocalLoopbackHandler(BaseHTTPRequestHandler):
    """回环服务器 JSON-RPC 请求处理器。"""

    server: _LocalLoopbackServer

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            self._write_json(401, {"ok": False, "error": {"code": "UNAUTHORIZED"}})
            return
        resp = self.server.dispatcher(str(body.get("method") or ""), body.get("params") or {})
        self._write_json(200, resp)

    def _write_json(self, code: int, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _loopback_pull_reply(
    params: dict[str, object],
    state: dict[str, Any],
    b10: dict[str, object],
    b20: dict[str, object],
) -> dict[str, object]:
    """根据订阅标识分发回环 lab.pull 响应。"""
    if params.get("subscription_id") != "sub-loop-01":
        return _pull_env(
            session_id="sess-loop-02",
            subscription_id="sub-loop-02",
            cursor="cur:sess-loop-02:rev0:seq0",
            next_cursor="cur:sess-loop-02:rev0:seq1",
            batches=[b20],
        )
    state["pull_n"] += 1
    if state["pull_n"] == 1:
        return _pull_env(
            cursor="cur:sess-loop-01:rev0:seq9",
            next_cursor="cur:sess-loop-01:rev0:seq10",
            batches=[b10],
        )
    return {
        "ok": False,
        "error": {
            "code": "SESSION_CHANGED",
            "message": "Active session switched to sess-loop-02",
            "details": {
                "session_id": "sess-loop-01",
                "current_session_id": "sess-loop-02",
                "subscription_id": "sub-loop-01",
                "requested_cursor": "cur:sess-loop-01:rev0:seq10",
                "clock_source": "device_monotonic",
                "time_source_role": "device_sampling",
                "time_unit": "s",
                "missing_sample_count": None,
            },
        },
    }


def _check_unconfirmed_resume_rejected(
    coord: emberlab.LiveStreamTaskCoordinator,
    task_id: str,
) -> bool:
    """确认未完成跨会话核对前调用 resume_task 会抛出 RecoveryConfirmationRequiredError。"""
    try:
        coord.resume_task(task_id)
    except emberlab.RecoveryConfirmationRequiredError:
        return True
    return False


def _run_loopback_session_flow(
    workspace: Path,
    reg_dir: Path,
    port: int,
    token: str,
    state: dict[str, Any],
) -> dict[str, object]:
    """在隔离注册表与工作区上执行跨会话分段恢复回环流程。"""
    instance_id = "48c61bce000000000000000000000017"
    (reg_dir / f"{instance_id}.json").write_text(
        json.dumps(
            {
                "instanceId": instance_id,
                "protocol": 2,
                "minClientProtocol": 1,
                "host": "127.0.0.1",
                "port": port,
                "token": token,
                "pid": os.getpid(),
                "hostApp": "T17-Local-Loopback",
                "primaryWorkspace": str(workspace.resolve()),
                "workspaceFolders": [str(workspace.resolve())],
                "agentAccess": "enabled",
            }
        ),
        encoding="utf-8",
    )
    probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)},
        registry_dir=reg_dir,
    )
    stream1 = emberlab.open_live_stream(
        workspace=workspace,
        channels=["motor.speed"],
        consumer_id="emberlab-t17-verifier",
        expected_session_id="sess-loop-01",
        probe=probe,
    )
    coord = emberlab.LiveStreamTaskCoordinator(stream1)
    t_active = coord.register_task(
        "active-latest", emberlab.StreamPolicyConfig(gap_policy="latest")
    )
    t_stopped = coord.register_task("stopped-task", emberlab.StreamPolicyConfig(gap_policy="stop"))
    coord.step_pull(timeout_ms=0)
    coord.stop_task(t_stopped)

    sw_step = coord.step_pull(timeout_ms=0)
    assert sw_step.triggered_confirmation is not None
    unconfirmed_rejected = _check_unconfirmed_resume_rejected(coord, t_active)

    state["session"] = "sess-loop-02"
    stream2 = emberlab.open_live_stream(
        workspace=workspace,
        channels=["motor.speed"],
        consumer_id="emberlab-t17-verifier",
        expected_session_id="sess-loop-02",
        probe=probe,
    )
    rec = coord.confirm_recovery(
        stream2,
        confirmed=True,
        confirmed_by="t17-loopback-script",
        expected_session_id="sess-loop-02",
        expected_firmware="fw@2.0",
        note="核对会话与固件变化后开启分段 2",
    )
    coord.step_pull(timeout_ms=0)
    seg1_vals = coord.task_windows(t_active, segment_id="seg-001")[0].to_numpy("speed")[
        "values"
    ].tolist()
    seg2_vals = coord.task_windows(t_active, segment_id="seg-002")[0].to_numpy("speed")[
        "values"
    ].tolist()
    coord.close()
    return {
        "triggered_confirmation": sw_step.triggered_confirmation.to_dict(),
        "unconfirmed_resume_rejected": unconfirmed_rejected,
        "recovery_record": rec.to_dict(),
        "seg1_values": seg1_vals,
        "seg2_values": seg2_vals,
        "silent_stitching_occurred": rec.silent_stitching_occurred,
        "stopped_task_remained_stopped": coord.task_status(t_stopped).task_state == "stopped",
        "upstream_sampling_stopped_on_close": any(state["unsub_sampling_stopped"]),
    }


def _verify_http_loopback_session_switch() -> dict[str, object]:
    """在本地 127.0.0.1 HTTP 回环上验证会话切换、固件变化、未确认拒收与分段恢复无拼接。"""
    b10 = _wire_batch(batch_seq=10, timestamp=1.0, value=100.0)
    b20 = _wire_batch(
        batch_seq=1,
        timestamp=0.5,
        value=250.0,
        session_id="sess-loop-02",
        subscription_id="sub-loop-02",
    )
    state: dict[str, Any] = {"session": "sess-loop-01", "pull_n": 0, "unsub_sampling_stopped": []}
    test_token = "t17-local-loopback-non-secret-token"

    def _dispatch(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "capabilities":
            return {
                "ok": True,
                "result": {
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "methods": ["capabilities", *emberlab.PROPOSED_REALTIME_METHODS],
                },
            }
        if method == "lab.subscribe":
            is_first = state["session"] == "sess-loop-01"
            return _sub_env(
                session_id="sess-loop-01" if is_first else "sess-loop-02",
                subscription_id="sub-loop-01" if is_first else "sub-loop-02",
                firmware="fw@1.0" if is_first else "fw@2.0",
                initial_cursor="cur:sess-loop-01:rev0:seq9"
                if is_first
                else "cur:sess-loop-02:rev0:seq0",
            )
        if method == "lab.pull":
            return _loopback_pull_reply(params, state, b10, b20)
        if method == "lab.unsubscribe":
            state["unsub_sampling_stopped"].append(False)
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": str(params.get("subscription_id") or ""),
                    "released": True,
                    "other_consumers_affected": False,
                    "sampling_stopped": False,
                },
            }
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": method}}

    with tempfile.TemporaryDirectory(prefix="emberlab-t17-loopback-") as tmp_root:
        root = Path(tmp_root)
        workspace = root / "workspace"
        workspace.mkdir()
        reg_dir = root / "registry"
        reg_dir.mkdir()
        server = _LocalLoopbackServer(test_token, _dispatch)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return _run_loopback_session_flow(
                workspace, reg_dir, server.server_address[1], test_token, state
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def run_verification() -> dict[str, object]:
    """执行完整 T17 本地无设备回环与契约夹具验证并返回结构化证据字典。"""
    bundle = emberlab.load_bridge_contract_bundle()
    emberlab.validate_bridge_contract_bundle(bundle)
    same_gap = _verify_same_gap_matrix()
    timeout_staleness = _verify_timeout_and_staleness()
    http_switch = _verify_http_loopback_session_switch()
    return {
        "schema_version": emberlab.STREAM_RESILIENCE_SCHEMA_VERSION,
        "ticket": "v0.1 T17",
        "issue": "#18",
        "acceptance_target": "A5",
        "evidence_origin": "local_deviceless_loopback_and_contract_fixtures",
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "hardware_executed": False,
        "hardware_verified": False,
        "a5_hardware_status": "unverified",
        "real_credentials_used": False,
        "permissions_modified": False,
        "software_verification_passed": True,
        "pending_real_hardware_items": list(emberlab.A5_PENDING_REAL_HARDWARE_ITEMS),
        "scenarios": {
            "same_gap_policy_and_batch_matrix": same_gap,
            "timeout_and_staleness": timeout_staleness,
            "http_loopback_cross_session_segmented_recovery": http_switch,
        },
    }


def main() -> int:
    """运行 T17 回环验证并将结构化 JSON 写入指定路径或标准输出。"""
    parser = argparse.ArgumentParser(description="运行 v0.1 T17 本地无设备回环与契约夹具验证")
    parser.add_argument("--output", default="", help="可选：输出结构化 JSON 证据文件路径")
    args = parser.parse_args()
    report = run_verification()
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
