#!/usr/bin/env bash
# Replay the locally retained real-document AG2 archive without model credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
archive="${1:-artifacts/agent-real-v1/first-run}"
mkdir -p artifacts/agent-real-v1/replays
replay_root="$(mktemp -d artifacts/agent-real-v1/replays/run.XXXXXX)"
uv run --locked python -m scripts.agent.replay_legacy --real \
  --archive "$archive" --output "$replay_root/trajectories"
echo "Replayed real-document trajectories without API calls: $replay_root/trajectories"
