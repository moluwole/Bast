#!/usr/bin/env bash
# The benchmark is the ladder now: see bench/ladder/run.py (needs Docker; nothing is installed on the host).
#
#   bench/run.sh --runs 3 --duration 15 --stretch      # every rung, plus the hand-tuned stretch app at rung 5
#   bench/run.sh --rungs 4 --runs 1 --duration 5       # a quick look at one rung
#
# Then `python -m bench.ladder.report write bench/ladder/results.json` rewrites the table in bench/RESULTS.md.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec python3 -m bench.ladder.run "$@"
