# 非结构化研究数据 Agent

模型负责选择工具与下一步行动，程序负责执行、证据绑定、数值处理、预算和发布资格。支持本地 PDF、HTML、TXT、Markdown；不替用户抓取付费研报或新闻。扫描 PDF 可请求视觉检查，但没有可靠文本层的视觉转录不能自动成为已核验证据。

## 四类任务

| kind | 记录类型 | 保留的区别 |
|---|---|---|
| `financial` | 财务科目、MD&A 驱动、会计政策变化、重述原因 | 原值/单位/期间/主体；披露的解释不等于独立确认的因果 |
| `announcement` | 股权质押、重大合同、业绩预告、控制权变更 | 拟议、完成、撤销、否认；当事人关系；预告不等于实绩 |
| `research` | 目标价、评级、盈利预测 | 出具机构、标的、预测期间、币种；观点不等于历史事实 |
| `news` | 主体情绪、概念关系 | 针对哪个主体、哪些原句支持、属于模型解释 |

`auto` 允许模型在以上任务中选择。所有记录逐字段保留 `TextSpanRef`、原始数值和源文件哈希。缺失保持 null，不能用零代替。数值归一化用 Decimal；未知单位转复核。财报表格仍可调用现有 `financial_extract` 确定性分部解析器，需要调用者提供发行人标识及 PDF 报告期。

## 执行模式：默认固定管线与可选自主编排

先将自己的凭据放入环境变量 `MODEL_API_KEY`。项目不会自动读取 `.env`。

`AG4a` 起正式提供两种共享证据链、门禁与账本的执行模式：

- `--mode pipeline`（**默认推荐**，对应 SDK `run_pipeline`）：按页数与字符上限确定性分批抽取（非首页批次自动附带第 1 页文档级表头锚点，窄列折行 PDF 表格按单元格矩形框绑定归一化 `BBox`） → 核验 → 仅对未解决记录在最小关联页上执行受控定点修订（默认 `--max-repair-rounds 1`），调用更少、成本更低且行为可预期。
- `--mode agent`（可选探索模式，对应 SDK `run_agent(..., mode="agent")`）：由模型自主选择检索、分页阅读、原生表格、PDF 图像、确定性财报抽取、修订与核验，适合复杂探索与局部视觉查证。

可通过可重复参数 `--target-subject`（SDK `target_subjects=("...",)`）显式锁定目标公司/主体，程序会确定性拒绝非目标主体（同时兼容合法简称、全称与括号内股票代码）。

```sh
uv run --locked --no-dev quant-doc2db agent run /path/to/announcement.pdf \
  --mode pipeline \
  --kind announcement \
  --target-subject '透景生命' \
  --task '抽取股权质押、重大合同、业绩预告和控制权变更，保留事件状态及原文证据' \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen3.7-plus --vision-model qwen3-vl-plus \
  --api-key-env MODEL_API_KEY \
  --output-dir artifacts/agent/my-first-run
```

输出目录必须是新目录。目录中包含原件副本、解析文本、模型请求与响应、图像、逐步工具日志及最终结果，请按输入材料的保密要求保存，默认放在被 Git 忽略的 `artifacts/` 下。

在 `--mode agent` 下，模型可选择文档检查、原文搜索、分页阅读、原生表格、PDF 图像、确定性财报抽取、语义抽取、修订、核验、发布与结束。自主控制器不会强制一条固定顺序。工具错误作为反馈返回模型；无法解决时保留复核原因。

`--max-steps`、`--max-model-calls`、`--max-total-tokens` 分别限制行动步数、模型调用数和 token 预算。每次调用预留输入及输出预算；供应商未返回用量时按保守预留计数。控制器在步骤边界检查 15 分钟运行预算，单次网络超时 90 秒。Token 记录不是账单，失败请求的供应商计费可能未知。

## 持续状态与精确证据

