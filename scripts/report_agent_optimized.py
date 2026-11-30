"""Descriptive paired/source-family diagnostics, separate from the frozen field scorer."""

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


def read(path: Path) -> Any:
    return json.loads(path.read_bytes())


def report(suite: Path, archive: Path) -> dict[str, Any]:
    summary = read(archive / "summary.json")
    manifest = read(suite / "manifest.json")
    source = {r["id"]: r for r in manifest["documents"]}
    diagnostics: dict[str, Any] = {
        "arms": {},
        "paired": {},
        "source_family_note": (
            "Families are issuer/publisher groups, not independent fields. "
            "Each family has one source here; no significance claim."
        ),
    }
    for arm, result in summary["arms"].items():
        cases = result["cases"]
        domains: dict[str, Any] = {}
        families: dict[str, Any] = {}
        for case in cases:
            for grouping, key in (
                (domains, case["kind"]),
                (families, source[case["document_id"]].get("source_family", case["document_id"])),
            ):
                item = grouping.setdefault(key, Counter())
                for metric in (
                    "targets",
                    "correct_fields",
                    "correct_and_grounded",
                    "model_calls",
                    "input_tokens",
                    "output_tokens",
                    "supported_fields",
                    "supported_wrong_fields",
                ):
                    item[metric] += case[metric]
        stops: Counter[str] = Counter()
        actions: Counter[str] = Counter()
        errors: Counter[str] = Counter()
        revisions = empty = vision = 0
        for row in source.values():
            directory = archive / arm / row["id"]
            run = read(directory / "result.json")
            stops[run.get("stop_reason", run["status"])] += 1
            empty += not bool(run["records"])
            revisions += sum(bool(r.get("replaces")) for r in run["all_versions"])
            vision += sum(c["purpose"] == "vision" for c in run["model_calls"])
            for line in (directory / "journal.jsonl").read_text().splitlines():
                entry = json.loads(line)
                actions[entry["action"].get("tool", "invalid")] += 1
                if error := entry["result"].get("error"):
                    errors[error] += 1
                for error_row in entry["result"].get("record_errors", []):
                    errors[error_row["error"]] += 1
        diagnostics["arms"][arm] = {
            "domains": domains,
            "families": families,
            "family_macro_recall": sum(
                c["correct_fields"] / c["targets"] for c in families.values()
            )
            / len(families),
            "stop_reasons": stops,
            "actions": actions,
            "errors": errors,
            "revision_versions": revisions,
            "empty_documents": empty,
            "vision_calls": vision,
        }
    byarm = {
        arm: {c["document_id"]: set(c["correct_target_ids"]) for c in data["cases"]}
        for arm, data in summary["arms"].items()
    }
    gained, lost = [], []
    for row in source.values():
        key = row["id"]
        gained.extend(sorted(byarm["agent"][key] - byarm["fixed"][key]))
        lost.extend(sorted(byarm["fixed"][key] - byarm["agent"][key]))
    diagnostics["paired"] = {
        "agent_only": gained,
        "fixed_only": lost,
        "net_agent_minus_fixed": len(gained) - len(lost),
    }
    return diagnostics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(
        json.dumps(report(args.suite, args.archive), ensure_ascii=False, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
