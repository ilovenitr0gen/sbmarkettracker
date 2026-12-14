"""Time at top: how long a best price stays best before someone beats it.

For each product and side we follow the best price from snapshot to snapshot:

  * sell side: the lowest sell offer. If the next best offer is LOWER, the old
    price was undercut (an event). If it is HIGHER, the old offer was filled or
    cancelled: its time at the top still counts, but it is not an undercut.
  * buy side: the highest buy order, mirrored (HIGHER next = overbid).

Each unbroken stretch at one price is a "spell". When a spell ends it is written
to the ``spells`` table; the open spells live in ``spell_state``. Gaps between
snapshots longer than GAP_SECONDS (collector not running) end a spell without
an event and are not counted as time at the top.

Rate = events / time at top, and expected time before being beaten = 1 / rate.
With ~20 s snapshots this is a lower bound on the rate: several undercuts
inside one 20 s step look like one.
"""

from __future__ import annotations

import sqlite3

GAP_SECONDS = 90
SIDES = ("sell", "buy")

SCHEMA = """
-- Finished stretches of one price at the top of one side of the book.
CREATE TABLE IF NOT EXISTS spells (
    product  INTEGER NOT NULL,
    side     TEXT NOT NULL,          -- 'sell' (best sell offer) or 'buy' (best buy order)
    price    REAL NOT NULL,
    start    INTEGER NOT NULL,       -- snapshot ts when this price became best
    end      INTEGER NOT NULL,       -- snapshot ts when it stopped being best
    beaten   INTEGER NOT NULL,       -- 1 = undercut/overbid, 0 = filled, cancelled or gap
    PRIMARY KEY (product, side, start)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS spells_end ON spells(end);

-- Spells still open after the latest processed snapshot.
CREATE TABLE IF NOT EXISTS spell_state (
    product  INTEGER NOT NULL,
    side     TEXT NOT NULL,
    price    REAL NOT NULL,
    start    INTEGER NOT NULL,
    last_ts  INTEGER NOT NULL,
    PRIMARY KEY (product, side)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS topbook_meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


def beaten(side: str, old: float, new: float | None) -> bool:
    if new is None:
        return False
    return new < old if side == "sell" else new > old


def catch_up(conn: sqlite3.Connection) -> int:
    """Process every stored snapshot newer than the last one processed, oldest
    first. On an existing database this backfills all history the first time.
    Call inside the caller's transaction. Returns snapshots processed."""
    row = conn.execute("SELECT value FROM topbook_meta WHERE key = 'last_ts'").fetchone()
    last = row[0] if row else -1
    todo = [r[0] for r in conn.execute("SELECT ts FROM snapshots WHERE ts > ? ORDER BY ts", (last,))]
    if not todo:
        return 0
    state = {
        (r[0], r[1]): [r[2], r[3], r[4]]
        for r in conn.execute("SELECT product, side, price, start, last_ts FROM spell_state")
    }
    closed: list[tuple] = []
    for ts in todo:
        prices: dict[tuple[int, str], float | None] = {}
        for product, sell, buy in conn.execute(
            "SELECT product, insta_buy, insta_sell FROM quotes_hot WHERE ts = ?", (ts,)
        ):
            prices[(product, "sell")] = sell
            prices[(product, "buy")] = buy
        for key in set(state) | set(prices):
            new = prices.get(key)
            s = state.get(key)
            if s is not None and ts - s[2] > GAP_SECONDS:
                closed.append((*key, s[0], s[1], s[2], 0))  # gap: end where we last saw it
                del state[key]
                s = None
            if s is None:
                if new is not None:
                    state[key] = [new, ts, ts]
            elif new == s[0]:
                s[2] = ts
            else:
                closed.append((*key, s[0], s[1], ts, int(beaten(key[1], s[0], new))))
                if new is None:
                    del state[key]
                else:
                    state[key] = [new, ts, ts]
    conn.executemany("INSERT OR REPLACE INTO spells VALUES (?,?,?,?,?,?)", closed)
    conn.execute("DELETE FROM spell_state")
    conn.executemany(
        "INSERT INTO spell_state VALUES (?,?,?,?,?)",
        [(k[0], k[1], v[0], v[1], v[2]) for k, v in state.items()],
    )
    conn.execute("INSERT OR REPLACE INTO topbook_meta VALUES ('last_ts', ?)", (todo[-1],))
    return len(todo)


def window_stats(conn: sqlite3.Connection, now: int, window: int) -> dict[tuple[int, str], dict]:
    """Per (product id, side): seconds at the top and times beaten in (now - window, now]."""
    w0 = now - window
    out: dict[tuple[int, str], dict] = {}
    for product, side, exposure, events in conn.execute(
        """SELECT product, side, SUM(MIN(end, ?) - MAX(start, ?)), SUM(beaten)
           FROM spells WHERE end > ? GROUP BY product, side""",
        (now, w0, w0),
    ):
        out[(product, side)] = {"exposure": exposure, "events": events}
    for product, side, start, last_ts in conn.execute(
        "SELECT product, side, start, last_ts FROM spell_state"
    ):
        if last_ts > w0:
            d = out.setdefault((product, side), {"exposure": 0, "events": 0})
            d["exposure"] += last_ts - max(start, w0)
    return out


def expected_seconds(exposure: float, events: int) -> float | None:
    """Expected time at the top before being beaten (exposure / events)."""
    return exposure / events if events and exposure > 0 else None


def rolling(ts: list[int], prices: list[float | None], side: str, window: int) -> list[float | None]:
    """Expected seconds before being beaten over a trailing window ending at each ts.
    Uses the same step rules as ``catch_up`` so the graph agrees with the list."""
    exp_steps: list[float] = [0.0] * len(ts)
    ev_steps: list[int] = [0] * len(ts)
    for i in range(1, len(ts)):
        dt = ts[i] - ts[i - 1]
        prev = prices[i - 1]
        if dt > GAP_SECONDS or prev is None:
            continue
        exp_steps[i] = dt
        ev_steps[i] = int(beaten(side, prev, prices[i]))
    out: list[float | None] = []
    lo = 0
    exposure = 0.0
    events = 0
    for i in range(len(ts)):
        exposure += exp_steps[i]
        events += ev_steps[i]
        while ts[lo] <= ts[i] - window:
            exposure -= exp_steps[lo]
            events -= ev_steps[lo]
            lo += 1
        out.append(expected_seconds(exposure, events))
    return out
