"""runas --on: run a command on another machine that stores nothing.

The credential is decrypted here and sent over ssh in two steps. The first connection stages the environment and
private files in a fresh directory under /dev/shm on the remote side (refusing anything that is not tmpfs). The
second runs the command, which sources the environment, deletes it at once, and removes the directory when the
command exits. Neither the secret nor the staged values appear on any command line.
"""

import io
import secrets
import shlex
import subprocess
import sys
import tarfile
import time

from .errors import AgentKeysError
from .launch import LaunchPlan

DIR_MARKER = "\x00agent-keys-dir\x00"
BASE = '"/dev/shm/agent-keys-run-$(id -u)"'


def remote_file_path(name: str) -> str:
    return f"{DIR_MARKER}/files/{name}"


def _quote(arg: str) -> str:
    return shlex.quote(arg).replace(DIR_MARKER, "'\"$d\"'")


def command_line(argv: list[str]) -> str:
    return " ".join(_quote(a) for a in argv)


def _add(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o600) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), mode, int(time.time())
    tar.addfile(info, io.BytesIO(data))


def _run_script(token: str, argv: list[str], keep_files: bool) -> str:
    if keep_files:
        tail = f"{command_line(argv)}\n"
        cleanup = "trap 'rm -rf \"$d\"' EXIT HUP INT TERM\n"
    else:
        tail = f'rm -rf "$d"\nexec {command_line(argv)}\n'
        cleanup = ""
    return (
        f"d={BASE}/{token}\n"
        f"{cleanup}"
        'if [ ! -f "$d/env" ]; then echo "agent-keys: the staged credential is missing" >&2; exit 98; fi\n'
        '. "$d/env"\n'
        'rm -f "$d/env"\n'
        'export PATH="$HOME/.local/bin:$PATH"\n'
        f"{tail}"
    )


def payload(env: dict[str, str], plan: LaunchPlan, run_script: str) -> bytes:
    lines = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in env.items())
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        _add(tar, "env", lines.encode())
        for name, data in plan.files.items():
            _add(tar, f"files/{name}", data)
        _add(tar, "run.sh", run_script.encode(), 0o700)
    return buffer.getvalue()


STAGE = f"""set -eu
umask 077
base={BASE}
mkdir -p "$base"
chmod 700 "$base"
fs=$(stat -f -c %T "$base" 2>/dev/null || echo unknown)
case "$fs" in
  tmpfs|ramfs) ;;
  *) echo "agent-keys: $base is on $fs, not tmpfs; refusing to stage secrets" >&2; exit 97 ;;
esac
d="$base/$1"
mkdir "$d"
tar -C "$d" -xf -
"""


def run(
    host: str,
    env: dict[str, str],
    plan: LaunchPlan,
    argv: list[str],
    tmux: str | None = None,
    reverse: tuple[int, int] | None = None,
) -> int:
    """Stage and run; `reverse` = (remote port, local port) forwards a remote port back to a local proxy."""
    token = secrets.token_hex(8)
    script = _run_script(token, argv, keep_files=bool(plan.files))
    stage = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-T", host, f"sh -c {shlex.quote(STAGE)} stage {token}"],
        input=payload(env, plan, script),
        capture_output=True,
        check=False,
    )
    if stage.returncode != 0:
        detail = stage.stderr.decode(errors="replace").strip().splitlines()
        raise AgentKeysError(f"could not stage the credential on {host}: {detail[-1] if detail else stage.returncode}")
    if tmux:
        launch = f"tmux new-session -d -s {shlex.quote(tmux)} sh {BASE}/{token}/run.sh"
        proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-T", host, launch], stdin=subprocess.DEVNULL, check=False)
        if proc.returncode == 0:
            print(f"started in tmux session {tmux} on {host}; attach with: ssh -t {host} tmux attach -t {tmux}")
        else:
            _discard(host, token)
        return proc.returncode
    tty = "-t" if sys.stdin.isatty() and sys.stdout.isatty() else "-T"
    forward = []
    if reverse:
        forward = ["-o", "ExitOnForwardFailure=yes", "-R", f"127.0.0.1:{reverse[0]}:127.0.0.1:{reverse[1]}"]
    proc = subprocess.run(["ssh", "-o", "BatchMode=yes", tty, *forward, host, f"sh {BASE}/{token}/run.sh"], check=False)
    if proc.returncode == 255:
        _discard(host, token)
    return proc.returncode


def _discard(host: str, token: str) -> None:
    """Best effort: remove a staged directory whose command never started."""
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-T", host, f"rm -rf {BASE}/{token}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def describe(host: str, argv: list[str], tmux: str | None) -> list[str]:
    where = f"tmux session {tmux} on {host}" if tmux else host
    shown = command_line(argv).replace("'\"$d\"'", "<remote tmpfs dir>")
    return [
        f"remote:     {where} (staged under /dev/shm/agent-keys-run-<uid>, removed when the command exits)",
        f"remote cmd: {shown}",
    ]
