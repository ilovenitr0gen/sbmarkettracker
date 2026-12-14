"""Read-side calculations for the auction house page.

Rates are per hour of *observed* time: periods where the collector wasn't running (scans
more than ``GAP_SECONDS`` apart) are left out of both the counts and the hours.
"""

from __future__ import annotations

import sqlite3
from statistics import median

from .ahdb import GAP_SECONDS, SOLD, UNSOLD, uuid_str

WINDOW = 24 * 3600
BUCKET = 3600


def net_after_fees(v: float) -> float:
    """Coins you keep from selling at ``v`` on the AH: BIN listing fee (1% under 10M, 2% under
    100M, 2.5% from 100M) and the collection tax (1% above 1M, never taking you below 1M).
    Duration fees are ignored."""
    rate = 0.01 if v < 10_000_000 else 0.02 if v < 100_000_000 else 0.025
    claim = min(0.01 * v, v - 1_000_000) if v > 1_000_000 else 0.0
    return v - rate * v - claim


def _scan_times(conn: sqlite3.Connection, t0: int, t1: int) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT ts FROM scans WHERE ts BETWEEN ? AND ? ORDER BY ts", (t0 - GAP_SECONDS, t1))]


def covered_intervals(conn: sqlite3.Connection, t0: int, t1: int) -> list[tuple[int, int]]:
    """Merged [a, b] intervals inside [t0, t1] during which the collector was running."""
    ts = _scan_times(conn, t0, t1)
    out: list[list[int]] = []
    for a, b in zip(ts, ts[1:]):
        if b - a > GAP_SECONDS:
            continue
        a, b = max(a, t0), min(b, t1)
        if b <= a:
            continue
        if out and out[-1][1] >= a:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def covered_seconds(intervals, t0: int, t1: int) -> int:
    return sum(max(0, min(b, t1) - max(a, t0)) for a, b in intervals)


def gaps(conn: sqlite3.Connection, t0: int, t1: int) -> list[tuple[int, int]]:
    ts = _scan_times(conn, t0, t1)
    return [(a, b) for a, b in zip(ts, ts[1:]) if b - a > GAP_SECONDS]


