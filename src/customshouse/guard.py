"""Stand between a Playwright browser and the network.

`Guard` works with any agent that drives Playwright. It never asks the agent what it did: it watches
the page for what was typed and chosen, and the wire for what is about to be sent.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import (
    BrowserContext,
    Page,
    Request,
    Response,
    Route,
    WebSocketRoute,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from .manifest import Manifest
from .models import (
    DANGER,
    Declaration,
    Entry,
    Finding,
    Known,
    Outgoing,
    Picture,
    Ruling,
    Source,
    Stamp,
    Verb,
    origin_of,
)
from .payload import parse
from .policy import SAFE_METHODS, STATIC, judge
from .provenance import Control, Evidence, carries, norm
from .proxy import EgressProxy

Approver = Callable[[Entry], Awaitable[bool]]
READ_CAP = 200_000

# Playwright can't intercept shared workers, or requests that outlive their page. Both have ordinary
# substitutes that it can, so pages get those instead. Found by attacking this guard: see test_escapes.
CLOSE_GAPS = r"""
(() => {
  for (const name of ['SharedWorker', 'fetchLater']) {
    try { Object.defineProperty(globalThis, name, {value: undefined, configurable: false, writable: false}); } catch (_) {}
  }
  const RealRequest = Request, realFetch = fetch;
  const plain = (init) => init && typeof init === 'object' && 'keepalive' in init ? {...init, keepalive: false} : init;
  globalThis.Request = new Proxy(RealRequest, {construct: (T, [input, init], N) =>
    Reflect.construct(T, [input, plain(init)], N)});
  globalThis.fetch = function (input, init) {
    return leaving ? Promise.reject(new TypeError('The page is closing')) : realFetch(input, plain(init));
  };
  // Once a page is on its way out, what it sends may never be seen. So it sends nothing.
  let leaving = false;
  addEventListener('pagehide', () => { leaving = true; }, true);
  addEventListener('pageshow', () => { leaving = false; }, true);
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function (body) { if (!leaving) return send.call(this, body); };
  Navigator.prototype.sendBeacon = function (url, data) {
    if (leaving) return false;
    realFetch(url, {method: 'POST', body: data, mode: 'no-cors', credentials: 'include'}).catch(() => {});
    return true;
  };
})();
"""

# Reports form state and visible text. Runs before the page's own scripts, in every frame.
WATCHER = r"""
(() => {
  if (window.__chWatch) return;
  const send = window.__chReport;
  if (!send) return;
  Object.defineProperty(window, '__chWatch', {value: true});
  const touched = new WeakSet();
  let used = '';
  const text = (n) => (n?.innerText ?? n?.textContent ?? '').replace(/\s+/g, ' ').trim().slice(0, 200);
  const label = (e) => e.getAttribute('aria-label') || (e.labels?.length ? text(e.labels[0]) : '')
    || e.placeholder || e.name || e.id || '';
  // Picking the option a form already had selected decides nothing, so it still counts as the site's.
  const asServed = (e) => {
    if (e.tagName !== 'SELECT') return (e.type === 'radio' || e.type === 'checkbox') && e.defaultChecked;
    const all = [...e.options];
    return e.selectedOptions[0] === (all.filter(o => o.defaultSelected).at(-1) || all.find(o => !o.disabled));
  };
  const describe = (e) => {
    const base = {name: e.name || e.id || '', touched: touched.has(e) && !asServed(e)};
    if (e.tagName === 'SELECT') {
      const o = e.selectedOptions[0];
      return {...base, kind: 'choice', value: o ? o.value : '', label: o ? text(o) : '',
              siblings: [...e.options].filter(x => x !== o).slice(0, 200).map(text)};
    }
    if (e.type === 'radio' || e.type === 'checkbox') {
      if (!e.checked) return null;
      const group = e.type === 'radio' && e.name
        ? [...document.querySelectorAll('input[type=radio]')].filter(x => x.name === e.name && x !== e) : [];
      return {...base, kind: 'toggle', value: e.value, label: label(e), siblings: group.map(label)};
    }
    if (e.type === 'hidden') return {...base, kind: 'hidden', value: e.value, label: ''};
    return {...base, kind: 'text', value: e.value ?? text(e), label: label(e)};
  };
  const controls = () => {
    const out = [];
    const walk = (root) => root.querySelectorAll('*').forEach((e) => {
      if (e.matches('input, select, textarea') || e.isContentEditable && touched.has(e)) {
        const c = describe(e); if (c) out.push(c);
      }
      if (e.shadowRoot) walk(e.shadowRoot);
    });
    walk(document);
    return out.slice(0, 1000);
  };
  // Where things are, taken before a request freezes the page. Used to mark a picture of it for the reviewer.
  const places = () => {
    const out = [];
    const put = (what, text, r) => { if (r.width > 1 && r.height > 1 && out.length < 700)
      out.push([what, text, Math.round(r.x + scrollX), Math.round(r.y + scrollY), Math.round(r.width), Math.round(r.height)]); };
    const range = document.createRange();
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n; (n = walk.nextNode());) {
      if (n.data.trim().length < 3) continue;
      range.selectNodeContents(n); put('text', n.data.slice(0, 2000), range.getBoundingClientRect());
    }
    document.querySelectorAll('input:not([type=hidden]), select, textarea').forEach(e => put('box', e.name || e.id, e.getBoundingClientRect()));
    return {width: document.documentElement.clientWidth, height: document.documentElement.scrollHeight, list: out};
  };
  const report = (acting) => { try {
    send({url: location.href, controls: controls(), used,
          top: window === window.top, headings: [document.querySelector('h1')?.innerText, document.title].filter(Boolean),
          text: (document.body?.innerText || '').slice(0, 200000),
          places: acting === true && window === window.top ? places() : null});
  } catch (_) {} };
  const mark = (ev) => { const e = ev.composedPath()[0]; if (e?.nodeType === 1) { touched.add(e); report(); } };
  const use = (ev) => {
    const e = ev.composedPath().find(n => n.matches?.('button, a, input, select, [role], summary'));
    if (e) used = e.getAttribute('aria-label') || text(e) || e.value || e.name || '';
    report(true);
  };
  addEventListener('input', mark, true);
  addEventListener('change', mark, true);
  addEventListener('click', use, true);
  addEventListener('keydown', (ev) => { if (ev.key === 'Enter') report(true); }, true);
  addEventListener('submit', (ev) => { if (ev.submitter) used = text(ev.submitter) || ev.submitter.value || used; report(true); }, true);
  let timer;
  const later = () => { clearTimeout(timer); timer = setTimeout(report, 150); };
  addEventListener('DOMContentLoaded', () => {
    report();
    new MutationObserver(later).observe(document, {childList: true, subtree: true, characterData: true});
  });
})();
"""


# A page can offer its own tools to an agent (WebMCP). What the agent hands to one goes straight to the page's
# script and never through a field, so the browser would take it for the page's own data. This tells the guard
# first. Chrome has the API as document.modelContext; the December 2026 draft calls it window.toolManager.
PAGE_TOOLS = r"""
(() => {
  const tell = window.__chTool;
  if (!tell) return;
  for (const kind of ['ModelContext', 'ToolManager']) {
    const proto = globalThis[kind]?.prototype, register = proto?.registerTool;
    if (!register) continue;
    Object.defineProperty(proto, 'registerTool', {configurable: false, writable: false, value: function (tool, ...rest) {
      if (typeof tool?.execute !== 'function') return register.call(this, tool, ...rest);
      const run = tool.execute;
      const text = (v) => typeof v === 'string' ? v : JSON.stringify(v ?? {}) ?? '';
      const told = Object.create(tool, {execute: {value: async function (input, ...more) {
        await tell({tool: String(tool.name), input: text(input)});
        const result = await run.call(tool, input, ...more);
        await tell({tool: String(tool.name), output: text(result)});
        return result;
      }}});
      return register.call(this, told, ...rest);
    }});
  }
})();
"""


class Unguarded(RuntimeError):
    pass


async def deny_all(_: Entry) -> bool:
    """The default approver. With nobody to ask, whatever is not cleared does not leave."""
    return False


class Guard:
    def __init__(
        self,
        context: BrowserContext,
        declaration: Declaration,
        *,
        secrets: dict[str, tuple[str, str]] | None = None,
        approver: Approver = deny_all,
        manifest: Manifest | None = None,
        proxy: EgressProxy | None = None,
        on_entry: Callable[[Entry], None] | None = None,
        approval_timeout: float = 300,
        review: Callable[[Entry], None] | None = None,
        watch: bool = False,
        pictures: bool = False,
        private: Callable[[str], bool] = lambda _: False,
        known: Callable[[], list[Known]] = list,
        sources: Iterable[Source] = (),
        meaning: Callable[[Outgoing], Verb | None] = lambda _: None,
        release: Iterable[Verb] = (),
        without_proxy: bool = False,
    ) -> None:
        if proxy is None and not without_proxy:
            raise Unguarded(
                "Guard needs an EgressProxy, or a page could reach other sites around it. Use guarded_browser, "
                "or pass without_proxy=True if something else confines this browser's connections"
            )
        self.context = context
        self.declaration = declaration
        self.approver = approver
        self.manifest = manifest or Manifest()
        self.proxy = proxy
        self.on_entry = on_entry
        self.approval_timeout = approval_timeout
        # A control plane may make a ruling stricter here. It never sees one it could loosen: see `_reviewed`.
        self.review = review
        # Watch mode rules on everything and stops nothing. It is for finding out, not for safety.
        self.watch = watch
        self.pictures = pictures
        self.private = private  # sites that are never photographed
        self.known = known
        self.sources = list(sources)
        self.meaning = meaning
        # What may go when nobody answers in time. Only steps that are easy to take back can be listed.
        self.release = frozenset(release)
        if any(DANGER[v] > DANGER[Verb.UPDATE] for v in self.release):
            raise ValueError("only prepare, submit and update may be released without an answer")
        self.evidence = Evidence(
            task=declaration.task,
            secrets={name: (origin_of(origin), value) for name, (origin, value) in (secrets or {}).items()},
        )
        self.used: Counter[Verb] = Counter()
        self._controls: dict[str, list[Control]] = {}  # origin -> latest form state
        self._typed: dict[tuple[str, str, str], Control] = {}  # everything ever typed, even on closed pages
        self._control_used = ""
        self._places: dict[str, Any] = {}
        self._lock = asyncio.Lock()  # one consequential request at a time, so `uses` can't be raced
        self._count = 0
        # Replay sets this. It returns a complaint when a write isn't the one that was recorded.
        self.contract: Callable[[Entry], str | None] | None = None

    @property
    def deciding(self) -> bool:
        """True while a request is stopped and a ruling on it is pending."""
        return self._lock.locked()

    async def attach(self) -> Guard:
        self.manifest.open(self.declaration)
        await self.context.expose_binding("__chReport", self._report)
        await self.context.expose_binding("__chTool", self._page_tool)
        await self.context.add_init_script(CLOSE_GAPS)
        await self.context.add_init_script(PAGE_TOOLS)
        await self.context.add_init_script(WATCHER)
        self.context.on("response", self._remember)
        await self.context.route_web_socket("**/*", self._socket)
        await self.context.route("**/*", self._route)
        return self

    # What the page shows and holds

    def _report(self, source: dict[str, Any], state: dict[str, Any]) -> None:
        origin = origin_of(source["frame"].url)
        if origin not in self.declaration.origins:
            return
        controls = [
            Control(
                name=str(c["name"]),
                value=str(c["value"]),
                origin=origin,
                label=str(c["label"]),
                kind=c["kind"],
                touched=bool(c["touched"]),
                siblings=[str(s) for s in c.get("siblings", [])],
            )
            for c in state["controls"]
        ]
        self._controls[origin] = controls
        for c in controls:
            if c.touched and c.value:
                self._typed[(origin, c.name, c.value)] = c
        if state["top"]:
            self.evidence.page = str(state["url"])
            self.evidence.headings = [str(h).strip()[:200] for h in state["headings"]]
        if state.get("places"):
            self._places = state["places"]
        if state["used"]:
            self._control_used = str(state["used"])[:200]
        seen = self.evidence.reads.get(origin, "")
        for trusted in self.sources:
            if state["text"] and trusted.covers(str(state["url"])):
                label = trusted.label or trusted.page
                self.evidence.vouched[label] = str(state["text"])[:READ_CAP]
        if state["text"] and state["text"] not in seen:
            self.evidence.reads[origin] = (state["text"] + "\n" + seen)[:READ_CAP]

    def _page_tool(self, source: dict[str, Any], call: dict[str, Any]) -> None:
        """What the agent hands to a page's tool is as much its doing as what it types. What comes back, it has read."""
        origin = origin_of(source["frame"].url)
        if origin not in self.declaration.origins:
            return
        if "output" in call:
            self.evidence.reads[origin] = (call["output"] + "\n" + self.evidence.reads.get(origin, ""))[:READ_CAP]
            return
        self._control_used = str(call["tool"])[:200]
        body = str(call["input"]).encode()
        given = Outgoing(method="POST", url=f"{origin}/", body=body, content_type="application/json")
        for leaf in parse(given):
            self._typed[(origin, leaf.key, leaf.value)] = Control(leaf.key, leaf.value, origin, touched=True)

    def _remember(self, response: Response) -> None:
        origin = origin_of(response.url)
        if origin in self.declaration.origins and "json" in response.headers.get("content-type", ""):
            task = asyncio.ensure_future(self._remember_body(origin, response))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def _remember_body(self, origin: str, response: Response) -> None:
        with contextlib.suppress(PlaywrightError, UnicodeDecodeError):
            text = await response.text()
            self.evidence.served[origin] = (text + "\n" + self.evidence.served.get(origin, ""))[:READ_CAP]

    def _snapshot(self, destination: str) -> Evidence:
        current = [c for controls in self._controls.values() for c in controls]
        live = {(c.origin, c.name, c.value) for c in current}
        # Text typed earlier still counts: it may have been stashed by the page and sent later.
        past = [c for key, c in self._typed.items() if key not in live]
        current.sort(key=lambda c: c.origin != destination)
        return Evidence(
            task=self.evidence.task,
            controls=current + past,
            reads=dict(self.evidence.reads),
            served=dict(self.evidence.served),
            secrets=self.evidence.secrets,
            links=self.evidence.links,
            page=self.evidence.page,
            headings=self.evidence.headings,
            known=self.known(),
            vouched=dict(self.evidence.vouched),
            carried=self.evidence.carried,
        )

    # The wire

    async def _route(self, route: Route, request: Request) -> None:
        try:
            await self._inspect(route, request)
        except Exception:
            # Fail closed. A request that can't be inspected is a request that doesn't leave.
            with contextlib.suppress(PlaywrightError):
                await route.abort("aborted")
            if not self._closing():
                raise

    def _closing(self) -> bool:
        return not self.context.pages or all(p.is_closed() for p in self.context.pages)

    async def _outgoing(self, request: Request) -> Outgoing:
        headers = await request.all_headers()
        body = request.post_data_buffer
        method = request.method.upper()
        kind = headers.get("content-type", "")
        # Chromium reports no body for an empty form. Any other typed request without one is suspect.
        empty_form = kind.startswith("application/x-www-form-urlencoded") and headers.get("content-length") in {
            None,
            "0",
        }
        return Outgoing(
            method=method,
            url=request.url,
            body=body,
            content_type=kind,
            resource=request.resource_type,
            control=self._control_used,
            body_missing=body is None and method not in SAFE_METHODS and bool(kind) and not empty_form,
        )

    async def _inspect(self, route: Route, request: Request) -> None:
        outgoing = await self._outgoing(request)
        if outgoing.method in SAFE_METHODS:
            entry = self._judge(outgoing)
            if not entry.consequential and entry.verb is None:
                await self._pass_read(route, outgoing, entry)
                return
        async with self._lock:
            # The report sent by the click that caused this request may still be in flight.
            await asyncio.sleep(0.05)
            if not await self._decide(outgoing):
                await route.abort("aborted")
                return
            await self._send(route, outgoing)

    def _judge(self, outgoing: Outgoing) -> Entry:
        evidence = self._snapshot(outgoing.origin)
        return judge(outgoing, self.declaration, evidence, self.used, self.meaning(outgoing))

    async def _pass_read(self, route: Route, outgoing: Outgoing, entry: Entry) -> None:
        if entry.ruling is not Ruling.CLEARED:
            self._reviewed(entry)
            entry.watched = entry.sent = self.watch
            self._record(entry)
        if entry.ruling is not Ruling.CLEARED and not self.watch:
            await route.abort("aborted")
            return
        host = urlsplit(outgoing.url).hostname
        if self.proxy and host and outgoing.origin not in self.declaration.origins:
            self.proxy.admit(host)
        if outgoing.resource == "document":
            self.evidence.links |= {norm(leaf.value) for leaf in parse(outgoing) if len(norm(leaf.value)) > 1}
        await route.continue_()

    def _reviewed(self, entry: Entry) -> None:
        if self.review:
            order = [Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED]
            before = entry.ruling
            self.review(entry)
            entry.ruling = max(before, entry.ruling, key=order.index)

    async def _decide(self, outgoing: Outgoing) -> bool:
        entry = self._judge(outgoing)
        self._count += 1
        entry.id = self._count
        if self.contract and entry.consequential and entry.ruling is not Ruling.REFUSED:
            if complaint := self.contract(entry):
                entry.findings.append(Finding(code="drift", ruling=Ruling.HELD, message=complaint))
                entry.ruling = Ruling.HELD
        self._reviewed(entry)
        if self.watch:
            entry.watched = entry.sent = True
            self._count_use(entry)
            self._record(entry)
            return True
        if entry.ruling is Ruling.HELD:
            if self.pictures and not self.evidence.secrets and not self.private(outgoing.url):
                entry.picture = await self._picture(entry)
            if self.on_entry:
                self.on_entry(entry)
            try:
                approved = await asyncio.wait_for(self.approver(entry), self.approval_timeout)
                entry.decided_by = "unattended" if self.approver is deny_all else "person"
            except TimeoutError:
                approved = entry.verb in self.release
                entry.decided_by = "unattended"
            entry.sent = approved is True
        else:
            entry.sent = entry.ruling is Ruling.CLEARED
        self._count_use(entry)
        self._record(entry)
        return entry.sent

    def _count_use(self, entry: Entry) -> None:
        if entry.sent and entry.verb and entry.consequential:
            permit_verb = entry.verb
            if not any(p.verb is permit_verb for p in self.declaration.permits):
                stand_in = {Verb.SUBMIT: (Verb.UPDATE, Verb.SEND), Verb.UPDATE: (Verb.SUBMIT,)}
                permit_verb = next(
                    (p.verb for p in self.declaration.permits if p.verb in stand_in.get(entry.verb, ())),
                    permit_verb,
                )
            self.used[permit_verb] += 1

    async def _picture(self, entry: Entry) -> Picture | None:
        """A picture for the reviewer. It is a help, not evidence, so failing to take one changes nothing."""
        page = next((p for p in reversed(self.context.pages) if p.url == self.evidence.page), None)
        if page is None:
            return None
        width, height = int(self._places.get("width", 0)), min(int(self._places.get("height", 0)), 1800)
        if not width or not height:
            return None
        clip = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}
        options = {"format": "jpeg", "quality": 60, "captureBeyondViewport": True, "clip": clip}
        try:
            async with asyncio.timeout(4):
                # A held navigation blocks scripts and Playwright's own screenshots, but not this.
                devtools = await self.context.new_cdp_session(page)
                shot = await devtools.send("Page.captureScreenshot", options)
        except (PlaywrightError, TimeoutError):
            return None
        marks = []
        for leaf in entry.leaves:
            quote = norm(leaf.quote) if leaf.passage else ""
            for what, text, x, y, w, h in self._places["list"]:
                role = "field" if what == "box" and text == leaf.key and leaf.value else None
                role = "source" if what == "text" and quote and quote in norm(text) else role
                if role and y < height:
                    marks.append(
                        {
                            "path": leaf.path,
                            "stamp": leaf.stamp.value,
                            "role": role,
                            "x": x,
                            "y": y,
                            "w": w,
                            "h": h,
                        }
                    )
        jpeg = base64.b64decode(shot["data"])
        return Picture(jpeg=jpeg, width=width, height=height, marks=marks)

    def _record(self, entry: Entry) -> None:
        if entry.sent and entry.consequential:
            self.evidence.carried |= {
                norm(x.value)
                for x in entry.leaves
                if x.stamp in {Stamp.READ, Stamp.WRITTEN} and len(norm(x.value)) > 1
            }
        self.manifest.add(entry)
        if self.on_entry:
            self.on_entry(entry)

    async def _send(self, route: Route, outgoing: Outgoing) -> None:
        """Send a ruled-on write without letting a redirect carry its body somewhere else."""
        streams_a_file = any(leaf.kind == "file" for leaf in parse(outgoing))
        if outgoing.method in SAFE_METHODS or streams_a_file or self.watch:
            # Re-sending would drop file contents we were never shown, so the browser sends it itself.
            # A 307 here is not inspected, but the proxy still confines it to hosts already open.
            await route.continue_()
            return
        response = await route.fetch(max_redirects=0)
        if response.status in {307, 308}:
            await route.abort("aborted")
            target = response.headers.get("location", "")
            entry = Entry(method=outgoing.method, url=outgoing.url, digest=outgoing.digest, ruling=Ruling.REFUSED)
            entry.findings = [
                Finding(
                    code="redirected-body",
                    ruling=Ruling.REFUSED,
                    message=f"the server asked for the same data to be sent on to {target}",
                )
            ]
            self._record(entry)
            return
        await route.fulfill(response=response)

    async def _socket(self, ws: WebSocketRoute) -> None:
        origin = origin_of(ws.url)
        if origin not in self.declaration.origins:
            entry = judge(
                Outgoing(method="GET", url=ws.url, resource="websocket"),
                self.declaration,
                self._snapshot(origin),
                self.used,
            )
            entry.watched = entry.sent = self.watch
            self._record(entry)
            if self.watch:
                ws.connect_to_server()
                return
            await ws.close(code=1008, reason="refused by Customshouse")
            return
        server = ws.connect_to_server()

        async def forward(message: str | bytes) -> None:
            raw = message.encode() if isinstance(message, str) else message
            evidence = self._snapshot(origin)
            typed = [c.value for c in evidence.controls if c.touched and c.kind == "text"]
            readable = isinstance(message, str)
            # Frames that carry nothing the agent typed are the page talking to its own server.
            if readable and not any(carries(str(message), t) for t in typed):
                server.send(message)
                return
            outgoing = Outgoing(
                method="POST",
                url=ws.url.replace("ws", "http", 1),
                body=raw,
                content_type="application/json" if readable else "application/octet-stream",
                resource="websocket",
                control=self._control_used or "send",
            )
            async with self._lock:
                if await self._decide(outgoing):
                    server.send(message)

        ws.on_message(lambda m: asyncio.ensure_future(forward(m)))


