"""runas: run a command with a credential applied."""

import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    __version__,
    broker,
    config,
    defaults,
    fsutil,
    launch,
    mint,
    paths,
    policy,
    providers,
    proxy,
    remote,
    store,
    tools,
    tunnel,
)
from .errors import AgentKeysError, UsageError

USAGE = """\
usage: runas [options] [credential] <command> [args...]

Run <command> with a credential applied. The credential is decrypted when the command starts and reaches it
through its environment (or a private file on tmpfs), never through the command line.

The first argument is taken as the credential when a credential of that name exists; use --cred to be explicit.
Without one, the tool's default applies (see: agent-keys default list).

options:
  --cred NAME       credential to use
  --none            run the command without any credential, ignoring defaults
  --shim            used by shims: apply the tool's default if there is one, otherwise run the tool unchanged
  --tool TOOL       treat the command as TOOL (codex, claude, cursor, gh, git, ...) instead of guessing
  --env VAR         also put the secret in VAR (repeatable); needed for commands no provider describes
  --allow LIST      limit the credentials the command may use in turn (comma-separated; can only narrow)
  --clean-env       pass only a minimal environment plus the credential
  --on HOST         run the command on HOST over ssh; HOST stores nothing and needs no agent-keys
  --tmux NAME       with --on: start the command in a detached tmux session NAME on HOST
  --via HOST[:PORT] reach the provider through the agent-keys proxy on HOST (ssh -L; the command's traffic only)
  --proxy[=PORT]    with --on: give the remote command this machine's agent-keys proxy (ssh -R), for machines
                    that cannot reach the provider themselves
  --dry-run         show what would run, with secrets masked, and exit
  -h, --help        show this help
  --version         show the version

examples:
  runas alice-gateway codex exec "fix the failing test"
  runas bob-cursor agent -p "review this diff"
  runas --env API_KEY ci-token ./deploy.sh
  runas --on lab-3 --tmux review alice-gateway claude
  runas --via hub alice-gateway codex exec "..."
"""

VALUE_OPTIONS = {"--cred", "--tool", "--env", "--allow", "--on", "--tmux", "--via"}


@dataclass
class Options:
    credential: str | None = None
    none: bool = False
    tool: str | None = None
    env_vars: list[str] = field(default_factory=list)
    allow: list[str] | None = None
    clean_env: bool = False
    dry_run: bool = False
    shim: bool = False
    on: str | None = None
    tmux: str | None = None
    via: str | None = None
    proxy_port: int | None = None
    command: list[str] = field(default_factory=list)


def parse(argv: list[str]) -> Options:
    opts = Options()
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        name, has_value, value = arg.partition("=")
        if name in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        if name == "--version":
            print(f"runas (agent-keys) {__version__}")
            raise SystemExit(0)
        if name in VALUE_OPTIONS:
            if not has_value:
                i += 1
                if i >= len(argv):
                    raise UsageError(f"{name} needs a value")
                value = argv[i]
            if name == "--cred":
                opts.credential = store.validate_name(value)
            elif name == "--tool":
                opts.tool = value
            elif name == "--env":
                opts.env_vars.append(value)
            elif name == "--allow":
                opts.allow = [v.strip() for v in value.split(",") if v.strip()]
            elif name == "--on":
                opts.on = value
            elif name == "--tmux":
                opts.tmux = value
            elif name == "--via":
                opts.via = value
        elif name == "--proxy":
            if has_value and not value.isdigit():
                raise UsageError("--proxy takes a port number, such as --proxy=47821")
            opts.proxy_port = int(value) if has_value else proxy.DEFAULT_PORT
        elif name == "--none":
            opts.none = True
        elif name == "--clean-env":
            opts.clean_env = True
        elif name == "--dry-run":
            opts.dry_run = True
        elif name == "--shim":
            opts.shim = True
        else:
            raise UsageError(f"unknown option {arg}; see runas --help")
        i += 1
    rest = argv[i:]
    explicit_allowed = opts.credential is None and not opts.none and not opts.shim
    if explicit_allowed and len(rest) > 1 and _names_credential(rest[0]):
        opts.credential = rest.pop(0)
    opts.command = rest
    if opts.credential and opts.none:
        raise UsageError("--none cannot be combined with a credential")
    if opts.tmux and not opts.on:
        raise UsageError("--tmux needs --on HOST")
    if opts.on and (opts.none or opts.shim or opts.clean_env):
        raise UsageError("--on cannot be combined with --none, --shim or --clean-env")
    if opts.proxy_port is not None and not opts.on:
        raise UsageError("--proxy needs --on HOST; on this machine use --via HOST instead")
    if opts.proxy_port is not None and opts.tmux:
        raise UsageError("--proxy cannot be combined with --tmux: the tunnel ends when ssh returns")
    if opts.via and opts.on:
        raise UsageError("--via applies to commands run here; with --on use --proxy")
    return opts


