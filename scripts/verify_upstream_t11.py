"""EmberProbe v0.1 T11 上游开发副本真实路由与采样链路联调验证脚本。

必须通过显式参数（--dev-dir / --base-dir）或环境变量
（EMBERPROBE_UPSTREAM_DEV_DIR / EMBERPROBE_UPSTREAM_BASE_DIR）指定隔离副本路径，
拒绝硬编码本机随机目录；当显式路径无效或基线 48c61bce 指纹校验失败时立即报错。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.bridge_contract import (
    UPSTREAM_BASELINE_COMMIT,
    BridgeContinuationTracker,
    classify_bridge_error,
    evaluate_bridge_capabilities,
    parse_bridge_subscription,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "scripts" / "upstream_t11_harness.cjs"
UPSTREAM_PATCH_DIR = REPO_ROOT / "upstream" / "emberprobe-48c61bce"
PATCH_PATH = UPSTREAM_PATCH_DIR / "0001-t11-lab-independent-stream-subscription.patch"
BASELINE_MANIFEST_PATH = UPSTREAM_PATCH_DIR / "baseline-manifest.json"


def _sha256_file(path: Path) -> str:
    """计算指定文件的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_baseline_identity(base_dir: Path) -> dict[str, Any]:
    """核验只读基线目录确为上游 48c61bce（校验 git HEAD 与关键文件 SHA-256 指纹）。"""
    if not base_dir.is_dir():
        raise ValueError(f"上游基线目录不存在：{base_dir}")
    manifest = json.loads(BASELINE_MANIFEST_PATH.read_text(encoding="utf-8"))
    expected_commit = manifest["upstream_baseline_commit"]

    git_head: str | None = None
    if (base_dir / ".git").exists():
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=base_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or proc.stdout.strip() != expected_commit:
            raise ValueError(
                f"基线目录 git HEAD 不匹配：期望 {expected_commit}，实际 {proc.stdout.strip()!r}"
            )
        git_head = proc.stdout.strip()

    files_sha256: dict[str, str] = manifest["files_sha256"]
    for rel, expected_digest in files_sha256.items():
        target = base_dir / rel
        if not target.is_file():
            raise ValueError(f"基线目录缺少预期文件：{rel}")
        actual_digest = _sha256_file(target)
        if actual_digest != expected_digest:
            raise ValueError(
                f"基线文件 {rel} 摘要不匹配（非干净 48c61bce）："
                f"期望 {expected_digest[:12]}，实际 {actual_digest[:12]}"
            )

    return {
        "verified": True,
        "expected_commit": expected_commit,
        "git_head": git_head,
        "verified_files_count": len(files_sha256),
    }


def resolve_upstream_paths(
    raw_dev: str | Path | None,
    raw_base: str | Path | None = None,
) -> tuple[Path, Path | None]:
    """显式解析并校验开发副本与可选基线路径，禁止静默回退或忽略无效路径。"""
    dev_text = str(raw_dev or "").strip()
    if not dev_text:
        raise ValueError(
            "必须通过 --dev-dir 或环境变量 EMBERPROBE_UPSTREAM_DEV_DIR 指定上游开发副本目录"
        )
    dev_dir = Path(dev_text).expanduser().resolve()
    if not (dev_dir / "package.json").is_file():
        raise ValueError(f"无效的上游开发副本目录（缺少 package.json）：{dev_dir}")
    if not (dev_dir / "src" / "services" / "labStreamService.js").is_file():
        raise ValueError(
            f"开发副本缺少 src/services/labStreamService.js，请先应用 T11 补丁：{dev_dir}"
        )

    base_text = str(raw_base or "").strip()
    if not base_text:
        return dev_dir, None
    base_dir = Path(base_text).expanduser().resolve()
    if not base_dir.is_dir():
        raise ValueError(f"显式指定的上游基线目录不存在：{base_dir}")
    verify_baseline_identity(base_dir)
    return dev_dir, base_dir


