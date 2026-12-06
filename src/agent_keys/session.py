"""Shell sessions: make plain tool commands in the current shell use one credential.

`eval "$(agent-keys shell NAME)"` puts the shim directory first on PATH and sets AGENT_KEYS_DEFAULT_<TOOL>=NAME for
every tool NAME's provider serves, so plain `gh`, `git`, `agent`, ... and the scripts that call them apply NAME.
`eval "$(agent-keys shell --off)"` restores what was there before. The printed code holds names and paths only;
runas still decrypts the secret (or mints a token) for each command.

A session leaves AGENT_KEYS_ALLOW alone: it only chooses defaults among the credentials already allowed. Restoring a
saved allow-list on --off would let a delegated child widen its own limits.

Both directions are computed here from the environment this process inherits, so the output is plain `export` and
`unset` lines that any POSIX shell can evaluate.
"""

import os
import shlex
import shutil
from pathlib import Path

from . import broker, config, defaults, policy, providers, store, tools
from .errors import AgentKeysError

SESSION_VAR = "AGENT_KEYS_SESSION"
VARS_VAR = "AGENT_KEYS_SESSION_VARS"
PATH_VAR = "AGENT_KEYS_SESSION_PATH"
SAVED_PREFIX = "AGENT_KEYS_SESSION_SAVED_"


def _provider_of(name: str, cfg: config.Config) -> providers.Provider:
    if store.exists(name):
        return providers.get(store.load_meta(name).provider)
    if alias := cfg.broker.get("ssh"):
        for meta in broker.list_remote(alias):
            if meta.name == name:
                return providers.get(meta.provider)
    store.load_meta(name)
    raise AgentKeysError(f"no credential named {name!r}")


def _export(name: str, value: str) -> str:
    return f"export {name}={shlex.quote(value)}\n"


def activate_script(name: str) -> str:
    cfg = config.load()
    policy.check(name)
    provider = _provider_of(name, cfg)
    served = sorted(t for t in provider.tools if t in tools.table(cfg))
    if not served:
        raise AgentKeysError(f"provider {provider.name} of {name} serves no known tool; use runas {name} <command>")
    shim_dir = Path(cfg.shim_dir) if cfg.shim_dir else defaults.default_shim_dir()
    defaults.install_shims(cfg, shim_dir, served)

    lines = [deactivate_script()] if os.environ.get(SESSION_VAR) else []
    environ = _environ_after_deactivate()
    managed = [defaults.env_var(tool) for tool in served]
    for var in managed:
        if var in environ:
            lines.append(_export(SAVED_PREFIX + var, environ[var]))
    entries = environ.get("PATH", "").split(os.pathsep)
    if str(shim_dir) not in entries:
        lines.append(_export("PATH", os.pathsep.join([str(shim_dir), *[e for e in entries if e]])))
        lines.append(_export(PATH_VAR, str(shim_dir)))
    for tool in served:
        lines.append(_export(defaults.env_var(tool), name))
    lines.append(_export(VARS_VAR, " ".join(managed)))
    lines.append(_export(SESSION_VAR, name))
    return "".join(lines)


def _environ_after_deactivate() -> dict[str, str]:
    """The environment as it will be once a running session (if any) is turned off."""
    environ = dict(os.environ)
    if not environ.get(SESSION_VAR):
        return environ
    for var in environ.get(VARS_VAR, "").split():
        if SAVED_PREFIX + var in environ:
            environ[var] = environ.pop(SAVED_PREFIX + var)
        else:
            environ.pop(var, None)
    if added := environ.get(PATH_VAR):
        environ["PATH"] = os.pathsep.join(e for e in environ.get("PATH", "").split(os.pathsep) if e != added)
    return environ


def deactivate_script() -> str:
    if not os.environ.get(SESSION_VAR):
        return ""
    lines = []
    for var in os.environ.get(VARS_VAR, "").split():
        if SAVED_PREFIX + var in os.environ:
            lines.append(_export(var, os.environ[SAVED_PREFIX + var]))
            lines.append(f"unset {SAVED_PREFIX}{var}\n")
        else:
            lines.append(f"unset {var}\n")
    if added := os.environ.get(PATH_VAR):
        kept = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e != added]
        lines.append(_export("PATH", os.pathsep.join(kept)))
        lines.append(f"unset {PATH_VAR}\n")
    lines.append(f"unset {VARS_VAR} {SESSION_VAR}\n")
    return "".join(lines)


def describe() -> str:
    cfg = config.load()
    active = os.environ.get(SESSION_VAR)
    out = [f"session: {active or 'none'}"]
    for tool, executables in sorted(tools.table(cfg).items()):
        credential, source = defaults.resolve(tool, Path.cwd(), cfg)
        resolved = shutil.which(executables[0])
        if resolved is None:
            via = "not installed"
        else:
            via = "shim" if defaults.is_shim(resolved) else "direct (no credential applied)"
        out.append(f"{tool:8} {executables[0]:12} -> {via:32} credential: {credential or '-'} ({source})")
    return "\n".join(out)
