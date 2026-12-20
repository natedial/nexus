#!/bin/bash
set -euo pipefail

PACKAGE_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="${RESEARCH_ANALYST_PYTHON:-$PACKAGE_ROOT/.venv/bin/python3}"

if [[ ! -x "$PYTHON" ]]; then
    echo "research-analyst: Python not found or not executable: $PYTHON" >&2
    echo "research-analyst: install the package venv or set RESEARCH_ANALYST_PYTHON" >&2
    exit 2
fi

cd "$PACKAGE_ROOT"
exec "$PYTHON" -m research_analysis_layer.hourly_tick
