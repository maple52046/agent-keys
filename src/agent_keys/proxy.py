"""A small HTTP CONNECT proxy for reaching a provider through another machine.

It listens on loopback only and tunnels CONNECT requests to allowed hosts and ports. Name resolution happens on the
proxy's machine, so a client whose DNS is broken still reaches the right address, and TLS stays end to end between
the tool and the provider (the proxy never sees plaintext).
"""

import asyncio
import contextlib
import datetime as dt
import fnmatch
import sys

DEFAULT_PORT = 47821
DEFAULT_ALLOW = ["*:443"]


def allowed(host: str, port: int, rules: list[str]) -> bool:
    """Rules are host[:port] patterns with shell wildcards, such as `llm.example.com` or `*.example.com:443`."""
    for rule in rules:
        pattern, _, rule_port = rule.rpartition(":") if ":" in rule else (rule, "", "443")
        if fnmatch.fnmatch(host.lower(), pattern.lower()) and (rule_port == "*" or rule_port == str(port)):
            return True
    return False


def _log(message: str) -> None:
    stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} {message}", file=sys.stderr, flush=True)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, rules: list[str]) -> None:
    peer = writer.get_extra_info("peername")
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
    except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    request = head.split(b"\r\n", 1)[0].decode("latin-1").split()
    if len(request) != 3 or request[0] != "CONNECT" or ":" not in request[1]:
        writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
        writer.close()
        return
    host, _, port_text = request[1].rpartition(":")
    host = host.strip("[]")
    try:
        port = int(port_text)
    except ValueError:
        port = -1
    if port <= 0 or not allowed(host, port, rules):
        _log(f"deny  {host}:{port_text} from {peer}")
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        writer.close()
        return
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15)
    except (OSError, TimeoutError) as exc:
        _log(f"fail  {host}:{port} from {peer}: {exc}")
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        writer.close()
        return
    _log(f"allow {host}:{port} from {peer}")
    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    await writer.drain()
    await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))


async def _serve(port: int, rules: list[str], ready: asyncio.Event | None = None) -> None:
    server = await asyncio.start_server(lambda r, w: _handle(r, w, rules), "127.0.0.1", port)
    _log(f"listening on 127.0.0.1:{port}, allowing {', '.join(rules)}")
    if ready is not None:
        ready.set()
    async with server:
        await server.serve_forever()


def serve(port: int, rules: list[str]) -> int:
    try:
        asyncio.run(_serve(port, rules))
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"agent-keys proxy: {exc}", file=sys.stderr)
        return 1
    return 0
