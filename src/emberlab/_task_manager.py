"""工程后端内部托管的并行后台分析任务调度引擎（独立于持久化 Kernel 前台计算）。"""

from __future__ import annotations

import contextlib
import copy
import inspect
import json
import math
import shutil
import threading
import traceback as tb_module
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from emberlab.background_tasks import (
    BACKGROUND_TASK_SCHEMA_VERSION,
    DEFAULT_TASK_MAX_RESULTS,
    DEFAULT_TASK_POLL_INTERVAL_S,
    DEFAULT_TASK_PULL_TIMEOUT_MS,
    VALID_GAP_POLICIES,
    VALID_TASK_MODES,
    VALID_TASK_SOURCE_KINDS,
    BackgroundTaskDetail,
    BackgroundTaskError,
    BackgroundTaskEvent,
    BackgroundTaskMode,
    BackgroundTaskResult,
    BackgroundTaskSourceKind,
    BackgroundTaskState,
    atomic_write_bytes,
    atomic_write_json,
    ensure_tasks_dir,
    list_tasks_offline,
    load_task_detail_offline,
    load_task_results_offline,
    new_task_id,
    sha256_bytes,
    utc_now_iso,
    validate_task_id,
)
from emberlab.bridge import EmberProbeBridgeProbe
from emberlab.data import RecordingSource, load_recording
from emberlab.experiment import _compute_channel_statistics
from emberlab.live_stream import LiveDataStream, open_live_stream
from emberlab.run_store import validate_input_recording_path, validate_script_path
from emberlab.stream_resilience import (
    GapPolicy,
    LiveStreamTaskCoordinator,
    RecoveryConfirmationRequiredError,
    StreamPolicyConfig,
    TaskResultRecord,
    TaskStatusSnapshot,
)
from emberlab.window import DataStream, Window

MAX_TASK_EVENTS = 256
MAX_ERROR_TRACEBACK_LINES = 40
TERMINAL_STATES = frozenset({"stopped", "completed", "failed"})


class TaskConflictError(RuntimeError):
    """任务当前状态与请求操作冲突时抛出的结构化异常（映射为 HTTP 409）。"""

    def __init__(self, message: str, *, code: str = "TASK_STATE_CONFLICT") -> None:
        super().__init__(message)
        self.code = code


class TaskNotFoundError(KeyError):
    """指定 task_id 在工程内不存在时抛出的异常（映射为 HTTP 404）。"""


def _require_pos_int(value: object, label: str) -> int:
    """校验并返回非布尔正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数。")
    return value


def _require_nonneg_int(value: object, label: str) -> int:
    """校验并返回非布尔非负整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} 必须为非负整数。")
    return value


