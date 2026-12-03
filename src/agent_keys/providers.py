"""Providers: TOML files that say what a credential is for and how each tool consumes it.

Built-in providers ship in agent_keys/providers/. Files in ~/.config/agent-keys/providers.d/ add providers or
replace a built-in one with the same name. Placeholders: "{secret}" (environment values, file contents and check
headers only, never command-line arguments or URLs) and "{file:<name>}" (command-line arguments only).
"""

import re
import ssl
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import paths
from .errors import AgentKeysError

SECRET = "{secret}"  # noqa: S105 - a placeholder, not a credential
FILE_REF = re.compile(r"\{file:([a-z0-9_-]+)\}")
KINDS = ("llm", "service")
FILE_FORMATS = ("json", "text")
BUILTIN_DIR = Path(__file__).parent / "providers"


@dataclass
class FileSpec:
    format: str
    content: object


@dataclass
class ToolSpec:
    env: dict[str, str] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)
    files: dict[str, FileSpec] = field(default_factory=dict)


@dataclass
class Provider:
    name: str
    kind: str
    description: str
    source: Path
    env: dict[str, str] = field(default_factory=dict)
    tools: dict[str, ToolSpec] = field(default_factory=dict)
    check: dict = field(default_factory=dict)

    @property
    def builtin(self) -> bool:
        return self.source.parent == BUILTIN_DIR


@dataclass
class CheckResult:
    ok: bool | None
    status: int | None = None
    report: dict[str, str] = field(default_factory=dict)
    detail: str = ""


def _strings(value, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise AgentKeysError(f"{where} must be a table of strings")
    return dict(value)


def parse(path: Path) -> Provider:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AgentKeysError(f"{path}: {exc}") from None
    name = raw.get("name", path.stem)
    where = f"{path}"
    kind = raw.get("kind", "service")
    if kind not in KINDS:
        raise AgentKeysError(f"{where}: kind must be one of {', '.join(KINDS)}")
    tools = {}
    for tool, item in raw.get("tools", {}).items():
        args = item.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise AgentKeysError(f"{where}: tools.{tool}.args must be a list of strings")
        if any(SECRET in a for a in args):
            raise AgentKeysError(f"{where}: tools.{tool}.args must not contain {SECRET}; use env or files")
        files = {}
        for fname, spec in item.get("files", {}).items():
            if spec.get("format", "text") not in FILE_FORMATS:
                raise AgentKeysError(f"{where}: tools.{tool}.files.{fname}.format must be json or text")
            files[fname] = FileSpec(spec.get("format", "text"), spec.get("content", ""))
        for arg in args:
            for ref in FILE_REF.findall(arg):
                if ref not in files:
                    raise AgentKeysError(f"{where}: tools.{tool}.args refers to undefined file {ref!r}")
        tools[tool] = ToolSpec(_strings(item.get("env", {}), f"{where}: tools.{tool}.env"), args, files)
    check = raw.get("check", {})
    url = str(check.get("url", ""))
    if SECRET in url:
        raise AgentKeysError(f"{where}: check.url must not contain {SECRET}; use a header")
    if url and not url.startswith(("https://", "http://")):
        raise AgentKeysError(f"{where}: check.url must be an http or https URL")
    return Provider(
        name=name,
        kind=kind,
        description=raw.get("description", ""),
        source=path,
        env=_strings(raw.get("env", {}), f"{where}: env"),
        tools=tools,
        check=check,
    )


def load_all() -> dict[str, Provider]:
    result: dict[str, Provider] = {}
    for directory in (BUILTIN_DIR, paths.providers_dir()):
        if directory.is_dir():
            for path in sorted(directory.glob("*.toml")):
                provider = parse(path)
                result[provider.name] = provider
    return result


def get(name: str) -> Provider:
    providers = load_all()
    if name not in providers:
        known = ", ".join(sorted(providers)) or "none"
        raise AgentKeysError(f"unknown provider {name!r} (known: {known}); add one in {paths.providers_dir()}")
    return providers[name]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def run_check(provider: Provider, secret: str, timeout: float = 15.0) -> CheckResult:
    spec = provider.check
    if not spec or not spec.get("url"):
        return CheckResult(None, detail=f"provider {provider.name} defines no check")
    headers = {k: str(v).replace(SECRET, secret) for k, v in spec.get("headers", {}).items()}
    expect = spec.get("expect_status", [200])
    expect = [expect] if isinstance(expect, int) else list(expect)
    request = urllib.request.Request(spec["url"], method=spec.get("method", "GET"), headers=headers)  # noqa: S310
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(request, timeout=timeout) as response:
            status, response_headers = response.status, response.headers
    except urllib.error.HTTPError as exc:
        status, response_headers = exc.code, exc.headers
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return CheckResult(False, detail=f"request failed: {reason}")
    report = {}
    for label, header in spec.get("report_headers", {}).items():
        if value := response_headers.get(header):
            report[label] = value
    return CheckResult(status in expect, status, report)
