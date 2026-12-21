#!/usr/bin/env python3
"""Market value for electronics listings, and how each listing's price compares.

For every listing that identify.py names as an electronics product (a drive,
phone, console, graphics card, laptop, headphones, camera, ...), this looks up
what the same product sells for on eBay in the same condition, and what the
other listings of it in the same search are asking. It adds a "market" object
to the listing:

    {"query": "ST1000LM035", "condition": "used", "price": 35.0,
     "basis": "same model number", "drive": "hard drive",
     "ebay": {"median": 42.0, "low": 38.0, "high": 49.0, "count": 14,
              "prices": [31.5, 38.0, ...], "url": "https://www.ebay.com/sch/i.html?..."},
     "local": {"median": 40.0, "count": 2},
     "vs_market_pct": -17, "verdict": "below market", "compared_with": "eBay"}

Drives (product.category "storage", with a capacity): searches go from most to
least exact, stopping at the first with 3+ matches: the drive's model number
when it has one (from the title or the photo label, "ST1000LM035"), then its
product line ("Seagate Barracuda 1TB"), then any drive of the same size and
kind ("1TB hard drive"). "tried" lists them when more than one ran. The kind
(SSD, hard drive or memory card) comes from the title's words, the model number
or the product line, and eBay results of another kind don't count.

Other electronics: the search is the product's name ("Apple iPhone 13 Pro
128GB", "RTX 3080", "Sony WH-1000XM4"), and each eBay title is run through
identify.py too: it counts only if it's the same product (an iPhone 13 Pro Max,
an RTX 3080 Ti, a case or a laptop with that card doesn't), the same storage
size when the listing gives one, and one working unit (not for parts, locked,
cracked, a lot or a bundle). A product known only by a model number ("Samsung
QN65Q80B") is matched by that number. Laptops and desktops are also matched on
the processor and graphics card, model code ("XPS 13 9310"), year and screen
size the listing names; their other specs vary, and basis says so.

"prices" holds every matching eBay price, for a chart.

condition follows the listing: New is compared with new items on eBay, Used -
Like New with open-box and used ones, every other used condition with used ones.
verdict is "well below market" (under 60% of the median: a deal, or worth
checking it's genuine), "below market", "around market" or "above market",
judged against the middle half of eBay prices, or the local median when eBay
had too few matches. Drives the identifier couldn't name ("1TB NVMe SSD") are
priced as a generic drive of that size and type, and say so in "basis".

eBay prices are current asking prices (buy-it-now, US, shipping included), not
sold prices: eBay's sold-price API is restricted. Lookups are cached for 6
hours (the most eBay's API licence allows) in ~/.mpbridge-prices.json.

eBay keys: create a keyset at developer.ebay.com (Production), then put its
App ID and Cert ID in .mpbridge.json (in the project folder, or your home
folder) as "ebay_client_id" and
"ebay_client_secret", or set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET. Without
keys, only the local comparison runs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from identify import identify
from settings import config_path as _config_file

EBAY_API = "https://api.ebay.com"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
USER_AGENT = "mpbridge-client/1.0"
CACHE_PATH = Path.home() / ".mpbridge-prices.json"
CACHE_TTL = 6 * 3600          # eBay's API licence: listing data shown may be at most 6 hours old
MATCH_RULES = 5             # bump when comparable() changes, so cached results are redone
MIN_EBAY_MATCHES = 3
MIN_LOCAL_MATCHES = 2          # to show the local median
MIN_LOCAL_FOR_VERDICT = 3      # to judge a price by local listings alone

# Facebook's conditions -> our groups -> eBay condition IDs
# (1000 New, 1500 New other/open box, 3000 Used).
EBAY_CONDITIONS = {"new": "1000", "like_new": "1500|3000", "used": "3000"}
EBAY_URL_CONDITIONS = {"new": "1000", "like_new": "1500|3000", "used": "3000"}

# An eBay result with any of these isn't one drive of the kind we're pricing.
# ("SSD for laptop" and "SSD for PS5" are fine: those are drives.)
EXCLUDE_RE = re.compile(
    r"(?<![a-z])(lot|lots|bundle|bulk|qty|quantity|\d+[\s-]?pack|pcs|\d+\s?x\s|case|enclosure|adapter|"
    r"caddy|bracket|heatsink|heat\s?sink|cable|dock|for\s?parts|not\s?working|broken|dead|faulty|read\s?only|"
    r"empty|box\s?only|label|sticker|screws?)(?![a-z])", re.I)
CAPACITY_IN_TEXT_RE = re.compile(r"(?<![\w.])(\d{1,4}(?:\.\d)?)\s?(gb|tb)(?![a-z])", re.I)


class MarketError(Exception):
    pass


# ------------------------------------------------------------------ helpers


def condition_group(condition: object) -> str:
    """"New" -> new, "Used - Like New" -> like_new, anything else -> used."""
    text = str(condition or "").lower()
    if "like new" in text or "open box" in text:
        return "like_new"
    if text.strip() in ("new", "brand new", "new - sealed") or text.startswith("new"):
        return "new"
    return "used"


def _gb(value: str, unit: str) -> float:
    return float(value) * (1000 if unit.lower() == "tb" else 1)


def _capacity_gb(capacity: str | None) -> float | None:
    m = CAPACITY_IN_TEXT_RE.fullmatch((capacity or "").replace(" ", ""))
    return _gb(m.group(1), m.group(2)) if m else None


def drive_type(title: str) -> str:
    """"NVMe SSD", "SATA SSD", "portable SSD" or "SSD", from a listing title."""
    t = title.lower()
    if re.search(r"portable|external|usb", t):
        return "portable SSD"
    if re.search(r"nvme|m\.2|pcie|gen\s?[345]", t):
        return "NVMe SSD"
    if re.search(r"sata|2\.5", t):
        return "SATA SSD"
    return "SSD"


# What kind of drive a title is about. SSD words win over hard-drive words ("SSD hard drive").
CARD_RE = re.compile(r"(?<![a-z])(micro\s?sd\w*|sd\s?cards?|sdxc|sdhc|tf\s?cards?|memory\s?cards?|"
                     r"cf\s?cards?|cfexpress)(?![a-z])", re.I)
SSD_RE = re.compile(r"(?<![a-z])(ssds?|solid\s?state|nvme|m\.2|pcie)(?![a-z])", re.I)
HDD_RE = re.compile(r"(?<![a-z])(hdds?|hard\s?(?:disk|drive)s?|\d{4,5}\s?rpm|rpm|(?:5\.4|5\.9|7\.2|10|15)\s?k)"
                    r"(?![a-z])", re.I)
# Part numbers that say what the drive is: ST1000DM010, WD20EZAZ, MQ01ACF050, HUS726T4TALA6L4 are
# hard drives; MZ-77E500, CT1000MX500SSD1, SDSSDE81, WDS500G2B0A are SSDs.
HDD_PART_RE = re.compile(r"^(ST\d{3,5}[A-Z]{2}\d|WD\d{2,5}[A-Z]{4}|(MQ|MG|DT|HDW)\d{2}[A-Z]|HU[ASHC]\d)", re.I)
SSD_PART_RE = re.compile(r"^(MZ-?[0-9A-Z]|CT\d{3,4}[A-Z]|SDSSD|WDS\d|SA400|SNV|SKC|ZP\d)", re.I)
# Product lines that are hard drives unless the title says SSD.
HDD_LINE_RE = re.compile(r"(?<![a-z])(barracuda|skyhawk|ironwolf|exos|purple|my\s?book|elements|easystore|"
                         r"expansion|my\s?passport|one\s?touch|rugged|g-?drive)(?![a-z])", re.I)
PORTABLE_RE = re.compile(r"portable|external|usb", re.I)
EXTERNAL_LINE_RE = re.compile(r"(?<![a-z])(my\s?book|elements|easystore|expansion|my\s?passport|one\s?touch|"
                              r"rugged|g-?drive)(?![a-z])", re.I)
# A model number worth searching by on its own: 6+ letters and digits, with 2+ of each ("ST4000VX000").
PART_NUMBER_RE = re.compile(r"^(?=(?:.*\d){2})(?=(?:.*[A-Z]){2})[A-Z0-9-]{6,20}$")
KIND_LABEL = {"ssd": "SSD", "hdd": "hard drive", "card": "memory card"}


def title_kind(title: str) -> str | None:
    """"card", "ssd" or "hdd" from the words in a title, or None."""
    if CARD_RE.search(title):
        return "card"
    if SSD_RE.search(title):
        return "ssd"
    if HDD_RE.search(title):
        return "hdd"
    return None


def drive_kind(listing: dict) -> str | None:
    """What a drive listing is selling: from its title, then its model numbers, then its product line."""
    product = listing.get("product") if isinstance(listing.get("product"), dict) else {}
    title = str(listing.get("title") or "")
    kind = title_kind(title)
    if kind:
        return kind
    for number in product.get("model_numbers") or []:
        if HDD_PART_RE.match(str(number)):
            return "hdd"
        if SSD_PART_RE.match(str(number)):
            return "ssd"
    if HDD_LINE_RE.search(f"{title} {product.get('name') or ''}"):
        return "hdd"
    return None


def part_number(number: object) -> str | None:
    """A model number cleaned for searching ("WD3200MLBP-00" -> "WD3200MLBP"), or None if too vague."""
    text = re.sub(r"/[A-Z]{2,3}$", "", str(number or "").strip().upper())   # MZ-77E500B/AM: region
    text = re.sub(r"^([A-Z0-9-]{6,}?)-\d{2}[A-Z0-9]*$", r"\1", text)          # WD3200MLBP-00D4SAT0: build
    return text if PART_NUMBER_RE.match(text) else None


class Lookup(NamedTuple):
    """One eBay search, and what a result must look like to count."""
    query: str
    basis: str
    required: tuple[str, ...]     # each "a|b": one of them must be in the squashed title
    capacity_gb: float | None
    kind: str | None = None       # titles of another kind of drive (or a card) don't count
    size_optional: bool = False   # a model number fixes the size, so titles may leave it out
    internal: bool = False        # an internal hard drive: external/portable ones don't count
    # Other electronics (mode "product"): eBay titles are run through identify.py and must name
    # the same product (line, from product_signature), or contain the model number (part).
    mode: str = "drive"
    line: tuple[str, ...] = ()
    part: str = ""
    chips: tuple[str, ...] = ()   # a computer's processor: results must name the same one
    codes: tuple[str, ...] = ()   # a computer's model codes: results must have them all
    years: tuple[str, ...] = ()   # a computer's model year: results that give a year must match it
    screens: tuple[str, ...] = ()  # its screen size in whole inches: the same rule


# ------------------------------------------------------------------ other electronics

# Brands whose identified products get priced (drives are priced by the rules above).
ELECTRONICS_BRANDS = {
    "Apple", "Samsung", "Sony", "LG", "Microsoft", "Nintendo", "Google", "Dell", "HP", "Lenovo", "Asus", "Acer",
    "MSI", "Razer", "Alienware", "Logitech", "Corsair", "SteelSeries", "HyperX", "Bose", "JBL", "Beats", "Sonos",
    "Sennheiser", "Skullcandy", "Canon", "Nikon", "Fujifilm", "Panasonic", "Olympus", "GoPro", "DJI", "Garmin",
    "Fitbit", "Vizio", "TCL", "Hisense", "Roku", "Amazon", "Nvidia", "AMD", "Intel", "Valve", "Meta", "Oculus",
    "Dyson", "Shark", "iRobot", "Roborock", "Ring", "Nest", "Arlo", "Wyze", "Eufy", "Anker", "Epson", "Brother",
    "Ubiquiti", "Netgear", "Synology", "Gigabyte", "ASRock", "EVGA", "Zotac", "NZXT", "Sapphire", "XFX",
    "PowerColor", "PNY", "Roland", "Korg",
}
_ELECTRONICS_SLUGS = {re.sub(r"[^a-z0-9]", "", b.lower()) for b in ELECTRONICS_BRANDS}
# An eBay result with any of these isn't one working unit of the product.
PRODUCT_EXCLUDE_RE = re.compile(
    r"(?<![a-z])(lot|lots|bundle|bulk|\d+[\s-]?pack|pcs|for\s?parts|parts\s?only|parts\s?or\s?repair|repair|"
    r"not\s?working|non[\s-]?working|broken|dead|faulty|as[\s-]?is|cracked|damaged|icloud\s?locked|"
    r"activation\s?locked|blacklist(?:ed)?|bad\s?(?:esn|imei)|empty\s?box|box\s?only|no\s?power|logic\s?board|"
    r"housing|replacement|screen\s?only|dummy|fake|replica|read\s?description|manual\s?only|defective|issues?|"
    r"no\s?face\s?id|no\s?touch\s?id|parts|boards?|backlight|strips?|t-?con|panel|shell|bezel|back\s?glass|"
    r"facial\s?interface|(?:controller|remote|case|charger|cable|strap|band|stand|dock|box|manual|battery|lens|"
    r"cover|screen|neck|base|legs?)s?\s?only)(?![a-z])", re.I)
# A computer's processor and graphics, which set most of its price: "M1", "M2 Pro", "i7", "Ultra 7",
# "Ryzen 5", "RTX 4070".
GPU_CHIP = r"(?:rtx|gtx)\s?\d{3,4}(?:\s?ti)?|rx\s?\d{4}(?:\s?xt)?"
CHIP_RE = re.compile(r"(?<![a-z0-9])(m[1-5](?:\s?(?:pro|max|ultra))?|i[3579]|(?:core\s?)?ultra\s?[579]|"
                     rf"ryzen\s?[3579]|{GPU_CHIP})(?![a-z0-9])", re.I)


def chips(title: str) -> tuple[str, ...]:
    """("m1",) for "MacBook Air M1 8GB", ("i7", "rtx4070") for "Legion 5 i7-13700HX RTX 4070"."""
    return tuple(sorted({re.sub(r"\s|core", "", m.lower()) for m in CHIP_RE.findall(title)}))


def _chip_name(chip: str) -> str:
    """"m2pro" -> "M2 Pro", "i7" -> "i7", "ultra7" -> "Ultra 7", "ryzen5" -> "Ryzen 5", "rtx4070ti" -> "RTX 4070 Ti"."""
    m = re.match(r"^(m\d)(\w*)$", chip)
    if m:
        return " ".join(x for x in (m.group(1).upper(), m.group(2).title()) if x)
    m = re.match(r"^(rtx|gtx|rx)(\d+)(\w*)$", chip)
    if m:
        return " ".join(x for x in (m.group(1).upper(), m.group(2), m.group(3).upper() if m.group(3) == "xt"
                                    else m.group(3).title()) if x)
    return chip if chip.startswith("i") else re.sub(r"(\d)", r" \1", chip).title()


def _chip_words(cpu: tuple[str, ...]) -> list[str]:
    gpu = any(re.match(r"rtx|gtx|rx", c) for c in cpu)
    return (["processor"] if len(cpu) > gpu else []) + (["graphics"] if gpu else [])


# A computer's model code ("XPS 13 9310", "ThinkPad T480", "HP 15-dy2795wm"): results must have it too.
MODEL_CODE_RE = re.compile(r"(?<![a-z0-9.])([a-z]{0,2}\d{3,4}[a-z]{0,2})(?![a-z0-9])", re.I)
UNIT_END_RE = re.compile(r"(gb|tb|mb|hz|w|mm|p|k|in|nm|mah)$", re.I)
YEAR_RE = re.compile(r"(?<![\d.])(20[012]\d)(?![\d.])")


def model_codes(title: str, brand: str | None) -> tuple[str, ...]:
    codes = set()
    title = re.sub(GPU_CHIP, " ", title, flags=re.I)   # "RTX 4070" is a spec, not the model
    for token in MODEL_CODE_RE.findall(title):
        if YEAR_RE.fullmatch(token) or UNIT_END_RE.search(token) or re.fullmatch(r"\d{3}", token):
            continue  # a year, a size ("512GB", "1080p"), or a bare 3-digit number
        if brand == "Apple" and re.fullmatch(r"a\d{4}", token, re.I):
            continue  # Apple's A-numbers are often left out; the chip and year say enough
        codes.add(_squash(token))
    return tuple(sorted(codes))


def years(title: str) -> tuple[str, ...]:
    return tuple(sorted(set(YEAR_RE.findall(title))))


SCREEN_RE = re.compile(r"(?<![\d.])(1\d|[2-9]\d)(?:\.\d)?\s?(?:\"|”|''|-?\s?inch(?:es)?\b|in\b)", re.I)


def screens(title: str) -> tuple[str, ...]:
    """("16",) for 'MacBook Pro 16" 2019', ("15",) for "15.4-inch": whole inches."""
    return tuple(sorted(set(SCREEN_RE.findall(title))))


def _and(words: list[str]) -> str:
    """["model", "processor", "year"] -> "model, processor and year"."""
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


# Words that don't change which product it is ("PS5 Digital Edition" = "PS5 Digital").
SIGNATURE_NOISE = {"edition", "version", "disc", "console", "the", "system"}
RAM_SIZE_GB = 32   # in a phone or tablet title, sizes under this beside the storage are RAM ("12GB/256GB")


def product_signature(product: dict) -> tuple[str, ...]:
    """Which product an identified listing is, ignoring word order and filler:
    ("sony", "digital", "ps5", "slim") for "PS5 Slim Digital Edition" and "PlayStation 5 Digital Edition Slim"."""
    key = str(product.get("key") or "")
    if not key.startswith("line:"):
        return ()
    brand = key.split(":")[1]
    text = str(product.get("model") or product.get("name") or "").lower()
    text = re.sub(r"\bplaystation\s?(\d)\b", r"ps\1", text)
    text = re.sub(r"\bps\s(\d)\b", r"ps\1", text)
    words = {w for w in re.findall(r"[a-z0-9]+", text) if w not in SIGNATURE_NOISE and w != brand}
    words.discard("nintendo")   # "Nintendo Switch OLED" = "Switch OLED"
    return (brand, *sorted(words))   # a set: "QuietComfort 45 QC45" = "QuietComfort 45"


def _part_re(part: str, suffix: bool = False) -> re.Pattern:
    """"wh1000xm4" matches "WH-1000XM4", "WH1000XM4" and "WH 1000XM4", but not "WH-1000XM45".
    With suffix, a region or color code may follow: "QN65Q80B" matches "QN65Q80BAFXZA"."""
    tail = r"(?:[a-z]{2,}[a-z0-9]*)?" if suffix else ""
    return re.compile(r"(?<![a-z0-9])" + r"[-\s.]?".join(re.escape(c) for c in part) + tail + r"(?![a-z0-9])",
                      re.I)


def _product_lookups(listing: dict, product: dict) -> list[Lookup]:
    """The eBay searches for an identified electronics item that isn't a drive."""
    key = str(product.get("key") or "")
    if product.get("kind") != "item" or product.get("category") == "storage" or not key:
        return []
    brand_slug = key.split(":")[1] if key.startswith("line:") else ""
    if product.get("brand") not in ELECTRONICS_BRANDS and brand_slug not in _ELECTRONICS_SLUGS:
        return []
    computer = product.get("category") == "computer"
    cap_gb = _capacity_gb(product.get("capacity"))
    if computer and cap_gb and cap_gb < RAM_SIZE_GB:
        cap_gb = None   # a laptop's "16GB" is its memory, not its storage
    name = str(product.get("name") or "")
    if product.get("category") == "component" and product.get("model"):
        name = str(product["model"])   # "RTX 3080", whoever made the card ("EVGA RTX 3080")
    if key.startswith("line:"):
        sig = product_signature(product)
        title = str(listing.get("title") or "")
        # A computer: the processor, model code and year narrow it down ("XPS 13 9310 i7", "MacBook Air M1").
        cpu, codes, yrs, scr = ((chips(title), model_codes(title, product.get("brand")), years(title),
                                 screens(title)) if computer else ((), (), (), ()))
        query = " ".join([name, *(c.upper() for c in codes), *(_chip_name(c) for c in cpu), *yrs])
        same = ["model"] + (["model code"] if codes else []) + _chip_words(cpu) + (
            ["year"] if yrs else []) + (["screen size"] if scr else [])
        vary = "; other specs vary" if computer else ""
        spec = dict(mode="product", line=sig, chips=cpu, codes=codes, years=yrs, screens=scr)
        if cap_gb:
            return [Lookup(f"{query} {product['capacity']}", f"same {_and(same + ['size'])}{vary}", (), cap_gb,
                           **spec),
                    Lookup(query, f"same {_and(same)}; size not always stated{vary}", (), cap_gb,
                           size_optional=True, **spec)]
        return [Lookup(query, f"same {_and(same)}{vary}", (), None, **spec)]
    numbers = product.get("model_numbers") or []
    part = _squash(str(numbers[0])) if numbers else ""
    if key.startswith("model:") and len(part) >= 4:
        return [Lookup(name, "same model number", (), cap_gb, size_optional=True, mode="product", part=part)]
    return []


