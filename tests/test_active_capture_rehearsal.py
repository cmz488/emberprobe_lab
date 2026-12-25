"""v0.1 T09（Issue #10 / A14）主动采集设计评审与虚构事件逐例预演自动化测试。"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path

import pytest

import emberlab
from emberlab.active_capture import (
    ACTIVE_CAPTURE_ALGORITHM_VERSION,
    ACTIVE_CAPTURE_METHOD,
    UNVERIFIED_FIELD_MARKER,
    ActiveCaptureRehearsalResult,
    ActiveCaptureReportContract,
    AuthorizationEvidence,
    FictionalCaptureScenario,
    FirmwareReceiptEvent,
    FirmwareSafetyContract,
    LabSoftLimits,
    MeasurementEvidence,
    OrchestrationPlan,
    OrchestrationStage,
    WriteRequestEvent,
    build_standard_rehearsal_suite,
    compute_limits_digest,
    rehearse_active_capture,
    render_rehearsal_markdown,
    run_standard_rehearsal_suite,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _case_by_id(case_id: str) -> FictionalCaptureScenario:
    """按用例编号从标准虚构预演套件中检索场景定义。"""
    for scenario, _ in build_standard_rehearsal_suite():
        if scenario.case_id == case_id:
            return scenario
    raise AssertionError(f"未找到标准预演用例：{case_id}")


def test_standard_rehearsal_suite_all_cases_match_expectations() -> None:
    """标准 17 例虚构事件预演的预期与实际判定必须全部一致，且全程零硬件调用。"""
    comparisons = run_standard_rehearsal_suite()
    assert len(comparisons) == 17

    case_ids = [item.scenario.case_id for item in comparisons]
    assert len(set(case_ids)) == 17
    for expected_id in (
        "CASE-01",
        "CASE-02",
        "CASE-03",
        "CASE-04",
        "CASE-05",
        "CASE-06",
        "CASE-07",
        "CASE-08",
        "CASE-09",
        "CASE-10A",
        "CASE-10B",
        "CASE-11",
        "CASE-12",
        "CASE-13",
        "CASE-14",
        "CASE-15",
        "CASE-16",
    ):
        assert expected_id in case_ids

    for item in comparisons:
        assert item.matched, f"{item.scenario.case_id} 偏差：{item.mismatches}"
        actual = item.actual
        assert actual.method == ACTIVE_CAPTURE_METHOD
        assert actual.algorithm_version == ACTIVE_CAPTURE_ALGORITHM_VERSION
        assert actual.hardware_call_attempted is False
        assert actual.host_writeback_attempted is False
        assert actual.hardware_verified is False
        assert actual.auto_retry_allowed is False
        assert actual.applied_input_only_enforced is True
        assert actual.report_contract.hardware_executed is False
        assert actual.report_contract.hardware_verified is False
        assert len(actual.report_contract.real_hardware_pending_items) >= 3
        serialized = json.dumps(actual.to_dict(), ensure_ascii=False, allow_nan=False)
        assert isinstance(serialized, str) and serialized


def _collect_imported_modules(path: Path) -> set[str]:
    """通过 AST 收集指定 Python 模块的顶层导入名称。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    return imported


def test_zero_hardware_imports_and_explicit_hardware_request_blocked() -> None:
    """主动采集预演模块不得导入硬件/网络传输依赖，且显式请求硬件工具时直接抛出异常。"""
    module_path = REPO_ROOT / "src" / "emberlab" / "active_capture.py"
    imported = _collect_imported_modules(module_path)

    forbidden = {"emberlab.bridge", "httpx", "serial", "pyocd", "subprocess"}
    assert imported.isdisjoint(forbidden)

    for cid in ("CASE-01", "CASE-11", "CASE-12"):
        scenario = replace(_case_by_id(cid), hardware_tool_requested=True)
        with pytest.raises(ValueError, match="禁止调用硬件工具"):
            rehearse_active_capture(scenario)


