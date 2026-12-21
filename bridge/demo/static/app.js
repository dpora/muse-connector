// Search form for mp-bridge. Talks only to the local demo server, which holds the key.
// Listing text comes from strangers on Marketplace, so it is only ever set as textContent.
"use strict";

const API_HEADERS = { "X-MPBridge-Demo": "1" };
const POLL_MS = 2000;
// Muse can take minutes to pick a job up; the bridge expires queued jobs after 15 minutes.
const GIVE_UP_MS = 10 * 60 * 1000;
const SAVED_KEY = "mpbridge-demo-form";
const IMAGE_RE = /^https:\/\/[a-z0-9.-]+\.fbcdn\.net\//;
const ITEM_RE = /^https:\/\/www\.facebook\.com\/marketplace\/item\/\d+\/?$/;

const $ = (id) => document.getElementById(id);
const form = $("search");

const state = {
  job: null,        // the last search job, without its cursor
  after: null,      // the cursor for the next page
  page: 0,
  listings: [],     // every listing shown so far, in arrival order
  seen: new Set(),  // listing IDs already shown
  busy: false,
  stop: false,      // set by "Stop after this page"
};

const MAX_PAGES = 5;

// ---------- building the job

function num(value, { int = false } = {}) {
  if (value === "" || value == null) return undefined;
  const n = Number(value);
  if (!Number.isFinite(n)) throw new Error(`"${value}" isn't a number`);
  return int ? Math.trunc(n) : n;
}

function buildJob() {
  const f = new FormData(form);
  const query = ["q1", "q2", "q3"].map((k) => String(f.get(k) || "").trim()).filter(Boolean);
  if (!query.length) throw new Error("Enter a search query.");

  const job = { op: "search", query };
  const put = (key, value) => { if (value !== undefined && value !== "" ) job[key] = value; };

  put("min_price", num(f.get("min_price"), { int: true }));
  put("max_price", num(f.get("max_price"), { int: true }));
  put("max_listing_age_days", num(f.get("max_listing_age_days"), { int: true }));
  const lat = num(f.get("latitude"));
  const lng = num(f.get("longitude"));
  if ((lat === undefined) !== (lng === undefined)) throw new Error("Set both latitude and longitude, or pick a place.");
  if (lat !== undefined) {
    job.latitude = lat;
    job.longitude = lng;
    const radius = num(f.get("radius"));
    if (radius !== undefined) job[f.get("radius_unit") === "km" ? "radius_km" : "radius_miles"] = radius;
  }
  put("sort_by", f.get("sort_by") || undefined);
  put("delivery_method", f.get("delivery_method") || undefined);
  put("limit", num(f.get("limit"), { int: true }));

  const category = String(f.get("category") || "");
  if (category) job.category_ids = [category];

  const conditions = f.getAll("conditions");
  if (conditions.length) job.conditions = conditions;

  put("min_year", num(f.get("min_year"), { int: true }));
  put("max_year", num(f.get("max_year"), { int: true }));
  put("min_mileage_miles", num(f.get("min_mileage_miles"), { int: true }));
  put("max_mileage_miles", num(f.get("max_mileage_miles"), { int: true }));
  put("transmission", f.get("transmission") || undefined);

  const enrich = f.getAll("enrich");
  if (enrich.length) job.enrich = enrich;
  return job;
}

// ---------- talking to the server