class DevCopyBridgeRunner:
    """管理上游开发副本无硬件回环宿主进程的生命周期与控制指令。"""

    def __init__(self, dev_dir: Path, registry_dir: Path, workspace_dir: Path) -> None:
        self._dev_dir = dev_dir
        self._registry_dir = registry_dir
        self._workspace_dir = workspace_dir
        self._proc: subprocess.Popen[str] | None = None
        self.ready_info: dict[str, Any] = {}

    def __enter__(self) -> DevCopyBridgeRunner:
        """启动真实 AgentBridge 回环子进程并读取就绪描述信息。"""
        cmd = [
            "node",
            str(HARNESS_PATH),
            str(self._dev_dir),
            str(self._registry_dir),
            str(self._workspace_dir),
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"上游回环宿主启动失败：{stderr}")
        self.ready_info = json.loads(line)
        return self

    def __exit__(self, *_exc: object) -> None:
        """优雅关闭回环子进程，避免残留端口与句柄。"""
        if self._proc is None:
            return
        try:
            self.control({"action": "shutdown"})
        except Exception:
            self._proc.terminate()
        finally:
            self._proc.wait(timeout=5)
            self._proc = None

    def control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """向宿主发送无硬件测试控制事件（如注入合成样本或关闭面板）。"""
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(f"{json.dumps(payload)}\n")
        self._proc.stdin.flush()
        raw = self._proc.stdout.readline()
        if not raw:
            raise RuntimeError("上游回环宿主意外退出")
        parsed = json.loads(raw)
        if not parsed.get("ok"):
            raise RuntimeError(f"宿主控制命令失败：{parsed.get('error')}")
        return dict(parsed["result"])

    @property
    def endpoint(self) -> str:
        """返回本地 AgentBridge RPC URL。"""
        return f"http://{self.ready_info['host']}:{self.ready_info['port']}/v1/call"

    @property
    def token(self) -> str:
        """返回本次临时回环测试令牌（非真实凭据）。"""
        return str(self.ready_info["token"])


def _call_bridge(
    client: httpx.Client,
    endpoint: str,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """通过真实 HTTP 向开发副本 AgentBridge 发起单次 RPC 调用。"""
    req_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-EmberProbe-Channel": "mcp",
        "X-EmberProbe-Client": "emberlab-t11-verifier",
    }
    if headers:
        req_headers.update(headers)
    resp = client.post(
        endpoint,
        headers=req_headers,
        json={"method": method, "params": params or {}},
    )
    return resp.status_code, resp.json()


def _verify_auth_and_capabilities(
    runner: DevCopyBridgeRunner,
    client: httpx.Client,
    registry_dir: Path,
    workspace_dir: Path,
) -> dict[str, Any]:
    """验证真实 Bridge 注册发现、令牌鉴权、工作区信任、退役通道拦截与握手 fail-closed。"""
    probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)},
        registry_dir=registry_dir,
    )
    probe_result = probe.check(workspace_dir)
    assert probe_result.status == "ok", f"Bridge 探活失败：{probe_result.summary}"

    status_401, body_401 = _call_bridge(client, runner.endpoint, "invalid-token", "capabilities")
    assert status_401 == 401 and body_401["error"]["code"] == "UNAUTHORIZED"

    runner.control({"action": "set_trusted", "trusted": False})
    status_untrusted, body_untrusted = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-auth",
            "channels": ["motor_speed"],
            "independent_of_chart_ui": True,
        },
    )
    runner.control({"action": "set_trusted", "trusted": True})
    assert status_untrusted == 400 and body_untrusted["error"]["code"] == "WORKSPACE_UNTRUSTED"

    status_skill, body_skill = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "capabilities",
        headers={"X-EmberProbe-Channel": "skill"},
    )
    assert status_skill == 400 and body_skill["error"]["code"] == "AGENT_SKILLS_RETIRED"

    status_cap, body_cap = _call_bridge(client, runner.endpoint, runner.token, "capabilities")
    assert status_cap == 200
    capability = evaluate_bridge_capabilities(body_cap)
    assert capability.realtime_supported is True
    assert capability.outcome_kind == "supported"
    assert capability.can_masquerade_via_csv is False

    # 校验 independent_of_chart_ui 严格 fail-closed：缺失、null、false、字符串与数字均拒绝。
    invalid_handshakes: list[dict[str, Any]] = [
        {"consumer_id": "lab-auth", "channels": ["motor_speed"]},
        {"consumer_id": "lab-auth", "channels": ["motor_speed"], "independent_of_chart_ui": None},
        {"consumer_id": "lab-auth", "channels": ["motor_speed"], "independent_of_chart_ui": False},
        {"consumer_id": "lab-auth", "channels": ["motor_speed"], "independent_of_chart_ui": "true"},
        {"consumer_id": "lab-auth", "channels": ["motor_speed"], "independent_of_chart_ui": 1},
    ]
    for bad_params in invalid_handshakes:
        status_dep, body_dep = _call_bridge(
            client, runner.endpoint, runner.token, "lab.subscribe", bad_params
        )
        assert status_dep == 400
        assert body_dep["error"]["code"] == "CHART_DEPENDENT_SUBSCRIPTION_REJECTED"

    return {
        "scenario": "auth_trust_and_capabilities",
        "passed": True,
        "bridge_probe_status": probe_result.status,
        "realtime_supported": capability.realtime_supported,
        "strict_independent_ui_handshake_rejected_count": len(invalid_handshakes),
        "methods_present": sorted(capability.present_methods),
    }


