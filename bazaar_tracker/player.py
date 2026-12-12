"""A player's recipe unlocks, from the Hypixel SkyBlock profiles endpoint (needs an API key).

Supported requirement types: collection tiers, slayer levels and Heart of the Mountain tier.
Anything else (museum, boss collections, skills, ...) is reported as unverifiable.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .api import USER_AGENT, BazaarAPIError, fetch_raw

PROFILES_URL = "https://api.hypixel.net/v2/skyblock/profiles"
COLLECTIONS_URL = "https://api.hypixel.net/v2/resources/skyblock/collections"
MOJANG_URLS = [
    "https://api.minecraftservices.com/minecraft/profile/lookup/name/{}",
    "https://api.mojang.com/users/profiles/minecraft/{}",
]

UNLOCKED, LOCKED, UNVERIFIED = "unlocked", "locked", "unverified"


class PlayerError(RuntimeError):
    pass


def _get_json(url: str, headers: dict | None = None, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
        return json.loads(body) if body.strip() else None
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        raise PlayerError(f"HTTP {e.code} from {url.split('?')[0]}: {body.get('cause') or body.get('errorMessage') or ''}".strip()) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PlayerError(f"network error: {e}") from e
    except ValueError as e:
        raise PlayerError(f"bad JSON from {url.split('?')[0]}") from e


def uuid_for(username: str) -> tuple[str, str]:
    """(uuid without dashes, correctly-cased name) for a Minecraft username."""
    if not re.fullmatch(r"\w{1,16}", username or ""):
        raise PlayerError("not a valid Minecraft username")
    last = None
    for tmpl in MOJANG_URLS:
        try:
            d = _get_json(tmpl.format(urllib.parse.quote(username)))
            if d and d.get("id"):
                return d["id"].replace("-", ""), d.get("name", username)
            raise PlayerError(f"no Minecraft account named {username!r}")
        except PlayerError as e:
            if "HTTP 404" in str(e) or "no Minecraft account" in str(e):
                raise PlayerError(f"no Minecraft account named {username!r}") from e
            last = e
    raise PlayerError(f"couldn't look up {username!r}: {last}")


def fetch_profiles(uuid: str, api_key: str) -> list[dict]:
    if not api_key:
        raise PlayerError("no Hypixel API key configured (set HYPIXEL_API_KEY or use --api-key-file)")
    d = _get_json(f"{PROFILES_URL}?uuid={uuid}", {"API-Key": api_key})
    if not d.get("success"):
        raise PlayerError(f"Hypixel API: {d.get('cause')}")
    return d.get("profiles") or []


def collection_tiers(timeout: float = 20.0) -> dict[str, dict]:
    """Collection display name -> {"id": item id, "tiers": [amount for tier 1, 2, ...]}."""
    try:
        d = fetch_raw(COLLECTIONS_URL, timeout)
    except BazaarAPIError as e:
        raise PlayerError(str(e)) from e
    out = {}
    for cat in (d.get("collections") or {}).values():
        for iid, c in (cat.get("items") or {}).items():
            out[c["name"]] = {"id": iid, "tiers": [t["amountRequired"] for t in c.get("tiers", [])]}
    return out


def _level(xp: float, thresholds: list[float]) -> int:
    """Number of thresholds reached. For HotM the first threshold (0 xp) is tier 1."""
    return sum(1 for t in thresholds if xp >= t) if thresholds else 0


def unlock_state(profile: dict, uuid: str, colls: dict[str, dict], leveling: dict) -> dict:
    """What we can tell about one profile's unlocks."""
    members = profile.get("members") or {}
    me = members.get(uuid) or {}
    # Collections are shared by a co-op: sum every member's count.
    counts: dict[str, int] = {}
    api_on = False
    for m in members.values():
        c = m.get("collection")
        if isinstance(c, dict):
            api_on = True
            for k, v in c.items():
                counts[k] = counts.get(k, 0) + int(v or 0)
    coll_tier: dict[str, int] = {}
    for name, c in colls.items():
        n = counts.get(c["id"], 0)
        coll_tier[c["id"]] = sum(1 for t in c["tiers"] if n >= t)
    # Tiers the game has recorded as unlocked, e.g. "WHEAT_5" (also covers the API being off).
    for m in members.values():
        for s in ((m.get("player_data") or {}).get("unlocked_coll_tiers") or []):
            iid, _, t = s.rpartition("_")
            if t.isdigit():
                api_on = True
                coll_tier[iid] = max(coll_tier.get(iid, 0), int(t))
    slayer = {}
    for boss, b in ((me.get("slayer") or {}).get("slayer_bosses") or {}).items():
        slayer[boss] = _level(b.get("xp", 0), (leveling.get("slayer_xp") or {}).get(boss, []))
    hotm_xp = (me.get("mining_core") or {}).get("experience")
    hotm = _level(hotm_xp, leveling.get("HOTM") or []) if hotm_xp is not None else None
    return {"collections_api": api_on, "coll_tier": coll_tier, "slayer": slayer, "hotm": hotm}


def check(req: list[list], state: dict | None, colls: dict[str, dict]) -> tuple[str, list[str]]:
    """Status of one recipe's requirements for a player: (status, reasons it isn't unlocked)."""
    if state is None:
        return UNLOCKED, []
    status, why = UNLOCKED, []
    for r in req:
        if r[0] == "coll":
            c = colls.get(r[1])
            if c is None or not state["collections_api"]:
                status = LOCKED if status == LOCKED else UNVERIFIED
                why.append(f"{r[1]} {r[2]} (can't check)")
            elif state["coll_tier"].get(c["id"], 0) < r[2]:
                status = LOCKED
                why.append(f"{r[1]} collection {r[2]}")
        elif r[0] == "slayer":
            if state["slayer"].get(r[1], 0) < r[2]:
                status = LOCKED
                why.append(f"{r[1].title()} Slayer {r[2]}")
        elif r[0] == "hotm":
            if state["hotm"] is None:
                status = LOCKED if status == LOCKED else UNVERIFIED
                why.append(f"HotM {r[1]} (can't check)")
            elif state["hotm"] < r[1]:
                status = LOCKED
                why.append(f"HotM {r[1]}")
        else:
            status = LOCKED if status == LOCKED else UNVERIFIED
            why.append(f"{r[1]} (can't check)")
    return status, why


class PlayerCache:
    """Caches username lookups and profile fetches (Hypixel rate-limits keys)."""

    def __init__(self, api_key: str | None, ttl: float = 300.0):
        self.api_key = api_key or ""
        self.ttl = ttl
        self._cache: dict[str, tuple[float, object]] = {}

    def _get(self, k, fn):
        hit = self._cache.get(k)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        v = fn()
        self._cache[k] = (time.time(), v)
        return v

    def profiles(self, username: str) -> tuple[str, str, list[dict]]:
        uuid, name = self._get(("uuid", username.lower()), lambda: uuid_for(username))
        profs = self._get(("prof", uuid), lambda: fetch_profiles(uuid, self.api_key))
        return uuid, name, profs

    def collections(self) -> dict[str, dict]:
        return self._get(("colls",), collection_tiers)
