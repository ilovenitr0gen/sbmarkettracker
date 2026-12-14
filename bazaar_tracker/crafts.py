"""Craft and forge profit calculator.

For a recipe r making n copies of item o from q_j of each ingredient j:

    profit per craft  pi = n * sell(o) - sum_j q_j * c(j)
    crafts per day       = min( vol_sell(o) / n , min over bought items l of vol_l / Q_l )
    profit per day       = pi * crafts per day
    (forge only) profit per hour of forge time = pi / (duration / 3600)

where Q_l is how many of bought item l one craft uses in the end (after expanding any
ingredients that are themselves crafted, in multi-level mode).

Prices ("instant" / "patient"):
    Bazaar ingredient   lowest sell offer (insta-buy)    / highest buy order
    Bazaar output       highest buy order * (1 - tax)    / lowest sell offer * (1 - tax)
    AH ingredient       lowest BIN (both modes)
    AH output           value V after AH fees (both modes), V = min(24h median sale, 2nd-lowest BIN)
An ingredient sold on both markets is bought on the cheaper one. Volumes per day:
instant buy = insta-buys/day, buy order = insta-sells/day, instant sell = insta-sells/day,
sell offer = insta-buys/day; AH = sales/day.

Multi-level: c(i) is the least fixed point of
    c(i) = min( buy(i), min over unlocked crafting recipes r -> i of  sum_j q_rj c(j) / n_r )
found by repeated relaxation (Bellman-Ford style). Every cost is positive, so it converges.
"""

from __future__ import annotations

import math

from . import player
from .ahstats import net_after_fees

RARITIES = ["COMMON", "UNCOMMON", "RARE", "EPIC", "LEGENDARY", "MYTHIC"]
COINS = "SKYBLOCK_COIN"
INF = math.inf


def bazaar_id(neu_id: str, items: dict) -> str:
    if items.get(neu_id, {}).get("kind") == "book":
        name, _, lvl = neu_id.partition(";")
        return f"ENCHANTMENT_{name}_{lvl}"
    return neu_id.replace("-", ":")


def ah_key(neu_id: str, items: dict) -> str:
    kind = items.get(neu_id, {}).get("kind")
    if kind == "pet" and ";" in neu_id:
        t, _, r = neu_id.partition(";")
        if r.isdigit() and int(r) < len(RARITIES):
            return f"PET;{t};{RARITIES[int(r)]};1"
    if kind == "book" and ";" in neu_id:
        name, _, lvl = neu_id.partition(";")
        return f"ENCHANTED_BOOK;{name};{lvl}"
    return neu_id


class Market:
    """Unit buy cost and sell value of NEU item ids under one pricing mode."""

    def __init__(self, items: dict, bazaar: dict[str, dict], ah: dict[str, dict],
                 tax_pct: float, mode: str):
        self.items, self.bz, self.ah = items, bazaar, ah
        self.tax = tax_pct / 100
        self.patient = mode == "patient"

    def buy(self, i: str) -> tuple[float, float, str | None]:
        """(unit cost, units/day obtainable, market) or (inf, 0, None) if it can't be bought."""
        if i == COINS:
            return 1.0, INF, "coins"
        best = (INF, 0.0, None)
        q = self.bz.get(bazaar_id(i, self.items))
        if q:
            p = q["insta_sell"] if self.patient else q["insta_buy"]
            v = (q["sell_moving_week"] if self.patient else q["buy_moving_week"]) / 7
            if p:
                best = (p, v, "bazaar")
        a = self.ah.get(ah_key(i, self.items))
        if a and a.get("lowest_bin") and a["lowest_bin"] < best[0]:
            best = (float(a["lowest_bin"]), a["sales_day"], "ah")
        return best

    def sell(self, o: str) -> tuple[float | None, float, str | None]:
        """(net unit value, units/day sellable, market) or (None, 0, None)."""
        q = self.bz.get(bazaar_id(o, self.items))
        if q:
            p = q["insta_buy"] if self.patient else q["insta_sell"]
            v = (q["buy_moving_week"] if self.patient else q["sell_moving_week"]) / 7
            return (p * (1 - self.tax) if p else None), v, "bazaar"
        a = self.ah.get(ah_key(o, self.items))
        if a and a.get("value"):
            return net_after_fees(a["value"]), a["sales_day"], "ah"
        return None, 0.0, None


def _status(recipes, state, colls):
    out = []
    for r in recipes:
        out.append(player.check(r["req"], state, colls))
    return out