def _verify_visible_hidden_and_panel_close(
    runner: DevCopyBridgeRunner, client: httpx.Client
) -> dict[str, Any]:
    """验证显示/隐藏通道共订、别名通道、重传幂等、同时间戳保留、关面板保活与空计划清理。"""
    before = runner.control({"action": "start_sampling"})
    assert before["planned_graph_names"] == ["motor_speed", "hidden_curve_var"]

    status_sub, body_sub = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "emberlab-proj-t11",
            "channels": [
                "motor_speed",
                "hidden_curve_var",
                "motor_current",
                "fault_flag",
                "missing_sensor",
            ],
            "independent_of_chart_ui": True,
        },
    )
    assert status_sub == 200
    sub = parse_bridge_subscription(body_sub)
    tracker = BridgeContinuationTracker(sub)

    vis = {desc.channel.channel_id: desc.chart_visible for desc in sub.channel_descriptors}
    assert vis == {
        "motor_speed": True,
        "hidden_curve_var": False,
        "motor_current": False,
        "fault_flag": False,
    }
    assert len(sub.rejected_channels) == 1
    assert sub.rejected_channels[0]["code"] == "VARIABLE_NOT_FOUND"

    after_sub = runner.control({"action": "state"})
    assert after_sub["chart_watch_names"] == ["motor_speed", "hidden_curve_var"]
    assert "motor_current" in after_sub["planned_graph_names"]

    # 长轮询空闲超时：空批、游标不变、不伪造缺失数。
    _, timeout_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {
            "subscription_id": sub.subscription_id,
            "cursor": tracker.current_cursor,
            "timeout_ms": 60,
        },
    )
    timeout_outcome = tracker.apply_pull_envelope(timeout_env)
    assert timeout_outcome.ok is True
    assert timeout_outcome.outcome_kind == "timeout"
    assert timeout_outcome.missing_sample_count is None
    assert tracker.current_cursor == sub.initial_cursor

    # 注入第 1 批含显示与隐藏通道的合成原始字节。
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
    _, pull1_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {"subscription_id": sub.subscription_id, "cursor": tracker.current_cursor, "timeout_ms": 0},
    )
    out1 = tracker.apply_pull_envelope(pull1_env)
    assert out1.ok is True and out1.accepted_batch_seqs == (1,)

    # 重放初始游标验证跨语言幂等重传去重。
    _, replay1_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {"subscription_id": sub.subscription_id, "cursor": sub.initial_cursor, "timeout_ms": 0},
    )
    replay_out = tracker.apply_pull_envelope(replay1_env)
    assert replay_out.ok is True and replay_out.retransmitted_batch_seqs == (1,)
    assert tracker.retransmit_count == 1

    # 关闭唯一 Live Watch 波形面板，确认订阅不撤销、原采样不停止。
    closed_state = runner.control({"action": "close_panel"})
    assert closed_state["panel_count"] == 0
    assert closed_state["sampling_running"] is True
    assert closed_state["session_stopped"] is False

    # 异步延迟注入同时间戳两帧，验证长轮询实时唤醒与同时间戳合法样本全部保留。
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
    _, pull2_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {
            "subscription_id": sub.subscription_id,
            "cursor": tracker.current_cursor,
            "timeout_ms": 1500,
        },
    )
    worker.join(timeout=2)
    out2 = tracker.apply_pull_envelope(pull2_env)
    assert out2.ok is True and out2.accepted_batch_seqs == (2,)
    batch2_current = [
        s for s in tracker.accepted_batches[-1].samples if s.channel_id == "motor_current"
    ]
    assert [(s.timestamp, s.value) for s in batch2_current] == [
        (1735171200010.0, 2.25),
        (1735171200010.0, 2.5),
    ]

    # 恢复面板后释放订阅，确认不停止原采样且清理 Lab 独占隐藏通道。
    runner.control({"action": "reopen_panel"})
    _, unsub_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.unsubscribe",
        {"subscription_id": sub.subscription_id, "consumer_id": "emberlab-proj-t11"},
    )
    assert unsub_env["ok"] is True
    assert unsub_env["result"]["released"] is True
    assert unsub_env["result"]["sampling_stopped"] is False
    assert unsub_env["result"]["other_consumers_affected"] is False

    after_unsub = runner.control({"action": "state"})
    assert after_unsub["sampling_running"] is True
    assert after_unsub["session_stopped"] is False
    assert after_unsub["planned_graph_names"] == ["motor_speed", "hidden_curve_var"]
    assert "motor_current" not in after_unsub["panel_latest_names"]

    # 关闭唯一面板后取消最后一个 Lab 订阅：清空残留读取计划但不停止原采样。
    _, sole_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-sole",
            "channels": ["motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    sole_sub = parse_bridge_subscription(sole_env)
    runner.control({"action": "close_panel"})
    state_before_unsub = runner.control({"action": "state"})
    assert state_before_unsub["planned_graph_names"] == ["motor_current"]

    _, sole_unsub = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.unsubscribe",
        {"subscription_id": sole_sub.subscription_id, "consumer_id": "lab-sole"},
    )
    assert sole_unsub["ok"] is True and sole_unsub["result"]["sampling_stopped"] is False
    state_after_empty = runner.control({"action": "state"})
    assert state_after_empty["active_read_plan_names"] == []
    assert state_after_empty["planned_graph_names"] == []
    assert state_after_empty["session_stopped"] is False

    # 订阅阶段 refreshSamplingPlan 拒绝时必须回滚订阅与监视项，不得泄漏容量或污染原计划。
    runner.control({"action": "fail_next_refresh"})
    status_fail, fail_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-rollback",
            "channels": ["motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    assert status_fail == 400 and fail_env["error"]["code"] == "PLAN_REJECTED"
    state_after_rollback = runner.control({"action": "state"})
    assert state_after_rollback["active_subscription_count"] == 0
    assert state_after_rollback["lab_watch_names"] == []
    assert state_after_rollback["planned_graph_names"] == []
    runner.control({"action": "reopen_panel"})

    # 同一底层变量绑定不同 channel_id 时，每个已接受通道均须产出样本。
    _, alias_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-alias",
            "channels": [
                {"channel_id": "speed_a", "variable": "motor_speed"},
                {"channel_id": "speed_b", "variable": "motor_speed"},
            ],
            "independent_of_chart_ui": True,
        },
    )
    alias_sub = parse_bridge_subscription(alias_env)
    alias_tracker = BridgeContinuationTracker(alias_sub)
    runner.control(
        {
            "action": "emit_sample",
            "t": 1735171200020.0,
            "samples": [{"name": "motor_speed", "value": 123.5}],
        }
    )
    _, alias_pull = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {
            "subscription_id": alias_sub.subscription_id,
            "cursor": alias_tracker.current_cursor,
            "timeout_ms": 0,
        },
    )
    alias_out = alias_tracker.apply_pull_envelope(alias_pull)
    assert alias_out.ok is True
    assert [(s.channel_id, s.value) for s in alias_tracker.accepted_batches[0].samples] == [
        ("speed_a", 123.5),
        ("speed_b", 123.5),
    ]
    _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.unsubscribe",
        {"subscription_id": alias_sub.subscription_id},
    )

    return {
        "scenario": "visible_hidden_panel_close_and_unsubscribe",
        "passed": True,
        "accepted_batch_seqs": list(tracker.accepted_batch_seqs),
        "retransmit_count": tracker.retransmit_count,
        "panel_closed_sampling_alive": True,
        "unsubscribe_sampling_stopped": False,
        "empty_plan_cleared_without_stop": True,
        "failed_subscribe_rolled_back": True,
        "duplicate_variable_aliases_emitted": True,
    }


