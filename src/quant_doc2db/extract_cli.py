"""End-to-end `quant-doc2db extract` CLI for SEC 10-K/10-Q iXBRL & A-share PDF filings."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

from quant_doc2db.adapters.sqlite_ledger import LedgerError, SqliteLedger
from quant_doc2db.anchoring.ixbrl import AnchorParseError
from quant_doc2db.extraction.extractor import ExtractionEgressError
from quant_doc2db.ports.generalized_ledger import GeneralizedLedgerPort
from quant_doc2db.sdk import extract_filing


def add_extract_command(subparsers: Any) -> None:
    ext = subparsers.add_parser(
        "extract",
        help="Extract & verify segment/footnote disclosures against structured truth anchors",
    )
    ext.add_argument("path", type=Path, help="Path to SEC iXBRL (.htm/.xhtml) or A-share PDF")
    ext.add_argument("--issuer", required=True, help="Canonical issuer identifier")
    ext.add_argument(
        "--period-end",
        default=None,
        help="Target period end YYYY-MM-DD (required for PDF; auto-detected for iXBRL if omitted)",
    )
    ext.add_argument(
        "--provider",
        choices=("auto", "openai", "deterministic"),
        default="auto",
        help="Extraction mode: cloud/local OpenAI-compatible API, deterministic, or auto",
    )
    ext.add_argument(
        "--base-url",
        default=None,
        help="OpenAI-compatible API base URL (e.g. https://dashscope.aliyuncs.com/compatible-mode/v1)",
    )
    ext.add_argument(
        "--model",
        default=None,
        help="Text/JSON extraction model name (e.g. qwen-plus, gpt-4o-mini, gemini-2.5-flash)",
    )
    ext.add_argument(
        "--vision-model",
        default=None,
        help="Multimodal Vision judge model name (e.g. qwen-vl-max, qwen3-vl-plus, gpt-4o)",
    )
    ext.add_argument(
        "--api-key-env",
        default=None,
        help="Environment variable holding the API Bearer token (e.g. DASHSCOPE_API_KEY)",
    )
    ext.add_argument(
        "--egress-policy",
        choices=("external_allowed", "local_only"),
        default="external_allowed",
        help="Allow cloud API endpoints (default) or restrict strictly to localhost",
    )
    ext.add_argument(
        "--sqlite",
        type=Path,
        default=None,
        help="Optional SQLite ledger path to persist anchors, bundle, and verification receipt",
    )
    ext.add_argument(
        "--dsn-env",
        default=None,
        help="Optional env var holding PostgreSQL 17 DSN for generalized ledger persistence",
    )
    ext.add_argument(
        "--public-available-at",
        default="2026-04-01T00:00:00+00:00",
        help="Aware ISO-8601 public disclosure timestamp when persisting to a ledger",
    )
    ext.add_argument(
        "--publish",
        action="store_true",
        help="Publish release in ledger if verification overall_status == PASS",
    )
    ext.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write full JSON extraction & verification summary",
    )


def run_extract_command(args: argparse.Namespace) -> int:
    try:
        p_end = date.fromisoformat(args.period_end) if args.period_end else None
    except ValueError:
        print(
            json.dumps({"error_code": "INVALID_PERIOD_END_DATE", "retryable": False}),
            file=sys.stderr,
        )
        return 2

    if args.sqlite is not None and args.dsn_env is not None:
        print(
            json.dumps({"error_code": "MUTUALLY_EXCLUSIVE_LEDGER_TARGETS", "retryable": False}),
            file=sys.stderr,
        )
        return 2

    ledger: GeneralizedLedgerPort | None = None
    try:
        if args.sqlite is not None:
            args.sqlite.parent.mkdir(parents=True, exist_ok=True)
            ledger = SqliteLedger(args.sqlite)
        elif args.dsn_env is not None:
            dsn = os.environ.get(args.dsn_env, "").strip()
            if not dsn:
                print(
                    json.dumps({"error_code": "MISSING_DATABASE_DSN_ENV", "retryable": False}),
                    file=sys.stderr,
                )
                return 2
            from quant_doc2db.sdk import open_generalized_ledger

            ledger = open_generalized_ledger(dsn=dsn)

        summary = extract_filing(
            args.path,
            issuer_id=args.issuer,
            period_end=p_end,
            provider=args.provider,
            base_url=args.base_url,
            model_name=args.model,
            vision_model_name=args.vision_model,
            api_key_env=args.api_key_env,
            data_egress_policy=args.egress_policy,
            ledger=ledger,
            public_available_at=args.public_available_at,
            publish=bool(args.publish),
        )
    except (AnchorParseError, ExtractionEgressError, LedgerError, ValueError) as exc:
        code = getattr(exc, "reason_code", "EXTRACTION_FAILED")
        print(
            json.dumps({"error_code": code, "stage": "extract", "retryable": False}),
            file=sys.stderr,
        )
        return 2
    finally:
        if ledger is not None:
            ledger.close()

    rendered = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if summary["verification"]["overall_status"] == "PASS" else 4
