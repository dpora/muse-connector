"""Tests for the photo-text pass in identify.py and for client/photos.py.

The OCR engine is a stand-in, so these run without PaddleOCR. The label lines
are what PaddleOCR read from real Marketplace listing photos, slips included.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "demo"))

import identify  # noqa: E402
import photos  # noqa: E402

WD_PURPLE = ["WesternDigital.", "www.wdc.com", "8TB", "WD85PURZ", "SATA 6Gb/S SC HA520", "S/N:QX7RM52K",
             "MDL:WD85PURZ-85C4WYO", "24 X 7 systems", "Made in Thailand", "12 DEC 2025", "WD Purple",
             "Surveillance Hard Drive"]
SKYHAWK = ["-SkyHawk", "ST 400OVX0O0", "SN: XQKRWTBP", "PN: 2AG166-500", "FW:CV11", "DOM: 110C2021",
           "seagate.com", "4TB", "SATA AF"]
HPE = ["Hewlett Packard", "Enterprise", "1TB 7.2K SATA", "HPE MODEL: MM1000GFJTE", "ST2000NX0253",
       "HPE P/N: 832510-001", "SN: K815MPRT", "ST1000NX0423", "Date: 19487"]
BIWIN = ["1234500067890123", "CE FC ROHS", "BIWIN", "AS423"]


def ident(title: str, lines: list[str] | None = None, **extra) -> dict:
    listing = {"title": title, **extra}
    if lines is not None:
        listing["photo_text"] = lines
    return identify.identify(listing)


class PhotoText(unittest.TestCase):
    def test_label_names_a_vague_drive(self):
        p = ident("8 TB Hard Drive", WD_PURPLE)
        self.assertEqual((p["name"], p["key"], p["capacity"], p["confidence"]),
                         ("Western Digital Purple WD85PURZ", "model:WD85PURZ", "8TB", "high"))
        self.assertIn("model number", p["from_photo"])
        self.assertIn("photo: brand, product line, model number", p["evidence"])

    def test_ocr_slips_in_model_numbers(self):
        p = ident("4 TB Hard drives for sale", SKYHAWK)
        self.assertEqual((p["brand"], p["model_numbers"][0], p["key"]), ("Seagate", "ST4000VX000", "model:ST4000VX000"))
        self.assertNotIn("2AG166-500", p["model_numbers"][:1])

    def test_oem_label_picks_the_drive_of_the_listed_size(self):
        p = ident('Hewlett-Packard Enterprise 1TB 7.2K 2.5" Internal SATA Hard Drive', HPE)
        self.assertEqual(p["model_numbers"][0], "ST1000NX0423")

    def test_model_on_a_line_of_its_own(self):
        p = ident("512gb solid state drive", BIWIN)
        self.assertEqual((p["name"], p["capacity"]), ("BIWIN AS423", "512GB"))

    def test_color_is_not_a_brand(self):
        p = ident("512GB USB 3.0 Flash Drive", ["USB3.0-512GB-Purple"])
        self.assertIsNone(p["brand"])
        self.assertNotIn("from_photo", p)

    def test_title_wins_and_a_different_capacity_is_reported(self):
        p = ident("Seagate Barracuda 1TB hard drive", ["SEAGATE", "BARRACUDA", "SOOGB"])
        self.assertEqual(p["capacity"], "1TB")
        self.assertEqual(p["mismatch"], ["capacity: title says 1TB, label says 500GB"])

    def test_capacity_slips_and_unlikely_sizes(self):
        self.assertEqual(identify._photo_capacity(["1T8"]), "1TB")
        self.assertEqual(identify._photo_capacity(["SOOGB"]), "500GB")
        self.assertIsNone(identify._photo_capacity(["12GB"]))      # a misread 512GB, not a drive size
        self.assertIsNone(identify._photo_capacity(["ATB"]))       # 1TB or 4TB: don't guess
        self.assertIsNone(identify._photo_capacity(["1TB", "2TB"]))
        self.assertIsNone(identify._photo_capacity(["1TB 7.2K SATA"]))

    def test_serials_and_regulatory_models_are_not_model_numbers(self):
        p = ident("Seagate hard drive", ["SEAGATE", "SN: ST1000AB123", "Reg. Model: STR009", "ST1000LM035"])
        self.assertEqual(p["model_numbers"], ["ST1000LM035"])

    def test_computers_and_accessories_ignore_photo_text(self):
        for title in ("Dell laptop 1TB SSD i7", "Case for iPhone 13"):
            self.assertEqual(ident(title, WD_PURPLE), ident(title))

    def test_known_title_keeps_its_key(self):
        before = ident("Samsung 870 EVO 500GB SSD")
        after = ident("Samsung 870 EVO 500GB SSD", ["SAMSUNG", "MZ-77E500", "500GB"])
        self.assertEqual(after["key"], before["key"])
        self.assertIn("MZ77E500", [identify._squash(n).upper() for n in after["model_numbers"]])

    def test_no_photo_text_changes_nothing(self):
        for lines in (None, [], ["", " "]):
            self.assertEqual(ident("1TB NVMe SSD", lines)["name"], ident("1TB NVMe SSD")["name"])


class TitleFixes(unittest.TestCase):
    def test_pc_and_laptop_hard_drives_are_drives(self):
        for title in ("Western Digital 2TB WD20EZAZ PC Hard Drive", "Toshiba 500GB Laptop Hard Drive MQ01ACF050"):
            self.assertEqual(ident(title)["category"], "storage", title)
        self.assertEqual(ident("Dell laptop 1TB SSD i7")["category"], "computer")
        self.assertEqual(ident("1TB NVMe M.2 pulled from laptop")["category"], "storage")

    def test_rpm_is_not_a_model_number(self):
        self.assertNotIn("5400RPM", ident('3.5" 500GB Western Digital HDD 5400RPM')["model_numbers"])


# ---------------------------------------------------------------- the reader

class Images(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b"fake jpeg " + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeEngine:
    """Answers by the photo's file name; can be slowed down or made to fail."""

    def __init__(self, texts: dict, delay: float = 0, fail: bool = False):
        self.texts, self.delay, self.fail, self.calls = texts, delay, fail, 0

    def __call__(self, data: bytes) -> list:
        self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("ocr broke")
        name = re.search(rb"/(\w+)\.jpg", data).group(1).decode()
        return [(t, 0.95) for t in self.texts.get(name, [])] + [("n0ise", 0.3)]


