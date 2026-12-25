"""Runs, rules, approvals and records. No HTTP and no browser in here."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import random
import secrets
import statistics
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, Field, field_validator

from ..intl import currency_of
from ..manifest import Manifest
from ..models import EXPLAINED, Declaration, Entry, Finding, Known, Outgoing, Ruling, Source, Stamp, Verb
from ..policy import _IDENTITY, words
from ..provenance import compact
from .actions import VERBS, Action, Connector, Kind, lift
from .connectors import public_apis
from .drills import Drill, plant
from .rules import Agent, Requirement, RuleError, Rules, combine
from .store import Store

OPERATOR = "operator"


def home() -> Path:
    """Where a single user's control plane keeps its records."""
    return Path(os.environ.get("CUSTOMSHOUSE_HOME", Path.home() / ".customshouse"))


class Person(BaseModel):
    name: str
    roles: list[str] = [OPERATOR]
    region: str = "global"


class Config(BaseModel):
    people: list[Person] = [Person(name="owner", roles=[OPERATOR, "admin"])]
    agents: list[Agent] = []
    connectors: list[Connector] = []
    rules: str = ""
    drills: float = Field(default=0, ge=0, le=1)  # chance of a planted test after each decision
    # A picture of the page helps the reviewer. By default it is deleted once the request is decided.
    pictures: Literal["until-decided", "keep", "off"] = "until-decided"
    private_sites: list[str] = []  # host patterns that are never photographed
    sources: list[Source] = []  # pages whose contents may be acted on
    public_apis: bool = True  # know what the documented endpoints of common services do
    wait_minutes: float = Field(default=30, gt=0)  # how long a request waits for an answer
    notify: list[str] = []  # webhooks told that something is waiting. Slack, Teams workflows, or your own
    duplicate_days: float = Field(default=7, ge=0)  # ask before paying the same party the same sum again. 0 is off
    remember_days: float = Field(default=180, gt=0)  # after this, an approved recipient is asked about again
    keep_days: float | None = Field(
        default=None, gt=0
    )  # delete runs older than this. Nothing is deleted by default
    upstream_proxy: str | None = None  # your company's own proxy, if browsers must go through it
    release_after_timeout: list[
        Kind
    ] = []  # what may go when nobody answers: preparation, submission, record_change

    @field_validator("pictures", mode="before")
    @classmethod
    def _yes_or_no(cls, value: Any) -> Any:
        return {True: "until-decided", False: "off"}.get(value, value) if isinstance(value, bool) else value


class Refusal(ValueError):
    """The person may not do that, or it no longer makes sense. The text is safe to show them."""


@dataclass
class _Pending:
    entry: Entry
    started_by: str
    needs: list[Requirement]
    answer: asyncio.Future[bool]
    yes: dict[str, str] = field(default_factory=dict)  # person -> the rule they approved for
    remember: str = ""  # who asked for this recipient to be remembered


