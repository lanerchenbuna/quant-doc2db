#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
run=(uv run --locked python)
case "${1:-}" in
  "")
    "${run[@]}" scripts/cn_research_results.py check ;;
  --from-originals)
    "${run[@]}" scripts/cn_research_sources.py restore
    "${run[@]}" scripts/cn_research_sources.py restore-corrections
    "${run[@]}" scripts/fetch_benchmark.py --market cn --corpus-dir benchmarks/v3/development
    "${run[@]}" scripts/cn_research_labels.py --originals
    "${run[@]}" scripts/replay_cn_baseline.py
    "${run[@]}" scripts/cn_research_pit.py --exercise > artifacts/cn-research/pit-sqlite.jsonl
    "${run[@]}" scripts/cn_research_results.py check ;;
  --improved)
    "${run[@]}" scripts/cn_research_improvement_check.py check ;;
  --improved-from-originals)
    "${run[@]}" scripts/cn_research_sources.py restore
    "${run[@]}" scripts/cn_research_improvement_check.py replay ;;
  *) echo "Usage: $0 [--from-originals|--improved|--improved-from-originals]" >&2; exit 2 ;;
esac
