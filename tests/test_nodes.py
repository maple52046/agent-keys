import os
import subprocess
import time
from pathlib import Path

from support import SECRET, IsolatedTestCase

from agent_keys import ageutil, config, errors, identity, nodes, paths, store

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
        message = nodes.sync(config.load(), "lab", runner=local_runner)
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
        message = nodes.sync(config.load(), "lab", runner=local_runner)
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