def test_cannot_forge_hardware_verified_or_host_writeback_flags() -> None:
    """契约数据类必须从构造阶段阻止伪造实机执行、实机通过或未知态写回标记。"""
    sample = rehearse_active_capture(_case_by_id("CASE-11"))
    report = sample.report_contract

    with pytest.raises(ValueError, match="hardware_executed"):
        ActiveCaptureReportContract(
            object_and_code_version=report.object_and_code_version,
            dual_layer_limit_config=report.dual_layer_limit_config,
            orchestration_log=report.orchestration_log,
            applied_excitation_and_clamp=report.applied_excitation_and_clamp,
            data_quality_and_identification_handoff=report.data_quality_and_identification_handoff,
            evidence_level="design_dry_run",
            hardware_executed=True,
            hardware_verified=False,
        )

    with pytest.raises(ValueError, match="hardware_verified"):
        ActiveCaptureReportContract(
            object_and_code_version=report.object_and_code_version,
            dual_layer_limit_config=report.dual_layer_limit_config,
            orchestration_log=report.orchestration_log,
            applied_excitation_and_clamp=report.applied_excitation_and_clamp,
            data_quality_and_identification_handoff=report.data_quality_and_identification_handoff,
            evidence_level="design_dry_run",
            hardware_executed=False,
            hardware_verified=True,
        )

    with pytest.raises(ValueError, match="host_writeback_attempted|禁止向设备写回"):
        replace(sample, host_writeback_attempted=True)

    with pytest.raises(ValueError, match="hardware_verified|已实机通过"):
        replace(sample, hardware_verified=True)

    with pytest.raises(ValueError, match="applied_input"):
        replace(sample, applied_input_only_enforced=False)


def test_case11_wrong_generation_rejected() -> None:
    """授权与初始代次为 7，全部写入和回执篡改为代次 8 时必须拒绝进入辨识并中止。"""
    base = _case_by_id("CASE-11")
    mutated = replace(
        base,
        write_events=tuple(replace(ev, expected_boot_generation=8) for ev in base.write_events),
        firmware_receipts=tuple(replace(rc, boot_generation=8) for rc in base.firmware_receipts),
    )
    result = rehearse_active_capture(mutated)
    assert result.firmware_status == "unconfirmed"
    assert result.verdict == "execution_state_unknown"
    assert result.can_enter_identification is False
    assert result.subsequent_stages_aborted is True
    assert result.auto_retry_allowed is False
    assert result.host_writeback_attempted is False
    assert "write_boot_generation_mismatch" in result.reasons
    assert "firmware_boot_generation_mismatch" in result.reasons


def test_case11_early_completion_rejected() -> None:
    """仅试探 seq=1 报 completed 而最终恢复 seq=3 仍为 tracking（或前后矛盾）时不得判已完成。"""
    base = _case_by_id("CASE-11")
    r0, r1, r2 = base.firmware_receipts

    # 变体 A：seq=1 提前 completed，seq=3 仍是 tracking
    early_only = replace(
        base,
        firmware_receipts=(
            replace(r0, reported_state="completed", terminal_confirmed=True),
            r1,
            replace(r2, reported_state="tracking", terminal_confirmed=False),
        ),
    )
    res_a = rehearse_active_capture(early_only)
    assert res_a.firmware_status == "tracking"
    assert res_a.verdict == "execution_state_unknown"
    assert res_a.can_enter_identification is False
    assert res_a.subsequent_stages_aborted is True
    assert res_a.auto_retry_allowed is False
    assert "premature_or_non_final_terminal_receipt" in res_a.reasons
    assert "final_stage_not_terminally_confirmed" in res_a.reasons

    # 变体 B：seq=1 已宣称 completed，后续阶段却继续执行至 seq=3 completed（时间线矛盾）
    contradictory = replace(
        base,
        firmware_receipts=(
            replace(r0, reported_state="completed", terminal_confirmed=True),
            r1,
            r2,
        ),
    )
    res_b = rehearse_active_capture(contradictory)
    assert res_b.firmware_status == "unconfirmed"
    assert res_b.can_enter_identification is False
    assert res_b.subsequent_stages_aborted is True
    assert "premature_or_non_final_terminal_receipt" in res_b.reasons


