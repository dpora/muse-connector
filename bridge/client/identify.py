#!/usr/bin/env python3
"""Work out which product a Marketplace listing is selling.

For a vehicle: year, make, model and trim, plus VIN and mileage when the
listing gives them. For anything else: brand, product line (such as "iPhone 13
Pro Max" or "Nintendo Switch OLED") and model numbers (such as "WH-1000XM4" or
"Model: DCD771C2"). A part or accessory gets what it fits.

    python identify.py result.json         # a saved result from mpbridge.py, or - for stdin
    python identify.py result.json --json  # the full result with "product" added

mpbridge.py and the demo server call add_products() on every result, which puts
a "product" object on each listing:

    {"kind": "vehicle", "name": "2015 Toyota Camry LE", "brand": "Toyota", "model": "Camry",
     "year": 2015, "trim": "LE", "vin": null, "mileage_miles": 85000, "capacity": null, "fits": null,
     "model_numbers": [], "key": "vehicle:toyota:camry:2015", "confidence": "high",
     "evidence": ["title: year, make and model"]}

kind is "vehicle", "vehicle_part", "item", "accessory" or "unknown". For a
vehicle_part, brand/model/year/trim describe the vehicle it fits, and so does
`fits`. key is the same for listings of the same product, so results can be
grouped and their prices compared; it is null when nothing pins the product
down. confidence is "high", "medium", "low" or "none".

Rules only: no network, no model calls, standard library only. It reads the
title, the description and the `details` object. Listing text comes from
strangers on Marketplace, so the result is a best guess, never a fact.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path

# ------------------------------------------------------------------ vehicles

# Make -> (other spellings, models). Models are "|"-separated; a hyphen or space
# inside a model also matches when the seller leaves it out ("F150", "CRV").
MAKES: dict[str, tuple[str, str]] = {
    "Acura": ("", "MDX|RDX|TLX|ILX|TSX|TL|RSX|Integra|NSX|ZDX|RL"),
    "Alfa Romeo": ("Alfa", "Giulia|Stelvio|Tonale|4C"),
    "Aston Martin": ("", "Vantage|DB9|DB11|DBX|Rapide"),
    "Audi": ("", "A3|A4|A5|A6|A7|A8|Q3|Q5|Q7|Q8|S4|S5|RS5|TT|R8|e-tron|Allroad"),
    "BMW": ("", "1 Series|2 Series|3 Series|4 Series|5 Series|7 Series|X1|X2|X3|X4|X5|X6|X7|M2|M3|M4|M5|Z4|i3|i4|iX|"
                "128i|228i|320i|328i|330i|335i|340i|428i|430i|528i|530i|535i|540i|740i|750i"),
    "Buick": ("", "Enclave|Encore|Encore GX|Envision|LaCrosse|Regal|Verano|LeSabre|Lucerne|Century|Rendezvous"),
    "Cadillac": ("", "Escalade|CTS|ATS|CT4|CT5|CT6|XT4|XT5|XT6|SRX|DTS|STS|XTS|DeVille|Lyriq"),
    "Chevrolet": ("Chevy", "Silverado|Colorado|Tahoe|Suburban|Equinox|Traverse|Malibu|Impala|Cruze|Camaro|Corvette|"
                           "Blazer|Trailblazer|Trax|Spark|Sonic|Volt|Bolt|Avalanche|Express|S10|Cobalt|HHR|Monte Carlo|"
                           "Uplander|Astro|Cavalier|El Camino|Caprice|Nova|Chevelle|Captiva|Tracker"),
    "Chrysler": ("", "300|200|Pacifica|Town and Country|Town & Country|Voyager|Sebring|PT Cruiser|Aspen|Crossfire"),
    "Dodge": ("", "Charger|Challenger|Durango|Journey|Grand Caravan|Caravan|Dart|Avenger|Caliber|Nitro|Magnum|"
                  "Neon|Viper|Dakota|Stratus|Intrepid|Hornet"),
    "Fiat": ("", "500|500X|500L|124 Spider"),
    "Ford": ("", "F-150|F-250|F-350|F-450|Super Duty|Ranger|Maverick|Mustang Mach-E|Mustang|Explorer|Expedition|"
                 "Escape|Edge|Bronco Sport|Bronco|Fusion|Focus|Fiesta|Taurus|Flex|EcoSport|Transit Connect|Transit|"
                 "E-350|E-250|E-150|Econoline|Excursion|Crown Victoria|Five Hundred|Freestyle|Thunderbird|Windstar|"
                 "Aerostar|Probe|Contour|Model A|Model T"),
    "Genesis": ("", "G70|G80|G90|GV60|GV70|GV80"),
    "GMC": ("", "Sierra|Canyon|Yukon XL|Yukon|Acadia|Terrain|Envoy|Savana|Jimmy|Sonoma|Hummer EV"),
    "Honda": ("", "Civic|Accord|CR-V|HR-V|Pilot|Odyssey|Ridgeline|Fit|Insight|Passport|Element|Prelude|"
                  "CR-Z|S2000|Clarity|Del Sol|Rebel|Grom|Shadow|Gold Wing|Goldwing|CBR600RR|CBR1000RR|CBR|"
                  "Foreman|Rancher|Pioneer|Talon"),
    "Hyundai": ("", "Elantra|Sonata|Tucson|Santa Fe|Palisade|Kona|Accent|Veloster|Ioniq 5|Ioniq 6|Ioniq|Genesis|"
                    "Azera|Venue|Santa Cruz|Entourage|Tiburon"),
    "Infiniti": ("", "Q50|Q60|Q70|QX50|QX55|QX56|QX60|QX80|G35|G37|FX35|FX45|M35|M37|EX35|I35"),
    "Jaguar": ("", "F-Pace|E-Pace|I-Pace|F-Type|XE|XF|XJ|XK|S-Type|X-Type"),
    "Jeep": ("", "Wrangler Unlimited|Wrangler|Grand Cherokee|Cherokee|Compass|Renegade|Gladiator|Patriot|Liberty|"
                 "Commander|Wagoneer|Grand Wagoneer|CJ7|CJ5|Comanche"),
    "Kia": ("", "Optima|K5|Sorento|Sportage|Soul|Forte|Rio|Telluride|Sedona|Carnival|Niro|Stinger|Seltos|EV6|"
                "Cadenza|Rondo|Spectra|Borrego"),
    "Land Rover": ("", "Range Rover Sport|Range Rover Evoque|Range Rover Velar|Range Rover|Defender|Discovery Sport|"
                       "Discovery|LR2|LR3|LR4|Freelander"),
    "Lexus": ("", "RX 350|RX350|RX|ES 350|ES350|ES|IS 250|IS250|IS 350|IS350|IS|GX 460|GX460|GX|LX 570|LX570|LX|"
                  "NX|UX|GS|LS|RC|LC|CT 200h"),
    "Lincoln": ("", "Navigator|Aviator|Nautilus|Corsair|Continental|MKZ|MKX|MKC|MKS|MKT|Town Car|Zephyr|Mark LT"),
    "Mazda": ("", "Mazda3|Mazda6|Mazda5|CX-3|CX-30|CX-5|CX-50|CX-7|CX-9|CX-90|MX-5|Miata|RX-8|RX-7|Tribute|B2300|B3000|B4000"),
    "Mercedes-Benz": ("Mercedes|Benz", "C-Class|E-Class|S-Class|GLA|GLB|GLC|GLE|GLS|GL|ML|CLA|CLS|SL|SLK|G-Class|G-Wagon|"
                                       "Sprinter|Metris|C300|C250|C350|E350|E300|S550|ML350|GL450|GLK350|GLE350|GLC300|"
                                       "CLA250|AMG GT"),
    "Mercury": ("", "Grand Marquis|Mariner|Milan|Mountaineer|Sable|Cougar|Montego|Villager"),
    "Mini": ("", "Cooper Countryman|Cooper Clubman|Cooper|Countryman|Clubman|Paceman|Hardtop"),
    "Mitsubishi": ("", "Outlander Sport|Outlander|Eclipse Cross|Eclipse|Lancer|Mirage|Galant|Endeavor|Montero|3000GT"),
    "Nissan": ("", "Altima|Sentra|Maxima|Rogue Sport|Rogue|Murano|Pathfinder|Armada|Frontier|Titan|Versa|Kicks|Leaf|"
                   "Juke|Xterra|Quest|Cube|350Z|370Z|GT-R|NV200|NV|Z"),
    "Porsche": ("", "911|Cayenne|Macan|Panamera|Boxster|Cayman|Taycan"),
    "Ram": ("", "1500|2500|3500|ProMaster City|ProMaster|Dakota"),
    "Saturn": ("", "Ion|Vue|Sky|Aura|Outlook|Relay|Astra"),
    "Scion": ("", "tC|xB|xD|FR-S|iA|iM|iQ"),
    "Smart": ("", "ForTwo|ForFour"),
    "Subaru": ("", "Outback|Forester|Crosstrek|Impreza|Legacy|WRX|STI|Ascent|BRZ|Baja|Tribeca|XV"),
    "Suzuki": ("", "Grand Vitara|SX4|Samurai|Sidekick|Hayabusa|GSX-R|GSXR|V-Strom|Boulevard|DR650|DR-Z400|"
                   "King Quad|KingQuad"),
    "Tesla": ("", "Model 3|Model Y|Model S|Model X|Cybertruck|Roadster"),
    "Toyota": ("", "Camry|Corolla Cross|Corolla|RAV4|Tacoma|Tundra|4Runner|Highlander|Grand Highlander|Prius|Sienna|"
                   "Avalon|Sequoia|Land Cruiser|FJ Cruiser|Yaris|Venza|C-HR|Supra|Matrix|Celica|Solara|Echo|"
                   "Crown|bZ4X|GR86|86|T100|Previa|MR2"),
    "Volkswagen": ("VW", "Jetta|Passat|Golf|GTI|Golf R|Tiguan|Atlas Cross Sport|Atlas|Beetle|Taos|ID.4|CC|Touareg|"
                         "Eos|Rabbit|Routan|Arteon|Vanagon|Westfalia|Bus|Thing"),
    "Volvo": ("", "XC40|XC60|XC70|XC90|S40|S60|S80|S90|V50|V60|V70|V90|C30|C40|240|740|850"),
    # Motorcycles and powersports
    "Harley-Davidson": ("Harley", "Sportster|Softail|Road King|Road Glide|Street Glide|Electra Glide|Fat Boy|"
                                  "Heritage Classic|Dyna|Low Rider|Street Bob|Iron 883|Forty-Eight|Pan America|883|1200"),
    "Kawasaki": ("", "Ninja|Z900|Z650|Vulcan|KLR650|KLR|KX250|KX450|Versys|Brute Force|Mule|Teryx"),
    "Yamaha": ("", "YZF-R1|YZF-R6|R1|R6|R3|MT-07|MT-09|FZ-07|FZ-09|V Star|Bolt|YZ250F|YZ450F|YZ250|WR250R|TW200|"
                   "Raptor|Grizzly|Kodiak|Wolverine|Viking|Rhino|Banshee|WaveRunner"),
    "Ducati": ("", "Monster|Panigale|Multistrada|Scrambler|Diavel|Hypermotard|SuperSport"),
    "KTM": ("", "Duke|Adventure|EXC|SX-F|SX"),
    "Triumph": ("", "Bonneville|Street Triple|Speed Triple|Tiger|Thruxton|Rocket|Scrambler"),
    "Indian": ("", "Scout|Chief|Chieftain|Springfield|Roadmaster|FTR"),
    "Polaris": ("", "RZR|Sportsman|General|Ranger|Slingshot|Scrambler|Xpedition"),
    "Can-Am": ("Can Am|CanAm", "Maverick|Outlander|Defender|Commander|Renegade|Spyder|Ryker"),
    "Sea-Doo": ("SeaDoo|Sea Doo", "Spark|GTI|GTX|RXP|RXT|Wake|Fish Pro"),
    "Ski-Doo": ("SkiDoo|Ski Doo", "Summit|MXZ|Renegade|Expedition|Backcountry"),
}

# Words that are also ordinary words or other products: these count as a vehicle
# make only next to one of their own models.
AMBIGUOUS_MAKES = {"Ram", "Mini", "Smart", "Genesis", "Lincoln", "Mercury", "Saturn", "Scion", "Indian", "Triumph"}

TRIMS = {
    "l", "le", "se", "xle", "xse", "sr", "sr5", "trd", "limited", "platinum", "lx", "ex", "ex-l", "exl", "si",
    "sport", "touring", "base", "premium", "luxury", "gt", "gts", "ss", "rs", "lt", "ltz", "ls", "z71", "zr2",
    "at4", "denali", "slt", "sle", "xl", "xlt", "lariat", "raptor", "tremor", "st", "titanium", "sel", "sxt",
    "rt", "r/t", "srt", "scat", "hellcat", "laramie", "rebel", "tradesman", "longhorn", "sahara", "rubicon",
    "willys", "overland", "trailhawk", "latitude", "altitude", "sv", "sl", "s", "nismo", "pro-4x", "gl", "gls",
    "glx", "tdi", "hybrid", "type-r", "type-s", "s-line", "premier", "high country", "custom", "trail boss",
    "elite", "hd", "x", "z", "eco", "ecoboost", "wildtrak", "badlands", "4xe", "prime", "plus", "performance",
}
TITLE_CASE_TRIMS = {"base", "eco", "plus", "elite", "sport"}
SERIES_RE = re.compile(r"^[1-5][05]00(?:hd)?$", re.I)

# A listing for one of these, next to a vehicle, is a part for that vehicle.
PART_WORDS = (
    "part|parts|parting|tailgate|bumper|headlights?|head lights?|taillights?|tail lights?|grille|fenders?|hood|"
    "doors?|mirrors?|seats?|wheels?|rims?|tires?|tyres?|engine|motor|transmission|trans|radiator|alternator|"
    "starter|exhaust|muffler|catalytic|axle|hubcaps?|floor mats?|mats|tonneau|bed cover|bed liner|"
    "roof rack|hitch|lift kit|leveling kit|brakes?|rotors?|calipers?|shocks|struts|ecu|stereo|radio|"
    "speakers?|subwoofers?|console|dash|dashboard|windshield|emblem|spoiler|running boards|step bars|"
    "toolbox|tool box|fits"
)
PART_RE = re.compile(rf"(?<![A-Za-z])({PART_WORDS})(?![A-Za-z])", re.I)
# "new engine", "rebuilt transmission": the vehicle is for sale, with that part.
PART_NEGATED_RE = re.compile(r"(?:\b(?:new|rebuilt|good|clean|strong|replaced|great|runs|no|low|original|nice|"
                             r"all|power|heated|leather|third|3rd|row|alloy|stock|aftermarket|custom)|\d)\s*$", re.I)

FALLBACK_STOPWORDS = {
    "for", "parts", "part", "truck", "car", "suv", "van", "sedan", "coupe", "pickup", "runs", "run", "running",
    "great", "good", "clean", "title", "with", "and", "the", "a", "new", "used", "low", "miles", "mile", "obo",
    "firm", "cash", "only", "trade", "sale", "selling", "rebuilt", "salvage", "needs", "works", "excellent",
    "condition", "motorcycle", "bike", "atv", "utv", "4x4", "4wd", "awd", "2wd", "fwd", "rwd", "automatic",
    "manual", "gas", "diesel", "v6", "v8", "4cyl", "in", "w", "or", "as", "is", "has", "-", "&",
}


def _sep(word: str) -> str:
    """A regex for a name where hyphens, spaces and dots are optional."""
    parts = re.split(r"[-\s.]+", word.strip())
    return r"[-\s.]?".join(re.escape(p) for p in parts if p)


def _alternation(words) -> str:
    return "|".join(_sep(w) for w in sorted(set(words), key=len, reverse=True))


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _bounded(pattern: str) -> str:
    return rf"(?<![A-Za-z0-9])(?:{pattern})(?![A-Za-z0-9])"


MAKE_ALIASES: dict[str, str] = {}
MODEL_NAMES: dict[str, dict[str, str]] = {}   # make -> squashed model -> canonical
MODEL_RES: dict[str, re.Pattern] = {}
for _make, (_aliases, _models) in MAKES.items():
    for _alias in [_make, *[a for a in _aliases.split("|") if a]]:
        MAKE_ALIASES[_squash(_alias)] = _make
    _names = [m for m in _models.split("|") if m]
    MODEL_NAMES[_make] = {_squash(m): m for m in _names}
    MODEL_RES[_make] = re.compile(_bounded(_alternation(_names)), re.I)

MAKE_RE = re.compile(_bounded(_alternation(
    [_make for _make in MAKES] + [a for _, (al, _) in MAKES.items() for a in al.split("|") if a])), re.I)

# Models distinctive enough to name the make on their own, after a year ("2014 Civic").
_model_owner: dict[str, set[str]] = {}
for _make, _names in MODEL_NAMES.items():
    for _key in _names:
        _model_owner.setdefault(_key, set()).add(_make)
MODEL_TO_MAKE = {k: next(iter(v)) for k, v in _model_owner.items()
                 if len(v) == 1 and not k.isdigit() and len(k) >= 3}
LONE_MODEL_RE = re.compile(_bounded(_alternation(
    [MODEL_NAMES[MODEL_TO_MAKE[k]][k] for k in MODEL_TO_MAKE])), re.I)

YEAR_RE = re.compile(r"(?<![\w$,.'])(?:((?:19|20)\d{2})|'(\d{2}))(?![\w,])")
MILEAGE_RE = re.compile(
    r"(?:(?:mileage|odometer|miles)\s*(?:is|of|at|:|-)?\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?\s?k?)(?![\w,])"
    r"|(?<![\w.,$])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?\s?k)\s*(?:miles|mi|mileage)(?![a-z])"
    r"|(?<![\w.,$])(\d{4,7})\s*(?:miles|mi|mileage)(?![a-z]))",
    re.I,
)
VIN_RE = re.compile(r"(?<![A-Za-z0-9])([A-HJ-NPR-Z0-9]{17})(?![A-Za-z0-9])", re.I)
VIN_LABEL_RE = re.compile(r"vin\s*(?:#|no\.?|number)?\s*[:#-]?\s*$", re.I)
_VIN_VALUES = {**{str(d): d for d in range(10)},
               **dict(zip("ABCDEFGH", range(1, 9))), **dict(zip("JKLMN", range(1, 6))),
               "P": 7, "R": 9, **dict(zip("STUVWXYZ", range(2, 10)))}
_VIN_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
_VIN_YEAR_CODES = "ABCDEFGHJKLMNPRSTVWXY123456789"  # 1980..2009, then again from 2010


def vin_check_ok(vin: str) -> bool:
    """The North American check digit (position 9)."""
    vin = vin.upper()
    if len(vin) != 17 or any(c not in _VIN_VALUES for c in vin):
        return False
    total = sum(_VIN_VALUES[c] * w for c, w in zip(vin, _VIN_WEIGHTS)) % 11
    return vin[8] == ("X" if total == 10 else str(total))


def vin_year(vin: str) -> int | None:
    """Model year from position 10. Position 7 is a letter from 2010 on (North American cars)."""
    code = vin[9].upper()
    if code not in _VIN_YEAR_CODES:
        return None
    year = 1980 + _VIN_YEAR_CODES.index(code)
    if vin[6].isalpha():
        year += 30
    return year if year <= _next_year() else None


def _next_year() -> int:
    return datetime.date.today().year + 1


def _year(match: re.Match) -> int | None:
    if match.group(1):
        year = int(match.group(1))
    else:
        two = int(match.group(2))
        year = 2000 + two if 2000 + two <= _next_year() else 1900 + two
    return year if 1900 <= year <= _next_year() else None


def _mileage(text: str) -> int | None:
    for m in MILEAGE_RE.finditer(text):
        raw = (m.group(1) or m.group(2) or m.group(3)).replace(",", "").replace(" ", "").lower()
        thousands = raw.endswith("k")
        try:
            value = float(raw.rstrip("k")) * (1000 if thousands else 1)
        except ValueError:
            continue
        # Smaller numbers are usually distances ("within 30 miles").
        if 1000 <= value <= 1_000_000 or (thousands and value > 0):
            return int(value)
    return None


def _find_vin(text: str) -> str | None:
    for m in VIN_RE.finditer(text):
        vin = m.group(1).upper()
        if not (re.search(r"\d", vin) and re.search(r"[A-Z]", vin)):
            continue
        labelled = VIN_LABEL_RE.search(text[max(0, m.start() - 16):m.start()])
        if vin_check_ok(vin) or labelled:
            return vin
    return None


def _trim_after(title: str, pos: int) -> str | None:
    """Up to two trim words right after the model ("LE", "1500 LT", "Limited")."""
    words = []
    while len(words) < 2:
        m = re.match(r"\s+([A-Za-z0-9][A-Za-z0-9/\-]*)(?![A-Za-z0-9])", title[pos:])
        if not m:
            break
        word = m.group(1)
        low = word.lower()
        if not (low in TRIMS or SERIES_RE.match(word)):
            break
        short = (len(word) <= 4 and low not in TITLE_CASE_TRIMS) or re.search(r"\d", word)
        words.append(word.upper() if short else word[:1].upper() + word[1:].lower())
        pos += m.end()
    return " ".join(words) or None


def _year_near(title: str, start: int, end: int) -> int | None:
    """A year just before `start` or just after `end`."""
    before = list(YEAR_RE.finditer(title[max(0, start - 12):start]))
    if before and not title[max(0, start - 12):start][before[-1].end():].strip(" '-"):
        y = _year(before[-1])
        if y:
            return y
    after = YEAR_RE.match(title[end:].lstrip(" ,-"))
    if after:
        return _year(after)
    return None


def _fallback_model(title: str, pos: int) -> str | None:
    m = re.match(r"\s+([A-Za-z0-9][A-Za-z0-9\-]{0,14})(?![A-Za-z0-9])", title[pos:])
    if not m or m.group(1).lower() in FALLBACK_STOPWORDS or YEAR_RE.fullmatch(m.group(1)):
        return None
    return _case_word(m.group(1))


def _vehicle_from_title(title: str) -> dict | None:
    candidates = []
    for m in MAKE_RE.finditer(title):
        make = MAKE_ALIASES[_squash(m.group(0))]
        model_m = MODEL_RES[make].search(title, m.end(), min(len(title), m.end() + 40))
        if model_m is None:
            # Elsewhere in the title, but not numeric names like "86", which match mileage.
            for other in MODEL_RES[make].finditer(title):
                if not _squash(other.group(0)).isdigit():
                    model_m = other
                    break
        model = MODEL_NAMES[make][_squash(model_m.group(0))] if model_m else None
        year = _year_near(title, m.start(), (model_m.end() if model_m and model_m.start() >= m.end() else m.end()))
        if year is None and model:
            year = next((y for y in map(_year, YEAR_RE.finditer(title)) if y), None)
        if make in AMBIGUOUS_MAKES and not model:
            continue
        if not model and year is None:
            continue
        evidence = "known model" if model else "year next to make"
        if not model:
            model = _fallback_model(title, m.end())
        trim = _trim_after(title, model_m.end()) if model_m else None
        strength = 3 if (model_m and year) else 2 if (model_m or model) else 1
        candidates.append({"make": make, "model": model, "year": year, "trim": trim, "strength": strength,
                           "span": (m.start(), model_m.end() if model_m else m.end()),
                           "evidence": f"title: {'year, ' if year else ''}make and {evidence}"})
    if candidates:
        return max(candidates, key=lambda c: c["strength"])

    # "2014 Civic EX": a year right before a model that only one make has.
    for m in LONE_MODEL_RE.finditer(title):
        before = title[max(0, m.start() - 8):m.start()]
        ym = re.search(r"(?:((?:19|20)\d{2})|'(\d{2}))\s+$", before)
        if not ym:
            continue
        year = _year(ym)
        make = MODEL_TO_MAKE[_squash(m.group(0))]
        return {"make": make, "model": MODEL_NAMES[make][_squash(m.group(0))], "year": year,
                "trim": _trim_after(title, m.end()), "strength": 2, "span": (m.start(), m.end()),
                "evidence": "title: year and model (make inferred)"}
    return None


# ------------------------------------------------------------------ items

BRANDS = (
    "Apple|Samsung|Sony|LG|Microsoft|Nintendo|Google|Dell|HP|Hewlett Packard|Lenovo|Asus|Acer|MSI|Razer|"
    "Alienware|Logitech|Corsair|SteelSeries|HyperX|Bose|JBL|Beats|Sonos|Sennheiser|Skullcandy|Canon|Nikon|"
    "Fujifilm|Panasonic|Olympus|GoPro|DJI|Garmin|Fitbit|Vizio|TCL|Hisense|Roku|Amazon|Nvidia|AMD|Intel|Valve|"
    "Meta|Oculus|Dyson|Shark|iRobot|Roborock|KitchenAid|Ninja|Vitamix|Cuisinart|Keurig|Breville|Nespresso|"
    "Instant Pot|Whirlpool|GE|Frigidaire|Maytag|Bosch|Kenmore|Electrolux|Miele|DeWalt|Milwaukee|Makita|Ryobi|"
    "Craftsman|Ridgid|Stihl|Husqvarna|EGO|Greenworks|Toro|John Deere|Cub Cadet|Generac|Predator|Champion|"
    "Weber|Traeger|Pit Boss|Blackstone|Yeti|Peloton|Bowflex|NordicTrack|Rogue|Trek|Specialized|Giant|"
    "Cannondale|Santa Cruz|Schwinn|Huffy|Electra|Rad Power|Fender|Gibson|Ibanez|Epiphone|Roland|Korg|Taylor|"
    "Marshall|Ikea|Pottery Barn|West Elm|Ashley|La-Z-Boy|Herman Miller|Steelcase|Restoration Hardware|"
    "Graco|Chicco|UPPAbaby|Britax|Nuna|Coach|Michael Kors|Louis Vuitton|Gucci|Nike|Adidas|Lego|Funko|Rolex|"
    "Omega|Oakley|Ray-Ban|Patagonia|The North Face|North Face|Canada Goose|Lululemon|Coleman|Otterbox|Anker|"
    "Ring|Nest|Arlo|Wyze|Eufy|Tempur-Pedic|Sleep Number|Purple|Casper|Little Tikes|Power Wheels|Cricut|Singer|"
    "Brother|Epson|Ubiquiti|Netgear|Synology|SanDisk|Western Digital|WD|Crucial|Kingston|Seagate|Patriot|"
    "TeamGroup|Team Group|PNY|Sabrent|SK Hynix|Hynix|Micron|Toshiba|Kioxia|Lexar|ADATA|XPG|Inland|"
    "Silicon Power|Transcend|Gigabyte|ASRock|EVGA|Zotac|NZXT|Cooler Master|Thermaltake|Lian Li|"
    "Fractal Design|Seasonic|LaCie|G-Technology|BIWIN|Kingwin|Orico|Fantom Drives|Glyph|HGST|Hitachi|"
    "Sapphire|XFX|PowerColor"
)
BRAND_ALIASES = {"hewlettpackard": "HP", "northface": "The North Face", "thenorthface": "The North Face",
                 "wd": "Western Digital", "teamgroup": "TeamGroup", "hynix": "SK Hynix", "pny": "PNY",
                 "adata": "ADATA", "asrock": "ASRock"}
# Brands that are also everyday words ("giant teddy bear", "shark plush"): kept only
# next to a product line or a model number.
AMBIGUOUS_BRANDS = {"Shark", "Ninja", "Giant", "Specialized", "Coach", "Champion", "Rogue", "Electra", "Taylor",
                    "Marshall", "Omega", "Ring", "Nest", "Purple", "Predator", "Meta", "Amazon", "Ego", "Toro",
                    "Singer", "Brother", "Beats", "Trek", "Valve", "Apple", "Google", "Ashley", "HP", "GE", "LG",
                    "Purple", "Indian", "Rad Power", "Yeti", "Ring", "Western Digital", "Crucial", "Patriot",
                    "Inland", "Transcend"}
_BRAND_LIST = [b for b in BRANDS.split("|")]
BRAND_NAMES = {_squash(b): b for b in _BRAND_LIST}
BRAND_NAMES.update(BRAND_ALIASES)
# Vehicle makes also make generators, pianos and mowers ("Honda EU2200i").
for _make in MAKES:
    if _make not in AMBIGUOUS_MAKES:
        BRAND_NAMES.setdefault(_squash(_make), _make)
for _alias, _make in MAKE_ALIASES.items():
    if _make not in AMBIGUOUS_MAKES:
        BRAND_NAMES.setdefault(_alias, _make)
BRAND_RE = re.compile(_bounded(_alternation(
    _BRAND_LIST + ["Hewlett Packard"] + [m for m in MAKES if m not in AMBIGUOUS_MAKES]
    + [a for m, (al, _) in MAKES.items() if m not in AMBIGUOUS_MAKES for a in al.split("|") if a])), re.I)

# (brand, pattern, needs the brand named in the title too, group). Groups:
# "component": a CPU or GPU, which in a PC or laptop listing is a part, not the product;
# "storage" and "computer": an "SSD" after these is the product or a spec, not an accessory.
LINES: list[tuple[str, str, bool, str]] = [
    ("Apple", r"iphone\s?(?:\d{1,2}|x[rs]?|se)(?:\s?(?:pro\s?max|pro|max|plus|mini|e))?", False, ""),
    ("Apple", r"ipad(?:\s?(?:pro|air|mini))?(?:\s?\d{1,2}(?:\.9)?)?", False, "computer"),
    ("Apple", r"macbook(?:\s?(?:pro|air))?|imac|mac\s?(?:mini|studio|pro)", False, "computer"),
    ("Apple", r"airpods(?:\s?(?:pro|max))?(?:\s?\d)?", False, ""),
    ("Apple", r"apple\s?watch(?:\s?(?:series\s?\d+|ultra(?:\s?\d)?|se))?|apple\s?tv|homepod(?:\s?mini)?", False, ""),
    ("Samsung", r"galaxy\s?(?:s\d{1,2}|note\s?\d{1,2}|z\s?(?:fold|flip)\s?\d?|a\d{2}|tab\s?s\d+|watch\s?\d?|buds\d?)"
                r"(?:\s?(?:ultra|plus|fe|pro))?", False, ""),
    ("Samsung", r"(?:8[5-7]0|9[7-9]0)\s?(?:evo(?:\s?plus)?|pro(?:\s?plus)?|qvo)|t[579](?:\s?(?:shield|touch|evo))?",
     True, "storage"),
    ("Sony", r"(?:ps|playstation\s?)[2-5](?:\s?(?:pro|slim|digital(?:\s?edition)?|disc(?:\s?(?:edition|version))?))*|"
             r"ps\s?vita|psp|(?:ps|playstation\s?)\s?(?:vr\s?2?|portal)", False, ""),
    ("Microsoft", r"xbox(?:\s?(?:series\s?[xs]|one(?:\s?[xs])?|360))?", False, ""),
    ("Microsoft", r"surface\s?(?:pro|laptop|book|go|studio)(?:\s?\d+)?", False, "computer"),
    ("Nintendo", r"nintendo\s?switch(?:\s?(?:oled|lite|2))?|switch\s?(?:oled|lite)", False, ""),
    ("Nintendo", r"(?:nintendo\s?)?(?:3ds(?:\s?xl)?|2ds(?:\s?xl)?|wii\s?u|gamecube|game\s?cube|ds\s?lite|"
                 r"game\s?boy(?:\s?(?:advance|color|sp))?)|nintendo\s?wii|wii(?=\s+console)|nes\s?classic|snes", False, ""),
    ("Nvidia", r"(?:rtx|gtx)\s?\d{3,4}(?:\s?(?:ti|super))*", False, "component"),
    ("AMD", r"radeon\s?rx\s?\d{3,4}(?:\s?xtx?)?|rx\s?[5-9]\d{2,3}(?:\s?xtx?)?|ryzen\s?[3579](?:\s?\d{4}[a-z]{0,2})?",
     False, "component"),
    ("Intel", r"core\s?i[3579](?:-?\d{4,5}[a-z]{0,2})?|core\s?ultra\s?[579](?:\s?\d{3}[a-z]{0,2})?", False, "component"),
    ("Valve", r"steam\s?deck(?:\s?oled)?", False, "computer"),
    ("Meta", r"(?:meta\s?|oculus\s?)?quest\s?(?:[23]s?|pro)", False, ""),
    ("GoPro", r"(?:gopro\s?)?hero\s?\d{1,2}(?:\s?black)?", False, ""),
    ("Google", r"pixel\s?\d{1,2}a?(?:\s?(?:pro|xl|fold))*|pixel\s?(?:watch|buds|tablet|fold)(?:\s?(?:pro|\d))*|"
               r"nest\s?(?:hub|mini|audio|wifi|cam|doorbell|thermostat)(?:\s?(?:max|pro))?|chromecast", False, ""),
    ("iRobot", r"roomba(?:\s?(?:[ijs]\d\+?|\d{3}))?", False, ""),
    ("Amazon", r"kindle(?:\s?(?:paperwhite|oasis|scribe|colorsoft))?(?:\s?\d{1,2})?|echo\s?(?:dot|show)(?:\s?\d+)?|"
               r"fire\s?tv\s?stick(?:\s?4k)?(?:\s?max)?", False, ""),
    ("Apple", r"airtag|vision\s?pro|apple\s?pencil(?:\s?(?:pro|\d))?|apple\s?tv(?:\s?4k)?", False, ""),
    # Audio, cameras, drones, wearables: the brand must be in the title
    ("Bose", r"quiet\s?comfort(?:\s?(?:ultra|earbuds|qc\s?\d{2}|\d{2}|ii))*|qc\s?(?:ultra|\d{2})(?:\s?ii)?|nc\s?700|"
             r"soundlink(?:\s?(?:flex|revolve\+?|mini|max|micro|color|home))*(?:\s?ii)?|smart\s?soundbar\s?\d+", True, ""),
    ("Sonos", r"(?:beam|arc|one|move|roam|era|sub|five|ray|play)(?:\s?(?:sl|mini|ultra|\d{1,3}))?", True, ""),
    ("Beats", r"studio\s?(?:pro|buds\+?|\d)|solo\s?(?:pro|buds|\d)|powerbeats(?:\s?pro)?|fit\s?pro|pill(?:\+)?", True, ""),
    ("Canon", r"eos\s?(?:r\d{0,2}|rebel\s?t\d{1,2}i?|\d{1,4}d)(?:\s?mark\s?(?:ii|iii|iv))?", False, ""),
    ("Nikon", r"z\s?(?:\d{1,2}|fc|f)(?:\s?ii)?|d\d{3,4}", True, ""),
    ("DJI", r"mavic\s?(?:\d|air|mini|pro)(?:\s?(?:\d|pro|classic|zoom))*|mini\s?\d(?:\s?pro)?|air\s?\ds?|"
            r"avata(?:\s?\d)?|osmo\s?(?:pocket|action|mobile)(?:\s?\d)?|pocket\s?\d|neo|fpv", True, ""),
    # \d{1,4}(?!\d): a run of digits is read one way only (a repeated \d{1,3} backtracks exponentially).
    ("Garmin", r"(?:fenix|forerunner|venu|instinct|epix|vivoactive|edge|approach)(?:\s?(?:\d{1,4}(?!\d)x?|pro|plus|"
               r"sq|solar|sapphire))*", True, ""),
    ("Fitbit", r"(?:charge|versa|sense|inspire|luxe)(?:\s?\d)?", True, ""),
    ("Logitech", r"mx\s?(?:master|keys|anywhere|ergo)(?:\s?\d+s?)?|g\s?pro(?:\s?x)?(?:\s?superlight)?|g\d{3}|brio", True,
     ""),
    ("Ring", r"video\s?doorbell(?:\s?(?:pro|elite|wired|plus|\d))*|stick\s?up\s?cam|floodlight\s?cam|spotlight\s?cam",
     True, ""),
    # Laptops and desktops
    ("Asus", r"rog\s?(?:strix|zephyrus|flow|ally)(?:\s?(?:scar\s?)?[a-z]?\d{2})?|tuf\s?gaming(?:\s?[a-z]\d{2})?|"
             r"zenbook|vivobook", False, "computer"),
    ("Dell", r"xps(?:\s?\d{2})?|inspiron|optiplex", False, "computer"),
    ("Dell", r"latitude(?:\s?\d{4})?|precision\s?\d{4}|g15|g16", True, "computer"),
    ("Alienware", r"alienware(?:\s?(?:aurora|[amrx]\d{2}))?", False, "computer"),
    ("Lenovo", r"thinkpad(?:\s?[a-z]\d{1,2})?|thinkcentre|ideapad", False, "computer"),
    ("Lenovo", r"legion(?:\s?(?:go|\d))?|yoga", True, "computer"),
    ("HP", r"pavilion|omen|envy|spectre|elitebook|probook|victus", True, "computer"),
    ("Acer", r"predator(?:\s?(?:helios|triton|orion)(?:\s?\d+)?)?|nitro(?:\s?\d+)?|aspire(?:\s?\d+)?|swift(?:\s?\d+)?",
     True, "computer"),
    ("Acer", r"predator\s?gm7", True, "storage"),
    # Storage
    ("SanDisk", r"extreme(?:\s?pro)?(?:\s?portable)?|ultra(?:\s?3d)?", True, "storage"),
    ("Western Digital", r"(?:wd_?)?(?:black|blue|red|green|purple)(?:\s?(?:sn\d{3}x?|plus|pro))?|"
                        r"my\s?passport(?:\s?ultra)?|my\s?book|easystore|elements", True, "storage"),
    ("Crucial", r"mx500|bx500|p[35](?:\s?plus)?|t[57]00|x[69]|x10(?:\s?pro)?", True, "storage"),
    ("Kingston", r"a400|nv[123]|kc3000|fury(?:\s?(?:renegade|beast))?", True, "storage"),
    ("Seagate", r"(?:firecuda|barracuda|ironwolf(?:\s?pro)?|exos)(?:\s?\d{3})?|skyhawk(?:\s?ai)?|one\s?touch|"
                r"expansion", True, "storage"),
    ("LaCie", r"rugged(?:\s?(?:mini|ssd|pro))?|d2", True, "storage"),
    # Brand needed: these names are ordinary words otherwise
    ("Dyson", r"v(?:6|7|8|10|11|12|15)(?:\s?(?:animal|absolute|detect|motorhead|outsize))?|airwrap|supersonic", True, ""),
    ("Peloton", r"bike\s?\+|bike|tread|row", True, ""),
    ("Trek", r"(?:fx|domane|emonda|madone|marlin|fuel\s?ex|roscoe|checkpoint|verve|dual\s?sport|powerfly|allant|"
             r"rail)(?:\s?\+?\d+(?:\.\d)?)?", True, ""),
    ("Specialized", r"(?:sirrus|rockhopper|stumpjumper|allez|tarmac|roubaix|diverge|turbo\s?(?:levo|vado|como)|"
                    r"epic|enduro|chisel|crux|aethos)(?:\s?\d+(?:\.\d)?)?", True, ""),
    ("Giant", r"(?:defy|tcr|escape|talon|trance|reign|contend|revolt|stance|fathom)(?:\s?\d)?", True, ""),
    ("Cannondale", r"(?:synapse|caad\s?\d+|supersix(?:\s?evo)?|trail|quick|topstone|scalpel|habit|jekyll)(?:\s?\d)?",
     True, ""),
    ("Yeti", r"(?:tundra|hopper|roadie|rambler)(?:\s?\d+)?", True, ""),
    ("Weber", r"(?:genesis|spirit|summit|kettle|smokey\s?mountain)(?:\s?ii)?(?:\s?[a-z]{0,2}-?\d{3})?", True, ""),
    ("Traeger", r"(?:pro|ironwood|timberline|tailgater)(?:\s?\d{3})?", True, ""),
    ("Milwaukee", r"m(?:12|18)(?:\s?fuel)?", True, ""),
    ("DeWalt", r"(?:20|60)\s?v(?:\s?max)?|flexvolt|atomic", True, ""),
    ("Ryobi", r"one\s?\+|40\s?v", True, ""),
]
LINE_RES = [(brand, re.compile(_bounded(pat) + r"\+?", re.I), needs, group) for brand, pat, needs, group in LINES]
COMPONENT_BRANDS = {brand for brand, _, _, group in LINES if group == "component"}
# Companies that sell graphics cards under the chip maker's name ("EVGA RTX 3070 FTW3").
GPU_PARTNERS = {"EVGA", "Zotac", "MSI", "Gigabyte", "Asus", "ASRock", "PNY", "Sapphire", "XFX", "PowerColor"}
GPU_WORDS_RE = re.compile(r"(?<![a-z])(geforce|radeon|graphics\s?card|video\s?card|gpu|gddr\d\w*)(?![a-z])", re.I)
# "AirPods Pro (2nd generation)" -> "AirPods Pro 2"; "Sonos Beam Gen 2" -> "Sonos Beam 2" (not "PCIe Gen 4").
GENERATION_RE = re.compile(r"\(?\b(\d{1,2})(?:st|nd|rd|th)[\s-]?gen(?:eration)?\b\.?\)?|"
                           r"(?<!pcie)(?<!pcie\s)\(?\bgen(?:eration)?\s?(\d)\b\)?", re.I)

STORAGE_WORDS = r"ssds?|hard\s?drives?|hdd|nvme|sd\s?cards?|micro\s?sd|memory\s?cards?"
# "pulled from a laptop", "for your PC": the computer is context, not what's for sale.
SYSTEM_CONTEXT_RE = re.compile(r"(?i)\b(?:from|for|out\s+of|fits|compatible\s+with|in)\s+(?:an?\s+|the\s+|my\s+|your\s+)?"
                               r"(?:\w+\s+)?$")
STORAGE_RIGHT_AFTER_RE = re.compile(rf"\s*(?:{STORAGE_WORDS})(?![A-Za-z])", re.I)  # "PC Hard Drive"
SYSTEM_RE = re.compile(r"(?<![A-Za-z])(gaming\s?pc|gaming\s?laptop|gaming\s?computer|pc|desktop|computer|tower|"
                       r"laptop|notebook|workstation|rig|build|server|nas|motherboard|mobo)(?![A-Za-z])", re.I)
ACCESSORY_RE = re.compile(
    r"(?<![A-Za-z])(cases?|covers?|chargers?|charging|cables?|cords?|screen protectors?|protectors?|skins?|"
    r"mounts?|stands?|docks?|adapters?|replacement|compatible|fits|straps?|bands?|controllers?|games?|"
    r"headset|keyboard|remote|sleeve|bag|holder|" + STORAGE_WORDS + r")(?![A-Za-z])", re.I)
STORAGE_WORD_RE = re.compile(rf"^(?:{STORAGE_WORDS})$", re.I)
STORAGE_IN_TITLE_RE = re.compile(rf"(?<![A-Za-z])(?:{STORAGE_WORDS}|m\.2|solid\s?state)(?![A-Za-z])", re.I)
# "512GB SSD", "1TB NVMe": a spec of the computer or console, not an add-on for it.
CAPACITY_BEFORE_RE = re.compile(r"(?:\d\s?(?:gb|tb)|(?<!\d)(?:128|256|512|1024|2048))\s*$", re.I)

CAPACITY_RE = re.compile(r"(?<![\w.])(\d{1,4}(?:\.\d)?)\s?(gb|tb)(?![a-z])", re.I)
UNITLESS_SSD_RE = re.compile(r"(?<![\w.])(128|256|512|1024|2048)\s?(?=ssd|storage)", re.I)
STORAGE_AFTER_RE = re.compile(r"^\s*(?:nvme\s*|m\.2\s*|sata\s*|pcie\s*)?(?:ssd|storage|hdd|hard\s?drive|flash|nvme|"
                              r"emmc|portable|external|internal)", re.I)
RAM_AFTER_RE = re.compile(r"^\s*(?:of\s+)?(?:(?:lp)?ddr\d\w*\s*)?(?:ram|memory|ddr|unified|vram|gddr)", re.I)


def _capacity(title: str) -> str | None:
    """Storage capacity ("256GB", "1TB"): the one labeled as storage, else the only one
    that isn't RAM. For SSDs, phones and consoles a different capacity is a different product."""
    labeled, plain = [], []
    for m in CAPACITY_RE.finditer(title):
        value = f"{m.group(1)}{m.group(2).upper()}"
        rest = title[m.end():]
        if STORAGE_AFTER_RE.match(rest):
            labeled.append(value)
        elif not RAM_AFTER_RE.match(rest) and not title[:m.start()].rstrip().endswith("("):
            plain.append(value)
    for m in UNITLESS_SSD_RE.finditer(title):
        labeled.append(f"{m.group(1)}GB")
    if labeled:
        return labeled[0]
    plain = list(dict.fromkeys(plain))
    return plain[0] if len(plain) == 1 else None