async function call(method, path, body) {
  const init = { method, headers: { ...API_HEADERS } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(path, init);
  let data = null;
  try { data = await resp.json(); } catch { /* not JSON */ }
  if (!resp.ok) throw new Error((data && data.error) || `HTTP ${resp.status}`);
  return data;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function runJob(job, label = "") {
  const started = performance.now();
  const elapsed = () => ((performance.now() - started) / 1000).toFixed(0);
  const created = await call("POST", "/api/jobs", job);
  const id = created.id;
  let last = "";
  for (;;) {
    const current = await call("GET", `/api/jobs/${id}`);
    if (current.status !== last) last = current.status;
    if (current.status === "done") return { id, result: current.result, seconds: (performance.now() - started) / 1000 };
    if (current.status === "failed" || current.status === "expired") {
      throw new Error(`Job ${current.status}: ${current.error || "no reason given"}`);
    }
    const what = last === "queued" ? "Waiting for Muse to pick it up" : "Muse is running the search";
    showStatus(`${label ? `${label}: ` : ""}${what}… ${elapsed()}s${state.stop ? " · stopping after this page" : ""}`);
    if (performance.now() - started > GIVE_UP_MS) {
      throw new Error(`Still ${last} after ${GIVE_UP_MS / 60000} minutes. Job ${id} may still finish; check Muse.`);
    }
    await sleep(POLL_MS);
  }
}

// ---------- rendering

function showStatus(text, isError = false) {
  const el = $("status");
  el.hidden = !text;
  el.textContent = text || "";
  el.classList.toggle("error", isError);
}

function setBusy(busy) {
  state.busy = busy;
  $("go").disabled = busy;
  $("more").disabled = busy;
}

function ago(iso) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const days = (Date.now() - t) / 86400000;
  if (days < 1 / 24) return "listed just now";
  if (days < 1) return `listed ${Math.round(days * 24)}h ago`;
  if (days < 60) return `listed ${Math.round(days)}d ago`;
  return `listed ${new Date(t).toLocaleDateString()}`;
}

function listedAt(listing) {
  return (listing.listing_created_at && listing.listing_created_at.utc) || listing.creation_date || "";
}

const KIND_LABEL = { vehicle_part: "Part", accessory: "Accessory" };

// What the listing is selling, as worked out by identify.py on the server.
function showProduct(el, product, sameCount) {
  if (!product || typeof product !== "object" || product.kind === "unknown" || !product.name) {
    el.remove();
    return;
  }
  const confidence = ["high", "medium", "low"].includes(product.confidence) ? product.confidence : "low";
  el.classList.add(confidence);
  const name = el.querySelector(".name");
  name.textContent = String(product.name);
  name.title = `${KIND_LABEL[product.kind] || "Identified"} (${confidence} confidence)` +
    (Array.isArray(product.evidence) && product.evidence.length ? `: ${product.evidence.join("; ")}` : "");

  const facts = [];
  if (typeof product.mileage_miles === "number") facts.push(`${product.mileage_miles.toLocaleString()} mi`);
  if (product.vin) facts.push(`VIN ${product.vin}`);
  const numbers = Array.isArray(product.model_numbers) ? product.model_numbers : [];
  const shown = numbers.filter((n) => !String(product.name).includes(n));
  if (shown.length) facts.push(`model ${shown.join(", ")}`);
  if (product.capacity && !String(product.name).includes(product.capacity)) facts.push(String(product.capacity));
  if (Array.isArray(product.from_photo) && product.from_photo.length) {
    facts.push(`${product.from_photo.join(", ")} from photo`);
  }
  if (sameCount > 1) facts.push(`${sameCount} listings of this`);
  el.querySelector(".facts").textContent = facts.join(" · ");
  if (Array.isArray(product.mismatch) && product.mismatch.length) {
    const warn = document.createElement("span");
    warn.className = "warn";
    warn.textContent = ` ⚠ ${product.mismatch.join("; ")}`;
    el.append(warn);
  }
}

const EBAY_SEARCH_RE = /^https:\/\/www\.ebay\.com\/sch\/i\.html\?/;
const CONDITION_LABEL = { new: "new", like_new: "like-new", used: "used" };
const money = (n) => `$${Math.round(n).toLocaleString()}`;

const BASIS_LABEL = { "same model": null, "same model number": "matched by model number" };
const SVG_NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs, parent) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  if (parent) parent.append(node);
  return node;
}

