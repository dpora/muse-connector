#!/usr/bin/env python3
"""Run one mp-bridge job inside Muse: claim it, run facebook-cli, post the result.

    MPBRIDGE_URL=https://mp-bridge.<you>.workers.dev \
    MPBRIDGE_AGENT_KEY=<agent key> \
    python3 ~/mpbridge/run_job.py --job-id <uuid>

The job is checked again here, whatever the queue already checked, and turned
into a fixed facebook-cli argument list with no shell. Only three read-only
commands can run: marketplace search, marketplace listing details and
marketplace seller-info. A search with "enrich" also runs listing details
and/or seller-info for the listings it found, and merges them in.

Prints one line of JSON: {"job_id", "status", "op", "count"}. Exit 0 once a
result (or a failure) was posted, 1 when the job couldn't be claimed or posted.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

FACEBOOK_CLI = ["/opt/hatch/bin/facebook-cli"]
CLI_TIMEOUT_SECS = 150
MAX_RESULT_BYTES = 1024 * 1024
MAX_ERROR_CHARS = 2000
USER_AGENT = "mpbridge-runner/1.0"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
LISTING_ID_RE = re.compile(r"^\d{1,25}$")
CONDITION_RE = re.compile(r"^[a-z_]{1,24}$")
# --category-id takes a numeric ID or a category name from facebook-cli's selling
# guide; Meta resolves names. An unknown name silently matches nothing, so only the
# documented names are allowed. Keep in step with the Worker's CATEGORY_NAMES.
CATEGORY_NAMES = (
    "vehicles", "electronics", "home", "furniture", "clothing", "apparel", "entertainment", "family",
    "hobbies", "specialty", "classifieds", "housing", "free", "sports", "outdoor", "toys", "games",
    "garden", "pet", "pets", "office", "music", "instruments", "bikes", "bicycles", "auto-parts",
    "miscellaneous",
)
CATEGORY_RE = re.compile(r"^(?:\d{1,25}|" + "|".join(map(re.escape, CATEGORY_NAMES)) + r")$")
# Real search cursors are base64 and run to 750+ characters, and may grow with
# longer queries. Matches the Worker's limit.
CURSOR_RE = re.compile(r"^[A-Za-z0-9_\-=.:+/]{1,12000}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

SORT_BY = {"best_match", "creation_time_descend", "price_ascend", "price_descend", "distance_ascend"}
DELIVERY = {"local_pickup_only", "shipping_only", "pickup_and_shipping"}
TRANSMISSION = {"automatic", "manual"}

SEARCH_KEYS = {
    "op", "query", "min_price", "max_price", "latitude", "longitude", "radius_miles", "radius_km",
    "max_listing_age_days", "sort_by", "conditions", "delivery_method", "category_ids", "limit", "after",
    "min_year", "max_year", "min_mileage_miles", "max_mileage_miles", "transmission", "enrich",
}
ENRICH_RE = re.compile(r"^(seller|details)$")
# listing details and seller-info calls take this many IDs at a time.
ENRICH_BATCH = 10
# Time left for enrichment after the search, inside the Worker's 300-second lease.
ENRICH_BUDGET_SECS = 120
LISTING_KEYS = {"op", "listing_ids"}


class JobError(ValueError):
    """The job is not one this script will run."""


class BridgeError(Exception):
    pass


# ------------------------------------------------------------------ validation
# Mirrors validateJob() in ../worker/src/index.js.


def validate_job(job: object) -> dict:
    if not isinstance(job, dict):
        raise JobError("job must be a JSON object")
    op = job.get("op")
    if op == "search":
        return _validate_search(job)
    if op in ("listing_details", "seller_info"):
        _reject_unknown(job, LISTING_KEYS)
        ids = _list(job, "listing_ids", 10, LISTING_ID_RE)
        if ids is None:
            raise JobError("listing_ids is required")
        return {"op": op, "listing_ids": ids}
    raise JobError("op must be search, listing_details or seller_info")


def _validate_search(job: dict) -> dict:
    _reject_unknown(job, SEARCH_KEYS)
    out: dict = {"op": "search"}

    query = job.get("query")
    if isinstance(query, str):
        query = [query]
    if not isinstance(query, list) or not 1 <= len(query) <= 3:
        raise JobError("query must be a search term or a list of 1 to 3 terms")
    terms = []
    for q in query:
        if not isinstance(q, str):
            raise JobError("query terms must be text")
        term = q.strip()
        if not 1 <= len(term) <= 100 or CONTROL_RE.search(term):
            raise JobError("each query term must be 1 to 100 characters with no control characters")
        if term not in terms:
            terms.append(term)
    out["query"] = terms

    _put(out, "min_price", _int(job, "min_price", 0, 100_000_000))
    _put(out, "max_price", _int(job, "max_price", 0, 100_000_000))
    _ordered(out, "min_price", "max_price")

    lat = _num(job, "latitude", -90, 90)
    lng = _num(job, "longitude", -180, 180)
    if (lat is None) != (lng is None):
        raise JobError("latitude and longitude go together")
    _put(out, "latitude", lat)
    _put(out, "longitude", lng)

    miles = _num(job, "radius_miles", 0, 500, exclusive_min=True)
    km = _num(job, "radius_km", 0, 800, exclusive_min=True)
    if miles is not None and km is not None:
        raise JobError("give radius_miles or radius_km, not both")
    if (miles is not None or km is not None) and lat is None:
        raise JobError("a radius needs latitude and longitude")
    _put(out, "radius_miles", miles)
    _put(out, "radius_km", km)

    _put(out, "max_listing_age_days", _int(job, "max_listing_age_days", 1, 365))
    _put(out, "sort_by", _one_of(job, "sort_by", SORT_BY))
    _put(out, "conditions", _list(job, "conditions", 6, CONDITION_RE))
    _put(out, "delivery_method", _one_of(job, "delivery_method", DELIVERY))
    _put(out, "category_ids", _list(job, "category_ids", 5, CATEGORY_RE))
    _put(out, "limit", _int(job, "limit", 1, 20))

    after = job.get("after")
    if after is not None:
        if not isinstance(after, str) or not CURSOR_RE.fullmatch(after):
            raise JobError("after must be a paging cursor")
        out["after"] = after

    next_year = datetime.datetime.now(datetime.timezone.utc).year + 1
    _put(out, "min_year", _int(job, "min_year", 1900, next_year))
    _put(out, "max_year", _int(job, "max_year", 1900, next_year))
    _ordered(out, "min_year", "max_year")
    _put(out, "min_mileage_miles", _int(job, "min_mileage_miles", 1, 1_000_000))
    _put(out, "max_mileage_miles", _int(job, "max_mileage_miles", 1, 1_000_000))
    _ordered(out, "min_mileage_miles", "max_mileage_miles")
    _put(out, "transmission", _one_of(job, "transmission", TRANSMISSION))
    _put(out, "enrich", _list(job, "enrich", 2, ENRICH_RE))
    return out


def _reject_unknown(job: dict, allowed: set) -> None:
    for key in job:
        if key not in allowed:
            raise JobError(f"unknown field: {str(key)[:40]}")


def _int(job: dict, key: str, low: int, high: int):
    v = job.get(key)
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise JobError(f"{key} must be a whole number from {low} to {high}")
    return v


def _num(job: dict, key: str, low: float, high: float, exclusive_min: bool = False):
    v = job.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise JobError(f"{key} must be a number from {low} to {high}")
    if not low <= v <= high or (exclusive_min and v == low):
        raise JobError(f"{key} must be a number from {low} to {high}")
    return v


def _one_of(job: dict, key: str, allowed: set):
    v = job.get(key)
    if v is None:
        return None
    if v not in allowed:
        raise JobError(f"{key} must be one of: {', '.join(sorted(allowed))}")
    return v


def _list(job: dict, key: str, max_items: int, pattern: re.Pattern):
    v = job.get(key)
    if v is None:
        return None
    if not isinstance(v, list) or not 1 <= len(v) <= max_items:
        raise JobError(f"{key} must be a list of 1 to {max_items} entries")
    for item in v:
        # fullmatch: a pattern's "$" alone would also accept a trailing newline.
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise JobError(f"{key} has an invalid entry")
    return list(dict.fromkeys(v))


def _ordered(out: dict, low_key: str, high_key: str) -> None:
    if low_key in out and high_key in out and out[low_key] > out[high_key]:
        raise JobError(f"{low_key} is above {high_key}")


def _put(out: dict, key: str, value) -> None:
    if value is not None:
        out[key] = value


# ------------------------------------------------------------------ facebook-cli


def _fmt(v) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# Every value is passed as --flag=value, so a value that starts with "-" can't
# be read as another flag.
SEARCH_FLAGS = [
    ("min_price", "--min-price"),
    ("max_price", "--max-price"),
    ("latitude", "--latitude"),
    ("longitude", "--longitude"),
    ("radius_miles", "--radius-in-miles"),
    ("radius_km", "--radius-in-km"),
    ("max_listing_age_days", "--max-listing-age-in-days"),
    ("sort_by", "--sort-by"),
    ("delivery_method", "--delivery-method"),
    ("limit", "--limit"),
    ("after", "--after"),
    ("min_year", "--min-year"),
    ("max_year", "--max-year"),
    ("min_mileage_miles", "--min-mileage-in-miles"),
    ("max_mileage_miles", "--max-mileage-in-miles"),
    ("transmission", "--transmission"),
]


def build_argv(job: dict, out_path: str | None) -> list[str]:
    """Turn a validated job into facebook-cli arguments. out_path is a file that doesn't exist yet."""
    op = job["op"]
    if op == "search":
        argv = [*FACEBOOK_CLI, "marketplace", "search"]
        argv += [f"--query={q}" for q in job["query"]]
        for key, flag in SEARCH_FLAGS:
            if key in job:
                argv.append(f"{flag}={_fmt(job[key])}")
        if "conditions" in job:
            argv.append("--allowed-item-conditions=" + ",".join(job["conditions"]))
        argv += [f"--category-id={c}" for c in job.get("category_ids", [])]
        argv.append(f"--out={out_path}")
        return argv
    if op == "listing_details":
        argv = [*FACEBOOK_CLI, "marketplace", "listing", "details"]
        argv += [f"--listing-id={i}" for i in job["listing_ids"]]
        argv.append(f"--out={out_path}")
        return argv
    if op == "seller_info":
        return [*FACEBOOK_CLI, "marketplace", "seller-info", *[f"--listing-id={i}" for i in job["listing_ids"]]]
    raise JobError(f"unsupported op: {op}")


