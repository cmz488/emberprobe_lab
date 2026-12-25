"""Bridge 跨语言契约样例、续读游标链、时钟绑定、重传去重与旧版能力边界测试。"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import emberlab
from emberlab.bridge import BridgeDescriptor


class _ContractBridgeServer(ThreadingHTTPServer):
    """本地回环测试用 Bridge HTTP 服务器，模拟基线 48c61bce 或拟议扩展能力。"""

    def __init__(
        self,
        *,
        token: str,
        methods: list[str],
        support_capabilities: bool = True,
    ) -> None:
        self.expected_token = token
        self.methods = list(methods)
        self.support_capabilities = support_capabilities
        self.received_methods: list[str] = []
        super().__init__(("127.0.0.1", 0), _ContractBridgeHandler)


class _ContractBridgeHandler(BaseHTTPRequestHandler):
    """处理 /v1/call 的最小回环路由，复现上游 AgentService.dispatch 行为。"""

    server: _ContractBridgeServer

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw) if raw else {}
        method = str(body.get("method") or "")
        self.server.received_methods.append(method)

        if self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            err_body = {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}}
            self._reply(401, err_body)
            return

        if method == "capabilities" and self.server.support_capabilities:
            self._reply(
                200,
                {
                    "ok": True,
                    "result": {
                        "protocol": 2,
                        "minClientProtocol": 1,
                        "instanceId": "48c61bce000000000000000000000099",
                        "methods": self.server.methods,
                    },
                },
            )
            return

        self._reply(
            400,
            {
                "ok": False,
                "error": {
                    "code": "METHOD_NOT_FOUND",
                    "message": f"Unsupported Agent Bridge method: {method}",
                },
            },
        )

    def _reply(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _RunningContractBridge:
    """带上下文管理的本地回环 Bridge 服务。"""

    def __init__(
        self,
        *,
        token: str,
        methods: list[str],
        support_capabilities: bool = True,
    ) -> None:
        self._server = _ContractBridgeServer(
            token=token,
            methods=methods,
            support_capabilities=support_capabilities,
        )
        self.port = self._server.server_address[1]
        self.received_methods = self._server.received_methods
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RunningContractBridge:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _load_raw_fixture(name: str) -> dict[str, Any]:
    """读取内置契约目录中指定 JSON 样例的可变副本。"""
    path = emberlab.contract_fixture_dir() / name
    return json.loads(path.read_text(encoding="utf-8"))


def _replay_standard_retransmit(
    raw_rt: dict[str, Any],
) -> tuple[emberlab.BridgeSubscription, emberlab.BridgeContinuationTracker]:
    """回放标准 10/11/11/12 重传序列并返回处于 seq12 的跟踪器。"""
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    tracker = emberlab.BridgeContinuationTracker(sub)
    for step in raw_rt["pull_sequence"]:
        outcome = tracker.apply_pull_envelope(step["response"])
        assert outcome.ok is True
    return (sub, tracker)


def test_shared_contract_bundle_validates_and_distinguishes_baseline_vs_proposed() -> None:
    """共享契约样例包应完整通过校验，显式标注基线 commit、现状/拟议边界及全生命周期一致。"""
    fixture_dir = emberlab.contract_fixture_dir()
    assert fixture_dir.is_dir()

    bundle = emberlab.load_bridge_contract_bundle(fixture_dir)
    emberlab.validate_bridge_contract_bundle(bundle)

    baseline = bundle.manifest["upstream_baseline"]
    proposed = bundle.manifest["proposed_extension"]
    assert baseline["commit"] == emberlab.UPSTREAM_BASELINE_COMMIT  # type: ignore[index]
    assert baseline["interface_status"] == "baseline_48c61bce"  # type: ignore[index]
    assert proposed["interface_status"] == "proposed"  # type: ignore[index]
    assert proposed["implemented_in_baseline"] is False  # type: ignore[index]

    sub = emberlab.parse_bridge_subscription(
        bundle.subscription_and_pull["subscribe"]["response"]  # type: ignore[index]
    )
    hq_res = bundle.subscription_and_pull["history_query"]["response"]["result"]  # type: ignore[index]
    unsub_res = bundle.subscription_and_pull["unsubscribe"]["response"]["result"]  # type: ignore[index]
    assert sub.interface_status == "proposed"
    assert sub.session.session_id == "sess-live-001"
    assert hq_res["session_id"] == sub.session.session_id
    assert hq_res["subscription_id"] == sub.subscription_id
    assert unsub_res["subscription_id"] == sub.subscription_id
    assert unsub_res["released"] is True
    assert unsub_res["other_consumers_affected"] is False
    assert unsub_res["sampling_stopped"] is False
    assert sub.subscription_id == "sub-lab-0001"
    assert sub.initial_cursor == "cur:sess-live-001:rev0:seq9"
    assert sub.session.clock_source == "host_monotonic_aligned"
    assert sub.time_source_role == "host_received"
    assert sub.independent_of_chart_ui is True
    assert any(desc.chart_visible for desc in sub.channel_descriptors)
    assert any(not desc.chart_visible for desc in sub.channel_descriptors)
    assert len(sub.rejected_channels) == 1


def test_retransmit_sequence_10_11_11_12_counts_once_and_preserves_same_timestamps() -> None:
    """批次 10、11、11、12 仅计一次重传，合法同时间戳样本均保留且不断言原子同步。"""
    bundle = emberlab.load_bridge_contract_bundle()
    rt_fixture = bundle.retransmit_and_same_timestamp
    sub = emberlab.parse_bridge_subscription(rt_fixture["subscribe_response"])  # type: ignore[index]
    tracker = emberlab.BridgeContinuationTracker(sub)

    outcomes = [
        tracker.apply_pull_envelope(step["response"])
        for step in rt_fixture["pull_sequence"]  # type: ignore[index]
    ]
    assert all(item.ok and item.outcome_kind == "batches" for item in outcomes)
    assert outcomes[0].accepted_batch_seqs == (10,)
    assert outcomes[1].accepted_batch_seqs == (11,)
    assert outcomes[2].accepted_batch_seqs == ()
    assert outcomes[2].retransmitted_batch_seqs == (11,)
    assert outcomes[3].accepted_batch_seqs == (12,)

    expected = rt_fixture["expected"]  # type: ignore[index]
    assert list(tracker.accepted_batch_seqs) == list(expected["accepted_batch_seqs"])
    assert list(tracker.retransmitted_batch_seqs) == list(expected["retransmitted_batch_seqs"])
    assert tracker.retransmit_count == 1
    assert tracker.current_cursor == expected["final_cursor"]

    stream = tracker.to_data_stream()
    window = stream.freeze_window()
    assert window.sample_count == expected["total_sample_count"]
    assert window.batch_seqs == (10, 11, 12)

    current_np = window.to_numpy("motor_current")
    assert current_np["timestamps"].tolist() == list(expected["motor_current_timestamps"])
    assert np.allclose(current_np["values"], np.array(expected["motor_current_values"]))

    voltage_np = window.to_numpy("bus_voltage")
    assert voltage_np["timestamps"].tolist() == [1.0, 1.1, 1.2]
    assert np.allclose(voltage_np["values"], np.array([24.0, 23.95, 24.05]))

    first_sample = tracker.accepted_batches[0].samples[0]
    assert first_sample.probe_read_at == pytest.approx(1.001)
    assert first_sample.host_received_at == pytest.approx(100.12)

    conflict_case = rt_fixture["conflicting_retransmit_case"]  # type: ignore[index]
    conflict_outcome = tracker.apply_pull_envelope(conflict_case["response"])
    assert conflict_outcome.ok is False
    assert conflict_outcome.outcome_kind == "conflict"
    assert conflict_outcome.error_code == "BATCH_PAYLOAD_CONFLICT"
    assert tracker.current_cursor == expected["final_cursor"]
    assert tracker.to_data_stream().freeze_window().sample_count == expected["total_sample_count"]


def test_late_retransmit_keeps_cursor_and_unknown_or_skipped_cursors_are_rejected() -> None:
    """迟到重传不得倒退游标；首包未知游标、跳号、序号倒退及游标倒退均须原子拒绝。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub, tracker = _replay_standard_retransmit(raw_rt)
    assert tracker.current_cursor == "cur:sess-rt-01:rev0:seq12"
    assert tracker.retransmit_count == 1

    # 迟到重传 p[0]（批次 10）：计入第 2 次重传，但 current_cursor 必须保持在 seq12
    late = tracker.apply_pull_envelope(raw_rt["pull_sequence"][0]["response"])
    assert late.ok is True
    assert late.outcome_kind == "batches"
    assert late.retransmitted_batch_seqs == (10,)
    assert late.next_cursor == "cur:sess-rt-01:rev0:seq12"
    assert tracker.retransmit_count == 2
    assert tracker.current_cursor == "cur:sess-rt-01:rev0:seq12"
    assert tracker.accepted_batch_seqs == (10, 11, 12)

    # 首包直接请求未知游标 seq11 试图跳过交付批次 12：必须原子拒绝
    fresh = emberlab.BridgeContinuationTracker(sub)
    skip_to_12 = copy.deepcopy(raw_rt["pull_sequence"][3]["response"])
    skip_out = fresh.apply_pull_envelope(skip_to_12)
    assert skip_out.ok is False
    assert skip_out.outcome_kind == "invalid_response"
    assert skip_out.error_code == "UNKNOWN_CURSOR"
    assert fresh.accepted_batch_seqs == ()
    assert fresh.current_cursor == sub.initial_cursor

    # 已收批次 10 后跳号交付批次 12（跳过 11）：必须判 BATCH_SEQ_GAP
    gap_tracker = emberlab.BridgeContinuationTracker(sub)
    assert gap_tracker.apply_pull_envelope(raw_rt["pull_sequence"][0]["response"]).ok is True
    gap_pull = copy.deepcopy(raw_rt["pull_sequence"][3]["response"])
    gap_pull["result"]["cursor"] = "cur:sess-rt-01:rev0:seq10"
    gap_out = gap_tracker.apply_pull_envelope(gap_pull)
    assert gap_out.ok is False
    assert gap_out.error_code == "BATCH_SEQ_GAP"
    assert gap_tracker.accepted_batch_seqs == (10,)
    assert gap_tracker.current_cursor == "cur:sess-rt-01:rev0:seq10"

    # 新批次序号倒退（已收 10，试图交付未见过的 9）：必须判 BATCH_SEQ_REGRESSION
    reg_pull = copy.deepcopy(raw_rt["pull_sequence"][1]["response"])
    reg_pull["result"]["batches"][0]["batch_seq"] = 9
    reg_out = gap_tracker.apply_pull_envelope(reg_pull)
    assert reg_out.ok is False
    assert reg_out.error_code == "BATCH_SEQ_REGRESSION"
    assert gap_tracker.accepted_batch_seqs == (10,)

    # 包含新批次 11 但批游标与 next_cursor 倒退为旧游标 seq9：必须判 INVALID_BATCH_CURSOR
    cur_reg_pull = copy.deepcopy(raw_rt["pull_sequence"][1]["response"])
    cur_reg_pull["result"]["next_cursor"] = sub.initial_cursor
    cur_reg_pull["result"]["batches"][0]["cursor"] = sub.initial_cursor
    cur_reg_out = gap_tracker.apply_pull_envelope(cur_reg_pull)
    assert cur_reg_out.ok is False
    assert cur_reg_out.error_code == "INVALID_BATCH_CURSOR"
    assert gap_tracker.current_cursor == "cur:sess-rt-01:rev0:seq10"

    # 旧游标 seq9 未桥接当前游标 seq10 即交付新批 11：必须判 INVALID_CURSOR_TRANSITION
    old_cur_pull = copy.deepcopy(raw_rt["pull_sequence"][1]["response"])
    old_cur_pull["result"]["cursor"] = sub.initial_cursor
    old_cur_out = gap_tracker.apply_pull_envelope(old_cur_pull)
    assert old_cur_out.ok is False
    assert old_cur_out.error_code == "INVALID_CURSOR_TRANSITION"
    assert gap_tracker.current_cursor == "cur:sess-rt-01:rev0:seq10"


