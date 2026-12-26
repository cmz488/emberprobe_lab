"""v0.1 T17 积压、丢样策略（Latest/Complete/Stop + Batch）与跨会话分段恢复确认测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import emberlab
from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.window import thaw_value

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_t11_verifier() -> ModuleType:
    """动态加载 T11 回环宿主辅助模块，避免在测试中硬编码任何本地副本路径。"""
    script_path = REPO_ROOT / "scripts" / "verify_upstream_t11.py"
    spec = importlib.util.spec_from_file_location("verify_upstream_t11_for_t17", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_subscribe_envelope(
    *,
    session_id: str = "sess-t17-01",
    subscription_id: str = "sub-t17-01",
    consumer_id: str = "emberlab-t17",
    firmware: str | None = "motor-fw@v1.0.0",
    history_revision: int = 0,
    initial_cursor: str | None = None,
    expected_interval: float | None = 1.0,
) -> dict[str, object]:
    """构造符合 T10 共享契约的 lab.subscribe 响应信封。"""
    cursor = initial_cursor or f"cur:{session_id}:rev{history_revision}:seq9"
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "subscription_id": subscription_id,
            "consumer_id": consumer_id,
            "history_revision": history_revision,
            "initial_cursor": cursor,
            "independent_of_chart_ui": True,
            "session": {
                "session_id": session_id,
                "source_id": "emberprobe://contract/t17-test",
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
                    "expected_interval": expected_interval,
                    "chart_visible": True,
                    "available": True,
                }
            ],
            "rejected_channels": [],
        },
    }


def _make_wire_batch(
    *,
    batch_seq: int,
    timestamp: float,
    value: float | None,
    session_id: str = "sess-t17-01",
    subscription_id: str = "sub-t17-01",
    history_revision: int = 0,
    discontinuous: bool = False,
    boundary_reason: str | None = None,
    valid: bool = True,
    missing: bool = False,
    extra_samples: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """构造单条符合契约的 wire batch。"""
    samples: list[dict[str, object]] = [
        {
            "channel_id": "speed",
            "timestamp": timestamp,
            "value": value,
            "valid": valid,
            "missing": missing,
            "probe_read_at": timestamp - 0.001,
            "host_received_at": timestamp + 0.002,
        }
    ]
    if extra_samples:
        samples.extend(extra_samples)
    return {
        "batch_seq": batch_seq,
        "session_id": session_id,
        "subscription_id": subscription_id,
        "cursor": f"cur:{session_id}:rev{history_revision}:seq{batch_seq}",
        "clock_source": "device_monotonic",
        "time_source_role": "device_sampling",
        "time_unit": "s",
        "received_at": 1000.0 + batch_seq,
        "discontinuous": discontinuous,
        "boundary_reason": boundary_reason,
        "atomic_sync_guaranteed": False,
        "samples": samples,
    }


def _make_pull_envelope(
    *,
    cursor: str,
    next_cursor: str,
    batches: list[dict[str, object]],
    session_id: str = "sess-t17-01",
    subscription_id: str = "sub-t17-01",
    history_revision: int = 0,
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
            "history_revision": history_revision,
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


def _make_history_envelope(
    *,
    batches: list[dict[str, object]],
    session_id: str = "sess-t17-01",
    subscription_id: str = "sub-t17-01",
    history_revision: int = 0,
    truncated: bool = False,
    earliest: float | None = 1.0,
    latest: float | None = 3.0,
) -> dict[str, object]:
    """构造单次 lab.history.query 成功响应。"""
    return {
        "ok": True,
        "result": {
            "interface_status": "proposed",
            "session_id": session_id,
            "subscription_id": subscription_id,
            "history_revision": history_revision,
            "clock_source": "device_monotonic",
            "time_source_role": "device_sampling",
            "time_unit": "s",
            "earliest_available_time": earliest,
            "latest_available_time": latest,
            "truncated": truncated,
            "batches": batches,
        },
    }


def _make_cursor_expired_envelope(
    *,
    requested_cursor: str,
    earliest_cursor: str,
    latest_cursor: str,
    session_id: str = "sess-t17-01",
    subscription_id: str = "sub-t17-01",
    history_revision: int = 0,
) -> dict[str, object]:
    """构造符合 T10 共享契约的 CURSOR_EXPIRED 错误信封。"""
    return {
        "ok": False,
        "error": {
            "code": "CURSOR_EXPIRED",
            "category": "sampling_stream",
            "stage": "pull",
            "message": "Requested cursor is older than the retained stream window",
            "retryable": False,
            "details": {
                "session_id": session_id,
                "subscription_id": subscription_id,
                "history_revision": history_revision,
                "requested_cursor": requested_cursor,
                "earliest_available_cursor": earliest_cursor,
                "latest_available_cursor": latest_cursor,
                "clock_source": "device_monotonic",
                "time_source_role": "device_sampling",
                "time_unit": "s",
                "missing_sample_count": None,
                "reason": "ring_buffer_evicted",
            },
        },
    }


def _run_single_gap_case(
    *,
    policy: emberlab.GapPolicy,
    history_response: dict[str, object] | None,
    batch_size: int = 1,
) -> tuple[
    emberlab.TaskStatusSnapshot,
    tuple[emberlab.TaskResultRecord, ...],
    tuple[emberlab.Window, ...],
    int,
]:
    """在同一缺口（缺 batch_seq=11）上独立运行指定策略并返回可观察结果。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq12",
                next_cursor="cur:sess-t17-01:rev0:seq13",
                batches=[b13],
            ),
        ],
        history_query_response=history_response,
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
        expected_session_id="sess-t17-01",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        tid = coord.register_task(
            f"policy-{policy}",
            emberlab.StreamPolicyConfig(gap_policy=policy, batch_size=batch_size),
        )
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)
        if coord.task_status(tid).task_state == "running":
            coord.step_pull(timeout_ms=0)
        return (
            coord.task_status(tid),
            coord.task_results(tid),
            coord.task_windows(tid),
            client.method_counts.get("lab.history.query", 0),
        )


