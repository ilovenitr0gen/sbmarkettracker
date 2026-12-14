"""24-hour averages for the product list, kept up to date as snapshots arrive.

Averaging a day of snapshots for every product from scratch takes seconds, so
instead ``avg_state`` holds running sums for the window (latest - 24h, latest]:
each new snapshot is added and snapshots that fall out of the window are
subtracted. That costs a few thousand rows per snapshot.

Every average is a plain mean over the snapshots in the window (snapshots are
evenly spaced, so this is also a time-weighted mean). Margin, margin % and
profit/day are averaged per snapshot, over the snapshots where both prices
exist. Because margin is linear in the tax rate, the sums are stored without
tax and the tax is applied when reading, so ``serve --tax`` still works.
"""

from __future__ import annotations

import sqlite3

WINDOW = 24 * 3600
# Adding and subtracting large squared sums slowly accumulates rounding error, so
# the running sums are rebuilt from scratch this often (from the per-hour sums: cheap).
REBUILD_EVERY = 6 * 3600

# column -> SQL expression summed over quotes rows (alias q).
# insta_sell = best buy order, insta_buy = best sell offer.
_BOTH = "(q.insta_buy IS NOT NULL AND q.insta_sell IS NOT NULL)"
_WBOTH = "(q.buy_price_avg IS NOT NULL AND q.sell_price_avg IS NOT NULL)"
_MINV = "MIN(q.buy_moving_week, q.sell_moving_week)"
SUMS = {
    "n_rows": "COUNT(*)",
    "n_bo": "COUNT(q.insta_sell)",
    "s_bo": "TOTAL(q.insta_sell)",
    "n_so": "COUNT(q.insta_buy)",
    "s_so": "TOTAL(q.insta_buy)",
    "n_both": f"TOTAL({_BOTH})",
    "s_both_so": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_buy END)",
    "s_both_bo": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_sell END)",
    "s_ratio": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_buy / q.insta_sell END)",
    "s_so_minv": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_buy * {_MINV} END)",
    "s_bo_minv": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_sell * {_MINV} END)",
    # squares and cross term, for the spread (standard deviation) of the margin
    "s_both_so2": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_buy * q.insta_buy END)",
    "s_both_bo2": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_sell * q.insta_sell END)",
    "s_both_sobo": f"TOTAL(CASE WHEN {_BOTH} THEN q.insta_buy * q.insta_sell END)",
    # Hypixel's weighted prices (top ~2% of each book), which one tiny token order
    # barely moves: sell_price_avg = weighted buy order, buy_price_avg = weighted sell offer.
    "n_w": f"TOTAL({_WBOTH})",
    "s_w_so": f"TOTAL(CASE WHEN {_WBOTH} THEN q.buy_price_avg END)",
    "s_w_bo": f"TOTAL(CASE WHEN {_WBOTH} THEN q.sell_price_avg END)",
    "s_w_so2": f"TOTAL(CASE WHEN {_WBOTH} THEN q.buy_price_avg * q.buy_price_avg END)",
    "s_w_bo2": f"TOTAL(CASE WHEN {_WBOTH} THEN q.sell_price_avg * q.sell_price_avg END)",
    "s_w_sobo": f"TOTAL(CASE WHEN {_WBOTH} THEN q.buy_price_avg * q.sell_price_avg END)",
    "s_bv": "TOTAL(q.buy_moving_week)",
    "s_sv": "TOTAL(q.sell_moving_week)",
}

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS avg_state (product INTEGER PRIMARY KEY, "
    + ", ".join(f"{c} REAL NOT NULL" for c in SUMS)
    + ");\n"
    "CREATE TABLE IF NOT EXISTS avg_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);\n"
)


def migrate(conn: sqlite3.Connection) -> None:
    """Older databases have avg_state without newer columns: drop it so it's rebuilt."""
    def stale() -> bool:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(avg_state)")}
        return bool(cols) and not set(SUMS) <= cols

    if not stale():
        return
    # `collect` and `serve` may start at the same moment: take the write lock and re-check.
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if stale():
            conn.execute("DROP TABLE IF EXISTS avg_state")
            conn.execute("DELETE FROM avg_meta")
            conn.execute(SCHEMA.split(";")[0])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _apply(conn: sqlite3.Connection, lo: int, hi: int, sign: int, source: str = "quotes_hot") -> None:
    """Add (sign=1) or subtract (sign=-1) rows of ``source`` with lo < ts <= hi."""
    if hi <= lo:
        return
    cols = ", ".join(SUMS)
    exprs = ", ".join(f"{sign} * {e}" for e in SUMS.values())
    updates = ", ".join(f"{c} = {c} + excluded.{c}" for c in SUMS)
    conn.execute(
        f"INSERT INTO avg_state (product, {cols}) SELECT q.product, {exprs} "
        f"FROM {source} q WHERE q.ts > ? AND q.ts <= ? GROUP BY q.product "
        f"ON CONFLICT(product) DO UPDATE SET {updates}",
        (lo, hi),
    )


