# AG2 首轮真实文档三臂评测

2026-11-30。8 份完整真实原件，财报/更正、公告、券商研报和新闻各 2 份；19 条目标记录、81 个字段。原件、任务、标签、实现与评分器在首次推理前冻结，结果不用于当轮调参。不是市场代表性样本，也不是独立人审金标。

- `protocol.json`：三臂差异、分母、评分、成本及事后修订规则。
- `manifest.json`：完整原件 URL、哈希、任务、解析文本指纹；调用者接收时点记录，不冒称历史抓取。
- `selection.json`：选入、失败的原域名与同篇新闻规范域名；没有根据模型结果排除文档。
- `labels.json`：代理在原页转录的银标与支持切片。六份 PDF 的关键原页已渲染核对；独立人审为 0。
- `freeze.json`：首次推理前的 114 个文件指纹，包含运行时、三臂脚本、评分器和测试。

原始 PDF、新闻 HTML 与完整调用日志保存在被 Git 忽略的 `artifacts/agent-real-v1/`；未上传 GitHub，也不默认分发券商/新闻全文。原始来源的公开可访问性不等于授予再分发许可。

三臂：轻量字面规则；全部原页顺序抽取后单次核验的固定 LLM；LLM 自主选工具的 Agent。固定与 Agent 使用同一 `qwen-plus`、解析器、字段契约和支持性核验；Agent 可以调用 `qwen3-vl-plus`，视觉调用单列计数。规则只识别字面评级/目标价，其余语义任务弃权，不能据此代表所有确定性系统。

推理路径不读取标签。失败、空输出、预算耗尽和弃权全部保留在 81 项分母；不把少输出当高准确率。所有发布均为禁用状态，报告中的“支持/错放”是机器资格的离线模拟，非生产写入。

```sh
# 配置环境变量中的自有千问密钥；输出目录必须不存在
uv run --locked python scripts/agent_real_benchmark.py run \
  --output artifacts/agent-real-v1/my-run --api-key-env DASHSCOPE_API_KEY

# 用完整本地归档重新执行三臂，无模型密钥，无在线回退
uv run --locked python scripts/agent_real_benchmark.py replay \
  --archive artifacts/agent-real-v1/first-run \
  --output artifacts/agent-real-v1/my-replay

# 重算自己的归档
uv run --locked python scripts/agent_real_benchmark.py score \
  --output artifacts/agent-real-v1/first-run
```

运行需要 `manifest.json` 登记路径上的哈希匹配原件。冻结检查拒绝静默切换源码、任务或标签；后续优化应建新版本，保留首轮结果。语义分采用预登记因子词组，可能低估忠实改写；“证据准确率”明确标为原句回读及字段匹配代理指标，并非人工逐项语义证实。账单未知时美元成本和 VAF/$ 保持 null。

## 首次结果

三臂及24条轨迹已完成。候选匹配为规则14/81、固定LLM76/81、自主Agent50/81；按预登记口径修复净增0。Agent调用109次，固定18次，当前未显示自主编排收益。[完整报告](../../docs/evaluation/agent-v1.md) · [冻结成绩](results.json) · [诊断](diagnostics.json)

事后对唯一被标为获准不匹配的关系字段原句复查，识别到词组评分假阴性，敏感性Agent51/81；不覆盖冻结50/81。[评分审计](score-audit.json)

冻结后仅对一个测试声明做换行格式修正，Python AST完全相同，运行时、评分器、输入和标签未改。最初快照在 `freeze.initial.json`，冻结测试原文在 `test_agent_real_benchmark.frozen.txt`，变更时间及哈希在当前 `freeze.json` 的 `non_inference_amendment`。不隐去此记录。

本机额外保留 `artifacts/agent-real-v1/frozen-checkout/`（无凭据、无Git历史），含本轮冻结运行时、评测器及原件。后续修改实现时可用其 `src` 作为 `PYTHONPATH` 运行其中的评测脚本，继续回放旧成绩；该目录不进入GitHub。