def test_same_batch_seq_gap_compared_across_latest_complete_and_stop() -> None:
    """对同一缺口（缺少 batch_seq=11）横向核对 Latest 跳过、Complete 补读成功/失败与 Stop 暂停。"""
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)

    # 1. Latest：显式记录跳过范围 [11, 11]，不伪造缺失样本数，继续处理 12 与 13。
    st_latest, res_latest, _win_latest, hq_latest = _run_single_gap_case(
        policy="latest",
        history_response=_make_history_envelope(batches=[b11]),
    )
    assert st_latest.task_state == "running"
    assert hq_latest == 0
    assert len(st_latest.skipped_ranges) == 1
    skip = st_latest.skipped_ranges[0]
    assert skip.gap_kind == "batch_seq_gap"
    assert skip.missing_seq_range == (11, 11)
    assert skip.missing_sample_count is None
    assert [r.batch_seqs for r in res_latest] == [(10,), (12,), (13,)]
    assert "discontinuous" in res_latest[1].quality_flags
    assert st_latest.last_valid_sample_time == pytest.approx(4.0)
    assert st_latest.backlog.skipped_gap_count == 1
    assert st_latest.backlog.skipped_batch_count == 1

    # 2. Complete（补读成功）：从历史补读 batch_seq=11，按 10 -> 11 -> 12 -> 13 顺序无损处理。
    st_ok, res_ok, _win_ok, hq_ok = _run_single_gap_case(
        policy="complete",
        history_response=_make_history_envelope(batches=[b11], truncated=False),
    )
    assert st_ok.task_state == "running"
    assert hq_ok == 1
    assert len(st_ok.backfill_attempts) == 1
    assert st_ok.backfill_attempts[0].succeeded is True
    assert st_ok.backfill_attempts[0].backfilled_batch_seqs == (11,)
    assert [r.batch_seqs for r in res_ok] == [(10,), (11,), (12,), (13,)]
    assert all(r.quality_flags == ("valid",) for r in res_ok)
    assert all(r.coverage_computable and r.coverage == pytest.approx(1.0) for r in res_ok)
    assert st_ok.last_valid_sample_time == pytest.approx(4.0)

    # 3. Complete（补读失败：历史缺失 11 或 truncated=True）：立即暂停并标记过期。
    for bad_history in (
        _make_history_envelope(batches=[], truncated=False),
        _make_history_envelope(batches=[b11], truncated=True),
        {"ok": False, "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "not found"}},
    ):
        st_fail, res_fail, _win_fail, hq_fail = _run_single_gap_case(
            policy="complete",
            history_response=bad_history,
        )
        assert st_fail.task_state == "paused"
        assert st_fail.pause_reason == "backfill_failed"
        assert hq_fail == 1
        assert st_fail.is_stale is True
        assert "stale" in st_fail.quality_flags
        assert "missing" in st_fail.quality_flags
        assert st_fail.backfill_attempts[0].succeeded is False
        assert [r.batch_seqs for r in res_fail] == [(10,)]
        assert st_fail.last_valid_sample_time == pytest.approx(1.0)

    # 4. Stop：首次发现缺失立即暂停，不补读不跳过，保留最后有效时间。
    st_stop, res_stop, _win_stop, hq_stop = _run_single_gap_case(
        policy="stop",
        history_response=_make_history_envelope(batches=[b11]),
    )
    assert st_stop.task_state == "paused"
    assert st_stop.pause_reason == "gap_detected"
    assert hq_stop == 0
    assert st_stop.is_stale is True
    assert "stale" in st_stop.quality_flags
    assert [r.batch_seqs for r in res_stop] == [(10,)]
    assert st_stop.last_valid_sample_time == pytest.approx(1.0)
    assert st_stop.gap_events[0].resolution == "paused_stop_policy"


def test_same_cursor_expired_gap_compared_across_policies_and_firmware_guard() -> None:
    """对同一游标过期缺口核对 Stop、Complete（成/败）与 Latest（含同会话重订阅固件防线）。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _make_wire_batch(
        batch_seq=12,
        timestamp=3.0,
        value=30.0,
        subscription_id="sub-t17-02",
    )
    expired_env = _make_cursor_expired_envelope(
        requested_cursor="cur:sess-t17-01:rev0:seq10",
        earliest_cursor="cur:sess-t17-01:rev0:seq12",
        latest_cursor="cur:sess-t17-01:rev0:seq12",
    )

    # A. 同一协调器同时运行 Latest、Complete（补读成功）与 Stop。
    sub_count = {"n": 0}

    def _subscribe(_params: dict[str, object]) -> dict[str, object]:
        sub_count["n"] += 1
        if sub_count["n"] == 1:
            return _make_subscribe_envelope(
                subscription_id="sub-t17-01",
                initial_cursor="cur:sess-t17-01:rev0:seq9",
            )
        return _make_subscribe_envelope(
            subscription_id="sub-t17-02",
            initial_cursor="cur:sess-t17-01:rev0:seq11",
        )

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_subscribe,
        pull_responses=[
            _make_pull_envelope(
                subscription_id="sub-t17-01",
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            expired_env,
            _make_pull_envelope(
                subscription_id="sub-t17-02",
                cursor="cur:sess-t17-01:rev0:seq11",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12],
            ),
        ],
        history_query_response=_make_history_envelope(
            subscription_id="sub-t17-01",
            batches=[b11],
            truncated=False,
        ),
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
        expected_session_id="sess-t17-01",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        t_latest = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        t_complete = coord.register_task(
            "complete", emberlab.StreamPolicyConfig(gap_policy="complete")
        )
        t_stop = coord.register_task("stop", emberlab.StreamPolicyConfig(gap_policy="stop"))

        coord.step_pull(timeout_ms=0)
        gap_step = coord.step_pull(timeout_ms=0)
        assert gap_step.resubscribed_same_session is True
        coord.step_pull(timeout_ms=0)

        assert coord.task_status(t_stop).task_state == "paused"
        assert coord.task_status(t_stop).pause_reason == "gap_detected"
        assert [r.batch_seqs for r in coord.task_results(t_stop)] == [(10,)]

        assert coord.task_status(t_latest).task_state == "running"
        assert coord.task_status(t_latest).skipped_ranges[0].missing_seq_range == (11, 11)
        assert coord.task_status(t_latest).skipped_ranges[0].missing_sample_count is None
        res_latest = coord.task_results(t_latest)
        assert [r.batch_seqs for r in res_latest] == [(10,), (12,)]
        assert "discontinuous" in res_latest[1].quality_flags

        assert coord.task_status(t_complete).task_state == "running"
        assert coord.task_status(t_complete).backfill_attempts[0].succeeded is True
        res_complete = coord.task_results(t_complete)
        assert [r.batch_seqs for r in res_complete] == [(10,), (11,), (12,)]
        assert all(r.quality_flags == ("valid",) for r in res_complete)

    # B. 若 Latest 在游标过期后尝试同会话重订阅时固件已变，必须升级为待确认暂停，禁止静默跳过！
    fw_sub_count = {"n": 0}

    def _subscribe_fw_changed(_params: dict[str, object]) -> dict[str, object]:
        fw_sub_count["n"] += 1
        if fw_sub_count["n"] == 1:
            return _make_subscribe_envelope(firmware="motor-fw@v1.0.0")
        return _make_subscribe_envelope(
            subscription_id="sub-t17-02",
            firmware="motor-fw@v2.0.0",
        )

    fw_client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_subscribe_fw_changed,
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            expired_env,
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=fw_client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
        expected_session_id="sess-t17-01",
    ) as fw_stream:
        coord_fw = emberlab.LiveStreamTaskCoordinator(fw_stream)
        tid = coord_fw.register_task("latest-fw", emberlab.StreamPolicyConfig(gap_policy="latest"))
        coord_fw.step_pull(timeout_ms=0)
        res_step = coord_fw.step_pull(timeout_ms=0)
        assert res_step.resubscribed_same_session is False
        assert res_step.triggered_confirmation is not None
        assert res_step.triggered_confirmation.trigger == "firmware_changed"
        assert coord_fw.task_status(tid).task_state == "awaiting_reconfirm"


def test_discontinuous_batch_and_missing_samples_with_same_timestamp() -> None:
    """核对批次内 discontinuous 断点与显式 missing 样本（含同时间戳双样本）在三种策略下的行为。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    # 批次 11 含同时间戳两条样本，其中第二条缺失。
    b11_missing = _make_wire_batch(
        batch_seq=11,
        timestamp=2.0,
        value=20.0,
        extra_samples=[
            {
                "channel_id": "speed",
                "timestamp": 2.0,
                "value": None,
                "valid": False,
                "missing": True,
                "probe_read_at": None,
                "host_received_at": 2.002,
            }
        ],
    )
    b11_repaired_hist = _make_wire_batch(
        batch_seq=11,
        timestamp=2.0,
        value=20.0,
        extra_samples=[
            {
                "channel_id": "speed",
                "timestamp": 2.0,
                "value": 20.5,
                "valid": True,
                "missing": False,
                "probe_read_at": 1.999,
                "host_received_at": 2.002,
            }
        ],
    )
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq11",
                batches=[b11_missing],
            ),
        ],
        history_query_response=_make_history_envelope(batches=[b11_repaired_hist]),
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        t_latest = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        t_complete = coord.register_task(
            "complete", emberlab.StreamPolicyConfig(gap_policy="complete")
        )
        t_stop = coord.register_task("stop", emberlab.StreamPolicyConfig(gap_policy="stop"))
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)

        assert coord.task_status(t_stop).task_state == "paused"
        assert coord.task_status(t_latest).task_state == "running"
        assert coord.task_status(t_latest).skipped_ranges[0].missing_sample_count == 1
        assert "missing" in coord.task_results(t_latest)[-1].quality_flags

        assert coord.task_status(t_complete).task_state == "running"
        assert coord.task_status(t_complete).backfill_attempts[0].succeeded is True
        win_complete = coord.task_windows(t_complete)[-1]
        assert win_complete.to_numpy("speed")["values"].tolist() == [20.0, 20.5]
        assert win_complete.missing_count == 0
        assert coord.task_results(t_complete)[-1].quality_flags == ("valid",)


def test_discontinuous_batch_gap_latest_complete_success_fail_and_stop() -> None:
    """对 discontinuous=True 断点批次核对 Latest 跳过、Complete 补读成功/失败与 Stop 暂停。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11_disc = _make_wire_batch(
        batch_seq=11,
        timestamp=3.0,
        value=30.0,
        discontinuous=True,
        boundary_reason="backlog_dropped",
    )
    b11_full_hist = _make_wire_batch(
        batch_seq=11,
        timestamp=2.0,
        value=20.0,
        extra_samples=[
            {
                "channel_id": "speed",
                "timestamp": 3.0,
                "value": 30.0,
                "valid": True,
                "missing": False,
                "probe_read_at": 2.999,
                "host_received_at": 3.002,
            }
        ],
    )
    client_ok = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq11",
                batches=[b11_disc],
            ),
        ],
        history_query_response=_make_history_envelope(
            batches=[b10, b11_full_hist], truncated=False, earliest=1.0, latest=3.0
        ),
    )
    with emberlab.open_live_stream(
        rpc_client=client_ok, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_ok:
        coord = emberlab.LiveStreamTaskCoordinator(stream_ok)
        t_lat = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        t_comp = coord.register_task("complete", emberlab.StreamPolicyConfig(gap_policy="complete"))
        t_stop = coord.register_task("stop", emberlab.StreamPolicyConfig(gap_policy="stop"))
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)

        assert coord.task_status(t_stop).task_state == "paused"
        assert coord.task_status(t_stop).pause_reason == "gap_detected"
        assert coord.task_status(t_lat).task_state == "running"
        assert coord.task_status(t_lat).skipped_ranges[0].time_range == (1.0, 3.0)
        assert "discontinuous" in coord.task_results(t_lat)[-1].quality_flags
        assert coord.task_status(t_comp).task_state == "running"
        assert coord.task_status(t_comp).backfill_attempts[0].succeeded is True
        assert coord.task_windows(t_comp)[-1].to_numpy("speed")["values"].tolist() == [20.0, 30.0]

    # 历史补读覆盖率不足（仍缺 t=2.0）时，Complete 必须 fail-closed 暂停。
    client_fail = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq11",
                batches=[b11_disc],
            ),
        ],
        history_query_response=_make_history_envelope(
            batches=[b10, _make_wire_batch(batch_seq=11, timestamp=3.0, value=30.0)],
            truncated=False,
        ),
    )
    with emberlab.open_live_stream(
        rpc_client=client_fail, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_fail:
        coord_fail = emberlab.LiveStreamTaskCoordinator(stream_fail)
        tid = coord_fail.register_task(
            "complete-fail", emberlab.StreamPolicyConfig(gap_policy="complete")
        )
        coord_fail.step_pull(timeout_ms=0)
        coord_fail.step_pull(timeout_ms=0)
        assert coord_fail.task_status(tid).task_state == "paused"
        assert coord_fail.task_status(tid).pause_reason == "backfill_failed"


def test_history_cleared_and_firmware_change_reject_stale_identity_confirmation() -> None:
    """HISTORY_CLEARED 与显式固件变更均拒绝复用作废身份，仅在核对新代次/新固件后分段恢复。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    cleared_env = {
        "ok": False,
        "error": {
            "code": "HISTORY_CLEARED",
            "message": "Sampling history was cleared",
            "details": {
                "session_id": "sess-t17-01",
                "subscription_id": "sub-t17-01",
                "requested_cursor": "cur:sess-t17-01:rev0:seq10",
                "previous_history_revision": 0,
                "current_history_revision": 1,
                "clock_source": "device_monotonic",
                "time_source_role": "device_sampling",
                "time_unit": "s",
                "missing_sample_count": None,
            },
        },
    }
    client1 = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(history_revision=0),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            cleared_env,
        ],
    )
    stream1 = emberlab.open_live_stream(
        rpc_client=client1, channels=["motor.speed"], consumer_id="emberlab-t17"
    )
    coord = emberlab.LiveStreamTaskCoordinator(stream1)
    tid = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
    coord.step_pull(timeout_ms=0)
    clr_step = coord.step_pull(timeout_ms=0)
    assert clr_step.triggered_confirmation is not None
    assert clr_step.triggered_confirmation.trigger == "history_cleared"

    # 停留在旧 history_revision=0 的流必须被拒收。
    stale_rev_stream = emberlab.open_live_stream(
        rpc_client=emberlab.ContractBridgeRpcClient(
            subscribe_response=_make_subscribe_envelope(
                subscription_id="sub-stale", history_revision=0
            )
        ),
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    )
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError, match="history_revision"):
        coord.confirm_recovery(
            stale_rev_stream,
            confirmed=True,
            confirmed_by="op",
            expected_session_id="sess-t17-01",
        )
    stale_rev_stream.close()

    # 新 history_revision=1 确认通过并开启 seg-002。
    fresh_rev_stream = emberlab.open_live_stream(
        rpc_client=emberlab.ContractBridgeRpcClient(
            subscribe_response=_make_subscribe_envelope(
                subscription_id="sub-rev1",
                history_revision=1,
                initial_cursor="cur:sess-t17-01:rev1:seq0",
            )
        ),
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    )
    rec = coord.confirm_recovery(
        fresh_rev_stream,
        confirmed=True,
        confirmed_by="op",
        expected_session_id="sess-t17-01",
    )
    assert rec.new_segment_id == "seg-002"
    assert coord.task_status(tid).task_state == "running"

    # 同会话显式上报固件变化，拒绝旧固件恢复，仅接受新固件。
    coord.report_firmware_change("motor-fw@v2.0.0")
    same_fw_stream = emberlab.open_live_stream(
        rpc_client=emberlab.ContractBridgeRpcClient(
            subscribe_response=_make_subscribe_envelope(
                subscription_id="sub-same-fw",
                firmware="motor-fw@v1.0.0",
                history_revision=1,
                initial_cursor="cur:sess-t17-01:rev1:seq0",
            )
        ),
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    )
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError, match="旧固件"):
        coord.confirm_recovery(
            same_fw_stream,
            confirmed=True,
            confirmed_by="op",
            expected_session_id="sess-t17-01",
            expected_firmware="motor-fw@v1.0.0",
        )
    same_fw_stream.close()

    new_fw_stream = emberlab.open_live_stream(
        rpc_client=emberlab.ContractBridgeRpcClient(
            subscribe_response=_make_subscribe_envelope(
                subscription_id="sub-new-fw",
                firmware="motor-fw@v2.0.0",
                history_revision=1,
                initial_cursor="cur:sess-t17-01:rev1:seq0",
            )
        ),
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    )
    rec_fw = coord.confirm_recovery(
        new_fw_stream,
        confirmed=True,
        confirmed_by="op",
        expected_session_id="sess-t17-01",
        expected_firmware="motor-fw@v2.0.0",
    )
    assert rec_fw.new_segment_id == "seg-003"
    coord.close()


