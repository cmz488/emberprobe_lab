"""上游公开原始归档解析器（不依赖上游私有二进制归档布局）。

支持三种公开归档入口：
1. EmberProbe 公开导出的 CSV（variables.exportCsv / Live Watch 导出 CSV），属于独立上游归档；
2. Bridge 契约公开接口 lab.history.query 返回的 JSON 历史批次，与 lab.pull 同源，仅作辅助对照；
3. EmberProbe Lab 标准 RecordedDataset JSON 录制文件（默认辅助对照，
   须独立来源证明且非自比方可独立核验）。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from emberlab.bridge_contract import CLOCK_SOURCE_ALLOWED_UNITS, CLOCK_SOURCE_ROLES
from emberlab.data import (
    Batch,
    RecordedDataset,
    SampleValue,
    SessionBoundary,
    load_recording,
)

ArchiveSourceKind = Literal[
    "upstream_export_csv",
    "upstream_lab_history_query",
    "recorded_json",
]
ArchiveIndependence = Literal[
    "independent_upstream_export",
    "same_source_auxiliary",
    "self_comparison_rejected",
]

_ALLOWED_SOURCE_KINDS = frozenset(
    {"upstream_export_csv", "upstream_lab_history_query", "recorded_json"}
)
_ALLOWED_INDEPENDENCE_KINDS = frozenset(
    {"independent_upstream_export", "same_source_auxiliary", "self_comparison_rejected"}
)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_HEADER_TYPED_RE = re.compile(r"^(?P<var>.+?)\s+\[(?P<vtype>[A-Za-z0-9_]+)\]$")
_INT_LITERAL_RE = re.compile(r"^[+-]?\d+$")
_ISO_FRACTION_RE = re.compile(r"\.(?P<frac>\d+)(?:Z|[+-]\d{2}:\d{2})$")
_MAX_ISO_FRAC_DIGITS = 6


def _validate_non_empty_str(value: object, label: str) -> str:
    """校验非空字符串并返回去首尾空白后的文本。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须为非空字符串")
    return value.strip()


def _validate_finite_float(value: object, label: str) -> float:
    """校验非布尔有限数值并返回浮点数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为有限数值：{value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} 必须为有限数值：{value!r}")
    return numeric


def _validate_archive_sample_value(value: object) -> SampleValue | None:
    """校验归档样本原始值必须为 None、bool、int 或有限 float，拒绝字符串或非法对象。"""
    if value is None:
        return None
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"归档样本浮点值必须有限：{value!r}")
        return value
    raise ValueError(f"归档样本值必须为 bool、int、有限 float 或 None，实际为：{value!r}")


def _validate_clock_contract(
    clock_source: str,
    time_source_role: str,
    time_unit: str,
) -> tuple[str, str, str]:
    """校验时钟来源、时间角色与时间单位的组合满足跨语言契约。"""
    cs = _validate_non_empty_str(clock_source, "clock_source")
    role = _validate_non_empty_str(time_source_role, "time_source_role")
    unit = _validate_non_empty_str(time_unit, "time_unit")

    expected_role = CLOCK_SOURCE_ROLES.get(cs)
    if expected_role is not None and role != expected_role:
        raise ValueError(
            f"时钟来源 {cs} 与时间角色 {role} 不匹配（期望 {expected_role}）"
        )
    allowed_units = CLOCK_SOURCE_ALLOWED_UNITS.get(cs)
    if allowed_units is not None and unit not in allowed_units:
        raise ValueError(
            f"时钟来源 {cs} 不支持时间单位 {unit}（允许：{', '.join(sorted(allowed_units))}）"
        )
    return cs, role, unit


def _sha256_bytes(data: bytes) -> str:
    """计算字节序列的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def _defensible_float_precision(timestamps: Sequence[float], time_unit: str) -> float:
    """基于样本时间戳量级推导可辩护的 IEEE-754 float64 时间精度下限，避免过度乐观声明。"""
    max_abs = max((abs(ts) for ts in timestamps), default=0.0)
    ulp_bound = math.ulp(max_abs) * 2.0 if max_abs > 0.0 else 0.0
    if time_unit == "ms":
        return max(0.001, ulp_bound) if max_abs >= 1e9 else max(1e-6, ulp_bound)
    if time_unit == "s":
        return max(1e-6, ulp_bound)
    if time_unit == "us":
        return max(1.0, ulp_bound) if max_abs >= 1e12 else max(1e-3, ulp_bound)
    return max(1e-6, ulp_bound)


