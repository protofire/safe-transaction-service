"""
Work-stealing worker for indexing a block range from scratch.

Takes [from, to] block windows from a shared Redis list and runs the service's own
`find_relevant_elements` + `process_elements` on each:

  --indexer safe_events  SafeEventsIndexer: discover, decode and store Safe events
  --indexer erc20        Erc20EventsIndexer for every SafeContract known at start: run it
                         only once SafeEvents discovery has covered the whole range

Reliable queue: a window is moved atomically to this worker's processing list and removed
only once stored, so a crash never loses it (`queue_tool.py recover` puts it back).
Indexer positions are not touched: `phases.py` sets them once every window is done.
Each finished window is recorded with the node that served it (`<queue>:provenance`).
`--audit-rpc` checks a sample of windows against a second node before storing them.
"""

import bootstrap  # noqa: F401  # isort: skip

import argparse
import hashlib
import json
import sys
import time
from urllib.parse import urlparse

from django.conf import settings

import redis
from hexbytes import HexBytes
from safe_eth.eth import EthereumClient
from safe_eth.util.util import to_0x_hex_str

from safe_transaction_service.history.indexers.erc20_events_indexer import (
    Erc20EventsIndexer,
)
from safe_transaction_service.history.indexers.safe_events_indexer import (
    SafeEventsIndexer,
)

# Neither exists in an unmodified checkout, e.g. the reference of a parity check
try:
    from safe_transaction_service.utils.ethereum import build_ethereum_client
except ImportError:
    build_ethereum_client = EthereumClient  # As its indexer providers build clients
try:
    from safe_transaction_service.utils.rpc_errors import classify_rpc_error
except ImportError:
    classify_rpc_error = None

INDEXERS = ("safe_events", "erc20")
STATS_COUNTERS = (
    "windows",
    "windows_with_events",
    "events",
    "stored",
    "blocks",
    "retries",
    "handed_back",
)


def new_stats():
    return {**dict.fromkeys(STATS_COUNTERS, 0), "find_s": 0.0, "process_s": 0.0}


def build_indexer(kind="safe_events", node_url=None):
    client = build_ethereum_client(node_url or settings.ETHEREUM_NODE_URL)
    # Start at the network's cap: warming up from ETH_EVENTS_BLOCK_PROCESS_LIMIT costs
    # every worker extra calls
    limit_max = settings.ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX
    limits = {
        "block_process_limit": limit_max or settings.ETH_EVENTS_BLOCK_PROCESS_LIMIT,
        "block_process_limit_max": limit_max,
    }
    if kind == "erc20":
        # Erc20EventsIndexerProvider's arguments, plus the limits above
        return Erc20EventsIndexer(
            client,
            eth_erc20_load_addresses_chunk_size=settings.ETH_ERC20_LOAD_ADDRESSES_CHUNK_SIZE,
            **limits,
        )
    return SafeEventsIndexer(client, **limits)


def indexer_addresses(indexer):
    """
    :return: addresses for `find_relevant_elements`, loaded as the regular task does.
        SafeEventsIndexer ignores them (IGNORE_ADDRESSES_ON_LOG_FILTER)
    """
    if isinstance(indexer, Erc20EventsIndexer):
        # What `Erc20EventsIndexer.start()` uses: every SafeContract
        return indexer.get_almost_updated_addresses(0)
    return set()