def test_page_and_batch_clock_source_role_unit_and_atomic_sync_are_strictly_bound() -> None:
    """页级与批级时钟来源、角色、单位偏离订阅或断言原子同步时，均须原子拒绝。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    base_pull = raw_rt["pull_sequence"][0]["response"]

    # 1. 页级与批级改为 host_wall/host_received（订阅为 device_monotonic/s）
    page_clock_bad = copy.deepcopy(base_pull)
    page_clock_bad["result"]["clock_source"] = "host_wall"
    page_clock_bad["result"]["time_source_role"] = "host_received"
    page_clock_bad["result"]["batches"][0]["clock_source"] = "host_wall"
    page_clock_bad["result"]["batches"][0]["time_source_role"] = "host_received"
    t1 = emberlab.BridgeContinuationTracker(sub)
    r1 = t1.apply_pull_envelope(page_clock_bad)
    assert r1.ok is False and r1.error_code == "CLOCK_CONTRACT_MISMATCH"
    assert t1.accepted_batch_seqs == ()

    # 2. 页级时间单位改为 ms（订阅为 s）
    page_unit_bad = copy.deepcopy(base_pull)
    page_unit_bad["result"]["time_unit"] = "ms"
    page_unit_bad["result"]["batches"][0]["time_unit"] = "ms"
    t2 = emberlab.BridgeContinuationTracker(sub)
    r2 = t2.apply_pull_envelope(page_unit_bad)
    assert r2.ok is False and r2.error_code == "CLOCK_CONTRACT_MISMATCH"
    assert t2.accepted_batch_seqs == ()

    # 3. 仅内层批次篡改时钟来源或单位
    batch_clock_bad = copy.deepcopy(base_pull)
    batch_clock_bad["result"]["batches"][0]["clock_source"] = "host_wall"
    batch_clock_bad["result"]["batches"][0]["time_source_role"] = "host_received"
    t3 = emberlab.BridgeContinuationTracker(sub)
    r3 = t3.apply_pull_envelope(batch_clock_bad)
    assert r3.ok is False and r3.error_code == "CLOCK_CONTRACT_MISMATCH"

    batch_unit_bad = copy.deepcopy(base_pull)
    batch_unit_bad["result"]["batches"][0]["time_unit"] = "ms"
    t4 = emberlab.BridgeContinuationTracker(sub)
    r4 = t4.apply_pull_envelope(batch_unit_bad)
    assert r4.ok is False and r4.error_code == "CLOCK_CONTRACT_MISMATCH"

    # 4. 超出 manifest 允许单位集（例如 host_wall 使用 us，或 device_monotonic 使用 ns）
    bad_sub_unit = copy.deepcopy(raw_rt["subscribe_response"])
    bad_sub_unit["result"]["session"]["time_unit"] = "ns"
    with pytest.raises(emberlab.ContractValidationError, match="不允许时间单位"):
        emberlab.parse_bridge_subscription(bad_sub_unit)

    # 5. 页级或批级断言 atomic_sync_guaranteed=true 均须 fail-closed 拒绝
    page_sync = copy.deepcopy(base_pull)
    page_sync["result"]["atomic_sync_guaranteed"] = True
    r5 = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(page_sync)
    assert r5.ok is False and r5.error_code == "UNSUPPORTED_ATOMIC_SYNC_CLAIM"

    batch_sync = copy.deepcopy(base_pull)
    batch_sync["result"]["batches"][0]["atomic_sync_guaranteed"] = True
    r6 = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(batch_sync)
    assert r6.ok is False and r6.error_code == "UNSUPPORTED_ATOMIC_SYNC_CLAIM"


def test_session_ended_commits_tail_batches_and_rejects_conflicting_poll_flags() -> None:
    """session_ended 带尾批须先原子提交再结束，冲突的 timed_out/has_more 均须拒绝。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    base_pull = raw_rt["pull_sequence"][0]["response"]

    # session_ended 携带尾批 10：不得静默丢样，须提交 3 条样本并转入 ended
    ended_tail = copy.deepcopy(base_pull)
    ended_tail["result"]["poll_status"] = "session_ended"
    ended_tail["result"]["has_more"] = False
    ended_tail["result"]["timed_out"] = False
    t_tail = emberlab.BridgeContinuationTracker(sub)
    out_tail = t_tail.apply_pull_envelope(ended_tail)
    assert out_tail.ok is True
    assert out_tail.outcome_kind == "session_ended"
    assert out_tail.accepted_batch_seqs == (10,)
    assert t_tail.state == "ended"
    assert t_tail.current_cursor == "cur:sess-rt-01:rev0:seq10"
    assert t_tail.to_data_stream().freeze_window().sample_count == 3

    # 终态后再收到拉取必须拒绝
    after_end = t_tail.apply_pull_envelope(raw_rt["pull_sequence"][1]["response"])
    assert after_end.ok is False
    assert after_end.error_code == "CONTINUATION_INVALIDATED"

    # batches + timed_out=true 必须拒绝
    bad_batches_timeout = copy.deepcopy(base_pull)
    bad_batches_timeout["result"]["timed_out"] = True
    r_bt = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(bad_batches_timeout)
    assert r_bt.ok is False and r_bt.error_code == "INVALID_PULL_RESPONSE"

    # session_ended + has_more=true 或 timed_out=true 均必须拒绝
    bad_ended_more = copy.deepcopy(base_pull)
    bad_ended_more["result"]["poll_status"] = "session_ended"
    bad_ended_more["result"]["has_more"] = True
    r_em = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(bad_ended_more)
    assert r_em.ok is False and r_em.error_code == "INVALID_PULL_RESPONSE"

    bad_ended_to = copy.deepcopy(base_pull)
    bad_ended_to["result"]["poll_status"] = "session_ended"
    bad_ended_to["result"]["has_more"] = False
    bad_ended_to["result"]["timed_out"] = True
    r_et = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(bad_ended_to)
    assert r_et.ok is False and r_et.error_code == "INVALID_PULL_RESPONSE"


