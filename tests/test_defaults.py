import json
import os
import subprocess
import sys
from unittest import mock

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import config, defaults, workspaces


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

    def test_install_shims_prints_where_to_put_path(self):
        code, out, _ = self.cli("shim", "install", "codex")
        self.assertEqual(code, 0)
        self.assertIn("~/.zshenv", out)
        self.assertIn("~/.profile", out)
        self.assertIn(f'export PATH="{defaults.default_shim_dir()}:$PATH"', out)

    def test_shim_refuses_to_overwrite_foreign_file(self):
        shim_dir = defaults.default_shim_dir()
        shim_dir.mkdir(parents=True)
        (shim_dir / "codex").write_text("#!/bin/sh\necho mine\n")
        code, _, err = self.cli("shim", "install", "codex")
        self.assertNotEqual(code, 0)
        self.assertIn("not an agent-keys shim", err)


class WorkspaceTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("carol-gw", "gw", "carol-" + SECRET)
        self.root = self.tmp / "workspaces" / "project"
        self.sub = self.root / "src" / "core"
        self.sub.mkdir(parents=True)
        self.sibling = self.tmp / "workspaces" / "project-other"
        self.sibling.mkdir()

    def in_dir(self, cwd, program, *args, env=None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / program), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=dict(os.environ) | (env or {}),
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def active(self, cwd) -> str | None:
        proc = self.in_dir(cwd, "runas", "--shim", "codex", "exec")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return self.probe_output(proc)["env"].get("AGENT_KEYS_ACTIVE")

    def write_synced(self, hub: str, text: str) -> None:
        directory = workspaces.synced_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{hub}.toml").write_text(text)

    def test_set_validates(self):
        for path in ("relative/dir", "~other/dir"):
            code, _, err = self.cli("workspace", "set", path, "codex", "alice-gw")
            self.assertEqual(code, 2, path)
            self.assertIn("workspace path", err)
        self.assertEqual(self.cli("workspace", "set", "~/x", "nosuchtool", "alice-gw")[0], 2)
        self.add_cred("bob-cursor", "cursor", "bob-" + SECRET)
        code, _, err = self.cli("workspace", "set", "~/x", "codex", "bob-cursor")
        self.assertIn("no adapter for codex", err)
        code, _, err = self.cli("workspace", "set", "~/x", "codex", "missing")
        self.assertNotEqual(code, 0)
        self.assertEqual(config.load().workspaces, {})

    def test_longest_directory_wins_on_whole_components(self):
        self.cli("workspace", "set", "~/workspaces/project/", "codex", "alice-gw")
        self.cli("workspace", "set", str(self.root / "src"), "codex", "carol-gw")
        self.assertEqual(sorted(config.load().workspaces), [str(self.root / "src"), "~/workspaces/project"])
        self.assertEqual(self.active(self.root), "alice-gw")
        self.assertEqual(self.active(self.sub), "carol-gw")
        self.assertIsNone(self.active(self.sibling))
        self.assertIsNone(self.active(self.tmp))

    def test_symlinked_working_directory_matches_its_target(self):
        self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        link = self.tmp / "link"
        link.symlink_to(self.sub)
        self.assertEqual(self.active(link), "alice-gw")

    def test_order_against_project_file_user_default_and_environment(self):
        self.cli("default", "set", "codex", "carol-gw")
        self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        self.assertEqual(self.active(self.sub), "alice-gw")
        self.assertEqual(self.active(self.sibling), "carol-gw")
        (self.root / "src" / ".agent-keys.toml").write_text('[defaults]\ncodex = "carol-gw"\n')
        self.assertEqual(self.active(self.sub), "carol-gw")
        self.cli("workspace", "set", "~/workspaces/project", "codex", "none")
        self.assertIsNone(self.active(self.root))
        proc = self.in_dir(self.root, "runas", "--shim", "codex", env={"AGENT_KEYS_DEFAULT_CODEX": "alice-gw"})
        self.assertEqual(self.probe_output(proc)["env"]["AGENT_KEYS_ACTIVE"], "alice-gw")

    def test_sources_in_default_list_and_dry_run(self):
        self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        proc = self.in_dir(self.sub, "agent-keys", "default", "list", "--json")
        row = {r["tool"]: r for r in json.loads(proc.stdout)}["codex"]
        self.assertEqual(row["credential"], "alice-gw")
        self.assertEqual(row["source"], "workspace ~/workspaces/project (user config)")
        self.assertTrue(row["available"])
        proc = self.in_dir(self.sub, "runas", "--dry-run", "codex", "exec")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("credential: alice-gw (workspace ~/workspaces/project (user config);", proc.stdout)

    def test_synced_mappings_and_own_mappings_win_for_the_same_path(self):
        self.write_synced(
            "hub-a",
            'hub = "hub-a"\nnode = "lab"\n\n[workspaces."~/workspaces/project"]\ncodex = "carol-gw"\n',
        )
        self.assertEqual(self.active(self.sub), "carol-gw")
        proc = self.in_dir(self.sub, "agent-keys", "default", "list", "--json")
        row = {r["tool"]: r for r in json.loads(proc.stdout)}["codex"]
        self.assertEqual(row["source"], "workspace ~/workspaces/project (synced from hub-a)")
        self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        self.assertEqual(self.active(self.sub), "alice-gw")
        code, out, _ = self.cli("workspace", "list", "--json")
        sources = sorted((r["credential"], r["source"]) for r in json.loads(out))
        self.assertEqual(sources, [("alice-gw", "user config"), ("carol-gw", "synced from hub-a")])

    def test_missing_mapped_credential_names_the_mapping_and_the_fix(self):
        self.write_synced(
            "hub-a",
            'hub = "hub-a"\nnode = "lab"\n\n[workspaces."~/workspaces/project"]\ncodex = "gone-gw"\n',
        )
        proc = self.in_dir(self.sub, "runas", "--shim", "codex", "exec")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("workspace ~/workspaces/project (synced from hub-a) maps codex to gone-gw", proc.stderr)
        self.assertIn("on hub-a run: agent-keys node sync lab", proc.stderr)
        self.assertEqual(self.active(self.sibling), None)

        cfg = config.load()
        cfg.workspaces["~/workspaces/project"] = {"codex": "gone-gw"}
        config.save(cfg)
        proc = self.in_dir(self.sub, "runas", "--shim", "codex", "exec")
        self.assertIn("which is not in the store", proc.stderr)
        self.assertIn("agent-keys workspace unset '~/workspaces/project' codex", proc.stderr)
        proc = self.in_dir(self.sub, "agent-keys", "default", "list", "--json")
        self.assertFalse({r["tool"]: r for r in json.loads(proc.stdout)}["codex"]["available"])

    def test_set_installs_the_shim_and_unset_removes(self):
        code, out, err = self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        self.assertEqual(code, 0, err)
        self.assertTrue(defaults.is_shim(str(defaults.default_shim_dir() / "codex")))
        self.assertIn("export PATH=", out)
        self.cli("workspace", "set", "~/workspaces/project", "gh", "none")
        self.assertFalse((defaults.default_shim_dir() / "gh").exists())
        code, out, _ = self.cli("workspace", "unset", "~/workspaces/project", "codex")
        self.assertIn("removed codex", out)
        self.assertEqual(config.load().workspaces, {"~/workspaces/project": {"gh": "none"}})
        self.cli("workspace", "unset", "~/workspaces/project")
        self.assertEqual(config.load().workspaces, {})
        code, out, _ = self.cli("workspace", "unset", "~/workspaces/project")
        self.assertIn("no mapping", out)

    def test_doctor_warns_when_mapped_tools_have_no_active_shims(self):
        cfg = config.load()
        cfg.workspaces["~/workspaces/project"] = {"codex": "alice-gw"}
        config.save(cfg)
        _, out, _ = self.cli("doctor")
        self.assertIn("has no shim for codex", out)
        self.assertIn("is not on PATH", out)
        self.cli("shim", "install", "codex")
        with mock.patch.dict(os.environ, {"PATH": f"{defaults.default_shim_dir()}{os.pathsep}{os.environ['PATH']}"}):
            _, out, _ = self.cli("doctor")
        self.assertNotIn("workspace mappings", out)
