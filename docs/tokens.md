# Service tokens (GitHub and others)

Service tokens are credentials like any other: a name, a secret, and metadata. The difference is that most of
the work is bookkeeping: remembering what each token is for, what it may do, and when it expires.

## Creating a GitHub token

```sh
agent-keys new github ci-read --scope repo --scope read:org --purpose "CI reads private repos" --expires 2027-03-01
```

agent-keys prints GitHub's token page with the scopes pre-selected and a description, waits for you to paste the
token (input hidden), checks it against the GitHub API, and stores it only if the check passes. It records the
scopes and expiry GitHub reports, the account the token belongs to, where it was created, and where to revoke it.

For a fine-grained token add `--fine-grained`; GitHub does not take pre-selected permissions in the URL, so set them
on the page.

A token created elsewhere can be stored with `agent-keys add <name> --provider github` and then filled in with
`agent-keys check <name> --update`.

## Using it

```sh
runas ci-read gh pr list                     # gh reads GH_TOKEN
runas ci-read git push                       # git over HTTPS through a credential helper that reads GH_TOKEN
runas ci-read ./scripts/release.sh           # scripts get GH_TOKEN and GITHUB_TOKEN
```

The token never appears on the command line. Do not run `gh auth login` with it: that stores the token in plain
text in `~/.config/gh/hosts.yml`.

## GitHub App (bot identity)

A GitHub App acts as its own bot account. Store its private key once; each run gets a fresh installation token:

```sh
agent-keys import ~/Downloads/my-app.private-key.pem --name team-bot --provider github-app \
  --param app_id=<APP_ID> --param installation_id=<INSTALLATION_ID> --purpose "PM bot for <owner>"
agent-keys check team-bot            # mints a token and lists the installation's repositories
runas team-bot gh issue list -R <owner>/<repo>
runas team-bot git push              # pushes as the app's bot over HTTPS
```

runas signs a JWT with `openssl` (the key goes in on stdin), exchanges it for an installation token that is valid
for about an hour, and passes only that token to the command as `GH_TOKEN` and `GITHUB_TOKEN`. Tokens are cached on
tmpfs until five minutes before they expire; `agent-keys check <name> --refresh` mints a new one, for example
after the app's permissions changed. `runas --on <host>` sends the minted token, not the key.

The installation ID is on the app's installation page (`https://github.com/settings/installations/<id>`, or the
organisation's equivalent). For GitHub Enterprise Server, override the API URL: `agent-keys var set github-app api
https://<host>/api/v3`.

## Keeping track

```sh
agent-keys list                  # purpose, expiry and last use at a glance
agent-keys show ci-read          # everything recorded about one credential
agent-keys check ci-read         # does it still work, and with which scopes and expiry?
agent-keys audit                 # what needs attention
agent-keys audit --check         # the same, and ask each provider whether the credential works
```

`audit` reports credentials that are expired or expire within 14 days, service tokens with no recorded expiry,
credentials without a purpose, GitHub tokens with broad scopes (such as `repo`, `workflow` or `admin:org`), and
credentials never used on this machine or unused for 90 days (`--unused-days`). It prints where to revoke each
flagged token when that is known.

Checks report what the provider says. GitHub returns the scopes of classic tokens only; for fine-grained tokens the
recorded permissions are whatever you entered.

## For a quick look during manual setup

Some applications need a token pasted into their own settings once. `agent-keys reveal <name>` prints it after a
confirmation. Never run it where an agent can read the output.

## Other services

Any service can be described by a provider file with `kind = "service"`, an `[env]` table, and optionally a
`[check]`, `[check.report_headers]`, `[check.report_json]` and `[new]` table. See
[`providers.md`](providers.md) and the built-in
[`github.toml`](../src/agent_keys/providers/github.toml).
