"""AGENT_KEYS_ALLOW: a comma-separated list of the credentials a process tree may use.

When it is set, only the listed credentials can be decrypted, and a child can be given a smaller list but never
a larger one. An empty value allows nothing.
"""

import os

from .errors import NotAllowedError

VAR = "AGENT_KEYS_ALLOW"


def allowed() -> set[str] | None:
    value = os.environ.get(VAR)
    if value is None:
        return None
    return {item.strip() for item in value.split(",") if item.strip()}


def check(name: str) -> None:
    current = allowed()
    if current is not None and name not in current:
        raise NotAllowedError(f"credential {name!r} is not allowed here ({VAR} limits this process)")


def narrow(requested: list[str]) -> str:
    current = allowed()
    names = set(requested) if current is None else set(requested) & current
    return ",".join(sorted(names))
