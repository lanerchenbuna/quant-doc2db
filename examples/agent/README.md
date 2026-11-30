# Agent 合成样例

四份 UTF-8 文本覆盖财报语义、公告事件、研报观点与新闻标签。所有公司、机构、金额和事件均为虚构；不用于证明真实市场准确率，也不是投资研究结论。

可替换为用户自己的 PDF、HTML、TXT 或 Markdown：

```sh
quant-doc2db agent run examples/agent/news.txt --kind news \
  --task '抽取主体情绪和概念关系，保留原文证据' \
  --base-url YOUR_OPENAI_COMPATIBLE_BASE_URL --model YOUR_MODEL \
  --api-key-env MODEL_API_KEY --output-dir artifacts/agent/news-demo
```

输出目录包含原文和模型响应，应保留在本地忽略路径。公开联通回放不需要密钥：`./scripts/reproduce_agent.sh`。
