"""Workspace mappings: the credential a tool uses under a directory, declared in config.toml instead of the project.

    [workspaces."~/workspaces/<project>"]          # this machine
    gh = "<cred>"

    [nodes.<node>.workspaces."~/workspaces/<project>"]   # a node; `agent-keys node sync` deploys it
    gh = "<cred>"

Paths keep their `~` and are expanded on the machine that uses them. A node receives its mappings in
workspaces.d/<hub>.toml, which sync rewrites (or deletes) every time; the node's own [workspaces] win over it.
"""

import os
import posixpath
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import config, paths
from .config import Config
from .errors import AgentKeysError, UsageError

SYNCED_DIR = "workspaces.d"


@dataclass
class Mapping:
    path: str
    tools: dict[str, str]
    hub: str = ""
    node: str = ""

    @property
    def label(self) -> str:
        origin = f"synced from {self.hub}" if self.hub else "user config"
        return f"workspace {self.path} ({origin})"

    def missing(self, tool: str, cred: str) -> str:
        """The error for a mapped credential that is not on this machine, with the command that fixes it."""
        if self.hub:
            fix = f"on {self.hub} run: agent-keys node sync {self.node or '<this node>'}"
            return f"{self.label} maps {tool} to {cred}, which is not on this machine; {fix}"
        return (
            f"{self.label} maps {tool} to {cred}, which is not in the store; add it with "
            f"`agent-keys add {cred} --provider <provider>`, or remove the mapping with "
            f"`agent-keys workspace unset '{self.path}' {tool}`"
        )


def normalize(raw: str) -> str:
    """The stored form of a workspace path: `~`, `~/...` or absolute, without a trailing slash or `..`."""
    value = raw.strip()
    if value == "~" or value.startswith("~/"):
        rest = posixpath.normpath(value[1:] or "/")
        return "~" if rest == "/" else "~" + rest
    if value.startswith("/"):
        return posixpath.normpath(value)
    if value.startswith("~"):
        raise UsageError(f"workspace path {raw!r}: use ~/... (the current user's home), not ~user")
    raise UsageError(f"workspace path {raw!r} must be absolute or start with ~/ (quote it so the shell keeps the ~)")


def expand(path: str) -> Path:
    return Path(os.path.expanduser(path)).resolve()


def synced_dir() -> Path:
    return paths.config_dir() / SYNCED_DIR


def synced() -> list[Mapping]:
    """Mappings that hubs deployed to this machine with node sync."""
    directory = synced_dir()
    if not directory.is_dir():
        return []
    result = []
    for file in sorted(directory.glob("*.toml")):
        try:
            raw = tomllib.loads(file.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise AgentKeysError(f"{file}: {exc}") from None
        hub, node = str(raw.get("hub", file.stem)), str(raw.get("node", ""))
        for path, tools in raw.get("workspaces", {}).items():
            result.append(Mapping(path, {k: str(v) for k, v in tools.items()}, hub=hub, node=node))
    return result


def synced_tools() -> dict[str, list[str]]:
    """Tool definitions (tool = executables) that hubs deployed with their mappings."""
    directory = synced_dir()
    result: dict[str, list[str]] = {}
    for file in sorted(directory.glob("*.toml")) if directory.is_dir() else []:
        try:
            raw = tomllib.loads(file.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise AgentKeysError(f"{file}: {exc}") from None
        for tool, executables in raw.get("tools", {}).items():
            result.setdefault(tool, [str(e) for e in executables])
    return result


def local(cfg: Config) -> list[Mapping]:
    """This machine's mappings: its own config first, so they win over synced ones for the same path."""
    return [Mapping(path, tools) for path, tools in cfg.workspaces.items()] + synced()


def match(tool: str, cwd: Path, cfg: Config) -> Mapping | None:
    """The mapping for `tool` whose directory is the longest one containing `cwd` (whole path components)."""
    here = cwd.resolve()
    best: tuple[int, Mapping] | None = None
    for mapping in local(cfg):
        if tool not in mapping.tools:
            continue
        root = expand(mapping.path)
        if here != root and root not in here.parents:
            continue
        depth = len(root.parts)
        if best is None or depth > best[0]:
            best = (depth, mapping)
    return best[1] if best else None


def scope(cfg: Config, node_name: str | None) -> dict[str, dict[str, str]]:
    if node_name is None:
        return cfg.workspaces
    node = config.get_node(cfg, node_name)
    if node.trust == "push":
        raise UsageError(
            f"node {node.name!r} is a push node and runs nothing on its own; workspace mappings need an enrolled "
            "or broker node"
        )
    return node.workspaces


def set_mapping(cfg: Config, node_name: str | None, path: str, tool: str, cred: str) -> tuple[str, str | None]:
    """Record the mapping; return the normalized path and the credential it replaced."""
    key = normalize(path)
    tools = scope(cfg, node_name).setdefault(key, {})
    previous = tools.get(tool)
    tools[tool] = cred
    return key, previous


def unset_mapping(cfg: Config, node_name: str | None, path: str, tool: str | None) -> tuple[str, dict[str, str]]:
    """Remove one tool of a mapping, or the whole path; return the normalized path and what was removed."""
    key = normalize(path)
    table = scope(cfg, node_name)
    tools = table.get(key, {})
    if tool is None:
        removed = table.pop(key, {})
    else:
        removed = {tool: tools.pop(tool)} if tool in tools else {}
        if not tools:
            table.pop(key, None)
    return key, removed


def rows(cfg: Config, node_name: str | None = None, everything: bool = False) -> list[dict]:
    """Mappings as rows of node, path, tool, credential and source: here (own and synced), one node, or all."""
    result = []

    def add(node: str | None, mappings: list[Mapping], source: str | None = None) -> None:
        for mapping in mappings:
            for tool, cred in sorted(mapping.tools.items()):
                origin = source or (f"synced from {mapping.hub}" if mapping.hub else "user config")
                result.append({"node": node, "path": mapping.path, "tool": tool, "credential": cred, "source": origin})

    if node_name is None:
        add(None, sorted(local(cfg), key=lambda m: (m.path, m.hub)))
    if everything:
        targets = [cfg.nodes[name] for name in sorted(cfg.nodes)]
    else:
        targets = [] if node_name is None else [config.get_node(cfg, node_name)]
        if targets:
            scope(cfg, node_name)
    for node in targets:
        add(node.name, [Mapping(p, t) for p, t in sorted(node.workspaces.items())], "hub config")
    return result
