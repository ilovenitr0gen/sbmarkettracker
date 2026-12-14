"""SQLite storage for the auction house (a separate file from the Bazaar database).

Storage is diff-based, because almost every listing is unchanged from one scan to the next:

* ``listings`` holds one row per auction, written when it first appears and updated once
  more when it disappears (``closed`` = first scan it was missing from, ``last_seen`` =
  last scan it was in, ``outcome`` = sold / unsold / unknown). Unchanged listings cost
  nothing per scan.
* ``agg`` holds per-key lowest BIN, 2nd-lowest BIN and listing counts, written only when
  one of them changes (a step function: each value holds until the next row).
  ``agg_state`` is the current value per key.
* ``sales`` holds every sale seen in ``auctions_ended``.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from .ahapi import Sale, Scan

log = logging.getLogger("bazaar_tracker")

GAP_SECONDS = 150  # scans further apart than this mean the collector wasn't running

SOLD, UNSOLD, UNKNOWN = 1, 0, 2

SCHEMA = """
PRAGMA journal_mode = WAL;
-- In WAL mode NORMAL never corrupts the database; a power cut can lose the last commit.
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS keys (
    id   INTEGER PRIMARY KEY,
    key  TEXT NOT NULL UNIQUE,
    name TEXT
);

CREATE TABLE IF NOT EXISTS scans (
    ts         INTEGER PRIMARY KEY,   -- API lastUpdated, unix seconds
    fetched_at REAL NOT NULL,
    n_listings INTEGER NOT NULL,
    gap        INTEGER NOT NULL       -- 1 if the previous scan was > GAP_SECONDS earlier
);

