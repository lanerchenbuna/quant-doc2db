"""Reconstruct the registered AG1 runtime for old Agent trajectories, without API calls."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.agent.financial_compat import AG3_TRANSITION, agent_v2_registration, code_hash
from scripts.benchmarks.replay_archive import source_trees

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    registration = agent_v2_registration()
    with tempfile.TemporaryDirectory(prefix="agent-legacy-") as tmp:
        root = Path(tmp).resolve()
        source = source_trees(ROOT, root, (AG3_TRANSITION,))["agent_v1"]
        if code_hash(source) != registration["predecessor_code_sha256"]:
            raise ValueError("AG1_RECONSTRUCTION_HASH_MISMATCH")
        if args.real:
            checkout = root / "checkout"
            shutil.copytree(source, checkout / "src")
            freeze = json.loads((ROOT / "benchmarks/agent-real-v1/freeze.json").read_bytes())
            for name in freeze["files"]:
                if name.startswith("src/"):
                    continue
                target = checkout / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, target)
            shutil.copy2(
                ROOT / "benchmarks/agent-real-v1/freeze.json",
                checkout / "benchmarks/agent-real-v1/freeze.json",
            )
            manifest = json.loads((ROOT / "benchmarks/agent-real-v1/manifest.json").read_bytes())
            for row in manifest["documents"]:
                target = checkout / row["path"]
                if not target.resolve().is_relative_to(checkout):
                    raise ValueError("INVALID_FROZEN_SOURCE_PATH")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / row["path"], target)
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
        if completed.returncode not in ({0} if args.real else {0, 4}):
            raise SystemExit(completed.returncode)


if __name__ == "__main__":
    main()