def _verify_slow_consumer_and_boundaries(
    runner: DevCopyBridgeRunner, client: httpx.Client
) -> dict[str, Any]:
    """验证慢消费者环形淘汰不阻塞、容量上限、历史查询、清空历史与会话切换即时清理计划。"""
    _, fast_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-fast",
            "channels": ["motor_speed", "motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    _, slow_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-slow",
            "channels": ["motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    _, third_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-third",
            "channels": ["motor_speed"],
            "independent_of_chart_ui": True,
        },
    )
    _, cap_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-overflow",
            "channels": ["motor_speed"],
            "independent_of_chart_ui": True,
        },
    )
    cap_outcome = classify_bridge_error(cap_env, method="lab.subscribe")
    assert cap_outcome.outcome_kind == "capacity_exceeded"
    assert cap_outcome.error_code == "SUBSCRIPTION_CAPACITY_EXCEEDED"

    fast_sub = parse_bridge_subscription(fast_env)
    slow_sub = parse_bridge_subscription(slow_env)
    third_sub = parse_bridge_subscription(third_env)
    fast_tracker = BridgeContinuationTracker(fast_sub)
    slow_tracker = BridgeContinuationTracker(slow_sub)

    for idx in range(1, 6):
        runner.control(
            {
                "action": "emit_sample",
                "t": 1735171201000.0 + idx,
                "samples": [
                    {"name": "motor_speed", "value": 1300.0 + idx},
                    {"name": "motor_current", "value": float(idx)},
                ],
            }
        )
        _, p_env = _call_bridge(
            client,
            runner.endpoint,
            runner.token,
            "lab.pull",
            {
                "subscription_id": fast_sub.subscription_id,
                "cursor": fast_tracker.current_cursor,
                "timeout_ms": 0,
            },
        )
        out = fast_tracker.apply_pull_envelope(p_env)
        assert out.ok is True and out.accepted_batch_seqs == (idx,)

    state_mid = runner.control({"action": "state"})
    assert state_mid["backpressured"] is False

    _, expired_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {
            "subscription_id": slow_sub.subscription_id,
            "cursor": slow_tracker.current_cursor,
            "timeout_ms": 0,
        },
    )
    expired_outcome = slow_tracker.apply_pull_envelope(expired_env)
    assert expired_outcome.outcome_kind == "cursor_expired"
    assert expired_outcome.missing_sample_count is None

    _, hq_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.history.query",
        {"subscription_id": fast_sub.subscription_id, "channels": ["motor_current"]},
    )
    assert hq_env["ok"] is True and len(hq_env["result"]["batches"]) == 3

    # 停止采样后可读出尾批并收到 session_ended。
    runner.control(
        {
            "action": "emit_sample",
            "t": 1735171201099.0,
            "samples": [{"name": "motor_speed", "value": 1399.0}],
        }
    )
    runner.control({"action": "stop_sampling"})
    _, tail_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {
            "subscription_id": fast_sub.subscription_id,
            "cursor": fast_tracker.current_cursor,
            "timeout_ms": 0,
        },
    )
    tail_out = fast_tracker.apply_pull_envelope(tail_env)
    assert tail_out.ok is True
    assert tail_out.outcome_kind == "session_ended"
    assert tail_out.accepted_batch_seqs == (6,)

    # 重启新采样会话触发 SESSION_CHANGED，拒绝静默拼接。
    runner.control({"action": "start_sampling"})
    _, changed_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {"subscription_id": third_sub.subscription_id, "cursor": third_sub.initial_cursor},
    )
    changed_out = classify_bridge_error(changed_env, method="lab.pull")
    assert changed_out.outcome_kind == "session_changed"
    assert changed_out.requires_user_reconfirm is True

    # 释放旧订阅并新建含隐藏通道的订阅，验证 chart.history.clear 立即清理失效采样计划。
    for sid in (fast_sub.subscription_id, slow_sub.subscription_id, third_sub.subscription_id):
        _call_bridge(
            client,
            runner.endpoint,
            runner.token,
            "lab.unsubscribe",
            {"subscription_id": sid},
        )

    _, fresh_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-clear",
            "channels": ["motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    fresh_sub = parse_bridge_subscription(fresh_env)
    fresh_tracker = BridgeContinuationTracker(fresh_sub)
    state_before_clear = runner.control({"action": "state"})
    assert "motor_current" in state_before_clear["planned_graph_names"]

    _, clr_res = _call_bridge(
        client, runner.endpoint, runner.token, "chart.history.clear", {"panelId": 1}
    )
    assert clr_res["ok"] is True
    state_after_clear = runner.control({"action": "state"})
    assert state_after_clear["planned_graph_names"] == ["motor_speed", "hidden_curve_var"]
    assert state_after_clear["session_stopped"] is False

    _, cleared_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {"subscription_id": fresh_sub.subscription_id, "cursor": fresh_tracker.current_cursor},
    )
    cleared_out = fresh_tracker.apply_pull_envelope(cleared_env)
    assert cleared_out.outcome_kind == "history_cleared"
    assert cleared_out.requires_user_reconfirm is True

    # 验证 ELF 变更（notifySessionChanged 路径）同样立即清理失效隐藏通道计划。
    _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.unsubscribe",
        {"subscription_id": fresh_sub.subscription_id},
    )
    _, elf_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.subscribe",
        {
            "consumer_id": "lab-elf",
            "channels": ["motor_current"],
            "independent_of_chart_ui": True,
        },
    )
    elf_sub = parse_bridge_subscription(elf_env)
    runner.control({"action": "change_elf", "sha256": "22222222222222222222222222222222"})
    state_after_elf = runner.control({"action": "state"})
    assert state_after_elf["planned_graph_names"] == ["motor_speed", "hidden_curve_var"]
    assert state_after_elf["session_stopped"] is False
    _, elf_pull_env = _call_bridge(
        client,
        runner.endpoint,
        runner.token,
        "lab.pull",
        {"subscription_id": elf_sub.subscription_id, "cursor": elf_sub.initial_cursor},
    )
    assert classify_bridge_error(elf_pull_env, method="lab.pull").outcome_kind == "session_changed"

    # 校验审计日志未泄露敏感参数值。
    final_state = runner.control({"action": "state"})
    audit_dump = json.dumps(final_state["audit_log"], ensure_ascii=False)
    assert "motor_current" not in audit_dump
    assert "emberlab-proj-t11" not in audit_dump

    return {
        "scenario": "slow_consumer_capacity_and_boundaries",
        "passed": True,
        "fast_accepted_seqs": list(fast_tracker.accepted_batch_seqs),
        "slow_outcome": expired_outcome.outcome_kind,
        "capacity_outcome": cap_outcome.outcome_kind,
        "session_ended_tail_committed": True,
        "session_changed_outcome": changed_out.outcome_kind,
        "history_cleared_outcome": cleared_out.outcome_kind,
        "invalidation_cleared_stale_plan": True,
        "audit_parameter_redacted": True,
    }


