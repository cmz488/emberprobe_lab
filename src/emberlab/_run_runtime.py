"""持久化 Kernel 内执行的运行上下文注入与产物回写助手。"""

from __future__ import annotations

import ast
import contextlib
import copy
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from emberlab._offline_guard import (
    activate_offline_replay_guard,
    deactivate_offline_replay_guard,
)
from emberlab.data import RecordedDataset, RecordingSource, load_recording
from emberlab.experiment import Run, create_run

CUSTOM_RESULT_FILENAME = ".custom_result.json"
FIGURE_META_FILENAME = ".figures_meta.json"
BLOCKED_ATTEMPTS_FILENAME = ".offline_guard_attempts.json"
_PREV_FILE_STATE_KEY = "_emberlab_prev_file_state"
_SAFE_FIG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _atomic_write_json(path: Path, payload: object) -> None:
    """将严格 JSON 数据通过同目录临时文件原子写入目标路径。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    encoded = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _load_figure_meta(meta_path: Path) -> dict[str, dict[str, object]]:
    """安全读取已有图表元信息映射，不存在或损坏时返回空字典。"""
    if not meta_path.is_file():
        return {}
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


class RunExecutionContext:
    """在持久化 Kernel 中向脚本与片段暴露的只读固化输入及结果落盘上下文。"""

    def __init__(
        self,
        *,
        run_id: str,
        workspace: str,
        run_dir: str,
        figures_dir: str,
        config: Mapping[str, object],
        selection: Mapping[str, object],
        input_path: str | None = None,
        parquet_path: str | None = None,
        script_path: str | None = None,
        parent_run_id: str | None = None,
        offline_replay: bool = False,
        snapshot_dir: str | None = None,
    ) -> None:
        self._run_id = run_id
        self._workspace = Path(workspace)
        self._run_dir = Path(run_dir)
        self._figures_dir = Path(figures_dir)
        self._config: dict[str, object] = dict(config)
        self._selection: dict[str, object] = dict(selection)
        self._input_path = Path(input_path) if input_path else None
        self._parquet_path = Path(parquet_path) if parquet_path else None
        self._script_path = Path(script_path) if script_path else None
        self._parent_run_id = parent_run_id
        self._offline_replay = bool(offline_replay)
        self._snapshot_dir = (
            Path(snapshot_dir) if snapshot_dir else (self._run_dir / "snapshot")
        )

    @property
    def run_id(self) -> str:
        """返回本次固化运行的唯一标识。"""
        return self._run_id

    @property
    def workspace(self) -> Path:
        """返回授权工程规范工作区目录。"""
        return self._workspace

    @property
    def run_dir(self) -> Path:
        """返回本次运行在工程内的固化目录路径。"""
        return self._run_dir

    @property
    def figures_dir(self) -> Path:
        """返回本次运行的静态图表保存目录。"""
        return self._figures_dir

    @property
    def config(self) -> dict[str, object]:
        """返回提交配置字典的深拷贝，确保运行期间快照不可被原地修改。"""
        return copy.deepcopy(self._config)

    @property
    def selection(self) -> dict[str, object]:
        """返回输入选取参数字典的深拷贝。"""
        return copy.deepcopy(self._selection)

    @property
    def input_path(self) -> Path | None:
        """返回本次运行固化的录制输入 JSON 副本路径。"""
        return self._input_path

    @property
    def parquet_path(self) -> Path | None:
        """返回本次运行固化的 Parquet 数值数据路径。"""
        return self._parquet_path

    @property
    def script_path(self) -> Path | None:
        """返回提交的原始脚本路径（临时片段模式为 None）。"""
        return self._script_path

    @property
    def parent_run_id(self) -> str | None:
        """返回离线重放关联的父运行标识，非重放运行为 None。"""
        return self._parent_run_id

    @property
    def is_replay(self) -> bool:
        """返回当前执行是否处于离线重放模式。"""
        return self._offline_replay

    @property
    def snapshot_dir(self) -> Path:
        """返回本次运行的不可变快照目录路径。"""
        return self._snapshot_dir

    def load_recording(self) -> RecordedDataset:
        """读取本次运行固化的不可变录制输入副本。"""
        if self._input_path is None:
            raise RuntimeError("当前运行未绑定录制输入数据，请通过 --input 或 input_path 传入。")
        return load_recording(self._input_path)

    def load_source(self) -> RecordingSource:
        """基于固化录制输入副本构造 RecordingSource。"""
        return RecordingSource(self.load_recording())

    def create_run(
        self,
        *,
        name: str = "script-run",
        channels: Sequence[str] | None = None,
    ) -> Run:
        """基于固化录制输入创建与当前运行关联的 emberlab.Run 实例。"""
        return create_run(
            self.load_source(),
            name=name,
            channels=channels,
            run_id=self._run_id,
        )

    def record_result(self, payload: Mapping[str, object]) -> Path:
        """将结构化自定义分析结果原子写入本次运行记录。"""
        if not isinstance(payload, Mapping):
            raise ValueError("record_result 参数必须为可 JSON 序列化的 Mapping")
        target = self._run_dir / CUSTOM_RESULT_FILENAME
        _atomic_write_json(target, dict(payload))
        return target

    def save_figure(
        self,
        fig: Any,
        filename: str,
        *,
        title: str | None = None,
        dpi: int = 120,
    ) -> Path:
        """将 Matplotlib 图表安全保存到本次运行的 figures 目录并登记元信息。"""
        if not isinstance(filename, str) or not _SAFE_FIG_NAME_RE.fullmatch(filename):
            raise ValueError(f"非法的图表文件名（禁止路径穿越与特殊字符）：{filename!r}")
        if ".." in filename:
            raise ValueError(f"非法的图表文件名：{filename!r}")

        self._figures_dir.mkdir(parents=True, exist_ok=True)
        target = self._figures_dir / filename
        fig.savefig(target, dpi=dpi, bbox_inches="tight")

        meta_path = self._run_dir / FIGURE_META_FILENAME
        meta = _load_figure_meta(meta_path)
        meta[filename] = {"title": title}
        _atomic_write_json(meta_path, meta)
        return target


def prepare_run_context(
    namespace: dict[str, Any],
    *,
    run_id: str,
    workspace: str,
    run_dir: str,
    figures_dir: str,
    config: Mapping[str, object],
    selection: Mapping[str, object],
    input_path: str | None = None,
    parquet_path: str | None = None,
    script_path: str | None = None,
    parent_run_id: str | None = None,
    offline_replay: bool = False,
    snapshot_dir: str | None = None,
) -> None:
    """在持久化 Kernel 命名空间中注入当前运行上下文，并为正式脚本设置 __file__。"""
    ctx = RunExecutionContext(
        run_id=run_id,
        workspace=workspace,
        run_dir=run_dir,
        figures_dir=figures_dir,
        config=config,
        selection=selection,
        input_path=input_path,
        parquet_path=parquet_path,
        script_path=script_path,
        parent_run_id=parent_run_id,
        offline_replay=offline_replay,
        snapshot_dir=snapshot_dir,
    )
    namespace["emberlab_ctx"] = ctx
    namespace["EMBERLAB_RUN_ID"] = run_id
    namespace["EMBERLAB_RUN_DIR"] = run_dir
    namespace["EMBERLAB_FIGURES_DIR"] = figures_dir
    namespace["EMBERLAB_CONFIG"] = dict(config)
    namespace["EMBERLAB_INPUT_PATH"] = input_path
    namespace["EMBERLAB_PARENT_RUN_ID"] = parent_run_id
    namespace["EMBERLAB_IS_REPLAY"] = bool(offline_replay)

    had_file = "__file__" in namespace
    prev_file = namespace.get("__file__")
    namespace[_PREV_FILE_STATE_KEY] = (had_file, prev_file)
    if script_path:
        namespace["__file__"] = script_path


def restore_run_context(namespace: dict[str, Any]) -> None:
    """恢复正式脚本执行前的 __file__ 状态，同时保留用户定义的交互变量。"""
    state = namespace.pop(_PREV_FILE_STATE_KEY, None)
    if not isinstance(state, tuple) or len(state) != 2:
        return
    had_file, prev_file = state
    if had_file:
        namespace["__file__"] = prev_file
    else:
        namespace.pop("__file__", None)


def _persist_blocked_attempts(run_dir: Path, attempts: Sequence[Mapping[str, str]]) -> None:
    """在离线重放结束时原子写出拦截到的硬件/网络尝试记录供后端汇总。"""
    if not attempts:
        return
    target = run_dir / BLOCKED_ATTEMPTS_FILENAME
    _atomic_write_json(target, [dict(item) for item in attempts])


def run_replay_code(
    code_text: str,
    filename: str,
    ctx_payload: Mapping[str, object],
) -> Any:
    """在全新隔离命名空间与离线硬件阻断守卫下执行固化快照代码，不依赖交互内存对象。"""
    replay_ns: dict[str, Any] = {
        "__name__": "__main__",
        "__builtins__": __builtins__,
    }
    ctx_kwargs = dict(ctx_payload)
    ctx_kwargs["offline_replay"] = True
    prepare_run_context(replay_ns, **ctx_kwargs)
    run_dir = Path(str(ctx_payload["run_dir"]))
    activate_offline_replay_guard()
    try:
        tree = ast.parse(code_text, filename=filename, mode="exec")
        last_expr = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        if tree.body:
            exec(compile(tree, filename, "exec"), replay_ns)
        if last_expr is not None:
            expr_node = ast.Expression(body=last_expr.value)
            ast.fix_missing_locations(expr_node)
            return eval(compile(expr_node, filename, "eval"), replay_ns)
        return None
    finally:
        attempts = deactivate_offline_replay_guard()
        _persist_blocked_attempts(run_dir, attempts)
