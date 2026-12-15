"""Shard fusion profit finder.

Recipe data
-----------
Neither the Hypixel API nor the NEU repo has fusion recipes, so they come from the
``fusion-data.json`` asset of the latest SkyShards-Parser release (MIT licence), which
derives every recipe from the wiki's fusion rules and checks itself against the wiki:

    recipes[output id][quantity] = [[input 1 id, input 2 id], ...]
    shards[id] = {name, family, rarity, fuse_amount, internal_id (= Bazaar product), ...}

It is downloaded with NEU's ``constants/attribute_shards.json`` (used to cross-check the
shard data and for the Pure Reptile levelling table), verified (``verify``), cached as
``fusion-data.json`` in the cache folder and refreshed once a day. A download that fails
verification is rejected and the previous cached copy stays in use.

Profit of one fusion r = (a, b -> o, n_r)
------------------------------------------
    N_r     = n_r * (1 + rho * [a or b is a Reptile family shard])   expected output
    C_r     = f_a c(a) + f_b c(b)                                       f = fuse amount
    R_r     = N_r s(o) (1 - tax)
    profit  = R_r - C_r,  profit % = 100 profit / C_r
    F_r     = min(V_sell(o) / N_r, V_buy(l) / Q_l over bought shards l)   fusions/day
    profit/day = profit * F_r

c / s / V per pricing mode are as on the crafts page (instant: insta-buy inputs, insta-sell
the output; patient: buy orders and a sell offer). A price of 0 or None means that side of
the book is empty: the shard can't be bought (or sold) there.

Multi-step: c(x) is the least fixed point of
    c(x) = min(buy(x), min over recipes r -> x of (f_a c(a) + f_b c(b)) / N_r)
found by worklist relaxation. Q_l (how many of each bought shard one final fusion uses)
solves the linear system of the chosen recipes, so cycles are handled exactly.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from .api import USER_AGENT

log = logging.getLogger("bazaar_tracker")

FUSION_URL = "https://github.com/Campionnn/SkyShards-Parser/releases/latest/download/fusion-data.json"
NEU_SHARDS_URL = ("https://raw.githubusercontent.com/NotEnoughUpdates/NotEnoughUpdates-REPO/"
                  "master/constants/attribute_shards.json")
CACHE_NAME = "fusion-data.json"
MAX_AGE = 24 * 3600
RARITIES = ["common", "uncommon", "rare", "epic", "legendary"]
# Families whose shards fuse 2 at a time (wiki, Attribute Fusion). Axolotl is listed too:
# the wiki gives Sepialot and Goldolot (Axolotl family in the data) the Amphibian family,
# and the dataset fuses them 2 at a time.
TWO_FAMILIES = {"Reptile", "Amphibian", "Elemental", "Axolotl"}
REL_TOL = 1e-9           # a fused cost must beat the current one by this much (relative)
MAX_UPDATES = 200        # per shard, in the multi-step relaxation
INF = math.inf


# ---------------------------------------------------------------- data

def families(s: str | list | None) -> set[str]:
    """'Reptile, Scaled, and Serpent Family' -> {'Reptile', 'Scaled', 'Serpent'};
    'Unknown Family' -> set(). NEU lists are taken as they are."""
    if isinstance(s, list):
        return set(s)
    s = (s or "").replace(" Family", "").strip()
    if not s or s == "Unknown":
        return set()
    return {f.strip() for f in re.split(r",\s*(?:and\s+)?|\s+and\s+", s) if f.strip()}


def verify(fusion: dict, neu: dict | None) -> tuple[list[str], list[str]]:
    """Consistency checks on a downloaded dataset: (errors, warnings). Any error rejects it."""
    errors: list[str] = []
    warnings: list[str] = []
    shards = fusion.get("shards") or {}
    recipes = fusion.get("recipes") or {}
    if not shards or not recipes:
        return ["dataset has no shards or no recipes"], []
    for sid, s in shards.items():
        name = s.get("name", sid)
        r = (s.get("rarity") or "").lower()
        if r not in RARITIES or sid[:1] != r[:1].upper():
            errors.append(f"{sid} {name}: rarity {s.get('rarity')!r} doesn't match its ID")
        fam = families(s.get("family"))
        want = 1 if name == "Chameleon" else 2 if fam & TWO_FAMILIES else 5
        if s.get("fuse_amount") != want:
            errors.append(f"{sid} {name}: fuse amount {s.get('fuse_amount')} but the family rule "
                          f"({', '.join(sorted(fam)) or 'no family'}) gives {want}")
    if neu is not None:
        by_bz = {a.get("bazaarName"): a for a in neu.get("attributes") or [] if a.get("bazaarName")}
        mine = {s.get("internal_id") for s in shards.values()}
        for sid, s in shards.items():
            a = by_bz.get(s.get("internal_id"))
            if a is None:
                warnings.append(f"{sid} {s.get('name')} ({s.get('internal_id')}) is not in NEU's shard list")
                continue
            if a.get("shardId") and a["shardId"] != sid:
                errors.append(f"{s.get('internal_id')}: ID {sid} here, {a['shardId']} in NEU")
            if (a.get("rarity") or "").lower() != (s.get("rarity") or "").lower():
                errors.append(f"{sid} {s.get('name')}: rarity {s.get('rarity')} here, {a.get('rarity')} in NEU")
            nf = families(a.get("family") or [])
            if nf and nf != families(s.get("family")):  # NEU leaves many newer shards' families empty
                warnings.append(f"{sid} {s.get('name')}: families {sorted(families(s.get('family')))} here, "
                                f"{sorted(nf)} in NEU")
        for bz, a in by_bz.items():
            if bz not in mine:
                warnings.append(f"{bz} ({a.get('shardId')} {a.get('displayName')}) is in NEU but not in the "
                                "fusion data, so no recipe uses or makes it")
    outs_per_pair: dict[tuple, set] = defaultdict(set)
    for o, by_q in recipes.items():
        if o not in shards:
            errors.append(f"recipe output {o} is not a known shard")
            continue
        for q, pairs in by_q.items():
            if q not in ("1", "2"):
                errors.append(f"recipe for {o} makes {q} shards (expected 1 or 2)")
            for pair in pairs:
                if len(pair) != 2 or any(x not in shards for x in pair):
                    errors.append(f"recipe {pair} -> {o} uses an unknown shard")
                    continue
                if o in pair:
                    errors.append(f"recipe {pair[0]} + {pair[1]} -> {o} outputs one of its inputs")
                outs_per_pair[tuple(pair)].add(o)
    for pair, outs in outs_per_pair.items():
        if len(outs) > 3:
            errors.append(f"{pair[0]} + {pair[1]} has {len(outs)} outputs (at most 3 allowed)")
    return errors[:200], warnings


def compile_data(fusion: dict, neu: dict | None) -> dict:
    """The parts the calculator needs, keyed by Bazaar product id."""
    shards = {}
    for sid, s in fusion["shards"].items():
        bz = s.get("internal_id") or f"SHARD_{s['name'].upper().replace(' ', '_')}"
        shards[bz] = {"id": sid, "name": s["name"], "rarity": s["rarity"].lower(),
                      "fuse": s["fuse_amount"], "reptile": "Reptile" in families(s.get("family"))}
    to_bz = {sid: s.get("internal_id") or f"SHARD_{s['name'].upper().replace(' ', '_')}"
             for sid, s in fusion["shards"].items()}
    recipes = []
    for o, by_q in fusion["recipes"].items():
        for q, pairs in by_q.items():
            for a, b in pairs:
                recipes.append((to_bz[a], to_bz[b], to_bz[o], int(q)))
    return {"shards": shards, "recipes": recipes, "levelling": reptile_levelling(neu)}


def reptile_levelling(neu: dict | None) -> dict:
    """Pure Reptile: the stacks key and the cumulative shards needed for levels 1..10."""
    if not neu:
        return {}
    for a in neu.get("attributes") or []:
        if (a.get("internalName") or "").startswith("ATTRIBUTE_SHARD_PURE_REPTILE"):
            per = (neu.get("attribute_levelling") or {}).get(a.get("rarity"))
            if not per:
                return {}
            cum, t = [], 0
            for x in per:
                t += x
                cum.append(t)
            return {"key": "pure_reptile", "rarity": a.get("rarity"), "thresholds": cum}
    return {}


def _fetch(url: str, timeout: float = 120.0):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


_MEM: dict[str, dict] = {}


def load(cache_dir: str | Path = ".", max_age: float = MAX_AGE, fetch=_fetch) -> dict:
    """Compiled fusion data plus {"fetched_at", "warnings", "rejected"}. Refreshed when the
    cache is older than ``max_age``; a failed or rejected download keeps the cached copy
    (retrying in an hour). With no usable cache at all the error is raised."""
    path = Path(cache_dir) / CACHE_NAME
    key = str(path)
    mem = _MEM.get(key)
    if mem and time.time() - mem["checked_at"] < max_age:
        return mem
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text())
        except ValueError:
            cached = None
    if cached and time.time() - cached.get("fetched_at", 0) < max_age:
        return _remember(key, cached)
    try:
        log.info("downloading shard fusion data (SkyShards-Parser release + NEU shard list)...")
        fusion, neu = fetch(FUSION_URL), fetch(NEU_SHARDS_URL)
        errors, _ = verify(fusion, neu)
        if errors:
            raise DatasetRejected(errors)
    except Exception as e:
        if cached:
            log.warning("fusion data refresh failed (%s); using the cached copy, retrying in an hour", e)
            d = _remember(key, cached, checked_at=time.time() - max_age + 3600)
            if isinstance(e, DatasetRejected):
                d["rejected"] = e.errors
            return d
        raise
    raw = {"fusion": fusion, "neu": neu, "fetched_at": time.time()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, separators=(",", ":")))
    os.replace(tmp, path)
    return _remember(key, raw)


class DatasetRejected(RuntimeError):
    def __init__(self, errors: list[str]):
        super().__init__(f"fusion data failed {len(errors)} check(s): " + "; ".join(errors[:5]))
        self.errors = errors


def _remember(key: str, raw: dict, checked_at: float | None = None) -> dict:
    errors, warnings = verify(raw["fusion"], raw.get("neu"))
    d = compile_data(raw["fusion"], raw.get("neu"))
    d.update(fetched_at=raw.get("fetched_at"), warnings=warnings, rejected=None, cached_errors=errors,
             checked_at=checked_at if checked_at is not None else raw.get("fetched_at", time.time()))
    _MEM[key] = d
    return d


def bazaar_warnings(data: dict, bazaar: dict) -> list[str]:
    """Shards missing on one side: in the data but not on the Bazaar, or the reverse.
    Shards the data warnings already name are left out."""
    if not bazaar:
        return []
    named = " ".join(data.get("warnings") or [])
    out = [f"{bz} ({s['id']} {s['name']}) isn't a Bazaar product, so it has no price"
           for bz, s in data["shards"].items() if bz not in bazaar and bz not in named]
    out += [f"{p} is on the Bazaar but not in the fusion data, so no recipe uses or makes it"
            for p in sorted(bazaar) if p.startswith("SHARD_") and p not in data["shards"] and p not in named]
    return out


# ---------------------------------------------------------------- prices

class Market:
    """Unit buy cost / net sell value and daily volumes of shards for one pricing mode."""

    def __init__(self, bazaar: dict[str, dict], tax_pct: float, mode: str,
                 thin: set[str] | None = None):
        self.bz, self.k = bazaar, 1 - tax_pct / 100
        self.patient = mode == "patient"
        self.thin = thin or set()

    def buy(self, x: str) -> tuple[float, float]:
        """(unit cost, units/day) or (inf, 0) if it can't be bought."""
        q = self.bz.get(x)
        if not q or x in self.thin:
            return INF, 0.0
        p = q["insta_sell"] if self.patient else q["insta_buy"]
        v = (q["sell_moving_week"] if self.patient else q["buy_moving_week"]) / 7
        return (p, v) if p else (INF, 0.0)

    def sell(self, x: str) -> tuple[float | None, float]:
        """(net unit value after tax, units/day) or (None, 0)."""
        q = self.bz.get(x)
        if not q or x in self.thin:
            return None, 0.0
        p = q["insta_buy"] if self.patient else q["insta_sell"]
        v = (q["buy_moving_week"] if self.patient else q["sell_moving_week"]) / 7
        return (p * self.k, v) if p else (None, 0.0)


