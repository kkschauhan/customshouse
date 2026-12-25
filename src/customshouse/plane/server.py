"""The HTTP face of the control plane, and the console it serves.

Holding this API means being able to release money and messages, so: a token per person, a Host check
against DNS rebinding, no cross-origin calls, and loopback unless told otherwise. A guarded browser
can't reach it either, because the egress proxy refuses private addresses.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import uvicorn
import websockets
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel

from ..declare import draft
from ..models import Declaration
from .core import Plane, Refusal
from .gateway import Gateway, Session
from .rules import RuleError

_PAGE = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class Decision(BaseModel):
    run: str
    n: int
    yes: bool
    digest: str
    seconds: float | None = None
    stop_run: bool = False
    remember: bool = False  # let the next one to the same recipient go, up to this amount
    needless: bool = False  # it should not have asked


class Forget(BaseModel):
    site: str
    agent: str
    value: str


class Consent(BaseModel):
    run: str
    yes: bool


class RuleText(BaseModel):
    text: str
    note: str = ""


class Stop(BaseModel):
    agent: str
    stop: bool
    reason: str = ""


class NewSession(BaseModel):
    agent: str
    task: str = ""
    start: str = ""
    sites: list[str] = []
    watch: bool = False  # rule on everything, stop nothing
    declaration: Declaration | None = None


class Server:
    def __init__(self, plane: Plane, gateway: Gateway | None = None, *, public_url: str | None = None,
                 demo: bool = False, sso: tuple[str, str] | None = None) -> None:  # fmt: skip
        # (header, secret): a sign-in proxy in front names the person, and proves it is the proxy.
        self.sso = sso
        self.plane, self.gateway, self.demo = plane, gateway or Gateway(plane), demo
        self.tokens = plane.links()
        self._by_hash = {_hash(t): name for name, t in self.tokens.items()}
        self.public_url, self.port = public_url, 0
        self.app = self._build()

    @property
    def base(self) -> str:
        return (self.public_url or f"http://127.0.0.1:{self.port}").rstrip("/")

    def link(self, person: str) -> str:
        return f"{self.base}/?token={self.tokens[person]}"

    def _remote(self, session: Session) -> str:
        """An address for agents on other machines. The key in it opens this one browser and nothing else."""
        return f"ws{self.base.removeprefix('http')}/cdp/{session.run.id}/{session.key}" if session.cdp_url else ""

    async def _lend(self, ws: WebSocket, run: str, key: str) -> None:
        session = self.gateway.sessions.get(run)
        if (
            session is None
            or not session.cdp_url
            or not secrets.compare_digest(key.encode(), session.key.encode())
        ):
            await ws.close(4403)
            return
        async with httpx.AsyncClient() as client:
            found = (await client.get(f"{session.cdp_url}/json/version")).json()["webSocketDebuggerUrl"]
        await ws.accept()
        async with websockets.connect(found, max_size=None, open_timeout=10) as browser:

            async def out() -> None:
                while True:
                    await browser.send(await ws.receive_text())

            async def back() -> None:
                async for message in browser:
                    await ws.send_text(message if isinstance(message, str) else message.decode())

            tasks = [asyncio.create_task(out()), asyncio.create_task(back())]
            _, open_ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in open_:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(RuntimeError):
            await ws.close()

    def _person(self, request: Request) -> str:
        if request.headers.get("host") not in {urlsplit(self.base).netloc, f"127.0.0.1:{self.port}"}:
            raise HTTPException(403, "Unexpected host")
        origin = request.headers.get("origin")
        if origin and origin != self.base:
            raise HTTPException(403, "Unexpected origin")
        if self.sso:
            header, secret = self.sso
            if secrets.compare_digest(request.headers.get("x-customshouse-proxy", "").encode(), secret.encode()):
                named = request.headers.get(header, "")
                if named in self.plane.people:
                    return named
                raise HTTPException(403, "You are signed in, but not listed in the configuration")
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        person = self._by_hash.get(_hash(bearer or request.cookies.get("ch", "")))
        if person is None:
            raise HTTPException(401, "Open the sign-in link printed by the server")
        if self.demo and (acting := unquote(request.headers.get("x-act-as", ""))) in self.plane.people:
            return acting
        return person

    def _build(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        plane = self.plane
        person = Depends(self._person)

        @app.exception_handler(Refusal)
        async def refused(_: Request, e: Refusal) -> Response:
            return JSONResponse({"detail": str(e)}, 409)

        @app.exception_handler(RuleError)
        async def bad_rules(_: Request, e: RuleError) -> Response:
            return JSONResponse({"detail": str(e)}, 422)

        @app.get("/")
        async def index(request: Request, token: str | None = None) -> Response:
            if token:
                if _hash(token) not in self._by_hash:
                    raise HTTPException(401, "This sign-in link is not valid any more")
                response: Response = RedirectResponse("/", 303)
                secure = self.base.startswith("https")
                response.set_cookie("ch", token, httponly=True, samesite="strict", secure=secure)
                return response
            self._person(request)
            page = files("customshouse.web").joinpath("console.html").read_text(encoding="utf-8")
            return HTMLResponse(page, headers=_PAGE)

        @app.get("/api/me")
        async def me(who: str = person) -> Any:
            people = [p.model_dump() for p in plane.people.values()] if self.demo else []
            return {**plane.people[who].model_dump(), "demo": self.demo, "people": people}

        @app.get("/api/summary")
        async def summary(_: str = person) -> Any:
            return plane.summary()

        @app.get("/api/actions")
        async def actions(_: str = person, limit: int = 200, run: str | None = None) -> Any:
            return plane.actions(min(limit, 2000), run)

        @app.get("/api/actions/{run}/{n}")
        async def one_action(run: str, n: int, _: str = person) -> Any:
            found = plane.one(run, n)
            if found is None:
                raise HTTPException(404, "No such action")
            return found

        @app.get("/api/pictures/{run}/{n}")
        async def picture(run: str, n: int, _: str = person) -> Response:
            found = plane.store.one("select jpeg from pictures where run=? and n=?", run, n)
            if found is None:
                raise HTTPException(404, "No picture was kept")
            return Response(
                found["jpeg"], media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"}
            )

        @app.get("/api/reviewers")
        async def reviewers(_: str = person) -> Any:
            return plane.reviewers()

        @app.get("/api/known")
        async def known(_: str = person) -> Any:
            return plane.store.all(
                "select site, agent, verb, value, name, ceiling, person, at from known order by at desc"
            )

        @app.post("/api/known/forget")
        async def forget(body: Forget, who: str = person) -> Any:
            plane.forget(who, body.site, body.agent, body.value)
            return {"ok": True}

        @app.get("/api/report")
        async def report(_: str = person) -> Any:
            return plane.report()

        @app.get("/web/{name}")
        async def asset(name: str) -> Response:
            kinds = {"threads.js": "text/javascript", "sans.woff2": "font/woff2", "sans-ext.woff2": "font/woff2"}
            if name not in kinds:
                raise HTTPException(404)
            data = files("customshouse.web").joinpath(name).read_bytes()
            return Response(data, media_type=kinds[name], headers={"Cache-Control": "max-age=86400"})

        @app.get("/api/runs")
        async def runs(_: str = person) -> Any:
            return plane.store.all("select * from runs order by started desc limit 200")

        @app.get("/api/agents")
        async def agents(_: str = person) -> Any:
            stats = plane.store.all(
                "select agent, count(*) actions, sum(sent) sent, max(at) last from actions group by agent"
            )
            by_name = {s["agent"]: s for s in stats}
            return [{**a.model_dump(), **by_name.get(a.name, {"actions": 0, "sent": 0, "last": None}),
                     "stopped": plane.stopped(a.name)} for a in plane.agents.values()]  # fmt: skip

        @app.get("/api/lineage")
        async def lineage(_: str = person, run: str | None = None) -> Any:
            return plane.lineage(run)

        @app.get("/api/rules")
        async def rules(_: str = person) -> Any:
            history = plane.store.all("select version, person, at, note from rules order by version desc limit 50")
            return {"text": plane.rules.text, "version": plane.rules_version, "history": history}

        @app.post("/api/rules")
        async def save_rules(body: RuleText, who: str = person) -> Any:
            return {"version": plane.save_rules(who, body.text, body.note)}

        @app.post("/api/rules/test")
        async def test_rules(body: RuleText, _: str = person) -> Any:
            return await asyncio.to_thread(plane.backtest, body.text)

        @app.post("/api/decide")
        async def decide(body: Decision, who: str = person) -> Any:
            extra: dict[str, Any] = {"seconds": body.seconds, "stop_run": body.stop_run,
                                     "remember": body.remember, "needless": body.needless}  # fmt: skip
            return {"ok": True, "drill": plane.decide(who, body.run, body.n, body.yes, body.digest, **extra)}

        @app.post("/api/consent")
        async def consent(body: Consent, who: str = person) -> Any:
            plane._require(who, "operator")
            waiting = plane.consents.get(body.run)
            if waiting is None or waiting.done():
                raise Refusal("This has already been decided")
            plane.store.audit(who, "agreed to task" if body.yes else "declined task", run=body.run)
            waiting.set_result(body.yes)
            return {"ok": True}

        @app.post("/api/stop")
        async def stop(body: Stop, who: str = person) -> Any:
            if body.stop:
                plane.stop(who, body.agent, body.reason)
            else:
                plane.resume(who, body.agent)
            return {"ok": True}

        @app.get("/api/audit")
        async def audit(_: str = person) -> Any:
            rows = plane.store.all("select seq, at, person, what, body from audit order by seq desc limit 200")
            return {
                "intact": plane.store.audit_intact(),
                "rows": [{**r, "body": json.loads(r["body"])} for r in rows],
            }

        @app.get("/api/evidence/{run}")
        async def evidence(run: str, who: str = person) -> Response:
            bundle = plane.evidence(run)
            plane.store.audit(who, "exported evidence", run=run)
            return JSONResponse(
                bundle, headers={"Content-Disposition": f'attachment; filename="evidence-{run}.json"'}
            )

        @app.post("/api/sessions")
        async def open_session(body: NewSession, who: str = person) -> Any:
            if body.declaration is None:
                if not body.task.strip():
                    raise HTTPException(422, 'Say what the agent was asked to do, in "task"')
                for address in [body.start, *body.sites]:
                    if urlsplit(address).scheme not in {"http", "https"} or not urlsplit(address).hostname:
                        raise HTTPException(
                            422, f'Write addresses in full, like https://bank.example. Got "{address}"'
                        )
            declared = body.declaration or draft(body.task, body.start, body.sites)
            session = self.gateway.open(body.agent, declared, who, watch=body.watch)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(session.ready.wait(), 20)
            note = (
                ""
                if declared.permits
                else (
                    "Nothing in this task asks for a change, so the agent can only look. If it should do something, "
                    "say so with a verb such as pay, send, book or update."
                )
            )
            return {"run": session.run.id, "status": session.status, "cdp_url": session.cdp_url,
                    "ws_url": self._remote(session), "note": note, "declaration": declared.model_dump(mode="json")}  # fmt: skip

        @app.get("/api/sessions/{run}")
        async def session_state(run: str, _: str = person) -> Any:
            session = self.gateway.sessions.get(run)
            if session is None:
                raise HTTPException(404, "No such session")
            return {
                "run": run,
                "status": session.status,
                "cdp_url": session.cdp_url,
                "ws_url": self._remote(session),
            }

        @app.websocket("/cdp/{run}/{key}")
        async def remote_browser(ws: WebSocket, run: str, key: str) -> None:
            await self._lend(ws, run, key)

        @app.delete("/api/sessions/{run}")
        async def close_session(run: str, _: str = person) -> Any:
            if session := self.gateway.sessions.get(run):
                session.close.set()
            return {"ok": True}

        @app.get("/api/events")
        async def events(_: str = person) -> Response:
            async def stream() -> AsyncIterator[str]:
                with plane.listen() as queue:
                    yield "data: {}\n\n"
                    while True:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(queue.get(), 20)
                        yield "data: {}\n\n"
                        await asyncio.sleep(0.25)  # many changes, one redraw

            return StreamingResponse(
                stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
            )

        return app

    @asynccontextmanager
    async def serve(self, host: str = "127.0.0.1", port: int = 0) -> AsyncIterator[Server]:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        self.port = sock.getsockname()[1]
        self.plane.address = self.base
        server = uvicorn.Server(
            uvicorn.Config(
                self.app, log_level="error", lifespan="off", timeout_graceful_shutdown=1, ws_max_size=2**30
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.02)
        try:
            yield self
        finally:
            await self.gateway.shut()
            server.should_exit = True
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
