# 文档导航

从使用方法开始，再按需阅读数据结构、实现和评测记录。

| 目的 | 入口 |
|---|---|
| 运行Agent、配置模型、保存和回放结果 | [Agent使用指南](guides/agent.md) |
| 抽取财务表格、配置数据库、查询历史时点 | [财务使用指南](guides/financial.md) |
| 了解源码、工程工具和目录约定 | [仓库结构](development/layout.md) |
| 接手项目：目标、设计、进度、Benchmark、问题与未来计划 | [统一版本记录与续开发手册](development/record.md) |
| 查看评测口径、成绩与复现方法 | [评测总览](evaluation/README.md) |
| 查看Agent历次真实评测与消融 | [首次评测](evaluation/agent-v1.md) · [优化评测](evaluation/agent-v2.md) · [三臂消融](evaluation/agent-v3-ablation.md) · [放行率与波动验证](evaluation/agent-v4-validation.md) |
| 查看A股实验及历史修订 | [A股研究实验](evaluation/cn-research.md) |

## 文档分层

- `guides/`：面向使用者的操作说明。
- `reference/`：契约、数据库、来源、标注和验收规范。
- `development/`：维护者环境、当前状态和开发记录；`archive/`保存历史设计与验收过程。
- `evaluation/`：实验协议说明、报告及复现入口。机器可读冻结资料放在仓库的 `benchmarks/`。

完整开发工作区另有 `development/setup.md`、`development/status.md` 及 `reference/` 规范。公开运行快照按依赖白名单导出，不包含个人计划、私有资料或所有历史开发文件。