def latest_ts(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MAX(ts) FROM scans").fetchone()[0]


def _group(rows) -> dict[int, list]:
    out: dict[int, list] = {}
    for k, v in rows:
        out.setdefault(k, []).append(v)
    return out


def window_stats(conn: sqlite3.Connection, now: int, window: int = WINDOW) -> tuple[float, dict[int, dict]]:
    """Per-key activity over (now - window, now]. Returns (observed hours, {key id: stats})."""
    t0 = now - window
    hours = covered_seconds(covered_intervals(conn, t0, now), t0, now) / 3600
    prices = _group(conn.execute("SELECT key, price FROM sales WHERE ts > ?", (t0,)))
    new = dict(conn.execute(
        "SELECT key, COUNT(*) FROM listings WHERE first_seen > ? AND start >= first_seen - ? GROUP BY key",
        (t0, GAP_SECONDS)))
    unsold = dict(conn.execute(
        f"SELECT key, COUNT(*) FROM listings WHERE closed > ? AND outcome = {UNSOLD} GROUP BY key", (t0,)))
    tts = _group(conn.execute(
        "SELECT s.key, s.ts - l.start FROM sales s JOIN listings l ON l.uuid = s.uuid WHERE s.ts > ?", (t0,)))
    out: dict[int, dict] = {}
    for k in set(prices) | set(new) | set(unsold):
        p = prices.get(k, [])
        sold, uns = len(p), unsold.get(k, 0)
        out[k] = {
            "median_sale": median(p) if p else None,
            "sales": sold,
            "new": new.get(k, 0),
            "unsold": uns,
            "sales_h": sold / hours if hours else None,
            "new_h": new.get(k, 0) / hours if hours else None,
            "unsold_h": uns / hours if hours else None,
            "sell_through": sold / (sold + uns) if sold + uns else None,
            "median_tts": median(tts[k]) if tts.get(k) else None,
        }
    return hours, out


def value(lowest_other_bin: float | None, median_sale: float | None) -> tuple[float | None, str | None]:
    """Reference value V = min(24h median sale, lowest BIN of the other listings).
    Undefined (None) when the key has no sales in the window, so a lone overpriced
    listing can't set the value."""
    if median_sale is None:
        return None, None
    cands = [(v, s) for v, s in ((median_sale, "median"), (lowest_other_bin, "bin")) if v is not None]
    if not cands:
        return None, None
    return min(cands)


def latest(conn: sqlite3.Connection) -> tuple[int | None, float, list[dict]]:
    """The AH list: one row per key currently listed or sold in the last 24h."""
    now = latest_ts(conn)
    if now is None:
        return None, 0.0, []
    hours, stats = window_stats(conn, now)
    rows = conn.execute(
        """SELECT k.id, k.key, k.name, s.lowest_bin, s.second_bin, s.n_listings, s.n_bin
           FROM keys k LEFT JOIN agg_state s ON s.key = k.id""")
    out = []
    for r in rows:
        st = stats.get(r["id"])
        if not r["n_listings"] and not st:
            continue
        st = st or {}
        v, src = value(r["second_bin"], st.get("median_sale"))
        out.append({
            "key": r["key"], "name": r["name"],
            "lowest_bin": r["lowest_bin"], "second_bin": r["second_bin"],
            "listings": r["n_listings"] or 0, "bin_listings": r["n_bin"] or 0,
            "value": v, "value_src": src,
            **{k: st.get(k) for k in ("median_sale", "sales", "sales_h", "new_h", "unsold_h",
                                      "sell_through", "median_tts")},
        })
    return now, hours, out


def series(conn: sqlite3.Connection, key: str, range_s: int | None = None) -> dict:
    """Charts for one key: step series (lowest / 2nd-lowest BIN, listing count) and hourly
    buckets (median sale price, sales/h, new listings/h, unsold removals/h), over the last
    ``range_s`` seconds (default: everything stored)."""
    kid = conn.execute("SELECT id FROM keys WHERE key = ?", (key,)).fetchone()
    now = latest_ts(conn)
    if kid is None or now is None:
        return {"steps": {}, "hourly": {}, "gaps": []}
    kid = kid[0]
    first = conn.execute("SELECT MIN(ts) FROM scans").fetchone()[0]
    if range_s:
        first = max(first, now - range_s)
    steps = {"ts": [], "lowest_bin": [], "second_bin": [], "listings": []}
    # the value in force at the start of the range, then every change after it
    before = conn.execute("SELECT * FROM agg WHERE key = ? AND ts < ? ORDER BY ts DESC LIMIT 1", (kid, first)).fetchone()
    rows = ([before] if before else []) + conn.execute(
        "SELECT * FROM agg WHERE key = ? AND ts >= ? ORDER BY ts", (kid, first)).fetchall()
    for r in rows:
        steps["ts"].append(max(r["ts"], first))
        steps["lowest_bin"].append(r["lowest_bin"])
        steps["second_bin"].append(r["second_bin"])
        steps["listings"].append(r["n_listings"])

    b0 = first - first % BUCKET
    nb = (now - b0) // BUCKET + 1
    cov = covered_intervals(conn, b0, now)
    sales = _group((int((t - b0) // BUCKET), p) for t, p in conn.execute(
        "SELECT ts, price FROM sales WHERE key = ? AND ts >= ?", (kid, b0)))
    new = _group((int((t - b0) // BUCKET), 1) for (t,) in conn.execute(
        "SELECT first_seen FROM listings WHERE key = ? AND first_seen >= ? AND start >= first_seen - ?",
        (kid, b0, GAP_SECONDS)))
    uns = _group((int((t - b0) // BUCKET), 1) for (t,) in conn.execute(
        f"SELECT closed FROM listings WHERE key = ? AND closed >= ? AND outcome = {UNSOLD}", (kid, b0)))
    hourly = {"ts": [], "median_sale": [], "sales_h": [], "new_h": [], "unsold_h": []}
    for i in range(nb):
        a = b0 + i * BUCKET
        h = covered_seconds(cov, a, a + BUCKET) / 3600
        hourly["ts"].append(a)
        p = sales.get(i, [])
        hourly["median_sale"].append(median(p) if p else None)
        for name, d in (("sales_h", sales), ("new_h", new), ("unsold_h", uns)):
            hourly[name].append(len(d.get(i, ())) / h if h >= 0.05 else None)
    return {"steps": steps, "hourly": hourly, "gaps": gaps(conn, first, now), "now": now, "first": first}


def underpriced(conn: sqlite3.Connection) -> tuple[int | None, list[dict]]:
    """Every active BIN listing priced below its key's value after fees (profit > 0).
    The page filters these by minimum profit, profit % and sales/day."""
    now = latest_ts(conn)
    if now is None:
        return None, []
    _, stats = window_stats(conn, now)
    by_key = _group(((r[0]), (r[1], r[2])) for r in conn.execute(
        "SELECT key, price, uuid FROM listings WHERE closed IS NULL AND bin = 1"))
    names = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, key, name FROM keys")}
    out = []
    for k, ls in by_key.items():
        st = stats.get(k, {})
        med = st.get("median_sale")
        if med is None:
            continue
        ls.sort()
        for i, (price, uuid) in enumerate(ls[:2]):
            other = ls[1][0] if i == 0 and len(ls) > 1 else (ls[0][0] if i == 1 else None)
            v, src = value(other, med)
            profit = net_after_fees(v) - price
            if profit <= 0:
                continue
            out.append({
                "uuid": uuid_str(uuid), "key": names[k][0], "name": names[k][1], "price": price,
                "value": v, "value_src": src, "median_sale": med, "next_bin": other,
                "profit": profit, "profit_pct": profit / price * 100 if price else None,
                "sales_day": st["sales_h"] * 24 if st.get("sales_h") is not None else None,
            })
    out.sort(key=lambda d: -d["profit"])
    return now, out


def market_prices(conn: sqlite3.Connection) -> dict[str, dict]:
    """For the craft calculator: per key, lowest BIN (buying), V (selling) and sales/day."""
    now = latest_ts(conn)
    if now is None:
        return {}
    _, stats = window_stats(conn, now)
    out = {}
    for r in conn.execute(
        "SELECT k.id, k.key, s.lowest_bin, s.second_bin FROM keys k JOIN agg_state s ON s.key = k.id"):
        st = stats.get(r["id"], {})
        v, _ = value(r["second_bin"], st.get("median_sale"))
        out[r["key"]] = {
            "lowest_bin": r["lowest_bin"], "value": v,
            "sales_day": st["sales_h"] * 24 if st.get("sales_h") is not None else 0.0,
        }
    return out
