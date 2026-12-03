"""The age identity that decrypts the store.

Lookup order: AGENT_KEYS_IDENTITY_FILE, identity.txt (unattended), then the passphrase-protected identity.age,
which is only opened when a person is at a terminal.
"""

import os
import sys
from pathlib import Path

from . import ageutil, paths
from .errors import AgentKeysError, LockedError
from .fsutil import read_private, write_private


def interactive() -> bool:
    if os.environ.get("AGENT_KEYS_NONINTERACTIVE") == "1":
        return False
    return sys.stdin.isatty() and sys.stderr.isatty()


def exists() -> bool:
    return paths.identity_file().exists() or paths.identity_age_file().exists()


def mode() -> str:
    if os.environ.get("AGENT_KEYS_IDENTITY_FILE"):
        return "file (AGENT_KEYS_IDENTITY_FILE)"
    if paths.identity_file().exists():
        return "unattended (identity.txt)"
    if paths.identity_age_file().exists():
        return "passphrase (identity.age)"
    return "none"


def create(passphrase: bool) -> str:
    """Create a new identity and return its recipient."""
    if exists():
        raise AgentKeysError(f"an identity already exists in {paths.config_dir()}")
    paths.ensure_private_dir(paths.config_dir())
    identity, recipient = ageutil.keygen()
    if passphrase:
        if not interactive():
            raise LockedError("a passphrase-protected identity can only be created at a terminal")
        target = paths.identity_age_file()
        ageutil.encrypt_with_passphrase(identity, target)
        target.chmod(0o600)
    else:
        write_private(paths.identity_file(), identity)
    write_private(paths.identity_pub_file(), (recipient + "\n").encode())
    return recipient


def recipient() -> str:
    pub = paths.identity_pub_file()
    if pub.exists():
        return pub.read_text().strip()
    if paths.identity_file().exists():
        value = ageutil.recipient_of(read_private(paths.identity_file()))
        write_private(pub, (value + "\n").encode())
        return value
    raise AgentKeysError("no identity; run: agent-keys init")


def load() -> bytes:
    if override := os.environ.get("AGENT_KEYS_IDENTITY_FILE"):
        return read_private(Path(override))
    if paths.identity_file().exists():
        return read_private(paths.identity_file())
    if paths.identity_age_file().exists():
        if not interactive():
            raise LockedError(
                "the identity is passphrase-protected and no terminal is available; unlock it at a terminal first"
            )
        return ageutil.decrypt_with_passphrase(paths.identity_age_file())
    raise AgentKeysError("no identity; run: agent-keys init")


def backup(out: Path) -> None:
    """Write a passphrase-protected copy of the identity for offline storage."""
    if not interactive():
        raise LockedError("a backup needs a terminal to read the new passphrase")
    ageutil.encrypt_with_passphrase(load(), out)
    out.chmod(0o600)
