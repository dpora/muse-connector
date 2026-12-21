"""Tests for the setup wizard (bridge/setup/wizard.py), with wrangler, the Worker
and the client replaced by fakes. Nothing here touches Cloudflare or Muse."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BRIDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BRIDGE / "setup"))

import wizard  # noqa: E402

DB_ID = "11111111-2222-3333-4444-555555555555"
URL = "https://mp-bridge.someone.workers.dev"


def make_repo() -> Path:
    """A throwaway copy of the files the wizard reads and writes."""
    root = Path(tempfile.mkdtemp(prefix="mpbridge-setup-"))
    for rel in ("bridge/muse/poll-hook.sh", "bridge/muse/SETUP.md", "bridge/muse/run_job.py",
                "bridge/worker/wrangler.toml", "bridge/worker/schema.sql"):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(BRIDGE.parent / rel, dest)
    (root / "bridge/worker/node_modules/wrangler").mkdir(parents=True)
    return root


class FakeWrangler:
    """Answers the commands the wizard runs, and records them."""

    def __init__(self, logged_in=False, existing_db=None, deploy_url=URL, client_result=None):
        self.logged_in = logged_in
        self.existing_db = existing_db
        self.deploy_url = deploy_url
        self.client_result = client_result or (0, 'job x: done\n{"data": [{"id": 1}, {"id": 2}, {"id": 3}]}')
        self.calls: list[list[str]] = []
        self.secrets: dict | None = None

    def __call__(self, argv, cwd, *, capture=False, stdin=None):
        if argv[0] == sys.executable:
            self.calls.append(["client", *argv[2:]])
            return self.client_result
        args = argv[2:]  # drop node and wrangler.js
        self.calls.append(args)
        if args[0] == "whoami":
            return (0, "{}") if self.logged_in else (1, "not authenticated")
        if args[0] == "login":
            self.logged_in = True
            return 0, ""
        if args[:2] == ["d1", "list"]:
            rows = [{"name": "mp-bridge", "uuid": self.existing_db}] if self.existing_db else []
            return 0, "some banner\n" + json.dumps(rows)
        if args[:2] == ["d1", "create"]:
            return 0, f'[[d1_databases]]\nbinding = "DB"\ndatabase_name = "mp-bridge"\ndatabase_id = "{DB_ID}"\n'
        if args[:2] == ["d1", "execute"]:
            return 0, "executed"
        if args[0] == "deploy":
            if self.deploy_url:
                return 0, f"Uploaded mp-bridge\nDeployed mp-bridge triggers\n  {self.deploy_url}\n"
            return 0, "Uploaded mp-bridge"
        if args[:2] == ["secret", "bulk"]:
            self.secrets = json.loads(stdin)
            return 0, "Finished processing secrets"
        raise AssertionError(f"unexpected command {argv}")


class FakeWorker:
    def __init__(self, poll_answers=None):
        self.poll_answers = list(poll_answers or [(200, '{"job_id":null}')])
        self.requests: list[tuple[str, dict | None]] = []

    def __call__(self, url, headers=None):
        self.requests.append((url, headers))
        if "/v1/poll/" in url:
            answer = self.poll_answers.pop(0) if len(self.poll_answers) > 1 else self.poll_answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return 404, '{"error":"not found"}'


class Wizard(wizard.Wizard):
    """The wizard with quiet output, scripted answers and no real waiting."""

    def __init__(self, root, answers=(), **kw):
        self.output: list[str] = []
        self.answers = list(answers)
        kw.setdefault("run", FakeWrangler())
        kw.setdefault("get", FakeWorker())
        self.ebay_checks: list[tuple[str, str]] = []
        kw.setdefault("check_ebay", lambda i, s: self.ebay_checks.append((i, s)))
        super().__init__(root, ask=self._ask, say=self.output.append, sleep=lambda s: None,
                         open_folder=lambda p: None, **kw)

    def _ask(self, prompt):
        self.output.append(prompt)
        return self.answers.pop(0) if self.answers else ""

    @property
    def text(self):
        return "\n".join(self.output)


def which(name):
    return f"/usr/bin/{name}"


@mock.patch.object(wizard.shutil, "which", which)
class WizardFlowTest(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.addCleanup(shutil.rmtree, self.root, True)

    def state(self):
        return json.loads((self.root / "mpbridge-muse/setup-state.json").read_text(encoding="utf-8"))

    def test_full_wrangler_setup(self):
        (self.root / ".mpbridge.json").write_text('{"ebay_client_id": "keep-me"}', encoding="utf-8")
        fake = FakeWrangler()
        worker = FakeWorker()
        w = Wizard(self.root, run=fake, get=worker)
        self.assertEqual(w.main(), 0, w.text)

        state = self.state()
        self.assertEqual(state["done"], [key for key, _ in wizard.STEPS])
        keys = state["secrets"]
        self.assertEqual(set(keys), set(wizard.SECRET_NAMES))
        self.assertEqual(len(set(keys.values())), 3)
        self.assertTrue(all(len(v) >= 32 for v in keys.values()))

        # Logged in, made the database, deployed, then stored exactly these secrets.
        commands = [c[:2] for c in fake.calls]
        self.assertIn(["login"], commands)
        self.assertIn(["d1", "create"], commands)
        self.assertLess(commands.index(["deploy"]), commands.index(["secret", "bulk"]))
        self.assertEqual(fake.secrets, keys)
        self.assertIn(f'database_id = "{DB_ID}"', (self.root / "bridge/worker/wrangler.toml").read_text())

        # Checked the poll URL with the token, and the client key is accepted.
        self.assertEqual(worker.requests[0][0], f"{URL}/v1/poll/{keys['POLL_TOKEN']}")
        self.assertEqual(worker.requests[1][1], {"Authorization": f"Bearer {keys['CLIENT_KEY']}"})

        # Muse's files are filled in, with LF line endings for bash.
        private = self.root / "mpbridge-muse"
        hook = (private / "poll-hook.sh").read_bytes().decode()
        self.assertIn(f"POLL_URL='{URL}/v1/poll/{keys['POLL_TOKEN']}'", hook)
        self.assertNotIn("\r\n", hook)
        setup_md = (private / "SETUP.md").read_text(encoding="utf-8")
        self.assertIn(URL, setup_md)
        self.assertNotIn("YOUR-SUBDOMAIN", setup_md)
        self.assertEqual((private / "agent-key.txt").read_text().strip(), keys["AGENT_KEY"])
        self.assertEqual((private / "run_job.py").read_text(encoding="utf-8"),
                         (self.root / "bridge/muse/run_job.py").read_text(encoding="utf-8"))
        # Muse never gets the client key.
        for name in ("poll-hook.sh", "SETUP.md", "run_job.py"):
            self.assertNotIn(keys["CLIENT_KEY"], (private / name).read_text(encoding="utf-8"))
            self.assertNotIn(keys["AGENT_KEY"], (private / name).read_text(encoding="utf-8"))

        # Client config keeps what was there and adds the bridge.
        cfg = json.loads((self.root / ".mpbridge.json").read_text())
        self.assertEqual(cfg, {"ebay_client_id": "keep-me", "url": URL, "client_key": keys["CLIENT_KEY"]})

        self.assertEqual(fake.calls[-1][0], "client")
        self.assertIn("sent back 3 listings", w.text)

    def test_reuses_existing_database_and_skips_login(self):
        fake = FakeWrangler(logged_in=True, existing_db=DB_ID)
        w = Wizard(self.root, run=fake)
        self.assertEqual(w.main(), 0, w.text)
        commands = [c[:2] for c in fake.calls]
        self.assertNotIn(["login"], commands)
        self.assertNotIn(["d1", "create"], commands)
        self.assertIn(f'database_id = "{DB_ID}"', (self.root / "bridge/worker/wrangler.toml").read_text())

    def test_asks_for_url_when_deploy_does_not_print_it(self):
        w = Wizard(self.root, run=FakeWrangler(deploy_url=None), answers=[URL + "/", "", ""])
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual(self.state()["url"], URL)

    def test_stops_and_resumes_with_same_keys(self):
        w = Wizard(self.root, get=FakeWorker([(404, "not found")]))
        self.assertEqual(w.main(), 1)
        self.assertIn("doesn't know this POLL_TOKEN", w.text)
        first = self.state()
        self.assertEqual(first["done"], ["secrets", "worker"])

        fake = FakeWrangler()
        w = Wizard(self.root, run=fake)
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual(self.state()["secrets"], first["secrets"])
        self.assertEqual([c for c in fake.calls if c[0] != "client"], [])  # worker step not redone

    def test_waits_for_new_address_to_resolve(self):
        worker = FakeWorker([OSError("getaddrinfo failed"), (522, ""), (200, '{"job_id":null}')])
        w = Wizard(self.root, get=worker)
        self.assertEqual(w.main(), 0, w.text)
        self.assertIn("Waiting for the Worker", w.text)

    def test_missing_secret_is_explained(self):
        w = Wizard(self.root, get=FakeWorker([(500, '{"error":"server is not configured"}')]), check_timeout=0)
        self.assertEqual(w.main(), 1)
        self.assertIn("secret is missing", w.text)

    def test_test_search_still_queued(self):
        w = Wizard(self.root, run=FakeWrangler(client_result=(3, "job x: queued")))
        self.assertEqual(w.main(), 1)
        self.assertIn("mp-bridge-poll hook", w.text)
        self.assertNotIn("test", self.state()["done"])

    def test_existing_setup_is_left_alone_unless_confirmed(self):
        cfg = '{"url": "https://mp-bridge.old.workers.dev", "client_key": "old"}'
        (self.root / ".mpbridge.json").write_text(cfg, encoding="utf-8")
        w = Wizard(self.root, answers=[""])
        self.assertEqual(w.main(), 1)
        self.assertIn("already have a bridge", w.text)
        self.assertFalse((self.root / "mpbridge-muse").exists())
        self.assertEqual((self.root / ".mpbridge.json").read_text(), cfg)

    def test_dashboard_mode(self):
        fake = FakeWrangler()
        w = Wizard(self.root, run=fake, dashboard=True, answers=["", URL, "", ""])
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual([c[0] for c in fake.calls], ["client"])  # no wrangler
        keys = self.state()["secrets"]
        self.assertIn(keys["POLL_TOKEN"], w.text)  # shown so the user can enter it
        self.assertEqual(self.state()["url"], URL)

    def test_no_node_suggests_dashboard(self):
        with mock.patch.object(wizard.shutil, "which", lambda name: None):
            w = Wizard(self.root)
            self.assertEqual(w.main(), 1)
        self.assertIn("--dashboard", w.text)

    def test_restart_makes_new_keys(self):
        self.assertEqual(Wizard(self.root).main(), 0)
        old = self.state()["secrets"]
        w = Wizard(self.root, answers=["y"])
        self.assertEqual(w.main(restart=True), 0, w.text)
        self.assertNotEqual(self.state()["secrets"], old)
        self.assertTrue(list((self.root / "mpbridge-muse").glob("setup-state.*.json")))
        self.assertTrue((self.root / "mpbridge-muse/poll-hook.sh.bak").is_file())


@mock.patch.object(wizard.shutil, "which", which)
class EbayStepTest(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.addCleanup(shutil.rmtree, self.root, True)

    def config(self):
        return json.loads((self.root / ".mpbridge.json").read_text(encoding="utf-8"))

    def test_skipped_by_default(self):
        w = Wizard(self.root)
        self.assertEqual(w.main(), 0, w.text)
        self.assertNotIn("ebay_client_id", self.config())
        self.assertIn("wizard.py --ebay", w.text)
        self.assertEqual(w.ebay_checks, [])

    def test_added_during_setup(self):
        # Prompts in order: add eBay? / App ID / Cert ID / Muse done.
        w = Wizard(self.root, answers=["y", " APP-ID ", "CERT-ID", ""])
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual(w.ebay_checks, [("APP-ID", "CERT-ID")])
        cfg = self.config()
        self.assertEqual((cfg["ebay_client_id"], cfg["ebay_client_secret"]), ("APP-ID", "CERT-ID"))
        self.assertIn("client_key", cfg)
        self.assertIn("ebay", json.loads((self.root / "mpbridge-muse/setup-state.json").read_text())["done"])

    def test_rejected_keys_ask_again_and_are_not_saved(self):
        tries = []

        def check(i, s):
            tries.append((i, s))
            if s == "WRONG":
                raise wizard.SetupError("eBay HTTP 401: invalid_client")

        w = Wizard(self.root, check_ebay=check, answers=["y", "APP-ID", "WRONG", "APP-ID", "RIGHT", ""])
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual(tries, [("APP-ID", "WRONG"), ("APP-ID", "RIGHT")])
        self.assertIn("invalid_client", w.text)
        self.assertEqual(self.config()["ebay_client_secret"], "RIGHT")

    def test_giving_up_after_rejection_saves_nothing(self):
        def check(i, s):
            raise wizard.SetupError("eBay HTTP 401")

        w = Wizard(self.root, check_ebay=check, answers=["y", "APP-ID", "WRONG", "", ""])
        self.assertEqual(w.main(), 0, w.text)
        self.assertNotIn("ebay_client_id", self.config())

    def test_existing_keys_are_kept_without_asking(self):
        (self.root / ".mpbridge.json").write_text('{"ebay_client_id": "A", "ebay_client_secret": "B"}')
        w = Wizard(self.root)
        self.assertEqual(w.main(), 0, w.text)
        self.assertEqual((self.config()["ebay_client_id"], self.config()["ebay_client_secret"]), ("A", "B"))
        self.assertIn("keeping them", w.text)
        self.assertEqual(w.ebay_checks, [])

    def test_ebay_only_adds_keys_to_an_existing_setup(self):
        cfg = {"url": "https://mp-bridge.old.workers.dev", "client_key": "old"}
        (self.root / ".mpbridge.json").write_text(json.dumps(cfg))
        w = Wizard(self.root, answers=["APP-ID", "CERT-ID"])
        self.assertEqual(w.main(ebay_only=True), 0, w.text)
        self.assertEqual(self.config(), {**cfg, "ebay_client_id": "APP-ID", "ebay_client_secret": "CERT-ID"})
        self.assertNotIn("already have a bridge", w.text)  # no setup guard, no other steps
        self.assertFalse((self.root / "mpbridge-muse").exists())

    def test_ebay_only_replaces_keys_only_when_confirmed(self):
        (self.root / ".mpbridge.json").write_text('{"ebay_client_id": "A", "ebay_client_secret": "B"}')
        w = Wizard(self.root, answers=[""])
        self.assertEqual(w.main(ebay_only=True), 0)
        self.assertEqual(self.config()["ebay_client_id"], "A")
        w = Wizard(self.root, answers=["y", "C", "D"])
        self.assertEqual(w.main(ebay_only=True), 0, w.text)
        self.assertEqual((self.config()["ebay_client_id"], self.config()["ebay_client_secret"]), ("C", "D"))

    def test_check_ebay_keys_turns_ebay_errors_into_setup_errors(self):
        sys.path.insert(0, str(BRIDGE / "client"))
        import market

        with mock.patch.object(market.Ebay, "_bearer", side_effect=market.MarketError("eBay HTTP 401: nope")):
            with self.assertRaisesRegex(wizard.SetupError, "401"):
                wizard.check_ebay_keys("A", "B")
        with mock.patch.object(market.Ebay, "_bearer", return_value="token"):
            wizard.check_ebay_keys("A", "B")


class HelperTest(unittest.TestCase):
    def test_templates_have_what_the_wizard_fills_in(self):
        hook = (BRIDGE / "muse/poll-hook.sh").read_text(encoding="utf-8")
        self.assertIn("POLL_URL='https://x/v1/poll/t'", wizard.fill_poll_hook(hook, "https://x/v1/poll/t"))
        setup_md = (BRIDGE / "muse/SETUP.md").read_text(encoding="utf-8")
        self.assertNotIn("YOUR-SUBDOMAIN", wizard.fill_setup_message(setup_md, URL))
        toml = (BRIDGE / "worker/wrangler.toml").read_text(encoding="utf-8")
        self.assertIn(f'database_id = "{DB_ID}"', wizard.set_database_id(toml, DB_ID))

    def test_find_database(self):
        self.assertEqual(wizard.find_database('[{"name":"other","uuid":"a"},{"name":"mp-bridge","uuid":"b"}]'), "b")
        self.assertIsNone(wizard.find_database("[]"))
        self.assertIsNone(wizard.find_database("not json"))

    def test_find_workers_url(self):
        out = "Deployed\n  https://mp-bridge.me.workers.dev\n  schedule: */5 * * * *"
        self.assertEqual(wizard.find_workers_url(out), "https://mp-bridge.me.workers.dev")
        self.assertIsNone(wizard.find_workers_url("https://other.me.workers.dev"))

    def test_normalize_url(self):
        self.assertEqual(wizard.normalize_url(" https://mp-bridge.me.workers.dev/ "), "https://mp-bridge.me.workers.dev")
        for bad in ("http://mp-bridge.me.workers.dev", "mp-bridge.me.workers.dev", "https://x/y'z"):
            with self.assertRaises(wizard.SetupError):
                wizard.normalize_url(bad)


if __name__ == "__main__":
    unittest.main()
