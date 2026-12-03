"""Public research extraction (pipeline & autonomous agent), offline replay and as-of query."""

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pdfplumber.utils.exceptions import PdfminerException
from pydantic import ValidationError

from quant_doc2db.agent.ledger import ResearchLedger
from quant_doc2db.agent.model import OpenAITransport
from quant_doc2db.agent.prompts import PIPELINE_DEFAULT_REPAIR_ROUNDS
from quant_doc2db.agent.runtime import ExecutionMode, run_agent
from quant_doc2db.contracts.agent import AgentTask


def add_agent_commands(commands: Any) -> None:
    parser = commands.add_parser(
        "agent", help="Auditable unstructured research extraction (pipeline and autonomous modes)"
    )
    actions = parser.add_subparsers(dest="agent_action", required=True)
    run = actions.add_parser(
        "run", help="Run sequential pipeline (default) or autonomous tool-planning extraction"
    )
    run.add_argument("source", type=Path)
    run.add_argument("--task", required=True)
    run.add_argument(
        "--kind", choices=("auto", "financial", "announcement", "research", "news"), default="auto"
    )
    run.add_argument(
        "--mode",
        choices=("pipeline", "agent"),
        default="pipeline",
        help="Execution mode: sequential pipeline + repair (default) or autonomous agent loop",
    )
    run.add_argument(
        "--max-repair-rounds",
        type=int,
        default=PIPELINE_DEFAULT_REPAIR_ROUNDS,
        help="Maximum targeted repair rounds in pipeline mode (0-3)",
    )
    run.add_argument(
        "--target-subject",
        dest="target_subjects",
        action="append",
        default=[],
        help="Optional target company/entity name (repeatable) enforced by subject gate",
    )
    run.add_argument("--base-url", required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--vision-model")
    run.add_argument("--api-key-env", default="MODEL_API_KEY")
    run.add_argument(
        "--egress-policy", choices=("external_allowed", "local_only"), default="external_allowed"
    )
    run.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="A NEW private directory; includes source and model responses",
    )
    run.add_argument(
        "--source-ref",
        help="Stable source URL or announcement identifier; never fetched by the agent",
    )
    run.add_argument("--public-available-at")
    run.add_argument("--received-at", help="Actual acquisition time, defaults to this local intake")
    run.add_argument("--issuer")
    run.add_argument("--period-end")
    run.add_argument("--max-steps", type=int, default=24)
    run.add_argument("--max-model-calls", type=int, default=40)
    run.add_argument("--max-total-tokens", type=int, default=120000)
    run.add_argument("--sqlite", type=Path)
    run.add_argument("--publish", action="store_true")
    replay = actions.add_parser(
        "replay", help="Re-execute tools using hash-bound recorded model responses; no API"
    )
    replay.add_argument("archive", type=Path)
    replay.add_argument("--output-dir", type=Path, required=True)
    replay.add_argument(
        "--source", type=Path, help="Optional matching original instead of archived bytes"
    )
    query = actions.add_parser(
        "query", help="Read all published research versions visible operationally at a cutoff"
    )
    query.add_argument("--sqlite", type=Path, required=True)
    query.add_argument("--as-of", required=True)


def run_agent_command(args: argparse.Namespace) -> int:
    ledger = None
    try:
        if args.agent_action == "query":
            if not args.sqlite.is_file():
                raise ValueError("LEDGER_NOT_FOUND")
            ledger = ResearchLedger(args.sqlite)
            query_result = ledger.query(datetime.fromisoformat(args.as_of))
            print(json.dumps(query_result, ensure_ascii=False, indent=2))
            return 0
        if args.agent_action == "replay":
            manifest = json.loads((args.archive / "run.json").read_bytes())
            task = AgentTask.model_validate_json(json.dumps(manifest["task"]))
            source = args.source or args.archive / (
                "source" + Path(manifest["original_name"]).suffix.lower()
            )
            ledger = ResearchLedger() if task.allow_publish else None
            mode: ExecutionMode = "pipeline" if manifest.get("mode") == "pipeline" else "agent"
            result = run_agent(
                source,
                task=task,
                output_dir=args.output_dir,
                model=manifest["model"],
                vision_model=manifest["vision_model"],
                replay_from=args.archive,
                ledger=ledger,
                mode=mode,
                max_repair_rounds=int(
                    manifest.get("max_repair_rounds", PIPELINE_DEFAULT_REPAIR_ROUNDS)
                ),
                target_subjects=tuple(manifest.get("target_subjects", ())),
            )
            expected = json.loads((args.archive / "result.json").read_bytes())
            for name in (
                "status",
                "stop_reason",
                "records",
                "all_versions",
                "checks",
                "published",
                "journal_sha256",
                "model_calls",
            ):
                if result[name] != expected[name]:
                    raise ValueError("REPLAY_RESULT_MISMATCH")
        else:
            if args.publish and (not args.sqlite or not args.public_available_at):
                raise ValueError("PUBLISH_REQUIRES_SQLITE_AND_PUBLIC_TIME")
            task = AgentTask.model_validate_json(
                json.dumps(
                    {
                        "objective": args.task,
                        "kind": args.kind,
                        "source_ref": args.source_ref or args.source.name,
                        "public_available_at": args.public_available_at,
                        "received_at": args.received_at or datetime.now(UTC).isoformat(),
                        "issuer_id": args.issuer,
                        "period_end": args.period_end,
                        "allow_publish": args.publish,
                        "max_steps": args.max_steps,
                        "max_model_calls": args.max_model_calls,
                        "max_total_tokens": args.max_total_tokens,
                    }
                )
            )
            if args.sqlite:
                ledger = ResearchLedger(args.sqlite)
            transport = OpenAITransport(
                args.base_url, args.api_key_env, egress_policy=args.egress_policy
            )
            mode_arg: ExecutionMode = "pipeline" if args.mode == "pipeline" else "agent"
            result = run_agent(
                args.source,
                task=task,
                output_dir=args.output_dir,
                model=args.model,
                vision_model=args.vision_model,
                transport=transport,
                ledger=ledger,
                mode=mode_arg,
                max_repair_rounds=args.max_repair_rounds,
                target_subjects=tuple(args.target_subjects),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "COMPLETED" else 4
    except (
        ValueError,
        OSError,
        RuntimeError,
        ValidationError,
        PdfminerException,
        sqlite3.Error,
    ) as exc:
        code = str(exc) if str(exc).replace("_", "").isalnum() else type(exc).__name__
        print(json.dumps({"error": code[:180], "publication_authorized": False}), file=sys.stderr)
        return 2
    finally:
        if ledger:
            ledger.close()
