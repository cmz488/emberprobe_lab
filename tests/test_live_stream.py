"""v0.1 T12 实时契约源增量拉取、总缓存预算、冻结窗口隔离与失败诊断测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
import pytest

import emberlab
from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.window import thaw_value

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_t11_verifier() -> ModuleType:
    """动态加载 T11 回环宿主辅助模块，避免在测试中硬编码任何本地副本路径。"""
    script_path = REPO_ROOT / "scripts" / "verify_upstream_t11.py"
    spec = importlib.util.spec_from_file_location("verify_upstream_t11_for_t12", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_subscribe_envelope(
    *,
    session_id: str = "sess-live-01",
    subscription_id: str = "sub-live-01",
    consumer_id: str = "emberlab-test",
    clock_source: str = "device_monotonic",
    time_source_role: str = "device_sampling",
    time_unit: str = "s",
    channels: list[dict[str, object]] | None = None,
    initial_cursor: str = "cur:sess-live-01:rev0:seq0",
) -> dict[str, object]:
    """构造符合 T10 共享契约的 lab.subscribe 成功响应。"""
    default_channels = channels or [
        {
            "channel_id": "signal",
            "name": "测试信号",
            "variable": "demo.signal",
            "value_type": "float64",
            "unit": "V",
            "quantity": "voltage",
            "observed_since": 0.0,
            "expected_interval": 1.0,
            "chart_visible": True,
            "available": True,
        }
    ]
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "subscription_id": subscription_id,
            "consumer_id": consumer_id,
            "history_revision": 0,
            "initial_cursor": initial_cursor,
            "independent_of_chart_ui": True,
            "session": {
                "session_id": session_id,
                "source_id": "emberprobe://contract/live-test",
                "source_kind": "bridge_live",
                "version": "1",
                "clock_source": clock_source,
                "time_source_role": time_source_role,
                "time_unit": time_unit,
                "status": "active",
                "firmware": "stm32f4-test@0.1.0",
                "boundaries": [],
            },
            "channels": default_channels,
            "rejected_channels": [],
        },
    }


def _make_pull_envelope(
    *,
    session_id: str = "sess-live-01",
    subscription_id: str = "sub-live-01",
    cursor: str,
    next_cursor: str,
    batches: list[dict[str, object]],
    poll_status: str = "batches",
    timed_out: bool = False,
    has_more: bool = False,
    clock_source: str = "device_monotonic",
    time_source_role: str = "device_sampling",
    time_unit: str = "s",
) -> dict[str, object]:
    """构造符合 T10 共享契约的 lab.pull 成功响应。"""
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
            "clock_source": clock_source,
            "time_source_role": time_source_role,
            "time_unit": time_unit,
            "atomic_sync_guaranteed": False,
            "missing_sample_count": None,
            "batches": batches,
        },
    }


def _make_wire_batch(
    *,
    batch_seq: int,
    cursor: str,
    samples: list[dict[str, object]],
    session_id: str = "sess-live-01",
    subscription_id: str = "sub-live-01",
    received_at: float = 100.0,
    discontinuous: bool = False,
    boundary_reason: str | None = None,
    clock_source: str = "device_monotonic",
    time_source_role: str = "device_sampling",
    time_unit: str = "s",
) -> dict[str, object]:
    """构造单条符合 T10 共享契约的 wire batch 字典。"""
    return {
        "batch_seq": batch_seq,
        "session_id": session_id,
        "subscription_id": subscription_id,
        "cursor": cursor,
        "clock_source": clock_source,
        "time_source_role": time_source_role,
        "time_unit": time_unit,
        "received_at": received_at,
        "discontinuous": discontinuous,
        "boundary_reason": boundary_reason,
        "atomic_sync_guaranteed": False,
        "samples": samples,
    }


class _MethodStubServer(ThreadingHTTPServer):
    """按 RPC method 路由响应的本地 127.0.0.1 回环 HTTP 测试服务器。"""

    def __init__(
        self,
        expected_token: str,
        handlers: dict[str, Any],
    ) -> None:
        self.expected_token = expected_token
        self.handlers = handlers
        self.received_methods: list[str] = []
        super().__init__(("127.0.0.1", 0), _MethodStubHandler)


class _MethodStubHandler(BaseHTTPRequestHandler):
    """本地回环 HTTP 处理器，用于模拟旧版 Bridge 与错误响应。"""

    server: _MethodStubServer

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw) if raw else {}
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {self.server.expected_token}":
            self._write_json(
                401,
                {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}},
            )
            return
        method = str(body.get("method") or "")
        self.server.received_methods.append(method)
        handler = self.server.handlers.get(method)
        if handler is None:
            self._write_json(
                400,
                {
                    "ok": False,
                    "error": {
                        "code": "METHOD_NOT_FOUND",
                        "message": f"Unsupported Agent Bridge method: {method}",
                    },
                },
            )
            return
        payload = handler(body.get("params") or {}) if callable(handler) else handler
        self._write_json(200, payload)

    def _write_json(self, status_code: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _LocalBridgeServer:
    """带上下文管理器的回环测试 Bridge 包装。"""

    def __init__(self, expected_token: str, handlers: dict[str, Any]) -> None:
        self._server = _MethodStubServer(expected_token, handlers)
        self.port = self._server.server_address[1]
        self.received_methods = self._server.received_methods
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalBridgeServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _write_registry(
    registry_dir: Path,
    *,
    instance_id: str,
    workspace: Path,
    port: int,
    token: str,
) -> None:
    """写入临时测试注册表条目（不使用任何真实凭据）。"""
    registry_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "instanceId": instance_id,
        "protocol": 2,
        "minClientProtocol": 1,
        "host": "127.0.0.1",
        "port": port,
        "token": token,
        "pid": os.getpid(),
        "hostApp": "T12-Test",
        "primaryWorkspace": str(workspace.resolve()),
        "workspaceFolders": [str(workspace.resolve())],
        "agentAccess": "enabled",
    }
    (registry_dir / f"{instance_id}.json").write_text(json.dumps(record), encoding="utf-8")


def test_contract_fixture_incremental_pull_dedup_same_timestamp_and_conflict() -> None:
    """消费 T10 共享重传样例：绑定明确会话、重传不重复计数、同时间戳保留、冲突原子拒绝。"""
    bundle = emberlab.load_bridge_contract_bundle()
    rt = thaw_value(bundle.retransmit_and_same_timestamp)
    assert isinstance(rt, dict)
    pull_responses = [step["response"] for step in rt["pull_sequence"]]
    pull_responses.append(rt["conflicting_retransmit_case"]["response"])

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=rt["subscribe_response"],
        pull_responses=pull_responses,
        source_ref="contract://retransmit-fixture",
    )

    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.ia", "power.vbus"],
        consumer_id="emberlab-contract-verifier",
        expected_session_id="sess-rt-01",
    ) as stream:
        assert stream.session.session_id == "sess-rt-01"
        assert stream.live_source.subscription_id == "sub-rt-001"
        assert stream.current_cursor == "cur:sess-rt-01:rev0:seq9"

        step_10 = stream.pull_once(timeout_ms=0)
        step_11 = stream.pull_once(timeout_ms=0)
        step_11_rt = stream.pull_once(cursor="cur:sess-rt-01:rev0:seq10", timeout_ms=0)
        step_12 = stream.pull_once(timeout_ms=0)
        step_conflict = stream.pull_once(cursor="cur:sess-rt-01:rev0:seq10", timeout_ms=0)

        assert step_10.outcome.accepted_batch_seqs == (10,)
        assert step_11.outcome.accepted_batch_seqs == (11,)
        assert step_11_rt.outcome.ok is True
        assert step_11_rt.outcome.retransmitted_batch_seqs == (11,)
        assert step_11_rt.batches == ()
        assert stream.current_cursor == "cur:sess-rt-01:rev0:seq12"
        assert step_12.outcome.accepted_batch_seqs == (12,)

        assert step_conflict.outcome.ok is False
        assert step_conflict.outcome.outcome_kind == "conflict"
        assert step_conflict.diagnostic is not None
        assert step_conflict.diagnostic.code == "BATCH_PAYLOAD_CONFLICT"
        assert stream.current_cursor == "cur:sess-rt-01:rev0:seq12"

        window = stream.freeze_window()
        assert window.sample_count == 8
        assert window.batch_seqs == (10, 11, 12)
        assert stream.retransmit_count == 1
        assert stream.cache_usage().retransmit_count == 1

        ia_np = window.to_numpy("motor_current")
        assert np.array_equal(ia_np["timestamps"], np.array([1.0, 1.0, 1.1, 1.1, 1.2]))
        assert np.array_equal(ia_np["values"], np.array([1.25, 1.5, 1.6, 1.65, 1.7]))
        assert window.session.clock_source == "device_monotonic"
        assert window.session.time_unit == "s"

    assert client.method_counts["lab.unsubscribe"] == 1


def test_frozen_window_isolated_under_bounded_cache_eviction_and_run_api() -> None:
    """冻结 [2, 4, 6] 后在总缓存预算下持续滚动拉取，旧冻结窗口不变且新窗口反映最新数据。"""
    batches_to_pull = [
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq0",
            next_cursor="cur:sess-live-01:rev0:seq1",
            has_more=False,
            batches=[
                _make_wire_batch(
                    batch_seq=1,
                    cursor="cur:sess-live-01:rev0:seq1",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 0.0,
                            "value": 2.0,
                            "valid": True,
                            "missing": False,
                        },
                        {
                            "channel_id": "signal",
                            "timestamp": 1.0,
                            "value": 4.0,
                            "valid": True,
                            "missing": False,
                        },
                        {
                            "channel_id": "signal",
                            "timestamp": 2.0,
                            "value": 6.0,
                            "valid": True,
                            "missing": False,
                        },
                    ],
                )
            ],
        ),
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq1",
            next_cursor="cur:sess-live-01:rev0:seq2",
            has_more=True,
            batches=[
                _make_wire_batch(
                    batch_seq=2,
                    cursor="cur:sess-live-01:rev0:seq2",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 3.0,
                            "value": 8.0,
                            "valid": True,
                            "missing": False,
                        },
                    ],
                )
            ],
        ),
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq2",
            next_cursor="cur:sess-live-01:rev0:seq3",
            has_more=False,
            batches=[
                _make_wire_batch(
                    batch_seq=3,
                    cursor="cur:sess-live-01:rev0:seq3",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 4.0,
                            "value": 10.0,
                            "valid": True,
                            "missing": False,
                        },
                        {
                            "channel_id": "signal",
                            "timestamp": 5.0,
                            "value": 12.0,
                            "valid": True,
                            "missing": False,
                        },
                    ],
                )
            ],
        ),
    ]
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=batches_to_pull,
    )
    budget = emberlab.CacheBudget(max_samples=3, max_bytes=4096)

    with emberlab.connect_bridge_live_source(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="emberlab-test",
        expected_session_id="sess-live-01",
    ) as source:
        run = emberlab.Experiment("live-rolling").create_run(source, cache_budget=budget)

        run.pull_once(timeout_ms=0)
        win_initial = run.freeze_window(channels=["signal"])
        stat_initial = run.compute_statistics(win_initial)
        assert stat_initial.statistics["signal"].mean == pytest.approx(4.0)

        steps = run.pull_available(max_pulls=5, timeout_ms=0)
        assert len(steps) == 2

        usage = run.cache_usage()
        assert usage.sample_count == 3
        assert usage.evicted_sample_count == 3
        assert usage.estimated_bytes <= 4096

        # 验证早期冻结窗口及统计完全不受后续更新与缓存滚动淘汰影响。
        assert win_initial.sample_count == 3
        assert win_initial.time_range == (0.0, 2.0)
        assert np.array_equal(win_initial.to_numpy("signal")["values"], np.array([2.0, 4.0, 6.0]))
        assert win_initial.to_numpy("signal")["values"].flags.writeable is False

        win_latest = run.freeze_window(channels=["signal"])
        stat_latest = run.compute_statistics(win_latest)
        assert win_latest.sample_count == 3
        assert win_latest.time_range == (3.0, 5.0)
        assert win_latest.coverage_computable is True
        assert win_latest.coverage == pytest.approx(1.0)
        assert win_latest.quality_flags == ("valid",)
        assert np.array_equal(win_latest.to_numpy("signal")["values"], np.array([8.0, 10.0, 12.0]))
        assert stat_latest.statistics["signal"].mean == pytest.approx(10.0)


def test_long_running_pull_keeps_cache_dedup_cursors_and_boundaries_strictly_bounded() -> None:
    """长时间持续拉取数千批次（含重传与断点）时，缓存、去重表、游标链与边界均不得无界增长。"""
    seq_state = {"seq": 0}
    channels_spec = [
        {
            "channel_id": "ch_a",
            "name": "通道A",
            "variable": "mcu.a",
            "value_type": "float64",
            "unit": "V",
            "quantity": "voltage",
            "observed_since": 0.0,
            "expected_interval": 0.01,
            "chart_visible": True,
            "available": True,
        },
        {
            "channel_id": "ch_b",
            "name": "通道B",
            "variable": "mcu.b",
            "value_type": "int32",
            "unit": "cnt",
            "quantity": "count",
            "observed_since": 0.0,
            "expected_interval": 0.01,
            "chart_visible": False,
            "available": True,
        },
    ]
    sub_resp = _make_subscribe_envelope(
        session_id="sess-long-01",
        subscription_id="sub-long-01",
        initial_cursor="cur:sess-long-01:rev0:seq0",
        channels=channels_spec,
    )

    def _build_batch(seq_num: int) -> dict[str, object]:
        t = round(seq_num * 0.01, 4)
        return _make_wire_batch(
            batch_seq=seq_num,
            cursor=f"cur:sess-long-01:rev0:seq{seq_num}",
            session_id="sess-long-01",
            subscription_id="sub-long-01",
            received_at=1000.0 + t,
            discontinuous=(seq_num % 25 == 0),
            boundary_reason="periodic_gap" if seq_num % 25 == 0 else None,
            samples=[
                {
                    "channel_id": "ch_a",
                    "timestamp": t,
                    "value": float(seq_num),
                    "valid": True,
                    "missing": False,
                    "host_received_at": 1000.0 + t,
                },
                {
                    "channel_id": "ch_b",
                    "timestamp": t,
                    "value": seq_num,
                    "valid": True,
                    "missing": False,
                    "host_received_at": 1000.0 + t,
                },
            ],
        )

    def _pull_handler(params: dict[str, object]) -> dict[str, object]:
        req_cursor = str(params["cursor"])
        req_seq = int(req_cursor.rsplit(":seq", 1)[1])
        if req_seq < seq_state["seq"]:
            replay_seq = req_seq + 1
            return _make_pull_envelope(
                session_id="sess-long-01",
                subscription_id="sub-long-01",
                cursor=req_cursor,
                next_cursor=f"cur:sess-long-01:rev0:seq{replay_seq}",
                batches=[_build_batch(replay_seq)],
            )
        seq_state["seq"] += 1
        new_seq = seq_state["seq"]
        return _make_pull_envelope(
            session_id="sess-long-01",
            subscription_id="sub-long-01",
            cursor=req_cursor,
            next_cursor=f"cur:sess-long-01:rev0:seq{new_seq}",
            batches=[_build_batch(new_seq)],
        )

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=sub_resp,
        pull_responses=_pull_handler,
    )
    budget = emberlab.CacheBudget(
        max_bytes=16_384,
        max_samples=40,
        max_dedup_entries=24,
        max_boundaries=12,
    )
    expected_retransmits = 0

    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["mcu.a", "mcu.b"],
        consumer_id="emberlab-test",
        cache_budget=budget,
    ) as stream:
        for idx in range(1, 1201):
            step = stream.pull_once(timeout_ms=0)
            assert step.outcome.ok is True
            assert step.outcome.accepted_batch_seqs == (idx,)
            if idx % 100 == 0:
                prev_cursor = f"cur:sess-long-01:rev0:seq{idx - 1}"
                rt_step = stream.pull_once(cursor=prev_cursor, timeout_ms=0)
                assert rt_step.outcome.ok is True
                assert rt_step.outcome.retransmitted_batch_seqs == (idx,)
                expected_retransmits += 1

        # 额外注入大量动态边界，验证动态边界队列同样受预算约束。
        for b_idx in range(200):
            stream.record_boundary(
                emberlab.SessionBoundary(kind="discontinuous", reason=f"injected_gap_{b_idx}")
            )

        usage = stream.cache_usage()
        status = stream.status()
        tracker = stream.live_source.tracker

        assert usage.sample_count <= 40
        assert usage.estimated_bytes <= 16_384
        assert usage.dedup_entry_count <= 24
        assert usage.boundary_count <= 12
        assert usage.retained_batch_count <= budget.effective_batch_meta_limit()
        assert usage.total_accepted_batch_count == 1200
        assert usage.total_accepted_sample_count == 2400
        assert usage.evicted_sample_count == 2400 - usage.sample_count
        assert usage.evicted_dedup_count > 0
        assert usage.evicted_batch_count > 0
        assert usage.evicted_boundary_count > 0
        assert usage.retransmit_count == expected_retransmits

        assert status.known_cursor_count <= 25
        assert status.tracker_dedup_count <= 24
        assert status.tracker_boundary_count <= 12
        assert status.tracker_evicted_history_count > 0
        assert status.tracker_evicted_cursor_count > 0
        assert len(tracker.accepted_batch_seqs) <= 24
        assert len(tracker.retransmitted_batch_seqs) <= 24
        assert len(tracker.accepted_batches) == 0
        assert tracker.total_accepted_batches == 1200

        # 已淘汰的早期游标重放必须被安全拒绝且不改变游标或重复计数。
        stale_step = stream.pull_once(cursor="cur:sess-long-01:rev0:seq0", timeout_ms=0)
        assert stale_step.outcome.ok is False
        assert stale_step.diagnostic is not None
        assert stale_step.diagnostic.code == "UNKNOWN_CURSOR"
        assert stream.current_cursor == "cur:sess-long-01:rev0:seq1200"


def test_live_pull_preserves_quality_masks_tail_batch_and_invalidation_boundaries() -> None:
    """验证缺失/无效/断点质量保留、超时不伪造缺失数、session_ended 尾批提交及失效标 stale。"""
    sub_resp = _make_subscribe_envelope()
    pull_seq = [
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq0",
            next_cursor="cur:sess-live-01:rev0:seq0",
            poll_status="timeout",
            timed_out=True,
            batches=[],
        ),
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq0",
            next_cursor="cur:sess-live-01:rev0:seq1",
            batches=[
                _make_wire_batch(
                    batch_seq=1,
                    cursor="cur:sess-live-01:rev0:seq1",
                    discontinuous=True,
                    boundary_reason="probe_drop",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 1.0,
                            "value": 3.3,
                            "valid": True,
                            "missing": False,
                            "probe_read_at": 0.999,
                            "host_received_at": 10.1,
                        },
                        {
                            "channel_id": "signal",
                            "timestamp": 2.0,
                            "value": None,
                            "valid": False,
                            "missing": True,
                            "probe_read_at": None,
                            "host_received_at": 11.1,
                        },
                        {
                            "channel_id": "signal",
                            "timestamp": 3.0,
                            "value": -1.0,
                            "valid": False,
                            "missing": False,
                            "probe_read_at": 2.999,
                            "host_received_at": 12.1,
                        },
                    ],
                )
            ],
        ),
        {
            "ok": False,
            "error": {
                "code": "HISTORY_CLEARED",
                "message": "Sampling history was cleared",
                "details": {
                    "session_id": "sess-live-01",
                    "subscription_id": "sub-live-01",
                    "requested_cursor": "cur:sess-live-01:rev0:seq1",
                    "current_history_revision": 1,
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "cleared_at_host_ms": 5000.0,
                    "missing_sample_count": None,
                },
            },
        },
    ]
    client = emberlab.ContractBridgeRpcClient(subscribe_response=sub_resp, pull_responses=pull_seq)

    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="emberlab-test",
    ) as stream:
        t_step = stream.pull_once(timeout_ms=50)
        assert t_step.outcome.ok is True
        assert t_step.outcome.outcome_kind == "timeout"
        assert t_step.outcome.missing_sample_count is None
        assert stream.current_cursor == "cur:sess-live-01:rev0:seq0"

        b_step = stream.pull_once(timeout_ms=0)
        assert b_step.outcome.ok is True
        win_before = stream.freeze_window()
        assert win_before.sample_count == 3
        assert win_before.valid_count == 1
        assert win_before.missing_count == 1
        assert {"missing", "invalid", "discontinuous"}.issubset(set(win_before.quality_flags))
        assert "stale" not in win_before.quality_flags
        assert win_before.coverage is None
        assert win_before.coverage_computable is False

        c_step = stream.pull_once(timeout_ms=0)
        assert c_step.outcome.ok is False
        assert c_step.outcome.outcome_kind == "history_cleared"
        assert c_step.diagnostic is not None
        assert c_step.diagnostic.code == "HISTORY_CLEARED"
        assert stream.state == "reconfirm_required"

        # 早期冻结窗口不变；失效后冻结的新窗口带 stale 标记与 history_cleared 边界。
        assert "stale" not in win_before.quality_flags
        win_after = stream.freeze_window()
        assert "stale" in win_after.quality_flags
        assert any(b.kind == "history_cleared" for b in win_after.boundaries)

    # 验证 session_ended 携带尾批时先提交尾批再进入 ended，不标记 stale。
    end_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=sub_resp,
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq1",
                poll_status="session_ended",
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor="cur:sess-live-01:rev0:seq1",
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 0.0,
                                "value": 5.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            )
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=end_client,
        channels=["demo.signal"],
        consumer_id="emberlab-test",
    ) as end_stream:
        end_step = end_stream.pull_once(timeout_ms=0)
        assert end_step.outcome.ok is True
        assert end_step.outcome.outcome_kind == "session_ended"
        assert end_stream.state == "ended"
        win_end = end_stream.freeze_window()
        assert win_end.sample_count == 1
        assert "stale" not in win_end.quality_flags


def test_expected_session_mismatch_rejects_and_auto_unsubscribes() -> None:
    """指定期望会话与上游实际会话不一致时必须拒绝绑定并自动释放临时订阅。"""
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(
            session_id="sess-actual-99",
            subscription_id="sub-temp-99",
        )
    )

    with pytest.raises(emberlab.RealtimeCapabilityError) as exc_info:
        emberlab.open_live_stream(
            rpc_client=client,
            channels=["demo.signal"],
            consumer_id="emberlab-test",
            expected_session_id="sess-expected-01",
        )

    diag = exc_info.value.diagnostic
    assert diag.code == "SESSION_MISMATCH"
    assert diag.outcome_kind == "session_changed"
    assert diag.offline_recording_allowed is True
    assert client.method_counts["lab.unsubscribe"] == 1


def test_realtime_unavailable_and_legacy_48c61bce_diagnostics_preserve_offline_recording(
    tmp_path: Path,
) -> None:
    """无 Bridge 与旧版 48c61bce 缺失实时方法时应报告原因、禁 CSV 伪装，且离线录制仍可用。"""
    workspace = tmp_path / "proj"
    workspace.mkdir()
    emberlab.init_project(workspace)
    budget_from_toml = emberlab.CacheBudget.from_workspace(workspace)
    assert budget_from_toml.max_bytes == 256 * 1024 * 1024

    empty_registry = tmp_path / "empty_registry"
    empty_registry.mkdir()
    missing_probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(empty_registry)})
    missing_status = emberlab.inspect_workspace_realtime(workspace, probe=missing_probe)
    assert missing_status.realtime_available is False
    assert missing_status.offline_recording_allowed is True
    assert missing_status.diagnostic is not None
    assert missing_status.diagnostic.code == "BRIDGE_UNAVAILABLE"

    # 模拟上游基线 48c61bce（仅有 variables.exportCsv / variables.sample，无 lab.* 方法）。
    bundle = emberlab.load_bridge_contract_bundle()
    err_cases = {
        item["case_id"]: item for item in thaw_value(bundle.errors_and_legacy)["cases"]  # type: ignore[index]
    }
    legacy_cap_resp = err_cases["legacy_capabilities_48c61bce"]["response"]
    secret_token = "t" * 48
    registry_dir = tmp_path / "registry"

    with _LocalBridgeServer(
        expected_token=secret_token,
        handlers={"capabilities": legacy_cap_resp},
    ) as legacy_srv:
        _write_registry(
            registry_dir,
            instance_id="48c61bce000000000000000000000012",
            workspace=workspace,
            port=legacy_srv.port,
            token=secret_token,
        )
        probe = EmberProbeBridgeProbe(env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)})

        status = emberlab.inspect_workspace_realtime(workspace, probe=probe)
        assert status.realtime_available is False
        assert status.offline_recording_allowed is True
        assert status.diagnostic is not None
        assert status.diagnostic.outcome_kind == "capability_missing"
        assert status.diagnostic.can_masquerade_via_csv is False
        assert set(status.diagnostic.missing_realtime_methods) == set(
            emberlab.PROPOSED_REALTIME_METHODS
        )
        assert secret_token not in json.dumps(status.to_dict(), ensure_ascii=False)

        with pytest.raises(emberlab.RealtimeCapabilityError) as exc_info:
            emberlab.open_live_stream(
                workspace=workspace,
                probe=probe,
                channels=["motor_speed"],
            )
        diag = exc_info.value.diagnostic
        assert diag.outcome_kind == "capability_missing"
        assert diag.can_masquerade_via_csv is False
        assert diag.offline_recording_allowed is True
        assert secret_token not in json.dumps(diag.to_dict(), ensure_ascii=False)
        assert "variables.exportCsv" not in legacy_srv.received_methods
        assert "variables.sample" not in legacy_srv.received_methods

    # 直接调用旧版快照伪装方法也必须立即拒绝。
    contract_client = emberlab.ContractBridgeRpcClient()
    for forbidden in emberlab.LEGACY_SNAPSHOT_METHODS:
        with pytest.raises(ValueError, match="禁止"):
            contract_client.call(forbidden, {})

    # 实时能力不可用后，离线录制回放与统计分析仍完全可用。
    dataset = emberlab.load_recording(emberlab.sample_recording_path())
    offline_run = emberlab.create_run(
        emberlab.RecordingSource(dataset),
        name="offline-fallback",
        cache_budget=budget_from_toml,
    )
    offline_window = offline_run.freeze_window(channels=["temperature"])
    offline_stats = offline_run.compute_statistics(offline_window)
    assert offline_window.sample_count > 0
    assert offline_stats.statistics["temperature"].mean is not None


def test_http_client_maps_transport_timeout_without_fabricating_missing_count(
    tmp_path: Path,
) -> None:
    """传输超时必须映射为 BRIDGE_TIMEOUT，保持游标不变且不伪造缺失样本数。"""
    sub_resp = _make_subscribe_envelope()
    call_idx = {"n": 0}

    def _mock_http(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "capabilities":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "protocol": 2,
                        "minClientProtocol": 1,
                        "methods": ["capabilities", *emberlab.PROPOSED_REALTIME_METHODS],
                    },
                },
            )
        if method == "lab.subscribe":
            return httpx.Response(200, json=sub_resp)
        if method == "lab.pull":
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                raise httpx.ReadTimeout("simulated transport timeout", request=request)
            return httpx.Response(
                200,
                json=_make_pull_envelope(
                    cursor="cur:sess-live-01:rev0:seq0",
                    next_cursor="cur:sess-live-01:rev0:seq1",
                    batches=[
                        _make_wire_batch(
                            batch_seq=1,
                            cursor="cur:sess-live-01:rev0:seq1",
                            samples=[
                                {
                                    "channel_id": "signal",
                                    "timestamp": 0.0,
                                    "value": 7.5,
                                    "valid": True,
                                    "missing": False,
                                }
                            ],
                        )
                    ],
                ),
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": "sub-live-01",
                    "released": True,
                    "other_consumers_affected": False,
                    "sampling_stopped": False,
                },
            },
        )

    descriptor = emberlab.BridgeDescriptor(
        host="127.0.0.1",
        port=51234,
        token="m" * 48,
        source="test",
        descriptor_path=tmp_path / "mock-bridge.json",
    )
    with emberlab.open_live_stream(
        descriptor=descriptor,
        channels=["demo.signal"],
        consumer_id="emberlab-test",
        transport=httpx.MockTransport(_mock_http),
    ) as stream:
        timeout_step = stream.pull_once(timeout_ms=50, request_timeout_s=0.1)
        assert timeout_step.outcome.ok is False
        assert timeout_step.outcome.outcome_kind == "timeout"
        assert timeout_step.outcome.error_code == "BRIDGE_TIMEOUT"
        assert timeout_step.outcome.missing_sample_count is None
        assert timeout_step.outcome.retry_same_cursor_safe is True
        assert stream.current_cursor == "cur:sess-live-01:rev0:seq0"

        recovered = stream.pull_once(timeout_ms=50)
        assert recovered.outcome.ok is True
        assert recovered.outcome.accepted_batch_seqs == (1,)
        assert stream.freeze_window().sample_count == 1


def test_t12_real_upstream_dev_copy_loopback_live_window(tmp_path: Path) -> None:
    """设置 EMBERPROBE_UPSTREAM_DEV_DIR 时，经真实 T11 AgentBridge 回环验证 T12 全链路。"""
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", "").strip()
    if not raw_dev:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_DEV_DIR，CI/离线环境跳过本地上游开发副本回环验证")

    verifier = _load_t11_verifier()
    dev_dir, _base_dir = verifier.resolve_upstream_paths(raw_dev, None)
    registry_dir = tmp_path / "registry"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir(parents=True)
    emberlab.init_project(workspace_dir)

    with verifier.DevCopyBridgeRunner(dev_dir, registry_dir, workspace_dir) as runner:
        runner.control({"action": "start_sampling"})
        probe = EmberProbeBridgeProbe(
            env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)},
            registry_dir=registry_dir,
        )

        rt_status = emberlab.inspect_workspace_realtime(workspace_dir, probe=probe)
        assert rt_status.realtime_available is True

        # 显式会话不匹配必须被拒绝并自动释放订阅，不残留上游活跃消费者。
        with pytest.raises(emberlab.RealtimeCapabilityError) as mismatch_exc:
            emberlab.open_live_stream(
                workspace=workspace_dir,
                probe=probe,
                channels=["motor_speed"],
                expected_session_id="sess-nonexistent",
            )
        assert mismatch_exc.value.diagnostic.code == "SESSION_MISMATCH"
        assert runner.control({"action": "state"})["active_subscription_count"] == 0

        budget = emberlab.CacheBudget(
            max_bytes=16_384,
            max_samples=10,
            max_dedup_entries=6,
            max_boundaries=4,
        )
        with emberlab.open_live_stream(
            workspace=workspace_dir,
            probe=probe,
            channels=[
                "motor_speed",
                "hidden_curve_var",
                "motor_current",
                "fault_flag",
                "unknown_sensor",
            ],
            expected_session_id="sess-live-1",
            cache_budget=budget,
        ) as stream:
            status = stream.status()
            assert status.session_id == "sess-live-1"
            assert status.visible_channel_ids == ("motor_speed",)
            assert set(status.hidden_channel_ids) == {
                "hidden_curve_var",
                "motor_current",
                "fault_flag",
            }
            assert len(status.rejected_channels) == 1

            # 第 1 批：显示与隐藏通道混合到达。
            runner.control(
                {
                    "action": "emit_sample",
                    "t": 1735171200005.0,
                    "samples": [
                        {"name": "motor_speed", "value": 1200.5},
                        {"name": "hidden_curve_var", "value": 42},
                        {"name": "motor_current", "value": 1.5},
                        {"name": "fault_flag", "value": 1},
                    ],
                }
            )
            step1 = stream.pull_once(timeout_ms=0)
            assert step1.outcome.ok is True
            assert step1.outcome.accepted_batch_seqs == (1,)
            win_initial = stream.freeze_window(channels=["motor_speed", "motor_current"])
            assert win_initial.sample_count == 2
            assert win_initial.to_numpy("motor_speed")["values"].tolist() == [1200.5]
            assert win_initial.to_numpy("motor_current")["values"].tolist() == [1.5]

            # 重放初始游标验证重传幂等去重且不重复计数。
            rt_step = stream.pull_once(
                cursor=stream.live_source.subscription.initial_cursor,
                timeout_ms=0,
            )
            assert rt_step.outcome.ok is True
            assert rt_step.outcome.retransmitted_batch_seqs == (1,)
            assert stream.retransmit_count == 1
            assert stream.sample_count == 4

            # 关闭波形面板并注入延迟同时间戳两帧，验证真实 HTTP 长轮询唤醒与同时间戳保留。
            closed_state = runner.control({"action": "close_panel"})
            assert closed_state["panel_count"] == 0
            assert closed_state["sampling_running"] is True

            def _delayed_emit() -> None:
                time.sleep(0.03)
                runner.control(
                    {
                        "action": "emit_frames",
                        "frames": [
                            {
                                "t": 1735171200010.0,
                                "samples": [
                                    {"name": "motor_speed", "value": 1250.0},
                                    {"name": "motor_current", "value": 2.25},
                                ],
                            },
                            {
                                "t": 1735171200010.0,
                                "samples": [{"name": "motor_current", "value": 2.5}],
                            },
                        ],
                    }
                )

            worker = threading.Thread(target=_delayed_emit, daemon=True)
            worker.start()
            step2 = stream.pull_once(timeout_ms=1500)
            worker.join(timeout=2)
            assert step2.outcome.ok is True
            assert step2.outcome.accepted_batch_seqs == (2,)

            # 注入采样缺口并在第 3 批冻结核验断点质量标记，随后持续拉取超出 max_samples=10。
            runner.control({"action": "sample_gap", "reason": "backlog_dropped"})
            for idx in range(3, 12):
                runner.control(
                    {
                        "action": "emit_sample",
                        "t": 1735171200010.0 + idx * 5.0,
                        "samples": [
                            {"name": "motor_speed", "value": 1300.0 + idx},
                            {"name": "motor_current", "value": float(idx)},
                        ],
                    }
                )
                step_n = stream.pull_once(timeout_ms=0)
                assert step_n.outcome.ok is True
                if idx == 3:
                    win_gap = stream.freeze_window(channels=["motor_speed"])
                    assert "discontinuous" in win_gap.quality_flags
                    assert any(b.reason == "backlog_dropped" for b in win_gap.boundaries)

            usage = stream.cache_usage()
            assert usage.sample_count <= 10
            assert usage.estimated_bytes <= 16_384
            assert usage.evicted_sample_count > 0
            assert usage.retransmit_count == 1
            assert len(stream.live_source.tracker.known_cursors) <= 7

            # 验证旧冻结窗口数据未被后续更新或缓存淘汰改变。
            assert win_initial.sample_count == 2
            assert win_initial.to_numpy("motor_speed")["values"].tolist() == [1200.5]
            assert win_initial.to_numpy("motor_current")["values"].tolist() == [1.5]

            # 恢复面板并清空历史，验证 history_cleared 边界与后续窗口 stale 标记。
            runner.control({"action": "reopen_panel"})
            with httpx.Client(trust_env=False) as raw_client:
                raw_client.post(
                    runner.endpoint,
                    headers={
                        "Authorization": f"Bearer {runner.token}",
                        "Content-Type": "application/json",
                        "X-EmberProbe-Channel": "mcp",
                    },
                    json={"method": "chart.history.clear", "params": {"panelId": 1}},
                )
            cleared_step = stream.pull_once(timeout_ms=0)
            assert cleared_step.outcome.ok is False
            assert cleared_step.outcome.outcome_kind == "history_cleared"
            assert stream.state == "reconfirm_required"
            win_stale = stream.freeze_window()
            assert "stale" in win_stale.quality_flags
            assert any(b.kind == "history_cleared" for b in win_stale.boundaries)

        # 释放订阅后不得停止上游原有采样。
        final_state = runner.control({"action": "state"})
        assert final_state["sampling_running"] is True
        assert final_state["session_stopped"] is False
        assert final_state["active_subscription_count"] == 0


def test_byte_budget_only_and_empty_discontinuous_batches_stay_bounded() -> None:
    """仅配置 max_bytes 总字节预算及连续空断点批次时，数据流样本与批次元数据均受预算约束。"""
    session = emberlab.Session(
        session_id="sess-byte-cap",
        source_id="memory://byte-cap",
        source_kind="bridge_live",
        version="1",
        clock_source="device_monotonic",
        time_unit="s",
        status="active",
    )
    channels = {
        "ch1": emberlab.Channel(channel_id="ch1", name="C1", variable="c1", value_type="float64"),
        "ch2": emberlab.Channel(channel_id="ch2", name="C2", variable="c2", value_type="float64"),
    }
    empty_dataset = emberlab.RecordedDataset(
        dataset_id="byte-cap",
        source_ref="memory://byte-cap",
        session=session,
        channels=channels,
        batches=(),
    )
    budget = emberlab.CacheBudget(max_bytes=2048, max_samples=None)
    stream = emberlab.DataStream(emberlab.RecordingSource(empty_dataset), cache_budget=budget)

    for seq in range(1, 201):
        stream.append_batch(
            emberlab.Batch(
                batch_seq=seq,
                session_id="sess-byte-cap",
                samples=(
                    emberlab.Sample(channel_id="ch1", timestamp=float(seq), value=float(seq)),
                    emberlab.Sample(channel_id="ch2", timestamp=float(seq), value=float(seq * 2)),
                ),
            )
        )
    usage = stream.cache_usage()
    assert usage.estimated_bytes <= 2048
    assert usage.sample_count > 0
    assert usage.evicted_sample_count > 0
    assert usage.dedup_entry_count <= (budget.effective_dedup_limit() or 1)

    # 连续注入 500 个空断点批次，确认批次元数据不会无限累积。
    empty_stream = emberlab.DataStream(
        emberlab.RecordingSource(empty_dataset),
        cache_budget=emberlab.CacheBudget(max_bytes=2048, max_boundaries=8),
    )
    for seq in range(1, 501):
        empty_stream.append_batch(
            emberlab.Batch(
                batch_seq=seq,
                session_id="sess-byte-cap",
                discontinuous=True,
                boundary_reason=f"empty_gap_{seq}",
                samples=(),
            )
        )
    empty_usage = empty_stream.cache_usage()
    meta_limit = empty_stream.cache_budget.effective_batch_meta_limit()
    assert empty_usage.estimated_bytes <= 2048
    assert empty_usage.retained_batch_count <= meta_limit
    assert empty_usage.evicted_batch_count > 0


def test_subscribe_capacity_exceeded_and_unauthorized_return_structured_diagnostics() -> None:
    """容量超限与鉴权拒绝均返回结构化诊断，且不泄露凭据并允许离线录制回放。"""
    cap_client = emberlab.ContractBridgeRpcClient(
        subscribe_response={
            "ok": False,
            "error": {
                "code": "SUBSCRIPTION_CAPACITY_EXCEEDED",
                "message": "Active Lab subscription capacity limit reached",
                "details": {"max_subscriptions": 4, "active_subscriptions": 4},
            },
        }
    )
    with pytest.raises(emberlab.RealtimeCapabilityError) as cap_exc:
        emberlab.open_live_stream(rpc_client=cap_client, channels=["demo.signal"])
    assert cap_exc.value.diagnostic.code == "SUBSCRIPTION_CAPACITY_EXCEEDED"
    assert cap_exc.value.diagnostic.outcome_kind == "capacity_exceeded"
    assert cap_exc.value.diagnostic.offline_recording_allowed is True

    unauth_client = emberlab.ContractBridgeRpcClient(
        capabilities_response={
            "ok": False,
            "error": {"code": "UNAUTHORIZED", "message": "Invalid bearer token"},
        }
    )
    with pytest.raises(emberlab.RealtimeCapabilityError) as auth_exc:
        emberlab.open_live_stream(rpc_client=unauth_client, channels=["demo.signal"])
    assert auth_exc.value.diagnostic.code == "UNAUTHORIZED"
    assert auth_exc.value.diagnostic.outcome_kind == "unavailable"
    assert "UNAUTHORIZED" in auth_exc.value.diagnostic.reason
    assert auth_exc.value.diagnostic.offline_recording_allowed is True


def test_sample_only_budget_with_null_dedup_bounds_all_metadata_over_2000_batches() -> None:
    """max_bytes=None 且 max_dedup_entries=None 时仍须派生有限上界，持续 2000 批不泄漏元数据。"""
    seq_state = {"seq": 0}
    sub_resp = _make_subscribe_envelope(
        session_id="sess-sample-only",
        subscription_id="sub-sample-only",
        consumer_id="c-sample-only",
        initial_cursor="cur:sess-sample-only:rev0:seq0",
    )

    def _pull_one(params: dict[str, object]) -> dict[str, object]:
        req_cursor = str(params["cursor"])
        seq_state["seq"] += 1
        seq = seq_state["seq"]
        return _make_pull_envelope(
            session_id="sess-sample-only",
            subscription_id="sub-sample-only",
            cursor=req_cursor,
            next_cursor=f"cur:sess-sample-only:rev0:seq{seq}",
            batches=[
                _make_wire_batch(
                    batch_seq=seq,
                    cursor=f"cur:sess-sample-only:rev0:seq{seq}",
                    session_id="sess-sample-only",
                    subscription_id="sub-sample-only",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": float(seq),
                            "value": float(seq),
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        )

    budget = emberlab.CacheBudget(max_bytes=None, max_samples=4, max_dedup_entries=None)
    assert budget.effective_dedup_limit() == 16
    assert budget.effective_boundary_limit() == 8
    assert budget.effective_batch_meta_limit() == 12

    client = emberlab.ContractBridgeRpcClient(subscribe_response=sub_resp, pull_responses=_pull_one)
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-sample-only",
        cache_budget=budget,
    ) as stream:
        for _ in range(2000):
            step = stream.pull_once(timeout_ms=0)
            assert step.outcome.ok is True

        usage = stream.cache_usage()
        tracker = stream.live_source.tracker
        assert usage.sample_count == 4
        assert usage.dedup_entry_count <= 16
        assert usage.retained_batch_count <= 12
        assert usage.boundary_count <= 8
        assert usage.tracker_metadata_bytes > 0
        assert usage.estimated_bytes < 16_384
        assert tracker.dedup_entry_count <= 16
        assert len(tracker.known_cursors) <= 17
        assert len(tracker.accepted_batch_seqs) <= 16
        assert tracker.evicted_history_count > 1900

    # 空断点批次在 max_bytes=None, max_samples=4 下同样不得膨胀到 4096。
    empty_seq = {"seq": 0}

    def _pull_empty_gap(params: dict[str, object]) -> dict[str, object]:
        req_cursor = str(params["cursor"])
        empty_seq["seq"] += 1
        seq = empty_seq["seq"]
        return _make_pull_envelope(
            session_id="sess-sample-only",
            subscription_id="sub-sample-only",
            cursor=req_cursor,
            next_cursor=f"cur:sess-sample-only:rev0:seq{seq}",
            batches=[
                _make_wire_batch(
                    batch_seq=seq,
                    cursor=f"cur:sess-sample-only:rev0:seq{seq}",
                    session_id="sess-sample-only",
                    subscription_id="sub-sample-only",
                    discontinuous=True,
                    boundary_reason="empty_gap",
                    samples=[],
                )
            ],
        )

    empty_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=sub_resp,
        pull_responses=_pull_empty_gap,
    )
    with emberlab.open_live_stream(
        rpc_client=empty_client,
        channels=["demo.signal"],
        consumer_id="c-sample-only",
        cache_budget=emberlab.CacheBudget(max_bytes=None, max_samples=4),
    ) as empty_stream:
        for _ in range(200):
            assert empty_stream.pull_once(timeout_ms=0).outcome.ok is True
        empty_usage = empty_stream.cache_usage()
        assert empty_usage.retained_batch_count <= 12
        assert empty_usage.dedup_entry_count <= 16
        assert empty_usage.evicted_batch_count > 180


def test_last_pull_result_strips_batches_tracker_billed_and_close_clears_buffers() -> None:
    """last_pull_result 不得隐性保留整页 4096 样本，tracker 元数据计入总预算，close 清理大对象。"""
    huge_samples = [
        {
            "channel_id": "signal",
            "timestamp": float(idx),
            "value": float(idx),
            "valid": True,
            "missing": False,
        }
        for idx in range(4096)
    ]
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-huge"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq1",
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor="cur:sess-live-01:rev0:seq1",
                        samples=huge_samples,
                    )
                ],
            )
        ],
    )
    budget = emberlab.CacheBudget(max_bytes=4096, max_samples=4)
    stream = emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-huge",
        cache_budget=budget,
    )
    step = stream.pull_once(timeout_ms=0)
    assert step.outcome.ok is True
    assert len(step.batches) == 1
    assert len(step.batches[0].samples) == 4096
    assert step.batches[0].samples[0].value == pytest.approx(0.0)
    assert step.accepted_batch_count == 1
    assert step.accepted_sample_count == 4096
    assert stream.last_pull_result is not None
    assert stream.last_pull_result.batches == ()
    assert stream.last_pull_result.accepted_sample_count == 4096

    usage = stream.cache_usage()
    assert usage.sample_count == 4
    assert usage.tracker_metadata_bytes > 0
    assert usage.estimated_bytes <= 4096

    frozen_win = stream.freeze_window(channels=["signal"])
    assert frozen_win.sample_count == 4
    assert frozen_win.to_numpy("signal")["values"].tolist() == [4092.0, 4093.0, 4094.0, 4095.0]

    stream.close()
    assert stream.last_pull_result is None
    assert stream.sample_count == 0
    assert stream.dedup_entry_count == 0
    assert stream.live_source.tracker.dedup_entry_count == 0
    assert len(stream.live_source.tracker.known_cursors) == 0
    assert stream.cache_usage().estimated_bytes == 0
    # close 清理后已冻结窗口仍保持完整不可变。
    assert frozen_win.sample_count == 4
    assert frozen_win.to_numpy("signal")["values"].tolist() == [4092.0, 4093.0, 4094.0, 4095.0]


def test_below_minimum_byte_budget_rejected_before_remote_subscribe() -> None:
    """低于最小可用字节预算必须在构造或打开流前拒绝，且不得触发远端订阅。"""
    for tiny in (1, 64, 320, emberlab.MIN_CACHE_BYTES - 1):
        with pytest.raises(ValueError, match="最小可用缓存预算"):
            emberlab.CacheBudget(max_bytes=tiny)

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-min")
    )
    with pytest.raises(ValueError, match="CacheBudget"):
        emberlab.open_live_stream(
            rpc_client=client,
            channels=["demo.signal"],
            consumer_id="c-min",
            cache_budget="invalid",  # type: ignore[arg-type]
        )
    assert client.call_count == 0

    # 刚好等于 MIN_CACHE_BYTES 的合法配置应持续守住预算，绝不出现 estimated_bytes > max_bytes。
    seq_state = {"seq": 0}

    def _pull_min(params: dict[str, object]) -> dict[str, object]:
        req_cursor = str(params["cursor"])
        seq_state["seq"] += 1
        seq = seq_state["seq"]
        return _make_pull_envelope(
            cursor=req_cursor,
            next_cursor=f"cur:sess-live-01:rev0:seq{seq}",
            batches=[
                _make_wire_batch(
                    batch_seq=seq,
                    cursor=f"cur:sess-live-01:rev0:seq{seq}",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": float(seq),
                            "value": float(seq),
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        )

    min_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-min"),
        pull_responses=_pull_min,
    )
    min_budget = emberlab.CacheBudget(max_bytes=emberlab.MIN_CACHE_BYTES)
    with emberlab.open_live_stream(
        rpc_client=min_client,
        channels=["demo.signal"],
        consumer_id="c-min",
        cache_budget=min_budget,
    ) as stream:
        for _ in range(50):
            assert stream.pull_once(timeout_ms=0).outcome.ok is True
            usage = stream.cache_usage()
            assert usage.estimated_bytes <= emberlab.MIN_CACHE_BYTES
        assert stream.sample_count > 0


def test_handshake_validates_consumer_channels_aliases_partial_reject_and_unsubscribes() -> None:
    """握手必须核对 consumer_id 与通道归属（含别名与部分拒绝），任一步失败均自动释放订阅。"""
    # 正例：多别名 + 部分拒绝均被准确接受。
    alias_sub = _make_subscribe_envelope(
        consumer_id="c-alias",
        channels=[
            {
                "channel_id": "speed_a",
                "name": "转速A",
                "variable": "motor.speed",
                "value_type": "float32",
                "chart_visible": True,
                "available": True,
            },
            {
                "channel_id": "speed_b",
                "name": "转速B",
                "variable": "motor.speed",
                "value_type": "float32",
                "chart_visible": False,
                "available": True,
            },
        ],
    )
    alias_sub["result"]["rejected_channels"] = [  # type: ignore[index]
        {"variable": "missing.var", "code": "VARIABLE_NOT_FOUND", "reason": "not found"}
    ]
    alias_client = emberlab.ContractBridgeRpcClient(subscribe_response=alias_sub)
    with emberlab.open_live_stream(
        rpc_client=alias_client,
        channels=[
            {"channel_id": "speed_a", "variable": "motor.speed"},
            {"channel_id": "speed_b", "variable": "motor.speed"},
            "missing.var",
        ],
        consumer_id="c-alias",
    ) as alias_stream:
        assert set(alias_stream.channels.keys()) == {"speed_a", "speed_b"}
        assert len(alias_stream.live_source.rejected_channels) == 1

    # 反例 1：consumer_id 不匹配 -> fail-closed 且自动 lab.unsubscribe。
    bundle = emberlab.load_bridge_contract_bundle()
    rt = thaw_value(bundle.retransmit_and_same_timestamp)
    assert isinstance(rt, dict)
    mismatch_consumer_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=rt["subscribe_response"]
    )
    with pytest.raises(emberlab.RealtimeCapabilityError) as c_exc:
        emberlab.open_live_stream(
            rpc_client=mismatch_consumer_client,
            channels=["motor.ia", "power.vbus"],
            consumer_id="different",
        )
    assert c_exc.value.diagnostic.code == "CONSUMER_MISMATCH"
    assert mismatch_consumer_client.method_counts["lab.unsubscribe"] == 1

    # 反例 2：请求通道与返回完全无关 -> fail-closed 且自动 lab.unsubscribe。
    unrelated_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=rt["subscribe_response"]
    )
    with pytest.raises(emberlab.RealtimeCapabilityError) as ch_exc:
        emberlab.open_live_stream(
            rpc_client=unrelated_client,
            channels=["not_in_request"],
            consumer_id="emberlab-contract-verifier",
        )
    assert ch_exc.value.diagnostic.code == "CHANNEL_MISMATCH"
    assert unrelated_client.method_counts["lab.unsubscribe"] == 1

    # 反例 3：显式别名 channel_id 不匹配 -> fail-closed 且自动释放。
    wrong_alias_client = emberlab.ContractBridgeRpcClient(subscribe_response=alias_sub)
    with pytest.raises(emberlab.RealtimeCapabilityError) as a_exc:
        emberlab.open_live_stream(
            rpc_client=wrong_alias_client,
            channels=[
                {"channel_id": "speed_wrong", "variable": "motor.speed"},
                {"channel_id": "speed_b", "variable": "motor.speed"},
                "missing.var",
            ],
            consumer_id="c-alias",
        )
    assert a_exc.value.diagnostic.code == "CHANNEL_MISMATCH"
    assert wrong_alias_client.method_counts["lab.unsubscribe"] == 1

    # 反例 4：上游静默遗漏请求通道（既不在 channels 也不在 rejected_channels）-> 拒绝并释放。
    omitted_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-omit")
    )
    with pytest.raises(emberlab.RealtimeCapabilityError) as o_exc:
        emberlab.open_live_stream(
            rpc_client=omitted_client,
            channels=["demo.signal", "demo.omitted"],
            consumer_id="c-omit",
        )
    assert o_exc.value.diagnostic.code == "CHANNEL_MISMATCH"
    assert omitted_client.method_counts["lab.unsubscribe"] == 1

    # 反例 5：订阅解析阶段失败（independent_of_chart_ui=False）也必须释放已签发的 subscription_id。
    bad_ui_sub = _make_subscribe_envelope(consumer_id="c-bad-ui", subscription_id="sub-leak-check")
    bad_ui_sub["result"]["independent_of_chart_ui"] = False  # type: ignore[index]
    bad_ui_client = emberlab.ContractBridgeRpcClient(subscribe_response=bad_ui_sub)
    with pytest.raises(emberlab.RealtimeCapabilityError) as ui_exc:
        emberlab.open_live_stream(
            rpc_client=bad_ui_client,
            channels=["demo.signal"],
            consumer_id="c-bad-ui",
        )
    assert ui_exc.value.diagnostic.code == "CHART_DEPENDENT_SUBSCRIPTION_REJECTED"
    assert bad_ui_client.method_counts["lab.unsubscribe"] == 1


def test_live_append_blocked_atomic_commit_and_tracker_evicted_watermark() -> None:
    """实时流与 Run 禁止直接 append_batch；提交前失败不推进游标；水位线旧序号拒绝。"""
    sub_resp = _make_subscribe_envelope(consumer_id="c-atomic")
    pulls = [
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq0",
            next_cursor="cur:sess-live-01:rev0:seq1",
            batches=[
                _make_wire_batch(
                    batch_seq=1,
                    cursor="cur:sess-live-01:rev0:seq1",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 1.0,
                            "value": 10.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq1",
            next_cursor="cur:sess-live-01:rev0:seq2",
            batches=[
                _make_wire_batch(
                    batch_seq=2,
                    cursor="cur:sess-live-01:rev0:seq2",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 2.0,
                            "value": 20.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq2",
            next_cursor="cur:sess-live-01:rev0:seq3",
            batches=[
                _make_wire_batch(
                    batch_seq=3,
                    cursor="cur:sess-live-01:rev0:seq3",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 3.0,
                            "value": 30.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        # max_history_entries=2 已淘汰 seq 1（watermark=1）；再交付 seq 1 须触发水位线拒绝。
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq3",
            next_cursor="cur:sess-live-01:rev0:seq1-replay",
            batches=[
                _make_wire_batch(
                    batch_seq=1,
                    cursor="cur:sess-live-01:rev0:seq1-replay",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 1.0,
                            "value": 999.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
    ]
    client = emberlab.ContractBridgeRpcClient(subscribe_response=sub_resp, pull_responses=pulls)

    with emberlab.connect_bridge_live_source(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-atomic",
        max_history_entries=2,
    ) as source:
        run = emberlab.Experiment("live-atomic").create_run(
            source,
            cache_budget=emberlab.CacheBudget(max_bytes=4096, max_dedup_entries=2),
        )
        assert run.pull_once(timeout_ms=0).outcome.accepted_batch_seqs == (1,)

        forged = emberlab.Batch(
            batch_seq=2,
            session_id="sess-live-01",
            subscription_id="sub-other-99",
            samples=(emberlab.Sample(channel_id="signal", timestamp=2.0, value=999.0),),
        )
        with pytest.raises(ValueError, match="禁止直接调用 append_batch"):
            run.append_batch(forged)
        with pytest.raises(ValueError, match="禁止直接调用 append_batch"):
            run.stream.append_batch(forged)
        assert run.freeze_window().sample_count == 1

        assert run.pull_once(timeout_ms=0).outcome.accepted_batch_seqs == (2,)
        assert run.pull_once(timeout_ms=0).outcome.accepted_batch_seqs == (3,)
        assert source.tracker.evicted_seq_watermark == 1

        evicted_step = run.pull_once(timeout_ms=0)
        assert evicted_step.outcome.ok is False
        assert evicted_step.outcome.error_code == "BATCH_SEQ_EVICTED"
        assert source.current_cursor == "cur:sess-live-01:rev0:seq3"
        assert 999.0 not in run.freeze_window().to_numpy("signal")["values"].tolist()

    # 验证 pre_commit_check 拒绝时两阶段原子性：游标不变且不提交任何批次。
    sub = emberlab.parse_bridge_subscription(sub_resp)
    tracker = emberlab.BridgeContinuationTracker(sub)

    def _reject_commit(_batches: tuple[emberlab.Batch, ...]) -> None:
        raise ValueError("injected commit conflict")

    outcome, batches = tracker.consume_pull_envelope(pulls[0], pre_commit_check=_reject_commit)
    assert outcome.ok is False
    assert outcome.outcome_kind == "conflict"
    assert outcome.error_code == "STREAM_COMMIT_CONFLICT"
    assert batches == ()
    assert tracker.current_cursor == sub.initial_cursor
    assert tracker.total_accepted_batches == 0


def test_window_preserves_and_isolates_probe_read_at_and_all_time_sources() -> None:
    """冻结窗口、to_numpy 与 to_dict 必须完整保留并隔离 probe_read_at 与 host_received_at。"""
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-time"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq1",
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor="cur:sess-live-01:rev0:seq1",
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 1.0,
                                "value": 2.5,
                                "valid": True,
                                "missing": False,
                                "probe_read_at": 1.001,
                                "host_received_at": 100.12,
                            },
                            {
                                "channel_id": "signal",
                                "timestamp": 2.0,
                                "value": None,
                                "valid": False,
                                "missing": True,
                                "probe_read_at": None,
                                "host_received_at": 101.20,
                            },
                            {
                                "channel_id": "signal",
                                "timestamp": 3.0,
                                "value": 3.5,
                                "valid": True,
                                "missing": False,
                                "probe_read_at": 3.002,
                                "host_received_at": 102.30,
                            },
                        ],
                    )
                ],
            ),
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq1",
                next_cursor="cur:sess-live-01:rev0:seq2",
                batches=[
                    _make_wire_batch(
                        batch_seq=2,
                        cursor="cur:sess-live-01:rev0:seq2",
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 4.0,
                                "value": 9.9,
                                "valid": True,
                                "missing": False,
                                "probe_read_at": 4.005,
                                "host_received_at": 103.40,
                            }
                        ],
                    )
                ],
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-time",
        cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=3),
    ) as stream:
        assert stream.pull_once(timeout_ms=0).outcome.ok is True
        win1 = stream.freeze_window(channels=["signal"])

        np_all = win1.to_numpy("signal")
        assert np_all["probe_read_at"].flags.writeable is False
        assert np_all["probe_read_at"][0] == pytest.approx(1.001)
        assert np.isnan(np_all["probe_read_at"][1])
        assert np_all["probe_read_at"][2] == pytest.approx(3.002)
        with pytest.raises(ValueError):
            np_all["probe_read_at"][0] = 999.0

        np_valid = win1.to_numpy("signal", valid_only=True)
        assert np.allclose(np_valid["probe_read_at"], np.array([1.001, 3.002]))

        exported = win1.to_dict()
        # 严格校验 JSON（allow_nan=False）不产生非法 NaN，且篡改导出字典不影响原冻结窗口。
        decoded = json.loads(json.dumps(exported, ensure_ascii=False, allow_nan=False))
        ch_times = decoded["time_sources"]["channels"]["signal"]
        assert ch_times["timestamps"] == [1.0, 2.0, 3.0]
        assert ch_times["probe_read_at"] == [1.001, None, 3.002]
        assert ch_times["host_received_at"] == [100.12, 101.20, 102.30]
        exported["time_sources"]["channels"]["signal"]["probe_read_at"][0] = -1.0  # type: ignore[index]

        # 拉取新批次并触发缓存淘汰后，旧冻结窗口的 probe_read_at 仍完全不变。
        assert stream.pull_once(timeout_ms=0).outcome.ok is True
        assert win1.to_dict()["time_sources"]["channels"]["signal"]["probe_read_at"] == [  # type: ignore[index]
            1.001,
            None,
            3.002,
        ]


def test_transport_disconnect_boundary_stale_verified_recovery_and_timeout_distinction() -> None:
    """传输断线留边界且断线期标 stale；核对身份与游标连续后恢复保留边界不标缺口；空超时非断线。"""
    pulls = [
        # 1. 正常批次 1
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq0",
            next_cursor="cur:sess-live-01:rev0:seq1",
            batches=[
                _make_wire_batch(
                    batch_seq=1,
                    cursor="cur:sess-live-01:rev0:seq1",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 0.0,
                            "value": 1.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        # 2. 长轮询空超时（ok: true, poll_status: timeout）-> 不是断线、不标 stale、无边界。
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq1",
            next_cursor="cur:sess-live-01:rev0:seq1",
            poll_status="timeout",
            timed_out=True,
            batches=[],
        ),
        # 3. 真实传输故障：BRIDGE_UNAVAILABLE
        {
            "ok": False,
            "error": {"code": "BRIDGE_UNAVAILABLE", "message": "connection refused"},
        },
        # 4. 断线期间恢复返回跳号批次 3（游标不连续）-> fail-closed，维持 disconnected/stale。
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq1",
            next_cursor="cur:sess-live-01:rev0:seq3",
            batches=[
                _make_wire_batch(
                    batch_seq=3,
                    cursor="cur:sess-live-01:rev0:seq3",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 2.0,
                            "value": 3.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        # 5. 身份与游标连续的批次 2 -> 恢复 active，保留断线边界且不虚构缺失/不标 discontinuous。
        _make_pull_envelope(
            cursor="cur:sess-live-01:rev0:seq1",
            next_cursor="cur:sess-live-01:rev0:seq2",
            batches=[
                _make_wire_batch(
                    batch_seq=2,
                    cursor="cur:sess-live-01:rev0:seq2",
                    samples=[
                        {
                            "channel_id": "signal",
                            "timestamp": 1.0,
                            "value": 2.0,
                            "valid": True,
                            "missing": False,
                        }
                    ],
                )
            ],
        ),
        # 6. 传输超时 BRIDGE_TIMEOUT -> 产生 transport_disconnected 边界且不虚构缺失数。
        {
            "ok": False,
            "error": {
                "code": "BRIDGE_TIMEOUT",
                "message": "request timed out",
                "details": {
                    "session_id": "sess-live-01",
                    "subscription_id": "sub-live-01",
                    "cursor": "cur:sess-live-01:rev0:seq2",
                    "missing_sample_count": None,
                },
            },
        },
        # 7. 断线后恢复遇到会话切换 -> fail-closed 进入 reconfirm_required，禁止静默拼接。
        _make_pull_envelope(
            session_id="sess-live-02",
            cursor="cur:sess-live-01:rev0:seq2",
            next_cursor="cur:sess-live-01:rev0:seq3",
            batches=[],
        ),
    ]
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-disc"),
        pull_responses=pulls,
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-disc",
    ) as stream:
        assert stream.pull_once(timeout_ms=0).outcome.accepted_batch_seqs == (1,)
        win_before = stream.freeze_window()
        assert win_before.quality_flags == ("valid",)
        assert win_before.boundaries == ()

        # 长轮询空超时：无断线边界、非 stale、非 missing/discontinuous。
        lp_step = stream.pull_once(timeout_ms=50)
        assert lp_step.outcome.ok is True
        assert lp_step.outcome.outcome_kind == "timeout"
        assert lp_step.outcome.missing_sample_count is None
        assert lp_step.transport_boundary is None
        assert stream.state == "active"
        win_lp = stream.freeze_window()
        assert win_lp.quality_flags == ("valid",)
        assert win_lp.boundaries == ()

        # 注入 BRIDGE_UNAVAILABLE：留传输故障边界且断线期窗口标 stale。
        disc_step = stream.pull_once(timeout_ms=0)
        assert disc_step.outcome.ok is False
        assert disc_step.outcome.error_code == "BRIDGE_UNAVAILABLE"
        assert disc_step.outcome.missing_sample_count is None
        assert disc_step.transport_boundary is not None
        assert disc_step.transport_boundary.kind == "transport_disconnected"
        assert disc_step.transport_boundary.timestamp is None
        assert disc_step.transport_boundary.received_at is not None
        assert stream.state == "disconnected"
        assert stream.status().transport_disconnected is True
        assert stream.status().transport_boundary_count == 1

        win_during = stream.freeze_window()
        assert "stale" in win_during.quality_flags
        assert any(b.kind == "transport_disconnected" for b in win_during.boundaries)
        assert win_before.quality_flags == ("valid",)
        assert win_before.boundaries == ()

        # 断线后尝试用跳号批 3 恢复：fail-closed，仍处于 disconnected 与 stale。
        bad_rec = stream.pull_once(timeout_ms=0)
        assert bad_rec.outcome.ok is False
        assert bad_rec.outcome.error_code == "BATCH_SEQ_GAP"
        assert stream.state == "disconnected"
        assert "stale" in stream.freeze_window().quality_flags

        # 核对身份与连续游标后批次 2 恢复：保留断线边界，连续数据不标 stale/missing/discontinuous。
        ok_rec = stream.pull_once(timeout_ms=0)
        assert ok_rec.outcome.ok is True
        assert ok_rec.outcome.accepted_batch_seqs == (2,)
        assert ok_rec.outcome.missing_sample_count is None
        assert stream.state == "active"
        assert stream.status().transport_disconnected is False
        win_recovered = stream.freeze_window()
        assert win_recovered.quality_flags == ("valid",)
        assert win_recovered.coverage_computable is True
        assert win_recovered.coverage == pytest.approx(1.0)
        assert any(b.kind == "transport_disconnected" for b in win_recovered.boundaries)

        # 传输超时 BRIDGE_TIMEOUT 同样产生断线边界与 stale，且不虚构缺失数。
        bt_step = stream.pull_once(timeout_ms=0)
        assert bt_step.outcome.ok is False
        assert bt_step.outcome.outcome_kind == "timeout"
        assert bt_step.outcome.error_code == "BRIDGE_TIMEOUT"
        assert bt_step.outcome.missing_sample_count is None
        assert bt_step.transport_boundary is not None
        assert stream.state == "disconnected"
        assert "stale" in stream.freeze_window().quality_flags

        # 断线后会话切换必须 fail-closed 进入 reconfirm_required，禁止静默拼接。
        sc_step = stream.pull_once(timeout_ms=0)
        assert sc_step.outcome.ok is False
        assert sc_step.outcome.outcome_kind == "session_changed"
        assert stream.state == "reconfirm_required"
        assert "stale" in stream.freeze_window().quality_flags
        assert any(b.kind == "session_changed" for b in stream.freeze_window().boundaries)


def test_variable_length_cursor_and_metadata_budget_enforcement_and_summary_truncation() -> None:
    """变长游标与订阅元数据按实际 UTF-8 长度计费：预算内受控接收，超预算提交前原子拒绝。"""
    # 1. 短游标正常拉取，返回值含本轮 accepted batches，内部 _last_pull_result 剥离 batches。
    short_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-var-short"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq1",
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor="cur:sess-live-01:rev0:seq1",
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 1.0,
                                "value": 42.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            )
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=short_client,
        channels=["demo.signal"],
        consumer_id="c-var-short",
        cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=4),
    ) as short_stream:
        short_step = short_stream.pull_once(timeout_ms=0)
        assert short_step.outcome.ok is True
        assert short_step.batches[0].samples[0].value == pytest.approx(42.0)
        assert short_stream.last_pull_result is not None
        assert short_stream.last_pull_result.batches == ()
        short_usage = short_stream.cache_usage()
        assert short_usage.estimated_bytes <= 4096
        assert short_usage.tracker_metadata_bytes > 0

    # 2. 预算内中等长游标（~900B）连续多页可接受，且实际留存游标字符总长与计费均 <= 4096。
    long_c1 = "c1:" + ("a" * 900)
    long_c2 = "c2:" + ("b" * 900)
    long_c3 = "c3:" + ("c" * 900)
    moderate_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-var-mod"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor=long_c1,
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor=long_c1,
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 1.0,
                                "value": 1.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            ),
            _make_pull_envelope(
                cursor=long_c1,
                next_cursor=long_c2,
                batches=[
                    _make_wire_batch(
                        batch_seq=2,
                        cursor=long_c2,
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 2.0,
                                "value": 2.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            ),
            _make_pull_envelope(
                cursor=long_c2,
                next_cursor=long_c3,
                batches=[
                    _make_wire_batch(
                        batch_seq=3,
                        cursor=long_c3,
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 3.0,
                                "value": 3.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=moderate_client,
        channels=["demo.signal"],
        consumer_id="c-var-mod",
        cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=4),
    ) as mod_stream:
        for expected_cursor in (long_c1, long_c2, long_c3):
            step = mod_stream.pull_once(timeout_ms=0)
            assert step.outcome.ok is True
            assert len(step.batches) == 1
            assert mod_stream.current_cursor == expected_cursor
            usage = mod_stream.cache_usage()
            assert usage.estimated_bytes <= 4096
            retained_cursor_bytes = sum(
                len(cur.encode("utf-8")) for cur in mod_stream.live_source.tracker.known_cursors
            )
            assert retained_cursor_bytes < 4096
            assert mod_stream.last_pull_result is not None
            preview = mod_stream.last_pull_result.outcome.next_cursor or ""
            assert len(preview.encode("utf-8")) <= 96

    # 3. 4KiB 预算下 65536B 游标必须在提交前原子拒绝，原游标、窗口与摘要均无 65k 残留。
    giant_cursor = "c1:" + ("x" * 65536)
    giant_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-var-giant"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor=giant_cursor,
                batches=[
                    _make_wire_batch(
                        batch_seq=1,
                        cursor=giant_cursor,
                        samples=[
                            {
                                "channel_id": "signal",
                                "timestamp": 1.0,
                                "value": 99.0,
                                "valid": True,
                                "missing": False,
                            }
                        ],
                    )
                ],
            )
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=giant_client,
        channels=["demo.signal"],
        consumer_id="c-var-giant",
        cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=4),
    ) as giant_stream:
        rej = giant_stream.pull_once(timeout_ms=0)
        assert rej.outcome.ok is False
        assert rej.outcome.outcome_kind == "capacity_exceeded"
        assert rej.outcome.error_code == "CACHE_BUDGET_EXCEEDED"
        assert rej.batches == ()
        assert giant_stream.current_cursor == "cur:sess-live-01:rev0:seq0"
        assert giant_stream.sample_count == 0
        assert giant_stream.freeze_window().sample_count == 0
        assert giant_stream.cache_usage().estimated_bytes <= 4096
        assert all(len(c) < 100 for c in giant_stream.live_source.tracker.known_cursors)
        assert giant_stream.last_pull_result is not None
        assert len((giant_stream.last_pull_result.outcome.next_cursor or "").encode("utf-8")) <= 96
        assert len(giant_stream.last_pull_result.outcome.reason.encode("utf-8")) <= 160
        assert giant_stream.live_source.last_error is not None
        assert len(giant_stream.live_source.last_error.reason.encode("utf-8")) <= 160

    # 4. 超长初始游标与超长通道名称在 connect 阶段即拒绝并自动 lab.unsubscribe。
    giant_init_sub = _make_subscribe_envelope(
        consumer_id="c-init-giant",
        initial_cursor="init:" + ("z" * 65536),
    )
    giant_init_client = emberlab.ContractBridgeRpcClient(subscribe_response=giant_init_sub)
    with pytest.raises(emberlab.RealtimeCapabilityError) as init_exc:
        emberlab.open_live_stream(
            rpc_client=giant_init_client,
            channels=["demo.signal"],
            consumer_id="c-init-giant",
            cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=4),
        )
    assert init_exc.value.diagnostic.code == "CACHE_BUDGET_EXCEEDED"
    assert giant_init_client.method_counts["lab.unsubscribe"] == 1

    giant_name_sub = _make_subscribe_envelope(
        consumer_id="c-name-giant",
        channels=[
            {
                "channel_id": "signal",
                "name": "N" * 8192,
                "variable": "demo.signal",
                "value_type": "float64",
                "chart_visible": True,
                "available": True,
            }
        ],
    )
    giant_name_client = emberlab.ContractBridgeRpcClient(subscribe_response=giant_name_sub)
    with pytest.raises(emberlab.RealtimeCapabilityError) as name_exc:
        emberlab.open_live_stream(
            rpc_client=giant_name_client,
            channels=["demo.signal"],
            consumer_id="c-name-giant",
            cache_budget=emberlab.CacheBudget(max_bytes=4096, max_samples=4),
        )
    assert name_exc.value.diagnostic.code == "CACHE_BUDGET_EXCEEDED"
    assert giant_name_client.method_counts["lab.unsubscribe"] == 1


def test_single_page_1024_batches_and_retransmit_burst_bound_stored_seq_tuples() -> None:
    """单页 1024 批或大批量重传时，返回步骤保留完整证据，常驻摘要元组截断计费且不超预算。"""
    many_batches = [
        _make_wire_batch(
            batch_seq=seq,
            cursor=f"cur:sess-live-01:rev0:seq{seq}",
            samples=[
                {
                    "channel_id": "signal",
                    "timestamp": float(seq),
                    "value": float(seq),
                    "valid": True,
                    "missing": False,
                }
            ],
        )
        for seq in range(1, 1025)
    ]
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-many"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq1024",
                batches=many_batches,
            )
        ],
    )
    budget = emberlab.CacheBudget(max_bytes=4096, max_samples=4)
    stream = emberlab.open_live_stream(
        rpc_client=client,
        channels=["demo.signal"],
        consumer_id="c-many",
        cache_budget=budget,
    )
    step = stream.pull_once(timeout_ms=0)
    assert step.outcome.ok is True
    assert len(step.batches) == 1024
    assert len(step.outcome.accepted_batch_seqs) == 1024
    assert step.accepted_batch_count == 1024
    assert step.accepted_sample_count == 1024

    assert stream.last_pull_result is not None
    assert stream.last_pull_result.batches == ()
    assert stream.last_pull_result.accepted_batch_count == 1024
    assert stream.last_pull_result.accepted_sample_count == 1024
    assert len(stream.last_pull_result.outcome.accepted_batch_seqs) <= 8
    assert stream.last_pull_result.outcome.accepted_batch_seqs[-1] == 1024
    assert stream.live_source.last_outcome is not None
    assert len(stream.live_source.last_outcome.accepted_batch_seqs) <= 8

    usage = stream.cache_usage()
    assert usage.sample_count == 4
    assert usage.estimated_bytes <= 4096

    stream.close()
    assert stream.last_pull_result is None
    assert stream.live_source.last_outcome is None
    assert stream.cache_usage().estimated_bytes == 0

    # 单页大批量重传（32 批）：返回步骤完整保留 32 项，常驻摘要截断至 <= 8 项且计入总预算。
    rt_batches = [
        _make_wire_batch(
            batch_seq=seq,
            cursor=f"cur:sess-live-01:rev0:seq{seq}",
            samples=[
                {
                    "channel_id": "signal",
                    "timestamp": float(seq),
                    "value": float(seq),
                    "valid": True,
                    "missing": False,
                }
            ],
        )
        for seq in range(1, 33)
    ]
    rt_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(consumer_id="c-rt-burst"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq32",
                batches=rt_batches,
            ),
            _make_pull_envelope(
                cursor="cur:sess-live-01:rev0:seq0",
                next_cursor="cur:sess-live-01:rev0:seq32",
                batches=rt_batches,
            ),
        ],
    )
    rt_budget = emberlab.CacheBudget(max_bytes=65_536, max_samples=4, max_dedup_entries=64)
    with emberlab.open_live_stream(
        rpc_client=rt_client,
        channels=["demo.signal"],
        consumer_id="c-rt-burst",
        cache_budget=rt_budget,
    ) as rt_stream:
        first_step = rt_stream.pull_once(timeout_ms=0)
        assert len(first_step.outcome.accepted_batch_seqs) == 32

        replay_step = rt_stream.pull_once(
            cursor="cur:sess-live-01:rev0:seq0",
            timeout_ms=0,
        )
        assert replay_step.outcome.ok is True
        assert replay_step.batches == ()
        assert len(replay_step.outcome.retransmitted_batch_seqs) == 32
        assert replay_step.retransmitted_batch_count == 32

        assert rt_stream.last_pull_result is not None
        assert len(rt_stream.last_pull_result.outcome.retransmitted_batch_seqs) <= 8
        assert rt_stream.last_pull_result.retransmitted_batch_count == 32
        assert rt_stream.live_source.last_outcome is not None
        assert len(rt_stream.live_source.last_outcome.retransmitted_batch_seqs) <= 8
        assert rt_stream.cache_usage().estimated_bytes <= 65_536


def test_http_bridge_client_maps_connect_timeout_to_bridge_unavailable(tmp_path: Path) -> None:
    """本地回环建连超时（如 Windows 已关端口 SYN 重试）须归类为 BRIDGE_UNAVAILABLE。"""
    import httpx

    def _connect_timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated loopback connect timeout", request=request)

    descriptor = emberlab.BridgeDescriptor(
        host="127.0.0.1",
        port=19999,
        token="m" * 48,
        source="test",
        descriptor_path=tmp_path / "mock-bridge.json",
    )
    client = emberlab.HttpBridgeRpcClient(
        descriptor,
        timeout_s=1.5,
        transport=httpx.MockTransport(_connect_timeout_handler),
    )
    try:
        envelope = client.call("lab.pull", {"subscription_id": "sub-1", "cursor": "cur:0"})
    finally:
        client.close()

    assert envelope["ok"] is False
    error = envelope["error"]
    assert isinstance(error, dict)
    assert error["code"] == "BRIDGE_UNAVAILABLE"
    assert error["retryable"] is False