def run_cli(job: dict) -> tuple[bool, object]:
    """Run facebook-cli for a job. Returns (ok, data) or (False, error text)."""
    with tempfile.TemporaryDirectory(prefix="mpbridge-") as tmp:
        out_path = None if job["op"] == "seller_info" else str(Path(tmp) / "result.json")
        argv = build_argv(job, out_path)
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=CLI_TIMEOUT_SECS, check=False)
        except subprocess.TimeoutExpired:
            return False, f"facebook-cli timed out after {CLI_TIMEOUT_SECS}s"
        except OSError as err:
            return False, f"couldn't start facebook-cli: {err}"

        if proc.returncode != 0:
            detail = (proc.stdout.strip() or proc.stderr.strip() or "no output")[-MAX_ERROR_CHARS:]
            return False, f"facebook-cli exited {proc.returncode}: {detail}"

        text = None
        if out_path and Path(out_path).is_file():
            text = Path(out_path).read_text(encoding="utf-8")
        elif proc.stdout.strip():
            text = proc.stdout
        if text is None:
            return False, "facebook-cli returned no output"
        try:
            return True, json.loads(text)
        except ValueError:
            return False, "facebook-cli output wasn't JSON: " + text[:MAX_ERROR_CHARS]


def run_job_commands(job: dict) -> tuple[bool, object]:
    """Run a job, and for a search with `enrich`, add seller info and listing details to each listing."""
    ok, data = run_cli(job)
    if not ok or job["op"] != "search" or not job.get("enrich"):
        return ok, data
    return True, enrich(data, job["enrich"])


