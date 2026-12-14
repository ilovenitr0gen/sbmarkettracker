"""SQLite storage for Bazaar snapshots (quotes go to quotes_hot, then packed hourly: see packed.py)."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from . import averages, packed, topbook
from .api import Snapshot

log = logging.getLogger("bazaar_tracker")

SCHEMA = """
PRAGMA journal_mode = WAL;
-- In WAL mode NORMAL never corrupts the database; a power cut can lose the last commit.
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS products (
    id         INTEGER PRIMARY KEY,
    product_id TEXT NOT NULL UNIQUE
);

-- One row per distinct API update we stored.
CREATE TABLE IF NOT EXISTS snapshots (
    ts          INTEGER PRIMARY KEY,   -- API lastUpdated, unix seconds
    fetched_at  REAL NOT NULL,
    n_products  INTEGER NOT NULL
);

-- Quotes (the timeseries) live in quotes_hot and, once an hour is over, packed into
-- quotes_hour / hour_stats: see packed.py.

-- Hourly/daily rollups were removed; drop the table from older databases.
DROP TABLE IF EXISTS candles;
"""

# PRAGMA user_version: 0 = quotes in one row per product per snapshot (before Dec 14 2026),
# 1 = quotes_hot + packed hours.
SCHEMA_VERSION = 1


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executescript(packed.SCHEMA)
    conn.executescript(topbook.SCHEMA)
    conn.executescript(averages.SCHEMA)
    averages.migrate(conn)
    migrate(conn)
    return conn


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to SCHEMA_VERSION. Runs automatically on connect; if
    `collect` and `serve` start together, one migrates and the other waits for it."""
    if _version(conn) >= SCHEMA_VERSION:
        return
    conn.commit()
    conn.execute("PRAGMA busy_timeout = 86400000")  # wait for another process's migration
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _version(conn) >= SCHEMA_VERSION:
            conn.commit()
            return
        migrated = False
        if _has_table(conn, "quotes"):
            log.info("upgrading %s to compact hourly storage (one-off, may take a while)...", _db_file(conn))
            t0 = time.monotonic()
            cols = ", ".join(packed.ROW_COLS)
            conn.execute(f"INSERT OR REPLACE INTO quotes_hot ({cols}) SELECT {cols} FROM quotes ORDER BY ts, product")
            conn.execute("DROP TABLE quotes")  # also drops its index quotes_ts
            topbook.catch_up(conn)
            averages.catch_up(conn)
            n = packed.compact(conn)
            log.info("packed %d hours in %.1fs", n, time.monotonic() - t0)
            migrated = True
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA busy_timeout = 30000")
    if migrated:
        log.info("reclaiming disk space (VACUUM)...")
        t0 = time.monotonic()
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # VACUUM goes through the WAL
        log.info("VACUUM done in %.1fs", time.monotonic() - t0)


def _db_file(conn: sqlite3.Connection) -> str:
    return next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "database")


def product_ids(conn: sqlite3.Connection, names: list[str]) -> dict[str, int]:
    conn.executemany(
        "INSERT OR IGNORE INTO products(product_id) VALUES (?)", [(n,) for n in names]
    )
    return {r["product_id"]: r["id"] for r in conn.execute("SELECT id, product_id FROM products")}


def store_snapshot(conn: sqlite3.Connection, snap: Snapshot) -> bool:
    """Store a snapshot. Returns False if this API update (or a newer one) was already stored."""
    ts = snap.last_updated_ms // 1000
    with conn:
        latest = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
        if latest is not None and ts <= latest:
            # Already stored, or older than what we have (time-at-top, the averages and
            # hourly packing all assume snapshots arrive in order).
            return False
        ids = product_ids(conn, [q.product_id for q in snap.quotes])
        conn.execute(
            "INSERT INTO snapshots(ts, fetched_at, n_products) VALUES (?, ?, ?)",
            (ts, snap.fetched_at, len(snap.quotes)),
        )
        conn.executemany(
            f"INSERT OR REPLACE INTO quotes_hot ({', '.join(packed.ROW_COLS)}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    ts, ids[q.product_id], q.insta_buy, q.insta_sell,
                    q.buy_price_avg, q.sell_price_avg, q.buy_volume, q.sell_volume,
                    q.buy_orders, q.sell_orders, q.buy_moving_week, q.sell_moving_week,
                )
                for q in snap.quotes
            ],
        )
        topbook.catch_up(conn)
        averages.catch_up(conn)
        packed.compact(conn)
    return True


def prune(conn: sqlite3.Connection, retain_days: float) -> int:
    """Delete quotes, snapshots and time-at-top spells older than ``retain_days``. Packed
    hours go only once the whole hour is older. Returns quote rows deleted."""
    cutoff = int(time.time() - retain_days * 86400)
    with conn:
        n = conn.execute("DELETE FROM quotes_hot WHERE ts < ?", (cutoff,)).rowcount
        n += conn.execute("SELECT COALESCE(SUM(n), 0) FROM quotes_hour WHERE hour + 3600 <= ?", (cutoff,)).fetchone()[0]
        conn.execute("DELETE FROM quotes_hour WHERE hour + 3600 <= ?", (cutoff,))
        conn.execute("DELETE FROM hour_stats WHERE hour + 3600 <= ?", (cutoff,))
        conn.execute("DELETE FROM snapshots WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM spells WHERE end < ?", (cutoff,))
    return n
