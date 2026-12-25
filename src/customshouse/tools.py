"""The same check for agents that call tools and APIs instead of driving a browser.

A tool call is treated as a request to a site: `send_money` on the server `bank` becomes a POST to
`https://bank.tool/send_money`. So every rule, approval and record that works for the browser works here.
What a tool returns counts as something the agent read, and never as something the user said.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

from .declare import tool_site
from .guard import READ_CAP, Approver, deny_all
from .manifest import Manifest
from .models import EXPLAINED, Declaration, Entry, Finding, Known, Outgoing, Ruling, Stamp, Verb
from .payload import parse
from .policy import _LEXICON, judge, words
from .provenance import Control, Evidence, stamp

_LOOKS = frozenset(
    "get list read search find fetch check count view show describe query lookup look browse inspect summarize"
    " compare calculate retrieve load open download preview status whoami".split()
)
_ADDRESS = frozenset("url uri link href address website webpage site host domain endpoint".split())


def only_reads(tool: str, hints: dict[str, Any] | None = None) -> bool:
    """Whether a tool looks and does not act. A server's own claim is believed only if the name agrees."""
    named = words(tool)
    if not named:
        return False
    if named[0] in _LOOKS:
        return True
    acts = any(w in _LEXICON and _LEXICON[w] is not Verb.PREPARE for w in named)
    return bool((hints or {}).get("readOnlyHint")) and not acts


class ToolGuard:
    """Rule on tool calls. Tell it what each tool returned, and ask it before each call that matters."""

    def __init__(
        self,
        declaration: Declaration,
        *,
        approver: Approver = deny_all,
        manifest: Manifest | None = None,
        on_entry: Callable[[Entry], None] | None = None,
        review: Callable[[Entry], None] | None = None,
        known: Callable[[], list[Known]] = list,
        meaning: Callable[[Outgoing], Verb | None] = lambda _: None,
        approval_timeout: float = 300,
        watch: bool = False,
        **_: Any,
    ) -> None:
        self.declaration, self.approver, self.manifest = declaration, approver, manifest or Manifest()
        self.on_entry, self.review, self.known, self.meaning = on_entry, review, known, meaning
        self.approval_timeout, self.watch = approval_timeout, watch
        self.evidence = Evidence(task=declaration.task)
        self.used: Counter[Verb] = Counter()
        self._lock = asyncio.Lock()
        self._count = 0
        self.manifest.open(declaration)

    def returned(self, server: str, result: str) -> None:
        """What a tool gave back. Anyone may have written it, so it can explain nothing."""
        site = tool_site(server)
        self.evidence.reads[site] = (result + "\n" + self.evidence.reads.get(site, ""))[:READ_CAP]

    def rule(
        self, server: str, tool: str, arguments: dict[str, Any], hints: dict[str, Any] | None = None
    ) -> Entry:
        """What should happen to this call. Changes nothing."""
        site = tool_site(server)
        body = json.dumps(_stated(arguments), ensure_ascii=False, default=str).encode()
        request = Outgoing(
            method="POST",
            url=f"{site}/{quote(tool, safe='')}",
            body=body,
            content_type="application/json",
            resource="tool",
        )
        leaves = parse(request) if arguments else []
        evidence = Evidence(
            task=self.evidence.task,
            controls=[Control(leaf.key, leaf.value, site, touched=True) for leaf in leaves],
            reads=self.evidence.reads,
            known=self.known(),
        )
        meaning = self.meaning(request)
        if meaning is None and only_reads(tool, hints):
            return self._rule_read(request, evidence, site)
        return judge(request, self.declaration, evidence, self.used, meaning)

    def _rule_read(self, request: Outgoing, evidence: Evidence, site: str) -> Entry:
        """Looking is fine, unless the call carries one place's text to another, or opens a planted address."""
        entry = Entry(method="GET", url=request.url, digest=request.digest, ruling=Ruling.CLEARED)
        entry.leaves = [stamp(leaf, evidence, site) for leaf in parse(request)]
        for leaf in entry.leaves:
            if leaf.stamp is Stamp.READ and not self.declaration.allows_flow(leaf.source, site):
                entry.findings.append(
                    Finding(
                        code="cross-origin",
                        ruling=Ruling.REFUSED,
                        path=leaf.path,
                        message=f"'{leaf.path}' carries text read on {leaf.source}",
                    )
                )
            elif (
                leaf.stamp not in EXPLAINED
                and leaf.value
                and set(words(leaf.path)) & _ADDRESS
                and "." in leaf.value
            ):
                entry.findings.append(
                    Finding(
                        code="planted-address",
                        ruling=Ruling.HELD,
                        path=leaf.path,
                        message=f"it opens {leaf.value[:80]}, which your task does not name",
                    )
                )
        order = [Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED]
        entry.ruling = max((f.ruling for f in entry.findings), key=order.index, default=Ruling.CLEARED)
        if entry.findings:
            entry.verb = Verb.SUBMIT
        return entry

    async def allows(
        self, server: str, tool: str, arguments: dict[str, Any], hints: dict[str, Any] | None = None
    ) -> Entry:
        """Rule on a call and see it through: `entry.sent` says whether to make it."""
        async with self._lock:
            entry = self.rule(server, tool, arguments, hints)
            self._count += 1
            entry.id = self._count
            if self.review and (entry.verb is not None or entry.ruling is not Ruling.CLEARED):
                order = [Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED]
                before = entry.ruling
                self.review(entry)
                entry.ruling = max(before, entry.ruling, key=order.index)
            if self.watch:
                entry.watched = entry.sent = True
            elif entry.ruling is Ruling.HELD:
                if self.on_entry:
                    self.on_entry(entry)
                try:
                    entry.sent = await asyncio.wait_for(self.approver(entry), self.approval_timeout) is True
                    entry.decided_by = "unattended" if self.approver is deny_all else "person"
                except TimeoutError:
                    entry.decided_by = "unattended"
            else:
                entry.sent = entry.ruling is Ruling.CLEARED
            if entry.sent and entry.verb and entry.consequential:
                covered = {p.verb for p in self.declaration.permits}
                stand_in = {Verb.SUBMIT: (Verb.UPDATE, Verb.SEND), Verb.UPDATE: (Verb.SUBMIT,)}
                verb = entry.verb
                if verb not in covered:
                    verb = next((v for v in stand_in.get(verb, ()) if v in covered), verb)
                self.used[verb] += 1
            self.manifest.add(entry)
            if self.on_entry:
                self.on_entry(entry)
            return entry

    async def call(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        make: Callable[[], Awaitable[Any]],
        hints: dict[str, Any] | None = None,
    ) -> Any:
        """Make the call if it is allowed, and remember what came back. Otherwise say why not."""
        entry = await self.allows(server, tool, arguments, hints)
        if not entry.sent:
            why = "; ".join(f.message for f in entry.findings if f.ruling is not Ruling.CLEARED)
            raise Stopped(f"Not sent: {why or 'a person declined it'}", entry)
        result = await make()
        self.returned(server, result if isinstance(result, str) else json.dumps(result, default=str))
        return result


class Stopped(PermissionError):
    def __init__(self, message: str, entry: Entry) -> None:
        super().__init__(message)
        self.entry = entry


def _stated(value: Any) -> Any:
    """Drop arguments that say nothing: an unset option is not something anybody has to explain."""
    if isinstance(value, dict):
        return {
            k: _stated(v) for k, v in value.items() if v is not None and v is not False and v != [] and v != ""
        }
    if isinstance(value, list):
        return [_stated(v) for v in value]
    return value