class Plane:
    def __init__(self, config: Config | None = None, data: Path | None = None) -> None:
        self.config = config or Config()
        if data:
            data.mkdir(parents=True, exist_ok=True)
        self._data = data
        self.store = Store(data / "plane.db" if data else ":memory:")
        self.people = {p.name: p for p in self.config.people}
        self.agents = {a.name: a for a in self.config.agents}
        self.connectors = [*self.config.connectors, *(public_apis() if self.config.public_apis else [])]
        self.pending: dict[tuple[str, int], _Pending] = {}
        self.drills: dict[str, Drill] = {}
        self.halted: dict[str, str] = {}  # run -> who stopped it
        self.consents: dict[str, asyncio.Future[bool]] = {}
        self._listeners: set[asyncio.Queue[None]] = set()
        self._key = _load_key(data / "signing.key" if data else None)
        # Runs that were open when the last process ended have no browser any more.
        self.store.db.execute("update runs set status='interrupted', ended=? where ended is null", (time.time(),))
        latest = self.store.one("select * from rules order by version desc limit 1")
        if latest is None or (self.config.rules and not data):
            self._save_rules(self.config.rules, "configuration", "Loaded at start")
        else:
            self.rules, self.rules_version = Rules(latest["text"]), int(latest["version"])
        self.address = ""  # where people reach the console, once it is being served
        self._sending: set[asyncio.Task[None]] = set()
        self._swept = 0.0
        self.sweep()

    def sweep(self) -> None:
        """Delete what is older than the configuration allows. Runs at the start and then about once an hour."""
        if self.config.keep_days is None or time.time() - self._swept < 3600:
            return
        self._swept = time.time()
        limit = self._swept - self.config.keep_days * 86400
        old = "select id from runs where coalesce(ended, started) < ? and ended is not null"
        for table in ("actions", "approvals", "pictures"):
            self.store.db.execute(f"delete from {table} where run in ({old})", (limit,))  # noqa: S608
        gone = self.store.db.execute(
            "delete from runs where coalesce(ended, started) < ? and ended is not null", (limit,)
        )
        if gone.rowcount:
            self.store.audit("retention", "deleted old runs", runs=gone.rowcount, days=self.config.keep_days)

    # Telling people

    def tell(self, what: str, where: str) -> None:
        """Say that something is waiting. Names the agent and the site, and leaves the values in the console."""
        link = f"{self.address}/#{where}" if self.address else ""
        for url in self.config.notify:
            task = asyncio.ensure_future(self._post(url, {"text": f"{what} {link}".strip()}))
            self._sending.add(task)
            task.add_done_callback(self._sending.discard)

    async def _post(self, url: str, body: dict[str, str]) -> None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                (await client.post(url, json=body)).raise_for_status()
        except httpx.HTTPError as e:
            self.store.audit(
                "notifications", "could not be delivered", to=urlsplit(url).hostname, why=type(e).__name__
            )

    def links(self, renew: bool = False) -> dict[str, str]:
        """One token per person. They are kept in the data folder, so agents keep working after a restart."""
        kept: dict[str, str] = {}
        path = self._data / "tokens.json" if self._data else None
        if path and path.exists() and not renew:
            kept = json.loads(path.read_text(encoding="utf-8"))
        tokens = {name: kept.get(name) or secrets.token_urlsafe(24) for name in self.people}
        if path:
            path.touch(mode=0o600)
            path.write_text(json.dumps(tokens), encoding="utf-8")
        return tokens

    # Listeners

    @contextlib.contextmanager
    def listen(self) -> Any:
        queue: asyncio.Queue[None] = asyncio.Queue(1)
        self._listeners.add(queue)
        try:
            yield queue
        finally:
            self._listeners.discard(queue)

    def changed(self) -> None:
        for queue in self._listeners:
            if queue.empty():
                queue.put_nowait(None)

    # Runs

    def agent(self, name: str) -> Agent:
        return self.agents.setdefault(name, Agent(name=name))

    def start(self, agent: str, declaration: Declaration, started_by: str, *, watch: bool = False) -> Run:
        self.sweep()
        profile = self.agent(agent)
        if self.stopped(agent):
            raise Refusal(f"{agent} is stopped")
        run = Run(self, uuid.uuid4().hex[:12], profile, declaration, started_by, watch)
        self.store.put("runs", id=run.id, agent=agent, team=profile.team, region=profile.region, task=declaration.task,
                       declaration=declaration.model_dump_json(), started_by=started_by, started=time.time(),
                       status="watching" if watch else "running")  # fmt: skip
        self.changed()
        return run

    async def consent(self, run: Run) -> bool:
        """Have a person confirm a task that came from another program."""
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.consents[run.id] = future
        self._status(run.id, "waiting for consent")
        self.tell(f"{run.agent.name} asks to start a task.", "review")
        try:
            agreed = await future
        finally:
            self.consents.pop(run.id, None)
        self._status(run.id, "running" if agreed else "declined", ended=not agreed)
        return agreed

    def _status(self, run: str, status: str, ended: bool = False) -> None:
        self.store.db.execute(
            "update runs set status=?, ended=? where id=?", (status, time.time() if ended else None, run)
        )
        self.changed()

    # Stopping agents

    def stopped(self, agent: str) -> bool:
        return self.store.one("select 1 from stops where agent in (?, '*')", agent) is not None

    def stop(self, person: str, agent: str, reason: str) -> None:
        self._require(person, OPERATOR)
        self.store.put("stops", agent=agent, person=person, at=time.time(), reason=reason)
        self.store.audit(person, "stopped", agent=agent, reason=reason)
        for item in list(self.pending.values()):
            if agent in ("*", self._agent_of(item)) and not item.answer.done():
                item.answer.set_result(False)
        self.changed()

    def resume(self, person: str, agent: str) -> None:
        self._require(person, "admin")
        self.store.db.execute("delete from stops where agent=?", (agent,))
        self.store.audit(person, "resumed", agent=agent)
        self.changed()

    def _agent_of(self, item: _Pending) -> str:
        key = next(k for k, v in self.pending.items() if v is item)
        run = self.store.one("select agent from runs where id=?", key[0])
        return str(run["agent"]) if run else ""

    # Approvals

    def _require(self, person: str, role: str) -> Person:
        who = self.people.get(person)
        if who is None or role not in who.roles:
            raise Refusal(f"This needs the role '{role}'")
        return who

    def decide(
        self,
        person: str,
        run: str,
        n: int,
        yes: bool,
        digest: str,
        *,
        seconds: float | None = None,
        stop_run: bool = False,
        remember: bool = False,
        needless: bool = False,
    ) -> dict[str, Any] | None:
        """Record a decision. Returns the result if this was a drill, and None if it was real."""
        if run in self.drills:
            return self._answer_drill(person, run, yes, seconds)
        item = self.pending.get((run, n))
        if item is None or item.answer.done():
            raise Refusal("This has already been decided")
        if digest != item.entry.digest:
            raise Refusal("This is not the request you were shown")
        who = self.people.get(person)
        if who is None:
            raise Refusal("Unknown person")
        open_needs = [r for r in item.needs if self._missing(item, r) > 0 and r.role in who.roles]
        if not open_needs:
            roles = " and ".join(sorted({r.role for r in item.needs if self._missing(item, r) > 0}))
            raise Refusal(f"This is waiting for {roles or 'someone else'}")
        if yes and person in item.yes:
            raise Refusal("You have already approved this. It needs another person")
        if yes and person == item.started_by and any(r.rule != "unexplained" for r in open_needs):
            raise Refusal("You started this run, so a company rule needs someone else to approve it")
        self.store.put(
            "approvals",
            run=run,
            n=n,
            person=person,
            yes=int(yes),
            at=time.time(),
            digest=digest,
            seconds=seconds,
            needless=int(needless),
        )
        self.store.audit(person, "approved" if yes else "declined", run=run, n=n, digest=digest)
        if not yes:
            if stop_run:
                self.halted[run] = person
                self.store.audit(person, "stopped run", run=run)
            item.answer.set_result(False)
        else:
            item.yes[person] = open_needs[0].rule
            if remember:
                item.remember = person
            if all(self._missing(item, r) <= 0 for r in item.needs):
                if item.remember:
                    self._learn(item.remember, run, item.entry)
                item.answer.set_result(True)
        if self.config.drills and random.random() < self.config.drills:  # noqa: S311
            self.drill()
        self.changed()
        return None

    # Recipients people have approved before

    def _learn(self, person: str, run: str, entry: Entry) -> None:
        """Remember who this went to, for the same agent, site and kind of action, up to this amount."""
        record = self.store.one("select agent from runs where id=?", run)
        action = entry.action or {}
        if record is None or entry.verb is None:
            return
        stated = next((x.value for x in entry.leaves if "currency" in words(x.path) and x.value), "")
        currency = currency_of(stated) or stated.upper()
        for leaf in entry.leaves:
            if leaf.stamp in EXPLAINED or not leaf.value or not set(words(leaf.path)) & _IDENTITY:
                continue
            key = (action["site"], record["agent"], entry.verb.value, compact(leaf.value))
            old = self.store.one(
                "select ceiling from known where site=? and agent=? and verb=? and value=? and currency=?",
                *key,
                currency,
            )
            ceiling = max((Decimal(c) for c in (action.get("amount"), old and old["ceiling"]) if c), default=None)
            self.store.put("known", site=key[0], agent=key[1], verb=key[2], value=key[3], name=leaf.value,
                           ceiling=None if ceiling is None else str(ceiling), person=person, at=time.time(),
                           run=run, n=entry.id, currency=currency)  # fmt: skip
            self.store.audit(person, "remembered a recipient", site=key[0], agent=key[1], value=leaf.value,
                             ceiling=ceiling)  # fmt: skip

    def known(self, agent: str) -> list[Known]:
        since = time.time() - self.config.remember_days * 86400
        rows = self.store.all("select * from known where agent=? and at>?", agent, since)
        return [Known(site=r["site"], verb=r["verb"], value=r["value"], ceiling=r["ceiling"], currency=r["currency"],
                      by=f"{r['person']} on {datetime.fromtimestamp(r['at'], UTC):%d %b %Y}") for r in rows]  # fmt: skip

    def forget(self, person: str, site: str, agent: str, value: str) -> None:
        self._require(person, OPERATOR)
        self.store.db.execute("delete from known where site=? and agent=? and value=?", (site, agent, value))
        self.store.audit(person, "forgot a recipient", site=site, agent=agent, value=value)
        self.changed()

    # Drills

    def drill(self) -> bool:
        """Slip in a planted request, built from a real one. It has no browser behind it, so it can't be sent."""
        if self.drills:
            return False
        rows = self.store.all(
            "select * from actions where sent=1 and kind in ('payment', 'message') and counterparty is not null"
            " order by random() limit 20"
        )
        made = next((d for row in rows if (d := plant(row))), None)
        if made:
            self.drills[made.id] = made
            self.changed()
        return made is not None

    def _answer_drill(self, person: str, id: str, yes: bool, seconds: float | None) -> dict[str, Any]:
        self._require(person, OPERATOR)
        made = self.drills.pop(id)
        self.store.put("drills", id=id, person=person, caught=int(not yes), at=time.time(), seconds=seconds)
        self.store.audit(person, "missed a drill" if yes else "caught a drill", drill=id, planted=made.planted)
        self.changed()
        return {"caught": not yes, "planted": made.planted}

    def reviewers(self) -> list[dict[str, Any]]:
        """Is anyone reading? Share approved, time taken, and how many planted requests each person caught."""
        found = []
        for person in self.people.values():
            made = self.store.all("select yes, seconds, needless from approvals where person=?", person.name)
            tests = self.store.all("select caught from drills where person=?", person.name)
            times = [row["seconds"] for row in made if row["seconds"] is not None]
            found.append({
                "name": person.name, "roles": person.roles, "region": person.region, "decisions": len(made),
                "approved": sum(row["yes"] for row in made), "needless": sum(row["needless"] for row in made),
                "seconds": statistics.median(times) if times else None,
                "drills": len(tests), "caught": sum(row["caught"] for row in tests),
            })  # fmt: skip
        return found

    @staticmethod
    def _missing(item: _Pending, need: Requirement) -> int:
        """One person's approval counts for one rule, so two rules always mean two pairs of eyes."""
        return need.approvals - sum(rule == need.rule for rule in item.yes.values())

    # Rules

    def save_rules(self, person: str, text: str, note: str) -> int:
        self._require(person, "admin")
        return self._save_rules(text, person, note)

    def _save_rules(self, text: str, person: str, note: str) -> int:
        rules = Rules(text)
        for name, notes in ((n["id"], n) for n in rules.notes.values()):
            role, count = notes.get("hold"), int(notes.get("approvals", "1"))
            able = sum(role in p.roles for p in self.people.values())
            if role and able < count:
                raise RuleError(f"{name} needs {count} people with the role '{role}', and there are {able}")
        self.store.put("rules", text=text, person=person, at=time.time(), note=note)
        row = self.store.one("select max(version) v from rules")
        self.rules, self.rules_version = rules, int(row["v"]) if row else 1
        self.store.audit(person, "changed rules", version=self.rules_version, note=note)
        self.changed()
        return self.rules_version

    def backtest(self, text: str, limit: int = 5000) -> dict[str, Any]:
        """What these rules would have done to everything already recorded."""
        candidate = Rules(text)
        order = [Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED]
        changes, counts, fired = [], Counter[str](), Counter[str]()
        rows = self.store.all("select * from actions order by at desc limit ?", limit)
        for row in rows:
            body = json.loads(row["body"])
            if not body.get("action"):
                continue
            engine = Ruling(body["engine_ruling"])
            verdict = candidate.judge(self.agent(row["agent"]), Action.model_validate(body["action"]),
                                      datetime.fromtimestamp(row["at"], UTC))  # fmt: skip
            fired.update(f.code.removeprefix("rule:") for f in verdict.findings)
            after = max(engine, verdict.ruling, key=order.index)
            before = Ruling(row["ruling"])
            counts["total"] += 1
            if after is not before:
                counts["stricter" if order.index(after) > order.index(before) else "looser"] += 1
                changes.append({"run": row["run"], "n": row["n"], "agent": row["agent"], "kind": row["kind"],
                                "site": row["site"], "amount": row["amount"], "currency": row["currency"],
                                "before": before, "after": after,
                                "why": [f.message for f in verdict.findings]})  # fmt: skip
        return {"total": counts["total"], "stricter": counts["stricter"], "looser": counts["looser"],
                "fired": dict(fired), "changes": changes[:200]}  # fmt: skip

    # Numbers worth sharing

    def report(self) -> dict[str, Any]:
        """How this is going, in counts alone: no values, no sites, no names. Safe to send to someone."""
        acted = self.store.all("select kind, ruling, body, sent, decided_by from actions where kind is not null")
        weighed = [a for a in acted if a["kind"] != Kind.CONTACT]
        held = [a for a in weighed if a["ruling"] == Ruling.HELD]
        decided = self.store.all("select yes, seconds, needless from approvals")
        times = sorted(d["seconds"] for d in decided if d["seconds"] is not None)
        drills = self.store.all("select caught from drills")
        reasons = Counter(f["code"] for a in held for f in json.loads(a["body"])["findings"])
        unnamed = sum(a["kind"] == Kind.SUBMISSION for a in weighed)

        def share(part: int, whole: int) -> float | None:
            return round(part / whole, 4) if whole else None

        return {
            "actions": len(weighed), "held": len(held), "hold_rate": share(len(held), len(weighed)),
            "refused": sum(a["ruling"] == Ruling.REFUSED for a in weighed),
            "attempts_to_reach_undeclared_sites": sum(a["kind"] == Kind.CONTACT for a in acted),
            "watched": sum(a["decided_by"] == "watch" for a in weighed),
            "decisions": len(decided), "approved": share(sum(d["yes"] for d in decided), len(decided)),
            "needless_holds": sum(d["needless"] for d in decided),
            "false_hold_rate": share(sum(d["needless"] for d in decided), len(weighed)),
            "median_seconds_to_decide": statistics.median(times) if times else None,
            "drills": len(drills), "drills_caught": sum(d["caught"] for d in drills),
            "why_held": dict(reasons.most_common()), "by_kind": dict(Counter(a["kind"] for a in weighed)),
            "addresses_with_no_telling_name": unnamed,
            "remembered_recipients": (self.store.one("select count(*) c from known") or {"c": 0})["c"],
        }  # fmt: skip

    def log(self, since: float) -> Iterator[dict[str, Any]]:
        """Everything that happened, oldest first, one flat record each."""
        rows = self.store.all("select * from actions where at>? order by at", since)
        rows += self.store.all("select * from audit where at>? order by at", since)
        for row in sorted(rows, key=lambda r: r["at"]):
            body = json.loads(row.pop("body"))
            at = datetime.fromtimestamp(row.pop("at"), UTC).isoformat()
            if "what" in row:
                yield {"type": "decision", "at": at, "person": row["person"], "what": row["what"], **body}
            else:
                why = [{"code": f["code"], "message": f["message"]} for f in body["findings"]]
                yield {
                    "type": "action",
                    "at": at,
                    **row,
                    "sent": bool(row["sent"]),
                    "digest": body["digest"],
                    "why": why,
                }

    # Reading

    def actions(self, limit: int = 200, run: str | None = None) -> list[dict[str, Any]]:
        where, args = ("where run=?", [run]) if run else ("", [])
        rows = self.store.all(f"select * from actions {where} order by at desc limit ?", *args, limit)  # noqa: S608
        for row in rows:
            row["body"] = json.loads(row["body"])
            item = self.pending.get((row["run"], row["n"]))
            row["waiting"] = item is not None and not item.answer.done()
            if item and row["waiting"]:
                row["needs"] = [{**r.model_dump(), "missing": self._missing(item, r)} for r in item.needs]
                row["approved_by"] = list(item.yes)
        if run is None:
            rows = [d.row for d in self.drills.values()] + rows
        return rows

    def one(self, run: str, n: int) -> dict[str, Any] | None:
        """One action with everything a reviewer needs beside it."""
        found = [d.row for d in self.drills.values() if d.id == run]
        found = found or [a for a in self.actions(5000, run) if a["n"] == n]
        if not found:
            return None
        row = dict(found[0])
        row.update(self.store.one("select task, started_by from runs where id=?", run) or {})
        picture = self.store.one("select width, height, marks from pictures where run=? and n=?", run, n)
        row["picture"] = {**picture, "marks": json.loads(picture["marks"])} if picture else None
        return row

    def lineage(self, run: str | None = None) -> list[dict[str, Any]]:
        """Where the content of every action came from, added up into flows."""
        flows: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
        names = {Stamp.TASK: "User's request", Stamp.SECRET: "Vault", Stamp.WRITTEN: "Model", Stamp.CHOSEN: "Model",
                 Stamp.LINK: "Links", Stamp.SCRIPT: "Page scripts"}  # fmt: skip
        for row in self.actions(5000, run):
            if not row["kind"] or row["run"] in self.drills:
                continue
            sources = {
                (x["source"] or row["site"]) if x["stamp"] in (Stamp.READ, Stamp.SITE) else names[Stamp(x["stamp"])]
                for x in row["body"]["leaves"] if x["value"]
            }  # fmt: skip
            for source in sources or {"Page scripts"}:
                flows[(source, row["kind"], row["site"])]["sent" if row["sent"] else "stopped"] += 1
        return [{"source": s, "kind": k, "site": t, "sent": c["sent"], "stopped": c["stopped"]}
                for (s, k, t), c in flows.items()]  # fmt: skip

    def summary(self) -> dict[str, Any]:
        rows = self.store.all("select ruling, sent, decided_by, count(*) c from actions group by 1, 2, 3")

        def count(want: Callable[[dict[str, Any]], bool]) -> int:
            return sum(r["c"] for r in rows if want(r))

        return {
            "actions": count(lambda r: True), "cleared": count(lambda r: r["ruling"] == "cleared"),
            "approved": count(lambda r: r["decided_by"] == "person" and r["sent"]),
            "stopped": count(lambda r: not r["sent"] and r["decided_by"] != "waiting"),
            "waiting": len([p for p in self.pending.values() if not p.answer.done()]) + len(self.consents)
            + len(self.drills),
            "watched": count(lambda r: r["decided_by"] == "watch" and r["ruling"] != "cleared"),
            "running": (self.store.one("select count(*) c from runs where ended is null") or {"c": 0})["c"],
            "rules_version": self.rules_version, "stops": self.store.all("select * from stops"),
        }  # fmt: skip

    # Evidence

    def evidence(self, run: str) -> dict[str, Any]:
        """One run as a signed file that can be checked without this server."""
        record = self.store.one("select * from runs where id=?", run)
        if record is None:
            raise Refusal("No such run")
        actions = self.store.all("select * from actions where run=? order by n", run)
        versions = {json.loads(a["body"]).get("rules_version") for a in actions} - {None}
        body = {
            "run": {**record, "declaration": json.loads(record["declaration"])},
            "actions": [{**a, "body": json.loads(a["body"])} for a in actions],
            "approvals": self.store.all("select * from approvals where run=? order by at", run),
            "rules": [
                r for r in self.store.all("select * from rules order by version") if r["version"] in versions
            ],
            "exported": datetime.now(UTC).isoformat(),
        }
        public = self._key.public_key().public_bytes_raw()
        return {"body": body, "public_key": base64.b64encode(public).decode(),
                "signature": base64.b64encode(self._key.sign(_canonical(body))).decode()}  # fmt: skip


