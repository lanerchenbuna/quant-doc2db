# quant-doc2db

English · [简体中文](README.zh-CN.md)

`quant-doc2db` is a Python library and CLI for extracting segment disclosures from SEC inline-XBRL filings and native-text Chinese financial-report PDFs. It checks reported amounts against consolidated statement totals and links each candidate to its source text or table cell. Use it to build an auditable dataset and see which disclosures still need review.

Version **0.2.5** is experimental. The default extraction path runs locally. SQLite supports single-machine use, and PostgreSQL 17 supports shared ledgers and point-in-time queries.

## Quickstart

You need Git, Python 3.12 and [uv](https://docs.astral.sh/uv/). From a shell, run:

```sh
git clone https://github.com/lanerchenbuna/quant-doc2db.git
cd quant-doc2db
uv sync --locked --no-dev
uv run --locked --no-dev quant-doc2db quickstart
```

The demo uses a bundled **synthetic** filing and an in-memory SQLite ledger. Look for `"status": "quickstart_passed"`. The initial candidate is quarantined for a positive intersegment elimination. Its printed deduction evidence supports a sign repair, and the new candidate passes verification. The demo requires no model credentials or Docker.

## Extract a filing

```sh
uv run --locked --no-dev quant-doc2db extract \
  src/quant_doc2db/resources/sec_10k_acme_2025.htm \
  --issuer CIK:0001999999 --provider deterministic --output acme.json
```

Replace the path and issuer with your own. For a PDF, also supply `--period-end YYYY-MM-DD`. The JSON includes the gate decision and its reasons. Exit code `4` means the filing requires review or was quarantined. For persistence, supply `--sqlite PATH` or `--dsn-env VARIABLE` and the verified disclosure timestamp with `--public-available-at`. Add `--publish` to publish a passing bundle to that ledger.

The same extraction is available through Python in the installed environment:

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

**Optional model extraction.** Supply `--provider openai --base-url URL --model NAME` for an OpenAI-compatible service. If it requires authentication, set your own secret in your shell and pass only its variable name with `--api-key-env MODEL_API_KEY`. Model extraction sends the selected sections to that endpoint, and an optional vision judge can receive PDF crops. For a loopback service, use `--egress-policy local_only`. The CLI does not load a project `.env`.

## Reproduce the benchmark

```sh
./scripts/reproduce_benchmark.sh
./scripts/reproduce_benchmark.sh --release-check
```

The first command restores 30 original SEC filings from a pinned public mirror and replays 70 model/filing evaluations across three successive cohorts. The second checks 100 evaluations on the current code, including separate label audits. Both use archived responses and make zero model requests. Allow about **2.31 GiB** for the first shard download. The scripts check source hashes and evidence spans, compare scores and gate decisions, and write reports under `artifacts/benchmark-replay/`. They require Bash and Git. [Archive selection](benchmarks/v6/selection.json) · [Latest frozen protocol](benchmarks/v6/qualification/protocol.json)

| Latest 10 held-out SEC issuers | Correct / 28 targets | Filings released | Incorrect / released facts |
|---|---:|---:|---:|
| Structured extraction with the same issuer-schedule repair | 16/28 | 6/10 | 0/16 |
| Qwen Plus with verification and repair | 23/28 | 7/10 | 1/19 |
| Qwen3.5-27B with verification and repair | 11/28 | 4/10 | 0/11 |

Plus recovered three fields during repair and lost none. Field review demand was **35.71%**. The one scored release error concerns two issuer captions for the same deduction. A separate post-study caption audit scores 24/28 and 0/19. The original 23/28 remains the prospective result. These are manufacturing issuers, with source labels transcribed before inference by the implementing agent. Independent human adjudication is pending. The SEC recall and review thresholds for v0.3.0 remain open. [Per-filing results](benchmarks/v6/qualification/results) · [Matched control](benchmarks/v6/qualification/schedule-control.json) · [Caption audit](benchmarks/v6/qualification/caption-erratum.json)

## Help and license

Run `uv run --locked --no-dev quant-doc2db --help` for commands. For reproducible bugs, include the command, version and a public filing reference. Keep credentials and private filings local. [GitHub Issues](https://github.com/lanerchenbuna/quant-doc2db/issues)

The code is licensed under Apache-2.0. Original filings are obtained separately from their sources. [License](LICENSE)