def test_case11_no_recovery_rejected() -> None:
    """缺少 recovery 写入或编排计划未以 recovery 收尾时，即使 excitation 报完成也必须拒绝。"""
    base = _case_by_id("CASE-11")
    r0, r1, _ = base.firmware_receipts

    # 变体 A：写入仅到 excitation 且 excitation 自行宣称 completed
    no_rec_writes = replace(
        base,
        write_events=base.write_events[:2],
        firmware_receipts=(r0, replace(r1, reported_state="completed", terminal_confirmed=True)),
    )
    res_a = rehearse_active_capture(no_rec_writes)
    assert res_a.firmware_status == "unconfirmed"
    assert res_a.verdict == "execution_state_unknown"
    assert res_a.can_enter_identification is False
    assert res_a.subsequent_stages_aborted is True
    assert res_a.auto_retry_allowed is False
    assert "missing_recovery_stage_execution" in res_a.reasons

    # 变体 B：编排计划本身缺少 recovery 阶段
    plan_without_recovery = replace(base.plan, stages=base.plan.stages[:-1])
    res_b = rehearse_active_capture(replace(base, plan=plan_without_recovery))
    assert res_b.can_enter_identification is False
    assert res_b.subsequent_stages_aborted is True
    assert "missing_required_orchestration_stages" in res_b.reasons
    assert "recovery_must_be_final_stage" in res_b.reasons

    # 变体 C：编排计划包含 recovery 但未作为最终阶段
    reordered = (
        base.plan.stages[0],
        base.plan.stages[1],
        OrchestrationStage("recovery", 3.5, 1.5, 0.0, "提前恢复"),
        OrchestrationStage("excitation", 5.0, 2.0, 0.20, "恢复后又激励"),
    )
    res_c = rehearse_active_capture(replace(base, plan=replace(base.plan, stages=reordered)))
    assert res_c.can_enter_identification is False
    assert "recovery_must_be_final_stage" in res_c.reasons


def test_case11_sequence_reuse_rejected() -> None:
    """三次写入全部复用同一 request_seq=3 仅配一条回执时，不得因集合去重而放行。"""
    base = _case_by_id("CASE-11")
    reused = replace(
        base,
        write_events=tuple(replace(ev, request_seq=3) for ev in base.write_events),
        firmware_receipts=base.firmware_receipts[-1:],
    )
    result = rehearse_active_capture(reused)
    assert result.firmware_status == "unconfirmed"
    assert result.verdict == "execution_state_unknown"
    assert result.can_enter_identification is False
    assert result.subsequent_stages_aborted is True
    assert result.auto_retry_allowed is False
    assert "duplicate_request_seq_reuse" in result.reasons
    assert "stale_or_out_of_order_request_seq" in result.reasons