def sampled(from_block, to_block, rate, salt):
    """
    :return: whether the window is in a `rate` fraction of windows, the same on every run
    """
    digest = hashlib.sha256(f"{salt}:{from_block}:{to_block}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < rate


def log_keys(elements):
    return {
        (to_0x_hex_str(HexBytes(element["transactionHash"])), int(element["logIndex"]))
        for element in elements
    }


class AuditMismatchError(Exception):
    """Two nodes disagree on a window's logs and no receipt settles it"""


class WindowAuditor:
    """
    Re-runs `find_relevant_elements` for a sample of windows on a second node before
    anything is stored, and compares the logs found. If the nodes keep disagreeing, every
    disputed log is checked against its transaction receipt on both nodes: a log is a claim
    a receipt can confirm, `[]` proves nothing. Confirmed logs from either node are all
    processed and the node that missed them is counted. Only a log no receipt confirms (or
    nodes disagreeing on its block) stops the worker, with the window kept on its
    processing list, so a flaky audit node alone never stops a run.
    """

    attempts = 3

    def __init__(self, kind, node_url, rate, max_range):
        self.indexer = build_indexer(kind, node_url)
        self.node = urlparse(node_url).hostname
        self.rate = rate
        self.max_range = max_range
        self.stats = {
            "audited": 0,
            "audited_with_events": 0,
            "disagreements_resolved": 0,
            "disagreements_verified": 0,
            "missed_logs_by_node": {},
        }

    def _find(self, addresses, from_block, to_block):
        step = self.max_range or to_block - from_block + 1
        return [
            element
            for start in range(from_block, to_block + 1, step)
            for element in self.indexer.find_relevant_elements(
                set(addresses), start, min(start + step - 1, to_block)
            )
        ]

    @staticmethod
    def _confirmed(element, clients):
        """
        :return: whether a receipt confirms the log (same index, same block) and no node
            puts the transaction in another block
        """
        block_hash = HexBytes(element["blockHash"])
        confirmed = False
        for client in clients:
            receipt = client.get_transaction_receipt(element["transactionHash"])
            if not receipt:
                continue
            if HexBytes(receipt["blockHash"]) != block_hash:
                return False  # Nodes on different forks
            confirmed = confirmed or any(
                int(log["logIndex"]) == int(element["logIndex"])
                and HexBytes(log["blockHash"]) == block_hash
                for log in receipt["logs"]
            )
        return confirmed

    def _verified_union(self, primary_indexer, primary_elements, audit_elements):
        """
        :return: the union of both answers if every disputed log is confirmed, else `None`
        """
        by_key = {}
        for element in audit_elements + primary_elements:
            by_key[next(iter(log_keys([element])))] = element
        primary, audit = log_keys(primary_elements), log_keys(audit_elements)
        clients = (primary_indexer.ethereum_client, self.indexer.ethereum_client)
        if not all(self._confirmed(by_key[key], clients) for key in primary ^ audit):
            return None
        missed = self.stats["missed_logs_by_node"]
        primary_node = urlparse(
            primary_indexer.ethereum_client.ethereum_node_url
        ).hostname
        for node, count in (
            (primary_node, len(audit - primary)),
            (self.node, len(primary - audit)),
        ):
            if count:
                missed[node] = missed.get(node, 0) + count
        self.stats["disagreements_verified"] += 1
        return sorted(
            by_key.values(), key=lambda e: (int(e["blockNumber"]), int(e["logIndex"]))
        )

    def __call__(self, primary_indexer, addresses, from_block, to_block, elements, log):
        """
        :return: the elements to process: as found, found again if the primary node's
            first answer was the odd one out, or the receipt-confirmed union of both
        :raises AuditMismatchError: if a disputed log cannot be confirmed
        """
        if not sampled(from_block, to_block, self.rate, "audit"):
            return elements
        self.stats["audited"] += 1
        for attempt in range(self.attempts):
            audit_elements = self._find(addresses, from_block, to_block)
            primary, audit = log_keys(elements), log_keys(audit_elements)
            if primary == audit:
                self.stats["audited_with_events"] += bool(primary)
                self.stats["disagreements_resolved"] += bool(attempt)
                return elements
            if attempt + 1 < self.attempts:
                elements = primary_indexer.find_relevant_elements(
                    set(addresses), from_block, to_block
                )
        summary = (
            f"window [{from_block:,}, {to_block:,}]: primary node {len(primary)} logs, "
            f"audit node {self.node} {len(audit)} logs; only on audit node: "
            f"{sorted(audit - primary)[:3]}, only on primary node: {sorted(primary - audit)[:3]}"
        )
        union = self._verified_union(primary_indexer, elements, audit_elements)
        if union is None:
            raise AuditMismatchError(f"{summary}; not confirmed by receipts")
        log(f"AUDIT DISAGREEMENT confirmed by receipts, processing both: {summary}")
        return union


def process_range(
    indexer,
    from_block,
    to_block,
    stats,
    max_retries,
    retry_delay,
    log,
    addresses=frozenset(),
    auditor=None,
    hand_back=None,
):
    """
    Index [from_block, to_block] in sub-windows of `indexer.block_process_limit` blocks.

    :param hand_back: optional `hand_back(current, to_block, limit) -> bool`, asked after
        every sub-window: `True` means the rest of the range went back on the queue
    """
    current = from_block
    retries_left = max_retries
    while current <= to_block:
        window_to = min(current + indexer.block_process_limit - 1, to_block)
        try:
            # `_do_node_query` already auto-adjusts the limit: don't wrap it again
            t = time.perf_counter()
            if isinstance(indexer, Erc20EventsIndexer) and not addresses:
                # The regular task skips ERC20 without Safes; an empty address filter
                # would download every transfer on the chain
                elements = []
            else:
                elements = indexer.find_relevant_elements(
                    set(addresses), current, window_to
                )
            if auditor:
                elements = auditor(
                    indexer, addresses, current, window_to, elements, log
                )
            stats["find_s"] += time.perf_counter() - t
            t = time.perf_counter()
            stored = indexer.process_elements(elements)
            stats["process_s"] += time.perf_counter() - t
        except AuditMismatchError:
            raise
        except Exception as e:
            stats["retries"] += 1
            retries_left -= 1
            # Not the message: it can hold the node URL
            reason = type(e).__name__
            if classify_rpc_error:
                reason += f", {classify_rpc_error(e)[0].value}"
            log(f"error at block {current:,} ({reason}) - {retries_left} retries left")
            if retries_left <= 0:
                raise
            time.sleep(retry_delay)
            continue
        retries_left = max_retries
        stats["windows"] += 1
        stats["events"] += len(elements)
        stats["stored"] += len(stored)
        stats["blocks"] += window_to - current + 1
        if elements:
            stats["windows_with_events"] += 1
        current = window_to + 1
        if (
            hand_back
            and current <= to_block
            and hand_back(current, to_block, indexer.block_process_limit)
        ):
            stats["handed_back"] += 1
            return


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--queue-key", required=True)
    parser.add_argument(
        "--redis-url",
        default=settings.REDIS_URL,
        help="Redis holding the queue (default: the service's REDIS_URL)",
    )
    parser.add_argument("--indexer", choices=INDEXERS, default="safe_events")
    parser.add_argument("--max-retries", type=int, default=15)
    parser.add_argument("--retry-delay", type=float, default=5.0)
    parser.add_argument(
        "--split-tail",
        action="store_true",
        help="once the queue is empty, hand the rest of a long window back in pieces, "
        "and wait for pieces while other workers hold windows",
    )
    parser.add_argument("--audit-rpc", help="second node to check windows against")
    parser.add_argument(
        "--audit-rate", type=float, default=0.1, help="fraction of windows to audit"
    )
    parser.add_argument(
        "--audit-max-range",
        type=int,
        default=0,
        help="audit node's eth_getLogs range cap, if smaller than the window",
    )
    parser.add_argument(
        "--fault-empty-rate",
        type=float,
        default=0,
        help="testing only: fake a node answering [] for this fraction of windows",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    r = redis.from_url(args.redis_url)
    processing_key = f"{args.queue_key}:processing:{args.worker_id}"
    provenance_key = f"{args.queue_key}:provenance"
    t0 = time.time()

    def log(message):
        print(f"[{time.time() - t0:7.1f}s] [{args.worker_id}] {message}", flush=True)

    indexer = build_indexer(args.indexer)
    auditor = None
    if args.audit_rpc:
        auditor = WindowAuditor(
            args.indexer, args.audit_rpc, args.audit_rate, args.audit_max_range
        )
        # Building an indexer points the shared IndexService at its client: receipts,
        # txs and blocks must keep coming from the primary node
        indexer.index_service.ethereum_client = indexer.ethereum_client
        log(f"auditing {args.audit_rate:.0%} of windows against {auditor.node}")
    if args.fault_empty_rate:
        real_find = indexer.find_relevant_elements

        def lying_find(addresses, from_block, to_block, *find_args, **find_kwargs):
            elements = real_find(
                addresses, from_block, to_block, *find_args, **find_kwargs
            )
            if sampled(from_block, to_block, args.fault_empty_rate, "fault"):
                return []
            return elements

        indexer.find_relevant_elements = lying_find
        log(f"FAULT INJECTION: answering [] for {args.fault_empty_rate:.0%} of windows")
    addresses = indexer_addresses(indexer)
    log(f"{args.indexer} indexer, {len(addresses)} address(es)")
    stats = new_stats()
    node = urlparse(settings.ETHEREUM_NODE_URL).hostname

    def hand_back(current, to_block, limit):
        """
        Tail splitting: once the queue is empty the other workers wait, so queue the rest
        of this range in sub-window pieces for them. The pieces are queued before this
        worker drops its own entry: a crash can only redo them (storing is idempotent).
        """
        if (
            not args.split_tail
            or r.llen(args.queue_key)
            or to_block - current + 1 <= limit
        ):
            return False
        pieces = [
            json.dumps([start, min(start + limit - 1, to_block)])
            for start in range(current, to_block + 1, limit)
        ]
        r.rpush(args.queue_key, *pieces)
        log(
            f"tail split: handed back [{current:,}, {to_block:,}] as {len(pieces)} piece(s)"
        )
        return True

    def next_window():
        """
        :return: the next window, moved to this worker's processing list, or `None` once
            the queue is empty. With --split-tail, wait while another worker holds a
            window: it may hand back pieces
        """
        while (raw := r.lmove(args.queue_key, processing_key, "LEFT", "RIGHT")) is None:
            if not args.split_tail or not any(
                r.llen(key) for key in r.scan_iter(f"{args.queue_key}:processing:*")
            ):
                return None
            time.sleep(1)
        return raw

    while (raw := next_window()) is not None:
        task_from, task_to = json.loads(raw)
        events_before = stats["events"]
        try:
            process_range(
                indexer,
                task_from,
                task_to,
                stats,
                args.max_retries,
                args.retry_delay,
                log,
                addresses,
                auditor,
                hand_back,
            )
        except AuditMismatchError as e:
            log(f"AUDIT MISMATCH, stopping (window left in {processing_key}): {e}")
            print(
                "STATS " + json.dumps({"worker": args.worker_id, **stats}), flush=True
            )
            sys.exit(2)
        r.hset(
            provenance_key,
            f"{task_from}:{task_to}",
            json.dumps({"node": node, "events": stats["events"] - events_before}),
        )
        r.lrem(processing_key, 1, raw)

    if auditor:
        stats["audit"] = auditor.stats
    elapsed = time.time() - t0
    log(
        f"DONE in {elapsed:.1f}s: {stats['blocks']:,} blocks, {stats['windows']} windows "
        f"({stats['windows_with_events']} with events), {stats['events']} events, "
        f"find={stats['find_s']:.1f}s process={stats['process_s']:.1f}s "
        f"retries={stats['retries']}"
    )
    print(
        "STATS "
        + json.dumps(
            {
                "worker": args.worker_id,
                "indexer": args.indexer,
                "elapsed": elapsed,
                **stats,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