// A strip of every matching eBay price (dots), the middle half (band), the median (line)
// and this listing's price (marker). Built with DOM calls; no listing text goes into it.
function priceChart(m, verdictClass) {
  const e = m.ebay;
  const prices = e && Array.isArray(e.prices) ? e.prices.filter((p) => typeof p === "number" && p > 0) : [];
  const price = typeof m.price === "number" && m.price > 0 ? m.price : null;
  if (!prices.length || !price) return null;

  const W = 240, H = 54, PAD = 8, AXIS = 30;   // about 1:1 on a card, so 10px text stays 10px
  const lo = Math.min(...prices, price), hi = Math.max(...prices, price);
  const span = hi - lo || hi * 0.2 || 1;
  const x = (v) => PAD + ((v - (lo - span * 0.03)) / (span * 1.06)) * (W - 2 * PAD);

  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: `chart ${verdictClass || ""}`, role: "img" });
  const hasStats = typeof e.median === "number" && e.count >= 3;
  const label = `eBay ${CONDITION_LABEL[m.condition] || "used"} asking prices: ${prices.length} from ` +
    `${money(prices[0])} to ${money(prices[prices.length - 1])}` +
    (hasStats ? `, median ${money(e.median)}` : "") + `. This listing: ${money(price)}.`;
  root.setAttribute("aria-label", label);
  svg("title", {}, root).textContent = label;

  svg("line", { x1: PAD, x2: W - PAD, y1: AXIS, y2: AXIS, class: "axis" }, root);
  if (hasStats) {
    svg("rect", { x: x(e.low), y: AXIS - 9, width: Math.max(2, x(e.high) - x(e.low)), height: 18, rx: 3,
      class: "band" }, root);
  }
  // Dots that would overlap stack up and down.
  const used = new Map();
  for (const p of prices) {
    const cx = x(p), bin = Math.round(cx / 5), n = used.get(bin) || 0;
    used.set(bin, n + 1);
    const dy = [0, -5, 5, -10, 10][n % 5];
    const outlier = hasStats && (p < e.median / 2 || p > e.median * 2);
    svg("circle", { cx, cy: AXIS + dy, r: 2.4, class: outlier ? "dot outlier" : "dot" }, root);
  }
  if (hasStats) svg("line", { x1: x(e.median), x2: x(e.median), y1: AXIS - 9, y2: AXIS + 9, class: "median" }, root);

  const px = x(price);
  svg("line", { x1: px, x2: px, y1: 16, y2: AXIS + 11, class: "you" }, root);
  svg("path", { d: `M${px - 4},11 L${px + 4},11 L${px},16 Z`, class: "you-mark" }, root);
  const anchor = px < 50 ? "start" : px > W - 50 ? "end" : "middle";
  svg("text", { x: px, y: 9, "text-anchor": anchor, class: "you-label" }, root)
    .textContent = `this ${money(price)}`;
  // The cheapest and dearest eBay prices, under the ends of the strip.
  svg("text", { x: x(prices[0]), y: H - 1, "text-anchor": x(prices[0]) < 30 ? "start" : "middle", class: "end" }, root)
    .textContent = money(prices[0]);
  if (prices.length > 1) {
    const last = prices[prices.length - 1];
    svg("text", { x: x(last), y: H - 1, "text-anchor": x(last) > W - 30 ? "end" : "middle", class: "end" }, root)
      .textContent = money(last);
  }
  return root;
}

