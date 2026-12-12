"""Local web page for browsing the Bazaar timeseries.

Endpoints:
  GET /                                  the page
  GET /api/latest                        {"ts": ..., "tax_pct": ..., "products": [...]}
  GET /api/series?product=ID&since=TS    one product's timeseries (columns), points after TS
  GET /ah                                the auction house page
  GET /api/ah/latest                     per-key AH list (prices + 24h activity)
  GET /api/ah/series?key=KEY             one key's AH charts
  GET /api/ah/underpriced                active BIN listings below value after fees
  GET /crafts                            the craft / forge page
  GET /api/crafts?kind=craft|forge&mode=instant|patient&multi=0|1&user=NAME&profile=ID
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

from . import ahdb, ahstats, crafts, db, player, recipes, timeseries

log = logging.getLogger("bazaar_tracker")

_cache: dict = {}
_cache_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db_path: str, tax_pct: float, ah_db: str = "auctions.db",
                 cache_dir: str = ".", players: player.PlayerCache | None = None, **kwargs):
        self.db_path = db_path
        self.tax_pct = tax_pct
        self.ah_db = ah_db
        self.cache_dir = cache_dir
        self.players = players or player.PlayerCache(None)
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
            if url.path in ("/", "/index.html", "/ah", "/crafts"):
                name = {"/ah": "ah.html", "/crafts": "crafts.html"}.get(url.path, "index.html")
                page = resources.files("bazaar_tracker").joinpath("web/" + name).read_bytes()
                self._send(200, page, "text/html; charset=utf-8")
            elif url.path == "/api/ah/latest":
                self._send(200, self._ah_cached("latest", self._ah_latest), "application/json")
            elif url.path == "/api/ah/underpriced":
                self._send(200, self._ah_cached("under", self._ah_under), "application/json")
            elif url.path == "/api/ah/series":
                key = (qs.get("key") or [""])[0]
                with self._ah_conn() as conn:
                    self._json({"key": key, **ahstats.series(conn, key)})
            elif url.path == "/api/crafts":
                self._json(self._crafts(qs))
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

    # ---------------- auction house ----------------

    def _ah_conn(self):
        return _Closing(ahdb.connect(self.ah_db))

    def _ah_cached(self, name: str, build) -> bytes:
        """AH bodies only change when a new scan arrives, so build each once per scan."""
        with self._ah_conn() as conn:
            ts = ahstats.latest_ts(conn)
            ck = ("ah", name, self.ah_db, ts)
            with _cache_lock:
                if ck in _cache:
                    return _cache[ck]
            body = json.dumps(build(conn), separators=(",", ":")).encode()
        with _cache_lock:
            for k in [k for k in _cache if isinstance(k, tuple) and k[:2] == ("ah", name)]:
                del _cache[k]
            _cache[ck] = body
        return body

    @staticmethod
    def _ah_latest(conn):
        ts, hours, items = ahstats.latest(conn)
        return {"ts": ts, "hours": hours, "items": items}

    @staticmethod
    def _ah_under(conn):
        ts, rows = ahstats.underpriced(conn)
        return {"ts": ts, "rows": rows}

    # ---------------- crafts / forge ----------------

    def _crafts(self, qs) -> dict:
        arg = lambda k, d="": (qs.get(k) or [d])[0]
        kind = "forge" if arg("kind") == "forge" else "craft"
        mode = "patient" if arg("mode") == "patient" else "instant"
        multi = arg("multi") in ("1", "true")
        user, profile_id = arg("user").strip(), arg("profile").strip()
        try:
            data = recipes.load(self.cache_dir)
        except Exception as e:
            return {"error": f"couldn't load recipe data: {e}", "rows": []}
        with self._conn() as conn:
            bz_ts = conn.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
            bz = crafts.bazaar_prices(conn)
        with self._ah_conn() as conn:
            ah_ts = ahstats.latest_ts(conn)
            ah = self._ah_market(conn, ah_ts)
        info, state, colls = None, None, None
        if user:
            try:
                uuid, name, profs = self.players.profiles(user)
                colls = self.players.collections()
                if not profs:
                    raise player.PlayerError(f"{name} has no SkyBlock profiles")
                prof = next((p for p in profs if p.get("profile_id") == profile_id), None) \
                    or next((p for p in profs if p.get("selected")), profs[0])
                state = player.unlock_state(prof, uuid, colls, data.get("leveling") or {})
                info = {
                    "name": name, "profile": prof.get("profile_id"),
                    "profiles": [{"id": p.get("profile_id"), "name": p.get("cute_name"),
                                  "selected": bool(p.get("selected"))} for p in profs],
                    "collections_api": state["collections_api"], "hotm": state["hotm"],
                    "slayer": state["slayer"],
                }
            except player.PlayerError as e:
                return {"error": str(e), "rows": []}
        rows = crafts.profitable(data, bz, ah, tax_pct=self.tax_pct, mode=mode, multi=multi,
                                 kind=kind, state=state, colls=colls)
        return {"kind": kind, "mode": mode, "multi": multi, "bazaar_ts": bz_ts, "ah_ts": ah_ts,
                "recipes_at": data.get("fetched_at"), "tax_pct": self.tax_pct,
                "player": info, "rows": rows}

    def _ah_market(self, conn, ts):
        ck = ("ahmarket", self.ah_db, ts)
        with _cache_lock:
            if ck in _cache:
                return _cache[ck]
        m = ahstats.market_prices(conn)
        with _cache_lock:
            for k in [k for k in _cache if isinstance(k, tuple) and k[0] == "ahmarket"]:
                del _cache[k]
            _cache[ck] = m
        return m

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
          tax_pct: float = timeseries.DEFAULT_TAX_PCT, ah_db: str = "auctions.db",
          cache_dir: str = ".", api_key: str | None = None) -> None:
    db.connect(db_path).close()  # create the schema if the file is new
    ahdb.connect(ah_db).close()
    handler = partial(Handler, db_path=db_path, tax_pct=tax_pct, ah_db=ah_db,
                      cache_dir=cache_dir, players=player.PlayerCache(api_key))
    httpd = ThreadingHTTPServer((host, port), handler)
    log.info("serving http://%s:%d/ (Ctrl+C to stop)", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
