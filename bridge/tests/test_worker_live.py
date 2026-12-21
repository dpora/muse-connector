"""Live tests against the real Worker code running under `wrangler dev`.

Skipped unless MPBRIDGE_LIVE_URL is set. Start the Worker first, from bridge/worker:

    npx wrangler dev --local --port 8787 --test-scheduled \
        --var OFFER_COOLDOWN_SECS:2 --var LEASE_SECS:3 --var QUEUE_TTL_SECS:8 --var MAX_ATTEMPTS:2

then run, from the repo root:

    $env:MPBRIDGE_LIVE_URL = "http://127.0.0.1:8787"
    python -m unittest bridge.tests.test_worker_live -v      (or discover -s bridge/tests)

Keys are read from bridge/worker/.dev.vars. The test empties the local jobs
table first, so never point it at a deployed Worker.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "muse"))
sys.path.insert(0, str(ROOT / "client"))

import mpbridge  # noqa: E402
import run_job  # noqa: E402

LIVE_URL = os.environ.get("MPBRIDGE_LIVE_URL", "").rstrip("/")

FAKE_CLI = textwrap.dedent(
    """
    import json, sys
    args = sys.argv[1:]
    if "--query=boom" in args:
        print(json.dumps({"error": "rate limited"})); sys.exit(4)
    out = next((a.split("=", 1)[1] for a in args if a.startswith("--out=")), None)
    result = {"data": [{"listing_id": "111", "title": "Bike", "price": 120}], "paging": {"cursors": {"after": "p2"}}}
    open(out, "w").write(json.dumps(result)) if out else print(json.dumps(result))
    """
)


def dev_vars() -> dict:
    values = {}
    for line in (ROOT / "worker" / ".dev.vars").read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    return values


@unittest.skipUnless(LIVE_URL.startswith("http://127.0.0.1"), "set MPBRIDGE_LIVE_URL to a local wrangler dev URL")
class LiveWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        v = dev_vars()
        cls.client_key, cls.agent_key, cls.poll_token = v["CLIENT_KEY"], v["AGENT_KEY"], v["POLL_TOKEN"]
        npx = shutil.which("npx") or shutil.which("npx.cmd")
        subprocess.run(
            [npx, "wrangler", "d1", "execute", "mp-bridge", "--local", "--command", "DELETE FROM jobs"],
            cwd=ROOT / "worker", check=True, capture_output=True,
        )
        cls.tmp = tempfile.TemporaryDirectory()
        fake = Path(cls.tmp.name) / "fake_cli.py"
        fake.write_text(FAKE_CLI)
        cls.old_cli = run_job.FACEBOOK_CLI
        run_job.FACEBOOK_CLI = [sys.executable, str(fake)]
        cls.cfg = Path(cls.tmp.name) / "cfg.json"
        cls.cfg.write_text(json.dumps({"url": LIVE_URL, "client_key": cls.client_key}))

    @classmethod
    def tearDownClass(cls):
        run_job.FACEBOOK_CLI = cls.old_cli
        cls.tmp.cleanup()

    # ------------------------------------------------------------ helpers

    def req(self, method, path, key=None, body=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        r = urllib.request.Request(LIVE_URL + path, data=data, method=method)
        if key:
            r.add_header("Authorization", f"Bearer {key}")
        if data is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"{}")

    def poll(self):
        status, body = self.req("GET", f"/v1/poll/{self.poll_token}")
        self.assertEqual(status, 200)
        return body["job_id"]

    def create(self, job):
        status, body = self.req("POST", "/v1/jobs", self.client_key, job)
        self.assertEqual(status, 201, body)
        return body["id"]

    def get(self, job_id):
        return self.req("GET", f"/v1/jobs/{job_id}", self.client_key)[1]

    def cron(self):
        with urllib.request.urlopen(LIVE_URL + "/__scheduled?cron=*/5+*+*+*+*", timeout=15) as resp:
            self.assertEqual(resp.status, 200)

    def client(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mpbridge.main(["--config", str(self.cfg), *argv])
        return code, out.getvalue(), err.getvalue()

    def agent(self, job_id):
        out = io.StringIO()
        os.environ["MPBRIDGE_AGENT_KEY"] = self.agent_key
        try:
            with redirect_stdout(out):
                code = run_job.main(["--job-id", job_id, "--base-url", LIVE_URL])
        finally:
            del os.environ["MPBRIDGE_AGENT_KEY"]
        return code, json.loads(out.getvalue())

    # ------------------------------------------------------------ the scenario
    # One ordered scenario, because every step shares the one local queue.

    def test_scenario(self):
        with self.subTest("routing and auth"):
            self.assertEqual(self.req("GET", "/v1/poll/wrong-token")[0], 404)
            self.assertIsNone(self.poll())
            self.assertEqual(self.req("GET", "/nope")[0], 404)
            self.assertEqual(self.req("POST", "/v1/jobs", None, {"op": "search", "query": "x"})[0], 401)
            self.assertEqual(self.req("POST", "/v1/jobs", self.agent_key, {"op": "search", "query": "x"})[0], 401)
            self.assertEqual(self.req("GET", "/v1/jobs/not-a-uuid", self.client_key)[0], 404)

        with self.subTest("job rules"):
            for job, expect in [
                ({"op": "post_create", "text": "hi"}, "op must be"),
                ({"op": "search", "query": "bike", "note": "x"}, "unknown field: note"),
                ({"op": "search", "query": "bike", "min_price": 9, "max_price": 1}, "min_price is above max_price"),
                ({"op": "search", "query": "bike", "radius_miles": 5}, "a radius needs latitude and longitude"),
                ({"op": "search", "query": "bike\nnew line"}, "control characters"),
                ({"op": "listing_details", "listing_ids": ["abc"]}, "invalid entry"),
                ({"op": "search", "query": "bike", "enrich": ["messages"]}, "enrich has an invalid entry"),
            ]:
                status, body = self.req("POST", "/v1/jobs", self.client_key, job)
                self.assertEqual((status, expect in body["error"]), (400, True), body)
            self.assertEqual(self.req("POST", "/v1/jobs", self.client_key, raw=b"{not json")[0], 400)
            big = json.dumps({"op": "search", "query": "x" * 20000}).encode()
            self.assertEqual(self.req("POST", "/v1/jobs", self.client_key, raw=big)[0], 413)

        with self.subTest("full round trip with client and run_job.py"):
            code, out, _ = self.client("search", "road bike", "bicycle", "--lat", "37.77", "--lng", "-122.42",
                                       "--radius-miles", "15", "--max-price", "400", "--no-wait")
            self.assertEqual(code, 0)
            job_id = out.strip()
            job = self.get(job_id)
            self.assertEqual(job["status"], "queued")
            self.assertEqual(job["job"]["query"], ["road bike", "bicycle"])
            self.assertEqual(job["job"]["enrich"], ["seller", "details"])
            self.assertEqual(self.poll(), job_id)
            self.assertIsNone(self.poll(), "offered again inside the cooldown")
            self.assertEqual(self.req("POST", f"/v1/agent/jobs/{job_id}/claim", self.client_key)[0], 401)
            code, summary = self.agent(job_id)
            self.assertEqual((code, summary["status"], summary["count"]), (0, "done", 1), summary)
            code, out, _ = self.client("get", job_id)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["paging"]["cursors"]["after"], "p2")
            status, body = self.req("POST", f"/v1/agent/jobs/{job_id}/result", self.agent_key, {"ok": True, "data": 1})
            self.assertEqual((status, body["error"]), (409, "job is done"))
            time.sleep(2.5)
            self.assertIsNone(self.poll(), "a finished job was offered again")

        with self.subTest("facebook-cli failure is reported"):
            _, out, _ = self.client("search", "boom", "--no-wait")
            job_id = out.strip()
            code, summary = self.agent(job_id)
            self.assertEqual((code, summary["status"]), (0, "failed"))
            code, _, err = self.client("get", job_id)
            self.assertEqual(code, 2)
            self.assertIn("rate limited", err)

        with self.subTest("an abandoned claim is offered again, then fails"):
            job_id = self.create({"op": "seller_info", "listing_ids": ["123"]})
            status, body = self.req("POST", f"/v1/agent/jobs/{job_id}/claim", self.agent_key)
            self.assertEqual((status, body["attempt"]), (200, 1))
            self.assertEqual(self.req("POST", f"/v1/agent/jobs/{job_id}/claim", self.agent_key)[1]["error"], "job is running")
            time.sleep(4)  # lease is 3s
            self.assertEqual(self.poll(), job_id)
            status, body = self.req("POST", f"/v1/agent/jobs/{job_id}/claim", self.agent_key)
            self.assertEqual((status, body["attempt"]), (200, 2))
            time.sleep(4)
            self.assertIsNone(self.poll(), "offered after MAX_ATTEMPTS")
            self.cron()
            job = self.get(job_id)
            self.assertEqual((job["status"], job["error"]), ("failed", "no result after 2 attempt(s)"))

        with self.subTest("a job nobody picks up expires"):
            job_id = self.create({"op": "search", "query": "lamp"})
            time.sleep(9)  # queue TTL is 8s
            self.cron()
            job = self.get(job_id)
            self.assertEqual(job["status"], "expired")
            self.assertIsNone(self.poll())

        with self.subTest("active job limit"):
            ids = [self.create({"op": "search", "query": f"chair {i}"}) for i in range(5)]
            status, body = self.req("POST", "/v1/jobs", self.client_key, {"op": "search", "query": "one too many"})
            self.assertEqual((status, body["error"]), (429, "too many jobs already waiting"))
            self.assertEqual(self.poll(), ids[0], "oldest job first")


if __name__ == "__main__":
    unittest.main()
