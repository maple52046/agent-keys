import base64
import datetime as dt
import http.server
import json
import subprocess
import tempfile
import threading
from pathlib import Path

from support import IsolatedTestCase

from agent_keys import ageutil, config, errors, mint, providers, store

APP_ID, INSTALLATION_ID = "123", "456"


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class _FakeGitHub(http.server.BaseHTTPRequestHandler):
    """Verifies app JWTs with the app's public key and hands out numbered installation tokens."""

    public_key: Path
    issued: list[str]

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != f"/app/installations/{INSTALLATION_ID}/access_tokens":
            return self._json(404, {"message": "Not Found"})
        header, payload, signature = self.headers.get("Authorization", "").removeprefix("Bearer ").split(".")
        claims = json.loads(_b64url_decode(payload))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "data").write_bytes(f"{header}.{payload}".encode())
            Path(tmp, "sig").write_bytes(_b64url_decode(signature))
            verified = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(self.public_key), "-signature", f"{tmp}/sig",
                 f"{tmp}/data"],
                capture_output=True, check=False,
            ).returncode == 0  # fmt: skip
        if not verified or claims["iss"] != APP_ID or claims["exp"] - claims["iat"] > 600:
            return self._json(401, {"message": "A JSON web token could not be decoded"})
        token = f"ghs_minted_{len(self.issued) + 1}"
        self.issued.append(token)
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        self._json(201, {"token": token, "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def do_GET(self):
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if self.path.startswith("/installation/repositories") and token in self.issued:
            return self._json(200, {"total_count": 3, "repositories": []})
        self._json(401, {"message": "Bad credentials"})

    def log_message(self, *args):
        pass


class GitHubAppTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        keys = self.tmp / "keys"
        keys.mkdir()
        self.pem_path = keys / "app.pem"
        subprocess.run(
            ["openssl", "genrsa", "-traditional", "-out", str(self.pem_path), "2048"], capture_output=True, check=False
        )
        if not self.pem_path.exists():
            subprocess.run(["openssl", "genrsa", "-out", str(self.pem_path), "2048"], capture_output=True, check=True)
        public = keys / "app.pub"
        subprocess.run(
            ["openssl", "rsa", "-in", str(self.pem_path), "-pubout", "-out", str(public)],
            capture_output=True,
            check=True,
        )
        self.pem = self.pem_path.read_text()
        handler = type("Handler", (_FakeGitHub,), {"public_key": public, "issued": []})
        self.issued = handler.issued
        self.server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.init_store()
        self.cli("var", "set", "github-app", "api", f"http://127.0.0.1:{self.server.server_port}")
        code, _, err = self.cli(
            "add", "xfarm-pm", "--provider", "github-app", "--purpose", "PM bot",
            "--param", f"app_id={APP_ID}", "--param", f"installation_id={INSTALLATION_ID}",
            stdin=self.pem.encode(),
        )  # fmt: skip
        self.assertEqual(code, 0, err)

    def test_stored_with_params_and_lines_intact(self):
        meta = store.load_meta("xfarm-pm")
        self.assertEqual(meta.params, {"app_id": APP_ID, "installation_id": INSTALLATION_ID})
        self.assertEqual(store.read_secret("xfarm-pm"), self.pem.strip() + "\n")
        self.assertNotIn(b"PRIVATE KEY", store.meta_path("xfarm-pm").read_bytes())
        code, out, _ = self.cli("show", "xfarm-pm")
        self.assertIn(f"app_id={APP_ID}", out)

    def test_validation(self):
        code, _, err = self.cli("add", "no-params", "--provider", "github-app", stdin=self.pem.encode())
        self.assertEqual(code, 2)
        self.assertIn("app_id", err)
        code, _, err = self.cli("add", "pem-as-cursor", "--provider", "cursor", stdin=self.pem.encode())
        self.assertEqual(code, 2)
        self.assertIn("single line", err)
        bad = self.tmp / "bad.toml"
        bad.write_text('secret_format = "multiline"\n[env]\nX = "{secret}"\n')
        with self.assertRaises(errors.AgentKeysError):
            providers.parse(bad)

    def test_tools_get_a_minted_token_never_the_key(self):
        proc = self.runas("xfarm-pm", "gh", "api", "/installation/repositories")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.probe_output(proc)
        self.assertEqual(out["env"]["GH_TOKEN"], "ghs_minted_1")
        self.assertEqual(out["env"]["GITHUB_TOKEN"], "ghs_minted_1")
        everything = json.dumps(out) + proc.stderr
        self.assertNotIn("PRIVATE KEY", everything)
        self.assertNotIn(self.pem.splitlines()[1], everything)

        self.runas("xfarm-pm", "gh", "pr", "list")
        self.assertEqual(self.issued, ["ghs_minted_1"])

        dry = self.runas("--dry-run", "xfarm-pm", "gh", "pr", "list")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(len(self.issued), 1)

    def test_check_refresh_and_audit(self):
        code, out, err = self.cli("check", "xfarm-pm")
        self.assertEqual(code, 0, out + err)
        self.assertIn("repositories: 3", out)
        self.assertIn("token valid until", out)
        code, out, _ = self.cli("check", "xfarm-pm", "--refresh")
        self.assertEqual((code, self.issued), (0, ["ghs_minted_1", "ghs_minted_2"]))
        code, out, _ = self.cli("audit", "--check")
        self.assertNotIn("check FAILED", out)

    def test_wrong_app_id_is_reported(self):
        self.cli("edit", "xfarm-pm", "--param", "app_id=999")
        proc = self.runas("xfarm-pm", "gh", "pr", "list")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("GitHub refused the installation token (HTTP 401", proc.stderr)
        self.assertEqual(self.issued, [])

    def test_jwt_claims(self):
        token = mint.github_jwt(APP_ID, self.pem, now=1_000_000)
        header, payload, _ = token.split(".")
        self.assertEqual(json.loads(_b64url_decode(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(_b64url_decode(payload)), {"iat": 999_940, "exp": 1_000_540, "iss": APP_ID})

    def test_node_receives_the_key_and_params(self):
        node_identity, node_recipient = ageutil.keygen()
        self.cli("node", "add", "lab", "--recipient", node_recipient)
        code, _, err = self.cli("node", "grant", "lab", "xfarm-pm")
        self.assertEqual(code, 0, err)
        decrypted = ageutil.decrypt(store.secret_path("xfarm-pm"), node_identity).decode()
        self.assertEqual(decrypted, self.pem.strip() + "\n")
        self.assertEqual(store.load_meta("xfarm-pm").params["installation_id"], INSTALLATION_ID)
        self.assertIn("lab", config.load().nodes)
