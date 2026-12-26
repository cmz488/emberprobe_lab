# EmberProbe Lab

面向 RoboMaster 电控教学、民用科研和工业实验的 Python 数据分析与控制系统辨识工具链，用于在采样期间持续分析只读数据、执行系统辨识与 PID 候选整定对照，并在脱离设备与 AI 后独立离线复现实验。

> **当前交付与真机验收状态**：v0.1 规格（[docs/specs/v0.1-mvp.md](docs/specs/v0.1-mvp.md)）对应的全部软件链路、离线/回环契约测试、跨平台（Linux / Windows）安装启动与固定录制离线重放已落地并由 GitHub Actions 持续验证；但**真实 MCU / 传感器 / 台架实机验证（A1–A5、A7、A9–A13 真机项与 A14 实机确认）尚未完成，v0.1 明确处于未发布签收状态（`release_ready = false`）**。模拟数据、本地回环与普通 CI 均不等于真机实测，详见 [v0.1 首版跨平台证据汇总](docs/evidence/t24-cross-platform-evidence.md)。

## 快速安装与本地验证

环境要求：Python 3.12+ 与 [uv](https://docs.astral.sh/uv/)（发布包名 `emberprobe-lab`，导入名与 CLI 命令为 `emberlab`）。

```bash
# 1. 同步锁定环境
uv sync --locked

# 2. 验证安装与离线工程诊断（使用隔离临时目录，无需硬件）
uv run --locked emberlab --version
uv run --locked emberlab init /tmp/emberlab-demo
uv run --locked emberlab doctor /tmp/emberlab-demo

# 3. 运行代码质量检查、全量测试与跨平台安装/重放验证
uv run --locked ruff check .
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py
uv run --locked python scripts/verify_cross_platform_t24.py
```

## CLI 操作路径总览

所有命令均遵循单工程授权与路径边界隔离（默认无需真实硬件即可运行离线与回环功能）：

| 能力域 | 常用命令 | 说明 |
| --- | --- | --- |
| 工程初始化与环境诊断 | `emberlab init <ws>`、`emberlab doctor <ws>` | 初始化 `emberlab/` 目录与 `lab.toml`/`channels.toml`，检查 Python、依赖与上游 Bridge 连接 |
| 持久化 Kernel 后端管理 | `emberlab start <ws>`、`status <ws>`、`connect <ws>`、`interrupt <ws>`、`restart <ws>`、`stop <ws>` | 启停单工程后端与持久化 Jupyter Kernel，跨终端复用变量、中断前台或重置 Kernel |
| 固化脚本提交与只读查阅 | `emberlab submit <ws> (-c <code> \| -s <script>) [--input <rec.json>]`、`emberlab runs <ws> [--run-id <id>]` | 固化代码快照、配置、依赖锁、输入 Parquet 副本与 `integrity.json`；停机后只读查验不执行代码 |
| 并行后台任务与脱敏审计 | `emberlab tasks <ws> [--submit-script <py> --mode snapshot\|rolling\|cumulative]`、`emberlab audit <ws>` | 进程隔离执行快照/滚动/累积任务，独立暂停、恢复、跨会话 `confirm-recovery` 与停止 |
| 离线重放与差异核对 | `emberlab replay <ws> <run_id> --require-input --require-integrity` | 停机清空缓存后在独立离线子进程重放持久副本，验证父记录不变、数值容差与零硬件访问 |
| 辨识与整定报告导出/复核 | `emberlab report export <ws> --run-id <id> --with-replay`、`emberlab report verify --report <json>` | 导出独立阻尼报告或一阶模型 PID 对照报告（Markdown / JSON / 静态图）并离线复算指标与排序 |
| 变量查验与无 AI 导出 | `emberlab inspect-vars <ws>`、`emberlab export <ws> (--task-id <tid> \| --run-id <rid>) --format markdown\|json\|csv -o <path>` | 只读查验上游变量与 `channels.toml`；脱离 AI 导出持久化流任务或固化运行及错误/过期告警 |
| 只读验收资料包核对 | `emberlab verify-raw <bundle>`、`emberlab verify-online <bundle>`、`emberlab verify-release <bundle>` | 分别执行 A1/A2 原始样本核对、A3/A5 在线时间线与三态对照核对、A1–A14 跨平台发布门禁核对（支持 `--require-hardware` / `--require-release-ready`） |

## 跨平台证据复核与上游兼容性

- **跨平台 CI（Linux + Windows）**：[.github/workflows/ci.yml](.github/workflows/ci.yml) 在 `ubuntu-latest` 与 `windows-latest` 上同步执行 `ruff check .`、`pytest`、`scripts/smoke_install_and_doctor.py` 与 `scripts/verify_cross_platform_t24.py`，并由 `cross-platform-evidence-review` 作业下载双平台脱敏产物，比对同一固定录制的规范 SHA-256、脚本 SHA-256、数值指标与 PID 候选排名，最后运行 `emberlab verify-release` 强制阻断无真机条件下的错误发布声明。
- **上游 EmberProbe 构建与补丁差异**：联调基线为 `BakeSheep/EmberProbe-MCU-Flash-Debug@48c61bceabec9080f1e44303199e3cc0ba06beb1`（`v0.9.7 beta`），本仓库仅跟踪最小增量补丁与许可，未向上游提交 PR：
  - [T11 独立实时订阅补丁](upstream/emberprobe-48c61bce/README.md)（`0001-t11-lab-independent-stream-subscription.patch`）
  - [T19 MCP 计算转发补丁](upstream/emberprobe-48c61bce-t19/README.md)（`0002-t19-mcp-lab-compute-forwarding.patch`）
  - 上游正式发布版与基线 `48c61bce` 均不包含上述 `lab.*` 流式与计算转发路由；缺能力时 Lab 显式报告实时能力不可用并允许使用合法离线录制数据。

## 安全与实验边界

- 硬实时控制与底层安全限幅由 MCU 执行；v0.1 不允许未经人工确认的硬件写入或固件修改，不自动刷写固件，不自动应用整定后的 PID 参数到 MCU。
- 主动激励采集遵循**双层限幅 + 执行前人工确认**机制，当前仅交付方法规范、Skill、报告契约与无硬件桌面预演（A14），详见 [主动采集方法与 Skill](docs/design/emberprobe-active-capture/method.md)。
- 自动化测试与验证脚本严格限定在隔离临时工程运行，不使用真实设备、真实凭据，亦不修改其他工程或现有用户服务。

## 项目资料

- [v0.1 MVP 开发规格](docs/specs/v0.1-mvp.md)与[项目计划书](EmberProbe-Lab-项目计划书.md)：范围、接口契约与 A1–A14 验收矩阵。
- [v0.1 跨平台复核与首版证据汇总](docs/evidence/t24-cross-platform-evidence.md)：Linux / Windows 固定录制重放对比、A1–A14 逐项证据、上游构建差异与未验证实机缺口。
- [在线分析 Skill](docs/design/emberprobe-lab/SKILL.md)与[人工无 AI 接管手册](docs/design/emberprobe-lab/handover.md)：Agent 查验变量、提交后台任务与人工独立接管导出流程。
- [原始样本核对指南（A1/A2）](docs/design/raw-sample-verification.md)与[在线分析核对指南（A3/A5）](docs/design/online-analysis-verification.md)：实机资料包格式与只读核对命令。
- [领域术语表](GLOSSARY.md)、[架构决策记录](docs/adr/README.md)与[代理协作指南](AGENTS.md)。

本项目采用 [MIT 许可证](LICENSE)。
