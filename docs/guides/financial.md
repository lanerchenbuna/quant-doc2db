# 使用指南

本文描述既有财务管线。财报语义、公告事件、研报观点与新闻标签的自动编排入口见 [Agent 使用指南](agent.md)。

[中文首页](../../README.md) · [English overview](../../README.en.md)

## 输入与输出

支持带文本层的 A 股财报 PDF，以及 SEC 的 `.htm`、`.html`、`.xhtml`、`.xml` iXBRL 文件。PDF 必须提供 `--period-end`；发行人标识由使用者提供。扫描件、复杂无框表和未披露分部信息的报告可能需要复核。

`extract --output` 输出主体、期间、锚点、几何绑定、修复过程及核验状态等摘要。需要保存完整候选、原文证据、锚点与核验回执时，使用 `--sqlite` 或 `--dsn-env` 写入账本。

| 核验状态 | 含义 | CLI 退出码 |
|---|---|---:|
| `PASS` | 本次已执行的确定性检查通过，可申请发布 | 0 |
| `NEEDS_REVIEW` | 缺少证据、披露或必要核验条件，需复核 | 4 |
| `QUARANTINED` | 证据或规则存在硬失败，候选被隔离 | 4 |

`PASS` 不保证抽取覆盖全文所有可用字段，仍需结合目标清单检查遗漏。执行 `uv run --locked --no-dev quant-doc2db extract --help` 查看完整选项。

## 可选模型接入

先在自己的 shell 或密钥管理器中设置 `MODEL_API_KEY`。命令仅传环境变量名，不把密钥写入参数、配置或仓库。以 OpenAI 兼容端点为例：

```sh
uv run --locked --no-dev quant-doc2db extract /path/to/report.pdf \
  --issuer CN:600103 --period-end 2025-12-31 \
  --provider openai \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen-plus --vision-model qwen3-vl-plus \
  --api-key-env MODEL_API_KEY \
  --output output/report.json
```

端点、模型名和区域由使用者按自己的服务配置选择。模型模式会把选中的原文发送到端点；视觉修复可能附带原页局部图片。CLI 不自动加载 `.env`。无需云端调用时，使用 `--provider deterministic`。接本机兼容服务时，可用 `--egress-policy local_only` 限制配置的端点为回环地址。

模型只产生候选和受控修复选择，不直接写 SQL，也不能授权发布。证据不足、修复次数耗尽或核验仍失败时，保留原因并转复核。

## SQLite 与 PostgreSQL

下面使用随包的合成财报演示持久化及发布；披露时间也是该示例的演示值。处理真实报告时必须替换为已经核实、带时区的公开时间。

```sh
uv run --locked --no-dev quant-doc2db extract \
  src/quant_doc2db/resources/sec_10k_acme_2025.htm \
  --issuer CIK:0001999999 --provider deterministic \
  --sqlite output/research.sqlite \
  --public-available-at 2026-02-15T21:05:00+00:00 \
  --publish --output output/acme.json
```

SQLite 无需额外服务。改用 PostgreSQL 17 时，预先配置自己的数据库并完成迁移，以 `--dsn-env QUANT_DOC2DB_DATABASE_DSN` 替换 `--sqlite`；DSN 放入该环境变量。迁移入口见 `quant-doc2db db migrate --help`。

只通过门禁的版本能发布。待复核或隔离的候选可以留存，但没有发布记录。金额用十进制字符串和 `Decimal` 表达；原文或修复变化形成新版本。

## 两种历史时点

```mermaid
flowchart LR
    A[2 月 15 日：市场公开报告] --> B[2 月 20 日：研究截止时点]
    B --> C[3 月 1 日：系统入库并发布]
    A -.冻结快照中已纳入此报告，市场视图可见.-> B
    C -.系统视图在 2 月 20 日尚不可见.-> B
```

- `market_asof`：在明确的冻结快照中，按市场公开时间判断当时可见的版本。
- `operational_asof`：按系统实际发布记录判断系统在当时已能提供什么。

市场视图依赖所选快照。报告期末、下载时间和入库时间都不能替代真实披露时间。`quickstart` 内置上述时点差异的完整演示。

公开 A 股实验还保存了真实更正实例。以下命令可查询武汉控股分部利润的修订边界。首次使用需要联网恢复登记的更正链原件，无需模型密钥：

```sh
uv run --locked --no-dev python -m scripts.cn.sources restore-corrections
uv run --locked --no-dev python -m scripts.cn.pit \
  --issuer 600168 --as-of 2024-05-14T23:59:59+08:00
uv run --locked --no-dev python -m scripts.cn.pit \
  --issuer 600168 --as-of 2024-05-15T00:00:00+08:00
```

[更正证据与时间精度](../evaluation/cn-research.md#历史时点和更正) · [Benchmark 回放](../evaluation/README.md)

## 数据与凭据

仓库分发运行代码、合成示例、公开实验的标签、哈希与回放记录。完整原始财报从登记来源另行下载。请将私有报告、数据库、缓存、模型权重和凭据保留在本地；已提供相应 `.gitignore` 规则。模型 API 的使用由使用者显式配置，维护者的个人凭据不随项目分发。