def test_cross_session_and_cross_subscription_same_batch_seq_are_isolated() -> None:
    """跨会话与跨订阅复用相同 batch_seq 时须各自独立计入，且严禁跨订阅/跨会话串入。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub_a = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])

    sub_b_env = copy.deepcopy(raw_rt["subscribe_response"])
    sub_b_env["result"]["subscription_id"] = "sub-rt-002"
    sub_b_env["result"]["initial_cursor"] = "cur:sess-rt-01:sub2:seq9"
    sub_b = emberlab.parse_bridge_subscription(sub_b_env)

    sub_c_env = copy.deepcopy(raw_rt["subscribe_response"])
    sub_c_env["result"]["session"]["session_id"] = "sess-rt-02"
    sub_c_env["result"]["initial_cursor"] = "cur:sess-rt-02:rev0:seq9"
    sub_c = emberlab.parse_bridge_subscription(sub_c_env)

    tracker_a = emberlab.BridgeContinuationTracker(sub_a)
    tracker_b = emberlab.BridgeContinuationTracker(sub_b)
    tracker_c = emberlab.BridgeContinuationTracker(sub_c)

    pull_a = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    pull_b = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    pull_b["result"]["subscription_id"] = "sub-rt-002"
    pull_b["result"]["cursor"] = "cur:sess-rt-01:sub2:seq9"
    pull_b["result"]["next_cursor"] = "cur:sess-rt-01:sub2:seq10"
    pull_b["result"]["batches"][0]["subscription_id"] = "sub-rt-002"
    pull_b["result"]["batches"][0]["cursor"] = "cur:sess-rt-01:sub2:seq10"
    pull_b["result"]["batches"][0]["samples"][0]["value"] = 5.5

    pull_c = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    pull_c["result"]["session_id"] = "sess-rt-02"
    pull_c["result"]["cursor"] = "cur:sess-rt-02:rev0:seq9"
    pull_c["result"]["next_cursor"] = "cur:sess-rt-02:rev0:seq10"
    pull_c["result"]["batches"][0]["session_id"] = "sess-rt-02"
    pull_c["result"]["batches"][0]["cursor"] = "cur:sess-rt-02:rev0:seq10"
    pull_c["result"]["batches"][0]["samples"][0]["value"] = 8.8

    assert tracker_a.apply_pull_envelope(pull_a).ok is True
    assert tracker_b.apply_pull_envelope(pull_b).ok is True
    assert tracker_c.apply_pull_envelope(pull_c).ok is True

    # 三条独立流各自接受 batch_seq=10，无共享去重冲突，样本值各自独立
    assert tracker_a.accepted_batch_seqs == (10,) and tracker_a.retransmit_count == 0
    assert tracker_b.accepted_batch_seqs == (10,) and tracker_b.retransmit_count == 0
    assert tracker_c.accepted_batch_seqs == (10,) and tracker_c.retransmit_count == 0
    assert tracker_a.accepted_batches[0].samples[0].value == 1.25
    assert tracker_b.accepted_batches[0].samples[0].value == 5.5
    assert tracker_c.accepted_batches[0].samples[0].value == 8.8

    # 跨订阅响应串入 tracker_a 必须拒绝
    cross_sub = tracker_a.apply_pull_envelope(pull_b)
    assert cross_sub.ok is False
    assert cross_sub.outcome_kind == "subscription_not_found"
    assert tracker_a.accepted_batch_seqs == (10,)

    # 内层批次携带其他订阅 ID 必须原子拒绝
    smuggled = copy.deepcopy(raw_rt["pull_sequence"][1]["response"])
    smuggled["result"]["batches"][0]["subscription_id"] = "sub-rt-002"
    smuggled_out = tracker_a.apply_pull_envelope(smuggled)
    assert smuggled_out.ok is False
    assert smuggled_out.outcome_kind == "invalid_response"
    assert tracker_a.accepted_batch_seqs == (10,)


def test_error_cases_distinguish_timeout_cursor_history_and_missing_capability() -> None:
    """共享错误与旧版样例应严格区分超时、游标过期、历史清空、会话切换、容量超限与缺失能力。"""
    bundle = emberlab.load_bridge_contract_bundle()
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    cases = {entry["case_id"]: entry for entry in bundle.errors_and_legacy["cases"]}  # type: ignore[index]

    for timeout_case_id in ("long_poll_timeout", "transport_timeout"):
        entry = cases[timeout_case_id]
        _, tracker = _replay_standard_retransmit(raw_rt)
        before_cursor = tracker.current_cursor
        outcome = tracker.apply_pull_envelope(entry["response"])
        assert outcome.outcome_kind == "timeout"
        assert outcome.missing_sample_count is None
        assert outcome.retry_same_cursor_safe is True
        assert outcome.requires_resubscribe is False
        assert tracker.current_cursor == before_cursor
        assert tracker.state == "active"

    _, expired_tracker = _replay_standard_retransmit(raw_rt)
    expired = expired_tracker.apply_pull_envelope(cases["cursor_expired"]["response"])
    assert expired.ok is False
    assert expired.outcome_kind == "cursor_expired"
    assert expired.error_code == "CURSOR_EXPIRED"
    assert expired.missing_sample_count is None
    assert expired.retry_same_cursor_safe is False
    assert expired.requires_resubscribe is True
    assert expired.requires_user_reconfirm is False
    assert expired.boundary is not None and expired.boundary.kind == "cursor_expired"
    assert expired_tracker.state == "resubscribe_required"

    _, cleared_tracker = _replay_standard_retransmit(raw_rt)
    cleared = cleared_tracker.apply_pull_envelope(cases["history_cleared"]["response"])
    assert cleared.ok is False
    assert cleared.outcome_kind == "history_cleared"
    assert cleared.error_code == "HISTORY_CLEARED"
    assert cleared.history_revision == 1
    assert cleared.requires_resubscribe is True
    assert cleared.requires_user_reconfirm is True
    assert cleared.boundary is not None and cleared.boundary.kind == "history_cleared"
    assert cleared_tracker.state == "reconfirm_required"

    first_pull = raw_rt["pull_sequence"][0]["response"]
    blocked = cleared_tracker.apply_pull_envelope(first_pull)
    assert blocked.ok is False
    assert blocked.error_code == "CONTINUATION_INVALIDATED"
    assert blocked.requires_user_reconfirm is True

    _, sess_tracker = _replay_standard_retransmit(raw_rt)
    sess_changed = sess_tracker.apply_pull_envelope(cases["session_changed"]["response"])
    assert sess_changed.outcome_kind == "session_changed"
    assert sess_changed.requires_user_reconfirm is True
    assert sess_changed.boundary is not None and sess_changed.boundary.kind == "session_changed"

    _, cap_tracker = _replay_standard_retransmit(raw_rt)
    cap_exceeded = cap_tracker.apply_pull_envelope(cases["capacity_exceeded"]["response"])
    assert cap_exceeded.outcome_kind == "capacity_exceeded"
    assert cap_exceeded.error_code == "SUBSCRIPTION_CAPACITY_EXCEEDED"

    legacy_cap = emberlab.evaluate_bridge_capabilities(
        cases["legacy_capabilities_48c61bce"]["response"]
    )
    assert legacy_cap.realtime_supported is False
    assert legacy_cap.interface_status == "baseline_48c61bce"
    assert legacy_cap.outcome_kind == "capability_missing"
    assert legacy_cap.missing_realtime_methods == emberlab.PROPOSED_REALTIME_METHODS
    assert "variables.exportCsv" in legacy_cap.legacy_snapshot_methods
    assert "variables.sample" in legacy_cap.legacy_snapshot_methods
    assert legacy_cap.can_masquerade_via_csv is False
    assert legacy_cap.offline_recording_allowed is True

    mnf = emberlab.classify_bridge_error(
        cases["legacy_method_not_found_48c61bce"]["response"],
        method="lab.subscribe",
    )
    assert mnf.outcome_kind == "capability_missing"
    assert mnf.error_code == "METHOD_NOT_FOUND"
    assert mnf.can_masquerade_via_csv is False
    assert mnf.offline_recording_allowed is True

    partial_cap = emberlab.evaluate_bridge_capabilities(
        cases["legacy_partial_realtime_methods"]["response"]
    )
    assert partial_cap.realtime_supported is False
    assert partial_cap.outcome_kind == "capability_missing"
    assert "lab.pull" in partial_cap.missing_realtime_methods
    assert partial_cap.can_masquerade_via_csv is False

    older_cap = emberlab.evaluate_bridge_capabilities(
        cases["legacy_capabilities_method_missing"]["response"]
    )
    assert older_cap.realtime_supported is False
    assert older_cap.outcome_kind == "capability_missing"
    assert older_cap.error_code == "METHOD_NOT_FOUND"
    assert older_cap.can_masquerade_via_csv is False


def test_rejects_host_clock_disguised_as_device_sampling_and_csv_masquerade() -> None:
    """宿主时钟不得伪装为设备采样时钟，旧版快照方法不得伪装为实时订阅。"""
    with pytest.raises(ValueError, match="variables.exportCsv|伪装实时订阅"):
        emberlab.assert_not_legacy_realtime_masquerade("variables.exportCsv")
    with pytest.raises(ValueError, match="variables.sample|伪装实时订阅"):
        emberlab.assert_not_legacy_realtime_masquerade("variables.sample")

    bad_sub = _load_raw_fixture("subscription_and_pull.json")["subscribe"]["response"]
    bad_sub["result"]["session"]["clock_source"] = "host_monotonic_aligned"
    bad_sub["result"]["session"]["time_source_role"] = "device_sampling"
    with pytest.raises(ValueError, match="host_received|时钟来源"):
        emberlab.parse_bridge_subscription(bad_sub)


def test_probe_bridge_realtime_capability_against_legacy_48c61bce_and_proposed_stub(
    tmp_path: Path,
) -> None:
    """回环实测旧版 48c61bce Bridge 时不得调用 CSV/有限采样伪装实时，拟议版返回支持。"""
    legacy_methods = sorted(emberlab.BASELINE_VERIFIED_METHODS - {"capabilities"})
    token = "a" * 48

    with _RunningContractBridge(token=token, methods=legacy_methods) as legacy_srv:
        descriptor = BridgeDescriptor(
            host="127.0.0.1",
            port=legacy_srv.port,
            token=token,
            source="registry",
            descriptor_path=tmp_path / "legacy.json",
        )
        cap = emberlab.probe_bridge_realtime_capability(descriptor)

    assert cap.realtime_supported is False
    assert cap.outcome_kind == "capability_missing"
    assert cap.interface_status == "baseline_48c61bce"
    assert cap.can_masquerade_via_csv is False
    assert cap.offline_recording_allowed is True
    assert legacy_srv.received_methods == ["capabilities"]
    assert "variables.exportCsv" not in legacy_srv.received_methods
    assert "variables.sample" not in legacy_srv.received_methods

    proposed_methods = legacy_methods + list(emberlab.PROPOSED_REALTIME_METHODS)
    with _RunningContractBridge(token=token, methods=proposed_methods) as proposed_srv:
        descriptor = BridgeDescriptor(
            host="127.0.0.1",
            port=proposed_srv.port,
            token=token,
            source="registry",
            descriptor_path=tmp_path / "proposed.json",
        )
        proposed_cap = emberlab.probe_bridge_realtime_capability(descriptor)

    assert proposed_cap.realtime_supported is True
    assert proposed_cap.interface_status == "proposed"
    assert proposed_cap.outcome_kind == "supported"
    assert proposed_cap.missing_realtime_methods == ()


def test_implicit_history_revision_jump_and_session_mismatch_in_ok_pull_are_intercepted() -> None:
    """即使拉取响应返回 ok=true，若 history_revision 跳变或 session_id 变化仍须拦截。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    raw_pull = raw_rt["pull_sequence"][0]["response"]

    rev_jump = copy.deepcopy(raw_pull)
    rev_jump["result"]["history_revision"] = 2
    tracker_rev = emberlab.BridgeContinuationTracker(sub)
    rev_outcome = tracker_rev.apply_pull_envelope(rev_jump)
    assert rev_outcome.ok is False
    assert rev_outcome.outcome_kind == "history_cleared"
    assert rev_outcome.requires_user_reconfirm is True
    assert tracker_rev.accepted_batches == ()

    sess_jump = copy.deepcopy(raw_pull)
    sess_jump["result"]["session_id"] = "sess-rt-99"
    sess_jump["result"]["batches"][0]["session_id"] = "sess-rt-99"
    tracker_sess = emberlab.BridgeContinuationTracker(sub)
    sess_outcome = tracker_sess.apply_pull_envelope(sess_jump)
    assert sess_outcome.ok is False
    assert sess_outcome.outcome_kind == "session_changed"
    assert sess_outcome.requires_user_reconfirm is True
    assert tracker_sess.accepted_batches == ()