AG3 控制器把已读证据块、读页记录、抽取尝试、模型声明的目标、未提交目标、未解决核验意见和剩余调用/token预算保留在持续状态中，每步写入 `state.json`。该文件便于审计；恢复仍通过原始日志和缓存重放，不直接信任一个可编辑状态文件。

读页、搜索和抽取返回带稳定 ID 的原文块。模型提交 `fields: [{name, value, evidence_id}]`，程序从该 ID 生成原始字符区间和引文，不对模型改写的引文做模糊接受。一个字段选一个块，不同字段可引用不同页；重复主体通过块 ID 区分。旧 SDK 的精确 quote/page 格式继续可用。存在原文不等于语义正确，之后仍须进行数值与支持性核验。

连续观察已有证据却不形成候选时，控制器收窄当步可用工具，要求模型选择抽取、提交、核验、视觉查证或结束；预算临近用尽时保留核验机会。工具顺序仍由模型决定。`extract_records` 只接收页码与待修订记录 ID，直接给候选应使用 `submit_records`；单条抽取契约错误逐条返回，不吞掉同批其他合法候选。修订必须生成新版本，不能重复核验原记录来消除确定性错误。

确定性单位解析支持 `亿港元`、`百万港元`、`人民币万元` 等明确短语，不推算汇率；未支持或歧义单位仍待复核。年度/季度表达仅做受限等价映射，不从一个年份推断季度。方向类别允许“增加/下降”等明确同义词映射；这不改变任何金额或数值符号。网页仅按明确声明解析 UTF-8、GB 系列及 Big5，损坏字节保持失败，不覆盖原件。

工作目标由模型声明，可能遗漏或分解错误；`COMPLETED` 仍不证明任务目标已被穷尽。新一轮结果与边界见 [AG3 评测](../evaluation/agent-v2.md)。

## 核验与发布

每条记录先做字段范围、原句回读、数值原样、单位、**主体角色（拒绝财务科目/产品型号/非实体指代充当公司主体）**及**披露因果依据（拒绝从纯数据表差额心算未印刷数字冒充披露原因）**确定性检查，并在入库时对同逻辑槽位候选执行幂等去重、残缺稿自动 `replaces` 替代或真实数值冲突显式标记（`CONFLICTING_DUPLICATE_CANDIDATE`）；随后将 `task_objective` 与候选原文一并交由模型复核主体、期间、归属、否定及含义。真实引文支持不了相反解释或越界主体时应被拒绝。**模型复核仍可能出错，`SUPPORTED` 仅表示通过这些机器检查，不表示独立人审或事实真伪担保。**

| 状态 | 含义 |
|---|---|
| 记录 `SUPPORTED` | 程序证据检查及逐字段模型支持性复核通过 |
| 记录 `NEEDS_REVIEW` / `REJECTED` | 证据不足、字段未解决或语义被判矛盾 |
| 运行 `COMPLETED` | Agent 正常结束，当前记录及已声明工作目标通过，要求发布时已发布；完整性未独立确认 |
| 运行 `NEEDS_REVIEW` | 尚有未解决记录、空输出、预算用尽或模型/工具故障 |

`COMPLETED` 不能证明全文无漏抽；输出始终注明完整性未独立验证。CLI 正常完成退出 0，待复核退出 4，配置或回放校验错误退出 2。通用记录的 `SUPPORTED` 与旧财报勾稽的 `PASS` 是不同契约，不能相互冒用。

保存到研究 SQLite 账本时，增加：

```sh
--sqlite output/research.sqlite --publish \
--source-ref '公告编号或原始来源 URL' \
--public-available-at '2026-01-01T20:00:00+08:00' \
--received-at '2026-01-02T09:00:00+08:00'
```

时间必须是该原件的真实时间，示例不可直接套到真实公告。未传 `--received-at` 时记录本次本地接收时间；未知公开时间可以抽取，但不能发布。Agent 无权改变这些来源元数据，或绕过当前记录哈希和核验回执。修改通过 `replaces` 新建版本，保留旧记录；不原地更改已发布记录。

