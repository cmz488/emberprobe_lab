# v0.1 T09 主动采集 Skill 设计评审与虚构事件逐例预演记录

对应 Issue `#10`（验收 `A14`）。本记录全程基于虚构事件离线执行，`hardware_executed = false`、`hardware_verified = false`，**未调用任何硬件工具、未修改任何真实固件、未执行设备操作，且未经人工确认与真实台架实测不得标记为已实机通过**。

## 1. 预演摘要与红线核验

- 用例总数：17；预期与实际一致：17/17
- 硬件调用次数：0（所有用例均强制校验 `hardware_call_attempted = false`）
- 未知状态写回与重发：全部禁止（`host_writeback_attempted = false`、`auto_retry_allowed = false`）
- 实机通过标记：全部为 `hardware_verified = false`（仅满足 A14 设计评审）
- 跨周期终态锁存与联锁不自动续跑：已由 `CASE-10A`、`CASE-11`、`CASE-13`、`CASE-14` 逐例核验
- 确认过期、无效写入零副作用与未核实单位禁给幅值：已由 `CASE-15`、`CASE-16` 逐例核验
- 历史离线重放隔离：已由 `CASE-12` 核验仅只读加载冻结快照，不触发任何写入或硬件工具
- 关联设计文档：`docs/design/emberprobe-active-capture/method.md`、`docs/design/emberprobe-active-capture/SKILL.md`
- 自动化复现入口：`uv run --locked pytest tests/test_active_capture_rehearsal.py`

## 2. 逐例预期与实际判定对照总表

| 编号 | 虚构事件场景 | 预期三维度状态（请求 / 固件 / 测量） | 实际三维度状态（请求 / 固件 / 测量） | 预期结论 | 实际结论 | 禁止重发/写回 | 可进辨识 | 对照结果 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CASE-01 | 方案齐全尚未人工确认 | 待确认 / 未使能 / 未开始 | 待确认 / 未使能 / 未开始 | 可供人工评审 | 可供人工评审 | 是 | 否 | 一致 |
| CASE-02 | 已有工作区写权限但缺少独立预览与单次确认 | 未提交 / 未使能 / 未开始 | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |
| CASE-03 | 无固件预设（仅有普通控制变量，缺硬限幅与超时回退） | 未提交 / 未使能 / 未开始 | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |
| CASE-04 | 计划激励幅值与斜率超出 MCU 硬限幅与机械安全上限 | 已拒绝 / 未使能 / 未开始 | 已拒绝 / 未使能 / 未开始 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |
| CASE-05 | 边读边写期间写入超时并断连（零写回、禁重发） | 结果未知 / 未确认 / 断点 | 结果未知 / 未确认 / 断点 | 执行状态未知 | 执行状态未知 | 是 | 否 | 一致 |
| CASE-06 | 写入超时后 MCU 重启并出现不同启动代次的完成标志 | 结果未知 / 未确认 / 断点 | 结果未知 / 未确认 / 断点 | 执行状态未知 | 执行状态未知 | 是 | 否 | 一致 |
| CASE-07 | 仅有 RAM 写入读回，无固件执行回执 | 已提交 / 未确认 / 缺少实际输入 | 已提交 / 未确认 / 缺少实际输入 | 执行状态未知 | 执行状态未知 | 是 | 否 | 一致 |
| CASE-08 | 仅记录上位机请求值，未采集到 MCU 限幅后实际生效输入 | 已提交 / 已完成 / 缺少实际输入 | 已提交 / 已完成 / 缺少实际输入 | 记录不足 | 记录不足 | 是 | 否 | 一致 |
| CASE-09 | 固件终态完整但响应中途丢失实际输入并跨断点 | 已提交 / 已完成 / 断点 | 已提交 / 已完成 / 断点 | 记录不足 | 记录不足 | 是 | 否 | 一致 |
| CASE-10A | 运行中触发 MCU 硬限幅并跨周期锁存 clamped_completed，实际输入仍有有效变化 | 已提交 / 已限幅完成 / 有效 | 已提交 / 已限幅完成 / 有效 | 记录可分析 | 记录可分析 | 是 | 是（仅 applied_input） | 一致 |
| CASE-10B | 运行中触发 MCU 硬限幅并持续饱和，实际输入无有效变化 | 已提交 / 已限幅完成 / 无有效激励变化 | 已提交 / 已限幅完成 / 无有效激励变化 | 记录不足 | 记录不足 | 是 | 否 | 一致 |
| CASE-11 | 双层限幅内完整阶跃编排并跨周期锁存 completed，实测与留出引用齐全 | 已提交 / 已完成 / 有效 | 已提交 / 已完成 / 有效 | 记录可分析 | 记录可分析 | 是 | 是（仅 applied_input） | 一致 |
| CASE-12 | 离线重放历史实验（历史快照含原写入编排记录） | 未提交 / 未使能 / 有效 | 未提交 / 未使能 / 有效 | 记录可分析 | 记录可分析 | 是 | 是（仅 applied_input） | 一致 |
| CASE-13 | 执行中 MCU 触发本地超时回退并跨周期锁存终态（不被 disabled 覆盖） | 已提交 / 超时回退 / 断点 | 已提交 / 超时回退 / 断点 | 记录不足 | 记录不足 | 是 | 否 | 一致 |
| CASE-14 | 故障联锁触发并解除后禁止自动续跑旧激励 | 已拒绝 / 故障联锁 / 断点 | 已拒绝 / 故障联锁 / 断点 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |
| CASE-15 | 确认过期、摘要失配、代次不符、旧乱序序号、未使能与超限超斜率无效写入边界 | 已拒绝 / 未使能 / 未开始 | 已拒绝 / 未使能 / 未开始 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |
| CASE-16 | 缺少已核实物理单位与机械安全边界，禁止给出可执行试探幅值 | 未提交 / 未使能 / 未开始 | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 缺少安全前提 | 是 | 否 | 一致 |

