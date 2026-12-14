import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer

from bazaar_tracker import api, db, server, timeseries, topbook


def payload(ts_ms, sell_offer, buy_order, buy_week=1000, sell_week=2000):
    return {
        "success": True,
        "lastUpdated": ts_ms,
        "products": {
            "ENCHANTED_DIAMOND": {
                "product_id": "ENCHANTED_DIAMOND",
                "buy_summary": [{"amount": 5, "pricePerUnit": sell_offer, "orders": 1}],
                "sell_summary": [{"amount": 5, "pricePerUnit": buy_order, "orders": 1}],
                "quick_status": {
                    "productId": "ENCHANTED_DIAMOND", "buyPrice": sell_offer + 1, "sellPrice": buy_order - 1,
                    "buyVolume": 100, "sellVolume": 200, "buyOrders": 3, "sellOrders": 4,
                    "buyMovingWeek": buy_week, "sellMovingWeek": sell_week,
                },
            },
            "EMPTY_ITEM": {"product_id": "EMPTY_ITEM", "buy_summary": [], "sell_summary": [],
                           "quick_status": {}},
        },
    }


class ParseTest(unittest.TestCase):
    def test_parse_translates_books(self):
        snap = api.parse(payload(1_000_000, 110.0, 100.0))
        q = {x.product_id: x for x in snap.quotes}
        self.assertEqual(q["ENCHANTED_DIAMOND"].insta_buy, 110.0)
        self.assertEqual(q["ENCHANTED_DIAMOND"].insta_sell, 100.0)
        self.assertIsNone(q["EMPTY_ITEM"].insta_buy)

    def test_parse_failure(self):
        with self.assertRaises(api.BazaarAPIError):
            api.parse({"success": False, "cause": "boom"})


class TimeseriesTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.base = int(time.time()) - 600
        for i, (sell, buy) in enumerate([(110, 100), (120, 101), (105, 99)]):
            self.assertTrue(db.store_snapshot(
                self.conn, api.parse(payload((self.base + i * 60) * 1000, sell, buy))))

    def test_duplicate_snapshot_skipped(self):
        self.assertFalse(db.store_snapshot(self.conn, api.parse(payload(self.base * 1000, 1, 1))))

    def test_metrics(self):
        m = timeseries.metrics(100, 110, 1000, 2000, tax_pct=1.25)
        self.assertAlmostEqual(m["margin"], 110 * 0.9875 - 100)
        self.assertAlmostEqual(m["margin_pct"], (110 * 0.9875 - 100) / 100 * 100)
        self.assertAlmostEqual(m["profit_day"], (110 * 0.9875 - 100) * 1000 / 7)
        self.assertEqual(timeseries.metrics(None, 110, 1, 1), {"margin": None, "margin_pct": None, "profit_day": None})

    def test_product_series(self):
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", tax_pct=0)
        self.assertEqual(s["ts"], [self.base, self.base + 60, self.base + 120])
        self.assertEqual(s["buy_order"], [100, 101, 99])
        self.assertEqual(s["sell_offer"], [110, 120, 105])
        self.assertEqual(s["margin"], [10, 19, 6])
        self.assertEqual(s["buy_volume_week"], [1000] * 3)
        # incremental fetch
        s2 = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", since=self.base + 60)
        self.assertEqual(s2["ts"], [self.base + 120])

    def test_latest(self):
        ts, rows = timeseries.latest(self.conn)
        self.assertEqual(ts, self.base + 120)
        by = {r["product"]: r for r in rows}
        self.assertEqual(by["ENCHANTED_DIAMOND"]["sell_offer"], 105)
        self.assertIsNone(by["EMPTY_ITEM"]["margin"])

    def test_out_of_order_snapshot_skipped(self):
        self.assertFalse(db.store_snapshot(self.conn, api.parse(payload((self.base + 30) * 1000, 1, 1))))

    def test_prune(self):
        conn = db.connect(":memory:")
        old = int(time.time()) - 30 * 86400
        db.store_snapshot(conn, api.parse(payload(old * 1000, 1, 1)))
        for i in range(3):
            db.store_snapshot(conn, api.parse(payload((self.base + i * 60) * 1000, 110, 100)))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quotes_hour").fetchone()[0], 2)  # old hour packed
        self.assertEqual(db.prune(conn, 7), 2)  # both products of the old snapshot
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quotes_hour").fetchone()[0], 0)
        self.assertEqual(len(timeseries.product_series(conn, "ENCHANTED_DIAMOND")["ts"]), 3)


class ServerTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = db.connect(self.path)
        db.store_snapshot(conn, api.parse(payload(int(time.time()) * 1000, 110, 100)))
        conn.close()
        handler = partial(server.Handler, db_path=self.path, tax_pct=1.25)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(self.path + ext):
                os.remove(self.path + ext)

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return r.read()

    def test_page_and_api(self):
        self.assertIn(b"Bazaar Tracker", self.get("/"))
        latest = json.loads(self.get("/api/latest"))
        self.assertEqual(len(latest["products"]), 2)
        series = json.loads(self.get("/api/series?product=enchanted_diamond"))
        self.assertEqual(series["series"]["buy_order"], [100])


if __name__ == "__main__":
    unittest.main()


class TopOfBookTest(unittest.TestCase):
    """Time at top: spells, undercuts vs fills, gaps, and the rolling graph."""

    def setUp(self):
        self.conn = db.connect(":memory:")
        self.t0 = int(time.time()) - 1000

    def store(self, i, sell_offer, buy_order, t=None):
        ts = self.t0 + i * 20 if t is None else t
        db.store_snapshot(self.conn, api.parse(payload(ts * 1000, sell_offer, buy_order)))
        return ts

    def spells(self, side):
        return [tuple(r) for r in self.conn.execute(
            "SELECT s.price, s.start - ?, s.end - ?, s.beaten FROM spells s JOIN products p ON p.id = s.product "
            "WHERE p.product_id = 'ENCHANTED_DIAMOND' AND side = ? ORDER BY start", (self.t0, self.t0, side))]

    def test_undercut_fill_and_gap(self):
        # sell offers: 110 for 40s, undercut to 109, then filled (back up to 112), then a gap.
        for i, (s, b) in enumerate([(110, 100), (110, 100), (110, 101), (109, 101), (112, 99)]):
            self.store(i, s, b)
        self.store(20, 112, 99)  # 320 s later: gap, not time at top
        self.assertEqual(self.spells("sell"), [
            (110, 0, 60, 1),    # undercut at t=60
            (109, 60, 80, 0),   # price went up: filled/cancelled, not beaten
            (112, 80, 80, 0),   # closed by the gap, at the last time it was seen
        ])
        self.assertEqual(self.spells("buy"), [
            (100, 0, 40, 1),    # overbid to 101 at t=40
            (101, 40, 80, 0),   # dropped to 99: filled/cancelled
            (99, 80, 80, 0),
        ])
        stats = topbook.window_stats(self.conn, self.t0 + 400, 3600)
        pid = self.conn.execute("SELECT id FROM products WHERE product_id='ENCHANTED_DIAMOND'").fetchone()[0]
        self.assertEqual(stats[(pid, "sell")], {"exposure": 80, "events": 1})
        ts, rows = timeseries.latest(self.conn)
        d = {r["product"]: r for r in rows}["ENCHANTED_DIAMOND"]
        self.assertEqual(d["sell_undercut_s"], 80)
        self.assertEqual(d["buy_overbid_s"], 80)

    def test_rolling_matches_spells(self):
        prices = [110, 110, 109, 109, 109, 108, 120, 120]
        for i, p in enumerate(prices):
            self.store(i, p, 100)
        s = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND")
        # 140 s at the top, 2 undercuts -> 70 s
        self.assertEqual(s["sell_undercut_s"][-1], 70)
        self.assertIsNone(s["buy_overbid_s"][-1])  # never overbid
        # incremental fetch still sees the hour before `since`
        s2 = timeseries.product_series(self.conn, "ENCHANTED_DIAMOND", since=s["ts"][-2])
        self.assertEqual(s2["sell_undercut_s"], [70])

    def test_backfill_existing_history(self):
        for i, p in enumerate([110, 109, 108]):
            self.store(i, p, 100)
        self.conn.execute("DELETE FROM spells")
        self.conn.execute("DELETE FROM spell_state")
        self.conn.execute("DELETE FROM topbook_meta")
        self.store(3, 107, 100)
        self.assertEqual([r[3] for r in self.spells("sell")], [1, 1, 1])


class PollTimingTest(unittest.TestCase):
    def test_next_wait(self):
        from bazaar_tracker import collector
        snap = api.parse(payload(100_000 * 1000, 2, 1))
        self.assertAlmostEqual(collector.next_wait(snap, 20, 100_008), 14)    # 2 s after next update
        self.assertEqual(collector.next_wait(snap, 20, 100_030), 2)           # already due: retry soon
        self.assertEqual(collector.next_wait(snap, 20, 99_900), 22)           # skewed clock: capped


