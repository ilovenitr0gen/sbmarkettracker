"""Compact storage for finished hours of Bazaar quotes.

New snapshots go into ``quotes_hot``, which is clustered by (ts, product) so a snapshot is
appended to a few pages instead of touching one page per product. Once an hour is over
(and the time-at-top and 24h-average code have seen it) it is *compacted*:

* ``quotes_hour``  one row per (product, hour): every snapshot of that hour, packed
  column by column and zlib-compressed (lossless, ~12x smaller than rows).
* ``hour_stats``   one row per (product, hour): the 24h-average sums for that hour
  (see ``averages.SUMS``) and the min/max of the graphed series, so long graph ranges
  and the averages rebuild never need to unpack the blobs.

Blob layout (little-endian), before zlib:
  u8 version, u16 n, then n x u16 seconds since the hour, then the 10 quote columns as
  n x float64 for prices (NaN = NULL) and n x int64 for counts (INT64_MIN = NULL).
"""

from __future__ import annotations

import math
import sqlite3
import struct
import sys
import zlib
from array import array

from . import averages, topbook

HOUR = 3600
VERSION = 1
NULL_INT = -(2 ** 63)
COLS = (
    "insta_buy", "insta_sell", "buy_price_avg", "sell_price_avg",
    "buy_volume", "sell_volume", "buy_orders", "sell_orders",
    "buy_moving_week", "sell_moving_week",
)
N_FLOAT = 4  # the first 4 columns are prices (REAL), the rest counts (INTEGER)
ROW_COLS = ("ts", "product") + COLS  # column order of quotes_hot