@dataclass(frozen=True)
class ArchiveSample:
    """独立原始归档中的单条通道样本记录，保留原始顺序与可追溯行号。"""

    timestamp: float
    value: SampleValue | None
    valid: bool = True
    missing: bool = False
    raw_text: str | None = None
    row_index: int | None = None

    def __post_init__(self) -> None:
        """校验时间戳、原始值类型与有效性组合。"""
        ts = _validate_finite_float(self.timestamp, "归档样本时间戳")
        checked_val = _validate_archive_sample_value(self.value)
        if not isinstance(self.valid, bool) or not isinstance(self.missing, bool):
            raise ValueError("归档样本 valid 与 missing 必须为布尔值")
        if self.missing and self.valid:
            raise ValueError("归档缺失样本不能同时标记为 valid=True")
        if self.valid and checked_val is None:
            raise ValueError("归档有效样本必须携带非空值")
        object.__setattr__(self, "timestamp", ts)
        object.__setattr__(self, "value", checked_val)


@dataclass(frozen=True)
class ArchiveChannelSeries:
    """单个归档通道的原始样本序列与空单元格时间戳记录。"""

    archive_column: str
    variable: str
    value_type: str | None
    samples: tuple[ArchiveSample, ...]
    empty_cell_timestamps: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        """冻结样本与空单元格时间戳序列。"""
        object.__setattr__(self, "samples", tuple(self.samples))
        object.__setattr__(
            self,
            "empty_cell_timestamps",
            tuple(float(ts) for ts in self.empty_cell_timestamps),
        )

    @property
    def sample_count(self) -> int:
        """返回该通道在归档中的记录条数（不含未采样的空单元格）。"""
        return len(self.samples)

    @property
    def time_range(self) -> tuple[float, float] | None:
        """返回该通道样本的最小与最大时间戳，空序列返回 None。"""
        if not self.samples:
            return None
        timestamps = [item.timestamp for item in self.samples]
        return (min(timestamps), max(timestamps))


