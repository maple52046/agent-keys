"""runas --via: reach a provider through another machine's agent-keys proxy over an ssh port forward."""

import random
import socket
import subprocess
import time

from .errors import AgentKeysError, UsageError
from .proxy import DEFAULT_PORT


def parse_target(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not port.isdigit():
        return value, DEFAULT_PORT
    if not host:
        raise UsageError(f"invalid --via target {value!r}; use HOST or HOST:PORT")
    return host, int(port)


def free_local_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def random_remote_port() -> int:
    return random.randint(30000, 60999)  # noqa: S311 - not security sensitive


def proxy_env(port: int) -> dict[str, str]:
    url = f"http://127.0.0.1:{port}"
    no_proxy = "localhost,127.0.0.1,::1"
    return {"HTTPS_PROXY": url, "https_proxy": url, "NO_PROXY": no_proxy, "no_proxy": no_proxy}


def open_forward(host: str, remote_port: int, timeout: float = 20.0) -> tuple[int, subprocess.Popen]:
    """Forward a free local port to the proxy on `host`; returns the port and the ssh process."""
    local_port = free_local_port()
    proc = subprocess.Popen(
        [
            "ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}", host,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )  # fmt: skip
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            detail = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace").strip().splitlines()
            raise AgentKeysError(f"ssh port forward to {host} failed: {detail[-1] if detail else proc.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=0.5):
                return local_port, proc
        except OSError:
            time.sleep(0.1)
    close(proc)
    raise AgentKeysError(f"ssh port forward to {host} did not come up within {timeout:.0f}s")


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def close(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
