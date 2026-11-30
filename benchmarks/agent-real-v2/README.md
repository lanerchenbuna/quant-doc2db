# AG3 冻结实验档案

2026-11-30。完整结论见 [AG3评测报告](../../docs/evaluation/agent-v2.md)。本目录保留失败和中间试验，不替换 [AG2原始结果](../agent-real-v1/README.md)。原件银标，独立人审0。

| 子目录 | 本地档案 | 用途 |
|---|---|---|
| `regression/` | `artifacts/agent-real-v2/regression-1` | 已揭盲旧8份第一轮回归 |
| `regression-final/` | `artifacts/agent-real-v2/regression-2` | 第二轮回归，历史目录名保留 |
| `regression-final3/` | `artifacts/agent-real-v2/regression-3` | 最终实现回归，旧81项分母不改 |
| `holdout/` | `artifacts/agent-real-v2/holdout-first` | 新来源8份、15记录、60字段首次冻结试验 |

每组保留 `manifest.json`、`labels.json`、`protocol.json`、`freeze.json`、`results.json`、`diagnostics.json` 和 `archive-snapshot.json`。新队列另有选样/排除日志。冻结记录覆盖推理前的实现、评分、标签和来源；报告与审计是事后产物，不冒称预登记。

新队列是新目标发行人/券商/出版方分组的便利样本；常见披露渠道和版式仍与开发集重叠。它在本次评分后已揭盲，后续只能做回归。候选分44/60（Agent）与52/60（固定）受主体别名遗漏影响，审计见 [score-audit.json](score-audit.json)，未修改冻结分或给出事后重算成绩。

## 复现

```sh
# 默认新队列，零模型API；缺本地原件/响应档案则报错
./scripts/reproduce_agent_optimized.sh

# 最终旧8份回归
./scripts/reproduce_agent_optimized.sh \
  benchmarks/agent-real-v2/regression-final3 \
  artifacts/agent-real-v2/regression-3
```

公开运行包不默认包含真实研报、新闻全文或完整请求响应，因此新克隆不会凭空复现这组私存轨迹。公开的是来源URL、哈希、冻结标签/协议、评分结果和审计。合成端到端回放继续使用 `./scripts/reproduce_agent.sh`，不需密钥。

本机前两轮回归的实现分别保存在忽略目录 `regression-1-checkout/`、`regression-2-checkout/`，最终实现快照在 `final-checkout/`。前两轮需从各自快照运行评测器，不能强行让最新源码通过旧冻结校验。四组共96条轨迹与最终状态已精确重放。

`reconstruct-agent-v1.patch` 与 `financial-compatibility.json` 登记AG3→AG1源码恢复；AG1→历史财务的原补丁未改，旧实验不因新入口变化而覆盖。`development-accounting.json` 汇总本轮全部460次调用；`verification.json` 登记实际检查和适用边界。原件、密钥和个人状态不进入公开包。