def product_comparable(title: str, lookup: Lookup) -> bool:
    """Is this eBay title one working unit of the same product (and size, when it has one)?"""
    if PRODUCT_EXCLUDE_RE.search(title):
        return False
    found = identify({"title": title})
    if lookup.part:
        if not _part_re(lookup.part, suffix=True).search(title) or found.get("kind") not in ("item", "unknown"):
            return False  # "Ear pads for WH-1000XM4" is an accessory
        prefix = lookup.part[:3]
        if any(not _squash(t).startswith(lookup.part) and _squash(t).startswith(prefix)
               for t in re.findall(r"[A-Za-z0-9-]{5,}", title)):
            return False  # "QN65Q80B QN65Q80A QN65Q86AF Speaker Set": a part that fits several models
    elif found.get("kind") != "item" or product_signature(found) != lookup.line:
        return False      # an iPhone 13 Pro Max when pricing a 13 Pro, a case, a laptop with that GPU
    if lookup.chips:
        found_chips = chips(title)
        for is_gpu in (False, True):   # processor and graphics each: the same, when the listing names one
            want = {c for c in lookup.chips if bool(re.match(r"rtx|gtx|rx", c)) == is_gpu}
            if want and want != {c for c in found_chips if bool(re.match(r"rtx|gtx|rx", c)) == is_gpu}:
                return False  # an Intel MacBook Air when pricing an M1, a 4060 laptop when pricing a 4070 one
    if any(not _part_re(code).search(title) for code in lookup.codes):
        return False      # an XPS 13 9350 when pricing a 9310
    if lookup.years and years(title) and set(years(title)) != set(lookup.years):
        return False      # a 2017 MacBook Pro when pricing a 2019 one (no year given is fine)
    if lookup.screens and screens(title) and screens(title) != lookup.screens:
        return False      # a 15" MacBook Pro when pricing a 16"
    if lookup.capacity_gb:
        sizes = {_gb(v, u) for v, u in CAPACITY_IN_TEXT_RE.findall(title)}
        storage = {s for s in sizes if s >= RAM_SIZE_GB or s == lookup.capacity_gb}
        if storage != {lookup.capacity_gb} and not (lookup.size_optional and not storage):
            return False  # another size, several sizes ("128/256/512GB"), or none stated
    return True


