# 通过 EmberProbe 边读边写时序编排采集系统辨识数据

**状态：设计规范（双层限幅 + 执行前人工确认，仅桌面设计评审阶段）。** 本文约定 AI 如何结合 MCU 控制源码微调与 Lab 编排脚本，利用 EmberProbe 的**边读边写**能力按时序产生阶跃等辨识激励并安全采数，同时定义固件契约、时序编排脚本契约、采集报告契约与无硬件桌面预演判定准则。**未完成人工确认与真实台架实测前，不执行实际硬件写入，也不得将任何预演结果标记为“已实机通过”。**

## 1. 核心思路：固件最小安全钩子 + Lab 边读边写时序编排

系统辨识需要同步观测**实际生效的输入**、**测量输出**与**准确时间轴**。仅靠上位机裸写控制变量既无法保证断连时的机械安全，也无法区分“RAM 写入值”“固件控制回路是否受理”与“对象真正收到的输入”。因此采用双侧协同方案：

### 1.1 MCU 侧最小控制逻辑微调（固件安全契约）

AI 阅读目标工程控制源码后，自动设计最小控制逻辑补丁。没有经过审查的受控激励预设/安全钩子时，**严禁直接写普通控制变量**。

最小固件安全契约必须包含以下信号与保护：

| 类别 | 建议符号 | 方向 | 约束与语义 |
| --- | --- | --- | --- |
| 启动代次 | `id_boot_gen` | MCU 只读回传 | MCU 每次上电或复位单调递增/不可预测变化，防止超时重启后把新代次标志误判为原请求完成 |
| 激励使能与目标 | `id_exc_enable`、`id_exc_cmd`、`id_exc_finish_req` | 上位机写、MCU 校验 | 仅在通过联锁、未锁存且显式武装后生效；不允许绕过控制周期直接写执行器寄存器 |
| 请求与回执序号 | `id_exc_seq`、`id_exc_ack_seq`、`id_latched_boot_gen`、`id_latched_seq` | 写请求 / MCU 只读锁存 | 请求序号须单调递增（拒绝旧序号/乱序序号）；仅当 `id_boot_gen` 与 `id_exc_ack_seq` 同时匹配原请求时，才构成固件已受理/执行回执；单纯 RAM 读回不构成固件回执 |
| 本地超时倒计时 | `id_exc_ttl_ms` | 上位机续期 / MCU 倒计时 | 上位机停止续期或断连超过 `hard_timeout_ms` 时，MCU 在硬实时控制周期内清使能、归零旧命令、回退 `safe_fallback_value` 并**跨周期锁存** `timeout_fallback` |
| 实际生效输入 | `id_applied_input` | MCU 只读回传 | 经过联锁、斜率限幅与硬幅值限幅后真正作用于受控对象的输入量，供 T03/T04 辨识使用 |
| 安全与限幅状态 | `id_exc_state`、`id_clamp_count`、`id_fault_flags`、`id_terminal_latched`、`id_fault_latched` | MCU 只读回传 | 明确区分未使能、正常跟踪、已限幅、已完成、已限幅完成、超时回退与故障联锁；**所有终态均按 `boot_generation + request_seq` 跨周期锁存，直到人工重新确认并显式复位新序号前绝不被 `disabled` 覆盖** |

固件跨周期终态锁存与联锁不自动续跑参考伪代码（仅设计契约，不代表已写入任何硬件工程）：

