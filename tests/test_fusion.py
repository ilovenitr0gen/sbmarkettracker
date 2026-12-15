import json
import math
import os
import tempfile
import time
import unittest

from bazaar_tracker import api, db, fusion


def shard(name, rarity, family, fuse, bz=None):
    return {"name": name, "rarity": rarity, "family": family, "fuse_amount": fuse,
            "internal_id": bz or "SHARD_" + name.upper()}


def dataset():
    """C1 Alpha (5), C2 Beta (5), C3 Gecko (Reptile, 2), U1 Delta (5), U2 Eps (5), L1 Chameleon (1)."""
    return {
        "shards": {
            "C1": shard("Alpha", "common", "Unknown Family", 5),
            "C2": shard("Beta", "common", "Bug Family", 5),
            "C3": shard("Gecko", "common", "Reptile and Lizard Family", 2),
            "U1": shard("Delta", "uncommon", "Unknown Family", 5),
            "U2": shard("Eps", "uncommon", "Unknown Family", 5),
            "L1": shard("Chameleon", "legendary", "Reptile Family", 1),
        },
        "recipes": {
            "U1": {"2": [["C1", "C2"]], "1": [["C3", "C1"]]},
            "U2": {"1": [["C1", "C1"], ["L1", "C2"]]},
        },
    }


def neu_for(ds):
    attrs = [{"bazaarName": s["internal_id"], "displayName": s["name"], "rarity": s["rarity"].upper(),
              "shardId": sid, "family": sorted(fusion.families(s["family"])),
              "internalName": "ATTRIBUTE_SHARD_PURE_REPTILE;1" if s["name"] == "Gecko" else "X"}
             for sid, s in ds["shards"].items()]
    return {"attribute_levelling": {"COMMON": [1, 3, 5, 6, 7, 8, 10, 14, 18, 24]}, "attributes": attrs}


def quote(buy=None, sell=None, bv=7000, sv=7000):
    """buy = lowest sell offer (insta-buy price), sell = highest buy order (insta-sell price)."""
    return {"insta_buy": buy, "insta_sell": sell, "buy_moving_week": bv, "sell_moving_week": sv}


class VerifyTest(unittest.TestCase):
    def test_families(self):
        self.assertEqual(fusion.families("Reptile, Scaled, and Serpent Family"), {"Reptile", "Scaled", "Serpent"})
        self.assertEqual(fusion.families("Bug and Trash Lover Family"), {"Bug", "Trash Lover"})
        self.assertEqual(fusion.families("Unknown Family"), set())

    def test_good_dataset_passes(self):
        ds = dataset()
        self.assertEqual(fusion.verify(ds, neu_for(ds)), ([], []))

    def test_each_check(self):
        cases = [
            (lambda d: d["shards"]["C2"].update(fuse_amount=2), "fuse amount"),
            (lambda d: d["shards"]["L1"].update(fuse_amount=2), "fuse amount"),
            (lambda d: d["shards"]["C1"].update(rarity="rare"), "doesn't match its ID"),
            (lambda d: d["recipes"]["U1"].update({"3": [["C1", "C2"]]}), "makes 3"),
            (lambda d: d["recipes"]["U2"]["1"].append(["U2", "C1"]), "outputs one of its inputs"),
            (lambda d: d["recipes"]["U1"]["2"].append(["C1", "ZZ"]), "unknown shard"),
        ]
        for mutate, text in cases:
            ds = dataset()
            mutate(ds)
            errors, _ = fusion.verify(ds, None)
            self.assertTrue(any(text in e for e in errors), (text, errors))

    def test_more_than_three_outputs(self):
        ds = dataset()
        for i in range(4):
            ds["shards"][f"R{i}"] = shard(f"Out{i}", "rare", "Unknown Family", 5)
            ds["recipes"][f"R{i}"] = {"1": [["C1", "C2"]]}
        errors, _ = fusion.verify(ds, None)
        self.assertTrue(any("outputs (at most 3" in e for e in errors), errors)

    def test_neu_cross_check(self):
        ds = dataset()
        neu = neu_for(ds)
        neu["attributes"][0]["rarity"] = "RARE"           # rarity disagrees: error
        neu["attributes"][1]["family"] = ["Spider"]        # family disagrees: warning
        neu["attributes"][2]["family"] = []                # NEU blank family: ignored
        neu["attributes"].append({"bazaarName": "SHARD_NEW", "shardId": "L9", "displayName": "New",
                                  "rarity": "LEGENDARY"})  # missing from the data: warning
        errors, warnings = fusion.verify(ds, neu)
        self.assertEqual(len(errors), 1)
        self.assertIn("rarity", errors[0])
        self.assertEqual(len(warnings), 2)

    def test_bazaar_warnings(self):
        d = fusion.compile_data(dataset(), None)
        bz = {k: quote(1, 1) for k in d["shards"] if k != "SHARD_EPS"}
        bz["SHARD_NEWONE"] = quote(1, 1)
        w = fusion.bazaar_warnings(d, bz)
        self.assertEqual(len(w), 2)


