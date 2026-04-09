#!/usr/bin/env python3
"""
Scan all tables in an Oracle schema and report columns where every stored value
is NULL or empty (for character types: blank / whitespace-only is treated as empty).

Requires: pip install oracledb

Connection via environment variables or CLI flags:
  ORACLE_USER, ORACLE_PASSWORD, ORACLE_DSN
  ORACLE_SCHEMA — schema to scan (defaults to ORACLE_USER)

Uses python-oracledb in thin mode by default (no Oracle Instant Client needed for
normal TCP connections).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Sequence

try:
    import oracledb
except ImportError:
    print("Install the driver: pip install oracledb", file=sys.stderr)
    raise SystemExit(1)

# Types where "empty" means NULL or whitespace-only text
_TEXT_TYPES = frozenset(
    {
        "CHAR",
        "NCHAR",
        "VARCHAR2",
        "NVARCHAR2",
        "CLOB",
        "NCLOB",
    }
)

_SAFE_IDENT = re.compile(r"^[A-Z0-9_$#]+$")


def _quote_ident(name: str) -> str:
    """Quote Oracle identifier; names from data dictionary are already uppercased."""
    if not _SAFE_IDENT.match(name):
        raise ValueError(f"Unsafe identifier: {name!r}")
    return f'"{name}"'


def _is_empty_predicate(col: str, data_type: str) -> str:
    """SQL expression that is true when the value is considered null/empty."""
    c = _quote_ident(col)
    if data_type in _TEXT_TYPES:
        # TRIM(NULL) is NULL; whitespace-only counts as empty
        return f"({c} IS NULL OR LENGTH(TRIM({c})) = 0)"
    return f"{c} IS NULL"


def _fetch_tables(conn: oracledb.Connection, owner: str) -> list[tuple[str, str]]:
    sql = """
        SELECT owner, table_name
        FROM all_tables
        WHERE owner = :owner
          AND secondary = 'N'
        ORDER BY table_name
    """
    with conn.cursor() as cur:
        cur.execute(sql, {"owner": owner.upper()})
        return [(r[0], r[1]) for r in cur]


def _fetch_columns(
    conn: oracledb.Connection, owner: str, table: str
) -> list[tuple[str, str]]:
    sql = """
        SELECT column_name, data_type
        FROM all_tab_columns
        WHERE owner = :owner AND table_name = :table_name
        ORDER BY column_id
    """
    with conn.cursor() as cur:
        cur.execute(sql, {"owner": owner.upper(), "table_name": table.upper()})
        return [(r[0], r[1]) for r in cur]


def _row_count(conn: oracledb.Connection, owner: str, table: str) -> int:
    t = f"{_quote_ident(owner)}.{_quote_ident(table)}"
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {t}")
        (n,) = cur.fetchone()
        return int(n)


def column_all_null_or_empty(
    conn: oracledb.Connection,
    owner: str,
    table: str,
    column: str,
    data_type: str,
) -> tuple[bool, int, int]:
    """
    Returns (all_empty, row_count, empty_count).
    If row_count is 0, all_empty is False (nothing to flag).
    """
    total = _row_count(conn, owner, table)
    if total == 0:
        return False, 0, 0
    pred = _is_empty_predicate(column, data_type)
    t = f"{_quote_ident(owner)}.{_quote_ident(table)}"
    sql = f"SELECT COUNT(*) FROM {t} WHERE {pred}"
    with conn.cursor() as cur:
        cur.execute(sql)
        (empty_cnt,) = cur.fetchone()
    empty_cnt = int(empty_cnt)
    return empty_cnt == total, total, empty_cnt


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--schema",
        default=os.environ.get("ORACLE_SCHEMA") or os.environ.get("ORACLE_USER", ""),
        help="Schema (owner) to scan; default ORACLE_SCHEMA or ORACLE_USER",
    )
    p.add_argument(
        "--dsn",
        default=os.environ.get("ORACLE_DSN", ""),
        help="Connect string, e.g. host:1521/service_name",
    )
    p.add_argument(
        "--user",
        default=os.environ.get("ORACLE_USER", ""),
        help="Database user (often same as schema you connect as)",
    )
    p.add_argument(
        "--password",
        default=os.environ.get("ORACLE_PASSWORD", ""),
        help="Password (prefer env ORACLE_PASSWORD)",
    )
    p.add_argument(
        "--tables",
        nargs="*",
        help="Optional table names (uppercase unquoted names); default: all tables",
    )
    args = p.parse_args(list(argv) if argv is not None else None)

    if not args.user or not args.dsn:
        p.error("Set --user and --dsn (or ORACLE_USER and ORACLE_DSN)")
    if not args.schema:
        args.schema = args.user

    owner = args.schema.upper()
    table_filter = {t.upper() for t in args.tables} if args.tables else None

    oracledb.defaults.fetch_lobs = False

    flagged: list[tuple[str, str, str, int, int]] = []
    errors: list[tuple[str, str, str]] = []

    with oracledb.connect(
        user=args.user, password=args.password, dsn=args.dsn
    ) as conn:
        tables = _fetch_tables(conn, owner)
        if table_filter is not None:
            tables = [(o, t) for o, t in tables if t in table_filter]

        for o, tab in tables:
            try:
                cols = _fetch_columns(conn, o, tab)
            except Exception as e:  # noqa: BLE001
                errors.append((tab, "*", str(e)))
                continue
            for col_name, data_type in cols:
                try:
                    all_empty, nrows, nempty = column_all_null_or_empty(
                        conn, o, tab, col_name, data_type
                    )
                except Exception as e:  # noqa: BLE001
                    errors.append((tab, col_name, str(e)))
                    continue
                if all_empty and nrows > 0:
                    flagged.append((tab, col_name, data_type, nrows, nempty))

    print(f"Schema: {owner}")
    print(f"Tables scanned: {len(tables)}")
    print()
    if flagged:
        print("Columns where all values are NULL or empty:")
        print(f"{'TABLE':<32} {'COLUMN':<32} {'TYPE':<14} {'ROWS':>10}")
        for tab, col, dt, nrows, _ in flagged:
            print(f"{tab:<32} {col:<32} {dt:<14} {nrows:>10}")
    else:
        print("No columns found where every value is NULL or empty (non-empty tables only).")

    if errors:
        print("\nErrors (table, column, message):")
        for tab, col, msg in errors:
            print(f"  {tab}.{col}: {msg}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
