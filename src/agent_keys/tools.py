"""Known tools and the executables that belong to them. Extend with [tools] in config.toml."""

import os
from pathlib import Path

from . import workspaces
from .config import Config
from .errors import AgentKeysError

BUILTIN_TOOLS: dict[str, list[str]] = {
    "codex": ["codex"],
    "claude": ["claude"],
    "cursor": ["agent", "cursor-agent"],
    "gh": ["gh"],
    "git": ["git"],
}


def table(cfg: Config) -> dict[str, list[str]]:
    """Built-in tools, then those a hub synced with its workspace mappings, then this machine's [tools]."""
    merged = {k: list(v) for k, v in BUILTIN_TOOLS.items()}
    merged.update(workspaces.synced_tools())
    merged.update({k: list(v) for k, v in cfg.tools.items()})
    return merged


def tool_for_command(command: str, cfg: Config) -> str | None:
    base = os.path.basename(command)
    for tool, executables in table(cfg).items():
        if base in executables:
            return tool
    return None


def find_executable(command: str, skip_dirs: list[str] | None = None) -> str:
    """Locate a command like the shell would, ignoring `skip_dirs` (the shim directory)."""
    if "/" in command:
        if os.access(command, os.X_OK) and not os.path.isdir(command):
            return command
        raise AgentKeysError(f"{command}: not an executable file")
    skipped = {os.path.realpath(d) for d in skip_dirs or [] if d}
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        directory = entry or "."
        if os.path.realpath(directory) in skipped:
            continue
        candidate = Path(directory) / command
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise AgentKeysError(f"{command}: command not found")