# Graph series kept as hourly min/max in hour_stats. Margin, margin % and profit/day
# depend on the tax rate, so for those the graph uses hourly means from the sums instead.
ENVELOPE = {
    "bo": "insta_sell",          # buy order
    "so": "insta_buy",           # sell offer
    "bv": "buy_moving_week",
    "sv": "sell_moving_week",
    "su": None,                  # rolling 1h time before a sell offer is undercut
    "bob": None,                 # rolling 1h time before a buy order is overbid
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes_hot (
    ts               INTEGER NOT NULL,
    product          INTEGER NOT NULL,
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
    PRIMARY KEY (ts, product)
) WITHOUT ROWID;

-- A rowid table, not WITHOUT ROWID: rows are ~0.6-1 KB, and WITHOUT ROWID tables move
-- rows over ~1 KB to overflow pages, which wastes about half the space.
CREATE TABLE IF NOT EXISTS quotes_hour (
    id      INTEGER PRIMARY KEY,
    product INTEGER NOT NULL,
    hour    INTEGER NOT NULL,     -- unix seconds, multiple of 3600
    n       INTEGER NOT NULL,     -- snapshots in the blob
    data    BLOB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS quotes_hour_key ON quotes_hour(product, hour);
CREATE INDEX IF NOT EXISTS quotes_hour_hour ON quotes_hour(hour);

CREATE TABLE IF NOT EXISTS hour_stats (
    product INTEGER NOT NULL,
    hour    INTEGER NOT NULL,
    """ + ",\n    ".join(f"{c} REAL NOT NULL" for c in averages.SUMS) + """,
    """ + ",\n    ".join(f"{k}_min REAL, {k}_max REAL" for k in ENVELOPE) + """,
    PRIMARY KEY (product, hour)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS hour_stats_hour ON hour_stats(hour);
"""

_LE = sys.byteorder == "little"


def _bytes(a: array) -> bytes:
    if not _LE:
        a = array(a.typecode, a)
        a.byteswap()
    return a.tobytes()


def _array(code: str, b: bytes) -> array:
    a = array(code)
    a.frombytes(b)
    if not _LE:
        a.byteswap()
    return a


def encode(hour: int, rows: list[tuple]) -> bytes:
    """Pack rows (ts, *COLS) of one product within one hour, sorted by ts."""
    parts = [struct.pack("<BH", VERSION, len(rows)), _bytes(array("H", (r[0] - hour for r in rows)))]
    for j in range(len(COLS)):
        if j < N_FLOAT:
            a = array("d", (math.nan if r[j + 1] is None else float(r[j + 1]) for r in rows))
        else:
            a = array("q", (NULL_INT if r[j + 1] is None else int(r[j + 1]) for r in rows))
        parts.append(_bytes(a))
    return zlib.compress(b"".join(parts), 6)


def decode(hour: int, blob: bytes) -> list[tuple]:
    """Inverse of :func:`encode`: rows (ts, *COLS) with None for NULL."""
    raw = zlib.decompress(blob)
    version, n = struct.unpack_from("<BH", raw)
    if version != VERSION:
        raise ValueError(f"unknown quotes blob version {version}")
    pos = 3
    cols = [[hour + t for t in _array("H", raw[pos:pos + 2 * n])]]
    pos += 2 * n
    for j in range(len(COLS)):
        a = _array("d" if j < N_FLOAT else "q", raw[pos:pos + 8 * n])
        pos += 8 * n
        if j < N_FLOAT:
            cols.append([None if v != v else v for v in a])
        else:
            cols.append([None if v == NULL_INT else v for v in a])
    return list(zip(*cols))


def hour_of(ts: int) -> int:
    return ts - ts % HOUR


# ---------------------------------------------------------------- summaries

def envelope(prev: list[tuple], cur: list[tuple]) -> dict[str, float | None]:
    """min/max over one hour's rows ``cur`` (ts, *COLS) of each ENVELOPE series. ``prev``
    is the previous hour's rows, needed for the rolling 1h time at top."""
    out: dict[str, float | None] = {}
    idx = {c: i + 1 for i, c in enumerate(COLS)}
    for k, col in ENVELOPE.items():
        if col is not None:
            vals = [r[idx[col]] for r in cur if r[idx[col]] is not None]
        else:
            rows = prev + cur
            ts = [r[0] for r in rows]
            side, c = ("sell", "insta_buy") if k == "su" else ("buy", "insta_sell")
            roll = topbook.rolling(ts, [r[idx[c]] for r in rows], side, topbook_window())
            vals = [v for v in roll[len(prev):] if v is not None]
        out[k + "_min"] = min(vals) if vals else None
        out[k + "_max"] = max(vals) if vals else None
    return out


SPELLS_KEEP = 25 * HOUR
ROLL_WINDOW = 3600  # rolling window of the time-at-top graph (timeseries.CHART_WINDOW)


def topbook_window() -> int:
    return ROLL_WINDOW


# ---------------------------------------------------------------- compaction

def _rows_by_product(conn: sqlite3.Connection, source: str, lo: int, hi: int) -> dict[int, list[tuple]]:
    """Rows with lo <= ts < hi from ``source`` (quotes_hot, or the old quotes table during
    migration) grouped by product, each sorted by ts."""
    out: dict[int, list[tuple]] = {}
    cols = ", ".join(("ts", "product") + COLS)
    for r in conn.execute(f"SELECT {cols} FROM {source} WHERE ts >= ? AND ts < ? ORDER BY product, ts", (lo, hi)):
        out.setdefault(r[1], []).append((r[0],) + tuple(r[2:]))
    return out


def unpack_hour_prev(conn: sqlite3.Connection, product: int, hour: int) -> list[tuple]:
    row = conn.execute("SELECT data FROM quotes_hour WHERE product = ? AND hour = ?", (product, hour)).fetchone()
    return decode(hour, row[0]) if row else []


def pack_hour(conn: sqlite3.Connection, hour: int, source: str = "quotes_hot",
              prev: dict[int, list[tuple]] | None = None) -> dict[int, list[tuple]]:
    """Write quotes_hour + hour_stats rows for every product in ``hour`` from ``source``.
    ``prev`` = the previous hour's rows by product if the caller has them (else they are
    unpacked from quotes_hour). Returns this hour's rows by product. Does not delete."""
    rows = _rows_by_product(conn, source, hour, hour + HOUR)
    if not rows:
        return rows
    sums_cols = ", ".join(averages.SUMS)
    exprs = ", ".join(averages.SUMS.values())
    sums = {
        r[0]: tuple(r[1:])
        for r in conn.execute(
            f"SELECT q.product, {exprs} FROM {source} q WHERE q.ts >= ? AND q.ts < ? GROUP BY q.product",
            (hour, hour + HOUR),
        )
    }
    blobs, stats = [], []
    for product, cur in rows.items():
        p = prev.get(product, []) if prev is not None else unpack_hour_prev(conn, product, hour - HOUR)
        env = envelope([r for r in p if r[0] > hour - topbook_window()], cur)
        blobs.append((product, hour, len(cur), encode(hour, cur)))
        stats.append((product, hour) + sums[product] + tuple(env[f"{k}_{m}"] for k in ENVELOPE for m in ("min", "max")))
    conn.executemany("INSERT OR REPLACE INTO quotes_hour (product, hour, n, data) VALUES (?,?,?,?)", blobs)
    env_cols = ", ".join(f"{k}_{m}" for k in ENVELOPE for m in ("min", "max"))
    conn.executemany(
        f"INSERT OR REPLACE INTO hour_stats (product, hour, {sums_cols}, {env_cols}) "
        f"VALUES ({', '.join('?' * (2 + len(averages.SUMS) + 2 * len(ENVELOPE)))})",
        stats,
    )
    return rows


def compact(conn: sqlite3.Connection) -> int:
    """Pack every finished hour of quotes_hot that time-at-top and the 24h averages have
    already processed, then drop those rows from quotes_hot. Call inside the caller's
    transaction. Returns hours packed."""
    meta_top = conn.execute("SELECT value FROM topbook_meta WHERE key = 'last_ts'").fetchone()
    meta_avg = conn.execute("SELECT value FROM avg_meta WHERE key = 'last_ts'").fetchone()
    if not meta_top or not meta_avg:
        return 0
    limit = hour_of(min(meta_top[0], meta_avg[0]))  # hours before this one are complete and processed
    hours = [r[0] for r in conn.execute(
        "SELECT DISTINCT ts - ts % 3600 FROM quotes_hot WHERE ts < ? ORDER BY 1", (limit,))]
    prev, prev_h = None, None
    for h in hours:
        rows = pack_hour(conn, h, prev=prev if prev_h == h - HOUR else None)
        conn.execute("DELETE FROM quotes_hot WHERE ts >= ? AND ts < ?", (h, h + HOUR))
        prev, prev_h = rows, h
    if hours:
        # Time-at-top spells are only read for the last 24 h (and can be rebuilt from the
        # quotes), so only 25 h of them are kept.
        conn.execute("DELETE FROM spells WHERE end < ?", (meta_top[0] - SPELLS_KEEP,))
    return len(hours)


# ---------------------------------------------------------------- reading

def product_rows(conn: sqlite3.Connection, product: int, lo: int, hi: int) -> list[tuple]:
    """All rows (ts, *COLS) of one product with lo < ts <= hi, from packed hours and quotes_hot."""
    out: list[tuple] = []
    for hour, data in conn.execute(
        "SELECT hour, data FROM quotes_hour WHERE product = ? AND hour > ? AND hour <= ? ORDER BY hour",
        (product, lo - HOUR, hi),
    ):
        out.extend(r for r in decode(hour, data) if lo < r[0] <= hi)
    cols = ", ".join(("ts",) + COLS)
    out.extend(tuple(r) for r in conn.execute(
        f"SELECT {cols} FROM quotes_hot WHERE ts > ? AND ts <= ? AND product = ? ORDER BY ts", (lo, hi, product)))
    return out


CACHE_SCHEMA = (
    "CREATE TEMP TABLE IF NOT EXISTS qcache ("
    + ", ".join(f"{c} {'INTEGER' if c in ('ts', 'product') or c in COLS[N_FLOAT:] else 'REAL'}" for c in ROW_COLS)
    + ", PRIMARY KEY (ts, product)) WITHOUT ROWID",
    "CREATE TEMP TABLE IF NOT EXISTS qcache_hours (hour INTEGER PRIMARY KEY)",
)


def cache_hours(conn: sqlite3.Connection, lo: int, hi: int) -> None:
    """Make TEMP table qcache hold every packed row with lo < ts <= hi (whole hours are
    unpacked and kept, hours no longer needed are dropped). Used by the 24h averages,
    which need the rows leaving the window, now 24 h old and packed."""
    if not _has_cache(conn):
        for stmt in CACHE_SCHEMA:  # execute(), not executescript(), which would commit
            conn.execute(stmt)
    want = set(range(hour_of(lo + 1), hour_of(hi) + 1, HOUR)) if hi > lo else set()
    have = {r[0] for r in conn.execute("SELECT hour FROM qcache_hours")}
    for h in have - want:
        conn.execute("DELETE FROM qcache WHERE ts >= ? AND ts < ?", (h, h + HOUR))
        conn.execute("DELETE FROM qcache_hours WHERE hour = ?", (h,))
    for h in sorted(want - have):
        rows = []
        for product, data in conn.execute("SELECT product, data FROM quotes_hour WHERE hour = ?", (h,)):
            rows.extend((r[0], product) + tuple(r[1:]) for r in decode(h, data))
        conn.executemany(f"INSERT OR REPLACE INTO qcache VALUES ({', '.join('?' * len(ROW_COLS))})", rows)
        conn.execute("INSERT INTO qcache_hours VALUES (?)", (h,))


def _has_cache(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type = 'table' AND name = 'qcache_hours'").fetchone() is not None