// How the price compares with eBay and this search, as worked out by market.py on the server.
function showMarket(el, m) {
  if (!m || typeof m !== "object") {
    el.remove();
    return;
  }
  const verdictEl = el.querySelector(".verdict");
  const detail = el.querySelector(".detail");
  const cond = CONDITION_LABEL[m.condition] || "used";
  if (m.verdict) {
    const pct = typeof m.vs_market_pct === "number" ? m.vs_market_pct : 0;
    verdictEl.textContent = `${m.verdict[0].toUpperCase()}${m.verdict.slice(1)}` +
      (pct ? ` (${pct > 0 ? "+" : ""}${pct}%)` : "");
    el.classList.add(m.verdict.includes("below") ? "good" : m.verdict.includes("above") ? "bad" : "fair");
  } else {
    verdictEl.textContent = "No market price";
  }
  const parts = [];
  const e = m.ebay;
  if (e && typeof e === "object" && typeof e.median === "number" && e.count >= 3) {
    parts.push(`eBay ${cond}: ${money(e.median)} median, ${money(e.low)}–${money(e.high)} (${e.count})`);
  } else if (e && e.error) {
    parts.push("eBay lookup failed");
  } else if (e) {
    parts.push(`eBay ${cond}: too few matches`);
  }
  if (m.local && typeof m.local.median === "number") {
    parts.push(`this search: ${money(m.local.median)} median (${m.local.count})`);
  }
  const basis = BASIS_LABEL[m.basis] === undefined ? m.basis : BASIS_LABEL[m.basis];
  if (basis) parts.push(basis);
  detail.textContent = parts.join(" · ");
  el.title = `Compared as "${m.query}"` + (m.drive ? ` (${m.drive})` : "") +
    (Array.isArray(m.tried) ? `\nTried: ${m.tried.map((t) => `"${t.query}" (${t.count})`).join(", ")}` : "");
  const chart = priceChart(m, ["good", "bad", "fair"].find((c) => el.classList.contains(c)));
  if (chart) el.after(chart);
  if (e && typeof e.url === "string" && EBAY_SEARCH_RE.test(e.url)) {
    const a = document.createElement("a");
    a.href = e.url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = " eBay ↗";
    el.append(a);
  }
}

function productKey(listing) {
  const key = listing.product && listing.product.key;
  return typeof key === "string" ? key : null;
}

function card(listing, sameCount = 0) {
  const node = $("card").content.firstElementChild.cloneNode(true);
  const link = typeof listing.product_url === "string" && ITEM_RE.test(listing.product_url) ? listing.product_url : null;
  const photo = node.querySelector(".photo");
  const img = photo.querySelector("img");
  const title = node.querySelector(".title");

  if (typeof listing.image_url === "string" && IMAGE_RE.test(listing.image_url)) {
    img.src = listing.image_url;
    img.addEventListener("error", () => { img.remove(); photo.classList.add("missing"); });
  } else {
    img.remove();
    photo.classList.add("missing");
  }
  title.textContent = listing.title || "(untitled)";
  if (link) { title.href = link; photo.href = link; } else { photo.removeAttribute("target"); }

  showProduct(node.querySelector(".product"), listing.product, sameCount);

  node.querySelector(".price").textContent = listing.price || "";
  showMarket(node.querySelector(".market"), listing.market);

  const meta = [listing.condition, listing.location, listing.distance, ago(listedAt(listing))].filter(Boolean);
  const metaEl = node.querySelector(".meta");
  metaEl.textContent = meta.join(" · ");
  if (listing.listing_status && listing.listing_status !== "Available") {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = ` · ${listing.listing_status}`;
    metaEl.append(badge);
  }

  const sellerEl = node.querySelector(".seller");
  const seller = listing.seller;
  if (seller && typeof seller === "object") {
    const t = seller.trust_signals || {};
    if (seller.seller_name) sellerEl.append(document.createTextNode(seller.seller_name));
    if (typeof t.rating_average === "number") {
      const r = document.createElement("span");
      r.className = "rating";
      r.textContent = ` ★ ${t.rating_average.toFixed(1)}${t.rating_count ? ` (${t.rating_count})` : ""}`;
      sellerEl.append(r);
    } else {
      sellerEl.append(document.createTextNode(" · no ratings"));
    }
    if (typeof t.account_age_in_years === "number") {
      sellerEl.append(document.createTextNode(` · on Facebook ${t.account_age_in_years} yr`));
    }
  } else {
    sellerEl.remove();
  }

  const desc = node.querySelector(".desc");
  if (listing.description) desc.querySelector("p").textContent = listing.description;
  else desc.remove();
  return node;
}

