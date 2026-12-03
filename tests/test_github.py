import datetime as dt
import http.server
import json
import shutil
import subprocess
import threading
import unittest

from support import SECRET, IsolatedTestCase

from agent_keys import providers, store

EXPIRY = (dt.date.today() + dt.timedelta(days=60)).isoformat()


class _GitHubLike(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Authorization") == f"Bearer {SECRET}":
            body = json.dumps({"login": "octocat", "id": 1}).encode()
            self.send_response(200)
            self.send_header("X-OAuth-Scopes", "repo, read:org")
            self.send_header("github-authentication-token-expiration", f"{EXPIRY} 00:00:00 UTC")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(401)
            self.end_headers()

    def log_message(self, *args):
        pass


class GitHubTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _GitHubLike)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        builtin = (providers.BUILTIN_DIR / "github.toml").read_text()
        local = builtin.replace('name = "github"', 'name = "fakegh"').replace(
            "https://api.github.com/user", f"http://127.0.0.1:{self.server.server_port}/user"
        )
        directory = self.tmp / "config" / "providers.d"
        directory.mkdir(parents=True)
        (directory / "fakegh.toml").write_text(local)

    def test_builtin_provider(self):
        github = providers.get("github")
        self.assertEqual(github.kind, "service")
        self.assertEqual(sorted(github.tools), ["gh", "git"])

    def test_gh_and_git_injection(self):
        self.add_cred("tok", "github")
        out = self.probe_output(self.runas("tok", "gh", "pr", "list"))
        self.assertEqual(out["argv"][1:], ["pr", "list"])
        proc = self.runas("--tool", "git", "--env", "PROBE_TOKEN", "tok", "probe", "push")
        out = self.probe_output(proc)
        self.assertIn("credential.helper=", out["argv"])
        self.assertFalse(any(SECRET in a for a in out["argv"]))
        self.assertEqual(out["argv"][-1], "push")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_credential_helper_reads_token_from_env(self):
        args = providers.get("github").tools["git"].args
        proc = subprocess.run(
            [shutil.which("git"), *args, "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            env={"GH_TOKEN": SECRET, "PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "GIT_TERMINAL_PROMPT": "0"},
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("username=x-access-token", proc.stdout)
        self.assertIn(f"password={SECRET}", proc.stdout)

    def test_check_reports_scopes_expiry_and_account(self):
        self.add_cred("tok", "fakegh")
        code, out, _ = self.cli("check", "tok", "--update")
        self.assertEqual(code, 0, out)
        self.assertIn("owner: octocat", out)
        meta = store.load_meta("tok")
        self.assertEqual((meta.scopes, meta.expires, meta.owner), (["repo", "read:org"], EXPIRY, "octocat"))

    def test_new_verifies_before_storing(self):
        code, out, err = self.cli(
            "new", "fakegh", "ci-read", "--scope", "repo", "--scope", "read:org", "--purpose", "CI reads",
            stdin=SECRET.encode(),
        )  # fmt: skip
        self.assertEqual(code, 0, err)
        self.assertIn("scopes=repo,read:org", out)
        self.assertIn("description=ci-read%3A%20CI%20reads", out)
        meta = store.load_meta("ci-read")
        self.assertEqual((meta.owner, meta.expires, meta.purpose), ("octocat", EXPIRY, "CI reads"))
        self.assertEqual(meta.revoke_url, "https://github.com/settings/tokens")
        self.assertNotIn(SECRET, out + err)

        code, _, err = self.cli("new", "fakegh", "bad", stdin=b"wrong-token")
        self.assertNotEqual(code, 0)
        self.assertIn("not stored", err)
        self.assertFalse(store.exists("bad"))

    def test_audit(self):
        self.add_cred("old", "github", SECRET, "--expires", "2000-01-01", "--scope", "repo")
        self.add_cred("tidy", "cursor", SECRET, "--purpose", "pairing")
        store.record_use("tidy", "agent")
        code, out, _ = self.cli("audit")
        self.assertEqual(code, 1)
        line = next(x for x in out.splitlines() if x.startswith("old:"))
        for finding in ("expired", "no purpose recorded", "broad scopes: repo", "never used"):
            self.assertIn(finding, line)
        self.assertNotIn("tidy:", out)
        self.assertNotIn(SECRET, out)