@dataclass(frozen=True)
class UpstreamRawArchive:
    """与上游私有归档布局解耦的公开原始归档表示。"""

    source_kind: ArchiveSourceKind
    source_ref: str
    clock_source: str
    time_source_role: str
    time_unit: str
    timestamp_precision: float | None
    observed_timestamp_precision: float | None
    channels: Mapping[str, ArchiveChannelSeries]
    history_truncated: bool = False
    session_id: str | None = None
    history_revision: int | None = None
    boundaries: tuple[SessionBoundary, ...] = ()
    total_rows: int = 0
    independence_kind: ArchiveIndependence = "same_source_auxiliary"
    supports_boundaries: bool = False
    content_sha256: str | None = None
    independent_source_proof: str | None = None

    def __post_init__(self) -> None:
        """校验时钟契约、独立性约束并冻结通道映射与边界元组。"""
        cs, role, unit = _validate_clock_contract(
            self.clock_source,
            self.time_source_role,
            self.time_unit,
        )
        object.__setattr__(self, "clock_source", cs)
        object.__setattr__(self, "time_source_role", role)
        object.__setattr__(self, "time_unit", unit)
        if self.source_kind not in _ALLOWED_SOURCE_KINDS:
            raise ValueError(f"不支持的归档来源类型：{self.source_kind!r}")
        if self.independence_kind not in _ALLOWED_INDEPENDENCE_KINDS:
            raise ValueError(f"不支持的归档独立性标记：{self.independence_kind!r}")
        if not isinstance(self.history_truncated, bool):
            raise ValueError("history_truncated 必须为布尔值")
        if not isinstance(self.supports_boundaries, bool):
            raise ValueError("supports_boundaries 必须为布尔值")
        if self.source_kind == "upstream_lab_history_query":
            if self.independence_kind == "independent_upstream_export":
                raise ValueError(
                    "lab.history.query 与 lab.pull 同源（共享订阅缓冲），"
                    "禁止标记为 independent_upstream_export"
                )
        if self.timestamp_precision is not None:
            prec = _validate_finite_float(self.timestamp_precision, "timestamp_precision")
            if prec < 0.0:
                raise ValueError(f"timestamp_precision 不能为负数：{prec}")
            object.__setattr__(self, "timestamp_precision", prec)
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))
        object.__setattr__(self, "boundaries", tuple(self.boundaries))

    def resolve_channel(
        self,
        *,
        channel_id: str,
        variable: str,
        explicit_column: str | None = None,
    ) -> ArchiveChannelSeries | None:
        """按显式映射或稳定变量名解析唯一归档列，任何别名/类型冲突均 fail-closed 报错。"""
        if explicit_column is not None:
            return self.channels.get(explicit_column)

        candidates = [
            series
            for series in self.channels.values()
            if series.archive_column in (variable, channel_id)
            or series.variable in (variable, channel_id)
        ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            cols = ", ".join(item.archive_column for item in candidates)
            raise ValueError(
                f"通道 {channel_id}（variable={variable}）匹配到多个归档列（{cols}），"
                "请在 channel_map 中显式指定对应列名"
            )
        return None


def _parse_header_column(raw_header: str) -> tuple[str, str, str | None]:
    """解析公开 CSV 列头，剥离可选公式保护前缀并提取 variable [type]。"""
    cleaned = raw_header.strip()
    if cleaned.startswith("'") and len(cleaned) > 1:
        cleaned = cleaned[1:]
    if not cleaned:
        raise ValueError("CSV 存在空列名")
    match = _HEADER_TYPED_RE.match(cleaned)
    if match:
        return cleaned, match.group("var").strip(), match.group("vtype").strip()
    return cleaned, cleaned, None


def _parse_iso_timestamp_to_unit(
    text: str,
    time_unit: str,
) -> tuple[float, float]:
    """按精确小数位解析 ISO-8601 UTC 时间戳并计算对应时间单位与观测分辨率，拒绝 >6 位小数。"""
    frac_match = _ISO_FRACTION_RE.search(text)
    frac_len = len(frac_match.group("frac")) if frac_match else 0
    if frac_len > _MAX_ISO_FRAC_DIGITS:
        raise ValueError(
            f"ISO 时间戳小数位为 {frac_len} 位（超过微秒 6 位上限），"
            f"禁止静默截断亚微秒精度：{text!r}"
        )

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"ISO 时间戳缺少时区信息（要求带 Z 或显式偏移）：{text!r}")
    dt_utc = dt.astimezone(UTC)
    delta = dt_utc - _EPOCH_UTC
    total_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

    observed_res_ms = float(10.0 ** (3 - frac_len))
    if time_unit == "ms":
        return total_us / 1000.0, observed_res_ms
    if time_unit == "s":
        return total_us / 1_000_000.0, observed_res_ms * 1e-3
    if time_unit == "us":
        return float(total_us), observed_res_ms * 1e3
    raise ValueError(f"ISO 时间戳不支持换算到未知时间单位：{time_unit}")


def _parse_csv_timestamp(
    raw_cell: str,
    time_unit: str,
    row_num: int,
) -> tuple[float, float | None]:
    """解析 CSV 首列时间（支持 ISO-8601 UTC 或有限数值）。"""
    text = raw_cell.strip()
    if not text:
        raise ValueError(f"CSV 第 {row_num} 行缺少 time 时间戳")
    if "T" in text or "t" in text:
        try:
            return _parse_iso_timestamp_to_unit(text, time_unit)
        except ValueError as exc:
            raise ValueError(f"CSV 第 {row_num} 行 ISO 时间戳非法：{exc}") from exc
    try:
        numeric = float(text)
    except ValueError as exc:
        raise ValueError(f"CSV 第 {row_num} 行时间戳格式非法：{text!r}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"CSV 第 {row_num} 行时间戳非有限数值：{text!r}")
    return numeric, None


def _parse_csv_cell_value(
    raw_cell: str,
    value_type: str | None,
    row_num: int,
    col_name: str,
) -> tuple[SampleValue | None, bool, bool]:
    """解析非空 CSV 单元格，返回 (value, valid, missing)，保留精确整数与有限浮点。"""
    text = raw_cell.strip()
    if text == "-":
        return None, False, True
    lower = text.lower()
    if lower == "true":
        return True, True, False
    if lower == "false":
        return False, True, False
    if lower in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "-infinity"):
        return None, False, False

    if _INT_LITERAL_RE.match(text):
        int_val = int(text)
        if value_type in ("f32", "f64", "float", "float32", "float64"):
            return float(int_val), True, False
        return int_val, True, False

    try:
        float_val = float(text)
    except ValueError as exc:
        raise ValueError(
            f"CSV 第 {row_num} 行列 {col_name!r} 包含无法解析的数值：{text!r}"
        ) from exc
    if not math.isfinite(float_val):
        return None, False, False
    return float_val, True, False


