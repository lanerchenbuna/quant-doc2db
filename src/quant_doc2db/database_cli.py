"""Explicit database commands, taking only the configured DSN environment variable name."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from quant_doc2db.adapters.object_store import LocalObjectStore
from quant_doc2db.adapters.repository import PostgresRepository
from quant_doc2db.application.configuration import load_config
from quant_doc2db.application.contracts import ContractError, parse_contract, read_contract_bytes
from quant_doc2db.application.database import DatabaseError, configured_dsn
from quant_doc2db.application.migrations import migrate, migration_status
from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.errors import ConfigError
from quant_doc2db.contracts.intake import IntakeRecord
from quant_doc2db.contracts.storage import CandidateWrite, ProcessingManifest


def add_database_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    db = commands.add_parser("db", help="Versioned migrations and candidate storage; never publish")
    actions = db.add_subparsers(dest="db_action", required=True)
    migration = actions.add_parser("migrate")
    migration.add_argument("--adopt-baseline", action="store_true")
    status = actions.add_parser("status")
    intake = actions.add_parser("import-intake")
    intake.add_argument("path", type=Path)
    run = actions.add_parser("ensure-run")
    run.add_argument("path", type=Path)
    run.add_argument(
        "--execution-mode", choices=("single_worker", "leased"), default="single_worker"
    )
    save = actions.add_parser("save-candidate")
    save.add_argument("path", type=Path)
    save.add_argument(
        "--owner", type=UUID, help="Only for an explicitly leased run: stable worker instance UUID"
    )
    read = actions.add_parser("read-bundle")
    read.add_argument("bundle_id", type=UUID)
    for parser in (migration, status, intake, run, save, read):
        parser.add_argument("--config", type=Path, default=Path("config/development.yaml"))


def run_database_command(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        dsn = configured_dsn(config.storage.database_dsn_env)
        if args.db_action == "migrate":
            print(
                json.dumps({"applied_versions": migrate(dsn, adopt_baseline=args.adopt_baseline)})
            )
        elif args.db_action == "status":
            print(json.dumps(migration_status(dsn)))
        else:
            repository = PostgresRepository(dsn, LocalObjectStore(Path(config.storage.object_root)))
            if args.db_action == "read-bundle":
                print(repository.read_bundle(args.bundle_id).model_dump_json())
                return 0
            document = parse_contract(read_contract_bytes(args.path))
            if args.db_action == "import-intake" and isinstance(document, IntakeRecord):
                result = repository.save_intake(document)
                print(json.dumps(asdict(result), default=str))
                return 0 if result.document_id else 4
            if args.db_action == "ensure-run" and isinstance(document, ProcessingManifest):
                print(
                    json.dumps(
                        {
                            "run_id": str(
                                repository.ensure_run(document, execution_mode=args.execution_mode)
                            )
                        }
                    )
                )
            elif args.db_action == "save-candidate" and isinstance(document, CandidateWrite):
                lease = repository.claim_lease(document.run_id, args.owner) if args.owner else None
                print(repository.save_candidate(document, lease).model_dump_json())
            else:
                raise ContractError("DATABASE_COMMAND_CONTRACT_MISMATCH")
        return 0
    except (ContractError, ConfigError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except (DatabaseError, SourceError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 3