LABELED_RE = re.compile(
    r"(?<![A-Za-z])(?:model|mdl|m/n|p/n|part|style|sku|cat(?:alog)?)"
    r"(?:\s*(?:no\.?|num(?:ber)?|#))?\s*[:#.\-]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\-./]{1,24}[A-Za-z0-9])", re.I)
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:[-./][A-Za-z0-9]+){0,3}(?![A-Za-z0-9])")
UNIT_RE = re.compile(
    r"^\d+(?:[.,]\d+)?(?:gb|tb|mb|kb|in|inch|inches|ft|feet|mm|cm|m|km|v|volt|w|watt|kw|kwh|hp|cc|k|mah|wh|hz|"
    r"ghz|mhz|rpm|p|i|pc|pcs|pk|pack|ct|count|lb|lbs|oz|qt|gal|mph|x|s|st|nd|rd|th|yr|yrs|year|years|mo|mos|ml|l|a|"
    r"ah|mp|fps|am|pm|br|ba|bd|bed|bath|sqft|sf|ac|t|g|kg|ton|door|dr|row|cyl|owner|speed|spd|seater|seat|"
    r"wd|piece|pieces|ply|gauge|ga|amp|amps|btu|cu|cuft|pt|day|days|hr|hrs|min|mins|wk|ish|gallon|gallons|"
    r"inches|quart|liter|litre|pound|pounds|foot|meter|meters|yard|yards|month|months|week|weeks|hour|hours)$",
    re.I)