def verify_patch_reproducibility(base_dir: Path) -> dict[str, Any]:
    """先校验基线确为 48c61bce，再在临时副本上应用最小补丁并运行上游零硬件测试套件。"""
    baseline_check = verify_baseline_identity(base_dir)
    with tempfile.TemporaryDirectory(prefix="ep-t11-repro-") as tmp:
        repro = Path(tmp) / "emberprobe"
        shutil.copytree(base_dir, repro)
        subprocess.run(["git", "init", "-q"], cwd=repro, check=True)
        subprocess.run(["git", "apply", "--check", str(PATCH_PATH)], cwd=repro, check=True)
        subprocess.run(["git", "apply", str(PATCH_PATH)], cwd=repro, check=True)
        checks = [
            ["node", "scripts/run-tests.js", "--syntax"],
            ["node", "test/agent-routes.test.js"],
            ["node", "test/bridge-security.test.js"],
            ["node", "test/test-helper-reuse.test.js"],
            ["node", "test/lab-stream-service.test.js"],
        ]
        for cmd in checks:
            subprocess.run(cmd, cwd=repro, check=True, capture_output=True, text=True)
    return {
        "patch_path": str(PATCH_PATH.relative_to(REPO_ROOT)),
        "baseline_identity": baseline_check,
        "git_apply_clean": True,
        "upstream_checks_passed": [" ".join(cmd) for cmd in checks],
    }