class WithImages(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Images)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        patcher = mock.patch.object(photos, "IMAGE_RE", re.compile(r"^http://127\.0\.0\.1:\d+/"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "photos.json"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def result(self) -> dict:
        res = {"data": [
            {"listing_id": "11", "title": "8 TB Hard Drive", "image_url": f"{self.base}/p/wd.jpg?oh=x"},
            {"listing_id": "12", "title": "Samsung 870 EVO 500GB SSD MZ-77E500", "image_url": f"{self.base}/p/s.jpg?oh=x"},
            {"listing_id": "13", "title": "2015 Toyota Camry LE", "image_url": f"{self.base}/p/car.jpg?oh=x"},
            {"listing_id": "14", "title": "Dell laptop 1TB SSD i7", "image_url": f"{self.base}/p/pc.jpg?oh=x"},
            {"listing_id": "15", "title": "Hard drive", "image_url": "https://evil.example/p/x.jpg?oh=x"},
        ]}
        return identify.add_products(res)


class Reader(WithImages):
    def test_reads_drives_and_unclear_listings_only(self):
        engine = FakeEngine({"wd": WD_PURPLE})
        reader = photos.PhotoReader(self.cache, engine=engine)
        res = self.result()
        counts = reader.apply(res, wait=True)
        self.assertEqual(counts, {"read": 3, "pending": 0})        # the drive, the SSD, the bad link
        self.assertEqual(engine.calls, 2)                         # the bad link is never fetched
        self.assertEqual(res["data"][0]["photo_text"], WD_PURPLE)  # low-score lines dropped
        for i in (2, 3, 4):
            self.assertNotIn("photo_text", res["data"][i])
        identify.add_products(res)
        self.assertEqual(res["data"][0]["product"]["key"], "model:WD85PURZ")

    def test_cache_means_each_photo_is_read_once(self):
        photos.PhotoReader(self.cache, engine=FakeEngine({"wd": WD_PURPLE})).apply(self.result(), wait=True)
        again = FakeEngine({})
        res = self.result()
        photos.PhotoReader(self.cache, engine=again).apply(res, wait=True)
        self.assertEqual(again.calls, 0)
        self.assertEqual(res["data"][0]["photo_text"], WD_PURPLE)
        self.assertIn("error", json.loads(self.cache.read_text(encoding="utf-8"))["15:x.jpg"])

    def test_background_reading(self):
        engine = FakeEngine({"wd": WD_PURPLE}, delay=0.2)
        reader = photos.PhotoReader(self.cache, engine=engine)
        first = reader.apply(self.result(), wait=False)
        self.assertEqual(first["pending"], 3)
        self.assertEqual(reader.apply(self.result(), wait=False)["pending"], 3)  # not queued twice
        reader._queue.join()
        res = self.result()
        self.assertEqual(reader.apply(res, wait=False), {"read": 3, "pending": 0})
        self.assertEqual(engine.calls, 2)
        self.assertEqual(res["data"][0]["photo_text"], WD_PURPLE)

    def test_ocr_failure_never_raises(self):
        reader = photos.PhotoReader(None, engine=FakeEngine({}, fail=True))
        res = self.result()
        self.assertEqual(reader.apply(res, wait=True)["read"], 3)
        self.assertNotIn("photo_text", res["data"][0])

    def test_not_installed_does_nothing(self):
        with mock.patch.object(photos, "paddle_installed", return_value=False):
            reader = photos.PhotoReader(self.cache)
        self.assertFalse(reader.available)
        self.assertEqual(reader.apply(self.result(), wait=True), {"read": 0, "pending": 0})


class DemoServer(WithImages):
    def test_photos_fill_in_on_later_polls(self):
        import server

        listing = {"listing_id": "21", "title": "8 TB Hard Drive", "price": "$90", "condition": "Used",
                   "image_url": f"{self.base}/p/wd.jpg?oh=x"}

        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({"status": "done", "result": {"data": [dict(listing)]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        bridge = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
        threading.Thread(target=bridge.serve_forever, daemon=True).start()
        reader = photos.PhotoReader(self.cache, engine=FakeEngine({"wd": WD_PURPLE}, delay=0.2))
        demo = server.make_server(f"http://127.0.0.1:{bridge.server_address[1]}", "k" * 40, 0, reader=reader)
        threading.Thread(target=demo.serve_forever, daemon=True).start()

        def poll() -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{demo.server_address[1]}/api/jobs/00000000-0000-4000-8000-000000000001",
                headers={"X-MPBridge-Demo": "1"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())["result"]

        try:
            first = poll()
            reader._queue.join()
            second = poll()
        finally:
            demo.shutdown()
            demo.server_close()
            bridge.shutdown()
            bridge.server_close()
        self.assertEqual(first["photos"], {"read": 0, "pending": 1})
        self.assertIsNone(first["data"][0]["product"]["key"])
        self.assertEqual(second["photos"], {"read": 1, "pending": 0})
        self.assertEqual(second["data"][0]["product"]["key"], "model:WD85PURZ")


if __name__ == "__main__":
    unittest.main()