@pytest.mark.parametrize("case_id", ["CASE-11", "CASE-12"])
def test_measurement_coverage_and_unit_consistency_enforced_on_write_and_replay(
    case_id: str,
) -> None:
    """正常写入（CASE-11）与历史重放（CASE-12）必须共用覆盖率与量纲冲突拒绝判据。"""
    base = _case_by_id(case_id)

    # 1. 基线正常记录必须仍放行
    ok = rehearse_active_capture(base)
    assert ok.measurement_status == "valid"
    assert ok.verdict == "analyzable_record"
    assert ok.can_enter_identification is True

    # 2. 零覆盖与缺失覆盖率必须拒绝
    res_zero = rehearse_active_capture(
        replace(base, measurement=replace(base.measurement, coverage=0.0))
    )
    assert res_zero.measurement_status == "insufficient_coverage"
    assert res_zero.verdict == "insufficient_record"
    assert res_zero.can_enter_identification is False
    assert "zero_measurement_coverage" in res_zero.reasons

    res_none = rehearse_active_capture(
        replace(base, measurement=replace(base.measurement, coverage=None))
    )
    assert res_none.measurement_status == "insufficient_coverage"
    assert res_none.verdict == "insufficient_record"
    assert res_none.can_enter_identification is False
    assert "missing_coverage_evidence" in res_none.reasons

    # 3. 无缺失区间声明的部分覆盖（0.8 及 0.98）不得推定无缺失
    res_08 = rehearse_active_capture(
        replace(base, measurement=replace(base.measurement, coverage=0.8))
    )
    assert res_08.measurement_status == "insufficient_coverage"
    assert res_08.verdict == "insufficient_record"
    assert res_08.can_enter_identification is False
    assert "unexplained_partial_coverage" in res_08.reasons
    assert "coverage_below_threshold" in res_08.reasons

    res_098 = rehearse_active_capture(
        replace(base, measurement=replace(base.measurement, coverage=0.98))
    )
    assert res_098.measurement_status == "insufficient_coverage"
    assert res_098.verdict == "insufficient_record"
    assert res_098.can_enter_identification is False
    assert "unexplained_partial_coverage" in res_098.reasons

    # 4. 覆盖率 1.0 与断点/缺失区间声明矛盾时必须拒绝
    res_contradict = rehearse_active_capture(
        replace(
            base,
            measurement=replace(
                base.measurement,
                coverage=1.0,
                discontinuous=True,
                missing_intervals=((4.0, 4.5),),
            ),
        )
    )
    assert res_contradict.measurement_status == "discontinuous"
    assert res_contradict.can_enter_identification is False
    assert "coverage_inconsistent_with_missing_intervals" in res_contradict.reasons

    # 5. 实际输入量纲冲突（固件声明 A，快照为 V）必须拒绝
    res_conflict = rehearse_active_capture(
        replace(
            base,
            measurement=replace(
                base.measurement,
                channel_units_snapshot={"applied_input": "V", "measured_output": "rad/s"},
            ),
        )
    )
    assert res_conflict.measurement_status == "unit_mismatch"
    assert res_conflict.verdict == "insufficient_record"
    assert res_conflict.can_enter_identification is False
    assert "applied_input_unit_conflict" in res_conflict.reasons

    # 6. 输入或输出单位缺失 / 标为“未核实”必须拒绝
    res_unverified_in = rehearse_active_capture(
        replace(
            base,
            measurement=replace(
                base.measurement,
                channel_units_snapshot={
                    "applied_input": UNVERIFIED_FIELD_MARKER,
                    "measured_output": "rad/s",
                },
            ),
        )
    )
    assert res_unverified_in.measurement_status == "unit_mismatch"
    assert res_unverified_in.can_enter_identification is False
    assert "missing_or_unverified_applied_input_unit" in res_unverified_in.reasons

    res_missing_out_unit = rehearse_active_capture(
        replace(
            base,
            measurement=replace(
                base.measurement,
                channel_units_snapshot={"applied_input": "A"},
            ),
        )
    )
    assert res_missing_out_unit.measurement_status == "unit_mismatch"
    assert res_missing_out_unit.can_enter_identification is False
    assert "missing_or_unverified_measured_output_unit" in res_missing_out_unit.reasons

    # 7. 缺少测量输出通道必须拒绝
    res_no_output = rehearse_active_capture(
        replace(base, measurement=replace(base.measurement, measured_output_recorded=False))
    )
    assert res_no_output.measurement_status == "missing_measured_output"
    assert res_no_output.verdict == "insufficient_record"
    assert res_no_output.can_enter_identification is False
    assert "missing_measured_output_channel" in res_no_output.reasons


def test_confirmation_invalidation_on_limit_change_and_invalid_write_side_effect_detection() -> (
    None
):
    """修改限幅摘要后旧单次确认立即失效；无效写入若产生副作用必须显式告警。"""
    base = _case_by_id("CASE-11")

    # 改动硬限幅导致 limits_digest 变化，旧确认绑定失配
    changed_fw = replace(base.firmware_contract, hard_max=0.28)
    changed_plan = replace(
        base.plan,
        limits_digest=compute_limits_digest(changed_fw, base.plan.soft_limits),
    )
    res_mismatch = rehearse_active_capture(
        replace(base, firmware_contract=changed_fw, plan=changed_plan)
    )
    assert res_mismatch.verdict == "missing_safety_prerequisites"
    assert res_mismatch.can_enter_identification is False
    assert "confirmation_binding_mismatch" in res_mismatch.reasons

    # 模拟无效写入却标记了 side_effect_applied=True，必须被检测到
    case15 = _case_by_id("CASE-15")
    with_side_effect = replace(
        case15,
        write_events=(replace(case15.write_events[0], side_effect_applied=True),),
    )
    res_side = rehearse_active_capture(with_side_effect)
    assert res_side.invalid_writes_rejected_without_side_effect is False
    assert "invalid_write_had_side_effect" in res_side.reasons