def test_batch_combination_preserves_gap_semantics_coverage_backlog_and_last_valid_time() -> None:
    """批处理（batch_size=2）不改变缺失语义，展示覆盖率、积压、淘汰与最后有效时间。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)

    # 1. 中途缺口（已缓冲 1 批 seq=10，随后缺少 seq=11，后到 seq=12 与 seq=13）：
    client_ok = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
                has_more=True,
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12],
                has_more=True,
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq12",
                next_cursor="cur:sess-t17-01:rev0:seq13",
                batches=[b13],
                has_more=False,
            ),
        ],
        history_query_response=_make_history_envelope(batches=[b11], truncated=False),
    )
    with emberlab.open_live_stream(
        rpc_client=client_ok,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
        cache_budget=emberlab.CacheBudget(max_samples=2),
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        t_latest = coord.register_task(
            "latest-b2", emberlab.StreamPolicyConfig(gap_policy="latest", batch_size=2)
        )
        t_complete = coord.register_task(
            "complete-b2", emberlab.StreamPolicyConfig(gap_policy="complete", batch_size=2)
        )
        t_stop = coord.register_task(
            "stop-b2", emberlab.StreamPolicyConfig(gap_policy="stop", batch_size=2)
        )

        # 第一步仅到 1 批（< batch_size=2），检验待凑批积压与 upstream_has_more。
        coord.step_pull(timeout_ms=0)
        for tid in (t_latest, t_complete, t_stop):
            st = coord.task_status(tid)
            assert st.backlog.pending_batch_count == 1
            assert st.backlog.pending_sample_count == 1
            assert st.backlog.upstream_has_more is True
            assert st.backlog.batch_size == 2

        # 第二步遇到缺失 batch_seq=11，后到 seq=12；第三步到 seq=13。
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)

        # Stop+Batch(2) 绝不将 10 与 12 强行凑批，立即暂停并保留积压可见。
        st_stop = coord.task_status(t_stop)
        assert st_stop.task_state == "paused"
        assert st_stop.pause_reason == "gap_detected"
        assert coord.task_results(t_stop) == ()
        assert st_stop.backlog.pending_batch_count == 1

        # Complete+Batch(2) 补读 11 后凑满 [10, 11] 和 [12, 13] 两批，覆盖率均为 1.0。
        st_comp = coord.task_status(t_complete)
        res_comp = coord.task_results(t_complete)
        assert st_comp.task_state == "running"
        assert [r.batch_seqs for r in res_comp] == [(10, 11), (12, 13)]
        assert all(r.coverage_computable and r.coverage == pytest.approx(1.0) for r in res_comp)
        assert all(r.quality_flags == ("valid",) for r in res_comp)
        assert st_comp.last_valid_sample_time == pytest.approx(4.0)
        assert st_comp.last_valid_result_at is not None
        assert st_comp.backlog.evicted_sample_count > 0

        # Latest+Batch(2) 丢弃缺口前过期半批 10（明示 discarded_pending_seqs=(10,)），
        # 记录跳过范围 (11, 11)，再凑满 [12, 13] 输出且不静默拼接 10 与 12。
        st_lat = coord.task_status(t_latest)
        res_lat = coord.task_results(t_latest)
        assert st_lat.task_state == "running"
        assert st_lat.skipped_ranges[0].missing_seq_range == (11, 11)
        assert st_lat.skipped_ranges[0].discarded_pending_seqs == (10,)
        assert [r.batch_seqs for r in res_lat] == [(12, 13)]
        assert "discontinuous" in res_lat[0].quality_flags
        assert st_lat.last_valid_sample_time == pytest.approx(4.0)

    # 2. Complete+Batch(2) 补读失败：同样暂停且不强行拼接 10 与 12。
    st_fail_b2, res_fail_b2, _, _ = _run_single_gap_case(
        policy="complete",
        history_response=_make_history_envelope(batches=[], truncated=False),
        batch_size=2,
    )
    assert st_fail_b2.task_state == "paused"
    assert st_fail_b2.pause_reason == "backfill_failed"
    assert res_fail_b2 == ()


def test_timeouts_never_fabricate_missing_count_and_stale_visible_while_running() -> None:
    """长轮询超时与传输超时绝不伪造缺失数；超过新鲜度阈值时运行中任务也明确展示过期与最后有效时间。"""
    bundle = emberlab.load_bridge_contract_bundle()
    err_cases = {c["case_id"]: c for c in thaw_value(bundle.errors_and_legacy)["cases"]}  # type: ignore[index]

    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=12.5)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=15.0)
    long_poll_timeout = _make_pull_envelope(
        cursor="cur:sess-t17-01:rev0:seq10",
        next_cursor="cur:sess-t17-01:rev0:seq10",
        batches=[],
        poll_status="timeout",
        timed_out=True,
        has_more=False,
    )
    transport_timeout = dict(err_cases["transport_timeout"]["response"])
    transport_timeout["error"] = dict(transport_timeout["error"])
    transport_timeout["error"]["details"] = {
        "method": "lab.pull",
        "session_id": "sess-t17-01",
        "subscription_id": "sub-t17-01",
        "cursor": "cur:sess-t17-01:rev0:seq10",
        "clock_source": "device_monotonic",
        "time_source_role": "device_sampling",
        "time_unit": "s",
        "missing_sample_count": None,
    }

    now = {"t": 100.0}
    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            long_poll_timeout,
            transport_timeout,
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq11",
                batches=[b11],
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream, clock=lambda: now["t"])
        tid = coord.register_task(
            "stop-freshness",
            emberlab.StreamPolicyConfig(gap_policy="stop", stale_after_s=5.0),
        )
        coord.step_pull(timeout_ms=0)
        st0 = coord.task_status(tid)
        assert st0.task_state == "running"
        assert st0.is_stale is False
        assert st0.last_valid_sample_time == pytest.approx(1.0)

        # 推进时钟超过 stale_after_s 后遇到长轮询超时：不触发缺口暂停、不伪造缺失数、过期可见。
        now["t"] = 106.0
        timeout_step = coord.step_pull(timeout_ms=50)
        assert timeout_step.pull_step.outcome.outcome_kind == "timeout"
        assert timeout_step.pull_step.outcome.missing_sample_count is None
        st_stale = coord.task_status(tid)
        assert st_stale.task_state == "running"
        assert st_stale.is_stale is True
        assert "stale" in st_stale.quality_flags
        assert st_stale.gap_events == ()
        assert st_stale.last_valid_sample_time == pytest.approx(1.0)
        assert st_stale.last_valid_result_at is not None

        # 传输超时同样不伪造缺失数，保持 running + stale。
        t_step = coord.step_pull(timeout_ms=50)
        assert t_step.pull_step.outcome.error_code == "BRIDGE_TIMEOUT"
        assert t_step.pull_step.outcome.missing_sample_count is None
        assert coord.task_status(tid).task_state == "running"
        assert coord.task_status(tid).is_stale is True

        # 恢复收到有效批次 seq=11 后自动清除过期并推进最后有效时间。
        now["t"] = 107.0
        coord.step_pull(timeout_ms=0)
        st_fresh = coord.task_status(tid)
        assert st_fresh.task_state == "running"
        assert st_fresh.is_stale is False
        assert st_fresh.quality_flags == ("valid",)
        assert st_fresh.last_valid_sample_time == pytest.approx(2.0)


def test_disconnect_session_firmware_history_switch_pause_and_segmented_recovery() -> None:
    """断连、会话切换、固件变更（含同会话 ID）与历史清空均暂停任务，确认后分段恢复且无静默拼接。"""
    b10 = _make_wire_batch(
        batch_seq=10,
        timestamp=1.0,
        value=100.0,
        session_id="sess-01",
        subscription_id="sub-01",
    )
    session_changed_env = {
        "ok": False,
        "error": {
            "code": "SESSION_CHANGED",
            "category": "sampling_stream",
            "stage": "pull",
            "message": "Active sampling session changed",
            "retryable": False,
            "details": {
                "session_id": "sess-01",
                "current_session_id": "sess-02",
                "subscription_id": "sub-01",
                "requested_cursor": "cur:sess-01:rev0:seq10",
                "clock_source": "device_monotonic",
                "time_source_role": "device_sampling",
                "time_unit": "s",
                "missing_sample_count": None,
            },
        },
    }
    client1 = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(
            session_id="sess-01",
            subscription_id="sub-01",
            firmware="fw@v1",
        ),
        pull_responses=[
            _make_pull_envelope(
                session_id="sess-01",
                subscription_id="sub-01",
                cursor="cur:sess-01:rev0:seq9",
                next_cursor="cur:sess-01:rev0:seq10",
                batches=[b10],
            ),
            session_changed_env,
        ],
    )
    stream1 = emberlab.open_live_stream(
        rpc_client=client1, channels=["motor.speed"], consumer_id="emberlab-t17"
    )
    coord = emberlab.LiveStreamTaskCoordinator(stream1)
    t_latest = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
    t_paused = coord.register_task("manual-paused", emberlab.StreamPolicyConfig(gap_policy="stop"))
    t_stopped = coord.register_task("stopped-task", emberlab.StreamPolicyConfig(gap_policy="stop"))

    coord.step_pull(timeout_ms=0)
    coord.pause_task(t_paused)
    coord.stop_task(t_stopped)

    # 触发 SESSION_CHANGED：所有依赖任务（含 Latest）暂停待确认，已停止任务保持 stopped。
    change_step = coord.step_pull(timeout_ms=0)
    assert change_step.triggered_confirmation is not None
    req = change_step.triggered_confirmation
    assert req.trigger == "session_changed"
    assert req.previous_session_id == "sess-01"
    assert req.expected_new_session_id == "sess-02"
    assert coord.task_status(t_latest).task_state == "awaiting_reconfirm"
    assert coord.task_status(t_latest).is_stale is True
    assert coord.task_status(t_latest).last_valid_sample_time == pytest.approx(1.0)
    assert coord.task_status(t_stopped).task_state == "stopped"

    # 未确认前禁止 resume_task 或 step_pull。
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError):
        coord.resume_task(t_latest)
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError):
        coord.step_pull(timeout_ms=0)

    # 构建新会话 sess-02（同名通道 motor.speed，固件变为 fw@v2）。
    b20 = _make_wire_batch(
        batch_seq=1,
        timestamp=0.5,
        value=250.0,
        session_id="sess-02",
        subscription_id="sub-02",
    )
    client2 = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(
            session_id="sess-02",
            subscription_id="sub-02",
            firmware="fw@v2",
            initial_cursor="cur:sess-02:rev0:seq0",
        ),
        pull_responses=[
            _make_pull_envelope(
                session_id="sess-02",
                subscription_id="sub-02",
                cursor="cur:sess-02:rev0:seq0",
                next_cursor="cur:sess-02:rev0:seq1",
                batches=[b20],
            ),
            # 随后模拟传输断连 BRIDGE_UNAVAILABLE。
            {
                "ok": False,
                "error": {
                    "code": "BRIDGE_UNAVAILABLE",
                    "message": "connection refused",
                },
            },
        ],
    )
    stream2 = emberlab.open_live_stream(
        rpc_client=client2, channels=["motor.speed"], consumer_id="emberlab-t17"
    )

    # 错误确认条件均须 fail-closed 拒收。
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError):
        coord.confirm_recovery(
            stream2,
            confirmed=False,
            confirmed_by="operator",
            expected_session_id="sess-02",
            expected_firmware="fw@v2",
        )
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError):
        coord.confirm_recovery(
            stream2,
            confirmed=True,
            confirmed_by="operator",
            expected_session_id="sess-wrong",
            expected_firmware="fw@v2",
        )
    with pytest.raises(emberlab.RecoveryConfirmationRequiredError):
        coord.confirm_recovery(
            stream2,
            confirmed=True,
            confirmed_by="operator",
            expected_session_id="sess-02",
        )
    with pytest.raises(ValueError, match="已终止任务"):
        coord.confirm_recovery(
            stream2,
            confirmed=True,
            confirmed_by="operator",
            expected_session_id="sess-02",
            expected_firmware="fw@v2",
            task_ids=[t_latest, t_stopped],
        )

    # 明确确认后开启 seg-002，绝不静默拼接旧段与新段，且不重启 stopped / manual-paused 任务。
    rec = coord.confirm_recovery(
        stream2,
        confirmed=True,
        confirmed_by="operator-alice",
        expected_session_id="sess-02",
        expected_firmware="fw@v2",
        note="已核对新固件与新会话",
    )
    assert rec.silent_stitching_occurred is False
    assert rec.previous_segment_id == "seg-001"
    assert rec.new_segment_id == "seg-002"
    assert rec.resumed_task_ids == (t_latest,)
    assert rec.unchanged_paused_task_ids == (t_paused,)
    assert rec.unchanged_stopped_task_ids == (t_stopped,)
    assert any("session_id: sess-01 -> sess-02" in d for d in rec.differences)
    assert any("firmware: fw@v1 -> fw@v2" in d for d in rec.differences)

    # 在 seg-002 拉取新样本并验证两段完全独立可追溯、零拼接。
    coord.step_pull(timeout_ms=0)
    win_seg1 = coord.task_windows(t_latest, segment_id="seg-001")
    win_seg2 = coord.task_windows(t_latest, segment_id="seg-002")
    assert len(win_seg1) == 1 and len(win_seg2) == 1
    assert win_seg1[0].session.session_id == "sess-01"
    assert win_seg1[0].to_numpy("speed")["values"].tolist() == [100.0]
    assert win_seg2[0].session.session_id == "sess-02"
    assert win_seg2[0].to_numpy("speed")["values"].tolist() == [250.0]
    segs = coord.task_segments(t_latest)
    assert [s.segment_id for s in segs] == ["seg-001", "seg-002"]
    assert segs[0].status == "closed"
    assert segs[1].confirmed_from_segment_id == "seg-001"

    # 触发传输断连 BRIDGE_UNAVAILABLE：自动暂停至 awaiting_reconfirm。
    disc_step = coord.step_pull(timeout_ms=0)
    assert disc_step.triggered_confirmation is not None
    assert disc_step.triggered_confirmation.trigger == "transport_disconnected"
    assert coord.task_status(t_latest).task_state == "awaiting_reconfirm"
    assert coord.task_status(t_latest).is_stale is True

    # 同会话 ID 但固件变化（fw@v2 -> fw@v3）也必须经确认分段至 seg-003。
    client3 = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(
            session_id="sess-02",
            subscription_id="sub-03",
            firmware="fw@v3",
            initial_cursor="cur:sess-02:rev0:seq0",
        ),
    )
    stream3 = emberlab.open_live_stream(
        rpc_client=client3, channels=["motor.speed"], consumer_id="emberlab-t17"
    )
    rec3 = coord.confirm_recovery(
        stream3,
        confirmed=True,
        confirmed_by="operator-alice",
        expected_session_id="sess-02",
        expected_firmware="fw@v3",
    )
    assert rec3.new_segment_id == "seg-003"
    assert any("firmware: fw@v2 -> fw@v3" in d for d in rec3.differences)
    coord.close()


def test_session_ended_commits_tail_batch_before_pausing_and_isolates_analyzer_error() -> None:
    """session_ended 先提交尾批再暂停确认；单任务脚本异常不波及兄弟任务；关闭不停止上游采样。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=5.0)
    b11_tail = _make_wire_batch(batch_seq=11, timestamp=2.0, value=8.0)

    def _flaky_analyzer(window: emberlab.Window) -> dict[str, object]:
        val = float(window.to_numpy("speed")["values"][-1])
        if val > 6.0:
            raise ZeroDivisionError("script boom")
        return {"double": val * 2.0}

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq11",
                batches=[b11_tail],
                poll_status="session_ended",
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        t_good = coord.register_task("good", emberlab.StreamPolicyConfig(gap_policy="stop"))
        t_bad = coord.register_task(
            "bad-script",
            emberlab.StreamPolicyConfig(gap_policy="stop"),
            analyzer=_flaky_analyzer,
        )

        coord.step_pull(timeout_ms=0)
        assert coord.task_results(t_bad)[0].custom_output == {"double": 10.0}

        end_step = coord.step_pull(timeout_ms=0)
        assert end_step.triggered_confirmation is not None
        assert end_step.triggered_confirmation.trigger == "session_ended"

        # 正常兄弟任务收到了尾批 seq=11，再转入 awaiting_reconfirm。
        assert [r.batch_seqs for r in coord.task_results(t_good)] == [(10,), (11,)]
        assert coord.task_status(t_good).task_state == "awaiting_reconfirm"
        assert coord.task_status(t_good).last_valid_sample_time == pytest.approx(2.0)

        # 异常任务隔离在 failed，保留最后有效时间 1.0 与错误定位信息。
        st_bad = coord.task_status(t_bad)
        assert st_bad.task_state == "failed"
        assert st_bad.last_error is not None and "ZeroDivisionError" in st_bad.last_error
        assert st_bad.is_stale is True
        assert st_bad.last_valid_sample_time == pytest.approx(1.0)

        unsub_resp = coord.close()
        assert unsub_resp is not None
        assert unsub_resp["result"]["sampling_stopped"] is False  # type: ignore[index]
        assert unsub_resp["result"]["other_consumers_affected"] is False  # type: ignore[index]


