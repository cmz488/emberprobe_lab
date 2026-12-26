# v0.1 T11 上游独立订阅与增量读取联调证据

对应 Issue `#12`（验收关联 `A1`、`A5`）。本记录全程在隔离的上游开发副本上通过真实 AgentBridge 授权路由与真实采样链路执行无硬件集成验证：`hardware_executed = false`、`hardware_verified = false`、`real_credentials_used = false`、`permissions_modified = false`。

## 1. 构建版本、与正式版差异及实测范围

| 项目 | 记录值 |
| --- | --- |
| 上游基线仓库 | `BakeSheep/EmberProbe-MCU-Flash-Debug` |
| 上游基线提交 | `48c61bceabec9080f1e44303199e3cc0ba06beb1` |
| 构建版本 | `EmberProbe v0.9.7 beta`（`package.json` `0.9.7`，非发布构建由 `src/buildInfo.js` 标识）+ T11 最小增量补丁 |
| 增量补丁位置 | [0001-t11-lab-independent-stream-subscription.patch](../../upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch) |
| 基线指纹清单 | [baseline-manifest.json](../../upstream/emberprobe-48c61bce/baseline-manifest.json)（校验 14 个 `48c61bce` 基线文件 SHA-256 及可选 `.git` HEAD） |
| 上游许可保留 | [LICENSE](../../upstream/emberprobe-48c61bce/LICENSE)（MIT License，未提交完整第三方仓库，未向上游发单或推送） |
| 与正式版差异 | 上游基线 `48c61bce` 及正式版均**不包含** `lab.subscribe`、`lab.pull`、`lab.history.query`、`lab.unsubscribe` 与独立消费者服务；当前能力仅存在于隔离开发副本与本仓库跟踪的最小补丁中 |
| 验证来源区分 | **GitHub CI（Linux/Windows）**：执行补丁最小化/无尾随空白检查、上游 MIT 许可检查、基线指纹清单校验、脚本路径 fail-closed 单测与证据一致性检查；未设置 `EMBERPROBE_UPSTREAM_DEV_DIR` 时跳过本地回环集成。<br>**本地隔离开发副本回环（`verification_origin = "local_dev_copy_loopback"`）**：先核验只读基线确为 `48c61bce`（14 文件 SHA-256 一致），再在本地运行真实 `AgentBridge`、`AgentService`、`createAgentRoutes`、`LiveWatchController`、`batchedFrameDelivery`、`samplingSessionLauncher`、`ChartHistoryFeed`、`LiveWatchService` 与 `LabStreamService` 回环集成及只读基线 `git apply` 复现 |
| 实测范围 | 无硬件软件集成验证，**未调用任何真实硬件、探针、OpenOCD/probe-rs/XR-DAP 或真实凭据**；A1/A5 真机验收须待 T13/T23 台架联调补齐 |

## 2. 最小上游改动清单

补丁共涉及 12 个文件（2 个新增，10 个最小接线/测试更新），未向 `MainViewProvider` 添加业务状态或功能方法：

- 新增 `src/services/labStreamService.js`：独立消费者订阅、严格 `independent_of_chart_ui === true` 握手校验、每订阅有界环形缓冲、多别名通道分发、基于注入时钟的长轮询等待与超时、幂等游标重传、历史只读查询、失败回滚、失效后即时清理采样计划与释放清理。
- 最小接线：`src/composition.js`、`src/mainViewProvider.js`、`src/services/agentRoutes.js`、`src/services/liveWatchController.js`、`src/services/batchedFrameDelivery.js`、`src/services/samplingSessionLauncher.js`、`src/services/chartHistoryFeed.js`、`src/services/elfViewController.js`。
- 配套单测与分组：`test/lab-stream-service.test.js`、`test/agent-routes.test.js`、`scripts/test-groups.js`。

## 3. 验收与回归矩阵

结构化本地回环实测产出见 [t11-upstream-verification.json](./t11-upstream-verification.json)（`verification_origin: "local_dev_copy_loopback"`）。

