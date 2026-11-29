# quant-doc2db

[English](README.md) · 简体中文

`quant-doc2db` 是一个 Python 库和命令行工具，用于从美国 SEC 的内联 XBRL 财报和带文本层的中国财报 PDF 中抽取分部披露。它将候选金额与合并报表总额核对，每个候选项都能追溯到原文切片或表格单元格，适合建立可审计的财务数据集，并识别需要人工复核的披露。

当前为 **0.2.5 实验版**。默认抽取在本地运行。单机使用可选 SQLite，共享账本和时点查询可选 PostgreSQL 17。

## 快速开始

准备好 Git、Python 3.12 和 [uv](https://docs.astral.sh/uv/) 后执行以下命令。

```sh
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
uv run --locked --no-dev quant-doc2db quickstart
```

看到 `"status": "quickstart_passed"` 即运行成功。演示使用随包提供的**合成财报**和内存 SQLite 账本。候选数据最初把分部间抵销记成了正数，门禁将其隔离。修复器根据原表的减项证据更正符号，新版本重新核验后通过。运行演示无需模型密钥或 Docker。

## 抽取一份财报

```sh
uv run --locked --no-dev quant-doc2db extract \
  src/quant_doc2db/resources/sec_10k_acme_2025.htm \
  --issuer CIK:0001999999 --provider deterministic --output acme.json
```

处理自己的财报时，替换文件路径和发行人标识。PDF 还需提供 `--period-end YYYY-MM-DD`。结果 JSON 中包含核验状态及原因。退出码 `4` 表示该财报待复核或已被隔离。如需持久化，可传 `--sqlite 路径` 或 `--dsn-env 环境变量名`，并用 `--public-available-at` 提供已核实的披露时间。加上 `--publish` 可将通过门禁的版本发布到账本。

在已安装的 Python 环境中，也可直接调用 SDK。

```python
from pathlib import Path
from quant_doc2db import extract_filing

result = extract_filing(
    Path("src/quant_doc2db/resources/sec_10k_acme_2025.htm"),
    issuer_id="CIK:0001999999",
    provider="deterministic",
)
print(result["verification"]["overall_status"])
```

**可选模型抽取。** 使用 `--provider openai --base-url URL --model NAME` 指定兼容 OpenAI 协议的服务。需要鉴权时，在自己的 shell 中设置密钥，通过 `--api-key-env MODEL_API_KEY` 传入环境变量名。选中的原文片段会发送到指定端点，可选视觉裁判还可能收到 PDF 局部截图。接本机回环服务可使用 `--egress-policy local_only`。CLI 不会自动加载项目中的 `.env`。

## 复现 Benchmark

```sh
./scripts/reproduce_benchmark.sh
./scripts/reproduce_benchmark.sh --release-check
```

第一条命令从固定版本的公开镜像恢复 30 份 SEC 原件，回放三批共 70 项模型与财报配对评测。第二条命令在当前代码上核对 100 项结果，含单独保存的标签勘误。两者均使用存档响应，模型请求数为零。首次下载镜像分片约 **2.31 GiB**。脚本需 Bash 和 Git，会核对原件哈希、原文切片、评分与门禁决定，并把回放报告写入 `artifacts/benchmark-replay/`。[选样记录](benchmarks/v6/selection.json) · [最新盲测协议](benchmarks/v6/qualification/protocol.json)

| 最新 10 家 SEC 留出发行人 | 正确字段 / 28 个目标 | 放行财报 | 错误 / 放行字段 |
|---|---:|---:|---:|
| 纯结构化抽取，使用同一套原表修复 | 16/28 | 6/10 | 0/16 |
| 千问 Plus，核验并修复 | 23/28 | 7/10 | 1/19 |
| Qwen3.5-27B，核验并修复 | 11/28 | 4/10 | 0/11 |

Plus 的修复步骤补回 3 项正确字段，丢失 0 项，字段复核需求为 **35.71%**。按冻结标签计错的放行项涉及同一笔抵销在两张原表中的不同标题；单独接受第二个官方标题后为 24/28、错放 0/19。事前盲测保留 23/28。样本限于制造业发行人，标签由开发代理在推理前按发行人原表转录，尚待独立人审。SEC 召回和复核率仍未达到 v0.3.0 的发布门槛。[逐份结果](benchmarks/v6/qualification/results) · [同口径对照](benchmarks/v6/qualification/schedule-control.json) · [标题勘误](benchmarks/v6/qualification/caption-erratum.json)

## 帮助与许可

执行 `uv run --locked --no-dev quant-doc2db --help` 可查看命令。报告问题时请附命令、版本和公开财报来源；密钥和私有文件保留在本地。[GitHub Issues](https://github.com/lanerchenbuna/quant-doc2db/issues)

代码使用 Apache-2.0 许可证。原始财报从来源站点另行获取。[许可证](LICENSE)
