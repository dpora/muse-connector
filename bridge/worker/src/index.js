/**
 * mp-bridge: a small job queue between your own code and Muse.
 *
 * Your client queues a Marketplace job here. A hook in Muse polls this Worker,
 * wakes a Muse agent when a job is waiting, and the agent runs facebook-cli and
 * posts the JSON back. See ../../README.md for the whole flow.
 *
 * Routes
 *   POST /v1/jobs                     CLIENT_KEY  queue a job
 *   GET  /v1/jobs/:id                 CLIENT_KEY  read a job and its result
 *   GET  /v1/poll/:POLL_TOKEN         (token)     {"job_id": "<uuid>" | null}
 *   POST /v1/agent/jobs/:id/claim     AGENT_KEY   lease a job, get its params
 *   POST /v1/agent/jobs/:id/result    AGENT_KEY   {"ok": true, "data": …} | {"ok": false, "error": "…"}
 *
 * The client and agent keys are separate on purpose: the key that lives in Muse
 * can't queue jobs, so a leak of it can't make Muse run anything.
 *
 * Plain JS with no build step, so it can be pasted into the Cloudflare
 * dashboard editor as well as deployed with wrangler.
 */

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const MAX_JOB_BYTES = 16 * 1024;
const MAX_RESULT_BYTES = 1024 * 1024;
const MAX_ERROR_CHARS = 2000;
const KEEP_JOBS_SECS = 7 * 24 * 3600;

const SORT_BY = new Set(["best_match", "creation_time_descend", "price_ascend", "price_descend", "distance_ascend"]);
const DELIVERY = new Set(["local_pickup_only", "shipping_only", "pickup_and_shipping"]);
const TRANSMISSION = new Set(["automatic", "manual"]);
const CONTROL_RE = /[\u0000-\u001f\u007f]/;
const LISTING_ID_RE = /^\d{1,25}$/;
const CONDITION_RE = /^[a-z_]{1,24}$/;
// facebook-cli's --category-id takes a numeric ID or one of the category names its
// selling guide documents; Meta resolves names server-side. An unknown name matches
// nothing without an error, so only the documented names get through.
const CATEGORY_NAMES = [
  "vehicles", "electronics", "home", "furniture", "clothing", "apparel", "entertainment", "family",
  "hobbies", "specialty", "classifieds", "housing", "free", "sports", "outdoor", "toys", "games",
  "garden", "pet", "pets", "office", "music", "instruments", "bikes", "bicycles", "auto-parts",
  "miscellaneous",
];
const CATEGORY_RE = new RegExp(`^(?:\\d{1,25}|${CATEGORY_NAMES.join("|")})$`);
// Real search cursors are base64 and run to 750+ characters, and may grow with
// longer queries. 12,000 leaves room for the rest of a job under MAX_JOB_BYTES.
const CURSOR_RE = /^[A-Za-z0-9_\-=.:+\/]{1,12000}$/;

const SEARCH_KEYS = new Set([
  "op", "query", "min_price", "max_price", "latitude", "longitude", "radius_miles", "radius_km",
  "max_listing_age_days", "sort_by", "conditions", "delivery_method", "category_ids", "limit", "after",
  "min_year", "max_year", "min_mileage_miles", "max_mileage_miles", "transmission", "enrich",
]);
// A search can also pull seller info and listing details for what it finds.
const ENRICH_RE = /^(seller|details)$/;
const LISTING_KEYS = new Set(["op", "listing_ids"]);

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export default {
  async fetch(request, env) {
    try {
      return await route(request, env);
    } catch (err) {
      if (err instanceof HttpError) return json({ error: err.message }, err.status);
      console.error((err && err.stack) || err);
      return json({ error: "internal error" }, 500);
    }
  },

  async scheduled(_event, env, ctx) {
    ctx.waitUntil(cleanup(env));
  },
};

// ---------------------------------------------------------------- routing

