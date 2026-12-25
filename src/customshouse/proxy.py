"""The outer wall: the only way out of the browser.

The guard inside the browser sees payloads. This proxy sees only hosts, but it sees all of them,
including redirects, workers and sockets the page opens by means the guard never hears about.
A host is reachable once it is declared, or once the guard has admitted a static file from it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import unquote, urlsplit


class EgressProxy:
    def __init__(
        self,
        origins: Iterable[str],
        host_map: dict[str, tuple[str, int]] | None = None,
        *,
        everything: bool = False,
        upstream: str | None = None,
    ) -> None:
        # The company's own proxy, when that is the only way out: http://user:password@proxy.corp:3128
        self.upstream = urlsplit(upstream) if upstream else None
        self.declared = {h for o in origins if (h := urlsplit(o).hostname)}
        self.admitted: set[str] = set()
        self.everything = everything  # watch mode: any public host
        self.host_map = host_map or {}
        self.refused: list[str] = []
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def url(self) -> str:
        assert self._server
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def admit(self, host: str) -> None:
        self.admitted.add(host.lower())

    async def __aenter__(self) -> EgressProxy:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _resolve(self, host: str, port: int) -> tuple[str, int] | None:
        host = host.lower()
        if not self.everything and host not in self.declared and host not in self.admitted:
            return None
        if host in self.host_map:
            return self.host_map[host]
        if self.upstream:
            # It looks names up, not us, so refuse whatever is plainly inside the network.
            literal = host.replace(".", "").isdigit() or ":" in host
            inside = "." not in host or host.endswith((".local", ".internal", ".lan", ".home", ".localhost"))
            if (literal or inside) and host not in self.declared:
                return None
            if host not in {"localhost", "127.0.0.1", "::1"}:
                return self.upstream.hostname or "", self.upstream.port or 3128
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        address = str(infos[0][4][0])
        # A public name must not lead into the local network. Declaring the address itself is allowed.
        if not ipaddress.ip_address(address).is_global and host not in {address, "localhost"}:
            return None
        if host in {address, "localhost"} and host not in self.declared:
            return None
        return address, port

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, TimeoutError):
            pass
        finally:
            self._tasks.discard(task)
            with contextlib.suppress(OSError):
                writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        line, _, headers = head.partition(b"\r\n")
        method, target, version = line.decode("latin-1").split(" ", 2)
        if method == "CONNECT":
            host, _, port_text = target.rpartition(":")
            host, port = host.strip("[]"), int(port_text)
        else:
            parts = urlsplit(target)
            host, port = parts.hostname or "", parts.port or 80
        route = await self._resolve(host, port)
        if route is None:
            self.refused.append(host)
            writer.write(b"HTTP/1.1 403 Refused by Customshouse\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*route), 20)
        chained = self.upstream is not None and route == (self.upstream.hostname, self.upstream.port or 3128)
        login = b""
        if chained and self.upstream and self.upstream.username:
            pair = f"{unquote(self.upstream.username)}:{unquote(self.upstream.password or '')}".encode()
            login = b"Proxy-Authorization: Basic " + base64.b64encode(pair) + b"\r\n"
        try:
            if method == "CONNECT" and chained:
                up_writer.write(
                    f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n".encode("latin-1") + login + b"\r\n"
                )
                await up_writer.drain()
                answer = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), 30)
                if b" 200" not in answer.split(b"\r\n")[0]:
                    writer.write(
                        b"HTTP/1.1 502 The proxy above refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                # One request per connection: a reused one could be steered to a second host unchecked.
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                path = f"http://{parts.netloc}{path}" if chained else path
                upgrade = b"upgrade: websocket" in headers.lower()
                drop = (b"proxy-", b"keep-alive:") if upgrade else (b"proxy-", b"keep-alive:", b"connection:")
                kept = [h for h in headers.split(b"\r\n") if h and not h.lower().startswith(drop)]
                if not upgrade:
                    kept.append(b"Connection: close")
                up_writer.write(
                    f"{method} {path} {version}\r\n".encode("latin-1") + login + b"\r\n".join(kept) + b"\r\n\r\n"
                )
                await up_writer.drain()
            async with asyncio.TaskGroup() as group:
                group.create_task(_pipe(reader, up_writer))
                group.create_task(_pipe(up_reader, writer))
        except* (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(OSError):
                up_writer.close()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        with contextlib.suppress(OSError):
            if writer.can_write_eof():
                writer.write_eof()
