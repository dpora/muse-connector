# mp-bridge

Run Facebook Marketplace searches from your own code, with Muse doing the
Facebook side through its own `facebook-cli` connector.

```
your code ──POST /v1/jobs──▶ Cloudflare Worker (D1 queue) ◀──GET /v1/poll/<token>── Muse hook (every 15s)
    ▲                                 ▲                                                    │ wake
    └──────GET /v1/jobs/:id───────────┤                                                    ▼
                                      └──claim / result (agent key)── Muse agent ── run_job.py ── facebook-cli
```

| Path | Runs on | What it is |
|---|---|---|
| `worker/` | Cloudflare | The queue: `src/index.js`, `schema.sql`, `wrangler.toml` |
| `client/mpbridge.py` | your PC | Queues a job and waits for the JSON (Python 3.9+, stdlib only) |
| `client/identify.py` | your PC | Works out which product each listing is selling (used by the client and demo) |
| `client/market.py` | your PC | Market value for electronics listings from eBay (same product, size and specs) and the rest of the search |
| `client/photos.py` | your PC | Reads the text in listing photos with PaddleOCR, when installed (optional) |
| `muse/run_job.py` | Muse VM | Claims a job, runs facebook-cli, posts the result |
| `muse/poll-hook.sh` | Muse VM | The hook script that polls the queue |
| `muse/SETUP.md` | — | The message to send Muse to set it all up |
| `tests/` | your PC | Tests for the Python parts |

## What a job can do

Only three read-only commands: `marketplace search`, `marketplace listing
details` and `marketplace seller-info`. The Worker checks every job against a
fixed schema, and `run_job.py` checks it again inside Muse and builds the
command as an argument list with no shell. A free-text instruction can't get
through, so nobody who reaches the queue can make Muse post, message or edit
anything.

Job JSON (`POST /v1/jobs`):

```json
{"op": "search", "query": ["road bike", "bicycle"], "latitude": 37.77, "longitude": -122.42,
 "radius_miles": 15, "max_price": 400, "max_listing_age_days": 7, "sort_by": "creation_time_descend",
 "conditions": ["used"], "delivery_method": "local_pickup_only", "limit": 20}

{"op": "listing_details", "listing_ids": ["1234567890"]}
{"op": "seller_info", "listing_ids": ["1234567890"]}
```

