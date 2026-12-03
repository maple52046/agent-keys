from pathlib import Path

from support import SECRET, IsolatedTestCase


class RunasTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("bob-cursor", "cursor", "cursor-" + SECRET)

    def assert_no_secret_outside_env(self, proc, secret=SECRET):
        out = self.probe_output(proc)
        self.assertFalse(any(secret in arg for arg in out["argv"]), out["argv"])
        self.assertNotIn(secret, proc.stderr)
        return out

    def test_generic_command_gets_provider_env(self):
        proc = self.runas("bob-cursor", "probe", "hello")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.assert_no_secret_outside_env(proc, "cursor-" + SECRET)
        self.assertEqual(out["env"]["CURSOR_API_KEY"], "cursor-" + SECRET)
        self.assertEqual(out["env"]["AGENT_KEYS_ACTIVE"], "bob-cursor")
        self.assertEqual(out["argv"][1:], ["hello"])

    def test_cursor_cli(self):
        proc = self.runas("bob-cursor", "agent", "-p", "hi")
        out = self.assert_no_secret_outside_env(proc, "cursor-" + SECRET)
        self.assertEqual(out["env"]["CURSOR_API_KEY"], "cursor-" + SECRET)

    def test_codex_gets_overrides_and_env(self):
        proc = self.runas("alice-gw", "codex", "exec", "task")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.assert_no_secret_outside_env(proc)
        self.assertEqual(out["env"]["AGENT_KEYS_GATEWAY_KEY"], SECRET)
        self.assertEqual(out["argv"][-2:], ["exec", "task"])
        self.assertIn('model_provider="agentkeys"', out["argv"])

    def test_claude_settings_file_is_private_and_removed(self):
        proc = self.runas("alice-gw", "claude", "-p", "hi")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.assert_no_secret_outside_env(proc)
        self.assertEqual(out["settings_mode"], "0o600")
        headers = out["settings"]["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        self.assertEqual(headers, f"Ocp-Apim-Subscription-Key: {SECRET}")
        self.assertTrue(out["settings_path"].startswith(str(self.runtime)))
        self.assertFalse(Path(out["settings_path"]).exists())
        self.assertEqual(out["argv"][-2:], ["-p", "hi"])

    def test_machine_variable_override(self):
        code, out, err = self.cli("var", "set", "gw", "gateway", "https://127.0.0.1:59527")
        self.assertEqual(code, 0, err)
        code, out, _ = self.cli("var", "list", "gw")
        self.assertIn("gw.gateway = https://127.0.0.1:59527  (this machine)", out)
        proc = self.runas("alice-gw", "claude", "-p", "hi")
        out = self.probe_output(proc)
        self.assertEqual(out["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://127.0.0.1:59527/anthropic")
        code, _, err = self.cli("var", "set", "gw", "unknown", "x")
        self.assertEqual(code, 2, err)
        self.cli("var", "unset", "gw", "gateway")
        out = self.probe_output(self.runas("alice-gw", "claude"))
        self.assertEqual(out["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://llm-gateway.example.com/anthropic")

    def test_exit_code_is_propagated_in_supervised_mode(self):
        proc = self.runas("alice-gw", "claude", env={"PROBE_EXIT": "7"})
        self.assertEqual(proc.returncode, 7)

    def test_mismatched_tool_is_refused(self):
        proc = self.runas("bob-cursor", "codex", "exec", "x")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no adapter for codex", proc.stderr)

    def test_allowlist(self):
        proc = self.runas("alice-gw", "codex", env={"AGENT_KEYS_ALLOW": "bob-cursor"})
        self.assertEqual(proc.returncode, 4)
        proc = self.runas(
            "--allow", "alice-gw,carol", "bob-cursor", "probe", env={"AGENT_KEYS_ALLOW": "alice-gw,bob-cursor"}
        )
        self.assertEqual(self.probe_output(proc)["env"]["AGENT_KEYS_ALLOW"], "alice-gw")

    def test_dry_run_masks_secret(self):
        proc = self.runas("--dry-run", "alice-gw", "claude", "-p", "hi")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertIn("<secret>", proc.stdout)
        self.assertEqual(list(Path(self.runtime, "run").iterdir()), [])

    def test_none_and_missing_credential(self):
        proc = self.runas("--none", "probe", "x")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("CURSOR_API_KEY", self.probe_output(proc)["env"])
        proc = self.runas("probe", "x")
        self.assertEqual(proc.returncode, 2)

    def test_extra_env_and_clean_env(self):
        proc = self.runas("--clean-env", "--env", "PROBE_KEY", "bob-cursor", "probe", env={"PROBE_LEAK": "1"})
        out = self.probe_output(proc)
        self.assertEqual(out["env"]["PROBE_KEY"], "cursor-" + SECRET)
        self.assertNotIn("PROBE_LEAK", out["env"])
        proc = self.runas("--env", "PROBE_KEY", "bob-cursor", "probe", env={"PROBE_LEAK": "1"})
        self.assertIn("PROBE_LEAK", self.probe_output(proc)["env"])
