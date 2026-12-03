# AG4a 离线门禁回归与兼容补丁档案

2026-12-01。本目录记录 `AG4a`（固定管线产品化 + 三类 P0 语义/候选版本门禁加固）对已揭盲 16 份真实文档（AG2 8 份 + AG3 8 份，共 32 条 `fixed` / `agent` 运行记录）的**零 API 离线门禁回归审计**，以及从当前 `AG4a` 源码逆向恢复至冻结 `AG3` 源码的补丁凭证。

> **诚实边界**：`regression-audit.json` 仅检验已揭盲历史候选在新门禁与槽位去重策略下的行为变化，不修改 `benchmarks/agent-real-v1/` 或 `benchmarks/agent-real-v2/` 的任何冻结分数，也不冒充新的独立留出盲测成绩。

## 文件说明

| 文件 | 用途 |
|---|---|
| `regression-audit.json` | 16 份已揭盲真实文档（32 次运行）经过 AG4a 确定性门禁与同槽位版本消解后的对照汇总（在线模型调用 `0`） |
| `reconstruct-agent-v2.patch` | 将当前 `AG4a` 的 `src/quant_doc2db/` 精确逆向还原至 `AG3` 冻结源码（`cdeea5f2...`）的补丁 |
| `financial-compatibility.json` | `AG4a -> AG3` 源码哈希与补丁 SHA-256 登记记录，串联 `AG3 -> AG1 -> pre_agent` 历史回放链 |

## 离线回归结果摘要

- **旧 8 份回归集（`ag3_regression_8docs`，16 次运行）**：
  - 拦截原误标 `SUPPORTED` 的主体角色混淆记录 **3 条**（`financial_correction` 中将财务科目 `"长期借款"` 误作公司主体）；
  - 活跃候选从 `52` 条收敛至 `39` 条（去重/自动 `replaces` 消解 `13` 条重复或残缺草稿；`announcement_pledge` 同股东“新增质押”与“解除质押”正常并存无误伤；`financial_correction` 同主体同期间两条不同表述更正说明显式标出冲突 `1` 处）。
- **已揭盲新 8 份集（`ag3_holdout_unblinded_8docs`，16 次运行）**：
  - 拦截原误标 `SUPPORTED` 的真实语义/角色漏检 **4 条**：`news_huawei` 两臂将产品型号 `"华为擎云 HM940"` 误作公司主体（`ENTITY_ROLE_CONFUSION:subject`），`financial_gz` 固定臂从资产负债表/现金流量表裸表推导原因及心算未印刷差额（`CAUSAL_BASIS_NOT_IN_QUOTE:driver` + `UNPRINTED_NUMERIC_CLAIM:driver`）；
  - 活跃候选从 `67` 条收敛至 `33` 条（消除 `34` 条跨页重复与未绑定 `replaces` 的残缺旧稿，真实有效记录零误删）。

## 复现命令

```sh
# 刷新并核验 16 份真实档案的离线门禁回归（需本地保留 artifacts/agent-real-v2，0 API 调用）
uv run --locked python -m scripts.agent.evaluate_ag4a_regression

# 验证历史 AG3 / AG2 / AG1 合成轨迹通过逆向补丁链无密钥重放
./scripts/reproduce_agent.sh
./scripts/reproduce_agent_real.sh
./scripts/reproduce_agent_optimized.sh
```
