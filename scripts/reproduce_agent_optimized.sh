#!/usr/bin/env bash
# Re-execute frozen AG3 tools using local originals and cached responses; never use an API.
set -euo pipefail
cd "$(dirname "$0")/.."
suite="${1:-benchmarks/agent-real-v2/holdout}"
archive="${2:-artifacts/agent-real-v2/holdout-first}"
if [[ ! -f "$archive/summary.json" ]]; then
  echo "Missing local original/response archive: $archive. No online fallback." >&2
  exit 2
fi
mkdir -p artifacts/agent-real-v2/replays
replay_root="$(mktemp -d artifacts/agent-real-v2/replays/run.XXXXXX)"
uv run --locked python scripts/agent_optimized_benchmark.py replay \
  --suite "$suite" --archive "$archive" --output "$replay_root/trajectories"
echo "Replayed frozen AG3 trajectories without API calls: $replay_root/trajectories"
