"""Other machines that may use some of your credentials.

An enrolled node has its own age identity. Granting it a credential re-encrypts that credential to the node's
recipient as well as yours; `sync` copies only the granted credentials and those its workspace mappings name (and
the user providers they need) to the node over ssh, writes the mappings to the node's workspaces.d/<hub>.toml,
installs shims for the mapped tools, and removes credentials it synced earlier that are no longer needed.
"""

import io
import re
import shlex
import socket
import subprocess
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import config, identity, providers, store, tomlw, workspaces
from .config import Config, Node
from .errors import AgentKeysError, UsageError

NODE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
Runner = Callable[[str, bytes], subprocess.CompletedProcess]


def validate_node_name(name: str) -> str:
    if not NODE_NAME.match(name) or name == store.SELF:
        raise UsageError(f"invalid node name {name!r}: use lowercase letters, digits, '.', '_' or '-'")
    return name


def get(cfg: Config, name: str) -> Node:
    """A node by its name or its ssh target."""
    return config.get_node(cfg, name)


def ssh_runner(alias: str) -> Runner:
    def run(script: str, payload: bytes) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", alias, script], input=payload, capture_output=True, check=False
        )

    return run


def fetch_recipient(alias: str) -> str:
    script = 'PATH="$HOME/.local/bin:$PATH" agent-keys recipient'
    proc = ssh_runner(alias)(script, b"")
    value = proc.stdout.decode(errors="replace").strip()
    if proc.returncode != 0 or not value.startswith("age1"):
        detail = proc.stderr.decode(errors="replace").strip().splitlines()
        raise AgentKeysError(
            f"could not read the recipient from {alias}: {detail[-1] if detail else 'no output'} "
            "(is agent-keys installed and initialised there?)"
        )
    return value


def add(cfg: Config, name: str, recipient: str, ssh: str, trust: str) -> Node:
    validate_node_name(name)
    if name in cfg.nodes:
        raise AgentKeysError(f"node {name!r} already exists")
    if trust not in config.TRUST_LEVELS:
        raise UsageError(f"trust must be one of {', '.join(config.TRUST_LEVELS)}")
    if trust == "enrolled" and not recipient.startswith("age1"):
        raise UsageError("an enrolled node needs an age recipient (age1...)")
    node = Node(name=name, recipient=recipient, ssh=ssh, trust=trust)
    cfg.nodes[name] = node
    config.save(cfg)
    return node


def set_trust(cfg: Config, node_name: str, trust: str, recipient: str = "") -> tuple[Node, str]:
    """Change how a node gets credentials, keeping its ssh target, grants, variables and mappings.

    Returns the node and its previous trust. Becoming enrolled needs a recipient (given, or the one already
    recorded) and re-encrypts the node's credentials to it; leaving enrolled drops the recipient and re-encrypts
    them without it.
    """
    node = get(cfg, node_name)
    if trust not in config.TRUST_LEVELS:
        raise UsageError(f"trust must be one of {', '.join(config.TRUST_LEVELS)}")
    if trust == "push" and any(node.workspaces.values()):
        raise UsageError(
            f"node {node.name!r} has workspace mappings, which a push node cannot use; "
            f"remove them first (agent-keys workspace list --node {node.name})"
        )
    new_recipient = recipient or (node.recipient if trust == "enrolled" else "")
    if trust == "enrolled" and not new_recipient.startswith("age1"):
        raise UsageError("an enrolled node needs an age recipient (age1...); pass --recipient or --fetch-recipient")
    previous, old_recipient = node.trust, node.recipient
    node.trust, node.recipient = trust, new_recipient
    config.save(cfg)
    if old_recipient != new_recipient:
        _reencrypt(cfg, sorted(n for n in node.synced_credentials() if store.exists(n)))
    return node, previous


def _reencrypt(cfg: Config, names: list[str]) -> None:
    ident = identity.load()
    for name in names:
        store.reencrypt(name, cfg, ident)


def reencrypt_changed(cfg: Config, node: Node, before: set[str]) -> None:
    """Re-encrypt the credentials a change of the node's grants or mappings added or dropped."""
    if node.recipient:
        changed = before ^ node.synced_credentials()
        _reencrypt(cfg, sorted(n for n in changed if store.exists(n)))


