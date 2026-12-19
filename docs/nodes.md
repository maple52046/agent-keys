# Using credentials on other machines

Your main machine (the hub) holds every credential. Other machines get only what you grant them, in one of three
ways:

| Mode | The machine stores | Who starts the work | Needs |
| --- | --- | --- | --- |
| Enrolled | encrypted copies, decrypted with its own identity | anyone on the machine | agent-keys and age there |
| Push (`runas --on`) | nothing | the hub | ssh from the hub to the machine |
| Broker | nothing | anyone on the machine | agent-keys there, ssh from the machine to the hub |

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

`--ssh` is what the hub passes to `ssh`: an alias from `~/.ssh/config`, an address, or `user@address`. Commands that
take a node (`grant`, `revoke`, `sync`, `rm`, `--node`) accept its name or its ssh target, including the bare
address of `user@address`. A target that several nodes share is refused; name the node instead.

`sync` also copies the user providers those credentials need, and deletes credentials it synced earlier that are
no longer granted. Credentials created on the node itself are left alone.

Revoking stops future syncs and re-encrypts the hub's copy without the node:

```sh
agent-keys node revoke lab-1 bob-cursor
agent-keys node sync lab-1           # deletes the node's copy
```

The node may still hold an old copy if it was offline or compromised. Rotate the key at its provider when that
matters.

### Workspace mappings on nodes

The hub can also decide which credential a tool uses under a directory on the node, so the project checked out
there needs no `.agent-keys.toml` (see [workspace mappings](defaults.md#workspace-mappings)):

```sh
agent-keys workspace set --node lab-1 '~/workspaces/<project>' gh <cred>
agent-keys node sync lab-1
```

- A mapped credential needs no grant: sync copies granted and mapped credentials alike, and re-encrypts a mapped
  credential for the node as soon as the mapping is set.
- Sync writes the node's mappings to `~/.config/agent-keys/workspaces.d/<hub>.toml` on the node and rewrites it
  every time. Mappings in the node's own `config.toml` win over it for the same path.
- A mapped tool defined in the hub's `[tools]` travels in the same file, so the node knows its executables
  without its own `[tools]` entry; one in the node's `config.toml` wins.
- Sync runs `agent-keys shim install <tools>` on the node in a login shell for the mapped tools. When the shim
  directory is not on that shell's `PATH`, it prints the line to add (`~/.zshenv` for zsh, `~/.profile` for bash
  and sh); it never edits shell files.
- After `agent-keys workspace unset --node lab-1 ...`, the next sync removes the mapping file and the
  credentials that only the mapping needed.

Broker nodes take workspace mappings too; see [the broker section](#workspace-mappings-on-broker-nodes).

`agent-keys node sync --all` syncs every enrolled node, and every broker node that has an ssh target or mappings,
and exits non-zero when any of them fails; add `--json`
for one result per node (`node`, `ok`, `credentials`, `workspaces`, `removed`, `output`, `error`).
`agent-keys workspace list --node lab-1 --json` and `agent-keys node list --json` show what the hub declares; run
`agent-keys default list --json` in the workspace on the node to see what it resolves.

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

## Broker: machines that fetch credentials on demand

When an agent runs on another machine (not started from the hub) and that machine can reach the hub over ssh, it
can ask the hub for a credential each time it needs one. Nothing is stored on the machine, every request is
logged on the hub, and access is revoked by removing one line.

On the machine, create a key used only for this, and point agent-keys at the hub:

```sh
ssh-keygen -t ed25519 -N "" -f ~/.ssh/agent-keys-broker
agent-keys broker use you@hub.example.com --identity ~/.ssh/agent-keys-broker
```

On the hub, register the machine (or switch an existing node with `agent-keys node set-trust lab-4 broker`), grant
credentials, and authorize its key with a forced command:

```sh
agent-keys node add lab-4 --trust broker --ssh lab-4
agent-keys node grant lab-4 alice-gateway
ssh lab-4 cat .ssh/agent-keys-broker.pub | agent-keys broker authorize lab-4 --key - --install
```

The first request from the machine has to accept the hub's host key, because the broker connects with
`BatchMode=yes`. On the machine, send one request by hand; it also proves the key works:

```sh
ssh -o StrictHostKeyChecking=accept-new -i ~/.ssh/agent-keys-broker you@hub.example.com list
```

The `authorized_keys` entry runs `agent-keys broker serve --node lab-4` with `restrict` (no shell, pty or
forwarding), so the key can only send `list` or `get <credential>`, and only granted credentials (and those its
workspace mappings name) are answered.
Provider definitions and the node's variables (`agent-keys var set --node lab-4 ...`) travel with the answer.

Then on the machine `runas alice-gateway claude` works; `agent-keys broker list` shows what is granted. On the hub,
`agent-keys broker log` shows recent requests. The hub's identity must be usable unattended (`identity.txt`) or
unlocked.

Anyone who controls the machine's broker key can fetch the granted credentials while the key is authorized, as
with an enrolled node. The difference is that nothing is stored there, every fetch is logged, and removing the
`authorized_keys` line revokes access at once.

### Workspace mappings on broker nodes

A broker node can take workspace mappings from the hub, so a plain `gh` in a workspace there fetches the mapped
credential from the broker:

```sh
agent-keys node add lab-4 --trust broker --ssh lab-4   # the hub needs ssh to the node to deploy mappings
agent-keys workspace set --node lab-4 '~/workspaces/<project>' gh <cred>
agent-keys node sync lab-4
```

- The broker answers a mapped credential without a grant, and stops answering it once the mapping is unset.
- Sync copies no credentials to a broker node. It writes the mappings and installs the shims as it does for an
  enrolled node, and warns when the node has no broker configured.
- Every use of a mapped tool fetches the credential over ssh, so the hub must be reachable at that moment.

## Changing a node's mode

`agent-keys node set-trust <node> <push|broker|enrolled>` switches a node between the three modes. It keeps the
node's ssh target, grants, variables and workspace mappings. Then it prints what remains to do on the node.
The steps for the new mode are those of a new node of that mode: [enrolled](#enrolled-nodes) (install, `init`) or
[broker](#broker-machines-that-fetch-credentials-on-demand) (install, a broker key, `broker use`, `broker authorize`).
The node needs a version of agent-keys with the features you use there, such as workspace mappings.

- Becoming enrolled needs the node's recipient (`--recipient age1...` or `--fetch-recipient`). It re-encrypts the
  node's credentials to that recipient; copy them with `agent-keys node sync <node>`.
- Leaving enrolled drops the recipient and re-encrypts the credentials without it. For a broker node,
  `agent-keys node sync <node>` then deletes the copies it synced. A push node cannot be synced, so delete them
  there by hand.
- A node with workspace mappings cannot become a push node; unset its mappings first.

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