def test_single_pull_page_dedup_intra_page_conflict_and_invalid_timeout() -> None:
    """单页含 10/11/11/12 仅计一次重传；同页序号冲突须整页判 conflict；超时不得伪造缺失数。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    combined_batches = [
        step["response"]["result"]["batches"][0] for step in raw_rt["pull_sequence"]
    ]
    combined_pull = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    combined_pull["result"]["batches"] = combined_batches
    combined_pull["result"]["next_cursor"] = raw_rt["expected"]["final_cursor"]

    tracker = emberlab.BridgeContinuationTracker(sub)
    outcome = tracker.apply_pull_envelope(combined_pull)
    assert outcome.ok is True
    assert outcome.accepted_batch_seqs == (10, 11, 12)
    assert outcome.retransmitted_batch_seqs == (11,)
    assert tracker.retransmit_count == 1
    assert tracker.to_data_stream().freeze_window().sample_count == 8

    bad_timeout = _load_raw_fixture("errors_and_legacy.json")["cases"][0]["response"]
    bad_timeout["result"]["missing_sample_count"] = 3
    bad_outcome = tracker.apply_pull_envelope(bad_timeout)
    assert bad_outcome.ok is False
    assert bad_outcome.outcome_kind == "invalid_response"

    # 同页内两条 batch_seq=10 但载荷冲突：整页原子判 conflict，零污染
    neg_cases = {
        item["case_id"]: item
        for item in _load_raw_fixture("negative_contract_cases.json")["cases"]
    }
    conflict_tracker = emberlab.BridgeContinuationTracker(sub)
    intra_conflict = conflict_tracker.apply_pull_envelope(
        neg_cases["intra_page_same_seq_conflict"]["response"]
    )
    assert intra_conflict.ok is False
    assert intra_conflict.outcome_kind == "conflict"
    assert intra_conflict.error_code == "BATCH_PAYLOAD_CONFLICT"
    assert conflict_tracker.accepted_batch_seqs == ()
    assert conflict_tracker.current_cursor == sub.initial_cursor


def test_nodejs_consumer_validates_all_shared_fixtures_and_negative_cases() -> None:
    """使用 Node.js 运行跨语言共享校验脚本，验证 Python 与 JS 对全部正例与反例行为完全对等。"""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("当前环境未安装 node，跳过 JS 消费校验")

    script = emberlab.contract_fixture_dir() / "validate_contract.cjs"
    assert script.is_file()

    proc = subprocess.run(
        [node_bin, str(script)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert summary["upstream_baseline_commit"] == emberlab.UPSTREAM_BASELINE_COMMIT
    assert summary["retransmit"]["acceptedBatchSeqs"] == [10, 11, 12]
    assert summary["retransmit"]["retransmittedBatchSeqs"] == [11]
    assert summary["retransmit"]["totalSampleCount"] == 8

    expected_neg_ids = [
        item["case_id"] for item in _load_raw_fixture("negative_contract_cases.json")["cases"]
    ]
    assert summary["verified_negative_cases"] == expected_neg_ids
    assert "legacy_capabilities_48c61bce" in summary["verified_error_and_legacy_cases"]
    assert "legacy_method_not_found_48c61bce" in summary["verified_error_and_legacy_cases"]
    assert "cursor_expired" in summary["verified_error_and_legacy_cases"]
    assert "history_cleared" in summary["verified_error_and_legacy_cases"]
    assert "long_poll_timeout" in summary["verified_error_and_legacy_cases"]
    assert "transport_timeout" in summary["verified_error_and_legacy_cases"]

    # 同时验证 Node 端跨订阅隔离、合并页中间游标重传、畸形 capabilities 与 UI 独立性
    js_parity = (
        "const assert = require('assert');"
        f"const c = require({json.dumps(str(script))});"
        "const b = c.loadContractBundle();"
        "const rt = b.retransmitAndSameTimestamp;"
        "const subA = JSON.parse(JSON.stringify(rt.subscribe_response.result));"
        "const subB = JSON.parse(JSON.stringify(subA));"
        "subB.subscription_id = 'sub-rt-002'; subB.initial_cursor = 'cur:sess-rt-01:sub2:seq9';"
        "const va = new c.BridgeContinuationVerifier(subA);"
        "const vb = new c.BridgeContinuationVerifier(subB);"
        "const pA = JSON.parse(JSON.stringify(rt.pull_sequence[0].response));"
        "const pB = JSON.parse(JSON.stringify(pA));"
        "pB.result.subscription_id = 'sub-rt-002';"
        "pB.result.cursor = 'cur:sess-rt-01:sub2:seq9';"
        "pB.result.next_cursor = 'cur:sess-rt-01:sub2:seq10';"
        "pB.result.batches[0].subscription_id = 'sub-rt-002';"
        "pB.result.batches[0].cursor = 'cur:sess-rt-01:sub2:seq10';"
        "pB.result.batches[0].samples[0].value = 5.5;"
        "assert.strictEqual(va.applyPull(pA).ok, true);"
        "assert.strictEqual(vb.applyPull(pB).ok, true);"
        "assert.strictEqual(va.applyPull(pB).outcome_kind, 'subscription_not_found');"
        "assert.strictEqual(va.retransmittedBatchSeqs.length, 0);"
        "assert.strictEqual(vb.retransmittedBatchSeqs.length, 0);"
        "const vc = new c.BridgeContinuationVerifier(subA);"
        "const comb = JSON.parse(JSON.stringify(pA));"
        "comb.result.batches = rt.pull_sequence.map((s) => s.response.result.batches[0]);"
        "comb.result.next_cursor = rt.expected.final_cursor;"
        "assert.strictEqual(vc.applyPull(comb).ok, true);"
        "const mid = vc.applyPull(rt.pull_sequence[2].response);"
        "assert.strictEqual(mid.ok, true);"
        "assert.strictEqual(vc.currentCursor, rt.expected.final_cursor);"
        "assert.strictEqual(vc.retransmittedBatchSeqs.length, 2);"
        "const badCap = c.classifyCapabilities({ok: true, result: {protocol: '2', methods: []}});"
        "assert.strictEqual(badCap.outcome_kind, 'invalid_response');"
        "const badSub = JSON.parse(JSON.stringify(subA)); badSub.independent_of_chart_ui = false;"
        "const expErr = {code: 'CHART_DEPENDENT_SUBSCRIPTION_REJECTED'};"
        "assert.throws(() => new c.BridgeContinuationVerifier(badSub), expErr);"
    )
    subprocess.run([node_bin, "-e", js_parity], check=True, capture_output=True, text=True)


def test_node_json_roundtrip_retransmit_and_intermediate_cursor_after_combined_page() -> None:
    """Node JSON 往返（24.0 -> 24）重传必须幂等，且合并页中间批游标入链可供重传且不倒退游标。"""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("当前环境未安装 node，跳过 Node JSON 往返回归测试")

    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])
    p0 = raw_rt["pull_sequence"][0]["response"]

    # 真实经 Node JSON.parse/JSON.stringify 往返，使 24.0 变为整数 24
    rt_bytes = subprocess.check_output(
        [
            node_bin,
            "-e",
            "const fs=require('fs');"
            "process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0,'utf8'))));",
        ],
        input=json.dumps(p0).encode("utf-8"),
    )
    node_roundtripped = json.loads(rt_bytes.decode("utf-8"))
    assert type(node_roundtripped["result"]["batches"][0]["samples"][2]["value"]) is int

    t_rt = emberlab.BridgeContinuationTracker(sub)
    assert t_rt.apply_pull_envelope(p0).ok is True
    o_rt = t_rt.apply_pull_envelope(node_roundtripped)
    assert o_rt.ok is True
    assert o_rt.outcome_kind == "batches"
    assert o_rt.retransmitted_batch_seqs == (10,)
    assert t_rt.retransmit_count == 1
    assert t_rt.current_cursor == "cur:sess-rt-01:rev0:seq10"
    assert t_rt.to_data_stream().freeze_window().sample_count == 3

    # 合并页一次交付 10/11/11/12 后，seq10 与 seq11 均已登记在游标链内
    combined = copy.deepcopy(p0)
    combined["result"]["batches"] = [
        step["response"]["result"]["batches"][0] for step in raw_rt["pull_sequence"]
    ]
    combined["result"]["next_cursor"] = raw_rt["expected"]["final_cursor"]
    t_comb = emberlab.BridgeContinuationTracker(sub)
    assert t_comb.apply_pull_envelope(combined).ok is True
    assert "cur:sess-rt-01:rev0:seq10" in t_comb.known_cursors
    assert "cur:sess-rt-01:rev0:seq11" in t_comb.known_cursors

    # 用中间游标 seq10 重传批次 11：必须幂等接受且 current_cursor 停在 seq12 不倒退
    mid_retry = t_comb.apply_pull_envelope(raw_rt["pull_sequence"][2]["response"])
    assert mid_retry.ok is True
    assert mid_retry.outcome_kind == "batches"
    assert mid_retry.retransmitted_batch_seqs == (11,)
    assert t_comb.current_cursor == "cur:sess-rt-01:rev0:seq12"
    assert t_comb.retransmit_count == 2


def test_batch_cursor_contract_channel_value_types_and_malformed_envelopes_fail_closed() -> None:
    """无关批游标、通道值类型错配、畸形错误/能力响应、跨订阅错误与 UI 依赖订阅均须 fail-closed。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])

    # 1. batch.cursor 改为 unrelated 且与 next_cursor 不一致 -> INVALID_BATCH_CURSOR
    t_cur = emberlab.BridgeContinuationTracker(sub)
    assert t_cur.apply_pull_envelope(raw_rt["pull_sequence"][0]["response"]).ok is True
    bad_cur = copy.deepcopy(raw_rt["pull_sequence"][1]["response"])
    bad_cur["result"]["batches"][0]["cursor"] = "unrelated"
    out_cur = t_cur.apply_pull_envelope(bad_cur)
    assert out_cur.ok is False and out_cur.error_code == "INVALID_BATCH_CURSOR"
    assert t_cur.accepted_batch_seqs == (10,)

    # 2. float64 通道收到 bool、int64 通道收到小数、bool 通道收到 int -> INVALID_SAMPLE_VALUE_TYPE
    bool_in_float = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    bool_in_float["result"]["batches"][0]["samples"][0]["value"] = True
    out_bf = emberlab.BridgeContinuationTracker(sub).apply_pull_envelope(bool_in_float)
    assert out_bf.ok is False and out_bf.error_code == "INVALID_SAMPLE_VALUE_TYPE"

    typed_sub_env = copy.deepcopy(raw_rt["subscribe_response"])
    typed_sub_env["result"]["channels"] = [
        {
            "channel_id": "ticks",
            "name": "脉冲",
            "variable": "enc.ticks",
            "value_type": "int64",
            "unit": "tick",
            "quantity": "count",
            "observed_since": 1.0,
            "expected_interval": None,
            "chart_visible": True,
            "available": True,
        },
        {
            "channel_id": "enabled",
            "name": "使能",
            "variable": "ctrl.en",
            "value_type": "bool",
            "unit": None,
            "quantity": None,
            "observed_since": 1.0,
            "expected_interval": None,
            "chart_visible": False,
            "available": True,
        },
    ]
    typed_sub = emberlab.parse_bridge_subscription(typed_sub_env)
    typed_pull = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    typed_pull["result"]["batches"][0]["samples"] = [
        {"channel_id": "ticks", "timestamp": 1.0, "value": 12.5, "valid": True, "missing": False}
    ]
    out_if = emberlab.BridgeContinuationTracker(typed_sub).apply_pull_envelope(typed_pull)
    assert out_if.ok is False and out_if.error_code == "INVALID_SAMPLE_VALUE_TYPE"

    typed_pull["result"]["batches"][0]["samples"] = [
        {"channel_id": "enabled", "timestamp": 1.0, "value": 1, "valid": True, "missing": False}
    ]
    out_bi = emberlab.BridgeContinuationTracker(typed_sub).apply_pull_envelope(typed_pull)
    assert out_bi.ok is False and out_bi.error_code == "INVALID_SAMPLE_VALUE_TYPE"

    # 3. 畸形错误详情（时钟角色错误 / missing_sample_count 非整数）不抛异常、不改状态
    errs = {
        c["case_id"]: c for c in _load_raw_fixture("errors_and_legacy.json")["cases"]
    }
    bad_err_clock = copy.deepcopy(errs["history_cleared"]["response"])
    bad_err_clock["error"]["details"]["time_source_role"] = "device_sampling"
    t_ec = emberlab.BridgeContinuationTracker(sub)
    o_ec = t_ec.apply_pull_envelope(bad_err_clock)
    assert o_ec.ok is False and o_ec.outcome_kind == "invalid_response"
    assert o_ec.error_code == "CLOCK_CONTRACT_MISMATCH"
    assert t_ec.state == "active" and t_ec.boundaries == ()

    bad_err_missing = copy.deepcopy(errs["cursor_expired"]["response"])
    bad_err_missing["error"]["details"]["missing_sample_count"] = "many"
    t_em = emberlab.BridgeContinuationTracker(sub)
    o_em = t_em.apply_pull_envelope(bad_err_missing)
    assert o_em.ok is False and o_em.outcome_kind == "invalid_response"
    assert o_em.error_code == "INVALID_ERROR_ENVELOPE"
    assert t_em.state == "active" and t_em.boundaries == ()

    # 4. 错误详情归属其他订阅时不得污染当前订阅状态与边界
    wrong_sub_err = copy.deepcopy(errs["history_cleared"]["response"])
    wrong_sub_err["error"]["details"]["subscription_id"] = "sub-other"
    t_ws = emberlab.BridgeContinuationTracker(sub)
    o_ws = t_ws.apply_pull_envelope(wrong_sub_err)
    assert o_ws.ok is False and o_ws.outcome_kind == "invalid_response"
    assert o_ws.error_code == "SUBSCRIPTION_MISMATCH"
    assert t_ws.state == "active" and t_ws.boundaries == ()

    # 5. 畸形 capabilities（protocol 为字符串）fail-closed 返回 invalid_response 不抛异常
    bad_cap = emberlab.evaluate_bridge_capabilities(
        {
            "ok": True,
            "result": {"protocol": "2", "methods": list(emberlab.PROPOSED_REALTIME_METHODS)},
        }
    )
    assert bad_cap.realtime_supported is False
    assert bad_cap.outcome_kind == "invalid_response"
    assert bad_cap.error_code == "INVALID_CAPABILITIES_RESPONSE"
    assert bad_cap.can_masquerade_via_csv is False

    # 6. independent_of_chart_ui=false 必须 fail-closed 拒绝
    chart_dep_sub = copy.deepcopy(raw_rt["subscribe_response"])
    chart_dep_sub["result"]["independent_of_chart_ui"] = False
    with pytest.raises(emberlab.ContractValidationError) as exc_info:
        emberlab.parse_bridge_subscription(chart_dep_sub)
    assert exc_info.value.error_code == "CHART_DEPENDENT_SUBSCRIPTION_REJECTED"