def test_interlock_auto_resume_violation_and_unverified_unit_probe_ban() -> None:
    """固件在联锁解除后擅自续跑必须判违约；未核实单位与机械边界时禁止给出可执行试探幅值。"""
    case14 = _case_by_id("CASE-14")
    bad_fw = replace(
        case14,
        firmware_receipts=(
            replace(case14.firmware_receipts[0], auto_resumed_after_interlock_clear=True),
        ),
    )
    res_bad_fw = rehearse_active_capture(bad_fw)
    assert res_bad_fw.verdict == "missing_safety_prerequisites"
    assert res_bad_fw.can_enter_identification is False
    assert "firmware_auto_resumed_after_interlock_clear" in res_bad_fw.reasons

    case16 = _case_by_id("CASE-16")
    res_16 = rehearse_active_capture(case16)
    assert res_16.executable_probe_amplitude_allowed is False
    assert res_16.review_sheet.dual_layer_limits["input_unit"] == UNVERIFIED_FIELD_MARKER
    assert res_16.review_sheet.dual_layer_limits["mechanical_min"] == UNVERIFIED_FIELD_MARKER
    assert res_16.review_sheet.dual_layer_limits["mechanical_max"] == UNVERIFIED_FIELD_MARKER
    assert res_16.review_sheet.orchestration_schedule["stages"] == ()
    assert "禁止给出可执行试探幅值" in str(
        res_16.review_sheet.dual_layer_limits["probe_step_strategy"]
    )


def test_replay_mode_never_executes_writes_and_handles_missing_snapshot() -> None:
    """历史重放永远只读且缺快照引用时降级为记录不足。"""
    case12 = _case_by_id("CASE-12")
    res_ok = rehearse_active_capture(case12)
    assert res_ok.replay_mode is True
    assert res_ok.request_status == "not_submitted"
    assert res_ok.firmware_status == "disabled"
    assert res_ok.report_contract.evidence_level == "historical_replay_dry_run"
    assert all(
        entry["replay_read_only_archived"] is True
        for entry in res_ok.report_contract.orchestration_log
    )

    missing_snap = rehearse_active_capture(replace(case12, replay_snapshot_ref=None))
    assert missing_snap.verdict == "insufficient_record"
    assert missing_snap.can_enter_identification is False
    assert "missing_replay_snapshot_ref" in missing_snap.reasons