def test_parse_bridge_history_query_response_fail_closed() -> None:
    """lab.history.query 解析器对非法截断标记、倒置时间、时钟不匹配与样本类型错误 fail-closed。"""
    sub = emberlab.parse_bridge_subscription(_make_subscribe_envelope())
    ok_env = _make_history_envelope(
        batches=[_make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)]
    )
    page = emberlab.parse_bridge_history_query_response(ok_env, sub.channels)
    assert page.truncated is False
    assert len(page.batches) == 1

    bad_cases: list[dict[str, object]] = [
        {"ok": False, "error": {"code": "ERR"}},
        {
            "ok": True,
            "result": {
                **ok_env["result"],  # type: ignore[dict-item]
                "truncated": "false",
            },
        },
        {
            "ok": True,
            "result": {
                **ok_env["result"],  # type: ignore[dict-item]
                "earliest_available_time": 5.0,
                "latest_available_time": 1.0,
            },
        },
        {
            "ok": True,
            "result": {
                **ok_env["result"],  # type: ignore[dict-item]
                "clock_source": "host_wall",
                "time_source_role": "device_sampling",
            },
        },
    ]
    for bad in bad_cases:
        with pytest.raises(emberlab.ContractValidationError):
            emberlab.parse_bridge_history_query_response(bad, sub.channels)


