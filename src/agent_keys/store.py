"""The credential store: creds/<name>.age holds the encrypted secret, creds/<name>.toml the plain metadata."""

import datetime as dt
import json
import re
import socket
import tomllib
from dataclasses import asdict, dataclass, field

from . import ageutil, identity, paths, policy, tomlw
from .config import Config
from .errors import AgentKeysError, UsageError
from .fsutil import write_private

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SELF = "self"


@dataclass
class Meta:
    name: str
    provider: str
    owner: str = ""
    purpose: str = ""
    scopes: list[str] = field(default_factory=list)
    created: str = ""
    expires: str = ""
    source: str = ""
    revoke_url: str = ""
    notes: str = ""
    recipients: list[str] = field(default_factory=list)
    synced_from: str = ""
    params: dict[str, str] = field(default_factory=dict)

    def to_toml(self) -> dict:
        data = asdict(self)
        return {k: v for k, v in data.items() if v or k in ("name", "provider")}

    @classmethod
    def from_toml(cls, data: dict) -> "Meta":
        known = {f for f in cls.__dataclass_fields__}
        values = {k: v for k, v in data.items() if k in known}
        values["scopes"] = [str(s) for s in values.get("scopes", [])]
        values["recipients"] = [str(s) for s in values.get("recipients", [])]
        values["params"] = {str(k): str(v) for k, v in values.get("params", {}).items()}
        return cls(**values)

    def expiry_status(self, today: dt.date | None = None, warn_days: int = 14) -> str:
        if not self.expires:
            return ""
        today = today or dt.date.today()
        days = (dt.date.fromisoformat(self.expires) - today).days
        if days < 0:
            return "expired"
        if days <= warn_days:
            return f"expires in {days}d"
        return ""


def validate_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise UsageError(
            f"invalid credential name {name!r}: use 1-64 lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return name


def validate_date(value: str) -> str:
    if not value:
        return ""
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        raise UsageError(f"invalid date {value!r}: use YYYY-MM-DD") from None
    return value


def normalize_secret(raw: bytes, multiline: bool = False) -> bytes:
    """Validate a secret. Single-line secrets lose surrounding whitespace; multi-line ones (a PEM private key, for
    providers that declare secret_format = "multiline") keep their lines and end with one newline."""
    secret = raw.replace(b"\r\n", b"\n").strip(b"\n\t ")
    if not secret:
        raise UsageError("the secret is empty")
    if b"\x00" in secret or b"\r" in secret:
        raise UsageError("the secret must not contain NUL or carriage-return bytes")
    if b"\n" in secret:
        if not multiline:
            raise UsageError("the secret must be a single line for this provider")
        secret += b"\n"
    try:
        secret.decode("utf-8")
    except UnicodeDecodeError:
        raise UsageError("the secret must be valid UTF-8") from None
    return secret


def secret_path(name: str):
    return paths.creds_dir() / f"{validate_name(name)}.age"


def meta_path(name: str):
    return paths.creds_dir() / f"{validate_name(name)}.toml"


def exists(name: str) -> bool:
    return bool(NAME_RE.match(name)) and meta_path(name).exists() and secret_path(name).exists()


def names() -> list[str]:
    directory = paths.creds_dir()
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.toml") if NAME_RE.match(p.stem) and exists(p.stem))


def load_meta(name: str) -> Meta:
    path = meta_path(name)
    if not path.exists() or not secret_path(name).exists():
        raise AgentKeysError(f"no credential named {name!r}; see: agent-keys list")
    try:
        return Meta.from_toml(tomllib.loads(path.read_text()))
    except (tomllib.TOMLDecodeError, TypeError) as exc:
        raise AgentKeysError(f"{path}: {exc}") from None


def all_meta() -> list[Meta]:
    return [load_meta(n) for n in names()]


def save_meta(meta: Meta) -> None:
    write_private(meta_path(meta.name), tomlw.dumps(meta.to_toml()).encode())


def recipients_for(name: str, cfg: Config) -> dict[str, str]:
    result = {SELF: identity.recipient()}
    for node in cfg.nodes.values():
        if name in node.synced_credentials() and node.recipient:
            result[node.name] = node.recipient
    return result


def put(meta: Meta, secret: bytes, cfg: Config, multiline: bool = False) -> None:
    validate_name(meta.name)
    secret = normalize_secret(secret, multiline)
    recipients = recipients_for(meta.name, cfg)
    meta.recipients = sorted(recipients)
    meta.created = meta.created or dt.date.today().isoformat()
    write_private(secret_path(meta.name), ageutil.encrypt(secret, list(recipients.values())))
    save_meta(meta)


def read_secret(name: str, ident: bytes | None = None) -> str:
    policy.check(name)
    load_meta(name)
    ident = ident if ident is not None else identity.load()
    raw = ageutil.decrypt(secret_path(name), ident)
    return normalize_secret(raw, multiline=b"\n" in raw.strip()).decode()


def reencrypt(name: str, cfg: Config, ident: bytes) -> list[str]:
    """Encrypt a credential again for its current recipients; returns the recipient labels."""
    meta = load_meta(name)
    secret = read_secret(name, ident).encode()
    put(meta, secret, cfg, multiline=b"\n" in secret.strip())
    return meta.recipients


def remove(name: str) -> None:
    load_meta(name)
    secret_path(name).unlink(missing_ok=True)
    meta_path(name).unlink(missing_ok=True)


def record_use(name: str, tool: str) -> None:
    entry = {
        "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "name": name,
        "tool": tool,
        "host": socket.gethostname(),
    }
    try:
        paths.ensure_private_dir(paths.state_dir())
        with open(paths.usage_log(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def last_used() -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        lines = paths.usage_log().read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        name, ts = entry.get("name"), entry.get("ts")
        if isinstance(name, str) and isinstance(ts, str) and ts > result.get(name, ""):
            result[name] = ts
    return result