Search fields: `query` (1–3 terms), `min_price`, `max_price`, `latitude` +
`longitude`, `radius_miles` or `radius_km`, `max_listing_age_days`, `sort_by`
(`best_match`, `creation_time_descend`, `price_ascend`, `price_descend`,
`distance_ascend`), `conditions`, `delivery_method` (`local_pickup_only`,
`shipping_only`, `pickup_and_shipping`), `category_ids` (numeric IDs or the
names facebook-cli documents: `vehicles`, `auto-parts`, `bikes`, `bicycles`,
`electronics`, `home`, `furniture`, `garden`, `clothing`, `apparel`, `toys`,
`games`, `sports`, `outdoor`, `hobbies`, `music`, `instruments`, `office`,
`pet`, `pets`, `family`, `entertainment`, `housing`, `free`, `classifieds`,
`specialty`, `miscellaneous`; an unknown name would silently match nothing, so
others are rejected), `limit` (≤ 20),
`after` (the previous page's `paging.cursors.after`), and for vehicles
`min_year`, `max_year`, `min_mileage_miles`, `max_mileage_miles`,
`transmission`. Location is coordinates only: facebook-cli takes no place name.

`enrich` (a list of `seller` and/or `details`) makes the same job also run
`listing details` and `seller-info` for every listing the search found, in
batches of 10, and merge them in. The client asks for both unless you pass
`--basic`. A failed lookup never fails the search; its reason goes in
`enrichment.errors`.

## What a listing contains

From the search: `listing_id`, `product_url`, `title`, `description`,
`price` (formatted, such as `"$350"`), `condition`, `location`, `distance`,
`listing_status`, `creation_date`, `listing_created_at` (UTC and local),
`image_url` (the main photo only; a signed link that expires) and `seller_id`.

With `details`: `details`, an object of extra attributes that was empty
(`{}`) for the bikes tested and may fill in for categories like vehicles, plus
any field the search left empty.

With `seller`: `seller.seller_name` and `seller.trust_signals`
(`rating_average`, `rating_count`, `account_age_in_years`, and other signals
when Facebook has them).

Added by the client: `price_amount` and `distance_miles` as numbers, and
`product`, which says what the listing is selling (see below).

## Product identification

`client/identify.py` reads each listing's title, description and `details`
and adds a `product` object. It runs on your PC with fixed rules: no network,
no model calls, no extra cost.

```json
{"kind": "vehicle", "name": "2012 Chevrolet Silverado 1500 LT", "brand": "Chevrolet",
 "model": "Silverado", "year": 2012, "trim": "1500 LT", "vin": null, "mileage_miles": 85000,
 "capacity": null, "fits": null, "model_numbers": [], "key": "vehicle:chevrolet:silverado:2012",
 "confidence": "high", "evidence": ["title: year, make and known model"]}
```

| `kind` | Example title | `name` | `key` |
|---|---|---|---|
| `vehicle` | 2014 Civic EX | 2014 Honda Civic EX | `vehicle:honda:civic:2014` |
| `vehicle_part` | 2017 Ford F-150 tailgate | Tailgate for 2017 Ford F-150 | part number, if any |
| `item` (product line) | iPhone 13 Pro Max 256GB | Apple iPhone 13 Pro Max | `line:apple:iphone13promax:256gb` |
| `item` (product line) | Samsung 870 EVO 500GB SSD | Samsung 870 EVO | `line:samsung:870evo:500gb` |
| `item` (built PC) | Custom Gaming PC \| Ryzen 5 2600 \| GTX 1070 | Gaming PC with AMD Ryzen 5 2600, Nvidia GTX 1070 | null |
| `item` (model number) | Sony WH-1000XM4 headphones | Sony WH-1000XM4 | `model:WH1000XM4` |
| `accessory` | OtterBox case for iPhone 12 | Otterbox case for Apple iPhone 12 | part number, if any |
| `unknown` | Couch, great condition | null | null |

- **Vehicles**: about 60 car, truck, motorcycle and powersports makes with
  their common models, nicknames (Chevy, VW), the year (`2015`, `'15`), trim,
  mileage (`85k miles`, `Mileage: 42,300`) and a VIN. A VIN must pass the North
  American check digit or follow the word "VIN", and gives the model year when
  the title has none. Makes that are also common words (Ram, Mini, Smart)
  count only next to one of their own models, so "16GB RAM" and "mini fridge"
  stay unknown.
- **Items**: about 200 brands, product lines for phones, consoles, GPUs, bikes,
  grills and tools, labeled model numbers anywhere in the text (`Model:
  DCD771C2`, `SKU 12345`), and unlabeled ones in the title. Sizes and specs
  such as `256GB`, `65in`, `10-speed`, `DDR4` and `60x80` are not model numbers.
  Laptops and desktops are named for their own line (ASUS ROG Strix G16), not
  the GPU or CPU in the title; a custom build is named by its parts. "SSD for
  PS5" is an accessory; "MacBook 512GB SSD" is a MacBook.
- `capacity` is the storage size (`256GB`, `1TB`) when the title gives one,
  skipping RAM. It's part of a product line's `key`, because a 500GB and a 1TB
  drive are different products.
- `key` is the same for listings of the same product, so you can group
  results and compare prices. It's null when nothing pins the product down.
- `confidence` is `high`, `medium`, `low` or `none`; `evidence` says what
  matched. Listing text comes from strangers, so treat the result as a guess.

## Market value (electronics)

`client/market.py` adds a `market` object to every listing identified as an
electronics product: drives, phones, tablets, consoles, graphics cards and
processors, laptops, headphones and speakers, cameras and drones, watches,
VR headsets, TVs and monitors by model number, and so on. Drives work a little
differently from the rest, so they come first:

```json
{"query": "ST1000LM035", "condition": "used", "price": 30.0, "basis": "same model number",
 "drive": "hard drive",
 "ebay": {"median": 39.99, "low": 35.0, "high": 45.0, "count": 34, "prices": [24.99, 29.0, ...],
          "url": "https://www.ebay.com/sch/..."},
 "local": null, "vs_market_pct": -25, "verdict": "below market", "compared_with": "eBay"}
```

- **Most exact search first.** The drive's model number when it has one,
  from the title or read off the label in the photo (`ST1000LM035`), then its
  product line (`Seagate Barracuda 1TB`), then any drive of the same size and
  kind (`1TB hard drive`). The first with at least 3 matches is used; `tried`
  lists the searches when more than one ran.
- **SSD, hard drive or memory card** (`drive`), from the title's words
  (`SSD`, `HDD`, `5400RPM`, `7.2K`, `micro SD`), the model number (`ST…`,
  `WD20EZAZ` are hard drives; `MZ-…`, `CT…` are SSDs) or the product line
  (Barracuda, My Passport). eBay results of another kind don't count, and an
  internal hard drive isn't compared with external ones.
- **Condition comes from the listing.** New is compared with new drives on
  eBay, Used - Like New with open-box and used ones, other used conditions
  with used ones.
- **eBay**: buy-it-now listings in the US, shipping included, filtered to the
  same model and size (lots, cases, enclosures, "for parts" and multi-size
  listings are left out). `prices` holds every match, for the chart. These
  are asking prices: eBay's sold-price API is restricted (see
  `reports/Free sold price data sources.md`). Each search is cached for 6
  hours, the most eBay's API licence allows, in `~/.mpbridge-prices.json`.
