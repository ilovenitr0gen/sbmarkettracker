"""Recipe data from the community NotEnoughUpdates item repository (the Hypixel API has
no recipes). The repo is downloaded as a zip on first use, boiled down to the parts we
need, and cached as JSON next to the database; it is refreshed once a day."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
import urllib.request
import zipfile
from pathlib import Path

from .api import USER_AGENT

log = logging.getLogger("bazaar_tracker")

REPO_ZIP = "https://github.com/NotEnoughUpdates/NotEnoughUpdates-REPO/archive/refs/heads/master.zip"
CACHE_NAME = "neu-recipes.json"
MAX_AGE = 24 * 3600
_GRID = re.compile(r"^[ABC][123]$")
_COLOR = re.compile("§.")
_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
SLAYER_REQ = {"ZOMBIE": "zombie", "SPIDER": "spider", "WOLF": "wolf", "EMAN": "enderman",
              "ENDERMAN": "enderman", "BLAZE": "blaze", "VAMPIRE": "vampire"}
SLAYER_NAMES = {"zombie": "zombie", "revenant": "zombie", "spider": "spider", "tarantula": "spider",
                "wolf": "wolf", "sven": "wolf", "enderman": "enderman", "voidgloom": "enderman",
                "blaze": "blaze", "inferno": "blaze", "vampire": "vampire", "riftstalker": "vampire"}


def roman_to_int(s: str) -> int | None:
    if not s or any(c not in _ROMAN for c in s):
        return None
    total = 0
    for a, b in zip(s, s[1:] + " "):
        v = _ROMAN[a]
        total += -v if b != " " and _ROMAN[b] > v else v
    return total


def parse_requirements(crafttext: str, slayer_req: str | None = None) -> list[list]:
    """Turn NEU's ``crafttext`` ("Requires: Cocoa Beans IV", "Requires: Gemstone X & HotM 5")
    into a list of requirements:
      ["hotm", tier] | ["slayer", boss, level] | ["coll", collection name, tier] | ["other", text]
    """
    out: list[list] = []
    text = (crafttext or "").strip()
    text = re.sub(r"^requires:?\s*", "", text, flags=re.I)
    for part in filter(None, (p.strip() for p in text.split("&"))) if text else []:
        m = re.fullmatch(r"(?:HotM|Heart of the Mountain(?: Tier)?)\s*(\d+)?", part, re.I)
        if m:
            out.append(["hotm", int(m.group(1) or 1)])
            continue
        m = re.fullmatch(r"(\w+) Slayer (\d+|[IVX]+)", part)
        if m and m.group(1).lower() in SLAYER_NAMES:
            lvl = int(m.group(2)) if m.group(2).isdigit() else roman_to_int(m.group(2))
            out.append(["slayer", SLAYER_NAMES[m.group(1).lower()], lvl])
            continue
        m = re.fullmatch(r"(.+?) ([IVXLC]+)", part)
        if m and roman_to_int(m.group(2)):
            out.append(["coll", m.group(1), roman_to_int(m.group(2))])
            continue
        out.append(["other", part])
    if slayer_req and not any(r[0] == "slayer" for r in out):
        m = re.fullmatch(r"([A-Z]+)_(\d+)", slayer_req)
        if m and m.group(1) in SLAYER_REQ:
            out.append(["slayer", SLAYER_REQ[m.group(1)], int(m.group(2))])
    return out


def _ingredient(s: str) -> tuple[str, float] | None:
    if not s:
        return None
    iid, _, q = s.rpartition(":")
    if not iid:
        return s, 1.0
    try:
        return iid, float(q)
    except ValueError:
        return s, 1.0


def _grid_inputs(r: dict) -> dict[str, float]:
    inputs: dict[str, float] = {}
    for k, v in r.items():
        if _GRID.match(k) and isinstance(v, str):
            ing = _ingredient(v)
            if ing:
                inputs[ing[0]] = inputs.get(ing[0], 0) + ing[1]
    return inputs


def distill(zf: zipfile.ZipFile) -> dict:
    """Extract items, recipes and the level tables we need from the NEU repo zip."""
    items: dict[str, dict] = {}
    recipes: list[dict] = []
    seen: set = set()
    leveling = {}
    for info in zf.infolist():
        name = info.filename
        if name.endswith("constants/leveling.json"):
            lv = json.loads(zf.read(info))
            leveling = {"HOTM": lv.get("HOTM"), "slayer_xp": lv.get("slayer_xp")}
            continue
        if "/items/" not in name or not name.endswith(".json"):
            continue
        try:
            d = json.loads(zf.read(info))
        except ValueError:
            continue
        iid = d.get("internalname")
        if not iid:
            continue
        disp = _COLOR.sub("", d.get("displayname", ""))
        kind = "pet" if "[Lvl" in disp else "book" if d.get("itemid") == "minecraft:enchanted_book" and ";" in iid else "item"
        items[iid] = {"name": disp.replace("[Lvl {LVL}] ", ""), "kind": kind}
        req = parse_requirements(d.get("crafttext", ""), d.get("slayer_req"))
        cands = []
        if isinstance(d.get("recipe"), dict):
            cands.append(("craft", d["recipe"].get("count", 1), _grid_inputs(d["recipe"]), None, iid))
        for r in d.get("recipes") or []:
            if r.get("type") == "crafting":
                cands.append(("craft", r.get("count", 1), _grid_inputs(r), None, r.get("overrideOutputId") or iid))
            elif r.get("type") == "forge":
                ins = dict(i for i in map(_ingredient, r.get("inputs") or []) if i)
                cands.append(("forge", r.get("count", 1), ins, r.get("duration"), r.get("overrideOutputId") or iid))
        for kind_, count, ins, dur, out in cands:
            if not ins:
                continue
            sig = (kind_, out, float(count or 1), tuple(sorted(ins.items())))
            if sig in seen:
                continue
            seen.add(sig)
            recipes.append({"kind": kind_, "output": out, "count": float(count or 1), "inputs": ins,
                            "duration": dur, "req": req})
    return {"items": items, "recipes": recipes, "leveling": leveling, "fetched_at": time.time()}


def download(url: str = REPO_ZIP, timeout: float = 120.0) -> zipfile.ZipFile:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return zipfile.ZipFile(io.BytesIO(resp.read()))


_MEM: dict[str, dict] = {}


def load(cache_dir: str | Path = ".", max_age: float = MAX_AGE, url: str = REPO_ZIP) -> dict:
    """Cached recipe data, refreshed when older than ``max_age``. If the download fails a
    stale cache is used; with no cache at all the error is raised."""
    path = Path(cache_dir) / CACHE_NAME
    mem = _MEM.get(str(path))
    if mem and time.time() - mem.get("fetched_at", 0) < max_age:
        return mem
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text())
        except ValueError:
            cached = None
    if cached and time.time() - cached.get("fetched_at", 0) < max_age:
        _MEM[str(path)] = cached
        return cached
    try:
        log.info("downloading recipe data from the NotEnoughUpdates repo...")
        data = distill(download(url))
    except Exception as e:  # network or zip errors: fall back to the old copy
        if cached:
            log.warning("recipe refresh failed (%s); using cached copy, retrying in an hour", e)
            _MEM[str(path)] = {**cached, "fetched_at": time.time() - max_age + 3600}
            return cached
        raise
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, path)
    _MEM[str(path)] = data
    log.info("recipe data: %d items, %d recipes", len(data["items"]), len(data["recipes"]))
    return data