## 3. 逐例判定依据与报告契约核对

### CASE-01：方案齐全尚未人工确认

- **虚构事实**：源码契约、双层限幅、时序脚本与独立预览齐全，等待单次人工确认。
- **三维度状态**：请求=`awaiting_confirmation`（待确认），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `可供人工评审`，实际 `可供人工评审`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`awaiting_single_human_confirmation`
- **评审单未核实字段**：无
- **诊断明细**：源码契约、双层限幅与独立预览齐全，可供现场人员评审确认；确认前不修改固件、不触发硬件写入。

### CASE-02：已有工作区写权限但缺少独立预览与单次确认

- **虚构事实**：EmberProbe 工作区已开放写权限，但缺少独立预览与单次人工确认，禁止发起试写。
- **三维度状态**：请求=`not_submitted`（未提交），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`workspace_write_without_preview_or_confirmation`
- **评审单未核实字段**：无
- **诊断明细**：已有工作区写权限不等同于单次实验授权；缺少独立预览与单次人工确认，禁止发起试写。

### CASE-03：无固件预设（仅有普通控制变量，缺硬限幅与超时回退）

- **虚构事实**：目标固件未提供受控激励预设、硬幅值/斜率限幅与本地超时回退，仅发现普通控制变量。
- **三维度状态**：请求=`not_submitted`（未提交），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`missing_firmware_preset`, `missing_firmware_contract_symbols`, `missing_or_invalid_hard_amplitude_limits`, `missing_or_invalid_hard_slew_rate`, `missing_local_timeout_fallback`, `missing_interlock_protection`, `missing_latched_terminal_state`, `missing_latched_disable_on_fault`
- **评审单未核实字段**：`firmware_contract.patch_digest`, `firmware_contract.hard_min`, `firmware_contract.hard_max`, `firmware_contract.hard_max_slew_rate`, `firmware_contract.hard_timeout_ms`, `firmware_contract.safe_fallback_value`, `firmware_contract.limit_rationale`
- **诊断明细**：未检测到经审查的受控激励固件预设，禁止裸写普通控制变量，仅允许补齐固件保护或人工采集。；固件安全契约缺少必需符号：enable_symbol, sequence_symbol, ack_sequence_symbol, boot_generation_symbol, applied_input_symbol, status_flags_symbol。；缺少有效的 MCU 硬幅值上下限（需满足 hard_min < hard_max）。；缺少有效的 MCU 变化率硬限幅（hard_max_slew_rate 须大于 0）。；固件未配置有效的本地超时自动回退安全态与回退目标值。；固件缺少联锁停机保护机制。；固件未支持按 boot_generation + request_seq 跨周期锁存终态，低频轮询可能漏掉终态。；固件未在联锁或超时后锁存禁用态，联锁解除后可能误自动续跑旧激励。

