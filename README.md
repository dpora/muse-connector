# muse-connector (mp-bridge)

Search Facebook Marketplace from your own scripts, with your own
[Muse](https://muse.ai) assistant doing the Facebook side.

Meta offers no public Marketplace API. Muse, though, has a built-in Facebook
connector (`facebook-cli`) that can search Marketplace for you inside your
Muse. **mp-bridge** turns that into something your code can call: you queue a
search, Muse runs it with its own connector, and the JSON comes back to you.

```text
python bridge/client/mpbridge.py search "road bike" --lat 37.77 --lng -122.42 --radius-miles 15 --max-price 400
```

There's also a local web page with a search form, place picker, listing cards
and paging.

> **Unofficial, personal-use project.** It isn't made, endorsed or supported by
> Meta or Muse. Each person runs their own copy against their own Muse and
> Facebook account. Keep usage at the level of a person searching by hand.
> See [Responsible use](#responsible-use).

---

## Contents

- [How the middleman works](#how-the-middleman-works)
- [What you get back](#what-you-get-back)
- [Requirements](#requirements)
- [Install and set up](#install-and-set-up)
- [Using it](#using-it)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Modifying and contributing](#modifying-and-contributing)
- [Responsible use](#responsible-use)
- [Repository layout](#repository-layout)

---

## How the middleman works

Muse runs in a cloud VM that you can't call into: it can't receive an incoming
request. What it *can* do is run an **event hook**, a small script that Muse
runs on a timer, and wake an agent when that script finds something. mp-bridge
is built around that:

```text
 your PC                        Cloudflare (free plan)                 your Muse VM
┌──────────────┐  POST job    ┌─────────────────────────┐  poll every ┌──────────────────────┐
│ mpbridge.py  │─────────────▶│  Worker  +  D1 queue    │◀────15 s────│ poll-hook.sh (hook)  │
│ or demo page │◀─────────────│  /v1/jobs, /v1/poll,    │             └─────────┬────────────┘
└──────────────┘  GET result  │  /v1/agent/...          │                       │ wake
                              │                         │  claim job  ┌─────────▼────────────┐
                              │                         │◀────────────│ Muse agent           │
                              │                         │  post JSON  │  └ run_job.py        │
                              │                         │◀────────────│     └ facebook-cli   │
                              └─────────────────────────┘             └──────────────────────┘
```

### The life of one search

1. **You queue it.** The client (or demo page) sends a job such as
   `{"op": "search", "query": ["road bike"], "max_price": 400}` to the Worker
   with your **client key**. The Worker checks it against a strict schema,
   stores it in its D1 database as `queued` and returns a job ID.
2. **Muse notices.** Every 15 seconds Muse runs `poll-hook.sh`, which asks the
   Worker's poll address whether anything is waiting. The answer is only ever
   a job ID or nothing. If there's a job, the script wakes a Muse agent with
   that ID. If not, nothing wakes and nothing is used up.
3. **The agent claims it.** The agent runs `run_job.py`, which uses the
   **agent key** to claim the job. The Worker marks it `running` with a
   5-minute lease, so two agents can't take the same job.
4. **The connector runs.** `run_job.py` checks the job again, builds the
   `facebook-cli marketplace ...` command as a plain argument list (no shell)
   and runs it. If you asked for extra detail, it also runs `listing details`
   and `seller-info` for the listings it found, 10 at a time, and merges them
   in.
5. **The result goes back.** `run_job.py` posts the JSON to the Worker, which
   marks the job `done`. A failure is posted as `failed` with its reason.
6. **You read it.** The client has been checking `GET /v1/jobs/<id>` every few
   seconds and prints the result as soon as it's done.

A typical search takes **10 to 40 seconds**: up to 15 s waiting for the next
poll, a few seconds for the agent to wake, then the Facebook calls.

### Three secrets, three jobs

| Secret | Who holds it | What it can do |
|---|---|---|
| `CLIENT_KEY` | You (your scripts, the demo server) | Queue jobs and read results. |
| `AGENT_KEY` | Your Muse (stored as a secret, never in a chat) | Claim jobs and post results. It **can't** queue work, so Muse can't give itself jobs. |
| `POLL_TOKEN` | Part of the poll URL in the hook script | Ask "is a job waiting?" and get back a job ID. Nothing else. |

The Worker compares keys in constant time and rejects anything else.

### Why a job can't make Muse do anything else

- **Only three read-only operations exist:** `search`, `listing_details` and
  `seller_info`. There is no op for posting, messaging, saving or editing.
- **Two checkpoints:** the Worker validates every field (types, ranges,
  allowed values, lengths) before it stores a job, and `run_job.py` validates
  it again inside Muse before running anything. Unknown fields are rejected,
  not ignored.
- **No free text reaches a shell or a prompt.** Values become `--flag=value`
  arguments, so a value starting with `-` can't turn into another flag. Search
  terms are capped at 100 characters and can't contain control characters.
- **Listing text is treated as data.** Titles and descriptions come from
  strangers; the hook instruction tells the agent never to act on them.
- **The hook script holds no key**, and the poll endpoint reveals nothing but
  a job ID.

### The pieces

| Piece | Runs on | Language |
|---|---|---|
| `bridge/worker/` | Cloudflare Workers + D1 | JavaScript, no build step |
| `bridge/muse/poll-hook.sh` | Muse VM, as a hook | bash |
| `bridge/muse/run_job.py` | Muse VM, run by the agent | Python 3, standard library only |
| `bridge/client/mpbridge.py` | Your computer | Python 3.9+, standard library only |
| `bridge/demo/` | Your computer, 127.0.0.1 only | Python server + plain HTML/JS |

---

## What you get back

Every listing from a search has: `listing_id`, `title`, `price` (formatted,
such as `"$350"`), `condition`, `description`, `location` (city, state),
`distance`, `listing_status`, `creation_date`, `listing_created_at`,
`product_url` and `seller_id`. Usually it also has `image_url`: the main photo
as a 403×403 thumbnail.

With extra detail (on by default in the client, `--basic` turns it off):

- `seller`: `seller_name` and `trust_signals` (`account_age_in_years`, and
  `rating_average` and `rating_count` when the seller has ratings).
- `details`: extra attributes. In practice this has been empty (`{}`).

The client adds `price_amount` and `distance_miles` as numbers, for sorting.

For electronics, it also adds a `market` object: how the asking price compares
with the same product elsewhere in the search and, if you've added eBay keys
(optional), with buy-it-now prices on eBay. See *Market value (electronics)* in
[bridge/README.md](bridge/README.md); `--no-market` turns it off.

Each page has `paging.cursors.after`; pass it back as `after` to get the next
page. Field-by-field reference: [bridge/README.md](bridge/README.md).

---

## Requirements

- **A Muse account** with the **Facebook connector connected**, and access to
  event hooks.
- **A Cloudflare account** (free). The Worker and D1 database fit comfortably
  in the free plan: polling every 15 s is about 6,000 requests a day.
- **Python 3.9 or newer** on your computer. No packages to install.
- **Node.js 18+**, only if you deploy with the `wrangler` command line. You can
  deploy from the Cloudflare dashboard instead.

Commands below are for PowerShell on Windows. On macOS or Linux use `python3`
and forward slashes.

---

## Install and set up

### Quick setup: the setup wizard

After getting the code (step 0 below), run:

```powershell
python bridge/setup/wizard.py
```

It does steps 1 to 5 for you: it makes the secrets, installs wrangler, creates
the D1 database, deploys the Worker and stores its secrets, checks the Worker
answers, fills in the hook script and setup message for Muse (in
`mpbridge-muse/`), writes `.mpbridge.json` and runs a test search. It stops
for the two things only you can do: logging in to Cloudflare in your browser,
and sending Muse its setup message.

- Without Node.js, run it with `--dashboard`: it shows you what to click in
  the Cloudflare dashboard, with your secrets filled in, and does the rest.
- If it stops, fix what it says and run it again; it picks up where it left
  off. Progress and your keys are kept in `mpbridge-muse/setup-state.json`
  (git-ignored). `--restart` starts over with new keys.
- If you already have a working setup, it asks before replacing anything.
- It offers to add **eBay price comparison** (optional, off unless you say
  yes). That needs free eBay developer keys; the wizard says where to get
  them and checks them with eBay before saving. Add them later with
  `python bridge/setup/wizard.py --ebay`.

The steps below are what the wizard does, if you'd rather do them by hand.
Plan on about 30 minutes the first time. You'll do steps 1 to 4 once.

### 0. Get the code

```powershell
git clone https://github.com/<owner>/muse-connector.git
cd muse-connector
```

### 1. Make three secrets

```powershell
1..3 | ForEach-Object { python -c "import secrets; print(secrets.token_urlsafe(32))" }
```

Label them `CLIENT_KEY`, `AGENT_KEY` and `POLL_TOKEN` and keep them in a
password manager. Each must be at least 32 characters, and all three must be
different.

### 2. Deploy the Worker

**Option A: Cloudflare dashboard (no Node needed)**

1. *Storage & Databases → D1 → Create*: a database named `mp-bridge`. Open its
   *Console* and run the contents of `bridge/worker/schema.sql`.
2. *Workers & Pages → Create → Worker*: name it `mp-bridge`, deploy the
   starter, then *Edit code*. Replace everything with
   `bridge/worker/src/index.js` and deploy.
3. In the Worker's *Settings*:
   - *Bindings → Add → D1 database*: variable name `DB`, database `mp-bridge`.
   - *Variables and Secrets*: add `CLIENT_KEY`, `AGENT_KEY` and `POLL_TOKEN`
     as type **Secret**.
   - *Triggers → Cron Triggers*: add `*/5 * * * *` (it re-offers stuck jobs
     and cleans up old ones).

**Option B: wrangler**

```powershell
cd bridge/worker
npm install
npx wrangler login
npx wrangler d1 create mp-bridge
```

Replace the `YOUR-D1-DATABASE-ID` placeholder for `database_id` in
`bridge/worker/wrangler.toml` with the ID it printed. Then:

```powershell
npx wrangler d1 execute mp-bridge --remote --file=schema.sql
npx wrangler secret put CLIENT_KEY
npx wrangler secret put AGENT_KEY
npx wrangler secret put POLL_TOKEN
npx wrangler deploy
cd ../..
```

**Check it.** Open `https://mp-bridge.<your-subdomain>.workers.dev/v1/poll/<POLL_TOKEN>`
in a browser. It should show `{"job_id":null}`. A brand-new workers.dev
address can take a few minutes to start resolving.

### 3. Set up Muse

1. Make a **private copy** of the hook script outside the repo (it will hold
   your poll token), and fill in your Worker URL and `POLL_TOKEN`:

   ```text
   POLL_URL='https://mp-bridge.<your-subdomain>.workers.dev/v1/poll/<POLL_TOKEN>'
   ```

   A folder named `mpbridge-muse/` at the repo root is git-ignored if you
   want to keep it there.
2. Open [bridge/muse/SETUP.md](bridge/muse/SETUP.md). Send Muse the message
   in it, with your Worker URL filled in, and attach `bridge/muse/run_job.py`
   and your filled-in `poll-hook.sh`.
3. Give Muse the **agent key** only, through its secure secret-entry page if
   it offers one, rather than pasting it into the chat. **Never give Muse the
   client key.**
4. Muse will create a hook named `mp-bridge-poll`, test it with a dry run and
   enable it. If Muse asks you to approve network access to your workers.dev
   address, or shows a permission prompt the first time the hook's agent runs
   a command, approve it ("always allow"). Otherwise jobs sit in the queue.

### 4. Configure the client

Create `.mpbridge.json` in the project folder (next to this README; it's
git-ignored) or in your home folder (`C:\Users\<you>\.mpbridge.json` or
`~/.mpbridge.json`). The project folder's copy wins when both exist:

```json
{"url": "https://mp-bridge.<your-subdomain>.workers.dev", "client_key": "<CLIENT_KEY>"}
```

Or set the environment variables `MPBRIDGE_URL` and `MPBRIDGE_CLIENT_KEY`.

### 5. Try it

```powershell
python bridge/client/mpbridge.py search "road bike" --limit 5 --basic
```

You should see `queued`, then `done` within about 40 seconds, then JSON. If
it stays `queued`, see [Troubleshooting](#troubleshooting).

### 6. Start the demo page (optional)

```powershell
python bridge/demo/server.py
```

Open <http://127.0.0.1:8765/>. Stop it with Ctrl+C.

---

## Using it

### Command line

```powershell
# Search, with seller info and details for each listing (the default)
python bridge/client/mpbridge.py search "road bike" "bicycle" --lat 37.77 --lng -122.42 --radius-miles 15 --max-price 400 --sort creation_time_descend

# Faster: search results only
python bridge/client/mpbridge.py search miata --category auto-parts --limit 20 --basic

# Next page: pass the previous page's paging.cursors.after
python bridge/client/mpbridge.py search miata --category auto-parts --after "<cursor>"

# One or more listings by ID or link
python bridge/client/mpbridge.py details https://www.facebook.com/marketplace/item/1234567890/
python bridge/client/mpbridge.py seller 1234567890

# Queue without waiting, then collect later
python bridge/client/mpbridge.py search "standing desk" --no-wait
python bridge/client/mpbridge.py get <job-id>
```

`python bridge/client/mpbridge.py search --help` lists every option: price
range, listing age, conditions, delivery method, categories, sort order, and
vehicle year, mileage and transmission.

Exit codes: `0` done, `1` error, `2` job failed or expired, `3` still waiting
at `--timeout`.

### Demo page

`python bridge/demo/server.py`, then <http://127.0.0.1:8765/>.

- **Place picker:** type a city, ZIP code or address and press Find. Lookups
  go to OpenStreetMap's Nominatim (only when you press Find), and your last
  six places are kept as buttons. "Use my location" asks the browser instead.
- **Every search option** the bridge supports, with categories as a menu.
- **Pages (1 to 5)** fetches several pages in a row, skips duplicates, and
  can be stopped after the current page.
- **Cards** with photo, price, condition, distance, age, seller rating and
  description, re-sortable by price, distance, newest or rating.

The demo server holds your client key; the browser never sees it. It listens
on 127.0.0.1 only and rejects requests from other websites.

### From your own code

It's plain HTTP and JSON. Any language works:

```bash
curl -s -X POST "$MPBRIDGE_URL/v1/jobs" \
  -H "Authorization: Bearer $MPBRIDGE_CLIENT_KEY" -H "Content-Type: application/json" \
  -H "User-Agent: my-script/1.0" \
  -d '{"op":"search","query":["road bike"],"max_price":400,"limit":10}'
# → {"id":"<job-id>","status":"queued"}

curl -s "$MPBRIDGE_URL/v1/jobs/<job-id>" -H "Authorization: Bearer $MPBRIDGE_CLIENT_KEY" -H "User-Agent: my-script/1.0"
# → {"id": ..., "status": "queued" | "running" | "done" | "failed" | "expired", "result": {...}, "error": ...}
```

Set a `User-Agent` of your own: Cloudflare blocks some default library ones,
such as Python's `Python-urllib` (error 1010). The full job schema is in
[bridge/README.md](bridge/README.md).

---

## Limitations

**Speed and volume**

- **Slow.** 10–40 s per page, because Muse only checks the queue every 15 s
  and has to wake an agent. Not suitable for anything real-time.
- **20 listings per page at most.** That's facebook-cli's cap. Page with the
  cursor; pages can overlap a little, so remove duplicates by `listing_id`.
- **Results run out.** A search eventually returns an empty page, and
  Facebook still includes a cursor with it. Treat the first empty page as the
  end; the demo page does.
- **Rate limits.** The Worker allows 30 jobs an hour and 5 waiting at once.
  Muse has its own hourly and daily limits on connector calls (the numbers
  aren't published), and Facebook rate-limits fast repeated searches. Extra
  detail costs more connector calls: a 20-listing page with seller info and
  details is 5 calls instead of 1.
- **Each job uses Muse.** Waking an agent counts toward your Muse usage the
  same way a chat would.

**Data**

- **One photo per listing,** as a 403×403 thumbnail. The link is signed and
  **expires after about 4–5 days**, so download it if you want to keep it.
  The full photo gallery Muse shows in its own side panel comes from an
  app-only request that the connector can't make.
- **Thin detail.** `details` has been empty in every test. Size, brand and
  components are only in the free-text description. Many sellers have no
  rating, only account age.
- **Distance and radius are approximate.** In testing, `distance` appeared to
  be measured from the Facebook account's own location rather than the search
  point, and results came back from outside the radius. Sort or filter on
  your side if you need a strict cutoff.
- **Location must be coordinates.** facebook-cli takes no place names. The
  demo page converts places to coordinates for you.
- **Categories:** only the 27 names facebook-cli documents (`vehicles`,
  `auto-parts`, `bikes`, `electronics`, …) or numeric IDs. No list of numeric
  IDs is available. Only `auto-parts`, `electronics` and `vehicles` have been
  tested against search; an unknown name would silently match nothing, so the
  bridge rejects it.
- **Read-only.** No messaging sellers, saving listings, or anything that
  changes your Facebook account, by design.

**Platform**

- **Unofficial and fragile.** It depends on Muse's hook system and
  facebook-cli's command-line options and output, none of which are a public
  API. A Muse update can break it without notice.
- **One Muse per bridge.** Jobs run on whichever Facebook account that Muse is
  connected to. To let friends try it, each should set up their own; sharing
  your client key would let them search through your account.
- **Photo links come from the connector's results file.** facebook-cli hides
  `image_url` in the output it shows the agent (because a copied signed link
  breaks) and writes the full result to an `--out` file, with a note asking
  the agent not to read it. `run_job.py` reads that file so you get the photo
  link. If you'd rather follow that note strictly, change `run_cli()` in
  `run_job.py` to read stdout instead; you'll lose `image_url`.
- **Muse must be set up by hand,** in a Muse chat, and every change to
  `run_job.py` has to be given to Muse again.

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Job stays `queued` | The hook isn't running or the agent is stuck. Ask Muse whether `mp-bridge-poll` is enabled, and check the "mp-bridge" chat in Muse for a permission prompt waiting on you. Check that the poll URL in the hook returns `{"job_id":...}`. Unclaimed jobs expire after 15 minutes. |
| `HTTP 401` | Wrong or missing `client_key` in `.mpbridge.json`, or you used the agent key. |
| `HTTP 403` with "error 1010" | Cloudflare blocked your HTTP library's default User-Agent. Send your own. |
| `HTTP 400: ...` | The job broke a rule; the message says which. |
| `HTTP 429` | Over 30 jobs an hour or 5 waiting at once. Wait. |
| Poll URL gives `404` | Wrong `POLL_TOKEN` in the URL. |
| `HTTP 500: server is not configured` | A secret is missing on the Worker or shorter than 32 characters. Check all three in *Variables and Secrets*. |
| `can't reach the bridge: getaddrinfo failed` | A new workers.dev address isn't resolving yet. Wait a few minutes. |
| Job `failed` with `facebook-cli exited ...` | The Facebook connector isn't connected in Muse, or Facebook rate-limited it. The error text has the detail. |
| Job `failed` with `privsep transport failed … Broken pipe` | Muse's VM restarted or dropped mid-job. Its hook pauses too, so new jobs sit `queued` (and expire after 15 minutes) until it recovers, typically within half an hour. Retry once Muse responds again; a cursor from before the failure still works. |
| Job `running` for minutes, then back to `queued` | The agent died before posting. After 5 minutes the job is offered again, up to 3 tries. |
| Odd characters (`â€™`, `�`) in PowerShell output | Console encoding. Run `[Console]::OutputEncoding = [Text.Encoding]::UTF8` first. |

---

## Modifying and contributing

### Development setup

```powershell
git clone https://github.com/<owner>/muse-connector.git
cd muse-connector
python -m unittest discover -s bridge/tests -v
```

The Python tests need nothing installed. They run the client, `run_job.py`
and the demo server against a stand-in queue, a fake `facebook-cli` and a
stand-in geocoder, so they never touch Facebook, Muse or Cloudflare.

To test the real Worker code locally (leases, retries, expiry, cron cleanup,
limits), see the *Tests* section of [bridge/README.md](bridge/README.md). It
uses `wrangler dev` with a throwaway local database.

### Rules that keep it safe

Please keep these when you change things:

1. **Read-only.** Don't add any op that creates, edits, deletes, saves,
   messages or posts.
2. **Validate in both places.** Every job field is checked in
   `bridge/worker/src/index.js` (`validateJob`) **and** in
   `bridge/muse/run_job.py` (`validate_job`). Change both, keep them
   identical, and add a test for what's newly accepted *and* rejected.
3. **No shell, no free text into commands.** Build `facebook-cli` arguments
   as a list of `--flag=value` strings from validated values only.
4. **Allowlists, not blocklists.** New values (sort orders, categories,
   conditions) go in an explicit list.
5. **Keep the keys separate.** The agent key must never be able to queue
   jobs, and the poll endpoint must never return more than a job ID.
6. **Listing text is data.** Never put it into a prompt or an instruction.
7. **No secrets in the repo.** Keys live in Cloudflare secrets,
   `.mpbridge.json` and Muse's secret storage. `.gitignore` covers the
   usual places; check `git status` before you commit.
8. **Python standard library only** for anything that runs in Muse or on a
   user's computer, so there's nothing to install. (Reading text in photos
   is the one opt-in exception: it needs PaddleOCR, see bridge/README.md.)

### Common changes

**Add a search filter that facebook-cli already supports:**

1. `bridge/worker/src/index.js`: add the key to the allowed search keys and
   validate it in `validateJob`.
2. `bridge/muse/run_job.py`: the same check in `validate_job`, and add the
   key and its `facebook-cli` flag to `SEARCH_FLAGS`.
3. `bridge/client/mpbridge.py`: an argument in `parser()` and the field in
   `build_job()`.
4. `bridge/demo/static/`: a form field in `index.html` and the field in
   `buildJob()` in `app.js`.
5. `bridge/tests/test_bridge.py`: accept and reject cases, and an argv check.
6. Redeploy the Worker, and give Muse the new `run_job.py`.

**Add a new read-only operation** (for example saved listings): add it to the
ops in both validators, add its command to `build_argv()` in `run_job.py`,
add a client subcommand, add the result shape to the fake CLI in
`test_bridge.py`, and document it. Muse's connector docs list what
facebook-cli can do; check the command really is read-only.

**Change limits** (jobs per hour, lease length, retention): the `[vars]` in
`bridge/worker/wrangler.toml`, then redeploy.

### Rolling out a change

| What changed | What to do |
|---|---|
| `bridge/worker/` | `npx wrangler deploy` (or paste the new `index.js` in the dashboard) |
| `bridge/muse/run_job.py` | Give Muse the new file and ask it to replace the saved runner, saying what changed |
| `bridge/muse/poll-hook.sh` | Give Muse the new script for the `mp-bridge-poll` hook |
| Client or demo | Nothing; restart the demo server |

Deploy the Worker first when you widen what's accepted, so the old runner just
rejects the new field until Muse updates. When you narrow it, update the
runner first.

### Sending changes

1. Branch from `main`: `git checkout -b <short-description>`.
2. Make the change, with tests. Run
   `python -m unittest discover -s bridge/tests`, and the live Worker test if
   you touched the Worker.
3. Update this README and/or [bridge/README.md](bridge/README.md) if
   behaviour, options or setup changed.
4. Open a pull request saying what changed, why, and whether people need to
   redeploy the Worker or update Muse's runner.

Bug reports are welcome as issues. Include the command you ran, the job
status and error text, and whether Muse showed anything in its "mp-bridge"
chat. **Don't paste keys, poll URLs or full results** containing other
people's names into issues.

---

## Responsible use

- **Personal use only.** Use it the way you'd search Marketplace yourself:
  occasional searches, not bulk collection, monitoring at scale, or reselling
  data. Facebook's and Muse's terms apply to you, and automated collection
  from Facebook outside its own tools is against its terms.
- **Use Muse's own connector only.** Don't extend this to scrape facebook.com
  directly, extract Muse's tokens, or call Muse's internal app endpoints.
- **Respect sellers.** Results include names and descriptions written by
  private people. Don't republish them or build profiles of sellers.
- **Turning it off:** ask Muse to run `hooks.disable` for `mp-bridge-poll`.
  To cut everything off from your side, change `AGENT_KEY` and `POLL_TOKEN`
  in the Worker's secrets; to lock out a client, change `CLIENT_KEY`.

This project comes with no warranty. It isn't affiliated with Meta, Facebook
or Muse.

---

## Repository layout

```text
bridge/
  worker/          Cloudflare Worker: src/index.js, schema.sql, wrangler.toml
  muse/            What runs inside Muse: run_job.py, poll-hook.sh (template), SETUP.md
  client/          mpbridge.py command-line client
  demo/            Local search page: server.py and static/
  setup/           wizard.py: guided setup from a fresh copy
  tests/           Python tests, and an optional live Worker test
  README.md        Technical reference: job schema, fields, limits, tests
README.md          This file
```

Not in the repository (git-ignored): your filled-in hook script and the
setup wizard's progress and keys (`mpbridge-muse/`), keys and local test secrets (`.mpbridge.json`,
`bridge/worker/.dev.vars`), and any local research material such as exports
or browser captures.
