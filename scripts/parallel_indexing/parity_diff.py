"""
Compare every indexed table of two databases, all columns, up to a block.

  parity_diff.py <reference> <candidate> --to-block N

Each database is a libpq connection string or URL, or a database name (host, user and
password then come from the PG* environment variables).

Every column is compared except the ones that differ between runs by design:
  - `created` / `modified`: insertion time (but `created` is the block timestamp, i.e.
    chain data, on multisigtransaction, multisigconfirmation and moduletransaction)
  - surrogate `id` columns (identity or serial), assigned in insertion order
  - `internal_tx_id` foreign keys, replaced by the InternalTx natural key
    (ethereum_tx_id, trace_address)
Rows are limited to blocks <= N: ERC20 indexing may run to the live chain head.

Exits 1 on any difference, any query error, nothing compared, or any non-empty table in
either database that is not covered here, so no table can be left out silently.
"""

import argparse
import sys

import psycopg

TX_JOIN = "left join history_ethereumtx e on e.tx_hash = t.ethereum_tx_id"
INTERNAL_TX_JOIN = "join history_internaltx i on i.id = t.internal_tx_id"
# A confirmation taken from an executed tx's signatures has no ethereum_tx of its own:
# it belongs to the block where its multisig tx was executed
CONFIRMATION_JOIN = (
    TX_JOIN
    + " left join history_multisigtransaction m on m.safe_tx_hash = t.multisig_transaction_id"
    " left join history_ethereumtx me on me.tx_hash = m.ethereum_tx_id"
)

# table -> (join clause, block number expression for the range filter)
TABLES = {
    "history_ethereumblock": ("", "t.number"),
    "history_ethereumtx": ("", "t.block_id"),
    "history_internaltx": ("", "t.block_number"),
    "history_erc20transfer": ("", "t.block_number"),
    "history_erc721transfer": ("", "t.block_number"),
    "history_safecontract": (TX_JOIN, "e.block_id"),
    "history_saferelevanttransaction": (TX_JOIN, "e.block_id"),
    "history_multisigtransaction": (TX_JOIN, "e.block_id"),
    "history_multisigconfirmation": (
        CONFIRMATION_JOIN,
        "coalesce(e.block_id, me.block_id)",
    ),
    "history_internaltxdecoded": (INTERNAL_TX_JOIN, "i.block_number"),
    "history_moduletransaction": (INTERNAL_TX_JOIN, "i.block_number"),
    "history_safestatus": (INTERNAL_TX_JOIN, "i.block_number"),
    "history_safelaststatus": (INTERNAL_TX_JOIN, "i.block_number"),
}
# Bootstrap, configuration and position tables: differ by design or hold no indexed data
NOT_INDEXED_DATA = {
    "history_chain",
    "history_indexingstatus",
    "history_safemastercopy",
    "history_proxyfactory",
}
NOT_INDEXED_PREFIXES = ("auth_", "django_")
WALL_CLOCK_COLUMNS = {"created", "modified"}
CHAIN_CREATED_TABLES = {
    "history_multisigtransaction",
    "history_multisigconfirmation",
    "history_moduletransaction",
}
# A database indexed past N has a newer latest status for Safes active after N: those
# Safes are left out of this table on both sides (and reported)
LATEST_STATUS_TABLE = "history_safelaststatus"
BEYOND_RANGE_SQL = (
    "select encode(t.address, 'hex') from history_safelaststatus t "
    "join history_internaltx i on i.id = t.internal_tx_id where i.block_number > {to_block}"
)


def connect(database):
    if "=" in database or "://" in database:
        return psycopg.connect(database)
    return psycopg.connect(dbname=database)


def address_exclusion(addresses):
    """:return: SQL condition leaving out the given hex addresses (`t.address`)"""
    if not addresses:
        return ""
    values = ", ".join(f"decode('{address}', 'hex')" for address in sorted(addresses))
    return f" and t.address not in ({values})"


def select_expressions(conn, table):
    rows = conn.execute(
        "select column_name, is_identity, column_default from information_schema.columns "
        "where table_schema = 'public' and table_name = %s order by ordinal_position",
        (table,),
    ).fetchall()
    expressions = []
    for column, is_identity, column_default in rows:
        if is_identity == "YES" or (column_default or "").startswith("nextval("):
            continue
        if column in WALL_CLOCK_COLUMNS and not (
            column == "created" and table in CHAIN_CREATED_TABLES
        ):
            continue
        if column == "internal_tx_id":
            expressions.append(
                "encode(i.ethereum_tx_id, 'hex') || ':' || i.trace_address"
            )
        else:
            expressions.append(f't."{column}"::text')
    return expressions