NOT_MODEL_RE = re.compile(
    r"^(?:\d+x\d+(?:x\d+)?|(?:lp|g)?ddr\d.*|usb\S*|hdmi\S*|wi-?fi\d*|cat\d\w?|bt\d.*|pcie\S*|sata\S*|mp[34]|"
    r"covid\S*|\d+(?:st|nd|rd|th)|x\d+|[a-z]\d|\d[a-z]|v\d+|gen\d+|\d+(?:-\d+)+[a-z]*|\d+/\d+.*|"
    r"[a-z]+-\d+(?:\.\d+)?(?:in|ft|mm|gb|v)|q[1-4]|[1-9]k|\d+k|[a-z]{2,3}\d)$",
    re.I)


def _is_unit(token: str) -> bool:
    """"256GB", "10-speed", "3-piece", "65in": sizes and counts, not model numbers."""
    return bool(UNIT_RE.match(token) or UNIT_RE.match(token.replace("-", "")))

# How words are written in product names; anything else: words with a digit upper-case,
# other words capitalized.
CASING = {w.lower(): w for w in (
    "iPhone iPad iMac MacBook AirPods HomePod PlayStation Xbox GameCube GoPro OLED RTX GTX RX Ti XT XTX SE XL "
    "XR XS FE DS 3DS 2DS PSP TV mini U PS NES SNES TCR FX CAAD EVO DJI HERO V Animal EX Pro Max Plus Ultra Air "
    "Lite Switch Nintendo Galaxy Note Fold Flip Tab Buds Watch Apple Core Ryzen Steam Deck Quest Meta Oculus "
    "Black Pixel Kindle Paperwhite Roomba Wii Game Boy Advance Color SP Slim Digital Edition Super Surface "
    "Laptop Book Go Studio Vita Series One Radeon Fuel Echo Dot Show Fire Stick QuietComfort SoundLink EOS MX "
    "VR VR2 II III IV AirTag Chromecast Nest Hub Portal Mavic Osmo Avata Fenix Forerunner Venu Epix Powerbeats").split()}


