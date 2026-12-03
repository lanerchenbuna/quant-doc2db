"""Registered Agent-era source transitions; frozen historical experiments stay immutable."""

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
AG4_TRANSITION = ("agent_v2", "ag4a/reconstruct-agent-v2.patch")
AG5_TRANSITION = ("agent_v3", "ag5a/reconstruct-ag4b.patch")
AGENT_TRANSITIONS = (AG5_TRANSITION, AG4_TRANSITION, AG3_TRANSITION)


def code_hash(source: Path) -> str:
    package = source / "quant_doc2db"
    content = {
        str(p.relative_to(package)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(package.rglob("*.py"))
    }
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _load_transition(meta_rel: str, transition: tuple[str, str]) -> dict[str, Any]:
    record: dict[str, Any] = json.loads((ROOT / meta_rel).read_bytes())
    patch = ROOT / "benchmarks" / transition[1]
    if hashlib.sha256(patch.read_bytes()).hexdigest() != record["patch_sha256"]:
        raise ValueError(f"Changed source reconstruction patch: {transition[1]}")
    return record


def agent_v4_registration() -> dict[str, Any]:
    v4 = _load_transition("benchmarks/ag5a/financial-compatibility.json", AG5_TRANSITION)
    if code_hash(ROOT / "src") != v4["checkout_code_sha256"]:
        raise ValueError("Unregistered Agent checkout; update compatibility patch and rerun checks")
    return v4


def agent_v3_registration() -> dict[str, Any]:
    v3 = _load_transition("benchmarks/ag4a/financial-compatibility.json", AG4_TRANSITION)
    current = code_hash(ROOT / "src")
    if current != v3["checkout_code_sha256"]:
        v4 = agent_v4_registration()
        if v4["predecessor_code_sha256"] != v3["checkout_code_sha256"]:
            raise ValueError("Wrong AG5a predecessor")
    return v3


def agent_v2_registration() -> dict[str, Any]:
    v2 = _load_transition("benchmarks/agent-real-v2/financial-compatibility.json", AG3_TRANSITION)
    current = code_hash(ROOT / "src")
    if current != v2["checkout_code_sha256"]:
        v3 = agent_v3_registration()
        if v3["predecessor_code_sha256"] != v2["checkout_code_sha256"]:
            raise ValueError("Wrong AG4a predecessor")
    return v2


def registration() -> dict[str, Any]:
    record: dict[str, Any] = json.loads(
        (ROOT / "benchmarks/agent-v1/financial-compatibility.json").read_bytes()
    )
    patch = ROOT / "benchmarks" / TRANSITION[1]
    if hashlib.sha256(patch.read_bytes()).hexdigest() != record["patch_sha256"]:
        raise ValueError("Changed financial source reconstruction patch")
    current = code_hash(ROOT / "src")
    if current != record["checkout_code_sha256"]:
        v2 = _load_transition(
            "benchmarks/agent-real-v2/financial-compatibility.json", AG3_TRANSITION
        )
        if v2["predecessor_code_sha256"] != record["checkout_code_sha256"]:
            raise ValueError("Wrong AG3 predecessor")
        if current == v2["checkout_code_sha256"]:
            return {**record, "checkout_code_sha256": v2["checkout_code_sha256"]}
        v3 = agent_v3_registration()
        if v3["predecessor_code_sha256"] != v2["checkout_code_sha256"]:
            raise ValueError("Wrong AG4a predecessor")
        if current == v3["checkout_code_sha256"]:
            return {**record, "checkout_code_sha256": v3["checkout_code_sha256"]}
        v4 = agent_v4_registration()
        record = {**record, "checkout_code_sha256": v4["checkout_code_sha256"]}
    return record


def validate_frozen_source(expected: str) -> None:
    record = registration()
    if record["baseline_code_sha256"] != expected:
        raise ValueError("Wrong financial predecessor")
    with tempfile.TemporaryDirectory(prefix="agent-financial-check-") as tmp:
        trees = source_trees(ROOT, Path(tmp), (*AGENT_TRANSITIONS, TRANSITION))
        if code_hash(trees["pre_agent"]) != expected:
            raise ValueError("Frozen financial reconstruction hash mismatch")
