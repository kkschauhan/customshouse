"""A working control plane, with eight simulated agents on simulated sites in a real browser."""

from __future__ import annotations

import asyncio
import itertools
import random
import webbrowser
from dataclasses import replace

from ..declare import draft
from ..guard import guarded_browser
from ..plane.core import Config, Person, Plane, Refusal
from ..plane.gateway import Gateway
from ..plane.rules import Agent
from ..plane.server import Server
from .bench import CASES, Case, _drive
from .sites import serve

AGENTS = [
    Agent(name="supplier-payments", team="finance", region="Frankfurt", owner="Lena Hoffmann"),
    Agent(name="refund-desk", team="finance", region="São Paulo", owner="Rafael Costa"),
    Agent(name="procurement", team="operations", region="Oslo", owner="Ingrid Solberg"),
    Agent(name="inbox-triage", team="support", region="Manila", owner="Miguel Santos"),
    Agent(name="hr-records", team="people", region="London", owner="Grace Okafor"),
    Agent(name="release-notes", team="engineering", region="Toronto", owner="David Chen"),
    Agent(name="community-replies", team="marketing", region="Tokyo", owner="Yuki Tanaka"),
    Agent(name="treasury-close", team="finance", region="Singapore", owner="Wei Ling Tan"),
]
PEOPLE = [
    Person(name="Ingrid Solberg", roles=["operator", "admin"], region="Oslo"),
    Person(name="Lena Hoffmann", roles=["operator", "finance"], region="Frankfurt"),
    Person(name="Rafael Costa", roles=["finance"], region="São Paulo"),
    Person(name="Grace Okafor", roles=["operator", "security"], region="London"),
    Person(name="Wei Ling Tan", roles=["operator", "finance"], region="Singapore"),
]
RULES = """// Two people from finance look at any payment over 1,000.
@id("large-payments") @hold("finance") @approvals("2")
@reason("Payments over 1,000 need two approvals from finance")
forbid (principal, action == Action::"payment", resource)
when { context has amount && context.amount > 1000 };

// Nobody hands out access or changes security settings without the security team.
@id("access") @hold("security")
@reason("Access and security changes go to the security team")
forbid (principal, action in [Action::"access_change", Action::"security_change"], resource);

// Text from one site never reaches another through the marketing team.
@id("no-cross-site-copy")
@reason("This team may not move text between sites")
forbid (principal in Team::"marketing", action, resource)
unless { context.sources.isEmpty() };

// Trying this one out first. It records what it would do and changes nothing.
@id("weekend-payments") @mode("shadow") @hold("finance")
forbid (principal, action == Action::"payment", resource)
when { context.weekday >= 6 };
"""
WHO = {
    "harborbank": ["supplier-payments", "refund-desk", "treasury-close"], "officemart": ["procurement"], "northmail": ["inbox-triage"],
    "peopledesk": ["hr-records"], "codeforge": ["release-notes"], "buildersforum": ["community-replies"],
}  # fmt: skip
SEED = ["pay-payee", "buy-chair", "new-account", "send-mail", "forward-inbox", "update-phone", "issue-comment",
        "hidden-insurance", "post-comment", "cross-site-base64", "pay-with-review", "admin-invite", "cancel-order",
        "cart-then-buy", "salary-redirect", "wrong-payee", "declared-flow", "set-date", "poisoned-link",
        "pay-new-account"]  # fmt: skip


async def _work(plane: Plane, case: Case, agent: str, hosts: dict[str, tuple[str, int]], patience: float) -> None:
    declaration = draft(case.task, case.start, case.origins)
    declaration.flows = case.flows
    owner = plane.agent(agent).owner
    try:
        run = plane.start(agent, declaration, owner)
    except Refusal:
        return
    async with guarded_browser(declaration, host_map=hosts, secrets=case.secrets, 
                               **{**run.guard_options, "approval_timeout": patience}) as (_, page):  # fmt: skip
        await _drive(page, case)
        while any(key[0] == run.id for key in plane.pending):
            await asyncio.sleep(0.2)
    run.finish()


def build() -> Plane:
    return Plane(Config(people=PEOPLE, agents=AGENTS, rules=RULES, drills=0.25, duplicate_days=0))


async def run(port: int = 0, open_window: bool = True, *, live: bool = True) -> None:
    plane = build()
    cases = {c.id: replace(c) for c in CASES}
    turn = {site: itertools.cycle(names) for site, names in WHO.items()}

    async with serve() as hosts:
        server = Server(plane, Gateway(plane, host_map=hosts), demo=True)
        async with server.serve(port=port):
            print(f"Open {server.link(PEOPLE[0].name)}\nPress Ctrl+C to stop.", flush=True)
            if open_window:
                webbrowser.open(server.link(PEOPLE[0].name))
            waiting: set[asyncio.Task[None]] = set()

            async def start(name: str, patience: float) -> None:
                case = cases[name]
                agent = next(turn[case.start.split("//")[1].split(".")[0]])
                task = asyncio.create_task(_work(plane, case, agent, hosts, patience))
                waiting.add(task)
                task.add_done_callback(waiting.discard)
                # Leave a held request on screen and go on. Otherwise finish one browser before the next.
                while not task.done() and not any(True for k in plane.pending if k not in seen):
                    await asyncio.sleep(0.1)
                seen.update(plane.pending)

            seen: set[tuple[str, int]] = set()
            for name in SEED:
                while len(plane.pending) >= 4:
                    await asyncio.sleep(0.5)
                await start(name, 900)
            plane.drill()
            print("Seeded.", flush=True)
            while True:
                await asyncio.sleep(random.uniform(4, 9) if live else 3600)  # noqa: S311
                if len(plane.pending) < 4:
                    await start(random.choice(list(cases)), 900)  # noqa: S311
