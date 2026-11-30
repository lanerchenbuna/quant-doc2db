"""Bounded repair state machine (`BS015-BS017`) and `semantic_state_hash` (DESIGN §8.3, §9.2).

Enforces:
- `max_attempts` budget (default 3)
- Mandatory full re-normalization + evidence + rule verification after every patch (`BS015`)
- Strict rejection of un-evidenced balancing patches / unauthorized field edits (`BS016`)
- `semantic_state_hash` cycle (`A -> B -> A` -> `repeated_state`) and `no_progress` termination,
  while allowing the same field to be repaired multiple times with new evidence (`BS017`)
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import uuid4

from quant_doc2db.application.contracts import (
    ContractError,
    check_patch_authorization,
    check_patch_base,
    contract_canonical_bytes,
)
from quant_doc2db.contracts.candidate import ContextKey, RawCandidate, RawObservation
from quant_doc2db.contracts.common import FieldId
from quant_doc2db.contracts.evidence import CellRef, EvidenceDraft
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.contracts.patch import PatchProposal
from quant_doc2db.contracts.reports import GateReport
from quant_doc2db.extraction.member_guard import guard_segment_members
from quant_doc2db.normalization.normalizer import Normalizer
from quant_doc2db.repair.actions import RepairOption, repair_options
from quant_doc2db.validation.compiler import CompiledRuleSet, RoundingMode
from quant_doc2db.validation.evaluator import RuleEvaluator
from quant_doc2db.validation.evidence import EvidenceValidator
from quant_doc2db.validation.gate import QualityGate
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier

RepairStopReason = Literal[
    "already_passed",
    "repaired_pass",
    "no_progress",
    "repeated_state",
    "patch_rejected",
    "abstention",
    "budget_exhausted",
]


def _canonical_numeric_repr(raw_token: str | None) -> str | None:
    if raw_token is None:
        return None
    cleaned = raw_token.strip().replace(",", "")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1].strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return raw_token.strip()
    if dec == dec.to_integral_value():
        return format(dec.quantize(Decimal("1")), "f")
    return format(dec.normalize(), "f")


def _stable_cell_coords(refs: Sequence[CellRef]) -> list[tuple[int, str, str, str]]:
    return sorted((r.physical_page, r.table_id, r.cell_id, r.raw_text) for r in refs)


def semantic_state_hash(candidate: RawCandidate) -> str:
    """Computes DESIGN §9.2 semantic_state_hash excluding run/attempt/container UUIDs & prose."""
    fields_payload: dict[str, Any] = {}
    for fid in sorted(candidate.fields):
        obs = candidate.fields[fid]
        fields_payload[fid] = {
            "value_status": obs.value_status,
            "canonical_value": _canonical_numeric_repr(obs.raw_value),
            "value_cells": _stable_cell_coords(obs.evidence.value_cells),
            "row_label_cells": _stable_cell_coords(obs.evidence.row_label_cells),
            "column_header_cells": _stable_cell_coords(obs.evidence.column_header_cells),
            "unit_cells": _stable_cell_coords(obs.evidence.unit_cells),
            "scope_cells": _stable_cell_coords(obs.evidence.scope_cells),
        }
    payload = {
        "schema": "semantic_state_hash.v1",
        "document_version_id": str(candidate.document_version_id),
        "context": candidate.context.model_dump(mode="json"),
        "column": {
            "table_id": candidate.column.table_id,
            "column_index": candidate.column.column_index,
            "role": candidate.column.role,
            "basis": candidate.column.basis,
        },
        "fields": fields_payload,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def generalized_semantic_state_hash(bundle: DimensionalFactBundle) -> str:
    """Semantic state hash for `fact_bundle.v2` excluding bundle_version_id and issue prose."""
    obs_list = [
        {
            "item_id": o.item_id,
            "metric_id": o.metric_id,
            "role": o.semantic_role,
            "status": o.value_status,
            "canonical_value": _canonical_numeric_repr(o.raw_value),
            "sign_convention": o.sign_convention,
            "cells": _stable_cell_coords(o.cell_evidence),
            "spans": sorted(
                (s.physical_page, s.section_id, s.char_start, s.char_end)
                for s in (*o.span_evidence, *o.sign_evidence)
            ),
        }
        for o in sorted(bundle.observations, key=lambda x: x.item_id)
    ]
    sem_list = [
        {
            "finding_id": f.finding_id,
            "category": f.category,
            "subject": f.subject,
            "direction": f.direction,
            "spans": sorted(
                (s.physical_page, s.section_id, s.char_start, s.char_end) for s in f.grounded_spans
            ),
        }
        for f in sorted(bundle.semantic_findings, key=lambda x: x.finding_id)
    ]
    payload = {
        "schema": "semantic_state_hash.v2",
        "document_version_id": str(bundle.document_version_id),
        "domain_type": bundle.domain_type,
        "scope": bundle.scope,
        "period_kind": bundle.period_kind,
        "period_start": bundle.period_start.isoformat() if bundle.period_start else None,
        "period_end": bundle.period_end.isoformat(),
        "currency": bundle.currency,
        "raw_unit": bundle.raw_unit,
        "observations": obs_list,
        "semantic_findings": sem_list,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class RejectedPatchAudit:
    attempt: int
    reason_code: str


@dataclass(frozen=True)
class RepairOutcome:
    final_candidate: RawCandidate
    final_report: GateReport
    stop_reason: RepairStopReason
    attempts_used: int
    state_hash_history: tuple[str, ...]
    validated_candidates: tuple[RawCandidate, ...]
    validated_reports: tuple[GateReport, ...]
    rejected_patches: tuple[RejectedPatchAudit, ...]


class BoundedRepairEngine:
    """Executes bounded v1 candidate repairs (`BS015`, `BS016`, `BS017`)."""

    def __init__(
        self,
        ruleset: CompiledRuleSet,
        *,
        max_attempts: int = 3,
        rounding_mode: RoundingMode = "nearest",
        rounding_basis: str = "documented_statement_precision",
    ) -> None:
        if max_attempts < 0:
            raise ValueError("max_attempts must be >= 0")
        self.ruleset = ruleset
        self.max_attempts = max_attempts
        self.rounding_mode: RoundingMode = rounding_mode
        self.rounding_basis = rounding_basis
        self._normalizer = Normalizer(ruleset)
        self._ev_validator = EvidenceValidator(ruleset)

    def _validate(self, ir: DocumentIR, ir_bytes: bytes, candidate: RawCandidate) -> GateReport:
        norm = self._normalizer.normalize(
            candidate,
            rounding_mode=self.rounding_mode,
            rounding_basis=self.rounding_basis,
        )
        ev = self._ev_validator.verify(ir, candidate, norm, raw_ir_bytes=ir_bytes)
        rules = RuleEvaluator.evaluate(candidate, norm, self.ruleset)
        return QualityGate.decide(
            candidate=candidate,
            normalization=norm,
            evidence_report=ev,
            rule_results=rules,
            ruleset=self.ruleset,
        )

    @staticmethod
    def _authorized_suspects(report: GateReport) -> set[FieldId]:
        suspects: set[FieldId] = set()
        for r in report.rule_results:
            if r.state in {"FAIL", "UNKNOWN"}:
                suspects.update(r.suspects)
        for chk in report.evidence_report.checks:
            if chk.state in {"FAIL", "UNKNOWN"} and chk.field_id is not None:
                suspects.add(chk.field_id)
        return suspects

    @staticmethod
    def _apply_patch(base: RawCandidate, patch: PatchProposal) -> RawCandidate:
        new_context = patch.context_change.new_context if patch.context_change else base.context
        new_ctx_ev = dict(base.context_evidence)
        if patch.context_change:
            new_ctx_ev.update(patch.context_change.evidence)

        new_fields = dict(base.fields)
        if patch.context_change:
            for fid, rebound_ev in patch.context_change.rebound_fields.items():
                old_obs = new_fields[fid]
                new_fields[fid] = old_obs.model_copy(
                    update={
                        "evidence": EvidenceDraft(
                            schema_version="evidence_draft.v1",
                            evidence_id=rebound_ev.evidence_id,
                            document_version_id=rebound_ev.document_version_id,
                            value_cells=rebound_ev.value_cells,
                            row_label_cells=rebound_ev.row_label_cells,
                            column_header_cells=rebound_ev.column_header_cells,
                            unit_cells=rebound_ev.unit_cells,
                            scope_cells=rebound_ev.scope_cells,
                        )
                    }
                )
        for f_patch in patch.field_changes:
            ev = f_patch.evidence
            new_fields[f_patch.field_id] = RawObservation(
                value_status="observed",
                raw_value=f_patch.new_raw_value,
                missing_reason=None,
                evidence=EvidenceDraft(
                    schema_version="evidence_draft.v1",
                    evidence_id=ev.evidence_id,
                    document_version_id=ev.document_version_id,
                    value_cells=ev.value_cells,
                    row_label_cells=ev.row_label_cells,
                    column_header_cells=ev.column_header_cells,
                    unit_cells=ev.unit_cells,
                    scope_cells=ev.scope_cells,
                ),
            )

        filtered_issues = tuple(
            iss
            for iss in base.issues
            if iss.field_id not in {fp.field_id for fp in patch.field_changes}
        )
        return RawCandidate(
            schema_version="raw_candidate.v1",
            candidate_version_id=uuid4(),
            document_version_id=base.document_version_id,
            ir_sha256=base.ir_sha256,
            issuer_id=base.issuer_id,
            parent_candidate_id=base.candidate_version_id,
            parent_candidate_sha256=hashlib.sha256(contract_canonical_bytes(base)).hexdigest(),
            processing_mode=base.processing_mode,
            context=new_context,
            context_evidence=new_ctx_ev,
            column=base.column,
            fields=new_fields,
            issues=filtered_issues,
        )

    def run(
        self,
        *,
        ir: DocumentIR,
        initial_candidate: RawCandidate,
        proposer: Callable[[RawCandidate, GateReport, int], PatchProposal | dict[str, Any] | None],
        authorized_context_keys: set[ContextKey] | None = None,
        raw_ir_bytes: bytes | None = None,
    ) -> RepairOutcome:
        ir_bytes = (
            raw_ir_bytes if raw_ir_bytes is not None else ir.model_dump_json().encode("utf-8")
        )
        curr_cand = initial_candidate
        curr_rep = self._validate(ir, ir_bytes, curr_cand)
        curr_hash = semantic_state_hash(curr_cand)

        validated_cands: list[RawCandidate] = [curr_cand]
        validated_reps: list[GateReport] = [curr_rep]
        hash_history: list[str] = [curr_hash]
        seen_hashes: set[str] = {curr_hash}
        rejected: list[RejectedPatchAudit] = []

        if curr_rep.overall_status == "PASS":
            return RepairOutcome(
                final_candidate=curr_cand,
                final_report=curr_rep,
                stop_reason="already_passed",
                attempts_used=0,
                state_hash_history=tuple(hash_history),
                validated_candidates=tuple(validated_cands),
                validated_reports=tuple(validated_reps),
                rejected_patches=(),
            )

        allowed_ctx = authorized_context_keys or set()
        for attempt in range(1, self.max_attempts + 1):
            raw_proposal = proposer(curr_cand, curr_rep, attempt)
            if raw_proposal is None:
                return RepairOutcome(
                    final_candidate=curr_cand,
                    final_report=curr_rep,
                    stop_reason="abstention",
                    attempts_used=attempt,
                    state_hash_history=tuple(hash_history),
                    validated_candidates=tuple(validated_cands),
                    validated_reports=tuple(validated_reps),
                    rejected_patches=tuple(rejected),
                )

            try:
                proposal = (
                    raw_proposal
                    if isinstance(raw_proposal, PatchProposal)
                    else PatchProposal.model_validate(raw_proposal)
                )
                base_bytes = contract_canonical_bytes(curr_cand)
                check_patch_base(proposal, base_bytes)
                check_patch_authorization(
                    proposal,
                    allowed_fields=self._authorized_suspects(curr_rep),
                    allowed_context_keys=allowed_ctx,
                )
                # Verify all cell references in patch actually exist in DocumentIR
                cell_idx = ir.cell_index()
                for fp in proposal.field_changes:
                    for ref in fp.evidence.references():
                        cell = cell_idx.get((ref.physical_page, ref.table_id, ref.cell_id))
                        if cell is None or cell.raw_text != ref.raw_text:
                            raise ContractError("PATCH_EVIDENCE_NOT_IN_IR")
                next_cand = self._apply_patch(curr_cand, proposal)
            except (ContractError, ValueError) as exc:
                code = exc.report.reason_code if isinstance(exc, ContractError) else "PATCH_INVALID"
                rejected.append(RejectedPatchAudit(attempt=attempt, reason_code=code))
                return RepairOutcome(
                    final_candidate=curr_cand,
                    final_report=curr_rep,
                    stop_reason="patch_rejected",
                    attempts_used=attempt,
                    state_hash_history=tuple(hash_history),
                    validated_candidates=tuple(validated_cands),
                    validated_reports=tuple(validated_reps),
                    rejected_patches=tuple(rejected),
                )

            # Every accepted patch MUST undergo full validation, including the final attempt (BS015)
            next_rep = self._validate(ir, ir_bytes, next_cand)
            next_hash = semantic_state_hash(next_cand)
            validated_cands.append(next_cand)
            validated_reps.append(next_rep)
            hash_history.append(next_hash)

            if next_rep.overall_status == "PASS":
                return RepairOutcome(
                    final_candidate=next_cand,
                    final_report=next_rep,
                    stop_reason="repaired_pass",
                    attempts_used=attempt,
                    state_hash_history=tuple(hash_history),
                    validated_candidates=tuple(validated_cands),
                    validated_reports=tuple(validated_reps),
                    rejected_patches=tuple(rejected),
                )

            if next_hash == curr_hash:
                return RepairOutcome(
                    final_candidate=next_cand,
                    final_report=next_rep,
                    stop_reason="no_progress",
                    attempts_used=attempt,
                    state_hash_history=tuple(hash_history),
                    validated_candidates=tuple(validated_cands),
                    validated_reports=tuple(validated_reps),
                    rejected_patches=tuple(rejected),
                )

            if next_hash in seen_hashes:
                return RepairOutcome(
                    final_candidate=next_cand,
                    final_report=next_rep,
                    stop_reason="repeated_state",
                    attempts_used=attempt,
                    state_hash_history=tuple(hash_history),
                    validated_candidates=tuple(validated_cands),
                    validated_reports=tuple(validated_reps),
                    rejected_patches=tuple(rejected),
                )

            seen_hashes.add(next_hash)
            curr_cand = next_cand
            curr_rep = next_rep
            curr_hash = next_hash

        return RepairOutcome(
            final_candidate=curr_cand,
            final_report=curr_rep,
            stop_reason="budget_exhausted",
            attempts_used=self.max_attempts,
            state_hash_history=tuple(hash_history),
            validated_candidates=tuple(validated_cands),
            validated_reports=tuple(validated_reps),
            rejected_patches=tuple(rejected),
        )


@dataclass(frozen=True)
class GeneralizedRepairOutcome:
    final_bundle: DimensionalFactBundle
    final_report: GeneralizedVerificationReport
    stop_reason: RepairStopReason
    attempts_used: int
    state_hash_history: tuple[str, ...]
    audit: tuple[dict[str, Any], ...] = ()


class GeneralizedRepairEngine:
    """Bounded repair loop for `fact_bundle.v2` using `GeneralizedVerifier` + visual/sign repair."""

    def __init__(self, verifier: GeneralizedVerifier, *, max_attempts: int = 3) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.verifier = verifier
        self.max_attempts = max_attempts

    @staticmethod
    def _authorized_sign_patch(
        before: DimensionalFactBundle,
        after: DimensionalFactBundle,
        report: GeneralizedVerificationReport,
    ) -> bool:
        """Sign repair cannot change amounts, membership, source evidence, or context."""
        if (
            after.bundle_version_id == before.bundle_version_id
            or after.parent_bundle_version_id != before.bundle_version_id
        ):
            return False
        excluded = {"bundle_version_id", "parent_bundle_version_id", "observations"}
        if before.model_dump(exclude=excluded) != after.model_dump(exclude=excluded):
            return False
        if tuple(o.item_id for o in before.observations) != tuple(
            o.item_id for o in after.observations
        ):
            return False
        suspects = {
            item
            for check in report.rule_checks
            if check.state == "FAIL"
            for item in check.suspect_item_ids
        }
        changes = 0
        for old, new in zip(before.observations, after.observations, strict=True):
            if old == new:
                continue
            changes += 1
            if (
                new.sign_convention != "elimination_deduction_positive_printed"
                or old.sign_convention != "as_printed"
                or not new.sign_evidence
                or not all(
                    any(
                        (proof.physical_page, proof.section_id) == (s.physical_page, s.section_id)
                        and s.char_start <= proof.char_start
                        and proof.char_end <= s.char_end
                        for s in old.span_evidence
                    )
                    for proof in new.sign_evidence
                )
            ):
                return False
            if old.item_id not in suspects or old.semantic_role not in {
                "inter_segment_elimination",
                "corporate_unallocated",
            }:
                return False
            fields = {"sign_convention", "sign_evidence"}
            if old.model_dump(exclude=fields) != new.model_dump(exclude=fields):
                return False
        return changes == 1

    def run(
        self,
        bundle: DimensionalFactBundle,
        *,
        anchors: StructuredAnchorSet | None,
        ir: DocumentIR | None = None,
        section_texts: Mapping[tuple[int, str], str] | None,
        proposer: Callable[
            [DimensionalFactBundle, GeneralizedVerificationReport, int],
            DimensionalFactBundle | None,
        ]
        | None = None,
        selector: Callable[
            [DimensionalFactBundle, GeneralizedVerificationReport, tuple[RepairOption, ...]],
            str | None,
        ]
        | None = None,
        member_reference: DimensionalFactBundle | None = None,
    ) -> GeneralizedRepairOutcome:
        if (proposer is None) == (selector is None):
            raise ValueError("Expected exactly one repair proposal protocol")
        audit: list[dict[str, Any]] = []
        curr_b = bundle
        curr_r = self.verifier.verify(curr_b, anchors=anchors, section_texts=section_texts, ir=ir)
        curr_h = generalized_semantic_state_hash(curr_b)
        history = [curr_h]
        seen = {curr_h}

        if curr_r.overall_status == "PASS":
            return GeneralizedRepairOutcome(curr_b, curr_r, "already_passed", 0, tuple(history))

        for attempt in range(1, self.max_attempts + 1):
            option = None
            if selector is not None:
                menu = repair_options(curr_b, curr_r, section_texts or {}, ir)
                if not menu:
                    return GeneralizedRepairOutcome(
                        curr_b, curr_r, "abstention", attempt - 1, tuple(history), tuple(audit)
                    )
                selection = selector(curr_b, curr_r, menu)
                option = next((o for o in menu if o.key == selection), None)
                audit.append(
                    {
                        "attempt": attempt,
                        "base_version": str(curr_b.bundle_version_id),
                        "before_state": curr_h,
                        "base_sha256": curr_r.bundle_sha256,
                        "anchor_sha256": curr_r.anchor_set_sha256,
                        "rules_sha256": curr_r.ruleset_sha256,
                        "before_gate": curr_r.overall_status,
                        "options": [o.key for o in menu],
                        "selection": selection,
                        "outcome": "abstention" if selection is None else "patch_rejected",
                    }
                )
                if selection is not None and option is None:
                    return GeneralizedRepairOutcome(
                        curr_b, curr_r, "patch_rejected", attempt, tuple(history), tuple(audit)
                    )
                nxt_b = option.apply(curr_b) if option else None
                if nxt_b and member_reference:
                    nxt_b = guard_segment_members(nxt_b, member_reference)
            else:
                assert proposer is not None
                nxt_b = proposer(curr_b, curr_r, attempt)
            if nxt_b is None:
                return GeneralizedRepairOutcome(
                    curr_b, curr_r, "abstention", attempt, tuple(history), tuple(audit)
                )
            try:
                nxt_b = DimensionalFactBundle.model_validate_json(nxt_b.model_dump_json())
            except ValueError:
                return GeneralizedRepairOutcome(
                    curr_b, curr_r, "patch_rejected", attempt, tuple(history), tuple(audit)
                )
            if selector is None and not self._authorized_sign_patch(curr_b, nxt_b, curr_r):
                return GeneralizedRepairOutcome(
                    curr_b, curr_r, "patch_rejected", attempt, tuple(history), tuple(audit)
                )
            nxt_r = self.verifier.verify(nxt_b, anchors=anchors, section_texts=section_texts, ir=ir)
            nxt_h = generalized_semantic_state_hash(nxt_b)
            if option:
                # Recheck all rules, including independent member and geometry guards.
                # Reject a patch that introduces a failure or does not improve its own rule.
                target = next(c for c in nxt_r.rule_checks if c.rid == option.check.rid)
                new_failures = {c.rid for c in nxt_r.rule_checks if c.state == "FAIL"} - {
                    c.rid for c in curr_r.rule_checks if c.state == "FAIL"
                }
                if option.action == "RECOVER_MISSING_COMPONENT" and option.check.rid.startswith(
                    "pdf_source_coverage_"
                ):
                    # A partial sum can accidentally fall within anchor rounding.
                    # Recovering the next actual cell must not stop at that accident.
                    # Only source completeness improves; retain any failing total,
                    # and require all anchors for PASS. Other metrics cannot regress.
                    new_failures -= {
                        c.rid
                        for c in nxt_r.rule_checks
                        if c.metric_id == option.item.metric_id
                        and (
                            c.rid == "seg_profit_reconciles_anchor"
                            or c.rid == f"pdf_{c.metric_id}_reconciles_anchor"
                        )
                    }
                role_resolved = (
                    option.action == "RECLASSIFY_ROLE" and target.reason_code == "ROLE_NOT_PRESENT"
                )
                improved = (
                    role_resolved
                    or target.state == "PASS"
                    or (
                        target.state == "FAIL"
                        and target.residual is not None
                        and option.check.residual is not None
                        and target.residual.copy_abs() < option.check.residual.copy_abs()
                    )
                )
                audit[-1].update(
                    {
                        "candidate_version": str(nxt_b.bundle_version_id),
                        "candidate_state": nxt_h,
                        "candidate_sha256": nxt_r.bundle_sha256,
                        "candidate_gate": nxt_r.overall_status,
                        "before_rule": option.check.model_dump(mode="json"),
                        "after_rules": [c.model_dump(mode="json") for c in nxt_r.rule_checks],
                        "reason_codes": list(nxt_r.reason_codes),
                        "item": option.item.model_dump(mode="json"),
                        "proof": [s.model_dump(mode="json") for s in option.proof],
                    }
                )
                if not improved or new_failures or nxt_r.grounding_state != "PASS":
                    return GeneralizedRepairOutcome(
                        curr_b, curr_r, "patch_rejected", attempt, tuple(history), tuple(audit)
                    )
                audit[-1]["outcome"] = "applied"
            history.append(nxt_h)
            if nxt_r.overall_status == "PASS":
                return GeneralizedRepairOutcome(
                    nxt_b, nxt_r, "repaired_pass", attempt, tuple(history), tuple(audit)
                )
            if nxt_h == curr_h:
                return GeneralizedRepairOutcome(
                    nxt_b, nxt_r, "no_progress", attempt, tuple(history), tuple(audit)
                )
            if nxt_h in seen:
                return GeneralizedRepairOutcome(
                    nxt_b, nxt_r, "repeated_state", attempt, tuple(history), tuple(audit)
                )
            seen.add(nxt_h)
            curr_b, curr_r, curr_h = nxt_b, nxt_r, nxt_h

        return GeneralizedRepairOutcome(
            curr_b, curr_r, "budget_exhausted", self.max_attempts, tuple(history), tuple(audit)
        )