def thin_shards(ratios: dict[str, float | None], cutoff: float) -> set[str]:
    """Shards whose 24h weighted bid/ask ratio is missing or below ``cutoff``."""
    return {p for p, r in ratios.items() if p.startswith("SHARD_") and (r is None or r < cutoff)}


def weighted_ratios(conn, tax_pct: float) -> dict[str, float | None]:
    """Product id -> 24h weighted buy order / weighted sell offer (as on the Bazaar page)."""
    from . import averages
    names = {r[0]: r[1] for r in conn.execute("SELECT id, product_id FROM products")}
    return {names[pid]: a["w_ratio"] for pid, a in averages.read(conn, tax_pct).items() if pid in names}


# ---------------------------------------------------------------- calculator

def out_qty(n: int, reptile: bool, rho: float) -> float:
    return n * (1 + rho) if reptile else float(n)


def _recipe_view(data: dict, rho: float):
    """Recipes as (a, b, o, n, N, f_a, f_b), skipping any with an unknown shard."""
    sh = data["shards"]
    for a, b, o, n in data["recipes"]:
        if a in sh and b in sh and o in sh:
            yield a, b, o, n, out_qty(n, sh[a]["reptile"] or sh[b]["reptile"], rho), sh[a]["fuse"], sh[b]["fuse"]