def _case_word(word: str) -> str:
    low = word.lower()
    if low in CASING:
        return CASING[low]
    if re.match(r"^i[3579](?:-|$)", low):
        return "i" + word[1:].upper()
    if re.search(r"\d", word):
        return word.upper()
    if len(word) <= 3 and word.isupper():
        return word
    return word[:1].upper() + word[1:].lower()


def _line_name(text: str) -> str:
    s = " ".join(text.split())
    s = re.sub(r"(?i)\bquiet\s?comfort|\bqc(?=\s?(?:\d|ultra))", "QuietComfort", s)   # QC45 = QuietComfort 45
    s = re.sub(r"(?i)\b(iphone|ipad|galaxy|xbox|series|pixel|quest|hero|rtx|gtx|ryzen|playstation|airpods|"
               r"core|watch|switch|macbook|steam|quietcomfort|eos|mavic|fenix|forerunner)(?=[a-z0-9])", r"\1 ", s)
    s = re.sub(r"(?i)(\d)(pro|max|plus|mini|ultra|oled|lite|slim|super|ti|xl|fe)\b", r"\1 \2", s)
    s = re.sub(r"(?i)\bpro\s?max\b", "Pro Max", s)
    words = [_case_word(w) for w in s.split()]
    # "QuietComfort QC45" -> "QuietComfort QuietComfort 45" -> "QuietComfort 45"
    return " ".join(w for i, w in enumerate(words) if i == 0 or w.lower() != words[i - 1].lower())