async function route(request, env) {
  const parts = new URL(request.url).pathname.split("/").filter(Boolean);
  const method = request.method;
  if (parts[0] !== "v1") throw new HttpError(404, "not found");
  const [, a, b, c, d] = parts;
  const n = parts.length;

  if (method === "GET" && n === 3 && a === "poll") return poll(env, b);

  if (n === 2 && a === "jobs" && method === "POST") {
    requireBearer(request, env, "CLIENT_KEY");
    return createJob(request, env);
  }
  if (n === 3 && a === "jobs" && method === "GET") {
    requireBearer(request, env, "CLIENT_KEY");
    return getJob(env, b);
  }
  if (n === 5 && a === "agent" && b === "jobs" && method === "POST") {
    requireBearer(request, env, "AGENT_KEY");
    if (d === "claim") return claimJob(env, c);
    if (d === "result") return finishJob(request, env, c);
  }
  throw new HttpError(404, "not found");
}

// ---------------------------------------------------------------- handlers

async function poll(env, token) {
  if (!safeEqual(token || "", secret(env, "POLL_TOKEN"))) throw new HttpError(404, "not found");
  const t = now();
  // One statement, so two overlapping polls can't both take the same offer.
  const row = await env.DB.prepare(
    `UPDATE jobs SET offered_at = ?1
      WHERE id = (
        SELECT id FROM jobs
         WHERE attempts < ?2
           AND (offered_at IS NULL OR offered_at <= ?3)
           AND (status = 'queued' OR (status = 'running' AND lease_until <= ?1))
         ORDER BY created_at
         LIMIT 1)
      RETURNING id`,
  )
    .bind(t, setting(env, "MAX_ATTEMPTS", 3), t - setting(env, "OFFER_COOLDOWN_SECS", 90))
    .first();
  return json({ job_id: row ? row.id : null });
}

async function createJob(request, env) {
  const job = validateJob(await readJson(request, MAX_JOB_BYTES));
  const t = now();
  const counts = await env.DB.prepare(
    `SELECT SUM(CASE WHEN created_at > ?1 THEN 1 ELSE 0 END) AS last_hour,
            SUM(CASE WHEN status IN ('queued', 'running') THEN 1 ELSE 0 END) AS active
       FROM jobs`,
  )
    .bind(t - 3600)
    .first();
  if (((counts && counts.last_hour) || 0) >= setting(env, "MAX_JOBS_PER_HOUR", 30)) {
    throw new HttpError(429, "hourly job limit reached");
  }
  if (((counts && counts.active) || 0) >= setting(env, "MAX_ACTIVE_JOBS", 5)) {
    throw new HttpError(429, "too many jobs already waiting");
  }
  const id = crypto.randomUUID();
  await env.DB.prepare(
    `INSERT INTO jobs (id, status, params, created_at, attempts) VALUES (?1, 'queued', ?2, ?3, 0)`,
  )
    .bind(id, JSON.stringify(job), t)
    .run();
  return json({ id, status: "queued" }, 201);
}

async function getJob(env, id) {
  if (!UUID_RE.test(id || "")) throw new HttpError(404, "not found");
  const row = await env.DB.prepare(
    `SELECT id, status, params, created_at, finished_at, attempts, result, error FROM jobs WHERE id = ?1`,
  )
    .bind(id)
    .first();
  if (!row) throw new HttpError(404, "not found");
  return json({
    id: row.id,
    status: row.status,
    job: JSON.parse(row.params),
    created_at: row.created_at,
    finished_at: row.finished_at,
    attempts: row.attempts,
    result: row.result == null ? null : JSON.parse(row.result),
    error: row.error,
  });
}

async function claimJob(env, id) {
  if (!UUID_RE.test(id || "")) throw new HttpError(404, "not found");
  const t = now();
  const row = await env.DB.prepare(
    `UPDATE jobs SET status = 'running', lease_until = ?1, attempts = attempts + 1
      WHERE id = ?2
        AND attempts < ?3
        AND (status = 'queued' OR (status = 'running' AND lease_until <= ?4))
      RETURNING id, params, attempts`,
  )
    .bind(t + setting(env, "LEASE_SECS", 300), id, setting(env, "MAX_ATTEMPTS", 3), t)
    .first();
  if (row) return json({ id: row.id, attempt: row.attempts, job: JSON.parse(row.params) });
  throw await conflict(env, id);
}

