"""SQLite storage: one row per product per API snapshot."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from . import averages, topbook
from .api import Snapshot

SCHEMA = """
PRAGMA journal_mode = WAL;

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

-- Per-product quotes: this is the timeseries. Pruned after the retention window.
CREATE TABLE IF NOT EXISTS quotes (
    product          INTEGER NOT NULL REFERENCES products(id),
    ts               INTEGER NOT NULL,
    insta_buy        REAL,
    insta_sell       REAL,
    buy_price_avg    REAL,
    sell_price_avg   REAL,
    buy_volume       INTEGER,
    sell_volume      INTEGER,
    buy_orders       INTEGER,
    sell_orders      INTEGER,
    buy_moving_week  INTEGER,
    sell_moving_week INTEGER,
    PRIMARY KEY (product, ts)
) WITHOUT ROWID;
-- Lets the web page find the latest snapshot quickly.
CREATE INDEX IF NOT EXISTS quotes_ts ON quotes(ts);

-- Hourly/daily rollups were removed; drop the table from older databases.
DROP TABLE IF EXISTS candles;
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executescript(topbook.SCHEMA)
    conn.executescript(averages.SCHEMA)
    averages.migrate(conn)
    return conn


def product_ids(conn: sqlite3.Connection, names: list[str]) -> dict[str, int]:
    conn.executemany(
        "INSERT OR IGNORE INTO products(product_id) VALUES (?)", [(n,) for n in names]
    )
    return {r["product_id"]: r["id"] for r in conn.execute("SELECT id, product_id FROM products")}


def store_snapshot(conn: sqlite3.Connection, snap: Snapshot) -> bool:
    """Store a snapshot. Returns False if this API update was already stored."""
    ts = snap.last_updated_ms // 1000
    with conn:
        if conn.execute("SELECT 1 FROM snapshots WHERE ts = ?", (ts,)).fetchone():
            return False
        ids = product_ids(conn, [q.product_id for q in snap.quotes])
        conn.execute(
            "INSERT INTO snapshots(ts, fetched_at, n_products) VALUES (?, ?, ?)",
            (ts, snap.fetched_at, len(snap.quotes)),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    ids[q.product_id], ts, q.insta_buy, q.insta_sell,
                    q.buy_price_avg, q.sell_price_avg, q.buy_volume, q.sell_volume,
                    q.buy_orders, q.sell_orders, q.buy_moving_week, q.sell_moving_week,
                )
                for q in snap.quotes
            ],
        )
        topbook.catch_up(conn)
        averages.catch_up(conn)
    return True


def prune(conn: sqlite3.Connection, retain_days: float) -> int:
    """Delete quotes, snapshots and time-at-top spells older than ``retain_days``. Returns quote rows deleted."""
    cutoff = int(time.time() - retain_days * 86400)
    with conn:
        cur = conn.execute("DELETE FROM quotes WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM snapshots WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM spells WHERE end < ?", (cutoff,))
    return cur.rowcount
