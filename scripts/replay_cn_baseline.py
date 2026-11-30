"""Preserve the first CN experiment by replaying its registered pre-improvement source."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

from cn_research_sources import ROOT
from replay_archive import source_trees


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cn-baseline-") as tmp:
        from pathlib import Path

        trees = source_trees(
            ROOT,
            Path(tmp),
            (
                ("pre_agent", "agent-v1/reconstruct-financial-0.2.5.patch"),
                ("pre_cn4", "cn_research/improvement/reconstruct-pre-cn4.patch"),
            ),
        )
        env = {**os.environ, "PYTHONPATH": str(trees["pre_cn4"])}
        for script in ("cn_research_pdf_control.py", "cn_research_replay.py"):
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / script)], env=env, cwd=ROOT, check=True
            )


if __name__ == "__main__":
    main()