def build_lookups(listing: dict, kind: str | None = None) -> list[Lookup]:
    """The eBay searches for a listing, best first. For a drive: its model number, its product line,
    then any drive of the same size and kind (kind overrides drive_kind(listing); add_market shares
    it between listings of one product). For other electronics, see _product_lookups. Empty if
    there's nothing to price (not identified, not electronics, not a single item)."""
    product = listing.get("product") if isinstance(listing.get("product"), dict) else {}
    if product.get("category") != "storage" or not product.get("capacity"):
        return _product_lookups(listing, product)
    capacity, cap_gb = product["capacity"], _capacity_gb(product["capacity"])
    title = str(listing.get("title") or "")
    kind = kind or drive_kind(listing)
    brand, model = product.get("brand"), product.get("model")
    out: list[Lookup] = []
    if product.get("kind") == "item":
        for number in product.get("model_numbers") or []:
            part = part_number(number)
            if part:
                out.append(Lookup(part, "same model number", (_squash(part),), cap_gb, kind, True))
                break
        line = model or ((product.get("model_numbers") or [None])[0] if brand else None)
        if brand and line:
            # The line must match ("870 EVO"); the brand is in the query but sellers sometimes leave it out.
            extra = {"card": " microSD" if re.search(r"micro", title, re.I) else " SD card"}.get(kind, "")
            internal = kind == "hdd" and not PORTABLE_RE.search(title) and not EXTERNAL_LINE_RE.search(
                f"{title} {product.get('name') or ''}")
            out.append(Lookup(f"{brand} {line} {capacity}{extra}", "same model", tuple(_words(line)), cap_gb, kind,
                              internal=internal))
    elif product.get("kind") == "accessory" and product.get("fits"):
        device = product["fits"].split(" ", 1)[-1]  # "Sony PS5" -> "PS5": eBay titles rarely say Sony
        out.append(Lookup(f"{device} SSD {capacity}", "drives sold for the same device", tuple(_words(device)),
                          cap_gb, "ssd"))
    out.append(_generic(capacity, cap_gb, kind, title))
    return list(dict.fromkeys(out))   # in order, without repeats


