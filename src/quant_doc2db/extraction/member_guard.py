"""Conservative identity guard against balanced schedules at the wrong granularity.

The reference is built from the filing's structured segment axes, never evaluation labels.
No missing amounts, aliases or roles are supplied to the extractor by this guard.
"""

from __future__ import annotations

import re

from quant_doc2db.contracts.generalized import DimensionalFactBundle, GeneralIssue


def member_identity(label: str) -> str:
    label = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", label.casefold().replace("&", "and"))
    return re.sub(r"(?:(?:business|segment|member))+$", "", label)


def guard_segment_members(
    bundle: DimensionalFactBundle, reference: DimensionalFactBundle
) -> DimensionalFactBundle:
    """Abstain from releasing operating members not proven by a structured schedule.

    This deliberately leaves operating-member abbreviations unresolved. An exact
    source value and an equal grand total cannot make an unverified identity publishable.
    Candidates remain intact for scoring and review; nothing is inferred or filled in.
    """
    context = ("document_version_id", "issuer_id", "period_start", "period_end", "currency")
    if any(getattr(bundle, key) != getattr(reference, key) for key in context):
        raise ValueError("SEGMENT_MEMBER_REFERENCE_CONTEXT_MISMATCH")
    identities: dict[str, set[tuple[str, str]]] = {}
    for obs in reference.observations:
        if obs.value_status == "observed":
            identities.setdefault(obs.metric_id, set()).add(
                (obs.semantic_role, member_identity(obs.member_label))
            )
    scope_issue = "SEGMENT_COMPONENT_SCOPE_AMBIGUOUS"
    issues = [
        i
        for i in bundle.issues
        if i.code not in {"SEGMENT_MEMBER_IDENTITY_UNVERIFIED", scope_issue}
    ]
    # An observed member/role identifies a single component of this SEC revenue schedule.
    # Different disaggregated amounts with the same caption can still sum to the entity anchor.
    unavailable = any(
        o.missing_reason == "IXBRL_NO_SEGMENT_OBSERVATIONS_FOUND" for o in reference.observations
    )
    printed: dict[tuple[str, str, str], set[str]] = {}
    for obs in bundle.observations:
        if obs.value_status == "observed" and obs.raw_value:
            key = (obs.metric_id, obs.semantic_role, member_identity(obs.member_label))
            printed.setdefault(key, set()).add(obs.raw_value.replace(",", "").strip())
    for obs in bundle.observations:
        key = (obs.metric_id, obs.semantic_role, member_identity(obs.member_label))
        if obs.value_status == "observed" and len(printed.get(key, ())) > 1:
            issues.append(
                GeneralIssue(
                    code=scope_issue,
                    item_id=obs.item_id,
                    reason=f"Distinct amounts share the same member and role: {obs.member_label}",
                )
            )
        if unavailable and obs.value_status in {"observed", "not_applicable"}:
            issues.append(
                GeneralIssue(
                    code="SEGMENT_MEMBER_IDENTITY_UNVERIFIED",
                    item_id=obs.item_id,
                    reason="The structured reference contains no current segment schedule.",
                )
            )
            continue
        expected = identities.get(obs.metric_id)
        # If the exact printed reconciliation caption is tied to a structured
        # member, require agreement on its role as well as on its amount.
        if obs.semantic_role != "operating_segment" and not any(
            label == member_identity(obs.member_label) for _, label in expected or ()
        ):
            continue
        if (
            expected
            and obs.value_status == "observed"
            and (obs.semantic_role, member_identity(obs.member_label)) not in expected
        ):
            issues.append(
                GeneralIssue(
                    code="SEGMENT_MEMBER_IDENTITY_UNVERIFIED",
                    reason=f"No unambiguous structured member identity for {obs.member_label}",
                    item_id=obs.item_id,
                )
            )
    return bundle.model_copy(update={"issues": tuple(issues)})
