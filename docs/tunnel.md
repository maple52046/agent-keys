# Reaching a provider through another machine

Some machines cannot reach a provider: a firewall blocks it, DNS returns wrong answers, or the network allows
outgoing ssh only. agent-keys can send just the tool's traffic through a machine that can reach the provider,
without root access, `/etc/hosts` edits, or a long-lived tunnel per port.

Both modes use the agent-keys proxy, an HTTP CONNECT proxy that listens on loopback only, tunnels to allowed
hosts, and resolves names on its own machine. TLS stays end to end between the tool and the provider.

## Run the proxy

On the machine that can reach the provider (usually your hub):

```sh
agent-keys proxy serve --allow llm.example.com --allow '*.cursor.sh'
```

Rules are `host[:port]` patterns with shell wildcards; the port defaults to 443. Without `--allow` any host on
port 443 is allowed. The default listening port is 47821 (`--port` to change it).

To keep it running, use a systemd user service, `~/.config/systemd/user/agent-keys-proxy.service`:

```ini
[Unit]
Description=agent-keys CONNECT proxy (loopback only)

[Service]
ExecStart=%h/.local/bin/agent-keys proxy serve --allow llm.example.com --allow *.cursor.sh
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload && systemctl --user enable --now agent-keys-proxy
loginctl enable-linger "$USER"    # keep it running while you are logged out
```

## The machine connects out: `--via`

When the machine that runs the tool can ssh to the proxy's machine:

```sh
runas --via hub alice-gateway codex exec "..."
runas --via hub:47821 --none curl https://llm.example.com/v1/models
```

runas opens `ssh -N -L` from a free local port to the proxy, sets `HTTPS_PROXY` for that command only, and closes
the forward when the command exits.

## The hub connects in: `runas --on ... --proxy`

When the hub can ssh to the machine but the machine cannot connect back:

```sh
runas --on lab-7 --proxy alice-gateway claude -p "..."
```

The ssh session that runs the command also carries `-R` from a random port on lab-7 to the hub's proxy, and the
command's `HTTPS_PROXY` points at it. The forward lasts as long as that session, so `--proxy` cannot be combined
with `--tmux`.

## Provider URLs

With a proxy, traffic leaves from the proxy's machine, so the provider's canonical URLs apply:

- `--via` uses the provider's default variables and ignores this machine's overrides (such as a local tunnel
  port);
- `--on ... --proxy` uses the hub's own variables rather than the node's.

## Which tools honour HTTPS_PROXY

Verified with Codex CLI 0.170, Claude Code 2.1, and Cursor CLI 2026.11: all three send their API traffic through
`HTTPS_PROXY`, and fail when the proxy refuses the provider's host. Other tools may ignore the variable; check with
a proxy that denies the provider and see whether the tool still works.
