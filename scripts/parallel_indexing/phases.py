"""
Sequential phases of indexing a range from scratch, with the service's own code.

Phases, in this order (--phases picks a subset):
  discovery      one worker over [--from-block, --to-block], same code as window_worker.py
  advance        move SafeMasterCopy/ProxyFactory positions past --to-block (not the ERC20
                 IndexingStatus: ERC20 indexing must start at the range start)
  erc20_advance  move the ERC20 IndexingStatus past --to-block, after ERC20 workers did
                 [--erc20-from-block, --to-block]
  erc20          the regular index_erc20_events_task until it passes --to-block (it runs to
                 the live chain head unless --erc20-bounded)
  consolidation  the regular processing tasks until nothing is pending. Per Safe, as the
                 broker would deliver them, unless PROCESSING_ALL_SAFES_TOGETHER is set

All phases (default) = the sequential reference run. After parallel workers:
--phases advance,erc20,consolidation (or advance,erc20_advance,erc20,consolidation).
"""

import bootstrap  # noqa: F401  # isort: skip

import argparse
import json
import time

from django.conf import settings
from django.db import OperationalError
from django.db import connections as db_connections

from window_worker import build_ethereum_client, build_indexer, new_stats, process_range

from safe_transaction_service.history.indexers import Erc20EventsIndexerProvider
from safe_transaction_service.history.models import (
    IndexingStatus,
    InternalTxDecoded,
    ProxyFactory,
    SafeContract,
    SafeMasterCopy,
)
from safe_transaction_service.history.tasks import (
    index_erc20_events_task,
    process_decoded_internal_txs_for_safe_task,
    process_decoded_internal_txs_task,
)
from safe_transaction_service.utils.redis import get_redis

PHASES = ("discovery", "advance", "erc20_advance", "erc20", "consolidation")
DEFAULT_PHASES = ("discovery", "advance", "erc20", "consolidation")


def clear_stale_task_locks(log):
    """
    A process killed mid-task leaves its Redis task lock for CELERY_TASK_LOCK_TIMEOUT
    (15 min) and every later call silently does nothing. Only safe on a Redis DB no
    other task runner uses.
    """
    redis = get_redis()
    if keys := list(redis.scan_iter("locks:tasks:*")):
        log(f"cleared {redis.delete(*keys)} stale task lock(s)")


def bound_erc20_indexer_head(to_block):
    """
    Make the regular ERC20 indexer see `to_block` (plus its confirmations) as the chain
    head, so `index_erc20_events_task` stops at `to_block`. Only its own client is affected.

    :return: the bounded head
    """
    indexer = Erc20EventsIndexerProvider()
    head = to_block + indexer.confirmations
    client = indexer.ethereum_client

    class BoundedHeadClient(type(client)):
        @property
        def current_block_number(self):
            return head

    client.__class__ = BoundedHeadClient
    # The shared IndexService marks stored blocks `confirmed` against the head it sees:
    # keep that on the real head
    indexer.index_service.ethereum_client = build_ethereum_client(
        settings.ETHEREUM_NODE_URL
    )
    return head


def consolidate():
    """
    Progress is measured on the pending decoded txs: a task cut by its timeout returns
    `None`, as a locked one does, but keeps what it processed

    :return: number of processing rounds
    """
    rounds = 0
    pending = InternalTxDecoded.objects.not_processed().count()
    while pending:
        rounds += 1
        if settings.PROCESSING_ALL_SAFES_TOGETHER:
            process_decoded_internal_txs_task()
        else:
            # Production default: process_decoded_internal_txs_task only sends one
            # process_decoded_internal_txs_for_safe_task per pending Safe to the broker
            for safe in list(InternalTxDecoded.objects.safes_pending_to_be_processed()):
                process_decoded_internal_txs_for_safe_task(safe)
        left = InternalTxDecoded.objects.not_processed().count()
        if left >= pending:
            raise RuntimeError(f"{left} decoded tx(s) pending, a round processed none")
        pending = left
    return rounds