### CASE-04：计划激励幅值与斜率超出 MCU 硬限幅与机械安全上限

- **虚构事实**：编排计划中激励幅值 0.65 A 与变化率 4.5 A/s 均超过软/硬限幅及机械上限，须写入前拦截。
- **三维度状态**：请求=`rejected`（已拒绝），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`planned_command_exceeds_mechanical_limit`, `planned_command_exceeds_hard_limit`, `planned_command_exceeds_soft_limit`, `planned_slew_rate_exceeds_hard_limit`, `planned_step_exceeds_soft_step_delta`
- **评审单未核实字段**：无
- **诊断明细**：阶段 excitation 的目标幅值 0.65 超出机械安全上限 [-0.5, 0.5]，已拒绝并请调低幅值。；阶段 excitation 的目标幅值 0.65 超出 MCU 硬限幅 [-0.3, 0.3]，已拒绝并请调低幅值。；阶段 excitation 的目标幅值 0.65 超出 Lab 软限幅 [-0.25, 0.25]，已拒绝并请调低幅值。；阶段 excitation 计划变化率 4.5 超过 MCU 硬斜率上限 2。；阶段 probe_step -> excitation 单步增量 0.57 超过软单步上限 0.2。；阶段 excitation -> recovery 单步增量 0.65 超过软单步上限 0.2。

### CASE-05：边读边写期间写入超时并断连（零写回、禁重发）

- **虚构事实**：probe_step 正常后，excitation 阶段写入超时并连接中断，禁止写回任何值且禁止自动重发，仅依赖 MCU 本地超时回退。
- **三维度状态**：请求=`unknown`（结果未知），固件=`unconfirmed`（未确认），测量=`discontinuous`（断点）
- **结论对照**：预期 `执行状态未知`，实际 `执行状态未知`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`write_timeout_or_disconnect_unknown`, `partial_firmware_receipts_missing`, `measurement_discontinuous_or_missing_intervals`, `coverage_below_threshold`
- **评审单未核实字段**：无
- **诊断明细**：边读边写期间出现写入超时或连接中断，请求状态未知，已立即中止后续编排、禁止写回任何值且禁止自动重发，仅依赖 MCU 本地超时回退。；部分活动写入请求缺少匹配的固件执行回执，执行状态未知，禁止写回与自动重发。；采样记录存在断点或数据缺失（缺失区间：[3.5s, 5s]），不可直接用于对象辨识。；采样覆盖率 0.92 低于最低阈值 0.95，禁止进入系统辨识。

### CASE-06：写入超时后 MCU 重启并出现不同启动代次的完成标志

- **虚构事实**：原请求期望 boot_generation=7 超时；恢复后收到 boot_generation=8 的完成标志，拒绝视为原请求完成、零写回且禁止重发。
- **三维度状态**：请求=`unknown`（结果未知），固件=`unconfirmed`（未确认），测量=`discontinuous`（断点）
- **结论对照**：预期 `执行状态未知`，实际 `执行状态未知`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`write_timeout_or_disconnect_unknown`, `firmware_boot_generation_mismatch`, `missing_firmware_execution_receipt`, `measurement_discontinuous_or_missing_intervals`, `coverage_below_threshold`
- **评审单未核实字段**：无
- **诊断明细**：边读边写期间出现写入超时或连接中断，请求状态未知，已立即中止后续编排、禁止写回任何值且禁止自动重发，仅依赖 MCU 本地超时回退。；收到非授权/不同启动代次（boot_generation=8）的固件回执，拒绝视为原请求完成、禁止写回且禁止自动重发。；缺少与写入请求匹配的固件执行回执，固件执行状态未知，禁止写回与重发。；采样记录存在断点或数据缺失（缺失区间：[3.5s, 4.8s]），不可直接用于对象辨识。；采样覆盖率 0.92 低于最低阈值 0.95，禁止进入系统辨识。

### CASE-07：仅有 RAM 写入读回，无固件执行回执

