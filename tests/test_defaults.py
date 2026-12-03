import json
import os
import subprocess
import sys

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import config, defaults


class DefaultsTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("carol-gw", "gw", "carol-" + SECRET)
        self.add_cred("bob-cursor", "cursor", "bob-" + SECRET)
        self.project = self.tmp / "project" / "sub"
        self.project.mkdir(parents=True)

    def run_in(self, cwd, *args, env=None) -> subprocess.CompletedProcess:
        full_env = dict(os.environ) | (env or {})
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runas"), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=full_env,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def test_set_validates_tool_and_adapter(self):
        code, _, err = self.cli("default", "set", "codex", "bob-cursor")
        self.assertEqual(code, 2)
        self.assertIn("no adapter for codex", err)
        code, _, err = self.cli("default", "set", "nosuchtool", "alice-gw")
        self.assertEqual(code, 2)
        self.assertEqual(self.cli("default", "set", "claude", "none")[0], 0)

    def test_resolution_order(self):
        self.cli("default", "set", "codex", "alice-gw")
        out = self.probe_output(self.run_in(self.project, "codex", "exec"))
        self.assertEqual(out["env"]["AGENT_KEYS_ACTIVE"], "alice-gw")

        (self.tmp / "project" / ".agent-keys.toml").write_text('[defaults]\ncodex = "carol-gw"\n')
        out = self.probe_output(self.run_in(self.project, "codex", "exec"))
        self.assertEqual(out["env"]["AGENT_KEYS_GATEWAY_KEY"], "carol-" + SECRET)

        env = {"AGENT_KEYS_DEFAULT_CODEX": "alice-gw"}
        out = self.probe_output(self.run_in(self.project, "codex", "exec", env=env))
        self.assertEqual(out["env"]["AGENT_KEYS_ACTIVE"], "alice-gw")

        out = self.probe_output(self.run_in(self.project, "carol-gw", "codex", env=env))
        self.assertEqual(out["env"]["AGENT_KEYS_ACTIVE"], "carol-gw")

        code, listing, _ = self.cli("default", "list", "--json")
        rows = {r["tool"]: r for r in json.loads(listing)}
        self.assertEqual(rows["codex"]["credential"], "alice-gw")

    def test_no_default_without_shim_is_an_error(self):
        proc = self.runas("codex", "exec")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no default for codex", proc.stderr)

    def test_allowlist_applies_to_defaults(self):
        self.cli("default", "set", "codex", "alice-gw")
        proc = self.runas("codex", env={"AGENT_KEYS_ALLOW": "carol-gw"})
        self.assertEqual(proc.returncode, 4)

    def test_shims(self):
        code, out, err = self.cli("shim", "install")
        self.assertEqual(code, 0, err)
        shim_dir = defaults.default_shim_dir()
        self.assertEqual(sorted(p.name for p in shim_dir.iterdir()), ["agent", "claude", "codex", "cursor-agent"])
        self.assertEqual(config.load().shim_dir, str(shim_dir))
        self.cli("default", "set", "codex", "alice-gw")
        self.cli("default", "set", "cursor", "bob-cursor")
        env = dict(os.environ, PATH=f"{shim_dir}{os.pathsep}{os.environ['PATH']}")

        def call(*argv):
            return subprocess.run(argv, capture_output=True, text=True, env=env, check=False)

        out = self.probe_output(call("codex", "exec", "x"))
        self.assertEqual(out["env"]["AGENT_KEYS_GATEWAY_KEY"], SECRET)
        self.assertNotIn(str(shim_dir), out["argv"][0])
        self.assertEqual(out["argv"][-2:], ["exec", "x"])

        out = self.probe_output(call("agent", "-p", "hi"))
        self.assertEqual(out["env"]["CURSOR_API_KEY"], "bob-" + SECRET)

        out = self.probe_output(call("claude", "-p", "hi"))
        self.assertNotIn("AGENT_KEYS_ACTIVE", out["env"])
        self.assertNotIn("--settings", out["argv"])
        self.assertEqual(out["argv"][1:], ["-p", "hi"])

        code, out, _ = self.cli("shim", "uninstall")
        self.assertEqual(code, 0)
        self.assertEqual(list(shim_dir.iterdir()), [])

    def test_shim_refuses_to_overwrite_foreign_file(self):
        shim_dir = defaults.default_shim_dir()
        shim_dir.mkdir(parents=True)
        (shim_dir / "codex").write_text("#!/bin/sh\necho mine\n")
        code, _, err = self.cli("shim", "install", "codex")
        self.assertNotEqual(code, 0)
        self.assertIn("not an agent-keys shim", err)
