"""Where agent-keys keeps its files. Every location can be overridden with an AGENT_KEYS_* variable."""

import contextlib
import os
from pathlib import Path

APP = "agent-keys"


def _dir(override: str, xdg: str, fallback: str) -> Path:
    if value := os.environ.get(override):
        return Path(value)
    if value := os.environ.get(xdg):
        return Path(value) / APP
    return Path.home() / fallback / APP


def config_dir() -> Path:
    return _dir("AGENT_KEYS_CONFIG_DIR", "XDG_CONFIG_HOME", ".config")


def data_dir() -> Path:
    return _dir("AGENT_KEYS_DATA_DIR", "XDG_DATA_HOME", ".local/share")


def state_dir() -> Path:
    return _dir("AGENT_KEYS_STATE_DIR", "XDG_STATE_HOME", ".local/state")


def runtime_dir() -> Path:
    if value := os.environ.get("AGENT_KEYS_RUNTIME_DIR"):
        return Path(value)
    if value := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(value) / APP
    return Path("/dev/shm") / f"{APP}-{os.getuid()}"  # noqa: S108 - created 0700; tmpfs is verified before use


def config_file() -> Path:
    return config_dir() / "config.toml"


def identity_file() -> Path:
    return config_dir() / "identity.txt"


def identity_age_file() -> Path:
    return config_dir() / "identity.age"


def identity_pub_file() -> Path:
    return config_dir() / "identity.pub"


def providers_dir() -> Path:
    return config_dir() / "providers.d"


def creds_dir() -> Path:
    return data_dir() / "creds"


def usage_log() -> Path:
    return state_dir() / "usage.jsonl"


def ensure_private_dir(path: Path) -> Path:
    """Create `path` and any missing parents with mode 0700 (mkdir(parents=True) would apply the umask)."""
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        with contextlib.suppress(FileExistsError):
            directory.mkdir(mode=0o700)
        directory.chmod(0o700)
    path.chmod(0o700)
    return path