def _names_credential(word: str) -> bool:
    """Whether the first word is a credential: one in the local store, or one a configured broker may hold."""
    if store.exists(word):
        return True
    if not store.NAME_RE.match(word) or shutil.which(word):
        return False
    return bool(config.load().broker.get("ssh"))


def obtain(name: str, cfg: config.Config) -> tuple[store.Meta, providers.Provider, dict[str, dict[str, str]], str]:
    """The metadata, provider, variable overrides and secret of a credential, from the local store or the broker."""
    if store.exists(name):
        meta = store.load_meta(name)
        return meta, providers.get(meta.provider), cfg.provider_vars, store.read_secret(name)
    if alias := cfg.broker.get("ssh"):
        meta, provider, broker_vars, secret = broker.fetch(alias, name)
        overrides = {provider.name: broker_vars | cfg.provider_vars.get(provider.name, {})}
        return meta, provider, overrides, secret
    store.load_meta(name)
    raise AgentKeysError(f"no credential named {name!r}")


MINT_PLACEHOLDER = "<minted at run time>"  # noqa: S105 - shown by --dry-run instead of a token


def usable_secret(
    meta: store.Meta, provider: providers.Provider, secret: str, values: dict[str, str], dry_run: bool = False
) -> str:
    """What the tool receives: the stored secret, or for minting providers a short-lived credential made from it."""
    if not provider.mint:
        return secret
    return MINT_PLACEHOLDER if dry_run else mint.mint(meta, provider, secret, values).secret


def run_remote(opts: Options, cfg: config.Config, tool: str | None, name: str, source: str) -> int:
    host = opts.on or ""
    meta, provider, _, secret = obtain(name, cfg)
    node = config.find_node(cfg, host)
    if opts.proxy_port is not None:
        values = providers.variables(provider, cfg.provider_vars)
    else:
        values = providers.variables(provider, node.provider_vars if node else {})
    secret = usable_secret(meta, provider, secret, values, opts.dry_run)
    plan = launch.build(provider, tool, secret, opts.env_vars, remote.remote_file_path, values)
    env = dict(plan.env)
    env["AGENT_KEYS_ACTIVE"] = name
    current = policy.allowed()
    if opts.allow is not None or current is not None:
        env[policy.VAR] = policy.narrow(opts.allow if opts.allow is not None else sorted(current or []))
    argv = [opts.command[0], *plan.args, *opts.command[1:]]
    reverse = None
    if opts.proxy_port is not None:
        reverse = (tunnel.random_remote_port(), opts.proxy_port)
        env.update(tunnel.proxy_env(reverse[0]))
    if opts.dry_run:
        print(f"credential: {name} ({source}; provider {provider.name}, tool {tool or 'generic'})")
        if not node:
            print(f"note:       {host} is not a registered node; provider variables use their defaults")
        for key in sorted(env):
            shown = "<secret>" if key in plan.secret_env else env[key]
            print(f"env:        {key}={shown}")
        for line in remote.describe(host, argv, opts.tmux):
            print(line)
        if reverse:
            print(f"proxy:      ssh -R {reverse[0]} on {host} -> this machine's proxy on 127.0.0.1:{reverse[1]}")
        return 0
    if reverse and not tunnel.listening(reverse[1]):
        raise AgentKeysError(f"no agent-keys proxy on 127.0.0.1:{reverse[1]}; start one with: agent-keys proxy serve")
    store.record_use(name, f"{tool or os.path.basename(opts.command[0])} on {host}")
    return remote.run(host, env, plan, argv, opts.tmux, reverse)


