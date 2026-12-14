"""Per-product timeseries of the best buy order and sell offer, plus derived metrics.

Terms, from a flipper's point of view:
  * buy order  = highest open buy order  (what you'd bid to buy;  stored as ``insta_sell``)
  * sell offer = lowest open sell offer  (what you'd ask to sell; stored as ``insta_buy``)
  * margin     = sell offer * (1 - tax) - buy order
  * margin %   = margin / buy order * 100
  * volume     = items insta-bought and insta-sold over the last 7 days (Hypixel's moving week)
  * profit/day = margin * min(insta-buys/week, insta-sells/week) / 7
    A rough ceiling: it assumes you could fill every trade on the slower side at today's margin.
  * time before undercut / overbid = expected seconds a best sell offer / buy order stays
    best before a better price appears (see topbook.py). The product list uses the last
    24 hours; the graph uses a rolling 1-hour window.
"""

from __future__ import annotations

import sqlite3

from . import averages, packed, topbook

DEFAULT_TAX_PCT = 1.25
LIST_WINDOW = 24 * 3600   # product list: time at top over the last 24 hours
CHART_WINDOW = packed.ROLL_WINDOW  # graph: rolling 1-hour window

FIELDS = [
    "ts", "buy_order", "sell_offer", "margin", "margin_pct",
    "buy_volume_week", "sell_volume_week", "profit_day",
    "sell_undercut_s", "buy_overbid_s",
]


def metrics(
    buy_order: float | None,
    sell_offer: float | None,
    buy_volume_week: int | None,
    sell_volume_week: int | None,
    tax_pct: float = DEFAULT_TAX_PCT,
) -> dict[str, float | None]:
    margin = margin_pct = profit_day = None
    if buy_order is not None and sell_offer is not None:
        margin = sell_offer * (1 - tax_pct / 100) - buy_order
        margin_pct = margin / buy_order * 100
        if buy_volume_week is not None and sell_volume_week is not None:
            profit_day = margin * min(buy_volume_week, sell_volume_week) / 7
    return {"margin": margin, "margin_pct": margin_pct, "profit_day": profit_day}


def _point(r: sqlite3.Row, tax_pct: float) -> dict:
    m = metrics(r["insta_sell"], r["insta_buy"], r["buy_moving_week"], r["sell_moving_week"], tax_pct)
    return {
        "ts": r["ts"],
        "buy_order": r["insta_sell"],
        "sell_offer": r["insta_buy"],
        "margin": m["margin"],
        "margin_pct": m["margin_pct"],
        "buy_volume_week": r["buy_moving_week"],
        "sell_volume_week": r["sell_moving_week"],
        "profit_day": m["profit_day"],
    }


MAX_WIDTH = 4000          # most buckets a graph request may ask for
RAW_SPACING = 20          # seconds between snapshots (reported as the bucket size of raw data)
SERIES = ["buy_order", "sell_offer", "margin", "margin_pct", "buy_volume_week",
          "sell_volume_week", "profit_day", "sell_undercut_s", "buy_overbid_s"]


def _raw_points(conn, product: int, lo: int, hi: int, tax_pct: float) -> dict[str, list]:
    """Every snapshot of one product with lo < ts <= hi, as columns of FIELDS
    (rolling time at top included, computed over the points given)."""
    out: dict[str, list] = {f: [] for f in FIELDS}
    names = ("ts",) + packed.COLS
    for row in packed.product_rows(conn, product, lo, hi):
        for k, v in _point(dict(zip(names, row)), tax_pct).items():
            out[k].append(v)
    out["sell_undercut_s"] = topbook.rolling(out["ts"], out["sell_offer"], "sell", CHART_WINDOW)
    out["buy_overbid_s"] = topbook.rolling(out["ts"], out["buy_order"], "buy", CHART_WINDOW)
    return out