def test_float_digest_preserves_precision_beyond_2_pow_53_and_handles_huge_int() -> None:
    """浮点通道摘要仅归一化 |v|<=2^53 整数，2^53 与 2^53+1 判冲突，10^400 不触发 OverflowError。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])

    p_exact = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    p_exact["result"]["batches"][0]["samples"][0]["value"] = 2**53
    p_plus_one = copy.deepcopy(p_exact)
    p_plus_one["result"]["batches"][0]["samples"][0]["value"] = 2**53 + 1

    tracker = emberlab.BridgeContinuationTracker(sub)
    assert tracker.apply_pull_envelope(p_exact).ok is True
    conflict = tracker.apply_pull_envelope(p_plus_one)
    assert conflict.ok is False
    assert conflict.outcome_kind == "conflict"
    assert conflict.error_code == "BATCH_PAYLOAD_CONFLICT"

    # 超大整数 10**400 写入浮点通道时不得触发 OverflowError，同值重传保持幂等
    p_huge = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
    p_huge["result"]["batches"][0]["samples"][0]["value"] = 10**400
    t_huge = emberlab.BridgeContinuationTracker(sub)
    assert t_huge.apply_pull_envelope(p_huge).ok is True
    huge_retransmit = t_huge.apply_pull_envelope(copy.deepcopy(p_huge))
    assert huge_retransmit.ok is True
    assert huge_retransmit.retransmitted_batch_seqs == (10,)


def test_huge_int_overflow_in_error_pull_and_subscription_timestamps_fail_closed() -> None:
    """错误详情、拉取时间与订阅通道数值出现 10**400 溢出时均须 fail-closed 不抛异常。"""
    raw_rt = _load_raw_fixture("retransmit_and_same_timestamp.json")
    sub = emberlab.parse_bridge_subscription(raw_rt["subscribe_response"])

    # 1. 错误详情 cleared_at_host_ms=10**400 -> invalid_response / INVALID_ERROR_ENVELOPE，状态不变
    err_huge = {
        "ok": False,
        "error": {
            "code": "HISTORY_CLEARED",
            "message": "overflow",
            "details": {"cleared_at_host_ms": 10**400},
        },
    }
    o_err = emberlab.classify_bridge_error(err_huge)
    assert o_err.ok is False
    assert o_err.outcome_kind == "invalid_response"
    assert o_err.error_code == "INVALID_ERROR_ENVELOPE"

    t_err = emberlab.BridgeContinuationTracker(sub)
    o_t = t_err.apply_pull_envelope(err_huge)
    assert o_t.ok is False and o_t.error_code == "INVALID_ERROR_ENVELOPE"
    assert t_err.state == "active" and t_err.boundaries == ()

    # 2. pull 样本 timestamp / host_received_at / probe_read_at 与批次 received_at 为 10**400
    for field_target in ("timestamp", "host_received_at", "probe_read_at", "received_at"):
        p_bad = copy.deepcopy(raw_rt["pull_sequence"][0]["response"])
        if field_target == "received_at":
            p_bad["result"]["batches"][0]["received_at"] = 10**400
        else:
            p_bad["result"]["batches"][0]["samples"][0][field_target] = 10**400
        t_pull = emberlab.BridgeContinuationTracker(sub)
        o_pull = t_pull.apply_pull_envelope(p_bad)
        assert o_pull.ok is False
        assert o_pull.outcome_kind == "invalid_response"
        assert o_pull.error_code == "INVALID_PULL_RESPONSE"
        assert t_pull.state == "active" and t_pull.accepted_batch_seqs == ()

    # 3. 订阅通道 observed_since / expected_interval 为 10**400 -> ContractValidationError
    for ch_field in ("observed_since", "expected_interval"):
        bad_sub = copy.deepcopy(raw_rt["subscribe_response"])
        bad_sub["result"]["channels"][0][ch_field] = 10**400
        with pytest.raises(emberlab.ContractValidationError) as exc_info:
            emberlab.parse_bridge_subscription(bad_sub)
        assert exc_info.value.error_code == "INVALID_PULL_RESPONSE"


def test_python_and_node_parity_on_malformed_error_and_capability_envelopes() -> None:
    """Python 与 Node 对畸形错误体、能力错误信封及 ok-pull 状态切换返回一致分类与错误码。"""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("当前环境未安装 node，跳过双侧畸形错误对等测试")

    malformed_error_cases: list[tuple[dict[str, Any], str]] = [
        (
            {
                "ok": False,
                "error": {
                    "code": "HISTORY_CLEARED",
                    "message": "x",
                    "details": {"cleared_at_host_ms": "abc"},
                },
            },
            "INVALID_ERROR_ENVELOPE",
        ),
        (
            {
                "ok": False,
                "error": {
                    "code": "HISTORY_CLEARED",
                    "message": "x",
                    "details": {"current_history_revision": -1},
                },
            },
            "INVALID_ERROR_ENVELOPE",
        ),
        (
            {
                "ok": False,
                "error": {
                    "code": "CURSOR_EXPIRED",
                    "message": "x",
                    "details": {"requested_cursor": 5, "subscription_id": 5},
                },
            },
            "INVALID_ERROR_ENVELOPE",
        ),
        (
            {
                "ok": False,
                "error": {"code": "HISTORY_CLEARED", "message": "x", "details": {"reason": 5}},
            },
            "INVALID_ERROR_ENVELOPE",
        ),
        (
            {"ok": False, "error": {"code": "CURSOR_EXPIRED", "message": 5}},
            "INVALID_ERROR_ENVELOPE",
        ),
        ({"ok": False, "error": {"code": 5, "message": "x"}}, "INVALID_ERROR_ENVELOPE"),
        (
            {"ok": False, "error": {"code": "HISTORY_CLEARED", "message": "x", "details": []}},
            "INVALID_ERROR_ENVELOPE",
        ),
        (
            {
                "ok": False,
                "error": {
                    "code": "HISTORY_CLEARED",
                    "message": "x",
                    "details": {"clock_source": "host_wall", "time_unit": 5},
                },
            },
            "INVALID_ERROR_ENVELOPE",
        ),
    ]

    for payload, expected_code in malformed_error_cases:
        py_out = emberlab.classify_bridge_error(payload)
        assert py_out.ok is False
        assert py_out.outcome_kind == "invalid_response"
        assert py_out.error_code == expected_code

    cap_error_cases = [
        {"ok": False, "error": {"code": None, "message": "x"}},
        {"ok": False, "error": {"code": "", "message": "x"}},
        {"ok": False, "error": {"code": 5, "message": "x"}},
    ]
    for cap_env in cap_error_cases:
        py_cap = emberlab.evaluate_bridge_capabilities(cap_env)
        assert py_cap.realtime_supported is False
        assert py_cap.outcome_kind == "invalid_response"
        assert py_cap.error_code == "INVALID_RESPONSE"

    script = emberlab.contract_fixture_dir() / "validate_contract.cjs"
    node_input = json.dumps(
        {
            "errorCases": [
                {"payload": payload, "expectedCode": code}
                for payload, code in malformed_error_cases
            ],
            "capCases": cap_error_cases,
        }
    )
    js_check = (
        "const assert = require('assert');"
        "const fs = require('fs');"
        f"const c = require({json.dumps(str(script))});"
        "const data = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "for (const item of data.errorCases) {"
        "  const out = c.classifyBridgeError(item.payload);"
        "  assert.strictEqual(out.ok, false);"
        "  assert.strictEqual(out.outcome_kind, 'invalid_response');"
        "  assert.strictEqual(out.error_code, item.expectedCode);"
        "}"
        "for (const capEnv of data.capCases) {"
        "  const cap = c.classifyCapabilities(capEnv);"
        "  assert.strictEqual(cap.realtime_supported, false);"
        "  assert.strictEqual(cap.outcome_kind, 'invalid_response');"
        "  assert.strictEqual(cap.error_code, 'INVALID_RESPONSE');"
        "}"
        "const b = c.loadContractBundle();"
        "const sub = b.retransmitAndSameTimestamp.subscribe_response.result;"
        "const p0 = b.retransmitAndSameTimestamp.pull_sequence[0].response;"
        "const revJump = JSON.parse(JSON.stringify(p0)); revJump.result.history_revision = 2;"
        "const r1 = new c.BridgeContinuationVerifier(sub).applyPull(revJump);"
        "assert.strictEqual(r1.outcome_kind, 'history_cleared');"
        "assert.strictEqual(r1.requires_resubscribe, true);"
        "assert.strictEqual(r1.requires_user_reconfirm, true);"
        "const sessJump = JSON.parse(JSON.stringify(p0));"
        "sessJump.result.session_id = 'sess-rt-99';"
        "sessJump.result.batches[0].session_id = 'sess-rt-99';"
        "const r2 = new c.BridgeContinuationVerifier(sub).applyPull(sessJump);"
        "assert.strictEqual(r2.outcome_kind, 'session_changed');"
        "assert.strictEqual(r2.requires_resubscribe, true);"
        "assert.strictEqual(r2.requires_user_reconfirm, true);"
    )
    subprocess.run(
        [node_bin, "-e", js_check],
        input=node_input,
        check=True,
        capture_output=True,
        text=True,
    )
