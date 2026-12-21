#!/usr/bin/env python3
"""Local demo page for mp-bridge: a search form and listing cards.

    python bridge/demo/server.py            # then open http://127.0.0.1:8765/
    python bridge/demo/server.py --port 9000

The server reads the client key the same way mpbridge.py does (MPBRIDGE_URL and
MPBRIDGE_CLIENT_KEY, or .mpbridge.json) and forwards jobs to the bridge, so the
page in the browser never sees the key. It listens on 127.0.0.1 only.

The place box sends what you type to OpenStreetMap's Nominatim (through this
server) to turn a city, ZIP or address into coordinates. Nothing else leaves
your machine except the jobs sent to the bridge.

Other websites can send requests to localhost, so /api/ requests must carry the
X-MPBridge-Demo header (a cross-site page can't add one without a CORS
preflight, which this server never answers), and the Host header must name this
server (which blocks DNS rebinding).
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))

import market  # noqa: E402
import mpbridge  # noqa: E402
import photos  # noqa: E402

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
JOB_PATH_RE = re.compile(r"^/api/jobs/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
OPS = {"search", "listing_details", "seller_info"}
MAX_BODY = 16 * 1024
# Listing photos come from Facebook's image servers; nothing else loads from outside.
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src https://*.fbcdn.net; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

# Place search uses OpenStreetMap's Nominatim. Its usage policy asks for at most one
# request a second, an identifying User-Agent, cached results and no search-as-you-type,
# so lookups run only when the user presses Find, one at a time, and repeat queries
# are answered from memory.
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
GEOCODE_UA = "mpbridge-demo/1.0 (personal, low-volume place lookup)"
GEOCODE_MIN_GAP = 1.1
PLACE_QUERY_MAX = 120


class Geocoder:
    def __init__(self, url: str = GEOCODE_URL):
        self.url = url
        self.lock = threading.Lock()
        self.last = 0.0
        self.cache: OrderedDict[str, list[dict]] = OrderedDict()

    def search(self, query: str) -> list[dict]:
        key = " ".join(query.lower().split())
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            wait = self.last + GEOCODE_MIN_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            params = urllib.parse.urlencode({"q": query, "format": "jsonv2", "limit": 6})
            req = urllib.request.Request(f"{self.url}?{params}", headers={
                "User-Agent": GEOCODE_UA, "Accept": "application/json", "Accept-Language": "en"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
            except (OSError, ValueError) as err:  # URLError, timeouts and dropped connections are OSErrors
                raise LookupError(f"place lookup failed: {getattr(err, 'reason', err)}") from None
            finally:
                self.last = time.monotonic()
            places = []
            for item in raw if isinstance(raw, list) else []:
                try:
                    lat, lon = float(item["lat"]), float(item["lon"])
                except (KeyError, TypeError, ValueError):
                    continue
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    places.append({"name": str(item.get("display_name") or query)[:200],
                                   "latitude": round(lat, 5), "longitude": round(lon, 5)})
            self.cache[key] = places
            if len(self.cache) > 200:
                self.cache.popitem(last=False)
            return places


class Handler(BaseHTTPRequestHandler):
    server_version = "mpbridge-demo"
    bridge: tuple[str, str] = ("", "")
    geocoder: Geocoder | None = None
    ebay: market.Ebay | None = None
    photos: photos.PhotoReader | None = None
    allowed_hosts: set[str] = set()
    allowed_origins: set[str] = set()

    def log_message(self, fmt, *args):
        # Method, path and status only; job IDs are fine to log, keys never reach here.
        sys.stderr.write("%s\n" % (fmt % args))

    # ---- responses

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    # ---- checks

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.allowed_hosts

    def _api_ok(self) -> bool:
        if self.headers.get("X-MPBridge-Demo") != "1":
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in self.allowed_origins

    def _bridge_error(self, err: mpbridge.BridgeError) -> None:
        text = str(err)
        # The bridge's own rule errors (HTTP 400) are the user's to fix; anything else is upstream.
        self._json(400 if text.startswith("HTTP 400") else 502, {"error": text})

    # ---- routes

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._json(403, {"error": "unexpected Host header"})
        path, _, query = self.path.partition("?")
        if path in STATIC:
            name, ctype = STATIC[path]
            return self._send(200, (HERE / "static" / name).read_bytes(), ctype)
        if path == "/api/places":
            return self._places(query)
        match = JOB_PATH_RE.match(path)
        if not match:
            return self._json(404, {"error": "not found"})
        if not self._api_ok():
            return self._json(403, {"error": "forbidden"})
        try:
            job = mpbridge.api(*self.bridge, "GET", f"/v1/jobs/{match.group(1)}")
        except mpbridge.BridgeError as err:
            return self._bridge_error(err)
        if job.get("status") == "done" and isinstance(job.get("result"), dict):
            result = job["result"]
            mpbridge.add_numbers(result)
            mpbridge.add_products(result)
            if self.photos:
                # Photos are read in the background; the page asks again while any are pending.
                result["photos"] = self.photos.apply(result, wait=False)
                if result["photos"]["read"]:
                    mpbridge.add_products(result)
            market.add_market(result, self.ebay)
        self._json(200, job)

    def _places(self, query: str) -> None:
        if not self._api_ok():
            return self._json(403, {"error": "forbidden"})
        q = " ".join((urllib.parse.parse_qs(query).get("q") or [""])[0].split())
        if not 2 <= len(q) <= PLACE_QUERY_MAX:
            return self._json(400, {"error": f"type 2 to {PLACE_QUERY_MAX} characters"})
        try:
            places = self.geocoder.search(q)
        except LookupError as err:
            return self._json(502, {"error": str(err)})
        self._json(200, {"places": places})

    def _drain(self) -> None:
        """Read a small request body we're about to reject. Closing with it unread makes Windows
        reset the connection, and the client sees an abort instead of our answer."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= MAX_BODY:
            self.rfile.read(length)

    def do_POST(self) -> None:
        if not self._host_ok():
            self._drain()
            return self._json(403, {"error": "unexpected Host header"})
        if self.path != "/api/jobs":
            self._drain()
            return self._json(404, {"error": "not found"})
        if not self._api_ok():
            self._drain()
            return self._json(403, {"error": "forbidden"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(415, {"error": "send JSON"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            return self._json(400, {"error": f"body must be 1 to {MAX_BODY} bytes"})
        try:
            job = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "body isn't JSON"})
        if not isinstance(job, dict) or job.get("op") not in OPS:
            return self._json(400, {"error": "op must be search, listing_details or seller_info"})
        # The bridge checks every field itself; this server only forwards.
        try:
            created = mpbridge.api(*self.bridge, "POST", "/v1/jobs", job)
        except mpbridge.BridgeError as err:
            return self._bridge_error(err)
        self._json(200, {"id": created.get("id"), "status": created.get("status")})

    def do_PUT(self) -> None:
        self._json(405, {"error": "method not allowed"})

    do_DELETE = do_PATCH = do_PUT


class ExclusiveServer(ThreadingHTTPServer):
    """Fails when the port is taken. HTTPServer sets SO_REUSEADDR, which on Windows lets
    a second server bind a port another program is already listening on, so both get
    connections."""

    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows only
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(base: str, key: str, port: int = 8765, geocode_url: str = GEOCODE_URL,
                ebay: market.Ebay | None = None, reader: photos.PhotoReader | None = None) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1. Pass port 0 to pick a free one."""
    handler = type("BoundHandler", (Handler,), {"bridge": (base, key), "geocoder": Geocoder(geocode_url),
                                                "ebay": ebay, "photos": reader})
    server = ExclusiveServer(("127.0.0.1", port), handler)
    real = server.server_address[1]
    handler.allowed_hosts = {f"127.0.0.1:{real}", f"localhost:{real}"}
    handler.allowed_origins = {f"http://{h}" for h in handler.allowed_hosts}
    return server


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Local search page for mp-bridge.")
    p.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765)")
    p.add_argument("--config", help="config JSON file (default .mpbridge.json in the project folder, "
                                    "else ~/.mpbridge.json)")
    p.add_argument("--no-photos", action="store_true", help="don't read the text in listing photos")
    args = p.parse_args(argv)
    try:
        base, key = mpbridge.load_config(args.config)
    except mpbridge.BridgeError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    ebay = market.load_ebay(args.config)
    print("market prices: eBay and local listings" if ebay else
          "market prices: local listings only (add ebay_client_id and ebay_client_secret to use eBay)",
          file=sys.stderr)
    reader = None
    if not args.no_photos:
        reader = photos.PhotoReader(log=lambda msg: print(msg, file=sys.stderr))
        reader = reader if reader.available else None
    print("text in photos: read with PaddleOCR" if reader else
          "text in photos: not read (run with the Python that has PaddleOCR; see README)", file=sys.stderr)
    try:
        server = make_server(base, key, args.port, ebay=ebay, reader=reader)
    except OSError as err:
        print(f"error: can't listen on 127.0.0.1:{args.port} ({err.strerror or err}); "
              f"is something else using it? Try --port", file=sys.stderr)
        return 1
    print(f"mp-bridge demo: http://127.0.0.1:{server.server_address[1]}/  (Ctrl+C to stop)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