def run_verification(dev_dir: Path, base_dir: Path | None = None) -> dict[str, Any]:
    """执行完整 T11 开发副本联调验证，返回结构化证据字典。"""
    verified_dev, verified_base = resolve_upstream_paths(dev_dir, base_dir)
    with tempfile.TemporaryDirectory(prefix="ep-t11-reg-") as tmp:
        tmp_path = Path(tmp)
        registry_dir = tmp_path / "agent-bridges"
        workspace_dir = tmp_path / "motor-bench"
        workspace_dir.mkdir(parents=True, exist_ok=True)
        with (
            DevCopyBridgeRunner(verified_dev, registry_dir, workspace_dir) as runner,
            httpx.Client(timeout=5.0, trust_env=False) as client,
        ):
            s1 = _verify_auth_and_capabilities(runner, client, registry_dir, workspace_dir)
            s2 = _verify_visible_hidden_and_panel_close(runner, client)
            s3 = _verify_slow_consumer_and_boundaries(runner, client)
            build_info = {
                "upstream_repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
                "upstream_baseline_commit": UPSTREAM_BASELINE_COMMIT,
                "package_version": runner.ready_info["package_version"],
                "build_version_label": runner.ready_info["build_version_label"],
                "patch_file": str(PATCH_PATH.relative_to(REPO_ROOT)),
                "diff_from_official_release": (
                    "基线 48c61bce 与正式版未提供 lab.* 独立订阅与增量读取接口；"
                    "当前仅在隔离开发副本与 Lab 补丁中实现。"
                ),
            }

    patch_repro = verify_patch_reproducibility(verified_base) if verified_base is not None else None
    return {
        "ticket": "v0.1-T11",
        "issue": "#12",
        "verification_origin": "local_dev_copy_loopback",
        "hardware_executed": False,
        "hardware_verified": False,
        "real_credentials_used": False,
        "permissions_modified": False,
        "verification_scope": (
            "本地隔离开发副本真实 AgentBridge/AgentService/agentRoutes/LiveWatchController/"
            "batchedFrameDelivery/LabStreamService 无硬件回环软件集成验证（非 GitHub CI 环境）"
        ),
        "build_info": build_info,
        "scenarios": [s1, s2, s3],
        "patch_reproducibility": patch_repro,
    }


def main() -> int:
    """CLI 入口：运行 T11 联调验证并可选输出 JSON 证据文件。"""
    parser = argparse.ArgumentParser(description="Verify EmberProbe T11 upstream dev copy")
    parser.add_argument(
        "--dev-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", ""),
        help="隔离的上游开发副本目录（或设置 EMBERPROBE_UPSTREAM_DEV_DIR）",
    )
    parser.add_argument(
        "--base-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_BASE_DIR", ""),
        help="只读上游 48c61bce 基线目录（或设置 EMBERPROBE_UPSTREAM_BASE_DIR）",
    )
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    dev_dir, base_dir = resolve_upstream_paths(args.dev_dir, args.base_dir)
    report = run_verification(dev_dir, base_dir)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