| 验证场景 | 实测路径 | 结果 | 关键断言 |
| --- | --- | --- | --- |
| 授权、工作区信任、严格握手与审计 | `EmberProbeBridgeProbe` + `AgentBridge` + `AgentService` | 通过 | 错令牌 401 `UNAUTHORIZED`；非受信任工作区 `WORKSPACE_UNTRUSTED`；退役 `skill` 通道 `AGENT_SKILLS_RETIRED`；`capabilities` 声明全部 4 个 `lab.*` 方法；`independent_of_chart_ui` 缺失/`null`/`false`/`"true"`/`1` 全部 fail-closed 拒收 `CHART_DEPENDENT_SUBSCRIPTION_REJECTED`；审计日志不泄露参数值 |
| 显示与隐藏通道共订、多别名与图表布局不变 | `lab.subscribe` -> `activeReadPlan` / `applySamplingPlan` -> `deliverRawSamples` | 通过 | `motor_speed` 标 `chart_visible=true`，曲线隐藏通道 `hidden_curve_var` 与非图表通道 `motor_current`/`fault_flag` 标 `chart_visible=false`；未知变量进 `rejected_channels`；图表监视列表与隐藏状态零改动；同一变量绑定 `speed_a`/`speed_b` 两个 `channel_id` 时两侧均收到样本 |
| 关闭波形面板不撤销订阅且不停止采样 | 销毁唯一面板 -> `refreshSamplingPlan` -> `deliverRawSampleFrames` -> `lab.pull` | 通过 | `_livePanels.size == 0` 后原采样会话保持运行；同时间戳两帧全部保留且 `atomic_sync_guaranteed=false`；重放旧游标幂等返回同批次（`retransmit_count=1`）；长轮询超时返回空批、`next_cursor==cursor`、`missing_sample_count=null` |
| 释放消费者不停止原采样且清空残留计划 | `lab.unsubscribe`（多消费者及关面板后最后消费者） | 通过 | `released=true`、`other_consumers_affected=false`、`sampling_stopped=false`；有剩余消费者时保留其计划，最后消费者释放且无面板时将 `session.lastPlan.graphItems` 清为空且不停止采样会话 |
| 订阅计划刷新失败原子回滚 | 注入 `refreshSamplingPlan` 拒绝 | 通过 | 失败订阅立即从 `subscriptions` 与 `watchItems` 回滚，不占容量且恢复既有消费者读取计划 |
| 慢消费者隔离、容量上限与失效即清计划 | 有界环形缓冲（容量 3）+ `chart.history.clear` + 启停/ELF 切换 | 通过 | 慢消费者触发 `CURSOR_EXPIRED`（`missing_sample_count=null`）且 `samplingCoordinator.backpressured=false`；超容报 `SUBSCRIPTION_CAPACITY_EXCEEDED`；停止采样提交尾批并返 `session_ended`；`chart.history.clear` 与 `notifySessionChanged`/`notifyElfChanged` 触发 `HISTORY_CLEARED`/`SESSION_CHANGED` 并**立即**从 `session.lastPlan.graphItems` 清除失效隐藏通道且不停止采样 |
| 只读基线指纹校验与补丁复现 | `verify_baseline_identity` + 临时副本 `git apply` | 通过 | 14 个 `48c61bce` 基线文件 SHA-256 全部一致；补丁零尾随空白且零冲突应用；上游语法校验（424 文件）与 4 组零硬件测试全部通过 |

## 4. 从 Lab 仓库根目录完整复现命令

```bash
# 1. 拉取只读上游基线 48c61bce 到临时目录，并复制应用 T11 最小补丁生成开发副本
git clone https://github.com/BakeSheep/EmberProbe-MCU-Flash-Debug.git /tmp/ep-base-48c61bce
git -C /tmp/ep-base-48c61bce checkout 48c61bceabec9080f1e44303199e3cc0ba06beb1
cp -a /tmp/ep-base-48c61bce /tmp/ep-dev-t11
git -C /tmp/ep-dev-t11 apply "$PWD/upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"

# 2. 显式传入 --dev-dir 与 --base-dir 执行本地开发副本真实路由联调与基线指纹核验
uv run --locked python scripts/verify_upstream_t11.py \
  --dev-dir /tmp/ep-dev-t11 \
  --base-dir /tmp/ep-base-48c61bce \
  --output docs/evidence/t11-upstream-verification.json

# 3. 运行 Lab 代码检查与测试（不设环境变量时按 CI 离线模式跳过本地回环；设环境变量则强制校验）
uv run --locked ruff check .
EMBERPROBE_UPSTREAM_DEV_DIR=/tmp/ep-dev-t11 \
EMBERPROBE_UPSTREAM_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest
```

## 5. 待实机补齐项

- 真实 MCU + 探针连续采样下，显示/隐藏通道与上游原始归档的逐样核对（由 T13 交付）。
- 真实硬件在线采样下，关闭 Lab、开启订阅、运行分析三种负载的吞吐、延迟与隔离基准（由 T23 交付）。
