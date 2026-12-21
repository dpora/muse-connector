"""Tests for client/market.py: electronics market value from eBay and the rest of the search."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "demo"))

import identify  # noqa: E402
import market  # noqa: E402

CLIENT_ID, SECRET = "test-app-id", "test-cert-id"


def item(title: str, price: float, ship: float | None = None) -> dict:
    out = {"title": title, "price": {"value": f"{price:.2f}", "currency": "USD"}}
    if ship is not None:
        out["shippingOptions"] = [{"shippingCost": {"value": f"{ship:.2f}", "currency": "USD"}}]
    return out


# What the stand-in eBay returns, by (query, conditionIds).
CATALOG = {
    ("Samsung 870 EVO 500GB", "1000"): [
        item("Samsung 870 EVO 500GB SATA III 2.5\" SSD MZ-77E500B/AM", 45),
        item("NEW Samsung 870 EVO 500GB Internal SSD", 48),
        item("Samsung 870 EVO 500 GB SSD sealed", 47, ship=3),
        item("Samsung 870 EVO 500GB", 52),
        item("Samsung 870 EVO 500GB SSD", 55),
        item("Lot of 5 Samsung 870 EVO 500GB SSD", 220),          # a lot
        item("Samsung 870 EVO 1TB SSD", 89),                       # wrong size
        item("Samsung 870 EVO 250GB 500GB 1TB 2TB", 40),           # several sizes
        item("Samsung 870 QVO 500GB", 41),                         # different model
        item("Samsung 870 EVO 500GB SSD enclosure case", 12),      # accessory
    ],
    ("Crucial P3 1TB", "3000"): [
        item("Crucial P3 1TB NVMe M.2 2280 SSD", 50),
        item("Crucial P3 1TB PCIe Gen3 NVMe", 52, ship=4),
        item("Crucial P3 1TB used", 58),
    ],
    # The model number finds enough on its own.
    ("WD20EZAZ", "3000"): [
        item("WD Blue 2TB WD20EZAZ 3.5\" HDD", 40),
        item("Western Digital WD20EZAZ", 45),                      # no size: the model number fixes it
        item("WD20EZAZ 2TB 5400rpm", 50),
        item("WD20EZAZ 1TB", 20),                                  # wrong size
    ],
    # Too few for the model number, so the product line is searched next.
    ("ST1000LM048", "3000"): [item("Seagate ST1000LM048 2.5\" laptop", 30)],
    ("Seagate Barracuda 1TB", "3000"): [
        item("Seagate BarraCuda 1TB 2.5\" Laptop Hard Drive ST1000LM048", 28),
        item("Seagate Barracuda 1TB HDD 5400RPM", 32),
        item("Seagate BarraCuda Q5 1TB NVMe SSD", 70),             # an SSD
        item("Seagate Barracuda 1TB 7200 RPM", 35),
    ],
    # Other electronics: eBay titles must be the same product.
    ("Apple iPhone 13 Pro 128GB", "3000"): [
        item("Apple iPhone 13 Pro 128GB Graphite Unlocked", 300),
        item("iPhone 13 Pro 128 GB Sierra Blue (T-Mobile) Good", 280),
        item("Apple iPhone 13 Pro - 128GB - Silver (Unlocked) A2483", 320),
        item("Apple iPhone 13 Pro Max 128GB Unlocked", 380),             # the Max
        item("Apple iPhone 13 Pro 256GB Unlocked", 350),                 # another size
        item("Apple iPhone 13 Pro 128GB 256GB 512GB All Colors", 290),   # several sizes
        item("Apple iPhone 13 Pro 128GB iCloud Locked for parts", 90),   # not a working phone
        item("OtterBox case for iPhone 13 Pro", 25),                     # an accessory
    ],
    ("RTX 3080", "3000"): [
        item("EVGA GeForce RTX 3080 FTW3 Ultra 10GB GDDR6X", 480),
        item("ASUS ROG Strix GeForce RTX 3080 OC 10GB Graphics Card", 520),
        item("NVIDIA GeForce RTX 3080 Founders Edition 10GB", 500),
        item("MSI GeForce RTX 3080 Ti Gaming X Trio 12GB", 650),         # the Ti
        item("Lenovo Legion 7 Gaming Laptop i9 RTX 3080 32GB", 1100),    # a laptop with one
    ],
    ("Sony PS5 Slim Digital Edition", "3000"): [
        item("Sony PlayStation 5 Slim Digital Edition 1TB Console", 380),
        item("PS5 Slim Digital Edition Video Game Console White", 360),
        item("Sony PS5 Digital Edition Slim CFI-2015", 400),
        item("Sony PS5 Slim Disc Edition 1TB", 450),                     # not digital
        item("PS5 Slim Digital Edition bundle with 3 games", 470),       # a bundle
    ],
    ("Sony WH-1000XM4", "3000"): [
        item("Sony WH-1000XM4 Wireless Noise Canceling Headphones Black", 110),
        item("Sony WH1000XM4/B Over-Ear Headphones", 120),
        item("SONY WH-1000XM4 Silver", 100),
        item("Sony WH-1000XM5 Wireless Headphones", 220),               # the next model
        item("Replacement ear pads for Sony WH-1000XM4", 15),          # an accessory
    ],
    ("Apple MacBook Air M1", "3000"): [
        item("Apple MacBook Air 13\" M1 8GB 256GB 2020", 380),
        item("MacBook Air M1 2020 8GB RAM 512GB SSD Space Gray", 420),
        item("Apple MacBook Air M1 16GB 256GB", 400),
        item("Apple MacBook Air 13\" 2019 i5 8GB 128GB", 200),            # an Intel one
        item("Apple MacBook Air M2 2022 8GB 256GB", 600),               # the M2
    ],
}


class FakeEbay(BaseHTTPRequestHandler):
    calls: list = []
    fail = False

    def log_message(self, *args):
        pass

    def _json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
        self.calls.append(("token", body))
        if self.path != "/identity/v1/oauth2/token" or self.headers.get("Authorization") != expected \
                or "grant_type=client_credentials" not in body:
            return self._json(401, {"error": "invalid_client"})
        self._json(200, {"access_token": "tok", "expires_in": 7200})

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        self.calls.append(("search", q.get("q", [""])[0], q.get("filter", [""])[0],
                           self.headers.get("X-EBAY-C-MARKETPLACE-ID")))
        if self.fail:
            return self._json(500, {"errors": [{"message": "boom"}]})
        if url.path != "/buy/browse/v1/item_summary/search" or self.headers.get("Authorization") != "Bearer tok":
            return self._json(401, {})
        cond = q["filter"][0].split("conditionIds:{")[1].split("}")[0]
        self._json(200, {"itemSummaries": CATALOG.get((q["q"][0], cond), [])})


class WithFakeEbay(unittest.TestCase):
    def setUp(self):
        FakeEbay.calls = []
        FakeEbay.fail = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeEbay)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "prices.json"
        self.ebay = market.Ebay(CLIENT_ID, SECRET, api=f"http://127.0.0.1:{self.server.server_address[1]}",
                                cache_path=self.cache)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()


def result(*listings: tuple[str, str, str]) -> dict:
    res = {"data": [{"listing_id": str(i), "title": t, "price": p, "condition": c}
                    for i, (t, p, c) in enumerate(listings)]}
    return identify.add_products(res)


class Rules(unittest.TestCase):
    def test_condition_groups(self):
        self.assertEqual(market.condition_group("New"), "new")
        self.assertEqual(market.condition_group("Used - Like New"), "like_new")
        for cond in ("Used - Good", "Used - Fair", "Used", None, ""):
            self.assertEqual(market.condition_group(cond), "used")

    def test_comparable_titles(self):
        ok = market.comparable
        self.assertTrue(ok("Samsung 870 EVO 500GB SATA SSD", ["870", "evo"], 500))
        self.assertTrue(ok("Samsung 870EVO 500 GB", ["870", "evo"], 500))
        self.assertFalse(ok("Samsung 870 EVO 1TB", ["870", "evo"], 500))
        self.assertFalse(ok("Samsung 870 EVO 500GB 1TB 2TB", ["870", "evo"], 500))
        self.assertFalse(ok("Lot of 3 Samsung 870 EVO 500GB", ["870", "evo"], 500))
        self.assertFalse(ok("Samsung 870 QVO 500GB", ["870", "evo"], 500))
        self.assertFalse(ok("Samsung 870 EVO 500GB FOR PARTS", ["870", "evo"], 500))
        self.assertTrue(ok("WD Black SN850P 1TB NVMe SSD for PS5 Console", ["ps5"], 1000))

    def test_price_stats_drop_outliers(self):
        stats = market.price_stats([40, 45, 50, 55, 60, 5, 400])
        self.assertEqual(stats["median"], 50)
        self.assertEqual(stats["count"], 5)

    def test_verdicts(self):
        self.assertEqual(market.verdict(25, 50, 45, 55), "well below market")
        self.assertEqual(market.verdict(40, 50, 45, 55), "below market")
        self.assertEqual(market.verdict(52, 50, 45, 55), "around market")
        self.assertEqual(market.verdict(70, 50, 45, 55), "above market")
        # The middle band is at least 10% either side of the median.
        self.assertEqual(market.verdict(54, 50, 50, 50), "around market")

    def test_queries(self):
        res = result(("Samsung 870 EVO 500GB SSD", "$35", "New"),
                     ("1Tb Nvme ssd 100% health", "$95", "Used - Good"),
                     ("1TB NVMe M.2 pulled from laptop", "$60", "Used"),
                     ("Pny 2230 ssd 2tb steamdeck", "$320", "Used - Like New"),
                     ("SSD for PS5 512GB, 1TB, 2TB", "$150", "New"),
                     ("ASUS ROG Strix G16, RTX 5080, 1TB SSD", "$1,900", "Used"),
                     ("Couch", "$50", "Used"))
        queries = [market.build_query(l) for l in res["data"]]
        self.assertEqual(queries[0][:2], ("Samsung 870 EVO 500GB", "same model"))
        self.assertEqual(queries[1][0], "1TB NVMe SSD")
        self.assertEqual(queries[2][0], "1TB NVMe SSD")
        self.assertEqual(queries[3][0], "Steam Deck SSD 2TB")
        self.assertIsNone(queries[4])   # several sizes: nothing to price
        # A laptop: priced as that laptop, with its graphics card and storage, not as a drive.
        self.assertEqual(queries[5][:2], ("Asus ROG Strix G16 RTX 5080 1TB",
                                          "same model, graphics and size; other specs vary"))
        self.assertIsNone(queries[6])


class DriveKinds(unittest.TestCase):
    def kind(self, title: str) -> str | None:
        return market.drive_kind(result((title, "$1", "Used"))["data"][0])

    def test_kind_from_title_model_number_or_line(self):
        self.assertEqual(self.kind("Samsung 870 EVO 500GB SSD"), "ssd")
        self.assertEqual(self.kind("Samsung 1TB SSD hard drive"), "ssd")            # SSD words win
        self.assertEqual(self.kind("Seagate 500 GB 2.5inch HDD"), "hdd")
        self.assertEqual(self.kind("HPE 1TB 7.2K 2.5\" Internal"), "hdd")
        self.assertEqual(self.kind("WD 2TB 5400RPM"), "hdd")
        self.assertEqual(self.kind("1TB micro sd"), "card")
        self.assertEqual(self.kind("WD Blue 2TB WD20EZAZ"), "hdd")                  # from the model number
        self.assertEqual(self.kind("Seagate Barracuda 1TB"), "hdd")                 # from the line
        self.assertIsNone(self.kind("Crucial P3 1TB"))

    def test_part_numbers(self):
        self.assertEqual(market.part_number("WD3200MLBP-00"), "WD3200MLBP")
        self.assertEqual(market.part_number("MZ-77E500B/AM"), "MZ-77E500B")
        self.assertEqual(market.part_number("SDSSDE81-1T00"), "SDSSDE81-1T00")
        for vague in ("HNDJ7", "870", "M630", ""):
            self.assertIsNone(market.part_number(vague))

    def test_lookups_go_from_model_number_to_line_to_generic(self):
        lookups = market.build_lookups(result(("Seagate Barracuda 1TB ST1000LM048 laptop hard drive", "$20",
                                               "Used"))["data"][0])
        self.assertEqual([(x.query, x.basis) for x in lookups],
                         [("ST1000LM048", "same model number"), ("Seagate Barracuda 1TB", "same model"),
                          ("1TB hard drive", "generic drive of this size and type")])
        self.assertTrue(lookups[0].size_optional)
        self.assertTrue(all(x.kind == "hdd" for x in lookups))
        self.assertEqual(market.build_lookups(result(("1TB micro sd", "$9", "Used"))["data"][0])[-1].query,
                         "1TB microSD card")
        # A server full of drives is a computer, not a drive.
        self.assertEqual(market.build_lookups(result(("Dell PowerEdge Server with x25 1.2TB 10K SAS", "$900",
                                                      "Used"))["data"][0]), [])

    def test_results_of_another_kind_dont_count(self):
        ok = market.comparable
        self.assertTrue(ok("WD Blue 2TB 3.5 HDD", ["blue"], 2000, "hdd"))
        self.assertFalse(ok("WD Blue 2TB NVMe SSD", ["blue"], 2000, "hdd"))
        self.assertFalse(ok("WD Blue 2TB SA510 2.5\" SATA", ["blue"], 2000, "hdd"))   # nothing says hard drive
        self.assertFalse(ok("WD Blue 2TB 3.5 HDD", ["blue"], 2000, "ssd"))
        self.assertFalse(ok("WD My Passport 2TB portable HDD Blue", ["blue"], 2000, "hdd", internal=True))
        self.assertTrue(ok("WD My Passport 2TB portable HDD Blue", ["blue"], 2000, "hdd"))
        self.assertTrue(ok("SanDisk Extreme 1TB microSDXC", ["microsd"], 1000, "card"))
        self.assertFalse(ok("SanDisk Extreme 1TB Portable SSD", ["extreme"], 1000, "card"))
        # A model number fixes the size: titles may leave it out, but not contradict it.
        self.assertTrue(ok("Seagate ST1000LM048", ["st1000lm048"], 1000, "hdd", size_optional=True))
        self.assertFalse(ok("Seagate ST1000LM048 2TB", ["st1000lm048"], 1000, "hdd", size_optional=True))
        self.assertFalse(ok("Seagate ST1000LM048", ["st1000lm048"], 1000, "hdd"))


class Electronics(unittest.TestCase):
    def lookups(self, title: str) -> list:
        return market.build_lookups(result((title, "$1", "Used"))["data"][0])

    def test_lookups(self):
        phone = self.lookups("iPhone 13 Pro 128GB unlocked")
        self.assertEqual([(x.query, x.basis) for x in phone],
                         [("Apple iPhone 13 Pro 128GB", "same model and size"),
                          ("Apple iPhone 13 Pro", "same model; size not always stated")])
        self.assertEqual(phone[0].line, ("apple", "13", "iphone", "pro"))
        self.assertEqual([(x.query, x.basis) for x in self.lookups("Sony WH-1000XM4 headphones")],
                         [("Sony WH-1000XM4", "same model number")])
        laptop = self.lookups("Dell XPS 13 9310 i7 16GB 13.4\" 2021")
        self.assertEqual([(x.query, x.basis) for x in laptop],   # 16GB is memory, not storage
                         [("Dell XPS 13 9310 i7 2021",
                           "same model, model code, processor, year and screen size; other specs vary")])
        self.assertEqual((laptop[0].chips, laptop[0].codes, laptop[0].years), (("i7",), ("9310",), ("2021",)))
        # Not electronics, not identified, or not a single item: nothing to price.
        for title in ("Trek Marlin 7 mountain bike", "Couch", "OtterBox case for iPhone 13 Pro"):
            self.assertEqual(self.lookups(title), [], title)

    def test_same_product_word_order_and_filler(self):
        sig = lambda t: market.product_signature(identify.identify({"title": t}))  # noqa: E731
        self.assertEqual(sig("PS5 Slim Digital Edition"), sig("PlayStation 5 Digital Edition Slim"))
        self.assertEqual(sig("Bose QC45"), sig("Bose QuietComfort 45 QC45 headphones"))
        self.assertEqual(sig("AirPods Pro 2nd generation"), sig("Apple AirPods Pro (2nd Gen)"))
        self.assertNotEqual(sig("RTX 3080"), sig("RTX 3080 Ti"))
        self.assertNotEqual(sig("iPhone 13 Pro"), sig("iPhone 13 Pro Max"))

    def test_comparable(self):
        ok = market.product_comparable
        [phone] = self.lookups("iPhone 12 64GB")[:1]
        self.assertTrue(ok("Apple iPhone 12 64GB Black Unlocked", phone))
        self.assertTrue(ok("Apple iPhone 12 64GB 4GB RAM Black", phone))                  # RAM beside storage
        self.assertFalse(ok("Apple iPhone 12 Mini 64GB", phone))
        self.assertFalse(ok("Apple iPhone 12 64GB cracked screen", phone))
        self.assertFalse(ok("Apple iPhone 12 64GB Blacklisted", phone))
        [tv] = self.lookups("Samsung 65 inch QLED TV QN65Q80B")
        self.assertTrue(ok("Samsung QN65Q80BAFXZA 65\" QLED 4K Smart TV", tv))           # region suffix
        self.assertFalse(ok("Samsung QN65Q80B QN65Q80A QN65Q86AF Speaker Set", tv))       # fits several
        self.assertFalse(ok("Samsung QN65Q80BAFXZA T-Con Board", tv))
        [mac] = self.lookups("MacBook Pro 2019 16 inch i9 16GB 512GB")
        self.assertTrue(ok("Apple MacBook Pro 16\" 2019 i9 2.3GHz 32GB 1TB", mac))
        self.assertTrue(ok("Apple MacBook Pro 16-inch i9 16GB", mac))                     # no year given
        self.assertFalse(ok("Apple MacBook Pro 15\" 2019 i9 32GB", mac))                  # another screen
        self.assertFalse(ok("Apple MacBook Pro 16\" 2023 M2 Pro", mac))
        [gaming] = self.lookups("Lenovo Legion 5 RTX 4070 gaming laptop")
        # The listing names only the graphics card: results may name a processor too.
        self.assertTrue(ok("Lenovo Legion 5 i7-13700HX RTX 4070 16GB 1TB", gaming))
        self.assertFalse(ok("Lenovo Legion 5 RTX 4060 16GB 512GB", gaming))


class EbayPricing(WithFakeEbay):
    def test_model_number_first(self):
        res = result(("WD Blue 2TB WD20EZAZ", "$30", "Used"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertEqual((m["query"], m["basis"], m["drive"]), ("WD20EZAZ", "same model number", "hard drive"))
        self.assertEqual((m["ebay"]["count"], m["ebay"]["prices"]), (3, [40, 45, 50]))
        self.assertNotIn("tried", m)
        self.assertEqual([c[1] for c in FakeEbay.calls if c[0] == "search"], ["WD20EZAZ"])

    def test_too_few_for_the_model_number_tries_the_line(self):
        res = result(("Seagate Barracuda 1TB ST1000LM048 laptop hard drive", "$20", "Used"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertEqual((m["query"], m["basis"]), ("Seagate Barracuda 1TB", "same model"))
        self.assertEqual(m["ebay"]["prices"], [28, 32, 35])            # the SSD is left out
        self.assertEqual(m["tried"], [{"query": "ST1000LM048", "count": 1},
                                      {"query": "Seagate Barracuda 1TB", "count": 3}])
        self.assertEqual((m["verdict"], m["compared_with"]), ("below market", "eBay"))   # $20 vs $32

    def test_new_drive_below_market(self):
        res = result(("Samsung 870 EVO 500GB SSD – Never Used", "$35", "New"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertEqual((m["condition"], m["price"], m["compared_with"]), ("new", 35.0, "eBay"))
        self.assertEqual(m["ebay"]["count"], 5)            # the lot, wrong sizes and case are left out
        self.assertEqual(m["ebay"]["median"], 50)          # 45, 48, 50 (47 + 3 shipping), 52, 55
        self.assertEqual(m["ebay"]["prices"], [45, 48, 50, 52, 55])
        self.assertEqual((m["verdict"], m["vs_market_pct"]), ("below market", -30))
        self.assertTrue(m["ebay"]["url"].startswith("https://www.ebay.com/sch/i.html?"))
        search = [c for c in FakeEbay.calls if c[0] == "search"][0]
        self.assertIn("conditionIds:{1000}", search[2])
        self.assertIn("buyingOptions:{FIXED_PRICE}", search[2])
        self.assertEqual(search[3], "EBAY_US")

    def test_used_condition_and_cache(self):
        res = result(("Crucial P3 1TB NVMe M.2 SSD", "$80", "Used - Good"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertEqual((m["condition"], m["ebay"]["median"], m["verdict"]), ("used", 56, "above market"))
        self.assertIn("conditionIds:{3000}", [c for c in FakeEbay.calls if c[0] == "search"][0][2])
        # Same drive again, from a fresh client reading the cache file: no new eBay calls.
        calls = len(FakeEbay.calls)
        again = market.Ebay(CLIENT_ID, SECRET, api="http://127.0.0.1:1", cache_path=self.cache)
        market.add_market(result(("Crucial P3 1TB", "$50", "Used")), again)
        self.assertEqual(len(FakeEbay.calls), calls)

    def test_like_new_includes_open_box(self):
        market.add_market(result(("Crucial P3 1TB", "$50", "Used - Like New")), self.ebay)
        self.assertIn("conditionIds:{1500|3000}", [c for c in FakeEbay.calls if c[0] == "search"][0][2])

    def test_one_lookup_per_drive_and_condition(self):
        market.add_market(result(("Crucial P3 1TB", "$50", "Used"), ("Crucial P3 1TB NVMe", "$55", "Used - Good"),
                                 ("Crucial P3 1TB", "$60", "Used - Fair")), self.ebay)
        self.assertEqual(len([c for c in FakeEbay.calls if c[0] == "search"]), 1)
        self.assertEqual(len([c for c in FakeEbay.calls if c[0] == "token"]), 1)

    def test_ebay_failure_does_not_break_the_result(self):
        FakeEbay.fail = True
        res = result(("Samsung 870 EVO 500GB SSD", "$35", "New"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertIn("eBay HTTP 500", m["ebay"]["error"])
        self.assertIsNone(m["verdict"])

    def test_electronics(self):
        res = result(("iPhone 13 Pro 128GB unlocked", "$250", "Used - Good"),
                     ("EVGA RTX 3080 FTW3 graphics card", "$400", "Used"),
                     ("PS5 Slim Digital Edition", "$500", "Used"),
                     ("Sony WH-1000XM4 headphones", "$105", "Used"),
                     ("MacBook Air M1 8GB 256GB", "$300", "Used"))
        market.add_market(res, self.ebay)
        got = {r["title"]: r["market"] for r in res["data"]}
        phone = got["iPhone 13 Pro 128GB unlocked"]
        self.assertEqual((phone["basis"], phone["ebay"]["prices"], phone["drive"]),
                         ("same model and size", [280, 300, 320], None))   # not the Max, 256GB, parts or case
        self.assertEqual((phone["verdict"], phone["vs_market_pct"]), ("below market", -17))
        self.assertEqual(got["EVGA RTX 3080 FTW3 graphics card"]["ebay"]["prices"], [480, 500, 520])
        self.assertEqual(got["PS5 Slim Digital Edition"]["ebay"]["prices"], [360, 380, 400])
        self.assertEqual(got["PS5 Slim Digital Edition"]["verdict"], "above market")
        self.assertEqual(got["Sony WH-1000XM4 headphones"]["ebay"]["prices"], [100, 110, 120])
        mac = got["MacBook Air M1 8GB 256GB"]
        self.assertEqual((mac["query"], mac["ebay"]["prices"]), ("Apple MacBook Air M1", [380, 400, 420]))

    def test_too_few_matches_falls_back_to_local(self):
        res = result(("Samsung T7 2TB portable SSD", "$200", "Used"), ("Samsung T7 2TB", "$120", "Used"),
                     ("Samsung T7 portable 2TB", "$130", "Used - Good"), ("Samsung T7 2TB SSD", "$125", "Used"))
        market.add_market(res, self.ebay)
        m = res["data"][0]["market"]
        self.assertEqual(m["ebay"]["count"], 0)
        self.assertEqual((m["local"], m["compared_with"], m["verdict"]),
                         ({"median": 125, "count": 3}, "this search", "above market"))


class LocalOnly(unittest.TestCase):
    def test_no_ebay_keys_still_compares_within_the_search(self):
        res = result(("Crucial P3 1TB", "$50", "Used"), ("Crucial P3 1TB NVMe", "$60", "Used"),
                     ("Crucial P3 1TB M.2", "$100", "Used"), ("Crucial P3 1TB SSD", "$55", "Used"),
                     ("Couch", "$40", "Used"))
        market.add_market(res, None)
        self.assertEqual(res["data"][2]["market"]["verdict"], "above market")
        self.assertIsNone(res["data"][2]["market"]["ebay"])
        self.assertNotIn("market", res["data"][4])

    def test_too_few_local_listings_show_a_median_but_no_verdict(self):
        res = result(("Crucial P3 1TB", "$50", "Used"), ("Crucial P3 1TB NVMe", "$60", "Used"),
                     ("Crucial P3 1TB M.2", "$100", "Used"))
        market.add_market(res, None)
        m = res["data"][0]["market"]
        self.assertEqual((m["local"], m["verdict"]), ({"median": 80, "count": 2}, None))
        market.add_market(alone := result(("Crucial P3 1TB", "$50", "Used")), None)
        self.assertIsNone(alone["data"][0]["market"]["local"])

    def test_load_ebay(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "c.json"
            cfg.write_text(json.dumps({"url": "x", "client_key": "y"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertIsNone(market.load_ebay(str(cfg)))
                cfg.write_text(json.dumps({"ebay_client_id": "a", "ebay_client_secret": "b"}), encoding="utf-8")
                self.assertEqual(market.load_ebay(str(cfg), cache_path=None).client_id, "a")
            with mock.patch.dict(os.environ, {"EBAY_CLIENT_ID": "e", "EBAY_CLIENT_SECRET": "f"}):
                self.assertEqual(market.load_ebay(str(Path(tmp) / "none.json"), cache_path=None).client_id, "e")


class DemoServer(WithFakeEbay):
    def test_finished_jobs_carry_market_values(self):
        import server  # noqa: E402

        listing = {"listing_id": "1", "title": "Samsung 870 EVO 500GB SSD", "price": "$35", "condition": "New"}

        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({"status": "done", "result": {"data": [listing]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        bridge = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
        threading.Thread(target=bridge.serve_forever, daemon=True).start()
        demo = server.make_server(f"http://127.0.0.1:{bridge.server_address[1]}", "k" * 40, 0, ebay=self.ebay)
        threading.Thread(target=demo.serve_forever, daemon=True).start()
        try:
            port = demo.server_address[1]
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/jobs/00000000-0000-4000-8000-000000000001",
                                         headers={"X-MPBridge-Demo": "1"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                job = json.loads(resp.read())
        finally:
            demo.shutdown()
            demo.server_close()
            bridge.shutdown()
            bridge.server_close()
        m = job["result"]["data"][0]["market"]
        self.assertEqual((m["verdict"], m["ebay"]["median"]), ("below market", 50))


if __name__ == "__main__":
    unittest.main()