def solve_costs(recipes: list[dict], usable: list[int], market: Market, max_rounds: int = 60):
    """Least-fixed-point unit costs. Returns (cost, choice) where choice[i] is the index of
    the recipe used to make i (absent = bought)."""
    cost: dict[str, float] = {}

    def c(i):
        if i not in cost:
            cost[i] = market.buy(i)[0]
        return cost[i]

    choice: dict[str, int] = {}
    for _ in range(max_rounds):
        changed = False
        for idx in usable:
            r = recipes[idx]
            cand = sum(q * c(j) for j, q in r["inputs"].items()) / r["count"]
            o = r["output"]
            if cand < c(o) * (1 - 1e-9):
                cost[o] = cand
                choice[o] = idx
                changed = True
        if not changed:
            break
    return cost, choice


def _expand(i: str, qty: float, choice: dict, recipes: list[dict], leaves: dict, crafted: dict,
            used: set, path: frozenset) -> None:
    idx = choice.get(i)
    if idx is None or i in path:
        leaves[i] = leaves.get(i, 0.0) + qty
        return
    r = recipes[idx]
    crafted[i] = crafted.get(i, 0.0) + qty
    used.add(idx)
    for j, q in r["inputs"].items():
        _expand(j, qty * q / r["count"], choice, recipes, leaves, crafted, used, path | {i})


def profitable(data: dict, bazaar: dict, ah: dict, *, tax_pct: float, mode: str = "instant",
               multi: bool = False, kind: str = "craft", state: dict | None = None,
               colls: dict | None = None) -> list[dict]:
    """Every recipe of ``kind`` ("craft" or "forge") with positive profit per craft."""
    items, recipes = data["items"], data["recipes"]
    colls = colls or {}
    market = Market(items, bazaar, ah, tax_pct, mode)
    status = _status(recipes, state, colls)
    usable_sub = [i for i, r in enumerate(recipes)
                  if r["kind"] == "craft" and status[i][0] != player.LOCKED]
    if multi:
        cost, choice = solve_costs(recipes, usable_sub, market)
    else:
        cost, choice = {}, {}

    def unit(i):
        if i not in cost:
            cost[i] = market.buy(i)[0]
        return cost[i]

    name = lambda i: items.get(i, {}).get("name") or i.replace("_", " ").title()
    out = []
    for idx, r in enumerate(recipes):
        if r["kind"] != kind or status[idx][0] == player.LOCKED:
            continue
        o, n = r["output"], r["count"]
        sell_v, sell_vol, sell_mkt = market.sell(o)
        if sell_v is None:
            continue
        ing_cost = sum(q * unit(j) for j, q in r["inputs"].items())
        if not math.isfinite(ing_cost):
            continue
        pi = n * sell_v - ing_cost
        if pi <= 0:
            continue
        leaves, crafted, used = {}, {}, set()
        for j, q in r["inputs"].items():
            _expand(j, q, choice, recipes, leaves, crafted, used, frozenset({o}))
        crafts_day = sell_vol / n
        for l, qty in leaves.items():
            v = market.buy(l)[1]
            crafts_day = min(crafts_day, v / qty if qty else INF)
        st, why = status[idx]
        if st == player.UNLOCKED and any(status[u][0] == player.UNVERIFIED for u in used):
            st = player.UNVERIFIED
            why = why + [w for u in used for w in status[u][1]]
        row = {
            "output": o, "name": name(o), "market": sell_mkt, "count": n,
            "cost": ing_cost, "revenue": n * sell_v, "profit": pi,
            "profit_pct": pi / ing_cost * 100 if ing_cost else None,
            "crafts_day": crafts_day if math.isfinite(crafts_day) else None,
            "profit_day": pi * crafts_day if math.isfinite(crafts_day) else None,
            "status": st, "why": why,
            "ingredients": [
                {"id": j, "name": name(j), "qty": q, "unit": unit(j),
                 "market": "crafted" if j in choice else market.buy(j)[2]}
                for j, q in r["inputs"].items()
            ],
            "crafted": [{"id": i, "name": name(i), "qty": q} for i, q in crafted.items()],
        }
        if kind == "forge":
            row["duration"] = r.get("duration")
            row["profit_h"] = pi / (r["duration"] / 3600) if r.get("duration") else None
        out.append(row)
    out.sort(key=lambda d: -(d["profit_day"] or 0))
    return out


def bazaar_prices(conn) -> dict[str, dict]:
    """Latest Bazaar snapshot as {product id: quote fields} from the Bazaar database."""
    ts = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    if ts is None:
        return {}
    return {
        r["product_id"]: {
            "insta_buy": r["insta_buy"], "insta_sell": r["insta_sell"],
            "buy_moving_week": r["buy_moving_week"] or 0, "sell_moving_week": r["sell_moving_week"] or 0,
        }
        for r in conn.execute(
            """SELECT p.product_id, q.insta_buy, q.insta_sell, q.buy_moving_week, q.sell_moving_week
               FROM quotes_hot q JOIN products p ON p.id = q.product WHERE q.ts = ?""", (ts,))
    }