const ORDERS = {
  price_asc: (a, b) => (a.price_amount ?? Infinity) - (b.price_amount ?? Infinity),
  price_desc: (a, b) => (b.price_amount ?? -Infinity) - (a.price_amount ?? -Infinity),
  distance: (a, b) => (a.distance_miles ?? Infinity) - (b.distance_miles ?? Infinity),
  newest: (a, b) => (Date.parse(listedAt(b)) || 0) - (Date.parse(listedAt(a)) || 0),
  rating: (a, b) => rating(b) - rating(a),
  // Furthest below market value first; listings with no market price last.
  deal: (a, b) => dealPct(a) - dealPct(b),
  // Listings of the same product next to each other, cheapest first; unidentified ones last.
  product: (a, b) => {
    const ka = productKey(a);
    const kb = productKey(b);
    if (ka !== kb) {
      if (ka === null) return 1;
      if (kb === null) return -1;
      return ka < kb ? -1 : 1;
    }
    return ORDERS.price_asc(a, b);
  },
};

function dealPct(listing) {
  const pct = listing.market && listing.market.vs_market_pct;
  return typeof pct === "number" ? pct : Infinity;
}

function rating(listing) {
  const r = listing.seller && listing.seller.trust_signals && listing.seller.trust_signals.rating_average;
  return typeof r === "number" ? r : -1;
}

function photosPending() {
  let n = 0;
  for (const v of (state.photosPending || new Map()).values()) n += v;
  return n;
}

function render() {
  const order = ORDERS[$("order").value];
  const list = order ? [...state.listings].sort(order) : state.listings;
  const counts = new Map();
  for (const listing of state.listings) {
    const key = productKey(listing);
    if (key) counts.set(key, (counts.get(key) || 0) + 1);
  }
  $("results").replaceChildren(...list.map((listing) => card(listing, counts.get(productKey(listing)) || 0)));
  $("toolbar").hidden = state.page === 0;
  const identified = state.listings.filter((l) => l.product && l.product.kind && l.product.kind !== "unknown").length;
  $("count").textContent = `${state.listings.length} listing${state.listings.length === 1 ? "" : "s"}` +
    (state.page > 1 ? ` from ${state.page} pages` : "") +
    (state.listings.length ? ` · ${identified} identified` : "") +
    (photosPending() ? ` · reading ${photosPending()} photo${photosPending() === 1 ? "" : "s"}…` : "");
  $("more").hidden = !state.after;
}

function absorb(result, seconds) {
  const listings = Array.isArray(result && result.data) ? result.data : [];
  let added = 0;
  for (const listing of listings) {
    const id = listing && listing.listing_id;
    if (!id || state.seen.has(id)) continue;
    state.seen.add(id);
    state.listings.push(listing);
    added += 1;
  }
  state.page += 1;
  const after = result && result.paging && result.paging.cursors && result.paging.cursors.after;
  // Facebook keeps handing out a cursor after the results run out, so an empty
  // page is the real end: following its cursor only returns more empty pages.
  const ended = listings.length === 0;
  state.after = !ended && typeof after === "string" && after ? after : null;

  $("raw").hidden = false;
  $("raw-json").textContent = JSON.stringify(result, null, 2);

  const notes = [ended ? `Page ${state.page}: no more results` : `Page ${state.page}: ${listings.length} returned`];
  if (added !== listings.length) notes.push(`${listings.length - added} already shown`);
  notes.push(`${seconds.toFixed(1)}s`);
  const errors = result && result.enrichment && result.enrichment.errors;
  if (Array.isArray(errors) && errors.length) notes.push(`${errors.length} detail lookup(s) failed`);
  showStatus(notes.join(" · "));
  render();
}

// The server reads the text in listing photos after the search finishes. Ask for the
// job again until it has read them all, and swap in the listings it re-identified.
const PHOTO_POLL_MS = 4000;
const PHOTO_WAIT_MS = 10 * 60 * 1000;

async function followPhotos(id, result) {
  const job = state.job;
  const started = performance.now();
  let pending = result && result.photos && typeof result.photos.pending === "number" ? result.photos.pending : 0;
  while (pending > 0 && state.job === job && performance.now() - started < PHOTO_WAIT_MS) {
    state.photosPending.set(id, pending);
    render();
    await sleep(PHOTO_POLL_MS);
    let current;
    try {
      current = await call("GET", `/api/jobs/${id}`);
    } catch {
      break;
    }
    if (state.job !== job || current.status !== "done" || !current.result) break;
    const fresh = new Map((Array.isArray(current.result.data) ? current.result.data : [])
      .filter((l) => l && l.listing_id).map((l) => [l.listing_id, l]));
    state.listings = state.listings.map((l) => fresh.get(l.listing_id) || l);
    const p = current.result.photos;
    pending = p && typeof p.pending === "number" ? p.pending : 0;
  }
  state.photosPending.delete(id);
  if (state.job === job) render();
}

