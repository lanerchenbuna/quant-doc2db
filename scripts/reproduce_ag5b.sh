#!/usr/bin/env bash
# Re-execute all 22 frozen AG5b validation, variance, and legacy-control trajectories without API calls.
set -euo pipefail
cd "$(dirname "$0")/.."
suite="${1:-benchmarks/ag5b}"
archive="${2:-artifacts/ag5b/first-run}"
if [[ ! -f "$archive/summary.json" ]]; then
  echo "Missing local original/response archive: $archive. No online fallback." >&2
  exit 2
fi
mkdir -p artifacts/ag5b/replays
replay_root="$(mktemp -d artifacts/ag5b/replays/run.XXXXXX)"
uv run --locked python -m scripts.agent.benchmark_v4 replay \
  --suite "$suite" --archive "$archive" --output "$replay_root/trajectories"
echo "Replayed frozen AG5b 22 trajectories without API calls: $replay_root/trajectories"