def grant(cfg: Config, node_name: str, names: list[str]) -> list[str]:
    node = get(cfg, node_name)
    for name in names:
        store.load_meta(name)
    added = [n for n in names if n not in node.credentials]
    before = node.synced_credentials()
    node.credentials = sorted(set(node.credentials) | set(names))
    config.save(cfg)
    reencrypt_changed(cfg, node, before)
    return added


def revoke(cfg: Config, node_name: str, names: list[str]) -> list[str]:
    node = get(cfg, node_name)
    removed = [n for n in names if n in node.credentials]
    before = node.synced_credentials()
    node.credentials = [n for n in node.credentials if n not in names]
    config.save(cfg)
    reencrypt_changed(cfg, node, before)
    return removed


def remove(cfg: Config, node_name: str) -> list[str]:
    node = get(cfg, node_name)
    names = sorted(node.synced_credentials())
    del cfg.nodes[node.name]
    config.save(cfg)
    if node.recipient:
        _reencrypt(cfg, [n for n in names if store.exists(n)])
    return names


def hub_name() -> str:
    return re.sub(r"[^a-z0-9._-]", "-", socket.gethostname().lower()) or "hub"


def _add_file(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(data))


def _workspaces_file(cfg: Config, hub: str, node: Node) -> bytes:
    doc: dict = {"hub": hub, "node": node.name}
    mapped = {tool for tools in node.workspaces.values() for tool in tools}
    # Tools defined in the hub's [tools] travel with the mappings, so the node knows their executables.
    if defined := {tool: list(cfg.tools[tool]) for tool in sorted(mapped) if tool in cfg.tools}:
        doc["tools"] = defined
    doc["workspaces"] = config.workspaces_toml(node.workspaces)
    return tomlw.dumps(doc).encode()


def _shim_tools(node: Node) -> list[str]:
    return sorted({tool for tools in node.workspaces.values() for tool, cred in tools.items() if cred != "none"})


def build_sync(cfg: Config, node: Node) -> tuple[str, bytes, list[str]]:
    """Return the remote script, the tar payload, and the credentials it carries (none for a broker node)."""
    hub = hub_name()
    stores = node.trust == "enrolled"
    names = sorted(n for n in node.synced_credentials() if store.exists(n)) if stores else []
    stale = [n for n in names if node.name not in store.load_meta(n).recipients]
    if stale:
        _reencrypt(cfg, stale)
    user_providers = {}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name in names:
            meta = store.load_meta(name)
            meta.synced_from = hub
            _add_file(tar, f"creds/{name}.age", store.secret_path(name).read_bytes())
            _add_file(tar, f"creds/{name}.toml", tomlw.dumps(meta.to_toml()).encode())
            provider = providers.get(meta.provider)
            if not provider.builtin:
                user_providers[provider.source.name] = provider.source.read_bytes()
        for filename, data in sorted(user_providers.items()):
            _add_file(tar, f"providers.d/{filename}", data)
        _add_file(tar, "manifest", ("\n".join(names) + "\n").encode() if names else b"")
        if any(node.workspaces.values()):
            _add_file(tar, "workspaces.toml", _workspaces_file(cfg, hub, node))
    keep = " ".join(names)
    mappings = sum(len(t) for t in node.workspaces.values())
    shim_tools = _shim_tools(node)
    shims = ""
    if shim_tools:
        # A login shell, so the PATH check in `shim install` sees what the user's shells and agents see.
        install = (
            'PATH="$PATH:$HOME/.local/bin"; if command -v agent-keys >/dev/null 2>&1; '
            f"then agent-keys shim install {' '.join(shim_tools)}; "
            'else echo "warning: agent-keys is not on PATH on this node; install it to get the shims" >&2; fi'
        )
        shims = (
            f'"${{SHELL:-/bin/sh}}" -lc {shlex.quote(install)} </dev/null || echo "warning: shim install failed" >&2'
        )
    if stores:
        check = (
            'if [ ! -e "$cfg/identity.txt" ] && [ ! -e "$cfg/identity.age" ]; then\n'
            '  echo "warning: no identity on this node; run: agent-keys init --passphrase" >&2\n'
            "fi\n"
            f'echo "synced {len(names)} credential(s) from {hub}"'
        )
    else:
        check = (
            "if ! grep -qs '^\\[broker\\]' \"$cfg/config.toml\"; then\n"
            '  echo "warning: this node has no broker; run: agent-keys broker use <hub> --identity <key>" >&2\n'
            "fi\n"
            f'echo "synced the workspace mappings from {hub}; the broker serves their credentials"'
        )
    script = f"""set -eu
umask 077
cfg="${{AGENT_KEYS_CONFIG_DIR:-${{XDG_CONFIG_HOME:-$HOME/.config}}/agent-keys}}"
data="${{AGENT_KEYS_DATA_DIR:-${{XDG_DATA_HOME:-$HOME/.local/share}}/agent-keys}}"
mkdir -p "$cfg/providers.d" "$data/creds"
chmod 700 "$cfg" "$cfg/providers.d" "$data" "$data/creds"
tmp=$(mktemp -d "$data/.sync.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
tar -C "$tmp" -xf -
manifest="$data/creds/.synced-from-{hub}"
keep=" {keep} "
if [ -f "$manifest" ]; then
  while IFS= read -r n; do
    case "$n" in ""|*[!a-z0-9._-]*) continue ;; esac
    case "$keep" in *" $n "*) ;; *) rm -f "$data/creds/$n.age" "$data/creds/$n.toml"; echo "removed $n";; esac
  done < "$manifest"
fi
for f in "$tmp"/creds/* "$tmp"/providers.d/*; do
  [ -e "$f" ] || continue
  case "$f" in *"/providers.d/"*) mv -f "$f" "$cfg/providers.d/" ;; *) mv -f "$f" "$data/creds/" ;; esac
done
mv -f "$tmp/manifest" "$manifest"
ws="$cfg/{workspaces.SYNCED_DIR}/{hub}.toml"
if [ -f "$tmp/workspaces.toml" ]; then
  mkdir -p "$cfg/{workspaces.SYNCED_DIR}"
  chmod 700 "$cfg/{workspaces.SYNCED_DIR}"
  mv -f "$tmp/workspaces.toml" "$ws"
  echo "workspace mappings: {mappings}"
elif [ -f "$ws" ]; then
  rm -f "$ws"
  echo "removed the workspace mappings from {hub}"
fi
{shims}
{check}
"""
    return script, buffer.getvalue(), names


