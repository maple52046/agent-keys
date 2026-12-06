"""Minting: turn a stored long-lived secret into the short-lived credential a tool actually receives.

github-app-installation-token: the stored secret is a GitHub App's private key (PEM), and the credential's params
give app_id and installation_id. runas signs a JWT with openssl (the key goes in on stdin, never to a file or
argv), exchanges it for an installation token that GitHub keeps valid for about an hour, and caches the token on
tmpfs until five minutes before it expires. The private key never reaches the tool.
"""

import base64
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .errors import AgentKeysError
from .fsutil import ensure_memory_dir, read_private, write_private
from .providers import Provider, expand
from .store import Meta

REFRESH_MARGIN_SECONDS = 300


@dataclass
class Minted:
    secret: str
    expires_at: str
    cached: bool


def mint(meta: Meta, provider: Provider, secret: str, values: dict[str, str], refresh: bool = False) -> Minted:
    kind = provider.mint.get("type")
    if kind == "github-app-installation-token":
        return _github_app(meta, provider, secret, values, refresh)
    raise AgentKeysError(f"provider {provider.name}: unknown mint type {kind!r}")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sign_rs256(data: bytes, pem: str) -> bytes:
    openssl = shutil.which("openssl")
    if not openssl:
        raise AgentKeysError("openssl not found on PATH; it signs GitHub App tokens")
    with tempfile.TemporaryDirectory(prefix="agent-keys-jwt-") as tmp:
        unsigned = Path(tmp) / "unsigned"
        unsigned.write_bytes(data)
        proc = subprocess.run(
            [openssl, "dgst", "-sha256", "-sign", "/dev/stdin", "-binary", str(unsigned)],
            input=pem.encode(),
            capture_output=True,
            check=False,
        )
    if proc.returncode != 0 or not proc.stdout:
        raise AgentKeysError("openssl could not sign with the stored private key (is it the app's PEM key?)")
    return proc.stdout


def github_jwt(app_id: str, pem: str, now: int | None = None) -> str:
    """An app JWT: iat backdated 60 s for clock drift, exp 9 minutes ahead (GitHub allows at most 10)."""
    now = int(time.time()) if now is None else now
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iat": now - 60, "exp": now + 540, "iss": app_id}
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    unsigned = f"{header}.{payload}".encode()
    return f"{header}.{payload}.{_b64url(_sign_rs256(unsigned, pem))}"


def _cache_file(meta: Meta, api: str, app_id: str, installation_id: str) -> Path:
    key = hashlib.sha256(f"{meta.name}|{api}|{app_id}|{installation_id}".encode()).hexdigest()[:24]
    return paths.runtime_dir() / "mint" / f"{key}.json"


def _seconds_left(expires_at: str) -> float:
    return (dt.datetime.fromisoformat(expires_at.replace("Z", "+00:00")) - dt.datetime.now(dt.UTC)).total_seconds()


def _github_app(meta: Meta, provider: Provider, pem: str, values: dict[str, str], refresh: bool) -> Minted:
    app_id, installation_id = meta.params.get("app_id", ""), meta.params.get("installation_id", "")
    if not (app_id.isdigit() and installation_id.isdigit()):
        raise AgentKeysError(
            f"{meta.name}: app_id and installation_id must be set to numbers; "
            f"agent-keys edit {meta.name} --param app_id=<id> --param installation_id=<id>"
        )
    api = expand(str(provider.mint.get("api", "https://api.github.com")), values).rstrip("/")
    if not api.startswith(("https://", "http://")):
        raise AgentKeysError(f"provider {provider.name}: mint.api must be an http or https URL")
    cache = _cache_file(meta, api, app_id, installation_id)
    if refresh:
        cache.unlink(missing_ok=True)
    else:
        try:
            cached = json.loads(read_private(cache))
            if _seconds_left(cached["expires_at"]) > REFRESH_MARGIN_SECONDS:
                return Minted(cached["token"], cached["expires_at"], True)
        except (OSError, ValueError, KeyError, AgentKeysError):
            pass

    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{api}/app/installations/{installation_id}/access_tokens",
        method="POST",
        data=b"",
        headers={
            "Authorization": f"Bearer {github_jwt(app_id, pem)}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-keys",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read()).get("message", "")
        except ValueError:
            message = ""
        raise AgentKeysError(f"GitHub refused the installation token (HTTP {exc.code}: {message})") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AgentKeysError(f"could not reach {api}: {getattr(exc, 'reason', exc)}") from None
    token, expires_at = body.get("token"), str(body.get("expires_at", ""))
    if not isinstance(token, str) or not token:
        raise AgentKeysError("GitHub's installation token response had no token")
    try:
        ensure_memory_dir(cache.parent)
        write_private(cache, json.dumps({"token": token, "expires_at": expires_at}).encode())
    except AgentKeysError:
        pass  # no tmpfs runtime directory: mint every time instead of caching on disk
    return Minted(token, expires_at, False)
