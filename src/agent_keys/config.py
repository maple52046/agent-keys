"""User configuration: ~/.config/agent-keys/config.toml. It holds names and public keys only, never secrets."""

import tomllib
from dataclasses import dataclass, field

from . import paths, tomlw
from .errors import AgentKeysError
from .fsutil import write_private

TRUST_LEVELS = ("enrolled", "push", "broker")


@dataclass
class Node:
    name: str
    recipient: str = ""
    ssh: str = ""
    trust: str = "enrolled"
    credentials: list[str] = field(default_factory=list)
    provider_vars: dict[str, dict[str, str]] = field(default_factory=dict)
    workspaces: dict[str, dict[str, str]] = field(default_factory=dict)

    def mapped_credentials(self) -> set[str]:
        """Credentials the node's workspace mappings name: sync copies them without a grant."""
        return {cred for tools in self.workspaces.values() for cred in tools.values() if cred != "none"}

    def synced_credentials(self) -> set[str]:
        return set(self.credentials) | self.mapped_credentials()

    def to_toml(self) -> dict:
        doc: dict = {
            "recipient": self.recipient,
            "ssh": self.ssh,
            "trust": self.trust,
            "credentials": sorted(set(self.credentials)),
        }
        if any(self.provider_vars.values()):
            doc["provider_vars"] = {k: dict(sorted(v.items())) for k, v in sorted(self.provider_vars.items()) if v}
        if any(self.workspaces.values()):
            doc["workspaces"] = workspaces_toml(self.workspaces)
        return doc


def workspaces_toml(workspaces: dict[str, dict[str, str]]) -> dict:
    return {path: dict(sorted(tools.items())) for path, tools in sorted(workspaces.items()) if tools}


def _workspaces(raw: dict, where: str) -> dict[str, dict[str, str]]:
    result = {}
    for path, tools in raw.items():
        if not isinstance(tools, dict):
            raise AgentKeysError(f"{where}: workspaces.{path!r} must be a table of tool = credential")
        result[path] = {tool: str(cred) for tool, cred in tools.items()}
    return result


@dataclass
class Config:
    defaults: dict[str, str] = field(default_factory=dict)
    tools: dict[str, list[str]] = field(default_factory=dict)
    nodes: dict[str, Node] = field(default_factory=dict)
    broker: dict[str, str] = field(default_factory=dict)
    shim_dir: str = ""
    provider_vars: dict[str, dict[str, str]] = field(default_factory=dict)
    workspaces: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_toml(self) -> dict:
        doc: dict = {}
        if self.shim_dir:
            doc["shim_dir"] = self.shim_dir
        if self.defaults:
            doc["defaults"] = dict(sorted(self.defaults.items()))
        if any(self.workspaces.values()):
            doc["workspaces"] = workspaces_toml(self.workspaces)
        if any(self.provider_vars.values()):
            doc["provider_vars"] = {k: dict(sorted(v.items())) for k, v in sorted(self.provider_vars.items()) if v}
        if self.tools:
            doc["tools"] = {k: list(v) for k, v in sorted(self.tools.items())}
        if self.broker:
            doc["broker"] = dict(self.broker)
        if self.nodes:
            doc["nodes"] = {name: node.to_toml() for name, node in sorted(self.nodes.items())}
        return doc


def load() -> Config:
    path = paths.config_file()
    if not path.exists():
        return Config()
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise AgentKeysError(f"{path}: {exc}") from None
    nodes = {}
    for name, item in raw.get("nodes", {}).items():
        trust = item.get("trust", "enrolled")
        if trust not in TRUST_LEVELS:
            raise AgentKeysError(f"{path}: node {name}: trust must be one of {', '.join(TRUST_LEVELS)}")
        nodes[name] = Node(
            name=name,
            recipient=item.get("recipient", ""),
            ssh=item.get("ssh", ""),
            trust=trust,
            credentials=list(item.get("credentials", [])),
            provider_vars={
                p: {k: str(v) for k, v in values.items()} for p, values in item.get("provider_vars", {}).items()
            },
            workspaces=_workspaces(item.get("workspaces", {}), f"{path}: node {name}"),
        )
    return Config(
        defaults={k: str(v) for k, v in raw.get("defaults", {}).items()},
        tools={k: [str(x) for x in v] for k, v in raw.get("tools", {}).items()},
        nodes=nodes,
        broker={k: str(v) for k, v in raw.get("broker", {}).items()},
        shim_dir=str(raw.get("shim_dir", "")),
        provider_vars={
            name: {k: str(v) for k, v in values.items()} for name, values in raw.get("provider_vars", {}).items()
        },
        workspaces=_workspaces(raw.get("workspaces", {}), str(path)),
    )


def _nodes_reached_at(cfg: Config, host: str) -> list[Node]:
    """Nodes whose ssh target is `host`, or `user@host`."""
    return [n for n in cfg.nodes.values() if n.ssh and host in (n.ssh, n.ssh.rpartition("@")[2])]


def find_node(cfg: Config, host: str) -> Node | None:
    """The node registered under `host`: by name, else by its ssh target (alias, address, or user@address)."""
    if host in cfg.nodes:
        return cfg.nodes[host]
    matches = _nodes_reached_at(cfg, host)
    return matches[0] if len(matches) == 1 else None


def get_node(cfg: Config, key: str) -> Node:
    """Like find_node, but explain what went wrong."""
    if (node := find_node(cfg, key)) is not None:
        return node
    if matches := _nodes_reached_at(cfg, key):
        names = ", ".join(sorted(n.name for n in matches))
        raise AgentKeysError(f"{key!r} is the ssh target of several nodes ({names}); name one of them")
    raise AgentKeysError(f"no node named or reached at {key!r}; see: agent-keys node list")


def save(cfg: Config) -> None:
    write_private(paths.config_file(), tomlw.dumps(cfg.to_toml()).encode())