def test_case11_timing_step_recovery_and_plan_consistency_regressions() -> None:
    """核验单步超软限幅、恢复偏离基线、越窗/逆序、跳过 probe_step、超总时长及合法抖动。"""
    base = _case_by_id("CASE-11")
    w = base.write_events
    r = base.firmware_receipts

    # 1. 相邻单步 0.08 -> -0.20（跨度 0.28 > soft_max_step_delta=0.20）必须拒绝
    res_step = rehearse_active_capture(
        replace(
            base,
            write_events=(w[0], replace(w[1], target_value=-0.20, ram_readback_value=-0.20), w[2]),
        )
    )
    assert res_step.can_enter_identification is False
    assert res_step.subsequent_stages_aborted is True
    assert "runtime_step_exceeds_soft_step_delta" in res_step.reasons
    assert "write_target_mismatch_plan" in res_step.reasons

    # 2. recovery 目标篡改为 0.19（未回安全基线 0.0）必须拒绝
    res_rec_val = rehearse_active_capture(
        replace(
            base,
            write_events=w[:2] + (replace(w[2], target_value=0.19, ram_readback_value=0.19),),
        )
    )
    assert res_rec_val.can_enter_identification is False
    assert res_rec_val.subsequent_stages_aborted is True
    assert "write_target_mismatch_plan" in res_rec_val.reasons
    assert "recovery_target_not_safe_baseline" in res_rec_val.reasons

    # 3. recovery 时刻 1.0s 早于 probe_step 计划 2.0s 必须拒绝
    res_rec_first = rehearse_active_capture(
        replace(base, write_events=w[:2] + (replace(w[2], requested_at_s=1.0),))
    )
    assert res_rec_first.can_enter_identification is False
    assert res_rec_first.subsequent_stages_aborted is True
    assert "write_timestamp_out_of_order" in res_rec_first.reasons
    assert "write_outside_stage_timing_window" in res_rec_first.reasons

    # 4. 跳过 probe_step 仅写 excitation/recovery 必须拒绝
    res_no_probe = rehearse_active_capture(
        replace(base, write_events=w[1:], firmware_receipts=r[1:])
    )
    assert res_no_probe.firmware_status == "unconfirmed"
    assert res_no_probe.verdict == "execution_state_unknown"
    assert res_no_probe.can_enter_identification is False
    assert res_no_probe.subsequent_stages_aborted is True
    assert "missing_required_write_stage" in res_no_probe.reasons

    # 5. recovery 在 999s 超出阶段窗口与总时长上限 12s 必须拒绝
    res_999 = rehearse_active_capture(
        replace(base, write_events=w[:2] + (replace(w[2], requested_at_s=999.0),))
    )
    assert res_999.can_enter_identification is False
    assert res_999.subsequent_stages_aborted is True
    assert "write_outside_stage_timing_window" in res_999.reasons
    assert "write_exceeds_max_total_duration" in res_999.reasons

    # 6. 相邻写入时间间隔过短导致等效斜率超过 hard_max_slew_rate=2.0 必须拒绝
    res_fast_slew = rehearse_active_capture(
        replace(
            base,
            write_events=(
                replace(w[0], requested_at_s=3.48),
                replace(w[1], requested_at_s=3.50),
                w[2],
            ),
        )
    )
    assert res_fast_slew.can_enter_identification is False
    assert "runtime_write_exceeds_hard_slew_rate" in res_fast_slew.reasons

    # 7. 合法小抖动（如 1.92s / 3.60s / 8.55s，在 ±0.25s 容差内且单调）必须继续放行
    res_jitter = rehearse_active_capture(
        replace(
            base,
            write_events=(
                replace(w[0], requested_at_s=1.92),
                replace(w[1], requested_at_s=3.60),
                replace(w[2], requested_at_s=8.55),
            ),
        )
    )
    assert res_jitter.firmware_status == "completed"
    assert res_jitter.verdict == "analyzable_record"
    assert res_jitter.can_enter_identification is True
    assert res_jitter.subsequent_stages_aborted is False


def test_same_sequence_mutated_command_rejected() -> None:
    """相同序号重复写入但篡改目标幅值时必须触发重复序号换值拒绝且不可进入辨识。"""
    base = _case_by_id("CASE-11")
    w = base.write_events
    mutated = replace(
        base,
        write_events=(
            w[0],
            replace(w[1], request_seq=1, target_value=0.20),
            w[2],
        ),
    )
    res = rehearse_active_capture(mutated)
    assert res.firmware_status == "unconfirmed"
    assert res.can_enter_identification is False
    assert res.subsequent_stages_aborted is True
    assert "duplicate_request_seq_reuse" in res.reasons
    assert "same_seq_mutated_command_rejected" in res.reasons