CREATE TABLE IF NOT EXISTS listings (
    uuid       BLOB PRIMARY KEY,      -- 16 bytes (see uuid_bytes)
    key        INTEGER NOT NULL REFERENCES keys(id),
    bin        INTEGER NOT NULL,
    price      INTEGER NOT NULL,
    start      INTEGER NOT NULL,
    end        INTEGER NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER,               -- set when closed
    closed     INTEGER,               -- NULL while still listed
    outcome    INTEGER                -- 1 sold, 0 unsold (expired/cancelled), 2 unknown
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS listings_open ON listings(key) WHERE closed IS NULL;
CREATE INDEX IF NOT EXISTS listings_first_seen ON listings(first_seen);
CREATE INDEX IF NOT EXISTS listings_closed ON listings(closed);

CREATE TABLE IF NOT EXISTS sales (
    uuid  BLOB PRIMARY KEY,
    key   INTEGER NOT NULL REFERENCES keys(id),
    ts    INTEGER NOT NULL,
    price INTEGER NOT NULL,
    bin   INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS sales_ts ON sales(ts);
CREATE INDEX IF NOT EXISTS sales_key_ts ON sales(key, ts);

CREATE TABLE IF NOT EXISTS agg (
    key        INTEGER NOT NULL,
    ts         INTEGER NOT NULL,
    lowest_bin INTEGER,
    second_bin INTEGER,
    n_listings INTEGER NOT NULL,
    n_bin      INTEGER NOT NULL,
    PRIMARY KEY (key, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS agg_state (
    key        INTEGER PRIMARY KEY,
    ts         INTEGER NOT NULL,
    lowest_bin INTEGER,
    second_bin INTEGER,
    n_listings INTEGER NOT NULL,
    n_bin      INTEGER NOT NULL
);
"""


# PRAGMA user_version: 0 = auction uuids stored as 32-character text, 1 = as 16-byte blobs.
SCHEMA_VERSION = 1


def uuid_bytes(u: str) -> bytes:
    """Auction uuids (32 hex digits, maybe with dashes) are stored as their 16 bytes: the
    uuid is repeated in the table and every index, so this saves ~30% of the database."""
    h = u.replace("-", "")
    if len(h) == 32:
        try:
            return bytes.fromhex(h)
        except ValueError:
            pass
    return u.encode()  # anything else (only seen in tests) is kept as its text


def uuid_str(b: bytes | str) -> str:
    if isinstance(b, str):
        return b
    return b.hex() if len(b) == 16 else b.decode()


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to SCHEMA_VERSION. Runs automatically on connect; if
    `ah-collect` and `serve` start together, one migrates and the other waits for it."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    conn.commit()
    conn.execute("PRAGMA busy_timeout = 86400000")
    conn.execute("BEGIN IMMEDIATE")
    migrated = False
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            types = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(listings)")}
            if types.get("uuid", "").upper() == "TEXT":
                log.info("upgrading auction database: uuids to 16-byte blobs (one-off)...")
                t0 = time.monotonic()
                conn.create_function("uuid_bytes", 1, uuid_bytes, deterministic=True)
                for table in ("listings", "sales"):
                    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
                    ddl = ddl.replace(f"TABLE {table}", f"TABLE {table}_new", 1).replace("uuid       TEXT", "uuid       BLOB").replace("uuid  TEXT", "uuid  BLOB")
                    conn.execute(ddl)
                    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
                    sel = ", ".join("uuid_bytes(uuid)" if c == "uuid" else c for c in cols)
                    conn.execute(f"INSERT INTO {table}_new ({', '.join(cols)}) SELECT {sel} FROM {table}")
                    conn.execute(f"DROP TABLE {table}")
                    conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
                for stmt in SCHEMA.split(";"):  # re-create the indexes dropped with the old tables
                    if "CREATE INDEX" in stmt:
                        conn.execute(stmt)
                log.info("auction database upgraded in %.1fs", time.monotonic() - t0)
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
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def key_ids(conn: sqlite3.Connection, keys, names: dict[str, str] | None = None) -> dict[str, int]:
    from .ahapi import key_name

    known = {r["key"]: r["id"] for r in conn.execute("SELECT id, key FROM keys")}
    new = [k for k in set(keys) if k not in known]
    if new:
        conn.executemany(
            "INSERT OR IGNORE INTO keys(key, name) VALUES (?, ?)",
            [(k, key_name(k, names or {})) for k in new],
        )
        known = {r["key"]: r["id"] for r in conn.execute("SELECT id, key FROM keys")}
    return known


def rename_keys(conn: sqlite3.Connection, names: dict[str, str]) -> None:
    """Refresh display names once the items resource is available."""
    from .ahapi import key_name

    with conn:
        conn.executemany(
            "UPDATE keys SET name = ? WHERE id = ?",
            [(key_name(r["key"], names), r["id"]) for r in conn.execute("SELECT id, key FROM keys").fetchall()],
        )


def _aggregate(scan: Scan, ids: dict[str, int]) -> dict[int, tuple]:
    bins: dict[int, list[int]] = {}
    counts: dict[int, int] = {}
    for li in scan.listings:
        k = ids[li.key]
        counts[k] = counts.get(k, 0) + 1
        if li.bin:
            bins.setdefault(k, []).append(li.price)
    out = {}
    for k, n in counts.items():
        b = sorted(bins.get(k, ()))
        out[k] = (b[0] if b else None, b[1] if len(b) > 1 else None, n, len(b))
    return out


def store_scan(conn: sqlite3.Connection, scan: Scan, fetched_at: float | None = None,
               names: dict[str, str] | None = None) -> bool:
    """Store one full scan. Returns False if this cache update was already stored."""
    ts = scan.last_updated_ms // 1000
    fetched_at = time.time() if fetched_at is None else fetched_at
    with conn:
        if conn.execute("SELECT 1 FROM scans WHERE ts = ?", (ts,)).fetchone():
            return False
        prev = conn.execute("SELECT MAX(ts) FROM scans").fetchone()[0]
        gap = prev is None or ts - prev > GAP_SECONDS
        conn.execute("INSERT INTO scans VALUES (?,?,?,?)", (ts, fetched_at, len(scan.listings), int(gap)))
        ids = key_ids(conn, (li.key for li in scan.listings), names)

        # --- listings: insert new ones, close the ones that disappeared ---
        open_now = {r[0] for r in conn.execute("SELECT uuid FROM listings WHERE closed IS NULL")}
        seen = {}
        for li in scan.listings:
            seen[uuid_bytes(li.uuid)] = li
        conn.executemany(
            "INSERT OR IGNORE INTO listings(uuid, key, bin, price, start, end, first_seen) VALUES (?,?,?,?,?,?,?)",
            [(u, ids[li.key], int(li.bin), li.price, li.start, li.end, ts)
             for u, li in seen.items() if u not in open_now],
        )
        gone = [(u,) for u in open_now if u not in seen]
        default = UNKNOWN if gap else UNSOLD
        conn.executemany(
            f"""UPDATE listings SET closed = {ts}, last_seen = {prev if prev is not None else 'NULL'},
                    outcome = CASE WHEN EXISTS (SELECT 1 FROM sales s WHERE s.uuid = listings.uuid)
                                   THEN {SOLD} ELSE {default} END
                WHERE uuid = ?""",
            gone,
        )

        # --- aggregates: write a row only where something changed (all rows after a gap) ---
        new = _aggregate(scan, ids)
        state = {r["key"]: (r["lowest_bin"], r["second_bin"], r["n_listings"], r["n_bin"])
                 for r in conn.execute("SELECT * FROM agg_state")}
        rows = []
        for k, v in new.items():
            if gap or state.get(k) != v:
                rows.append((k, ts) + v)
        empty = (None, None, 0, 0)
        for k, v in state.items():
            if k not in new and v != empty:
                rows.append((k, ts) + empty)
        conn.executemany("INSERT OR REPLACE INTO agg VALUES (?,?,?,?,?,?)", rows)
        conn.executemany("INSERT OR REPLACE INTO agg_state VALUES (?,?,?,?,?,?)", rows)
    return True


def store_sales(conn: sqlite3.Connection, sales: list[Sale], names: dict[str, str] | None = None) -> int:
    """Store sales from auctions_ended (duplicates ignored). Returns the number of new sales."""
    if not sales:
        return 0
    with conn:
        ids = key_ids(conn, (s.key for s in sales), names)
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO sales VALUES (?,?,?,?,?)",
            [(uuid_bytes(s.uuid), ids[s.key], s.ts, s.price, int(s.bin)) for s in sales],
        )
        n = conn.total_changes - before
        # A listing we already closed as unsold/unknown turns out to have sold.
        conn.executemany(
            f"UPDATE listings SET outcome = {SOLD} WHERE uuid = ? AND closed IS NOT NULL AND outcome != {SOLD}",
            [(uuid_bytes(s.uuid),) for s in sales],
        )
    return n


def prune(conn: sqlite3.Connection, retain_days: float, now: float | None = None) -> int:
    """Delete data older than ``retain_days``. For the step-function aggregates, the value
    in force at the cut-off is kept (moved to the cut-off time). Returns rows deleted."""
    cutoff = int((time.time() if now is None else now) - retain_days * 86400)
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO agg
               SELECT a.key, ?, a.lowest_bin, a.second_bin, a.n_listings, a.n_bin FROM agg a
               JOIN (SELECT key, MAX(ts) AS ts FROM agg WHERE ts < ? GROUP BY key) m
                 ON m.key = a.key AND m.ts = a.ts""",
            (cutoff, cutoff),
        )
        n = conn.execute("DELETE FROM agg WHERE ts < ?", (cutoff,)).rowcount
        n += conn.execute("DELETE FROM listings WHERE closed IS NOT NULL AND closed < ?", (cutoff,)).rowcount
        n += conn.execute("DELETE FROM sales WHERE ts < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM scans WHERE ts < ?", (cutoff,))
    return n