def _ingest_csv_row_cells(
    cells: Sequence[str],
    col_specs: Sequence[tuple[str, str, str | None]],
    timestamp: float,
    row_num: int,
    samples_by_col: list[list[ArchiveSample]],
    empty_by_col: list[list[float]],
) -> None:
    """将单行 CSV 通道单元按列归档，空单元格仅记入 empty_by_col 而不伪造零值。"""
    for idx, raw_cell in enumerate(cells):
        col_name, _var_name, vtype = col_specs[idx]
        if not raw_cell.strip():
            empty_by_col[idx].append(timestamp)
            continue
        val, valid, missing = _parse_csv_cell_value(raw_cell, vtype, row_num, col_name)
        samples_by_col[idx].append(
            ArchiveSample(
                timestamp=timestamp,
                value=val,
                valid=valid,
                missing=missing,
                raw_text=raw_cell.strip(),
                row_index=row_num,
            )
        )


def parse_upstream_csv_archive(
    csv_text: str,
    *,
    source_ref: str = "upstream://exportCsv",
    clock_source: str = "host_monotonic_aligned",
    time_source_role: str | None = None,
    time_unit: str = "ms",
    timestamp_precision: float | None = None,
    history_truncated: bool = False,
    session_id: str | None = None,
    history_revision: int | None = None,
    boundaries: Sequence[SessionBoundary] = (),
    content_sha256: str | None = None,
) -> UpstreamRawArchive:
    """解析 EmberProbe 公开导出的独立 CSV 原始归档。

    兼容跳过纯空白行，但非空行列数与表头不符一律报错；ISO 时间戳按精确小数位计算最粗观测分辨率，
    默认时间精度不优于实测最粗分辨率。
    """
    if not isinstance(history_truncated, bool):
        raise ValueError("history_truncated 必须为布尔值")
    resolved_role = time_source_role or CLOCK_SOURCE_ROLES.get(clock_source, "host_received")
    cs, role, unit = _validate_clock_contract(clock_source, resolved_role, time_unit)

    cleaned_text = csv_text.lstrip("\ufeff")
    reader = csv.reader(io.StringIO(cleaned_text))
    header = next(reader, None)
    if not header or len(header) < 2:
        raise ValueError("CSV 原始归档必须至少包含 time 列与一个通道列")

    first_col = header[0].strip().lstrip("\ufeff")
    if first_col.lower() != "time":
        raise ValueError(f"CSV 原始归档首列必须为 time，实际为：{first_col!r}")

    col_specs: list[tuple[str, str, str | None]] = []
    seen_cols: set[str] = set()
    for raw_col in header[1:]:
        col_name, var_name, vtype = _parse_header_column(raw_col)
        if col_name in seen_cols:
            raise ValueError(f"CSV 原始归档存在重复列名：{col_name!r}")
        seen_cols.add(col_name)
        col_specs.append((col_name, var_name, vtype))

    samples_by_col: list[list[ArchiveSample]] = [[] for _ in col_specs]
    empty_by_col: list[list[float]] = [[] for _ in col_specs]
    all_timestamps: list[float] = []
    coarsest_iso_res: float | None = None
    total_rows = 0

    for row_num, row in enumerate(reader, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            raise ValueError(
                f"CSV 第 {row_num} 行列数（{len(row)}）与表头（{len(header)}）不一致"
            )
        ts, row_res = _parse_csv_timestamp(row[0], unit, row_num)
        all_timestamps.append(ts)
        if row_res is not None:
            coarsest_iso_res = (
                row_res if coarsest_iso_res is None else max(coarsest_iso_res, row_res)
            )
        total_rows += 1
        _ingest_csv_row_cells(row[1:], col_specs, ts, row_num, samples_by_col, empty_by_col)

    default_prec = (
        coarsest_iso_res
        if coarsest_iso_res is not None
        else _defensible_float_precision(all_timestamps, unit)
    )
    declared_prec = timestamp_precision if timestamp_precision is not None else default_prec
    channels = {
        col_name: ArchiveChannelSeries(
            archive_column=col_name,
            variable=var_name,
            value_type=vtype,
            samples=tuple(samples_by_col[idx]),
            empty_cell_timestamps=tuple(empty_by_col[idx]),
        )
        for idx, (col_name, var_name, vtype) in enumerate(col_specs)
    }
    digest = content_sha256 or _sha256_bytes(csv_text.encode("utf-8"))
    return UpstreamRawArchive(
        source_kind="upstream_export_csv",
        source_ref=source_ref,
        clock_source=cs,
        time_source_role=role,
        time_unit=unit,
        timestamp_precision=declared_prec,
        observed_timestamp_precision=coarsest_iso_res,
        channels=channels,
        history_truncated=history_truncated,
        session_id=session_id,
        history_revision=history_revision,
        boundaries=tuple(boundaries),
        total_rows=total_rows,
        independence_kind="independent_upstream_export",
        supports_boundaries=False,
        content_sha256=digest,
    )


def load_upstream_csv_archive(
    path: Path | str,
    *,
    clock_source: str = "host_monotonic_aligned",
    time_source_role: str | None = None,
    time_unit: str = "ms",
    timestamp_precision: float | None = None,
    history_truncated: bool = False,
    session_id: str | None = None,
    history_revision: int | None = None,
    boundaries: Sequence[SessionBoundary] = (),
) -> UpstreamRawArchive:
    """从磁盘 UTF-8 文件读取并解析公开 CSV 原始归档。"""
    file_path = Path(path).expanduser().resolve()
    try:
        raw_bytes = file_path.read_bytes()
        raw_text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"无法读取 CSV 原始归档（{file_path}）：{exc}") from exc
    return parse_upstream_csv_archive(
        raw_text,
        source_ref=str(file_path),
        clock_source=clock_source,
        time_source_role=time_source_role,
        time_unit=time_unit,
        timestamp_precision=timestamp_precision,
        history_truncated=history_truncated,
        session_id=session_id,
        history_revision=history_revision,
        boundaries=boundaries,
        content_sha256=_sha256_bytes(raw_bytes),
    )


