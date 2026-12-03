"""The age identity that decrypts the store.

Lookup order: AGENT_KEYS_IDENTITY_FILE, identity.txt (unattended), an unexpired unlock of identity.age (kept on
tmpfs by `agent-keys unlock`), then identity.age itself, which is only opened when a person is at a terminal.
"""

import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import ageutil, paths
from .errors import AgentKeysError, LockedError, UsageError
from .fsutil import ensure_memory_dir, read_private, write_private

_CACHE_NAME = re.compile(r"^identity\.(\d+)\.[0-9a-f]+$")
_DURATION = re.compile(r"^(\d+)([smhd]?)$")
MAX_UNLOCK_SECONDS = 7 * 24 * 3600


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
        expiry = unlock_expiry()
        if expiry:
            until = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(expiry))
            return f"passphrase (identity.age), unlocked until {until}"
        return "passphrase (identity.age), locked"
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
    if (unlocked := cached()) is not None:
        return unlocked
    if paths.identity_age_file().exists():
        if not interactive():
            raise LockedError(
                "the identity is passphrase-protected and locked; run `agent-keys unlock` at a terminal first"
            )
        return ageutil.decrypt_with_passphrase(paths.identity_age_file())
    raise AgentKeysError("no identity; run: agent-keys init")


def parse_duration(text: str) -> int:
    match = _DURATION.match(text.strip().lower())
    if not match:
        raise UsageError(f"invalid duration {text!r}: use a number with s, m, h or d, such as 30m or 8h")
    seconds = int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if not 0 < seconds <= MAX_UNLOCK_SECONDS:
        raise UsageError("the unlock time must be between 1 second and 7 days")
    return seconds


def _cache_dir() -> Path:
    return paths.runtime_dir() / "unlock"


def _cache_files() -> list[tuple[int, Path]]:
    directory = _cache_dir()
    if not directory.is_dir():
        return []
    found = []
    for path in directory.iterdir():
        if match := _CACHE_NAME.match(path.name):
            found.append((int(match.group(1)), path))
    return sorted(found)


def cached() -> bytes | None:
    """Return the unlocked identity if an unlock is still valid; expired ones are removed."""
    now = int(time.time())
    for expiry, path in reversed(_cache_files()):
        if expiry <= now:
            path.unlink(missing_ok=True)
            continue
        try:
            return read_private(path)
        except FileNotFoundError:
            continue
    return None


def unlock_expiry() -> int | None:
    now = int(time.time())
    valid = [expiry for expiry, _ in _cache_files() if expiry > now]
    return max(valid) if valid else None


def unlock(seconds: int) -> int:
    """Decrypt identity.age once and keep it on tmpfs for `seconds`; returns the expiry time."""
    if paths.identity_file().exists():
        raise AgentKeysError("the identity is unattended (identity.txt); there is nothing to unlock")
    if not paths.identity_age_file().exists():
        raise AgentKeysError("no passphrase-protected identity; run: agent-keys init --passphrase")
    if not interactive():
        raise LockedError("unlocking needs a terminal to read the passphrase")
    directory = ensure_memory_dir(_cache_dir())
    identity = ageutil.decrypt_with_passphrase(paths.identity_age_file())
    lock()
    expiry = int(time.time()) + seconds
    path = directory / f"identity.{expiry}.{secrets.token_hex(4)}"
    write_private(path, identity)
    subprocess.Popen(
        ["sh", "-c", 'sleep "$1"; rm -f -- "$2"', "agent-keys-lock", str(seconds), str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return expiry


def lock() -> int:
    files = _cache_files()
    for _, path in files:
        path.unlink(missing_ok=True)
    return len(files)


def backup(out: Path) -> None:
    """Write a passphrase-protected copy of the identity for offline storage."""
    if not interactive():
        raise LockedError("a backup needs a terminal to read the new passphrase")
    ageutil.encrypt_with_passphrase(load(), out)
    out.chmod(0o600)
