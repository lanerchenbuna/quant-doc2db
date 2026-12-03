"""Preserve the first CN experiment by replaying its registered pre-improvement source."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

from scripts.agent.financial_compat import AGENT_TRANSITIONS, TRANSITION
from scripts.benchmarks.replay_archive import source_trees
from scripts.cn.sources import ROOT


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cn-baseline-") as tmp:
        from pathlib import Path

        trees = source_trees(
            ROOT,
            Path(tmp),
            (
                *AGENT_TRANSITIONS,
                TRANSITION,
                ("pre_cn4", "cn_research/improvement/reconstruct-pre-cn4.patch"),
            ),
        )
        env = {**os.environ, "PYTHONPATH": str(trees["pre_cn4"])}
        for module in ("scripts.cn.pdf_control", "scripts.cn.replay"):
            subprocess.run([sys.executable, "-m", module], env=env, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