def _model_numbers(title: str, texts: list[str],
                   skip_spans: list[tuple[int, int]]) -> tuple[list[str], list[str], list[tuple[int, int]]]:
    """Model numbers: those labeled in any text ("Model: DCD771C2"), and unlabeled
    ones in the title. Returns (labeled, unlabeled, title spans of the unlabeled)."""
    labeled = []
    for text in texts:
        for m in LABELED_RE.finditer(text):
            value = m.group(1)
            if re.search(r"\d", value) and len(_squash(value)) >= 3 and not YEAR_RE.fullmatch(value) \
                    and not _is_unit(value) \
                    and (not NOT_MODEL_RE.match(value) or re.fullmatch(r"\d{3,}(?:-\d{2,})+", value)):
                # A labeled "81150-06500" is a part number, though unlabeled it could be a range.
                labeled.append(value)
    found, spans = [], []
    for m in TOKEN_RE.finditer(title):
        if any(m.start() < e and s < m.end() for s, e in skip_spans):
            continue
        token = m.group(0)
        core = _squash(token)
        if not (re.search(r"\d", core) and re.search(r"[a-z]", core) and 4 <= len(core) <= 20):
            continue
        if _is_unit(token) or NOT_MODEL_RE.match(token):
            continue
        found.append(token)
        spans.append((m.start(), m.end()))
    return labeled, found, spans


