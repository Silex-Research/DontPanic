#!/usr/bin/env bash
# Canonical local verification. Run it from any directory:
#
#   ./scripts/verify.sh --fast    inner loop: lint, plus the tests that are fast
#                                 or related to your changes
#   ./scripts/verify.sh           full gate: lint plus every gating CI step
#
# See --help for options. The checks live in scripts/verify_checks.py.
# Works with bash 3.2 (macOS) and newer.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -x .venv/bin/python ]; then
  PYTHON="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  echo "verify.sh: python3 not found; see CONTRIBUTING.md for setup" >&2
  exit 1
fi

exec "$PYTHON" "$ROOT/scripts/verify_checks.py" "$@"