def _apply_any(conn: sqlite3.Connection, lo: int, hi: int, sign: int) -> None:
    """Like _apply, wherever the rows are: still in quotes_hot or already packed."""
    from . import packed

    if hi <= lo:
        return
    packed.cache_hours(conn, lo, hi)
    _apply(conn, lo, hi, sign, "qcache")
    _apply(conn, lo, hi, sign, "quotes_hot")


def rebuild(conn: sqlite3.Connection, latest: int) -> None:
    """Recompute the window (latest - WINDOW, latest] from scratch: whole packed hours from
    their stored sums, the partial hours at both ends (and anything not packed yet) from rows."""
    from .packed import HOUR, hour_of

    lo, hi = latest - WINDOW, latest
    conn.execute("DELETE FROM avg_state")
    first = hour_of(lo) + HOUR          # first hour starting after lo
    last = hour_of(hi - HOUR + 1)        # last hour ending at or before hi
    if first > last:
        _apply_any(conn, lo, hi, 1)
        return
    cols = ", ".join(SUMS)
    updates = ", ".join(f"{c} = {c} + excluded.{c}" for c in SUMS)
    conn.execute(
        f"INSERT INTO avg_state (product, {cols}) SELECT product, {', '.join(f'SUM({c})' for c in SUMS)} "
        f"FROM hour_stats WHERE hour >= ? AND hour <= ? GROUP BY product "
        f"ON CONFLICT(product) DO UPDATE SET {updates}",
        (first, last),
    )
    _apply(conn, first - 1, last + HOUR - 1, 1, "quotes_hot")  # whole hours not packed yet
    _apply_any(conn, lo, first - 1, 1)                          # partial oldest hour
    _apply_any(conn, last + HOUR - 1, hi, 1)                    # partial newest hour


def catch_up(conn: sqlite3.Connection) -> None:
    """Move the window to end at the newest snapshot. Call inside the caller's transaction."""
    latest = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    if latest is None:
        return
    meta = dict(conn.execute("SELECT key, value FROM avg_meta").fetchall())
    last = meta.get("last_ts")
    if last is not None and latest <= last:
        return
    if last is None or latest - last >= WINDOW or latest - meta.get("built_ts", 0) >= REBUILD_EVERY:
        # First run, a day-long gap, or time for a fresh rebuild (resets float drift).
        rebuild(conn, latest)
        conn.execute("INSERT OR REPLACE INTO avg_meta VALUES ('built_ts', ?)", (latest,))
    else:
        _apply(conn, last, latest, 1)                          # new snapshots (always in quotes_hot)
        _apply_any(conn, last - WINDOW, latest - WINDOW, -1)   # snapshots that left the window
    conn.execute("INSERT OR REPLACE INTO avg_meta VALUES ('last_ts', ?)", (latest,))


def _sd(r: sqlite3.Row, k: float, n: float, pre: str = "s_both_") -> float | None:
    """Standard deviation of the per-snapshot margin m = k*sell_offer - buy_order."""
    if n < 1.5:
        return None
    mean_m = (k * r[pre + "so"] - r[pre + "bo"]) / n
    mean_m2 = (k * k * r[pre + "so2"] - 2 * k * r[pre + "sobo"] + r[pre + "bo2"]) / n
    return max(mean_m2 - mean_m * mean_m, 0.0) ** 0.5


def read(conn: sqlite3.Connection, tax_pct: float) -> dict[int, dict]:
    """product id -> 24h averages of the list's columns (None where there's no data)."""
    k = 1 - tax_pct / 100
    out = {}
    for r in conn.execute("SELECT * FROM avg_state"):
        n, nb = r["n_rows"], r["n_both"]
        def mean(s, c):
            return s / c if c > 0.5 else None
        out[r["product"]] = {
            "buy_order": mean(r["s_bo"], r["n_bo"]),
            "sell_offer": mean(r["s_so"], r["n_so"]),
            "margin": mean(k * r["s_both_so"] - r["s_both_bo"], nb),
            "margin_pct": mean((k * r["s_ratio"] - nb) * 100, nb),
            "buy_volume_week": mean(r["s_bv"], n),
            "sell_volume_week": mean(r["s_sv"], n),
            "profit_day": mean((k * r["s_so_minv"] - r["s_bo_minv"]) / 7, nb),
            "margin_sd": _sd(r, k, nb),
            # weighted-price versions, used by the expected profit and return-per-coin columns
            "w_buy_order": mean(r["s_w_bo"], r["n_w"]),
            "w_margin": mean(k * r["s_w_so"] - r["s_w_bo"], r["n_w"]),
            "w_margin_sd": _sd(r, k, r["n_w"], "s_w_"),
            "w_ratio": r["s_w_bo"] / r["s_w_so"] if r["n_w"] > 0.5 and r["s_w_so"] > 0 else None,
        }
    return out
