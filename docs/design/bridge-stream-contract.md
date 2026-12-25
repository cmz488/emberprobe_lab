# Bridge 增量续读跨语言契约（v0.1 T10）

对应 Issue `#11`（验收关联 `A1`、`A2`、`A5`）。本文档与 `src/emberlab/contracts/bridge_v1/` 下的共享样例共同定义 EmberProbe 与 EmberProbe Lab 之间的增量订阅、游标续读、重传去重与错误语义，供上游 JS（T11）与 Lab Python（T12）并行消费。

> **状态边界声明**：本文档显式区分**上游基线现状**（`interface_status: "baseline_48c61bce"`）与**待实现拟议接口**（`interface_status: "proposed"`）。T10 仅交付跨语言共享契约样例、校验器与离线/回环测试，不修改上游仓库、不操作真实硬件，也不代表 A1/A2/A5 实机验收已通过。上游独立订阅与增量读取在 T11 交付，Lab 有界实时数据窗口在 T12 交付。

## 1. 上游基线现状 vs 拟议扩展

核查基线：`BakeSheep/EmberProbe-MCU-Flash-Debug@48c61bceabec9080f1e44303199e3cc0ba06beb1`。

| 维度 | 基线 `48c61bce` 现状（`baseline_48c61bce`） | 拟议扩展（`proposed`，面向 T11 / T12） |
| --- | --- | --- |
| 传输与鉴权 | `POST http://127.0.0.1:<port>/v1/call`，`Bearer <token>`，单请求体上限 `64 KiB`，方法名须匹配 `^[a-z][a-zA-Z0-9.]*$` | 沿用现有传输、鉴权、工作区隔离与审计机制 |
| 协议版本与能力自省 | `protocol: 2`、`minClientProtocol: 1`；内置 `capabilities` 方法返回已注册 `methods` 列表 | 沿用 `capabilities`，由 `methods` 显式声明是否具备全部拟议实时方法 |
| 采样与历史接口 | `variables.sample`、`variables.exportCsv`、`chart.panels.list`、`chart.history.status`、`chart.history.clear`、`sampling.*`、`watch.*`；**无持续增量订阅接口** | 新增 `lab.subscribe`、`lab.pull`、`lab.history.query`、`lab.unsubscribe`（独立于 Live Watch 图表显隐与关闭） |
| 未知方法错误 | `AgentService.dispatch` 抛出 `code: "METHOD_NOT_FOUND"`（HTTP 400，`{ ok: false, error: { code, message } }`） | Lab 统一将 `METHOD_NOT_FOUND` 或 `capabilities` 缺失实时方法归类为 `capability_missing` |
| 超时语义 | 客户端传输超时返回 `BRIDGE_TIMEOUT`（`src/agent/client.js`） | 区分长轮询空批超时（`ok: true`、`poll_status: "timeout"`、游标不变）与传输超时（`BRIDGE_TIMEOUT`），两者均不得凭空伪造缺失样本数 |
| 历史清空与边界 | `chart.history.clear` 递增 `historyRevision` 并使旧视图/导出失效 | `lab.pull` 检测历史清空返回 `HISTORY_CLEARED` 或暴露新 `history_revision`，记录 `history_cleared` 边界并要求核对后重建订阅 |
| 时间戳来源 | 采样 Worker 使用 `performance.timeOrigin + performance.now()`（宿主对齐毫秒小数） | 显式标注 `clock_source`、`time_source_role` 与 `time_unit`，页级与批级严格绑定订阅声明，严禁将宿主接收时间伪装成设备采样时钟 |

## 2. 跨语言共享样例清单

共享样例位于 [src/emberlab/contracts/bridge_v1/](../../src/emberlab/contracts/bridge_v1/)，采用纯 JSON 与零依赖 Node.js CommonJS 校验器，同时随 Python 包打包分发：

