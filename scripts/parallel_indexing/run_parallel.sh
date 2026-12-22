#!/bin/bash
# Index [from, to] from scratch with N work-stealing workers, then run the regular
# ERC20 and consolidation phases. Recreates the database first (prepare_db.sh).
# usage: DROP_DATABASE=<db name> run_parallel.sh <env-file> <from> <to> <workers> <log-prefix> [mode]
#   mode:
#     (none)            ERC20 runs as the regular sequential task (to the live chain head)
#     --discovery-only  stop after SafeEvents discovery
#     --parallel-erc20  after discovery, N ERC20 workers cover [from, to]; the regular
#                       task then resumes from to+1
#   Environment:
#     QUEUE_WINDOW_BLOCKS    blocks per queue item (default: ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX)
#     QUEUE_REDIS_URL        Redis for the queues (default: REDIS_URL), keys queue:<kind>:<db name>
#     PARALLEL_CONSOLIDATION=1  consolidate with N processes taking Safes from a queue, then a
#                            sequential pass for anything still pending (e.g. a Safe skipped
#                            on a lock)
#     OVERLAP_CONSOLIDATION=1   with PARALLEL_CONSOLIDATION=1 and --parallel-erc20:
#                            consolidate while the ERC20 workers run
#     WORKER_ARGS / PHASES_ARGS  extra arguments for window_worker.py / phases.py,
#                            e.g. "--split-tail --retry-delay 20 --max-retries 60" / "--erc20-bounded"
#     STS_CODE_DIR           service checkout to run (default: this repository)
#     PYTHON                 interpreter with the service's requirements (default: python)
set -euo pipefail
if [ $# -lt 5 ] || [ $# -gt 6 ] || [[ ! "$2 $3 $4" =~ ^[0-9]+\ [0-9]+\ [1-9][0-9]*$ ]]; then
  sed -n '2,4p' "$0" >&2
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
WORKERS=$4
PREFIX=$(realpath -m "$5")
MODE=${6:-}
case "$MODE" in
  "" | --discovery-only | --parallel-erc20) ;;
  *)
    echo "unknown mode: $MODE" >&2
    exit 2
    ;;
esac

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
QUEUE_WINDOW_BLOCKS=${QUEUE_WINDOW_BLOCKS:-${ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX:-0}}
if [ "$QUEUE_WINDOW_BLOCKS" -lt 1 ]; then
  echo "set QUEUE_WINDOW_BLOCKS or ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX (blocks per eth_getLogs call)" >&2
  exit 2
fi
CODE_DIR=$(realpath "${STS_CODE_DIR:-$SCRIPTS_DIR/../..}")
export STS_CODE_DIR=$CODE_DIR
"$SCRIPTS_DIR"/prepare_db.sh "$ENV_FILE" "$FROM_BLOCK"
mkdir -p "$(dirname "$PREFIX")"
cd "$CODE_DIR" # Celery puts the working directory first on sys.path
export PYTHONPATH=$CODE_DIR
DB_NAME=$("$PYTHON" -c 'import os, environ; print(environ.Env.db_url_config(os.environ["DATABASE_URL"])["NAME"])')
QUEUE_REDIS=${QUEUE_REDIS_URL:-$REDIS_URL}

elapsed() {
  awk "BEGIN {printf \"%.1f\", $(date +%s.%N) - $1}"
}

