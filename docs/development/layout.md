# 仓库结构与维护约定

项目使用Python `src` 布局。运行代码、测试、文档、仓库工具及冻结实验分别存放。

```text
quant-doc2db/
├── src/quant_doc2db/     # 可安装的库、CLI及打包资源
├── tests/               # unit / contract / integration / e2e
├── docs/
│   ├── guides/          # 操作指南
│   ├── reference/       # 契约、存储、来源及验收规范
│   ├── development/     # 开发说明、状态；archive/为历史记录
│   └── evaluation/      # 实验报告与复现说明
├── scripts/
│   ├── checks/          # Schema、数据、数据库及界面检查
│   ├── data/            # 获取、冻结、标注与校准工具
│   ├── agent/           # Agent回放、报告与历史源码兼容
│   ├── cn/              # A股研究实验
│   ├── benchmarks/      # SEC及跨市场实验工具
│   └── release/         # 公开文件白名单导出
├── benchmarks/          # 冻结协议、标签、结果及响应归档
├── data/                # 数据清单与本地原件位置
├── examples/            # CLI / SDK示例及契约夹具
├── config/              # 配置模板
├── rules/               # 版本化财务规则
├── schemas/             # 自动导出的JSON Schema
└── artifacts/           # 被Git忽略的运行输出与私有缓存
```

## 入口与依赖方向

库代码放在 `src/quant_doc2db/`，不能依赖仓库脚本。CLI和SDK调用该库；`scripts/` 是调用库的维护工具，不打包进wheel。跨脚本导入使用完整包名，例如 `scripts.cn.sources`，不依赖手动插入某个工具目录。

Python维护工具从仓库根目录以模块形式运行，例如：

```sh
uv run --locked python -m scripts.cn.improvement_check check
uv run --locked python -m scripts.agent.report_optimized --help
```

已有 `scripts/reproduce_*.sh`、`scripts/check_database.sh` 和 `scripts/check_clean_install.sh` 继续作为稳定的命令入口。常用命令见 [脚本导航](../../scripts/README.md)。

## 冻结路径与整理边界

`benchmarks/v1`至`v6`、`agent-v1`、`agent-real-v1/v2`、`cn_research`是实验的稳定标识，记录包含来源路径、请求哈希和回放链。它们通过 [实验索引](../../benchmarks/README.md) 分类浏览，不为目录观感重写标签、结果或历史哈希。

`scripts/agent_real_benchmark.py` 与 `scripts/agent_optimized_benchmark.py` 已进入推理前冻结清单，继续保留原路径和内容。其他工具已按职责归类。这两个文件是冻结实验入口，后续新实验工具应放入对应子包。

历史JSON中的脚本路径和文档名称代表当时记录，不批量改写。当前文档、测试、CI和公开导出使用新路径。原始文件字节、公开迁移、规则版本和运行时API不因目录整理而变化。

## 文件放在哪里

| 新增内容 | 位置与要求 |
|---|---|
| 产品能力、类型、解析器和数据库实现 | `src/quant_doc2db/`对应模块 |
| 行为验证 | `tests/`对应测试层级 |
| 面向使用者的操作说明 | `docs/guides/` |
| 契约、来源及存储规范 | `docs/reference/` |
| 当前开发说明 | `docs/development/`；长期历史放`archive/` |
| 新实验报告 | `docs/evaluation/`，链接其冻结归档 |
| 下载、校准和回放脚本 | `scripts/`对应职责子包 |
| 标签、协议、审计与结果 | `benchmarks/<experiment>/`，冻结后追加新版本 |
| 原件、模型调用、调试输出、数据库 | 忽略目录`artifacts/`或登记的本地数据位置 |

根目录的 `AGENTS.md`、`DESIGN.md`、`feature_list.json`、`progress.md` 和 `session-handoff.md`是本地开发入口；完整设计/进度历史归档到 `docs/development/archive/`。公开文件依赖清单由 `scripts/release/public_checkout.py`维护，新增目录或导入时必须同步验证公开快照。
