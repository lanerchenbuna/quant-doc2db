"""Read-only contract loading and referential checks; no inference, repair, or publishing."""

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from quant_doc2db.contracts.candidate import ContextKey, RawCandidate
from quant_doc2db.contracts.common import Contract, FieldId
from quant_doc2db.contracts.errors import ErrorCode, ErrorReport
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.contracts.patch import PatchProposal
from quant_doc2db.contracts.registry import CONTRACTS

MAX_CONTRACT_BYTES = 8 * 1024 * 1024


class ContractError(Exception):
    def __init__(self, reason_code: str) -> None:
        self.report = ErrorReport(
            error_code=ErrorCode.CONTRACT_INVALID,
            stage="contract",
            retryable=False,
            reason_code=reason_code,
        )
        super().__init__(reason_code)


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def reject_constant(value: str) -> None:
    raise ContractError("NONFINITE_JSON_NUMBER")


def contract_canonical_bytes(contract: Contract) -> bytes:
    """Deterministic sorted UTF-8 JSON bytes for any strict Contract (Money serialized as text)."""
    return json.dumps(
        contract.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def parse_contract(raw: bytes) -> Contract:
    if len(raw) > MAX_CONTRACT_BYTES:
        raise ContractError("CONTRACT_TOO_LARGE")
    try:
        data = json.loads(raw, object_pairs_hook=unique_keys, parse_constant=reject_constant)
        if not isinstance(data, dict):
            raise ContractError("JSON_OBJECT_REQUIRED")
        version = data.get("schema_version")
        if not isinstance(version, str) or version not in CONTRACTS:
            raise ContractError("UNSUPPORTED_SCHEMA_VERSION")
        # Use JSON validation so UUID/date/tuple transport forms remain strict and portable.
        return CONTRACTS[version].model_validate_json(raw)
    except (ValidationError, ValueError, UnicodeError, RecursionError) as exc:
        raise ContractError("SCHEMA_VALIDATION_FAILED") from exc


def read_contract_bytes(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONTRACT_BYTES + 1)
    except OSError as exc:
        raise ContractError("CONTRACT_UNREADABLE") from exc
    if len(raw) > MAX_CONTRACT_BYTES:
        raise ContractError("CONTRACT_TOO_LARGE")
    return raw


def check_candidate_ir(candidate: RawCandidate, raw_ir: bytes) -> None:
    ir = parse_contract(raw_ir)
    if not isinstance(ir, DocumentIR):
        raise ValueError("expected DocumentIR")
    if hashlib.sha256(raw_ir).hexdigest() != candidate.ir_sha256:
        raise ValueError("candidate IR hash mismatch")
    if candidate.document_version_id != ir.document_version_id:
        raise ValueError("candidate and IR refer to different source versions")
    selected = [t for p in ir.pages for t in p.tables if t.table_id == candidate.column.table_id]
    if not selected or candidate.column.column_index >= selected[0].column_count:
        raise ValueError("selected table/column does not exist")
    index = ir.cell_index()
    for ref in candidate.references():
        ir.resolve_indexed(ref, index)


def check_patch_base(patch: PatchProposal, raw_base: bytes) -> None:
    base = parse_contract(raw_base)
    if not isinstance(base, RawCandidate):
        raise ValueError("expected RawCandidate baseline")
    if (patch.document_version_id, patch.parent_candidate_id, patch.parent_candidate_sha256) != (
        base.document_version_id,
        base.candidate_version_id,
        hashlib.sha256(raw_base).hexdigest(),
    ):
        raise ValueError("patch baseline identity/hash mismatch")
    for change in patch.field_changes:
        if base.fields[change.field_id].raw_value != change.old_raw_value:
            raise ValueError("patch old token differs from baseline")
    if patch.context_change and patch.context_change.old_context != base.context:
        raise ValueError("patch old context differs from baseline")


def check_patch_authorization(
    patch: PatchProposal, *, allowed_fields: set[FieldId], allowed_context_keys: set[ContextKey]
) -> None:
    # Caller supplies trusted authorization; a proposal cannot grant itself permissions.
    if not set(patch.authorized_fields).issubset(allowed_fields) or not set(
        patch.authorized_context_keys
    ).issubset(allowed_context_keys):
        raise ValueError("proposal exceeds caller-authorized scope")