class ProfitTest(unittest.TestCase):
    def setUp(self):
        self.data = fusion.compile_data(dataset(), neu_for(dataset()))
        self.bz = {
            "SHARD_ALPHA": quote(buy=100, sell=90),
            "SHARD_BETA": quote(buy=200, sell=180),
            "SHARD_GECKO": quote(buy=50, sell=40),
            "SHARD_DELTA": quote(buy=1000, sell=900, bv=70, sv=14),
            "SHARD_EPS": quote(buy=1600, sell=1500),
            "SHARD_CHAMELEON": quote(buy=300, sell=250),
        }

    def rows(self, **kw):
        kw.setdefault("tax_pct", 0.0)
        return {(r["out"], r["a"], r["b"], r["n"]): r for r in fusion.profitable(self.data, self.bz, **kw)}

    def test_instant_formula(self):
        r = self.rows(tax_pct=1.25)[("SHARD_DELTA", "SHARD_ALPHA", "SHARD_BETA", 2)]
        self.assertAlmostEqual(r["cost"], 5 * 100 + 5 * 200)
        self.assertAlmostEqual(r["revenue"], 2 * 900 * (1 - 0.0125))
        self.assertAlmostEqual(r["profit"], 2 * 900 * 0.9875 - 1500)
        # fusions/day = min(insta-sells/day of Delta / 2, insta-buys/day of each input / 5)
        self.assertAlmostEqual(r["fpd"], min(14 / 7 / 2, 1000 / 5))
        self.assertAlmostEqual(r["profit_day"], r["profit"] * r["fpd"])

    def test_patient_prices(self):
        r = self.rows(mode="patient")[("SHARD_DELTA", "SHARD_ALPHA", "SHARD_BETA", 2)]
        self.assertAlmostEqual(r["cost"], 5 * 90 + 5 * 180)
        self.assertAlmostEqual(r["revenue"], 2 * 1000)
        self.assertAlmostEqual(r["fpd"], min(70 / 7 / 2, 1000 / 5))

    def test_same_shard_twice(self):
        r = self.rows()[("SHARD_EPS", "SHARD_ALPHA", "SHARD_ALPHA", 1)]
        self.assertAlmostEqual(r["cost"], 10 * 100)
        self.assertAlmostEqual(r["fpd"], min(7000 / 7, 1000 / 10))

    def test_reptile_multiplier(self):
        plain = self.rows()[("SHARD_DELTA", "SHARD_GECKO", "SHARD_ALPHA", 1)]
        self.assertEqual(plain["N"], 1)
        r = self.rows(reptile_pct=20)[("SHARD_DELTA", "SHARD_GECKO", "SHARD_ALPHA", 1)]
        self.assertAlmostEqual(r["N"], 1.2)
        self.assertAlmostEqual(r["revenue"], 1.2 * 900)
        self.assertAlmostEqual(r["cost"], 2 * 50 + 5 * 100)
        # Chameleon is a Reptile, and uses 1 shard
        c = self.rows(reptile_pct=10)[("SHARD_EPS", "SHARD_CHAMELEON", "SHARD_BETA", 1)]
        self.assertAlmostEqual(c["N"], 1.1)
        self.assertAlmostEqual(c["cost"], 300 + 5 * 200)
        # no reptile input: unaffected
        self.assertEqual(self.rows(reptile_pct=20)[("SHARD_DELTA", "SHARD_ALPHA", "SHARD_BETA", 2)]["N"], 2)

    def test_empty_book_skipped(self):
        self.bz["SHARD_BETA"] = quote(buy=None, sell=180)   # no sell offers: can't insta-buy
        rows = self.rows()
        self.assertNotIn(("SHARD_DELTA", "SHARD_ALPHA", "SHARD_BETA", 2), rows)
        self.bz["SHARD_DELTA"] = quote(buy=1000, sell=None)  # no buy orders: can't insta-sell
        self.assertFalse(any(k[0] == "SHARD_DELTA" for k in self.rows()))

    def test_only_positive_profit(self):
        self.assertTrue(all(r["profit"] > 0 for r in self.rows().values()))
        self.bz["SHARD_DELTA"] = quote(buy=1, sell=1)
        self.assertFalse(any(k[0] == "SHARD_DELTA" for k in self.rows()))

    def test_thin_filter(self):
        thin = fusion.thin_shards({"SHARD_BETA": 0.01, "SHARD_ALPHA": 0.5, "SHARD_GECKO": None, "OTHER": 0.0}, 0.05)
        self.assertEqual(thin, {"SHARD_BETA", "SHARD_GECKO"})
        rows = self.rows(thin=thin)
        self.assertFalse(any("SHARD_BETA" in k or "SHARD_GECKO" in k for k in rows))
        self.assertIn(("SHARD_EPS", "SHARD_ALPHA", "SHARD_ALPHA", 1), rows)

    def test_sorted_by_profit_day(self):
        pd = [r["profit_day"] for r in fusion.profitable(self.data, self.bz, tax_pct=0)]
        self.assertEqual(pd, sorted(pd, reverse=True))


