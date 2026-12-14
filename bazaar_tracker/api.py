"""Thin client for the public Hypixel SkyBlock Bazaar endpoint (no API key needed)."""

from __future__ import annotations

import gzip
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

BAZAAR_URL = "https://api.hypixel.net/v2/skyblock/bazaar"
USER_AGENT = "bazaar-tracker/0.1 (+python urllib)"


class BazaarAPIError(RuntimeError):
    pass


@dataclass
class Quote:
    """One product's state at one moment.

    Hypixel's naming is confusing, so we translate it here:
      * ``buy_summary``  = open *sell offers*; its lowest price is what you pay to insta-buy.
      * ``sell_summary`` = open *buy orders*; its highest price is what you get to insta-sell.
      * ``quick_status.buyPrice/sellPrice`` are Hypixel's weighted averages of the top ~2%
        of those books, which smooths out single tiny orders.
    """

    product_id: str
    insta_buy: float | None       # lowest sell offer (top of buy_summary)
    insta_sell: float | None      # highest buy order (top of sell_summary)
    buy_price_avg: float | None   # quick_status.buyPrice
    sell_price_avg: float | None  # quick_status.sellPrice
    buy_volume: int               # items listed in sell offers
    sell_volume: int              # items wanted by buy orders
    buy_orders: int
    sell_orders: int
    buy_moving_week: int          # items insta-bought over the last 7 days
    sell_moving_week: int         # items insta-sold over the last 7 days


@dataclass
class Snapshot:
    last_updated_ms: int
    fetched_at: float
    quotes: list[Quote]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def parse(payload: dict[str, Any], fetched_at: float | None = None) -> Snapshot:
    if not payload.get("success"):
        raise BazaarAPIError(f"API returned success=false: {payload.get('cause')!r}")
    quotes: list[Quote] = []
    for pid, p in payload.get("products", {}).items():
        qs = p.get("quick_status") or {}
        buys = p.get("buy_summary") or []
        sells = p.get("sell_summary") or []
        quotes.append(
            Quote(
                product_id=pid,
                insta_buy=_num(buys[0]["pricePerUnit"]) if buys else None,
                insta_sell=_num(sells[0]["pricePerUnit"]) if sells else None,
                buy_price_avg=_num(qs.get("buyPrice")),
                sell_price_avg=_num(qs.get("sellPrice")),
                buy_volume=int(qs.get("buyVolume") or 0),
                sell_volume=int(qs.get("sellVolume") or 0),
                buy_orders=int(qs.get("buyOrders") or 0),
                sell_orders=int(qs.get("sellOrders") or 0),
                buy_moving_week=int(qs.get("buyMovingWeek") or 0),
                sell_moving_week=int(qs.get("sellMovingWeek") or 0),
            )
        )
    return Snapshot(
        last_updated_ms=int(payload["lastUpdated"]),
        fetched_at=fetched_at if fetched_at is not None else time.time(),
        quotes=quotes,
    )


def fetch_conditional(
    url: str = BAZAAR_URL, timeout: float = 30.0, if_modified_since: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """GET ``url`` as JSON. With ``if_modified_since`` (a ``Last-Modified`` value from an
    earlier response) the server answers 304 when nothing changed: then the payload is None
    and nothing is downloaded. Returns (payload or None, this response's Last-Modified)."""
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            last_modified = resp.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, e.headers.get("Last-Modified") or if_modified_since
        raise BazaarAPIError(f"HTTP {e.code} from {url}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise BazaarAPIError(f"Network error fetching {url}: {e}") from e
    try:
        return json.loads(body), last_modified
    except ValueError as e:
        raise BazaarAPIError(f"bad JSON from {url}") from e


def fetch_raw(url: str = BAZAAR_URL, timeout: float = 30.0) -> dict[str, Any]:
    return fetch_conditional(url, timeout)[0]


def fetch(
    url: str = BAZAAR_URL, retries: int = 3, timeout: float = 30.0, if_modified_since: str | None = None
) -> tuple[Snapshot | None, str | None]:
    """Fetch and parse a snapshot, retrying with exponential backoff.
    Returns (snapshot, Last-Modified); the snapshot is None if the server said 304."""
    delay = 2.0
    for attempt in range(retries + 1):
        try:
            payload, lm = fetch_conditional(url, timeout, if_modified_since)
            if payload is None:
                return None, lm
            return parse(payload, fetched_at=time.time()), lm
        except BazaarAPIError:
            if attempt == retries:
                raise
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")
