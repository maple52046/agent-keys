import json
import os
import subprocess
import sys

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import defaults

AK = f"{sys.executable} {ROOT / 'bin' / 'agent-keys'}"


class SessionTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.init_store()
        self.add_cred("tok", "github")
        self.add_cred("bob-cursor", "cursor", "bob-" + SECRET)

    def shell(self, script: str, env: dict | None = None) -> subprocess.CompletedProcess:
        """Run a script in one bash process, as an agent's persistent shell would."""
        full_env = dict(os.environ) | (env or {})
        return subprocess.run(
            ["bash", "-c", f"set -e\n{script}"], capture_output=True, text=True, env=full_env, check=False
        )

    def test_session_routes_plain_tools_and_ends_cleanly(self):
        shim_dir = str(defaults.default_shim_dir())
        proc = self.shell(
            f"""
            before="$PATH"
            eval "$({AK} shell tok)"
            echo "gh=$(command -v gh)"
            gh pr list
            {AK} shell --status
            eval "$({AK} shell --off)"
            [ "$PATH" = "$before" ] && echo restored
            echo "after=${{AGENT_KEYS_SESSION:-none}} default=${{AGENT_KEYS_DEFAULT_GH:-none}}"
            """
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], f"gh={shim_dir}/gh")
        probe = json.loads(lines[1])
        self.assertEqual(probe["env"]["GH_TOKEN"], SECRET)
        self.assertNotIn("AGENT_KEYS_ALLOW", probe["env"])
        self.assertEqual(probe["argv"][1:], ["pr", "list"])
        self.assertIn("session: tok", proc.stdout)
        self.assertRegex(proc.stdout, r"gh\s+gh\s+-> shim\s+credential: tok")
        self.assertIn("restored", lines)
        self.assertEqual(lines[-1], "after=none default=none")
        self.assertNotIn(SECRET, proc.stdout.replace(json.dumps(probe), ""))

    def test_switching_restores_previous_defaults_and_keeps_allowlist(self):
        proc = self.shell(
            f"""
            export AGENT_KEYS_ALLOW=tok,bob-cursor AGENT_KEYS_DEFAULT_CURSOR=earlier
            eval "$({AK} shell tok)"
            eval "$({AK} shell bob-cursor)"
            echo "session=$AGENT_KEYS_SESSION allow=$AGENT_KEYS_ALLOW gh=${{AGENT_KEYS_DEFAULT_GH:-none}}"
            agent -p hi
            eval "$({AK} shell --off)"
            echo "allow=$AGENT_KEYS_ALLOW cursor=$AGENT_KEYS_DEFAULT_CURSOR session=${{AGENT_KEYS_SESSION:-none}}"
            """
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "session=bob-cursor allow=tok,bob-cursor gh=none")
        self.assertEqual(json.loads(lines[1])["env"]["CURSOR_API_KEY"], "bob-" + SECRET)
        self.assertEqual(lines[-1], "allow=tok,bob-cursor cursor=earlier session=none")

    def test_refusals(self):
        proc = self.shell(f"{AK} shell tok", env={"AGENT_KEYS_ALLOW": "bob-cursor"})
        self.assertEqual(proc.returncode, 4)
        proc = self.shell(f"{AK} shell missing")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no credential named", proc.stderr)
        proc = self.shell(f"{AK} shell --off")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        self.assertEqual(self.shell(f"{AK} shell").returncode, 2)