def _parse_details(value):
    # listing details returns its `details` object as a JSON string, such as "{}".
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def enrich(data: object, kinds: list[str]) -> object:
    """Merge listing details and seller info into a search result's listings.

    A failed or skipped lookup never fails the job: the search results stand,
    and the reason goes in data["enrichment"]["errors"].
    """
    listings = data.get("data") if isinstance(data, dict) else None
    if not isinstance(listings, list) or not listings:
        return data
    ids = []
    for listing in listings:
        lid = str(listing.get("listing_id", "")) if isinstance(listing, dict) else ""
        if LISTING_ID_RE.fullmatch(lid) and lid not in ids:
            ids.append(lid)
    batches = [ids[i:i + ENRICH_BATCH] for i in range(0, len(ids), ENRICH_BATCH)]
    deadline = time.monotonic() + ENRICH_BUDGET_SECS
    errors: list[str] = []

    def lookup(op: str, result_key: str) -> dict:
        found = {}
        for batch in batches:
            if time.monotonic() > deadline:
                errors.append(f"{op}: skipped {len(batch)} listing(s), out of time")
                continue
            ok, result = run_cli({"op": op, "listing_ids": batch})
            if not ok:
                errors.append(f"{op}: {result}"[:500])
                continue
            items = result.get(result_key) if isinstance(result, dict) else None
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and item.get("listing_id") is not None:
                    found[str(item["listing_id"])] = item
        return found

    if "details" in kinds:
        details = lookup("listing_details", "listings")
        for listing in listings:
            extra = details.get(str(listing.get("listing_id")))
            if not extra:
                continue
            for key, value in extra.items():
                if key == "details":
                    listing["details"] = _parse_details(value)
                elif listing.get(key) in (None, ""):
                    listing[key] = value

    if "seller" in kinds:
        sellers = lookup("seller_info", "sellers")
        for listing in listings:
            seller = sellers.get(str(listing.get("listing_id")))
            if seller:
                listing["seller"] = {k: v for k, v in seller.items() if k != "listing_id"}

    data["enrichment"] = {"requested": kinds, "errors": errors}
    return data


