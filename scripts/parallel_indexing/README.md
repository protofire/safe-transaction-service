# Parallel indexing (prototype)

Scripts that index a block range of a network with N worker processes, from scratch or
continuing an indexed database, using the service's own indexer code, and check the result
table by table against a run of the unmodified service. Every parallel run tested so far
produced the same 13 tables as the unmodified service.

This is test tooling, not a service feature: no Celery, no beat, one database per run.

## How it works

Indexing a network from scratch (L2 / events mode) has three phases:

1. **Discovery**: `SafeEventsIndexer` finds the Safe events of each block window, decodes
   them and stores txs, internal txs and decoded txs.
2. **ERC20/721**: `Erc20EventsIndexer` finds the transfers of every known Safe.
3. **Consolidation**: decoded txs are processed per Safe into statuses, multisig txs and
   confirmations.

Here, the range is cut into windows of `ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX` blocks (one
`eth_getLogs` call each; `QUEUE_WINDOW_BLOCKS` overrides it) and put on a Redis list. N
`window_worker.py` processes take windows with `LMOVE` (a window stays on the worker's
processing list until it is stored, so a crash never loses one) and run
`find_relevant_elements` + `process_elements` on them. Storing is idempotent, so a window
can be done twice. Indexer positions are not touched per window.

ERC20 workers start only after discovery has covered the whole range: they need every
Safe of the range, as an unmodified service would know them if it ran discovery first.
Consolidation runs the service's per-Safe task from N processes, largest backlog first,
and can overlap with ERC20. Then `phases.py` moves every position past the range and runs
the regular tasks for what is left: ERC20 after the range, and any Safe still pending
consolidation (e.g. one skipped on a lock). After that the regular service can take over
and index up to the chain head.

## Files

| File | What it does |
|---|---|
| `run_parallel.sh` | Full parallel run: fresh or continued database, N discovery workers, optional N ERC20 and consolidation workers, then the regular phases |
| `run_sequential.sh` | The same range with one process, phase after phase: the reference run of a parity check |
| `prepare_db.sh` | Drops and creates the run's database, flushes its Redis DB, `migrate`, `setup_service`, all positions at the range start |
| `positions.py` | Where each indexer of a database is and whether its schema matches the code, to continue it (`run_parallel.sh` with `<from>` = `db`) |
| `window_worker.py` | Work-stealing worker for discovery (`--indexer safe_events`) or ERC20 (`--indexer erc20`) |
| `consolidation_worker.py` | Work-stealing per-Safe consolidation |
| `phases.py` | Sequential phases with the service's own tasks: discovery, advance, erc20_advance, erc20, consolidation |
| `queue_tool.py` | Queue status, recovery after a crash, per-node provenance |
| `parity_diff.py` | Compares 13 indexed tables of two databases, all columns, up to a block |
| `bootstrap.py` | Shared process setup: gevent patching, service checkout, `django.setup()` |
| `describe_target.py` | The database and Redis DB of a run, without credentials, for the confirmation messages |

## Prerequisites

- A Python environment with the service's requirements (`PYTHON`, default `python`).
- bash 4 or newer and GNU coreutils (`realpath -m`, `date +%s.%N`); on macOS install both.
- PostgreSQL and Redis. Each run needs **its own database and its own Redis DB**:
  `prepare_db.sh` drops the database and flushes the Redis DB, and `phases.py` deletes
  every task lock it finds. Never point a run at a database or Redis DB the service uses.
- An RPC node with full history that answers `eth_getLogs` the same way every time. Pruned
  nodes answer `[]` without an error for old blocks; a load balancer over unequal nodes
  gives different answers per call. Check a few blocks with known Safe transactions first.
- The network in L2 / events mode (`ETH_L2_NETWORK=1`). Tracing mode is not covered.
- One env file per run with the service's settings, for example:

  ```
  DATABASE_URL=psql://user:password@host:5432/sts_goat_parallel
  REDIS_URL=redis://host:6379/5
  ETHEREUM_NODE_URL=<the RPC>
  ETH_L2_NETWORK=1
  ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX=500000   # blocks per eth_getLogs call the node accepts
  ```

  The indexing settings this branch builds on (for example
  `ETH_TXS_RPC_BATCH_SHRINK_ON_ERROR`) and `ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE` go in the
  same file. `DJANGO_SETTINGS_MODULE` defaults to `config.settings.local`. Service events
  are off (`DISABLE_SERVICE_EVENTS=1` unless the file sets it): a copied service env with
  `EVENTS_QUEUE_URL` would otherwise publish an event for every historic transaction.