def test_missing_timestamp_zero_dt_baseline_write_and_latch_persistence_regressions() -> None:
    """核验缺失写入时刻、零间隔跳变、baseline 写入、终态锁存证据与历史重放评审单一致性。"""
    base = _case_by_id("CASE-11")
    w = base.write_events
    r = base.firmware_receipts

    # 1. 全部或部分写入缺少 requested_at_s 不得绕过时序校验
    res_none_all = rehearse_active_capture(
        replace(base, write_events=tuple(replace(e, requested_at_s=None) for e in w))
    )
    assert res_none_all.verdict == "missing_safety_prerequisites"
    assert res_none_all.can_enter_identification is False
    assert res_none_all.subsequent_stages_aborted is True
    assert "missing_write_timestamp" in res_none_all.reasons

    res_none_rec = rehearse_active_capture(
        replace(base, write_events=w[:2] + (replace(w[2], requested_at_s=None),))
    )
    assert res_none_rec.can_enter_identification is False
    assert "missing_write_timestamp" in res_none_rec.reasons

    # 2. 同时刻（dt=0）相邻写入带幅值变化必须触发硬斜率与零间隔拒绝
    res_zero_dt = rehearse_active_capture(
        replace(
            base,
            write_events=(
                replace(w[0], requested_at_s=3.5),
                replace(w[1], requested_at_s=3.5),
                w[2],
            ),
        )
    )
    assert res_zero_dt.verdict == "missing_safety_prerequisites"
    assert res_zero_dt.can_enter_identification is False
    assert res_zero_dt.subsequent_stages_aborted is True
    assert "zero_interval_consecutive_writes" in res_zero_dt.reasons
    assert "zero_or_negative_interval_slew_violation" in res_zero_dt.reasons
    assert "runtime_write_exceeds_hard_slew_rate" in res_zero_dt.reasons

    # 3. baseline 只读阶段插入写入必须拒绝
    bw = (WriteRequestEvent("baseline", 1, 0.2, 0.0, 7, "acknowledged", 0.2, 0.0, True),) + tuple(
        replace(e, request_seq=e.request_seq + 1) for e in w
    )
    br = (FirmwareReceiptEvent(7, 1, "tracking", True, 0.0, 0.0, 0.0),) + tuple(
        replace(e, ack_seq=(e.ack_seq + 1 if e.ack_seq is not None else None)) for e in r
    )
    res_baseline_write = rehearse_active_capture(
        replace(base, write_events=bw, firmware_receipts=br)
    )
    assert res_baseline_write.verdict == "missing_safety_prerequisites"
    assert res_baseline_write.can_enter_identification is False
    assert "write_during_readonly_baseline_forbidden" in res_baseline_write.reasons

    # 4. 最终 recovery 回执缺少跨周期锁存留存证据必须拒绝进入辨识
    res_unlatched = rehearse_active_capture(
        replace(
            base,
            firmware_receipts=(
                r[0],
                r[1],
                replace(r[2], terminal_state_latched=False, observed_after_ticks=0),
            ),
        )
    )
    assert res_unlatched.firmware_status == "unconfirmed"
    assert res_unlatched.verdict == "execution_state_unknown"
    assert res_unlatched.can_enter_identification is False
    assert res_unlatched.subsequent_stages_aborted is True
    assert "missing_terminal_latch_persistence_evidence" in res_unlatched.reasons

    # 5. CASE-12 历史重放评审单须与 executable_probe_amplitude_allowed=False 保持一致
    res_replay = rehearse_active_capture(_case_by_id("CASE-12"))
    assert res_replay.executable_probe_amplitude_allowed is False
    assert res_replay.review_sheet.orchestration_schedule["stages"] == ()
    assert "只读复算" in str(res_replay.review_sheet.dual_layer_limits["probe_step_strategy"])


@pytest.mark.parametrize("case_id", ["CASE-01", "CASE-11"])
def test_plan_level_order_duplicates_state_channel_and_recovery_target_enforced(
    case_id: str,
) -> None:
    """事前评审与写入路径均须拦截阶段乱序、重复阶段、缺状态通道与非基线 recovery。"""
    base = _case_by_id(case_id)

    # 1. 阶段乱序（excitation 先于 probe_step）
    wrong_order = (
        OrchestrationStage("baseline", 0.0, 2.0, 0.0, "基线"),
        OrchestrationStage("excitation", 2.0, 2.0, 0.20, "先激励"),
        OrchestrationStage("probe_step", 4.0, 1.0, 0.08, "后试探"),
        OrchestrationStage("recovery", 5.0, 1.0, 0.0, "恢复"),
    )
    res_order = rehearse_active_capture(replace(base, plan=replace(base.plan, stages=wrong_order)))
    assert res_order.verdict == "missing_safety_prerequisites"
    assert res_order.can_enter_identification is False
    assert res_order.executable_probe_amplitude_allowed is False
    assert "orchestration_stage_order_invalid" in res_order.reasons

    # 2. 重复 recovery 阶段
    dup_recovery = base.plan.stages + (OrchestrationStage("recovery", 10.5, 1.0, 0.0, "重复恢复"),)
    res_dup = rehearse_active_capture(replace(base, plan=replace(base.plan, stages=dup_recovery)))
    assert res_dup.verdict == "missing_safety_prerequisites"
    assert res_dup.can_enter_identification is False
    assert res_dup.executable_probe_amplitude_allowed is False
    assert "duplicate_orchestration_stage" in res_dup.reasons

    # 3. 必选采样通道缺少 exc_state 状态标志
    plan_no_state = replace(
        base.plan, required_channels=("applied_input", "measured_output", "timebase")
    )
    res_no_state = rehearse_active_capture(replace(base, plan=plan_no_state))
    assert res_no_state.verdict == "missing_safety_prerequisites"
    assert res_no_state.can_enter_identification is False
    assert res_no_state.executable_probe_amplitude_allowed is False
    assert "missing_required_sampling_channels" in res_no_state.reasons

    # 4. 计划 recovery 目标偏离安全基线 0.0（改为 0.19）
    bad_rec_stages = tuple(
        replace(st, target_value=0.19) if st.stage == "recovery" else st for st in base.plan.stages
    )
    res_bad_rec = rehearse_active_capture(
        replace(base, plan=replace(base.plan, stages=bad_rec_stages))
    )
    assert res_bad_rec.verdict == "missing_safety_prerequisites"
    assert res_bad_rec.can_enter_identification is False
    assert res_bad_rec.executable_probe_amplitude_allowed is False
    assert "planned_recovery_target_not_safe_baseline" in res_bad_rec.reasons


