#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
usage='Usage: ./scripts/reproduce_benchmark.sh [--release-check]'
case "${1:-}" in
    -h|--help) echo "$usage"; exit 0 ;;
esac
if (( $# > 1 )) || [[ $# == 1 && "$1" != "--release-check" ]]; then
    if [[ -f scripts/reproduce_research.sh ]]; then
        exec bash scripts/reproduce_research.sh "$@"
    fi
    echo "$usage" >&2
    exit 2
fi

runner=(uv run --locked --no-dev python)
for corpus in benchmarks/v6/{blind,confirmation,qualification}; do
    "${runner[@]}" -m scripts.data.fetch_benchmark --corpus-dir "$corpus"
    "${runner[@]}" -m scripts.checks.benchmark --corpus-dir "$corpus"
done
if [[ "${1:-}" == "--release-check" ]]; then
    for corpus in benchmarks/v6/{calibrated,qualification/caption-audit}; do
        "${runner[@]}" -m scripts.checks.benchmark --corpus-dir "$corpus"
    done
fi
"${runner[@]}" -m scripts.benchmarks.compare_issuer_schedule
"${runner[@]}" -m scripts.benchmarks.replay_archive "$@"