```sh
uv run --locked --no-dev quant-doc2db agent query \
  --sqlite output/research.sqlite --as-of '2026-02-01T00:00:00+08:00'
```

新研究账本仅提供系统时点查询，返回当时公开、已接收且已发布的**全部可见版本**，不隐式合并跨公告修订。既有财务 SQLite / PostgreSQL 的冻结市场快照与修订链保持原接口；通用语义记录尚未接入 PostgreSQL 或市场快照。

## SDK 与离线回放

```python
from datetime import datetime, timezone
from pathlib import Path
from quant_doc2db import AgentTask, OpenAITransport, run_agent, run_pipeline

task = AgentTask(
    objective="抽取机构对公司的评级、目标价和盈利预测",
    kind="research",
    source_ref="research-note-001",
    received_at=datetime.now(timezone.utc),
)
result = run_pipeline(
    Path("research.pdf"), task=task,
    output_dir=Path("artifacts/agent/research-001"),
    model="qwen3.7-plus", vision_model="qwen3-vl-plus",
    target_subjects=("中烟香港",),
    transport=OpenAITransport(
        "https://dashscope.aliyuncs.com/compatible-mode/v1", "MODEL_API_KEY"
    ),
)
# 需要自主多步工具规划时可改用 run_agent(..., mode="agent")
```

```sh
uv run --locked --no-dev quant-doc2db agent replay artifacts/agent/my-first-run \
  --output-dir artifacts/agent/my-first-replay
```

回放重新执行工具和证据检查，模型决策与复核使用内容寻址缓存。任何请求、来源、解析文本或结果变化均不能悄悄退回在线调用；缓存缺失就停止。发布动作只回放到内存账本，避免重复写用户库。

## 评测边界

`examples/agent/` 的四份材料全部为虚构合成样例，覆盖 13 种记录类型。自动化测试和在线联通测试用于验证控制循环、契约、证据和发布边界。现有 24 份 A 股回归、SEC 历史结果仍是旧财务管线的成绩，不能代表事件、研报或新闻的泛化。

2026-11-30 使用真实 `qwen-plus` 调用完成四份合成材料的工程验证：

| 任务 | 最终记录数 | 行动步数 | 模型调用数 | 输入 + 输出 tokens |
|---|---:|---:|---:|---:|
| 财报 | 4 | 4 | 6 | 27,188 |
| 公告 | 4 | 7 | 9 | 68,841 |
| 研报 | 3 | 4 | 6 | 23,675 |
| 新闻 | 2 | 7 | 9 | 33,345 |

四次运行均为 `COMPLETED`，最终 13 条记录通过机器证据与支持性检查。公告和新闻轨迹包含核验反馈后的修订；公告轨迹中的未授权发布尝试被工具拒绝，没有写入用户数据库。以上是运行状态与用量，**不是 13/13 的独立准确率**。材料已参与调试，独立人审为 0；中间失败和中断用量另行保留，实际账单未知。[完整运行与开发用量](../../benchmarks/agent-v1/README.md)

四条封存轨迹可在无密钥时重新执行工具并逐项核对记录、核验结果和行动日志：

```sh
./scripts/reproduce_agent.sh
```

首轮真实对照已完成：8份原件、81个银标字段，固定LLM候选76/81、Agent50/81；严格证据合格分别3和2项，事后单列一项评分假阴性。原分、24条轨迹及审计保留。[AG2报告](../evaluation/agent-v1.md)

AG3的持续状态和证据块改进后，旧8份Agent回归为68/81、证据合格代理45项。另取新来源8份、冻结60项银标，固定52/60、Agent44/60；Agent修复净增1、丢失0，视觉调用0。候选重复未替换、主体角色误判与评分别名遗漏仍存在，不能以100%原文可定位替代语义正确性。四组共96条轨迹及状态无密钥回放一致。[AG3新来源结果与限制](../evaluation/agent-v2.md)

这8份材料转为回归集。下一步先修行动推进、精确引用和契约反馈，再用新的来源和发行人冻结下一队列；人审暂缓时继续明确银标属性。
