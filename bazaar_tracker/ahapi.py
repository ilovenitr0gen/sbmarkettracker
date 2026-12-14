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
from dataclasses import dataclass, field

from . import nbt
from .api import BazaarAPIError, fetch_conditional, fetch_raw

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
    # page number -> Last-Modified of the copy used, for conditional requests next time
    last_modified: dict[int, str] = field(default_factory=dict)
    # auction uuid -> key (None = undecodable) for every listing in this scan
    keys: dict[str, str | None] = field(default_factory=dict)


def _key_of(item_bytes: str) -> str | None:
    try:
        return item_key(nbt.decode_item_bytes(item_bytes))
    except nbt.NBTError:
        return None


def _cached_key(uuid: str, item_bytes: str, cache: dict[str, str | None] | None) -> str | None:
    """An auction's item never changes, so its key is decoded once per uuid."""
    if cache is not None and uuid in cache:
        return cache[uuid]
    return _key_of(item_bytes)


def parse_listing(a: dict, cache: dict[str, str | None] | None = None) -> Listing | None:
    key = _cached_key(a.get("uuid", ""), a.get("item_bytes", ""), cache)
    if key is None:
        return None
    is_bin = bool(a.get("bin"))
    price = a.get("starting_bid") or 0
    if not is_bin:
        price = max(price, a.get("highest_bid_amount") or 0)
    return Listing(a["uuid"], key, is_bin, int(price), int(a["start"]) // 1000, int(a["end"]) // 1000)


def parse_sale(s: dict, cache: dict[str, str | None] | None = None) -> Sale | None:
    key = _cached_key(s.get("auction_id", ""), s.get("item_bytes", ""), cache)
    if key is None:
        return None
    return Sale(s["auction_id"], key, int(s["timestamp"]) // 1000, int(s["price"]), bool(s.get("bin")))


def _page(page: int, timeout: float, if_modified_since: str | None = None) -> tuple[dict | None, str | None]:
    """One page, or (None, Last-Modified) if it hasn't changed since ``if_modified_since``."""
    d, lm = fetch_conditional(f"{AUCTIONS_URL}?page={page}", timeout, if_modified_since)
    if d is not None and not d.get("success"):
        raise BazaarAPIError(f"auctions page {page}: success=false ({d.get('cause')!r})")
    return d, lm


def fetch_scan(workers: int = 6, timeout: float = 30.0, attempts: int = 8, wait: float = 2.0,
               prev: Scan | None = None) -> Scan | None:
    """Fetch every page of active auctions. All pages must come from the same cache update
    (same ``lastUpdated``). Pages are cached separately by Hypixel's CDN, so around a
    refresh some come back older than others: only the stale pages are fetched again
    (every ``wait`` seconds, up to ``attempts`` rounds) until they all agree.

    With ``prev`` (the previous scan) requests are conditional: if page 0 is unchanged
    (304, or the same ``lastUpdated``) None is returned without fetching the other pages,
    an unchanged page costs a 304 instead of a download, and items of auctions already in
    ``prev`` aren't decoded again."""
    old_lm = prev.last_modified if prev else {}
    first, lm0 = _page(0, timeout, old_lm.get(0))
    if first is None or (prev and int(first.get("lastUpdated") or 0) == prev.last_updated_ms):
        return None
    n = int(first.get("totalPages") or 1)
    pages: dict[int, dict] = {0: first}
    lms: dict[int, str | None] = {0: lm0}

    def get(i):
        return i, _page(i, timeout, lms.get(i) or old_lm.get(i))

    def merge(results):
        for i, (d, lm) in results:
            lms[i] = lm
            if d is not None:  # None = 304: still the copy we already have (or had last scan)
                pages[i] = d

    with ThreadPoolExecutor(workers) as ex:
        merge(ex.map(get, range(1, n)))
        for _ in range(attempts):
            target = max(p.get("lastUpdated") or 0 for p in pages.values())
            stale = [i for i in range(n) if i not in pages or pages[i].get("lastUpdated") != target]
            if not stale:
                break
            time.sleep(wait)
            merge(ex.map(get, stale))
        else:
            raise BazaarAPIError("auction pages never agreed on one cache update")
    totals = {int(p.get("totalPages") or 1) for p in pages.values()}
    if totals != {n}:
        raise BazaarAPIError("page count changed during the scan")
    cache = prev.keys if prev else None
    listings, bad, keys = [], 0, {}
    for i in range(n):
        for a in pages[i].get("auctions", []):
            li = parse_listing(a, cache)
            keys[a.get("uuid", "")] = li.key if li else None
            if li is None:
                bad += 1
            else:
                listings.append(li)
    return Scan(int(pages[0]["lastUpdated"]), listings, bad,
                {i: lm for i, lm in lms.items() if lm}, keys)


def fetch_ended(timeout: float = 30.0, if_modified_since: str | None = None,
                cache: dict[str, str | None] | None = None) -> tuple[int | None, list[Sale], str | None]:
    """Recently ended auctions: (lastUpdated or None if unchanged (304), sales, Last-Modified)."""
    d, lm = fetch_conditional(ENDED_URL, timeout, if_modified_since)
    if d is None:
        return None, [], lm
    if not d.get("success"):
        raise BazaarAPIError(f"auctions_ended: success=false ({d.get('cause')!r})")
    sales = [s for s in (parse_sale(x, cache) for x in d.get("auctions", [])) if s is not None]
    return int(d["lastUpdated"]), sales, lm


def fetch_item_names(timeout: float = 30.0) -> dict[str, str]:
    d = fetch_raw(ITEMS_URL, timeout)
    return {i["id"]: strip_colors(i.get("name", "")) for i in d.get("items", []) if i.get("id")}