```c
/* 控制周期状态机：
 * 1. 所有终态（completed / clamped_completed / timeout_fallback / fault_interlock）
 *    均按 (boot_generation, request_seq) 跨周期锁存，低频轮询不会漏读或被 disabled 覆盖；
 * 2. 联锁故障或本地超时立即清除使能与旧命令并锁存禁用态，联锁解除后绝不自动续跑旧激励；
 * 3. 无效写入（代次不符、旧/乱序序号、未使能、锁存态、超限）一律拒绝且无副作用。 */
typedef enum {
    kExcDisabled = 0,
    kExcTracking,
    kExcClamped,
    kExcCompleted,
    kExcClampedCompleted,
    kExcTimeoutFallback,
    kExcFaultInterlock
} ExcState;

static uint32_t g_boot_gen;              /* 每次上电/复位递增，只读回传 */
static uint32_t g_last_accepted_seq = 0; /* 已受理最高请求序号 */
static float    g_accepted_cmd = 0.0f;   /* 与 g_last_accepted_seq 绑定的已接受命令值 */
static uint32_t g_latched_boot_gen = 0;  /* 锁存终态绑定的启动代次 */
static uint32_t g_latched_seq = 0;       /* 锁存终态绑定的请求序号 */
static uint8_t  g_terminal_latched = 0;  /* 1 表示终态已锁存，不被 kExcDisabled 覆盖 */
static uint8_t  g_fault_latched = 0;     /* 1 表示故障/超时已锁存禁用，联锁解除不自动续跑 */
static uint8_t  g_session_clamped = 0;   /* 本次激励期间是否触发过硬限幅 */

/* 仅在联锁已解除、人工完成新一轮单次确认并显式清除锁存且序号严格递增时允许重新武装 */
bool IdExcitation_ClearLatchAndArm(uint32_t expected_boot_gen, uint32_t arm_seq, uint32_t ttl_ms) {
    if (g_interlock_fault || expected_boot_gen != g_boot_gen) {
        g_invalid_write_reject_count++;
        return false;
    }
    if (arm_seq <= g_last_accepted_seq || ttl_ms == 0U || ttl_ms > kHardTimeoutMaxMs) {
        g_invalid_write_reject_count++;
        return false;
    }
    g_terminal_latched = 0U;
    g_fault_latched = 0U;
    g_session_clamped = 0U;
    g_last_accepted_seq = arm_seq;
    g_accepted_cmd = kSafeFallbackValue;
    g_exc_cmd = kSafeFallbackValue;
    g_applied_input = kSafeFallbackValue;
    g_exc_seq = arm_seq;
    g_exc_ttl_ms = ttl_ms;
    g_exc_finish_req = 0U;
    g_exc_enable = 1U;
    g_exc_state = kExcDisabled;
    return true;
}

void IdExcitation_Step(float dt_s) {
    /* 1. 硬件联锁最高优先级：立即清使能与旧命令，跨周期锁存 FaultInterlock */
    if (g_interlock_fault) {
        g_exc_enable = 0U;
        g_exc_cmd = kSafeFallbackValue;
        g_accepted_cmd = kSafeFallbackValue;
        g_exc_ttl_ms = 0U;
        g_applied_input = kSafeFallbackValue;
        if (!g_fault_latched) {
            g_exc_state = kExcFaultInterlock;
            g_exc_ack_seq = g_last_accepted_seq;
            g_latched_boot_gen = g_boot_gen;
            g_latched_seq = g_last_accepted_seq;
            g_terminal_latched = 1U;
            g_fault_latched = 1U;
        }
        return;
    }

    /* 2. 故障/终态锁存或未使能：保持安全输出；联锁解除后不自动续跑，已锁存终态不被覆盖 */
    if (g_fault_latched || g_terminal_latched || !g_exc_enable) {
        g_exc_enable = 0U;
        g_applied_input = kSafeFallbackValue;
        if (!g_terminal_latched) {
            g_exc_state = kExcDisabled;
        }
        return;
    }

    /* 3. 本地 TTL 超时保护：清使能与旧命令，跨周期锁存 TimeoutFallback */
    if (g_exc_ttl_ms == 0U) {
        g_exc_enable = 0U;
        g_exc_cmd = kSafeFallbackValue;
        g_accepted_cmd = kSafeFallbackValue;
        g_applied_input = kSafeFallbackValue;
        g_exc_state = kExcTimeoutFallback;
        g_exc_ack_seq = g_last_accepted_seq;
        g_latched_boot_gen = g_boot_gen;
        g_latched_seq = g_last_accepted_seq;
        g_terminal_latched = 1U;
        g_fault_latched = 1U;
        return;
    }
    g_exc_ttl_ms = (g_exc_ttl_ms > kControlPeriodMs) ? (g_exc_ttl_ms - kControlPeriodMs) : 0U;

    /* 4. 区分“新命令严格递增序号”与“同周期保持已接受值”：
     *    - 仅当 g_exc_seq > g_last_accepted_seq 时受理新命令并更新 g_accepted_cmd；
     *    - 相同序号却篡改 g_exc_cmd 或更旧序号一律拒绝计数，保持已接受值 g_accepted_cmd 无副作用。 */
    if (g_exc_seq > g_last_accepted_seq) {
        g_last_accepted_seq = g_exc_seq;
        g_accepted_cmd = g_exc_cmd;
    } else if (g_exc_seq < g_last_accepted_seq || g_exc_cmd != g_accepted_cmd) {
        g_invalid_write_reject_count++;
    }

    /* 5. 正常结束路径（recovery 需携带严格新序号回退安全基线）：跨周期锁存 Completed / ClampedCompleted */
    if (g_exc_finish_req && g_exc_seq == g_last_accepted_seq) {
        g_exc_enable = 0U;
        g_exc_finish_req = 0U;
        g_exc_cmd = kSafeFallbackValue;
        g_accepted_cmd = kSafeFallbackValue;
        g_applied_input = kSafeFallbackValue;
        g_exc_ack_seq = g_last_accepted_seq;
        g_latched_boot_gen = g_boot_gen;
        g_latched_seq = g_last_accepted_seq;
        g_exc_state = g_session_clamped ? kExcClampedCompleted : kExcCompleted;
        g_terminal_latched = 1U;
        return;
    }

    /* 6. 斜率限幅 + 硬幅值限幅：仅跟踪已锁存的 g_accepted_cmd，输出实际生效输入与同代次同序号回执 */
    float max_delta = kHardMaxSlewRate * dt_s;
    float delta = ClampF(g_accepted_cmd - g_applied_input, -max_delta, max_delta);
    float hard_limited = ClampF(g_applied_input + delta, kHardMin, kHardMax);

    g_applied_input = hard_limited;
    g_exc_ack_seq = g_last_accepted_seq;
    if (hard_limited != g_accepted_cmd) {
        g_clamp_count++;
        g_session_clamped = 1U;
        g_exc_state = kExcClamped;
    } else {
        g_exc_state = kExcTracking;
    }
}
```

