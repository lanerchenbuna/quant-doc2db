"""CLI commands for snapshot management and separate operational/market PIT queries."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from uuid import UUID

from quant_doc2db.application.configuration import load_config
from quant_doc2db.application.contracts import ContractError, read_contract_bytes
from quant_doc2db.application.database import DatabaseError, configured_dsn
from quant_doc2db.application.query import QueryService, parse_aware_cutoff
from quant_doc2db.contracts.errors import ConfigError


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD date") from exc


def add_query_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    snap = commands.add_parser(
        "snapshot", help="Create, freeze, or inspect immutable market snapshots"
    )
    snap_actions = snap.add_subparsers(dest="snapshot_action", required=True)

    snap_create = snap_actions.add_parser("create")
    snap_create.add_argument("--name", type=str, help="Unique snapshot name")
    snap_create.add_argument(
        "--release",
        dest="releases",
        type=UUID,
        action="append",
        default=[],
        help="Explicit release UUID to include (repeatable)",
    )
    snap_create.add_argument(
        "--manifest",
        type=Path,
        help="Optional JSON file containing {'name': ..., 'release_ids': [...]}",
    )
    snap_create.add_argument(
        "--freeze", action="store_true", help="Atomically freeze after creating"
    )

    snap_freeze = snap_actions.add_parser("freeze")
    snap_freeze.add_argument("snapshot_id", type=UUID)

    snap_inspect = snap_actions.add_parser("inspect")
    snap_inspect.add_argument("snapshot_id", type=UUID)

    for p in (snap_create, snap_freeze, snap_inspect):
        p.add_argument("--config", type=Path, default=Path("config/development.yaml"))

    query = commands.add_parser("query", help="Execute operational or market point-in-time queries")
    query_actions = query.add_subparsers(dest="query_mode", required=True)

    op = query_actions.add_parser("operational")
    op.add_argument("--issuer", required=True, type=str)
    op.add_argument("--issuer-namespace", type=str, default=None)
    op.add_argument("--as-of-date", required=True, type=_parse_iso_date)
    op.add_argument("--cutoff", required=True, type=str)
    op.add_argument("--config", type=Path, default=Path("config/development.yaml"))

    mkt = query_actions.add_parser("market")
    mkt.add_argument("--snapshot", required=True, type=UUID)
    mkt.add_argument("--issuer", required=True, type=str)
    mkt.add_argument("--issuer-namespace", type=str, default=None)
    mkt.add_argument("--as-of-date", required=True, type=_parse_iso_date)
    mkt.add_argument("--cutoff", required=True, type=str)
    mkt.add_argument("--config", type=Path, default=Path("config/development.yaml"))


def run_query_or_snapshot_command(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        dsn = configured_dsn(config.storage.database_dsn_env)
        service = QueryService(dsn)

        if args.command == "snapshot":
            if args.snapshot_action == "create":
                name: str | None = args.name
                releases: list[UUID] = list(args.releases)
                if args.manifest is not None:
                    if name is not None or releases:
                        raise ContractError("SNAPSHOT_INPUT_AMBIGUOUS")
                    try:
                        payload = json.loads(read_contract_bytes(args.manifest).decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ContractError("SNAPSHOT_MANIFEST_INVALID")
                        raw_name = payload.get("name")
                        raw_ids = payload.get("release_ids")
                        if not isinstance(raw_name, str) or not isinstance(raw_ids, list):
                            raise ContractError("SNAPSHOT_MANIFEST_INVALID")
                        name = raw_name
                        releases = [UUID(str(item)) for item in raw_ids]
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        if isinstance(exc, ContractError):
                            raise
                        raise ContractError("SNAPSHOT_MANIFEST_INVALID") from exc
                if name is None:
                    raise ContractError("SNAPSHOT_NAME_REQUIRED")
                summary = service.create_snapshot(name, releases, freeze=args.freeze)
                print(summary.model_dump_json())
                return 0
            if args.snapshot_action == "freeze":
                print(service.freeze_snapshot(args.snapshot_id).model_dump_json())
                return 0
            print(service.read_frozen_snapshot(args.snapshot_id).model_dump_json())
            return 0

        cutoff = parse_aware_cutoff(args.cutoff)
        if args.query_mode == "operational":
            result = service.query_operational(
                args.issuer,
                args.as_of_date,
                cutoff,
                issuer_namespace=args.issuer_namespace,
            )
        else:
            result = service.query_market(
                args.snapshot,
                args.issuer,
                args.as_of_date,
                cutoff,
                issuer_namespace=args.issuer_namespace,
            )
        print(result.model_dump_json())
        return 0
    except (ContractError, ConfigError) as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    except DatabaseError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 3