def solve_costs(recs: list[tuple], market: Market) -> tuple[dict, dict]:
    """Least-fixed-point unit costs and the recipe index chosen for each fused shard."""
    cost: dict[str, float] = {}

    def c(x):
        if x not in cost:
            cost[x] = market.buy(x)[0]
        return cost[x]

    uses: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(recs):
        uses[r[0]].append(i)
        if r[1] != r[0]:
            uses[r[1]].append(i)
    choice: dict[str, int] = {}
    updates: dict[str, int] = defaultdict(int)
    work = list(range(len(recs)))
    queued = set(work)
    while work:
        i = work.pop()
        queued.discard(i)
        a, b, o, _n, N, fa, fb = recs[i]
        cand = (fa * c(a) + fb * c(b)) / N
        if cand < c(o) * (1 - REL_TOL) and updates[o] < MAX_UPDATES:
            cost[o] = cand
            choice[o] = i
            updates[o] += 1
            for j in uses.get(o, ()):
                if j not in queued:
                    queued.add(j)
                    work.append(j)
    return cost, choice


def expand(i: int, recs: list[tuple], choice: dict) -> tuple[dict, dict]:
    """For one final fusion of recipe i: (bought shard -> amount, fused shard -> amount made).

    q(x) = d(x) + sum over fused y of q(y) * (amount of x one fusion of y's recipe uses) / N_y,
    with d = the final recipe's inputs. Solved by iteration, which converges because the
    chosen recipes only form loops that gain shards (see solve_costs)."""
    a, b, _o, _n, _N, fa, fb = recs[i]
    d: dict[str, float] = defaultdict(float)
    d[a] += fa
    d[b] += fb
    # the shards reachable through chosen recipes
    nodes, stack = set(), list(d)
    while stack:
        x = stack.pop()
        if x in nodes:
            continue
        nodes.add(x)
        if x in choice:
            r = recs[choice[x]]
            stack.extend((r[0], r[1]))
    q = dict(d)
    for _ in range(500):
        new: dict[str, float] = defaultdict(float, d)
        for y in nodes:
            if y in choice and q.get(y):
                ra, rb, _ro, _rn, rN, rfa, rfb = recs[choice[y]]
                new[ra] += q[y] * rfa / rN
                new[rb] += q[y] * rfb / rN
        done = all(abs(new[x] - q.get(x, 0.0)) <= 1e-12 * max(1.0, new[x]) for x in new)
        q = dict(new)
        if done:
            break
    leaves = {x: v for x, v in q.items() if x not in choice and v > 0}
    made = {x: v for x, v in q.items() if x in choice and v > 0}
    return leaves, made