# ------------------------------------------------------------------ details object


def _flat(obj, prefix: str = "", out: dict | None = None, depth: int = 0) -> dict:
    """Flatten the details object to {lower-case key: text}."""
    out = {} if out is None else out
    if depth > 3:
        return out
    if isinstance(obj, dict):
        # {"label": "Make", "value": "Toyota"} style pairs
        label = obj.get("label") or obj.get("name") or obj.get("title")
        value = obj.get("value") if "value" in obj else obj.get("text") if "text" in obj else obj.get("display_value")
        if isinstance(label, str) and isinstance(value, (str, int, float)) and not isinstance(value, bool):
            out.setdefault(label.strip().lower().replace(" ", "_"), str(value).strip())
        for key, value in obj.items():
            _flat(value, str(key).lower(), out, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:50]:
            _flat(item, prefix, out, depth + 1)
    elif isinstance(obj, (str, int, float)) and not isinstance(obj, bool) and prefix:
        text = str(obj).strip()
        if text:
            out.setdefault(prefix, text)
    return out


def _from_details(details) -> dict:
    flat = _flat(details) if isinstance(details, dict) else {}
    got: dict = {}
    for key, value in flat.items():
        if len(value) > 80:
            continue
        if key == "vin" or key.endswith("_vin"):
            got.setdefault("vin", value)
        elif "year" in key and re.fullmatch(r"(?:19|20)\d{2}", value):
            got.setdefault("year", int(value))
        elif "make" in key or "manufacturer" in key:
            got.setdefault("make", value)
        elif "model" in key and "year" not in key:
            got.setdefault("model", value)
        elif "trim" in key:
            got.setdefault("trim", value)
        elif "mileage" in key or "odometer" in key:
            got.setdefault("mileage", value)
        elif "brand" in key:
            got.setdefault("brand", value)
    return got


# ------------------------------------------------------------------ putting it together


def _slug(text) -> str:
    return _squash(str(text or "")).replace("playstation", "ps")


def _empty() -> dict:
    return {"kind": "unknown", "name": None, "brand": None, "model": None, "year": None, "trim": None,
            "vin": None, "mileage_miles": None, "capacity": None, "category": None, "fits": None,
            "model_numbers": [], "key": None,
            "confidence": "none", "evidence": []}


def _confidence(score: int) -> str:
    return "high" if score >= 3 else "medium" if score == 2 else "low" if score == 1 else "none"


def _part_word(title: str, skip: tuple[int, int] | None) -> str | None:
    for m in PART_RE.finditer(title):
        if skip and skip[0] <= m.start() < skip[1]:
            continue
        # Only the words between the vehicle and the part word count: "F-150 tailgate"
        # is a part, "Odyssey 8 seats" and "Civic new engine" are vehicles.
        before = title[skip[1]:m.start()] if skip and m.start() >= skip[1] else title[:m.start()]
        if PART_NEGATED_RE.search(before):
            continue
        return m.group(1).lower()
    return None


def _generations(title: str) -> str:
    return " ".join(GENERATION_RE.sub(lambda m: f" {m.group(1) or m.group(2)} ", title).split())


def identify(listing: dict) -> dict:
    """What product a listing is selling. See the module docstring for the fields."""
    title = " ".join(str(listing.get("title") or "").split())
    description = str(listing.get("description") or "")
    raw_details = listing.get("details")
    details = _from_details(raw_details)
    detail_text = " ".join(f"{k}: {v}" for k, v in _flat(raw_details).items()) if isinstance(raw_details, dict) else ""
    vehicle = _vehicle(title, description, details)
    if vehicle:
        return vehicle
    out = _item(_generations(title), description, details, detail_text)
    photo_text = listing.get("photo_text")
    if out.pop("_photo_ok", False) and isinstance(photo_text, list) and photo_text:
        _add_photo(out, [str(t) for t in photo_text if isinstance(t, str)][:200])
    out.pop("_line", None)
    return out


# ------------------------------------------------------------------ text read from the photo

# Drive model numbers as printed on labels. OCR reads 0 as O, so digit groups accept O.
_D = "[0-9O]"
DRIVE_MODELS: list[tuple[str, re.Pattern]] = [
    ("Seagate", re.compile(rf"(?<![A-Z0-9])ST\s?({_D}{{3,5}})([A-Z]{{2}})({_D}{{3,4}})(?![A-Z0-9])")),   # ST4000VX000
    ("Western Digital", re.compile(rf"(?<![A-Z0-9])WD\s?({_D}{{2,5}})([A-Z]{{4,6}})(?![A-Z0-9])")),     # WD85PURZ
    ("Toshiba", re.compile(rf"(?<![A-Z0-9])(MQ|MG|DT|HDW)({_D}{{2}})([A-Z]{{3,4}})({_D}{{3}})(?![A-Z0-9])")),
    ("HGST", re.compile(rf"(?<![A-Z0-9])(HU[ASHC])({_D}{{6}})([A-Z]{{3}})({_D}{{3}})(?![A-Z0-9])")),
    ("Samsung", re.compile(r"(?<![A-Z0-9])MZ-?([0-9A-Z]{5,8})(?![A-Z0-9])")),                            # MZ-77E500
    ("Crucial", re.compile(rf"(?<![A-Z0-9])CT({_D}{{3,4}})([A-Z0-9]{{3,8}})(?![A-Z0-9])")),              # CT1000P3SSD8
]
# A capacity on a line of its own is the big print on a label ("8TB", "500GB").
# OCR slips: S for 5, O for 0, I/l for 1, 8 for B. ("ATB" can be 1TB or 4TB, so A isn't guessed.)
PHOTO_CAPACITY_RE = re.compile(r"^\s*([0-9OSIl]{1,4}(?:\.\d)?)\s?([GT])[B8]\s*$", re.I)
# A model number printed on a line of its own, next to the brand ("BIWIN" / "AS423").
LABEL_MODEL_LINE_RE = re.compile(r"^\s*(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])([A-Za-z0-9][A-Za-z0-9-]{2,10}[A-Za-z0-9])\s*$")
DRIVE_SIZES_GB = {16, 32, 64, 120, 128, 160, 240, 250, 256, 320, 480, 500, 512, 640, 750, 960, 1000, 2000, 4000}
DRIVE_SIZES_TB = {1, 1.5, 2, 3, 4, 5, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30}
# Lines on a label that are never the model: serial, IDs, dates, power.
NOT_MODEL_LINE_RE = re.compile(r"(?i)\b(?:s/?n|serial|psid|wwn|dom|date|fw|r/n|site|lot|dcm|dcx)\b|\breg\.?\s*mod")


