"""Polling loop: fetch -> store -> periodically prune old data."""

from __future__ import annotations

import logging
import signal
import sqlite3
import time

from . import api, db

log = logging.getLogger("bazaar_tracker")


# Hypixel publishes a new Bazaar snapshot about every 20 seconds. Rather than a fixed
# timer (which drifts against their clock and eventually skips an update), each poll
# is timed to land shortly after the next expected update, and retried quickly if
# that update hasn't appeared yet.
UPDATE_SECONDS = 20.0
AFTER_UPDATE = 2.0     # ask this long after the expected update time
RETRY_SECONDS = 2.0    # retry delay when the update hasn't appeared yet
SLOW_RETRY_SECONDS = 10.0


def collect_once(
    conn: sqlite3.Connection, url: str = api.BAZAAR_URL, if_modified_since: str | None = None
) -> tuple[bool, api.Snapshot | None, str | None]:
    """Fetch and store one snapshot. Pass the previous response's Last-Modified so an
    unchanged snapshot costs a 304 instead of a download.
    Returns (stored?, snapshot or None if unchanged, Last-Modified)."""
    snap, lm = api.fetch(url, if_modified_since=if_modified_since)
    if snap is None:
        log.debug("no new snapshot (304)")
        return False, None, lm
    stored = db.store_snapshot(conn, snap)
    log.log(
        logging.INFO if stored else logging.DEBUG,
        "%s snapshot %s (%d products)",
        "stored" if stored else "no new",
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap.last_updated_ms / 1000)),
        len(snap.quotes),
    )
    return stored, snap, lm


def next_wait(snap: api.Snapshot, interval: float, now: float) -> float:
    """Seconds to sleep after storing ``snap`` so the next poll lands just after the
    next update. Clamped so a skewed local clock can't make us poll too fast or too slow."""
    due = snap.last_updated_ms / 1000 + interval + AFTER_UPDATE - now
    return min(max(due, RETRY_SECONDS), interval + AFTER_UPDATE)


def run(
    conn: sqlite3.Connection,
    interval: float = UPDATE_SECONDS,
    retain_days: float | None = None,
    maintenance_every: float = 3600.0,
    url: str = api.BAZAAR_URL,
) -> None:
    """Poll forever (until Ctrl+C / SIGTERM)."""
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True
        log.info("stopping...")

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    last_maint = float("-inf")
    misses = 0
    last_modified = None
    while not stop:
        try:
            stored, snap, last_modified = collect_once(conn, url, last_modified)
            if stored:
                misses = 0
                wait = next_wait(snap, interval, time.time())
            else:
                misses += 1
                wait = RETRY_SECONDS if misses <= 10 else SLOW_RETRY_SECONDS
        except api.BazaarAPIError as e:
            log.warning("fetch failed: %s", e)
            wait = SLOW_RETRY_SECONDS
        if retain_days is not None and time.monotonic() - last_maint >= maintenance_every:
            d = db.prune(conn, retain_days)
            if d:
                log.info("pruned %d old rows", d)
            last_maint = time.monotonic()
        # Sleep in small steps so Ctrl+C is responsive.
        until = time.monotonic() + wait
        while not stop and time.monotonic() < until:
            time.sleep(min(0.25, max(0.0, until - time.monotonic())))
