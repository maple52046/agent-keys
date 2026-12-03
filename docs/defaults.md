# Default credentials and shims

A default lets a plain `codex`, `claude` or `agent` use a credential without anyone naming it, which is what you
want when you ask an agent to "let Codex and Claude help" and expect each to use its own key.

## Setting defaults

```sh
agent-keys default set codex alice-gateway
agent-keys default set cursor bob-cursor
agent-keys default set claude none          # Claude Code keeps its own login
agent-keys default list                     # which credential each tool uses here, and why
```

Resolution order, first match wins:

1. `AGENT_KEYS_DEFAULT_<TOOL>` in the environment, for example `AGENT_KEYS_DEFAULT_CODEX=alice-gateway`.
   A delegating agent can set it for one job.
2. `[defaults]` in the nearest `.agent-keys.toml` in the working directory or a parent. It contains names only,
   so a project can commit it:

   ```toml
   [defaults]
   codex = "team-gateway"
   ```

3. `[defaults]` in `~/.config/agent-keys/config.toml`, written by `agent-keys default set`.

`none` at any level means "no credential". An explicit credential (`runas NAME ...`) always wins, and
`AGENT_KEYS_ALLOW` applies to defaults too: a default outside the allowed list is an error, not a silent fallback.

## Shims

`runas codex ...` applies the default. To make plain `codex` do the same, install shims and put their directory
first in `PATH`:

```sh
agent-keys shim install                     # codex, claude, agent, cursor-agent
export PATH="$HOME/.local/share/agent-keys/shims:$PATH"   # in your shell profile
```

A shim runs `runas --shim <tool> "$@"`. With a default, the tool gets that credential; without one, the real tool
runs unchanged, so installing shims changes nothing until you set a default. runas skips the shim directory when
it looks for the real executable.

Bypass the shims with `runas --none <tool>` or the tool's absolute path. Remove them with
`agent-keys shim uninstall`.

Agents and services started without a login shell may not read your profile; put the `PATH` change where they
will see it, such as `~/.profile`, `~/.zshenv`, or the service's environment.