# ------------------------------------------------------------------ bridge API


def api(base: str, key: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body if body is not None else {}).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    # Cloudflare refuses urllib's default User-Agent (error 1010).
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:500]
        raise BridgeError(f"HTTP {err.code} from {path}: {detail}") from None
    except urllib.error.URLError as err:
        raise BridgeError(f"can't reach the bridge: {err.reason}") from None


def count_items(data: object):
    if isinstance(data, dict):
        for key in ("data", "listings", "results", "sellers"):
            if isinstance(data.get(key), list):
                return len(data[key])
    if isinstance(data, list):
        return len(data)
    return None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run one mp-bridge job with facebook-cli.")
    p.add_argument("--job-id", required=True)
    p.add_argument("--base-url", default=os.environ.get("MPBRIDGE_URL"))
    args = p.parse_args(argv)

    key = os.environ.get("MPBRIDGE_AGENT_KEY", "")
    base = (args.base_url or "").rstrip("/")
    summary = {"job_id": args.job_id, "status": "error", "op": None, "count": None}

    def finish(code: int, **fields) -> int:
        summary.update(fields)
        print(json.dumps(summary))
        return code

    if not UUID_RE.fullmatch(args.job_id):
        return finish(1, error="job id isn't a UUID")
    if not key:
        return finish(1, error="MPBRIDGE_AGENT_KEY is not set")
    if not (base.startswith("https://") or base.startswith(("http://127.0.0.1", "http://localhost"))):
        return finish(1, error="MPBRIDGE_URL must be an https URL")

    try:
        claimed = api(base, key, f"/v1/agent/jobs/{args.job_id}/claim")
    except BridgeError as err:
        return finish(1, error=str(err))

    try:
        job = validate_job(claimed.get("job"))
        summary["op"] = job["op"]
        ok, payload = run_job_commands(job)
    except JobError as err:
        ok, payload = False, f"rejected by run_job.py: {err}"

    if ok:
        body = {"ok": True, "data": payload}
        if len(json.dumps(body).encode("utf-8")) > MAX_RESULT_BYTES:
            ok, body = False, {"ok": False, "error": "result is larger than 1 MB; lower the limit"}
    else:
        body = {"ok": False, "error": str(payload)[:MAX_ERROR_CHARS]}

    try:
        api(base, key, f"/v1/agent/jobs/{args.job_id}/result", body)
    except BridgeError as err:
        return finish(1, error=str(err))
    if ok:
        return finish(0, status="done", count=count_items(payload))
    return finish(0, status="failed", error=body["error"][:300])


if __name__ == "__main__":
    sys.exit(main())