def _generic(capacity: str, cap_gb: float | None, kind: str | None, title: str) -> Lookup:
    basis = "generic drive of this size and type"
    portable = bool(PORTABLE_RE.search(title))
    if kind == "hdd":
        if portable:
            return Lookup(f"{capacity} external hard drive", basis, ("external|portable|usb",), cap_gb, "hdd")
        return Lookup(f"{capacity} hard drive", basis, (), cap_gb, "hdd",
                      internal=not EXTERNAL_LINE_RE.search(title))
    if kind == "card":
        micro = bool(re.search(r"micro", title, re.I))
        return Lookup(f"{capacity} {'microSD card' if micro else 'SD card'}", "generic card of this size",
                      ("microsd",) if micro else ("sd",), cap_gb, "card")
    ssd = drive_type(title)
    return Lookup(f"{capacity} {ssd}", basis, tuple(_words(ssd)), cap_gb, "ssd")


def build_query(listing: dict) -> tuple[str, str, list[str]] | None:
    """The first eBay search for a listing: (query, basis, words every match must contain)."""
    lookups = build_lookups(listing)
    return (lookups[0].query, lookups[0].basis, list(lookups[0].required)) if lookups else None


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in ("ssd", "for")]


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def comparable(title: str, required: list[str] | tuple[str, ...], capacity_gb: float | None,
               kind: str | None = None, size_optional: bool = False, internal: bool = False) -> bool:
    """Is this eBay title the same kind of drive: right size, the required words, no lots or cases."""
    if EXCLUDE_RE.search(title):
        return False
    found = title_kind(title)
    if kind and found not in (None, kind):
        return False  # a hard drive when pricing an SSD, an SSD when pricing a card, ...
    if kind == "hdd" and found is None and not (
            HDD_LINE_RE.search(title) or any(HDD_PART_RE.match(w) for w in re.findall(r"[A-Z0-9-]{6,}", title.upper()))):
        return False  # "WD Blue 2TB SA510" is an SSD: a hard drive's title shows it's one
    if internal and (PORTABLE_RE.search(title) or EXTERNAL_LINE_RE.search(title)):
        return False  # "My Passport 2TB ... Blue" is an external drive that happens to be blue
    sizes = {_gb(v, u) for v, u in CAPACITY_IN_TEXT_RE.findall(title)}
    if capacity_gb is not None and sizes != {capacity_gb} and not (size_optional and not sizes):
        return False  # wrong size, several sizes, or no size (unless a model number fixes it)
    squashed = _squash(title)
    return all(any(alt in squashed for alt in word.split("|")) for word in required)


