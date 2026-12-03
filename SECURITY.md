# Security

## What agent-keys is for

agent-keys keeps credentials out of the places they usually leak from by accident:

- command lines (`ps`, `/proc/<pid>/cmdline`), shell history, and terminal scrollback;
- project repositories, tool config files, notes files, and backups;
- logs and the transcripts of agents that run commands for you.

Secrets are encrypted at rest with age. A secret is decrypted only when a command starts, and it reaches that
command through its environment or, when a tool can only read it from a config file, through a file with mode
`0600` on tmpfs that is deleted when the command exits.

## What it does not protect against

- **Code running as your user.** It can read your identity file, use `runas`, or read
  `/proc/<pid>/environ` of a process that holds a secret. Granting an agent the right to run `runas` grants it
  the use of the credentials it can name.
- **Root, or other administrators, on a machine you do not control.** They can read your home directory and the
  memory and environment of your processes. A passphrase-protected identity with a short unlock time narrows the
  window but does not close it.
- **The tool itself.** A tool that receives a key can send it anywhere it likes. Only use credentials with tools
  you trust.
- **A lost identity.** Without the identity (or its passphrase-protected backup) the store cannot be decrypted.
  Keep an offline backup.

## Recommendations

- Keep `identity.txt` only on machines you own. On shared or borrowed machines use a passphrase-protected
  identity and unlock it for as short a time as the work needs.
- Give each machine only the credentials it needs, and limit delegated agents with `AGENT_KEYS_ALLOW`.
- Never print a secret into an agent's transcript. `agent-keys reveal` exists for humans.
- When a machine that held a credential may be compromised, rotate the key at its provider. Removing it from
  agent-keys does not revoke it.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's
[security advisories](https://github.com/maple52046/agent-keys/security/advisories/new) rather than in a public
issue. Include the version or commit, the platform, and the steps to reproduce.
