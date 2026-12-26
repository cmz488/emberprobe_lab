"""EmberProbe v0.1 T13 原始样本核对无硬件回环与独立对照验证脚本。

必须通过显式参数（--dev-dir / --base-dir）或环境变量
（EMBERPROBE_UPSTREAM_DEV_DIR / EMBERPROBE_UPSTREAM_BASE_DIR）指定隔离副本路径，
严禁硬编码本机临时目录；全程无硬件访问、无设备写入、无真实凭据，
并明确标记 hardware_executed = False 与 hardware_verified = False。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from emberlab.bridge import BridgeDescriptor, EmberProbeBridgeProbe
from emberlab.data import Batch, RecordedDataset, RecordingSource, Sample
from emberlab.experiment import Experiment
from emberlab.live_stream import (
    BridgeLiveSource,
    HttpBridgeRpcClient,
    check_realtime_capability,
)
from emberlab.raw_archive import (
    ArchiveChannelSeries,
    ArchiveSample,
    UpstreamRawArchive,
    parse_upstream_csv_archive,
    parse_upstream_history_query_archive,
)
from emberlab.raw_verification import (
    ChartLayoutSnapshot,
    HardwareCaptureProfile,
    RawComparisonConfig,
    SamplingConditionRecord,
    UpstreamBuildRecord,
    render_raw_verification_markdown,
    verify_raw_acceptance,
)
from emberlab.window import ChannelSeries, DataStream, Window

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "scripts" / "upstream_t13_harness.cjs"
BASELINE_MANIFEST_PATH = REPO_ROOT / "upstream" / "emberprobe-48c61bce" / "baseline-manifest.json"
PATCH_REL_PATH = "upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"


def _sha256_file(path: Path) -> str:
    """计算文件 SHA-256 十六进制摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_baseline_identity(base_dir: Path) -> dict[str, Any]:
    """核验只读基线目录确为干净的上游 48c61bce 且不含 lab.* 拟议实时路由。"""
    if not base_dir.is_dir():
        raise ValueError(f"上游基线目录不存在：{base_dir}")
    manifest = json.loads(BASELINE_MANIFEST_PATH.read_text(encoding="utf-8"))
    expected_commit = manifest["upstream_baseline_commit"]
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

    routes_text = (base_dir / "src" / "services" / "agentRoutes.js").read_text(encoding="utf-8")
    has_lab_routes = '"lab.subscribe"' in routes_text or '"lab.pull"' in routes_text
    if has_lab_routes:
        raise ValueError("只读基线目录意外包含 lab.* 路由，非干净 48c61bce 基线")

    return {
        "verified": True,
        "expected_commit": expected_commit,
        "verified_files_count": len(files_sha256),
        "baseline_lacks_lab_routes": not has_lab_routes,
    }


def resolve_upstream_paths(
    raw_dev: str | Path | None,
    raw_base: str | Path | None = None,
) -> tuple[Path, Path | None]:
    """显式解析并校验开发副本与可选只读基线路径，拒绝隐式默认与无效路径。"""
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
    if not (dev_dir / "src" / "services" / "samplingArchive.js").is_file():
        raise ValueError(f"开发副本缺少 src/services/samplingArchive.js：{dev_dir}")

    base_text = str(raw_base or "").strip()
    if not base_text:
        return dev_dir, None
    base_dir = Path(base_text).expanduser().resolve()
    if not base_dir.is_dir():
        raise ValueError(f"显式指定的上游基线目录不存在：{base_dir}")
    verify_baseline_identity(base_dir)
    return dev_dir, base_dir