class _LoopbackBridgeServer(ThreadingHTTPServer):
    """本地 127.0.0.1 无设备回环 Bridge 服务器（仅使用测试临时令牌）。"""

    def __init__(self, token: str, handler_fn: Any) -> None:
        self.expected_token = token
        self.handler_fn = handler_fn
        self.calls: list[str] = []
        super().__init__(("127.0.0.1", 0), _LoopbackBridgeHandler)


class _LoopbackBridgeHandler(BaseHTTPRequestHandler):
    """回环 Bridge HTTP JSON-RPC 处理器。"""

    server: _LoopbackBridgeServer

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            self._reply(401, {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "denied"}})
            return
        method = str(body.get("method") or "")
        self.server.calls.append(method)
        payload = self.server.handler_fn(method, body.get("params") or {})
        self._reply(200, payload)

    def _reply(self, code: int, payload: dict[str, object]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def test_local_http_loopback_end_to_end_policies_and_cross_session_recovery(
    tmp_path: Path,
) -> None:
    """本地 127.0.0.1 HTTP 回环验证：策略对照、批处理、跨会话分段恢复、JSON 序列化与零凭据泄露。"""
    workspace = tmp_path / "isolated_proj"
    workspace.mkdir()
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    test_token = "loopback-only-test-token-t17"

    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    b20 = _make_wire_batch(
        batch_seq=1,
        timestamp=0.5,
        value=88.0,
        session_id="sess-t17-02",
        subscription_id="sub-t17-02",
    )

    state: dict[str, Any] = {
        "session": "sess-t17-01",
        "pull_idx": 0,
        "sub2_pulled": False,
        "sampling_stopped": False,
    }
    pulls_s1 = [
        _make_pull_envelope(
            cursor="cur:sess-t17-01:rev0:seq9",
            next_cursor="cur:sess-t17-01:rev0:seq10",
            batches=[b10],
            has_more=True,
        ),
        _make_pull_envelope(
            cursor="cur:sess-t17-01:rev0:seq10",
            next_cursor="cur:sess-t17-01:rev0:seq12",
            batches=[b12],
            has_more=True,
        ),
        _make_pull_envelope(
            cursor="cur:sess-t17-01:rev0:seq12",
            next_cursor="cur:sess-t17-01:rev0:seq13",
            batches=[b13],
            has_more=False,
        ),
        {
            "ok": False,
            "error": {
                "code": "SESSION_CHANGED",
                "message": "Session switched to sess-t17-02",
                "details": {
                    "session_id": "sess-t17-01",
                    "current_session_id": "sess-t17-02",
                    "subscription_id": "sub-t17-01",
                    "requested_cursor": "cur:sess-t17-01:rev0:seq13",
                    "clock_source": "device_monotonic",
                    "time_source_role": "device_sampling",
                    "time_unit": "s",
                    "missing_sample_count": None,
                },
            },
        },
    ]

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
            if state["session"] == "sess-t17-01":
                return _make_subscribe_envelope(
                    session_id="sess-t17-01",
                    subscription_id="sub-t17-01",
                    firmware="fw-loopback@1.0",
                )
            return _make_subscribe_envelope(
                session_id="sess-t17-02",
                subscription_id="sub-t17-02",
                firmware="fw-loopback@2.0",
                initial_cursor="cur:sess-t17-02:rev0:seq0",
            )
        if method == "lab.pull":
            if params.get("subscription_id") == "sub-t17-01":
                idx = state["pull_idx"]
                state["pull_idx"] = idx + 1
                return pulls_s1[idx]
            return _make_pull_envelope(
                session_id="sess-t17-02",
                subscription_id="sub-t17-02",
                cursor="cur:sess-t17-02:rev0:seq0",
                next_cursor="cur:sess-t17-02:rev0:seq1",
                batches=[b20],
            )
        if method == "lab.history.query":
            return _make_history_envelope(batches=[b11], truncated=False)
        if method == "lab.unsubscribe":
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

    server = _LoopbackBridgeServer(test_token, _dispatch)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        instance_id = "48c61bce000000000000000000000017"
        reg_file = registry_dir / f"{instance_id}.json"
        reg_file.write_text(
            json.dumps(
                {
                    "instanceId": instance_id,
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "host": "127.0.0.1",
                    "port": port,
                    "token": test_token,
                    "pid": os.getpid(),
                    "hostApp": "T17-Loopback",
                    "primaryWorkspace": str(workspace.resolve()),
                    "workspaceFolders": [str(workspace.resolve())],
                    "agentAccess": "enabled",
                }
            ),
            encoding="utf-8",
        )
        probe = EmberProbeBridgeProbe(
            env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)},
            registry_dir=registry_dir,
        )

        stream1 = emberlab.open_live_stream(
            workspace=workspace,
            channels=["motor.speed"],
            consumer_id="emberlab-t17",
            expected_session_id="sess-t17-01",
            probe=probe,
        )
        coord = emberlab.LiveStreamTaskCoordinator(stream1)
        t_latest = coord.register_task(
            "latest-b2", emberlab.StreamPolicyConfig(gap_policy="latest", batch_size=2)
        )
        t_complete = coord.register_task(
            "complete-b2", emberlab.StreamPolicyConfig(gap_policy="complete", batch_size=2)
        )
        t_stop = coord.register_task(
            "stop-b2", emberlab.StreamPolicyConfig(gap_policy="stop", batch_size=2)
        )

        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)
        switch_step = coord.step_pull(timeout_ms=0)
        assert switch_step.triggered_confirmation is not None
        assert switch_step.triggered_confirmation.trigger == "session_changed"

        state["session"] = "sess-t17-02"
        stream2 = emberlab.open_live_stream(
            workspace=workspace,
            channels=["motor.speed"],
            consumer_id="emberlab-t17",
            expected_session_id="sess-t17-02",
            probe=probe,
        )
        rec = coord.confirm_recovery(
            stream2,
            confirmed=True,
            confirmed_by="loopback-verifier",
            expected_session_id="sess-t17-02",
            expected_firmware="fw-loopback@2.0",
        )
        assert rec.silent_stitching_occurred is False
        assert set(rec.resumed_task_ids) == {t_latest, t_complete}
        assert rec.unchanged_paused_task_ids == (t_stop,)

        coord.step_pull(timeout_ms=0)
        statuses = coord.all_task_statuses()
        serialized = json.dumps(
            {
                "statuses": {k: v.to_dict() for k, v in statuses.items()},
                "recovery": [r.to_dict() for r in coord.recovery_records],
                "segments": [s.to_dict() for s in coord.segments],
            },
            ensure_ascii=False,
            allow_nan=False,
        )
        assert test_token not in serialized
        coord.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_t17_optional_upstream_dev_copy_loopback_slow_consumer_and_elf_switch(
    tmp_path: Path,
) -> None:
    """可选联调测试：指定 EMBERPROBE_UPSTREAM_DEV_DIR 时，对接 T11 上游开发副本回环验证 A5。"""
    raw_dev = os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", "").strip()
    if not raw_dev:
        pytest.skip("未设置 EMBERPROBE_UPSTREAM_DEV_DIR，跳过真实上游开发副本联调回环测试")

    t11 = _load_t11_verifier()
    dev_dir, _ = t11.resolve_upstream_paths(raw_dev, None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    registry_dir = tmp_path / "reg"

    with t11.DevCopyBridgeRunner(dev_dir, registry_dir, workspace) as runner:
        runner.control({"action": "start_sampling"})
        probe = EmberProbeBridgeProbe(
            env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)},
            registry_dir=registry_dir,
        )
        stream1 = emberlab.open_live_stream(
            workspace=workspace,
            channels=["motor_speed"],
            consumer_id="emberlab-t17-upstream",
            probe=probe,
        )
        coord = emberlab.LiveStreamTaskCoordinator(stream1)
        t_latest = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        t_comp = coord.register_task("complete", emberlab.StreamPolicyConfig(gap_policy="complete"))
        t_stop = coord.register_task("stop", emberlab.StreamPolicyConfig(gap_policy="stop"))

        # 注入 1 批正常样本并消费。
        runner.control(
            {
                "action": "emit_sample",
                "t": 1735171200001.0,
                "samples": [{"name": "motor_speed", "value": 1000.0}],
            }
        )
        coord.step_pull(timeout_ms=0)
        assert coord.task_status(t_latest).last_valid_sample_time == pytest.approx(1735171200001.0)

        # 连续注入多批使上游环形缓冲（默认 3 批）淘汰旧游标 -> 触发 CURSOR_EXPIRED 且上游不阻塞。
        for idx in range(2, 7):
            runner.control(
                {
                    "action": "emit_sample",
                    "t": 1735171200000.0 + idx,
                    "samples": [{"name": "motor_speed", "value": 1000.0 + idx}],
                }
            )
        state_mid = runner.control({"action": "state"})
        assert state_mid["backpressured"] is False

        exp_step = coord.step_pull(timeout_ms=0)
        assert exp_step.resubscribed_same_session is True
        assert coord.task_status(t_stop).task_state == "paused"
        assert coord.task_status(t_comp).task_state == "paused"
        assert coord.task_status(t_comp).pause_reason == "backfill_failed"
        assert coord.task_status(t_latest).task_state == "running"
        assert len(coord.task_status(t_latest).skipped_ranges) == 1

        # 同会话重订阅后上游新序列从 seq=1 起算，Latest 任务正常接收新样本无冲突。
        runner.control(
            {
                "action": "emit_sample",
                "t": 1735171200010.0,
                "samples": [{"name": "motor_speed", "value": 1010.0}],
            }
        )
        coord.step_pull(timeout_ms=0)
        assert coord.task_status(t_latest).last_valid_sample_time == pytest.approx(1735171200010.0)

        # 注入 ELF 固件变更 -> 触发 SESSION_CHANGED -> Latest 也暂停待确认。
        runner.control({"action": "change_elf", "sha256": "99999999999999999999999999999999"})
        elf_step = coord.step_pull(timeout_ms=0)
        assert elf_step.triggered_confirmation is not None
        assert elf_step.triggered_confirmation.trigger == "session_changed"
        assert coord.task_status(t_latest).task_state == "awaiting_reconfirm"

        # 确认后在新会话开启 seg-002，验证无静默拼接且关闭不停止上游采样。
        stream2 = emberlab.open_live_stream(
            workspace=workspace,
            channels=["motor_speed"],
            consumer_id="emberlab-t17-upstream",
            probe=probe,
        )
        rec = coord.confirm_recovery(
            stream2,
            confirmed=True,
            confirmed_by="t17-upstream-test",
            expected_session_id=stream2.session.session_id,
            expected_firmware=stream2.session.firmware,
        )
        assert rec.new_segment_id == "seg-002"
        assert rec.silent_stitching_occurred is False
        coord.close()
        final_state = runner.control({"action": "state"})
        assert final_state["sampling_running"] is True
        assert final_state["session_stopped"] is False