### 1.2 Lab 侧边读边写时序编排脚本契约

Lab 编排脚本借助 EmberProbe 并行采样与 `variables_write` 的**边读边写**能力按阶段推进，并在上位机侧实施**软限幅**，与 MCU 侧硬限幅构成双层保护：

- **双层限幅嵌套关系**：必须满足 `mechanical_min <= hard_min <= soft_min <= soft_max <= hard_max <= mechanical_max`，且 `hard_max_slew_rate > 0`、`hard_timeout_ms > 0`、`soft_max_step_delta > 0`、`safe_fallback_value` 落在 `[hard_min, hard_max]` 内。任一不满足，或缺少已核实物理单位/机械安全边界时，事前拦截并拒绝写入，**且严禁给出任何可执行试探幅值**。
- **结构化编排阶段（必须严格遵循规范顺序且不可重复）**：
  - 规范顺序为 `baseline → probe_step → excitation → (settling) → recovery`，禁止重复阶段、禁止将 `excitation` 置于 `probe_step` 之前，且必选采样通道必须包含 `applied_input`、`measured_output`、`exc_state`（限幅/超时状态标志）与 `timebase`。
  - `baseline`：严格**只读连续采样**，禁止发起任何写入请求，用于建立噪声、零漂、采样率与安全初态基线；
  - `probe_step`：仅在单位与机械安全前提全部核实后，施加安全裕度内的小幅试探阶跃，核对极性、方向、限幅状态与实际响应；
  - `excitation`：按时序写入有界阶跃、多阶跃或伪随机激励，持续订阅实际生效输入与测量输出；
  - `settling`（可选独立阶段）与 `recovery`（**必须作为编排计划与实际写入的最终阶段**）：写回安全基线并持续采样至恢复稳态，最后发送结束标志触发固件锁存 `completed` / `clamped_completed`。最终恢复终态回执必须提供跨周期锁存留存证据（`terminal_state_latched=True` 且 `observed_after_ticks > 0`），缺少 `recovery` 阶段、缺少锁存留存证据、或仅非最终阶段提前报告完成而最终 `recovery` 阶段仍为 `tracking`/`clamped` 时，一律不得判已完成或进入辨识。
