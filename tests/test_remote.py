import json
import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from support import SECRET, IsolatedTestCase

from agent_keys import remote

FAKE_SSH = """#!/usr/bin/env python3
# Stands in for ssh: drops the options and the host, then runs the remote command locally with sh.
import os, sys
args = sys.argv[1:]
while args and args[0].startswith("-"):
    option = args.pop(0)
    if option in ("-o", "-R", "-L", "-i", "-p"):
        args.pop(0)
host, command = args[0], " ".join(args[1:])
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    log.write(host + "\\n")
env = dict(os.environ, HOME=os.environ["FAKE_REMOTE_HOME"])
os.execvpe("sh", ["sh", "-c", command], env)
"""


class RemoteTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(0o755)
        self.remote_home = self.tmp / "remote-home"
        self.remote_home.mkdir()
        self.log = self.tmp / "ssh.log"
        os.environ.update(FAKE_SSH_LOG=str(self.log), FAKE_REMOTE_HOME=str(self.remote_home))
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("bob-cursor", "cursor", "bob-" + SECRET)
        self.base = Path(f"/dev/shm/agent-keys-run-{os.getuid()}")

    def staged(self) -> list[str]:
        return sorted(p.name for p in self.base.iterdir()) if self.base.exists() else []

    def test_generic_command(self):
        before = self.staged()
        proc = self.runas("--on", "lab-1", "bob-cursor", "probe", "arg")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.probe_output(proc)
        self.assertEqual(out["env"]["CURSOR_API_KEY"], "bob-" + SECRET)
        self.assertEqual(out["env"]["AGENT_KEYS_ACTIVE"], "bob-cursor")
        self.assertEqual(out["argv"][1:], ["arg"])
        self.assertEqual(self.log.read_text().split(), ["lab-1", "lab-1"])
        self.assertEqual(self.staged(), before)
        self.assertNotIn(SECRET, proc.stderr)

    def test_claude_settings_file_lives_on_remote_tmpfs_and_is_removed(self):
        before = self.staged()
        proc = self.runas("--on", "lab-1", "alice-gw", "claude", "-p", "it's quoted")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.probe_output(proc)
        self.assertTrue(out["settings_path"].startswith(str(self.base)))
        self.assertEqual(out["settings_mode"], "0o600")
        self.assertIn(SECRET, out["settings"]["env"]["ANTHROPIC_CUSTOM_HEADERS"])
        self.assertEqual(out["argv"][-2:], ["-p", "it's quoted"])
        self.assertFalse(any(SECRET in a for a in out["argv"]))
        self.assertEqual(self.staged(), before)

    def test_exit_code_and_node_variables(self):
        self.cli("node", "add", "lab-1", "--trust", "push", "--ssh", "lab-1.example")
        code, _, err = self.cli("var", "set", "--node", "lab-1", "gw", "gateway", "https://127.0.0.1:59527")
        self.assertEqual(code, 0, err)
        proc = self.runas("--on", "lab-1.example", "alice-gw", "claude", env={"PROBE_EXIT": "5"})
        self.assertEqual(proc.returncode, 5)
        out = self.probe_output(proc)
        self.assertEqual(out["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://127.0.0.1:59527/anthropic")
        code, out_text, _ = self.cli("var", "list", "gw")
        self.assertIn("(default)", out_text)

    def test_allowlist_is_forwarded(self):
        proc = self.runas(
            "--on", "lab-1", "--allow", "bob-cursor", "bob-cursor", "probe", env={"AGENT_KEYS_ALLOW": "bob-cursor,x"}
        )
        self.assertEqual(self.probe_output(proc)["env"]["AGENT_KEYS_ALLOW"], "bob-cursor")

    def test_dry_run(self):
        proc = self.runas("--dry-run", "--on", "lab-1", "alice-gw", "claude", "-p", "hi")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(SECRET, proc.stdout)
        self.assertIn("<remote tmpfs dir>/files/settings", proc.stdout)
        self.assertFalse(self.log.exists())

    def test_option_errors(self):
        self.assertEqual(self.runas("--tmux", "x", "bob-cursor", "probe").returncode, 2)
        self.assertEqual(self.runas("--on", "h", "--none", "probe").returncode, 2)

    def test_quoting(self):
        line = remote.command_line(["claude", "--settings", remote.remote_file_path("settings"), "a b", "c'd"])
        self.assertEqual(line, "claude --settings ''\"$d\"'/files/settings' 'a b' 'c'\"'\"'d'")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_session(self):
        tmux_dir = self.tmp / "tmux"
        tmux_dir.mkdir()
        os.environ["TMUX_TMPDIR"] = str(tmux_dir)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], capture_output=True, env=dict(os.environ))
        out_file = self.tmp / "out.json"
        proc = self.runas("--on", "lab-1", "--tmux", "job1", "bob-cursor", "sh", "-c", f"probe > {out_file}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tmux session job1", proc.stdout)
        for _ in range(50):
            if out_file.exists() and out_file.read_text().strip():
                break
            time.sleep(0.1)
        out = json.loads(out_file.read_text())
        self.assertEqual(out["env"]["CURSOR_API_KEY"], "bob-" + SECRET)