# Processes started by this shell, stopped when it exits for any reason
cleanup() {
  if ((${#CHILD_PIDS[@]})); then
    kill "${CHILD_PIDS[@]}" 2> /dev/null || true
  fi
}
set_traps() {
  CHILD_PIDS=()
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
}
set_traps

# wait_children <pid>...: wait for all of them, return 1 as soon as one fails
wait_children() {
  local pids=("$@") i
  while ((${#pids[@]})); do
    sleep 1
    for i in "${!pids[@]}"; do
      kill -0 "${pids[i]}" 2> /dev/null && continue
      wait "${pids[i]}" || return 1
      unset "pids[i]"
    done
  done
}

# run_workers <indexer> <label>: queue [FROM, TO], run WORKERS workers until it drains
run_workers() {
  local indexer=$1 label=$2
  local queue_key="queue:$indexer:$DB_NAME"
  local t0 pids=() failed=0 i
  "$PYTHON" "$SCRIPTS_DIR"/queue_tool.py populate --queue-key "$queue_key" \
    --redis-url "$QUEUE_REDIS" --from-block "$FROM_BLOCK" --to-block "$TO_BLOCK" \
    --window "$QUEUE_WINDOW_BLOCKS"
  t0=$(date +%s.%N)
  for i in $(seq 1 "$WORKERS"); do
    # shellcheck disable=SC2086  # WORKER_ARGS is a list of arguments
    "$PYTHON" -u "$SCRIPTS_DIR"/window_worker.py --indexer "$indexer" --worker-id "w$i" \
      --queue-key "$queue_key" --redis-url "$QUEUE_REDIS" ${WORKER_ARGS:-} \
      > "${PREFIX}_${label}_w$i.log" 2>&1 &
    pids+=($!)
  done
  CHILD_PIDS+=("${pids[@]}")
  echo "started $WORKERS $indexer worker(s): ${pids[*]}"
  wait_children "${pids[@]}" || failed=1
  echo "${label^^}_WALL $(elapsed "$t0") s (includes per-worker Django startup)"
  "$PYTHON" "$SCRIPTS_DIR"/queue_tool.py status --queue-key "$queue_key" --redis-url "$QUEUE_REDIS"
  for i in $(seq 1 "$WORKERS"); do
    grep -h '^STATS' "${PREFIX}_${label}_w$i.log" || echo "$label w$i: NO STATS"
  done
  if [ "$failed" = 1 ]; then
    echo "A $indexer WORKER FAILED - stopping"
    exit 1
  fi
}

# run_consolidation: queue Safes (largest backlog first), run WORKERS consolidation workers
run_consolidation() {
  local queue_key="queue:consolidation:$DB_NAME"
  local t0 pids=() failed=0 i
  "$PYTHON" "$SCRIPTS_DIR"/consolidation_worker.py populate --queue-key "$queue_key" \
    --redis-url "$QUEUE_REDIS"
  t0=$(date +%s.%N)
  for i in $(seq 1 "$WORKERS"); do
    "$PYTHON" -u "$SCRIPTS_DIR"/consolidation_worker.py work --queue-key "$queue_key" \
      --redis-url "$QUEUE_REDIS" --worker-id "w$i" > "${PREFIX}_consolidation_w$i.log" 2>&1 &
    pids+=($!)
  done
  CHILD_PIDS+=("${pids[@]}")
  wait_children "${pids[@]}" || failed=1
  echo "CONSOLIDATION_WALL $(elapsed "$t0") s (includes per-worker Django startup)"
  for i in $(seq 1 "$WORKERS"); do
    grep -h '^STATS' "${PREFIX}_consolidation_w$i.log" || echo "consolidation w$i: NO STATS"
  done
  if [ "$failed" = 1 ]; then
    echo "A consolidation WORKER FAILED - stopping"
    exit 1
  fi
}

# phases <phases>: the sequential phases after the workers
phases() {
  # shellcheck disable=SC2086  # PHASES_ARGS is a list of arguments
  "$PYTHON" -u "$SCRIPTS_DIR"/phases.py --from-block "$FROM_BLOCK" --to-block "$TO_BLOCK" \
    --phases "$1" ${PHASES_ARGS:-}
}

run_workers safe_events discovery

POST_PHASES=advance,erc20,consolidation
CONSOLIDATED=0
if [ "$MODE" = --discovery-only ]; then
  echo "RUN COMPLETE"
  exit 0
elif [ "$MODE" = --parallel-erc20 ]; then
  POST_PHASES=advance,erc20_advance,erc20,consolidation
  # ERC20 workers load the Safe list once at start: discovery must have finished
  if [ "${OVERLAP_CONSOLIDATION:-}" = 1 ] && [ "${PARALLEL_CONSOLIDATION:-}" = 1 ]; then
    (
      set_traps
      run_workers erc20 erc20
    ) > "${PREFIX}_erc20_phase.txt" 2>&1 &
    erc20_phase=$!
    CHILD_PIDS+=("$erc20_phase")
    run_consolidation
    wait "$erc20_phase" || {
      cat "${PREFIX}_erc20_phase.txt"
      exit 1
    }
    cat "${PREFIX}_erc20_phase.txt"
    CONSOLIDATED=1
  else
    run_workers erc20 erc20
  fi
fi

if [ "${PARALLEL_CONSOLIDATION:-}" = 1 ]; then
  phases "${POST_PHASES%,consolidation}"
  [ "$CONSOLIDATED" = 1 ] || run_consolidation
  # Anything still pending (e.g. a Safe skipped on a lock) is done here
  phases consolidation
else
  phases "$POST_PHASES"
fi
echo "RUN COMPLETE"
