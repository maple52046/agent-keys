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

3. The [workspace mapping](#workspace-mappings) for the working directory, in `config.toml` or synced from a hub.
4. `[defaults]` in `~/.config/agent-keys/config.toml`, written by `agent-keys default set`.

`none` at any level means "no credential". An explicit credential (`runas NAME ...`) always wins, and
`AGENT_KEYS_ALLOW` applies to defaults too: a default outside the allowed list is an error, not a silent fallback.
`agent-keys default list` shows where each answer came from; `--json` adds `available`, which is false when the
credential is neither in the store nor obtainable from a broker.

## Workspace mappings

A workspace mapping chooses a tool's credential under a directory without putting anything in the project:

```sh
agent-keys workspace set '~/workspaces/<project>' gh <cred>     # quote it so your shell keeps the ~
agent-keys workspace set '~/workspaces/<project>' git none      # git keeps its own login there
agent-keys workspace list --json
agent-keys workspace unset '~/workspaces/<project>' gh           # or omit the tool to drop the directory
```

```toml
[workspaces."~/workspaces/<project>"]
gh = "<cred>"
```

- Paths are absolute or start with `~/`, which is expanded on the machine that uses the mapping.
- For each tool, the mapping of the longest directory that contains the working directory wins. Directories match
  on whole path components after resolving symlinks, so `~/workspaces/<project>` does not cover
  `~/workspaces/<project>-other`. Map each worktree outside the workspace on its own.
- `.agent-keys.toml` and `AGENT_KEYS_DEFAULT_<TOOL>` still win over a mapping.
- `set` checks the credential like `default set` does, and installs the tool's shim (printing the `PATH` line when
  the shim directory is not on `PATH`).
- When a mapping names a credential this machine does not have, the tool fails with the mapping and the command
  that fixes it rather than running with another identity.

A hub declares mappings for its nodes with `--node` and deploys them with `agent-keys node sync`; see
[nodes](nodes.md#workspace-mappings-on-nodes). `agent-keys doctor` warns when a mapped tool has no shim or the shim
directory is not on `PATH`.

## Shims

`runas codex ...` applies the default. To make plain `codex` do the same, install shims and put their directory
first in `PATH`:

```sh
agent-keys shim install                     # codex, claude, agent, cursor-agent
export PATH="$HOME/.local/share/agent-keys/shims:$PATH"   # ~/.zshenv for zsh, ~/.profile for bash and sh
```

A shim runs `runas --shim <tool> "$@"`. With a default, the tool gets that credential; without one, the real tool
runs unchanged, so installing shims changes nothing until you set a default. runas skips the shim directory when
it looks for the real executable.

Bypass the shims with `runas --none <tool>` or the tool's absolute path. Remove them with
`agent-keys shim uninstall`.

Agents and services started without a login shell may not read your profile; put the `PATH` change where they
will see it, such as `~/.profile`, `~/.zshenv`, or the service's environment.
