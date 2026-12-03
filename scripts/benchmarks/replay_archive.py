"""Replay registered SEC archive experiments using only original filings and cached model output."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ARCHIVE_PATCHES = (
    ("agent_v3", "ag5a/reconstruct-ag4b.patch"),
    ("agent_v2", "ag4a/reconstruct-agent-v2.patch"),
    ("agent_v1", "agent-real-v2/reconstruct-agent-v1.patch"),
    ("pre_agent", "agent-v1/reconstruct-financial-0.2.5.patch"),
    ("pre_cn4", "cn_research/improvement/reconstruct-pre-cn4.patch"),
    ("pre_cn", "cn_research/reconstruct-pre-cn.patch"),
    ("confirmation", "v6/reconstruct-confirmation.patch"),
    ("v6", "v6/reconstruct-v6.patch"),
    ("prior", "v6/reconstruct-checkout.patch"),
)


def source_trees(root: Path, work: Path, patches: tuple[tuple[str, str], ...]) -> dict[str, Path]:
    trees = {"checkout": root / "src"}
    previous = trees["checkout"]
    for version, patch in patches:
        target = work / version
        shutil.copytree(
            previous / "quant_doc2db",
            target / "quant_doc2db",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        subprocess.run(["git", "apply", str(root / "benchmarks" / patch)], cwd=target, check=True)
        trees[version] = previous = target
    return trees


def run_case(
    root: Path,
    source: Path,
    corpus: str,
    report_path: Path,
    ref: dict[str, Any],
    out: Path,
    cache: Path,
    market: str,
) -> dict[str, Any]:
    name = report_path.stem
    output_name = "--".join(report_path.relative_to(root / "benchmarks").with_suffix("").parts)
    command = [
        sys.executable,
        "-m",
        "quant_doc2db",
        "benchmark",
        "run",
        "--market",
        market,
        "--corpus-dir",
        corpus,
        "--provider",
        "openai",
        "--base-url",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "--model",
        ref["model"],
        "--vision-model",
        ref["vision_model"],
        "--pricing-source",
        ref["pricing"]["source"],
        "--cache-dir",
        str(cache),
        "--replay-only",
        "--output",
        str(out / f"{output_name}.json"),
    ]
    for flag, rate in zip(
        ("input-rate", "output-rate", "vision-input-rate", "vision-output-rate"),
        ref["pricing"]["per_million"],
        strict=True,
    ):
        command.extend(["--" + flag, rate])
    with (out / f"{output_name}.log").open("w") as log:
        result = subprocess.run(
            command,
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(source)},
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    # Known parser failures must reproduce exactly; they are not successful inputs.
    assert result.returncode in (0, 3, 4), f"Benchmark invocation failed: {name}"
    report: dict[str, Any] = json.loads((out / f"{output_name}.json").read_bytes())
    return report


def checkout_reference(root: Path, reference: dict[str, Any]) -> dict[str, Any]:
    from scripts.agent.financial_compat import registration

    registry = json.loads((root / "benchmarks/cn_research/sec-checkout.json").read_bytes())
    if reference["code_sha256"] != registry["baseline_code_sha256"]:
        raise ValueError("Unregistered historical checkout")
    current = json.loads(
        (root / "benchmarks/cn_research/improvement/sec-checkout.json").read_bytes()
    )
    if registry["checkout_code_sha256"] != current["baseline_code_sha256"]:
        raise ValueError("Unregistered CN source predecessor")
    transition = registration()
    if transition["baseline_code_sha256"] != current["checkout_code_sha256"]:
        raise ValueError("Unregistered Agent predecessor")
    return {**reference, "code_sha256": transition["checkout_code_sha256"]}


def compare(expected: dict[str, Any], actual: dict[str, Any], market: str) -> None:
    if not __debug__:
        raise RuntimeError("Benchmark replay requires Python assertions to be enabled")
    for key in ("corpus_sha256", "code_sha256", "prompt_sha256", "rules_sha256"):
        assert actual[key] == expected[key], f"Changed {key}"
    assert actual["live_calls"] == 0
    expected_rows = {
        r["document_id"]: r
        for r in expected["filings"]
        if market == "all" or r["market"] == "US_SEC_10K"
    }
    assert set(expected_rows) == {r["document_id"] for r in actual["filings"]}
    for region, metrics in actual["by_market"].items():
        assert metrics == expected["by_market"][region], region
    for row in actual["filings"]:
        reference = expected_rows[row["document_id"]]
        for key in (
            "scores",
            "initial_failed_rules",
            "repaired_field_ids",
            "regressed_field_ids",
            "repair_attempts",
            "initial_gate",
            "final_gate",
            "error",
            "sections_sha256",
            "reason_codes",
            "final_observations",
            "convention_evidence",
            "incorporated_exhibit",
            "geometry",
        ):
            assert row.get(key) == reference.get(key), (row["document_id"], key)
        binding = row.get("display_unit_binding")
        expected_binding = reference.get("display_unit_binding")
        assert bool(binding) == bool(expected_binding)
        if binding and expected_binding:
            assert binding["base_version"] != binding["candidate_version"]
            for key in ("raw_unit", "after_gate", "proof"):
                assert binding[key] == expected_binding[key]
        schedule = row.get("schedule_repair")
        original_schedule = reference.get("schedule_repair")
        assert bool(schedule) == bool(original_schedule), row["document_id"]
        if schedule and original_schedule:
            assert schedule["base_version"] != schedule["candidate_version"]
            for key in ("method", "after_gate", "proof"):
                assert schedule[key] == original_schedule[key], (row["document_id"], key)
        trace = row.get("repair_trace", [])
        assert len(trace) == len(reference.get("repair_trace", []))
        for n, (step, old) in enumerate(zip(trace, reference.get("repair_trace", []), strict=True)):
            if "candidate_version" in step:
                assert step["candidate_version"] != step["base_version"]
            if n and trace[n - 1]["outcome"] == "applied":
                assert step["base_version"] == trace[n - 1]["candidate_version"]
            for key in (
                "outcome",
                "selection",
                "options",
                "before_state",
                "candidate_state",
                "item",
                "proof",
                "before_rule",
                "after_rules",
                "reason_codes",
            ):
                assert step.get(key) == old.get(key), (row["document_id"], key)
        for key in ("extraction_calls", "repair_calls"):
            assert [{k: v for k, v in a.items() if k != "cached"} for a in row[key]] == [
                {k: v for k, v in a.items() if k != "cached"} for a in reference[key]
            ]


def archive_cases(base: Path, release_check: bool) -> list[tuple[str, str, Path]]:
    # Each row identifies the code snapshot, corpus and reports registered for that comparison.
    if release_check:
        cases = [
            ("checkout", "blind", "entry-regression/current-blind"),
            ("checkout", "calibrated", "entry-regression/current-corrected"),
            ("checkout", "confirmation", "entry-regression/current-confirmation"),
            (
                "checkout",
                "qualification/caption-audit",
                "qualification/caption-audit/results/current-qualification",
            ),
        ]
    else:
        cases = [
            ("v6", "blind", "results/current-blind"),
            ("confirmation", "confirmation", "confirmation/results/current-confirmation"),
        ]
    cases.append(
        (
            "checkout" if release_check else "pre_cn",
            "qualification",
            "qualification/results/current-qualification",
        )
    )
    expected = [
        (version, corpus, base / f"{prefix}-{model}.json")
        for version, corpus, prefix in cases
        for model in ("plus", "open")
    ]
    if not release_check:
        expected.append(("prior", "blind", base / "results/previous-blind-plus.json"))
    return expected


def replay(root: Path, work: Path, release_check: bool) -> int:
    base = root / "benchmarks/v6"
    trees = source_trees(root, work, () if release_check else ARCHIVE_PATCHES)
    out = root / "artifacts/benchmark-replay/w53c-sec" / ("checkout" if release_check else "v6")
    out.mkdir(parents=True, exist_ok=True)
    checked = 0
    for version, corpus, report_path in archive_cases(base, release_check):
        ref = json.loads(report_path.read_bytes())
        directory = base / corpus
        if not release_check:
            protocol_file = (base if corpus == "blind" else directory) / "protocol.json"
            protocol = json.loads(protocol_file.read_bytes())
            code_key = "previous_code_sha256" if version == "prior" else "code_sha256"
            if ref["code_sha256"] != protocol[code_key]:
                raise ValueError(f"Frozen code fingerprint changed: {report_path.name}")
        actual = run_case(
            root, trees[version], str(directory), report_path, ref, out, base / "responses", "us"
        )
        expected = checkout_reference(root, ref) if release_check else ref
        compare(expected, actual, "us")
        checked += len(actual["filings"])
        print(
            f"Reproduced {report_path.relative_to(base)} ({len(actual['filings'])} filings)",
            flush=True,
        )
    return checked


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release-check", action="store_true", help="Replay the checkout and both label audits."
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="quant-benchmark-") as directory:
        count = replay(Path(__file__).resolve().parents[2], Path(directory), args.release_check)
    print(
        "Identical scores, gates, evidence and response hashes: "
        f"{count} model/filing evaluations; zero API calls."
    )
