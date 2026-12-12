"""Auction house polling loop: every cache update (~60 s), fetch the sales that just
ended, then a full scan of active auctions, and store both."""

from __future__ import annotations

import logging
import signal
import sqlite3
import time

from . import ahapi, ahdb
from .api import BazaarAPIError

log = logging.getLogger("bazaar_tracker")

UPDATE_SECONDS = 60.0
AFTER_UPDATE = 3.0
RETRY_SECONDS = 3.0
SLOW_RETRY_SECONDS = 15.0
NAMES_EVERY = 24 * 3600


class Collector:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.names: dict[str, str] = {}
        self.names_at = float("-inf")

    def refresh_names(self) -> None:
        if time.monotonic() - self.names_at < NAMES_EVERY:
            return
        try:
            self.names = ahapi.fetch_item_names()
            ahdb.rename_keys(self.conn, self.names)
            self.names_at = time.monotonic()
        except BazaarAPIError as e:
            log.warning("item names fetch failed: %s", e)

    def once(self) -> tuple[bool, int]:
        """One cycle. Returns (stored a new scan?, the scan's lastUpdated in ms)."""
        self.refresh_names()
        _, sales = ahapi.fetch_ended()
        n_sales = ahdb.store_sales(self.conn, sales, self.names)
        t0 = time.monotonic()
        scan = ahapi.fetch_scan()
        stored = ahdb.store_scan(self.conn, scan, names=self.names)
        log.log(
            logging.INFO if stored else logging.DEBUG,
            "%s AH scan %s: %d listings, %d new sales, %d undecodable (%.1fs)",
            "stored" if stored else "no new",
            time.strftime("%H:%M:%S", time.localtime(scan.last_updated_ms / 1000)),
            len(scan.listings), n_sales, scan.bad_items, time.monotonic() - t0,
        )
        return stored, scan.last_updated_ms


def run(conn: sqlite3.Connection, retain_days: float = 7.0, maintenance_every: float = 3600.0) -> None:
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True
        log.info("stopping...")

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    c = Collector(conn)
    last_maint = float("-inf")
    misses = 0
    while not stop:
        try:
            stored, lu = c.once()
            if stored:
                misses = 0
                due = lu / 1000 + UPDATE_SECONDS + AFTER_UPDATE - time.time()
                wait = min(max(due, RETRY_SECONDS), UPDATE_SECONDS + AFTER_UPDATE)
            else:
                misses += 1
                wait = RETRY_SECONDS if misses <= 10 else SLOW_RETRY_SECONDS
        except BazaarAPIError as e:
            log.warning("AH fetch failed: %s", e)
            wait = SLOW_RETRY_SECONDS
        if time.monotonic() - last_maint >= maintenance_every:
            d = ahdb.prune(conn, retain_days)
            if d:
                log.info("pruned %d old AH rows", d)
            last_maint = time.monotonic()
        until = time.monotonic() + wait
        while not stop and time.monotonic() < until:
            time.sleep(min(0.25, max(0.0, until - time.monotonic())))