def profitable(data: dict, bazaar: dict, *, tax_pct: float, mode: str = "instant",
               reptile_pct: float = 0.0, multi: bool = False, thin: set[str] | None = None) -> list[dict]:
    """Every fusion recipe with positive profit per fusion, best profit/day first."""
    rho = max(0.0, min(reptile_pct, 100.0)) / 100
    market = Market(bazaar, tax_pct, mode, thin)
    recs = list(_recipe_view(data, rho))
    if multi:
        cost, choice = solve_costs(recs, market)
    else:
        cost, choice = {}, {}

    def unit(x):
        if x not in cost:
            cost[x] = market.buy(x)[0]
        return cost[x]

    sell_cache: dict[str, tuple] = {}
    out = []
    for i, (a, b, o, n, N, fa, fb) in enumerate(recs):
        if o not in sell_cache:
            sell_cache[o] = market.sell(o)
        s, sv = sell_cache[o]
        if s is None:
            continue
        ca, cb = unit(a), unit(b)
        c = fa * ca + fb * cb
        if not math.isfinite(c):
            continue
        rev = N * s
        profit = rev - c
        if profit <= 0:
            continue
        if multi and (a in choice or b in choice):
            leaves, made = expand(i, recs, choice)
        else:
            leaves, made = ({a: fa + fb} if a == b else {a: fa, b: fb}), {}
        fpd = sv / N
        for l, qty in leaves.items():
            fpd = min(fpd, market.buy(l)[1] / qty)
        row = {"out": o, "a": a, "b": b, "n": n, "N": N, "fa": fa, "fb": fb,
               "ua": ca, "ub": cb, "cost": c, "revenue": rev, "profit": profit,
               "profit_pct": profit / c * 100 if c else None,
               "fpd": fpd, "profit_day": profit * fpd}
        if made:
            row["leaves"] = [[l, qty, market.buy(l)[0]] for l, qty in leaves.items()]
            row["steps"] = [[x, recs[choice[x]][0], recs[choice[x]][1], recs[choice[x]][4], qty / recs[choice[x]][4]]
                            for x, qty in made.items()]
        out.append(row)
    out.sort(key=lambda r: -r["profit_day"])
    return out


