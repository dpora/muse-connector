"""Tests for client/identify.py: what product a listing is selling."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))

import identify  # noqa: E402


def ident(title: str, **fields) -> dict:
    return identify.identify({"title": title, **fields})


class Vehicles(unittest.TestCase):
    def test_year_make_model_trim(self):
        p = ident("2015 Toyota Camry LE")
        self.assertEqual((p["kind"], p["brand"], p["model"], p["year"], p["trim"]),
                         ("vehicle", "Toyota", "Camry", 2015, "LE"))
        self.assertEqual(p["name"], "2015 Toyota Camry LE")
        self.assertEqual(p["key"], "vehicle:toyota:camry:2015")
        self.assertEqual(p["confidence"], "high")

    def test_nickname_series_and_mileage(self):
        p = ident("2012 Chevy Silverado 1500 LT", description="85k miles, runs great")
        self.assertEqual((p["brand"], p["model"], p["trim"], p["mileage_miles"]),
                         ("Chevrolet", "Silverado", "1500 LT", 85000))

    def test_model_without_hyphen_and_year_after(self):
        p = ident("Ford F150 XLT 2018")
        self.assertEqual((p["model"], p["year"], p["trim"]), ("F-150", 2018, "XLT"))

    def test_make_inferred_from_year_and_model(self):
        p = ident("2014 Civic EX")
        self.assertEqual((p["brand"], p["model"], p["year"]), ("Honda", "Civic", 2014))
        self.assertEqual(p["confidence"], "medium")

    def test_two_digit_year(self):
        p = ident("'09 Tacoma TRD Sport")
        self.assertEqual((p["brand"], p["model"], p["year"], p["trim"]), ("Toyota", "Tacoma", 2009, "TRD Sport"))

    def test_unknown_model_after_year_and_make(self):
        p = ident("2005 Ford Freestar SEL")
        self.assertEqual((p["kind"], p["model"], p["confidence"]), ("vehicle", "Freestar", "medium"))

    def test_same_vehicle_same_key(self):
        self.assertEqual(ident("2018 Ford F-150 XLT")["key"], ident("Ford F150 Lariat 2018")["key"])

    def test_mileage_label(self):
        p = ident("2019 Jeep Wrangler Unlimited Rubicon", description="Mileage: 42,300. Within 30 miles of town")
        self.assertEqual(p["mileage_miles"], 42300)

    def test_short_distances_are_not_mileage(self):
        self.assertIsNone(ident("2015 Toyota Camry", description="I can meet within 30 miles")["mileage_miles"])

    def test_vin_with_check_digit_gives_year(self):
        p = ident("Honda Accord", description="Clean title. VIN 1HGCM82633A004352")
        self.assertEqual(p["vin"], "1HGCM82633A004352")
        self.assertEqual(p["year"], 2003)
        self.assertEqual(p["confidence"], "high")

    def test_vin_check_digit(self):
        self.assertTrue(identify.vin_check_ok("1HGCM82633A004352"))
        self.assertFalse(identify.vin_check_ok("1HGCM82643A004352"))

    def test_random_17_characters_are_not_a_vin(self):
        self.assertIsNone(ident("2015 Toyota Camry", description="code ABCDEFGH123456789")["vin"])

    def test_details_object(self):
        p = ident("Nice car", details={"make": "Subaru", "model": "Outback", "year": "2019"})
        self.assertEqual((p["kind"], p["name"], p["confidence"]), ("vehicle", "2019 Subaru Outback", "high"))

    def test_details_label_value_pairs(self):
        details = {"attributes": [{"label": "Make", "value": "Kia"}, {"label": "Model", "value": "Soul"},
                                  {"label": "Year", "value": "2016"}]}
        self.assertEqual(ident("For sale", details=details)["name"], "2016 Kia Soul")

    def test_ambiguous_makes_need_their_models(self):
        self.assertEqual(ident("2010 mini fridge")["kind"], "unknown")
        self.assertEqual(ident("16GB RAM DDR4 3200")["kind"], "unknown")
        self.assertEqual(ident("Mini Cooper S 2009")["name"], "2009 Mini Cooper S")
        self.assertEqual(ident("Ram 1500 Big Horn 2016")["key"], "vehicle:ram:1500:2016")

    def test_motorcycle(self):
        p = ident("2006 Harley Davidson Sportster 883")
        self.assertEqual((p["brand"], p["model"], p["year"]), ("Harley-Davidson", "Sportster", 2006))


class VehicleParts(unittest.TestCase):
    def test_part_for_a_vehicle(self):
        p = ident("2017 Ford F-150 tailgate")
        self.assertEqual((p["kind"], p["fits"], p["name"]),
                         ("vehicle_part", "2017 Ford F-150", "Tailgate for 2017 Ford F-150"))
        self.assertIsNone(p["key"])

    def test_part_number_is_the_key(self):
        p = ident("2015 Toyota Camry headlight", description="OEM part # 81150-06500")
        self.assertEqual(p["kind"], "vehicle_part")
        self.assertEqual(p["key"], "model:8115006500")

    def test_vehicle_with_a_part_mentioned(self):
        self.assertEqual(ident("2008 Honda Civic new engine")["kind"], "vehicle")
        self.assertEqual(ident("2015 Honda Odyssey 8 seats")["kind"], "vehicle")


class Items(unittest.TestCase):
    def test_brand_and_model_number(self):
        p = ident("Sony WH-1000XM4 headphones")
        self.assertEqual((p["kind"], p["brand"], p["model_numbers"], p["key"], p["confidence"]),
                         ("item", "Sony", ["WH-1000XM4"], "model:WH1000XM4", "high"))

    def test_vehicle_make_as_brand(self):
        p = ident("Honda EU2200i generator")
        self.assertEqual((p["kind"], p["name"]), ("item", "Honda EU2200i"))

    def test_labeled_model_number_in_description(self):
        p = ident("DeWalt drill", description="Model: DCD771C2 with 2 batteries")
        self.assertEqual((p["name"], p["key"], p["confidence"]), ("DeWalt DCD771C2", "model:DCD771C2", "high"))

    def test_product_lines(self):
        cases = {
            "iPhone 13 Pro Max 256GB unlocked": ("Apple iPhone 13 Pro Max", "line:apple:iphone13promax:256gb"),
            "Samsung Galaxy S23 Ultra 512gb": ("Samsung Galaxy S23 Ultra", "line:samsung:galaxys23ultra:512gb"),
            "RTX 3080 Ti Founders Edition": ("Nvidia RTX 3080 Ti", "line:nvidia:rtx3080ti"),
            "Trek FX 3 Disc hybrid bike": ("Trek FX 3", "line:trek:fx3"),
            "Dyson V8 Animal cordless vacuum": ("Dyson V8 Animal", "line:dyson:v8animal"),
            "PS5 Digital Edition + 2 controllers": ("Sony PS5 Digital Edition", "line:sony:ps5digitaledition"),
        }
        for title, (name, key) in cases.items():
            with self.subTest(title=title):
                p = ident(title)
                self.assertEqual((p["kind"], p["name"], p["key"]), ("item", name, key))

    def test_line_key_ignores_brand_prefix(self):
        self.assertEqual(ident("Nintendo Switch OLED with games")["key"], ident("Switch OLED")["key"])

    def test_accessories(self):
        p = ident("OtterBox case for iPhone 12")
        self.assertEqual((p["kind"], p["fits"], p["brand"]), ("accessory", "Apple iPhone 12", "Otterbox"))
        self.assertEqual(ident("Xbox Series X controller")["kind"], "accessory")
        self.assertEqual(ident("iPhone 12 with case")["kind"], "item")

    def test_sizes_and_specs_are_not_model_numbers(self):
        for title in ("10-speed road bike 54cm", "Queen bed frame 60x80", "65in TV 4K 1080p", "5 gallon bucket 2pk"):
            with self.subTest(title=title):
                self.assertEqual(ident(title)["model_numbers"], [])

    def test_everyday_words_are_not_brands(self):
        for title in ("Giant teddy bear", "Star Trek DVD collection", "Light switch covers", "5 HP outboard motor"):
            with self.subTest(title=title):
                self.assertEqual(ident(title)["kind"], "unknown")

    def test_nothing_identifiable(self):
        p = ident("Couch, great condition")
        self.assertEqual((p["kind"], p["name"], p["key"], p["confidence"]), ("unknown", None, None, "none"))


class Storage(unittest.TestCase):
    """Titles from a real "ssd" search near Denver, CO."""

    def test_storage_lines_with_capacity(self):
        cases = {
            "SanDisk Extreme Portable SSD 1TB (2,000 MB/s V3 model)": ("SanDisk Extreme Portable",
                                                                      "line:sandisk:extremeportable:1tb"),
            "Samsung 870 EVO 500GB SSD – Never Used": ("Samsung 870 EVO", "line:samsung:870evo:500gb"),
            "Samsung T7 portable SSD 4tb - Open box": ("Samsung T7", "line:samsung:t7:4tb"),
            "1TB Sandisk ultra 3d SSD": ("SanDisk Ultra 3D", "line:sandisk:ultra3d:1tb"),
            "Acer Predator GM7 1TB SSD": ("Acer Predator GM7", "line:acer:predatorgm7:1tb"),
        }
        for title, (name, key) in cases.items():
            with self.subTest(title=title):
                p = ident(title)
                self.assertEqual((p["kind"], p["name"], p["key"]), ("item", name, key))

    def test_capacity_is_storage_not_ram(self):
        self.assertEqual(ident("Apple Mac mini, 2TB SSD storage, 16GB RAM, M1")["capacity"], "2TB")
        self.assertEqual(ident("MacBook 512 SSD and 16 GB Ram")["capacity"], "512GB")
        self.assertIsNone(ident("SSD for PS5 512GB, 1TB, 2TB")["capacity"])  # several: can't tell

    def test_ssd_in_a_computer_is_a_spec(self):
        for title in ("MacBook 512 SSD and 16 GB Ram", "Apple iMac 24” M1 | 256GB SSD | 8GB RAM",
                      "Apple MacBook Air M3 – 16GB RAM / 512GB SSD"):
            with self.subTest(title=title):
                self.assertEqual(ident(title)["kind"], "item")

    def test_ssd_for_a_console_is_an_accessory(self):
        p = ident("SSD for PS5 512GB, 1TB, 2TB - GTA6 ready")
        self.assertEqual((p["kind"], p["name"], p["key"]), ("accessory", "SSD for Sony PS5", None))
        p = ident("Pny Teamgroup 22.30 ssd 2tb steamdeck")
        self.assertEqual((p["kind"], p["brand"], p["fits"]), ("accessory", "PNY", "Valve Steam Deck"))

    def test_laptop_is_named_for_its_own_line_not_its_gpu(self):
        p = ident("ASUS ROG Strix G16 (2025), RTX 5080, Core Ultra 9 275HX, 32GB DDR5, 1TB SSD")
        self.assertEqual((p["name"], p["capacity"]), ("Asus ROG Strix G16", "1TB"))

    def test_custom_pc_is_named_by_its_parts(self):
        p = ident("Custom Gaming PC | Ryzen 5 2600 | GTX 1070 8GB | 16GB RAM | 500GB SSD")
        self.assertEqual(p["name"], "Gaming PC with AMD Ryzen 5 2600, Nvidia GTX 1070")
        self.assertIsNone(p["key"])

    def test_brand_and_model_number(self):
        self.assertEqual(ident("Patriot P320 256GB PCIe Gen 3x4 M.2 2280 SSD")["name"], "Patriot P320")
        self.assertEqual(ident("SanDisk 8TB Extreme Portable SSD",
                               description="model SDSSDE61-8T00.")["model_numbers"], ["SDSSDE61-8T00"])


class Electronics(unittest.TestCase):
    def key(self, title: str) -> str | None:
        return ident(title)["key"]

    def test_more_product_lines(self):
        self.assertEqual(self.key("Bose QC45 headphones"), "line:bose:quietcomfort45")
        self.assertEqual(self.key("Bose QuietComfort 45"), "line:bose:quietcomfort45")
        self.assertEqual(self.key("Canon EOS R6 body"), "line:canon:eosr6")
        self.assertEqual(self.key("DJI Mini 3 Pro"), "line:dji:mini3pro")
        self.assertEqual(self.key("Garmin Fenix 7"), "line:garmin:fenix7")
        self.assertEqual(self.key("Logitech MX Master 3S"), "line:logitech:mxmaster3s")
        self.assertEqual(self.key("Beats Studio Pro"), "line:beats:studiopro")
        self.assertIsNone(self.key("Studio Pro"))   # needs the brand

    def test_generations(self):
        self.assertEqual(self.key("AirPods Pro 2nd generation"), "line:apple:airpodspro2")
        self.assertEqual(self.key("Apple AirPods Pro (2nd Gen)"), "line:apple:airpodspro2")
        self.assertEqual(self.key("Sonos Beam (Gen 2)"), "line:sonos:beam2")
        self.assertEqual(self.key("iPad 9th generation 64GB"), "line:apple:ipad9:64gb")
        self.assertEqual(self.key("Samsung 990 Pro 1TB PCIe Gen 4 NVMe"), "line:samsung:990pro:1tb")  # not a generation

    def test_graphics_cards_by_card_makers(self):
        for title in ("EVGA RTX 3070 FTW3", "MSI GeForce RTX 3070 Gaming X Trio",
                      "ASUS ROG Strix GeForce RTX 3070 OC graphics card"):
            p = ident(title)
            self.assertEqual((p["key"], p["category"]), ("line:nvidia:rtx3070", "component"), title)
        self.assertEqual(ident("ASUS ROG Strix G16 gaming laptop RTX 4070")["category"], "computer")

    def test_the_device_is_not_its_own_accessory(self):
        self.assertEqual(ident("Sony PS5 Slim Digital Edition 1TB Video Game Console")["kind"], "item")
        self.assertEqual(ident("Meta Quest 3 128GB VR Headset only")["kind"], "item")
        self.assertEqual(ident("Meta Quest 3 head strap")["kind"], "accessory")


class AddProducts(unittest.TestCase):
    def test_every_listing_gets_a_product(self):
        result = {"data": [{"listing_id": "1", "title": "2015 Toyota Camry"}, {"listing_id": "2"}, "junk"]}
        identify.add_products(result)
        self.assertEqual(result["data"][0]["product"]["kind"], "vehicle")
        self.assertEqual(result["data"][1]["product"]["kind"], "unknown")
        self.assertEqual(result["data"][2], "junk")

    def test_listing_details_results(self):
        result = {"listings": [{"listing_id": "1", "title": "Sony WH-1000XM4"}]}
        identify.add_products(result)
        self.assertEqual(result["listings"][0]["product"]["brand"], "Sony")

    def test_odd_field_types_do_not_raise(self):
        listing = {"title": 12345, "description": None, "details": "{not parsed}"}
        self.assertEqual(identify.identify(listing)["kind"], "unknown")
        result = {"data": [{"title": ["a list"], "details": {"a": {"b": {"c": {"d": {"e": "deep"}}}}}}]}
        identify.add_products(result)
        self.assertIn("product", result["data"][0])

    def test_client_finds_identify_in_isolated_mode(self):
        # python -I leaves the script's folder off sys.path; mpbridge.py must still import identify.
        proc = subprocess.run([sys.executable, "-I", str(ROOT / "client" / "mpbridge.py"), "--help"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_command_line(self):
        job = {"status": "done", "result": {"data": [{"listing_id": "1", "title": "2014 Civic EX"}]}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            path.write_text(json.dumps(job), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(identify.main([str(path)]), 0)
        self.assertIn("2014 Honda Civic EX", out.getvalue())
        self.assertIn("vehicle:honda:civic:2014", out.getvalue())


if __name__ == "__main__":
    unittest.main()