class AveragesTest(unittest.TestCase):
    def test_running_average_matches_direct_mean(self):
        from bazaar_tracker import averages
        conn = db.connect(":memory:")
        t0 = 1_700_000_000
        sells = [110, 120, 105, 130, 125]
        buys = [100, 101, 99, 100, 102]
        # Snapshots 12 h apart, so the 24 h window slides and drops old ones.
        for i, (s, b) in enumerate(zip(sells, buys)):
            db.store_snapshot(conn, api.parse(payload((t0 + i * 43200) * 1000, s, b,
                                                      buy_week=1000 + i, sell_week=2000)))
        avg = {r["product"]: r for r in timeseries.latest(conn, tax_pct=1.25)[1]}["ENCHANTED_DIAMOND"]
        # window (t0+24h, t0+48h] holds the last two snapshots
        win = list(zip(sells, buys, [1000 + i for i in range(5)]))[3:]
        margins = [s * 0.9875 - b for s, b, _ in win]
        self.assertAlmostEqual(avg["avg_sell_offer"], (130 + 125) / 2)
        self.assertAlmostEqual(avg["avg_buy_order"], (100 + 102) / 2)
        self.assertAlmostEqual(avg["avg_margin"], sum(margins) / 2)
        self.assertAlmostEqual(avg["avg_margin_pct"], sum(m / b * 100 for m, (_, b, _) in zip(margins, win)) / 2)
        self.assertAlmostEqual(avg["avg_buy_volume_week"], (1003 + 1004) / 2)
        self.assertAlmostEqual(avg["avg_profit_day"], sum(m * v / 7 for m, (_, _, v) in zip(margins, win)) / 2)
        import statistics
        self.assertAlmostEqual(avg["avg_margin_sd"], statistics.pstdev(margins))
        # running sums agree with a from-scratch rebuild
        conn.execute("DELETE FROM avg_meta")
        averages.catch_up(conn)
        again = {r["product"]: r for r in timeseries.latest(conn, tax_pct=1.25)[1]}["ENCHANTED_DIAMOND"]
        self.assertAlmostEqual(again["avg_margin"], avg["avg_margin"])
        empty = {r["product"]: r for r in timeseries.latest(conn)[1]}["EMPTY_ITEM"]
        self.assertIsNone(empty["avg_margin"])
        self.assertIsNone(empty["avg_buy_order"])


class IndexInputsTest(unittest.TestCase):
    def test_rates_and_migration(self):
        conn = db.connect(":memory:")
        t0 = int(time.time()) - 1000
        for i, sell in enumerate([110, 109, 109, 108]):
            db.store_snapshot(conn, api.parse(payload((t0 + i * 20) * 1000, sell, 100)))
        d = {r["product"]: r for r in timeseries.latest(conn)[1]}["ENCHANTED_DIAMOND"]
        self.assertAlmostEqual(d["sell_beaten_rate"], 2 / 60)   # 2 undercuts in 60 s at the top
        self.assertEqual(d["buy_beaten_rate"], 0)              # at the top 60 s, never overbid
        # an old avg_state without the spread columns is dropped and rebuilt
        conn.execute("DROP TABLE avg_state")
        conn.execute("CREATE TABLE avg_state (product INTEGER PRIMARY KEY, n_rows REAL)")
        from bazaar_tracker import averages
        averages.migrate(conn)
        averages.catch_up(conn)
        d2 = {r["product"]: r for r in timeseries.latest(conn)[1]}["ENCHANTED_DIAMOND"]
        self.assertAlmostEqual(d2["avg_margin_sd"], d["avg_margin_sd"])


class WeightedTest(unittest.TestCase):
    def test_weighted_margin_and_ratio(self):
        conn = db.connect(":memory:")
        t0 = int(time.time()) - 1000
        # payload(): weighted sell offer = sell + 1, weighted buy order = buy - 1
        for i, (s, b) in enumerate([(110, 100), (120, 90)]):
            db.store_snapshot(conn, api.parse(payload((t0 + i * 20) * 1000, s, b)))
        d = {r["product"]: r for r in timeseries.latest(conn, tax_pct=0)[1]}["ENCHANTED_DIAMOND"]
        self.assertAlmostEqual(d["avg_w_margin"], ((111 - 99) + (121 - 89)) / 2)
        self.assertAlmostEqual(d["avg_w_margin_sd"], 10)
        self.assertAlmostEqual(d["avg_w_buy_order"], (99 + 89) / 2)
        self.assertAlmostEqual(d["avg_w_ratio"], (99 + 89) / (111 + 121))