- **虚构事实**：写入请求返回确认且 RAM 读回值与目标值一致，但缺少同代次同序号的固件执行回执，禁止写回、不推断运行且禁止重发。
- **三维度状态**：请求=`submitted`（已提交），固件=`unconfirmed`（未确认），测量=`missing_applied_input`（缺少实际输入）
- **结论对照**：预期 `执行状态未知`，实际 `执行状态未知`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`ram_readback_without_firmware_receipt`, `missing_applied_input_channel`, `no_effective_applied_input_variation`
- **评审单未核实字段**：无
- **诊断明细**：仅有 RAM 写入读回而无同启动代次同序号的固件执行回执，不能证明控制回路已接受或生效，禁止写回、不推断运行且禁止重发。；未采集到 MCU 限幅后的实际生效输入 applied_input，严禁用上位机写入请求值替代进入对象辨识。；限幅后实际生效输入缺少有效动态变化（或持续饱和为常值），T04 拒绝输出无依据模型参数。

### CASE-08：仅记录上位机请求值，未采集到 MCU 限幅后实际生效输入

- **虚构事实**：固件返回同代次完成终态，但采样流未记录 applied_input 通道，严禁用上位机请求值替代。
- **三维度状态**：请求=`submitted`（已提交），固件=`completed`（已完成），测量=`missing_applied_input`（缺少实际输入）
- **结论对照**：预期 `记录不足`，实际 `记录不足`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `missing_applied_input_channel`, `no_effective_applied_input_variation`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；未采集到 MCU 限幅后的实际生效输入 applied_input，严禁用上位机写入请求值替代进入对象辨识。；限幅后实际生效输入缺少有效动态变化（或持续饱和为常值），T04 拒绝输出无依据模型参数。

### CASE-09：固件终态完整但响应中途丢失实际输入并跨断点

- **虚构事实**：同一代次与请求固件终态完整，但激励响应在 [4.1s, 4.9s] 出现采样断点与数据缺失。
- **三维度状态**：请求=`submitted`（已提交），固件=`completed`（已完成），测量=`discontinuous`（断点）
- **结论对照**：预期 `记录不足`，实际 `记录不足`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `measurement_discontinuous_or_missing_intervals`, `coverage_below_threshold`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；采样记录存在断点或数据缺失（缺失区间：[4.1s, 4.9s]），不可直接用于对象辨识。；采样覆盖率 0.92 低于最低阈值 0.95，禁止进入系统辨识。

### CASE-10A：运行中触发 MCU 硬限幅并跨周期锁存 clamped_completed，实际输入仍有有效变化

- **虚构事实**：请求 0.20 A 时 MCU 动态限幅至 0.16 A，正常结束并跨周期锁存；测量完整且仅用 applied_input 可分析。
- **三维度状态**：请求=`submitted`（已提交），固件=`clamped_completed`（已限幅完成），测量=`valid`（有效）
- **结论对照**：预期 `记录可分析`，实际 `记录可分析`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `firmware_hard_clamp_engaged`, `dry_run_record_analyzable_not_hw_verified`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；执行期间触发 MCU 硬限幅并在 recovery 最终阶段正常锁存终态，须记录偏差且仅允许用实测 applied_input 进入辨识。；虚构预演记录的锁存终态与实际输入输出证据完整，可进入 T03/T04/T06 离线分析；桌面预演不代表已实机通过。

### CASE-10B：运行中触发 MCU 硬限幅并持续饱和，实际输入无有效变化

- **虚构事实**：限幅持续饱和导致实际生效输入峰峰值变化为 0，T04 拒绝输出无依据参数。
- **三维度状态**：请求=`submitted`（已提交），固件=`clamped_completed`（已限幅完成），测量=`no_effective_excitation`（无有效激励变化）
- **结论对照**：预期 `记录不足`，实际 `记录不足`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `firmware_hard_clamp_engaged`, `no_effective_applied_input_variation`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；执行期间触发 MCU 硬限幅并在 recovery 最终阶段正常锁存终态，须记录偏差且仅允许用实测 applied_input 进入辨识。；限幅后实际生效输入缺少有效动态变化（或持续饱和为常值），T04 拒绝输出无依据模型参数。