class MultiStepTest(unittest.TestCase):
    """A + B -> 2 M (cheap), M + M -> T; plus a loop P + C -> 2 Q, Q + C -> 2 P."""

    def setUp(self):
        ds = {
            "shards": {
                "C1": shard("A", "common", "Unknown Family", 5),
                "C2": shard("B", "common", "Unknown Family", 5),
                "C3": shard("C", "common", "Elemental Family", 2),
                "C4": shard("P", "common", "Elemental Family", 2),
                "C5": shard("Q", "common", "Elemental Family", 2),
                "U1": shard("M", "uncommon", "Unknown Family", 5),
                "R1": shard("T", "rare", "Unknown Family", 5),
            },
            "recipes": {
                "U1": {"2": [["C1", "C2"]]},
                "R1": {"1": [["U1", "U1"]]},
                "C5": {"2": [["C4", "C3"]]},
                "C4": {"2": [["C5", "C3"]]},
            },
        }
        self.data = fusion.compile_data(ds, None)
        self.bz = {
            "SHARD_A": quote(10, 9), "SHARD_B": quote(10, 9), "SHARD_M": quote(500, 400),
            "SHARD_T": quote(9000, 8000), "SHARD_C": quote(1, 1), "SHARD_P": quote(100, 90),
            "SHARD_Q": quote(100, 90),
        }

    def test_fused_input_is_cheaper(self):
        single = {(r["out"], r["a"]): r for r in fusion.profitable(self.data, self.bz, tax_pct=0)}
        r1 = single[("SHARD_T", "SHARD_M")]
        self.assertAlmostEqual(r1["cost"], 10 * 500)
        multi = {(r["out"], r["a"]): r for r in fusion.profitable(self.data, self.bz, tax_pct=0, multi=True)}
        r = multi[("SHARD_T", "SHARD_M")]
        # c(M) = (5*10 + 5*10) / 2 = 50
        self.assertAlmostEqual(r["ua"], 50)
        self.assertAlmostEqual(r["cost"], 10 * 50)
        leaves = {l[0]: l[1] for l in r["leaves"]}
        # 10 M = 5 fusions of A + B
        self.assertAlmostEqual(leaves["SHARD_A"], 25)
        self.assertAlmostEqual(leaves["SHARD_B"], 25)
        steps = {s[0]: s for s in r["steps"]}
        self.assertAlmostEqual(steps["SHARD_M"][4], 5)
        # fusions/day limited by A: 1000/day / 25
        self.assertAlmostEqual(r["fpd"], min(7000 / 7, 1000 / 25))

    def test_loop_converges_to_fixed_point(self):
        recs = list(fusion._recipe_view(self.data, 0.0))
        cost, choice = fusion.solve_costs(recs, fusion.Market(self.bz, 0.0, "instant"))
        # c(P) = (2 c(Q) + 2 c(C)) / 2 = c(Q) + 1 and c(Q) = c(P) + 1 would diverge downwards
        # only if the loop gained shards; here each fusion turns 2 into 2, so the loop can't
        # beat buying: c(P) = min(100, c(Q) + 1), c(Q) = min(100, c(P) + 1) -> both 100.
        self.assertAlmostEqual(cost["SHARD_P"], 100)
        self.assertAlmostEqual(cost["SHARD_Q"], 100)
        # with a 50% Pure Reptile-like gain the loop does gain: check against the closed form
        recs = [(a, b, o, n, N * 1.5, fa, fb) for a, b, o, n, N, fa, fb in recs]
        cost, choice = fusion.solve_costs(recs, fusion.Market(self.bz, 0.0, "instant"))
        # c = (2c + 2)/3  -> c = 2
        self.assertAlmostEqual(cost["SHARD_P"], 2, places=5)
        self.assertAlmostEqual(cost["SHARD_Q"], 2, places=5)
        # expanding one fusion of P + C -> Q uses the loop: total bought C solves q = 2 + 2q/3·... finite
        i = next(i for i, r in enumerate(recs) if r[2] == "SHARD_Q")
        leaves, made = fusion.expand(i, recs, choice)
        self.assertEqual(set(leaves), {"SHARD_C"})
        # cost consistency: bought shards' total = 2 c(P) + 2 c(C) = 6
        self.assertAlmostEqual(leaves["SHARD_C"] * 1, 6, places=5)