def test_same_page_prefix_before_seq_gap_for_latest_complete_and_stop() -> None:
    """回归 1a：已接受 b9，同页返回 [b10, b12]（缺 11）时先提交前缀 b10 再准确按 (11,11) 处置。"""
    b9 = _make_wire_batch(batch_seq=9, timestamp=1.0, value=9.0)
    b10 = _make_wire_batch(batch_seq=10, timestamp=2.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=3.0, value=11.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=4.0, value=12.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=5.0, value=13.0)

    def _run(policy: emberlab.GapPolicy, hist_batches: list[dict[str, object]]):
        client = emberlab.ContractBridgeRpcClient(
            subscribe_response=_make_subscribe_envelope(
                initial_cursor="cur:sess-t17-01:rev0:seq8"
            ),
            pull_responses=[
                _make_pull_envelope(
                    cursor="cur:sess-t17-01:rev0:seq8",
                    next_cursor="cur:sess-t17-01:rev0:seq9",
                    batches=[b9],
                ),
                _make_pull_envelope(
                    cursor="cur:sess-t17-01:rev0:seq9",
                    next_cursor="cur:sess-t17-01:rev0:seq12",
                    batches=[b10, b12],
                ),
                _make_pull_envelope(
                    cursor="cur:sess-t17-01:rev0:seq12",
                    next_cursor="cur:sess-t17-01:rev0:seq13",
                    batches=[b13],
                ),
            ],
            history_query_response=_make_history_envelope(batches=hist_batches, truncated=False),
        )
        with emberlab.open_live_stream(
            rpc_client=client, channels=["motor.speed"], consumer_id="emberlab-t17"
        ) as stream:
            coord = emberlab.LiveStreamTaskCoordinator(stream)
            tid = coord.register_task(policy, emberlab.StreamPolicyConfig(gap_policy=policy))
            coord.step_pull(timeout_ms=0)
            coord.step_pull(timeout_ms=0)
            if coord.task_status(tid).task_state == "running":
                coord.step_pull(timeout_ms=0)
            return (coord.task_status(tid), coord.task_results(tid))

    st_lat, res_lat = _run("latest", [b11])
    assert st_lat.task_state == "running"
    assert st_lat.skipped_ranges[0].missing_seq_range == (11, 11)
    assert [r.batch_seqs for r in res_lat] == [(9,), (10,), (12,), (13,)]
    assert "discontinuous" in res_lat[2].quality_flags

    st_ok, res_ok = _run("complete", [b11])
    assert st_ok.task_state == "running"
    assert st_ok.backfill_attempts[0].succeeded is True
    assert st_ok.backfill_attempts[0].requested_seq_range == (11, 11)
    assert st_ok.backfill_attempts[0].backfilled_batch_seqs == (11,)
    assert [r.batch_seqs for r in res_ok] == [(9,), (10,), (11,), (12,), (13,)]
    assert all(r.quality_flags == ("valid",) for r in res_ok)

    st_fail, res_fail = _run("complete", [])
    assert st_fail.task_state == "paused"
    assert st_fail.pause_reason == "backfill_failed"
    assert st_fail.backfill_attempts[0].requested_seq_range == (11, 11)
    assert [r.batch_seqs for r in res_fail] == [(9,), (10,)]

    st_stop, res_stop = _run("stop", [b11])
    assert st_stop.task_state == "paused"
    assert st_stop.pause_reason == "gap_detected"
    assert st_stop.gap_events[0].missing_seq_range == (11, 11)
    assert [r.batch_seqs for r in res_stop] == [(9,), (10,)]


