# quant-doc2db

**把财报分部披露转成可追溯、可核验、可按历史时点查询的数据。**

简体中文 · [English](README.en.md) · [使用指南](docs/USAGE.md) · [Benchmark](docs/BENCHMARK.md)

`quant-doc2db` 是面向财务研究的 Python 库和命令行工具。它从带文本层的 A 股年报 PDF、美国 SEC iXBRL 财报中识别分部披露，将金额绑定到原页单元格或原文切片，再与合并报表核对。通过核验的版本可写入 SQLite 或 PostgreSQL 17，供后续研究与历史查询使用。

当前版本为 **0.2.5 实验版**。默认在本地执行确定性抽取；模型抽取和视觉修复可选，无需模型密钥即可运行示例与归档回放。

## 能做什么

| 能力 | 用途 |
|---|---|
| 分部披露抽取 | 识别收入、营业利润、利润总额、净利润及分部间抵销，保留未披露和不适用状态。 |
| 原文证据绑定 | 保存页码、表格单元格坐标或精确字符偏移，核对跨页列头与数值行的归属。 |
| 确定性核验 | 使用十进制定点运算，检查单位、符号、证据与合并报表锚点。 |
| 有界修复 | 根据已有原文提出有限修改；每次创建新版本并完整重验。 |
| 历史时点查询 | 区分市场公开时间与系统可见时间，保存冻结快照及更正前后的来源版本。 |

目前重点支持**有文本层、可定位原表的 A 股分部附注**；保留 SEC 跨市场解析与公开实验回放。扫描件 OCR 和港股专项验证尚未交付。

## 工作流程

```mermaid
flowchart TD
    A[年报 PDF / SEC iXBRL] --> B[确定性主表与分部表解析]
    A --> C[可选 LLM / VLM 抽取]
    B --> D[候选字段 + 原文证据]
    C --> D
    D --> E{证据、单位、符号与合并锚点核验}
    E -->|通过| F[PASS：可封存到账本]
    E -->|有原文支持的修复候选| G[有界修复：创建新版本]
    G -->|完整重验，受次数限制| E
    E -->|证据不足或无法通过| H[待复核 / 隔离并记录原因]
```

金额平衡只是检查之一。缺少来源、列归属不明或口径冲突的候选会保留复核原因；修复不允许倒推数字凑平总额。

## 快速开始

需要 **Python 3.12、Git 和 [uv](https://docs.astral.sh/uv/)**。SQLite 随 Python 提供；基础示例无需 Docker。

```sh
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
uv run --locked --no-dev quant-doc2db quickstart
```

输出包含 `"status": "quickstart_passed"` 即运行成功。示例使用随包提供的**合成财报**，展示抵销符号错误被拦截、基于原文修复，以及 SQLite 历史时点查询。

### 抽取示例财报

```sh
uv run --locked --no-dev quant-doc2db extract \
  src/quant_doc2db/resources/sec_10k_acme_2025.htm \
  --issuer CIK:0001999999 \
  --provider deterministic \
  --output output/acme.json
```

结果 JSON 包含主体、期间、锚点、核验状态和修复记录等摘要。此示例的核验结果为：

```json
{
  "overall_status": "PASS",
  "grounding_state": "PASS",
  "reason_codes": ["VERIFICATION_PASSED"]
}
```

### 处理自己的 A 股年报

```sh
uv run --locked --no-dev quant-doc2db extract /path/to/report.pdf \
  --issuer CN:600103 \
  --period-end 2025-12-31 \
  --provider deterministic \
  --output output/report.json
```

替换为自己的 PDF、证券代码和报告期末。退出码 `0` 表示通过，`4` 表示待复核或隔离；请读取 JSON 中的原因。使用 `--sqlite` 可持久化候选与证据，`--publish` 仅发布通过核验的版本。[模型接入、数据库与状态说明](docs/USAGE.md)

### Python SDK

```python
from datetime import date
from pathlib import Path

from quant_doc2db import extract_filing

result = extract_filing(
    Path("/path/to/report.pdf"),
    issuer_id="CN:600103",
    period_end=date(2025, 12, 31),
    provider="deterministic",
)
print(result["verification"]["overall_status"])
```

## 当前实测效果

以下为同一组 **12 家发行人、24 份 A 股年报、104 项冻结目标**的修正回归结果；标签为代理按原页转录的银标，独立人审覆盖为 0。

| 方案 | 正确目标 / 104 | 收入 / 44 | 利润 / 40 | 放行报告 / 24 | 错误 / 放行字段 |
|---|---:|---:|---:|---:|---:|
| 原生 PDF 解析 + 确定性核验与修复 | 102 | 42 | 40 | 10 | 0/44 |
| Qwen Plus + 锚点核验 + 原页视觉修复 | 102 | 42 | 40 | 10 | 0/44 |

全口径召回为 **98.08%**，包括 82 个金额和 20 个披露状态。模型流程实际触发两次 PDF 裁剪修复，净增 2 项、正确字段丢失 0；按冻结比较费率折算的平均 API 成本约为 **$0.000546/份**，并非账单结算价。

**使用边界：** 这批报告已参与调试，成绩不能代表新发行人的泛化效果。确定性对照达到相同结果，当前未证明模型的额外命中收益。字段复核需求仍为 **57.69%**，因此适合作为可审计的抽取与研究工具；大范围无人值守的数据生产仍需验证。历史盲测、失败样本及原始分母均保留。[完整指标与限制](docs/BENCHMARK.md) · [A 股实验详情](docs/CN_RESEARCH.md)

## 无密钥复现

```sh
# 快速核对归档、响应哈希与指标，不下载原件、不调用模型
./scripts/reproduce_cn_research.sh --improved

# 下载哈希固定的原件，重跑 24 份千问和 24 份确定性对照
./scripts/reproduce_cn_research.sh --improved-from-originals
```

原件回放需要联网取得公开财报，使用缓存模型响应，不产生新模型请求。SEC 的公开回放入口、下载体积与历史对照见 [Benchmark](docs/BENCHMARK.md#sec-跨市场回放)。

## 文档与反馈

- [使用指南](docs/USAGE.md)：可选模型、SQLite / PostgreSQL、历史时点与输出说明。
- [Benchmark](docs/BENCHMARK.md)：实验结果、计分口径、限制和复现入口。
- [贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md)。

问题反馈请提供命令、版本、核验原因和公开财报来源：[GitHub Issues](https://github.com/lanerchenbuna/quant-doc2db/issues)。凭据只通过环境变量名引用；项目 CLI 不会自动加载 `.env`。模型模式会将选中的原文与可选裁剪发送到用户指定端点。

代码采用 **[Apache-2.0](LICENSE)** 许可证。原始财报须从来源站点另行取得，相关材料的权利归原权利人；代码许可证不替代数据授权。
