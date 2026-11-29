"""CLI entrypoint for `quant-doc2db benchmark run` (`W5.3` / `M3`)."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_doc2db.anchoring.ixbrl import AnchorParseError
from quant_doc2db.evaluation.benchmark import render_benchmark_markdown, run_three_arm_benchmark
from quant_doc2db.extraction.extractor import ExtractionEgressError


def add_benchmark_commands(subparsers: Any) -> None:
    bench = subparsers.add_parser(
        "benchmark",
        help="Run reproducible dual-market 3-arm ablation benchmark (SEC 10-K + CN A-share)",
    )
    actions = bench.add_subparsers(dest="action", required=True)
    run_p = actions.add_parser("run", help="Execute 3-arm ablation and emit JSON / Markdown report")
    run_p.add_argument(
        "--project-root",
        type=Path,
        default=Path("."),
        help="Repository root containing benchmarks/v2/ (default: current directory)",
    )
    run_p.add_argument(
        "--market",
        choices=("auto", "all", "us", "cn"),
        default="all",
        help="Corpus slice: all/auto (US + CN), us, cn; missing sources remain failures",
    )
    run_p.add_argument(
        "--provider",
        choices=("untagged_table", "openai"),
        default="untagged_table",
        help="untagged_table (offline XBRL-stripped baseline) or openai (cloud/local Qwen/GPT API)",
    )
    run_p.add_argument(
        "--base-url",
        default=None,
        help="OpenAI-compatible endpoint URL (e.g. https://dashscope.aliyuncs.com/compatible-mode/v1)",
    )
    run_p.add_argument(
        "--model",
        default=None,
        help="Extraction model name when --provider=openai (e.g. qwen-plus, gpt-4o-mini)",
    )
    run_p.add_argument(
        "--vision-model",
        default=None,
        help="Multimodal Vision judge model name (e.g. qwen-vl-max, qwen3-vl-plus, gpt-4o)",
    )
    run_p.add_argument(
        "--api-key-env",
        default=None,
        help="Environment variable holding the API Bearer key (e.g. DASHSCOPE_API_KEY)",
    )
    run_p.add_argument(
        "--egress-policy",
        choices=("external_allowed", "local_only"),
        default="external_allowed",
        help="Allow cloud APIs (default) or restrict strictly to localhost",
    )
    run_p.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write full JSON benchmark report",
    )
    run_p.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional path to write GitHub-Flavored Markdown benchmark tables",
    )
    for flag in ("input-rate", "output-rate", "vision-input-rate", "vision-output-rate"):
        run_p.add_argument(
            f"--{flag}",
            type=Decimal,
            default=None,
            help="USD per million tokens; omitted means unknown cost",
        )
    run_p.add_argument("--pricing-source", default=None)
    run_p.add_argument("--max-filings", type=int, default=None, help="Explicit smoke-test subset")
    run_p.add_argument(
        "--document-id",
        action="append",
        default=None,
        help="Reproduce a particular filing; repeat for a subset",
    )
    run_p.add_argument("--corpus-dir", type=Path, default=None)
    run_p.add_argument("--cache-dir", type=Path, default=None)
    run_p.add_argument("--checkpoint", type=Path, default=None)
    run_p.add_argument(
        "--replay-only",
        action="store_true",
        help="Require cached model responses; never make network calls",
    )


def run_benchmark_command(args: argparse.Namespace) -> int:
    try:
        summary = run_three_arm_benchmark(
            project_root=args.project_root.resolve(),
            corpus_dir=args.corpus_dir,
            market=args.market,
            provider=args.provider,
            base_url=args.base_url,
            model_name=args.model,
            vision_model_name=args.vision_model,
            api_key_env=args.api_key_env,
            data_egress_policy=args.egress_policy,
            input_rate=args.input_rate,
            output_rate=args.output_rate,
            vision_input_rate=args.vision_input_rate,
            vision_output_rate=args.vision_output_rate,
            pricing_source=args.pricing_source,
            max_filings=args.max_filings,
            cache_dir=args.cache_dir,
            checkpoint=args.checkpoint,
            replay_only=args.replay_only,
            document_ids=args.document_id,
        )
    except (AnchorParseError, ExtractionEgressError, FileNotFoundError, ValueError) as exc:
        code = getattr(exc, "reason_code", "BENCHMARK_EXECUTION_FAILED")
        print(
            json.dumps({"error_code": code, "stage": "benchmark", "retryable": False}),
            file=sys.stderr,
        )
        return 2

    json_txt = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json_txt + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(render_benchmark_markdown(summary), encoding="utf-8")
    print(json_txt)

    if not summary["completed_without_errors"]:
        return 3
    return 4 if summary["arms"]["anchored_verified_repaired"]["auto_released_bad_facts"] else 0