def test_initial_page_gap_multi_gap_page_and_atomic_stream_commit() -> None:
    """回归 1b：无历史批次首页 [12,14]、同页双缺口 [10,12,14] 及底层流提交失败原子无残留。"""
    b12 = _make_wire_batch(batch_seq=12, timestamp=1.0, value=12.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=2.0, value=13.0)
    b14 = _make_wire_batch(batch_seq=14, timestamp=3.0, value=14.0)

    # 1. 尚无已接受批次（highest=None），首页即返回 [b12, b14]。
    client_init = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(initial_cursor="cur:sess-t17-01:rev0:seq0"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq0",
                next_cursor="cur:sess-t17-01:rev0:seq14",
                batches=[b12, b14],
            )
        ],
        history_query_response=_make_history_envelope(batches=[b13], truncated=False),
    )
    with emberlab.open_live_stream(
        rpc_client=client_init, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_init:
        coord = emberlab.LiveStreamTaskCoordinator(stream_init)
        t_lat = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        t_comp = coord.register_task("complete", emberlab.StreamPolicyConfig(gap_policy="complete"))
        t_stop = coord.register_task("stop", emberlab.StreamPolicyConfig(gap_policy="stop"))
        coord.step_pull(timeout_ms=0)

        assert coord.task_status(t_stop).task_state == "paused"
        assert coord.task_status(t_stop).gap_events[0].missing_seq_range == (13, 13)
        assert [r.batch_seqs for r in coord.task_results(t_stop)] == [(12,)]
        assert [r.batch_seqs for r in coord.task_results(t_lat)] == [(12,), (14,)]
        assert coord.task_status(t_lat).skipped_ranges[0].missing_seq_range == (13, 13)
        assert [r.batch_seqs for r in coord.task_results(t_comp)] == [(12,), (13,), (14,)]

    # 2. 同页双缺口 [b10, b12, b14]：Latest 记两段跳过、Complete 补齐两段、Stop 首缺口暂停。
    b9_mg = _make_wire_batch(batch_seq=9, timestamp=1.0, value=9.0)
    b10_mg = _make_wire_batch(batch_seq=10, timestamp=2.0, value=10.0)
    b11_mg = _make_wire_batch(batch_seq=11, timestamp=3.0, value=11.0)
    b12_mg = _make_wire_batch(batch_seq=12, timestamp=4.0, value=12.0)
    b13_mg = _make_wire_batch(batch_seq=13, timestamp=5.0, value=13.0)
    b14_mg = _make_wire_batch(batch_seq=14, timestamp=6.0, value=14.0)
    client_mg = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(initial_cursor="cur:sess-t17-01:rev0:seq8"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq8",
                next_cursor="cur:sess-t17-01:rev0:seq9",
                batches=[b9_mg],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq14",
                batches=[b10_mg, b12_mg, b14_mg],
            ),
        ],
        history_query_response=_make_history_envelope(batches=[b11_mg, b13_mg], truncated=False),
    )
    with emberlab.open_live_stream(
        rpc_client=client_mg, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_mg:
        coord_mg = emberlab.LiveStreamTaskCoordinator(stream_mg)
        t_lat_mg = coord_mg.register_task(
            "latest-mg", emberlab.StreamPolicyConfig(gap_policy="latest")
        )
        t_comp_mg = coord_mg.register_task(
            "complete-mg", emberlab.StreamPolicyConfig(gap_policy="complete")
        )
        t_stop_mg = coord_mg.register_task(
            "stop-mg", emberlab.StreamPolicyConfig(gap_policy="stop")
        )
        coord_mg.step_pull(timeout_ms=0)
        coord_mg.step_pull(timeout_ms=0)

        assert [r.missing_seq_range for r in coord_mg.task_status(t_lat_mg).skipped_ranges] == [
            (11, 11),
            (13, 13),
        ]
        res_lat_mg = coord_mg.task_results(t_lat_mg)
        assert [r.batch_seqs for r in res_lat_mg] == [(9,), (10,), (12,), (14,)]
        assert "discontinuous" in res_lat_mg[2].quality_flags
        assert "discontinuous" in res_lat_mg[3].quality_flags

        assert [
            a.backfilled_batch_seqs for a in coord_mg.task_status(t_comp_mg).backfill_attempts
        ] == [(11,), (13,)]
        res_comp_mg = coord_mg.task_results(t_comp_mg)
        assert [r.batch_seqs for r in res_comp_mg] == [
            (9,),
            (10,),
            (11,),
            (12,),
            (13,),
            (14,),
        ]
        assert all(r.quality_flags == ("valid",) for r in res_comp_mg)

        st_stop_mg = coord_mg.task_status(t_stop_mg)
        assert st_stop_mg.task_state == "paused"
        assert st_stop_mg.pause_reason == "gap_detected"
        assert st_stop_mg.gap_events[0].missing_seq_range == (11, 11)
        assert [r.batch_seqs for r in coord_mg.task_results(t_stop_mg)] == [(9,), (10,)]

    # 3. 底层流提交因超预算失败时，任务状态与结果必须保持原子未变更。
    b9 = _make_wire_batch(batch_seq=9, timestamp=1.0, value=9.0)
    b11_huge_cursor = _make_wire_batch(batch_seq=11, timestamp=3.0, value=11.0)
    b11_huge_cursor["cursor"] = "cur:sess-t17-01:rev0:" + ("x" * 2600)
    client_atom = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(initial_cursor="cur:sess-t17-01:rev0:seq8"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq8",
                next_cursor="cur:sess-t17-01:rev0:seq9",
                batches=[b9],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor=str(b11_huge_cursor["cursor"]),
                batches=[b11_huge_cursor],
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client_atom,
        channels=["motor.speed"],
        consumer_id="emberlab-t17",
        cache_budget=emberlab.CacheBudget(max_bytes=emberlab.MIN_CACHE_BYTES),
    ) as stream_atom:
        coord_atom = emberlab.LiveStreamTaskCoordinator(stream_atom)
        tid = coord_atom.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        coord_atom.step_pull(timeout_ms=0)
        with pytest.raises(ValueError, match="总缓存预算"):
            coord_atom.step_pull(timeout_ms=0)
        assert [r.batch_seqs for r in coord_atom.task_results(tid)] == [(9,)]
        assert coord_atom.task_status(tid).skipped_ranges == ()


def test_cursor_expired_earliest_differs_from_latest_covers_full_retained_range() -> None:
    """回归 2：CURSOR_EXPIRED earliest=seq12 != latest=seq13 时绝不静默丢弃 b12/b13。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    b_new = _make_wire_batch(
        batch_seq=1,
        timestamp=10.0,
        value=100.0,
        subscription_id="sub-t17-02",
    )
    expired_env = _make_cursor_expired_envelope(
        requested_cursor="cur:sess-t17-01:rev0:seq10",
        earliest_cursor="cur:sess-t17-01:rev0:seq12",
        latest_cursor="cur:sess-t17-01:rev0:seq13",
    )

    def _run_case(
        policies: list[emberlab.GapPolicy],
        hist_batches: list[dict[str, object]],
    ) -> tuple[
        dict[str, emberlab.TaskStatusSnapshot],
        dict[str, tuple[emberlab.TaskResultRecord, ...]],
        bool,
        str,
    ]:
        sub_n = {"n": 0}

        def _sub(_params: dict[str, object]) -> dict[str, object]:
            sub_n["n"] += 1
            if sub_n["n"] == 1:
                return _make_subscribe_envelope(
                    subscription_id="sub-t17-01",
                    initial_cursor="cur:sess-t17-01:rev0:seq9",
                )
            return _make_subscribe_envelope(
                subscription_id="sub-t17-02",
                initial_cursor="cur:sess-t17-01:rev0:seq0",
            )

        client = emberlab.ContractBridgeRpcClient(
            subscribe_response=_sub,
            pull_responses=[
                _make_pull_envelope(
                    subscription_id="sub-t17-01",
                    cursor="cur:sess-t17-01:rev0:seq9",
                    next_cursor="cur:sess-t17-01:rev0:seq10",
                    batches=[b10],
                ),
                expired_env,
                _make_pull_envelope(
                    subscription_id="sub-t17-02",
                    cursor="cur:sess-t17-01:rev0:seq0",
                    next_cursor="cur:sess-t17-01:rev0:seq1",
                    batches=[b_new],
                ),
            ],
            history_query_response=_make_history_envelope(
                subscription_id="sub-t17-01", batches=hist_batches, truncated=False
            ),
        )
        with emberlab.open_live_stream(
            rpc_client=client, channels=["motor.speed"], consumer_id="emberlab-t17"
        ) as stream:
            coord = emberlab.LiveStreamTaskCoordinator(stream)
            tids = {
                p: coord.register_task(p, emberlab.StreamPolicyConfig(gap_policy=p))
                for p in policies
            }
            coord.step_pull(timeout_ms=0)
            exp_step = coord.step_pull(timeout_ms=0)
            if exp_step.resubscribed_same_session:
                coord.step_pull(timeout_ms=0)
            statuses = {p: coord.task_status(tid) for p, tid in tids.items()}
            results = {p: coord.task_results(tid) for p, tid in tids.items()}
            return (
                statuses,
                results,
                exp_step.resubscribed_same_session,
                coord.stream.live_source.subscription_id,
            )

    # 1. 正例：历史含 b11..b13 -> Complete 完整补齐 11..13 再接 b1；Latest 跳过记录覆盖 (11,13)。
    st_ok, res_ok, resub_ok, sub_id_ok = _run_case(
        ["latest", "complete", "stop"], [b11, b12, b13]
    )
    assert resub_ok is True and sub_id_ok == "sub-t17-02"
    assert st_ok["complete"].task_state == "running"
    assert st_ok["complete"].backfill_attempts[0].requested_seq_range == (11, 13)
    assert st_ok["complete"].backfill_attempts[0].backfilled_batch_seqs == (11, 12, 13)
    assert [r.batch_seqs for r in res_ok["complete"]] == [(10,), (11,), (12,), (13,), (1,)]
    assert "discontinuous" in res_ok["complete"][-1].quality_flags
    assert st_ok["latest"].task_state == "running"
    assert st_ok["latest"].skipped_ranges[0].missing_seq_range == (11, 13)
    assert st_ok["latest"].skipped_ranges[0].to_cursor == "cur:sess-t17-01:rev0:seq13"
    assert [r.batch_seqs for r in res_ok["latest"]] == [(10,), (1,)]
    assert st_ok["stop"].task_state == "paused"
    assert [r.batch_seqs for r in res_ok["stop"]] == [(10,)]

    # 2. 反例：历史仅含 b11（缺少保留批 b12、b13）-> Complete 必须暂停且不关闭替换旧订阅！
    st_fail, res_fail, resub_fail, sub_id_fail = _run_case(["complete"], [b11])
    assert resub_fail is False
    assert sub_id_fail == "sub-t17-01"
    assert st_fail["complete"].task_state == "paused"
    assert st_fail["complete"].pause_reason == "backfill_failed"
    assert st_fail["complete"].backfill_attempts[0].requested_seq_range == (11, 13)
    assert [r.batch_seqs for r in res_fail["complete"]] == [(10,)]


def test_seq_gap_candidate_batch_missing_and_discontinuous_semantics_enforced() -> None:
    """回归 3：跳号后继候选批自身的 missing/discontinuous 仍须严格走逐批策略与批处理规则。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12_missing = _make_wire_batch(
        batch_seq=12,
        timestamp=3.0,
        value=None,
        valid=False,
        missing=True,
    )
    b12_repaired = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)

    # 1. 历史仅含 b11（无法修复 b12 的缺失样本）-> Complete 补齐 11 后因 b12 缺失而暂停；
    #    Latest 同时记录 batch_seq_gap 与 missing_samples 两条缺口事件。
    client_fail = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12_missing],
            ),
        ],
        history_query_response=_make_history_envelope(batches=[b11], truncated=False),
    )
    with emberlab.open_live_stream(
        rpc_client=client_fail, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_fail:
        coord = emberlab.LiveStreamTaskCoordinator(stream_fail)
        t_comp = coord.register_task("complete", emberlab.StreamPolicyConfig(gap_policy="complete"))
        t_lat = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)

        st_comp = coord.task_status(t_comp)
        assert st_comp.task_state == "paused"
        assert st_comp.pause_reason == "backfill_failed"
        assert [r.batch_seqs for r in coord.task_results(t_comp)] == [(10,), (11,)]

        st_lat = coord.task_status(t_lat)
        assert st_lat.task_state == "running"
        assert [e.gap_kind for e in st_lat.gap_events] == ["batch_seq_gap", "missing_samples"]
        assert "discontinuous" in coord.task_results(t_lat)[-1].quality_flags
        assert "missing" in coord.task_results(t_lat)[-1].quality_flags

    # 2. 历史同时含 b11 与有效 b12（叠加 batch_size=2）-> Complete 补齐 11 并修复 12。
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    client_ok = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq10",
                batches=[b10],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq10",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12_missing],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq12",
                next_cursor="cur:sess-t17-01:rev0:seq13",
                batches=[b13],
            ),
        ],
        history_query_response=_make_history_envelope(
            batches=[b11, b12_repaired], truncated=False
        ),
    )
    with emberlab.open_live_stream(
        rpc_client=client_ok, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream_ok:
        coord_ok = emberlab.LiveStreamTaskCoordinator(stream_ok)
        tid = coord_ok.register_task(
            "complete-b2", emberlab.StreamPolicyConfig(gap_policy="complete", batch_size=2)
        )
        coord_ok.step_pull(timeout_ms=0)
        coord_ok.step_pull(timeout_ms=0)
        coord_ok.step_pull(timeout_ms=0)
        assert coord_ok.task_status(tid).task_state == "running"
        res = coord_ok.task_results(tid)
        assert [r.batch_seqs for r in res] == [(10, 11), (12, 13)]
        assert all(r.missing_count == 0 and r.quality_flags == ("valid",) for r in res)


def test_latest_gap_skip_preserves_original_digest_for_idempotent_retransmit() -> None:
    """回归 4：Latest 跳缺口不改写原始批次摘要，后续重传原始 b12 计幂等重传且绝不判冲突。"""
    b9 = _make_wire_batch(batch_seq=9, timestamp=1.0, value=9.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=4.0, value=12.0)

    client = emberlab.ContractBridgeRpcClient(
        subscribe_response=_make_subscribe_envelope(initial_cursor="cur:sess-t17-01:rev0:seq8"),
        pull_responses=[
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq8",
                next_cursor="cur:sess-t17-01:rev0:seq9",
                batches=[b9],
            ),
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12],
            ),
            # 使用旧游标重传原始 b12（discontinuous=False, boundary_reason=None）。
            _make_pull_envelope(
                cursor="cur:sess-t17-01:rev0:seq9",
                next_cursor="cur:sess-t17-01:rev0:seq12",
                batches=[b12],
            ),
        ],
    )
    with emberlab.open_live_stream(
        rpc_client=client, channels=["motor.speed"], consumer_id="emberlab-t17"
    ) as stream:
        coord = emberlab.LiveStreamTaskCoordinator(stream)
        tid = coord.register_task("latest", emberlab.StreamPolicyConfig(gap_policy="latest"))
        coord.step_pull(timeout_ms=0)
        coord.step_pull(timeout_ms=0)

        # 断点由独立 SessionBoundary 呈现，冻结窗口仍带 discontinuous。
        res_before = coord.task_results(tid)
        assert [r.batch_seqs for r in res_before] == [(9,), (12,)]
        assert "discontinuous" in res_before[1].quality_flags

        # 重传原始 b12 必须按幂等重传处理，不报 BATCH_PAYLOAD_CONFLICT，不重复产出。
        retransmit_step = coord.step_pull(
            cursor="cur:sess-t17-01:rev0:seq9",
            timeout_ms=0,
        )
        assert retransmit_step.pull_step.outcome.ok is True
        assert retransmit_step.pull_step.outcome.error_code is None
        assert retransmit_step.pull_step.outcome.retransmitted_batch_seqs == (12,)
        assert stream.retransmit_count == 1
        assert len(coord.task_results(tid)) == 2


