"""Reconstruct registered AG1/AG3/AG4b runtimes for frozen Agent trajectories, without API calls."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.agent.financial_compat import (
    AG4_TRANSITION,
    AG5_TRANSITION,
    AGENT_TRANSITIONS,
    agent_v2_registration,
    agent_v3_registration,
    agent_v4_registration,
    code_hash,
)
from scripts.benchmarks.replay_archive import source_trees

ROOT = Path(__file__).resolve().parents[2]


def _stage_frozen_suite(source_pkg: Path, checkout: Path, suite: Path) -> Path:
    shutil.copytree(source_pkg, checkout / "src")
    suite_rel = suite.resolve().relative_to(ROOT)
    freeze = json.loads((ROOT / suite_rel / "freeze.json").read_bytes())
    for name in freeze["files"]:
        if name.startswith("src/"):
            continue
        target = checkout / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    freeze_dst = checkout / suite_rel / "freeze.json"
    freeze_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / suite_rel / "freeze.json", freeze_dst)
    manifest = json.loads((ROOT / suite_rel / "manifest.json").read_bytes())
    for row in manifest["documents"]:
        target = checkout / row["path"]
        if not target.resolve().is_relative_to(checkout):
            raise ValueError("INVALID_FROZEN_SOURCE_PATH")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / row["path"], target)
    return suite_rel


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="Replay frozen AG2 real suite")
    parser.add_argument("--ag3", action="store_true", help="Replay frozen AG3 real suite")
    parser.add_argument("--ag4b", action="store_true", help="Replay frozen AG4b 3-arm suite")
    parser.add_argument("--suite", type=Path, default=ROOT / "benchmarks/agent-real-v2/holdout")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="agent-legacy-") as tmp:
        root = Path(tmp).resolve()
        if args.ag4b:
            v4_reg = agent_v4_registration()
            source = source_trees(ROOT, root, (AG5_TRANSITION,))["agent_v3"]
            if code_hash(source) != v4_reg["predecessor_code_sha256"]:
                raise ValueError("AG4B_RECONSTRUCTION_HASH_MISMATCH")
            checkout = root / "checkout"
            suite_rel = _stage_frozen_suite(source, checkout, args.suite)
            # Copy scripts package __init__.py files so module imports work cleanly.
            for init_py in (ROOT / "scripts").rglob("__init__.py"):
                dst_init = checkout / init_py.relative_to(ROOT)
                dst_init.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(init_py, dst_init)
            source_env = f"{checkout / 'src'}{os.pathsep}{checkout}"
            command = [
                sys.executable,
                str(checkout / "scripts/agent/benchmark_v3.py"),
                "replay",
                "--suite",
                str(checkout / suite_rel),
                "--archive",
                str(args.archive.resolve()),
                "--output",
                str(args.output.resolve()),
            ]
            completed = subprocess.run(
                command, env={**os.environ, "PYTHONPATH": source_env}, check=False
            )
            if completed.returncode != 0:
                raise SystemExit(completed.returncode)
            return

        if args.ag3:
            v3_reg = agent_v3_registration()
            source = source_trees(ROOT, root, (AG5_TRANSITION, AG4_TRANSITION))["agent_v2"]
            if code_hash(source) != v3_reg["predecessor_code_sha256"]:
                raise ValueError("AG3_RECONSTRUCTION_HASH_MISMATCH")
            checkout = root / "checkout"
            suite_rel = _stage_frozen_suite(source, checkout, args.suite)
            source = checkout / "src"
            command = [
                sys.executable,
                str(checkout / "scripts/agent_optimized_benchmark.py"),
                "replay",
                "--suite",
                str(checkout / suite_rel),
                "--archive",
                str(args.archive.resolve()),
                "--output",
                str(args.output.resolve()),
            ]
        else:
            v2_reg = agent_v2_registration()
            source = source_trees(ROOT, root, AGENT_TRANSITIONS)["agent_v1"]
            if code_hash(source) != v2_reg["predecessor_code_sha256"]:
                raise ValueError("AG1_RECONSTRUCTION_HASH_MISMATCH")
            if args.real:
                checkout = root / "checkout"
                _stage_frozen_suite(source, checkout, ROOT / "benchmarks/agent-real-v1")
                source = checkout / "src"
                command = [
                    sys.executable,
                    str(checkout / "scripts/agent_real_benchmark.py"),
                    "replay",
                    "--archive",
                    str(args.archive.resolve()),
                    "--output",
                    str(args.output.resolve()),
                ]
            else:
                command = [
                    sys.executable,
                    "-m",
                    "quant_doc2db",
                    "agent",
                    "replay",
                    str(args.archive.resolve()),
                    "--output-dir",
                    str(args.output.resolve()),
                ]
        completed = subprocess.run(
            command, env={**os.environ, "PYTHONPATH": str(source)}, check=False
        )
        if completed.returncode not in ({0} if (args.real or args.ag3) else {0, 4}):
            raise SystemExit(completed.returncode)


if __name__ == "__main__":
    main()