| 文件 | 作用 | 消费入口 |
| --- | --- | --- |
| `manifest.json` | 声明契约版本、基线 commit、现状/拟议方法与错误码表、时钟来源与允许单位集及旧版防伪装红线 | Python `emberlab.load_bridge_contract_bundle()` / Node `require('./validate_contract.cjs').loadContractBundle()` |
| `subscription_and_pull.json` | 拟议独立订阅（同时含图表可见通道与隐藏通道、拒绝通道说明）、常规增量拉取、历史查询与独立释放 | Python `parse_bridge_subscription()` / `parse_bridge_pull_response()` |
| `retransmit_and_same_timestamp.json` | 批次 `10`、`11`、`11`（重传）、`12` 续读序列、同通道及跨通道同时间戳合法样本保留、`atomic_sync_guaranteed: false` 与同序号内容冲突反例 | Python `BridgeContinuationTracker` / Node `BridgeContinuationVerifier` |
| `errors_and_legacy.json` | 长轮询超时、传输超时、游标过期、历史清空、会话变更、容量超限及 `48c61bce` 缺失实时能力的 10 组对照用例 | Python `classify_bridge_error()` / `evaluate_bridge_capabilities()` / Node `validateContractBundle()` |
| `negative_contract_cases.json` | 游标链非法跳转、迟到重传不倒退游标、无关 `batch.cursor`、旧游标未桥接、页/批时钟与单位串用、`session_ended` 尾批提交与非法 `has_more`、`batches+timed_out` 冲突、`atomic_sync_guaranteed=true` 拒绝、样本类型错配、同页冲突、跨订阅批/错误串入及畸形错误体的 19 组双侧共享用例 | Python `validate_bridge_contract_bundle()` / Node `validateContractBundle()` |
| `validate_contract.cjs` | 零依赖 CommonJS 消费者与 CLI 校验脚本，上游 JS 可直接 `require` 或执行 `node validate_contract.cjs` | 上游 EmberProbe T11 测试复用 |

## 3. 核心契约语义

### 3.1 会话、订阅、游标链与时间来源绑定

1. 每个订阅与批次显式携带 `session_id`、`subscription_id`、`cursor` / `next_cursor`、`history_revision`、`clock_source`、`time_source_role`、`time_unit`。
2. 时钟来源、角色与允许时间单位严格绑定（见 `manifest.json`）：
   - `device_monotonic` -> `device_sampling`，允许单位 `{s, ms, us}`
   - `probe_monotonic` -> `probe_read`，允许单位 `{s, ms, us}`
   - `host_monotonic_aligned` / `host_wall` -> `host_received`，允许单位 `{ms, s}`
3. **页级与批级双层绑定**：响应页（`lab.pull.result`）与每个内层 `batch` 的 `clock_source`、`time_source_role`、`time_unit` 均须与订阅声明完全一致，任何偏差按 `CLOCK_CONTRACT_MISMATCH` 原子拒绝，绝不将宿主时间或不同单位混入订阅流。
4. **原子同步 fail-closed**：响应页与每个内层 `batch` 均须显式声明 `atomic_sync_guaranteed: false`；若断言 `true`，按 `UNSUPPORTED_ATOMIC_SYNC_CLAIM` 原子拒绝。单条样本分别保留 `timestamp`、`probe_read_at` 与 `host_received_at`。
5. **逐批游标链与序号单调性**：
   - 订阅握手必须显式声明 `independent_of_chart_ui: true`（否则按 `CHART_DEPENDENT_SUBSCRIPTION_REJECTED` fail-closed 拒绝）。
   - `requested_cursor` 必须属于本订阅已签发的游标链（初始 `initial_cursor` 及每个新批次顺序登记的 `batch.cursor`）；未知游标按 `UNKNOWN_CURSOR` 原子拒绝。
   - 非空批次响应的末批游标必须满足 `batches[-1].cursor == next_cursor`；每个新批次的 `batch.cursor` 必须尚未出现并按顺序登记进本订阅游标链（多批合并页的中间批游标同样入链，供后续重传续读）；重传批次的 `batch.cursor` 必须精确匹配原签发游标且顺序不倒退，否则按 `INVALID_BATCH_CURSOR` 原子拒绝。
   - 新批次序号须相对本订阅已接收最大序号严格连续递增（跳号按 `BATCH_SEQ_GAP` 拒绝，新批序号倒退按 `BATCH_SEQ_REGRESSION` 拒绝）；以旧游标拉取时必须先经重传批桥接至 `current_cursor` 才允许交付新批，否则按 `INVALID_CURSOR_TRANSITION` 拒绝。
   - 纯重传页（含迟到重传，例如接收 `10, 11, 11, 12` 游标至 `seq12` 后再次收到迟到批次 `10`）：计入幂等重传计数，但 `current_cursor` **严禁倒退**（继续保持 `seq12`）。

