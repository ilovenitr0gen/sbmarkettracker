import base64
import gzip
import io
import json
import os
import struct
import tempfile
import unittest
import zipfile

from bazaar_tracker import ahapi, ahdb, ahstats, crafts, nbt, player, recipes


# ---------- a tiny NBT writer, only for building test items ----------
def _s(x):
    b = x.encode()
    return struct.pack(">H", len(b)) + b


def _tag(v):
    if isinstance(v, bool) or isinstance(v, int):
        return 3, struct.pack(">i", v)
    if isinstance(v, str):
        return 8, _s(v)
    if isinstance(v, dict):
        out = b""
        for k, x in v.items():
            t, p = _tag(x)
            out += bytes([t]) + _s(k) + p
        return 10, out + b"\x00"
    if isinstance(v, list):
        if not v:
            return 9, b"\x00" + struct.pack(">i", 0)
        t = _tag(v[0])[0]
        return 9, bytes([t]) + struct.pack(">i", len(v)) + b"".join(_tag(x)[1] for x in v)
    raise TypeError(v)


def item_bytes(extra, name="Item"):
    root = {"i": [{"id": 1, "Count": 1, "tag": {"ExtraAttributes": extra, "display": {"Name": name}}}]}
    t, p = _tag(root)
    return base64.b64encode(gzip.compress(bytes([t]) + _s("") + p)).decode()


class NBTAndKeyTest(unittest.TestCase):
    def test_roundtrip(self):
        tag = nbt.decode_item_bytes(item_bytes({"id": "HYPERION", "upgrade_level": 5}))
        self.assertEqual(tag["ExtraAttributes"], {"id": "HYPERION", "upgrade_level": 5})

    def test_bad_bytes(self):
        with self.assertRaises(nbt.NBTError):
            nbt.decode_item_bytes("bm90IGd6aXA=")

    def test_keys(self):
        k = lambda ea, name="x": ahapi.item_key(nbt.decode_item_bytes(item_bytes(ea, name)))
        self.assertEqual(k({"id": "HYPERION", "modifier": "heroic", "enchantments": {"sharpness": 6}}), "HYPERION")
        self.assertEqual(k({"id": "HYPERION", "upgrade_level": 5, "rarity_upgrades": 1}), "HYPERION;S5;R")
        self.assertEqual(k({"id": "OLD_HELM", "dungeon_item_level": 3}), "OLD_HELM;S3")
        self.assertEqual(k({"id": "ENCHANTED_BOOK", "enchantments": {"ultimate_wise": 5}}), "ENCHANTED_BOOK;ULTIMATE_WISE;5")
        self.assertEqual(k({"id": "ENCHANTED_BOOK", "enchantments": {"a": 1, "b": 2}}), "ENCHANTED_BOOK")
        pet = json.dumps({"type": "SCATHA", "tier": "LEGENDARY"})
        self.assertEqual(k({"id": "PET", "petInfo": pet}, "§7[Lvl 100] §6Scatha"), "PET;SCATHA;LEGENDARY;100")
        self.assertEqual(k({"id": "PET", "petInfo": pet}, "[Lvl 57] Scatha"), "PET;SCATHA;LEGENDARY;2-99")
        self.assertEqual(k({"id": "PET", "petInfo": pet}, "[Lvl 1] Scatha"), "PET;SCATHA;LEGENDARY;1")
        self.assertEqual(k({"id": "PET", "petInfo": pet}, "[Lvl 150] Scatha"), "PET;SCATHA;LEGENDARY;101-199")
        self.assertEqual(k({"id": "PET", "petInfo": pet}, "[Lvl 200] Scatha"), "PET;SCATHA;LEGENDARY;200")

    def test_names(self):
        self.assertEqual(ahapi.key_name("HYPERION;S7;R", {"HYPERION": "Hyperion"}), "Hyperion ✪✪✪✪✪+2 (recomb)")
        self.assertEqual(ahapi.key_name("ENCHANTED_BOOK;ULTIMATE_WISE;4", {}), "Ultimate Wise IV (book)")


