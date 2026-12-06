---
name: run-as
description: >-
  Run another skill, task or command as one credential held by agent-keys, such as a project's GitHub App bot or a
  teammate's Cursor or gateway key, without changing that skill. Use when asked to run a skill or task as someone
  or some role, for example "/run-as xfarm-pm manage-project triage the inbox", "do this as the PM bot", or "use
  Fenny's key for this skill". Do not use for storing, checking or rotating credentials, for SSH identities, or
  when no credential is named or implied.
compatibility: >-
  Requires agent-keys 0.2 or later (https://github.com/maple52046/agent-keys) with runas and agent-keys on PATH, and
  the credential available on this machine (its local store or a configured broker).
license: MIT
---

# run-as

Run a target skill with one credential applied to the tools it uses (`gh`, `git`, `agent`, `codex`, `claude`, ...).
The target skill stays as written and keeps calling plain `gh` and the like; you set up the identity around it.

## Invocation

```
/run-as <credential> <skill> [task...]
/run-as <credential> -- <command...>
```

## 1. Check agent-keys and the credential

```sh
agent-keys --version
agent-keys show <credential>
```

The version must be 0.2 or later; an older one has no `agent-keys shell`, so stop and report that agent-keys on this
machine needs an update. `show` names the provider and owner. On `no credential named`, run `agent-keys broker list`
when a broker is configured; otherwise stop and report that the credential is not on this machine. Done when both
checks pass.

## 2. Start the identity

```sh
eval "$(agent-keys shell <credential>)"
```

Then check it in a separate shell command:

```sh
agent-keys shell --status
```

- `session: <credential>`: your shell keeps its environment between commands (Cursor does). Plain commands now
  carry the identity: **session mode**.
- `session: none`: every command starts a fresh shell (Claude Code and Codex do). Use **prefix mode**: put
  `runas <credential>` in front of every command of the target skill that runs one of the provider's tools, or a
  script that does:

  ```sh
  runas <credential> gh issue list -R <owner>/<repo>
  runas <credential> ./scripts/report.sh
  ```

Done when one command of the target skill runs as the credential. For a GitHub credential check the account with
`gh auth status 2>&1 | grep -i 'logged in'` (prefix it with `runas <credential>` in prefix mode, inside the pipe:
`runas <credential> gh auth status 2>&1 | grep -i 'logged in'`).

## 3. Run the target skill

Read the target skill's `SKILL.md` and follow it as written, in session mode with its commands unchanged and in prefix
mode with the prefix added. The secret never passes through you: you work with the credential's name only.

## 4. End the identity

In session mode run `eval "$(agent-keys shell --off)"`. Report which credential the work ran as.

## Gotchas

- `gh auth status` prints most of a GitHub App installation token. Whenever you or the target skill run it, pipe it
  through `grep -i 'logged in'` so only the account line reaches you.
- A GitHub App token cannot read `/user`: the account line of `gh auth status` shows `<app>[bot]`, while
  `gh api user` fails.
- Exit code 4 (`not allowed`) means this job's `AGENT_KEYS_ALLOW` excludes the credential; report it rather than
  working around it.
- Tools the provider does not serve are unaffected: a GitHub App credential leaves `agent` and `codex` alone.
- A GitHub App token lasts about an hour from the command that minted it; split longer jobs into separate commands.
- `agent-keys shell --status` showing a tool as `direct` means the session is not active in this shell; repeat step 2.