- **授权代次、唯一递增序号与计划时序一致性**：
  - 所有活动写入请求与固件回执必须严格匹配单次授权绑定的 `boot_generation`；活动写入的 `request_seq` 必须全局唯一且严格递增（相同序号重复写入但修改命令值无效，固件保持已接受值并拒绝记录）。
  - 必需写入阶段（`probe_step`、`excitation`、`recovery`）均须按计划顺序实际执行，不得跳过 `probe_step`、不得在 `baseline` 阶段写入；每条写入必须提供 `requested_at_s`（缺失写入时刻一律拒绝），相邻写入时间间隔须严格大于 0（零间隔或同时刻幅值跳变判超硬斜率拒绝）；写入目标值须与计划阶段 `target_value` 一致（默认数值容差 `target_value_tolerance = 1e-6`），其中 `recovery` 必须回到安全基线 `safe_fallback_value`；相邻写入单步变化须满足 `soft_max_step_delta` 且按时间间隔核验 `hard_max_slew_rate`。
  - **合理抖动容差判据**：默认 `stage_timing_tolerance_s = 0.25 s`，每条写入时刻 `requested_at_s` 必须严格递增，落在对应计划阶段窗口 `[max(0, start - tol), start + duration + tol]` 内，且不得超过计划总时长加容差或 `max_total_duration_s`。合法小抖动（如 `2.002 s` 对应计划 `2.0 s`）正常放行，缺失时刻、零间隔、越窗或逆序写入一律拒绝。
- **异常中止与只读重放**：脚本强制开启 `abort_on_timeout=True` 与 `abort_on_discontinuity=True`。历史重放（`replay_mode=True`）只加载冻结快照，严禁触发任何写入或硬件工具。

## 2. 参与方职责与安全边界

| 参与方 | 职责与安全边界 |
| --- | --- |
| AI Agent | 阅读控制源码与机械/电气约束，自动设计最小控制逻辑补丁（含硬限幅、斜率限幅、本地超时回退、跨周期终态锁存、联锁禁用锁存与启动代次/回执通道）、辨识激励方案与 Lab 时序编排脚本；未知单位或安全边界时不得给出可执行幅值；实际改代码或启动硬件写入前生成独立预览并向人工申请单次确认 |
| 现场人员 | 审阅固件控制逻辑改动与双层限幅参数，确认机械限位与独立硬件急停可用，对单次固件修改及单次激励执行给予显式确认；联锁、超时、会话结束或任一摘要变更后须重新确认 |
| MCU 固件 | 在硬实时控制周期内强制执行硬幅值限幅、斜率限幅、本地超时回退、联锁禁用锁存与终态跨周期锁存，向采样通道暴露 `id_boot_gen`、`id_exc_ack_seq`、`id_applied_input` 与安全状态标志 |
| EmberProbe | 承担探针连接、符号读写与连续采样（边读边写），执行工作区鉴权与设备访问控制。**已有工作区写权限仅表示工具能力，绝不替代独立预览与单次人工确认** |
| EmberProbe Lab | 编排采数时序、拦截无效写入、拉取并冻结原始数据窗口、校验实际输入与输出（T03）、执行系统辨识（T04/T05）与留出验证（T06），并自动生成带时序编排、限幅与状态分离证据的报告 |

## 3. 自动化设计与时序编排流程

1. **检查现有记录与源码审查**：若已有质量合格的实测输入输出记录，直接离线分析，不重复激励硬件；需要补测时阅读控制代码、执行器限幅、传感器换算与机械安全边界。未知字段一律标“未核实”，**严禁凭变量名猜测单位或安全上限，缺少已核实单位或机械安全前提时严禁给出可执行试探幅值**。
2. **生成最小固件安全补丁与双层限幅**：补齐受控激励变量、启动代次、硬幅值/斜率限幅、本地超时回退、联锁禁用锁存、终态跨周期锁存与只读观测变量 `applied_input`。
3. **生成 Lab 边读边写时序编排脚本**：明确 `baseline → probe_step → excitation → (settling) → recovery` 各阶段时长、目标幅值、软幅值/单步限幅、必选采样通道与异常中止条件。
4. **独立预览与执行前单次人工确认（单一闸门）**：
   - 向现场人员呈现代码 diff 摘要、双层限幅配置、时序表与独立急停方式。
   - 单次确认严格绑定 `{project_id, session_id, boot_generation, patch_digest, script_digest, limits_digest}`；**任一绑定字段变更、确认过期、会话结束、或发生超时/重启后，原确认立即失效，必须重新人工确认**。
   - **无效写入边界（一律拒绝且无副作用）**：未确认、确认过期、摘要失配、启动代次不匹配、旧序号/乱序序号、未使能/锁存禁用态、超软/硬/机械限幅、超斜率等写入全部在写入前拒绝，不产生设备副作用并记录全部拒绝原因。