- **This search**: the median of the other listings of the same drive in the
  same results, any condition, shown when there are at least 2. It decides
  the verdict only when eBay has fewer than 3 matches and there are at least
  3 local ones.
- **verdict**: `well below market` (under 60% of the median: a deal, or check
  it's genuine), `below market`, `around market` or `above market`, against
  the middle half of eBay prices (at least ±10% of the median).
- Drives without a known model ("1TB NVMe SSD") are compared with generic
  drives of that size and type; "SSD for PS5" with drives sold for a PS5. A
  listing offering several sizes gets no value.

**Other electronics** are searched by name (`Apple iPhone 13 Pro 128GB`,
`RTX 3080`, `Sony WH-1000XM4`), and every eBay title is run through
`identify.py` too. A result counts only if it is:

- **the same product**: not an iPhone 13 Pro Max, an RTX 3080 Ti, a
  WH-1000XM5, a case for it or a laptop with that graphics card. Word order and
  filler don't matter ("PlayStation 5 Digital Edition Slim" is a "PS5 Slim
  Digital"; "QC45" is a "QuietComfort 45"; "2nd Gen" is "2").
- **the same storage size**, when the listing gives one (a phone's "4GB RAM"
  beside it is fine; "128/256/512GB" isn't). If fewer than 3 match, results
  that don't state a size are allowed too.
- **one working unit**: not for parts, cracked, iCloud locked, blacklisted, a
  lot, a bundle, a replacement part or an accessory "only".
- **by model number** when that's all the identifier has (`Samsung
  QN65Q80B`), allowing a region suffix (`QN65Q80BAFXZA`) but not a part that
  lists several models.
- **for laptops and desktops**, also the processor and graphics card
  (`M1`, `i7`, `RTX 4070`), model code (`XPS 13 9310`, `T480`), year and screen
  size the listing names (a year or size a result leaves out is fine). Memory
  and storage still vary, and `basis` says so: "same model, processor and
  year; other specs vary".

Only brands that make electronics are priced (not bikes, grills or tools), and
`drive` is null for them. Each product costs one or two eBay calls per
condition per 6 hours, against eBay's default 5,000 a day.

eBay needs free developer keys: sign in at
[developer.ebay.com](https://developer.ebay.com/), create a **Production**
keyset, and add its App ID and Cert ID to `.mpbridge.json`:

```json
{"url": "...", "client_key": "...", "ebay_client_id": "<App ID>", "ebay_client_secret": "<Cert ID>"}
```

(or set `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`). Without them only the
in-search comparison runs. The client skips market values with `--no-market`.
The demo prints at startup which one it's using, shows the verdict and eBay
range on each priced card with a link to the matching eBay search, and adds
a "best deal vs market" sort. Under the verdict, a strip chart shows every
matching eBay price as a dot, the middle half as a band, the median as a line
and the listing's own price as a marker (green below market, orange above).

To check a saved result: `python bridge/client/identify.py result.json` prints
one line per listing (add `--json` for the full result). Brands, product lines
and vehicle models live in tables at the top of `identify.py`; add to them as
you see listings it misses.

Not available through the connector: other photos, view or save counts,
price history, and messages with sellers.

## Text in photos (optional)

`client/photos.py` reads the text in a listing's photo with
[PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR), so a drive sold as
"8 TB Hard Drive" becomes "Western Digital Purple WD85PURZ" from its label.
It runs on your PC (no service, no key) and only when PaddleOCR is installed.
PaddleOCR is large (about 850 MB with its dependencies), so it goes in its own
environment rather than your main Python:

    python -m venv bridge\.venv-ocr
    bridge\.venv-ocr\Scripts\python -m pip install paddlepaddle paddleocr

Then run the client or the demo with that Python. The first run downloads the
text models (about 20 MB, to `~/.paddlex`):

    bridge\.venv-ocr\Scripts\python bridge\demo\server.py
    bridge\.venv-ocr\Scripts\python bridge\client\mpbridge.py search "hard drive" ...
    bridge\.venv-ocr\Scripts\python bridge\client\photos.py result.json   # try it on a saved result

- **Which photos**: drives, and listings the identifier is unsure about. Not
  vehicles, computers or accessories. Each photo is read once and its text
  cached in `~/.mpbridge-photos.json`.
- **What it adds**: the title wins; the label fills in what the title leaves
  out (brand, product line, model number, capacity), and the product gets
  `"from_photo": ["brand", "model number", ...]` and a `photo:` evidence line.
  Drive model numbers are matched by maker pattern (Seagate `ST…`, WD `WD…`,
  Toshiba, HGST, Samsung `MZ-…`, Crucial `CT…`) with common OCR slips fixed
  (`ST 400OVX0O0` → `ST4000VX000`), and a drive's model number becomes its key
  unless the title named the line. When the label's capacity differs from the
  title's, the product gets `"mismatch": ["capacity: title says 1TB, label says
  500GB"]`, shown as a warning on the card; neither is picked.
- **Speed**: on a CPU, 0.3 seconds for a photo with no text, 5 to 15 for a
  busy label. The client waits for them; the demo shows results at once and
  fills cards in as photos are read ("reading N photos…").
- **Limits**: the connector gives only the main photo, as a 403×403
  thumbnail, so fine print is often unreadable and a label in photo 2 is
  never seen. Skip it with `--no-photos` (client and demo).

## Demo page

A local search page with every search option, listing cards and paging:

    python bridge/demo/server.py        # open http://127.0.0.1:8765/

The server reads the client key the same way the client does and forwards
jobs, so the key never reaches the browser. It listens on 127.0.0.1 only and
refuses API requests without its `X-MPBridge-Demo` header or with another
site's `Origin` or `Host`. "Pages" (1 to 5) fetches that many pages one job
after another, stopping early when there's no next page, when you press "Stop
after this page", or when a page fails (keeping what loaded). "Load next page"
fetches one more. Both skip listings already shown. The menu above the cards re-sorts what's loaded without a new
search; "same product together" groups listings by product, cheapest first.
Each card shows what was identified, colored by confidence (hover for why).

For location, type a city, ZIP code or address and press Find. The server looks
it up with OpenStreetMap's Nominatim (only when you press Find, at most once a
second, with repeat lookups cached, as its usage policy asks) and the page
keeps your last six places as buttons. The raw coordinates are under
"Coordinates" if you want to type them. Each search and each page is one bridge job, so it counts toward the
limits below.

## Limits

Set in `wrangler.toml`: 30 jobs an hour, 5 waiting at once, a job nobody picks
up expires after 15 minutes, a claimed job with no result is offered again
after 5 minutes (3 tries), and jobs are deleted after 7 days. Keep the rate
at personal-use levels: Facebook rate-limits fast repeated searches.

## Setup

### 1. Make three secrets

```powershell
1..3 | ForEach-Object { python -c "import secrets; print(secrets.token_urlsafe(32))" }
```

Use them as `CLIENT_KEY` (your code), `AGENT_KEY` (Muse) and `POLL_TOKEN`
(part of the poll URL).

### 2. Deploy the Worker

**From the Cloudflare dashboard (no Node needed):**

1. *Storage & Databases → D1 → Create* a database named `mp-bridge`. In its
   *Console*, paste and run `worker/schema.sql`.
2. *Workers & Pages → Create → Worker*, name it `mp-bridge`, deploy the
   starter, then *Edit code*: replace everything with `worker/src/index.js`
   and deploy.
3. In the Worker's *Settings*:
   - *Bindings → Add → D1 database*: variable name `DB`, database `mp-bridge`.
   - *Variables and Secrets*: add `CLIENT_KEY`, `AGENT_KEY` and `POLL_TOKEN`
     as type **Secret**. Optionally add the plain-text vars from
     `wrangler.toml` (the code uses the same defaults without them).
   - *Triggers → Cron Triggers*: add `*/5 * * * *`.

**Or with wrangler (needs Node):**

```powershell
cd bridge/worker; npx wrangler d1 create mp-bridge
```

Put the printed `database_id` in `wrangler.toml`, then:

```powershell
npx wrangler d1 execute mp-bridge --remote --file=schema.sql; npx wrangler secret put CLIENT_KEY; npx wrangler secret put AGENT_KEY; npx wrangler secret put POLL_TOKEN; npx wrangler deploy
```

Check it: `https://mp-bridge.<you>.workers.dev/v1/poll/<POLL_TOKEN>` should
return `{"job_id":null}`.

### 3. Set up Muse

Fill in the URL and token in `muse/poll-hook.sh`, then follow
[muse/SETUP.md](muse/SETUP.md).

### 4. Configure the client

Create `.mpbridge.json` in the project folder (git-ignored) or your home
folder (`C:\Users\<you>\.mpbridge.json`); the project folder's copy wins:

```json
{"url": "https://mp-bridge.<you>.workers.dev", "client_key": "<CLIENT_KEY>"}
```

or set `MPBRIDGE_URL` and `MPBRIDGE_CLIENT_KEY`.

### 5. Try it

```powershell
python bridge/client/mpbridge.py search "road bike" --lat 37.77 --lng -122.42 --radius-miles 15 --max-price 400
```

Expect 10–30 seconds for a `--basic` search: the poll interval, the agent
waking, and the search. Seller info and details add a few seconds per 10
listings. Results print as JSON. Page with
`--after <paging.cursors.after>`; the same listing can show up on two pages,
so remove duplicates by `listing_id`. Facebook still returns a cursor when the
results have run out, so stop at the first page with no listings: following
its cursor only gives more empty pages.

## Tests

```powershell
python -m unittest discover -s bridge/tests -v
```

These cover the client, `run_job.py` and the job rules, against a stand-in
queue and a fake facebook-cli.

`test_worker_live.py` runs the same flow against the real Worker code under
`wrangler dev`, including leases, retries, expiry, the cron cleanup and the
limits. It's skipped unless `MPBRIDGE_LIVE_URL` is set, and it reads keys from
`worker/.dev.vars` (`CLIENT_KEY=…`, `AGENT_KEY=…`, `POLL_TOKEN=…`, one per line,
never committed). From `bridge/worker`, after `npm install`:

```powershell
npx wrangler d1 execute mp-bridge --local --file=schema.sql
```

```powershell
npx wrangler dev --local --port 8787 --test-scheduled --var OFFER_COOLDOWN_SECS:2 --var LEASE_SECS:3 --var QUEUE_TTL_SECS:8 --var MAX_ATTEMPTS:2
```

Then from the repo root, in another terminal:

```powershell
$env:MPBRIDGE_LIVE_URL = "http://127.0.0.1:8787"; python -m unittest discover -s bridge/tests -v
```

The live test empties the local jobs table, so only point it at `wrangler dev`.
