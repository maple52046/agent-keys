"""Turn a credential and a provider into a launch plan, then start the command with it."""

import json
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .errors import AgentKeysError
from .fsutil import write_private
from .providers import FILE_REF, SECRET, Provider, expand

KEEP_IN_CLEAN_ENV = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "COLORTERM", "TZ", "TMPDIR",
    "DISPLAY", "WAYLAND_DISPLAY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
}  # fmt: skip
KEEP_PREFIXES = ("LC_", "XDG_", "AGENT_KEYS_")


@dataclass
class LaunchPlan:
    env: dict[str, str] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    file_paths: dict[str, str] = field(default_factory=dict)
    secret_env: set[str] = field(default_factory=set)


def _substitute(value, secret: str, values: dict[str, str]):
    if isinstance(value, str):
        return expand(value, values).replace(SECRET, secret)
    if isinstance(value, list):
        return [_substitute(v, secret, values) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, secret, values) for k, v in value.items()}
    return value


def build(
    provider: Provider,
    tool: str | None,
    secret: str,
    extra_env: list[str],
    file_path: Callable[[str], str],
    values: dict[str, str] | None = None,
) -> LaunchPlan:
    """Build the environment, extra arguments and private files that apply `secret` to `tool`."""
    values = provider.vars if values is None else values
    if tool is not None and tool not in provider.tools and not extra_env:
        raise AgentKeysError(
            f"provider {provider.name!r} has no adapter for {tool}; "
            f"add [tools.{tool}] to {provider.source} or pass --env VAR to choose a variable"
        )
    plan = LaunchPlan()
    sources = [provider.env]
    spec = provider.tools.get(tool) if tool else None
    if spec:
        sources.append(spec.env)
    for source in sources:
        for key, template in source.items():
            plan.env[key] = _substitute(template, secret, values)
            if SECRET in template:
                plan.secret_env.add(key)
    for var in extra_env:
        plan.env[var] = secret
        plan.secret_env.add(var)
    if spec:
        for name, fspec in spec.files.items():
            content = _substitute(fspec.content, secret, values)
            text = json.dumps(content, indent=2) if fspec.format == "json" else str(content)
            plan.files[name] = text.encode()
            plan.file_paths[name] = file_path(name)
        plan.args = [FILE_REF.sub(lambda m: plan.file_paths[m.group(1)], expand(arg, values)) for arg in spec.args]
    if not plan.env and not plan.files:
        raise AgentKeysError(
            f"provider {provider.name!r} does not say how to pass the credential to this command; "
            "pass --env VAR to choose a variable"
        )
    return plan


def base_env(clean: bool) -> dict[str, str]:
    if not clean:
        return dict(os.environ)
    return {k: v for k, v in os.environ.items() if k in KEEP_IN_CLEAN_ENV or k.startswith(KEEP_PREFIXES)}


def describe(plan: LaunchPlan, argv: list[str], executable: str) -> list[str]:
    """A human-readable view of a plan with every secret masked."""
    lines = [f"executable: {executable}", "argv:       " + " ".join(argv)]
    for key in sorted(plan.env):
        shown = "<secret>" if key in plan.secret_env else plan.env[key]
        lines.append(f"env:        {key}={shown}")
    for name, path in sorted(plan.file_paths.items()):
        lines.append(f"file:       {name} -> {path} (mode 0600, removed on exit, contains the secret)")
    return lines


def write_files(plan: LaunchPlan) -> None:
    for name, data in plan.files.items():
        write_private(Path(plan.file_paths[name]), data)


def supervise(executable: str, argv: list[str], env: dict[str, str], cleanups: list[Callable[[], None]]) -> int:
    """Run the command as a child so its private files (and tunnel) can be removed when it exits."""

    def clean() -> None:
        for action in cleanups:
            action()

    previous = {}
    try:
        proc = subprocess.Popen(argv, executable=executable, env=env)
    except OSError as exc:
        clean()
        raise AgentKeysError(f"{argv[0]}: {exc.strerror}") from None

    def forward(signum, _frame):
        if proc.poll() is None:
            proc.send_signal(signum)

    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, forward)
        for sig in (signal.SIGINT, signal.SIGQUIT):
            previous[sig] = signal.signal(sig, lambda *_: None)
        code = proc.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        clean()
    return code if code >= 0 else 128 - code


def remove_tree(path: Path) -> Callable[[], None]:
    return lambda: shutil.rmtree(path, ignore_errors=True)