async function finishJob(request, env, id) {
  if (!UUID_RE.test(id || "")) throw new HttpError(404, "not found");
  const body = await readJson(request, MAX_RESULT_BYTES);
  if (!isPlainObject(body) || typeof body.ok !== "boolean") {
    throw new HttpError(400, 'body must be {"ok": true, "data": ...} or {"ok": false, "error": "..."}');
  }
  let status;
  let result = null;
  let error = null;
  if (body.ok) {
    if (!("data" in body)) throw new HttpError(400, "data is missing");
    status = "done";
    result = JSON.stringify(body.data);
  } else {
    status = "failed";
    error = String(body.error == null ? "unknown error" : body.error).slice(0, MAX_ERROR_CHARS);
  }
  const row = await env.DB.prepare(
    `UPDATE jobs SET status = ?1, result = ?2, error = ?3, finished_at = ?4, lease_until = NULL
      WHERE id = ?5 AND status = 'running'
      RETURNING id`,
  )
    .bind(status, result, error, now(), id)
    .first();
  if (!row) throw await conflict(env, id);
  return json({ id, status });
}

async function conflict(env, id) {
  const row = await env.DB.prepare(`SELECT status FROM jobs WHERE id = ?1`).bind(id).first();
  if (!row) return new HttpError(404, "not found");
  return new HttpError(409, `job is ${row.status}`);
}

async function cleanup(env) {
  const t = now();
  const ttl = setting(env, "QUEUE_TTL_SECS", 900);
  await env.DB.batch([
    env.DB.prepare(
      `UPDATE jobs SET status = 'expired', finished_at = ?1, error = 'no Muse agent picked the job up in time'
        WHERE status = 'queued' AND created_at <= ?2`,
    ).bind(t, t - ttl),
    env.DB.prepare(
      `UPDATE jobs SET status = 'failed', finished_at = ?1, lease_until = NULL,
              error = 'no result after ' || attempts || ' attempt(s)'
        WHERE status = 'running' AND lease_until <= ?1 AND (attempts >= ?2 OR created_at <= ?3)`,
    ).bind(t, setting(env, "MAX_ATTEMPTS", 3), t - ttl),
    env.DB.prepare(`DELETE FROM jobs WHERE created_at <= ?1`).bind(t - KEEP_JOBS_SECS),
  ]);
}

// ---------------------------------------------------------------- validation
// Mirrors validate_job() in ../../muse/run_job.py, which checks again inside Muse.

export function validateJob(input) {
  if (!isPlainObject(input)) bad("job must be a JSON object");
  switch (input.op) {
    case "search":
      return validateSearch(input);
    case "listing_details":
    case "seller_info":
      return validateListings(input);
    default:
      bad("op must be search, listing_details or seller_info");
  }
}

function validateListings(input) {
  rejectUnknown(input, LISTING_KEYS);
  const ids = list(input, "listing_ids", 10, LISTING_ID_RE, "numeric listing IDs");
  if (!ids) bad("listing_ids is required");
  return { op: input.op, listing_ids: ids };
}

function validateSearch(input) {
  rejectUnknown(input, SEARCH_KEYS);
  const out = { op: "search" };

  let query = input.query;
  if (typeof query === "string") query = [query];
  if (!Array.isArray(query) || query.length < 1 || query.length > 3) {
    bad("query must be a search term or a list of 1 to 3 terms");
  }
  out.query = [
    ...new Set(
      query.map((q) => {
        if (typeof q !== "string") bad("query terms must be text");
        const term = q.trim();
        if (term.length < 1 || term.length > 100 || CONTROL_RE.test(term)) {
          bad("each query term must be 1 to 100 characters with no control characters");
        }
        return term;
      }),
    ),
  ];

  put(out, "min_price", int(input, "min_price", 0, 100000000));
  put(out, "max_price", int(input, "max_price", 0, 100000000));
  ordered(out, "min_price", "max_price");

  const lat = num(input, "latitude", -90, 90);
  const lng = num(input, "longitude", -180, 180);
  if ((lat === undefined) !== (lng === undefined)) bad("latitude and longitude go together");
  put(out, "latitude", lat);
  put(out, "longitude", lng);

  const miles = num(input, "radius_miles", 0, 500, true);
  const km = num(input, "radius_km", 0, 800, true);
  if (miles !== undefined && km !== undefined) bad("give radius_miles or radius_km, not both");
  if ((miles !== undefined || km !== undefined) && lat === undefined) bad("a radius needs latitude and longitude");
  put(out, "radius_miles", miles);
  put(out, "radius_km", km);

  put(out, "max_listing_age_days", int(input, "max_listing_age_days", 1, 365));
  put(out, "sort_by", oneOf(input, "sort_by", SORT_BY));
  put(out, "conditions", list(input, "conditions", 6, CONDITION_RE, "condition names like new or used"));
  put(out, "delivery_method", oneOf(input, "delivery_method", DELIVERY));
  put(out, "category_ids", list(input, "category_ids", 5, CATEGORY_RE, "numeric category IDs or category names such as bikes"));
  put(out, "limit", int(input, "limit", 1, 20));

  if (input.after != null) {
    if (typeof input.after !== "string" || !CURSOR_RE.test(input.after)) bad("after must be a paging cursor");
    out.after = input.after;
  }

  const nextYear = new Date().getUTCFullYear() + 1;
  put(out, "min_year", int(input, "min_year", 1900, nextYear));
  put(out, "max_year", int(input, "max_year", 1900, nextYear));
  ordered(out, "min_year", "max_year");
  put(out, "min_mileage_miles", int(input, "min_mileage_miles", 1, 1000000));
  put(out, "max_mileage_miles", int(input, "max_mileage_miles", 1, 1000000));
  ordered(out, "min_mileage_miles", "max_mileage_miles");
  put(out, "transmission", oneOf(input, "transmission", TRANSMISSION));
  put(out, "enrich", list(input, "enrich", 2, ENRICH_RE, "of seller, details"));

  return out;
}

