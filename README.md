# EmberProbe Lab

面向教学、民用科研和工业实验的 Python 工具链，目标是在采样期间持续分析只读数据，支持系统辨识和控制参数方案比较。

**当前阶段为 M0（需求与接口评审）。** 仓库已有可安装的 Python 包和占位命令行入口。实时订阅、回放、REPL 和分析任务尚未实现。

## 本地验证

1. 安装 uv，使用仓库指定的 Python 3.12。
2. 在仓库根目录运行 `uv sync --locked` 创建开发环境。
3. 运行 `uv run --locked emberlab init <workspace>` 与 `uv run --locked emberlab doctor <workspace>` 验证工程初始化及离线诊断（无需硬件）。
4. 运行 `uv run --locked ruff check .`、`uv run --locked pytest` 及 `uv run --locked python scripts/smoke_install_and_doctor.py` 完成本地检查与冒烟。

## 开发顺序

| 阶段 | 验收目标 |
| --- | --- |
| M0 | 评审数据契约、权限范围和上游接入提案 |
| M1 | 模拟源持续推送，支持只读订阅、有界缓冲、记录和回放 |
| M2 | REPL 等待输入期间，后台订阅和分析继续运行，可查询、停止任务并保存结果 |
| M3–M6 | 依次扩展在线模型分析、控制分析、Skill / MCP 和上游集成 |

M1 和 M2 构成最小可用版本。首阶段限定本地只读分析，使用模拟数据或录制数据验证。硬实时控制由原系统执行，Lab 不写入设备、不刷写固件、不自动应用候选参数。

## 项目资料

- [项目计划书](EmberProbe-Lab-项目计划书.md)记录范围、拟议接口与验收条件。
- [领域术语表](GLOSSARY.md)统一数据和分析任务的名称。
- [架构决策记录](docs/adr/)收录已确认的技术选择。
- [代理协作指南](AGENTS.md)说明如何使用 [GitHub Issues](https://github.com/cmz488/emberprobe_lab/issues) 和领域文档。

本项目采用 [MIT 许可证](LICENSE)。
