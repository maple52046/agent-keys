import contextlib
import io
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_keys import cli  # noqa: E402

SECRET = "test-secret-0123456789abcdef"  # gitleaks:allow

PROBE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    out = {"argv": sys.argv, "env": {k: v for k, v in os.environ.items()
           if k.startswith(("AGENT_KEYS", "CURSOR", "ANTHROPIC", "GATEWAY", "PROBE", "HTTPS_PROXY", "NO_PROXY",
                            "GH_TOKEN", "GITHUB_TOKEN"))}}
    if "--settings" in sys.argv:
        path = sys.argv[sys.argv.index("--settings") + 1]
        out["settings_path"] = path
        out["settings_mode"] = oct(os.stat(path).st_mode & 0o777)
        out["settings"] = json.load(open(path))
    print(json.dumps(out))
    sys.exit(int(os.environ.get("PROBE_EXIT", "0")))
    """
)


def gateway_provider(name: str = "gw") -> str:
    text = (ROOT / "examples/providers/apim-gateway.toml").read_text()
    return text.replace('name = "my-gateway"', f'name = "{name}"')


class IsolatedTestCase(unittest.TestCase):
    """Runs every test with its own config, data, state and runtime directories and fake tools on PATH."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-keys-test-"))
        shm = Path("/dev/shm")
        runtime_parent = shm if shm.is_dir() and os.access(shm, os.W_OK) else self.tmp
        self.runtime = Path(tempfile.mkdtemp(prefix="agent-keys-rt-", dir=runtime_parent))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in ("codex", "claude", "agent", "probe", "gh"):
            path = self.bin / tool
            path.write_text(PROBE)
            path.chmod(0o755)
        env = {
            "AGENT_KEYS_CONFIG_DIR": str(self.tmp / "config"),
            "AGENT_KEYS_DATA_DIR": str(self.tmp / "data"),
            "AGENT_KEYS_STATE_DIR": str(self.tmp / "state"),
            "AGENT_KEYS_RUNTIME_DIR": str(self.runtime),
            "AGENT_KEYS_NONINTERACTIVE": "1",
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }
        if runtime_parent == self.tmp:
            env["AGENT_KEYS_ALLOW_DISK_RUNTIME"] = "1"
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in list(os.environ):
            if (
                var.startswith(("CURSOR_", "ANTHROPIC_", "GATEWAY_", "PROBE_", "GH_", "GITHUB_"))
                or var.lower()
                in (
                    "https_proxy",
                    "http_proxy",
                    "all_proxy",
                    "no_proxy",
                )
                or var
                in (
                    "AGENT_KEYS_ALLOW",
                    "AGENT_KEYS_IDENTITY_FILE",
                    "AGENT_KEYS_ACTIVE",
                )
            ):
                os.environ.pop(var)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.runtime, True)

    def cli(self, *args: str, stdin: bytes = b"") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = io.TextIOWrapper(io.BytesIO(stdin))
        with (
            mock.patch.object(sys, "stdin", fake_stdin),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = cli.main(list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def runas(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = dict(os.environ)
        full_env.update(env or {})
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runas"), *args],
            capture_output=True,
            text=True,
            env=full_env,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def init_store(self) -> None:
        code, _, err = self.cli("init")
        self.assertEqual(code, 0, err)

    def add_provider(self, name: str = "gw") -> None:
        directory = self.tmp / "config" / "providers.d"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.toml").write_text(gateway_provider(name))

    def add_cred(self, name: str, provider: str, secret: str = SECRET, *extra: str) -> None:
        code, _, err = self.cli("add", name, "--provider", provider, *extra, stdin=secret.encode())
        self.assertEqual(code, 0, err)

    @staticmethod
    def probe_output(proc: subprocess.CompletedProcess) -> dict:
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def in_pty(self, argv: list[str], answers: list[tuple[str, str]], timeout: float = 30) -> tuple[int, str]:
        """Run argv on a pseudo-terminal, typing each answer once its prompt (case-insensitive) appears."""
        env = dict(os.environ)
        env.pop("AGENT_KEYS_NONINTERACTIVE", None)
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        output, seen, pending = b"", 0, list(answers)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
            while pending and pending[0][0].lower().encode() in output[seen:].lower():
                seen = len(output)
                os.write(fd, pending.pop(0)[1].encode() + b"\n")
        else:
            os.kill(pid, 9)
        _, status = os.waitpid(pid, 0)
        os.close(fd)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace")

    def agent_keys_argv(self, *args: str) -> list[str]:
        return [sys.executable, str(ROOT / "bin" / "agent-keys"), *args]
