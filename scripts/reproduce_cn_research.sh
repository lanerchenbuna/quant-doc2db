#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
run=(uv run --locked python)
case "${1:-}" in
  "")
    "${run[@]}" -m scripts.cn.results check ;;
  --from-originals)
    "${run[@]}" -m scripts.cn.sources restore
    "${run[@]}" -m scripts.cn.sources restore-corrections
    "${run[@]}" -m scripts.data.fetch_benchmark --market cn --corpus-dir benchmarks/v3/development
    "${run[@]}" -m scripts.cn.labels --originals
    "${run[@]}" -m scripts.cn.replay_baseline
    "${run[@]}" -m scripts.cn.pit --exercise > artifacts/cn-research/pit-sqlite.jsonl
    "${run[@]}" -m scripts.cn.results check ;;
  --improved)
    "${run[@]}" -m scripts.cn.improvement_check check ;;
  --improved-from-originals)
    "${run[@]}" -m scripts.cn.sources restore
    "${run[@]}" -m scripts.cn.improvement_check replay ;;
  *) echo "Usage: $0 [--from-originals|--improved|--improved-from-originals]" >&2; exit 2 ;;
esac
