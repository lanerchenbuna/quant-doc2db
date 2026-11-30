#!/usr/bin/env bash
# Replay synthetic Agent smoke trajectories; never reads a model credential.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run --locked --no-dev python - <<'PY'
import hashlib
import json
from pathlib import Path
root = Path("benchmarks/agent-v1").resolve()
snapshot = json.loads((root / "smoke-snapshot.json").read_bytes())
for name, expected in snapshot["files"].items():
    path = (root / name).resolve()
    if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit("Agent smoke archive changed: " + name)
print("Agent smoke archive hashes verified")
PY
mkdir -p artifacts/agent-replay
replay_dir="$(mktemp -d artifacts/agent-replay/run.XXXXXX)"
for kind in financial announcement research news; do
  code=0
  uv run --locked --no-dev python -m scripts.agent.replay_legacy \
    --archive "benchmarks/agent-v1/smoke/$kind" \
    --output "$replay_dir/$kind" > "$replay_dir/$kind.json" || code=$?
  if [[ "$code" != 0 && "$code" != 4 ]]; then
    echo "Agent replay failed: $kind" >&2
    exit "$code"
  fi
done
echo "Reproduced four synthetic Agent trajectories with zero API calls: $replay_dir"