def price_stats(prices: list[float]) -> dict | None:
    """Median and middle half, after dropping prices under half or over twice the median."""
    prices = sorted(p for p in prices if p > 0)
    if not prices:
        return None
    mid = statistics.median(prices)
    kept = [p for p in prices if mid / 2 <= p <= mid * 2] or prices
    if len(kept) >= 4:
        q = statistics.quantiles(kept, n=4)
        low, high = q[0], q[2]
    else:
        low, high = min(kept), max(kept)
    return {"median": round(statistics.median(kept), 2), "low": round(low, 2), "high": round(high, 2),
            "count": len(kept)}


def verdict(price: float, median: float, low: float, high: float) -> str:
    # The middle band is never narrower than 10% either side of the median.
    low, high = min(low, median * 0.9), max(high, median * 1.1)
    if price < median * 0.6:
        return "well below market"
    if price < low:
        return "below market"
    if price > high:
        return "above market"
    return "around market"


def ebay_search_url(query: str, group: str) -> str:
    params = {"_nkw": query, "LH_BIN": "1", "LH_ItemCondition": EBAY_URL_CONDITIONS[group]}
    return "https://www.ebay.com/sch/i.html?" + urllib.parse.urlencode(params)


# ------------------------------------------------------------------ eBay


class Ebay:
    """eBay Browse API search with an application token, and a 6-hour price cache."""

    def __init__(self, client_id: str, client_secret: str, api: str = EBAY_API,
                 cache_path: Path | None = CACHE_PATH, ttl: float = CACHE_TTL):
        self.client_id, self.client_secret, self.api = client_id, client_secret, api.rstrip("/")
        self.cache_path, self.ttl = cache_path, ttl
        self.lock = threading.Lock()
        self.key_locks: dict[str, threading.Lock] = {}
        self.token, self.token_expires = None, 0.0
        self.cache = self._load_cache()

    def _load_cache(self) -> dict:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8")) if self.cache_path else {}
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_cache(self) -> None:
        if not self.cache_path:
            return
        now = time.time()
        self.cache = {k: v for k, v in self.cache.items() if now - v.get("at", 0) < self.ttl}
        try:
            self.cache_path.write_text(json.dumps(self.cache), encoding="utf-8")
        except OSError:
            pass

    def _request(self, req: urllib.request.Request) -> dict:
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            raise MarketError(f"eBay HTTP {err.code}: {detail}") from None
        except (OSError, ValueError) as err:
            raise MarketError(f"can't reach eBay: {getattr(err, 'reason', err)}") from None

    def _bearer(self) -> str:
        with self.lock:
            if self.token and time.time() < self.token_expires - 60:
                return self.token
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            body = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": EBAY_SCOPE}).encode()
            req = urllib.request.Request(f"{self.api}/identity/v1/oauth2/token", data=body, method="POST")
            req.add_header("Authorization", f"Basic {basic}")
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
            data = self._request(req)
            if not data.get("access_token"):
                raise MarketError("eBay gave no access token; check the keys")
            self.token = data["access_token"]
            self.token_expires = time.time() + float(data.get("expires_in") or 3600)
            return self.token

    def prices(self, lookup: Lookup, group: str) -> dict:
        """Price stats for one search in one condition group, from the cache when fresh."""
        query = lookup.query
        # Everything that decides which results count is in the key (the query is lower-cased).
        key = json.dumps([MATCH_RULES, group, query.lower(), *lookup[2:]])
        with self.lock:
            key_lock = self.key_locks.setdefault(key, threading.Lock())
        with key_lock:  # the same search from two threads runs once
            with self.lock:
                hit = self.cache.get(key)
                if hit and time.time() - hit.get("at", 0) < self.ttl:
                    return hit["result"]
            return self._search(lookup, group, key)

    def _search(self, lookup: Lookup, group: str, key: str) -> dict:
        query = lookup.query
        params = {
            "q": query, "limit": "100",
            "filter": f"conditionIds:{{{EBAY_CONDITIONS[group]}}},buyingOptions:{{FIXED_PRICE}},"
                      "itemLocationCountry:US,deliveryCountry:US,priceCurrency:USD",
        }
        req = urllib.request.Request(f"{self.api}/buy/browse/v1/item_summary/search?"
                                     + urllib.parse.urlencode(params))
        req.add_header("Authorization", f"Bearer {self._bearer()}")
        req.add_header("X-EBAY-C-MARKETPLACE-ID", "EBAY_US")
        data = self._request(req)
        prices = []
        for item in data.get("itemSummaries") or []:
            try:
                price = float(item["price"]["value"])
                if item["price"].get("currency", "USD") != "USD":
                    continue
                ship = (item.get("shippingOptions") or [{}])[0].get("shippingCost") or {}
                price += float(ship.get("value") or 0)
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            title = str(item.get("title") or "")
            if lookup.mode == "product":
                ok = product_comparable(title, lookup)
            else:
                ok = comparable(title, lookup.required, lookup.capacity_gb, lookup.kind, lookup.size_optional,
                                lookup.internal)
            if ok:
                prices.append(price)
        stats = price_stats(prices) or {"count": 0}
        # Every matching price, for the chart (outliers included; stats leave them out).
        result = {**stats, "prices": sorted(round(p, 2) for p in prices), "url": ebay_search_url(query, group)}
        with self.lock:
            self.cache[key] = {"at": time.time(), "result": result}
            self._save_cache()
        return result