// ---------- actions

async function search(event) {
  event.preventDefault();
  if (state.busy) return;
  let job;
  try {
    job = buildJob();
  } catch (err) {
    showStatus(err.message, true);
    return;
  }
  saveForm();
  Object.assign(state, { job, after: null, page: 0, listings: [], seen: new Set(), photosPending: new Map() });
  $("results").replaceChildren();
  $("toolbar").hidden = true;
  $("more").hidden = true;
  $("raw").hidden = true;
  const pages = Math.min(MAX_PAGES, Math.max(1, Math.trunc(Number(form.elements.pages.value)) || 1));
  showStatus("Sending the search to the bridge…");
  await fetchPages(pages);
}

async function nextPage() {
  if (state.busy || !state.job || !state.after) return;
  await fetchPages(1);
}

// Fetch up to `count` more pages, one job at a time. Stops early when there's
// no next page or the user asks; a failed page keeps everything loaded before it.
async function fetchPages(count) {
  const first = state.page + 1;
  const last = first + count - 1;
  const started = performance.now();
  let reason = "";
  setBusy(true);
  state.stop = false;
  $("stop").hidden = count < 2;
  $("stop").disabled = false;
  try {
    for (let n = first; n <= last; n += 1) {
      const job = n === 1 ? state.job : { ...state.job, after: state.after };
      const label = count > 1 ? `Page ${n} of ${last}` : `Page ${n}`;
      const { id, result, seconds } = await runJob(job, label);
      absorb(result, seconds);
      followPhotos(id, result);
      if (n === last) break;
      if (!state.after) { reason = "no more pages"; break; }
      if (state.stop) { reason = "stopped"; break; }
    }
    if (count > 1) {
      const fetched = state.page - first + 1;
      const total = ((performance.now() - started) / 1000).toFixed(0);
      showStatus(`${fetched} page${fetched === 1 ? "" : "s"} · ${state.listings.length} listings · ${total}s` +
        (reason ? ` · ${reason}` : ""));
    }
  } catch (err) {
    const kept = state.listings.length ? ` Keeping the ${state.listings.length} listings already loaded.` : "";
    showStatus(`Page ${state.page + 1} failed: ${err.message}.${kept}`, true);
  } finally {
    setBusy(false);
    $("stop").hidden = true;
  }
}

function requestStop() {
  state.stop = true;
  $("stop").disabled = true;
}

// ---------- location picker

const RECENT_KEY = "mpbridge-demo-places";
const RECENT_MAX = 6;

function setLocation(name, lat, lng) {
  form.elements.latitude.value = String(lat);
  form.elements.longitude.value = String(lng);
  form.elements.place_label.value = name;
  if (!form.elements.radius.value) form.elements.radius.value = "15";
  showChosen();
}

function clearLocation() {
  form.elements.latitude.value = "";
  form.elements.longitude.value = "";
  form.elements.place_label.value = "";
  showChosen();
}

function showChosen() {
  const el = $("place-chosen");
  const lat = form.elements.latitude.value;
  const lng = form.elements.longitude.value;
  const set = lat !== "" && lng !== "";
  el.classList.toggle("set", set);
  el.textContent = set ? (form.elements.place_label.value || `${lat}, ${lng}`) : "No location set.";
}

function placeResults(items) {
  const list = $("place-results");
  list.replaceChildren(...items);
  list.hidden = items.length === 0;
}

function note(text) {
  const li = document.createElement("li");
  li.className = "note";
  li.textContent = text;
  return li;
}

