#!/bin/bash
# Recreate the database of a run and bootstrap it for indexing from <from-block>.
# usage: DROP_DATABASE=<db name> prepare_db.sh <env-file> <from-block>
#   Drops and creates DATABASE_URL's database, flushes REDIS_URL's Redis DB (task locks,
#   cache), runs migrate and setup_service, then sets every indexer position
#   (SafeMasterCopy, ProxyFactory, ERC20 IndexingStatus) to <from-block>.
#   PYTHON (default: python) must have the service's requirements.
set -euo pipefail
if [ $# -ne 2 ] || [[ ! $2 =~ ^[0-9]+$ ]]; then
  echo "usage: DROP_DATABASE=<db name> $0 <env-file> <from-block>" >&2
  exit 2
fi
SCRIPTS_DIR=$(dirname "$(realpath "$0")")
ENV_FILE=$(realpath "$1")
FROM_BLOCK=$2
# Absolute, as the scripts cd; -s keeps a venv's symlinked interpreter
PYTHON=$(command -v "${PYTHON:-python}") || {
  echo "Python interpreter not found, set PYTHON" >&2
  exit 2
}
PYTHON=$(realpath -s "$PYTHON")

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
: "${REDIS_URL:?must be set: its Redis DB is flushed}"
CODE_DIR=$(realpath "${STS_CODE_DIR:-$SCRIPTS_DIR/../..}")
export STS_CODE_DIR=$CODE_DIR
cd "$CODE_DIR" # Celery puts the working directory first on sys.path
export PYTHONPATH=$CODE_DIR

if ! "$PYTHON" -c 'import environ, sys; sys.exit(not environ.Env().bool("ETH_L2_NETWORK", default=False))'; then
  echo "ETH_L2_NETWORK is not set: only events mode (L2) is covered" >&2
  exit 2
fi
# The database name, then where the run writes, without credentials
DESCRIPTION=$("$PYTHON" "$SCRIPTS_DIR"/describe_target.py)
DB_NAME=${DESCRIPTION%%$'\n'*}
TARGETS=${DESCRIPTION#*$'\n'}
if [ "${DROP_DATABASE:-}" != "$DB_NAME" ]; then
  echo "This drops and recreates the database and flushes the Redis DB: $TARGETS." >&2
  echo "Set DROP_DATABASE=$DB_NAME to confirm." >&2
  exit 2
fi

"$PYTHON" - << 'EOF'
import os

import environ
import psycopg
import redis
from psycopg import sql

db = environ.Env.db_url_config(os.environ["DATABASE_URL"])
params = {
    "host": db.get("HOST"),
    "port": db.get("PORT"),
    "user": db.get("USER"),
    "password": db.get("PASSWORD"),
    **db.get("OPTIONS", {}),
}
params = {key: value for key, value in params.items() if value}
name = sql.Identifier(db["NAME"])
with psycopg.connect(dbname="postgres", autocommit=True, **params) as conn:
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(name))
    conn.execute(sql.SQL("CREATE DATABASE {}").format(name))
redis.from_url(os.environ["REDIS_URL"]).flushdb()
EOF

# run_quiet <manage.py command...>: show the output only if the command fails
run_quiet() {
  local output
  if ! output=$("$PYTHON" manage.py "$@" 2>&1); then
    echo "$output" >&2
    echo "manage.py $1 failed" >&2
    exit 1
  fi
}
run_quiet migrate --noinput
run_quiet setup_service
"$PYTHON" manage.py shell --no-imports -c "
from safe_transaction_service.history.models import (
    IndexingStatus, IndexingStatusType, ProxyFactory, SafeMasterCopy
)
mc = SafeMasterCopy.objects.update(tx_block_number=$FROM_BLOCK)
pf = ProxyFactory.objects.update(tx_block_number=$FROM_BLOCK)
st = IndexingStatus.objects.filter(
    indexing_type=IndexingStatusType.ERC20_721_EVENTS.value
).update(block_number=$FROM_BLOCK)
print(f'$DB_NAME (code: $CODE_DIR): {mc} SafeMasterCopy, {pf} ProxyFactory, {st} IndexingStatus at {$FROM_BLOCK:,}')
"