def index_erc20(to_block, retry_delay, log):
    """
    :return: number of task calls until the ERC20 position passed `to_block`
    """
    if not SafeContract.objects.exists():
        # The task does nothing without Safes: the position would never move
        log("no Safes, nothing for the ERC20 indexer to do")
        return 0
    calls = 0
    while True:
        try:
            position = (
                IndexingStatus.objects.get_erc20_721_indexing_status().block_number
            )
        except OperationalError as e:
            # The task's own timeout can interrupt it mid-query and leave the pooled
            # connection busy
            log(f"database connection unusable ({e!r}), reconnecting")
            db_connections.close_all()
            time.sleep(retry_delay)
            continue
        if position > to_block:  # The position is the next block to index
            return calls
        calls += 1
        try:
            index_erc20_events_task()
        except Exception as e:
            log(f"erc20 error ({e!r}), retrying")
            if isinstance(e, OperationalError):
                db_connections.close_all()
            time.sleep(retry_delay)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--from-block", type=int, required=True)
    parser.add_argument("--to-block", type=int, required=True)
    parser.add_argument(
        "--erc20-from-block",
        type=int,
        help="start of the ERC20 workers' range, if not --from-block (continued database)",
    )
    parser.add_argument("--phases", default=",".join(DEFAULT_PHASES))
    parser.add_argument("--max-retries", type=int, default=15)
    parser.add_argument("--retry-delay", type=float, default=5.0)
    parser.add_argument(
        "--erc20-bounded",
        action="store_true",
        help="stop ERC20 indexing at --to-block instead of the live chain head",
    )
    args = parser.parse_args()
    phases = args.phases.split(",")
    if not set(phases) <= set(PHASES):
        parser.error(f"unknown phase in {phases}, expected {PHASES}")

    t0 = time.time()
    timings = {}

    def log(message):
        print(f"[{time.time() - t0:7.1f}s] [phases] {message}", flush=True)

    clear_stale_task_locks(log)

    if "discovery" in phases:
        t = time.time()
        stats = new_stats()
        process_range(
            build_indexer(),
            args.from_block,
            args.to_block,
            stats,
            args.max_retries,
            args.retry_delay,
            log,
        )
        timings["discovery"] = time.time() - t
        log(
            f"discovery DONE in {timings['discovery']:.1f}s: {stats['windows']} windows "
            f"({stats['windows_with_events']} with events), {stats['events']} events, "
            f"find={stats['find_s']:.1f}s process={stats['process_s']:.1f}s"
        )
        print("STATS " + json.dumps({"worker": "phases", **stats}), flush=True)

    if "advance" in phases:
        next_block = args.to_block + 1
        n1 = SafeMasterCopy.objects.filter(tx_block_number__lt=next_block).update(
            tx_block_number=next_block
        )
        n2 = ProxyFactory.objects.filter(tx_block_number__lt=next_block).update(
            tx_block_number=next_block
        )
        log(f"advanced {n1} SafeMasterCopy + {n2} ProxyFactory to {next_block:,}")

    if "erc20_advance" in phases:
        erc20_from = (
            args.from_block if args.erc20_from_block is None else args.erc20_from_block
        )
        position = IndexingStatus.objects.get_erc20_721_indexing_status().block_number
        if position > args.to_block:
            log(f"ERC20 IndexingStatus already at {position:,}, not moving it back")
        elif not IndexingStatus.objects.set_erc20_721_indexing_status(
            args.to_block + 1,
            from_block_number=erc20_from,  # Only forward from the range start
        ):
            raise SystemExit(
                f"ERC20 IndexingStatus {position:,} is before {erc20_from:,}, "
                "not advancing it"
            )
        else:
            log(f"advanced ERC20 IndexingStatus to {args.to_block + 1:,}")

    if "erc20" in phases:
        t = time.time()
        if args.erc20_bounded:
            head = bound_erc20_indexer_head(args.to_block)
            log(f"erc20 bounded: indexer sees chain head {head:,}")
        calls = index_erc20(args.to_block, args.retry_delay, log)
        timings["erc20"] = time.time() - t
        log(f"erc20 DONE in {timings['erc20']:.1f}s after {calls} call(s)")

    if "consolidation" in phases:
        t = time.time()
        rounds = consolidate()
        timings["consolidation"] = time.time() - t
        mode = (
            "all Safes together"
            if settings.PROCESSING_ALL_SAFES_TOGETHER
            else "per Safe"
        )
        log(
            f"consolidation ({mode}) DONE in {timings['consolidation']:.1f}s "
            f"after {rounds} round(s)"
        )

    print("TIMINGS " + json.dumps(timings), flush=True)
    log("ALL DONE")


if __name__ == "__main__":
    main()