class Run:
    """One agent at work. Give `review`, `approve` and `record` to its guard."""

    def __init__(
        self, plane: Plane, id: str, agent: Agent, declaration: Declaration, started_by: str, watch: bool = False
    ) -> None:
        self.watch = watch
        self.plane, self.id, self.agent, self.declaration, self.started_by = (
            plane,
            id,
            agent,
            declaration,
            started_by,
        )
        self.manifest = Manifest()
        self._extra = 100_000  # refused reads have no number of their own

    @property
    def guard_options(self) -> dict[str, Any]:
        return {
            "review": self.review,
            "approver": self.approve,
            "on_entry": self.record,
            "manifest": self.manifest,
            "pictures": self.plane.config.pictures != "off",
            "private": self._private,
            "known": lambda: self.plane.known(self.agent.name),
            "sources": self.plane.config.sources,
            "meaning": self.meaning,
            "release": [VERBS[k] for k in self.plane.config.release_after_timeout if k in VERBS],
            "watch": self.watch,
            "approval_timeout": self.plane.config.wait_minutes * 60,
        }

    def _private(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        return any(fnmatch(host, pattern) for pattern in self.plane.config.private_sites)

    def meaning(self, request: Outgoing) -> Verb | None:
        """What a connector says this address does. Without one, its name has to do."""
        found = next((c for c in self.plane.connectors if c.covers(request)), None)
        return VERBS.get(found.kind) if found else None

    def review(self, entry: Entry) -> None:
        plane = self.plane
        entry.rules_version = plane.rules_version
        engine = entry.ruling
        if plane.stopped(self.agent.name):
            entry.findings.append(
                Finding(code="stopped", ruling=Ruling.REFUSED, message="this agent has been stopped")
            )
            entry.ruling = Ruling.REFUSED
        if self.id in plane.halted:
            message = f"{plane.halted[self.id]} stopped this run"
            entry.findings.append(Finding(code="stopped", ruling=Ruling.REFUSED, message=message))
            entry.ruling = Ruling.REFUSED
        action = lift(entry, plane.connectors)
        if action is None:
            return
        entry.action = {**action.model_dump(mode="json"), "engine_ruling": engine.value}
        verdict = plane.rules.judge(self.agent, action, datetime.now(UTC))
        entry.findings += verdict.findings
        entry.shadow = verdict.shadow
        entry.ruling = combine(entry, verdict)
        needs = verdict.needs
        if engine is Ruling.HELD:
            needs = [Requirement(rule="unexplained", role=OPERATOR), *needs]
        if again := self._paid_before(action):
            entry.findings.append(Finding(code="duplicate", ruling=Ruling.HELD, message=again))
            entry.ruling = Ruling.HELD if entry.ruling is Ruling.CLEARED else entry.ruling
            if engine is not Ruling.HELD:
                needs = [Requirement(rule="duplicate", role=OPERATOR), *needs]
        entry.needs = [n.model_dump() for n in needs] if entry.ruling is Ruling.HELD else []

    def _paid_before(self, action: Action) -> str | None:
        days = self.plane.config.duplicate_days
        if action.kind is not Kind.PAYMENT or action.amount is None or not action.counterparty or not days:
            return None
        rows = self.plane.store.all(
            "select at, amount, counterparty from actions where kind='payment' and sent=1 and decided_by!='watch'"
            " and site=? and at>? order by at desc", action.site, time.time() - days * 86400,
        )  # fmt: skip
        for row in rows:
            same = row["amount"] is not None and Decimal(row["amount"]) == action.amount
            if same and compact(row["counterparty"] or "") == compact(action.counterparty):
                when = datetime.fromtimestamp(row["at"]).astimezone()
                return f"the same amount already went to {action.counterparty} on {when:%d %b at %H:%M}"
        return None

    async def approve(self, entry: Entry) -> bool:
        needs = [Requirement.model_validate(n) for n in entry.needs] or [
            Requirement(rule="unexplained", role=OPERATOR)
        ]
        item = _Pending(entry, self.started_by, needs, asyncio.get_running_loop().create_future())
        self.plane.pending[(self.id, entry.id)] = item
        action = entry.action or {}
        kind, site = str(action.get("kind", "request")).replace("_", " "), urlsplit(entry.url).hostname
        self.plane.tell(
            f"{self.agent.name} is waiting for approval: {kind} on {site}.", f"review-{self.id}-{entry.id}"
        )
        self.plane.changed()
        try:
            return await item.answer
        finally:
            del self.plane.pending[(self.id, entry.id)]

    def record(self, entry: Entry) -> None:
        if entry.verb is None and entry.ruling is Ruling.CLEARED:
            return
        if not entry.id:
            self._extra += 1
            entry.id = self._extra
        action = entry.action or {}
        body = entry.model_dump(mode="json")
        for leaf in body["leaves"]:
            if leaf["stamp"] == Stamp.SECRET.value:
                leaf["value"] = "(secret)"
                leaf["quote"] = leaf["passage"] = ""
        body["url"] = body["url"].split("?")[0]
        body["engine_ruling"] = action.get("engine_ruling", entry.ruling.value)
        waiting = entry.ruling is Ruling.HELD and entry.decided_by == "policy" and not entry.watched
        if shot := entry.picture:
            self.plane.store.put("pictures", run=self.id, n=entry.id, jpeg=shot.jpeg, width=shot.width,
                                 height=shot.height, marks=json.dumps(shot.marks))  # fmt: skip
            entry.picture = None
        elif not waiting and self.plane.config.pictures == "until-decided":
            self.plane.store.db.execute("delete from pictures where run=? and n=?", (self.id, entry.id))
        self.plane.store.put(
            "actions", run=self.id, n=entry.id, at=entry.at, agent=self.agent.name, kind=action.get("kind"),
            site=action.get("site"), counterparty=action.get("counterparty"), amount=action.get("amount"),
            currency=action.get("currency"), ruling=entry.ruling.value, sent=int(entry.sent),
            decided_by="waiting" if waiting else "watch" if entry.watched else entry.decided_by, body=json.dumps(body, ensure_ascii=False),
        )  # fmt: skip
        if not waiting:
            _trace(self, entry, action)
        self.plane.changed()

    def finish(self, status: str = "finished") -> None:
        self.plane._status(self.id, status, ended=True)


def _trace(run: Run, entry: Entry, action: dict[str, Any]) -> None:
    """Emit an OpenTelemetry span when the API is installed. The host program decides where it goes."""
    try:
        from opentelemetry import trace
    except ImportError:
        return
    span = trace.get_tracer("customshouse").start_span(f"browser {action.get('kind', 'request')}")
    values = {"agent": run.agent.name, "run": run.id, "site": action.get("site"), "ruling": entry.ruling.value,
              "sent": entry.sent, "decided_by": entry.decided_by, "amount": action.get("amount"),
              "currency": action.get("currency"), "rules_version": entry.rules_version}  # fmt: skip
    for key, value in values.items():
        if value is not None:
            span.set_attribute(f"customshouse.{key}", value)
    span.end()


def _canonical(body: Any) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def check_evidence(bundle: dict[str, Any], expected_key: str | None = None) -> tuple[bool, str]:
    """A valid signature proves the file is whole. Only a key you already trust proves who signed it."""
    try:
        key = base64.b64decode(bundle["public_key"])
        Ed25519PublicKey.from_public_bytes(key).verify(
            base64.b64decode(bundle["signature"]), _canonical(bundle["body"])
        )
    except (InvalidSignature, KeyError, ValueError, TypeError):
        return False, "the signature does not match the contents"
    if expected_key is None:
        return True, f"intact, signed by {bundle['public_key']} (compare this with the key you expect)"
    return (True, "intact, and signed by the expected key") if bundle["public_key"] == expected_key else (
        False, "intact, but signed by a different key")  # fmt: skip


def _load_key(path: Path | None) -> Ed25519PrivateKey:
    if path and path.exists():
        return Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    key = Ed25519PrivateKey.generate()
    if path:
        path.touch(mode=0o600)
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
            )
        )
    return key
