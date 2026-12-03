import json
import os
import tomllib

from support import SECRET, IsolatedTestCase

from agent_keys import errors, identity, paths, store, tomlw


class TomlWriterTest(IsolatedTestCase):
    def test_round_trip(self):
        doc = {
            "name": "a",
            "flag": True,
            "count": 3,
            "list": ["x", 'quo"te', "tab\tand\nnewline"],
            "nodes": {"node-1": {"credentials": ["a", "b"], "ssh": "host"}},
            "odd key": "\x7f",
        }
        self.assertEqual(tomllib.loads(tomlw.dumps(doc)), doc)


class StoreTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()

    def test_init_creates_private_identity(self):
        self.assertTrue(paths.identity_file().exists())
        self.assertEqual(paths.identity_file().stat().st_mode & 0o777, 0o600)
        self.assertEqual(paths.config_dir().stat().st_mode & 0o777, 0o700)
        self.assertTrue(identity.recipient().startswith("age1"))
        code, _, err = self.cli("init")
        self.assertNotEqual(code, 0)
        self.assertIn("already exists", err)

    def test_add_and_read(self):
        self.add_cred("alice-cursor", "cursor", SECRET + "\n", "--owner", "alice", "--purpose", "review")
        self.assertEqual(store.names(), ["alice-cursor"])
        self.assertEqual(store.read_secret("alice-cursor"), SECRET)
        meta = store.load_meta("alice-cursor")
        self.assertEqual((meta.owner, meta.purpose, meta.recipients), ("alice", "review", ["self"]))
        for path in (store.meta_path("alice-cursor"), store.secret_path("alice-cursor")):
            self.assertNotIn(SECRET.encode(), path.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_bad_input(self):
        code, _, err = self.cli("add", "Bad Name", "--provider", "cursor", stdin=b"x")
        self.assertEqual(code, 2, err)
        code, _, err = self.cli("add", "ok", "--provider", "nope", stdin=b"x")
        self.assertIn("unknown provider", err)
        code, _, err = self.cli("add", "ok", "--provider", "cursor", stdin=b"two\nlines")
        self.assertIn("single line", err)
        self.add_cred("dup", "cursor")
        code, _, err = self.cli("add", "dup", "--provider", "cursor", stdin=b"x")
        self.assertIn("--force", err)

    def test_list_show_edit_rm(self):
        self.add_cred("bob-cursor", "cursor", SECRET, "--owner", "bob", "--expires", "2000-01-01")
        code, out, _ = self.cli("list", "--json")
        rows = json.loads(out)
        self.assertEqual(rows[0]["name"], "bob-cursor")
        self.assertEqual(rows[0]["status"], "expired")
        self.assertNotIn(SECRET, out)
        code, _, _ = self.cli("edit", "bob-cursor", "--purpose", "pairing", "--scope", "chat")
        self.assertEqual(code, 0)
        code, out, _ = self.cli("show", "bob-cursor", "--json")
        shown = json.loads(out)
        self.assertEqual((shown["purpose"], shown["scopes"]), ("pairing", ["chat"]))
        code, _, err = self.cli("rm", "bob-cursor")
        self.assertIn("--yes", err)
        code, _, _ = self.cli("rm", "bob-cursor", "--yes")
        self.assertEqual((code, store.names()), (0, []))

    def test_import_and_delete(self):
        keyfile = self.tmp / "plain.key"
        keyfile.write_text(SECRET + "\n")
        code, _, err = self.cli("import", str(keyfile), "--name", "imported", "--provider", "cursor", "--delete")
        self.assertEqual(code, 0, err)
        self.assertFalse(keyfile.exists())
        self.assertEqual(store.read_secret("imported"), SECRET)

    def test_reveal_needs_confirmation_off_terminal(self):
        self.add_cred("c", "cursor")
        code, out, err = self.cli("reveal", "c")
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, out + err)
        code, out, _ = self.cli("reveal", "c", "--yes")
        self.assertEqual((code, out), (0, SECRET))

    def test_allowlist_blocks_reads(self):
        self.add_cred("c", "cursor")
        os.environ["AGENT_KEYS_ALLOW"] = "other"
        with self.assertRaises(errors.NotAllowedError):
            store.read_secret("c")
        code, out, err = self.cli("reveal", "c", "--yes")
        self.assertEqual(code, 4)
        self.assertNotIn(SECRET, out + err)

    def test_passphrase_identity_is_locked_without_terminal(self):
        paths.identity_file().unlink()
        paths.identity_age_file().write_bytes(b"placeholder")
        with self.assertRaises(errors.LockedError):
            identity.load()

    def test_private_dirs_include_missing_parents(self):
        target = self.tmp / "a" / "b" / "c"
        paths.ensure_private_dir(target)
        for directory in (self.tmp / "a", self.tmp / "a" / "b", target):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_usage_log(self):
        store.record_use("c", "codex")
        self.assertIn("c", store.last_used())
