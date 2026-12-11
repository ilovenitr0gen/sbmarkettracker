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


def fetch_raw(url: str = BAZAAR_URL, timeout: float = 30.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as e:
        raise BazaarAPIError(f"HTTP {e.code} from {url}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise BazaarAPIError(f"Network error fetching {url}: {e}") from e
    return json.loads(body)


def fetch(url: str = BAZAAR_URL, retries: int = 3, timeout: float = 30.0) -> Snapshot:
    """Fetch and parse a snapshot, retrying with exponential backoff."""
    delay = 2.0
    for attempt in range(retries + 1):
        try:
            return parse(fetch_raw(url, timeout), fetched_at=time.time())
        except BazaarAPIError:
            if attempt == retries:
                raise
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")
