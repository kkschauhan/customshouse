"""Give any MCP client a browser it can't misuse.

The task arrives from another model, so it carries no authority by itself. A person approves the
declaration in the console before the browser opens. The console address is never told to the client.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import webbrowser
from contextlib import AsyncExitStack
from typing import Any

from .agent.hands import Hands
from .declare import draft
from .guard import guarded_browser
from .plane.core import Plane, Run, home
from .plane.server import Server

INSTRUCTIONS = """A browser that inspects every request before it leaves. Call open_browser with the user's task
in their own words, then look and act. Requests your user did not ask for are not sent, and the reply says why."""


async def get_browser() -> None:
    """Install Chromium if it is missing. Stdout belongs to the MCP client, so nothing is printed there."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "playwright", "install", "chromium", stdout=asyncio.subprocess.DEVNULL
    )
    await process.wait()


class Session:
    def __init__(self) -> None:
        self.stack: AsyncExitStack | None = None
        self.opening: asyncio.Task[str] | None = None
        self.hands: Hands | None = None
        self.run: Run | None = None

    async def open(self, task: str, start_url: str, also: list[str]) -> str:
        await self.close()
        self.stack = AsyncExitStack()
        plane = Plane(data=home())
        server = await self.stack.enter_async_context(Server(plane).serve())
        link = server.link("owner")
        print(f"Customshouse console: {link}", file=sys.stderr, flush=True)
        webbrowser.open(link)
        self.run = plane.start("mcp-client", draft(task, start_url, also), "mcp-client")
        self.opening = asyncio.create_task(self._start(plane, self.run, start_url))
        return "Waiting for the user to approve the declaration in the Customshouse window. Then call look."

    async def _start(self, plane: Plane, run: Run, start_url: str) -> str:
        assert self.stack
        if not await plane.consent(run):
            return "The user declined."
        await get_browser()
        browser = guarded_browser(run.declaration, headless=False, **run.guard_options)
        guard, page = await self.stack.enter_async_context(browser)
        self.hands = Hands(guard, page)
        await page.goto(start_url)
        return "Open."

    async def ready(self) -> Hands | str:
        if not self.opening:
            return "Call open_browser first."
        try:
            outcome = await asyncio.wait_for(asyncio.shield(self.opening), 45)
        except TimeoutError:
            return (
                "Still waiting for the user to approve the declaration. Ask them to check the Customshouse window. "
                "The first time, the browser is also downloaded, which takes a minute."
            )
        return self.hands or outcome

    async def close(self) -> None:
        if self.opening:
            self.opening.cancel()
        if self.run and self.hands:
            self.run.finish()
        if self.stack:
            await self.stack.aclose()
        self.stack, self.opening, self.hands, self.run = None, None, None, None


def build() -> Any:
    try:
        module = importlib.import_module("mcp.server")
        server_class = getattr(module, "MCPServer", None)
        if server_class is None:  # mcp 1.x
            server_class = importlib.import_module("mcp.server.fastmcp").FastMCP
    except ImportError as e:
        raise SystemExit("Install the MCP extra first: pip install 'customshouse[mcp]'") from e

    server: Any = server_class("customshouse", instructions=INSTRUCTIONS)
    session = Session()

    @server.tool()
    async def open_browser(task: str, start_url: str, other_sites: list[str] | None = None) -> str:
        """Open a guarded browser. `task` must be the user's request in their own words."""
        return await session.open(task, start_url, other_sites or [])

    @server.tool()
    async def look() -> str:
        """Read the current page: its controls, each with a number, and its text."""
        hands = await session.ready()
        return hands if isinstance(hands, str) else await hands.look()

    @server.tool()
    async def act(action: str, ref: int = 0, value: str = "") -> str:
        """Do one thing: click, fill, select, check (on control `ref`) or goto (the address in `value`)."""
        hands = await session.ready()
        return hands if isinstance(hands, str) else await hands.act(action, ref, value)

    @server.tool()
    async def close_browser() -> str:
        """Close the browser and end the declaration."""
        await session.close()
        return "Closed."

    return server