class CoflnetCheckTest(unittest.TestCase):
    def test_compare(self):
        d = fusion.compile_data(dataset(), None)
        flips = [
            {"inputs": {"SHARD_ALPHA": 5, "SHARD_BETA": 5}, "output": "SHARD_DELTA", "outputCount": 2},  # ok
            {"inputs": {"SHARD_ALPHA": 10}, "output": "SHARD_EPS", "outputCount": 1},                   # ok (same shard)
            {"inputs": {"SHARD_ALPHA": 5, "SHARD_BETA": 5}, "output": "SHARD_EPS", "outputCount": 1},   # no such recipe
            {"inputs": {"SHARD_ALPHA": 5, "SHARD_BETA": 5}, "output": "SHARD_DELTA", "outputCount": 1}, # wrong count
            {"inputs": {"SHARD_GECKO": 5, "SHARD_ALPHA": 5}, "output": "SHARD_DELTA", "outputCount": 1},# wrong fuse amount
            {"inputs": {"SHARD_NEW": 5, "SHARD_ALPHA": 5}, "output": "SHARD_DELTA", "outputCount": 1},  # unknown shard
        ]
        ok, problems = fusion.coflnet_check(d, flips)
        self.assertEqual(ok, 2)
        self.assertEqual(len(problems), 4)


class ReptileProfileTest(unittest.TestCase):
    LEV = {"key": "pure_reptile", "thresholds": [1, 3, 6, 9, 13, 17, 22, 28, 36, 48]}

    def test_levels(self):
        for stacks, level in [(0, 0), (1, 1), (2, 1), (3, 2), (47, 9), (48, 10), (100, 10)]:
            r = fusion.reptile_from_profile({"attributes": {"stacks": {"pure_reptile": stacks}}}, self.LEV)
            self.assertEqual((r["level"], r["pct"]), (level, 2.0 * level), stacks)

    def test_missing(self):
        self.assertEqual(fusion.reptile_from_profile({}, self.LEV)["exposed"], False)
        r = fusion.reptile_from_profile({"attributes": {"stacks": {}}}, self.LEV)
        self.assertEqual((r["exposed"], r["pct"]), (True, 0.0))

    def test_levelling_from_neu(self):
        ds = dataset()
        lev = fusion.reptile_levelling(neu_for(ds))
        self.assertEqual(lev["thresholds"], [1, 4, 9, 15, 22, 30, 40, 54, 72, 96])


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        fusion._MEM.clear()

    def fetcher(self, ds):
        neu = neu_for(dataset())
        return lambda url: ds if url == fusion.FUSION_URL else neu

    def test_download_and_cache(self):
        d = fusion.load(self.dir, fetch=self.fetcher(dataset()))
        self.assertIn("SHARD_DELTA", d["shards"])
        self.assertTrue(os.path.exists(os.path.join(self.dir, fusion.CACHE_NAME)))
        fusion._MEM.clear()
        d2 = fusion.load(self.dir, fetch=lambda url: 1 / 0)  # fresh cache: no download
        self.assertEqual(len(d2["recipes"]), len(d["recipes"]))

    def test_rejected_download_keeps_cache(self):
        fusion.load(self.dir, fetch=self.fetcher(dataset()))
        fusion._MEM.clear()
        bad = dataset()
        bad["shards"]["C2"]["fuse_amount"] = 2
        d = fusion.load(self.dir, max_age=0, fetch=self.fetcher(bad))
        self.assertTrue(d["rejected"])
        self.assertEqual(d["shards"]["SHARD_BETA"]["fuse"], 5)  # old copy

    def test_rejected_without_cache_raises(self):
        bad = dataset()
        bad["recipes"]["U1"]["3"] = [["C1", "C2"]]
        with self.assertRaises(fusion.DatasetRejected):
            fusion.load(self.dir, fetch=self.fetcher(bad))


