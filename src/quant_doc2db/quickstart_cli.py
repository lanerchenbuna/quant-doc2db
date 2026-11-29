"""CLI commands for zero-Docker `quickstart`, `anchor ixbrl`, and `evaluate`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import uuid4

from quant_doc2db.anchoring.ixbrl import AnchorParseError, InlineXBRLAnchorAdapter
from quant_doc2db.evaluation.metrics import EvaluationInput, compute_evaluation_metrics
from quant_doc2db.sdk import run_quickstart_demo


def add_quickstart_and_eval_commands(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    qs = commands.add_parser(
        "quickstart",
        help="Run zero-Docker end-to-end SEC 10-K anchored extraction, sign-repair & PIT demo",
    )
    qs.add_argument(
        "--sqlite-output",
        type=Path,
        default=None,
        help="Optional path to persist the demo SQLite PIT ledger",
    )

    anc = commands.add_parser(
        "anchor", help="Extract structured truth anchors from iXBRL filings (zero LLM)"
    )
    anc_actions = anc.add_subparsers(dest="anchor_action", required=True)
    ix = anc_actions.add_parser("ixbrl", help="Parse SEC Inline XBRL (.htm/.xhtml) anchors")
    ix.add_argument("path", type=Path)
    ix.add_argument("--issuer", required=True)
    ix.add_argument("--output", type=Path, default=None)

    ev = commands.add_parser(
        "evaluate",
        help="Compute end-to-end recall (BS024), grounding accuracy, bad-release rate, and VAF/$",
    )
    ev.add_argument("input_path", type=Path)


def run_quickstart_or_eval_command(args: argparse.Namespace) -> int:
    if args.command == "quickstart":
        target: Path | str = args.sqlite_output if args.sqlite_output is not None else ":memory:"
        summary = run_quickstart_demo(sqlite_path=target)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "anchor":
        try:
            anchor_set = InlineXBRLAnchorAdapter.parse_file(
                args.path, document_version_id=uuid4(), issuer_id=args.issuer
            )
        except AnchorParseError as exc:
            print(
                json.dumps({"error_code": "ANCHOR_PARSE_FAILED", "reason_code": exc.reason_code}),
                file=sys.stderr,
            )
            return 2
        rendered = anchor_set.model_dump_json(indent=2)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return 0

    if args.command == "evaluate":
        try:
            raw = args.input_path.read_text(encoding="utf-8")
            inp = EvaluationInput.model_validate_json(raw)
            report = compute_evaluation_metrics(inp)
        except Exception:
            print(
                json.dumps(
                    {"error_code": "EVALUATION_INPUT_INVALID", "stage": "evaluate"},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        print(report.model_dump_json(indent=2))
        return 0

    return 2