def fetch_rows(conn, table, expressions, to_block, confirmed_window=0, extra_where=""):
    join, block_expr = TABLES[table]
    if table == "history_ethereumblock" and confirmed_window:
        # `confirmed` depends on the head seen when the block was stored, not on the chain
        expressions = [
            f"case when t.number > {to_block - confirmed_window} then null "
            f'else t."confirmed"::text end'
            if expression == 't."confirmed"::text'
            else expression
            for expression in expressions
        ]
    columns = ", ".join(expressions)
    order = ", ".join(str(i + 1) for i in range(len(expressions)))
    sql = (
        f"select {columns} from {table} t {join} "
        f"where ({block_expr} is null or {block_expr} <= %s){extra_where} order by {order}"
    )
    return conn.execute(sql, (to_block,)).fetchall()


def non_empty_tables(conn):
    tables = [
        name
        for (name,) in conn.execute(
            "select tablename from pg_tables where schemaname = 'public'"
        ).fetchall()
    ]
    return {
        table
        for table in tables
        if conn.execute(f'select exists (select 1 from "{table}")').fetchone()[0]
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("reference")
    parser.add_argument("candidate")
    parser.add_argument("--to-block", type=int, required=True)
    parser.add_argument(
        "--confirmed-window",
        type=int,
        default=0,
        help="don't compare ethereumblock.confirmed for the last N blocks of the range "
        "(e.g. ETH_REORG_BLOCKS when the runs saw different chain heads)",
    )
    args = parser.parse_args()

    ok = True
    with connect(args.reference) as ref, connect(args.candidate) as cand:
        names = (ref.info.dbname, cand.info.dbname)
        uncovered = {
            table
            for table in non_empty_tables(ref) | non_empty_tables(cand)
            if table not in TABLES
            and table not in NOT_INDEXED_DATA
            and not table.startswith(NOT_INDEXED_PREFIXES)
        }
        if uncovered:
            ok = False
            print(
                f"FAIL: non-empty tables not covered by this diff: {sorted(uncovered)}"
            )

        total_rows = 0
        beyond = {
            address
            for conn in (ref, cand)
            for (address,) in conn.execute(
                BEYOND_RANGE_SQL.format(to_block=args.to_block)
            )
        }
        for table in TABLES:
            extra_where = (
                address_exclusion(beyond) if table == LATEST_STATUS_TABLE else ""
            )
            try:
                expressions = select_expressions(ref, table)
                if expressions != select_expressions(cand, table):
                    raise RuntimeError("schemas differ")
                fetch_args = (args.to_block, args.confirmed_window, extra_where)
                ref_rows = fetch_rows(ref, table, expressions, *fetch_args)
                cand_rows = fetch_rows(cand, table, expressions, *fetch_args)
            except Exception as e:
                ok = False
                print(f"{table}: FAIL ({e})")
                continue
            total_rows += len(ref_rows)
            note = (
                f" [{len(beyond)} Safe(s) left out: latest status after block "
                f"{args.to_block:,}]"
                if extra_where
                else ""
            )
            if ref_rows == cand_rows:
                print(
                    f"{table}: MATCH ({len(ref_rows)} rows x {len(expressions)} columns)"
                    f"{note}"
                )
                continue
            ok = False
            only_ref = set(ref_rows) - set(cand_rows)
            only_cand = set(cand_rows) - set(ref_rows)
            print(
                f"{table}: MISMATCH reference={len(ref_rows)} candidate={len(cand_rows)} "
                f"only_in_reference={len(only_ref)} only_in_candidate={len(only_cand)}"
                f"{note}"
            )
            for row in list(only_ref)[:3]:
                print(f"    only in reference: {row}")
            for row in list(only_cand)[:3]:
                print(f"    only in candidate: {row}")

        if total_rows == 0:
            ok = False
            print("FAIL: nothing was compared (reference has no rows in range)")

    print()
    print(
        f"{'ALL TABLES MATCH' if ok else 'DIFFERENCES FOUND'}: "
        f"{names[1]} vs {names[0]} (blocks <= {args.to_block:,})"
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