def payload(ts_ms, prices):
    prods = {}
    for pid, (sell_offer, buy_order, bw, sw) in prices.items():
        prods[pid] = {
            "product_id": pid,
            "buy_summary": [{"amount": 5, "pricePerUnit": sell_offer, "orders": 1}],
            "sell_summary": [{"amount": 5, "pricePerUnit": buy_order, "orders": 1}],
            "quick_status": {"productId": pid, "buyPrice": sell_offer, "sellPrice": buy_order,
                             "buyVolume": 1, "sellVolume": 1, "buyOrders": 1, "sellOrders": 1,
                             "buyMovingWeek": bw, "sellMovingWeek": sw},
        }
    return {"success": True, "lastUpdated": ts_ms, "products": prods}


class SeriesTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.base = int(time.time()) - 600
        for i, out_bo in enumerate([1000, 1100, 900]):
            db.store_snapshot(self.conn, api.parse(payload((self.base + i * 20) * 1000, {
                "SHARD_ALPHA": (100, 90, 7000, 7000),
                "SHARD_BETA": (200, 180, 7000, 7000),
                "SHARD_DELTA": (1200, out_bo, 70, 14),
            })))

    def test_raw_points(self):
        s = fusion.series(self.conn, out="SHARD_DELTA", n_eff=2, leaves={"SHARD_ALPHA": 5, "SHARD_BETA": 5},
                          mode="instant", tax_pct=0.0)
        self.assertEqual(s["mode"], "raw")
        self.assertEqual(len(s["ts"]), 3)
        self.assertEqual(s["profit"], [2 * 1000 - 1500, 2 * 1100 - 1500, 2 * 900 - 1500])
        self.assertAlmostEqual(s["fpd"][0], min(14 / 7 / 2, 1000 / 5))
        self.assertAlmostEqual(s["profit_day"][1], 700 * 1.0)

    def test_patient_and_buckets(self):
        s = fusion.series(self.conn, out="SHARD_DELTA", n_eff=2, leaves={"SHARD_ALPHA": 5, "SHARD_BETA": 5},
                          mode="patient", tax_pct=0.0, width=1)
        self.assertEqual(s["mode"], "bucket")
        self.assertEqual(set(s["profit"]), {2 * 1200 - 5 * 90 - 5 * 180})
        self.assertEqual(s["profit_hi"], s["profit"])
        self.assertEqual(sum(s["n"]), 3)

    def test_unknown_product(self):
        s = fusion.series(self.conn, out="SHARD_NOPE", n_eff=1, leaves={"SHARD_ALPHA": 5},
                          mode="instant", tax_pct=0.0)
        self.assertEqual(s["ts"], [])

    def test_hourly_means(self):
        # pack the snapshots as a finished hour, then ask for a range wide enough for hours
        old = self.base - 3 * 3600
        conn = db.connect(":memory:")
        for i in range(3):
            db.store_snapshot(conn, api.parse(payload((old + i * 20) * 1000, {
                "SHARD_ALPHA": (100, 90, 7000, 7000), "SHARD_DELTA": (1200, 1000 + 100 * i, 70, 14)})))
        db.store_snapshot(conn, api.parse(payload(self.base * 1000, {
            "SHARD_ALPHA": (100, 90, 7000, 7000), "SHARD_DELTA": (1200, 1000, 70, 14)})))
        s = fusion.series(conn, out="SHARD_DELTA", n_eff=1, leaves={"SHARD_ALPHA": 5},
                          mode="instant", tax_pct=0.0, width=2)
        self.assertEqual(s["mode"], "hour")
        self.assertAlmostEqual(s["profit"][0], 1100 - 500)  # hourly mean buy order 1100


if __name__ == "__main__":
    unittest.main()
