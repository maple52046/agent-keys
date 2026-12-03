"""Thin wrappers around the age binaries. Secrets travel through pipes, never through argv."""

import shutil
import subprocess
from pathlib import Path

from .errors import AgentKeysError


def _binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise AgentKeysError(f"{name} not found on PATH; install age (https://github.com/FiloSottile/age)")
    return path


def _run(argv: list[str], data: bytes | None, what: str) -> bytes:
    proc = subprocess.run(argv, input=data, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip().splitlines()
        raise AgentKeysError(f"{what} failed: {detail[-1] if detail else f'exit {proc.returncode}'}")
    return proc.stdout


def keygen() -> tuple[bytes, str]:
    """Return a new identity and its recipient (public key)."""
    identity = _run([_binary("age-keygen")], None, "age-keygen")
    return identity, recipient_of(identity)


def recipient_of(identity: bytes) -> str:
    out = _run([_binary("age-keygen"), "-y"], identity, "age-keygen -y").decode().split()
    if not out:
        raise AgentKeysError("age-keygen -y returned no recipient")
    return out[0]


def encrypt(data: bytes, recipients: list[str]) -> bytes:
    if not recipients:
        raise AgentKeysError("no recipients to encrypt to")
    argv = [_binary("age"), "--encrypt"]
    for recipient in recipients:
        argv += ["--recipient", recipient]
    return _run(argv, data, "age --encrypt")


def decrypt(path: Path, identity: bytes) -> bytes:
    return _run([_binary("age"), "--decrypt", "--identity", "-", str(path)], identity, f"decrypting {path.name}")


def encrypt_with_passphrase(data: bytes, out: Path) -> None:
    """Encrypt to a passphrase that age reads from the terminal."""
    proc = subprocess.run([_binary("age"), "--passphrase", "--output", str(out)], input=data, check=False)
    if proc.returncode != 0:
        raise AgentKeysError("age --passphrase failed")


def decrypt_with_passphrase(path: Path) -> bytes:
    """Decrypt a passphrase-protected file; age prompts on the terminal."""
    proc = subprocess.run(
        [_binary("age"), "--decrypt", str(path)], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, check=False
    )
    if proc.returncode != 0:
        raise AgentKeysError(f"could not decrypt {path.name} (wrong passphrase?)")
    return proc.stdout
