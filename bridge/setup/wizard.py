#!/usr/bin/env python3
"""Set up mp-bridge from a fresh copy of the repo, step by step.

    python bridge/setup/wizard.py              # deploy with wrangler (needs a recent Node.js LTS)
    python bridge/setup/wizard.py --dashboard  # you deploy in the Cloudflare dashboard

It makes the three secrets, deploys the Worker and its D1 database, checks the
Worker answers, fills in the files Muse needs, writes your client config,
and runs a test search. It
stops for the parts only you can do: logging in to Cloudflare, and sending
Muse its setup message.

Progress is saved in mpbridge-muse/setup-state.json (git-ignored, and it holds
your keys), so running it again picks up where it stopped. --restart starts
over with new keys.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
SECRET_NAMES = ("CLIENT_KEY", "AGENT_KEY", "POLL_TOKEN")
DB_NAME = "mp-bridge"
USER_AGENT = "mpbridge-setup/1.0"  # Cloudflare refuses urllib's default (error 1010)
TEMPLATE_HOST = "https://mp-bridge.YOUR-SUBDOMAIN.workers.dev"
POLL_LINE_RE = re.compile(r"^POLL_URL='[^']*'$", re.M)
DB_ID_RE = re.compile(r'^(database_id\s*=\s*)"[^"]*"', re.M)
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
NODE_PACKAGE_RE = re.compile(r"\bOpenJS\.NodeJS(?:\.[A-Za-z0-9]+)?\b")
WORKERS_URL_RE =re.compile(r"https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev")

STEPS = [
    ("secrets", "Make the three secrets"),
    ("worker", "Deploy the Worker"),
    ("check", "Check the Worker answers"),
    ("muse_files", "Fill in the files for Muse"),
    ("config", "Write your client config"),
    ("muse", "Set up Muse"),
    ("test", "Run a test search"),
]


class SetupError(Exception):
    pass


def http_get(url: str, headers: dict | None = None) -> tuple[int, str]:
    """GET a URL; returns (status, body). Raises OSError when it can't connect."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


