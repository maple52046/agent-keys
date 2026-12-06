"""Default credentials per tool, and the shims that apply them.

Resolution order, first match wins:
  1. AGENT_KEYS_DEFAULT_<TOOL> in the environment (a delegating agent can set it for one job);
  2. [defaults] in the nearest .agent-keys.toml in the working directory or a parent (names only, safe to commit);
  3. [defaults] in ~/.config/agent-keys/config.toml.
The value "none" means "no credential": the tool runs with its own login.
"""

import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

from . import config, paths, tools
from .config import Config
from .errors import AgentKeysError, UsageError

PROJECT_FILE = ".agent-keys.toml"
NONE = "none"
SHIM_MARKER = "# agent-keys shim"


def env_var(tool: str) -> str:
    return "AGENT_KEYS_DEFAULT_" + re.sub(r"[^A-Z0-9]", "_", tool.upper())


def project_file(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        candidate = directory / PROJECT_FILE
        if candidate.is_file():
            return candidate
    return None


def _project_defaults(path: Path) -> dict[str, str]:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AgentKeysError(f"{path}: {exc}") from None
    return {k: str(v) for k, v in raw.get("defaults", {}).items()}


def resolve(tool: str | None, cwd: Path, cfg: Config) -> tuple[str | None, str]:
    """Return (credential or None, where the answer came from)."""
    if tool is None:
        return None, "no tool"
    var = env_var(tool)
    if var in os.environ:
        return _value(os.environ[var]), f"environment {var}"
    if (found := project_file(cwd)) is not None:
        project = _project_defaults(found)
        if tool in project:
            return _value(project[tool]), f"project {found}"
    if tool in cfg.defaults:
        return _value(cfg.defaults[tool]), f"user config {paths.config_file()}"
    return None, "not set"


def _value(raw: str) -> str | None:
    value = raw.strip()
    return None if value in ("", NONE) else value


def default_shim_dir() -> Path:
    return paths.data_dir() / "shims"


def shim_dirs(cfg: Config) -> list[str]:
    return [d for d in {cfg.shim_dir, str(default_shim_dir())} if d]


def shim_script(runas: str, command: str) -> str:
    return f"""#!/bin/sh
{SHIM_MARKER}: runs {command} with its default credential, if one is set (agent-keys default list)
exec '{runas}' --shim '{command}' "$@"
"""


def is_shim(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return SHIM_MARKER.encode() in fh.read(256)
    except OSError:
        return False


def runas_path() -> str:
    """The runas executable that shims call: next to the running program, in the checkout, or on PATH."""
    candidates = [Path(sys.argv[0]).resolve().parent / "runas", Path(__file__).resolve().parents[2] / "bin" / "runas"]
    found = next((str(c) for c in candidates if c.is_file()), None) or shutil.which("runas")
    if not found:
        raise AgentKeysError("cannot find the runas executable; install agent-keys with install.sh")
    if "'" in found:
        raise AgentKeysError(f"the path of runas contains a quote: {found}")
    return found


def install_shims(cfg: Config, directory: Path, tool_names: list[str]) -> list[Path]:
    """Write shims for every executable of the given tools and record the shim directory in config.toml."""
    paths.ensure_private_dir(directory)
    table = tools.table(cfg)
    runas = runas_path()
    written = []
    for tool in tool_names:
        if tool not in table:
            raise UsageError(f"unknown tool {tool!r}")
        for executable in table[tool]:
            shim = directory / executable
            if shim.exists() and not is_shim(str(shim)):
                raise AgentKeysError(f"{shim} exists and is not an agent-keys shim")
            content = shim_script(runas, executable)
            if not shim.exists() or shim.read_text() != content:
                shim.write_text(content)
                shim.chmod(0o755)
            written.append(shim)
    if cfg.shim_dir != str(directory):
        cfg.shim_dir = str(directory)
        config.save(cfg)
    return written
