import json
import os
import subprocess
import sys

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import broker, errors

FORCED_SSH = """#!/usr/bin/env python3
# Stands in for ssh to a hub whose authorized_keys forces `agent-keys broker serve --node lab`.
import os, sys
args = sys.argv[1:]
while args and args[0].startswith("-"):
    if args.pop(0) == "-o":
        args.pop(0)
sys.stdin.read()  # like ssh, forward (here: swallow) whatever stdin it was given
env = dict(os.environ, SSH_ORIGINAL_COMMAND=" ".join(args[1:]), SSH_CLIENT="192.0.2.7 50000 22")
for key in ("CONFIG", "DATA", "STATE"):
    env["AGENT_KEYS_%s_DIR" % key] = os.environ["HUB_%s_DIR" % key]
os.execvpe(sys.executable, [sys.executable, os.environ["AGENT_KEYS_BIN"], "broker", "serve", "--node", "lab"], env)
"""

PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExampleExampleExample lab"


class BrokerServeTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.add_cred("bob-cursor", "cursor")
        self.cli("node", "add", "lab", "--trust", "broker")
        self.cli("node", "grant", "lab", "alice-gw")

    def test_requests(self):
        code, line = broker.serve("lab", "list")
        self.assertEqual(code, 0)
        self.assertEqual([m["name"] for m in json.loads(line)["credentials"]], ["alice-gw"])
        self.assertNotIn(SECRET, line)

        code, line = broker.serve("lab", "get alice-gw")
        document = json.loads(line)
        self.assertEqual((code, document["secret"], document["provider"]["name"]), (0, SECRET, "gw"))

        for request in ("get bob-cursor", "get ../x", "rm -rf /", ""):
            code, line = broker.serve("lab", request)
            self.assertEqual(code, 1, request)
            self.assertNotIn(SECRET, line)
        self.assertEqual(broker.serve("other", "list")[0], 1)

        entries = [json.loads(x) for x in broker.audit_log().read_text().splitlines()]
        self.assertEqual([e["result"] for e in entries[:3]], ["ok", "ok", "denied"])
        code, out, _ = self.cli("broker", "log", "-n", "2")
        self.assertEqual(len(out.strip().splitlines()), 2)

    def test_authorized_keys_line(self):
        line = broker.authorized_keys_line("lab", PUBKEY + "\n", "/opt/agent-keys/bin/agent-keys")
        self.assertEqual(line, f'command="/opt/agent-keys/bin/agent-keys broker serve --node lab",restrict {PUBKEY}')
        with self.assertRaises(errors.UsageError):
            broker.authorized_keys_line("lab", "not a key", "/x")
        keyfile = self.tmp / "lab.pub"
        keyfile.write_text(PUBKEY)
        code, out, err = self.cli("broker", "authorize", "lab", "--key", str(keyfile))
        self.assertEqual(code, 0, err)
        self.assertIn("broker serve --node lab", out)


class BrokerClientTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.cli("node", "add", "lab", "--trust", "broker")
        self.cli("node", "grant", "lab", "alice-gw")
        self.cli("var", "set", "--node", "lab", "gw", "gateway", "https://127.0.0.1:59527")
        ssh = self.bin / "ssh"
        ssh.write_text(FORCED_SSH)
        ssh.chmod(0o755)
        hub = {f"HUB_{k}_DIR": os.environ[f"AGENT_KEYS_{k}_DIR"] for k in ("CONFIG", "DATA", "STATE")}
        node = {f"AGENT_KEYS_{k}_DIR": str(self.tmp / f"node-{k.lower()}") for k in ("CONFIG", "DATA", "STATE")}
        os.environ.update(hub | node | {"AGENT_KEYS_BIN": str(ROOT / "bin" / "agent-keys")})
        code, _, err = self.cli("broker", "use", "hub-broker")
        self.assertEqual(code, 0, err)

    def test_runas_fetches_from_broker(self):
        proc = self.runas("alice-gw", "claude", "-p", "hi")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.probe_output(proc)
        self.assertIn(SECRET, out["settings"]["env"]["ANTHROPIC_CUSTOM_HEADERS"])
        self.assertEqual(out["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://127.0.0.1:59527/anthropic")
        self.assertFalse(any(SECRET in a for a in out["argv"]))
        self.assertFalse((self.tmp / "node-data" / "creds").exists())

    def test_denied_and_allowlist(self):
        proc = self.runas("--cred", "carol-gw", "claude")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not granted", proc.stderr)
        proc = self.runas("alice-gw", "claude", env={"AGENT_KEYS_ALLOW": "other"})
        self.assertEqual(proc.returncode, 4)

    def test_broker_request_leaves_stdin_to_the_tool(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runas"), "alice-gw", "sh", "-c", "cat; probe"],
            input="kept for the tool\n",
            capture_output=True,
            text=True,
            env={**os.environ, "AGENT_KEYS_ALLOW_DISK_RUNTIME": "1"},
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("kept for the tool"))

    def test_list(self):
        code, out, err = self.cli("broker", "list")
        self.assertEqual(code, 0, err)
        self.assertIn("alice-gw", out)