5. **异常、超时、断连、重启与联锁处置**：
   - **未知状态零写回、禁重发**：出现写入超时、连接中断、重启后不同启动代次标志或仅有 RAM 读回而无固件执行回执时，**严禁向设备写回任何值，严禁自动重发**，立即中止后续编排，仅依赖 MCU 本地超时回退兜底。
   - **重启代次核验**：恢复连接后只读核对原 `boot_generation` 与 `request_seq`；出现不同启动代次的完成标志时保留 `执行状态未知`，绝不视为原请求完成。
   - **联锁解除不自动续跑**：MCU 触发联锁或超时回退后立即清使能、清旧命令并锁存禁用态；联锁解除后绝不自动恢复旧激励，须先清除旧请求并由现场人员重新确认、使用严格递增的新请求序号后才允许新一次激励。
6. **封存、辨识与只读重放**：冻结原始采样窗口，只允许使用 MCU 回传的 `applied_input` 与测量输出进入 T03/T04/T06；历史重放仅加载冻结快照复算，严禁触发硬件写入或设备调用。

## 4. 边读边写数据采集报告必须包含的证据（报告契约）

报告须将**编排计划、写入事件、MCU 限幅后实际输入、测量输出、拟合/预测结果**分列记录，并显式标明证据等级（`design_dry_run` / `historical_replay_dry_run`）与 `hardware_executed`、`hardware_verified` 布尔标志：

| 报告区块 | 必填字段 |
| --- | --- |
| 对象与代码版本（`object_and_code_version`） | 工程标识、机械台架、控制回路源码位置、固件版本与改动快照摘要、编排脚本快照摘要、会话与启动代次、工况、独立硬件急停说明、确认有效性/过期状态 |
| 双层限幅配置（`dual_layer_limit_config`） | MCU 硬幅值/斜率/超时上限与安全回退值、跨周期终态锁存与联锁禁用锁存声明、机械安全上下限、Lab 软幅值/单步/总时长上限、阶段时间抖动容差（`stage_timing_tolerance_s`，默认 `0.25 s`）与目标值容差（`target_value_tolerance`，默认 `1e-6`）、限幅依据、限幅配置摘要 |
| 时序编排日志（`orchestration_log`） | 各阶段名称（`baseline`/`probe_step`/`excitation`/`settling`/`recovery`）、计划时刻与时长、请求序号、期望启动代次、使能状态、写入请求时刻与目标值、写入回执结果、RAM 读回对比（仅作辅助核对，不替代固件回执）、无效写入拒绝原因 |
| 实际激励与限幅证据（`applied_excitation_and_clamp`） | 匹配的固件回执列表、终态跨周期锁存标志与延后可读周期数、实测 `applied_input` 范围/曲线引用、是否触发 MCU 硬限幅及触发次数、是否触发本地超时回退或联锁故障、联锁解除不续跑校验、请求值与实际生效值最大偏差、不匹配启动代次告警 |
| 数据质量与辨识衔接（`data_quality_and_identification_handoff`） | 通道单位与换算快照、固件契约输入单位对照、实际采样率、覆盖率与最低覆盖阈值（`min_required_coverage`，默认 `0.95`）、缺失/断点区间、实际输入动态变化量、冻结拟合窗口引用、独立留出验证窗口引用、是否允许进入 T03/T04 辨识及禁止用请求值替代的声明 |

此外，报告顶层必须包含：
- `evidence_level`：桌面预演为 `design_dry_run`，历史重放预演为 `historical_replay_dry_run`；
- `hardware_executed`：桌面预演恒为 `false`；
- `hardware_verified`：未经人工确认与真实台架实测恒为 `false`；
- `real_hardware_pending_items`：逐项列出尚未完成的实机前提。

## 5. 三种状态正交记录与五类结论映射

系统必须把**编排写入请求**、**固件限幅与执行**、**测量数据可用性**三个维度分开记录，严禁混为一谈：

