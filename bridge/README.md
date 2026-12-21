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
| `client/settings.py` | your PC | Finds `.mpbridge.json` |
| `setup/wizard.py` | your PC | Sets all of this up step by step |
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

Added by the client: `price_amount` and `distance_miles` as numbers.

Not available through the connector: other photos, view or save counts,
price history, and messages with sellers.

Working out which product a listing is selling, eBay price comparison,
reading the text in photos and a search page are in
[listing-scout](../../listing-scout), which uses this client.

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
