import http.server
import threading
from pathlib import Path

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import errors, launch, providers


def write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


class ParseTest(IsolatedTestCase):
    def test_builtin_and_example_parse(self):
        self.assertIn("cursor", providers.load_all())
        example = providers.parse(ROOT / "examples/providers/apim-gateway.toml")
        self.assertEqual(sorted(example.tools), ["claude", "codex"])

    def test_user_provider_overrides_builtin(self):
        directory = self.tmp / "config" / "providers.d"
        directory.mkdir(parents=True)
        write(directory / "cursor.toml", 'name = "cursor"\nkind = "llm"\n[env]\nX = "{secret}"\n')
        self.assertEqual(providers.get("cursor").env, {"X": "{secret}"})

    def test_rejects_secret_in_args_or_url(self):
        bad = write(self.tmp / "a.toml", '[tools.x]\nargs = ["--key={secret}"]\n')
        with self.assertRaises(errors.AgentKeysError):
            providers.parse(bad)
        bad = write(self.tmp / "b.toml", '[check]\nurl = "https://x/?k={secret}"\n')
        with self.assertRaises(errors.AgentKeysError):
            providers.parse(bad)
        bad = write(self.tmp / "c.toml", '[tools.x]\nargs = ["{file:missing}"]\n')
        with self.assertRaises(errors.AgentKeysError):
            providers.parse(bad)


class BuildTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.gateway = providers.parse(ROOT / "examples/providers/apim-gateway.toml")
        self.cursor = providers.get("cursor")

    def test_codex_secret_only_in_env(self):
        plan = launch.build(self.gateway, "codex", SECRET, [], lambda n: f"/run/{n}")
        self.assertEqual(plan.env["AGENT_KEYS_GATEWAY_KEY"], SECRET)
        self.assertIn("GATEWAY_SUBSCRIPTION_KEY", plan.env)
        self.assertFalse(any(SECRET in a for a in plan.args))
        self.assertIn('model_provider="agentkeys"', plan.args)

    def test_claude_gets_private_settings_file(self):
        plan = launch.build(self.gateway, "claude", SECRET, [], lambda n: f"/run/{n}")
        self.assertEqual(plan.args, ["--settings", "/run/settings"])
        self.assertIn(SECRET.encode(), plan.files["settings"])
        self.assertFalse(any(SECRET in a for a in plan.args))

    def test_known_tool_without_adapter_is_refused(self):
        with self.assertRaises(errors.AgentKeysError) as ctx:
            launch.build(self.cursor, "codex", SECRET, [], str)
        self.assertIn("no adapter for codex", str(ctx.exception))

    def test_unknown_command_uses_provider_env_and_extra_vars(self):
        plan = launch.build(self.cursor, None, SECRET, ["MY_KEY"], str)
        self.assertEqual(plan.env, {"CURSOR_API_KEY": SECRET, "MY_KEY": SECRET})
        self.assertEqual(plan.secret_env, {"CURSOR_API_KEY", "MY_KEY"})

    def test_variables_and_machine_overrides(self):
        values = providers.variables(self.gateway, {"my-gateway": {"gateway": "https://127.0.0.1:59527"}})
        plan = launch.build(self.gateway, "claude", SECRET, [], lambda n: f"/run/{n}", values)
        self.assertIn(b'"ANTHROPIC_BASE_URL": "https://127.0.0.1:59527/anthropic"', plan.files["settings"])
        plan = launch.build(self.gateway, "codex", SECRET, [], str, values)
        self.assertIn('model_providers.agentkeys.base_url="https://127.0.0.1:59527/openai/v1"', plan.args)
        with self.assertRaises(errors.AgentKeysError):
            providers.variables(self.gateway, {"my-gateway": {"nope": "x"}})
        with self.assertRaises(errors.AgentKeysError):
            providers.variables(self.gateway, {"my-gateway": {"gateway": "{secret}"}})

    def test_undefined_variable_is_rejected(self):
        bad = write(self.tmp / "v.toml", '[env]\nX = "{var:missing}"\n')
        with self.assertRaises(errors.AgentKeysError):
            providers.parse(bad)

    def test_describe_masks_secrets(self):
        plan = launch.build(self.gateway, "claude", SECRET, [], lambda n: f"/run/{n}")
        text = "\n".join(launch.describe(plan, ["claude", *plan.args], "/usr/bin/claude"))
        self.assertNotIn(SECRET, text)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/login")
        elif self.headers.get("X-Key") == SECRET:
            self.send_response(200)
            self.send_header("X-Scopes", "repo, read:org")
        else:
            self.send_response(401)
        self.end_headers()

    def log_message(self, *args):
        pass


class CheckTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def provider(self, path: str) -> providers.Provider:
        text = (
            f'[check]\nurl = "{self.base}{path}"\nheaders = {{ "X-Key" = "{{secret}}" }}\n'
            '[check.report_headers]\nscopes = "X-Scopes"\n'
        )
        return providers.parse(write(self.tmp / "p.toml", text))

    def test_ok_wrong_key_and_redirect(self):
        result = providers.run_check(self.provider("/models"), SECRET)
        self.assertEqual((result.ok, result.status, result.report), (True, 200, {"scopes": "repo, read:org"}))
        self.assertFalse(providers.run_check(self.provider("/models"), "wrong").ok)
        redirected = providers.run_check(self.provider("/redirect"), SECRET)
        self.assertEqual((redirected.ok, redirected.status), (False, 302))

    def test_cli_check_updates_metadata(self):
        self.init_store()
        directory = self.tmp / "config" / "providers.d"
        directory.mkdir(parents=True)
        text = (
            f'name = "local"\n[check]\nurl = "{self.base}/models"\nheaders = {{ "X-Key" = "{{secret}}" }}\n'
            '[check.report_headers]\nscopes = "X-Scopes"\n'
        )
        write(directory / "local.toml", text)
        self.add_cred("loc", "local")
        code, out, _ = self.cli("check", "loc", "--update")
        self.assertEqual(code, 0, out)
        self.assertNotIn(SECRET, out)
        code, out, _ = self.cli("show", "loc", "--json")
        self.assertIn("read:org", out)