def test_cursor_expired_replacement_initial_cursor_above_old_latest() -> None:
    """回归 5：重订阅 initial_cursor(seq14) 高于旧 latest(seq13) 时，覆盖 11..14 不静默丢 14。"""
    b10 = _make_wire_batch(batch_seq=10, timestamp=1.0, value=10.0)
    b11 = _make_wire_batch(batch_seq=11, timestamp=2.0, value=20.0)
    b12 = _make_wire_batch(batch_seq=12, timestamp=3.0, value=30.0)
    b13 = _make_wire_batch(batch_seq=13, timestamp=4.0, value=40.0)
    b14 = _make_wire_batch(batch_seq=14, timestamp=5.0, value=50.0)
    b15 = _make_wire_batch(
        batch_seq=15,
        timestamp=6.0,
        value=60.0,
        subscription_id="sub-t17-02",
    )
    expired_env = _make_cursor_expired_envelope(
        requested_cursor="cur:sess-t17-01:rev0:seq10",
        earliest_cursor="cur:sess-t17-01:rev0:seq12",
        latest_cursor="cur:sess-t17-01:rev0:seq13",
    )

    def _run(policies: list[emberlab.GapPolicy], hist_batches: list[dict[str, object]]):
        sub_n = {"n": 0}

        def _sub(_params: dict[str, object]) -> dict[str, object]:
            sub_n["n"] += 1
            if sub_n["n"] == 1:
                return _make_subscribe_envelope(
                    subscription_id="sub-t17-01",
                    initial_cursor="cur:sess-t17-01:rev0:seq9",
                )
            return _make_subscribe_envelope(
                subscription_id="sub-t17-02",
                initial_cursor="cur:sess-t17-01:rev0:seq14",
            )

        client = emberlab.ContractBridgeRpcClient(
            subscribe_response=_sub,
            pull_responses=[
                _make_pull_envelope(
                    subscription_id="sub-t17-01",
                    cursor="cur:sess-t17-01:rev0:seq9",
                    next_cursor="cur:sess-t17-01:rev0:seq10",
                    batches=[b10],
                ),
                expired_env,
                _make_pull_envelope(
                    subscription_id="sub-t17-02",
                    cursor="cur:sess-t17-01:rev0:seq14",
                    next_cursor="cur:sess-t17-01:rev0:seq15",
                    batches=[b15],
                ),
            ],
            history_query_response=_make_history_envelope(
                subscription_id="sub-t17-01", batches=hist_batches, truncated=False
            ),
        )
        with emberlab.open_live_stream(
            rpc_client=client, channels=["motor.speed"], consumer_id="emberlab-t17"
        ) as stream:
            coord = emberlab.LiveStreamTaskCoordinator(stream)
            tids = {
                p: coord.register_task(p, emberlab.StreamPolicyConfig(gap_policy=p))
                for p in policies
            }
            coord.step_pull(timeout_ms=0)
            exp_step = coord.step_pull(timeout_ms=0)
            if exp_step.resubscribed_same_session:
                coord.step_pull(timeout_ms=0)
            return (
                {p: coord.task_status(tid) for p, tid in tids.items()},
                {p: coord.task_results(tid) for p, tid in tids.items()},
                exp_step.resubscribed_same_session,
                coord.stream.live_source.subscription_id,
            )

    # 1. 正例：历史含 b11..b14 -> Complete 补齐 (11,14) 接 b15；Latest 跳过记录覆盖 (11,14)。
    st_ok, res_ok, resub_ok, sub_ok = _run(["complete", "latest"], [b11, b12, b13, b14])
    assert resub_ok is True and sub_ok == "sub-t17-02"
    assert st_ok["complete"].task_state == "running"
    assert st_ok["complete"].backfill_attempts[0].requested_seq_range == (11, 14)
    assert st_ok["complete"].backfill_attempts[0].backfilled_batch_seqs == (11, 12, 13, 14)
    assert [r.batch_seqs for r in res_ok["complete"]] == [
        (10,),
        (11,),
        (12,),
        (13,),
        (14,),
        (15,),
    ]
    assert all(r.quality_flags == ("valid",) for r in res_ok["complete"])

    assert st_ok["latest"].task_state == "running"
    assert st_ok["latest"].skipped_ranges[0].missing_seq_range == (11, 14)
    assert st_ok["latest"].skipped_ranges[0].to_cursor == "cur:sess-t17-01:rev0:seq14"
    assert [r.batch_seqs for r in res_ok["latest"]] == [(10,), (15,)]
    assert "discontinuous" in res_ok["latest"][1].quality_flags

    # 2. 反例：历史缺 b14（仅 b11..b13）-> Complete 必须暂停并报告 (11,14)，不替换旧订阅。
    st_fail, res_fail, resub_fail, sub_fail = _run(["complete"], [b11, b12, b13])
    assert resub_fail is False and sub_fail == "sub-t17-01"
    assert st_fail["complete"].task_state == "paused"
    assert st_fail["complete"].pause_reason == "backfill_failed"
    assert st_fail["complete"].backfill_attempts[0].requested_seq_range == (11, 14)
    assert [r.batch_seqs for r in res_fail["complete"]] == [(10,)]


def test_direct_resubscribe_same_session_transfers_owned_http_client(tmp_path: Path) -> None:
    """回归 6：公开 LiveDataStream.resubscribe_same_session 默认转移 owned HTTP 客户端所有权。"""
    workspace = tmp_path / "owned_ws"
    workspace.mkdir()
    reg_dir = tmp_path / "owned_reg"
    reg_dir.mkdir()
    token = "owned-client-resubscribe-token"
    sub_n = {"n": 0}
    b1 = _make_wire_batch(
        batch_seq=1,
        timestamp=1.0,
        value=42.0,
        subscription_id="sub-owned-2",
    )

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
            sub_n["n"] += 1
            sid = f"sub-owned-{sub_n['n']}"
            return _make_subscribe_envelope(
                subscription_id=sid,
                initial_cursor="cur:sess-t17-01:rev0:seq0",
            )
        if method == "lab.pull":
            return _make_pull_envelope(
                subscription_id=str(params.get("subscription_id") or ""),
                cursor="cur:sess-t17-01:rev0:seq0",
                next_cursor="cur:sess-t17-01:rev0:seq1",
                batches=[b1],
            )
        if method == "lab.unsubscribe":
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

    server = _LoopbackBridgeServer(token, _dispatch)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        instance_id = "48c61bce000000000000000000000018"
        (reg_dir / f"{instance_id}.json").write_text(
            json.dumps(
                {
                    "instanceId": instance_id,
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "host": "127.0.0.1",
                    "port": server.server_address[1],
                    "token": token,
                    "pid": os.getpid(),
                    "hostApp": "T17-Owned-Test",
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
        old_stream = emberlab.open_live_stream(
            workspace=workspace,
            channels=["motor.speed"],
            consumer_id="emberlab-t17",
            probe=probe,
        )
        assert old_stream.live_source.owns_client is True

        # 1. 不转移所有权探测后关闭候选流，旧流仍持有底层 HTTP 客户端。
        probe_cand = old_stream.resubscribe_same_session(transfer_client_ownership=False)
        assert probe_cand.live_source.owns_client is False
        assert old_stream.live_source.owns_client is True
        probe_cand.close()
        assert old_stream.live_source.owns_client is True

        # 2. 默认直接调用 resubscribe_same_session 转移所有权，旧流 close 后新流仍可拉取与释放。
        sub_n["n"] = 1
        new_stream = old_stream.resubscribe_same_session()
        assert old_stream.live_source.owns_client is False
        assert new_stream.live_source.owns_client is True
        old_stream.close()

        step = new_stream.pull_once(timeout_ms=0)
        assert step.outcome.ok is True
        assert step.outcome.accepted_batch_seqs == (1,)
        unsub = new_stream.close()
        assert unsub is not None and unsub["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
