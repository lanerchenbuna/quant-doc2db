# quant-doc2db

**Turn financial reports, announcements, analyst research and news into structured data with source evidence.**

[简体中文](README.md) · English · [Quickstart](#quickstart) · [Architecture](#architecture) · [Documentation](#documentation)

`quant-doc2db` is a Python tool for quantitative research and data engineering. Given a document and an extraction objective, the default pipeline extracts page batches, verifies candidates and performs targeted repair. An optional autonomous agent can choose search, page reading, table parsing and visual inspection tools. It returns structured fields, source locations and verification results through a CLI or Python SDK.

## Features

- **Task-driven extraction**: describe an objective in natural language; the default pipeline extracts, verifies and performs one targeted repair round. Use `--mode agent` for autonomous tool planning.
- **Traceable fields**: retain source hashes, page numbers and character offsets, with cell references for financial tables.
- **Programmatic checks and model review**: check source text, numbers, units and periods, then review entity attribution, relationships and semantic support.
- **Replayable execution**: record actions, candidate versions, checks and model responses for offline replay without API credentials.
- **Data interfaces**: JSON output, a SQLite research ledger, and SQLite / PostgreSQL historical queries for financial data.

## Use cases

| Document | Typical extraction targets | `--kind` |
|---|---|---|
| Financial reports | Financial items, MD&A drivers, accounting policy changes and restatement reasons | `financial` |
| Announcements | Share pledges, material contracts, earnings guidance and changes of control | `announcement` |
| Analyst research | Ratings, target prices, earnings forecasts and forecast periods | `research` |
| News | Entity-specific sentiment, concept labels and relationships | `news` |

Inputs are local **PDF, HTML, TXT and Markdown** files. Use `--kind auto` to let the model choose the task type. PDF processing primarily uses the text layer; configuring a vision model enables page-image inspection tools.

## Quickstart

Requires **Python 3.12**, Git and [uv](https://docs.astral.sh/uv/).

### 1. Install

```bash
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
```

### 2. Extract a document

Set `MODEL_API_KEY` in your shell, then run the bundled synthetic announcement. This example uses Qwen's OpenAI-compatible endpoint; substitute your own compatible service URL and model name as needed.

```bash
export MODEL_API_KEY="YOUR_API_KEY"

uv run --locked --no-dev quant-doc2db agent run examples/agent/announcement.txt \
  --mode pipeline \
  --kind announcement \
  --task 'Extract announcement events, parties and event status with source evidence' \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen3.7-plus \
  --api-key-env MODEL_API_KEY \
  --output-dir artifacts/agent/announcement-001
```

Replace the input path to process your own document. `--mode pipeline` is the default, with one targeted repair round; adjust it with `--max-repair-rounds`, or select autonomous planning with `--mode agent`. For PDF page inspection, add `--vision-model qwen3-vl-plus` or a vision model available through your compatible service.

Credentials are read from the named environment variable; `.env` is not loaded automatically. Cloud models receive the selected source text and images. For a model server on your machine, use `--egress-policy local_only`.

### 3. Inspect the output

The CLI prints JSON and saves the execution record:

```text
artifacts/agent/announcement-001/
├── result.json      # Final records, fields, checks and run status
├── run.json         # Task and model configuration
├── state.json       # Goals, budgets, read evidence and unresolved issues
├── journal.jsonl    # Tool actions and results
├── pages.json       # Parsed page text
├── source.txt       # Original copy; extension follows the input
└── calls/           # Model requests and responses
```

Use a new output directory for each run. Exit code `0` means completed, `4` means review is needed, and `2` indicates a configuration or execution error. Set `--max-steps`, `--max-model-calls` and `--max-total-tokens` to control the run budget.

To try the financial demo without model credentials or Docker:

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
        objective="Extract announcement events, parties and event status",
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

## Architecture

```mermaid
flowchart TD
    A[Document and extraction objective] --> B[Pipeline / optional autonomous agent]
    B --> C[Page batches / table evidence / optional tools]
    C -->|Source content and tool feedback| B
    B --> D[Candidate extraction and revision]
    D --> E[Source evidence binding]
    E --> F[Deterministic checks and semantic review]
    F -->|Unresolved issues| B
    F --> G[JSON results and verification records]
    F -->|Eligible and authorized for publication| H[SQLite research ledger]
```

**The default pipeline follows fixed steps; the autonomous mode lets the agent choose actions. The host enforces evidence, version, budget and publication constraints in both modes.** Later page batches can cite page-one entity and institution anchors; narrow PDF tables use cell geometry evidence blocks. The controller retains budgets, read evidence and pending goals. The model references evidence blocks returned by tools, which the host maps to exact source offsets. Revisions create new versions and undergo verification again. Amounts use `Decimal`, with original values, normalized values and units stored separately.

| Module | Responsibility |
|---|---|
| [`agent/`](src/quant_doc2db/agent) | Action orchestration, tool protocols, execution state, model calls and replay |
| [`contracts/`](src/quant_doc2db/contracts) | Typed documents, fields, evidence, tasks and verification results |
| [`parsing/`](src/quant_doc2db/parsing) · [`extraction/`](src/quant_doc2db/extraction) | Document parsing, table localization and financial candidate extraction |
| [`anchoring/`](src/quant_doc2db/anchoring) · [`validation/`](src/quant_doc2db/validation) · [`repair/`](src/quant_doc2db/repair) | Structured anchors, financial reconciliation and source-backed repair |
| [`agent/ledger.py`](src/quant_doc2db/agent/ledger.py) · [`adapters/`](src/quant_doc2db/adapters) | Research storage, financial ledgers and database adapters |

## Storage and replay

Results are saved to the run directory by default. Add `--sqlite` to `agent run` to persist research records. Publication also requires `--publish` and the source's public availability time. See the [Agent guide](docs/guides/agent.md#核验与发布) for field checks, versioning and historical queries.

With the same implementation version, replay recorded model responses while re-executing tools and checking results:

```bash
uv run --locked --no-dev quant-doc2db agent replay artifacts/agent/announcement-001 \
  --output-dir artifacts/agent/announcement-replay
```

Replay makes no online model calls. Run directories contain source documents and model interactions; keep them under the Git-ignored `artifacts/` directory.

## Financial tables and historical queries

The financial module provides a separate `extract` command for native PDF segment disclosures and SEC iXBRL filings. It creates candidates through deterministic parsing or a model, then checks evidence, units, signs and reconciliation against consolidated statement anchors.

```bash
uv run --locked --no-dev quant-doc2db extract /path/to/report.pdf \
  --issuer CN:600103 \
  --period-end 2025-12-31 \
  --provider deterministic \
  --output output/report.json
```

Agent research records use SQLite. The financial module supports SQLite / PostgreSQL 17 and distinguishes market availability from system visibility to preserve history across corrections. See the [financial usage guide](docs/guides/financial.md) for configuration and SDK examples.

## Documentation

[Documentation index](docs/README.md) · [Repository layout and conventions](docs/development/layout.md)

| Document | Contents |
|---|---|
| [Agent guide](docs/guides/agent.md) | Tools, task types, budgets, statuses, storage and replay |
| [Financial usage guide](docs/guides/financial.md) | Financial CLI / SDK, databases and historical queries |
| [Examples](examples/agent) | Synthetic inputs and instructions for all four document types |
| [Development and evaluation record](docs/development/record.md) | Milestones, benchmarks, known issues and original archives |

The detailed guides are currently in Chinese.

## Contributing

Use [Issues](https://github.com/lanerchenbuna/quant-doc2db/issues) for bug reports and feature requests. Pull requests are welcome. Include reproducible steps and sanitized examples; see [Contributing](CONTRIBUTING.md) and the [Security policy](SECURITY.md).

## License

Code is licensed under [Apache-2.0](LICENSE). Input documents and third-party models are subject to their respective terms.
