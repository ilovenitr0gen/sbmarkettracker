import math
import random
import sqlite3
import unittest

from bazaar_tracker import api, averages, db, packed, timeseries, topbook
from tests.test_tracker import payload

H = packed.HOUR
T0 = 1_800_000_000 - 1_800_000_000 % H  # an hour boundary


def store(conn, ts, sell, buy, bw=1000, sw=2000):
    return db.store_snapshot(conn, api.parse(payload(ts * 1000, sell, buy, bw, sw)))


def brute_avg(rows, lo, hi, k):
    """24h list averages computed directly from rows (ts, sell offer, buy order)."""
    w = [(so, bo) for t, so, bo in rows if lo < t <= hi]
    margins = [k * so - bo for so, bo in w]
    return sum(margins) / len(margins), sum(bo for _, bo in w) / len(w)


class EncodeTest(unittest.TestCase):
    def test_roundtrip(self):
        rows = [(T0 + 20 * i, 1.1 * i, None, 3.5, 4.25, 5, None, 7, 8, 2 ** 40, 0) for i in range(180)]
        self.assertEqual(packed.decode(T0, packed.encode(T0, rows)), rows)


class CompactionTest(unittest.TestCase):
    def setUp(self):
        random.seed(1)
        self.conn = db.connect(":memory:")
        self.rows = []
        t = T0 + 40
        # ~27 hours of 60 s snapshots with a 2-hour collector gap in the middle
        while t < T0 + 27 * H:
            if not (T0 + 10 * H <= t < T0 + 12 * H):
                so = 100 + random.randint(0, 20)
                bo = 90 + random.randint(0, 5)
                self.assertTrue(store(self.conn, t, so, bo))
                self.rows.append((t, so, bo))
            t += 60
        self.latest = self.rows[-1][0]

    def test_hot_holds_only_current_hour(self):
        hot = {r[0] for r in self.conn.execute("SELECT DISTINCT ts - ts % 3600 FROM quotes_hot")}
        self.assertEqual(hot, {packed.hour_of(self.latest)})
        n = self.conn.execute("SELECT SUM(n) FROM quotes_hour").fetchone()[0]
        nh = self.conn.execute("SELECT COUNT(*) FROM quotes_hot").fetchone()[0]
        self.assertEqual(n + nh, 2 * len(self.rows))

    def test_running_average_matches_brute_force(self):
        k = 1 - 1.25 / 100
        got = averages.read(self.conn, 1.25)
        pid = self.conn.execute("SELECT id FROM products WHERE product_id='ENCHANTED_DIAMOND'").fetchone()[0]
        m, bo = brute_avg(self.rows, self.latest - averages.WINDOW, self.latest, k)
        self.assertAlmostEqual(got[pid]["margin"], m, places=6)
        self.assertAlmostEqual(got[pid]["buy_order"], bo, places=6)
        # a forced rebuild (from hourly sums + edges) gives the same numbers
        averages.rebuild(self.conn, self.latest)
        got2 = averages.read(self.conn, 1.25)
        self.assertAlmostEqual(got2[pid]["margin"], m, places=6)
        self.assertAlmostEqual(got2[pid]["margin_sd"], got[pid]["margin_sd"], places=4)

    def test_series_raw_matches_rows(self):
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", tax_pct=0, width=4000)
        self.assertEqual(s["mode"], "raw")
        self.assertEqual(s["ts"], [r[0] for r in self.rows])
        self.assertEqual(s["sell_offer"], [r[1] for r in self.rows])

    def test_series_bucketed_envelope(self):
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", tax_pct=0, width=100)
        self.assertEqual(s["mode"], "bucket")
        self.assertLessEqual(len(s["ts"]), 101)
        self.assertEqual(min(s["sell_offer"]), min(r[1] for r in self.rows))
        self.assertEqual(max(s["sell_offer_hi"]), max(r[1] for r in self.rows))

    def test_series_hourly(self):
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", tax_pct=0, width=10)
        self.assertEqual(s["mode"], "hour")
        self.assertEqual(s["bucket"], 3 * H)
        self.assertEqual(min(s["buy_order"]), min(r[2] for r in self.rows))
        self.assertEqual(max(s["buy_order_hi"]), max(r[2] for r in self.rows))
        # margin is the hourly mean: within the overall min/max of the per-snapshot margin
        margins = [r[1] - r[2] for r in self.rows]
        self.assertGreaterEqual(min(s["margin"]), min(margins))
        self.assertLessEqual(max(s["margin_hi"]), max(margins))
        # the hour containing the gap start has its own bucket; the gap leaves a hole
        self.assertNotIn(T0 + 9 * H + 3 * H, [t for t in s["ts"] if T0 + 10 * H <= t < T0 + 12 * H])

    def test_series_range(self):
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", range_s=H, width=10000)
        self.assertTrue(all(t >= self.latest - H for t in s["ts"]))
        self.assertEqual(s["ts"][-1], self.latest)

    def test_spells_kept_25h(self):
        oldest = self.conn.execute("SELECT MIN(end) FROM spells").fetchone()[0]
        self.assertGreaterEqual(oldest, self.latest - 26 * H)  # 25 h, trimmed hourly

    def test_latest_list(self):
        ts, rows = timeseries.latest(self.conn)
        self.assertEqual(ts, self.latest)
        by = {r["product"]: r for r in rows}
        self.assertEqual(by["ENCHANTED_DIAMOND"]["sell_offer"], self.rows[-1][1])


class MigrationTest(unittest.TestCase):
    def test_old_database_is_converted(self):
        import os, tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "old.db")
        old = sqlite3.connect(path)
        old.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE products (id INTEGER PRIMARY KEY, product_id TEXT NOT NULL UNIQUE);
            CREATE TABLE snapshots (ts INTEGER PRIMARY KEY, fetched_at REAL NOT NULL, n_products INTEGER NOT NULL);
            CREATE TABLE quotes (product INTEGER NOT NULL, ts INTEGER NOT NULL, insta_buy REAL, insta_sell REAL,
                buy_price_avg REAL, sell_price_avg REAL, buy_volume INTEGER, sell_volume INTEGER,
                buy_orders INTEGER, sell_orders INTEGER, buy_moving_week INTEGER, sell_moving_week INTEGER,
                PRIMARY KEY (product, ts)) WITHOUT ROWID;
            CREATE INDEX quotes_ts ON quotes(ts);
            INSERT INTO products VALUES (1, 'ENCHANTED_DIAMOND');
        """)
        rows = []
        for i in range(200):
            t = T0 + 30 * i
            old.execute("INSERT INTO snapshots VALUES (?, 0, 1)", (t,))
            old.execute("INSERT INTO quotes VALUES (1, ?, ?, 100, 111, 99, 1, 2, 3, 4, 1000, 2000)", (t, 110 + i % 7))
            rows.append((t, 110 + i % 7))
        old.commit()
        old.close()
        conn = db.connect(path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertFalse(db._has_table(conn, "quotes"))
        s = timeseries.product_series(conn, "ENCHANTED_DIAMOND", width=100000)
        self.assertEqual(s["ts"], [r[0] for r in rows])
        self.assertEqual(s["sell_offer"], [float(r[1]) for r in rows])
        self.assertGreater(conn.execute("SELECT COUNT(*) FROM quotes_hour").fetchone()[0], 0)
        # new snapshots keep working after the upgrade
        self.assertTrue(store(conn, rows[-1][0] + 30, 120, 100))
        conn.close()
        db.connect(path).close()  # second open: nothing to do


if __name__ == "__main__":
    unittest.main()
