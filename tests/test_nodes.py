import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import ageutil, broker, config, errors, identity, nodes, paths, store

PASSPHRASE = "correct horse battery staple"


class UnlockTest(IsolatedTestCase):
    def init_with_passphrase(self) -> None:
        code, out = self.in_pty(
            self.agent_keys_argv("init", "--passphrase"),
            [("passphrase", PASSPHRASE), ("confirm", PASSPHRASE)],
        )
        self.assertEqual(code, 0, out)
        self.assertTrue(paths.identity_age_file().exists())
        self.assertFalse(paths.identity_file().exists())

    def unlock(self, ttl: str = "1h") -> None:
        code, out = self.in_pty(self.agent_keys_argv("unlock", "--ttl", ttl), [("passphrase", PASSPHRASE)])
        self.assertEqual(code, 0, out)

    def test_locked_unlocked_locked(self):
        self.init_with_passphrase()
        self.add_cred("c", "cursor")
        proc = self.runas("c", "probe")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("agent-keys unlock", proc.stderr)

        self.unlock()
        self.assertIn("unlocked until", identity.mode())
        proc = self.runas("c", "probe")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.probe_output(proc)["env"]["CURSOR_API_KEY"], SECRET)
        cache = list((self.runtime / "unlock").iterdir())
        self.assertEqual(len(cache), 1)
        self.assertEqual(cache[0].stat().st_mode & 0o777, 0o600)

        code, out, _ = self.cli("lock")
        self.assertEqual((code, out.strip()), (0, "identity locked"))
        self.assertEqual(self.runas("c", "probe").returncode, 3)

    def test_unlock_expires(self):
        self.init_with_passphrase()
        self.unlock("1s")
        time.sleep(1.5)
        self.assertIsNone(identity.cached())
        self.assertIn("locked", identity.mode())

    def test_wrong_passphrase(self):
        self.init_with_passphrase()
        code, _ = self.in_pty(self.agent_keys_argv("unlock"), [("passphrase", "wrong")])
        self.assertNotEqual(code, 0)
        self.assertIsNone(identity.cached())

    def test_unlock_refused_without_terminal_or_for_unattended_identity(self):
        self.init_store()
        code, _, err = self.cli("unlock")
        self.assertIn("nothing to unlock", err)

    def test_durations(self):
        self.assertEqual(identity.parse_duration("90"), 90)
        self.assertEqual(identity.parse_duration("30m"), 1800)
        self.assertEqual(identity.parse_duration("8h"), 28800)
        for bad in ("0", "8w", "8d", "x"):
            with self.assertRaises(errors.UsageError):
                identity.parse_duration(bad)


class NodeTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("bob-cursor", "cursor")
        self.node_identity, self.node_recipient = ageutil.keygen()
        code, _, err = self.cli("node", "add", "lab", "--recipient", self.node_recipient, "--ssh", "lab-host")
        self.assertEqual(code, 0, err)

    def node_can_decrypt(self, name: str) -> bool:
        try:
            return ageutil.decrypt(store.secret_path(name), self.node_identity).decode() == SECRET
        except Exception:
            return False

    def test_grant_and_revoke_reencrypt(self):
        self.assertFalse(self.node_can_decrypt("alice-gw"))
        code, _, err = self.cli("node", "grant", "lab", "alice-gw")
        self.assertEqual(code, 0, err)
        self.assertTrue(self.node_can_decrypt("alice-gw"))
        self.assertFalse(self.node_can_decrypt("bob-cursor"))
        self.assertEqual(store.load_meta("alice-gw").recipients, ["lab", "self"])
        self.assertEqual(store.read_secret("alice-gw"), SECRET)

        code, out, _ = self.cli("node", "revoke", "lab", "alice-gw")
        self.assertIn("node sync lab", out)
        self.assertFalse(self.node_can_decrypt("alice-gw"))
        self.assertEqual(store.load_meta("alice-gw").recipients, ["self"])

    def test_rm_node(self):
        self.cli("node", "grant", "lab", "alice-gw")
        code, _, _ = self.cli("node", "rm", "lab", "--yes")
        self.assertEqual(code, 0)
        self.assertNotIn("lab", config.load().nodes)
        self.assertFalse(self.node_can_decrypt("alice-gw"))

    def test_invalid_nodes(self):
        code, _, err = self.cli("node", "add", "self", "--recipient", self.node_recipient)
        self.assertEqual(code, 2, err)
        code, _, err = self.cli("node", "add", "other")
        self.assertIn("recipient", err)
        code, _, err = self.cli("node", "grant", "lab", "missing")
        self.assertIn("no credential", err)

    def test_sync_copies_only_granted_and_removes_revoked(self):
        remote_home = self.tmp / "remote"
        remote_home.mkdir()
        remote_env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_KEYS_", "XDG_"))} | {
            "HOME": str(remote_home)
        }

        def local_runner(script: str, payload: bytes) -> subprocess.CompletedProcess:
            return subprocess.run(["sh", "-c", script], input=payload, capture_output=True, env=remote_env, check=False)

        self.cli("node", "grant", "lab", "alice-gw")
        message = nodes.sync(config.load(), "lab", runner=local_runner).output
        self.assertIn("synced 1 credential", message)
        creds = remote_home / ".local/share/agent-keys/creds"
        self.assertEqual(
            sorted(p.name for p in creds.iterdir()),
            [f".synced-from-{nodes.hub_name()}", "alice-gw.age", "alice-gw.toml"],
        )
        self.assertTrue((remote_home / ".config/agent-keys/providers.d/gw.toml").exists())
        self.assertIn(f'synced_from = "{nodes.hub_name()}"', (creds / "alice-gw.toml").read_text())
        decrypted = ageutil.decrypt(creds / "alice-gw.age", self.node_identity).decode()
        self.assertEqual(decrypted, SECRET)
        for path in [creds, *creds.iterdir()]:
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)

        (creds / "node-local.toml").write_text('name = "node-local"\nprovider = "cursor"\n')
        self.cli("node", "revoke", "lab", "alice-gw")
        self.cli("node", "grant", "lab", "bob-cursor")
        message = nodes.sync(config.load(), "lab", runner=local_runner).output
        self.assertIn("removed alice-gw", message)
        names = sorted(p.name for p in creds.iterdir())
        self.assertIn("bob-cursor.age", names)
        self.assertNotIn("alice-gw.age", names)
        self.assertIn("node-local.toml", names)

    def test_push_nodes_do_not_sync(self):
        self.cli("node", "add", "spare", "--trust", "push", "--ssh", "spare-host")
        code, _, err = self.cli("node", "sync", "spare")
        self.assertIn("push node", err)
        self.assertEqual(Path(paths.config_file()).stat().st_mode & 0o777, 0o600)


