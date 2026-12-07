"""agent-keys: manage encrypted credentials."""

import argparse
import contextlib
import dataclasses
import datetime as dt
import getpass
import json
import os
import re
import shutil
import sys
import urllib.parse
from pathlib import Path

from . import (
    __version__,
    broker,
    config,
    defaults,
    identity,
    mint,
    nodes,
    paths,
    providers,
    proxy,
    session,
    skill,
    store,
    tools,
    workspaces,
)
from .errors import AgentKeysError, UsageError
from .fsutil import memory_fs_type


def _confirm(prompt: str, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise UsageError("confirmation needed; pass --yes")
    print(f"{prompt} [y/N] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        raise AgentKeysError("cancelled")


def _read_secret_input(name: str, from_file: str | None, multiline: bool = False) -> bytes:
    if from_file:
        path = Path(from_file)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise AgentKeysError(f"{path}: {exc.strerror}") from None
    if sys.stdin.isatty():
        if multiline:
            raise UsageError("this provider stores a multi-line secret; pass --from-file or pipe it on stdin")
        return getpass.getpass(f"secret for {name} (input hidden): ").encode()
    return sys.stdin.buffer.read()


def _meta_args(p: argparse.ArgumentParser, provider_required: bool) -> None:
    p.add_argument("--provider", required=provider_required, help="provider name (see: agent-keys providers)")
    p.add_argument("--owner", help="who the credential belongs to")
    p.add_argument("--purpose", help="what it is for")
    p.add_argument("--scope", action="append", dest="scopes", help="a scope or permission (repeatable)")
    p.add_argument("--expires", help="expiry date, YYYY-MM-DD")
    p.add_argument("--source", help="where it was created (URL or note)")
    p.add_argument("--revoke-url", help="where to revoke it")
    p.add_argument("--notes", help="free-form notes (no secrets)")
    p.add_argument(
        "--param", action="append", dest="params", metavar="KEY=VALUE",
        help="a non-secret setting the provider needs, such as app_id=123 (repeatable; KEY= removes it)",
    )  # fmt: skip


def _apply_meta(meta: store.Meta, args: argparse.Namespace) -> None:
    for attr in ("owner", "purpose", "source", "revoke_url", "notes"):
        value = getattr(args, attr, None)
        if value is not None:
            setattr(meta, attr, value)
    if getattr(args, "scopes", None) is not None:
        meta.scopes = [s for s in args.scopes if s]
    if getattr(args, "expires", None) is not None:
        meta.expires = store.validate_date(args.expires)
    for item in getattr(args, "params", None) or []:
        key, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[a-z0-9_-]+", key):
            raise UsageError(f"invalid --param {item!r}: use KEY=VALUE with a lowercase key")
        if value:
            meta.params[key] = value
        else:
            meta.params.pop(key, None)


def _check_params(meta: store.Meta, provider: providers.Provider) -> None:
    if missing := [p for p in provider.required_params if not meta.params.get(p)]:
        hint = " ".join(f"--param {p}=<value>" for p in missing)
        raise UsageError(f"provider {provider.name} needs {', '.join(missing)}; add {hint}")


def cmd_init(args: argparse.Namespace) -> int:
    recipient = identity.create(passphrase=args.passphrase)
    paths.ensure_private_dir(paths.creds_dir())
    print(f"identity created in {paths.config_dir()} ({identity.mode()})")
    print(f"recipient: {recipient}")
    print("Keep an offline backup of the identity: agent-keys identity backup --out <file>")
    return 0


def cmd_recipient(_args: argparse.Namespace) -> int:
    print(identity.recipient())
    return 0


def cmd_identity_backup(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if out.exists():
        raise AgentKeysError(f"{out} already exists")
    identity.backup(out)
    print(f"passphrase-protected identity written to {out}")
    return 0


def _new_meta(args: argparse.Namespace) -> tuple[store.Meta, providers.Provider]:
    """Validate everything about a new credential before its secret is read."""
    store.validate_name(args.name)
    provider = providers.get(args.provider)
    if store.exists(args.name) and not args.force:
        raise AgentKeysError(f"credential {args.name!r} exists; pass --force to replace it")
    meta = store.Meta(name=args.name, provider=provider.name)
    _apply_meta(meta, args)
    _check_params(meta, provider)
    return meta, provider


def _store_new(meta: store.Meta, provider: providers.Provider, secret: bytes) -> store.Meta:
    store.put(meta, secret, config.load(), multiline=provider.multiline_secret)
    return meta


def cmd_add(args: argparse.Namespace) -> int:
    meta, provider = _new_meta(args)
    _store_new(meta, provider, _read_secret_input(args.name, args.from_file, provider.multiline_secret))
    print(f"stored {meta.name} (provider {meta.provider}, encrypted to: {', '.join(meta.recipients)})")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    path = Path(args.path)
    meta, provider = _new_meta(args)
    _store_new(meta, provider, _read_secret_input(args.name, str(path)))
    print(f"stored {meta.name} (provider {meta.provider}, encrypted to: {', '.join(meta.recipients)})")
    if args.delete:
        path.unlink()
        print(f"deleted {path} (rotate the key if copies of that file may exist elsewhere)")
    elif path.stat().st_mode & 0o077:
        print(f"warning: {path} is readable by other users; delete it once the import is verified")
    return 0


def _local_time(timestamp: str) -> str:
    if not timestamp:
        return ""
    try:
        return dt.datetime.fromisoformat(timestamp).astimezone().isoformat(timespec="minutes")
    except ValueError:
        return timestamp


def _row(meta: store.Meta, used: dict[str, str]) -> dict:
    return {
        "name": meta.name,
        "provider": meta.provider,
        "owner": meta.owner,
        "purpose": meta.purpose,
        "scopes": meta.scopes,
        "expires": meta.expires,
        "status": meta.expiry_status(),
        "last_used": _local_time(used.get(meta.name, "")),
        "recipients": meta.recipients,
    }


def cmd_list(args: argparse.Namespace) -> int:
    used = store.last_used()
    rows = [_row(m, used) for m in store.all_meta()]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no credentials; add one with: agent-keys add <name> --provider <provider>")
        return 0
    headers = ("NAME", "PROVIDER", "OWNER", "PURPOSE", "EXPIRES", "LAST USED")
    table = [
        (
            r["name"],
            r["provider"],
            r["owner"],
            (r["purpose"][:37] + "...") if len(r["purpose"]) > 40 else r["purpose"],
            f"{r['expires']} ({r['status']})" if r["status"] else r["expires"],
            r["last_used"][:10],
        )
        for r in rows
    ]
    widths = [max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)]
    for row in (headers, *table):
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    meta = store.load_meta(args.name)
    row = _row(meta, store.last_used())
    row.update(created=meta.created, source=meta.source, revoke_url=meta.revoke_url, notes=meta.notes)
    if meta.params:
        row["params"] = [f"{k}={v}" for k, v in sorted(meta.params.items())]
    if meta.synced_from:
        row["synced_from"] = meta.synced_from
    if args.json:
        print(json.dumps(row, indent=2))
        return 0
    for key, value in row.items():
        if value:
            print(f"{key + ':':12} {', '.join(value) if isinstance(value, list) else value}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    meta = store.load_meta(args.name)
    if args.provider:
        providers.get(args.provider)
        meta.provider = args.provider
    _apply_meta(meta, args)
    store.save_meta(meta)
    print(f"updated metadata of {meta.name}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    names = store.names() if args.all else args.names
    if not names:
        raise UsageError("name a credential or pass --all")
    ident = identity.load()
    cfg = config.load()
    failed = 0
    for name in names:
        meta = store.load_meta(name)
        provider = providers.get(meta.provider)
        values = providers.variables(provider, cfg.provider_vars)
        try:
            secret = _check_secret(meta, provider, store.read_secret(name, ident), values, args.refresh, report=True)
        except AgentKeysError as exc:
            print(f"{name}: FAILED ({exc})")
            failed += 1
            continue
        result = providers.run_check(provider, secret, values)
        if result.ok is None:
            print(f"{name}: skipped ({result.detail})")
            continue
        state = "ok" if result.ok else "FAILED"
        detail = f"HTTP {result.status}" if result.status else result.detail
        extra = "".join(f", {k}: {v}" for k, v in result.report.items())
        print(f"{name}: {state} ({detail}{extra})")
        failed += not result.ok
        if args.update and result.ok and result.report:
            _apply_report(meta, result.report)
            store.save_meta(meta)
    return 1 if failed else 0


def _check_secret(
    meta: store.Meta,
    provider: providers.Provider,
    secret: str,
    values: dict[str, str],
    refresh: bool = False,
    report: bool = False,
) -> str:
    """The value a provider check sends: for minting providers a fresh short-lived token, never the stored key."""
    if not provider.mint:
        return secret
    minted = mint.mint(meta, provider, secret, values, refresh=refresh)
    if report:
        print(f"{meta.name}: token valid until {_local_time(minted.expires_at) or 'unknown'}")
    return minted.secret


def _apply_report(meta: store.Meta, report: dict[str, str]) -> None:
    """Record what a provider check reported: scopes, expiry date, and the account (when no owner is set)."""
    if "scopes" in report:
        meta.scopes = [s.strip() for s in report["scopes"].split(",") if s.strip()]
    if "expires" in report:
        with contextlib.suppress(UsageError):
            meta.expires = store.validate_date(report["expires"][:10])
    if report.get("owner") and not meta.owner:
        meta.owner = report["owner"]


def cmd_new(args: argparse.Namespace) -> int:
    """Guide the creation of a token at its provider, then verify and store it with its metadata."""
    store.validate_name(args.name)
    provider = providers.get(args.provider)
    spec = provider.new
    if not spec:
        raise UsageError(f"provider {provider.name} has no guided creation; create the token and use agent-keys add")
    if store.exists(args.name) and not args.force:
        raise AgentKeysError(f"credential {args.name!r} exists; pass --force to replace it")
    description = f"{args.name}: {args.purpose}" if args.purpose else args.name
    if args.fine_grained:
        url, revoke = spec.get("fine_grained_url"), spec.get("fine_grained_revoke_url")
        if not url:
            raise UsageError(f"provider {provider.name} has no fine-grained token page")
        print(f"Create a fine-grained token named {description!r} at:\n  {url}")
    else:
        url = str(spec["url"]).format(
            scopes=urllib.parse.quote(",".join(args.scopes or []), safe=",:"),
            description=urllib.parse.quote(description),
        )
        revoke = spec.get("revoke_url")
        print(f"Create the token here (scopes pre-selected: {', '.join(args.scopes or []) or 'none'}):\n  {url}")
    if args.expires:
        store.validate_date(args.expires)
        print(f"Set its expiry to {args.expires} or earlier.")
    print("Then paste the token below.", file=sys.stderr)
    secret = _read_secret_input(args.name, None)
    meta = store.Meta(name=args.name, provider=provider.name, purpose=args.purpose or "", source=url)
    meta.owner, meta.notes, meta.revoke_url = args.owner or "", args.notes or "", revoke or ""
    meta.scopes, meta.expires = list(args.scopes or []), args.expires or ""
    values = providers.variables(provider, config.load().provider_vars)
    result = providers.run_check(provider, store.normalize_secret(secret).decode(), values)
    if result.ok is False:
        raise AgentKeysError(
            f"the token did not pass the provider check ({result.status or result.detail}); not stored"
        )
    _apply_report(meta, result.report)
    store.put(meta, secret, config.load())
    details = ", ".join(f"{k}: {v}" for k, v in result.report.items())
    print(f"stored {meta.name}" + (f" ({details})" if details else ""))
    return 0


def _audit_findings(meta: store.Meta, used: dict[str, str], known: dict, unused_days: int) -> list[str]:
    findings = []
    if status := meta.expiry_status():
        findings.append(status)
    provider = known.get(meta.provider)
    if provider is None:
        findings.append(f"unknown provider {meta.provider}")
    elif provider.kind == "service" and not meta.expires:
        findings.append("no expiry recorded")
    if not meta.purpose:
        findings.append("no purpose recorded")
    broad = set(provider.new.get("broad_scopes", [])) if provider else set()
    if wide := sorted(broad & set(meta.scopes)):
        findings.append(f"broad scopes: {', '.join(wide)}")
    last = used.get(meta.name)
    if not last:
        findings.append("never used on this machine")
    elif (dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(last)).days > unused_days:
        findings.append(f"not used for over {unused_days} days")
    return findings


def cmd_audit(args: argparse.Namespace) -> int:
    used = store.last_used()
    known = providers.load_all()
    cfg = config.load()
    ident = identity.load() if args.check else None
    flagged = 0
    for meta in store.all_meta():
        findings = _audit_findings(meta, used, known, args.unused_days)
        if args.check and meta.provider in known:
            provider = known[meta.provider]
            values = providers.variables(provider, cfg.provider_vars)
            try:
                secret = _check_secret(meta, provider, store.read_secret(meta.name, ident), values)
                result = providers.run_check(provider, secret, values)
            except AgentKeysError as exc:
                result = providers.CheckResult(False, detail=str(exc))
            if result.ok is False:
                findings.insert(0, f"check FAILED ({result.status or result.detail})")
        if findings:
            flagged += 1
            print(f"{meta.name}: " + "; ".join(findings))
            if meta.revoke_url:
                print(f"  revoke or rotate at {meta.revoke_url}")
    if not flagged:
        print("nothing to report")
    return 1 if flagged else 0


def cmd_reveal(args: argparse.Namespace) -> int:
    meta = store.load_meta(args.name)
    if not sys.stdout.isatty() and not args.yes:
        raise UsageError("stdout is not a terminal; pass --yes to print the secret anyway")
    if sys.stdout.isatty():
        _confirm(f"print the secret of {meta.name} on this terminal?", args.yes)
    secret = store.read_secret(meta.name)
    sys.stdout.write(secret + ("\n" if sys.stdout.isatty() else ""))
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    store.load_meta(args.name)
    _confirm(f"delete credential {args.name}? (this does not revoke it at the provider)", args.yes)
    store.remove(args.name)
    print(f"deleted {args.name}; revoke it at the provider if it may have leaked")
    return 0


def cmd_providers(args: argparse.Namespace) -> int:
    rows = []
    for provider in providers.load_all().values():
        rows.append(
            {
                "name": provider.name,
                "kind": provider.kind,
                "tools": sorted(provider.tools),
                "source": "built-in" if provider.builtin else str(provider.source),
                "description": provider.description,
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        tools_text = ", ".join(row["tools"]) or "-"
        print(f"{row['name']:16} {row['kind']:8} tools: {tools_text:28} {row['source']}")
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    problems = 0

    def report(level: str, text: str) -> None:
        nonlocal problems
        problems += level == "FAIL"
        print(f"[{level}] {text}")

    for binary in ("age", "age-keygen"):
        found = shutil.which(binary)
        report("ok" if found else "FAIL", f"{binary}: {found or 'not found on PATH'}")
    report("ok" if identity.exists() else "FAIL", f"identity: {identity.mode()}")
    for path in (paths.config_dir(), paths.creds_dir()):
        if path.exists():
            loose = path.stat().st_mode & 0o077
            report("WARN" if loose else "ok", f"{path}: mode {oct(path.stat().st_mode & 0o777)}")
    if paths.identity_file().exists() and paths.identity_file().stat().st_mode & 0o077:
        report("FAIL", f"{paths.identity_file()} is readable by other users")
    runtime = paths.runtime_dir()
    fstype = memory_fs_type(runtime.parent if not runtime.exists() else runtime)
    report("ok" if fstype in ("tmpfs", "ramfs") else "WARN", f"runtime dir {runtime}: {fstype or 'unknown'}")
    known = providers.load_all()
    cfg = config.load()
    for meta in store.all_meta():
        if meta.provider not in known:
            report("FAIL", f"{meta.name}: unknown provider {meta.provider!r}")
        if identity.exists():
            wanted = sorted(store.recipients_for(meta.name, cfg))
            if wanted != sorted(meta.recipients):
                report("WARN", f"{meta.name}: encrypted to {meta.recipients}, expected {wanted}; re-encrypt it")
        if status := meta.expiry_status():
            report("WARN", f"{meta.name}: {status}")
    mapped = sorted({t for m in workspaces.local(cfg) for t, c in m.tools.items() if c != defaults.NONE})
    if mapped:
        shim_dir = Path(cfg.shim_dir) if cfg.shim_dir else defaults.default_shim_dir()
        table = tools.table(cfg)
        for tool in mapped:
            missing = [e for e in table.get(tool, []) if not defaults.is_shim(str(shim_dir / e))]
            if missing:
                report("WARN", f"workspace mappings use {tool} but {shim_dir} has no shim for {', '.join(missing)}")
        if not _on_path(shim_dir):
            report("WARN", f"workspace mappings need the shims, but {shim_dir} is not on PATH")
    return 1 if problems else 0


def cmd_status(_args: argparse.Namespace) -> int:
    cfg = config.load()
    print(f"identity:    {identity.mode()}")
    if identity.exists():
        print(f"recipient:   {identity.recipient()}")
    print(f"config:      {paths.config_dir()}")
    print(f"store:       {paths.creds_dir()} ({len(store.names())} credentials)")
    if cfg.nodes:
        print(f"nodes:       {', '.join(sorted(cfg.nodes))}")
    if cfg.defaults:
        print("defaults:    " + ", ".join(f"{k}={v}" for k, v in sorted(cfg.defaults.items())))
    if cfg.shim_dir:
        on_path = cfg.shim_dir in os.environ.get("PATH", "").split(":")
        print(f"shims:       {cfg.shim_dir} ({'on PATH' if on_path else 'not on PATH'})")
    return 0


def cmd_default_list(args: argparse.Namespace) -> int:
    cfg = config.load()
    rows = []
    for tool in sorted(tools.table(cfg)):
        name, source = defaults.resolve(tool, Path.cwd(), cfg)
        available = bool(name) and (store.exists(name) or bool(cfg.broker.get("ssh")))
        rows.append({"tool": tool, "credential": name or "", "source": source, "available": available})
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        missing = " (not on this machine)" if row["credential"] and not row["available"] else ""
        print(f"{row['tool']:10} {row['credential'] or '(none: own login)':28} {row['source']}{missing}")
    return 0


def cmd_default_set(args: argparse.Namespace) -> int:
    cfg = config.load()
    if args.tool not in tools.table(cfg):
        raise UsageError(f"unknown tool {args.tool!r}; known: {', '.join(sorted(tools.table(cfg)))}")
    if args.credential != defaults.NONE:
        meta = store.load_meta(args.credential)
        if args.tool not in providers.get(meta.provider).tools:
            raise UsageError(f"provider {meta.provider} of {args.credential} has no adapter for {args.tool}")
    cfg.defaults[args.tool] = args.credential
    config.save(cfg)
    print(f"default for {args.tool}: {args.credential}")
    return 0


def cmd_default_unset(args: argparse.Namespace) -> int:
    cfg = config.load()
    removed = cfg.defaults.pop(args.tool, None)
    config.save(cfg)
    print(f"default for {args.tool} removed" if removed is not None else f"no default was set for {args.tool}")
    return 0


def cmd_shim_install(args: argparse.Namespace) -> int:
    cfg = config.load()
    directory = Path(args.dir).expanduser() if args.dir else defaults.default_shim_dir()
    for shim in defaults.install_shims(cfg, directory, args.tools or ["codex", "claude", "cursor"]):
        print(f"installed {shim}")
    if not _on_path(directory):
        print(defaults.path_hint(directory))
    return 0


def _on_path(directory: Path) -> bool:
    return any(os.path.realpath(p) == os.path.realpath(directory) for p in os.environ.get("PATH", "").split(":"))


def cmd_shim_uninstall(_args: argparse.Namespace) -> int:
    cfg = config.load()
    removed = 0
    for directory in defaults.shim_dirs(cfg):
        path = Path(directory)
        if path.is_dir():
            for shim in path.iterdir():
                if defaults.is_shim(str(shim)):
                    shim.unlink()
                    removed += 1
    cfg.shim_dir = ""
    config.save(cfg)
    print(f"removed {removed} shim(s); remove the shim directory from PATH as well")
    return 0


def _var_scope(cfg: config.Config, node_name: str | None) -> tuple[dict[str, dict[str, str]], str]:
    """Where variable overrides live: this machine's config, or a node's entry for runas --on."""
    if node_name:
        node = nodes.get(cfg, node_name)
        return node.provider_vars, f"node {node.name}"
    return cfg.provider_vars, "this machine"


def cmd_var_list(args: argparse.Namespace) -> int:
    cfg = config.load()
    scope, label = _var_scope(cfg, args.node)
    for provider in providers.load_all().values():
        if args.provider and provider.name != args.provider:
            continue
        overrides = scope.get(provider.name, {})
        for name, value in providers.variables(provider, scope).items():
            origin = label if name in overrides else "default"
            print(f"{provider.name}.{name} = {value}  ({origin})")
    return 0


def cmd_var_set(args: argparse.Namespace) -> int:
    provider = providers.get(args.provider)
    if args.name not in provider.vars:
        known = ", ".join(sorted(provider.vars)) or "none"
        raise UsageError(f"provider {provider.name} has no variable {args.name!r} (variables: {known})")
    providers.validate_var_value(provider.name, args.name, args.value)
    cfg = config.load()
    scope, label = _var_scope(cfg, args.node)
    scope.setdefault(provider.name, {})[args.name] = args.value
    config.save(cfg)
    print(f"{provider.name}.{args.name} = {args.value} on {label}")
    return 0


def cmd_var_unset(args: argparse.Namespace) -> int:
    cfg = config.load()
    scope, label = _var_scope(cfg, args.node)
    removed = scope.get(args.provider, {}).pop(args.name, None)
    config.save(cfg)
    print(f"{args.provider}.{args.name} reset to its default on {label}" if removed is not None else "nothing to unset")
    return 0


def _agent_keys_path() -> str:
    candidates = [Path(sys.argv[0]).resolve(), Path(__file__).resolve().parents[2] / "bin" / "agent-keys"]
    found = next((str(c) for c in candidates if c.is_file() and c.name == "agent-keys"), None)
    found = found or shutil.which("agent-keys")
    if not found:
        raise AgentKeysError("cannot find the agent-keys executable; install agent-keys with install.sh")
    return found


def cmd_broker_serve(args: argparse.Namespace) -> int:
    return broker.serve_main(args.node)


def cmd_broker_authorize(args: argparse.Namespace) -> int:
    cfg = config.load()
    node = nodes.get(cfg, args.node)
    if node.trust == "enrolled":
        print(f"note: {node.name} is an enrolled node; it can use the broker as well as its own copies")
    key = sys.stdin.read() if args.key == "-" else Path(args.key).expanduser().read_text()
    line = broker.authorized_keys_line(node.name, key, _agent_keys_path())
    if not args.install:
        print(line)
        print("# append the line above to ~/.ssh/authorized_keys on this machine, or rerun with --install")
        return 0
    target = Path.home() / ".ssh" / "authorized_keys"
    existing = target.read_text() if target.exists() else ""
    if line in existing.splitlines():
        print(f"already authorized in {target}")
        return 0
    paths.ensure_private_dir(target.parent)
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(("" if existing.endswith("\n") or not existing else "\n") + line + "\n")
    target.chmod(0o600)
    print(f"authorized {node.name}'s key in {target} (forced command: broker serve --node {node.name})")
    return 0


def cmd_broker_use(args: argparse.Namespace) -> int:
    if args.clear:
        broker.use(None)
        print("broker cleared; runas uses the local store only")
        return 0
    if not args.alias:
        raise UsageError("name the broker's ssh alias, or pass --clear")
    broker.use(args.alias, args.identity)
    print(f"runas will ask the broker at {args.alias} for credentials missing here")
    return 0


def cmd_broker_list(_args: argparse.Namespace) -> int:
    alias = config.load().broker.get("ssh")
    if not alias:
        raise UsageError("no broker configured; run: agent-keys broker use <ssh-alias>")
    for meta in broker.list_remote(alias):
        print(f"{meta.name:24} {meta.provider:12} {meta.owner:12} {meta.purpose}")
    return 0


def cmd_broker_log(args: argparse.Namespace) -> int:
    try:
        lines = broker.audit_log().read_text().splitlines()
    except OSError:
        lines = []
    for line in lines[-args.lines :]:
        entry = json.loads(line)
        entry["ts"] = _local_time(entry["ts"])
        print("{ts}  {node:16} {request:5} {credential:24} {result}  {client}".format(**entry))
    return 0


def cmd_skill_install(args: argparse.Namespace) -> int:
    planned = skill.targets(args.user, args.project, args.layout, args.skills)
    for target, result in skill.install(planned, args.force):
        print(f"{result:16} {target.path}  ({target.label})")
    if not args.user and args.layout == "skills":
        print("generate the project's adapters with its own tooling, then commit the skills")
    return 0


def cmd_skill_status(args: argparse.Namespace) -> int:
    states = [(t, skill.status(t)) for t in skill.targets(args.user, args.project, args.layout, args.skills)]
    for target, state in states:
        print(f"{state:8} {target.path}  ({target.label})")
    return 0 if all(state == "current" for _, state in states) else 1


def cmd_skill_path(_args: argparse.Namespace) -> int:
    for name in skill.names():
        print(skill.BUNDLED_ROOT / name)
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    if args.status:
        print(session.describe())
        return 0
    if args.off:
        print(session.deactivate_script(), end="")
        return 0
    if not args.name:
        raise UsageError("name a credential, or pass --off or --status")
    print(session.activate_script(args.name), end="")
    return 0


def cmd_proxy_serve(args: argparse.Namespace) -> int:
    return proxy.serve(args.port, args.allow or proxy.DEFAULT_ALLOW)


def cmd_unlock(args: argparse.Namespace) -> int:
    expiry = identity.unlock(identity.parse_duration(args.ttl))
    until = dt.datetime.fromtimestamp(expiry).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    print(f"identity unlocked until {until}; lock it earlier with: agent-keys lock")
    return 0


def cmd_lock(_args: argparse.Namespace) -> int:
    removed = identity.lock()
    print("identity locked" if removed else "identity was not unlocked")
    return 0


def cmd_node_add(args: argparse.Namespace) -> int:
    cfg = config.load()
    recipient = args.recipient or ""
    if args.fetch_recipient:
        if not args.ssh:
            raise UsageError("--fetch-recipient needs --ssh")
        recipient = nodes.fetch_recipient(args.ssh)
    node = nodes.add(cfg, args.name, recipient, args.ssh or "", args.trust)
    print(f"added node {node.name} ({node.trust})")
    return 0


def cmd_node_list(args: argparse.Namespace) -> int:
    cfg = config.load()
    if args.json:
        print(json.dumps({name: node.to_toml() for name, node in cfg.nodes.items()}, indent=2))
        return 0
    if not cfg.nodes:
        print("no nodes; add one with: agent-keys node add <name> --ssh <alias> --fetch-recipient")
    for node in cfg.nodes.values():
        print(nodes.describe(node))
    return 0


def _resolve_node(cfg: config.Config, args: argparse.Namespace) -> None:
    """Accept a node's ssh target (alias, address, or the address of user@address) where its name is expected."""
    if getattr(args, "node", None):
        args.node = nodes.get(cfg, args.node).name


def cmd_node_grant(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    added = nodes.grant(cfg, args.node, args.names)
    print(f"granted {', '.join(added) or 'nothing new'} to {args.node}")
    if cfg.nodes[args.node].trust == "enrolled":
        print(f"copy them to the node with: agent-keys node sync {args.node}")
    return 0


def cmd_node_revoke(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    removed = nodes.revoke(cfg, args.node, args.names)
    print(f"revoked {', '.join(removed) or 'nothing'} from {args.node}")
    if still := sorted(set(removed) & cfg.nodes[args.node].mapped_credentials()):
        print(f"{', '.join(still)} stay on {args.node}: its workspace mappings use them (agent-keys workspace list)")
    if removed:
        print(
            f"run `agent-keys node sync {args.node}` to delete its copies; "
            "rotate the keys at their providers if the node may be compromised"
        )
    return 0


def cmd_node_set_trust(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    recipient = args.recipient or ""
    if args.fetch_recipient:
        ssh = cfg.nodes[args.node].ssh
        if not ssh:
            raise UsageError(f"node {args.node} has no ssh target to fetch the recipient from; pass --recipient")
        recipient = nodes.fetch_recipient(ssh)
    node, previous = nodes.set_trust(cfg, args.node, args.trust, recipient)
    if previous == node.trust:
        print(f"{node.name} is already a {node.trust} node" + (" (recipient updated)" if recipient else ""))
        return 0
    print(f"{node.name}: {previous} -> {node.trust}")
    if previous == "enrolled":
        print(
            f"its synced copies stay on the node until you delete them there "
            f"(rm ~/.local/share/agent-keys/creds/.synced-from-{nodes.hub_name()} and the files it lists)"
            if node.trust == "push"
            else f"delete its synced copies with: agent-keys node sync {node.name}"
        )
    if node.trust == "enrolled":
        print(f"copy its credentials to it with: agent-keys node sync {node.name}")
    elif node.trust == "broker":
        print(
            "finish the setup (docs/nodes.md, Broker):\n"
            "  on the node: ssh-keygen -t ed25519 -N '' -f ~/.ssh/agent-keys-broker\n"
            "               agent-keys broker use <user@hub> --identity ~/.ssh/agent-keys-broker\n"
            f"  here:        ssh <node> cat .ssh/agent-keys-broker.pub | "
            f"agent-keys broker authorize {node.name} --key - --install\n"
            "  on the node: ssh -o StrictHostKeyChecking=accept-new -i ~/.ssh/agent-keys-broker <user@hub> list"
        )
    return 0


def cmd_node_rm(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    _confirm(f"remove node {args.node} and re-encrypt its credentials without it?", args.yes)
    names = nodes.remove(cfg, args.node)
    print(f"removed node {args.node}; re-encrypted: {', '.join(names) or 'nothing'}")
    return 0


def cmd_node_sync(args: argparse.Namespace) -> int:
    cfg = config.load()
    if args.all == bool(args.node):
        raise UsageError("name a node, or pass --all")
    _resolve_node(cfg, args)
    targets = nodes.sync_targets(cfg) if args.all else [args.node]
    results = []
    for name in targets:
        try:
            results.append(nodes.sync(cfg, name))
        except AgentKeysError as exc:
            if not args.all and not args.json:
                raise
            results.append(nodes.SyncResult(node=name, error=str(exc)))
    if args.json:
        print(json.dumps([dataclasses.asdict(r) for r in results], indent=2))
    else:
        for result in results:
            prefix = f"{result.node}: " if args.all else ""
            text = result.output if result.ok else f"FAILED: {result.error}"
            print("\n".join(prefix + line for line in text.splitlines()))
    return 0 if all(r.ok for r in results) else 1


def _check_mapped_credential(cfg: config.Config, tool: str, credential: str) -> None:
    if tool not in tools.table(cfg):
        raise UsageError(f"unknown tool {tool!r}; known: {', '.join(sorted(tools.table(cfg)))}")
    if credential != defaults.NONE:
        meta = store.load_meta(credential)
        if tool not in providers.get(meta.provider).tools:
            raise UsageError(f"provider {meta.provider} of {credential} has no adapter for {tool}")


def _install_shim_for(cfg: config.Config, tool: str) -> None:
    directory = Path(cfg.shim_dir) if cfg.shim_dir else defaults.default_shim_dir()
    for shim in defaults.install_shims(cfg, directory, [tool]):
        print(f"shim: {shim}")
    if not _on_path(directory):
        print(defaults.path_hint(directory))


def cmd_workspace_set(args: argparse.Namespace) -> int:
    cfg = config.load()
    _check_mapped_credential(cfg, args.tool, args.credential)
    _resolve_node(cfg, args)
    node = nodes.get(cfg, args.node) if args.node else None
    before = node.synced_credentials() if node else set()
    path, previous = workspaces.set_mapping(cfg, args.node, args.path, args.tool, args.credential)
    config.save(cfg)
    where = f" on {args.node}" if args.node else ""
    replaced = f" (was {previous})" if previous and previous != args.credential else ""
    print(f"workspace {path}{where}: {args.tool} = {args.credential}{replaced}")
    if node:
        nodes.reencrypt_changed(cfg, node, before)
        print(f"deploy it with: agent-keys node sync {args.node}")
    elif args.credential != defaults.NONE:
        _install_shim_for(cfg, args.tool)
    return 0


def cmd_workspace_unset(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    node = nodes.get(cfg, args.node) if args.node else None
    before = node.synced_credentials() if node else set()
    path, removed = workspaces.unset_mapping(cfg, args.node, args.path, args.tool)
    where = f" on {args.node}" if args.node else ""
    if not removed:
        print(f"no mapping{' for ' + args.tool if args.tool else ''} at {path}{where}")
        return 0
    config.save(cfg)
    print(f"workspace {path}{where}: removed {', '.join(sorted(removed))}")
    if node:
        nodes.reencrypt_changed(cfg, node, before)
        print(f"remove it from the node with: agent-keys node sync {args.node}")
    return 0


def cmd_workspace_list(args: argparse.Namespace) -> int:
    cfg = config.load()
    _resolve_node(cfg, args)
    rows = workspaces.rows(cfg, args.node, args.all)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no workspace mappings; add one with: agent-keys workspace set [--node <node>] <path> <tool> <cred>")
    for row in rows:
        node = f"{row['node']}: " if row["node"] else ""
        print(f"{node}{row['path']}  {row['tool']} = {row['credential']}  ({row['source']})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-keys", description="Manage encrypted credentials.")
    parser.add_argument("--version", action="version", version=f"agent-keys {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p = sub.add_parser("init", help="create the identity and the store")
    p.add_argument("--passphrase", action="store_true", help="protect the identity with a passphrase")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("recipient", help="print this machine's public recipient")
    p.set_defaults(func=cmd_recipient)

    p = sub.add_parser("identity", help="identity maintenance")
    isub = p.add_subparsers(dest="identity_command", metavar="<action>", required=True)
    q = isub.add_parser("backup", help="write a passphrase-protected copy of the identity")
    q.add_argument("--out", required=True)
    q.set_defaults(func=cmd_identity_backup)

    p = sub.add_parser("add", help="store a credential (secret from a hidden prompt, stdin, or --from-file)")
    p.add_argument("name")
    _meta_args(p, provider_required=True)
    p.add_argument("--from-file", help="read the secret from a file")
    p.add_argument("--force", action="store_true", help="replace an existing credential")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("import", help="store a credential from a plain-text key file")
    p.add_argument("path")
    p.add_argument("--name", required=True)
    _meta_args(p, provider_required=True)
    p.add_argument("--delete", action="store_true", help="delete the plain-text file after storing it")
    p.add_argument("--force", action="store_true", help="replace an existing credential")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("list", help="list credentials (metadata only)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="show a credential's metadata")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("edit", help="change a credential's metadata")
    p.add_argument("name")
    _meta_args(p, provider_required=False)
    p.set_defaults(func=cmd_edit)

    p = sub.add_parser("check", help="ask the provider whether credentials still work")
    p.add_argument("names", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--update", action="store_true", help="record reported scopes and expiry in the metadata")
    p.add_argument("--refresh", action="store_true", help="mint a new token instead of using a cached one")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("new", help="create a token at its provider (guided), then verify and store it")
    p.add_argument("provider")
    p.add_argument("name")
    p.add_argument("--scope", action="append", dest="scopes", help="scope to pre-select (repeatable)")
    p.add_argument("--purpose", help="what it is for; also used as the token's description")
    p.add_argument("--expires", help="intended expiry date, YYYY-MM-DD")
    p.add_argument("--owner")
    p.add_argument("--notes")
    p.add_argument("--fine-grained", action="store_true", help="create a fine-grained token instead")
    p.add_argument("--force", action="store_true", help="replace an existing credential")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("audit", help="find expired, expiring, unused, over-broad or undocumented credentials")
    p.add_argument("--check", action="store_true", help="also ask each provider whether the credential works")
    p.add_argument("--unused-days", type=int, default=90)
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("reveal", help="print a secret (for manual setup; never into an agent transcript)")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_reveal)

    p = sub.add_parser("rm", help="delete a credential")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_rm)

    p = sub.add_parser("providers", help="list providers")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_providers)

    p = sub.add_parser("doctor", help="check the installation")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("status", help="show identity and store status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("default", help="default credential per tool")
    dsub = p.add_subparsers(dest="default_command", metavar="<action>", required=True)
    q = dsub.add_parser("list", help="show which credential each tool uses here, and why")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_default_list)
    q = dsub.add_parser("set", help="set a tool's default in your config ('none' keeps the tool's own login)")
    q.add_argument("tool")
    q.add_argument("credential")
    q.set_defaults(func=cmd_default_set)
    q = dsub.add_parser("unset", help="remove a tool's default from your config")
    q.add_argument("tool")
    q.set_defaults(func=cmd_default_unset)

    p = sub.add_parser("shim", help="shims that make plain `codex`, `claude` and `agent` use their defaults")
    ssub = p.add_subparsers(dest="shim_command", metavar="<action>", required=True)
    q = ssub.add_parser("install", help="write shims (default: codex, claude, cursor)")
    q.add_argument("tools", nargs="*")
    q.add_argument("--dir", help="shim directory (default: ~/.local/share/agent-keys/shims)")
    q.set_defaults(func=cmd_shim_install)
    q = ssub.add_parser("uninstall", help="remove the shims")
    q.set_defaults(func=cmd_shim_uninstall)

    p = sub.add_parser("var", help="provider variables overridden on this machine (such as a gateway URL)")
    vsub = p.add_subparsers(dest="var_command", metavar="<action>", required=True)
    node_help = "the value runas --on uses for this registered node instead of this machine"
    q = vsub.add_parser("list", help="show provider variables and where their values come from")
    q.add_argument("provider", nargs="?")
    q.add_argument("--node", help=node_help)
    q.set_defaults(func=cmd_var_list)
    q = vsub.add_parser("set", help="override a provider variable on this machine (or for a node)")
    q.add_argument("provider")
    q.add_argument("name")
    q.add_argument("value")
    q.add_argument("--node", help=node_help)
    q.set_defaults(func=cmd_var_set)
    q = vsub.add_parser("unset", help="return a provider variable to its default")
    q.add_argument("provider")
    q.add_argument("name")
    q.add_argument("--node", help=node_help)
    q.set_defaults(func=cmd_var_unset)

    p = sub.add_parser("broker", help="serve credentials to machines over ssh, or fetch them from a hub")
    bsub = p.add_subparsers(dest="broker_command", metavar="<action>", required=True)
    q = bsub.add_parser("serve", help="answer one request (the forced command in authorized_keys)")
    q.add_argument("--node", required=True)
    q.set_defaults(func=cmd_broker_serve)
    q = bsub.add_parser("authorize", help="print (or --install) the authorized_keys line for a node's key")
    q.add_argument("node")
    q.add_argument("--key", required=True, help="the node's public key file, or - for stdin")
    q.add_argument("--install", action="store_true", help="append it to ~/.ssh/authorized_keys")
    q.set_defaults(func=cmd_broker_authorize)
    q = bsub.add_parser("use", help="on a node: fetch missing credentials from the broker at this ssh alias")
    q.add_argument("alias", nargs="?")
    q.add_argument("--identity", help="private key dedicated to the broker (its public key is the authorized one)")
    q.add_argument("--clear", action="store_true", help="stop using a broker")
    q.set_defaults(func=cmd_broker_use)
    q = bsub.add_parser("list", help="on a node: list the credentials the broker grants this machine")
    q.set_defaults(func=cmd_broker_list)
    q = bsub.add_parser("log", help="on the hub: show recent broker requests")
    q.add_argument("-n", "--lines", type=int, default=20)
    q.set_defaults(func=cmd_broker_log)

    p = sub.add_parser("skill", help=f"the bundled agent skills ({', '.join(skill.names())})")
    ksub = p.add_subparsers(dest="skill_command", metavar="<action>", required=True)
    for action, func, text in (
        ("install", cmd_skill_install, "install or update the skills"),
        ("status", cmd_skill_status, "show whether installed copies match this version"),
    ):
        q = ksub.add_parser(action, help=text)
        where = q.add_mutually_exclusive_group(required=True)
        where.add_argument("--user", action="store_true", help="~/.agents/skills (Cursor, Codex) and ~/.claude/skills")
        where.add_argument("--project", metavar="DIR", help="a project checkout")
        q.add_argument(
            "--layout",
            choices=skill.LAYOUTS,
            default="agents",
            help="agents: .agents/skills plus a Claude Code adapter (default); skills: only skills/<name>/",
        )
        q.add_argument("--skill", action="append", dest="skills", metavar="NAME", help="only this skill (repeatable)")
        if action == "install":
            q.add_argument("--force", action="store_true", help="replace copies that differ")
        q.set_defaults(func=func)
    q = ksub.add_parser("path", help="print where the bundled skills live")
    q.set_defaults(func=cmd_skill_path)

    p = sub.add_parser(
        "shell",
        help='make plain gh, git, agent, ... in this shell use one credential: eval "$(agent-keys shell NAME)"',
    )
    p.add_argument("name", nargs="?", help="the credential for this shell session")
    p.add_argument("--off", action="store_true", help="print shell code that ends the session")
    p.add_argument("--status", action="store_true", help="show the active session and what each tool resolves to")
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("proxy", help="a loopback CONNECT proxy that other machines reach through ssh (runas --via)")
    psub = p.add_subparsers(dest="proxy_command", metavar="<action>", required=True)
    q = psub.add_parser("serve", help="run the proxy in the foreground")
    q.add_argument("--port", type=int, default=proxy.DEFAULT_PORT, help=f"default {proxy.DEFAULT_PORT}")
    q.add_argument(
        "--allow", action="append", help="host[:port] pattern to allow (repeatable, wildcards; default: any host:443)"
    )
    q.set_defaults(func=cmd_proxy_serve)

    p = sub.add_parser("unlock", help="unlock a passphrase-protected identity for a limited time")
    p.add_argument("--ttl", default="8h", help="how long to stay unlocked, such as 30m, 8h or 1d (default 8h)")
    p.set_defaults(func=cmd_unlock)

    p = sub.add_parser("lock", help="forget an unlocked identity now")
    p.set_defaults(func=cmd_lock)

    p = sub.add_parser("node", help="machines that may use some of your credentials")
    nsub = p.add_subparsers(dest="node_command", metavar="<action>", required=True)
    q = nsub.add_parser("add", help="register a node")
    q.add_argument("name")
    q.add_argument("--ssh", help="ssh alias or host used to reach the node")
    q.add_argument("--recipient", help="the node's age recipient (agent-keys recipient on the node)")
    q.add_argument("--fetch-recipient", action="store_true", help="read the recipient over ssh")
    q.add_argument("--trust", default="enrolled", choices=config.TRUST_LEVELS)
    q.set_defaults(func=cmd_node_add)
    q = nsub.add_parser("list", help="list nodes")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_node_list)
    q = nsub.add_parser("grant", help="let a node decrypt credentials (re-encrypts them)")
    q.add_argument("node")
    q.add_argument("names", nargs="+")
    q.set_defaults(func=cmd_node_grant)
    q = nsub.add_parser("revoke", help="stop a node from decrypting credentials (re-encrypts them)")
    q.add_argument("node")
    q.add_argument("names", nargs="+")
    q.set_defaults(func=cmd_node_revoke)
    q = nsub.add_parser(
        "set-trust", help="change a node to push, broker or enrolled, keeping its grants, variables and mappings"
    )
    q.add_argument("node")
    q.add_argument("trust", choices=config.TRUST_LEVELS)
    q.add_argument("--recipient", help="the node's age recipient, needed to become enrolled")
    q.add_argument("--fetch-recipient", action="store_true", help="read the recipient over ssh")
    q.set_defaults(func=cmd_node_set_trust)
    q = nsub.add_parser("rm", help="remove a node")
    q.add_argument("node")
    q.add_argument("--yes", action="store_true")
    q.set_defaults(func=cmd_node_rm)
    q = nsub.add_parser("sync", help="copy a node's granted and mapped credentials and its workspace mappings over ssh")
    q.add_argument("node", nargs="?")
    q.add_argument("--all", action="store_true", help="sync every enrolled node")
    q.add_argument("--json", action="store_true", help="print each node's result as JSON")
    q.set_defaults(func=cmd_node_sync)

    p = sub.add_parser("workspace", help="the credential a tool uses under a directory, here or on a node")
    wsub = p.add_subparsers(dest="workspace_command", metavar="<action>", required=True)
    node_help = "a node's mapping, deployed with agent-keys node sync (default: this machine)"
    path_help = "the directory, absolute or ~/... (quote it so your shell keeps the ~)"
    q = wsub.add_parser("set", help="map a tool to a credential under a directory ('none' keeps the tool's own login)")
    q.add_argument("path", help=path_help)
    q.add_argument("tool")
    q.add_argument("credential")
    q.add_argument("--node", help=node_help)
    q.set_defaults(func=cmd_workspace_set)
    q = wsub.add_parser("unset", help="remove a tool's mapping, or every mapping of the directory")
    q.add_argument("path", help=path_help)
    q.add_argument("tool", nargs="?")
    q.add_argument("--node", help=node_help)
    q.set_defaults(func=cmd_workspace_unset)
    q = wsub.add_parser("list", help="list mappings: this machine's own and synced ones, one node's, or --all")
    where = q.add_mutually_exclusive_group()
    where.add_argument("--node", help="the mappings declared for this node")
    where.add_argument("--all", action="store_true", help="this machine's and every node's mappings")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_workspace_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return args.func(args)
    except AgentKeysError as exc:
        print(f"agent-keys: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
