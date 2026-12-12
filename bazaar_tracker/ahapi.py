"""Client for the public Hypixel SkyBlock auction endpoints (no API key needed).

* ``/v2/skyblock/auctions?page=N`` : every active auction, ~1000 per page, ~46 pages.
  Hypixel refreshes this cache about once a minute (``lastUpdated``).
* ``/v2/skyblock/auctions_ended``  : auctions that ended (sold) in the last ~60 seconds.

Each item comes as ``item_bytes`` (base64 gzipped NBT). We turn it into a *key*, the
unit that prices and counts are tracked by (see :func:`item_key`).
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import nbt
from .api import BazaarAPIError, fetch_raw

AUCTIONS_URL = "https://api.hypixel.net/v2/skyblock/auctions"
ENDED_URL = "https://api.hypixel.net/v2/skyblock/auctions_ended"
ITEMS_URL = "https://api.hypixel.net/v2/resources/skyblock/items"

_COLOR = re.compile("§.")
_LVL = re.compile(r"\[Lvl (\d+)\]")


def strip_colors(s: str) -> str:
    return _COLOR.sub("", s or "")


def pet_bucket(level: int) -> str:
    if level <= 1:
        return "1"
    if level < 100:
        return "2-99"
    if level == 100:
        return "100"
    if level < 200:
        return "101-199"
    return "200"


def item_key(tag: dict) -> str | None:
    """The tracking key for one item, from its NBT ``tag``.

    * Pets: ``PET;<TYPE>;<RARITY>;<level bucket>`` with buckets 1 / 2-99 / 100 / 101-199 / 200.
    * Enchanted books holding exactly one enchantment: ``ENCHANTED_BOOK;<ENCHANT>;<LEVEL>``.
    * Everything else: the SkyBlock id, plus ``;S<n>`` for n stars and ``;R`` if recombobulated.
      Reforge, enchantments, gems etc. are ignored.
    """
    ea = tag.get("ExtraAttributes") or {}
    iid = ea.get("id")
    if not iid:
        return None
    if iid == "PET" and ea.get("petInfo"):
        try:
            p = json.loads(ea["petInfo"])
        except ValueError:
            return "PET"
        m = _LVL.search(strip_colors((tag.get("display") or {}).get("Name", "")))
        lvl = int(m.group(1)) if m else 1
        return f"PET;{p.get('type', '?')};{p.get('tier', '?')};{pet_bucket(lvl)}"
    if iid == "ENCHANTED_BOOK":
        ench = ea.get("enchantments") or {}
        if len(ench) == 1:
            (name, lvl), = ench.items()
            return f"ENCHANTED_BOOK;{name.upper()};{int(lvl)}"
        return iid
    key = iid
    stars = int(ea.get("upgrade_level") or ea.get("dungeon_item_level") or 0)
    if stars:
        key += f";S{stars}"
    if int(ea.get("rarity_upgrades") or 0) > 0:
        key += ";R"
    return key


_ROMAN = [(10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def roman(n: int) -> str:
    out = ""
    for v, s in _ROMAN:
        while n >= v:
            out += s
            n -= v
    return out or "0"


def key_name(key: str, names: dict[str, str]) -> str:
    """Human-readable name for a key, using the item-id -> name map from the items resource."""
    parts = key.split(";")
    if parts[0] == "PET" and len(parts) == 4:
        return f"{parts[1].replace('_', ' ').title()} ({parts[2].title()}, Lvl {parts[3]})"
    if parts[0] == "ENCHANTED_BOOK" and len(parts) == 3:
        return f"{parts[1].replace('_', ' ').title()} {roman(int(parts[2]))} (book)"
    name = names.get(parts[0]) or parts[0].replace("_", " ").title()
    for p in parts[1:]:
        if p.startswith("S"):
            name += " " + "✪" * min(int(p[1:]), 5) + (f"+{int(p[1:]) - 5}" if int(p[1:]) > 5 else "")
        elif p == "R":
            name += " (recomb)"
    return name


@dataclass
class Listing:
    uuid: str
    key: str
    bin: bool
    price: int      # BIN price, or current bid (starting bid if none) for bid auctions
    start: int      # unix seconds
    end: int


@dataclass
class Sale:
    uuid: str
    key: str
    ts: int
    price: int
    bin: bool


@dataclass
class Scan:
    last_updated_ms: int
    listings: list[Listing]
    bad_items: int  # items whose NBT couldn't be decoded


def _key_of(item_bytes: str) -> str | None:
    try:
        return item_key(nbt.decode_item_bytes(item_bytes))
    except nbt.NBTError:
        return None


def parse_listing(a: dict) -> Listing | None:
    key = _key_of(a.get("item_bytes", ""))
    if key is None:
        return None
    is_bin = bool(a.get("bin"))
    price = a.get("starting_bid") or 0
    if not is_bin:
        price = max(price, a.get("highest_bid_amount") or 0)
    return Listing(a["uuid"], key, is_bin, int(price), int(a["start"]) // 1000, int(a["end"]) // 1000)


def parse_sale(s: dict) -> Sale | None:
    key = _key_of(s.get("item_bytes", ""))
    if key is None:
        return None
    return Sale(s["auction_id"], key, int(s["timestamp"]) // 1000, int(s["price"]), bool(s.get("bin")))


def _page(page: int, timeout: float) -> dict:
    d = fetch_raw(f"{AUCTIONS_URL}?page={page}", timeout)
    if not d.get("success"):
        raise BazaarAPIError(f"auctions page {page}: success=false ({d.get('cause')!r})")
    return d


def fetch_scan(workers: int = 6, timeout: float = 30.0, attempts: int = 8, wait: float = 2.0) -> Scan:
    """Fetch every page of active auctions. All pages must come from the same cache update
    (same ``lastUpdated``). Pages are cached separately by Hypixel's CDN, so around a
    refresh some come back older than others: only the stale pages are fetched again
    (every ``wait`` seconds, up to ``attempts`` rounds) until they all agree."""
    first = _page(0, timeout)
    n = int(first.get("totalPages") or 1)
    with ThreadPoolExecutor(workers) as ex:
        pages = {0: first}
        pages.update(zip(range(1, n), ex.map(lambda p: _page(p, timeout), range(1, n))))
        for _ in range(attempts):
            target = max(p.get("lastUpdated") or 0 for p in pages.values())
            stale = [i for i, p in pages.items() if p.get("lastUpdated") != target]
            if not stale:
                break
            time.sleep(wait)
            pages.update(zip(stale, ex.map(lambda p: _page(p, timeout), stale)))
        else:
            raise BazaarAPIError("auction pages never agreed on one cache update")
    totals = {int(p.get("totalPages") or 1) for p in pages.values()}
    if totals != {n}:
        raise BazaarAPIError("page count changed during the scan")
    listings, bad = [], 0
    for i in range(n):
        for a in pages[i].get("auctions", []):
            li = parse_listing(a)
            if li is None:
                bad += 1
            else:
                listings.append(li)
    return Scan(int(pages[0]["lastUpdated"]), listings, bad)


def fetch_ended(timeout: float = 30.0) -> tuple[int, list[Sale]]:
    d = fetch_raw(ENDED_URL, timeout)
    if not d.get("success"):
        raise BazaarAPIError(f"auctions_ended: success=false ({d.get('cause')!r})")
    sales = [s for s in (parse_sale(x) for x in d.get("auctions", [])) if s is not None]
    return int(d["lastUpdated"]), sales


def fetch_item_names(timeout: float = 30.0) -> dict[str, str]:
    d = fetch_raw(ITEMS_URL, timeout)
    return {i["id"]: strip_colors(i.get("name", "")) for i in d.get("items", []) if i.get("id")}
