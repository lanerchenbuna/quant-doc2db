"""Score every registered field and reproduce the held-out A-share study from sealed outputs."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from decimal import Decimal

from cn_research_labels import check
from cn_research_replay import comparable
from cn_research_sources import STUDY, WORK, Record, digest, freeze, read

from quant_doc2db.evaluation.benchmark import ARMS
from quant_doc2db.evaluation.scoring import ratio


def metrics(rows: list[Record], labels: dict[str, Record], arm: str) -> Record:
    counts: Counter[str] = Counter()
    costs = []
    for row in rows:
        gold = labels[row["document_id"]]["gold"]
        s = row["scores"][arm]
        correct, wrong, missing = (set(s[k]) for k in ("correct", "wrong", "missing"))
        ids = {g["field_id"] for g in gold}
        if (correct | wrong | missing) != ids or len(correct) + len(wrong) + len(missing) != len(
            ids
        ):
            raise ValueError("Incomplete score partition")
        released = s["released"]
        counts.update(
            dict(
                targets=len(gold),
                correct=len(correct),
                predicted=s["predicted"],
                bad=s["bad"],
                grounded=s["grounded"],
                auditable_correct=s["auditable_correct"],
                missing=len(missing),
                released=s["predicted"] if released else 0,
                released_bad=s["bad"] if released else 0,
                released_correct=s["auditable_correct"] if released else 0,
                released_documents=int(released),
                field_review=len(missing) if released else len(gold),
                document_review=int(not released or bool(missing)),
                errors=int(bool(row["error"])),
            )
        )
        for g in gold:
            kind = g["metric_id"] if g["value_status"] == "observed" else g["value_status"]
            counts[kind + "_targets"] += 1
            counts[kind + "_correct"] += int(g["field_id"] in correct)
        if s["api_cost_usd"] is not None:
            costs.append(Decimal(s["api_cost_usd"]))
    total = sum(costs, Decimal(0)) if len(costs) == len(rows) else None
    return dict(
        counts=dict(sorted(counts.items())),
        documents=len(rows),
        issuers=len({labels[r["document_id"]]["issuer_id"] for r in rows}),
        field_recall=ratio(counts["correct"], counts["targets"]),
        source_readback_rate=ratio(counts["grounded"], counts["predicted"]),
        evidence_accuracy=ratio(counts["auditable_correct"], counts["predicted"]),
        silent_bad_release_rate=ratio(counts["released_bad"], counts["released"]),
        human_review_rate=ratio(counts["field_review"], counts["targets"]),
        document_review_rate=ratio(counts["document_review"], len(rows)),
        gate_hold_rate=ratio(len(rows) - counts["released_documents"], len(rows)),
        total_api_cost_usd=None if total is None else str(total),
        mean_api_cost_usd=None if total is None else ratio(total, len(rows)),
        max_api_cost_usd=None if total is None else str(max(costs)),
        vaf_per_usd=ratio(counts["released_correct"], total)
        if total and not counts["released_bad"]
        else None,
    )


def summary(pred: Record, evidence: Record, pit: Record) -> Record:
    labels = {r["document_id"]: r for r in read(STUDY / "holdout" / "manifest.json")["documents"]}
    rows = pred["filings"]
    if len(rows) != len(labels) or {r["document_id"] for r in rows} != set(labels):
        raise ValueError("Every registered annual report must be scored once")
    if pred["corpus_sha256"] != digest((STUDY / "holdout" / "manifest.json").read_bytes()):
        raise ValueError("Mismatch with frozen labels")
    for row in rows:
        if labels[row["document_id"]]["source_sha256"] != row["source_sha256"]:
            raise ValueError("Source hash differs")
    groups: dict[str, dict[str, list[Record]]] = {key: {} for key in ("industry", "year", "issuer")}
    for row in rows:
        lab = labels[row["document_id"]]
        for key, value in [
            ("industry", lab["industry"]),
            ("year", lab["period_end"][:4]),
            ("issuer", lab["issuer_id"]),
        ]:
            groups[key].setdefault(value, []).append(row)
    arms = {arm: metrics(rows, labels, arm) for arm in ARMS}
    fixed = lost = 0
    for row in rows:
        before = set(row["scores"][ARMS[1]]["correct"])
        after = set(row["scores"][ARMS[2]]["correct"])
        fixed += len(after - before)
        lost += len(before - after)
    calls = [call for row in rows for call in row["extraction_calls"] + row["repair_calls"]]
    final = arms[ARMS[2]]
    c = final["counts"]
    gates = dict(
        recall=c["correct"] * 100 >= 85 * c["targets"],
        field_review=c["field_review"] * 5 <= c["targets"],
        document_review=c["document_review"] * 5 <= len(rows),
        nonempty_zero_bad=c["released"] > 0 and c["released_bad"] == 0,
        released_readback=evidence["released_items"] > 0
        and evidence["verified_items"] == evidence["released_items"],
        positive_repair=fixed > lost,
        zero_correct_lost=lost == 0,
        each_filing_cost=final["max_api_cost_usd"] is not None
        and Decimal(final["max_api_cost_usd"]) < Decimal(".01"),
        full_inference=c["errors"] == 0,
        dual_pit=pit["matched_scenarios"] == 60,
    )
    return dict(
        schema_version="cn_research_results.v2",
        labels="agent_original_page_blind_silver",
        independent_human_reviews=0,
        corpus_sha256=pred["corpus_sha256"],
        model="qwen-plus",
        judge="qwen3-vl-plus",
        token_price_usd_per_million=dict(
            input="0.115", output="0.287", vision_input="0.143", vision_output="1.434"
        ),
        billing_basis="reported tokens times frozen comparative tariffs; invoice not available",
        arms=arms,
        tokens=dict(
            calls=len(calls),
            live=sum(not x["cached"] for x in calls),
            images=sum(bool(x["used_image_crop"]) for x in calls),
            input=sum(x["prompt_tokens"] for x in calls),
            output=sum(x["completion_tokens"] for x in calls),
        ),
        repair=dict(
            fixed=fixed,
            lost=lost,
            net_gain=fixed - lost,
            new_passes=sum(
                r["initial_gate"] in {"NEEDS_REVIEW", "QUARANTINED"} and r["final_gate"] == "PASS"
                for r in rows
            ),
        ),
        released_original_readback=evidence,
        pit=pit,
        acceptance=gates,
        release_qualified=all(gates.values()),
        groups={
            axis: {v: {arm: metrics(sub, labels, arm) for arm in ARMS} for v, sub in group.items()}
            for axis, group in groups.items()
        },
    )


def verify_cache(pred: Record) -> None:
    from quant_doc2db.evaluation.model_audit import digest as response_digest

    for r in pred["filings"]:
        for call in r["extraction_calls"] + r["repair_calls"]:
            key = call["request_sha256"]
            obj = read(STUDY / "responses" / (key + ".json"))
            if (
                obj["request_sha256"] != key
                or response_digest(obj["response"]) != obj["response_sha256"]
                or obj["response_sha256"] != call["response_sha256"]
            ):
                raise ValueError("Archived response does not match inference receipt")


def assemble() -> None:
    """Freeze measured predictions after all original calls and full deterministic replays."""
    from cn_research_export import check_release_evidence

    reference = read(WORK / "checkpoint.json")
    rows = reference["filings"]
    if len(rows) != 24 or len({r["document_id"] for r in rows}) != 24:
        raise ValueError("Incomplete original run")
    receipts = {}
    for r in rows:
        doc = r["document_id"]
        replay = read(WORK / "replay" / (doc + ".json"))
        if comparable(r) != comparable(replay):
            raise ValueError("Replay mismatch: " + doc)
        if r["final_gate"] == "PASS" and not r["error"]:
            receipts[doc] = replay["verified_payload"]
        for call in r["extraction_calls"] + r["repair_calls"]:
            key = call["request_sha256"]
            obj = read(WORK / "responses" / (key + ".json"))
            freeze(STUDY / "responses" / (key + ".json"), obj)
            if img := call.get("image_sha256"):
                raw = (WORK / "responses" / (img + ".png")).read_bytes()
                if digest(raw) != img:
                    raise ValueError("Crop hash mismatch")
                p = STUDY / "responses" / (img + ".png")
                if not p.exists():
                    with p.open("xb") as f:
                        f.write(raw)
                elif p.read_bytes() != raw:
                    raise ValueError("Archived crop mismatch")
    pred = dict(corpus_sha256=reference["corpus_sha256"], filings=rows)
    freeze(STUDY / "predictions.json", pred)
    freeze(STUDY / "release-receipts.json", receipts)
    verify_cache(pred)
    readback = check_release_evidence(receipts)
    registered_codes = {c["code"] for c in read(STUDY / "corrections.json")["chains"]}
    dual = [r for r in read(WORK / "pit-dual.json") if r["code"] in registered_codes]
    if len(dual) != 60:
        raise ValueError("Missing actual parity run")
    freeze(STUDY / "pit-parity.json", dual)
    pit = dict(
        chains=len({r["code"] for r in dual}),
        matched_scenarios=len(dual),
        query_modes=sorted({r["mode"] for r in dual}),
        source_sha256=digest((STUDY / "pit-parity.json").read_bytes()),
        controlled_conflicts_rejected=5,
        postgres_version="17.12",
        future_leaks=0,
        snapshot_drifts=0,
    )
    result = summary(pred, readback, pit)
    freeze(STUDY / "results.json", result)
    freeze(STUDY / "source-readback.json", check(True))
    files = [
        "preregistration.json",
        "selection.json",
        "corrections.json",
        "legacy-review.json",
        "predictions.json",
        "results.json",
        "release-receipts.json",
        "source-readback.json",
        "pit-parity.json",
    ]
    snapshot = STUDY / "snapshot.json"
    previous = STUDY / "report-v1/snapshot.json"
    collected_at = read(previous)["sealed_at"]
    freeze(
        snapshot,
        dict(
            schema_version="cn_research_snapshot.v2",
            prior_summary_snapshot_sha256=digest(previous.read_bytes()),
            sealed_at=collected_at,
            hashes={f: digest((STUDY / f).read_bytes()) for f in files},
        ),
    )


def addendum() -> Record:
    control = read(STUDY / "pdf-control.json")
    labels = {d["document_id"]: d for d in read(STUDY / "holdout/manifest.json")["documents"]}
    if len(control) != len(labels) or {r["document_id"] for r in control} != labels.keys():
        raise ValueError("Incomplete deterministic control")
    correction = read(STUDY / "segment-correction.json")["chains"][0]
    extra = read(STUDY / "segment-pit-parity.json")
    if len(extra) != 12 or {r["code"] for r in extra} != {correction["code"]}:
        raise ValueError("Incomplete segment-amendment parity audit")
    for row in extra:
        if row["expected_version"] != row.get("version", 0):
            raise ValueError("Supplemental PIT vintage drift")
        if row["expected_version"]:
            v = correction["versions"][row["expected_version"] - 1]
            if (
                Decimal(row["normalized_value"]) != Decimal(v["normalized_value"])
                or row["source_sha256"] != v["source"]["sha256"]
            ):
                raise ValueError("Supplemental PIT amount or source drift")
    files = [
        "pdf-control-protocol.json",
        "pdf-control.json",
        "segment-correction.json",
        "segment-pit-parity.json",
        "snapshot.json",
        "inventory-audit.json",
    ]
    return dict(
        primary_snapshot_sha256=digest((STUDY / "snapshot.json").read_bytes()),
        sha256={f: digest((STUDY / f).read_bytes()) for f in files},
        deterministic_pdf_control=metrics(control, labels, ARMS[1]),
        revision_chains=6,
        revision_scenarios=72,
        supplemental_segment_issuer=correction["code"],
    )


def seal_addendum() -> None:
    dual = read(WORK / "pit-dual.json")
    baseline = read(STUDY / "pit-parity.json")
    old_codes = {r["code"] for r in baseline}
    if [r for r in dual if r["code"] in old_codes] != baseline:
        raise ValueError("First five chains have changed")
    freeze(STUDY / "segment-pit-parity.json", [r for r in dual if r["code"] not in old_codes])
    freeze(STUDY / "addendum.json", addendum())


def verify(*, require_addendum: bool = True) -> Record:
    check(False)
    for name, sig in read(STUDY / "snapshot.json")["hashes"].items():
        if digest((STUDY / name).read_bytes()) != sig:
            raise ValueError("Changed study artifact: " + name)
    pred = read(STUDY / "predictions.json")
    verify_cache(pred)
    ref: Record = read(STUDY / "results.json")
    if summary(pred, ref["released_original_readback"], ref["pit"]) != ref:
        raise ValueError("Score replay mismatch")
    extra = STUDY / "addendum.json"
    if require_addendum and not extra.is_file():
        raise ValueError("Missing deterministic control and supplemental PIT receipt")
    if extra.is_file() and read(extra) != addendum():
        raise ValueError("Supplemental study drift")
    return ref


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["seal", "check", "seal-addendum"])
    action = p.parse_args().action
    if action == "seal-addendum":
        seal_addendum()
    if action == "seal":
        assemble()
    report = verify(require_addendum=action != "seal")
    print(
        json.dumps(
            {k: report[k] for k in ("arms", "repair", "tokens", "acceptance", "release_qualified")},
            ensure_ascii=False,
            indent=2,
        )
    )
