---
name: use-agent-keys
description: >-
  Run Codex, Claude Code, Cursor CLI, gh, git or any command with a named credential from agent-keys
  (runas), on this machine, on another machine over ssh, or through another machine's proxy, and manage
  the stored credentials (import a key file, list, check, audit, create GitHub tokens), without the key
  ever passing through you. Use when asked to run or delegate work with a specific person's or team's
  key, token or API key (such as "use Cursor with Fenny's key" or "let Claude on node B use Saya's key"),
  when a request points at a key file, when briefing another agent that needs a credential, or when asked
  which key a tool uses or whether a key still works. Do not use for SSH keys, for installing or
  developing agent-keys, or for revoking keys at a provider.
compatibility: >-
  Requires agent-keys (https://github.com/maple52046/agent-keys) with runas and agent-keys on PATH, age,
  and Python 3.11 or later; ssh for runs on other machines.
license: MIT
---

# use-agent-keys

Run tools with credentials stored in agent-keys. You work with credential **names**; `runas` decrypts the
secret when the command starts and hands it to that command alone. Every command, brief, file, commit message
and reply you produce carries the name, never the secret.

## Prerequisites

`runas` and `agent-keys` are on `PATH`; `agent-keys doctor` checks the installation. When they are missing,
report it and point to https://github.com/maple52046/agent-keys instead of exporting keys by hand.

## Secrets stay out of your hands

- Run tools through `runas`. `agent-keys reveal` belongs to the user at their own terminal.
- A request that points at a key file ("the key is in /x/y/z") becomes an import, and you continue with the
  name:

  ```sh
  agent-keys import /x/y/z --name <owner>-<provider> --provider <provider> --owner <owner> --purpose "<what for>"
  ```

  Ask the user before adding `--delete`; other jobs may still read that file.
- When a secret appears in the conversation, store it only if asked, and tell the user it is now in the
  transcript and should be rotated.

## 1. Pick the credential

- Named explicitly: use it.
- Named by person or purpose ("Fenny's Cursor key"): match it in `agent-keys list` (owner, provider and purpose
  columns); ask when more than one fits.
- Not named: the tool's default applies. `agent-keys default list` shows which credential each tool uses here
  and why.

Done when you can state the credential name and why it is the right one.

## 2. Pick the command

| Where the tool runs | Command |
| --- | --- |
| Here | `runas <cred> <tool> [args]` |
| Another machine, started from here; it stores nothing | `runas --on <host> <cred> <tool> [args]`; add `--tmux <session>` for long jobs |
| Here, but the provider is unreachable or DNS is broken | `runas --via <hub> <cred> <tool> [args]` |
| Another machine that cannot reach the provider | `runas --on <host> --proxy <cred> <tool> [args]` |

In scripts write `--cred <name>` rather than a positional name. Preview with `runas --dry-run ...`, which masks
secrets. Done when the dry run shows the intended credential, tool and host.

## 3. Delegate with a credential

Put the credential name and the exact command in the brief, never a path or a value:

```text
Run Cursor with Fenny's key: runas fenny-cursor agent -p "<task>". Use no other credential.
```

Start the delegate with `AGENT_KEYS_ALLOW=<names it needs>` (or `runas --allow <names> ...`), so it can decrypt
nothing else; a child can narrow the list but never widen it. To make a delegate's plain `codex`, `claude` or
`agent` use a credential, set `AGENT_KEYS_DEFAULT_CODEX`, `AGENT_KEYS_DEFAULT_CLAUDE` or
`AGENT_KEYS_DEFAULT_CURSOR` to its name in the delegate's environment.

## 4. Manage credentials (when asked)

- Store: `agent-keys import <file> ...` for a key file; for a new secret, have the user run
  `agent-keys add <name> --provider <provider> ...`, which prompts without echo.
- Inspect: `agent-keys list`, `agent-keys show <name>`, `agent-keys check <name>` (does it work; scopes and
  expiry), `agent-keys audit` (expired, expiring, unused, over-broad, undocumented).
- GitHub token: `agent-keys new github <name> --scope <scope> --purpose "<what for>"` prints the creation link;
  the user creates the token and pastes it at the prompt.
- Defaults: `agent-keys default set <tool> <name>`, or `none` to keep the tool's own login.
- Another machine: `agent-keys node grant <node> <name>`, then `agent-keys node sync <node>` for an enrolled
  node.

## Failures

| Exit code or message | Meaning | Next step |
| --- | --- | --- |
| 3, `locked` | The machine's identity is passphrase-protected and not unlocked | Ask the user to run `agent-keys unlock --ttl <time>` in a terminal on that machine, then retry |
| 4, `not allowed` | The credential is outside `AGENT_KEYS_ALLOW` | Report it; this job was not granted that credential |
| `no adapter for <tool>` | The credential's provider does not serve this tool | Choose a credential whose provider lists the tool (`agent-keys providers`) |
| `no credential named` | Not in this store or its broker | Check `agent-keys list`, then ask |
| `no agent-keys proxy` | `--proxy` without a proxy running here | Ask the user to start `agent-keys proxy serve` |

## Gotchas

- `gh auth status` prints most of a GitHub token in its output; pipe it through `grep -i 'logged in'` to see only the
  account.
- To run a whole skill as one credential, use the `run-as` skill instead of prefixing each command by hand.

- `runas` reads its first argument as a credential only when a credential of that name exists; otherwise it is
  the command.
- Claude Code lets `~/.claude/settings.json` override environment variables. runas passes a private
  `--settings` file instead, so `ANTHROPIC_*` variables you set yourself have no effect.
- `codex login --with-api-key` and `gh auth login` write the key to disk in plain text; runas makes them
  unnecessary.
- `--proxy` lasts only as long as its ssh session, so it cannot run under `--tmux`.
- A run with `--on` needs only the tool on the remote machine; agent-keys is not installed there.