The destructive scripts ask for confirmation: `DROP_DATABASE` must hold the name of the
database they will drop, and the message shows the PostgreSQL host and database and the
Redis host and DB that would be wiped.

## Parallel run

```
DROP_DATABASE=sts_goat_parallel \
WORKER_ARGS=--split-tail PARALLEL_CONSOLIDATION=1 OVERLAP_CONSOLIDATION=1 \
  scripts/parallel_indexing/run_parallel.sh goat_parallel.env 116 15790000 3 logs/goat --parallel-erc20
```

- Modes: none (only discovery is parallel, ERC20 runs as the regular task up to the live
  head), `--parallel-erc20` (ERC20 workers too), `--discovery-only`.
- Use `--parallel-erc20` for real runs. In the default mode the regular ERC20 task does the
  whole range alone and then runs on to the live head; with `--parallel-erc20` it only
  runs from `<to>`+1. Either way (without `--erc20-bounded`) ERC20 ends at the live head
  while Safe events stop at `<to>`: choose `<to>` near the head, as Safes created in
  between miss their ERC20 transfers before the ERC20 position (the unmodified service's
  race on a new network).
- Each worker logs to `<prefix>_<phase>_w<N>.log` and ends with a `STATS` line;
  `DISCOVERY_WALL`, `ERC20_WALL` and `CONSOLIDATION_WALL` give the phase times.
- `WORKER_ARGS` / `PHASES_ARGS` pass extra options to `window_worker.py` / `phases.py`.
  Both take `--max-retries` / `--retry-delay`: how often a failing window is retried and
  how many seconds apart, e.g. `--retry-delay 20 --max-retries 60` for a rate-limited node
  (`phases.py` retries ERC20 calls without a limit). `--erc20-bounded` (`PHASES_ARGS` only)
  stops ERC20 at the range end.
- If a worker fails, the run stops all workers at once, as on Ctrl-C or `kill`. To finish
  it by hand: put windows still on processing lists back with
  `python scripts/parallel_indexing/queue_tool.py recover --redis-url <QUEUE_REDIS_URL, else
  REDIS_URL of the run> --queue-key queue:<safe_events|erc20>:<db name>`, start that
  phase's workers with the arguments `run_parallel.sh` uses, then run the phases still to
  do: `phases.py --from-block <from> --to-block <to> --phases advance,erc20,consolidation`
  (`advance,erc20_advance,erc20,consolidation` after ERC20 workers). Or restart the run on
  the same database with `<from>` = `db` (below): each indexer resumes from its position
  and windows already stored are done again.

## Continuing an indexed database

`<from>` = `db` continues a database that is already indexed up to some point, for example
a restored copy, instead of recreating it:

```
CONTINUE_DATABASE=sts_goat_copy WORKER_ARGS=--split-tail \
PARALLEL_CONSOLIDATION=1 OVERLAP_CONSOLIDATION=1 \
  scripts/parallel_indexing/run_parallel.sh goat_copy.env db 16900000 3 logs/goat --parallel-erc20
```

- Nothing is dropped or flushed and `setup_service` does not run (it would add missing
  master copies at their deployment block). The schema must already match the code:
  `positions.py` refuses missing migrations and applied ones the code does not know.
- Task locks in the run's Redis DB are deleted, as in a fresh run. The confirmation message
  shows the PostgreSQL host and database and the Redis host and DB.
- Each indexer starts from its own position: discovery from the lowest L2 master copy,
  ERC20 from its `IndexingStatus`, which can be far behind. An indexer already past `<to>`
  gets no workers, so `<to>` = the Safe events position - 1 only catches ERC20 up.
  ERC20 workers still start after discovery.
- Safes already waiting for consolidation are processed together with the new ones.
- All positions are read at start; if anything else moves them during the run, it stops
  before moving them itself. Still, no service may use the database.

## Parity check

Index the same range from the same RPC twice, once with the unmodified service and once
with the parallel workers, then compare:

```
# the unmodified service this branch is based on
git worktree add --detach ../sts-reference "$(git merge-base HEAD origin/production)"

# reference: unmodified code, one process
STS_CODE_DIR=../sts-reference DROP_DATABASE=sts_goat_reference PHASES_ARGS=--erc20-bounded \
  scripts/parallel_indexing/run_sequential.sh goat_reference.env 116 15790000

# candidate: this branch, 3 workers
DROP_DATABASE=sts_goat_parallel PHASES_ARGS=--erc20-bounded \
  scripts/parallel_indexing/run_parallel.sh goat_parallel.env 116 15790000 3 logs/goat --parallel-erc20

python scripts/parallel_indexing/parity_diff.py sts_goat_reference sts_goat_parallel --to-block 15790000
```

- `parity_diff.py` takes database names (host, user and password from `PGHOST`, `PGUSER`,
  `PGPASSWORD`, ...) or libpq URLs (`postgresql://`, not the service's `psql://`). It prints
  `MATCH` or `MISMATCH` per table and exits 1 on any difference, on an empty comparison, or
  if a non-empty table is not covered.
- `--erc20-bounded` on both runs makes ERC20 stop at the range end. Without it ERC20 runs to
  the live head, which differs between runs; the diff only compares blocks up to
  `--to-block` either way.
- If the runs saw different chain heads near the range end, add
  `--confirmed-window <ETH_REORG_BLOCKS>`: `ethereumblock.confirmed` depends on the head
  seen at insert time.
- The reference's discovery is `phases.py`'s window loop over the unmodified indexer's
  `find_relevant_elements` + `process_elements`, not `index_safe_events_task`: the task
  indexes up to the live chain head and cannot stop at `<to>`. So the check covers what the
  indexer finds and stores, not the task's position handling around it (window
  adaptation, re-indexing of the last blocks near the head), which runs unchanged once the
  regular service takes over. The reference's ERC20 and consolidation are the regular tasks.
- The reference must run the unmodified code. `STS_CODE_DIR` selects the checkout and the
  scripts `cd` into it (Celery puts the working directory first on `sys.path`);
  `bootstrap.py` stops if the service code was imported from anywhere else. An
  `STS_CODE_DIR` in the env file wins over the environment; `prepare_db.sh` prints the
  checkout it runs.

## Worker options

- `--split-tail`: once the queue is empty, a worker with more than one sub-window of its
  window left puts the rest back in pieces, and workers without a window wait for pieces
  while another worker still holds one. A window has several sub-windows when
  `QUEUE_WINDOW_BLOCKS` is larger than `ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX`, or after slow
  calls lowered the indexer's block limit.
- `--audit-rpc URL --audit-rate 0.1 [--audit-max-range N]`: a sample of windows is also
  queried on a second node before storing. If the answers keep differing, each disputed
  log is checked against its receipt on both nodes; confirmed logs are processed, and the
  worker stops (exit 2, window kept) only on a log no receipt confirms.
  `queue_tool.py provenance` shows which node served which windows;
  `requeue-node --node HOST` puts back every window a bad node served.
- `--fault-empty-rate F`: testing only, makes the primary node answer `[]` for a fraction
  of windows to exercise the audit.

## Limitations

- No guard against the regular indexer: nothing stops a Celery worker or beat pointed at
  the same database from indexing at the same time. Use a database no service uses.
- Events mode only. `InternalTxIndexer` (tracing mode) was not tested.
- Windows are cut by block count, not by density: one dense window can keep one worker busy
  long after the others finish. `--split-tail` helps when the window spans several
  `eth_getLogs` calls, not when it is a single call.
- More workers don't help on an RPC with a tight rate limit (on ink-sepolia 3 workers ran as
  fast as 1) and can make it slower or get the client banned: use 1 worker there.
- Errors are retried on the same window `--max-retries` times; the window is not adapted to
  the error as `ETH_INDEXER_CLASSIFY_RPC_ERRORS` does in the regular indexer.
- With more than 1,000 Safes the ERC20 indexer queries every `Transfer` of the chain and
  filters locally (service behaviour, `ETH_EVENTS_QUERY_CHUNK_SIZE`). No network of that size
  was tested.
- `phases.py --erc20-bounded` swaps the class of the ERC20 indexer's client to fake the chain
  head: for tests only.