class T13LoopbackHarness:
    """管理 T13 上游开发副本无硬件回环宿主进程与临时归档目录。"""

    def __init__(
        self,
        dev_dir: Path,
        registry_dir: Path,
        workspace_dir: Path,
        archive_dir: Path,
    ) -> None:
        self._dev_dir = dev_dir
        self._registry_dir = registry_dir
        self._workspace_dir = workspace_dir
        self._archive_dir = archive_dir
        self._proc: subprocess.Popen[str] | None = None
        self.ready_info: dict[str, Any] = {}

    def __enter__(self) -> T13LoopbackHarness:
        """启动无硬件回环子进程并读取就绪端点信息。"""
        cmd = [
            "node",
            str(HARNESS_PATH),
            str(self._dev_dir),
            str(self._registry_dir),
            str(self._workspace_dir),
            str(self._archive_dir),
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
            raise RuntimeError(f"T13 回环宿主启动失败：{stderr}")
        self.ready_info = json.loads(line)
        return self

    def __exit__(self, *_exc: object) -> None:
        """关闭回环子进程并清理资源。"""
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
        """向宿主发送无硬件合成控制事件。"""
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(f"{json.dumps(payload)}\n")
        self._proc.stdin.flush()
        raw = self._proc.stdout.readline()
        if not raw:
            raise RuntimeError("T13 回环宿主意外退出")
        parsed = json.loads(raw)
        if not parsed.get("ok"):
            raise RuntimeError(f"宿主控制命令失败：{parsed.get('error')}")
        return dict(parsed["result"])

    def locate_descriptor(self) -> BridgeDescriptor:
        """通过真实 EmberProbeBridgeProbe 发现本次回环的本地 Bridge 描述器。"""
        probe = EmberProbeBridgeProbe(
            env={"EMBERPROBE_BRIDGE_REGISTRY": str(self._registry_dir)},
            registry_dir=self._registry_dir,
        )
        located = probe.locate(self._workspace_dir)
        if not isinstance(located, BridgeDescriptor):
            raise RuntimeError(f"回环 Bridge 发现失败：{located.summary}")
        return located


def _call_public_bridge(
    client: httpx.Client,
    descriptor: BridgeDescriptor,
    method: str,
    params: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """仅调用上游公开只读 Bridge RPC（watch.list / chart.panels.list / exportCsv 等）。"""
    resp = client.post(
        descriptor.endpoint,
        headers={
            "Authorization": f"Bearer {descriptor.token}",
            "Content-Type": "application/json",
            "X-EmberProbe-Channel": "mcp",
            "X-EmberProbe-Client": "emberlab-t13-verifier",
        },
        json={"method": method, "params": dict(params or {})},
    )
    return dict(resp.json())


def _capture_layout_snapshot(
    http_client: httpx.Client,
    descriptor: BridgeDescriptor,
    harness: T13LoopbackHarness,
) -> ChartLayoutSnapshot:
    """结合公开 watch.list / chart.panels.list 与只读显隐状态采集布局快照。"""
    panels_env = _call_public_bridge(http_client, descriptor, "chart.panels.list")
    watch_env = _call_public_bridge(http_client, descriptor, "watch.list")
    raw_layout = harness.control({"action": "layout_snapshot"})
    assert panels_env.get("ok") is True and watch_env.get("ok") is True

    panels_result = panels_env["result"]
    watch_result = watch_env["result"]
    panel_ids = tuple(int(p["panelId"]) for p in panels_result["panels"])
    chart_names = tuple(str(v["name"]) for v in watch_result["chart"]["variables"])
    sidebar_names = tuple(str(v["name"]) for v in watch_result["sidebar"])
    return ChartLayoutSnapshot(
        panel_ids=panel_ids,
        focused_panel_id=panels_result["focusedPanelId"],
        chart_watch_names=chart_names,
        sidebar_watch_names=sidebar_names,
        curve_visibility=dict(raw_layout["curve_visibility"]),
    )


def _emit_loopback_sequence(harness: T13LoopbackHarness) -> None:
    """按 T13 核对场景注入含亚微秒舍入、亚毫秒时间点、同时间戳双帧与采样断点的合成帧。"""
    harness.control(
        {
            "action": "emit_sample",
            "t": 1735171200005.1254,
            "samples": [
                {"name": "motor_speed", "value": 1200.5},
                {"name": "hidden_curve_var", "value": 101},
                {"name": "motor_current", "value": 1.25},
                {"name": "fault_flag", "value": 0},
            ],
        }
    )
    harness.control(
        {
            "action": "emit_sample",
            "t": 1735171200010.375,
            "samples": [
                {"name": "motor_speed", "value": 1215.25},
                {"name": "hidden_curve_var", "value": 102},
                {"name": "motor_current", "value": 1.75},
                {"name": "fault_flag", "value": 0},
            ],
        }
    )
    # 同一时间戳连续两帧，核验 Lab 与上游 CSV 均完整保留两条合法样本。
    harness.control(
        {
            "action": "emit_frames",
            "frames": [
                {
                    "t": 1735171200015.250,
                    "samples": [
                        {"name": "motor_speed", "value": 1230.0},
                        {"name": "hidden_curve_var", "value": 103},
                        {"name": "motor_current", "value": 2.125},
                        {"name": "fault_flag", "value": 0},
                    ],
                },
                {
                    "t": 1735171200015.250,
                    "samples": [
                        {"name": "motor_speed", "value": 1235.5},
                        {"name": "hidden_curve_var", "value": 104},
                        {"name": "motor_current", "value": 2.375},
                        {"name": "fault_flag", "value": 1},
                    ],
                },
            ],
        }
    )
    # 注入显式采样断点后再继续采样，验证跨断点保留与 CSV 缺少断点元数据的识别。
    harness.control({"action": "sample_gap", "reason": "backlog_dropped"})
    harness.control(
        {
            "action": "emit_sample",
            "t": 1735171200045.500,
            "samples": [
                {"name": "motor_speed", "value": 1260.0},
                {"name": "hidden_curve_var", "value": 105},
                {"name": "motor_current", "value": 2.0},
                {"name": "fault_flag", "value": 1},
            ],
        }
    )
    harness.control(
        {
            "action": "emit_sample",
            "t": 1735171200050.750,
            "samples": [
                {"name": "motor_speed", "value": 1275.5},
                {"name": "hidden_curve_var", "value": 106},
                {"name": "motor_current", "value": 1.875},
                {"name": "fault_flag", "value": 0},
            ],
        }
    )


def _build_loopback_profile(
    ready_info: Mapping[str, object],
    baseline_commit: str,
) -> HardwareCaptureProfile:
    """构造明确标记无硬件回环来源的环境档案（严禁伪装成 real_hardware_paired）。"""
    return HardwareCaptureProfile(
        evidence_origin="local_dev_copy_loopback",
        mcu=None,
        sensor=None,
        probe=None,
        firmware="t13_bench_synthetic.elf@333333333333（无硬件内存符号）",
        upstream_build=UpstreamBuildRecord(
            repo="BakeSheep/EmberProbe-MCU-Flash-Debug",
            baseline_commit=baseline_commit,
            version_label=str(ready_info["build_version_label"]),
            patch_or_commit=PATCH_REL_PATH,
            diff_from_official_release=(
                "上游基线 48c61bce 与正式版未提供 lab.* 独立订阅与增量读取接口；"
                "本验证使用本地隔离开发副本的 T11 最小补丁，无真实硬件参与。"
            ),
        ),
        sampling_conditions=SamplingConditionRecord(
            operating_condition="无硬件回环合成场景（亚毫秒时间点 + 同时间戳双帧 + 显式断点）",
            configured_interval_ms=5.0,
            clock_source="host_monotonic_aligned",
            time_source_role="host_received",
            time_unit="ms",
            host_os=platform.platform(),
            vscode_version="headless-loopback",
            emberlab_version="0.1.0",
            notes="仅用于验证软件核对链路，不替代真实 MCU 与普通传感器验收。",
        ),
    )


def _mutate_channel_samples(
    cid: str,
    series: ChannelSeries,
    *,
    drop_index: int | None,
    perturb_index: int | None,
    duplicate_index: int | None,
) -> list[Sample]:
    """按指定索引对单通道样本注入丢样、扰动或重复样本。"""
    target = cid == "motor_speed"
    out: list[Sample] = []
    rows = zip(
        series.timestamps.tolist(),
        series.raw_values,
        series.valid_mask.tolist(),
        series.missing_mask.tolist(),
        strict=True,
    )
    for idx, (ts, val, valid, miss) in enumerate(rows):
        if target and drop_index == idx:
            continue
        adj_val = float(val) + 1.25 if (target and perturb_index == idx) else val  # type: ignore[arg-type]
        sample = Sample(
            channel_id=cid,
            timestamp=float(ts),
            value=adj_val,
            valid=bool(valid),
            missing=bool(miss),
        )
        out.append(sample)
        if target and duplicate_index == idx:
            out.append(sample)
    return out


def _clone_window_with_mutation(
    window: Window,
    *,
    drop_index: int | None = None,
    perturb_index: int | None = None,
    duplicate_index: int | None = None,
) -> Window:
    """从真实回环冻结窗口构造受控反例窗口，用于验证故障检出能力。"""
    samples: list[Sample] = []
    for cid, series in window.series.items():
        samples.extend(
            _mutate_channel_samples(
                cid,
                series,
                drop_index=drop_index,
                perturb_index=perturb_index,
                duplicate_index=duplicate_index,
            )
        )

    ds = RecordedDataset(
        dataset_id="t13-negative-control",
        source_ref="memory://t13-negative-control",
        session=window.session,
        channels=window.channels,
        batches=(
            Batch(
                batch_seq=1,
                session_id=window.session.session_id,
                samples=tuple(samples),
            ),
        ),
    )
    return DataStream(RecordingSource(ds)).freeze_window()


def _clone_csv_archive_with(
    csv_archive: UpstreamRawArchive,
    *,
    history_truncated: bool | None = None,
    session_id: str | None = None,
    shift_first_speed_ms: float = 0.0,
) -> UpstreamRawArchive:
    """基于真实回环 CSV 归档构造受控反例归档副本。"""
    channels = dict(csv_archive.channels)
    if shift_first_speed_ms != 0.0:
        speed_series = csv_archive.channels["motor_speed [f32]"]
        shifted = list(speed_series.samples)
        shifted[0] = ArchiveSample(
            timestamp=shifted[0].timestamp + shift_first_speed_ms,
            value=shifted[0].value,
            valid=True,
            missing=False,
            row_index=shifted[0].row_index,
        )
        channels["motor_speed [f32]"] = ArchiveChannelSeries(
            archive_column=speed_series.archive_column,
            variable=speed_series.variable,
            value_type=speed_series.value_type,
            samples=tuple(shifted),
            empty_cell_timestamps=speed_series.empty_cell_timestamps,
        )
    return UpstreamRawArchive(
        source_kind=csv_archive.source_kind,
        source_ref=csv_archive.source_ref,
        clock_source=csv_archive.clock_source,
        time_source_role=csv_archive.time_source_role,
        time_unit=csv_archive.time_unit,
        timestamp_precision=csv_archive.timestamp_precision,
        observed_timestamp_precision=csv_archive.observed_timestamp_precision,
        channels=channels,
        history_truncated=(
            csv_archive.history_truncated if history_truncated is None else history_truncated
        ),
        session_id=csv_archive.session_id if session_id is None else session_id,
        history_revision=csv_archive.history_revision,
        boundaries=csv_archive.boundaries,
        total_rows=csv_archive.total_rows,
        independence_kind=csv_archive.independence_kind,
        supports_boundaries=csv_archive.supports_boundaries,
        content_sha256=csv_archive.content_sha256,
    )


def _run_negative_controls(
    clean_window: Window,
    clean_csv_archive: UpstreamRawArchive,
    gap_window: Window,
    gap_csv_archive: UpstreamRawArchive,
    profile: HardwareCaptureProfile,
    visibility: Mapping[str, bool],
    layout_before: ChartLayoutSnapshot,
    layout_after: ChartLayoutSnapshot,
) -> list[dict[str, Any]]:
    """基于真实回环数据执行 9 组独立故障对照，确认各类违例均被精准拒收且不标 valid。"""
    clean_cfg = RawComparisonConfig(
        common_channels=("motor_speed", "hidden_curve_var"),
        start_time=1735171200005.0,
        end_time=1735171200016.0,
    )
    controls: list[dict[str, Any]] = []

    # 1. 静默丢弃单条常规样本 -> 必须因 unexplained_drop 失败。
    rep_drop = verify_raw_acceptance(
        window=_clone_window_with_mutation(clean_window, drop_index=1),
        archive=clean_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_drop.software_verification_passed is False
    assert rep_drop.a2.total_unexplained_drops == 1
    assert "valid" not in rep_drop.a2.quality_flags
    controls.append({"case": "unexplained_single_drop", "rejected_as_expected": True})

    # 2. 折叠同时间戳第二条样本 -> 必须因 same_timestamp_preserved=False 与丢样失败。
    rep_same_ts = verify_raw_acceptance(
        window=_clone_window_with_mutation(clean_window, drop_index=3),
        archive=clean_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_same_ts.software_verification_passed is False
    assert rep_same_ts.a2.all_same_timestamp_preserved is False
    assert rep_same_ts.a2.total_unexplained_drops == 1
    assert "valid" not in rep_same_ts.a2.quality_flags
    controls.append({"case": "collapsed_same_timestamp_duplicate", "rejected_as_expected": True})

    # 3. 篡改样本值 -> 必须因 value_mismatch 失败。
    rep_val = verify_raw_acceptance(
        window=_clone_window_with_mutation(clean_window, perturb_index=0),
        archive=clean_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_val.software_verification_passed is False
    assert rep_val.a2.total_value_mismatches == 1
    assert "valid" not in rep_val.a2.quality_flags
    controls.append({"case": "value_perturbation", "rejected_as_expected": True})

    # 4. 重复计数额外样本 -> 必须因 unexplained_extra 失败且不含 valid。
    rep_extra = verify_raw_acceptance(
        window=_clone_window_with_mutation(clean_window, duplicate_index=0),
        archive=clean_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_extra.software_verification_passed is False
    assert rep_extra.a2.total_unexplained_extras == 1
    assert "invalid" in rep_extra.a2.quality_flags
    assert "valid" not in rep_extra.a2.quality_flags
    controls.append({"case": "extra_duplicate_sample", "rejected_as_expected": True})

    # 5. 图表布局被改动 -> 必须因 layout_unchanged=False 使 A1 失败。
    mutated_layout = ChartLayoutSnapshot(
        panel_ids=layout_after.panel_ids,
        focused_panel_id=layout_after.focused_panel_id,
        chart_watch_names=(*layout_after.chart_watch_names, "motor_current"),
        sidebar_watch_names=layout_after.sidebar_watch_names,
        curve_visibility=layout_after.curve_visibility,
    )
    rep_layout = verify_raw_acceptance(
        window=clean_window,
        archive=clean_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=mutated_layout,
        config=clean_cfg,
    )
    assert rep_layout.a1.passed is False
    assert rep_layout.a1.layout_diff.unchanged is False
    controls.append({"case": "chart_layout_mutated", "rejected_as_expected": True})

    # 6. 归档时间戳偏移超精度容差 -> 必须失败。
    rep_time = verify_raw_acceptance(
        window=clean_window,
        archive=_clone_csv_archive_with(clean_csv_archive, shift_first_speed_ms=0.05),
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_time.software_verification_passed is False
    assert "valid" not in rep_time.a2.quality_flags
    controls.append({"case": "timestamp_precision_violation", "rejected_as_expected": True})

    # 7. 截断归档 history_truncated=True -> 必须使 A2 失败。
    rep_trunc = verify_raw_acceptance(
        window=clean_window,
        archive=_clone_csv_archive_with(clean_csv_archive, history_truncated=True),
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_trunc.a2.passed is False
    assert "insufficient" in rep_trunc.a2.quality_flags
    controls.append({"case": "history_truncated_rejected", "rejected_as_expected": True})

    # 8. 会话标识不匹配 -> 必须使 A2 失败。
    rep_sess = verify_raw_acceptance(
        window=clean_window,
        archive=_clone_csv_archive_with(clean_csv_archive, session_id="sess-mismatch"),
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=clean_cfg,
    )
    assert rep_sess.a2.passed is False
    assert rep_sess.a2.session_id_match is False
    assert "invalid" in rep_sess.a2.quality_flags
    controls.append({"case": "session_id_mismatch_rejected", "rejected_as_expected": True})

    # 9. Lab 侧含断点而 CSV 不携带断点元数据 -> 必须报边界证据不足不通过独立 A2。
    rep_csv_gap = verify_raw_acceptance(
        window=gap_window,
        archive=gap_csv_archive,
        capture_profile=profile,
        channel_visibility=visibility,
        layout_before=layout_before,
        layout_after=layout_after,
        config=RawComparisonConfig(
            common_channels=("motor_speed", "hidden_curve_var"),
            start_time=1735171200005.0,
            end_time=1735171200051.0,
        ),
    )
    assert rep_csv_gap.a2.passed is False
    assert rep_csv_gap.a2.all_boundaries_preserved is False
    assert "discontinuous" in rep_csv_gap.a2.quality_flags
    assert "insufficient" in rep_csv_gap.a2.quality_flags
    controls.append({"case": "csv_lacks_boundary_metadata_rejected", "rejected_as_expected": True})

    return controls


def _execute_live_loopback_session(
    harness: T13LoopbackHarness,
    http_client: httpx.Client,
    rpc_client: HttpBridgeRpcClient,
    descriptor: BridgeDescriptor,
    baseline_commit: str,
) -> dict[str, Any]:
    """在已建立的本地回环上执行 A1/A2 独立 CSV 核对、同源辅助对照与 9 组负例对照。"""
    layout_before = _capture_layout_snapshot(http_client, descriptor, harness)
    cap = check_realtime_capability(rpc_client)
    assert cap.realtime_supported is True

    source = BridgeLiveSource.connect(
        channels=["motor_speed", "hidden_curve_var", "motor_current", "fault_flag"],
        rpc_client=rpc_client,
        consumer_id="emberlab-t13-loopback",
    )
    try:
        layout_after = _capture_layout_snapshot(http_client, descriptor, harness)
        run = Experiment(name="t13-loopback-raw-check").create_run(source)
        _emit_loopback_sequence(harness)

        steps = run.pull_available(max_pulls=16, timeout_ms=0)
        assert any(step.accepted_batch_count > 0 for step in steps)

        replay_step = run.pull_once(cursor=source.subscription.initial_cursor, timeout_ms=0)
        assert replay_step.outcome.ok is True
        assert replay_step.retransmitted_batch_count >= 1

        # 连续无断点区间（[5.0, 16.0] ms）：用于与独立 CSV 归档逐点核验。
        clean_window = run.freeze_window(start_time=1735171200005.0, end_time=1735171200016.0)
        # 含显式采样断点的完整区间（[5.0, 51.0] ms）：验证断点保留与同源辅助对照。
        gap_window = run.freeze_window(start_time=1735171200005.0, end_time=1735171200051.0)
        pre_extra_counts = {
            cid: clean_window.series[cid].sample_count for cid in clean_window.series
        }

        harness.control(
            {
                "action": "emit_sample",
                "t": 1735171200060.0,
                "samples": [
                    {"name": "motor_speed", "value": 1300.0},
                    {"name": "hidden_curve_var", "value": 107},
                    {"name": "motor_current", "value": 1.5},
                    {"name": "fault_flag", "value": 0},
                ],
            }
        )
        run.pull_available(max_pulls=4, timeout_ms=0)
        post_extra_counts = {
            cid: clean_window.series[cid].sample_count for cid in clean_window.series
        }
        assert pre_extra_counts == post_extra_counts

        harness.control({"action": "flush_archive"})
        clean_csv_env = _call_public_bridge(
            http_client,
            descriptor,
            "variables.exportCsv",
            {"panelId": 1, "from": 1735171200005.0, "to": 1735171200016.0},
        )
        assert clean_csv_env.get("ok") is True, f"exportCsv 失败：{clean_csv_env}"
        clean_csv_result = clean_csv_env["result"]
        assert clean_csv_result["historyTruncated"] is False

        gap_csv_env = _call_public_bridge(
            http_client,
            descriptor,
            "variables.exportCsv",
            {"panelId": 1, "from": 1735171200005.0, "to": 1735171200051.0},
        )
        assert gap_csv_env.get("ok") is True
        gap_csv_result = gap_csv_env["result"]
        assert gap_csv_result["historyTruncated"] is False

        hq_env = _call_public_bridge(
            http_client,
            descriptor,
            "lab.history.query",
            {
                "subscription_id": source.subscription_id,
                "start_time": 1735171200005.0,
                "end_time": 1735171200051.0,
            },
        )
        assert hq_env.get("ok") is True, f"lab.history.query 失败：{hq_env}"
        assert hq_env["result"]["truncated"] is False

        visibility = {
            desc.channel.channel_id: desc.chart_visible for desc in source.channel_descriptors
        }
        profile = _build_loopback_profile(harness.ready_info, baseline_commit)

        clean_csv_archive = parse_upstream_csv_archive(
            str(clean_csv_result["csv"]),
            source_ref="upstream://variables.exportCsv(panelId=1,clean)",
            clock_source="host_monotonic_aligned",
            time_source_role="host_received",
            time_unit="ms",
            timestamp_precision=0.001,
            history_truncated=bool(clean_csv_result["historyTruncated"]),
            session_id=source.session_id,
        )
        gap_csv_archive = parse_upstream_csv_archive(
            str(gap_csv_result["csv"]),
            source_ref="upstream://variables.exportCsv(panelId=1,gap)",
            clock_source="host_monotonic_aligned",
            time_source_role="host_received",
            time_unit="ms",
            timestamp_precision=0.001,
            history_truncated=bool(gap_csv_result["historyTruncated"]),
            session_id=source.session_id,
        )
        csv_report = verify_raw_acceptance(
            window=clean_window,
            archive=clean_csv_archive,
            capture_profile=profile,
            channel_visibility=visibility,
            layout_before=layout_before,
            layout_after=layout_after,
            independent_of_chart_ui=source.subscription.independent_of_chart_ui,
            lab_time_source_role=source.subscription.time_source_role,
            config=RawComparisonConfig(
                common_channels=("motor_speed", "hidden_curve_var"),
                start_time=1735171200005.0,
                end_time=1735171200016.0,
            ),
        )

        # lab.history.query 与 lab.pull 同源，仅作覆盖非图表隐藏通道与断点的辅助对照。
        hq_archive = parse_upstream_history_query_archive(
            hq_env,
            source_ref="upstream://lab.history.query",
            timestamp_precision=0.001,
        )
        hq_auxiliary_report = verify_raw_acceptance(
            window=gap_window,
            archive=hq_archive,
            capture_profile=profile,
            channel_visibility=visibility,
            layout_before=layout_before,
            layout_after=layout_after,
            independent_of_chart_ui=source.subscription.independent_of_chart_ui,
            lab_time_source_role=source.subscription.time_source_role,
            config=RawComparisonConfig(
                common_channels=(
                    "motor_speed",
                    "hidden_curve_var",
                    "motor_current",
                    "fault_flag",
                ),
                start_time=1735171200005.0,
                end_time=1735171200051.0,
            ),
        )
        negative_controls = _run_negative_controls(
            clean_window,
            clean_csv_archive,
            gap_window,
            gap_csv_archive,
            profile,
            visibility,
            layout_before,
            layout_after,
        )
        return {
            "csv_report": csv_report,
            "hq_auxiliary_report": hq_auxiliary_report,
            "negative_controls": negative_controls,
            "retransmit_count": run.stream.retransmit_count,
        }
    finally:
        unsub = source.close()
        assert unsub is not None and unsub.get("ok") is True


def run_t13_loopback_verification(
    dev_dir: Path,
    base_dir: Path | None = None,
) -> tuple[dict[str, Any], str]:
    """执行完整的 T13 上游开发副本无硬件回环验证，返回 (json_dict, markdown)。"""
    manifest = json.loads(BASELINE_MANIFEST_PATH.read_text(encoding="utf-8"))
    baseline_commit = str(manifest["upstream_baseline_commit"])
    baseline_check = verify_baseline_identity(base_dir) if base_dir is not None else None

    with contextlib.ExitStack() as stack:
        tmp_root = stack.enter_context(tempfile.TemporaryDirectory(prefix="emberlab-t13-loopback-"))
        root = Path(tmp_root)
        reg_dir = root / "registry"
        ws_dir = root / "workspace"
        arch_dir = root / "archive"
        ws_dir.mkdir(parents=True, exist_ok=True)

        harness = stack.enter_context(T13LoopbackHarness(dev_dir, reg_dir, ws_dir, arch_dir))
        harness.control({"action": "start_sampling"})
        descriptor = harness.locate_descriptor()
        http_client = stack.enter_context(httpx.Client(timeout=10.0, trust_env=False))
        rpc_client = stack.enter_context(HttpBridgeRpcClient(descriptor, timeout_s=5.0))
        outcome = _execute_live_loopback_session(
            harness,
            http_client,
            rpc_client,
            descriptor,
            baseline_commit,
        )

    csv_report = outcome["csv_report"]
    hq_aux = outcome["hq_auxiliary_report"]
    assert csv_report.software_verification_passed is True
    assert csv_report.a2.independent_archive_verified is True
    assert csv_report.a2.quality_flags == ("valid",)
    assert csv_report.hardware_verified is False

    assert hq_aux.a2.archive_independence == "same_source_auxiliary"
    assert hq_aux.a2.independent_archive_verified is False
    assert hq_aux.a2.point_comparison_passed is True
    assert hq_aux.a2.all_boundaries_preserved is True
    assert hq_aux.a2.passed is False
    assert hq_aux.hardware_verified is False

    evidence_payload: dict[str, Any] = {
        "ticket": "v0.1-T13",
        "issue": "#14",
        "verification_origin": "local_dev_copy_loopback",
        "hardware_executed": False,
        "hardware_verified": False,
        "a1_hardware_status": csv_report.a1.hardware_status,
        "a2_hardware_status": csv_report.a2.hardware_status,
        "software_verification_passed": (
            csv_report.software_verification_passed and hq_aux.a2.point_comparison_passed
        ),
        "independent_archive_scope": (
            "variables.exportCsv 独立 CSV 归档仅覆盖图表监视通道（显示通道 motor_speed + "
            "隐藏曲线 hidden_curve_var）；非图表隐藏通道 motor_current 与 fault_flag 仅有"
            "同源 lab.history.query 辅助对照，尚未具备上游独立归档覆盖。"
        ),
        "real_credentials_used": False,
        "permissions_modified": False,
        "private_archive_layout_used": False,
        "frozen_window_immutability_verified": True,
        "retransmit_idempotent_dedup_count": outcome["retransmit_count"],
        "baseline_identity": baseline_check,
        "independent_chart_csv_verification": csv_report.to_dict(),
        "same_source_history_query_auxiliary_check": hq_aux.to_dict(),
        "negative_controls": outcome["negative_controls"],
        "pending_real_hardware_items": list(csv_report.pending_real_hardware_items),
    }
    markdown = render_raw_verification_markdown(csv_report)
    return evidence_payload, markdown


def _parse_args() -> argparse.Namespace:
    """解析命令行参数，要求显式传入 --dev-dir 或环境变量。"""
    parser = argparse.ArgumentParser(
        description="EmberProbe v0.1 T13 原始样本核对无硬件回环与独立对照验证"
    )
    parser.add_argument(
        "--dev-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_DEV_DIR", ""),
        help="隔离上游开发副本目录（或设置 EMBERPROBE_UPSTREAM_DEV_DIR）",
    )
    parser.add_argument(
        "--base-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_BASE_DIR", ""),
        help="可选只读上游 48c61bce 基线目录（或设置 EMBERPROBE_UPSTREAM_BASE_DIR）",
    )
    parser.add_argument(
        "--output",
        default="",
        help="可选：将结构化 JSON 核对证据写入指定路径",
    )
    parser.add_argument(
        "--markdown",
        default="",
        help="可选：将中文 Markdown 差异与质量报告写入指定路径",
    )
    return parser.parse_args()


def main() -> int:
    """执行 T13 无硬件回环验证并可选写出 JSON 与 Markdown 报告。"""
    args = _parse_args()
    dev_dir, base_dir = resolve_upstream_paths(args.dev_dir, args.base_dir or None)
    payload, markdown = run_t13_loopback_verification(dev_dir, base_dir)
    json_text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)

    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json_text + "\n", encoding="utf-8")
    if args.markdown:
        md_path = Path(args.markdown).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(markdown, encoding="utf-8")

    print(json_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
