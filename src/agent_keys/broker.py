"""Broker: let machines that can reach the hub fetch granted credentials on demand.

On the hub, each such machine gets a dedicated ssh key whose authorized_keys entry forces
`agent-keys broker serve --node <name>`. That command answers two requests, `list` and `get <credential>`, only for
credentials granted to the node or named by its workspace mappings, and records every request in an audit log. On
the machine, runas asks the broker for any credential that is not in its local store; nothing is written to its disk.
"""

import datetime as dt
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from . import config, paths, policy, providers, store
from .errors import AgentKeysError, UsageError


def audit_log() -> Path:
    return paths.state_dir() / "broker.jsonl"


def _audit(node: str, request: str, credential: str, result: str) -> None:
    entry = {
        "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "node": node,
        "request": request,
        "credential": credential,
        "result": result,
        "client": (os.environ.get("SSH_CLIENT") or "").split(" ")[0],
    }
    paths.ensure_private_dir(paths.state_dir())
    with open(audit_log(), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _provider_document(name: str) -> dict:
    provider = providers.get(name)
    return {"name": provider.name, "builtin": provider.builtin, "text": provider.source.read_text()}


def serve(node_name: str, request: str) -> tuple[int, str]:
    """Answer one broker request from `node_name`; returns (exit code, JSON line)."""
    try:
        words = shlex.split(request)
    except ValueError:
        words = []
    cfg = config.load()
    node = cfg.nodes.get(node_name)
    if node is None:
        _audit(node_name, request, "", "unknown node")
        return 1, json.dumps({"error": f"unknown node {node_name!r}"})
    allowed = node.synced_credentials()
    if words == ["list"]:
        metas = [store.load_meta(n).to_toml() for n in sorted(allowed) if store.exists(n)]
        _audit(node_name, "list", "", "ok")
        return 0, json.dumps({"credentials": metas})
    if len(words) == 2 and words[0] == "get" and store.NAME_RE.match(words[1]):
        name = words[1]
        if name not in allowed or not store.exists(name):
            _audit(node_name, "get", name, "denied")
            return 1, json.dumps({"error": f"credential {name!r} is not granted to {node_name}"})
        try:
            meta = store.load_meta(name)
            secret = store.read_secret(name)
            document = {
                "meta": meta.to_toml(),
                "provider": _provider_document(meta.provider),
                "vars": node.provider_vars.get(meta.provider, {}),
                "secret": secret,
            }
        except AgentKeysError as exc:
            _audit(node_name, "get", name, f"error: {exc}")
            return 1, json.dumps({"error": str(exc)})
        _audit(node_name, "get", name, "ok")
        return 0, json.dumps(document)
    _audit(node_name, request[:80], "", "bad request")
    return 1, json.dumps({"error": "unsupported request; use: list | get <credential>"})


def serve_main(node_name: str) -> int:
    code, line = serve(node_name, os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    sys.stdout.write(line + "\n")
    return code


def authorized_keys_line(node_name: str, public_key: str, agent_keys_path: str) -> str:
    key = public_key.strip()
    if not key.startswith(("ssh-", "ecdsa-", "sk-")) or "\n" in key:
        raise UsageError("expected one OpenSSH public key line, such as the contents of id_ed25519.pub")
    if '"' in agent_keys_path:
        raise UsageError(f"the agent-keys path contains a quote: {agent_keys_path}")
    return f'command="{agent_keys_path} broker serve --node {node_name}",restrict {key}'


def _ssh_command(alias: str) -> list[str]:
    command = ["ssh", "-o", "BatchMode=yes", "-T"]
    if key := config.load().broker.get("identity"):
        command += ["-i", key, "-o", "IdentitiesOnly=yes"]
    return [*command, alias]


def _request(alias: str, request: str) -> dict:
    proc = subprocess.run(
        [*_ssh_command(alias), request], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    try:
        document = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        detail = proc.stderr.strip().splitlines()
        raise AgentKeysError(f"broker {alias} did not answer: {detail[-1] if detail else proc.returncode}") from None
    if "error" in document:
        raise AgentKeysError(f"broker {alias}: {document['error']}")
    return document


def fetch(alias: str, name: str) -> tuple[store.Meta, providers.Provider, dict[str, str], str]:
    """Ask the broker for a credential: (metadata, provider, the broker's variables for us, secret)."""
    policy.check(name)
    document = _request(alias, f"get {name}")
    meta = store.Meta.from_toml(document["meta"])
    spec = document["provider"]
    local = providers.load_all().get(spec["name"])
    if local is not None and local.builtin and spec.get("builtin"):
        provider = local
    else:
        provider = providers.parse_text(spec["text"], Path(f"broker:{alias}") / f"{spec['name']}.toml")
    raw = document["secret"].encode()
    secret = store.normalize_secret(raw, multiline=b"\n" in raw.strip()).decode()
    return meta, provider, dict(document.get("vars", {})), secret


def list_remote(alias: str) -> list[store.Meta]:
    return [store.Meta.from_toml(m) for m in _request(alias, "list")["credentials"]]


def use(alias: str | None, identity_file: str | None = None) -> None:
    """Point this machine at a broker (ssh alias or user@host, optionally a dedicated key), or clear it."""
    cfg = config.load()
    cfg.broker = {}
    if alias:
        cfg.broker["ssh"] = alias
        if identity_file:
            cfg.broker["identity"] = str(Path(identity_file).expanduser())
    config.save(cfg)
