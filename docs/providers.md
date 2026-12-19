# Writing a provider

A provider is a TOML file that says what a credential is for and how each tool receives it. Built-in providers
ship in [`src/agent_keys/providers/`](../src/agent_keys/providers/). Put your own in
`~/.config/agent-keys/providers.d/<name>.toml`; a file there replaces a built-in provider with the same `name`.

List what is loaded with `agent-keys providers`.

## Fields

```toml
name = "my-gateway"          # defaults to the file name
kind = "llm"                 # "llm" or "service"
description = "One line shown by agent-keys providers."

[check]                      # optional: used by agent-keys check
url = "https://gateway.example.com/v1/models"   # http or https; must not contain the secret
method = "GET"               # default GET
headers = { "Authorization" = "Bearer {secret}" }
expect_status = [200]        # default [200]; redirects are not followed and count as failures

[check.report_headers]       # optional: response headers to show, and to record with check --update
scopes = "X-OAuth-Scopes"    # recorded as the credential's scopes
expires = "Example-Token-Expiration"   # first 10 characters recorded as the expiry date

[check.report_json]          # optional: top-level fields of a JSON response body to show
owner = "login"              # recorded as the owner when none is set

[new]                        # optional: guided creation with agent-keys new <provider> <name>
url = "https://example.com/tokens/new?scopes={scopes}&description={description}"
revoke_url = "https://example.com/tokens"
fine_grained_url = "https://example.com/fine-grained/new"          # used with --fine-grained
fine_grained_revoke_url = "https://example.com/fine-grained"
broad_scopes = ["admin"]     # scopes agent-keys audit flags as broad

[env]                        # applied to every command, including unknown ones such as scripts
EXAMPLE_API_KEY = "{secret}"

secret_format = "line"       # "line" (default) or "multiline" (such as a PEM key; requires [mint])
required_params = []         # non-secret settings each credential must carry: agent-keys add --param KEY=VALUE

[mint]                       # optional: turn the stored secret into a short-lived one for each run
type = "github-app-installation-token"   # the only type so far; reads params app_id and installation_id
api = "{var:api}"            # with [mint], {secret} everywhere below means the minted value, not the stored one

[vars]                       # optional defaults for {var:NAME}; override per machine with agent-keys var set
gateway = "https://gateway.example.com"

[tools.codex]                # applied when the command is the codex tool
env = { SOME_VAR = "{secret}" }
args = ["-c", 'model_provider="x"']             # inserted right after the program name

[tools.claude]
args = ["--settings", "{file:settings}"]        # {file:NAME} becomes the path of a private file

[tools.claude.files.settings]
format = "json"              # "json" (content is a table) or "text" (content is a string)
[tools.claude.files.settings.content.env]
ANTHROPIC_CUSTOM_HEADERS = "X-Api-Key: {secret}"
```

## Placeholders

- `{secret}` is replaced with the secret in `env` values, file contents and check headers. It is rejected in
  `args` and in `check.url`, because command lines and URLs end up in process lists and logs.
- `{var:NAME}` is allowed everywhere and is replaced first. Defaults come from `[vars]`; a machine overrides
  them in its own `config.toml` (`agent-keys var set <provider> <name> <value>`), which `node sync` never
  overwrites. Values must not contain braces.
- `{file:NAME}` is allowed only in `args`. runas writes the file to a fresh directory under the runtime
  directory (tmpfs, mode `0700`), with mode `0600`, keeps running while the command runs, and deletes the
  directory when the command exits.

## Tools

The tool is chosen from the command's name:

| Tool | Executables |
| --- | --- |
| `codex` | `codex` |
| `claude` | `claude` |
| `cursor` | `agent`, `cursor-agent` |
| `gh` | `gh` |
| `git` | `git` |

Add your own in `~/.config/agent-keys/config.toml`:

```toml
[tools]
mytool = ["mytool", "mytool-beta"]
```

A hub's definition reaches a node with the node's workspace mappings that use the tool (`agent-keys node sync`).

When the command is a known tool and the provider has no `[tools.<tool>]` table, runas refuses to run it unless
`--env VAR` names a variable for the secret. This keeps a tool from silently falling back to its own login
while you believe it uses the credential you named. A provider that should apply its generic `[env]` to a
known tool declares an empty table for it, for example `[tools.gh]`.

## Testing a provider

```sh
agent-keys providers                       # does it parse?
agent-keys check <credential>              # does the check pass?
runas --dry-run <credential> <tool> ...    # what would be injected, with secrets masked
```
