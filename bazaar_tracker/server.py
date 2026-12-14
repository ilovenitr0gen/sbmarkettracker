"""Local web page for browsing the Bazaar timeseries.

Endpoints:
  GET /                                  the page
  GET /api/latest                        {"ts": ..., "tax_pct": ..., "products": [...]}
  GET /api/series?product=ID&range=S&width=W  one product's graph data: the last S seconds
                                         (or range=all) in at most W buckets
  GET /api/series?product=ID&since=TS    every snapshot after TS (to append to a graph)
  GET /ah                                the auction house page
  GET /api/ah/latest                     per-key AH list (prices + 24h activity)
  GET /api/ah/series?key=KEY&range=S     one key's AH charts over the last S seconds (or range=all)
  GET /api/ah/underpriced                active BIN listings below value after fees
  GET /crafts                            the craft / forge page
  GET /api/crafts?kind=craft|forge&mode=instant|patient&multi=0|1&user=NAME&profile=ID
  GET /login?next=PATH                   the password form
  POST /login                            form fields password, next; sets the session cookie
  GET /logout                            ends the session

Every other route needs a session (see auth.py): pages redirect to /login, API calls
get 401.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import json
import logging
import sqlite3
import threading
from functools import partial
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, quote, urlparse

from . import auth as authmod
from . import ahdb, ahstats, crafts, db, player, recipes, timeseries

log = logging.getLogger("bazaar_tracker")

_cache: dict = {}
_cache_lock = threading.Lock()
# ETag -> gzipped body, so a cached response (e.g. /api/latest) is compressed once.
_gz: dict[str, bytes] = {}
_GZ_KEEP = 16
GZIP_MIN = 1024
LOGIN_BODY_MAX = 4096


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db_path: str, tax_pct: float, ah_db: str = "auctions.db",
                 cache_dir: str = ".", players: player.PlayerCache | None = None,
                 auth: authmod.Auth | None = None, **kwargs):
        # auth=None serves without a password (only used by tests; serve() always sets it).
        self.auth = auth
        self.db_path = db_path
        self.tax_pct = tax_pct
        self.ah_db = ah_db
        self.cache_dir = cache_dir
        self.players = players or player.PlayerCache(None)
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        """Send a response with an ETag. A request whose If-None-Match matches gets 304 and
        no body; otherwise the body is gzipped when the client accepts it."""
        etag = '"' + hashlib.blake2b(body, digest_size=16).hexdigest() + '"'
        if status == 200 and etag in (self.headers.get("If-None-Match") or ""):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        enc = None
        if len(body) >= GZIP_MIN and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            with _cache_lock:
                gz = _gz.get(etag)
            if gz is None:
                gz = gzip.compress(body, 5)
                with _cache_lock:
                    if len(_gz) >= _GZ_KEEP:
                        _gz.pop(next(iter(_gz)))
                    _gz[etag] = gz
            body, enc = gz, "gzip"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if enc:
            self.send_header("Content-Encoding", enc)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", etag)
        # The pages poll; "no-cache" lets them revalidate with If-None-Match instead of
        # downloading an unchanged body again.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status: int = 200) -> None:
        self._send(status, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

    # ---------------- login ----------------

    def _token(self) -> str | None:
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return None
        m = c.get(authmod.COOKIE)
        return m.value if m else None

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    @staticmethod
    def _safe_next(nxt: str) -> str:
        # Only same-origin paths, so /login can't be used as an open redirect.
        # It also goes into a Location header, so it must be printable ASCII.
        if (not nxt.startswith("/") or nxt.startswith("//") or nxt.startswith("/\\")
                or not all(0x20 < ord(c) < 0x7f for c in nxt)):
            return "/"
        return nxt

    def _login_page(self, nxt: str, msg: str = "", status: int = 200,
                    retry_after: int = 0) -> None:
        page = resources.files("bazaar_tracker").joinpath("web/login.html").read_text()
        page = page.replace("{{next}}", html.escape(nxt)).replace("{{msg}}", html.escape(msg))
        body = page.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self, url) -> bool:
        """True if the request may proceed; otherwise the response has been sent."""
        if self.auth is None or url.path == "/favicon.ico" or self.auth.valid(self._token()):
            return True
        if url.path.startswith("/api/"):
            self._send(401, b'{"error":"login required"}', "application/json")
        else:
            target = url.path + ("?" + url.query if url.query else "")
            self._redirect("/login?next=" + quote(target, safe=""))
        return False

    def do_POST(self) -> None:
        url = urlparse(self.path)
        if url.path != "/login" or self.auth is None:
            self._json({"error": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= LOGIN_BODY_MAX:
            self._json({"error": "bad request"}, 400)
            return
        form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
        nxt = self._safe_next((form.get("next") or ["/"])[0])
        token, wait = self.auth.login(self.client_address[0], (form.get("password") or [""])[0])
        if token:
            self._redirect(nxt, f"{authmod.COOKIE}={token}; Max-Age={authmod.SESSION_SECONDS}; "
                                "Path=/; HttpOnly; SameSite=Strict")
            log.info("login from %s", self.client_address[0])
        elif wait:
            self._login_page(nxt, f"Too many attempts. Try again in {wait} s.", 429, wait)
        else:
            log.warning("failed login from %s", self.client_address[0])
            self._login_page(nxt, "Wrong password.", 401)

    # ---------------- routes ----------------

    def do_GET(self) -> None:
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if self.auth is not None:
            if url.path == "/login":
                self._login_page(self._safe_next((qs.get("next") or ["/"])[0]))
                return
            if url.path == "/logout":
                self.auth.logout(self._token())
                self._redirect("/login", f"{authmod.COOKIE}=; Max-Age=0; Path=/; HttpOnly; "
                                         "SameSite=Strict")
                return
            if not self._authorised(url):
                return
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
                rng = (qs.get("range") or ["all"])[0]
                with self._ah_conn() as conn:
                    self._json({"key": key, **ahstats.series(
                        conn, key, None if rng in ("", "all") else int(rng))})
            elif url.path == "/api/crafts":
                self._json(self._crafts(qs))
            elif url.path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            elif url.path == "/api/latest":
                self._send(200, self._latest_body(), "application/json")
            elif url.path == "/api/series":
                product = (qs.get("product") or [""])[0].upper()
                since = int((qs.get("since") or ["0"])[0])
                rng = (qs.get("range") or ["all"])[0]
                range_s = None if rng in ("", "all") else int(rng)
                width = int((qs.get("width") or ["1000"])[0])
                with self._conn() as conn:
                    series = timeseries.product_series(conn, product, since, self.tax_pct,
                                                       range_s=range_s, width=width)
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
          cache_dir: str = ".", api_key: str | None = None,
          password: str = authmod.DEFAULT_PASSWORD) -> None:
    db.connect(db_path).close()  # create the schema if the file is new
    ahdb.connect(ah_db).close()
    handler = partial(Handler, db_path=db_path, tax_pct=tax_pct, ah_db=ah_db,
                      cache_dir=cache_dir, players=player.PlayerCache(api_key),
                      auth=authmod.Auth(password))
    httpd = ThreadingHTTPServer((host, port), handler)
    log.info("serving http://%s:%d/ (Ctrl+C to stop)", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