def _extract_history_query_result(payload: Mapping[str, object]) -> Mapping[str, object]:
    """解包 lab.history.query 的顶层信封或直接结果对象。"""
    if "ok" in payload:
        if payload.get("ok") is not True:
            raise ValueError(f"lab.history.query 响应失败：{payload.get('error')}")
        inner = payload.get("result")
        if not isinstance(inner, Mapping):
            raise ValueError("lab.history.query 响应缺少 result 对象")
        return inner
    return payload


def _append_history_batch_samples(
    batch: Mapping[str, object],
    batch_idx: int,
    per_channel: dict[str, list[ArchiveSample]],
    all_timestamps: list[float],
    boundaries: list[SessionBoundary],
) -> int:
    """解析 lab.history.query 单批样本与断点边界并严格校验样本值类型。"""
    raw_samples = batch.get("samples")
    if not isinstance(raw_samples, list):
        raise ValueError(f"lab.history.query.batches[{batch_idx}] 缺少 samples 数组")

    first_ts: float | None = None
    for s_idx, item in enumerate(raw_samples):
        if not isinstance(item, Mapping):
            raise ValueError(f"batches[{batch_idx}].samples[{s_idx}] 必须为对象")
        cid = _validate_non_empty_str(item.get("channel_id"), "channel_id")
        ts = _validate_finite_float(item.get("timestamp"), "timestamp")
        all_timestamps.append(ts)
        if first_ts is None:
            first_ts = ts
        valid = item.get("valid", True)
        missing = item.get("missing", False)
        if not isinstance(valid, bool) or not isinstance(missing, bool):
            raise ValueError(f"batches[{batch_idx}].samples[{s_idx}] valid/missing 必须为布尔值")
        val = _validate_archive_sample_value(item.get("value"))
        per_channel.setdefault(cid, []).append(
            ArchiveSample(
                timestamp=ts,
                value=val,
                valid=valid,
                missing=missing,
                row_index=batch_idx + 1,
            )
        )

    if batch.get("discontinuous") is True:
        raw_seq = batch.get("batch_seq")
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        raw_recv = batch.get("received_at")
        recv = (
            float(raw_recv)
            if isinstance(raw_recv, (int, float)) and not isinstance(raw_recv, bool)
            else None
        )
        boundaries.append(
            SessionBoundary(
                kind="discontinuous",
                timestamp=first_ts,
                received_at=recv,
                reason=str(batch.get("boundary_reason") or "archive_discontinuous"),
                batch_seq=seq,
            )
        )
    return len(raw_samples)


