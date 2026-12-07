# agent-keys

Encrypted credentials for agent CLIs (Codex, Claude Code, Cursor CLI) and developer tools (GitHub, and more),
injected into one process at a time.

```sh
runas alice-gateway codex exec "fix the failing test"   # Codex with Alice's gateway key
runas bob-cursor agent -p "review this diff"             # Cursor CLI with Bob's key
runas ci-readonly gh pr list                             # gh with a read-only GitHub token
```

Keys never appear on the command line, in shell history, in project repositories, or in the tool's own config
files. They are stored encrypted with [age](https://age-encryption.org), decrypted only when a command starts, and
handed to that command through its environment (or, when a tool insists on a config file, through a private file
on tmpfs that is removed when the command exits).

## Why

People who work with several agent CLIs often hold several keys: their own, keys shared by teammates, keys for
different gateways or quotas, plus a pile of GitHub and service tokens. The usual result is plain-text keys in a
notes file, `export` lines in a shell profile, and long-forgotten tokens whose scope nobody remembers.

agent-keys gives every credential a name and a short record (provider, owner, purpose, scopes, expiry), keeps the
secret encrypted, and lets you, or an agent you delegate to, pick any combination of tool and credential:

- Job A: Cursor CLI with a teammate's key.
- Job B: Claude Code with your own key.
- Job C: Codex with another teammate's key, on a different machine.

A brief for a delegated agent says "use `alice-gateway`", never a file path or a key.

## Quick start

```sh
agent-keys init                                   # creates ~/.config/agent-keys/identity.txt
agent-keys add bob-cursor --provider cursor \
  --owner bob --purpose "code review quota"      # prompts for the key without echoing it
agent-keys import ~/old/alice.key --name alice-gateway --provider my-gateway --delete
agent-keys list                                   # metadata only, never secrets
agent-keys check alice-gateway                    # does the key still work?
runas bob-cursor agent -p "summarise the open TODOs"
runas --dry-run alice-gateway claude -p hi        # see what would be injected, secrets masked
```

To use credentials on other machines, see [`docs/nodes.md`](docs/nodes.md). To give each tool a default
credential (so a plain `codex` uses Alice's key while `claude` keeps its own login), or a credential per
workspace directory that a hub deploys to its nodes, see [`docs/defaults.md`](docs/defaults.md). For machines that cannot reach a provider themselves, see
[`docs/tunnel.md`](docs/tunnel.md). For GitHub and other service tokens, see [`docs/tokens.md`](docs/tokens.md).

A corporate gateway needs a provider file first; copy
[`examples/providers/apim-gateway.toml`](examples/providers/apim-gateway.toml) to
`~/.config/agent-keys/providers.d/` and adjust it. [`docs/providers.md`](docs/providers.md) describes the format.

## Concepts

- **Credential**: a named secret plus plain-text metadata. Stored as `creds/<name>.age` (encrypted) and
  `creds/<name>.toml` (metadata sidecar, no secrets).
- **Provider**: what a credential is for and how tools consume it, defined as a TOML data file. Built-in
  providers live in [`src/agent_keys/providers/`](src/agent_keys/providers/); your own (for example a corporate
  LLM gateway) go in `~/.config/agent-keys/providers.d/`.
- **Tool adapter**: the part of a provider that maps a credential onto one tool: environment variables, extra
  command-line flags that carry no secret, and private files.
- **Identity**: the age key that decrypts the store. Either `identity.txt` (unattended use) or `identity.age`,
  protected by a passphrase and unlocked for a limited time.
- **Node**: another machine that may use some of your credentials.

## Commands

| Command | Purpose |
| --- | --- |
| `runas <credential> <command> [args...]` | Run a command with a credential applied. |
| `runas --on <host> [--tmux <name>] ...` | Run it on another machine over ssh; that machine stores nothing. |
| `runas --via <host> ...`, `runas --on <host> --proxy ...` | Send the tool's traffic through another machine. |
| `agent-keys proxy serve` | The loopback CONNECT proxy those two use. |
| `agent-keys skill install/status` | Install the agent skills (`use-agent-keys`, `run-as`). |
| `eval "$(agent-keys shell <credential>)"` | Make plain `gh`, `git`, `agent`, ... in this shell use one credential; `--off` ends it. |
| `agent-keys init` | Create the identity and the store. |
| `agent-keys add` / `import` | Store a credential (secret read from a prompt, stdin, or a file). |
| `agent-keys list` / `show` | Show metadata only: provider, owner, purpose, scopes, expiry, last use. |
| `agent-keys check` | Ask the provider whether the credential still works. |
| `agent-keys reveal` | Print a secret, for the rare manual setup that needs it. Asks for confirmation. |
| `agent-keys new <provider> <name>` | Create a token at its provider (guided), verify it, and store it with its scopes and expiry. |
| `agent-keys audit` | Find expired, expiring, unused, over-broad or undocumented credentials. |
| `agent-keys edit` / `rm` | Change metadata, or delete a credential (deleting does not revoke it). |
| `agent-keys providers` / `doctor` / `status` | Inspect providers, the installation, and the identity. |
| `agent-keys unlock` / `lock` | Unlock a passphrase-protected identity for a limited time, or forget it now. |
| `agent-keys node add/grant/revoke/sync/set-trust/rm/list` | Let another machine use a subset of your credentials. |
| `agent-keys broker serve/authorize/use/list/log` | Serve granted credentials to machines that ask over ssh. |
| `agent-keys var list/set/unset` | Override a provider variable (such as a gateway URL) on this machine. |
| `agent-keys default list/set/unset` | Choose the credential a tool uses when none is named. |
| `agent-keys workspace set/unset/list` | Choose it per directory, here or (with `--node`, deployed by `node sync`) on a node. |
| `agent-keys shim install/uninstall` | Make plain `codex`, `claude` and `agent` use their defaults. |

Run any command with `--help` for details.

### How runas applies a credential

- The first argument is the credential when a credential of that name exists; `--cred NAME` is explicit.
  Without one, the tool's default applies; `--none` runs the tool with no credential.
- The command's name selects the tool adapter: `codex`, `claude`, `agent` / `cursor-agent`, `gh`, `git`.
  When the command is a known tool and the credential's provider has no adapter for it, runas refuses instead
  of silently letting the tool fall back to its own login. Other commands get the provider's generic
  environment, or the variable you name with `--env`.
- Codex receives `-c` overrides that point it at the provider and read the key from an environment variable;
  your `~/.codex/config.toml` (model, trust settings) still applies.
- Claude Code lets `~/.claude/settings.json` override the process environment, so it receives a private
  settings file with `--settings`, on tmpfs with mode `0600`; runas stays alive and removes the file when
  Claude exits.
- `AGENT_KEYS_ALLOW=a,b` limits which credentials a process tree can decrypt; `runas --allow` narrows it for
  the command it starts and can never widen it.

## Agent skills

agent-keys ships two skills in the [Agent Skills](https://agentskills.io) format, versioned with the CLI so they
always describe the commands you have installed:

- [`run-as`](src/agent_keys/skills/run-as/SKILL.md) runs another skill as one credential without changing that
  skill: `/run-as team-bot manage-project triage the inbox`. In agents whose shell keeps its environment (Cursor) it
  starts a session with `agent-keys shell`, so the target skill's plain `gh` and `git` commands carry the identity;
  in agents that start a fresh shell per command (Claude Code, Codex) it prefixes those commands with `runas`.
- [`use-agent-keys`](src/agent_keys/skills/use-agent-keys/SKILL.md) teaches agents to run tools with `runas`, turn
  key file paths into stored credentials, and brief delegated agents with credential names instead of keys.

```sh
agent-keys skill install --user                       # every project on this machine
agent-keys skill install --project ~/src/my-app       # then commit .agents/skills and .claude/skills
agent-keys skill install --project ~/src/x --layout skills   # projects that generate their own adapters
agent-keys skill status --user                        # are the installed copies current?
```

`--user` writes `~/.agents/skills` (read by Cursor and Codex) and `~/.claude/skills` (Claude Code). The default
project layout puts the skill in `.agents/skills/` and a Claude Code adapter in `.claude/skills/`. Installed copies
are plain files: run `install` again after upgrading agent-keys (`--force` replaces copies that differ).

## Security model

agent-keys protects against **accidental exposure**: keys in shell history, `ps` output, logs, repositories,
backups, notes files, and agent transcripts.

It does not protect against code that already runs as your user on the same machine, or against root on a
machine you do not control. Such code can read your identity file or the environment of a running process. On
shared or borrowed machines, keep only the credentials that machine needs, prefer a passphrase-protected identity
with a short unlock time, and rotate a key at its provider if the machine may be compromised.

See [`SECURITY.md`](SECURITY.md) for details and for reporting vulnerabilities.

## Requirements

- Linux or macOS, Python 3.11 or later (standard library only).
- [age](https://github.com/FiloSottile/age) 1.1 or later (`age` and `age-keygen` on `PATH`).

## Install

```sh
git clone https://github.com/maple52046/agent-keys.git
cd agent-keys
./install.sh            # links bin/runas and bin/agent-keys into ~/.local/bin
```

No root access and no Python packages are required, so the same checkout works on borrowed machines.
`pipx install .` also works.

## Status

Early development (0.1). Implemented: the encrypted store and metadata, `runas` with adapters for Codex, Claude
Code, Cursor CLI, gh and git, providers for Cursor, GitHub tokens, GitHub Apps (short-lived installation tokens
minted per run) and custom gateways, enrolled nodes with passphrase
unlock, defaults and shims, remote runs (`--on`), the broker, the proxy (`--via`, `--proxy`), guided token
creation and audits. Interfaces may still change before 1.0.

## License

[MIT](LICENSE)
