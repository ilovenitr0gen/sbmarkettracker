"""Command line interface: python -m bazaar_tracker <command> ..."""

from __future__ import annotations

import argparse
import logging

import os

from . import ahcollector, ahdb, auth, collector, db, fusion, server, timeseries


def cmd_collect(conn, a):
    if a.once:
        collector.collect_once(conn)
    else:
        collector.run(conn, interval=a.interval, retain_days=a.retain_days)


def cmd_prune(conn, a):
    print(f"deleted {db.prune(conn, a.retain_days)} rows")


def cmd_serve(conn, a):
    conn.close()
    key = os.environ.get("HYPIXEL_API_KEY", "").strip()
    if a.api_key_file:
        with open(a.api_key_file) as f:
            key = f.read().strip()
    password = os.environ.get("BAZAAR_TRACKER_PASSWORD") or auth.DEFAULT_PASSWORD
    if a.password_file:
        with open(a.password_file) as f:
            password = f.read().strip("\r\n")
    if not password:
        raise SystemExit("the password is empty")
    server.serve(a.db, host=a.host, port=a.port, tax_pct=a.tax, ah_db=a.ah_db,
                 cache_dir=a.cache_dir or os.path.dirname(os.path.abspath(a.db)), api_key=key,
                 password=password)


def cmd_ah_collect(a):
    conn = ahdb.connect(a.ah_db)
    try:
        if a.once:
            ahcollector.Collector(conn).once()
        else:
            ahcollector.run(conn, retain_days=a.retain_days)
    finally:
        conn.close()


def cmd_ah_prune(a):
    conn = ahdb.connect(a.ah_db)
    try:
        print(f"deleted {ahdb.prune(conn, a.retain_days)} rows")
    finally:
        conn.close()


def cmd_fusion_check(a):
    cache = a.cache_dir or os.path.dirname(os.path.abspath(a.db))
    fusion._MEM.clear()
    data = fusion.load(cache)
    print(f"fusion data: {len(data['shards'])} shards, {len(data['recipes'])} recipes")
    bad = bool(data.get("cached_errors") or data.get("rejected"))
    for e in data.get("rejected") or []:
        print("REJECTED DOWNLOAD:", e)
    for e in data.get("cached_errors") or []:
        print("ERROR:", e)
    for w in data["warnings"]:
        print("warning:", w)
    if not a.no_coflnet:
        import json
        import urllib.request
        from .api import USER_AGENT
        req = urllib.request.Request(fusion.COFLNET_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r:
            flips = json.loads(r.read())
        ok, problems = fusion.coflnet_check(data, flips)
        print(f"Coflnet: {ok} of {len(flips)} fusion flips match a recipe exactly")
        for p in problems:
            print("MISMATCH:", p)
        bad = bad or bool(problems)
    raise SystemExit(1 if bad else 0)


def main(argv=None):
    p = argparse.ArgumentParser(prog="bazaar_tracker", description=__doc__)
    p.add_argument("--db", default="bazaar.db", help="SQLite file (default: bazaar.db)")
    p.add_argument("--ah-db", default="auctions.db", help="auction house SQLite file (default: auctions.db)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("collect", help="poll the Bazaar API and store snapshots")
    s.add_argument("--interval", type=float, default=collector.UPDATE_SECONDS,
                   help="seconds between snapshots to capture (default 20 = every Hypixel update)")
    s.add_argument("--retain-days", type=float, default=None,
                   help="delete data older than this many days, hourly (default: keep everything)")
    s.add_argument("--once", action="store_true", help="take one snapshot and exit")
    s.set_defaults(fn=cmd_collect)

    s = sub.add_parser("prune", help="delete data older than --retain-days")
    s.add_argument("--retain-days", type=float, required=True)
    s.set_defaults(fn=cmd_prune)

    s = sub.add_parser("serve", help="run the local web page with live graphs")
    s.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--tax", type=float, default=timeseries.DEFAULT_TAX_PCT, help="Bazaar sell tax %% (default 1.25)")
    s.add_argument("--api-key-file", help="file holding a Hypixel API key, for the username filter "
                   "(default: the HYPIXEL_API_KEY environment variable)")
    s.add_argument("--password-file", help="file holding the web page password (default: the "
                   "BAZAAR_TRACKER_PASSWORD environment variable, else \"greg\")")
    s.add_argument("--cache-dir", help="where to cache recipe data (default: the --db file's folder)")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("ah-collect", help="poll the auction house API and store every scan and sale")
    s.add_argument("--retain-days", type=float, default=None,
                   help="delete data older than this many days, hourly (default: keep everything)")
    s.add_argument("--once", action="store_true", help="take one scan and exit")
    s.set_defaults(afn=cmd_ah_collect)

    s = sub.add_parser("ah-prune", help="delete auction house data older than --retain-days")
    s.add_argument("--retain-days", type=float, required=True)
    s.set_defaults(afn=cmd_ah_prune)

    s = sub.add_parser("fusion-check", help="verify the shard fusion data and compare it with Coflnet's "
                       "fusion flips")
    s.add_argument("--cache-dir", help="where the fusion data is cached (default: the --db file's folder)")
    s.add_argument("--no-coflnet", action="store_true", help="skip the Coflnet comparison")
    s.set_defaults(afn=cmd_fusion_check)

    a = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if hasattr(a, "afn"):
        a.afn(a)
        return
    conn = db.connect(a.db)
    try:
        a.fn(conn, a)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
