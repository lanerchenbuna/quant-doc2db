"""Local source command composition; no database, model or publication side effects."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from quant_doc2db.adapters.intake_catalog import LocalIntakeCatalog
from quant_doc2db.adapters.object_store import LocalObjectStore, immutable_write
from quant_doc2db.application.canonical import canonical_bytes
from quant_doc2db.application.configuration import load_config
from quant_doc2db.application.contracts import ContractError, parse_contract, read_contract_bytes
from quant_doc2db.application.ingestion import SourceService
from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.errors import ConfigError, ErrorCode
from quant_doc2db.contracts.intake import SourceIntake


def add_source_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ingest = commands.add_parser("ingest", help="Import a local PDF into immutable storage")
    ingest.add_argument("pdf", type=Path)
    ingest.add_argument("--metadata", type=Path, required=True)
    ingest.add_argument("--config", type=Path, default=Path("config/development.yaml"))
    intake = commands.add_parser("intake", help="Read immutable local intake receipts")
    intake_actions = intake.add_subparsers(dest="action", required=True)
    listing = intake_actions.add_parser("list")
    show = intake_actions.add_parser("show")
    show.add_argument("intake_id", type=UUID)
    for command in (listing, show):
        command.add_argument("--config", type=Path, default=Path("config/development.yaml"))
    objects = commands.add_parser("object", help="Verify or export original bytes by SHA-256")
    object_actions = objects.add_subparsers(dest="action", required=True)
    verify = object_actions.add_parser("verify")
    get = object_actions.add_parser("get")
    get.add_argument("--output", type=Path, required=True)
    for command in (verify, get):
        command.add_argument("sha256")
        command.add_argument("--config", type=Path, default=Path("config/development.yaml"))


def run_source_command(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        store = LocalObjectStore(Path(config.storage.object_root))
        catalog = LocalIntakeCatalog(store.root / "intake")
        if args.command == "ingest":
            request = parse_contract(read_contract_bytes(args.metadata))
            if not isinstance(request, SourceIntake):
                raise ContractError("SOURCE_INTAKE_REQUIRED")
            record = SourceService(store, catalog).ingest(args.pdf, request)
            print(canonical_bytes(record).decode("utf-8"))
            return 0 if record.route == "READY" else 4
        if args.command == "intake":
            records = catalog.list_records()
            if args.action == "show":
                selected = [r for r in records if r.intake_id == args.intake_id]
                if not selected:
                    raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "INTAKE_NOT_FOUND")
                print(canonical_bytes(selected[0]).decode("utf-8"))
            else:
                summaries = [
                    {
                        "intake_id": str(r.intake_id),
                        "source_version_id": str(r.source_version_id),
                        "route": r.route,
                        "received_at": r.received_at.isoformat(),
                        "duplicate_of": str(r.duplicate_of) if r.duplicate_of else None,
                    }
                    for r in sorted(records, key=lambda r: (r.received_at, str(r.intake_id)))
                ]
                print(json.dumps(summaries))
            return 0
        raw = store.get_bytes(args.sha256)
        if args.action == "get":
            # A matching export is idempotent; different existing bytes are never replaced.
            immutable_write(args.output, raw)
        print(
            json.dumps(
                {
                    "status": "exported" if args.action == "get" else "verified",
                    "sha256": args.sha256,
                    "byte_length": len(raw),
                }
            )
        )
        return 0
    except (ConfigError, ContractError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except SourceError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2 if exc.report.error_code == ErrorCode.SOURCE_INPUT_INVALID else 3
    except OSError:
        print(
            SourceError(ErrorCode.STORAGE_FAILED, "LOCAL_IO_FAILED").report.model_dump_json(),
            file=sys.stderr,
        )
        return 3