def L(uuid, key, price, start=0, bin=True):
    return ahapi.Listing(uuid, key, bin, price, start, start + 3600)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ahdb.connect(os.path.join(self.tmp.name, "ah.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def scan(self, ts, listings):
        return ahdb.store_scan(self.conn, ahapi.Scan(ts * 1000, listings, 0), fetched_at=ts)

    def q(self, sql, *a):
        return self.conn.execute(sql, a).fetchall()

    def test_diff_storage_and_outcomes(self):
        self.assertTrue(self.scan(1000, [L("a", "X", 100, 990), L("b", "X", 120, 990), L("c", "Y", 5, 990)]))
        self.assertFalse(self.scan(1000, []))  # same cache update twice
        # a sells, c is removed unsold, d appears
        ahdb.store_sales(self.conn, [ahapi.Sale("a", "X", 1050, 100, True)])
        self.scan(1060, [L("b", "X", 120, 990), L("d", "X", 110, 1040)])
        out = {ahdb.uuid_str(r[0]): (r[1], r[2], r[3]) for r in self.q("SELECT uuid, closed, last_seen, outcome FROM listings")}
        self.assertEqual(out["a"], (1060, 1000, ahdb.SOLD))
        self.assertEqual(out["c"], (1060, 1000, ahdb.UNSOLD))
        self.assertEqual(out["b"], (None, None, None))
        # a sale reported after the listing was closed flips it to sold
        ahdb.store_sales(self.conn, [ahapi.Sale("c", "Y", 1055, 5, True)])
        self.assertEqual(self.q("SELECT outcome FROM listings WHERE uuid=CAST('c' AS BLOB)")[0][0], ahdb.SOLD)
        # aggregates: X changed (100,120 -> 110,120), Y vanished -> one empty row
        rows = self.q("SELECT k.key, a.ts, a.lowest_bin, a.second_bin, a.n_listings FROM agg a JOIN keys k ON k.id=a.key ORDER BY k.key, a.ts")
        self.assertEqual([tuple(r) for r in rows], [("X", 1000, 100, 120, 2), ("X", 1060, 110, 120, 2),
                                                     ("Y", 1000, 5, None, 1), ("Y", 1060, None, None, 0)])
        # nothing changes -> no new aggregate rows
        self.scan(1120, [L("b", "X", 120, 990), L("d", "X", 110, 1040)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM agg")[0][0], 4)

    def test_gap_marks_unknown_and_rewrites_aggregates(self):
        self.scan(1000, [L("a", "X", 100), L("b", "X", 200)])
        self.scan(5000, [L("b", "X", 200)])  # collector was off
        self.assertEqual(self.q("SELECT outcome FROM listings WHERE uuid=CAST('a' AS BLOB)")[0][0], ahdb.UNKNOWN)
        self.assertEqual(self.q("SELECT gap FROM scans WHERE ts=5000")[0][0], 1)
        self.scan(5060, [L("b", "X", 200)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM agg WHERE ts=5060")[0][0], 0)

    def test_prune_keeps_value_in_force(self):
        self.scan(1000, [L("a", "X", 100)])
        self.scan(1060, [L("a", "X", 100), L("b", "X", 90)])
        self.scan(9000, [L("b", "X", 90)])
        ahdb.prune(self.conn, retain_days=0, now=5000)
        rows = [tuple(r) for r in self.q("SELECT ts, lowest_bin FROM agg ORDER BY ts")]
        self.assertEqual(rows, [(5000, 90), (9000, 90)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM scans WHERE ts < 5000")[0][0], 0)

    def test_window_stats_and_underpriced(self):
        # one scan a minute for an hour; 6 sales of X at 1000; a new cheap listing at 600
        for i in range(61):
            ts = 10_000 + 60 * i
            ls = [L("x2", "X", 1100, 9000), L("x3", "X", 1200, 9000)]
            if i == 60:
                ls.append(L("cheap", "X", 600, ts - 30))
            self.scan(ts, ls)
        ahdb.store_sales(self.conn, [ahapi.Sale(f"s{i}", "X", 10_100 + 500 * i, 1000, True) for i in range(6)])
        now = 10_000 + 3600
        hours, st = ahstats.window_stats(self.conn, now)
        self.assertAlmostEqual(hours, 1.0)
        kid = self.q("SELECT id FROM keys WHERE key='X'")[0][0]
        self.assertEqual(st[kid]["sales"], 6)
        self.assertAlmostEqual(st[kid]["sales_h"], 6.0)
        self.assertEqual(st[kid]["new"], 1)          # x2/x3 started long before first seen
        self.assertEqual(st[kid]["median_sale"], 1000)
        _, rows = ahstats.underpriced(self.conn)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["uuid"], r["value"], r["value_src"]), ("cheap", 1000, "median"))
        self.assertAlmostEqual(r["profit"], 1000 * 0.99 - 600)
        self.assertAlmostEqual(r["sales_day"], 144.0)
        s = ahstats.series(self.conn, "X")
        self.assertEqual(s["steps"]["lowest_bin"][-1], 600)


    def test_series_range_keeps_value_in_force(self):
        self.scan(1000, [L("a", "X", 100, 990)])
        self.scan(1060, [L("a", "X", 100, 990), L("b", "X", 90, 1000)])
        for t in range(1120, 8000, 60):
            self.scan(t, [L("a", "X", 100, 990), L("b", "X", 90, 1000)])
        full = ahstats.series(self.conn, "X")
        self.assertEqual(full["steps"]["lowest_bin"][:2], [100, 90])
        part = ahstats.series(self.conn, "X", range_s=3600)
        now = ahstats.latest_ts(self.conn)
        self.assertEqual(part["first"], now - 3600)
        self.assertEqual(part["steps"]["ts"], [now - 3600])   # moved to the range start
        self.assertEqual(part["steps"]["lowest_bin"], [90])
        self.assertLessEqual(part["hourly"]["ts"][0], now - 3600)
        self.assertGreater(part["hourly"]["ts"][0], now - 7200)


class ValueTest(unittest.TestCase):
    def test_value_needs_a_sale(self):
        self.assertEqual(ahstats.value(14_550_000, None), (None, None))
        self.assertEqual(ahstats.value(900, 1000), (900, "bin"))
        self.assertEqual(ahstats.value(None, 1000), (1000, "median"))


class FeeTest(unittest.TestCase):
    def test_fees(self):
        self.assertAlmostEqual(ahstats.net_after_fees(500_000), 495_000)
        self.assertAlmostEqual(ahstats.net_after_fees(1_000_500), 1_000_500 * 0.99 - 500)
        self.assertAlmostEqual(ahstats.net_after_fees(50_000_000), 50e6 - 1e6 - 0.5e6)
        self.assertAlmostEqual(ahstats.net_after_fees(200_000_000), 200e6 - 5e6 - 2e6)


class RecipeTest(unittest.TestCase):
    def test_requirements(self):
        P = recipes.parse_requirements
        self.assertEqual(P("Requires: Cocoa Beans IV"), [["coll", "Cocoa Beans", 4]])
        self.assertEqual(P("Requires: Gemstone X & HotM 5"), [["coll", "Gemstone", 10], ["hotm", 5]])
        self.assertEqual(P("Requires: Enderman Slayer 7"), [["slayer", "enderman", 7]])
        self.assertEqual(P("Requires Mushroom II"), [["coll", "Mushroom", 2]])
        self.assertEqual(P("", "EMAN_4"), [["slayer", "enderman", 4]])
        self.assertEqual(P("Requires: 20 Museum Donations"), [["other", "20 Museum Donations"]])
        self.assertEqual(P(""), [])

    def test_distill(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("R/items/ENCHANTED_COCOA.json", json.dumps({
                "internalname": "ENCHANTED_COCOA", "displayname": "§aEnchanted Cocoa Beans", "itemid": "minecraft:dye",
                "crafttext": "Requires: Cocoa Beans IV",
                "recipe": {"A1": "", "A2": "INK_SACK-3:32", "B1": "INK_SACK-3:32", "B2": "INK_SACK-3:32",
                           "B3": "INK_SACK-3:32", "C2": "INK_SACK-3:32", "A3": "", "C1": "", "C3": ""},
                "recipes": [{"type": "crafting", "A2": "INK_SACK-3:32", "B1": "INK_SACK-3:32", "B2": "INK_SACK-3:32",
                             "B3": "INK_SACK-3:32", "C2": "INK_SACK-3:32", "count": 1, "overrideOutputId": "ENCHANTED_COCOA"}]}))
            z.writestr("R/items/GEM.json", json.dumps({
                "internalname": "GEM", "displayname": "Gem", "itemid": "x", "crafttext": "Requires: HotM 2",
                "recipes": [{"type": "forge", "inputs": ["A:2", "SKYBLOCK_COIN:500"], "count": 1, "duration": 3600}]}))
            z.writestr("R/constants/leveling.json", json.dumps({"HOTM": [0, 3000], "slayer_xp": {}}))
        d = recipes.distill(zipfile.ZipFile(buf))
        self.assertEqual(len(d["recipes"]), 2)  # duplicate crafting recipe dropped
        cocoa = next(r for r in d["recipes"] if r["output"] == "ENCHANTED_COCOA")
        self.assertEqual(cocoa["inputs"], {"INK_SACK-3": 160.0})
        forge = next(r for r in d["recipes"] if r["kind"] == "forge")
        self.assertEqual((forge["inputs"], forge["duration"], forge["req"]), ({"A": 2.0, "SKYBLOCK_COIN": 500.0}, 3600, [["hotm", 2]]))
        self.assertEqual(d["items"]["ENCHANTED_COCOA"]["name"], "Enchanted Cocoa Beans")


def bz(buy, sell, bw=7000, sw=7000):
    """insta_buy = lowest sell offer, insta_sell = highest buy order."""
    return {"insta_buy": buy, "insta_sell": sell, "buy_moving_week": bw, "sell_moving_week": sw}


class CraftTest(unittest.TestCase):
    def setUp(self):
        self.items = {k: {"name": k, "kind": "item"} for k in ("A", "B", "C", "OUT", "SUB")}
        self.items["WISE;5"] = {"name": "Wise V", "kind": "book"}
        R = lambda o, ins, n=1, kind="craft", req=(), dur=None: {
            "kind": kind, "output": o, "count": n, "inputs": ins, "duration": dur, "req": list(req)}
        self.data = {"items": self.items, "recipes": [
            R("OUT", {"A": 2, "SUB": 1}),                  # 0
            R("SUB", {"B": 9}),                            # 1: SUB cheaper to craft (9*1 < 20)
            R("B", {"SUB": 1}, n=9),                       # 2: reverse recipe -> cycle
            R("WISE;5", {"C": 1}, req=[["coll", "Cocoa Beans", 4]]),
            R("OUT", {"A": 1}, kind="forge", dur=7200, req=[["hotm", 3]]),
        ]}
        self.bz = {"A": bz(10, 9), "B": bz(1, 0.9), "SUB": bz(20, 18), "OUT": bz(60, 50, bw=700, sw=1400),
                   "C": bz(5, 4)}
        self.ah = {"ENCHANTED_BOOK;WISE;5": {"lowest_bin": 100, "value": 1000, "sales_day": 3}}

    def run_(self, **kw):
        rows = crafts.profitable(self.data, self.bz, self.ah, tax_pct=0, **kw)
        return {(r["output"], tuple(sorted(i["id"] for i in r["ingredients"]))): r for r in rows}

    def test_single_level_instant(self):
        rows = self.run_()
        r = rows[("OUT", ("A", "SUB"))]
        self.assertAlmostEqual(r["profit"], 50 - (2 * 10 + 20))      # sell at buy order 50
        # output insta-sells 1400/7 = 200/day; A insta-buys 1000/day / 2 = 500; SUB 1000/day
        self.assertAlmostEqual(r["crafts_day"], 200)
        book = rows[("WISE;5", ("C",))]
        self.assertEqual(book["market"], "ah")
        self.assertAlmostEqual(book["profit"], 990 - 5)

    def test_patient(self):
        r = self.run_(mode="patient")[("OUT", ("A", "SUB"))]
        self.assertAlmostEqual(r["profit"], 60 - (2 * 9 + 18))

    def test_multi_level_with_cycle(self):
        r = self.run_(multi=True)[("OUT", ("A", "SUB"))]
        self.assertAlmostEqual(r["profit"], 50 - (2 * 10 + 9))
        self.assertEqual([c["id"] for c in r["crafted"]], ["SUB"])
        # crafts/day now limited by B: 1000/day / 9 per craft
        self.assertAlmostEqual(r["crafts_day"], 1000 / 9)

    def test_forge_and_unlocks(self):
        colls = {"Cocoa Beans": {"id": "INK_SACK:3", "tiers": [75, 200, 500, 2000]}}
        locked = {"collections_api": True, "coll_tier": {"INK_SACK:3": 3}, "slayer": {}, "hotm": 2}
        rows = self.run_(kind="forge", state=locked, colls=colls)
        self.assertEqual(rows, {})
        ok = dict(locked, hotm=3)
        r = self.run_(kind="forge", state=ok, colls=colls)[("OUT", ("A",))]
        self.assertAlmostEqual(r["profit_h"], (50 - 10) / 2)
        self.assertNotIn(("WISE;5", ("C",)), self.run_(state=locked, colls=colls))
        off = dict(locked, collections_api=False)
        self.assertEqual(self.run_(state=off, colls=colls)[("WISE;5", ("C",))]["status"], player.UNVERIFIED)


class PlayerTest(unittest.TestCase):
    def test_unlock_state(self):
        colls = {"Cocoa Beans": {"id": "INK_SACK:3", "tiers": [75, 200, 500, 2000]}}
        prof = {"members": {
            "me": {"collection": {"INK_SACK:3": 1500}, "slayer": {"slayer_bosses": {"zombie": {"xp": 250}}},
                   "mining_core": {"experience": 3500}},
            "mate": {"collection": {"INK_SACK:3": 600}},
        }}
        lv = {"HOTM": [0, 3000, 9000], "slayer_xp": {"zombie": [5, 15, 200, 1000]}}
        st = player.unlock_state(prof, "me", colls, lv)
        self.assertEqual(st["coll_tier"]["INK_SACK:3"], 4)  # co-op total 2100
        self.assertEqual(st["slayer"]["zombie"], 3)
        self.assertEqual(st["hotm"], 2)
        self.assertEqual(player.check([["coll", "Cocoa Beans", 4], ["hotm", 2]], st, colls)[0], player.UNLOCKED)
        self.assertEqual(player.check([["slayer", "zombie", 4]], st, colls)[0], player.LOCKED)
        self.assertEqual(player.check([["other", "museum"]], st, colls)[0], player.UNVERIFIED)


if __name__ == "__main__":
    unittest.main()


class AHMigrationTest(unittest.TestCase):
    def test_text_uuids_become_blobs(self):
        import os, sqlite3, tempfile
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        old = sqlite3.connect(path)
        old.executescript(ahdb.SCHEMA.replace("BLOB PRIMARY KEY", "TEXT PRIMARY KEY")
                          .replace("uuid       TEXT PRIMARY KEY,      -- 16 bytes (see uuid_bytes)", "uuid       TEXT PRIMARY KEY,"))
        u = "0123456789abcdef0123456789abcdef"
        old.execute("INSERT INTO keys VALUES (1, 'X', 'X')")
        old.execute("INSERT INTO listings VALUES (?, 1, 1, 5, 0, 10, 0, NULL, NULL, NULL)", (u,))
        old.execute("INSERT INTO sales VALUES (?, 1, 5, 5, 1)", (u,))
        old.commit()
        old.close()
        conn = ahdb.connect(path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], ahdb.SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT uuid FROM listings").fetchone()[0], bytes.fromhex(u))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sales s JOIN listings l ON l.uuid = s.uuid").fetchone()[0], 1)
        self.assertEqual(ahdb.uuid_str(conn.execute("SELECT uuid FROM sales").fetchone()[0]), u)