def reptile_from_profile(member: dict, levelling: dict) -> dict:
    """Pure Reptile level and chance (%) from a profile member's syphoned shards."""
    stacks = ((member.get("attributes") or {}).get("stacks") or {}).get(levelling.get("key", "pure_reptile"))
    if stacks is None:
        return {"stacks": None, "level": 0, "pct": 0.0, "exposed": "attributes" in member}
    level = sum(1 for t in levelling.get("thresholds") or [] if stacks >= t)
    return {"stacks": stacks, "level": level, "pct": 2.0 * level, "exposed": True}


# ---------------------------------------------------------------- history

def series(conn, *, out: str, n_eff: float, leaves: dict[str, float], mode: str, tax_pct: float,
           range_s: int | None = None, width: int = 1000) -> dict:
    """Profit per fusion, profit %, fusions/day and profit/day of one fixed recipe (its
    bought shards ``leaves`` and expected output ``n_eff`` of ``out``) at every past
    snapshot. Like the Bazaar graphs: raw points, or min/max buckets, or (for bucket
    sizes of an hour or more) one value per hour from hourly mean prices."""
    from . import packed, timeseries
    keys = ["profit", "profit_pct", "fpd", "profit_day"]
    empty = {"ts": [], **{k: [] for k in keys}, "mode": "raw", "bucket": timeseries.RAW_SPACING}
    latest = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    first = conn.execute("SELECT MIN(ts) FROM snapshots").fetchone()[0]
    names = [out] + [l for l in leaves if l != out]
    ids = {r[1]: r[0] for r in conn.execute(
        f"SELECT id, product_id FROM products WHERE product_id IN ({','.join('?' * len(names))})", names)}
    if latest is None or any(x not in ids for x in names):
        return empty
    t0 = max(first, latest - range_s) if range_s else first
    w = max(1, min(int(width or 1000), timeseries.MAX_WIDTH))
    size = (latest - t0) / w
    k = 1 - tax_pct / 100
    patient = mode == "patient"
    # column indexes in packed rows (ts, *COLS)
    ci = {c: j + 1 for j, c in enumerate(packed.COLS)}

    def point(rows: dict[str, tuple]):
        """rows: product -> (bo, so, bv, sv); returns the four metrics or None."""
        bo, so, bv, sv = rows[out]
        s = so if patient else bo
        svol = (bv if patient else sv)
        if not s or svol is None:
            return None
        c = 0.0
        fpd = svol / 7 / n_eff
        for l, qty in leaves.items():
            lbo, lso, lbv, lsv = rows[l]
            p = lbo if patient else lso
            v = lsv if patient else lbv
            if not p or v is None:
                return None
            c += qty * p
            fpd = min(fpd, v / 7 / qty)
        profit = n_eff * s * k - c
        return profit, profit / c * 100 if c else None, fpd, profit * fpd

    if size < packed.HOUR:
        cols: dict[str, dict[int, tuple]] = {}
        for x in names:
            cols[x] = {r[0]: (r[ci["insta_sell"]], r[ci["insta_buy"]], r[ci["buy_moving_week"]],
                              r[ci["sell_moving_week"]])
                       for r in packed.product_rows(conn, ids[x], t0 - 1, latest)}
        ts_all = sorted(set.intersection(*(set(v) for v in cols.values())))
        pts = {"ts": [], **{k_: [] for k_ in keys}}
        for t in ts_all:
            m = point({x: cols[x][t] for x in names})
            pts["ts"].append(t)
            for k_, v in zip(keys, m or (None,) * 4):
                pts[k_].append(v)
        if len(pts["ts"]) <= w:
            return {**pts, "mode": "raw", "bucket": timeseries.RAW_SPACING}
        return {**_bucket(pts, keys, t0, size), "mode": "bucket", "bucket": size}
    # hourly means
    per = -(-int(size) // packed.HOUR)
    h0 = packed.hour_of(t0)
    means = {x: _hour_means(conn, ids[x], h0, latest) for x in names}
    hours = sorted(set.intersection(*(set(v) for v in means.values())))
    pts = {"ts": [], **{k_: [] for k_ in keys}}
    for h in hours:
        m = point({x: means[x][h] for x in names})
        pts["ts"].append(h)
        for k_, v in zip(keys, m or (None,) * 4):
            pts[k_].append(v)
    return {**_bucket(pts, keys, h0, per * packed.HOUR), "mode": "hour", "bucket": per * packed.HOUR}


def _hour_means(conn, pid: int, h0: int, latest: int) -> dict[int, tuple]:
    """hour -> mean (buy order, sell offer, insta-buys/week, insta-sells/week) of one product."""
    from . import packed
    out = {}
    for r in conn.execute("SELECT hour, n_rows, n_bo, s_bo, n_so, s_so, s_bv, s_sv FROM hour_stats "
                          "WHERE product = ? AND hour >= ? ORDER BY hour", (pid, h0)):
        h, n, nbo, sbo, nso, sso, sbv, ssv = r
        out[h] = (sbo / nbo if nbo else None, sso / nso if nso else None,
                  sbv / n if n else None, ssv / n if n else None)
    done = max(out) + packed.HOUR if out else h0
    if done <= latest:
        ci = {c: j + 1 for j, c in enumerate(packed.COLS)}
        by_h: dict[int, list] = defaultdict(list)
        for row in packed.product_rows(conn, pid, done - 1, latest):
            by_h[packed.hour_of(row[0])].append(row)
        for h, rows in by_h.items():
            def mean(col):
                v = [r[ci[col]] for r in rows if r[ci[col]] is not None]
                return sum(v) / len(v) if v else None
            out[h] = (mean("insta_sell"), mean("insta_buy"), mean("buy_moving_week"), mean("sell_moving_week"))
    return out


def _bucket(pts: dict, keys: list[str], t0: int, size: float) -> dict:
    """Min (key) and max (key_hi) of each series per bucket of ``size`` seconds from t0."""
    out: dict[str, list] = {"ts": [], "n": [], **{k: [] for k in keys}, **{k + "_hi": [] for k in keys}}
    cur = None
    for i, t in enumerate(pts["ts"]):
        b = int((t - t0) // size)
        if b != cur:
            cur = b
            out["ts"].append(t)
            out["n"].append(0)
            for k in keys:
                out[k].append(None)
                out[k + "_hi"].append(None)
        out["n"][-1] += 1
        for k in keys:
            v = pts[k][i]
            if v is None:
                continue
            if out[k][-1] is None or v < out[k][-1]:
                out[k][-1] = v
            if out[k + "_hi"][-1] is None or v > out[k + "_hi"][-1]:
                out[k + "_hi"][-1] = v
    return out


# ---------------------------------------------------------------- cross-check

COFLNET_URL = "https://sky.coflnet.com/api/flip/fusion"


def coflnet_check(data: dict, flips: list[dict]) -> tuple[int, list[str]]:
    """Compare Coflnet's single-step fusion flips (a separate tool) with the recipe data.
    Each flip is {"inputs": {product: count}, "output": product, "outputCount": n, ...}.
    Returns (flips that match a recipe exactly, problems)."""
    sh = data["shards"]
    by_pair: dict[tuple, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for a, b, o, n in data["recipes"]:
        by_pair[tuple(sorted((a, b)))][o].add(n)
    ok, problems = 0, []
    for f in flips:
        ins = {k: v for k, v in (f.get("inputs") or {}).items()}
        out, n = f.get("output"), f.get("outputCount")
        label = " + ".join(f"{v}x {k}" for k, v in ins.items()) + f" -> {n}x {out}"
        if len(ins) == 1:
            (a, cnt), = ins.items()
            pair, want = (a, a), {a: 2 * sh.get(a, {}).get("fuse", 0)}
        elif len(ins) == 2:
            pair, want = tuple(sorted(ins)), {k: sh.get(k, {}).get("fuse") for k in ins}
        else:
            problems.append(f"{label}: unexpected number of inputs")
            continue
        unknown = [x for x in list(pair) + [out] if x not in sh]
        if unknown:
            problems.append(f"{label}: {', '.join(unknown)} not in the fusion data")
            continue
        outs = by_pair.get(pair, {})
        if out not in outs:
            problems.append(f"{label}: the fusion data has no recipe {pair[0]} + {pair[1]} -> {out}"
                            + (f" (it lists {', '.join(sorted(outs))})" if outs else ""))
        elif n not in outs[out]:
            problems.append(f"{label}: the fusion data makes {sorted(outs[out])} of {out}, not {n}")
        elif any(ins[k] != want[k] for k in ins):
            problems.append(f"{label}: fuse amounts in the data are "
                            + ", ".join(f"{k} {want[k]}" for k in ins))
        else:
            ok += 1
    return ok, problems
