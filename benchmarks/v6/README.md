# SEC archive benchmark

Thirty previously unseen US issuers form three successive cohorts of ten. Each has a dated selection rule, accession IDs, source hashes, exclusion record, original-table labels and separate results for the two extraction models. The newest prospective test is `qualification`. [Study results and limitations](../../docs/evaluation/README.md#sec-跨市场回放)

## Obtain the original filings

```sh
./scripts/reproduce_benchmark.sh
```

On first use, the script downloads four public Parquet shards (2.31 GiB combined). The archive is pinned to revision `43de32c4c3cd4a56c26757345a4ec6db04fccda0`. The loader verifies each shard hash, extracts the row’s original XHTML from its `content` column, encodes it as UTF-8 and verifies the filing hash. Character offsets refer to that exact text. Agreement with the recorded archive bytes is verifiable. The study did not independently compare every document with a live EDGAR download. Selection receipts and raw filings with different bytes are rejected. Network access is needed on a first download, with no account or contact information. Cached shards and filings can be reused offline once dependencies are installed. [Pinned mirror](https://huggingface.co/datasets/TeraflopAI/SEC-EDGAR/tree/43de32c4c3cd4a56c26757345a4ec6db04fccda0/10-K)

To restore only the latest ten, run `uv run --locked python -m scripts.data.fetch_benchmark --corpus-dir benchmarks/v6/qualification`. For already acquired filings, `--originals-dir /path/to/files` imports by SHA-256. The repository distributes compact labels, provenance, statistics and archived SEC model responses. The project license applies to its code. Issuer filings retain their original provenance and are downloaded separately. Raw filings and vendor credentials stay outside Git. [Fetcher](../../scripts/data/fetch_benchmark.py)

## Sampling and labels

The eligible population comprised original USD/US-GAAP inline 10-Ks filed in 2022–2025 by large accelerated filers in manufacturing (SIC 2000–3999). Within a shard, selection takes distinct eligible issuers by descending filing date and ascending accession. An exhausted shard continues into the next registered shard. Issuers used earlier are excluded before opening the target tables. The receipts give a disposition for candidates in the date window and aggregate counts for records outside it. Single-segment filers and execution failures count. The populations are limited to large manufacturers. Issuer disjointness is measured against the project’s development data. The models’ pretraining data are unavailable. [First selection](selection.json) · [Confirmation receipt](confirmation/receipt.json) · [Qualification receipt](qualification/receipt.json)

| Cohort | Selection and labels | Code freeze and first result |
|---|---|---|
| First ten | [Selection](selection.json), [23 targets](blind/manifest.json) | [Protocol](protocol.json), [frozen reports](results) |
| Next ten | [Selection](confirmation/selection.json), [23 targets](confirmation/manifest.json) | [Protocol](confirmation/protocol.json), [frozen reports](confirmation/results) |
| Last ten | [Selection](qualification/selection.json), [28 targets](qualification/manifest.json) | [Protocol](qualification/protocol.json), [frozen reports](qualification/results) |

An agent transcribed amounts or explicit single-segment statements and their table captions from the issuer’s filings before inference. The same agent developed the software. No independent human adjudication has been performed. The second and third cohorts also froze the pipeline before the target tables were inspected. Eastman’s target scope and Triumph’s alternate caption were examined after unblinding. Each audit retains the original manifest alongside a separately hashed revision. [Eastman](label-erratum.json) · [Triumph](qualification/caption-erratum.json)

## Reproduction and release decision

Default replay checks 70 filing/model evaluations across the three registered studies, including a paired historical comparator. The 70 evaluations refer to 30 distinct filings. `--release-check` checks the current checkout against 100 archive evaluations including the two label audits. A-share reproduction uses the separate `scripts/reproduce_cn_research.sh` entry point. The script reconstructs the frozen Python implementations and compares individual gate decisions, evidence, failed inputs, scores and response hashes. The archive contains responses from real model calls. Replaying them makes zero model calls. [Replay entry point](../../scripts/reproduce_benchmark.sh)

The release decision uses the latest frozen 28-target report paired with the development reports for the same checkout. It does not use the later caption audit or choose the best earlier cohort. The machine-readable summary also reports measured costs, raw model contribution relative to the structured arm, and fields recovered by deterministic issuer-schedule repair. [Aggregate acceptance](summary.json) · [Execution notes](execution-notes.json) · [Checkout regressions](entry-regression)

A separate post-study control applies the same issuer-schedule repair to structured candidates and compares matched field IDs with both model pipelines. The main replay command verifies this calculation directly on the ten originals. [Paired model contribution](qualification/schedule-control.json)