def _drive_model(text: str) -> tuple[str, str] | None:
    for maker, pattern in DRIVE_MODELS:
        m = pattern.search(text.upper())
        if m:
            raw = m.group(0).replace(" ", "")
            prefix_len = len(raw) - len("".join(m.groups()))
            fixed = raw[:prefix_len] + "".join(g.replace("O", "0") if re.fullmatch(_D + "+", g) else g
                                               for g in m.groups())
            return maker, fixed
    return None


def _photo_capacity(lines: list[str]) -> str | None:
    found = []
    for line in lines:
        m = PHOTO_CAPACITY_RE.match(line)
        if not m:
            continue
        num = m.group(1).translate(str.maketrans("OoSsIl", "005511"))
        try:
            value = float(num)
        except ValueError:
            continue
        unit = m.group(2).upper()
        if (unit == "G" and value in DRIVE_SIZES_GB) or (unit == "T" and value in DRIVE_SIZES_TB):
            found.append(f"{value:g}{unit}B")
    found = list(dict.fromkeys(found))
    return found[0] if len(found) == 1 else None


def _read_photo(lines: list[str], title_brand: str | None, title_capacity: str | None = None) -> dict:
    """Brand, product line, model numbers, capacity and storage words in label text."""
    text = " | ".join(lines)
    capacity = _photo_capacity(lines)
    found = [x for x in (_drive_model(line) for line in lines if not NOT_MODEL_LINE_RE.search(line)) if x]
    size = capacity or title_capacity
    if size and len(found) > 1:
        # OEM labels list several drives ("ST2000NX0253", "ST1000NX0423"); Seagate's number is the size in GB.
        gb = int(float(size[:-2]) * (1000 if size.upper().endswith("TB") else 1))
        found.sort(key=lambda x: not (x[0] == "Seagate" and x[1][2:].startswith(f"{gb}")))
    maker = found[0][0] if found else None
    models = [x[1] for x in found]
    drive_model = models[0] if models else None
    for line in lines:
        if NOT_MODEL_LINE_RE.search(line):
            continue
        for m in LABELED_RE.finditer(line):
            value = m.group(1).upper()
            if re.search(r"\d", value) and len(_squash(value)) >= 4 and not _is_unit(value) \
                    and not YEAR_RE.fullmatch(value) \
                    and (not NOT_MODEL_RE.match(value) or re.fullmatch(r"\d{3,}(?:-\d{2,})+", value)):
                # "MDL: WD85PURZ-85C4WY0" is the full part number of the WD85PURZ already found.
                if not any(_slug(value).startswith(_slug(x)) for x in models):
                    models.append(value)
    brands = [BRAND_NAMES.get(_squash(m.group(0))) for m in BRAND_RE.finditer(text)]
    brands = [b for b in brands if b]
    # "Purple" on a label is usually a color; brands that are words count only beside a model number.
    brand = maker or (title_brand if title_brand in brands else None) or \
        next((b for b in brands if b not in AMBIGUOUS_BRANDS), None)
    if not brand and models and brands:
        brand = brands[0]
    if brand and not models:
        models = [m.group(1).upper() for line in lines for m in [LABEL_MODEL_LINE_RE.match(line)]
                  if m and not _is_unit(m.group(1)) and not NOT_MODEL_RE.match(m.group(1))][:1]
    line = None
    for lbrand, pattern, needs, group in LINE_RES:
        if group == "storage" and lbrand in (brand, title_brand):
            m = pattern.search(text)
            if m:
                line = (lbrand, _line_name(m.group(0)))
                break
    return {"brand": brand, "line": line, "model_numbers": _dedupe(models)[:3], "drive_model": drive_model,
            "capacity": capacity,
            "storage": bool(STORAGE_IN_TITLE_RE.search(text) or maker or line)}


def _add_photo(out: dict, lines: list[str]) -> None:
    """Fill what the title left out with what the photo's label says. The title wins
    where both say something; a different capacity is reported, not chosen."""
    photo = _read_photo(lines, out.get("brand"), out.get("capacity"))
    if out.get("category") not in (None, "storage"):
        return
    used, score = [], {"high": 3, "medium": 2, "low": 1}.get(out.get("confidence"), 0)
    brand, line = out.get("brand"), out.get("_line")
    if photo["brand"] and not brand:
        brand = photo["brand"]
        used.append("brand")
        score += 1
    if photo["line"] and not line and (not brand or photo["line"][0] == brand):
        line = photo["line"]
        brand = brand or line[0]
        used.append("product line")
        score += 3
    numbers = list(out.get("model_numbers") or [])
    new = [n for n in photo["model_numbers"] if not any(_slug(n) == _slug(x) for x in numbers)]
    if new:
        numbers = (new + numbers)[:3] if not numbers else (numbers + new)[:3]
        used.append("model number")
        score += 2
    capacity = out.get("capacity")
    if photo["capacity"]:
        if not capacity:
            capacity = photo["capacity"]
            used.append("capacity")
        elif photo["capacity"].lower() != capacity.lower():
            out["mismatch"] = [f"capacity: title says {capacity}, label says {photo['capacity']}"]
    if photo["storage"] and out.get("category") is None:
        out["category"] = "storage"
        used.append("drive")
    if not used:
        return
    out["evidence"] = list(out.get("evidence") or []) + [f"photo: {', '.join(used)}"]
    out["from_photo"] = used
    out["capacity"] = capacity
    if brand or line or numbers:
        name, key = _name_and_key(brand or (line[0] if line else None), line, numbers, capacity)
        if photo["drive_model"] and not out.get("_line"):
            # A drive's model number pins it down better than its line ("WD Blue" is drives and SSDs).
            key = f"model:{_slug(photo['drive_model']).upper()}"
            if photo["drive_model"] not in name:
                name = f"{name} {photo['drive_model']}"
        out.update(kind="item", name=name, brand=brand or (line[0] if line else None),
                   model=line[1] if line else (numbers[0] if numbers else None), model_numbers=numbers,
                   key=key, confidence=_confidence(min(score, 3)))


def _vehicle(title: str, description: str, details: dict) -> dict | None:
    found = _vehicle_from_title(title)
    if details.get("make") or (details.get("model") and details.get("year")):
        found = found or {}
        make = MAKE_ALIASES.get(_squash(details.get("make", "")), details.get("make")) or found.get("make")
        model = details.get("model")
        if model and make in MODEL_NAMES:
            model = MODEL_NAMES[make].get(_squash(model), model)
        found = {"make": make, "model": model or found.get("model"),
                 "year": details.get("year") or found.get("year"),
                 "trim": details.get("trim") or found.get("trim"),
                 "strength": 3, "span": found.get("span"), "evidence": "details: make/model/year",
                 "from_details": True}
    vin = _find_vin(f"{details.get('vin', '')} {title} {description}")
    if not found and not vin:
        return None

    found = found or {"make": None, "model": None, "year": None, "trim": None, "strength": 0, "span": None,
                      "evidence": None}
    evidence = [found["evidence"]] if found["evidence"] else []
    strength = found["strength"]
    if vin:
        valid = vin_check_ok(vin)
        evidence.append("VIN" + (" with a valid check digit" if valid else ", labeled"))
        strength = 3 if valid else strength + 1
        if found["year"] is None:
            found["year"] = vin_year(vin)
    make, model, year, trim = found["make"], found["model"], found["year"], found["trim"]
    name = " ".join(str(x) for x in (year, make, model, trim) if x)

    out = _empty()
    out.update(brand=make, model=model, year=year, trim=trim, confidence=_confidence(min(strength, 3)),
               evidence=evidence)

    part = None if found.get("from_details") else _part_word(title, found["span"])
    if part and make:
        labeled, tokens, _ = _model_numbers(title, [title, description], [found["span"]] if found["span"] else [])
        numbers = _dedupe(labeled + tokens)[:3]
        out.update(kind="vehicle_part", fits=name, model_numbers=numbers,
                   name=f"{part[:1].upper()}{part[1:]} for {name}",
                   key=f"model:{_slug(numbers[0]).upper()}" if numbers else None)
        out["evidence"].append(f"title: part word '{part}'")
        return out

    mileage = None
    if details.get("mileage"):
        mileage = _mileage(details["mileage"]) or _mileage(details["mileage"] + " mi")
    out.update(kind="vehicle", name=name or f"Vehicle {vin}", vin=vin,
               mileage_miles=mileage or _mileage(f"{title}\n{description}"))
    if make and model:
        out["key"] = ":".join(["vehicle", _slug(make), _slug(model)] + ([str(year)] if year else []))
    elif vin:
        out["key"] = f"vin:{vin}"
    return out