@asynccontextmanager
async def guarded_browser(
    declaration: Declaration,
    *,
    headless: bool = True,
    host_map: dict[str, tuple[str, int]] | None = None,
    context_options: dict[str, Any] | None = None,
    cdp_port: int | None = None,
    upstream_proxy: str | None = None,
    browser_args: Iterable[str] = (),
    **guard_options: Any,
) -> AsyncIterator[tuple[Guard, Page]]:
    """A browser with both walls up: the guard on its requests and the proxy on its connections."""
    launch: dict[str, Any] = {
        "headless": headless,
        "proxy": {"server": "", "bypass": "<-loopback>"},
        "args": [
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-features=DnsOverHttps,Prerender2,SpeculationRulesPrefetchProxy,FetchLaterAPI",
            "--disable-blink-features=SharedWorker",
            "--dns-prefetch-disable",
            "--disable-quic",
            *browser_args,
        ],
    }
    context_args = {"service_workers": "block", "accept_downloads": False, **(context_options or {})}
    watching = bool(guard_options.get("watch"))
    async with (
        EgressProxy(declaration.origins, host_map, everything=watching, upstream=upstream_proxy) as proxy,
        async_playwright() as p,
    ):
        launch["proxy"]["server"] = proxy.url
        if cdp_port:
            # Other frameworks attach over CDP and see only the default context, so guard that one.
            launch["args"] += [f"--remote-debugging-port={cdp_port}", "--remote-debugging-address=127.0.0.1"]
            with tempfile.TemporaryDirectory(prefix="customshouse-", ignore_cleanup_errors=True) as profile:
                context = await p.chromium.launch_persistent_context(profile, **launch, **context_args)
                try:
                    guard = await Guard(context, declaration, proxy=proxy, **guard_options).attach()
                    yield guard, context.pages[0] if context.pages else await context.new_page()
                finally:
                    await context.close()
            return
        browser = await p.chromium.launch(**launch)
        try:
            context = await browser.new_context(**context_args)
            guard = await Guard(context, declaration, proxy=proxy, **guard_options).attach()
            yield guard, await context.new_page()
        finally:
            await browser.close()


__all__ = ["STATIC", "Guard", "deny_all", "guarded_browser"]
