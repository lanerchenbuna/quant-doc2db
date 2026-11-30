# quant-doc2db

**Extract financial segment disclosures with source evidence, deterministic verification and point-in-time history.**

[简体中文](README.md) · English · [Usage guide](docs/USAGE.md) · [Benchmark](docs/BENCHMARK.md)

`quant-doc2db` is a Python library and CLI for native-text A-share annual-report PDFs and SEC inline-XBRL filings. It links candidates to source cells or exact text spans, checks them against consolidated financial statements, and optionally stores verified versions in SQLite or PostgreSQL 17.

Version **0.2.5** is experimental. Deterministic extraction runs locally. Model extraction and visual repair are optional; the demo and archived benchmark replay require no model credentials. Scanned-PDF OCR and a dedicated Hong Kong benchmark are pending.

## How it works

```mermaid
flowchart TD
    A[PDF / SEC iXBRL] --> B[Deterministic statement and table parsing]
    A --> C[Optional LLM / VLM extraction]
    B --> D[Candidates with source evidence]
    C --> D
    D --> E{Evidence, units, signs and anchors}
    E -->|Pass| F[PASS: eligible for ledger release]
    E -->|Source-backed repair available| G[Bounded repair: new version]
    G -->|Full verification, bounded attempts| E
    E -->|Unresolved| H[Review or quarantine with reasons]
```

The pipeline supports revenue, operating profit, profit before tax, net profit, intersegment eliminations and explicit disclosure states. Monetary arithmetic uses decimal values. An arithmetic reconciliation alone cannot authorize release, and repair cannot invent missing amounts.

## Quickstart

Requirements: **Python 3.12, Git and [uv](https://docs.astral.sh/uv/)**. The demo uses SQLite and needs no Docker.

```sh
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
uv run --locked --no-dev quant-doc2db quickstart
```

Look for `"status": "quickstart_passed"`. The bundled **synthetic** filing demonstrates rejection of an incorrect elimination sign, source-backed repair and historical queries.

```sh
# Extract the bundled synthetic filing
uv run --locked --no-dev quant-doc2db extract \
  src/quant_doc2db/resources/sec_10k_acme_2025.htm \
  --issuer CIK:0001999999 --provider deterministic --output output/acme.json

# Extract your own annual-report PDF; replace the path, issuer and period
uv run --locked --no-dev quant-doc2db extract /path/to/report.pdf \
  --issuer CN:600103 --period-end 2025-12-31 \
  --provider deterministic --output output/report.json
```

The JSON contains an extraction and verification summary. Exit `0` means PASS; exit `4` means review or quarantine. Use `--sqlite` to persist candidates and evidence, and `--publish` to release only passing versions. Model services use `--provider openai`, a user-selected endpoint/model and `--api-key-env` naming your environment variable. Selected source sections and optional crops are sent to that endpoint; `.env` is not loaded automatically. [Configuration and storage](docs/USAGE.md)

## Python SDK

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

## Measured results and limits

The corrected **24-report, 12-issuer A-share regression** retains 104 frozen targets. Labels were transcribed from issuer pages by an agent; independent human coverage is zero.

| Pipeline | Correct / 104 | Revenue / 44 | Profit / 40 | Reports passing / 24 | Bad / released fields |
|---|---:|---:|---:|---:|---:|
| Native PDF + deterministic gate and repair | 102 | 42 | 40 | 10 | 0/44 |
| Qwen Plus + anchor gate + PDF image repair | 102 | 42 | 40 | 10 | 0/44 |

Recall is **98.08%**, comprising 82 amounts and 20 disclosure states. Two genuine PDF image repairs gain two fields without losing correct fields. Mean API usage at frozen comparative tariffs is approximately **$0.000546/report**, not an invoice price.

These reports have been used during development and do **not** establish generalization to new issuers. The deterministic control reaches the same accuracy, so this cohort demonstrates no additional model gain. Field review remains **57.69%**. The tool is suitable for auditable extraction and research; unattended production at scale needs further validation. Historical low-scoring results remain available. [Methods, limits and historical comparisons](docs/BENCHMARK.md)

## Credential-free reproduction

```sh
# Validate archived results, receipts and hashes without downloading originals
./scripts/reproduce_cn_research.sh --improved

# Restore pinned originals and replay both 24-report pipelines; zero model calls
./scripts/reproduce_cn_research.sh --improved-from-originals
```

Original-PDF replay needs network access to filing sources. SEC replay and its download requirements are documented in the [benchmark guide](docs/BENCHMARK.md#sec-跨市场回放).

## Contributing, security and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). For bugs, include your command, version, reason codes and a public filing reference in [GitHub Issues](https://github.com/lanerchenbuna/quant-doc2db/issues). Keep private filings and credentials local.

Code is licensed under [Apache-2.0](LICENSE). Original filings are fetched separately. Their rights remain with the respective owners; the code license does not grant rights to those documents.