function rejectUnknown(input, allowed) {
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) bad(`unknown field: ${key.slice(0, 40)}`);
  }
}

function int(input, key, min, max) {
  const v = input[key];
  if (v == null) return undefined;
  if (!Number.isInteger(v) || v < min || v > max) bad(`${key} must be a whole number from ${min} to ${max}`);
  return v;
}

function num(input, key, min, max, exclusiveMin = false) {
  const v = input[key];
  if (v == null) return undefined;
  if (typeof v !== "number" || !Number.isFinite(v) || v < min || v > max || (exclusiveMin && v === min)) {
    bad(`${key} must be a number from ${min} to ${max}`);
  }
  return v;
}

function oneOf(input, key, allowed) {
  const v = input[key];
  if (v == null) return undefined;
  if (!allowed.has(v)) bad(`${key} must be one of: ${[...allowed].join(", ")}`);
  return v;
}

function list(input, key, maxItems, re, what) {
  const v = input[key];
  if (v == null) return undefined;
  if (!Array.isArray(v) || v.length < 1 || v.length > maxItems) bad(`${key} must be a list of 1 to ${maxItems} ${what}`);
  for (const item of v) {
    if (typeof item !== "string" || !re.test(item)) bad(`${key} has an invalid entry`);
  }
  return [...new Set(v)];
}

function ordered(out, lowKey, highKey) {
  if (out[lowKey] !== undefined && out[highKey] !== undefined && out[lowKey] > out[highKey]) {
    bad(`${lowKey} is above ${highKey}`);
  }
}

function put(out, key, value) {
  if (value !== undefined) out[key] = value;
}

function bad(message) {
  throw new HttpError(400, message);
}

// ---------------------------------------------------------------- helpers

function secret(env, name) {
  const value = env[name];
  if (typeof value !== "string" || value.length < 32) {
    console.error(`${name} is not set or shorter than 32 characters`);
    throw new HttpError(500, "server is not configured");
  }
  return value;
}

function requireBearer(request, env, name) {
  const expected = secret(env, name);
  const header = request.headers.get("Authorization") || "";
  const got = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
  if (!safeEqual(got, expected)) throw new HttpError(401, "unauthorized");
}

function safeEqual(a, b) {
  const enc = new TextEncoder();
  const x = enc.encode(a);
  const y = enc.encode(b);
  if (x.byteLength !== y.byteLength) return false;
  return crypto.subtle.timingSafeEqual(x, y);
}

async function readJson(request, maxBytes) {
  const declared = Number(request.headers.get("Content-Length") || 0);
  if (declared > maxBytes) throw new HttpError(413, "body too large");
  const buf = await request.arrayBuffer();
  if (buf.byteLength > maxBytes) throw new HttpError(413, "body too large");
  try {
    return JSON.parse(new TextDecoder().decode(buf));
  } catch {
    throw new HttpError(400, "body must be JSON");
  }
}

function isPlainObject(v) {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function setting(env, name, fallback) {
  const n = Number.parseInt(env[name] == null ? "" : String(env[name]), 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function now() {
  return Math.floor(Date.now() / 1000);
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}
