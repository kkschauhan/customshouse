"""Stand between an MCP client and the servers it uses, and check every call that acts.

The client sees the servers' own tools, plus `state_task`. Nothing that acts is passed on until a person
has read that task in the console and agreed that it is theirs, because the client is a model and could
be repeating something it read.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import webbrowser
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from .declare import draft_tools
from .plane.core import Plane, Run, home
from .plane.server import Server
from .records import structure
from .tools import ToolGuard, only_reads

INSTRUCTIONS = """Call state_task first, with the user's request in their own words. Then use the tools as usual.
Calls the user did not ask for are not made, and the reply says why. Do not repeat a refused call."""


class ToolGateway:
    def __init__(self, servers: dict[str, dict[str, Any]], plane: Plane, *, agent: str = "mcp-client") -> None:
        self.settings, self.plane, self.agent = servers, plane, agent
        self.links: dict[str, Any] = {}  # server name -> client session
        self.tools: dict[str, tuple[str, Any]] = {}  # offered name -> (server, tool)
        self.run: Run | None = None
        self.guard: ToolGuard | None = None
        self.agreed: asyncio.Task[bool] | None = None
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> ToolGateway:
        try:
            client, stdio = importlib.import_module("mcp"), importlib.import_module("mcp.client.stdio")
        except ImportError as e:
            raise SystemExit("Install the MCP extra first: pip install 'customshouse[mcp]'") from e
        for name, spec in self.settings.items():
            if "url" in spec:
                web = importlib.import_module("mcp.client.streamable_http")
                options = {}
                if headers := spec.get("headers"):
                    options["http_client"] = await self._stack.enter_async_context(
                        web.create_mcp_http_client(headers=headers)
                    )
                streams = await self._stack.enter_async_context(web.streamable_http_client(spec["url"], **options))
            else:
                settings = stdio.StdioServerParameters(
                    command=spec["command"], args=spec.get("args", []), env={**os.environ, **spec.get("env", {})}
                )
                streams = await self._stack.enter_async_context(stdio.stdio_client(settings))
            session = await self._stack.enter_async_context(client.ClientSession(streams[0], streams[1]))
            await session.initialize()
            self.links[name] = session
            for tool in (await session.list_tools()).tools:
                offered = tool.name if tool.name not in self.tools else f"{name}_{tool.name}"
                self.tools[offered] = (name, tool)
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self.agreed:
            self.agreed.cancel()
        if self.run:
            self.run.finish()
        await self._stack.aclose()

    def state(self, task: str) -> str:
        if self.agreed:
            self.agreed.cancel()
        if self.run:
            self.run.finish()
        self.run = self.plane.start(self.agent, draft_tools(task, list(self.settings)), "mcp-client")
        self.guard = ToolGuard(self.run.declaration, **self.run.guard_options)
        self.agreed = asyncio.create_task(self.plane.consent(self.run))
        return "Noted. The user has to agree to this in the Customshouse window before anything is changed."

    async def call(self, offered: str, arguments: dict[str, Any], wait: float = 45) -> tuple[bool, Any]:
        """Returns (made, result or the reason it was not made)."""
        if offered not in self.tools:
            return False, f"There is no tool called {offered}."
        server, tool = self.tools[offered]
        hints = tool.annotations.model_dump(by_alias=True) if tool.annotations else {}
        if self.guard is None or self.agreed is None:
            return False, "Call state_task first, with the user's request in their own words."
        if not only_reads(tool.name, hints):
            try:
                if not await asyncio.wait_for(asyncio.shield(self.agreed), wait):
                    return False, "The user said this task is not theirs."
            except TimeoutError:
                return False, "The user has not agreed to the task yet. Ask them to check the Customshouse window."
        entry = await self.guard.allows(server, tool.name, arguments, hints)
        if not entry.sent:
            why = "; ".join(f.message for f in entry.findings if f.ruling.value != "cleared")
            return False, f"Not done: {why or 'the user declined it'}."
        result = await self.links[server].call_tool(tool.name, arguments)
        given, change = getattr(result, "structuredContent", None), {}
        shown = ""
        if given is not None:
            shown, change["structuredContent"] = self.guard.screened(server, "", given)
        content = []
        for part in result.content:
            text = getattr(part, "text", None)
            if text:
                clean = self.guard.screened(server, text)[0]
                # `shown` is set when the structured answer held a forgery. Then prose beside it may repeat it.
                clean = shown if shown and structure(text) is None else clean
                part = part.model_copy(update={"text": clean}) if clean != text else part
            content.append(part)
        result = result.model_copy(update={**change, "content": content})
        return True, result


def load(path: Path) -> dict[str, dict[str, Any]]:
    """Read the servers from the same file other MCP clients use."""
    found = json.loads(path.read_text(encoding="utf-8"))
    servers = found.get("mcpServers", found)
    usable = {
        name: spec
        for name, spec in servers.items()
        if ("command" in spec or "url" in spec) and name != "customshouse"
    }
    if not usable:
        raise ValueError(
            "that file has no servers in it. It should look like the mcpServers section of your client's settings"
        )
    return usable


async def serve(servers: dict[str, dict[str, Any]], *, open_window: bool = True) -> None:
    try:
        importlib.import_module("mcp")
    except ImportError as e:
        raise SystemExit("Install the MCP extra first: pip install 'customshouse[mcp]'") from e
    low, types = importlib.import_module("mcp.server.lowlevel"), importlib.import_module("mcp.types")
    stdio = importlib.import_module("mcp.server.stdio")
    plane = Plane(data=home())
    async with Server(plane).serve() as console, ToolGateway(servers, plane) as gateway:
        link = console.link("owner")
        print(f"Customshouse console: {link}", file=sys.stderr, flush=True)
        if open_window:
            webbrowser.open(link)
        state = types.Tool(
            name="state_task",
            description="Say what the user asked for, in their own words. Do this before anything else.",
            input_schema={"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
        )

        def said(text: str, wrong: bool = False) -> Any:
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=wrong)

        async def offer(*_: Any) -> Any:
            named = [tool.model_copy(update={"name": name}) for name, (_, tool) in gateway.tools.items()]
            return types.ListToolsResult(tools=[state, *named])

        async def use(_: Any, params: Any) -> Any:
            arguments = params.arguments or {}
            if params.name == "state_task":
                return said(gateway.state(str(arguments.get("task", ""))))
            made, result = await gateway.call(params.name, arguments)
            return result if made else said(result, wrong=True)

        server = low.Server("customshouse", instructions=INSTRUCTIONS, on_list_tools=offer, on_call_tool=use)
        async with stdio.stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
