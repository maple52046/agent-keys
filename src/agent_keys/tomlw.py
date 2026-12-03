"""A minimal TOML writer for the flat documents agent-keys produces (tomllib only reads)."""

import json
import re
from collections.abc import Mapping

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def dumps(data: Mapping) -> str:
    chunks: list[str] = []
    _emit(chunks, [], data)
    return "\n".join(chunks).strip() + "\n"


def _emit(chunks: list[str], path: list[str], table: Mapping) -> None:
    scalars = [(k, v) for k, v in table.items() if not isinstance(v, Mapping) and v is not None]
    subtables = [(k, v) for k, v in table.items() if isinstance(v, Mapping)]
    if path and (scalars or not subtables):
        chunks.append("")
        chunks.append("[" + ".".join(_key(p) for p in path) + "]")
    for key, value in scalars:
        chunks.append(f"{_key(key)} = {_value(value)}")
    for key, value in subtables:
        _emit(chunks, [*path, key], value)


def _key(key: str) -> str:
    return key if _BARE_KEY.match(key) else _string(key)


def _string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} as TOML")
