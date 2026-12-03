# Using credentials on other machines

Your main machine (the hub) holds every credential. Other machines get only what you grant them, in one of two
ways: an enrolled node keeps encrypted copies and decrypts them itself, while a push target stores nothing and
receives a credential for the duration of one command.

## Enrolled nodes

An enrolled node has its own identity and keeps copies of the credentials granted to it, encrypted so that both
the hub and the node can decrypt them.

On the node:

```sh
./install.sh                         # needs Python 3.11+ and age on PATH
agent-keys init --passphrase         # recommended on shared or borrowed machines
```

On the hub:

```sh
agent-keys node add lab-1 --ssh lab-1 --fetch-recipient
agent-keys node grant lab-1 alice-gateway bob-cursor   # re-encrypts them for lab-1 as well
agent-keys node sync lab-1                             # copies only the granted credentials over ssh
```

`sync` also copies the user providers those credentials need, and deletes credentials it synced earlier that are
no longer granted. Credentials created on the node itself are left alone.

Revoking stops future syncs and re-encrypts the hub's copy without the node:

```sh
agent-keys node revoke lab-1 bob-cursor
agent-keys node sync lab-1           # deletes the node's copy
```

The node may still hold an old copy if it was offline or compromised. Rotate the key at its provider when that
matters.

## Push: machines that store nothing

For borrowed, idle or short-lived machines, skip enrollment and push the credential for one command:

```sh
runas --on lab-3 alice-gateway codex exec "run the benchmarks"
runas --on lab-3 --tmux review alice-gateway claude      # detached; attach with ssh -t lab-3 tmux attach -t review
```

The machine needs only the tool and ssh access; agent-keys is not installed there. runas decrypts locally, stages
the environment and private files in a fresh directory under `/dev/shm/agent-keys-run-<uid>` (refusing anything
that is not tmpfs), and the command deletes the environment file as soon as it has read it and the directory when
it exits. `/dev/shm` is used rather than `XDG_RUNTIME_DIR` because the latter is removed when your last login
session ends, which would pull files from under a command still running in tmux. A failed start removes what was
staged.

The secret exists on the remote machine only in the command's memory and environment, and in its private files
while it runs. Root on that machine can read them during that time.

If the machine reaches the provider differently from your hub, register it and set its variables; runas --on uses
them instead of your own:

```sh
agent-keys node add lab-3 --trust push --ssh lab-3
agent-keys var set --node lab-3 my-gateway gateway https://gateway.example.com:59527
```

`AGENT_KEYS_ALLOW` (or `--allow`) is forwarded, so a delegated agent on the remote machine stays limited.

## Passphrase identities and unlocking

With `init --passphrase`, the identity is stored as `identity.age`. Nothing can be decrypted until a person
unlocks it at a terminal:

```sh
agent-keys unlock --ttl 8h           # asks for the passphrase
agent-keys status                    # shows how long it stays unlocked
agent-keys lock                      # forget it now
```

The unlocked identity lives on tmpfs (mode `0600`) until it expires or you lock it. While it is locked, `runas`
fails immediately with exit code 3 and a hint to unlock; it never waits for input, so agents do not hang.

Choose the mode per machine:

| Machine | Identity | Why |
| --- | --- | --- |
| Your own workstation | `identity.txt` | Agents can work unattended. |
| Shared, borrowed, or team server | `identity.age` + `unlock` | A copied home directory reveals nothing; root can still read memory while unlocked. |

## Machine-specific gateway URLs

A provider can declare variables, and each machine can override them in its own `config.toml`, which `sync` never
touches. This covers machines that reach a gateway through a tunnel or proxy:

```sh
agent-keys var list my-gateway
agent-keys var set my-gateway gateway https://gateway.example.com:59527
agent-keys var unset my-gateway gateway
```

## Shared machines

- Grant only the credentials the work on that machine needs.
- Prefer `identity.age` and short unlocks.
- Run agents with `AGENT_KEYS_ALLOW` so a delegated agent can only use the credential named in its brief.
- Assume anyone with root on the machine can use whatever is unlocked there.
