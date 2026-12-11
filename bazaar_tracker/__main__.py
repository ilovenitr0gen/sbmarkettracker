"""Command line interface: python -m bazaar_tracker <command> ..."""

from __future__ import annotations

import argparse
import logging

from . import collector, db, server, timeseries


def cmd_collect(conn, a):
    if a.once:
        collector.collect_once(conn)
    else:
        collector.run(conn, interval=a.interval, retain_days=a.retain_days)


def cmd_prune(conn, a):
    print(f"deleted {db.prune(conn, a.retain_days)} rows")


def cmd_serve(conn, a):
    conn.close()
    server.serve(a.db, host=a.host, port=a.port, tax_pct=a.tax)


def main(argv=None):
    p = argparse.ArgumentParser(prog="bazaar_tracker", description=__doc__)
    p.add_argument("--db", default="bazaar.db", help="SQLite file (default: bazaar.db)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("collect", help="poll the Bazaar API and store snapshots")
    s.add_argument("--interval", type=float, default=collector.UPDATE_SECONDS,
                   help="seconds between snapshots to capture (default 20 = every Hypixel update)")
    s.add_argument("--retain-days", type=float, default=7, help="days of data to keep (default 7)")
    s.add_argument("--once", action="store_true", help="take one snapshot and exit")
    s.set_defaults(fn=cmd_collect)

    s = sub.add_parser("prune", help="delete data older than --retain-days")
    s.add_argument("--retain-days", type=float, default=7)
    s.set_defaults(fn=cmd_prune)

    s = sub.add_parser("serve", help="run the local web page with live graphs")
    s.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--tax", type=float, default=timeseries.DEFAULT_TAX_PCT, help="Bazaar sell tax %% (default 1.25)")
    s.set_defaults(fn=cmd_serve)

    a = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    conn = db.connect(a.db)
    try:
        a.fn(conn, a)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