@dataclass
class SyncResult:
    node: str
    ok: bool = False
    credentials: list[str] = field(default_factory=list)
    workspaces: int = 0
    removed: list[str] = field(default_factory=list)
    output: str = ""
    error: str = ""


def sync(cfg: Config, node_name: str, runner: Runner | None = None) -> SyncResult:
    node = get(cfg, node_name)
    if node.trust == "push":
        raise AgentKeysError(f"node {node.name!r} is a push node and stores nothing (use runas --on)")
    if runner is None:
        if not node.ssh:
            raise AgentKeysError(f"node {node.name!r} has no ssh alias; set one with: agent-keys node add ... --ssh")
        runner = ssh_runner(node.ssh)
    script, payload, names = build_sync(cfg, node)
    proc = runner(script, payload)
    out = proc.stdout.decode(errors="replace").strip()
    err = proc.stderr.decode(errors="replace").strip()
    if proc.returncode != 0:
        raise AgentKeysError(f"sync to {node.name} failed: {err.splitlines()[-1] if err else proc.returncode}")
    missing = sorted(n for n in node.synced_credentials() if not store.exists(n))
    lines = [x for x in (out, err) if x]
    lines += [f"warning: {n} is granted or mapped to {node.name} but not in this store" for n in missing]
    removed = [line[len("removed ") :] for line in out.splitlines() if re.fullmatch(r"removed [a-z0-9._-]+", line)]
    return SyncResult(
        node=node.name,
        ok=True,
        credentials=names,
        workspaces=sum(len(t) for t in node.workspaces.values()),
        removed=removed,
        output="\n".join(lines),
    )


def sync_targets(cfg: Config) -> list[str]:
    """The nodes `node sync --all` visits: enrolled nodes, and broker nodes the hub can reach or has mappings for."""
    return sorted(
        name
        for name, node in cfg.nodes.items()
        if node.trust == "enrolled" or (node.trust == "broker" and (node.ssh or any(node.workspaces.values())))
    )


def describe(node: Node) -> str:
    target = node.ssh or "-"
    recipient = (node.recipient[:12] + "...") if node.recipient else "-"
    creds = ", ".join(node.credentials) or "-"
    line = f"{node.name:16} {node.trust:9} ssh: {target:16} recipient: {recipient:15} credentials: {creds}"
    if mapped := sum(len(t) for t in node.workspaces.values()):
        line += f"  workspace mappings: {mapped}"
    return line