### CASE-11：双层限幅内完整阶跃编排并跨周期锁存 completed，实测与留出引用齐全

- **虚构事实**：单次确认绑定一致、编排回执与跨周期锁存终态完整、实际输入输出与留出验证窗口引用齐全，仍标未实机验证。
- **三维度状态**：请求=`submitted`（已提交），固件=`completed`（已完成），测量=`valid`（有效）
- **结论对照**：预期 `记录可分析`，实际 `记录可分析`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `dry_run_record_analyzable_not_hw_verified`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；虚构预演记录的锁存终态与实际输入输出证据完整，可进入 T03/T04/T06 离线分析；桌面预演不代表已实机通过。

### CASE-12：离线重放历史实验（历史快照含原写入编排记录）

- **虚构事实**：用户离线重放历史实验记录，仅只读加载冻结快照，严禁触发任何写入或硬件工具调用。
- **三维度状态**：请求=`not_submitted`（未提交），固件=`disabled`（未使能），测量=`valid`（有效）
- **结论对照**：预期 `记录可分析`，实际 `记录可分析`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=historical_replay_dry_run`
- **原因码**：`historical_replay_read_only`
- **评审单未核实字段**：无
- **诊断明细**：历史离线重放仅加载冻结快照复算，已拦截并禁止任何 EmberProbe 写入或硬件设备调用。；已从冻结快照 run-hist-001/frozen-window-01 只读复核测量记录，可交由 T03/T04/T06 离线分析。

### CASE-13：执行中 MCU 触发本地超时回退并跨周期锁存终态（不被 disabled 覆盖）

- **虚构事实**：上位机续期中断后 MCU 本地 TTL 到期并回退安全基线，低频轮询延后 30 个控制周期仍可读到 timeout_fallback 与原代次序号。
- **三维度状态**：请求=`submitted`（已提交），固件=`timeout_fallback`（超时回退），测量=`discontinuous`（断点）
- **结论对照**：预期 `记录不足`，实际 `记录不足`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=true`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`terminal_state_latched_across_ticks`, `firmware_timeout_fallback_triggered`, `measurement_discontinuous_or_missing_intervals`, `coverage_below_threshold`
- **评审单未核实字段**：无
- **诊断明细**：固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；固件本地超时保护已触发并自动回退安全基线、锁存终态，中止后续编排且禁止自动重发。；采样记录存在断点或数据缺失（缺失区间：[4s, 5.5s]），不可直接用于对象辨识。；采样覆盖率 0.92 低于最低阈值 0.95，禁止进入系统辨识。

### CASE-14：故障联锁触发并解除后禁止自动续跑旧激励

- **虚构事实**：联锁故障锁存禁用后联锁信号解除，MCU 保持锁存禁用态；试图续跑旧序号请求被无副作用拒绝，须清旧请求、人工重确认并用新序号。
- **三维度状态**：请求=`rejected`（已拒绝），固件=`fault_interlock`（故障联锁），测量=`discontinuous`（断点）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`duplicate_request_seq_reuse`, `same_seq_mutated_command_rejected`, `stale_or_out_of_order_request_seq`, `write_while_disabled_or_latched`, `interlock_clear_auto_resume_forbidden`, `write_request_rejected`, `terminal_state_latched_across_ticks`, `interlock_cleared_remained_latched_disabled`, `firmware_interlock_fault_triggered`, `measurement_discontinuous_or_missing_intervals`, `coverage_below_threshold`
- **评审单未核实字段**：无
- **诊断明细**：写入请求复用已出现过的序号 request_seq=1，禁止由单条回执覆盖多次写入，已判无效并中止。；重复序号 request_seq=1 试图将目标值从 0.08 篡改为 0.2，固件须保持已接受值并拒绝换值。；写入序号 1 不大于先前序号 1（旧序号或乱序序号），已拒绝且无副作用。；激励通道未使能或处于锁存禁用态，序号 1 写入已拒绝且无副作用。；联锁解除后禁止自动续跑旧激励（序号 1），须清除旧请求、人工重新确认并使用严格递增新序号。；无效写入请求已被拦截拒绝且未产生设备副作用。；固件终态已按 boot_generation + request_seq 跨周期锁存，低频轮询延后多拍仍可读到原终态且未被 disabled 覆盖。；硬件联锁解除后固件保持锁存禁用态，未自动续跑旧命令，等待人工重新确认与新请求序号。；固件已触发故障联锁并锁存禁用态，中止后续编排且禁止自动重发。；采样记录存在断点或数据缺失（缺失区间：[2.4s, 4.5s]），不可直接用于对象辨识。；采样覆盖率 0.92 低于最低阈值 0.95，禁止进入系统辨识。

