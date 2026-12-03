"""Other machines that may use some of your credentials.

An enrolled node has its own age identity. Granting it a credential re-encrypts that credential to the node's
recipient as well as yours; `sync` copies only the granted credentials (and the user providers they need) to the
node over ssh, and removes credentials it synced earlier that are no longer granted.
"""

import io
import re
import socket
import subprocess
import tarfile
import time
from collections.abc import Callable

from . import config, identity, providers, store, tomlw
from .config import Config, Node
from .errors import AgentKeysError, UsageError

NODE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
Runner = Callable[[str, bytes], subprocess.CompletedProcess]


def validate_node_name(name: str) -> str:
    if not NODE_NAME.match(name) or name == store.SELF:
        raise UsageError(f"invalid node name {name!r}: use lowercase letters, digits, '.', '_' or '-'")
    return name


def get(cfg: Config, name: str) -> Node:
    if name not in cfg.nodes:
        raise AgentKeysError(f"no node named {name!r}; see: agent-keys node list")
    return cfg.nodes[name]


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


def _reencrypt(cfg: Config, names: list[str]) -> None:
    ident = identity.load()
    for name in names:
        store.reencrypt(name, cfg, ident)


def grant(cfg: Config, node_name: str, names: list[str]) -> list[str]:
    node = get(cfg, node_name)
    for name in names:
        store.load_meta(name)
    added = [n for n in names if n not in node.credentials]
    node.credentials = sorted(set(node.credentials) | set(names))
    config.save(cfg)
    if node.recipient:
        _reencrypt(cfg, added)
    return added


def revoke(cfg: Config, node_name: str, names: list[str]) -> list[str]:
    node = get(cfg, node_name)
    removed = [n for n in names if n in node.credentials]
    node.credentials = [n for n in node.credentials if n not in names]
    config.save(cfg)
    if node.recipient:
        _reencrypt(cfg, [n for n in removed if store.exists(n)])
    return removed


def remove(cfg: Config, node_name: str) -> list[str]:
    node = get(cfg, node_name)
    names = list(node.credentials)
    del cfg.nodes[node_name]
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


def build_sync(cfg: Config, node: Node) -> tuple[str, bytes, list[str]]:
    """Return the remote script, the tar payload, and the credentials it carries."""
    hub = hub_name()
    names = sorted(n for n in node.credentials if store.exists(n))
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
    keep = " ".join(names)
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
if [ ! -e "$cfg/identity.txt" ] && [ ! -e "$cfg/identity.age" ]; then
  echo "warning: no identity on this node; run: agent-keys init --passphrase" >&2
fi
echo "synced {len(names)} credential(s) from {hub}"
"""
    return script, buffer.getvalue(), names


def sync(cfg: Config, node_name: str, runner: Runner | None = None) -> str:
    node = get(cfg, node_name)
    if node.trust != "enrolled":
        hint = "use runas --on" if node.trust == "push" else "it fetches credentials from the broker"
        raise AgentKeysError(f"node {node.name!r} is a {node.trust} node and stores nothing ({hint})")
    if runner is None:
        if not node.ssh:
            raise AgentKeysError(f"node {node.name!r} has no ssh alias; set one with: agent-keys node add ... --ssh")
        runner = ssh_runner(node.ssh)
    script, payload, _ = build_sync(cfg, node)
    proc = runner(script, payload)
    out = proc.stdout.decode(errors="replace").strip()
    err = proc.stderr.decode(errors="replace").strip()
    if proc.returncode != 0:
        raise AgentKeysError(f"sync to {node.name} failed: {err.splitlines()[-1] if err else proc.returncode}")
    return "\n".join(x for x in (out, err) if x)


def describe(node: Node) -> str:
    target = node.ssh or "-"
    recipient = (node.recipient[:12] + "...") if node.recipient else "-"
    creds = ", ".join(node.credentials) or "-"
    return f"{node.name:16} {node.trust:9} ssh: {target:16} recipient: {recipient:15} credentials: {creds}"
