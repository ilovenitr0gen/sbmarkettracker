"""Local web page for browsing the Bazaar timeseries.

Endpoints:
  GET /                                  the page
  GET /api/latest                        {"ts": ..., "tax_pct": ..., "products": [...]}
  GET /api/series?product=ID&since=TS    one product's timeseries (columns), points after TS
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlparse

from . import db, timeseries

log = logging.getLogger("bazaar_tracker")

_cache: dict = {}
_cache_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db_path: str, tax_pct: float, **kwargs):
        self.db_path = db_path
        self.tax_pct = tax_pct
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status: int = 200) -> None:
        self._send(status, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                page = resources.files("bazaar_tracker").joinpath("web/index.html").read_bytes()
                self._send(200, page, "text/html; charset=utf-8")
            elif url.path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            elif url.path == "/api/latest":
                self._send(200, self._latest_body(), "application/json")
            elif url.path == "/api/series":
                product = (qs.get("product") or [""])[0].upper()
                since = int((qs.get("since") or ["0"])[0])
                with self._conn() as conn:
                    series = timeseries.product_series(conn, product, since, self.tax_pct)
                self._json({"product": product, "series": series})
            else:
                self._json({"error": "not found"}, 404)
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except BrokenPipeError:
            pass

    def _latest_body(self) -> bytes:
        # The list only changes when a new snapshot arrives, so build it once per snapshot.
        with self._conn() as conn:
            ts = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
            with _cache_lock:
                if _cache.get("key") == (self.db_path, ts, self.tax_pct):
                    return _cache["body"]
            ts, products = timeseries.latest(conn, self.tax_pct)
        body = json.dumps(
            {"ts": ts, "tax_pct": self.tax_pct, "products": products}, separators=(",", ":")
        ).encode()
        with _cache_lock:
            _cache.update(key=(self.db_path, ts, self.tax_pct), body=body)
        return body

    def _conn(self) -> sqlite3.Connection:
        # One connection per request: the server is threaded and the collector
        # may be writing to the same file (WAL mode allows that).
        conn = db.connect(self.db_path)
        return _Closing(conn)


class _Closing:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.conn.close()


def serve(db_path: str, host: str = "127.0.0.1", port: int = 8000,
          tax_pct: float = timeseries.DEFAULT_TAX_PCT) -> None:
    db.connect(db_path).close()  # create the schema if the file is new
    handler = partial(Handler, db_path=db_path, tax_pct=tax_pct)
    httpd = ThreadingHTTPServer((host, port), handler)
    log.info("serving http://%s:%d/ (Ctrl+C to stop)", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