def _dedupe(values: list[str]) -> list[str]:
    seen, out = set(), []
    for v in values:
        if _slug(v) not in seen:
            seen.add(_slug(v))
            out.append(v)
    return out


def _accessory(title: str, line_span: tuple[int, int], line_group: str, other_brand: bool) -> re.Match | None:
    """"Case for iPhone 12", "iPhone 12 case" and "PNY SSD ... Steam Deck" are accessories;
    "iPhone 12 with case", "MacBook 512GB SSD" and "Samsung T7 SSD" aren't."""
    for m in ACCESSORY_RE.finditer(title):
        word = m.group(1).lower()
        if word.startswith("game") and re.match(r"(?i)\s?(?:console|system)", title[m.end():]):
            continue  # "Video Game Console" is the console
        if word == "headset" and re.search(r"(?i)\b(?:vr|standalone|all-in-one)\s?$", title[:m.start()]):
            continue  # "Quest 3 VR Headset" is the headset
        storage = bool(STORAGE_WORD_RE.match(m.group(1)))
        if storage and CAPACITY_BEFORE_RE.search(title[:m.start()]):
            continue
        if other_brand:
            return m
        if m.start() >= line_span[1]:
            if storage and line_group in ("storage", "computer"):
                continue
            between = title[line_span[1]:m.start()]
            if not re.search(r"(?i)\bwith\b|\bw/|\band\b|\bplus\b|\binclud|\bcomes\b|[+&,|(]", between):
                return m
        elif m.end() <= line_span[0] and re.search(r"(?i)\b(?:for|fits|compatible)\b", title[m.end():line_span[0]]):
            return m
    return None


def _word(word: str) -> str:
    """How an accessory word reads in a name: "SSD", "Case"."""
    word = " ".join(word.split())
    return word.upper() if word.lower() in ("ssd", "ssds", "hdd", "nvme") else word[:1].upper() + word[1:].lower()


def _item(title: str, description: str, details: dict, detail_text: str) -> dict:
    out = _empty()
    brand_m = BRAND_RE.search(title)
    brand = BRAND_NAMES.get(_squash(brand_m.group(0))) if brand_m else None

    matches = []  # (brand, match, group), the first match of each line pattern
    for lbrand, pattern, needs, group in LINE_RES:
        if needs and brand != lbrand:
            continue
        m = pattern.search(title)
        if m:
            matches.append((lbrand, m, group))
    products = [x for x in matches if x[2] != "component"]
    components = sorted((x for x in matches if x[2] == "component"), key=lambda x: x[1].start())
    system_m = SYSTEM_RE.search(title)

    # The product is the brand's own line ("ASUS ROG Strix G16 ... RTX 5080"), else the
    # first line named. A lone CPU or GPU is the product only when the title isn't a PC
    # or another brand's machine ("RTX 3080 Ti Founders Edition").
    chosen = None
    if products:
        chosen = min(products, key=lambda x: (x[0] != brand, x[1].start(), -len(x[1].group(0))))
        # "ASUS ROG Strix RTX 3080 graphics card" is the card, not a ROG Strix laptop.
        if chosen[2] == "computer" and chosen[0] in GPU_PARTNERS and components and not system_m \
                and GPU_WORDS_RE.search(title):
            chosen = components[0]
    elif components and not system_m and not (brand and brand not in COMPONENT_BRANDS | GPU_PARTNERS):
        chosen = components[0]
    line, line_brand, line_group, line_span = None, None, "", None
    if chosen:
        line_brand, m, line_group = chosen
        line, line_span = _line_name(m.group(0)), (m.start(), m.end())
    parts = [] if line_group == "component" else \
        [f"{b} {_line_name(m.group(0))}" for b, m, _ in components]

    skip = [(m.start(), m.end()) for _, m, _ in matches]
    if brand_m:
        skip.append((brand_m.start(), brand_m.end()))
    labeled, tokens, token_spans = _model_numbers(title, [title, description, detail_text], skip)
    model_numbers = [n for n in _dedupe(labeled + tokens) if not line or _slug(n) not in _slug(line)][:3]
    capacity = _capacity(title)

    if brand in AMBIGUOUS_BRANDS and not (line or model_numbers):
        brand = None
    evidence, score = [], 0
    if brand:
        evidence.append("title: brand")
    elif details.get("brand"):
        brand = BRAND_NAMES.get(_squash(details["brand"]), details["brand"])
        evidence.append("details: brand")
    if brand:
        score += 1
    if line:
        score += 3
        evidence.append("title: product line")
    if labeled:
        score += 2
        evidence.append("labeled model number")
    elif tokens:
        near_brand = bool(brand_m and brand and any(0 <= s - brand_m.end() <= 3 for s, _ in token_spans))
        score += 2 if near_brand else 1
        evidence.append("title: model number" + (" after the brand" if near_brand else ""))
    out["capacity"] = capacity
    # What sort of thing it is, for pricing: "storage" (a drive), "computer", "component" (CPU/GPU).
    # "1TB NVMe pulled from laptop" and "Laptop Hard Drive" are drives; "Dell laptop 1TB SSD" is a computer.
    is_system = bool(system_m and not SYSTEM_CONTEXT_RE.search(title[:system_m.start()])
                     and not STORAGE_RIGHT_AFTER_RE.match(title[system_m.end():]))
    if line_group in ("storage", "computer", "component"):
        out["category"] = line_group
    elif is_system or (system_m and parts):
        out["category"] = "computer"
    elif STORAGE_IN_TITLE_RE.search(title):
        out["category"] = "storage"

    if line:
        other_brand = bool(brand and brand != line_brand and brand not in COMPONENT_BRANDS
                           and not (line_group == "component" and brand in GPU_PARTNERS))
        accessory = _accessory(title, line_span, line_group, other_brand)
        if accessory:
            target = line if line.lower().startswith(line_brand.lower()) else f"{line_brand} {line}"
            word = _word(accessory.group(1))
            maker = brand if other_brand else None
            name = f"{maker} {word} for {target}" if maker else f"{word} for {target}"
            if STORAGE_WORD_RE.match(accessory.group(1)):
                out["category"] = "storage"  # "SSD for PS5" is a drive
            out.update(kind="accessory", name=name, brand=maker, fits=target, model_numbers=model_numbers,
                       key=f"model:{_slug(model_numbers[0]).upper()}" if model_numbers else None,
                       confidence="high" if labeled else "medium",
                       evidence=evidence + [f"title: accessory word '{accessory.group(1)}'"])
            return out

    if not line and parts and system_m:
        # A PC or laptop known by its parts: "Custom Gaming PC | Ryzen 5 2600 | GTX 1070".
        # Builds differ in everything else, so there's no key to group them by.
        system = " ".join(w if w.lower() != "pc" else "PC" for w in
                          (_case_word(x) for x in system_m.group(1).split()))
        maker = f"{brand} " if brand and brand not in COMPONENT_BRANDS else ""
        out.update(kind="item", name=f"{maker}{system} with {', '.join(parts)}", brand=brand or None,
                   model_numbers=model_numbers, confidence="medium",
                   evidence=evidence + ["title: computer with these parts"])
        return out

    out["_photo_ok"] = True  # a plain item: label text in its photo may say more
    if not (brand or line or model_numbers):
        return out
    brand = brand or line_brand
    name, key = _name_and_key(brand, (line_brand, line) if line else None, model_numbers, capacity)
    out.update(kind="item", name=name, brand=brand, model=line or (model_numbers[0] if model_numbers else None),
               model_numbers=model_numbers, key=key, confidence=_confidence(min(score, 3)), evidence=evidence,
               _line=(line_brand, line) if line else None)
    return out


def _name_and_key(brand: str | None, line: tuple[str, str] | None, model_numbers: list[str],
                  capacity: str | None) -> tuple[str, str | None]:
    if line:
        line_brand, line_name = line
        name = line_name if brand and line_name.lower().startswith(brand.lower()) else f"{brand} {line_name}"
        # "Nintendo Switch OLED" and "Switch OLED" are the same product.
        line_slug = _slug(line_name)
        if line_slug.startswith(_slug(line_brand)) and line_slug != _slug(line_brand):
            line_slug = line_slug[len(_slug(line_brand)):]
        return name, f"line:{_slug(line_brand)}:{line_slug}" + (f":{capacity.lower()}" if capacity else "")
    name = " ".join(x for x in (brand, model_numbers[0] if model_numbers else None) if x)
    return name, (f"model:{_slug(model_numbers[0]).upper()}" if model_numbers else None)


def add_products(result: object) -> object:
    """Put a "product" object on every listing of a search or listing-details result."""
    listings = result.get("data") or result.get("listings") if isinstance(result, dict) else None
    for listing in listings if isinstance(listings, list) else []:
        if isinstance(listing, dict):
            try:
                listing["product"] = identify(listing)
            except Exception as err:  # one odd listing must never break the whole result
                listing["product"] = {**_empty(), "evidence": [f"error: {type(err).__name__}"]}
    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Identify the product in each listing of a saved mp-bridge result.")
    p.add_argument("file", help="JSON from mpbridge.py (a result or a job record), or - for stdin")
    p.add_argument("--json", action="store_true", help="print the whole result with product added")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8-sig")
    data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"]
    add_products(data)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    listings = data.get("data") or data.get("listings") or [] if isinstance(data, dict) else []
    for listing in listings:
        prod = listing.get("product") or {}
        print(f"{prod.get('confidence', ''):6} {prod.get('kind', ''):12} {str(prod.get('name') or '-')[:40]:40} "
              f"{prod.get('key') or '-':36} | {str(listing.get('title') or '')[:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