def run_command(argv: list[str], cwd: Path, *, capture: bool = False, stdin: str | None = None) -> tuple[int, str]:
    """Run a command. With capture, its output is returned (and echoed); otherwise
    it talks to the terminal directly, so prompts such as wrangler login work."""
    env = {**os.environ, "WRANGLER_HIDE_BANNER": "true"}
    if not capture and stdin is None:
        return subprocess.run(argv, cwd=cwd, env=env).returncode, ""
    proc = subprocess.run(argv, cwd=cwd, env=env, input=stdin, text=True, encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return proc.returncode, proc.stdout


def set_database_id(toml: str, database_id: str) -> str:
    new, count = DB_ID_RE.subn(lambda m: f'{m.group(1)}"{database_id}"', toml)
    if count != 1:
        raise SetupError("couldn't find the database_id line in wrangler.toml")
    return new


def fill_poll_hook(template: str, poll_url: str) -> str:
    new, count = POLL_LINE_RE.subn(lambda _: f"POLL_URL='{poll_url}'", template)
    if count != 1:
        raise SetupError("couldn't find the POLL_URL line in bridge/muse/poll-hook.sh")
    return new


def fill_setup_message(template: str, url: str) -> str:
    if TEMPLATE_HOST not in template:
        raise SetupError(f"couldn't find {TEMPLATE_HOST} in bridge/muse/SETUP.md")
    return template.replace(TEMPLATE_HOST, url)


def parse_min_version(text: str) -> tuple[int, int, int] | None:
    """The first x.y.z in text, e.g. 'v22.13.0' or '>=22.19.0' (missing parts count as 0)."""
    m = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", text)
    return tuple(int(p or 0) for p in m.groups()) if m else None


def find_database(listing: str) -> str | None:
    """The mp-bridge database's ID from `wrangler d1 list --json` output."""
    start = listing.find("[")
    try:
        rows = json.loads(listing[start:]) if start >= 0 else []
    except ValueError:
        return None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("name") == DB_NAME:
            return row.get("uuid") or row.get("database_id")
    return None


def find_workers_url(output: str) -> str | None:
    urls = [u for u in WORKERS_URL_RE.findall(output) if u.startswith("https://mp-bridge.")]
    return urls[-1] if urls else None


def normalize_url(text: str) -> str:
    url = text.strip().rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+", url):
        raise SetupError("that doesn't look like a Worker address, such as https://mp-bridge.you.workers.dev")
    return url


class Wizard:
    def __init__(self, root: Path = ROOT, *, dashboard: bool = False,
                 run: Callable[..., tuple[int, str]] = run_command,
                 get: Callable[..., tuple[int, str]] = http_get,
                 ask: Callable[[str], str] = input,
                 say: Callable[[str], None] = print,
                 sleep: Callable[[float], None] = time.sleep,
                 open_folder: Callable[[Path], None] | None = None,
                 check_timeout: float = 300):
        self.root = root
        self.dashboard = dashboard
        self.run, self.get, self.ask, self.say, self.sleep = run, get, ask, say, sleep
        self.open_folder = open_folder or _open_folder
        self.check_timeout = check_timeout
        self.private = root / "mpbridge-muse"
        self.state_path = self.private / "setup-state.json"
        self.worker = root / "bridge" / "worker"
        self.config_path = root / ".mpbridge.json"
        self.state: dict = {}

    # ------------------------------------------------------------ plumbing

    def load(self, restart: bool) -> None:
        if restart and self.state_path.is_file():
            backup = self.state_path.with_name(f"setup-state.{int(time.time())}.json")
            self.state_path.rename(backup)
            self.say(f"Started over. The old progress and keys are in {backup.relative_to(self.root)}.")
        if self.state_path.is_file():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        else:
            self.state = {"done": []}

    def save(self) -> None:
        self.private.mkdir(exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

    def confirm(self, question: str, default: bool = True) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        answer = self.ask(f"{question} {hint} ").strip().lower()
        return default if not answer else answer in ("y", "yes")

    def pause(self, text: str = "Press Enter when that's done (Ctrl+C to stop; run this again to resume).") -> None:
        self.ask(text + " ")

    def wrangler(self, *args: str, capture: bool = False, stdin: str | None = None,
                 echo: bool = True) -> tuple[int, str]:
        script = self.worker / "node_modules" / "wrangler" / "bin" / "wrangler.js"
        code, out = self.run([self.node, str(script), *args], self.worker, capture=capture, stdin=stdin)
        if capture and echo and out.strip():
            self.say(_indent(out))
        return code, out

    def write_private(self, name: str, text: str) -> Path:
        """Write a file in mpbridge-muse/, keeping a .bak of a different older copy."""
        path = self.private / name
        self.private.mkdir(exist_ok=True)
        if path.is_file() and path.read_text(encoding="utf-8") != text:
            path.replace(path.with_name(path.name + ".bak"))
        with open(path, "w", encoding="utf-8", newline="\n") as f:  # LF: the hook runs under bash
            f.write(text)
        return path

    # ------------------------------------------------------------ main flow

    def main(self, restart: bool = False) -> int:
        self.load(restart)
        if not self.state["done"] and not self.guard_existing_setup():
            return 1
        self.say("mp-bridge setup. Each finished step is saved, so you can stop and come back.\n")
        for number, (key, title) in enumerate(STEPS, 1):
            if key in self.state["done"]:
                self.say(f"[{number}/{len(STEPS)}] {title}: done")
                continue
            self.say(f"\n[{number}/{len(STEPS)}] {title}")
            try:
                getattr(self, f"step_{key}")()
            except SetupError as err:
                self.say(f"\nStopped: {err}\nFix that and run this again; it resumes here.")
                return 1
            self.state["done"].append(key)
            self.save()
        self.say("\nAll set. Search with:\n  python bridge/client/mpbridge.py search \"road bike\" --limit 5\n"
                 "For a search page covering Marketplace and Craigslist, with eBay price comparison,\n"
                 "set up listing-scout next to this folder.")
        self.say("\nSave the three keys in mpbridge-muse/setup-state.json to a password manager; "
                 "that folder is git-ignored but is the only copy on this computer.")
        return 0

    def guard_existing_setup(self) -> bool:
        if not self.config_path.is_file():
            return True
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return True
        if not (cfg.get("url") and cfg.get("client_key")):
            return True
        self.say(f"You already have a bridge set up: {cfg['url']} (in .mpbridge.json).\n"
                 "Setting up again makes new keys. Your Worker would get them, and Muse's hook would stop\n"
                 "working until you redo the Muse step.")
        return self.confirm("Set it up again anyway?", default=False)

    # ------------------------------------------------------------ steps

    def step_secrets(self) -> None:
        if not self.state.get("secrets"):
            self.state["secrets"] = {name: secrets.token_urlsafe(32) for name in SECRET_NAMES}
            self.save()
        self.say("Made CLIENT_KEY (your scripts), AGENT_KEY (Muse) and POLL_TOKEN (the hook's URL).\n"
                 "They're saved in mpbridge-muse/setup-state.json, which git ignores.")

    def step_worker(self) -> None:
        if self.dashboard:
            self.worker_by_dashboard()
        else:
            self.worker_by_wrangler()

    def worker_by_wrangler(self) -> None:
        self.node = shutil.which("node")
        npm = shutil.which("npm")
        if not self.node or not npm:
            raise SetupError("Node.js isn't installed (or not on PATH). Install the current Node.js LTS from "
                             "https://nodejs.org, or run this with --dashboard to deploy in the Cloudflare "
                             "dashboard instead.")
        if not (self.worker / "node_modules" / "wrangler").is_dir():
            self.say("Installing wrangler (Cloudflare's command-line tool)...")
            if self.run([npm, "install"], self.worker)[0] != 0:
                raise SetupError("npm install failed in bridge/worker")
        self.check_node_version()

        if self.wrangler("whoami", "--json", capture=True, echo=False)[0] != 0:
            self.say("Log in to Cloudflare in the browser window that opens. Make a free account there if "
                     "you don't have one.")
            if self.wrangler("login")[0] != 0:
                raise SetupError("wrangler login didn't finish (see its message above). Run this again to "
                                 "retry the login, or use --dashboard to deploy in the Cloudflare dashboard.")
            if self.wrangler("whoami", "--json", capture=True, echo=False)[0] != 0:
                raise SetupError("not logged in to Cloudflare")

        db_id = find_database(self.wrangler("d1", "list", "--json", capture=True, echo=False)[1])
        if db_id:
            self.say(f"Using your existing D1 database {DB_NAME}.")
        else:
            self.say(f"Creating the D1 database {DB_NAME}...")
            code, out = self.wrangler("d1", "create", DB_NAME, capture=True)
            match = UUID_RE.search(out)
            if code != 0 or not match:
                raise SetupError("couldn't create the D1 database (see wrangler's message above)")
            db_id = match.group(0)
        self.state["database_id"] = db_id
        toml_path = self.worker / "wrangler.toml"
        toml_path.write_text(set_database_id(toml_path.read_text(encoding="utf-8"), db_id), encoding="utf-8")

        self.say("Creating the jobs table...")
        if self.wrangler("d1", "execute", DB_NAME, "--remote", "--file=schema.sql", "--yes", capture=True)[0] != 0:
            raise SetupError("couldn't create the jobs table (see wrangler's message above)")

        self.say("Deploying the Worker...")
        code, out = self.wrangler("deploy", capture=True)
        if code != 0:
            raise SetupError("wrangler deploy failed (see its message above). If it asks you to pick a "
                             "workers.dev subdomain, do that in the Cloudflare dashboard under Workers & Pages.")
        url = find_workers_url(out)
        if not url:
            url = normalize_url(self.ask("Wrangler didn't print the Worker's address. Paste it "
                                         "(https://mp-bridge.<subdomain>.workers.dev): "))
        self.state["url"] = url
        self.save()

        self.say("Storing the three secrets in the Worker...")
        if self.wrangler("secret", "bulk", capture=True, stdin=json.dumps(self.state["secrets"]))[0] != 0:
            raise SetupError("couldn't store the secrets (see wrangler's message above)")
        self.say(f"Deployed: {url}")

    def check_node_version(self) -> None:
        """Stop before logging in if the installed wrangler won't run on this Node.js.

        Wrangler refuses to start on a Node older than its package.json's engines
        field, so `wrangler login` would fail without ever opening the browser."""
        try:
            pkg = json.loads((self.worker / "node_modules" / "wrangler" / "package.json")
                             .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        needed = parse_min_version(str((pkg.get("engines") or {}).get("node", "")))
        if not needed:
            return
        have = self.node_version()
        if not have or have >= needed:
            return
        want, got = ".".join(map(str, needed)), ".".join(map(str, have))
        self.say(f"wrangler needs Node.js {want} or newer, and you have {got}.")
        if self.update_node():
            have = self.node_version()
            if have and have >= needed:
                self.say(f"Node.js is now {'.'.join(map(str, have))}.")
                return
            raise SetupError(
                f"Node.js was updated, but {self.node} still reports {'.'.join(map(str, have or ()))}. "
                "Open a new terminal so the new version is on PATH, and run this again.")
        how = ("winget install OpenJS.NodeJS.LTS" if os.name == "nt"
               else "your package manager or nvm")
        raise SetupError(
            f"Node.js {got} is too old for wrangler, so it can't open the Cloudflare login.\n"
            f"Update Node.js (https://nodejs.org, or {how}), open a new terminal so the new version is on "
            "PATH, and run this again.\nOr run this with --dashboard to deploy in the Cloudflare dashboard "
            "without Node.js.")

    def node_version(self) -> tuple[int, int, int] | None:
        code, out = self.run([self.node, "--version"], self.worker, capture=True)
        return parse_min_version(out) if code == 0 else None

    def update_node(self) -> bool:
        """Offer to update Node.js with winget. True if an update was run."""
        winget = shutil.which("winget")
        if not winget:
            return False
        if not self.confirm("Update Node.js now with winget? (Windows may ask you to allow the installer)"):
            return False
        flags = ["--accept-source-agreements", "--accept-package-agreements", "--disable-interactivity"]
        # Upgrade the package Node.js was installed as (OpenJS.NodeJS.22, .LTS, ...), else install the LTS.
        _, listing = self.run([winget, "list", "--id", "OpenJS.NodeJS", "--accept-source-agreements",
                               "--disable-interactivity"], self.worker, capture=True)
        found = NODE_PACKAGE_RE.search(listing)
        if found:
            self.say(f"Updating {found.group(0)}...")
            argv = [winget, "upgrade", "--id", found.group(0), "--exact", *flags]
        else:
            self.say("Installing Node.js LTS...")
            argv = [winget, "install", "--id", "OpenJS.NodeJS.LTS", "--exact", *flags]
        self.run(argv, self.worker)  # its exit code is unreliable (e.g. "no update"); the recheck decides
        return True

    def worker_by_dashboard(self) -> None:
        s = self.state["secrets"]
        schema = self.worker / "schema.sql"
        code = self.worker / "src" / "index.js"
        self.say(f"""Do this in the Cloudflare dashboard (https://dash.cloudflare.com):

  1. Storage & Databases > D1 > Create: name it {DB_NAME}. In its Console, run everything in
     {schema}
  2. Workers & Pages > Create > Worker: name it mp-bridge and deploy the starter. Then Edit code,
     replace everything with {code}, and deploy.
  3. In the Worker's Settings:
     - Bindings > Add > D1 database: variable name DB, database {DB_NAME}.
     - Variables and Secrets: add these three, each as type Secret:
         CLIENT_KEY  {s['CLIENT_KEY']}
         AGENT_KEY   {s['AGENT_KEY']}
         POLL_TOKEN  {s['POLL_TOKEN']}
     - Triggers > Cron Triggers: add */5 * * * *
""")
        self.pause()
        self.state["url"] = normalize_url(self.ask("Paste the Worker's address "
                                                   "(https://mp-bridge.<subdomain>.workers.dev): "))
        self.save()

    def step_check(self) -> None:
        url = self.state["url"]
        poll = f"{url}/v1/poll/{self.state['secrets']['POLL_TOKEN']}"
        deadline = time.monotonic() + self.check_timeout
        waited = False
        while True:
            try:
                status, body = self.get(poll)
            except OSError as err:
                status, body = None, str(err)
            if status == 200 and '"job_id"' in body:
                break
            if status == 404:
                raise SetupError("the Worker doesn't know this POLL_TOKEN. Check the POLL_TOKEN secret on the "
                                 "Worker matches mpbridge-muse/setup-state.json.")
            if status not in (None, 500, 502, 503, 522, 530) or time.monotonic() >= deadline:
                hint = (" A secret is missing or shorter than 32 characters." if status == 500
                        else " A new workers.dev address can take a few minutes; run this again shortly."
                        if status is None else "")
                raise SetupError(f"the Worker didn't answer the poll check (HTTP {status}: {body[:200]}).{hint}")
            if not waited:
                self.say("Waiting for the Worker to come online (a new address can take a few minutes)...")
                waited = True
            self.sleep(10)

        status, body = self.get(f"{url}/v1/jobs/{uuid.uuid4()}",
                                {"Authorization": f"Bearer {self.state['secrets']['CLIENT_KEY']}"})
        if status == 401:
            raise SetupError("the Worker refused CLIENT_KEY. Check the CLIENT_KEY secret on the Worker.")
        self.say(f"The Worker answers at {url}.")

    def step_muse_files(self) -> None:
        url = self.state["url"]
        muse = self.root / "bridge" / "muse"
        poll_url = f"{url}/v1/poll/{self.state['secrets']['POLL_TOKEN']}"
        self.write_private("poll-hook.sh", fill_poll_hook((muse / "poll-hook.sh").read_text(encoding="utf-8"),
                                                          poll_url))
        self.write_private("SETUP.md", fill_setup_message((muse / "SETUP.md").read_text(encoding="utf-8"), url))
        self.write_private("run_job.py", (muse / "run_job.py").read_text(encoding="utf-8"))
        self.write_private("agent-key.txt", self.state["secrets"]["AGENT_KEY"] + "\n")
        self.say("Wrote poll-hook.sh, SETUP.md, run_job.py and agent-key.txt to mpbridge-muse/ (git-ignored).")

    def read_config(self) -> dict:
        if not self.config_path.is_file():
            return {}
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            return cfg if isinstance(cfg, dict) else {}
        except ValueError:
            self.config_path.replace(self.config_path.with_name(".mpbridge.json.bak"))
            return {}

    def update_config(self, **values: str) -> None:
        cfg = self.read_config()
        cfg.update(values)
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    def step_config(self) -> None:
        self.update_config(url=self.state["url"], client_key=self.state["secrets"]["CLIENT_KEY"])
        self.say("Wrote .mpbridge.json (git-ignored) with the Worker's address and your client key.")

    def step_muse(self) -> None:
        self.say(f"""This part happens in Muse. In a new Muse chat:

  1. Paste the message from mpbridge-muse/SETUP.md (the part under "Message to send Muse").
  2. Attach mpbridge-muse/run_job.py and mpbridge-muse/poll-hook.sh.
  3. When Muse asks for the agent key, enter it in Muse's secure secret entry, not in the chat.
     It's in mpbridge-muse/agent-key.txt. Never give Muse the client key.
  4. Muse creates the mp-bridge-poll hook, tests it and enables it. If it asks you to allow
     network access to {self.state['url']}, or shows a permission prompt in its "mp-bridge"
     chat, choose always allow.
""")
        self.open_folder(self.private)
        self.pause("Press Enter once Muse says the hook is enabled.")

    def step_test(self) -> None:
        self.say("Queuing a test search for \"bike\". Muse should pick it up within about a minute...")
        client = self.root / "bridge" / "client" / "mpbridge.py"
        code, out = self.run([sys.executable, str(client), "search", "bike", "--limit", "3", "--basic",
                              "--timeout", "240"], self.root, capture=True)
        if code == 0:
            try:
                count = len(json.loads(out[out.index("{"):]).get("data") or [])
            except ValueError:
                count = None
            self.say("It works: Muse ran the search" + (f" and sent back {count} listings." if count is not None
                                                        else "."))
            return
        self.say(_indent(out[-1500:]))
        if code == 3:
            raise SetupError("the search is still waiting for Muse. Ask Muse whether the mp-bridge-poll hook is "
                             "enabled, and look in its \"mp-bridge\" chat for a permission prompt.")
        raise SetupError("the test search didn't work (see above, and Troubleshooting in README.md)")


def _indent(text: str) -> str:
    return "\n".join("    " + line for line in text.rstrip().splitlines())


def _open_folder(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606 - opens Explorer on our own folder
        elif sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Set up mp-bridge step by step.")
    p.add_argument("--dashboard", action="store_true",
                   help="deploy the Worker yourself in the Cloudflare dashboard instead of with wrangler")
    p.add_argument("--restart", action="store_true", help="start over with new keys")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        return Wizard(dashboard=args.dashboard).main(restart=args.restart)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Run this again to pick up where you left off.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
