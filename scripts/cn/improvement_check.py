"""Verify the CN4 improvement archive; optional original-PDF replay never calls a model."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from quant_doc2db.application.contracts import contract_canonical_bytes
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)
from quant_doc2db.evaluation.benchmark import ARMS
from quant_doc2db.evaluation.model_audit import digest as object_digest
from quant_doc2db.evaluation.scoring import score_output
from scripts.cn.improve import ARCHIVE, RUN, run_one, summarize
from scripts.cn.sources import ROOT, STUDY, Record, digest, freeze, read


def code_hash(source: Path = ROOT / "src") -> str:
    package = source / "quant_doc2db"
    return object_digest(
        {str(p.relative_to(package)): digest(p.read_bytes()) for p in sorted(package.rglob("*.py"))}
    )


def verify_receipt(row: Record) -> None:
    payload = row["verified_payload"]
    bundle = DimensionalFactBundle.model_validate_json(json.dumps(payload["bundle"]))
    report = GeneralizedVerificationReport.model_validate_json(json.dumps(payload["report"]))
    anchors = StructuredAnchorSet.model_validate_json(json.dumps(payload["anchors"]))
    if (
        report.bundle_version_id != bundle.bundle_version_id
        or report.anchor_set_id != anchors.anchor_set_id
        or report.bundle_sha256 != digest(contract_canonical_bytes(bundle))
        or report.anchor_set_sha256 != digest(contract_canonical_bytes(anchors))
        or report.overall_status != row["final_gate"]
    ):
        raise ValueError("Receipt identity/hash mismatch: " + row["document_id"])
    previous = None
    versions = set()
    for step in row.get("repair_trace", []):
        if step["anchor_sha256"] != report.anchor_set_sha256:
            raise ValueError("Repair used different anchors")
        if previous and (
            step["base_version"] != previous["candidate_version"]
            or step["base_sha256"] != previous["candidate_sha256"]
        ):
            raise ValueError("Broken append-only repair chain")
        if "candidate_version" in step:
            candidate = step["candidate_version"]
            if candidate == step["base_version"] or candidate in versions:
                raise ValueError("Repair reused a bundle version")
            versions.add(candidate)
        if step["outcome"] == "applied":
            previous = step
    if previous and (
        previous["candidate_version"] != str(bundle.bundle_version_id)
        or previous["candidate_sha256"] != report.bundle_sha256
        or previous["base_version"] != str(bundle.parent_bundle_version_id)
    ):
        raise ValueError("Final receipt is not the last applied repair")
    labels = {d["document_id"]: d for d in read(STUDY / "holdout/manifest.json")["documents"]}
    entry = labels[row["document_id"]]
    if row["source_sha256"] != entry["source_sha256"]:
        raise ValueError("Changed original source")
    score = score_output(entry, bundle, report)
    expected = row["scores"][ARMS[2]]
    for key in ("correct", "wrong", "missing", "predicted", "bad", "grounded", "auditable_correct"):
        actual = getattr(score, key)
        if isinstance(actual, frozenset):
            actual = sorted(actual)
        if expected[key] != actual:
            raise ValueError("Score differs from final receipt: " + key)


def semantic_row(row: Record) -> Record:
    """Ignore generated IDs only after checking hash and parent-chain integrity."""
    verify_receipt(row)
    result = copy.deepcopy(row)
    for kind in ("extraction_calls", "repair_calls"):
        for call in result[kind]:
            call.pop("cached")
    for step in result.get("repair_trace", []):
        for key in (
            "base_version",
            "candidate_version",
            "base_sha256",
            "candidate_sha256",
            "anchor_sha256",
        ):
            step.pop(key, None)
    payload = result["verified_payload"]
    for key in ("bundle_version_id", "parent_bundle_version_id"):
        payload["bundle"].pop(key)
    for key in ("bundle_version_id", "bundle_sha256", "anchor_set_id", "anchor_set_sha256"):
        payload["report"].pop(key)
    payload["anchors"].pop("anchor_set_id")
    return result


def compare_rows(expected: Record, actual: Record) -> None:
    left, right = semantic_row(expected), semantic_row(actual)
    if left.get("code_sha256") != right.get("code_sha256"):
        from scripts.agent.financial_compat import registration

        transition = registration()
        if (left["code_sha256"], right["code_sha256"]) != (
            transition["baseline_code_sha256"],
            transition["checkout_code_sha256"],
        ):
            raise ValueError("Unregistered comparison code transition")
        right["code_sha256"] = left["code_sha256"]
    changed = [k for k in left.keys() | right.keys() if left.get(k) != right.get(k)]
    if changed:
        raise ValueError(f"{expected['document_id']}: replay changed {changed}")


def verify_cache(rows: list[Record], cache: Path) -> None:
    for row in rows:
        for call in row["extraction_calls"] + row["repair_calls"]:
            key = call["request_sha256"]
            obj = read(cache / (key + ".json"))
            if (
                obj["request_sha256"] != key
                or object_digest(obj["response"]) != obj["response_sha256"]
                or call["response_sha256"] != obj["response_sha256"]
            ):
                raise ValueError("Model response hash mismatch")
            if "request" in obj and object_digest(obj["request"]) != key:
                raise ValueError("Model request hash mismatch")
            if image := call.get("image_sha256"):
                if digest((cache / (image + ".png")).read_bytes()) != image:
                    raise ValueError("Source crop hash mismatch")


def check() -> Record:
    snapshot = read(ARCHIVE / "snapshot.json")
    for name, expected in snapshot["files"].items():
        if digest((ROOT / name).read_bytes()) != expected:
            raise ValueError("Archive fingerprint changed: " + name)
    if code_hash() != snapshot["code_sha256"]:
        from scripts.agent.financial_compat import validate_frozen_source

        validate_frozen_source(snapshot["code_sha256"])
    protocol = read(ARCHIVE / "protocol.json")
    if (
        digest((ROOT / protocol["regression_manifest"]).read_bytes())
        != protocol["regression_manifest_sha256"]
    ):
        raise ValueError("Frozen regression labels changed")
    results = {}
    for kind in ("control", "qwen"):
        obj = read(ARCHIVE / (kind + ".json"))
        if obj["summary"] != summarize(obj["filings"]):
            raise ValueError("Summary differs from all 104 registered targets")
        for row in obj["filings"]:
            if row["error"] or row["code_sha256"] != snapshot["code_sha256"]:
                raise ValueError("Incomplete or mixed-code experiment")
            verify_receipt(row)
        verify_cache(obj["filings"], ARCHIVE / "responses")
        results[kind] = obj["summary"]
    return results


def replay_one(task: tuple[str, bool, Path]) -> Record:
    doc, control, cache = task
    return run_one((doc, False, control), cache_dir=cache)


def replay(*, sealed: bool, jobs: int) -> Record:
    reference_dir = ARCHIVE if sealed else RUN
    cache_source = reference_dir / "responses"
    replayed = []
    with tempfile.TemporaryDirectory(prefix="cn4-replay-") as tmp:
        cache = Path(tmp) / "responses"
        shutil.copytree(cache_source, cache)
        for kind in ("control", "qwen"):
            obj = read(reference_dir / (kind + ".json"))
            rows = {r["document_id"]: r for r in obj["filings"]}
            tasks = [(doc, kind == "control", cache) for doc in rows]
            with ProcessPoolExecutor(max_workers=jobs) as pool:
                for actual in pool.map(replay_one, tasks):
                    compare_rows(rows[actual["document_id"]], actual)
                    if any(
                        not c["cached"] for c in actual["extraction_calls"] + actual["repair_calls"]
                    ):
                        raise ValueError("Offline replay made a live request")
                    replayed.append(
                        dict(
                            arm=kind,
                            document_id=actual["document_id"],
                            final_gate=actual["final_gate"],
                        )
                    )
                    print("Replayed", kind, actual["document_id"], flush=True)
    result = dict(
        source_code_sha256=code_hash(),
        comparisons=len(replayed),
        live_calls=0,
        semantic_receipts_and_repair_chains_equal=True,
        filings=replayed,
    )
    (RUN / "replay.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


def seal() -> None:
    verification = read(RUN / "replay.json")
    if (
        verification["comparisons"] != 48
        or verification["live_calls"]
        or verification["source_code_sha256"] != code_hash()
    ):
        raise ValueError("Full original-PDF offline replay required before sealing")
    for kind in ("control", "qwen"):
        obj = read(RUN / (kind + ".json"))
        if any(r["error"] for r in obj["filings"]):
            raise ValueError("Incomplete experiment")
        if obj["summary"] != summarize(obj["filings"]):
            raise ValueError("Summary changed")
        verify_cache(obj["filings"], RUN / "responses")
        freeze(ARCHIVE / (kind + ".json"), obj)
        for row in obj["filings"]:
            for call in row["extraction_calls"] + row["repair_calls"]:
                key = call["request_sha256"]
                freeze(
                    ARCHIVE / "responses" / (key + ".json"),
                    read(RUN / "responses" / (key + ".json")),
                )
                if image := call.get("image_sha256"):
                    path = ARCHIVE / "responses" / (image + ".png")
                    raw = (RUN / "responses" / (image + ".png")).read_bytes()
                    if path.exists() and path.read_bytes() != raw:
                        raise ValueError("Frozen crop changed")
                    if not path.exists():
                        path.write_bytes(raw)
    freeze(ARCHIVE / "replay.json", verification)
    files = {
        str(p.relative_to(ROOT)): digest(p.read_bytes())
        for p in sorted(ARCHIVE.rglob("*"))
        if p.is_file() and p.name != "snapshot.json"
    }
    freeze(ARCHIVE / "snapshot.json", dict(code_sha256=code_hash(), files=files))
    check()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("check", "replay", "replay-unsealed", "seal"))
    p.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    args = p.parse_args()
    if args.action == "seal":
        seal()
    elif args.action.startswith("replay"):
        if args.action == "replay":
            check()
        print(json.dumps(replay(sealed=args.action == "replay", jobs=args.jobs), indent=2))
    else:
        print(json.dumps(check(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
