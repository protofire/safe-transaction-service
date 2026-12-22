"""
Indexer positions of a database, to continue it instead of indexing from scratch.

  positions.py            checks that the schema matches the code's migrations (none
                          missing, none unknown to the code), then prints shell
                          assignments for run_parallel.sh:
                          SAFE_EVENTS_FROM  lowest position of the L2 master copies, where
                                            SafeEventsIndexer resumes
                          ERC20_FROM        the ERC20 IndexingStatus
                          PENDING_SAFES     Safes with decoded txs not processed yet
  positions.py --snapshot every position, one per line: a run compares it before and
                          after its workers to notice another indexer on the database
"""

import bootstrap  # noqa: F401  # isort: skip

import argparse

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Min

from safe_transaction_service.history.models import (
    IndexingStatus,
    InternalTxDecoded,
    ProxyFactory,
    SafeMasterCopy,
)


def snapshot():
    lines = [
        f"master_copy {address} l2={l2} {block}"
        for address, l2, block in SafeMasterCopy.objects.values_list(
            "address", "l2", "tx_block_number"
        )
    ]
    lines += [
        f"proxy_factory {address} {block}"
        for address, block in ProxyFactory.objects.values_list(
            "address", "tx_block_number"
        )
    ]
    lines.append(
        f"erc20 {IndexingStatus.objects.get_erc20_721_indexing_status().block_number}"
    )
    return sorted(lines)


def schema_problems():
    """
    :return: why the schema does not match the code: migrations not applied yet, or applied
        ones the code does not know (a database ahead of the code)
    """
    executor = MigrationExecutor(connection)
    loader = executor.loader
    problems = []
    if plan := executor.migration_plan(loader.graph.leaf_nodes()):
        names = ", ".join(f"{m.app_label}.{m.name}" for m, _ in plan)
        problems.append(f"not applied: {names}")
    if unknown := sorted(
        key
        for key in loader.applied_migrations
        if key[0] in loader.migrated_apps and key not in loader.disk_migrations
    ):
        names = ", ".join(f"{app}.{name}" for app, name in unknown)
        problems.append(f"applied but unknown to the code: {names}")
    return problems


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--snapshot", action="store_true")
    args = parser.parse_args()
    if args.snapshot:
        print("\n".join(snapshot()))
        return
    if problems := schema_problems():
        raise SystemExit(f"schema does not match the code: {'; '.join(problems)}")
    safe_events_from = SafeMasterCopy.objects.l2().aggregate(
        block=Min("tx_block_number")
    )["block"]
    if safe_events_from is None:
        raise SystemExit("no L2 master copy: not an events-mode database")
    print(f"SAFE_EVENTS_FROM={safe_events_from}")
    print(
        "ERC20_FROM="
        f"{IndexingStatus.objects.get_erc20_721_indexing_status().block_number}"
    )
    print(
        "PENDING_SAFES="
        f"{InternalTxDecoded.objects.not_processed().values('safe_address').distinct().count()}"
    )


if __name__ == "__main__":
    main()
