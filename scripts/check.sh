#!/usr/bin/env bash
# Runs every check that CI requires before a merge into main.
# The same script runs locally, in cloud sessions and in CI, so the three cannot drift apart.
# Usage: bash scripts/check.sh
set -uo pipefail
cd "$(dirname "$0")/.."

failures=()

run() {
  local name="$1"; shift
  echo "::group::${name}"
  if "$@"; then
    echo "PASS ${name}"
  else
    echo "FAIL ${name}" >&2
    failures+=("${name}")
  fi
  echo "::endgroup::"
}

run "Unit tests" python3 -m unittest discover -s tests -v

if ((${#failures[@]})); then
  echo >&2
  echo "Failed checks:" >&2
  printf '  - %s\n' "${failures[@]}" >&2
  exit 1
fi
echo
echo "All checks passed."