def load_ebay(config_path: str | None = None, **kwargs) -> Ebay | None:
    """An Ebay client from EBAY_CLIENT_ID/EBAY_CLIENT_SECRET or the config file, or None."""
    client_id = os.environ.get("EBAY_CLIENT_ID")
    secret = os.environ.get("EBAY_CLIENT_SECRET")
    path = _config_file(config_path)
    if (not client_id or not secret) and path.is_file():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))  # -sig: Windows editors add a BOM
        except (OSError, ValueError):
            cfg = {}
        client_id = client_id or cfg.get("ebay_client_id")
        secret = secret or cfg.get("ebay_client_secret")
    return Ebay(client_id, secret, **kwargs) if client_id and secret else None


# ------------------------------------------------------------------ putting it together


def _price(listing: dict) -> float | None:
    value = listing.get("price_amount")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = re.match(r"^\$\s?([\d,]+(?:\.\d+)?)$", str(listing.get("price") or "").strip())
    return float(m.group(1).replace(",", "")) if m else None


def _search(ebay: Ebay, plan: tuple[Lookup, ...], group: str) -> tuple[Lookup, dict, list]:
    """Try a listing's searches in order until one has enough matches; else the one with the most.
    Returns (search used, its result, [(search, result) tried])."""
    tried: list = []
    best: tuple[Lookup, dict] | None = None
    for lookup in plan:
        try:
            found = ebay.prices(lookup, group)
        except MarketError as err:
            if best:       # keep what an earlier search found
                break
            return lookup, {"error": str(err)}, tried + [(lookup, {"error": str(err)})]
        tried.append((lookup, found))
        if found.get("count", 0) >= MIN_EBAY_MATCHES:
            return lookup, found, tried
        if best is None or found.get("count", 0) > best[1].get("count", 0):
            best = (lookup, found)
    return best[0], best[1], tried