async function findPlace() {
  const q = $("place-query").value.trim();
  if (q.length < 2) {
    placeResults([note("Type at least 2 characters.")]);
    return;
  }
  $("place-find").disabled = true;
  placeResults([note("Looking it up…")]);
  try {
    const { places } = await call("GET", `/api/places?q=${encodeURIComponent(q)}`);
    if (!places.length) {
      placeResults([note("No matches. Try adding a state or country.")]);
      return;
    }
    placeResults(places.map((place) => {
      const li = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = place.name;
      button.addEventListener("click", () => {
        setLocation(place.name, place.latitude, place.longitude);
        remember(place);
        placeResults([]);
        $("place-query").value = "";
      });
      li.append(button);
      return li;
    }));
    $("place-results").querySelector("button").focus();
  } catch (err) {
    placeResults([note(err.message)]);
  } finally {
    $("place-find").disabled = false;
  }
}

function recentPlaces() {
  try {
    const list = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
    return Array.isArray(list) ? list.filter((p) => p && typeof p.name === "string"
      && Number.isFinite(p.latitude) && Number.isFinite(p.longitude)) : [];
  } catch {
    return [];
  }
}

function remember(place) {
  const list = [place, ...recentPlaces().filter((p) => p.name !== place.name)].slice(0, RECENT_MAX);
  try { localStorage.setItem(RECENT_KEY, JSON.stringify(list)); } catch { /* storage off */ }
  showRecent();
}

function shortName(name) {
  return name.split(",").slice(0, 2).map((s) => s.trim()).join(", ");
}

function showRecent() {
  const box = $("place-recent");
  const places = recentPlaces();
  box.hidden = places.length === 0;
  if (!places.length) return;
  const label = document.createElement("span");
  label.className = "group-label";
  label.textContent = "Recent:";
  box.replaceChildren(label, ...places.map((place) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = shortName(place.name);
    button.title = place.name;
    button.addEventListener("click", () => setLocation(place.name, place.latitude, place.longitude));
    return button;
  }));
}

function locate() {
  if (!navigator.geolocation) {
    showStatus("This browser can't share its location.", true);
    return;
  }
  showStatus("Asking the browser for your location…");
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      setLocation("your current location", pos.coords.latitude.toFixed(4), pos.coords.longitude.toFixed(4));
      showStatus("");
    },
    (err) => showStatus(`Couldn't get your location: ${err.message}`, true),
    { timeout: 10000 },
  );
}

// ---------- remembering the form between visits (this browser only)

function saveForm() {
  const saved = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    if (el.type === "checkbox") (saved[el.name] ||= []).push(...(el.checked ? [el.value] : []));
    else saved[el.name] = el.value;
  }
  try { localStorage.setItem(SAVED_KEY, JSON.stringify(saved)); } catch { /* storage off */ }
}

function restoreForm() {
  let saved;
  try { saved = JSON.parse(localStorage.getItem(SAVED_KEY) || "null"); } catch { saved = null; }
  if (!saved || typeof saved !== "object") return;
  for (const el of form.elements) {
    if (!el.name || !(el.name in saved)) continue;
    if (el.type === "checkbox") el.checked = Array.isArray(saved[el.name]) && saved[el.name].includes(el.value);
    else el.value = String(saved[el.name] ?? "");
  }
}

function clearForm() {
  form.reset();
  form.elements.place_label.value = "";  // reset() leaves hidden inputs alone
  try { localStorage.removeItem(SAVED_KEY); } catch { /* storage off */ }
  placeResults([]);
  showChosen();
}

form.addEventListener("submit", search);
$("more").addEventListener("click", nextPage);
$("stop").addEventListener("click", requestStop);
$("locate").addEventListener("click", locate);
$("reset").addEventListener("click", clearForm);
$("order").addEventListener("change", render);
$("place-find").addEventListener("click", findPlace);
$("place-clear").addEventListener("click", clearLocation);
$("place-query").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {  // find the place instead of submitting the search
    event.preventDefault();
    findPlace();
  }
});
for (const name of ["latitude", "longitude"]) {
  form.elements[name].addEventListener("input", () => {
    form.elements.place_label.value = "";
    showChosen();
  });
}
restoreForm();
showChosen();
showRecent();
