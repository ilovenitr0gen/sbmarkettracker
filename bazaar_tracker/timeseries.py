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

from . import averages, topbook

DEFAULT_TAX_PCT = 1.25
LIST_WINDOW = 24 * 3600   # product list: time at top over the last 24 hours
CHART_WINDOW = 3600       # graph: rolling 1-hour window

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


def product_series(
    conn: sqlite3.Connection, product_id: str, since: int = 0, tax_pct: float = DEFAULT_TAX_PCT
) -> dict[str, list]:
    """Timeseries for one product as columns: {"ts": [...], "buy_order": [...], ...}.
    Only points with ts > ``since`` are returned, so callers can fetch just new data
    (the hour before ``since`` is still read so the rolling window is complete)."""
    rows = conn.execute(
        """SELECT q.* FROM quotes q JOIN products p ON p.id = q.product
           WHERE p.product_id = ? AND q.ts > ? ORDER BY q.ts""",
        (product_id, since - CHART_WINDOW if since else 0),
    )
    out: dict[str, list] = {f: [] for f in FIELDS}
    for r in rows:
        for k, v in _point(r, tax_pct).items():
            out[k].append(v)
    out["sell_undercut_s"] = topbook.rolling(out["ts"], out["sell_offer"], "sell", CHART_WINDOW)
    out["buy_overbid_s"] = topbook.rolling(out["ts"], out["buy_order"], "buy", CHART_WINDOW)
    keep = next((i for i, t in enumerate(out["ts"]) if t > since), len(out["ts"]))
    return {k: v[keep:] for k, v in out.items()}


def latest(conn: sqlite3.Connection, tax_pct: float = DEFAULT_TAX_PCT) -> tuple[int | None, list[dict]]:
    """Every product's metrics at the newest snapshot: (ts, [{"product": ..., **point}, ...])."""
    ts = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    if ts is None:
        return None, []
    rows = conn.execute(
        """SELECT p.product_id, q.* FROM quotes q JOIN products p ON p.id = q.product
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