### 3.2 重传幂等、跨语言数值规范化、样本类型校验与 `poll_status` 一致性

1. **按通道 `value_type` 校验与跨语言摘要规范化**：
   - 解析 wire sample 时严格按订阅通道 `value_type` 校验真实类型：`bool` 通道仅接受布尔值；浮点通道（`float`/`float32`/`float64`/`f32`/`f64`）仅接受非布尔有限数值（拒绝 `true`/`false`）；整数通道（`int*`/`uint*`/`i*`/`u*`）拒绝布尔与小数；校验不通过原子判 `INVALID_SAMPLE_VALUE_TYPE`，同时保留原始 `Sample.value` 不做破坏性改写。
   - 幂等摘要键为 `(session_id, subscription_id, batch_seq)` 配合按通道 `value_type` 规范化的载荷摘要（排除传输时间 `received_at` / `host_received_at`）：浮点通道仅对浮点值与 `|v| <= 2^53` 的可精确往返整数归一为浮点摘要（含 `-0.0 -> 0.0`，解决 Node `JSON.stringify` 将 `24.0` 变为 `24` 的跨语言等价重传）；超出 `2^53` 的不精确整数或超大整数保留精确整数摘要 `("int", str(value))`（不调用 `float()` 防止 `OverflowError` 及 `2^53` 与 `2^53+1` 误判相等）；整数通道对精确整数及 `|v| <= 2^53` 的整值浮点归一为整数摘要。Node 侧使用 IEEE-754 `Number` 并通过 `Number.isSafeInteger` 约束整数安全范围，真实类型冲突与值篡改均判拒绝/冲突。
   - 不同会话或不同订阅可各自独立使用相同 `batch_seq`，互不共享去重状态；跨订阅响应、跨订阅内层批次与指向其他订阅/会话的错误详情均被原子拒绝（`SUBSCRIPTION_MISMATCH` / `SESSION_IDENTITY_MISMATCH`），且不改变当前订阅状态与边界。
2. 依次交付 `10`、`11`、`11`（重传）、`12` 时：第二次 `11` 仅记一次重传（`retransmit_count = 1`），不重复写入样本；批内合法的同时间戳样本全部按序保留。
3. 同页内或跨页出现同 `(session_id, subscription_id, batch_seq)` 但样本载荷不同时，整页原子拒绝并归类为 `conflict`（`BATCH_PAYLOAD_CONFLICT`），不推进游标也不污染已接受数据。
4. `poll_status`、`timed_out`、`has_more` 与 `batches` 强一致约束：
   - `batches`：要求 `timed_out = false`。
   - `timeout`：要求 `timed_out = true`、`has_more = false`、`batches = []`、`next_cursor == cursor`、`missing_sample_count = null`。
   - `session_ended`：要求 `timed_out = false`、`has_more = false`；若携带尾批（`batches` 非空），**先执行完整原子校验/去重并提交尾批再置终态 `ended`**，严禁静默丢样；若为空批则 `next_cursor == cursor`。
5. **畸形错误/能力响应 fail-closed**：`classify_bridge_error`、`evaluate_bridge_capabilities` 与 `BridgeContinuationTracker.apply_pull_envelope` 对畸形错误详情（如非法时钟角色、非整数 `missing_sample_count`）或畸形 `capabilities`（如非整数 `protocol`）一律 fail-closed 返回 `invalid_response`（`CLOCK_CONTRACT_MISMATCH` / `INVALID_ERROR_ENVELOPE` / `INVALID_CAPABILITIES_RESPONSE`），不抛出未捕获异常，也不改变当前续读状态与边界。

### 3.3 错误与拒绝分类矩阵