def parse_upstream_history_query_archive(
    payload: Mapping[str, object],
    *,
    source_ref: str = "upstream://lab.history.query",
    timestamp_precision: float | None = None,
    content_sha256: str | None = None,
) -> UpstreamRawArchive:
    """解析 Bridge 公开接口 lab.history.query 响应（与 lab.pull 同源，仅作辅助对照）。"""
    result = _extract_history_query_result(payload)
    clock_source = _validate_non_empty_str(result.get("clock_source"), "clock_source")
    role = _validate_non_empty_str(result.get("time_source_role"), "time_source_role")
    time_unit = _validate_non_empty_str(result.get("time_unit"), "time_unit")
    cs, resolved_role, unit = _validate_clock_contract(clock_source, role, time_unit)

    raw_truncated = result.get("truncated", False)
    if not isinstance(raw_truncated, bool):
        raise ValueError(f"lab.history.query 的 truncated 必须为布尔值：{raw_truncated!r}")

    raw_batches = result.get("batches")
    if not isinstance(raw_batches, list):
        raise ValueError("lab.history.query 缺少 batches 数组")

    per_channel: dict[str, list[ArchiveSample]] = {}
    all_timestamps: list[float] = []
    boundaries: list[SessionBoundary] = []
    total_rows = 0
    for idx, batch in enumerate(raw_batches):
        if not isinstance(batch, Mapping):
            raise ValueError(f"lab.history.query.batches[{idx}] 必须为对象")
        total_rows += _append_history_batch_samples(
            batch,
            idx,
            per_channel,
            all_timestamps,
            boundaries,
        )

    raw_rev = result.get("history_revision")
    rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
    raw_sess = result.get("session_id")
    sess_id = raw_sess.strip() if isinstance(raw_sess, str) and raw_sess.strip() else None

    default_prec = _defensible_float_precision(all_timestamps, unit)
    declared_prec = timestamp_precision if timestamp_precision is not None else default_prec
    channels = {
        cid: ArchiveChannelSeries(
            archive_column=cid,
            variable=cid,
            value_type=None,
            samples=tuple(items),
        )
        for cid, items in per_channel.items()
    }
    digest = content_sha256 or _sha256_bytes(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    return UpstreamRawArchive(
        source_kind="upstream_lab_history_query",
        source_ref=source_ref,
        clock_source=cs,
        time_source_role=resolved_role,
        time_unit=unit,
        timestamp_precision=declared_prec,
        observed_timestamp_precision=default_prec,
        channels=channels,
        history_truncated=raw_truncated,
        session_id=sess_id,
        history_revision=rev,
        boundaries=tuple(boundaries),
        total_rows=total_rows,
        independence_kind="same_source_auxiliary",
        supports_boundaries=True,
        content_sha256=digest,
    )


def load_upstream_history_query_archive(
    path: Path | str,
    *,
    timestamp_precision: float | None = None,
) -> UpstreamRawArchive:
    """从磁盘 JSON 文件加载 lab.history.query 辅助历史归档。"""
    file_path = Path(path).expanduser().resolve()
    try:
        raw_bytes = file_path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 lab.history.query 归档（{file_path}）：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("lab.history.query 归档顶层必须为 JSON 对象")
    return parse_upstream_history_query_archive(
        payload,
        source_ref=str(file_path),
        timestamp_precision=timestamp_precision,
        content_sha256=_sha256_bytes(raw_bytes),
    )


def _append_dataset_batch_samples(
    batch: Batch,
    batch_idx: int,
    per_channel: dict[str, list[ArchiveSample]],
    all_timestamps: list[float],
    boundaries: list[SessionBoundary],
) -> int:
    """将 RecordedDataset 单个批次的样本与断点写入归档容器，返回样本条数。"""
    first_ts: float | None = batch.samples[0].timestamp if batch.samples else None
    for sample in batch.samples:
        all_timestamps.append(sample.timestamp)
        per_channel[sample.channel_id].append(
            ArchiveSample(
                timestamp=sample.timestamp,
                value=sample.value,
                valid=sample.valid,
                missing=sample.missing,
                row_index=batch_idx + 1,
            )
        )
    if batch.discontinuous:
        boundaries.append(
            SessionBoundary(
                kind="discontinuous",
                timestamp=first_ts,
                received_at=batch.received_at,
                reason=batch.boundary_reason or "batch_discontinuous",
                batch_seq=batch.batch_seq,
            )
        )
    return len(batch.samples)


def archive_from_recorded_dataset(
    dataset: RecordedDataset,
    *,
    time_source_role: str | None = None,
    timestamp_precision: float | None = None,
    history_truncated: bool = False,
    independent_source_proof: str | None = None,
    content_sha256: str | None = None,
) -> UpstreamRawArchive:
    """将标准 RecordedDataset 转换为公开归档视图（默认辅助对照，须独立来源证明方可独立核验）。"""
    if not isinstance(history_truncated, bool):
        raise ValueError("history_truncated 必须为布尔值")
    role = time_source_role or CLOCK_SOURCE_ROLES.get(
        dataset.session.clock_source,
        "device_sampling",
    )
    cs, resolved_role, unit = _validate_clock_contract(
        dataset.session.clock_source,
        role,
        dataset.session.time_unit,
    )
    per_channel: dict[str, list[ArchiveSample]] = {cid: [] for cid in dataset.channels}
    all_timestamps: list[float] = []
    boundaries: list[SessionBoundary] = list(dataset.session.boundaries)
    seen_seqs: set[tuple[str | None, int]] = set()
    total_rows = 0

    for b_idx, batch in enumerate(dataset.batches):
        dedup_key = (batch.subscription_id, batch.batch_seq)
        if dedup_key in seen_seqs:
            continue
        seen_seqs.add(dedup_key)
        total_rows += _append_dataset_batch_samples(
            batch,
            b_idx,
            per_channel,
            all_timestamps,
            boundaries,
        )

    default_prec = _defensible_float_precision(all_timestamps, unit)
    declared_prec = timestamp_precision if timestamp_precision is not None else default_prec
    channels = {
        cid: ArchiveChannelSeries(
            archive_column=cid,
            variable=ch.variable,
            value_type=ch.value_type,
            samples=tuple(per_channel[cid]),
        )
        for cid, ch in dataset.channels.items()
    }
    proof = (
        independent_source_proof.strip()
        if isinstance(independent_source_proof, str) and independent_source_proof.strip()
        else None
    )
    independence: ArchiveIndependence = (
        "independent_upstream_export" if proof is not None else "same_source_auxiliary"
    )
    return UpstreamRawArchive(
        source_kind="recorded_json",
        source_ref=dataset.source_ref,
        clock_source=cs,
        time_source_role=resolved_role,
        time_unit=unit,
        timestamp_precision=declared_prec,
        observed_timestamp_precision=default_prec,
        channels=channels,
        history_truncated=history_truncated,
        session_id=dataset.session.session_id,
        history_revision=None,
        boundaries=tuple(boundaries),
        total_rows=total_rows,
        independence_kind=independence,
        supports_boundaries=True,
        content_sha256=content_sha256,
        independent_source_proof=proof,
    )


def load_upstream_recorded_archive(
    path: Path | str,
    *,
    time_source_role: str | None = None,
    timestamp_precision: float | None = None,
    history_truncated: bool = False,
    independent_source_proof: str | None = None,
) -> UpstreamRawArchive:
    """从磁盘加载标准 RecordedDataset JSON 作为归档（保留文件 SHA-256 供自比检测）。"""
    file_path = Path(path).expanduser().resolve()
    try:
        raw_bytes = file_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取 RecordedDataset 归档（{file_path}）：{exc}") from exc
    dataset = load_recording(file_path)
    return archive_from_recorded_dataset(
        dataset,
        time_source_role=time_source_role,
        timestamp_precision=timestamp_precision,
        history_truncated=history_truncated,
        independent_source_proof=independent_source_proof,
        content_sha256=_sha256_bytes(raw_bytes),
    )