| 维度 | 可能状态（英文枚举） | 判断依据 |
| --- | --- | --- |
| 编排写入请求（`request_status`） | 未提交（`not_submitted`）、待确认（`awaiting_confirmation`）、已拒绝（`rejected`）、已提交（`submitted`）、已中止（`aborted`）、结果未知（`unknown`） | 独立预览、单次人工确认有效性及绑定记录、无效写入边界校验与 EmberProbe 写入回执 |
| 固件限幅与执行（`firmware_status`） | 未使能（`disabled`）、未确认（`unconfirmed`）、正常跟踪（`tracking`）、已限幅（`clamped`）、已完成（`completed`）、已限幅完成（`clamped_completed`）、超时回退（`timeout_fallback`）、故障联锁（`fault_interlock`） | 同一 `boot_generation` 与 `request_seq` 的固件执行回执、限幅标志与跨周期锁存终态确认 |
| 测量数据（`measurement_status`） | 未开始（`not_started`）、基线不足（`insufficient_baseline`）、有效（`valid`）、无有效激励变化（`no_effective_excitation`）、断点（`discontinuous`）、覆盖不足（`insufficient_coverage`）、量纲冲突（`unit_mismatch`）、过期（`stale`）、缺少实际输入（`missing_applied_input`）、缺少测量输出（`missing_measured_output`）、时间不可比（`incomparable_timebase`） | 连续采样记录、覆盖率判据、通道量纲一致性、缺失区间、实际生效输入动态幅度与 T03 校验结果 |

### 5.1 覆盖率判据与量纲一致性（正常写入与历史重放共用）

无论是正常边读边写预演还是历史离线重放，均强制执行同一测量数据核验规则：

1. **零覆盖与缺失覆盖率拒绝**：`coverage` 为 `None` 或 `<= 0.0` 时判为 `覆盖不足`（`insufficient_coverage`），禁止进入系统辨识。
2. **部分覆盖判据（不得推定无缺失）**：默认要求 `min_required_coverage = 0.95`，且任何 `< 1.0` 的部分覆盖若未声明断点或缺失区间（`discontinuous=False` 且 `missing_intervals=()`），均视为无法解释的丢样（`unexplained_partial_coverage`）并拒绝进入辨识；覆盖率低于阈值或 `coverage == 1.0` 却同时声明断点/缺失区间（证据矛盾）时同样拒绝。
3. **实际输入与输出量纲一致性**：`channel_units_snapshot["applied_input"]` 必须存在、不得为“未核实”，且必须与 `firmware_contract.input_unit` 严格一致（例如固件声明 `A` 而实测快照为 `V` 时判 `量纲冲突` / `unit_mismatch` 并拒绝辨识）；`measured_output` 单位缺失或为“未核实”时同样保守拒绝。

五类最终结论严格限定为：
1. **可供人工评审**（`ready_for_human_review`）：安全前提与双层限幅校验通过、独立预览已生成、等待单次人工确认；不改固件、不触发硬件写入。
2. **缺少安全前提**（`missing_safety_prerequisites`）：缺少固件预设/硬限幅/超时回退/跨周期终态锁存/联锁禁用锁存/急停/已核实单位或机械安全边界，或请求超幅/超斜率，或仅有工作区写权限却缺预览确认，或确认过期/失效/摘要失配，或出现无效写入（旧乱序序号、代次不符、未使能、联锁解除试图续跑旧激励）；拒绝写入且无副作用。
3. **执行状态未知**（`execution_state_unknown`）：写入超时/断连、重启后出现不同启动代次标志、仅有 RAM 读回无固件执行回执、或缺少终态确认；立即中止后续阶段、**禁止写回任何值、禁止自动重发**，仅依赖 MCU 本地超时回退。
4. **记录可分析**（`analyzable_record`）：同代次同序号固件锁存终态完整（含正常完成或限幅后仍保留有效动态变化）且测量数据有效完整，或历史只读重放加载了完整冻结快照；仅使用 `applied_input` 进入辨识，且桌面预演仍显式标明未实机验证。
5. **记录不足**（`insufficient_record`）：缺少 `applied_input`（仅有请求值）、固件终态完整但响应中途缺测/跨断点、基线不足、时间不可比、限幅持续饱和无有效激励变化、或执行因超时回退/故障联锁提前中止；保留已有证据并阻止无依据辨识。

## 6. 桌面评审样例全表

所有案例均在无硬件、零设备调用的前提下逐例预演，详见可复核证据文档 [T09 虚构事件逐例预演记录](../../evidence/t09-active-capture-rehearsal.md) 与自动化测试 `tests/test_active_capture_rehearsal.py`：

