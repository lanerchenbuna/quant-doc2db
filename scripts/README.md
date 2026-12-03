# 仓库工具

在仓库根目录运行。Python工具采用 `python -m scripts.<分组>.<工具>`；Shell入口保留已有名称。

| 分组 | 职责 | 示例 |
|---|---|---|
| `checks/` | Schema、数据、数据库及界面检查 | `uv run --locked python -m scripts.checks.schema` |
| `data/` | 数据获取、标注、冻结和校准 | `uv run --locked python -m scripts.data.fetch_benchmark --help` |
| `agent/` | Agent报告、历史实现恢复和回放 | `uv run --locked python -m scripts.agent.report_optimized --help` |
| `cn/` | A股来源、标签、历史修订、结果及导出 | `uv run --locked python -m scripts.cn.improvement_check check` |
| `benchmarks/` | SEC/跨市场实验准备与复现 | `uv run --locked python -m scripts.benchmarks.replay_archive --help` |
| `release/` | 导出必要公开文件 | `uv run --locked python -m scripts.release.public_checkout /path/to/new-checkout` |

部分检查与数据准备工具只包含在完整开发工作区，公开运行快照只提供其实际依赖。

## 常用入口

```sh
# 完整工程门禁（完整开发工作区）
./init.sh

# 合成Agent轨迹，无密钥回放
./scripts/reproduce_agent.sh

# A股修正归档校验
./scripts/reproduce_cn_research.sh --improved

# 真实Agent轨迹回放，需已有本地原件/响应档案
./scripts/reproduce_agent_optimized.sh
./scripts/reproduce_ag4b.sh
./scripts/reproduce_ag5b.sh

# PostgreSQL临时容器验证 / 源码外安装
./scripts/check_database.sh
./scripts/check_clean_install.sh
```

命令中的下载或模型推理须显式选择；离线回放不会因缺缓存转为在线调用。模型凭据通过环境变量引用。

`agent_real_benchmark.py`、`agent_optimized_benchmark.py` 是已冻结实验入口，保留原路径与内容；不可随整理修改。新增工具应进入上表的子包。库和CLI代码使用 `src/quant_doc2db/`，不反向导入仓库工具。
