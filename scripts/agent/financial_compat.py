"""Registered Agent-era source transition; frozen financial experiments stay immutable."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from scripts.benchmarks.replay_archive import source_trees

ROOT = Path(__file__).resolve().parents[2]
TRANSITION = ("pre_agent", "agent-v1/reconstruct-financial-0.2.5.patch")
AG3_TRANSITION = ("agent_v1", "agent-real-v2/reconstruct-agent-v1.patch")


def code_hash(source: Path) -> str:
    package = source / "quant_doc2db"
    content = {
        str(p.relative_to(package)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(package.rglob("*.py"))
    }
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def registration() -> dict[str, Any]:
    record: dict[str, Any] = json.loads(
        (ROOT / "benchmarks/agent-v1/financial-compatibility.json").read_bytes()
    )
    patch = ROOT / "benchmarks" / TRANSITION[1]
    if hashlib.sha256(patch.read_bytes()).hexdigest() != record["patch_sha256"]:
        raise ValueError("Changed financial source reconstruction patch")
    if code_hash(ROOT / "src") != record["checkout_code_sha256"]:
        transition = agent_v2_registration()
        if transition["predecessor_code_sha256"] != record["checkout_code_sha256"]:
            raise ValueError("Wrong AG3 predecessor")
        record = {**record, "checkout_code_sha256": transition["checkout_code_sha256"]}
    return record


def agent_v2_registration() -> dict[str, Any]:
    record: dict[str, Any] = json.loads(
        (ROOT / "benchmarks/agent-real-v2/financial-compatibility.json").read_bytes()
    )
    patch = ROOT / "benchmarks" / AG3_TRANSITION[1]
    if hashlib.sha256(patch.read_bytes()).hexdigest() != record["patch_sha256"]:
        raise ValueError("Changed AG3 source reconstruction patch")
    if code_hash(ROOT / "src") != record["checkout_code_sha256"]:
        raise ValueError("Unregistered Agent checkout; rerun financial regression")
    return record


def validate_frozen_source(expected: str) -> None:
    record = registration()
    if record["baseline_code_sha256"] != expected:
        raise ValueError("Wrong financial predecessor")
    with tempfile.TemporaryDirectory(prefix="agent-financial-check-") as tmp:
        trees = source_trees(ROOT, Path(tmp), (AG3_TRANSITION, TRANSITION))
        if code_hash(trees["pre_agent"]) != expected:
            raise ValueError("Frozen financial reconstruction hash mismatch")
