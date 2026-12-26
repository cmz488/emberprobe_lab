# v0.1 T11 上游独立订阅与增量读取联调证据

对应 Issue `#12`（验收关联 `A1`、`A5`）。本记录全程在隔离的上游开发副本上通过真实 AgentBridge 授权路由与真实采样链路执行无硬件集成验证：`hardware_executed = false`、`hardware_verified = false`、`real_credentials_used = false`、`permissions_modified = false`。

## 1. 构建版本、与正式版差异及实测范围

| 项目 | 记录值 |
| --- | --- |
| 上游基线仓库 | `BakeSheep/EmberProbe-MCU-Flash-Debug` |
| 上游基线提交 | `48c61bceabec9080f1e44303199e3cc0ba06beb1` |
| 构建版本 | `EmberProbe v0.9.7 beta`（`package.json` `0.9.7`，非发布构建由 `src/buildInfo.js` 标识）+ T11 最小增量补丁 |
| 增量补丁位置 | [0001-t11-lab-independent-stream-subscription.patch](../../upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch) |
| 上游许可保留 | [LICENSE](../../upstream/emberprobe-48c61bce/LICENSE)（MIT License，未提交完整第三方仓库，未向上游发单或推送） |
| 与正式版差异 | 上游基线 `48c61bce` 及正式版均**不包含** `lab.subscribe`、`lab.pull`、`lab.history.query`、`lab.unsubscribe` 与独立消费者服务；当前能力仅存在于隔离开发副本与本仓库跟踪的最小补丁中 |
| 实测范围 | 覆盖开发副本真实 `AgentBridge`、`AgentService`、`createAgentRoutes`、`LiveWatchController`、`batchedFrameDelivery`、`samplingSessionLauncher`、`ChartHistoryFeed`、`LiveWatchService`、`LabStreamService` 的回环 HTTP 集成与 `emberlab.bridge_contract` 跨语言续读校验；**未调用任何真实硬件、探针、OpenOCD/probe-rs/XR-DAP 或真实凭据**，A1/A5 真机验收须待 T13/T23 台架联调补齐 |

## 2. 最小上游改动清单

补丁共涉及 12 个文件（2 个新增，10 个最小接线/测试更新），未向 `MainViewProvider` 添加业务状态或功能方法：

- 新增 `src/services/labStreamService.js`：独立消费者订阅、每订阅有界环形缓冲、基于注入时钟的长轮询等待与超时、幂等游标重传、历史只读查询、失败回滚与释放清理。
- 最小接线：`src/composition.js`、`src/mainViewProvider.js`、`src/services/agentRoutes.js`、`src/services/liveWatchController.js`、`src/services/batchedFrameDelivery.js`、`src/services/samplingSessionLauncher.js`、`src/services/chartHistoryFeed.js`、`src/services/elfViewController.js`。
- 配套单测与分组：`test/lab-stream-service.test.js`、`test/agent-routes.test.js`、`scripts/test-groups.js`。

## 3. 验收与回归矩阵

结构化实测产出见 [t11-upstream-verification.json](./t11-upstream-verification.json)。

| 验证场景 | 实测路径 | 结果 | 关键断言 |
| --- | --- | --- | --- |
| 授权、工作区信任、能力自省与审计 | `EmberProbeBridgeProbe` + `AgentBridge` + `AgentService` | 通过 | 错令牌 401 `UNAUTHORIZED`；非受信任工作区 `WORKSPACE_UNTRUSTED`；退役 `skill` 通道 `AGENT_SKILLS_RETIRED`；`capabilities` 声明全部 4 个 `lab.*` 方法；`independent_of_chart_ui=false` 被拒；审计日志不泄露参数值 |
| 显示与隐藏通道共订且不改图表布局 | `lab.subscribe` -> `activeReadPlan` / `applySamplingPlan` -> `deliverRawSamples` | 通过 | `motor_speed` 标 `chart_visible=true`，曲线隐藏通道 `hidden_curve_var` 与非图表通道 `motor_current`/`fault_flag` 标 `chart_visible=false`；未知变量进 `rejected_channels`；图表监视列表与隐藏状态零改动；底层采样计划合并隐藏通道 |
| 关闭波形面板不撤销订阅且不停止采样 | 销毁唯一面板 -> `refreshSamplingPlan` -> `deliverRawSampleFrames` -> `lab.pull` | 通过 | `_livePanels.size == 0` 后原采样会话保持运行；同时间戳两帧全部保留且 `atomic_sync_guaranteed=false`；重放旧游标幂等返回同批次（`retransmit_count=1`）；长轮询超时返回空批、`next_cursor==cursor`、`missing_sample_count=null` |
| 释放消费者不停止原采样且清空残留计划 | `lab.unsubscribe`（多消费者及关面板后最后消费者两种路径） | 通过 | `released=true`、`other_consumers_affected=false`、`sampling_stopped=false`；有剩余消费者时保留其计划，最后消费者释放且无面板时将 `session.lastPlan.graphItems` 清为空且不停止采样会话 |
| 订阅计划刷新失败原子回滚 | 注入 `refreshSamplingPlan` 拒绝 | 通过 | 失败订阅立即从 `subscriptions` 与 `watchItems` 回滚，不占容量且恢复既有消费者读取计划 |
| 慢消费者隔离与边界语义 | 有界环形缓冲（容量 3）+ 多消费者并行拉取 + `chart.history.clear` + 启停切换 | 通过 | 慢消费者触发 `CURSOR_EXPIRED`（`missing_sample_count=null`）且 `samplingCoordinator.backpressured=false`；快消费者与原采样零阻塞；超容报 `SUBSCRIPTION_CAPACITY_EXCEEDED`；停止采样提交尾批并返 `session_ended`；重启会话报 `SESSION_CHANGED`；清空历史报 `HISTORY_CLEARED` |
| 只读基线补丁可复现性 | 从 `/tmp/ep-upstream.UQUIFTBO/base` 复制临时副本并 `git apply` | 通过 | 补丁零冲突应用，上游语法校验（424 文件）与 4 组零硬件测试全部通过 |

## 4. 自动化复现命令

```bash
# 运行 Lab 全量测试与代码规范检查（含 T11 补丁/许可/证据检查与本地开发副本联调）
uv run --locked ruff check .
uv run --locked pytest

# 单独重跑开发副本真实路由联调与只读基线补丁复现，刷新 JSON 证据
uv run --locked python scripts/verify_upstream_t11.py --output docs/evidence/t11-upstream-verification.json
```

## 5. 待实机补齐项

- 真实 MCU + 探针连续采样下，显示/隐藏通道与上游原始归档的逐样核对（由 T13 交付）。
- 真实硬件在线采样下，关闭 Lab、开启订阅、运行分析三种负载的吞吐、延迟与隔离基准（由 T23 交付）。