class NodeWorkspaceTest(IsolatedTestCase):
    """A hub declares a node's workspace mappings; sync deploys them to a fake node in a separate HOME."""

    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("carol-gw", "gw", "carol-" + SECRET)
        self.node_identity, recipient = ageutil.keygen()
        self.assertEqual(self.cli("node", "add", "lab", "--recipient", recipient, "--ssh", "lab-host")[0], 0)
        self.remote = self.tmp / "remote"
        (self.remote / ".config/agent-keys").mkdir(parents=True)
        (self.remote / ".config/agent-keys/identity.txt").write_bytes(self.node_identity)
        (self.remote / ".config/agent-keys/identity.txt").chmod(0o600)
        launcher = self.remote / ".local/bin/agent-keys"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "bin" / "agent-keys"}" "$@"\n')
        launcher.chmod(0o755)
        self.project = self.remote / "workspaces" / "project" / "sub"
        self.project.mkdir(parents=True)
        self.remote_env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_KEYS_", "XDG_"))} | {
            "HOME": str(self.remote),
            "SHELL": "/bin/sh",
        }

    def runner(self, script: str, payload: bytes) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", script], input=payload, capture_output=True, env=self.remote_env)

    def sync(self) -> nodes.SyncResult:
        return nodes.sync(config.load(), "lab", runner=self.runner)

    def node_can_decrypt(self, name: str) -> bool:
        try:
            return ageutil.decrypt(store.secret_path(name), self.node_identity).decode() == SECRET
        except Exception:
            return False

    def on_node(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runas"), *args],
            cwd=self.project,
            env=self.remote_env
            | {k: v for k, v in os.environ.items() if k in ("AGENT_KEYS_RUNTIME_DIR", "AGENT_KEYS_ALLOW_DISK_RUNTIME")},
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def test_mapping_is_deployed_without_a_grant_and_removed_with_it(self):
        code, out, err = self.cli("workspace", "set", "--node", "lab", "~/workspaces/project", "codex", "alice-gw")
        self.assertEqual(code, 0, err)
        self.assertIn("node sync lab", out)
        self.assertEqual(config.load().nodes["lab"].credentials, [])
        self.assertTrue(self.node_can_decrypt("alice-gw"))
        self.assertFalse((self.tmp / "data" / "shims").exists())

        result = self.sync()
        self.assertEqual(result.credentials, ["alice-gw"])
        self.assertEqual(result.workspaces, 1)
        synced = self.remote / ".config/agent-keys/workspaces.d" / f"{nodes.hub_name()}.toml"
        self.assertIn('[workspaces."~/workspaces/project"]', synced.read_text())
        self.assertIn('node = "lab"', synced.read_text())
        shim = self.remote / ".local/share/agent-keys/shims/codex"
        self.assertTrue(shim.exists(), result.output)
        self.assertIn(f'export PATH="{shim.parent}:$PATH"', result.output)

        proc = self.on_node("--shim", "codex", "exec")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.probe_output(proc)["env"]["AGENT_KEYS_GATEWAY_KEY"], SECRET)
        proc = self.on_node("--dry-run", "codex")
        self.assertIn(f"(workspace ~/workspaces/project (synced from {nodes.hub_name()});", proc.stdout)

        self.cli("workspace", "unset", "--node", "lab", "~/workspaces/project")
        self.assertFalse(self.node_can_decrypt("alice-gw"))
        result = self.sync()
        self.assertEqual(result.removed, ["alice-gw"])
        self.assertFalse(synced.exists())
        self.assertFalse((self.remote / ".local/share/agent-keys/creds/alice-gw.age").exists())

    def test_granted_credential_outlives_its_mapping(self):
        self.cli("node", "grant", "lab", "alice-gw")
        self.cli("workspace", "set", "--node", "lab", "~/workspaces/project", "codex", "alice-gw")
        code, out, _ = self.cli("node", "revoke", "lab", "alice-gw")
        self.assertIn("workspace mappings use them", out)
        self.assertTrue(self.node_can_decrypt("alice-gw"))
        self.cli("node", "grant", "lab", "alice-gw")
        self.cli("workspace", "unset", "--node", "lab", "~/workspaces/project", "codex")
        self.assertTrue(self.node_can_decrypt("alice-gw"))
        self.assertEqual(self.sync().credentials, ["alice-gw"])

    def test_node_mappings_in_lists(self):
        self.cli("workspace", "set", "--node", "lab", "~/workspaces/project", "codex", "carol-gw")
        self.cli("workspace", "set", "~/workspaces/project", "codex", "alice-gw")
        code, out, _ = self.cli("workspace", "list", "--node", "lab", "--json")
        self.assertEqual(
            json.loads(out),
            [
                {
                    "node": "lab",
                    "path": "~/workspaces/project",
                    "tool": "codex",
                    "credential": "carol-gw",
                    "source": "hub config",
                }
            ],
        )
        code, out, _ = self.cli("workspace", "list", "--all", "--json")
        self.assertEqual([r["node"] for r in json.loads(out)], [None, "lab"])
        code, out, _ = self.cli("node", "list", "--json")
        self.assertEqual(json.loads(out)["lab"]["workspaces"], {"~/workspaces/project": {"codex": "carol-gw"}})

    def test_push_nodes_take_no_mappings(self):
        self.cli("node", "add", "spare", "--trust", "push", "--ssh", "spare-host")
        code, _, err = self.cli("workspace", "set", "--node", "spare", "~/w", "codex", "alice-gw")
        self.assertEqual(code, 2)
        self.assertIn("need an enrolled or broker node", err)
        code, _, err = self.cli("workspace", "set", "--node", "nobody", "~/w", "codex", "alice-gw")
        self.assertIn("no node named", err)

    def test_sync_all_reports_each_node_as_json(self):
        _, recipient = ageutil.keygen()
        self.cli("node", "add", "lab2", "--recipient", recipient)
        self.cli("node", "add", "spare", "--trust", "push", "--ssh", "spare-host")
        self.cli("workspace", "set", "--node", "lab", "~/workspaces/project", "codex", "alice-gw")
        with mock.patch.object(nodes, "ssh_runner", lambda alias: self.runner):
            code, out, _ = self.cli("node", "sync", "--all", "--json")
        self.assertEqual(code, 1)
        results = {r["node"]: r for r in json.loads(out)}
        self.assertEqual(sorted(results), ["lab", "lab2"])
        self.assertTrue(results["lab"]["ok"])
        self.assertEqual(results["lab"]["credentials"], ["alice-gw"])
        self.assertFalse(results["lab2"]["ok"])
        self.assertIn("no ssh alias", results["lab2"]["error"])
        self.assertEqual(self.cli("node", "sync")[0], 2)

    def test_nodes_can_be_named_by_their_ssh_target(self):
        _, recipient = ageutil.keygen()
        self.assertEqual(self.cli("node", "add", "lab2", "--recipient", recipient, "--ssh", "user@192.0.2.10")[0], 0)
        code, out, err = self.cli("workspace", "set", "--node", "192.0.2.10", "~/w", "codex", "alice-gw")
        self.assertEqual(code, 0, err)
        self.assertIn("on lab2:", out)
        self.assertIn("node sync lab2", out)
        self.assertEqual(config.load().nodes["lab2"].workspaces, {"~/w": {"codex": "alice-gw"}})
        code, out, _ = self.cli("workspace", "list", "--node", "user@192.0.2.10", "--json")
        self.assertEqual([r["node"] for r in json.loads(out)], ["lab2"])
        self.assertEqual(self.cli("node", "grant", "lab-host", "carol-gw")[0], 0)
        self.assertEqual(config.load().nodes["lab"].credentials, ["carol-gw"])
        with mock.patch.object(nodes, "ssh_runner", lambda alias: self.runner):
            code, out, _ = self.cli("node", "sync", "lab-host", "--json")
        self.assertEqual(json.loads(out)[0]["node"], "lab")

        self.assertEqual(self.cli("node", "add", "192.0.2.20", "--recipient", recipient, "--ssh", "192.0.2.20")[0], 0)
        self.assertEqual(self.cli("workspace", "set", "--node", "192.0.2.20", "~/w", "codex", "alice-gw")[0], 0)

        self.cli("node", "add", "lab3", "--recipient", recipient, "--ssh", "other@192.0.2.10")
        code, _, err = self.cli("workspace", "set", "--node", "192.0.2.10", "~/w", "codex", "alice-gw")
        self.assertNotEqual(code, 0)
        self.assertIn("several nodes (lab2, lab3)", err)
        code, _, err = self.cli("node", "grant", "192.0.2.99", "alice-gw")
        self.assertIn("no node named or reached at", err)

    def test_broker_node_gets_mappings_and_the_broker_serves_them(self):
        self.cli("node", "add", "edge", "--trust", "broker", "--ssh", "edge-host")
        code, out, err = self.cli("workspace", "set", "--node", "edge", "~/workspaces/project", "codex", "alice-gw")
        self.assertEqual(code, 0, err)
        self.assertEqual(store.load_meta("alice-gw").recipients, ["self"])

        code, doc = broker.serve("edge", "get alice-gw")
        self.assertEqual(code, 0, doc)
        self.assertEqual(json.loads(doc)["secret"], SECRET)
        self.assertEqual([m["name"] for m in json.loads(broker.serve("edge", "list")[1])["credentials"]], ["alice-gw"])
        self.assertEqual(broker.serve("edge", "get carol-gw")[0], 1)

        result = nodes.sync(config.load(), "edge", runner=self.runner)
        self.assertEqual(result.credentials, [])
        self.assertIn("the broker serves their credentials", result.output)
        self.assertIn("this node has no broker", result.output)
        self.assertFalse(any((self.remote / ".local/share/agent-keys/creds").glob("*.age")))
        synced = self.remote / ".config/agent-keys/workspaces.d" / f"{nodes.hub_name()}.toml"
        self.assertIn('node = "edge"', synced.read_text())
        self.assertTrue((self.remote / ".local/share/agent-keys/shims/codex").exists())

        (self.remote / ".config/agent-keys/config.toml").write_text('[broker]\nssh = "hub-host"\n')
        self.assertNotIn("no broker", nodes.sync(config.load(), "edge", runner=self.runner).output)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent-keys"), "default", "list", "--json"],
            cwd=self.project,
            env=self.remote_env,
            capture_output=True,
            text=True,
            check=False,
        )
        row = {r["tool"]: r for r in json.loads(proc.stdout)}["codex"]
        self.assertEqual((row["credential"], row["available"]), ("alice-gw", True))
        self.assertIn("synced from", row["source"])

        self.assertIn("edge", nodes.sync_targets(config.load()))
        self.cli("workspace", "unset", "--node", "edge", "~/workspaces/project")
        self.assertEqual(broker.serve("edge", "get alice-gw")[0], 1)
        nodes.sync(config.load(), "edge", runner=self.runner)
        self.assertFalse(synced.exists())

    def test_set_trust_keeps_the_node_and_reencrypts(self):
        self.cli("node", "add", "spare", "--trust", "push", "--ssh", "spare-host")
        self.cli("var", "set", "--node", "spare", "gw", "gateway", "https://gateway.example.com")
        self.cli("node", "grant", "spare", "carol-gw")
        code, out, err = self.cli("node", "set-trust", "spare-host", "broker")
        self.assertEqual(code, 0, err)
        self.assertIn("spare: push -> broker", out)
        self.assertIn("broker authorize spare", out)
        node = config.load().nodes["spare"]
        self.assertEqual((node.trust, node.ssh, node.credentials), ("broker", "spare-host", ["carol-gw"]))
        self.assertEqual(node.provider_vars, {"gw": {"gateway": "https://gateway.example.com"}})

        code, _, err = self.cli("node", "set-trust", "spare", "enrolled")
        self.assertEqual(code, 2)
        self.assertIn("needs an age recipient", err)
        identity_bytes, recipient = ageutil.keygen()
        code, out, err = self.cli("node", "set-trust", "spare", "enrolled", "--recipient", recipient)
        self.assertEqual(code, 0, err)
        self.assertIn("node sync spare", out)
        self.assertEqual(ageutil.decrypt(store.secret_path("carol-gw"), identity_bytes).decode(), "carol-" + SECRET)

        self.cli("workspace", "set", "--node", "spare", "~/w", "codex", "alice-gw")
        code, _, err = self.cli("node", "set-trust", "spare", "push")
        self.assertEqual(code, 2)
        self.assertIn("has workspace mappings", err)

        self.cli("workspace", "set", "--node", "lab", "~/w", "codex", "alice-gw")
        self.sync()
        self.assertTrue((self.remote / ".local/share/agent-keys/creds/alice-gw.age").exists())
        code, out, _ = self.cli("node", "set-trust", "lab", "broker")
        self.assertIn("delete its synced copies with: agent-keys node sync lab", out)
        self.assertEqual(config.load().nodes["lab"].recipient, "")
        self.assertFalse(self.node_can_decrypt("alice-gw"))
        self.sync()
        self.assertFalse((self.remote / ".local/share/agent-keys/creds/alice-gw.age").exists())
        self.assertEqual(broker.serve("lab", "get alice-gw")[0], 0)

    def test_custom_tools_travel_with_their_mappings(self):
        (self.tmp / "config" / "providers.d" / "tp.toml").write_text(
            'name = "tp"\nkind = "llm"\n\n[env]\nTP_KEY = "{secret}"\n\n[tools.mytool]\n'
        )
        self.add_cred("tp-cred", "tp")
        cfg = config.load()
        cfg.tools["mytool"] = ["mytool", "mytool-beta"]
        config.save(cfg)
        code, _, err = self.cli("workspace", "set", "--node", "lab", "~/workspaces/project", "mytool", "tp-cred")
        self.assertEqual(code, 0, err)

        result = self.sync()
        self.assertNotIn("unknown tool", result.output)
        synced = self.remote / ".config/agent-keys/workspaces.d" / f"{nodes.hub_name()}.toml"
        self.assertIn('mytool = ["mytool", "mytool-beta"]', synced.read_text())
        shims = self.remote / ".local/share/agent-keys/shims"
        self.assertTrue((shims / "mytool").exists() and (shims / "mytool-beta").exists(), result.output)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent-keys"), "default", "list", "--json"],
            cwd=self.project,
            env=self.remote_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual({r["tool"]: r for r in json.loads(proc.stdout)}["mytool"]["credential"], "tp-cred")
