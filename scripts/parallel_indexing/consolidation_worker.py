"""
Parallel consolidation after indexing a range from scratch.

Runs the service's per-Safe task (`process_decoded_internal_txs_for_safe_task`, with its
per-Safe lock), which production fans out through the broker, from N processes sharing a
Redis list of Safes. A Safe's history is processed in order by a single task; different
Safes are independent. Safes are queued largest backlog first, so the biggest one does not
start last.

  populate --queue-key K   queue every Safe with pending decoded txs
  work --queue-key K       process queued Safes until the queue is empty (reliable queue)
"""

import bootstrap  # noqa: F401  # isort: skip

import argparse
import json
import time

from django.conf import settings
from django.db.models import Count

import redis

from safe_transaction_service.history.models import InternalTxDecoded
from safe_transaction_service.history.tasks import (
    process_decoded_internal_txs_for_safe_task,
)


def populate(r, key):
    backlog = (
        InternalTxDecoded.objects.not_processed()
        .values("safe_address")
        .annotate(pending=Count("pk"))
        .order_by("-pending", "safe_address")
    )
    items = [json.dumps([row["safe_address"], row["pending"]]) for row in backlog]
    r.delete(key, *r.scan_iter(f"{key}:processing:*"))
    if items:
        r.rpush(key, *items)
    return items


def pending_for_safe(safe_address):
    return (
        InternalTxDecoded.objects.not_processed()
        .filter(safe_address=safe_address)
        .count()
    )


def work(r, key, worker_id):
    processing_key = f"{key}:processing:{worker_id}"
    t0 = time.time()
    stats = {"safes": 0, "processed": 0, "skipped_locked": 0, "slowest_safe_s": 0.0}
    while (raw := r.lmove(key, processing_key, "LEFT", "RIGHT")) is not None:
        safe_address, pending = json.loads(raw)
        t = time.time()
        # The task returns `None` both for a locked Safe and when cut by its timeout:
        # progress is measured on the pending decoded txs
        left = pending_for_safe(safe_address)
        while left:
            process_decoded_internal_txs_for_safe_task(safe_address)
            before, left = left, pending_for_safe(safe_address)
            if left >= before:
                break
            stats["processed"] += before - left
        if left:
            # Locked by another task for the same Safe: the final sequential pass does it
            stats["skipped_locked"] += 1
        else:
            stats["safes"] += 1
        elapsed = time.time() - t
        stats["slowest_safe_s"] = max(stats["slowest_safe_s"], elapsed)
        if elapsed > 30:
            print(
                f"[{time.time() - t0:7.1f}s] [{worker_id}] {safe_address}: "
                f"{pending} pending, {elapsed:.1f}s",
                flush=True,
            )
        r.lrem(processing_key, 1, raw)
    stats["elapsed"] = time.time() - t0
    print(
        "STATS "
        + json.dumps({"worker": worker_id, "indexer": "consolidation", **stats}),
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=("populate", "work"))
    parser.add_argument("--queue-key", required=True)
    parser.add_argument(
        "--redis-url",
        default=settings.REDIS_URL,
        help="Redis holding the queue (default: the service's REDIS_URL)",
    )
    parser.add_argument("--worker-id", default="w1")
    args = parser.parse_args()
    r = redis.from_url(args.redis_url)
    if args.command == "populate":
        items = populate(r, args.queue_key)
        biggest = json.loads(items[0])[1] if items else 0
        total = sum(json.loads(item)[1] for item in items)
        print(
            f"queued {len(items)} Safes, {total} pending decoded txs, biggest {biggest}"
        )
    else:
        work(r, args.queue_key, args.worker_id)


if __name__ == "__main__":
    main()
