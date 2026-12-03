# quant-doc2db

**用 LLM 将财报、公告、研报和新闻转换为带原文证据的结构化研究数据。**

简体中文 · [English](README.en.md) · [快速开始](#快速开始) · [架构](#架构) · [文档](#文档)

`quant-doc2db` 是面向量化研究和数据工程的 Python 工具。给定一份文档和抽取目标，默认固定管线按页分批抽取、核验并定点修订，输出字段、原文定位和核验结果；也可选择由 Agent 自主调用检索、读页、表格与视觉工具。你可以通过 CLI 处理文件，也可以通过 Python SDK 将它接入自己的数据管线。

## 主要能力

- **任务驱动的抽取**：用自然语言描述目标，默认执行分批抽取、核验与一轮定点修订；`--mode agent` 提供自主工具编排。
- **可追溯的字段**：保留源文件哈希、页码和字符区间；财务表格支持单元格证据。
- **程序核验与模型复核**：程序检查原文、数值、单位与期间，模型复核主体、关系和语义支持。
- **可回放的执行**：记录行动、候选版本、核验意见与模型响应，支持无密钥离线回放。
- **可接入的数据接口**：提供 JSON 输出、SQLite 研究账本，以及财务数据的 SQLite / PostgreSQL 历史查询。

## 适用场景

| 文档 | 典型抽取目标 | `--kind` |
|---|---|---|
| 财报 | 财务科目、MD&A 变化原因、会计政策变化、重述原因 | `financial` |
| 公告 | 股权质押、重大合同、业绩预告、控制权变更 | `announcement` |
| 研报 | 机构评级、目标价、盈利预测及预测期间 | `research` |
| 新闻 | 指定主体的情绪、概念标签与关系 | `news` |

输入支持本地 **PDF、HTML、TXT 和 Markdown**，也可用 `--kind auto` 由模型选择任务类型。PDF 以文本层解析为主；配置视觉模型后，可以调用原页图像工具辅助查证。

## 快速开始

需要 **Python 3.12**、Git 和 [uv](https://docs.astral.sh/uv/)。

### 1. 安装

```bash
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
```

### 2. 运行一次抽取

在终端环境中设置 `MODEL_API_KEY`，然后运行仓库中的合成公告示例。下面使用千问的 OpenAI 兼容端点；可替换为自己的兼容服务地址与模型名。

```bash
export MODEL_API_KEY="YOUR_API_KEY"

uv run --locked --no-dev quant-doc2db agent run examples/agent/announcement.txt \
  --mode pipeline \
  --kind announcement \
  --task '抽取公告中的事件、当事人和事件状态，保留原文证据' \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen3.7-plus \
  --api-key-env MODEL_API_KEY \
  --output-dir artifacts/agent/announcement-001
```

将输入路径替换为自己的文件即可。`--mode pipeline` 是默认模式，默认定点修订一轮；用 `--max-repair-rounds` 调整修订次数，或用 `--mode agent` 选择自主编排。处理需要原页查证的 PDF 时，可增加 `--vision-model qwen3-vl-plus`，或指定兼容服务提供的视觉模型。

程序从指定的环境变量读取凭据，不自动加载 `.env`。云端模型会接收所选原文和图像；使用本机模型服务时，可加 `--egress-policy local_only`。

### 3. 查看结果

终端输出 JSON，运行目录保存完整执行记录：

```text
artifacts/agent/announcement-001/
├── result.json      # 最终记录、字段、核验与运行状态
├── run.json         # 任务与模型配置
├── state.json       # 目标、预算、已读证据及未解决问题
├── journal.jsonl    # 工具行动与返回结果
├── pages.json       # 解析后的分页文本
├── source.txt       # 输入原件副本，扩展名随输入变化
└── calls/           # 模型请求与响应
```

每次运行使用新的输出目录。退出码 `0` 表示完成，`4` 表示需要复核，`2` 表示配置或执行错误。使用 `--max-steps`、`--max-model-calls` 和 `--max-total-tokens` 控制运行预算。

没有模型密钥时，可以先运行不依赖模型和 Docker 的财务演示：

```bash
uv run --locked --no-dev quant-doc2db quickstart
```

## Python SDK

```python
from datetime import datetime, timezone
from pathlib import Path

from quant_doc2db import AgentTask, OpenAITransport, run_pipeline

result = run_pipeline(
    Path("examples/agent/announcement.txt"),
    task=AgentTask(
        objective="抽取公告中的事件、当事人和事件状态",
        kind="announcement",
        source_ref="announcement-example",
        received_at=datetime.now(timezone.utc),
    ),
    model="qwen3.7-plus",
    transport=OpenAITransport(
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "MODEL_API_KEY",
    ),
    output_dir=Path("artifacts/agent/sdk-001"),
)

print(result["status"])
for record in result["records"]:
    print(record["record_type"], record["fields"])
```

## 架构

```mermaid
flowchart TD
    A[文档与抽取目标] --> B[固定管线 / 可选自主 Agent]
    B --> C[分批读页 / 表格证据 / 可选工具]
    C -->|原文与工具反馈| B
    B --> D[候选抽取与版本修订]
    D --> E[原文证据绑定]
    E --> F[确定性核验与语义复核]
    F -->|待解决问题| B
    F --> G[JSON 结果与核验记录]
    F -->|符合发布条件且已授权| H[SQLite 研究账本]
```

**默认管线按固定步骤执行，自主模式由 Agent 决定行动；程序统一约束证据、版本、预算与发布。** 非首页批次可引用首页主体和机构锚点，窄列 PDF 表格使用单元格几何证据块。控制器持续保存预算、已读证据和待处理目标。模型引用程序返回的证据块，程序将引用映射到原始字符区间；修订创建新版本并重新核验。金额使用 `Decimal`，原值、归一化值和单位分别保留。

| 模块 | 职责 |
|---|---|
| [`agent/`](src/quant_doc2db/agent) | 行动编排、工具协议、执行状态、模型调用与回放 |
| [`contracts/`](src/quant_doc2db/contracts) | 文档、字段、证据、任务和核验结果的类型定义 |
| [`parsing/`](src/quant_doc2db/parsing) · [`extraction/`](src/quant_doc2db/extraction) | 文档解析、表格定位与财务候选抽取 |
| [`anchoring/`](src/quant_doc2db/anchoring) · [`validation/`](src/quant_doc2db/validation) · [`repair/`](src/quant_doc2db/repair) | 结构化锚点、财务勾稽与有依据的修复 |
| [`agent/ledger.py`](src/quant_doc2db/agent/ledger.py) · [`adapters/`](src/quant_doc2db/adapters) | 研究记录存储、财务账本与数据库适配 |

## 保存与回放

默认将结果保存到运行目录。需要持久化研究记录时，在 `agent run` 中增加 `--sqlite`；发布还需指定 `--publish` 和来源公开时间。字段核验、版本及时间查询的用法见 [Agent 指南](docs/guides/agent.md#核验与发布)。

同一实现版本下，可以复用已记录的模型响应，重新执行工具并核对结果：

```bash
uv run --locked --no-dev quant-doc2db agent replay artifacts/agent/announcement-001 \
  --output-dir artifacts/agent/announcement-replay
```

回放不调用在线模型。运行目录包含原件和调用内容，适合保存在被 Git 忽略的 `artifacts/` 下。

## 财务表格与历史查询

财务模块提供独立的 `extract` 入口，支持原生 PDF 分部附注和 SEC iXBRL。它通过确定性解析或模型生成候选，再结合合并报表锚点检查证据、单位、符号与勾稽关系。

```bash
uv run --locked --no-dev quant-doc2db extract /path/to/report.pdf \
  --issuer CN:600103 \
  --period-end 2025-12-31 \
  --provider deterministic \
  --output output/report.json
```

Agent 研究记录使用 SQLite。财务模块支持 SQLite / PostgreSQL 17，并区分市场公开时点与系统可见时点，适合保留更正前后的历史版本。详细配置与 SDK 示例见 [财务使用指南](docs/guides/financial.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [Agent 使用指南](docs/guides/agent.md) | 工具、任务类型、预算、状态、存储与回放 |
| [财务使用指南](docs/guides/financial.md) | 财务 CLI / SDK、数据库与历史查询 |
| [示例](examples/agent) | 四类合成材料与运行说明 |
| [开发与评测记录](docs/development/record.md) | 阶段进展、Benchmark、已知问题与原始归档 |

## 贡献

欢迎通过 [Issues](https://github.com/lanerchenbuna/quant-doc2db/issues) 提交问题或功能建议，也欢迎提交 Pull Request。请附上可复现步骤及脱敏示例；开发约定见 [贡献指南](CONTRIBUTING.md)，安全问题见 [安全策略](SECURITY.md)。

## 许可证

代码采用 [Apache-2.0](LICENSE) 许可证。输入文档及第三方模型遵循各自的使用条款。
