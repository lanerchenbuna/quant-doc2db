"""CLI commands for M1 manual_fixture processing, trusted publication, and inspection."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from quant_doc2db.adapters.object_store import LocalObjectStore
from quant_doc2db.application.configuration import load_config
from quant_doc2db.application.contracts import ContractError, read_contract_bytes
from quant_doc2db.application.database import DatabaseError, configured_dsn
from quant_doc2db.application.publish import Publisher, PublishError
from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.errors import ConfigError
from quant_doc2db.orchestration.manual_pipeline import InspectionService, ManualFixtureService
from quant_doc2db.validation.compiler import RuleCompileError, RuleCompiler

DEFAULT_RULES_PATH = Path("rules/balance_sheet.yaml")


def add_pipeline_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    proc = commands.add_parser(
        "process",
        help="Validate, normalize, seal, and record receipts for manual_fixture candidates",
    )
    proc.add_argument("--document-id", required=True, type=UUID)
    proc.add_argument("--ir", required=True, type=Path, help="Path to document_ir.v1.json")
    proc.add_argument(
        "--candidate",
        dest="candidates",
        required=True,
        type=Path,
        action="append",
        help="Path to raw_candidate.v1.json (repeatable per column)",
    )
    proc.add_argument(
        "--rounding-mode",
        choices=("nearest", "truncated", "unspecified", "exact"),
        default="nearest",
    )
    proc.add_argument(
        "--rounding-basis",
        type=str,
        default="manual_fixture_reported_precision",
    )
    proc.add_argument("--difference-explanation", type=str, default=None)
    proc.add_argument(
        "--restatement-evidence-id",
        dest="restatement_evidence_ids",
        type=UUID,
        action="append",
        default=[],
    )
    proc.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)
    proc.add_argument("--config", type=Path, default=Path("config/development.yaml"))

    pub = commands.add_parser(
        "publish",
        help="Publish a sealed bundle with a verified PASS receipt (requires runtime.mode=publish)",
    )
    pub.add_argument("--bundle-id", required=True, type=UUID)
    pub.add_argument("--receipt-id", required=True, type=UUID)
    pub.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)
    pub.add_argument("--config", type=Path, default=Path("config/development.yaml"))

    insp = commands.add_parser(
        "inspect",
        help="Inspect run checkpoints/attempts or bundle facts/receipts/releases",
    )
    target = insp.add_mutually_exclusive_group(required=True)
    target.add_argument("--run-id", type=UUID)
    target.add_argument("--bundle-id", type=UUID)
    insp.add_argument("--config", type=Path, default=Path("config/development.yaml"))


def run_pipeline_command(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        dsn = configured_dsn(config.storage.database_dsn_env)
        store = LocalObjectStore(Path(config.storage.object_root))

        if args.command == "inspect":
            inspector = InspectionService(dsn, store)
            payload = (
                inspector.inspect_run(args.run_id)
                if args.run_id is not None
                else inspector.inspect_bundle(args.bundle_id)
            )
            print(json.dumps(payload, ensure_ascii=False))
            return 0

        ruleset = RuleCompiler.compile_file(args.rules)

        if args.command == "publish":
            if config.runtime.mode != "publish":
                raise ConfigError("SHADOW_MODE_FORBIDS_PUBLICATION")
            release = Publisher(dsn, store, ruleset).publish(args.bundle_id, args.receipt_id)
            print(release.model_dump_json())
            return 0

        if config.runtime.processing_mode != "manual_fixture":
            raise ConfigError("PDF_MODE_NOT_IMPLEMENTED_IN_M1")
        ir_bytes = read_contract_bytes(args.ir)
        cand_bytes_list = [read_contract_bytes(p) for p in args.candidates]
        basis = args.rounding_basis if args.rounding_mode in {"nearest", "exact"} else None
        report = ManualFixtureService(dsn, store, ruleset).process_document(
            document_id=args.document_id,
            ir_bytes=ir_bytes,
            candidate_payloads=cand_bytes_list,
            rounding_mode=args.rounding_mode,
            rounding_basis=basis,
            difference_explanation=args.difference_explanation,
            restatement_evidence_ids=tuple(args.restatement_evidence_ids),
        )
        print(report.model_dump_json())
        return 0 if all(col.overall_status == "PASS" for col in report.columns) else 4
    except RuleCompileError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except (ContractError, ConfigError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except PublishError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2 if exc.report.error_code in {"CONFIG_INVALID", "CONTRACT_INVALID"} else 3
    except (DatabaseError, SourceError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 3