def _require_pos_float(value: object, label: str) -> float:
    """校验并返回非布尔正有限浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为正有限数值。")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{label} 必须为正有限数值。")
    return numeric


def _format_exception_error(exc: BaseException) -> BackgroundTaskError:
    """将运行期异常格式化为有界结构化异常记录。"""
    lines = tb_module.format_exception(type(exc), exc, exc.__traceback__)
    flattened = [line.rstrip("\n") for chunk in lines for line in chunk.splitlines()]
    bounded = tuple(flattened[-MAX_ERROR_TRACEBACK_LINES:])
    return BackgroundTaskError(
        ename=type(exc).__name__,
        evalue=str(exc),
        traceback=bounded,
        occurred_at=utc_now_iso(),
    )


def _json_safe_mapping(raw: object, label: str) -> dict[str, object]:
    """校验脚本分析返回值为可 JSON 序列化的字典并执行深拷贝隔离。"""
    if not isinstance(raw, Mapping):
        raise TypeError(f"{label} 必须返回字典映射（Mapping），实际收到：{type(raw).__name__}")
    encoded = json.dumps(dict(raw), ensure_ascii=False, allow_nan=False)
    return dict(json.loads(encoded))


def _adapt_analyzer_callable(
    func: Callable[..., Any],
    mode: BackgroundTaskMode,
    state: dict[str, Any],
    config: dict[str, object],
) -> Callable[[Window], dict[str, object]]:
    """按脚本 analyze 函数形参数量适配统一单参调用器并隔离配置与状态。"""
    params = list(inspect.signature(func).parameters.values())
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    arity = 3 if has_varargs else len(positional)

    def _invoke(window: Window) -> dict[str, object]:
        cfg_copy = copy.deepcopy(config)
        run_state = state if mode == "cumulative" else {}
        if arity <= 1:
            output = func(window)
        elif arity == 2:
            output = func(window, cfg_copy)
        else:
            output = func(window, run_state, cfg_copy)
        return _json_safe_mapping(output, "analyze() 返回值")

    return _invoke


def _compile_frozen_script(
    code_text: str,
    snapshot_path: Path,
    task_id: str,
) -> dict[str, Any]:
    """在独立命名空间中编译并加载冻结脚本快照，不触碰原脚本文件或持久 Kernel。"""
    namespace: dict[str, Any] = {
        "__name__": f"emberlab_bg_{task_id.replace('-', '_')}",
        "__file__": str(snapshot_path),
    }
    compiled = compile(code_text, str(snapshot_path), "exec")
    exec(compiled, namespace)  # noqa: S102
    return namespace


def _copy_optional_project_file(src: Path, dst: Path) -> None:
    """将存在的工程普通配置文件复制到任务快照目录。"""
    if src.is_file() and not src.is_symlink():
        shutil.copyfile(src, dst)


def _convert_coord_result(
    rec: TaskResultRecord,
    *,
    task_id: str,
    sequence: int,
) -> BackgroundTaskResult:
    """将 T17 协调器产出的不可变 TaskResultRecord 转为持久化 BackgroundTaskResult。"""
    stats_dict = {cid: stat.to_dict() for cid, stat in rec.statistics.items()}
    custom = None if rec.custom_output is None else dict(rec.custom_output)
    return BackgroundTaskResult(
        result_id=rec.result_id,
        task_id=task_id,
        sequence=sequence,
        segment_id=rec.segment_id,
        session_id=rec.session_id,
        firmware=rec.firmware,
        clock_source=rec.clock_source,
        time_unit=rec.time_unit,
        window_snapshot_id=rec.window_snapshot_id,
        batch_seqs=rec.batch_seqs,
        time_range=rec.time_range,
        sample_count=rec.sample_count,
        valid_count=rec.valid_count,
        missing_count=rec.missing_count,
        coverage=rec.coverage,
        coverage_computable=rec.coverage_computable,
        quality_flags=tuple(str(flag) for flag in rec.quality_flags),
        is_stale=rec.is_stale,
        last_valid_sample_time=rec.last_valid_sample_time,
        last_valid_result_at=rec.last_valid_result_at,
        statistics=stats_dict,
        custom_output=custom,
        diagnostics=rec.diagnostics,
        created_at=rec.created_at or utc_now_iso(),
    )


def _compute_window_result(
    *,
    task_id: str,
    sequence: int,
    window: Window,
    custom_output: Mapping[str, object] | None,
    segment_id: str,
    diagnostics: tuple[str, ...] = (),
) -> BackgroundTaskResult:
    """对离线录制冻结窗口计算通道统计并组装 BackgroundTaskResult。"""
    stats_map: dict[str, object] = {}
    latest_valid: float | None = None
    has_disc = bool(window.boundaries) or ("discontinuous" in window.quality_flags)

    for cid, series in window.series.items():
        stat = _compute_channel_statistics(
            series,
            has_discontinuity=has_disc,
            start_bound=None,
            end_bound=None,
            last_n=None,
        )
        stats_map[cid] = stat.to_dict()
        valid_ts = series.to_numpy(valid_only=True)["timestamps"]
        if valid_ts.size > 0:
            cand = float(valid_ts.max())
            latest_valid = cand if latest_valid is None else max(latest_valid, cand)

    now_iso = utc_now_iso()
    flags = tuple(str(flag) for flag in window.quality_flags)
    return BackgroundTaskResult(
        result_id=f"res-{uuid.uuid4().hex[:12]}",
        task_id=task_id,
        sequence=sequence,
        segment_id=segment_id,
        session_id=window.session.session_id,
        firmware=window.session.firmware,
        clock_source=window.session.clock_source,
        time_unit=window.session.time_unit,
        window_snapshot_id=window.snapshot_id,
        batch_seqs=window.batch_seqs,
        time_range=window.time_range,
        sample_count=window.sample_count,
        valid_count=window.valid_count,
        missing_count=window.missing_count,
        coverage=window.coverage,
        coverage_computable=window.coverage_computable,
        quality_flags=flags,
        is_stale="stale" in flags,
        last_valid_sample_time=latest_valid,
        last_valid_result_at=now_iso if window.valid_count > 0 else None,
        statistics=stats_map,
        custom_output=None if custom_output is None else dict(custom_output),
        diagnostics=diagnostics,
        created_at=now_iso,
    )


def _describe_task_summary(
    *,
    name: str,
    mode: BackgroundTaskMode,
    state: BackgroundTaskState,
    result_count: int,
    is_stale: bool,
    stale_reason: str | None,
    last_error: str | None,
    pending_reconfirm: bool,
) -> str:
    """生成突出错误、待确认与过期提示的中文任务摘要。"""
    parts = [f"任务 {name}（{mode}）当前状态：{state}，已产出 {result_count} 份结果。"]
    if pending_reconfirm:
        parts.append("检测到断连或会话/固件边界变化，等待人工核对后显式确认恢复。")
    if is_stale:
        parts.append(f"【过期数据提示】{stale_reason or '结果已过期，禁止直接当作当前有效结论'}。")
    if last_error:
        parts.append(f"【错误提示】{last_error}")
    return " ".join(parts)


class _ManagedBackgroundTask:
    """工程后端内托管的单个独立后台分析任务运行时实体。"""

    def __init__(
        self,
        *,
        task_id: str,
        name: str,
        mode: BackgroundTaskMode,
        source_kind: BackgroundTaskSourceKind,
        workspace: Path,
        project_name: str,
        task_dir: Path,
        backend_id: str,
        gap_policy: GapPolicy,
        batch_size: int,
        window_size: int | None,
        stale_after_s: float | None,
        poll_interval_s: float,
        pull_timeout_ms: int,
        channels: tuple[str, ...],
        source_script_path: str,
        code_text: str,
        code_sha256: str,
        user_config: dict[str, object],
        input_path: str | None,
        bridge_instance: str | None,
        max_results: int,
    ) -> None:
        self.task_id = task_id
        self.name = name
        self.mode = mode
        self.source_kind = source_kind
        self.workspace = workspace
        self.project_name = project_name
        self.task_dir = task_dir
        self.backend_id = backend_id
        self.gap_policy = gap_policy
        self.batch_size = batch_size
        self.window_size = window_size
        self.stale_after_s = stale_after_s
        self.poll_interval_s = poll_interval_s
        self.pull_timeout_ms = pull_timeout_ms
        self.channels = channels
        self.source_script_path = source_script_path
        self.code_text = code_text
        self.code_sha256 = code_sha256
        self.user_config = user_config
        self.input_path = input_path
        self.bridge_instance = bridge_instance
        self.max_results = max_results

        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown_requested = False
        self._thread: threading.Thread | None = None

        now_iso = utc_now_iso()
        self._created_at = now_iso
        self._updated_at = now_iso
        self._finished_at: str | None = None
        self._state: BackgroundTaskState = "running"
        self._pause_reason: str | None = None
        self._session_id: str | None = None
        self._firmware: str | None = None
        self._segment_id: str | None = None
        self._segment_count = 0
        self._quality_flags: tuple[str, ...] = ()
        self._is_stale = False
        self._stale_reason: str | None = None
        self._coverage: float | None = None
        self._coverage_computable = False
        self._last_valid_sample_time: float | None = None
        self._last_valid_result_at: str | None = None
        self._last_valid_result_id: str | None = None
        self._backlog: dict[str, object] | None = None
        self._skipped_ranges: list[dict[str, object]] = []
        self._backfill_attempts: list[dict[str, object]] = []
        self._gap_events: list[dict[str, object]] = []
        self._segments: list[dict[str, object]] = []
        self._confirmations: list[dict[str, object]] = []
        self._pending_confirmation: dict[str, object] | None = None
        self._error: BackgroundTaskError | None = None
        self._last_error: str | None = None
        self._captured_error: BackgroundTaskError | None = None
        self._events: list[BackgroundTaskEvent] = [
            BackgroundTaskEvent(
                timestamp=now_iso,
                kind="task_submitted",
                message=f"已提交后台任务（mode={mode}，source={source_kind}，sha256={code_sha256[:12]}）。",
            )
        ]
        self._results: list[BackgroundTaskResult] = []
        self._result_seq = 0
        self._seen_coord_results = 0
        self._cum_state: dict[str, Any] = {}
        self._coordinator: LiveStreamTaskCoordinator | None = None
        self._coord_task_id: str | None = None

    def _record_event(self, kind: str, message: str, *, actor: str = "system") -> None:
        """在持锁状态下追加有界任务审计事件。"""
        self._events.append(
            BackgroundTaskEvent(
                timestamp=utc_now_iso(),
                kind=kind,
                message=message,
                actor=actor,
            )
        )
        if len(self._events) > MAX_TASK_EVENTS:
            self._events = self._events[-MAX_TASK_EVENTS:]

    def _append_result(self, result: BackgroundTaskResult) -> None:
        """在持锁状态下追加分析结果并按上限截断历史列表。"""
        self._results.append(result)
        if len(self._results) > self.max_results:
            self._results = self._results[-self.max_results :]
        if result.last_valid_sample_time is not None:
            self._last_valid_sample_time = result.last_valid_sample_time
        if result.last_valid_result_at is not None:
            self._last_valid_result_at = result.last_valid_result_at
            self._last_valid_result_id = result.result_id

    def _build_detail_unlocked(self) -> BackgroundTaskDetail:
        """在持锁状态下构造不可变 BackgroundTaskDetail 快照。"""
        latest = self._results[-1] if self._results else None
        summary = _describe_task_summary(
            name=self.name,
            mode=self.mode,
            state=self._state,
            result_count=self._result_seq,
            is_stale=self._is_stale,
            stale_reason=self._stale_reason,
            last_error=self._last_error,
            pending_reconfirm=self._pending_confirmation is not None,
        )
        return BackgroundTaskDetail(
            schema_version=BACKGROUND_TASK_SCHEMA_VERSION,
            task_id=self.task_id,
            name=self.name,
            mode=self.mode,
            source_kind=self.source_kind,
            state=self._state,
            pause_reason=self._pause_reason,
            workspace=self.workspace,
            project_name=self.project_name,
            task_dir=self.task_dir,
            backend_id=self.backend_id,
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            window_size=self.window_size,
            stale_after_s=self.stale_after_s,
            channels=self.channels,
            source_script_path=self.source_script_path,
            code_snapshot_file="snapshot/code.py",
            code_sha256=self.code_sha256,
            config_snapshot_file="snapshot/config.json",
            user_config=dict(self.user_config),
            input_path=self.input_path,
            created_at=self._created_at,
            updated_at=self._updated_at,
            finished_at=self._finished_at,
            session_id=self._session_id,
            firmware=self._firmware,
            segment_id=self._segment_id,
            segment_count=self._segment_count,
            result_count=self._result_seq,
            quality_flags=self._quality_flags,
            is_stale=self._is_stale,
            stale_reason=self._stale_reason,
            coverage=self._coverage,
            coverage_computable=self._coverage_computable,
            last_valid_sample_time=self._last_valid_sample_time,
            last_valid_result_at=self._last_valid_result_at,
            last_valid_result_id=self._last_valid_result_id,
            backlog=None if self._backlog is None else dict(self._backlog),
            skipped_ranges=tuple(dict(item) for item in self._skipped_ranges),
            backfill_attempts=tuple(dict(item) for item in self._backfill_attempts),
            gap_events=tuple(dict(item) for item in self._gap_events),
            segments=tuple(dict(item) for item in self._segments),
            confirmations=tuple(dict(item) for item in self._confirmations),
            pending_confirmation=(
                None if self._pending_confirmation is None else dict(self._pending_confirmation)
            ),
            error=self._error,
            last_error=self._last_error,
            latest_result=latest,
            events=tuple(self._events),
            summary=summary,
        )

    def _persist_unlocked(self) -> None:
        """将当前任务元数据与结果列表原子落盘到任务目录。"""
        detail = self._build_detail_unlocked()
        atomic_write_json(self.task_dir / "metadata.json", detail.to_dict())
        atomic_write_json(
            self.task_dir / "results.json",
            {
                "schema_version": BACKGROUND_TASK_SCHEMA_VERSION,
                "task_id": self.task_id,
                "result_count": self._result_seq,
                "results": [item.to_dict() for item in self._results],
            },
        )

    def _sync_from_coordinator_unlocked(self) -> bool:
        """从 T17 协调器同步最新状态、过期标记、分段与新产出结果，返回是否有变更。"""
        if self._coordinator is None or self._coord_task_id is None:
            return False
        snap: TaskStatusSnapshot = self._coordinator.task_status(self._coord_task_id)
        all_results = self._coordinator.task_results(self._coord_task_id)
        changed = False

        if len(all_results) > self._seen_coord_results:
            for item in all_results[self._seen_coord_results :]:
                self._result_seq += 1
                self._append_result(
                    _convert_coord_result(item, task_id=self.task_id, sequence=self._result_seq)
                )
            self._seen_coord_results = len(all_results)
            changed = True

        prev_marker = (
            self._state,
            self._pause_reason,
            self._is_stale,
            self._stale_reason,
            self._last_error,
            self._segment_id,
            self._pending_confirmation is not None,
        )
        if self._state not in ("completed", "stopped"):
            self._state = snap.task_state
            self._pause_reason = snap.pause_reason
        self._session_id = snap.session_id
        self._firmware = snap.firmware
        self._segment_id = snap.segment_id
        self._segment_count = snap.segment_count
        self._quality_flags = tuple(str(f) for f in snap.quality_flags)
        self._is_stale = snap.is_stale
        self._stale_reason = snap.stale_reason
        self._coverage = snap.coverage
        self._coverage_computable = snap.coverage_computable
        if snap.last_valid_sample_time is not None:
            self._last_valid_sample_time = snap.last_valid_sample_time
        if snap.last_valid_result_at is not None:
            self._last_valid_result_at = snap.last_valid_result_at
        if snap.last_valid_result_id is not None:
            self._last_valid_result_id = snap.last_valid_result_id
        self._backlog = snap.backlog.to_dict()
        self._skipped_ranges = [item.to_dict() for item in snap.skipped_ranges]
        self._backfill_attempts = [item.to_dict() for item in snap.backfill_attempts]
        self._gap_events = [item.to_dict() for item in snap.gap_events]
        self._segments = [seg.to_dict() for seg in self._coordinator.segments]
        self._confirmations = [rec.to_dict() for rec in self._coordinator.recovery_records]
        self._pending_confirmation = (
            None if snap.pending_confirmation is None else snap.pending_confirmation.to_dict()
        )
        if snap.last_error is not None:
            self._last_error = snap.last_error
        if self._captured_error is not None and self._error is None:
            self._error = self._captured_error
            self._finished_at = self._captured_error.occurred_at
            self._record_event("task_failed", f"任务脚本执行异常：{self._last_error}")

        curr_marker = (
            self._state,
            self._pause_reason,
            self._is_stale,
            self._stale_reason,
            self._last_error,
            self._segment_id,
            self._pending_confirmation is not None,
        )
        if curr_marker != prev_marker:
            changed = True
            self._updated_at = utc_now_iso()
        return changed

    def start_live(
        self,
        *,
        expected_session_id: str | None,
    ) -> BackgroundTaskDetail:
        """同步建立实时订阅、加载固化脚本快照并启动独立后台拉取线程。"""
        snapshot_path = self.task_dir / "snapshot" / "code.py"
        namespace = _compile_frozen_script(self.code_text, snapshot_path, self.task_id)
        analyze_fn = namespace.get("analyze")
        if not callable(analyze_fn):
            raise ValueError(
                "实时后台任务脚本必须定义可调用函数 analyze(window, state, config)"
                "（或 1~2 参数形式）。"
            )
        adapted = _adapt_analyzer_callable(analyze_fn, self.mode, self._cum_state, self.user_config)

        def _guarded_analyzer(window: Window) -> Mapping[str, object]:
            try:
                return adapted(window)
            except Exception as exc:
                self._captured_error = _format_exception_error(exc)
                raise

        policy = StreamPolicyConfig(
            gap_policy=self.gap_policy,
            batch_size=self.batch_size,
            window_size=self.window_size,
            stale_after_s=self.stale_after_s,
        )
        probe = EmberProbeBridgeProbe(instance=self.bridge_instance)
        stream = open_live_stream(
            channels=list(self.channels),
            workspace=self.workspace,
            expected_session_id=expected_session_id,
            consumer_id=f"emberlab-{self.task_id}",
            probe=probe,
        )
        try:
            coord = LiveStreamTaskCoordinator(stream)
            inner_id = coord.register_task(
                self.name,
                policy,
                task_id=self.task_id,
                analyzer=_guarded_analyzer,
            )
            with self._lock:
                self._coordinator = coord
                self._coord_task_id = inner_id
                self._sync_from_coordinator_unlocked()
                self._persist_unlocked()
                detail = self._build_detail_unlocked()
        except Exception:
            with contextlib.suppress(Exception):
                stream.close()
            raise

        worker = threading.Thread(
            target=self._run_live_loop,
            name=f"emberlab-bg-{self.task_id}",
            daemon=True,
        )
        self._thread = worker
        worker.start()
        return detail

    def _close_coordinator_safe(self, coord: LiveStreamTaskCoordinator | None) -> None:
        """在忽略关闭异常的前提下释放协调器独立订阅。"""
        if coord is None:
            return
        with contextlib.suppress(Exception):
            coord.close()

    def _sync_and_persist_if_changed(self) -> None:
        """在持锁状态下同步协调器状态并在变更时落盘。"""
        if self._sync_from_coordinator_unlocked():
            self._persist_unlocked()

    def _execute_step_pull_locked(self) -> bool:
        """在持锁状态下执行单步实时拉取并处理快照完成条件。"""
        if self._coordinator is None or self._state != "running":
            return self._state not in TERMINAL_STATES
        self._coordinator.step_pull(timeout_ms=self.pull_timeout_ms)
        changed = self._sync_from_coordinator_unlocked()
        if self.mode == "snapshot" and self._result_seq >= 1 and self._state == "running":
            self._state = "completed"
            self._finished_at = utc_now_iso()
            self._record_event("task_completed", "快照任务已采集并完成分析。")
            changed = True
        if changed:
            self._persist_unlocked()
        return not self._shutdown_requested and self._state not in TERMINAL_STATES

    def _record_loop_failure(self, exc: Exception) -> None:
        """记录实时拉取循环未预期异常并将任务转入 failed 落盘。"""
        with self._lock:
            self._error = _format_exception_error(exc)
            self._last_error = f"{self._error.ename}: {self._error.evalue}"
            self._state = "failed"
            self._finished_at = utc_now_iso()
            self._record_event("task_failed", f"后台拉取循环异常：{self._last_error}")
            self._persist_unlocked()

    def _check_before_pull(self) -> str:
        """检查当前任务是否应退出、空转刷新或执行单步拉取。"""
        with self._lock:
            if self._shutdown_requested or self._state in TERMINAL_STATES:
                return "stop"
            if self._coordinator is None:
                return "stop"
            if self._state in ("paused", "awaiting_reconfirm"):
                self._sync_and_persist_if_changed()
                return "wait"
            return "pull"

    def _run_live_step_once(self) -> bool:
        """执行单步实时拉取与状态落盘，返回是否继续循环。"""
        decision = self._check_before_pull()
        if decision == "stop":
            return False
        if decision == "wait":
            return True

        try:
            with self._lock:
                return self._execute_step_pull_locked()
        except RecoveryConfirmationRequiredError:
            with self._lock:
                self._sync_and_persist_if_changed()
            return True
        except Exception as exc:
            self._record_loop_failure(exc)
            return False

    def _cleanup_live_loop(self) -> None:
        """工作线程退出前按终态释放订阅并持久化最新元数据。"""
        with self._lock:
            if self._state in TERMINAL_STATES:
                self._close_coordinator_safe(self._coordinator)
            self._persist_unlocked()

    def _run_live_loop(self) -> None:
        """实时任务独立后台拉取循环，退出时释放当前任务的独立订阅。"""
        try:
            while self._run_live_step_once():
                self._wake.wait(timeout=self.poll_interval_s)
                self._wake.clear()
        finally:
            self._cleanup_live_loop()

    def _execute_recording_window(
        self,
        window: Window,
        namespace: dict[str, Any],
        analyzer: Callable[[Window], dict[str, object]] | None,
    ) -> dict[str, object] | None:
        """在独立命名空间中执行录制数据窗口分析。"""
        if analyzer is not None:
            return analyzer(window)
        namespace["window"] = window
        namespace["config"] = copy.deepcopy(self.user_config)
        namespace["state"] = self._cum_state
        raw_res = namespace.get("RESULT")
        if raw_res is None:
            return None
        return _json_safe_mapping(raw_res, "脚本 RESULT")

    def _run_recording_worker(self) -> None:
        """离线录制任务独立后台执行器（支持 snapshot/rolling/cumulative 固化执行）。"""
        snapshot_path = self.task_dir / "snapshot" / "code.py"
        try:
            assert self.input_path is not None
            dataset = load_recording(self.input_path)
            source = RecordingSource(dataset)
            stream = DataStream(source)
            namespace = _compile_frozen_script(self.code_text, snapshot_path, self.task_id)
            analyze_fn = namespace.get("analyze")
            analyzer = (
                _adapt_analyzer_callable(analyze_fn, self.mode, self._cum_state, self.user_config)
                if callable(analyze_fn)
                else None
            )
            if self.mode in ("rolling", "cumulative") and analyzer is None:
                raise ValueError("录制流 rolling/cumulative 任务脚本必须定义可调用函数 analyze。")
            self._process_recording_batches(source, stream, namespace, analyzer)
        except Exception as exc:
            with self._lock:
                self._error = _format_exception_error(exc)
                self._last_error = f"{self._error.ename}: {self._error.evalue}"
                self._state = "failed"
                self._finished_at = utc_now_iso()
                self._updated_at = self._finished_at
                self._record_event("task_failed", f"录制任务执行失败：{self._last_error}")
                self._persist_unlocked()

    def _process_recording_batches(
        self,
        source: RecordingSource,
        stream: DataStream,
        namespace: dict[str, Any],
        analyzer: Callable[[Window], dict[str, object]] | None,
    ) -> None:
        """按模式处理录制数据集批次并落盘结果与终态。"""
        selected = list(self.channels) if self.channels else None
        if self.mode == "snapshot":
            for batch in source.read_batches():
                stream.append_batch(batch)
            window = stream.freeze_window(channels=selected)
            custom = self._execute_recording_window(window, namespace, analyzer)
            self._finalize_recording_result(window, custom, completed=True)
            return

        pending = 0
        for batch in source.read_batches():
            stream.append_batch(batch)
            pending += 1
            if pending < self.batch_size:
                continue
            pending = 0
            window = stream.freeze_window(channels=selected, last_n=self.window_size)
            custom = self._execute_recording_window(window, namespace, analyzer)
            self._finalize_recording_result(window, custom, completed=False)
        with self._lock:
            self._state = "completed"
            self._finished_at = utc_now_iso()
            self._updated_at = self._finished_at
            self._record_event(
                "task_completed",
                f"录制任务已完成，共处理 {self._result_seq} 个窗口。",
            )
            self._persist_unlocked()

    def _finalize_recording_result(
        self,
        window: Window,
        custom: dict[str, object] | None,
        *,
        completed: bool,
    ) -> None:
        """在持锁状态下写入单次录制分析结果并按需置完成态。"""
        with self._lock:
            self._result_seq += 1
            res = _compute_window_result(
                task_id=self.task_id,
                sequence=self._result_seq,
                window=window,
                custom_output=custom,
                segment_id="seg-001",
            )
            self._session_id = window.session.session_id
            self._firmware = window.session.firmware
            self._segment_id = "seg-001"
            self._segment_count = 1
            self._quality_flags = res.quality_flags
            self._is_stale = res.is_stale
            self._coverage = res.coverage
            self._coverage_computable = res.coverage_computable
            self._append_result(res)
            self._updated_at = utc_now_iso()
            if completed:
                self._state = "completed"
                self._finished_at = self._updated_at
                self._record_event("task_completed", "录制快照分析已完成。")
            self._persist_unlocked()

    def start_recording(self) -> BackgroundTaskDetail:
        """落盘初始状态并在独立后台线程执行录制分析任务。"""
        with self._lock:
            self._persist_unlocked()
        worker = threading.Thread(
            target=self._run_recording_worker,
            name=f"emberlab-rec-{self.task_id}",
            daemon=True,
        )
        self._thread = worker
        worker.start()
        worker.join(timeout=5.0)
        return self.detail()

    def detail(self) -> BackgroundTaskDetail:
        """返回最新任务详情（实时任务同步刷新新鲜度与过期状态）。"""
        with self._lock:
            if self._coordinator is not None and self._sync_from_coordinator_unlocked():
                self._persist_unlocked()
            return self._build_detail_unlocked()

    def results(self, *, limit: int | None = None) -> tuple[BackgroundTaskResult, ...]:
        """返回当前任务已产出的结果元组，可选按末尾条数截断。"""
        with self._lock:
            if self._coordinator is not None and self._sync_from_coordinator_unlocked():
                self._persist_unlocked()
            items = list(self._results)
            if limit is not None and limit >= 0:
                items = items[-limit:] if limit > 0 else []
            return tuple(items)

    def pause(self, *, reason: str, actor: str) -> dict[str, object]:
        """单独暂停当前后台任务，不影响工程内其他任务。"""
        with self._lock:
            prev = self._state
            if prev in TERMINAL_STATES:
                raise TaskConflictError(
                    f"任务 {self.task_id} 已处于终态 {prev}，无法暂停。",
                    code="TASK_TERMINAL",
                )
            if prev == "awaiting_reconfirm":
                raise TaskConflictError(
                    f"任务 {self.task_id} 正等待跨会话恢复确认，无需重复暂停。",
                    code="RECOVERY_CONFIRMATION_REQUIRED",
                )
            if self._coordinator is not None and self._coord_task_id is not None:
                self._coordinator.pause_task(self._coord_task_id, reason=reason)
                self._sync_from_coordinator_unlocked()
            else:
                self._state = "paused"
                self._pause_reason = "manual"
            self._updated_at = utc_now_iso()
            self._record_event("task_paused", f"任务已暂停：{reason}", actor=actor)
            self._persist_unlocked()
            detail = self._build_detail_unlocked()
        return {
            "task_id": self.task_id,
            "action": "pause",
            "previous_state": prev,
            "state": detail.state,
            "impact_summary": (
                f"已暂停任务 {self.task_id}，工程内其他并行任务与持久化 Kernel 不受影响。"
            ),
            "task": detail.to_dict(),
        }

    def _resume_coordinator_unlocked(self) -> None:
        """在持锁状态下恢复协调器或录制任务运行态。"""
        if self._coordinator is None or self._coord_task_id is None:
            self._state = "running"
            self._pause_reason = None
            return
        try:
            self._coordinator.resume_task(self._coord_task_id)
        except RecoveryConfirmationRequiredError as exc:
            raise TaskConflictError(str(exc), code="RECOVERY_CONFIRMATION_REQUIRED") from exc
        self._sync_from_coordinator_unlocked()

    def resume(self, *, actor: str) -> dict[str, object]:
        """恢复手动暂停的任务；待确认跨会话恢复或终态任务直接拒绝。"""
        with self._lock:
            prev = self._state
            if prev in TERMINAL_STATES:
                raise TaskConflictError(
                    f"任务 {self.task_id} 已处于终态 {prev}，禁止悄悄重启，请提交新任务。",
                    code="TASK_TERMINAL",
                )
            if prev == "awaiting_reconfirm" or self._pending_confirmation is not None:
                raise TaskConflictError(
                    f"任务 {self.task_id} 因断连、会话或固件边界变化处于 awaiting_reconfirm，"
                    "必须人工核对后执行 confirm-recovery 分段恢复。",
                    code="RECOVERY_CONFIRMATION_REQUIRED",
                )
            self._resume_coordinator_unlocked()
            self._updated_at = utc_now_iso()
            self._record_event("task_resumed", "任务已恢复运行。", actor=actor)
            self._persist_unlocked()
            detail = self._build_detail_unlocked()
        self._wake.set()
        return {
            "task_id": self.task_id,
            "action": "resume",
            "previous_state": prev,
            "state": detail.state,
            "impact_summary": f"已恢复任务 {self.task_id} 继续处理后续窗口，其他任务不受影响。",
            "task": detail.to_dict(),
        }

    def _apply_recovery_locked(
        self,
        coord: LiveStreamTaskCoordinator,
        new_stream: LiveDataStream,
        *,
        confirmed_by: str,
        session_for_confirm: str,
        expected_firmware: str | None,
        note: str,
    ) -> tuple[Any, BackgroundTaskDetail]:
        """在持锁状态下提交跨会话恢复确认并落盘。"""
        kwargs: dict[str, Any] = {
            "confirmed": True,
            "confirmed_by": confirmed_by,
            "expected_session_id": session_for_confirm,
            "note": note,
        }
        if expected_firmware is not None:
            kwargs["expected_firmware"] = expected_firmware
        rec = coord.confirm_recovery(new_stream, **kwargs)
        self._sync_from_coordinator_unlocked()
        self._updated_at = utc_now_iso()
        self._record_event(
            "recovery_confirmed",
            f"人工 {confirmed_by} 已核对确认开启独立分段 {rec.new_segment_id}"
            f"（会话 {rec.previous_session_id} -> {rec.new_session_id}，无静默拼接）。",
            actor=confirmed_by,
        )
        self._persist_unlocked()
        return (rec, self._build_detail_unlocked())

    def _validate_recovery_inputs_locked(
        self,
        *,
        expected_session_id: str,
        expected_firmware: str | None,
    ) -> tuple[BackgroundTaskState, LiveStreamTaskCoordinator, dict[str, object]]:
        """在开新流前校验待确认状态与人工显式提供的会话/固件核对参数。"""
        prev = self._state
        coord = self._coordinator
        pending = self._pending_confirmation
        if prev != "awaiting_reconfirm" or coord is None or pending is None:
            raise TaskConflictError(
                f"任务 {self.task_id} 当前状态为 {prev}，不存在待确认的跨会话恢复请求。",
                code="NO_PENDING_RECOVERY",
            )
        if not expected_session_id.strip():
            raise TaskConflictError(
                "confirm_recovery 必须由人工显式提供 expected_session_id 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        pending_sess = pending.get("expected_new_session_id")
        if (
            isinstance(pending_sess, str)
            and pending_sess.strip()
            and pending_sess.strip() != expected_session_id.strip()
        ):
            raise TaskConflictError(
                f"人工核对的 expected_session_id ({expected_session_id}) 与上游新会话 "
                f"({pending_sess}) 不一致，已拒绝恢复。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        prev_fw = pending.get("previous_firmware")
        new_fw = pending.get("expected_new_firmware")
        fw_changed = pending.get("trigger") == "firmware_changed" or (
            isinstance(new_fw, str) and new_fw != prev_fw
        )
        if fw_changed and expected_firmware is None:
            raise TaskConflictError(
                "检测到固件变更，confirm_recovery 必须由人工显式提供 expected_firmware 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        return (prev, coord, pending)

    def confirm_recovery(
        self,
        *,
        confirmed_by: str,
        note: str,
        expected_session_id: str,
        expected_firmware: str | None,
        bridge_instance: str | None,
    ) -> dict[str, object]:
        """人工明确核对新旧会话/固件后建立新订阅并开启独立分段恢复任务。"""
        clean_session = expected_session_id.strip() if isinstance(expected_session_id, str) else ""
        with self._lock:
            prev, coord, _pending = self._validate_recovery_inputs_locked(
                expected_session_id=clean_session,
                expected_firmware=expected_firmware,
            )
            target_instance = bridge_instance or self.bridge_instance

        probe = EmberProbeBridgeProbe(instance=target_instance)
        new_stream: LiveDataStream = open_live_stream(
            channels=list(self.channels),
            workspace=self.workspace,
            expected_session_id=clean_session,
            consumer_id=f"emberlab-{self.task_id}",
            probe=probe,
        )
        try:
            with self._lock:
                rec, detail = self._apply_recovery_locked(
                    coord,
                    new_stream,
                    confirmed_by=confirmed_by,
                    session_for_confirm=clean_session,
                    expected_firmware=expected_firmware,
                    note=note,
                )
        except Exception:
            with contextlib.suppress(Exception):
                new_stream.close()
            raise

        self._wake.set()
        return {
            "task_id": self.task_id,
            "action": "confirm_recovery",
            "previous_state": prev,
            "state": detail.state,
            "impact_summary": (
                f"已由 {confirmed_by} 确认开启新分段 {rec.new_segment_id} "
                f"并恢复任务 {self.task_id}，旧段与新段完全独立追溯，未发生静默拼接。"
            ),
            "confirmation": rec.to_dict(),
            "task": detail.to_dict(),
        }

    def _stop_active_locked(self, *, reason: str, actor: str) -> BackgroundTaskDetail:
        """在持锁状态下停止活动任务并释放独立订阅。"""
        if self._coordinator is not None and self._coord_task_id is not None:
            self._coordinator.stop_task(self._coord_task_id)
            self._close_coordinator_safe(self._coordinator)
            self._sync_from_coordinator_unlocked()
        self._state = "stopped"
        self._finished_at = utc_now_iso()
        self._updated_at = self._finished_at
        self._record_event("task_stopped", f"任务已停止：{reason}", actor=actor)
        self._persist_unlocked()
        return self._build_detail_unlocked()

    def _handle_shutdown_reconfirm_locked(self, prev: BackgroundTaskState) -> dict[str, object]:
        """后端停机时保留 awaiting_reconfirm 状态与历史证据并释放连接。"""
        self._close_coordinator_safe(self._coordinator)
        self._record_event(
            "backend_stopped",
            "工程后端停机，保留待确认跨会话恢复状态与历史结果供离线查验。",
            actor="system",
        )
        self._persist_unlocked()
        return {"task_id": self.task_id, "previous_state": prev, "state": prev}

    def _handle_terminal_stop_locked(
        self,
        prev: BackgroundTaskState,
        *,
        is_backend_shutdown: bool,
    ) -> dict[str, object]:
        """处理已完成/已失败/已停止任务收到停止请求的分支。"""
        if prev == "stopped":
            detail = self._build_detail_unlocked()
            return {
                "task_id": self.task_id,
                "action": "stop",
                "previous_state": prev,
                "state": prev,
                "impact_summary": f"任务 {self.task_id} 已处于停止状态，无需重复停止。",
                "task": detail.to_dict(),
            }
        if is_backend_shutdown:
            self._persist_unlocked()
            return {"task_id": self.task_id, "previous_state": prev, "state": prev}
        raise TaskConflictError(
            f"任务 {self.task_id} 已处于终态 {prev}，"
            "保留原结果与错误证据而不覆盖为 stopped。",
            code="TASK_TERMINAL",
        )

    def stop(
        self,
        *,
        reason: str,
        actor: str,
        is_backend_shutdown: bool = False,
    ) -> dict[str, object]:
        """停止当前后台任务并释放订阅，不覆盖已完成或已失败任务的终态证据。"""
        with self._lock:
            prev = self._state
            self._shutdown_requested = True
            if prev in TERMINAL_STATES:
                return self._handle_terminal_stop_locked(
                    prev, is_backend_shutdown=is_backend_shutdown
                )
            if is_backend_shutdown and prev == "awaiting_reconfirm":
                return self._handle_shutdown_reconfirm_locked(prev)
            detail = self._stop_active_locked(reason=reason, actor=actor)

        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        return {
            "task_id": self.task_id,
            "action": "stop",
            "previous_state": prev,
            "state": detail.state,
            "impact_summary": (
                f"已停止任务 {self.task_id} 并释放其独立订阅，"
                "工程内其他并行任务与上游原有采样不受影响。"
            ),
            "task": detail.to_dict(),
        }


class ProjectTaskManager:
    """驻留在工程后端内的多任务管理器，负责任务提交、并行托管、查询、控制与停机清理。"""

    def __init__(self, *, workspace: Path, project_name: str, backend_id: str) -> None:
        self._workspace = workspace
        self._project_name = project_name
        self._backend_id = backend_id
        self._lock = threading.Lock()
        self._tasks: dict[str, _ManagedBackgroundTask] = {}

    def _prepare_task_snapshots(
        self,
        *,
        task_id: str,
        abs_script: Path,
        user_config: dict[str, object],
    ) -> tuple[Path, str, str]:
        """创建任务目录并固化代码、配置与工程 TOML 快照，返回目录、源码与 SHA-256。"""
        tasks_root = ensure_tasks_dir(self._workspace)
        task_dir = tasks_root / task_id
        snap_dir = task_dir / "snapshot"
        snap_dir.mkdir(parents=True, exist_ok=False)

        raw_bytes = abs_script.read_bytes()
        code_text = raw_bytes.decode("utf-8")
        code_sha = sha256_bytes(raw_bytes)
        atomic_write_bytes(snap_dir / "code.py", raw_bytes)
        atomic_write_json(snap_dir / "config.json", user_config)

        project_dir = self._workspace / "emberlab"
        _copy_optional_project_file(project_dir / "lab.toml", snap_dir / "lab.toml")
        _copy_optional_project_file(project_dir / "channels.toml", snap_dir / "channels.toml")
        return (task_dir, code_text, code_sha)

    def _parse_submit_params(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """校验并规范化 POST /v1/tasks/submit 请求体。"""
        mode = body.get("mode", "rolling")
        source_kind = body.get("source_kind", "bridge_live")
        gap_policy = body.get("gap_policy", "latest")
        if mode not in VALID_TASK_MODES:
            raise ValueError(f"非法的任务模式：{mode!r}")
        if source_kind not in VALID_TASK_SOURCE_KINDS:
            raise ValueError(f"非法的数据源类型：{source_kind!r}")
        if gap_policy not in VALID_GAP_POLICIES:
            raise ValueError(f"非法的缺失策略：{gap_policy!r}")

        raw_script = body.get("script_path")
        if not isinstance(raw_script, str) or not raw_script.strip():
            raise ValueError("必须提供工程内 script_path。")
        abs_script, rel_script = validate_script_path(self._workspace, raw_script)

        raw_input = body.get("input_path")
        resolved_input: str | None = None
        if raw_input is not None:
            abs_input, _raw_bytes, _dataset = validate_input_recording_path(
                self._workspace, str(raw_input)
            )
            resolved_input = str(abs_input)
        if source_kind == "recording" and resolved_input is None:
            raise ValueError("recording 模式后台任务必须提供工程内 input_path。")

        raw_channels = body.get("channels") or []
        if not isinstance(raw_channels, list):
            raise ValueError("channels 必须为字符串列表。")
        channels = tuple(str(c).strip() for c in raw_channels if isinstance(c, str) and c.strip())
        if source_kind == "bridge_live" and not channels:
            raise ValueError("bridge_live 后台任务必须提供至少一个通道标识。")

        raw_cfg = body.get("config") or {}
        if not isinstance(raw_cfg, Mapping):
            raise ValueError("config 必须为对象。")
        user_config = _json_safe_mapping(raw_cfg, "config")

        batch_raw = 1 if body.get("batch_size") is None else body["batch_size"]
        batch_size = _require_pos_int(batch_raw, "batch_size")
        raw_win = body.get("window_size")
        window_size = None if raw_win is None else _require_pos_int(raw_win, "window_size")
        raw_stale = body.get("stale_after_s")
        stale_after_s = (
            None if raw_stale is None else _require_pos_float(raw_stale, "stale_after_s")
        )
        raw_poll = (
            DEFAULT_TASK_POLL_INTERVAL_S
            if body.get("poll_interval_s") is None
            else body["poll_interval_s"]
        )
        poll_interval_s = _require_pos_float(raw_poll, "poll_interval_s")
        raw_pull_ms = (
            DEFAULT_TASK_PULL_TIMEOUT_MS
            if body.get("pull_timeout_ms") is None
            else body["pull_timeout_ms"]
        )
        pull_timeout_ms = _require_nonneg_int(raw_pull_ms, "pull_timeout_ms")
        raw_max_res = (
            DEFAULT_TASK_MAX_RESULTS if body.get("max_results") is None else body["max_results"]
        )
        max_results = _require_pos_int(raw_max_res, "max_results")

        return {
            "name": str(body.get("name") or "").strip() or Path(rel_script).stem,
            "mode": mode,
            "source_kind": source_kind,
            "gap_policy": gap_policy,
            "abs_script": abs_script,
            "rel_script": rel_script,
            "input_path": resolved_input,
            "channels": channels,
            "user_config": user_config,
            "batch_size": batch_size,
            "window_size": window_size,
            "stale_after_s": stale_after_s,
            "poll_interval_s": poll_interval_s,
            "pull_timeout_ms": pull_timeout_ms,
            "bridge_instance": body.get("bridge_instance"),
            "expected_session_id": body.get("expected_session_id"),
            "max_results": max_results,
        }

    def submit_task(self, body: Mapping[str, Any]) -> dict[str, object]:
        """校验边界、固化代码快照并启动独立后台任务。"""
        params = self._parse_submit_params(body)
        task_id = new_task_id()
        task_dir, code_text, code_sha = self._prepare_task_snapshots(
            task_id=task_id,
            abs_script=params["abs_script"],
            user_config=params["user_config"],
        )
        managed = _ManagedBackgroundTask(
            task_id=task_id,
            name=params["name"],
            mode=params["mode"],
            source_kind=params["source_kind"],
            workspace=self._workspace,
            project_name=self._project_name,
            task_dir=task_dir,
            backend_id=self._backend_id,
            gap_policy=params["gap_policy"],
            batch_size=params["batch_size"],
            window_size=params["window_size"],
            stale_after_s=params["stale_after_s"],
            poll_interval_s=params["poll_interval_s"],
            pull_timeout_ms=params["pull_timeout_ms"],
            channels=params["channels"],
            source_script_path=params["rel_script"],
            code_text=code_text,
            code_sha256=code_sha,
            user_config=params["user_config"],
            input_path=params["input_path"],
            bridge_instance=params["bridge_instance"],
            max_results=params["max_results"],
        )

        try:
            if params["source_kind"] == "bridge_live":
                detail = managed.start_live(expected_session_id=params["expected_session_id"])
            else:
                detail = managed.start_recording()
        except Exception:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise

        with self._lock:
            self._tasks[task_id] = managed
        return detail.to_dict()

    def list_tasks_payload(self) -> dict[str, object]:
        """合并活跃任务实时状态与历史落盘任务并按创建时间倒序返回。"""
        by_id: dict[str, dict[str, object]] = {
            item.task_id: item.to_dict() for item in list_tasks_offline(self._workspace)
        }
        with self._lock:
            active_list = list(self._tasks.values())
        for task in active_list:
            summary = task.detail().to_summary()
            by_id[summary.task_id] = summary.to_dict()
        ordered = sorted(
            by_id.values(),
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("task_id") or "")),
            reverse=True,
        )
        return {"tasks": ordered}

    def get_task_payload(self, task_id: str) -> dict[str, object]:
        """查询单个后台任务详情（优先内存实时状态，回退只读历史目录）。"""
        safe_id = validate_task_id(task_id)
        with self._lock:
            managed = self._tasks.get(safe_id)
        if managed is not None:
            return managed.detail().to_dict()
        try:
            return load_task_detail_offline(self._workspace, safe_id).to_dict()
        except ValueError as exc:
            raise TaskNotFoundError(str(exc)) from exc

    def get_task_results_payload(
        self,
        task_id: str,
        *,
        limit: int | None = None,
    ) -> dict[str, object]:
        """查询指定后台任务的窗口结果列表。"""
        safe_id = validate_task_id(task_id)
        with self._lock:
            managed = self._tasks.get(safe_id)
        if managed is not None:
            results = managed.results(limit=limit)
            return {"task_id": safe_id, "results": [item.to_dict() for item in results]}
        try:
            results = load_task_results_offline(self._workspace, safe_id, limit=limit)
        except ValueError as exc:
            raise TaskNotFoundError(str(exc)) from exc
        return {"task_id": safe_id, "results": [item.to_dict() for item in results]}

    def _require_managed(self, task_id: str) -> _ManagedBackgroundTask:
        """定位受当前后端实例托管的活动任务，离线历史任务不可直接控制。"""
        safe_id = validate_task_id(task_id)
        with self._lock:
            managed = self._tasks.get(safe_id)
        if managed is not None:
            return managed
        try:
            offline = load_task_detail_offline(self._workspace, safe_id)
        except ValueError as exc:
            raise TaskNotFoundError(str(exc)) from exc
        raise TaskConflictError(
            f"历史任务 {safe_id}（当前状态 {offline.state}）不在当前后端运行上下文中，"
            "仅支持只读查验与导出。",
            code="TASK_NOT_ACTIVE",
        )

    def pause_task(self, task_id: str, body: Mapping[str, Any]) -> dict[str, object]:
        """暂停指定后台任务。"""
        managed = self._require_managed(task_id)
        reason = str(body.get("reason") or "人工请求暂停任务")
        actor = str(body.get("actor") or "human")
        return managed.pause(reason=reason, actor=actor)

    def resume_task(self, task_id: str, body: Mapping[str, Any]) -> dict[str, object]:
        """恢复指定后台任务。"""
        managed = self._require_managed(task_id)
        actor = str(body.get("actor") or "human")
        return managed.resume(actor=actor)

    def confirm_recovery(self, task_id: str, body: Mapping[str, Any]) -> dict[str, object]:
        """人工确认开启新分段恢复处于 awaiting_reconfirm 的任务。"""
        managed = self._require_managed(task_id)
        confirmed_by = str(body.get("confirmed_by") or "").strip()
        if not confirmed_by:
            raise ValueError("confirm_recovery 必须提供非空 confirmed_by 确认人标识。")
        raw_sess = body.get("expected_session_id")
        if not isinstance(raw_sess, str) or not raw_sess.strip():
            raise TaskConflictError(
                "confirm_recovery 必须由人工显式提供非空 expected_session_id 进行核对。",
                code="RECOVERY_CONFIRMATION_REQUIRED",
            )
        note = str(body.get("note") or "")
        expected_firmware = body.get("expected_firmware")
        bridge_instance = body.get("bridge_instance")
        exp_fw = str(expected_firmware) if expected_firmware is not None else None
        b_inst = str(bridge_instance) if bridge_instance is not None else None
        return managed.confirm_recovery(
            confirmed_by=confirmed_by,
            note=note,
            expected_session_id=raw_sess.strip(),
            expected_firmware=exp_fw,
            bridge_instance=b_inst,
        )

    def stop_task(self, task_id: str, body: Mapping[str, Any]) -> dict[str, object]:
        """停止指定后台任务。"""
        managed = self._require_managed(task_id)
        reason = str(body.get("reason") or "人工请求停止任务")
        actor = str(body.get("actor") or "human")
        return managed.stop(reason=reason, actor=actor)

    def summary_counts(self) -> dict[str, int]:
        """汇总工程后台任务计数（供 BackendStatus 实时呈现错误与过期概况）。"""
        tasks = self.list_tasks_payload()["tasks"]
        counts = {
            "total": len(tasks),
            "running": 0,
            "paused": 0,
            "awaiting_reconfirm": 0,
            "failed": 0,
            "stale": 0,
        }
        for item in tasks:
            state = str(item.get("state") or "")
            if state in counts:
                counts[state] += 1
            if item.get("is_stale") is True:
                counts["stale"] += 1
        return counts

    def shutdown_all(self) -> None:
        """工程后端停机时优雅停止全部活动后台任务并释放订阅，不覆盖终态证据。"""
        with self._lock:
            active_list = list(self._tasks.values())
        for task in active_list:
            with contextlib.suppress(Exception):
                task.stop(
                    reason="工程后端停机自动停止活动任务",
                    actor="system",
                    is_backend_shutdown=True,
                )