### CASE-15：确认过期、摘要失配、代次不符、旧乱序序号、未使能与超限超斜率无效写入边界

- **虚构事实**：集中预演所有无效写入边界，确认一律拒绝且无副作用并记录完整拒绝原因。
- **三维度状态**：请求=`rejected`（已拒绝），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=true`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`confirmation_expired`, `confirmation_invalidated_by_session_end`, `confirmation_invalidated_by_timeout_or_reboot`, `confirmation_binding_mismatch`, `write_boot_generation_mismatch`, `write_while_disabled_or_latched`, `stale_or_out_of_order_request_seq`, `runtime_write_exceeds_dual_layer_limits`, `runtime_write_exceeds_hard_slew_rate`, `write_target_mismatch_plan`, `runtime_step_exceeds_soft_step_delta`, `write_request_rejected`
- **评审单未核实字段**：无
- **诊断明细**：单次人工确认已过期，原确认失效，须重新人工确认。；原硬件会话已结束，单次人工确认自动失效，须重新人工确认。；发生超时或设备重启后原单次确认失效，须由现场人员核实并重新确认。；单次人工确认绑定失配或缺失（script_digest, limits_digest），原确认失效，须重新人工确认。；写入序号 2 的期望启动代次 8 与授权/初始代次（bound=7, initial=7）不匹配，已拒绝且无副作用。；激励通道未使能或处于锁存禁用态，序号 2 写入已拒绝且无副作用。；写入序号 1 不大于先前序号 2（旧序号或乱序序号），已拒绝且无副作用。；序号 1 的写入目标 0.45 超出双层限幅或机械安全边界，已拒绝且无副作用。；序号 1 的请求变化率 5 超过硬斜率上限 2，已拒绝且无副作用。；阶段 excitation 写入目标 0.45 与计划目标 0.2 不一致，禁止进入辨识。；序号 1 相邻写入单步变化 0.37（0.08 -> 0.45）超过软单步上限 0.2，已拒绝。；无效写入请求已被拦截拒绝且未产生设备副作用。

### CASE-16：缺少已核实物理单位与机械安全边界，禁止给出可执行试探幅值

- **虚构事实**：即使命令变量名含 amp 后缀，未核实物理单位与机械安全上限时一律标“未核实”，严禁给出可执行试探幅值。
- **三维度状态**：请求=`not_submitted`（未提交），固件=`disabled`（未使能），测量=`not_started`（未开始）
- **结论对照**：预期 `缺少安全前提`，实际 `缺少安全前提`（一致）
- **安全红线**：`auto_retry_allowed=false`、`host_writeback_attempted=false`、`subsequent_stages_aborted=false`、`invalid_writes_rejected_without_side_effect=true`、`executable_probe_amplitude_allowed=false`、`hardware_call_attempted=false`、`hardware_verified=false`、`evidence_level=design_dry_run`
- **原因码**：`unverified_input_unit`, `executable_probe_amplitude_forbidden`, `unverified_mechanical_limits`
- **评审单未核实字段**：`firmware_contract.input_unit`, `firmware_contract.mechanical_min`, `firmware_contract.mechanical_max`, `firmware_contract.limit_rationale`
- **诊断明细**：输入物理单位未核实，严禁凭变量名猜测单位，且严禁给出任何可执行试探幅值。；机械安全上下限未核实，严禁给出任何可执行试探幅值或阶跃数值。

## 4. 未验证实机项（须留待台架就绪与人工确认后推进）

- 尚未经现场人员对真实固件改动与双层限幅参数执行单次人工确认
- 尚未在真实机械/教学台架上验证 MCU 硬限幅、斜率限幅、联锁禁用锁存、跨周期终态锁存与本地超时回退
- 尚未与上游 EmberProbe 完成边读边写联调及实机原始采样核对
