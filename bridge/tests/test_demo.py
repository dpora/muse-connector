"""Tests for the local demo server (bridge/demo/server.py), run against the stand-in queue."""

from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "demo"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server as demo  # noqa: E402
from test_bridge import CLIENT_KEY, StandInQueue  # noqa: E402

API = {"X-MPBridge-Demo": "1"}


class StandInGeocoder:
    """Answers like Nominatim's /search, and records what it was asked."""

    def __init__(self):
        self.calls: list[dict] = []
        geo = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                geo.calls.append({"q": params.get("q", [""])[0], "ua": self.headers.get("User-Agent"),
                                  "format": params.get("format", [""])[0]})
                if geo.calls[-1]["q"] == "fail":
                    self.send_response(503)
                    self.end_headers()
                    return
                body = [] if geo.calls[-1]["q"] == "nowhere" else [
                    {"display_name": "Oakland, Alameda County, California, United States",
                     "lat": "37.8044557", "lon": "-122.271356"},
                    {"display_name": "Broken", "lat": "north", "lon": "0"},
                    {"display_name": "Out of range", "lat": "123", "lon": "0"},
                ]
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/search"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class DemoServer(unittest.TestCase):
    def setUp(self):
        self.queue = StandInQueue()
        self.geo = StandInGeocoder()
        demo.GEOCODE_MIN_GAP = 0  # the real gap is 1.1 s; tests don't need to wait
        self.server = demo.make_server(self.queue.url, CLIENT_KEY, port=0, geocode_url=self.geo.url)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.bodies: list[bytes] = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.queue.close()
        self.geo.close()
        for body in self.bodies:
            self.assertNotIn(CLIENT_KEY.encode(), body, "the client key must never reach the page")

    def request(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(headers or {})
        headers["Host"] = host or f"127.0.0.1:{self.port}"
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        self.bodies.append(raw)
        return resp, raw

    def post_job(self, job, headers=API):
        resp, raw = self.request("POST", "/api/jobs", job, headers)
        return resp.status, json.loads(raw)

    # ---- static files

    def test_serves_the_page_with_a_strict_policy(self):
        resp, raw = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"<form id=\"search\"", raw)
        csp = resp.getheader("Content-Security-Policy")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("img-src https://*.fbcdn.net", csp)
        for path in ("/app.js", "/style.css"):
            self.assertEqual(self.request("GET", path)[0].status, 200)
        self.assertEqual(self.request("GET", "/../server.py")[0].status, 404)

    # ---- protections

    def test_api_needs_the_demo_header(self):
        status, body = self.post_job({"op": "search", "query": ["bike"]}, headers={})
        self.assertEqual(status, 403)
        self.assertEqual(self.queue.jobs, {})

    def test_rejects_other_hosts_and_origins(self):
        resp, _ = self.request("GET", "/", host="attacker.example:80")
        self.assertEqual(resp.status, 403)
        status, _ = self.post_job({"op": "search", "query": ["bike"]},
                                  headers={**API, "Origin": "https://attacker.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.queue.jobs, {})

    def test_rejects_non_json_and_unknown_ops(self):
        resp, _ = self.request("POST", "/api/jobs", b"op=search", {**API, "Content-Type": "text/plain"})
        self.assertEqual(resp.status, 415)
        status, body = self.post_job({"op": "delete_listing", "listing_ids": ["1"]})
        self.assertEqual(status, 400)
        self.assertIn("op must be", body["error"])
        self.assertEqual(self.queue.jobs, {})

    def test_bridge_rule_errors_come_back_as_400(self):
        status, body = self.post_job({"op": "search", "query": ["bike"], "limit": 500})
        self.assertEqual(status, 400)
        self.assertIn("HTTP 400", body["error"])

    def test_bad_job_ids_are_not_forwarded(self):
        resp, _ = self.request("GET", "/api/jobs/not-a-uuid", headers=API)
        self.assertEqual(resp.status, 404)

    # ---- round trip

    def test_queues_and_reads_a_job_with_numbers_added(self):
        job = {"op": "search", "query": ["road bike"], "max_price": 400, "enrich": ["seller"]}
        status, created = self.post_job(job)
        self.assertEqual(status, 200)
        self.assertEqual(created["status"], "queued")
        stored = self.queue.jobs[created["id"]]
        self.assertEqual(stored["job"]["query"], ["road bike"])
        self.assertEqual(stored["job"]["max_price"], 400)

        resp, raw = self.request("GET", f"/api/jobs/{created['id']}", headers=API)
        self.assertEqual(json.loads(raw)["status"], "queued")

        stored.update(status="done", result={
            "data": [{"listing_id": "1", "title": "Trek", "price": "$1,250", "distance": "3 mi"}],
            "paging": {"cursors": {"after": "abc"}},
        })
        resp, raw = self.request("GET", f"/api/jobs/{created['id']}", headers=API)
        listing = json.loads(raw)["result"]["data"][0]
        self.assertEqual(listing["price_amount"], 1250.0)
        self.assertEqual(listing["distance_miles"], 3.0)

    # ---- place lookup

    def places(self, q, headers=API):
        resp, raw = self.request("GET", "/api/places?q=" + urllib.parse.quote(q), headers=headers)
        return resp.status, json.loads(raw)

    def test_place_lookup_returns_clean_matches_and_caches(self):
        status, body = self.places("Oakland, CA")
        self.assertEqual(status, 200)
        self.assertEqual(body["places"], [{"name": "Oakland, Alameda County, California, United States",
                                           "latitude": 37.80446, "longitude": -122.27136}])
        self.assertEqual(self.geo.calls[0]["q"], "Oakland, CA")
        self.assertEqual(self.geo.calls[0]["format"], "jsonv2")
        self.assertTrue(self.geo.calls[0]["ua"].startswith("mpbridge-demo/"))
        # The same place again, spaced and cased differently, comes from the cache.
        self.assertEqual(self.places("  oakland,   ca ")[1], body)
        self.assertEqual(len(self.geo.calls), 1)

    def test_place_lookup_rules(self):
        self.assertEqual(self.places("Oakland", headers={})[0], 403)
        self.assertEqual(self.places("O")[0], 400)
        self.assertEqual(self.places("x" * 121)[0], 400)
        self.assertEqual(self.geo.calls, [])
        self.assertEqual(self.places("nowhere"), (200, {"places": []}))
        status, body = self.places("fail")
        self.assertEqual(status, 502)
        self.assertIn("place lookup failed", body["error"])

    def test_unknown_job_is_an_upstream_error(self):
        resp, raw = self.request("GET", "/api/jobs/00000000-0000-4000-8000-000000000000", headers=API)
        self.assertEqual(resp.status, 502)
        self.assertIn("404", json.loads(raw)["error"])


if __name__ == "__main__":
    unittest.main()