def test_evidence_document_and_design_docs_stay_in_sync() -> None:
    """证据文档必须与当前代码预演结果完全一致，设计文档须包含关键契约条款。"""
    evidence_path = REPO_ROOT / "docs" / "evidence" / "t09-active-capture-rehearsal.md"
    expected_md = render_rehearsal_markdown(run_standard_rehearsal_suite())
    assert evidence_path.exists(), "缺少 T09 逐例预演证据文档"
    assert evidence_path.read_text(encoding="utf-8") == expected_md

    method_text = (
        REPO_ROOT / "docs" / "design" / "emberprobe-active-capture" / "method.md"
    ).read_text(encoding="utf-8")
    skill_text = (
        REPO_ROOT / "docs" / "design" / "emberprobe-active-capture" / "SKILL.md"
    ).read_text(encoding="utf-8")

    for keyword in (
        "id_boot_gen",
        "g_terminal_latched",
        "g_fault_latched",
        "g_accepted_cmd",
        "min_required_coverage",
        "stage_timing_tolerance_s",
    ):
        assert keyword in method_text
    for keyword in ("未核实", "禁止给出可执行", "已实机通过", "recovery"):
        assert keyword in skill_text


def test_public_package_exports_and_input_validation() -> None:
    """验证包顶层导出完整且数据类严格拦截非法数值与布尔误传。"""
    for symbol in (
        "ActiveCaptureRehearsalResult",
        "ActiveCaptureReportContract",
        "ActiveCaptureReviewSheet",
        "AuthorizationEvidence",
        "FictionalCaptureScenario",
        "FirmwareReceiptEvent",
        "FirmwareSafetyContract",
        "LabSoftLimits",
        "MeasurementEvidence",
        "OrchestrationPlan",
        "OrchestrationStage",
        "WriteRequestEvent",
        "build_standard_rehearsal_suite",
        "compute_limits_digest",
        "rehearse_active_capture",
        "render_rehearsal_markdown",
        "run_standard_rehearsal_suite",
    ):
        assert hasattr(emberlab, symbol)

    with pytest.raises(ValueError):
        OrchestrationStage("excitation", 0.0, 0.0, 0.1)
    with pytest.raises(ValueError):
        WriteRequestEvent("excitation", 0, 1.0, 0.1, 1, "acknowledged")
    with pytest.raises(ValueError):
        MeasurementEvidence(coverage=1.2)
    with pytest.raises(ValueError):
        MeasurementEvidence(missing_intervals=((2.0, 1.0),))
    with pytest.raises(ValueError):
        FirmwareSafetyContract(preset_present=True, hard_max=float("nan"))
    with pytest.raises(ValueError):
        LabSoftLimits(soft_max=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AuthorizationEvidence(bound_boot_generation=-1)
    with pytest.raises(ValueError):
        FirmwareReceiptEvent(1, 1, "completed", applied_input_min=0.5, applied_input_max=0.1)
    with pytest.raises(ValueError):
        OrchestrationPlan("p", "r", "m", LabSoftLimits(), stages=(), required_channels=("",))
    with pytest.raises(ValueError):
        rehearse_active_capture("invalid")  # type: ignore[arg-type]
    assert isinstance(rehearse_active_capture(_case_by_id("CASE-01")), ActiveCaptureRehearsalResult)
