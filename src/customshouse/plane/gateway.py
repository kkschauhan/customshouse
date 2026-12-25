"""Lend a guarded browser to an agent written in anything.

Browser Use, Stagehand, Puppeteer and plain Playwright all accept a CDP address. An agent asks for a
session, gets one, and works as usual. The browser at the other end is ours, so its requests are too.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import socket
from dataclasses import dataclass, field
from typing import Any

from ..guard import guarded_browser
from ..models import Declaration
from .core import OPERATOR, Plane, Refusal, Run


@dataclass
class Session:
    run: Run
    cdp_url: str = ""
    key: str = field(
        default_factory=lambda: secrets.token_urlsafe(24)
    )  # opens this one browser through the server
    status: str = "waiting for consent"
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    close: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


class Gateway:
    def __init__(
        self, plane: Plane, *, headless: bool = True, idle_limit: float = 1800, watch: bool = False, **browser: Any
    ) -> None:
        self.plane, self.headless, self.idle_limit, self.browser = plane, headless, idle_limit, browser
        self.watch = watch  # every session only watches, whatever it asked for
        self.sessions: dict[str, Session] = {}

    def open(self, agent: str, declaration: Declaration, person: str, *, watch: bool = False) -> Session:
        """People may start work. A service may only propose it, and a person has to agree."""
        who = self.plane.people.get(person)
        if who is None or not {OPERATOR, "service"} & set(who.roles):
            raise Refusal("This needs the role 'operator' or 'service'")
        run = self.plane.start(agent, declaration, person, watch=watch or self.watch)
        session = Session(run)
        self.sessions[run.id] = session
        session.task = asyncio.create_task(self._serve(session, OPERATOR not in who.roles))
        return session

    async def _serve(self, session: Session, ask: bool) -> None:
        run = session.run
        try:
            if ask and not await self.plane.consent(run):
                session.status = "declined"
                return
            port = _free_port()
            async with guarded_browser(
                run.declaration,
                headless=self.headless,
                cdp_port=port,
                upstream_proxy=self.plane.config.upstream_proxy,
                **run.guard_options,
                **self.browser,
            ):
                session.cdp_url, session.status = f"http://127.0.0.1:{port}", "ready"
                session.ready.set()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(session.close.wait(), self.idle_limit)
            session.status = "finished"
            run.finish()
        except asyncio.CancelledError:
            run.finish("interrupted")
            raise
        except Exception as e:
            session.status = f"failed: {type(e).__name__}"
            run.finish("failed")
        finally:
            session.ready.set()
            session.cdp_url = ""

    async def shut(self) -> None:
        for session in self.sessions.values():
            if session.task and not session.task.done():
                session.task.cancel()
        await asyncio.gather(*(s.task for s in self.sessions.values() if s.task), return_exceptions=True)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