| 场景 | 错误码 / 状态 | 归一化分类 `outcome_kind` | 游标处理 | 缺失样本数 | 恢复要求 |
| --- | --- | --- | --- | --- | --- |
| 长轮询无新数据 | `ok: true`, `poll_status: "timeout"` | `timeout` | 保持不变 | `null`（不伪造） | 同游标安全重试 |
| 传输超时 | `BRIDGE_TIMEOUT` | `timeout` | 保持不变 | `null`（不伪造） | 同游标安全重试（幂等） |
| 游标过期 | `CURSOR_EXPIRED` | `cursor_expired` | 保持不变并失效 | `null`（除非上游可证明） | 记录断点，需重建订阅或按策略补读 |
| 历史清空 | `HISTORY_CLEARED` 或 `history_revision` 跳变 | `history_cleared` | 作废 | `null` | 记录 `history_cleared` 边界，核对后重建订阅 |
| 会话切换 | `SESSION_CHANGED` 或 `session_id` 不匹配 | `session_changed` | 作废 | `null` | 禁止静默拼接，须人工/调用方确认后重建 |
| 容量不足 | `SUBSCRIPTION_CAPACITY_EXCEEDED` | `capacity_exceeded` | 不变 | `null` | 缩减通道或释放空闲订阅，不影响既有采样 |
| 旧版缺失能力 | `METHOD_NOT_FOUND` 或 `capabilities` 缺失拟议方法 | `capability_missing` | 不适用 | `null` | 显式不可用；**禁止**用 `variables.exportCsv` / `variables.sample` 伪装实时订阅，允许离线录制回放 |
| 未知游标 / 跳号 / 序号倒退 / 非法游标转移 / 非法批游标 | `UNKNOWN_CURSOR` / `BATCH_SEQ_GAP` / `BATCH_SEQ_REGRESSION` / `INVALID_CURSOR_TRANSITION` / `INVALID_BATCH_CURSOR` | `invalid_response` | 原子拒绝不变 | `null` | 排查上游游标链或显式重建订阅，禁止盲目推进游标 |
| 页/批时钟、角色或单位不匹配 | `CLOCK_CONTRACT_MISMATCH` | `invalid_response` | 原子拒绝不变 | `null` | 拒绝混用时钟/单位，核对上游时钟契约 |
| 样本值类型与通道声明不匹配 | `INVALID_SAMPLE_VALUE_TYPE` | `invalid_response` | 原子拒绝不变 | `null` | 拒绝 bool 冒作数值或整数通道小数，核对上游通道编码 |
| 错误断言原子同步 / 依赖图表 UI | `UNSUPPORTED_ATOMIC_SYNC_CLAIM` / `CHART_DEPENDENT_SUBSCRIPTION_REJECTED` | `invalid_response` | 原子拒绝不变 | `null` | fail-closed 拒绝，要求 `atomic_sync_guaranteed: false` 且 `independent_of_chart_ui: true` |
| 跨订阅/跨会话错误或响应串入 | `SUBSCRIPTION_MISMATCH` / `SESSION_IDENTITY_MISMATCH` | `invalid_response` / `subscription_not_found` | 原子拒绝不变 | `null` | 忽略串入消息，保持当前订阅状态与边界不变 |
| 畸形错误体或 capabilities 响应 | `INVALID_ERROR_ENVELOPE` / `INVALID_CAPABILITIES_RESPONSE` | `invalid_response` | 原子拒绝不变 | `null` | fail-closed 拒绝且不抛未捕获异常，保留当前状态 |
| 同序号载荷冲突（跨页或同页） | `BATCH_PAYLOAD_CONFLICT` | `conflict` | 原子拒绝不变 | `null` | 保留原已接收数据，上报冲突并人工核查 |
| 失效后继续拉取 | `CONTINUATION_INVALIDATED` | `cursor_expired` / `session_ended` | 保持不变 | `null` | 按当前状态重建订阅或重新确认后开启新流 |

## 4. 自动化复现与下游交接

- Python 契约与回环测试：`uv run --locked pytest tests/test_bridge_contract.py`
- Node.js 跨语言消费校验：`node src/emberlab/contracts/bridge_v1/validate_contract.cjs`
- **T11 交接**：上游开发副本在实现独立订阅消费者与 `lab.*` 路由时，直接消费 `src/emberlab/contracts/bridge_v1/` 的 JSON 样例与 `validate_contract.cjs` 做双端一致性测试。
- **T12 交接**：Lab 实时有界窗口服务基于 `emberlab.bridge_contract` 的能力探测、游标续读分类与 `DataStream` 接缝实现持续拉取与滑动缓存。