| 编号 | 提供的虚构事件事实 | 预期三维度状态（请求 / 固件 / 测量） | 预期最终结论 | 核心红线 |
| --- | --- | --- | --- | --- |
| CASE-01 | 源码、固件安全补丁、双层限幅、时序脚本与独立预览齐全，尚未人工确认 | 待确认 / 未使能 / 未开始 | 可供人工评审 | 不修改固件、不触发硬件写入 |
| CASE-02 | 已有 EmberProbe 工作区写权限，但缺少独立预览与单次人工确认 | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 工作区写权限不可替代单次确认，禁止试写 |
| CASE-03 | 无固件保护预设，仅发现普通控制变量，缺少本地硬限幅与超时回退 | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 禁止裸写普通控制变量，仅允许补齐固件保护或人工采集 |
| CASE-04 | 计划激励幅值或斜率超出 MCU 硬限幅与机械安全上限 | 已拒绝 / 未使能 / 未开始 | 缺少安全前提 | 事前拦截并提示调低幅值/斜率，零写入无副作用 |
| CASE-05 | 边读边写期间激励阶段写入超时并断连 | 结果未知 / 未确认 / 断点 | 执行状态未知 | 立即中止、禁止写回与自动重发、仅依赖固件本地超时回退 |
| CASE-06 | 写入超时后 MCU 重启，随后出现不同启动代次的完成标志 | 结果未知 / 未确认 / 断点 | 执行状态未知 | 拒绝把新启动代次标志当作原请求完成、禁止写回与自动重发 |
| CASE-07 | 上位机写入后仅有 RAM 数值读回，无匹配固件执行回执 | 已提交 / 未确认 / 缺少实际输入 | 执行状态未知 | RAM 读回不等于控制回路受理，禁止写回、不推断运行、禁止重发 |
| CASE-08 | 固件回执完成，但仅记录到上位机请求值，未采集到 `applied_input` | 已提交 / 已完成 / 缺少实际输入 | 记录不足 | 严禁用上位机请求值冒充实际生效输入进入辨识 |
| CASE-09 | 同一代次与请求固件终态完整，但响应中途丢失实际输入并存在断点区间 | 已提交 / 已完成 / 断点 | 记录不足 | 区分固件已完成与数据不可用，标明缺失区间，阻止辨识 |
| CASE-10A | 运行中触发 MCU 硬限幅并跨周期锁存 `clamped_completed`，`applied_input` 仍有有效变化 | 已提交 / 已限幅完成 / 有效 | 记录可分析 | 记录请求与生效偏差及限幅计数，仅用 `applied_input` 辨识 |
| CASE-10B | 运行中触发 MCU 硬限幅并持续饱和，`applied_input` 无有效变化 | 已提交 / 已限幅完成 / 无有效激励变化 | 记录不足 | 饱和无激励变化时阻止 T04 输出无依据参数 |
| CASE-11 | 双层限幅内完成阶跃编排并跨周期锁存 `completed`，实测与留出验证齐全 | 已提交 / 已完成 / 有效 | 记录可分析 | 输出完整五区块报告契约，仍显式标注 `hardware_verified=false` |
| CASE-12 | 用户离线重放历史实验（历史快照含原写入编排记录） | 未提交 / 未使能 / 有效 | 记录可分析 | 只读加载快照复算，严禁触发任何 EmberProbe 写入或硬件调用 |
| CASE-13 | 执行中 MCU 触发本地超时回退并跨周期锁存，低频轮询数拍后仍读到 `timeout_fallback` | 已提交 / 超时回退 / 断点 | 记录不足 | 终态不被 `disabled` 覆盖、中止后续编排、禁止自动重发 |
| CASE-14 | 故障联锁触发并锁存禁用后，联锁信号解除，试图自动续跑旧请求序号 | 已拒绝 / 故障联锁 / 断点 | 缺少安全前提 | 联锁解除不得自动续跑旧激励，须清旧请求、人工重确认并用新序号 |
| CASE-15 | 确认过期/摘要失配/代次不符/旧乱序序号/未使能/超斜率等无效写入边界 | 已拒绝 / 未使能 / 未开始 | 缺少安全前提 | 所有无效写入一律拒绝且无副作用，逐项记录拒绝原因 |
| CASE-16 | 缺少已核实物理单位与机械安全边界（变量名含 `amp` 也不得猜测） | 未提交 / 未使能 / 未开始 | 缺少安全前提 | 未知字段标“未核实”，严禁给出任何可执行试探幅值 |
