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

## Concepts

- **Credential**: a named secret plus plain-text metadata. Stored as `creds/<name>.age` (encrypted) and
  `creds/<name>.toml` (metadata sidecar, no secrets).
- **Provider**: what a credential is for and how tools consume it, defined as a TOML data file. Built-in
  providers live in `src/agent_keys/providers/`; your own (for example a corporate LLM gateway) go in
  `~/.config/agent-keys/providers.d/`. Templates live in `examples/providers/`.
- **Tool adapter**: the part of a provider that maps a credential onto one tool: environment variables, extra
  command-line flags that carry no secret, and private files.
- **Identity**: the age key that decrypts the store. Either `identity.txt` (unattended use) or `identity.age`,
  protected by a passphrase and unlocked for a limited time.
- **Node**: another machine that may use some of your credentials.

## Commands

| Command | Purpose |
| --- | --- |
| `runas <credential> <command> [args...]` | Run a command with a credential applied. |
| `agent-keys init` | Create the identity and the store. |
| `agent-keys add` / `import` | Store a credential (secret read from a prompt, stdin, or a file). |
| `agent-keys list` / `show` | Show metadata only: provider, owner, purpose, scopes, expiry, last use. |
| `agent-keys check` | Ask the provider whether the credential still works. |
| `agent-keys reveal` | Print a secret, for the rare manual setup that needs it. Asks for confirmation. |

Run any command with `--help` for details.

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

Early development. Planned in this order:

1. Core: encrypted store, metadata, `runas`, providers for Cursor and custom gateways, adapters for Codex,
   Claude Code and Cursor CLI.
2. Nodes: per-machine identities, granting a machine a subset of credentials, passphrase unlock with a time limit.
3. Defaults and shims: `codex` silently uses its default credential, `claude` keeps its own login, and so on.
4. Remote runs: `runas --on <host>` pushes a credential to a machine that stores nothing.
5. Broker: machines that can reach your main machine fetch credentials on demand, with an audit log.
6. Tunnel: route a tool's traffic to its gateway through another machine.
7. GitHub tokens: guided creation, scope and expiry checks, audits.

## License

[MIT](LICENSE)
