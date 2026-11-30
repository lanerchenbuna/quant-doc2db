"""Public CLI for configuration, contracts and local source intake."""

import argparse
import json
import sys
from pathlib import Path

from quant_doc2db import __version__
from quant_doc2db.agent_cli import add_agent_commands, run_agent_command
from quant_doc2db.application.configuration import load_config
from quant_doc2db.application.contracts import (
    ContractError,
    check_candidate_ir,
    check_patch_base,
    parse_contract,
    read_contract_bytes,
)
from quant_doc2db.benchmark_cli import add_benchmark_commands, run_benchmark_command
from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.config import AppConfig
from quant_doc2db.contracts.errors import ConfigError
from quant_doc2db.contracts.patch import PatchProposal
from quant_doc2db.contracts.registry import CONTRACTS, contract_schema
from quant_doc2db.database_cli import add_database_commands, run_database_command
from quant_doc2db.extract_cli import add_extract_command, run_extract_command
from quant_doc2db.parse_cli import add_parse_commands, run_parse_command
from quant_doc2db.pipeline_cli import add_pipeline_commands, run_pipeline_command
from quant_doc2db.query_cli import add_query_commands, run_query_or_snapshot_command
from quant_doc2db.quickstart_cli import (
    add_quickstart_and_eval_commands,
    run_quickstart_or_eval_command,
)
from quant_doc2db.rules_cli import add_rules_commands, run_rules_command
from quant_doc2db.source_cli import add_source_commands, run_source_command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quant-doc2db")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    config = commands.add_parser("config", help="Validate application configuration")
    actions = config.add_subparsers(dest="action", required=True)
    check = actions.add_parser("check")
    check.add_argument("path", type=Path)
    actions.add_parser("schema")
    contract = commands.add_parser("contract", help="Read-only versioned domain contract checks")
    contract_actions = contract.add_subparsers(dest="action", required=True)
    contract_actions.add_parser("list")
    schema = contract_actions.add_parser("schema")
    schema.add_argument("version", choices=sorted(CONTRACTS))
    contract_check = contract_actions.add_parser("check")
    contract_check.add_argument("path", type=Path)
    contract_check.add_argument(
        "--ir", type=Path, help="Validate RawCandidate references to this IR"
    )
    contract_check.add_argument(
        "--base", type=Path, help="Validate PatchProposal against this baseline"
    )
    add_source_commands(commands)
    add_database_commands(commands)
    add_rules_commands(commands)
    add_query_commands(commands)
    add_pipeline_commands(commands)
    add_parse_commands(commands)
    add_quickstart_and_eval_commands(commands)
    add_extract_command(commands)
    add_benchmark_commands(commands)
    add_agent_commands(commands)
    args = parser.parse_args(argv)
    if args.command == "agent":
        return run_agent_command(args)
    if args.command == "benchmark":
        return run_benchmark_command(args)
    if args.command == "extract":
        return run_extract_command(args)
    if args.command in {"quickstart", "anchor", "evaluate"}:
        return run_quickstart_or_eval_command(args)
    if args.command in {"parse", "backproject", "localize"}:
        return run_parse_command(args)
    if args.command == "rules":
        return run_rules_command(args)
    if args.command == "db":
        return run_database_command(args)
    if args.command in {"snapshot", "query"}:
        return run_query_or_snapshot_command(args)
    if args.command in {"process", "publish", "inspect"}:
        return run_pipeline_command(args)
    if args.command in {"ingest", "intake", "object"}:
        return run_source_command(args)
    if args.command == "contract":
        try:
            if args.action == "list":
                print(json.dumps(sorted(CONTRACTS)))
            elif args.action == "schema":
                print(json.dumps(contract_schema(args.version), ensure_ascii=False, indent=2))
            else:
                document = parse_contract(read_contract_bytes(args.path))
                checks = []
                if args.ir:
                    if not isinstance(document, RawCandidate):
                        raise ContractError("IR_CHECK_REQUIRES_RAW_CANDIDATE")
                    check_candidate_ir(document, read_contract_bytes(args.ir))
                    checks.append("ir_references")
                if args.base:
                    if not isinstance(document, PatchProposal):
                        raise ContractError("BASE_CHECK_REQUIRES_PATCH_PROPOSAL")
                    check_patch_base(document, read_contract_bytes(args.base))
                    checks.append("baseline_binding")
                print(
                    json.dumps(
                        {
                            "status": "contract_valid",
                            "schema_version": document.model_dump()["schema_version"],
                            "reference_checks": checks,
                            "publication_authorized": False,
                        }
                    )
                )
        except ContractError as exc:
            print(exc.report.model_dump_json(), file=sys.stderr)
            return 2
        except ValueError:
            print(
                ContractError("REFERENCE_VALIDATION_FAILED").report.model_dump_json(),
                file=sys.stderr,
            )
            return 2
        return 0
    if args.action == "schema":
        print(json.dumps(AppConfig.model_json_schema(), ensure_ascii=False, indent=2))
        return 0
    try:
        config_data = load_config(args.path)
    except ConfigError as exc:
        print(exc.report.model_dump_json(), file=sys.stderr)
        return 2
    print(json.dumps({"status": "valid", "schema_version": config_data.schema_version}))
    return 0