def add_market(result: object, ebay: Ebay | None = None, workers: int = 6) -> object:
    """Put a "market" object on every electronics listing it can price. Never raises for eBay trouble."""
    listings = result.get("data") or result.get("listings") if isinstance(result, dict) else None
    if not isinstance(listings, list):
        return result
    listings = [x for x in listings if isinstance(x, dict)]
    # One title says "NVMe SSD", another of the same drive doesn't: both are SSDs.
    kinds: dict = {}
    for listing in listings:
        key = (listing.get("product") or {}).get("key") if isinstance(listing.get("product"), dict) else None
        if key and key not in kinds:
            kinds[key] = drive_kind(listing)
        elif key and not kinds[key]:
            kinds[key] = drive_kind(listing)
    todo = []
    for listing in listings:
        key = (listing.get("product") or {}).get("key") if isinstance(listing.get("product"), dict) else None
        plan = tuple(build_lookups(listing, kinds.get(key)))
        if plan:
            todo.append((listing, plan, condition_group(listing.get("condition"))))

    ebay_results: dict = {}
    if ebay and todo:
        jobs = list(dict.fromkeys((plan, group) for _, plan, group in todo))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for job, out in zip(jobs, pool.map(lambda job: _search(ebay, *job), jobs)):
                ebay_results[job] = out

    for listing, plan, group in todo:
        price = _price(listing)
        chosen, found, tried = ebay_results.get((plan, group), (plan[0], None, []))
        market = {"query": chosen.query, "condition": group, "price": price, "basis": chosen.basis,
                  "drive": KIND_LABEL.get(chosen.kind), "ebay": found, "local": None,
                  "vs_market_pct": None, "verdict": None, "compared_with": None}
        if len(tried) > 1:
            market["tried"] = [{"query": lk.query, "count": res.get("count", 0)} for lk, res in tried]
        # Other listings of the same drive in this search (any condition).
        others = [p for other, other_plan, _ in todo if other is not listing and other_plan[0] == plan[0]
                  for p in [_price(other)] if p]
        if len(others) >= MIN_LOCAL_MATCHES:
            market["local"] = {"median": round(statistics.median(others), 2), "count": len(others)}

        ref = market["ebay"] if market["ebay"] and market["ebay"].get("count", 0) >= MIN_EBAY_MATCHES else None
        if ref:
            median, low, high, source = ref["median"], ref["low"], ref["high"], "eBay"
        elif market["local"] and market["local"]["count"] >= MIN_LOCAL_FOR_VERDICT:
            median = low = high = market["local"]["median"]
            source = "this search"
        else:
            median = None
        if median and price:
            market["vs_market_pct"] = round((price - median) / median * 100)
            market["verdict"] = verdict(price, median, low, high)
            market["compared_with"] = source
        listing["market"] = market
    return result
