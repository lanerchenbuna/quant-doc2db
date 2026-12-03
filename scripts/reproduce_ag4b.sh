#!/usr/bin/env bash
# Re-execute frozen AG4b 3-arm ablation trajectories using local originals and cached responses; never use an API.
set -euo pipefail
cd "$(dirname "$0")/.."
suite="${1:-benchmarks/ag4b}"
archive="${2:-artifacts/ag4b/first-run}"
if [[ ! -f "$archive/summary.json" ]]; then
  echo "Missing local original/response archive: $archive. No online fallback." >&2
  exit 2
fi
mkdir -p artifacts/ag4b/replays
replay_root="$(mktemp -d artifacts/ag4b/replays/run.XXXXXX)"
uv run --locked python -m scripts.agent.replay_legacy --ag4b \
  --suite "$suite" --archive "$archive" --output "$replay_root/trajectories"
echo "Replayed frozen AG4b 18 trajectories without API calls: $replay_root/trajectories"
