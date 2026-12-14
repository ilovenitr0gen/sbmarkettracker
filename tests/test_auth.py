import http.client
import os
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode

from bazaar_tracker import api, auth, db, server
from tests.test_tracker import payload


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.a = auth.Auth("pw", clock=self.clock)

    def test_login_and_session_expiry(self):
        token, wait = self.a.login("1.1.1.1", "pw")
        self.assertTrue(token)
        self.assertEqual(wait, 0)
        self.assertTrue(self.a.valid(token))
        self.assertFalse(self.a.valid(token + "x"))
        self.assertFalse(self.a.valid(None))
        self.clock.t += auth.SESSION_SECONDS - 1
        self.assertTrue(self.a.valid(token))
        self.clock.t += 1
        self.assertFalse(self.a.valid(token))

    def test_logout(self):
        token, _ = self.a.login("1.1.1.1", "pw")
        self.a.logout(token)
        self.assertFalse(self.a.valid(token))

    def test_per_ip_exponential_lockout(self):
        ip = "2.2.2.2"
        for _ in range(auth.FREE_FAILURES - 1):
            self.assertEqual(self.a.login(ip, "bad"), (None, 0))
        # The 5th failure locks for 2^0 = 1 s, refused attempts are not checked.
        self.assertEqual(self.a.login(ip, "bad"), (None, 0))
        self.assertEqual(self.a.login(ip, "pw"), (None, 1))
        for n in range(auth.FREE_FAILURES + 1, auth.FREE_FAILURES + 14):
            self.clock.t += auth.MAX_LOCK
            self.assertEqual(self.a.login(ip, "bad"), (None, 0))
            expect = min(2 ** (n - auth.FREE_FAILURES), auth.MAX_LOCK)
            self.assertEqual(self.a.login(ip, "bad")[1], expect)
            # other IPs are unaffected
            self.assertTrue(self.a.login("9.9.9.9", "pw")[0])

    def test_success_resets_ip(self):
        ip = "3.3.3.3"
        for _ in range(auth.FREE_FAILURES):
            self.a.login(ip, "bad")
        self.clock.t += 2
        self.assertTrue(self.a.login(ip, "pw")[0])
        for _ in range(auth.FREE_FAILURES - 1):
            self.assertEqual(self.a.login(ip, "bad"), (None, 0))
        self.assertTrue(self.a.login(ip, "pw")[0])

    def test_global_cap(self):
        for i in range(auth.GLOBAL_FAILURES):
            self.assertEqual(self.a.login(f"10.0.{i // 256}.{i % 256}", "bad"), (None, 0))
            self.clock.t += 1
        # 100 failures in the last 100 s: everyone is refused until the first one is an hour old.
        token, wait = self.a.login("8.8.8.8", "pw")
        self.assertIsNone(token)
        self.assertEqual(wait, auth.GLOBAL_WINDOW - auth.GLOBAL_FAILURES)
        self.clock.t += wait
        self.assertTrue(self.a.login("8.8.8.8", "pw")[0])

    def test_idle_ips_forgotten(self):
        for _ in range(auth.FREE_FAILURES - 1):
            self.a.login("4.4.4.4", "bad")
        self.clock.t += auth.IDLE_FORGET
        self.a.login("5.5.5.5", "pw")
        self.assertNotIn("4.4.4.4", self.a._ips)


class ServerAuthTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = db.connect(self.path)
        db.store_snapshot(conn, api.parse(payload(int(time.time()) * 1000, 110, 100)))
        conn.close()
        handler = partial(server.Handler, db_path=self.path, tax_pct=1.25,
                          auth=auth.Auth("greg"))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(self.path + ext):
                os.remove(self.path + ext)

    def req(self, method, path, body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            body = urlencode(body)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_unauthenticated(self):
        r, _ = self.req("GET", "/ah?x=1")
        self.assertEqual(r.status, 303)
        self.assertEqual(r.getheader("Location"), "/login?next=%2Fah%3Fx%3D1")
        r, _ = self.req("GET", "/api/latest")
        self.assertEqual(r.status, 401)
        r, data = self.req("GET", "/login?next=/ah")
        self.assertEqual(r.status, 200)
        self.assertIn(b'value="/ah"', data)
        r, _ = self.req("GET", "/api/latest", cookie="bt_session=forged")
        self.assertEqual(r.status, 401)

    def test_login_flow(self):
        r, data = self.req("POST", "/login", {"password": "nope", "next": "/ah"})
        self.assertEqual(r.status, 401)
        self.assertIn(b"Wrong password", data)
        r, _ = self.req("POST", "/login", {"password": "greg", "next": "/ah"})
        self.assertEqual(r.status, 303)
        self.assertEqual(r.getheader("Location"), "/ah")
        set_cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie = set_cookie.split(";")[0]
        r, _ = self.req("GET", "/api/latest", cookie=cookie)
        self.assertEqual(r.status, 200)
        r, _ = self.req("GET", "/logout", cookie=cookie)
        self.assertEqual(r.status, 303)
        r, _ = self.req("GET", "/api/latest", cookie=cookie)
        self.assertEqual(r.status, 401)

    def test_rate_limited_response(self):
        for _ in range(auth.FREE_FAILURES):
            self.req("POST", "/login", {"password": "nope"})
        r, data = self.req("POST", "/login", {"password": "greg"})
        self.assertEqual(r.status, 429)
        self.assertEqual(r.getheader("Retry-After"), "1")
        self.assertIsNone(r.getheader("Set-Cookie"))

    def test_open_redirect_blocked(self):
        for nxt in ("//evil.example", "https://evil.example", "/\\evil.example", "/a\r\nX: y"):
            r, _ = self.req("POST", "/login", {"password": "greg", "next": nxt})
            self.assertEqual(r.getheader("Location"), "/", nxt)


if __name__ == "__main__":
    unittest.main()
