"""
Manage the block-window queue used by window_worker.py.

  populate --from-block A --to-block B --window W
      Reset the queue to [A, B] in windows of W blocks. Use the network's
      ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX: one queue item is then one eth_getLogs call,
      the finest balancing grain at no extra RPC or database cost.
  recover
      Move windows left on processing lists (a worker died) back to the queue.
  provenance
      Show how many windows and events each node served.
  requeue-node --node HOST
      Put every window served by HOST back on the queue, e.g. after an audit showed that
      node returns incomplete answers. Storing is idempotent, so redoing windows is safe.
  status
      Show pending and in-flight windows.
"""

import argparse
import json
import os
from collections import Counter

import redis


def processing_keys(r, key):
    return list(r.scan_iter(f"{key}:processing:*"))


def provenance_key(key):
    return f"{key}:provenance"


def populate(r, key, from_block, to_block, window):
    r.delete(key, provenance_key(key), *processing_keys(r, key))
    windows = [
        json.dumps([start, min(start + window - 1, to_block)])
        for start in range(from_block, to_block + 1, window)
    ]
    r.rpush(key, *windows)
    return len(windows)


def recover(r, key):
    moved = 0
    for processing_key in processing_keys(r, key):
        while r.lmove(processing_key, key, "RIGHT", "LEFT") is not None:
            moved += 1
    return moved


def provenance(r, key):
    windows, events = Counter(), Counter()
    for raw in r.hvals(provenance_key(key)):
        record = json.loads(raw)
        windows[record["node"]] += 1
        events[record["node"]] += record["events"]
    return {node: (windows[node], events[node]) for node in windows}


def requeue_node(r, key, node):
    moved = 0
    for window, raw in r.hscan_iter(provenance_key(key)):
        if json.loads(raw)["node"] == node:
            from_block, to_block = map(int, window.decode().split(":"))
            r.lpush(key, json.dumps([from_block, to_block]))
            r.hdel(provenance_key(key), window)
            moved += 1
    return moved


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "command",
        choices=("populate", "recover", "provenance", "requeue-node", "status"),
    )
    parser.add_argument("--queue-key", required=True)
    parser.add_argument(
        "--redis-url",
        default=os.environ.get("REDIS_URL"),
        help="Redis holding the queue (default: REDIS_URL)",
    )
    parser.add_argument("--from-block", type=int)
    parser.add_argument("--to-block", type=int)
    parser.add_argument("--window", type=int)
    parser.add_argument("--node", help="node host, as recorded in the provenance")
    args = parser.parse_args()
    if not args.redis_url:
        parser.error("--redis-url or REDIS_URL is required")

    r = redis.from_url(args.redis_url)
    if args.command == "populate":
        if (
            None in (args.from_block, args.to_block, args.window)
            or args.window < 1
            or args.from_block > args.to_block
        ):
            parser.error("populate needs --from-block <= --to-block and --window >= 1")
        n = populate(r, args.queue_key, args.from_block, args.to_block, args.window)
        print(
            f"queued {n} windows of {args.window:,} blocks "
            f"over [{args.from_block:,}, {args.to_block:,}]"
        )
    elif args.command == "recover":
        print(
            f"moved {recover(r, args.queue_key)} in-flight window(s) back to the queue"
        )
    elif args.command == "provenance":
        for node, (windows, events) in sorted(provenance(r, args.queue_key).items()):
            print(f"{node}: {windows} window(s), {events} event(s)")
    elif args.command == "requeue-node":
        if not args.node:
            parser.error("requeue-node needs --node")
        moved = requeue_node(r, args.queue_key, args.node)
        print(f"requeued {moved} window(s) served by {args.node}")
    in_flight = sum(r.llen(k) for k in processing_keys(r, args.queue_key))
    print(f"pending={r.llen(args.queue_key)} in_flight={in_flight}")


if __name__ == "__main__":
    main()
