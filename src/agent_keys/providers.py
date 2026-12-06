"""Providers: TOML files that say what a credential is for and how each tool consumes it.

Built-in providers ship in agent_keys/providers/. Files in ~/.config/agent-keys/providers.d/ add providers or
replace a built-in one with the same name. Placeholders: "{secret}" (environment values, file contents and check
headers only, never command-line arguments or URLs), "{file:<name>}" (command-line arguments only), and
"{var:<name>}" (anywhere), whose defaults come from the provider's [vars] table and can be overridden per machine
in config.toml, for example when a machine reaches the gateway through a tunnel on another port.
"""

import json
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
VAR_REF = re.compile(r"\{var:([a-z0-9_-]+)\}")
VAR_NAME = re.compile(r"^[a-z0-9_-]+$")
KINDS = ("llm", "service")
FILE_FORMATS = ("json", "text")
SECRET_FORMATS = ("line", "multiline")
MINT_TYPES = ("github-app-installation-token",)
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
    vars: dict[str, str] = field(default_factory=dict)
    new: dict = field(default_factory=dict)
    secret_format: str = "line"  # noqa: S105 - a format name, not a credential
    mint: dict = field(default_factory=dict)
    required_params: list[str] = field(default_factory=list)

    @property
    def builtin(self) -> bool:
        return self.source.parent == BUILTIN_DIR

    @property
    def multiline_secret(self) -> bool:
        return self.secret_format == "multiline"  # noqa: S105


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


def _all_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _all_strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _all_strings(item)


def validate_var_value(provider: str, name: str, value: str) -> str:
    if not VAR_NAME.match(name):
        raise AgentKeysError(f"provider {provider}: invalid variable name {name!r}")
    if "{" in value or "}" in value:
        raise AgentKeysError(f"provider {provider}: variable {name} must not contain braces")
    return value


def parse(path: Path) -> Provider:
    try:
        text = path.read_text()
    except OSError as exc:
        raise AgentKeysError(f"{path}: {exc.strerror}") from None
    return parse_text(text, path)


def parse_text(text: str, path: Path) -> Provider:
    """Parse provider TOML; `path` names its origin (a file, or where a broker said it came from)."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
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
    if url and not url.startswith(("https://", "http://", "{var:")):
        raise AgentKeysError(f"{where}: check.url must be an http or https URL")
    declared = _strings(raw.get("vars", {}), f"{where}: vars")
    for var_name, value in declared.items():
        validate_var_value(name, var_name, value)
    templates = [raw.get("env", {}), raw.get("tools", {}), check, raw.get("mint", {})]
    referenced = {ref for text in _all_strings(templates) for ref in VAR_REF.findall(text)}
    if missing := sorted(referenced - set(declared)):
        raise AgentKeysError(f"{where}: undefined variables {', '.join(missing)}; declare them in [vars]")
    new = raw.get("new", {})
    for key in ("url", "revoke_url", "fine_grained_url", "fine_grained_revoke_url"):
        if new.get(key) and not str(new[key]).startswith("https://"):
            raise AgentKeysError(f"{where}: new.{key} must be an https URL")
    secret_format = raw.get("secret_format", SECRET_FORMATS[0])
    if secret_format not in SECRET_FORMATS:
        raise AgentKeysError(f"{where}: secret_format must be one of {', '.join(SECRET_FORMATS)}")
    mint = raw.get("mint", {})
    if mint and mint.get("type") not in MINT_TYPES:
        raise AgentKeysError(f"{where}: mint.type must be one of {', '.join(MINT_TYPES)}")
    if secret_format == SECRET_FORMATS[1] and not mint:
        raise AgentKeysError(f"{where}: a multiline secret is only allowed with [mint], which never injects it raw")
    required_params = raw.get("required_params", [])
    if not isinstance(required_params, list) or not all(isinstance(p, str) for p in required_params):
        raise AgentKeysError(f"{where}: required_params must be a list of strings")
    return Provider(
        name=name,
        kind=kind,
        description=raw.get("description", ""),
        source=path,
        env=_strings(raw.get("env", {}), f"{where}: env"),
        tools=tools,
        check=check,
        vars=declared,
        new=new,
        secret_format=secret_format,
        mint=mint,
        required_params=required_params,
    )


def variables(provider: Provider, overrides: dict[str, dict[str, str]]) -> dict[str, str]:
    """The provider's variables with this machine's overrides from config.toml applied."""
    result = dict(provider.vars)
    for name, value in overrides.get(provider.name, {}).items():
        if name not in provider.vars:
            raise AgentKeysError(f"config.toml sets unknown variable {name!r} for provider {provider.name}")
        result[name] = validate_var_value(provider.name, name, value)
    return result


def expand(text: str, values: dict[str, str]) -> str:
    return VAR_REF.sub(lambda m: values[m.group(1)], text)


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


def run_check(
    provider: Provider, secret: str, values: dict[str, str] | None = None, timeout: float = 15.0
) -> CheckResult:
    spec = provider.check
    if not spec or not spec.get("url"):
        return CheckResult(None, detail=f"provider {provider.name} defines no check")
    values = provider.vars if values is None else values
    url = expand(str(spec["url"]), values)
    if not url.startswith(("https://", "http://")):
        return CheckResult(False, detail=f"check URL is not http or https: {url}")
    headers = {k: expand(str(v), values).replace(SECRET, secret) for k, v in spec.get("headers", {}).items()}
    expect = spec.get("expect_status", [200])
    expect = [expect] if isinstance(expect, int) else list(expect)
    request = urllib.request.Request(url, method=spec.get("method", "GET"), headers=headers)  # noqa: S310
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    body = b""
    try:
        with opener.open(request, timeout=timeout) as response:
            status, response_headers = response.status, response.headers
            if spec.get("report_json"):
                body = response.read(1_000_000)
    except urllib.error.HTTPError as exc:
        status, response_headers = exc.code, exc.headers
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return CheckResult(False, detail=f"request failed: {reason}")
    report = {}
    for label, header in spec.get("report_headers", {}).items():
        if value := response_headers.get(header):
            report[label] = value
    if body:
        try:
            document = json.loads(body)
        except ValueError:
            document = {}
        for label, key in spec.get("report_json", {}).items():
            if isinstance(document, dict) and isinstance(document.get(key), str | int):
                report[label] = str(document[key])
    return CheckResult(status in expect, status, report)