def _bucket(points: dict[str, list], t0: int, size: float) -> dict[str, list]:
    """Group points into buckets of ``size`` seconds from t0: per bucket the first point's
    ts and, per series, the min (``key``) and max (``key_hi``) of its values."""
    out: dict[str, list] = {"ts": [], "n": []}
    for k in SERIES:
        out[k], out[k + "_hi"] = [], []
    cur = None
    for i, t in enumerate(points["ts"]):
        b = int((t - t0) // size)
        if b != cur:
            cur = b
            out["ts"].append(t)
            out["n"].append(0)
            for k in SERIES:
                out[k].append(None)
                out[k + "_hi"].append(None)
        out["n"][-1] += 1
        for k in SERIES:
            v = points[k][i]
            if v is None:
                continue
            lo, hi = out[k][-1], out[k + "_hi"][-1]
            if lo is None or v < lo:
                out[k][-1] = v
            if hi is None or v > hi:
                out[k + "_hi"][-1] = v
    return out


_ENV = {"buy_order": "bo", "sell_offer": "so", "buy_volume_week": "bv", "sell_volume_week": "sv",
        "sell_undercut_s": "su", "buy_overbid_s": "bob"}


def _hour_rows(conn, product: int, h0: int, latest: int, tax_pct: float) -> list[dict]:
    """One summary per hour from h0: min/max of the envelope series and the hourly mean of
    margin, margin % and profit/day. Packed hours come from hour_stats; hours still in
    quotes_hot are summarised from their rows the same way."""
    k = 1 - tax_pct / 100
    out = []
    for r in conn.execute("SELECT * FROM hour_stats WHERE product = ? AND hour >= ? ORDER BY hour", (product, h0)):
        out.append(_hour_summary(r["hour"], r, {e: (r[e + "_min"], r[e + "_max"]) for e in _ENV.values()}, k))
    done = out[-1]["ts"] + packed.HOUR if out else h0
    if done <= latest:
        rows = packed.product_rows(conn, product, done - packed.HOUR, latest)
        by_hour: dict[int, list] = {}
        for row in rows:
            by_hour.setdefault(packed.hour_of(row[0]), []).append(row)
        for h in sorted(by_hour):
            if h < done:
                continue
            sums = _sums_py(by_hour[h])
            env = packed.envelope(by_hour.get(h - packed.HOUR, []), by_hour[h])
            out.append(_hour_summary(h, sums, {e: (env[e + "_min"], env[e + "_max"]) for e in _ENV.values()}, k))
    return out


def _sums_py(rows: list[tuple]) -> dict[str, float]:
    """The averages sums needed for the hourly means, from rows (ts, *packed.COLS)."""
    i = {c: j + 1 for j, c in enumerate(packed.COLS)}
    s = {"n_both": 0.0, "s_both_so": 0.0, "s_both_bo": 0.0, "s_ratio": 0.0, "s_so_minv": 0.0, "s_bo_minv": 0.0}
    for r in rows:
        so, bo = r[i["insta_buy"]], r[i["insta_sell"]]
        if so is None or bo is None:
            continue
        minv = min(r[i["buy_moving_week"]], r[i["sell_moving_week"]])
        s["n_both"] += 1
        s["s_both_so"] += so
        s["s_both_bo"] += bo
        s["s_ratio"] += so / bo
        s["s_so_minv"] += so * minv
        s["s_bo_minv"] += bo * minv
    return s


def _hour_summary(hour: int, sums, env: dict[str, tuple], k: float) -> dict:
    n = sums["n_both"]
    mean = lambda x: x / n if n > 0.5 else None
    d = {"ts": hour,
         "margin": mean(k * sums["s_both_so"] - sums["s_both_bo"]),
         "margin_pct": mean((k * sums["s_ratio"] - n) * 100),
         "profit_day": mean((k * sums["s_so_minv"] - sums["s_bo_minv"]) / 7)}
    for key, e in _ENV.items():
        d[key], d[key + "_hi"] = env[e]
    for key in ("margin", "margin_pct", "profit_day"):
        d[key + "_hi"] = d[key]
    return d


def product_series(
    conn: sqlite3.Connection, product_id: str, since: int = 0, tax_pct: float = DEFAULT_TAX_PCT,
    range_s: int | None = None, width: int | None = None,
) -> dict:
    """Timeseries for one product as columns: {"ts": [...], "buy_order": [...], ...}.

    With ``since``: every snapshot with ts > since (for appending to a graph).
    Otherwise the last ``range_s`` seconds (default: everything) in at most ``width``
    buckets. If one bucket would hold more than one snapshot the result is bucketed:
    each key holds the bucket minimum and ``key_hi`` the maximum, and ``mode`` says
    whether buckets were built from snapshots ("bucket") or from hourly summaries
    ("hour", where margin, margin % and profit/day are hourly means)."""
    pid = conn.execute("SELECT id FROM products WHERE product_id = ?", (product_id,)).fetchone()
    latest = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    empty = {f: [] for f in FIELDS}
    if pid is None or latest is None:
        return {**empty, "mode": "raw", "bucket": RAW_SPACING}
    pid = pid[0]
    if since:
        pts = _raw_points(conn, pid, since - CHART_WINDOW, latest, tax_pct)
        keep = next((i for i, t in enumerate(pts["ts"]) if t > since), len(pts["ts"]))
        return {**{k: v[keep:] for k, v in pts.items()}, "mode": "raw", "bucket": RAW_SPACING}
    first = conn.execute("SELECT MIN(ts) FROM snapshots").fetchone()[0]
    t0 = max(first, latest - range_s) if range_s else first
    w = max(1, min(int(width or 1000), MAX_WIDTH))
    size = (latest - t0) / w
    if size < packed.HOUR:
        pts = _raw_points(conn, pid, t0 - CHART_WINDOW, latest, tax_pct)
        keep = next((i for i, t in enumerate(pts["ts"]) if t >= t0), len(pts["ts"]))
        pts = {k: v[keep:] for k, v in pts.items()}
        if len(pts["ts"]) <= w:
            return {**pts, "mode": "raw", "bucket": RAW_SPACING}
        return {**_bucket(pts, t0, size), "mode": "bucket", "bucket": size}
    per = -(-int(size) // packed.HOUR)  # whole hours per bucket
    h0 = packed.hour_of(t0)
    hours = _hour_rows(conn, pid, h0, latest, tax_pct)
    out: dict[str, list] = {"ts": []}
    for k in SERIES:
        out[k], out[k + "_hi"] = [], []
    cur = None
    for h in hours:
        b = (h["ts"] - h0) // (per * packed.HOUR)
        if b != cur:
            cur = b
            out["ts"].append(h["ts"])
            for k in SERIES:
                out[k].append(None)
                out[k + "_hi"].append(None)
        for k in SERIES:
            lo, hi = h[k], h[k + "_hi"]
            if lo is not None and (out[k][-1] is None or lo < out[k][-1]):
                out[k][-1] = lo
            if hi is not None and (out[k + "_hi"][-1] is None or hi > out[k + "_hi"][-1]):
                out[k + "_hi"][-1] = hi
    return {**out, "mode": "hour", "bucket": per * packed.HOUR}


def latest(conn: sqlite3.Connection, tax_pct: float = DEFAULT_TAX_PCT) -> tuple[int | None, list[dict]]:
    """Every product's metrics at the newest snapshot: (ts, [{"product": ..., **point}, ...])."""
    ts = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    if ts is None:
        return None, []
    rows = conn.execute(
        """SELECT p.product_id, q.* FROM quotes_hot q JOIN products p ON p.id = q.product
           WHERE q.ts = ? ORDER BY p.product_id""",
        (ts,),
    )
    stats = topbook.window_stats(conn, ts, LIST_WINDOW)
    avgs = averages.read(conn, tax_pct)
    out = []
    for r in rows:
        d = {"product": r["product_id"], **_point(r, tax_pct)}
        for k, v in avgs.get(r["product"], {}).items():
            d["avg_" + k] = v
        for side, key in (("sell", "sell_undercut"), ("buy", "buy_overbid")):
            st = stats.get((r["product"], side), {"exposure": 0, "events": 0})
            d[key + "_s"] = topbook.expected_seconds(st["exposure"], st["events"])
            d[key + "_events"] = st["events"]
            d[key + "_exposure_s"] = st["exposure"]
            # undercut / overbid rate per second (None if never at the top)
            d[side + "_beaten_rate"] = st["events"] / st["exposure"] if st["exposure"] else None
        out.append(d)
    return ts, out
