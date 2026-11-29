"""Compare independent reviews and validate an evidence-bound adjudication.

Actor IDs are audit metadata, not authentication. A data owner must verify people
and independence; this code cannot establish that a human performed the work.
"""

import hashlib
import json
from typing import Any

from quant_doc2db.contracts.annotation import Adjudication, HumanReview


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def differences(left: Any, right: Any, path: str = "") -> list[str]:
    if type(left) is not type(right):
        return [path or "/"]
    if isinstance(left, dict):
        paths = []
        for key in sorted(left.keys() | right.keys()):
            child = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            paths.extend(
                [child]
                if key not in left or key not in right
                else differences(left[key], right[key], child)
            )
        return paths
    if isinstance(left, list):
        if len(left) != len(right):
            return [path or "/"]
        return [
            p
            for i, (a, b) in enumerate(zip(left, right, strict=True))
            for p in differences(a, b, f"{path}/{i}")
        ]
    return [] if left == right else [path or "/"]


def compare_reviews(a: HumanReview, b: HumanReview) -> list[str]:
    if (a.document_id, a.document_sha256) != (b.document_id, b.document_sha256):
        raise ValueError("reviews refer to different source versions")
    if a.actor_id == b.actor_id:
        raise ValueError("two distinct human reviewers required")
    return differences(a.label.model_dump(mode="json"), b.label.model_dump(mode="json"))


def validate_adjudication(
    a_raw: bytes,
    b_raw: bytes,
    decision_raw: bytes,
    *,
    document_id: str,
    source_sha256: str,
    issuer_id: str,
    page_count: int,
    reviewers: set[str],
    adjudicators: set[str],
    expected_route: str | None = None,
    report_period_end: str | None = None,
) -> dict[str, Any]:
    a = HumanReview.model_validate_json(a_raw)
    b = HumanReview.model_validate_json(b_raw)
    decision = Adjudication.model_validate_json(decision_raw)
    conflicts = compare_reviews(a, b)
    if not {a.actor_id, b.actor_id}.issubset(reviewers):
        raise ValueError("reviewer not assigned in roster")
    if decision.actor_id not in adjudicators or decision.actor_id in {a.actor_id, b.actor_id}:
        raise ValueError("separate assigned adjudicator required")
    for record in (a, b, decision):
        if (record.document_id, record.document_sha256) != (document_id, source_sha256):
            raise ValueError("stale or wrong document binding")
    if (decision.review_a_sha256, decision.review_b_sha256) != (digest(a_raw), digest(b_raw)):
        raise ValueError("review bytes changed after adjudication")
    if decision.submitted_at < max(a.submitted_at, b.submitted_at):
        raise ValueError("adjudication cannot predate the reviews")
    final = decision.resolved_label.model_dump(mode="json")
    if decision.resolved_label.issuer_id != issuer_id:
        raise ValueError("issuer differs from dataset mapping")
    if expected_route and decision.resolved_label.route != expected_route:
        raise ValueError("route differs from dataset; review the sample classification")
    if report_period_end and any(
        c.column_role == "current" and c.column_date != report_period_end
        for c in decision.resolved_label.columns
    ):
        raise ValueError("current column differs from report period")
    # Also explain adjudicator changes where both initial reviewers agreed.
    changes = set(conflicts) | set(differences(a.label.model_dump(mode="json"), final))
    if set(decision.resolutions) != changes:
        raise ValueError("each disagreement/change needs exactly one source-backed resolution")

    def check_pages(value: Any) -> None:
        if isinstance(value, dict):
            if "physical_page" in value and value["physical_page"] > page_count:
                raise ValueError("evidence page outside source PDF")
            for child in value.values():
                check_pages(child)
        elif isinstance(value, list):
            for child in value:
                check_pages(child)

    for record in (a, b, decision):
        check_pages(json.loads(record.model_dump_json()))
    return {
        "status": "adjudication_structure_valid",
        "document_id": document_id,
        "source_sha256": source_sha256,
        "review_a_sha256": digest(a_raw),
        "review_b_sha256": digest(b_raw),
        "adjudication_sha256": digest(decision_raw),
        "disagreement_count": len(conflicts),
        "boundary": "Human identity, independence and visual correctness require data-owner audit.",
    }
