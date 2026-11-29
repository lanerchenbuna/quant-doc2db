"""Read-only CLI subcommands for deterministic rule DSL compilation checks (v2 & v3)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from quant_doc2db.validation.compiler import (
    RuleCompileError,
    RuleCompiler,
    _parse_strict_yaml_node,
)
from quant_doc2db.validation.generalized_verifier import SegmentRuleCompiler


def add_rules_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    rules = commands.add_parser("rules", help="Compile and validate rule DSL specifications")
    actions = rules.add_subparsers(dest="rules_action", required=True)
    check = actions.add_parser("check", help="Compile rule YAML and reject unsafe/invalid ASTs")
    check.add_argument("path", type=Path)


def run_rules_command(args: argparse.Namespace) -> int:
    try:
        try:
            raw = args.path.read_bytes()
        except OSError as exc:
            raise RuleCompileError("RULES_FILE_UNREADABLE") from exc
        peek = _parse_strict_yaml_node(raw)
        ver = peek.get("version")
        if ver == 3:
            seg = SegmentRuleCompiler.compile_bytes(raw)
            print(
                json.dumps(
                    {
                        "status": "valid",
                        "dsl_version": seg.dsl_version,
                        "ruleset_id": seg.ruleset_id,
                        "rule_version": seg.rule_version,
                        "ruleset_sha256": seg.ruleset_sha256,
                        "supported_domains": sorted(seg.supported_domains),
                        "rule_ids": [rule.rid for rule in seg.rules],
                        "unit_aliases": list(seg.normalization.unit_scale),
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        compiled = RuleCompiler.compile(raw)
    except RuleCompileError as exc:
        print(json.dumps(exc.public_dict(), ensure_ascii=False), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "valid",
                "dsl_version": compiled.dsl_version,
                "ruleset_id": compiled.ruleset_id,
                "rule_version": compiled.rule_version,
                "ruleset_sha256": compiled.ruleset_sha256,
                "field_count": len(compiled.field_labels),
                "rule_ids": [rule.rid for rule in compiled.rules],
                "unit_aliases": list(compiled.normalization.unit_scale),
            },
            ensure_ascii=False,
        )
    )
    return 0