def start_via(opts: Options, env: dict[str, str], cleanups: list) -> None:
    """Open the --via port forward, point the command's proxy variables at it, and register its clean-up."""
    host, port = tunnel.parse_target(opts.via or "")
    local_port, ssh_proc = tunnel.open_forward(host, port)
    env.update(tunnel.proxy_env(local_port))
    cleanups.append(lambda: tunnel.close(ssh_proc))


def run(opts: Options) -> int:
    if not opts.command:
        raise UsageError("no command given; see runas --help")
    cfg = config.load()
    command = opts.command[0]
    tool = opts.tool or tools.tool_for_command(command, cfg)
    if opts.on:
        name, source, mapping = opts.credential, "explicit", None
        if not name:
            name, source, mapping = defaults.resolve_mapping(tool, Path.cwd(), cfg)
        if not name:
            raise UsageError(f"--on needs a credential and {tool or 'the command'} has no default ({source})")
        defaults.require_mapped(tool, name, mapping, cfg)
        return run_remote(opts, cfg, tool, name, source)
    executable = tools.find_executable(command, defaults.shim_dirs(cfg))
    if defaults.is_shim(executable):
        raise AgentKeysError(f"{executable} is an agent-keys shim outside the shim directory; remove it from PATH")
    name, source, mapping = opts.credential, "explicit", None
    if not name and not opts.none:
        name, source, mapping = defaults.resolve_mapping(tool, Path.cwd(), cfg)
    if name:
        defaults.require_mapped(tool, name, mapping, cfg)

    if not name:
        if not (opts.none or opts.shim):
            hint = f"no default for {tool} ({source})" if tool else "the command is not a known tool"
            raise UsageError(f"no credential given and {hint}; name one, or pass --none to run without")
        if opts.dry_run:
            reason = "--none" if opts.none else f"default for {tool}: {source}"
            print(f"executable: {executable}\nargv:       {' '.join(opts.command)}\ncredential: none ({reason})")
            if opts.via:
                print(f"proxy:      via {opts.via} (ssh -L to a free local port)")
            return 0
        if opts.via:
            env, cleanups = dict(os.environ), []
            start_via(opts, env, cleanups)
            return launch.supervise(executable, opts.command, env, cleanups)
        os.execv(executable, opts.command)

    meta, provider, overrides, secret = obtain(name, cfg)

    run_dir: Path | None = None

    def file_path(file_name: str) -> str:
        nonlocal run_dir
        if run_dir is None:
            parent = fsutil.ensure_memory_dir(paths.runtime_dir() / "run")
            run_dir = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=parent))
        return str(run_dir / file_name)

    values = providers.variables(provider, {} if opts.via else overrides)
    secret = usable_secret(meta, provider, secret, values, opts.dry_run)
    plan = launch.build(provider, tool, secret, opts.env_vars, file_path, values)
    env = launch.base_env(opts.clean_env)
    env.update(plan.env)
    env["AGENT_KEYS_ACTIVE"] = name
    if opts.allow is not None:
        env[policy.VAR] = policy.narrow(opts.allow)
    argv = [command, *plan.args, *opts.command[1:]]

    if opts.dry_run:
        print(f"credential: {name} ({source}; provider {provider.name}, tool {tool or 'generic'})")
        for line in launch.describe(plan, argv, executable):
            print(line)
        if opts.via:
            print(f"proxy:      via {opts.via} (ssh -L to a free local port)")
        if run_dir is not None:
            os.rmdir(run_dir)
        return 0

    store.record_use(name, tool or os.path.basename(command))
    cleanups = []
    if run_dir is not None:
        cleanups.append(launch.remove_tree(run_dir))
        launch.write_files(plan)
    if opts.via:
        try:
            start_via(opts, env, cleanups)
        except AgentKeysError:
            for action in cleanups:
                action()
            raise
    if cleanups:
        return launch.supervise(executable, argv, env, cleanups)
    os.execve(executable, argv, env)
    return 0  # not reached


def main(argv: list[str] | None = None) -> int:
    try:
        return run(parse(sys.argv[1:] if argv is None else argv))
    except AgentKeysError as exc:
        print(f"runas: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
