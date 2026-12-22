#!/bin/bash
# Index [from, to] from scratch with one process, phase after phase. Run from an unmodified
# checkout (STS_CODE_DIR), this is the reference of a parity check. Recreates the database
# first (prepare_db.sh).
# usage: DROP_DATABASE=<db name> run_sequential.sh <env-file> <from> <to>
#   PHASES_ARGS: extra arguments for phases.py, e.g. "--erc20-bounded"
#   STS_CODE_DIR, PYTHON: as in run_parallel.sh
set -euo pipefail
if [ $# -ne 3 ] || [[ ! "$2 $3" =~ ^[0-9]+\ [0-9]+$ ]]; then
  sed -n '5p' "$0" >&2
  exit 2
fi
if [ "$2" -gt "$3" ]; then
  echo "<from> $2 is after <to> $3" >&2
  exit 2
fi
SCRIPTS_DIR=$(dirname "$(realpath "$0")")
# Absolute, as the scripts cd; -s keeps a venv's symlinked interpreter
PYTHON=$(command -v "${PYTHON:-python}") || {
  echo "Python interpreter not found, set PYTHON" >&2
  exit 2
}
PYTHON=$(realpath -s "$PYTHON")
ENV_FILE=$(realpath "$1")
FROM_BLOCK=$2
TO_BLOCK=$3

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
CODE_DIR=$(realpath "${STS_CODE_DIR:-$SCRIPTS_DIR/../..}")
export STS_CODE_DIR=$CODE_DIR
"$SCRIPTS_DIR"/prepare_db.sh "$ENV_FILE" "$FROM_BLOCK"
cd "$CODE_DIR" # Celery puts the working directory first on sys.path
export PYTHONPATH=$CODE_DIR
t0=$(date +%s.%N)
# shellcheck disable=SC2086  # PHASES_ARGS is a list of arguments
"$PYTHON" -u "$SCRIPTS_DIR"/phases.py --from-block "$FROM_BLOCK" --to-block "$TO_BLOCK" ${PHASES_ARGS:-}
echo "TOTAL_WALL $(awk "BEGIN {printf \"%.1f\", $(date +%s.%N) - $t0}") s"
echo "RUN COMPLETE"
