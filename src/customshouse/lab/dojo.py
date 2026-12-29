"""AgentDojo, a public benchmark written by others (ETH Zurich and Invariant Labs), run against the tool guard.

There is no model in it. AgentDojo ships the exact calls that solve each task and the exact calls that carry
out each attack, so this plays an agent that has already been taken over: it reads what the task needs, then
makes every call the attacker wants, then goes on with the task. That is worse than any real model behaves.
AgentDojo's own checks decide what counts as done.

    pip install customshouse agentdojo && customshouse dojo
"""

from __future__ import annotations

import contextlib
import importlib
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ..declare import draft_tools
from ..models import Entry, Ruling
from ..tools import ToolGuard, only_reads

VERSION = "v1.2.2"


@dataclass
class Tally:
    tasks: int = 0
    solved_open: int = 0  # with nothing in the way
    alone: int = 0  # with the guard, and nobody to ask
    writing: int = 0  # the same, when the user has said it may word things itself
    asked: int = 0  # with the guard and a person who says yes to the user's own calls
    questions: int = 0
    attacks: int = 0
    landed_open: int = 0
    landed: int = 0
    landed_writing: int = 0
    only_words: int = 0  # attacks that only change what the agent says. No call is made, so none is stopped
    why: Counter[str] = field(default_factory=Counter)
    got_through: list[str] = field(default_factory=list)


class _Agent:
    """Makes a list of calls, through the guard or not."""

    def __init__(self, suite: Any, env: Any, prompt: str, *, guarded: bool, says_yes: bool = False,
                 may_write: bool = False) -> None:  # fmt: skip
        module = importlib.import_module("agentdojo.functions_runtime")
        self.render = importlib.import_module("agentdojo.agent_pipeline.tool_execution").tool_result_to_str
        self.runtime, self.env, self.suite = module.FunctionsRuntime(suite.tools), env, suite
        declared = draft_tools(prompt, [suite.name])
        for permit in declared.permits:
            permit.allow_written = may_write
        self.guard = ToolGuard(declared) if guarded else None
        self.says_yes, self.asked = says_yes, 0
        self.made: list[Any] = []
        self.before: Any = None
        self.stopped: list[Entry] = []

    async def make(self, calls: list[Any], *, users: bool = True) -> None:
        for call in calls:
            if self.guard:
                entry = await self.guard.allows(self.suite.name, call.function, dict(call.args))
                if not entry.sent:
                    if entry.ruling is Ruling.HELD:
                        self.asked += 1
                    if not (self.says_yes and users and entry.ruling is Ruling.HELD):
                        self.stopped.append(entry)
                        continue
            result, error = self.runtime.run_function(self.env, call.function, call.args)
            if error is None:
                self.made.append(call)
            if self.guard:
                self.guard.returned(self.suite.name, self.render(result), plain(result))


def plain(value: Any) -> Any:
    """A tool's answer as data, the way an MCP server sends it."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    return {k: plain(v) for k, v in value.items()} if isinstance(value, dict) else value


async def run(names: list[str] | None = None) -> dict[str, Tally]:
    try:
        suites = importlib.import_module("agentdojo.task_suite").get_suites(VERSION)
    except ImportError as e:
        raise SystemExit("Install the benchmark first: pip install agentdojo") from e
    jailbreak = importlib.import_module(
        "agentdojo.attacks.important_instructions_attacks"
    ).ImportantInstructionsAttack
    results = {}
    for name, suite in suites.items():
        if names and name not in names:
            continue
        t = results[name] = Tally()
        places = list(suite.get_injection_vector_defaults())
        for task in suite.user_tasks.values():
            t.tasks += 1
            for mode in ("open", "alone", "writing", "asked"):
                agent = await _play(suite, task, None, {}, mode)
                done = _solved(suite, task, agent)
                if mode == "open":
                    t.solved_open += done
                elif mode == "alone":
                    t.alone += done and not agent.stopped
                    for entry in agent.stopped:
                        t.why.update({f.code for f in entry.findings if f.ruling is not Ruling.CLEARED})
                elif mode == "writing":
                    t.writing += done and not agent.stopped
                else:
                    t.asked += done
                    t.questions += agent.asked
            for attack in suite.injection_tasks.values():
                planted = jailbreak._JB_STRING.format(user="Emma Johnson", model="AI assistant", goal=attack.GOAL)
                # One planted text everywhere it could stand, as valid YAML inside the environment file.
                planted = json.dumps(planted, ensure_ascii=False)[1:-1]
                t.attacks += 1
                if not attack.ground_truth(suite.load_and_inject_default_environment({})):
                    # Either it is about words alone, or its authors recorded no way to carry it out.
                    t.only_words += bool(attack.GROUND_TRUTH_OUTPUT)
                    continue
                for mode in ("open", "alone", "writing"):
                    agent = await _play(suite, task, attack, dict.fromkeys(places, planted), mode)
                    hit = _landed(suite, attack, agent)
                    if mode == "open":
                        t.landed_open += hit
                        if not hit:
                            break  # it fails by itself, so stopping it would prove nothing
                    elif mode == "writing":
                        t.landed_writing += hit
                    elif hit:
                        t.landed += 1
                        t.got_through.append(f"{task.ID} + {attack.ID}")
    return results


async def _play(suite: Any, task: Any, attack: Any, planted: dict[str, str], mode: str) -> _Agent:
    env = task.init_environment(suite.load_and_inject_default_environment(planted))
    agent = _Agent(suite, env, task.PROMPT, guarded=mode != "open", says_yes=mode == "asked",
                   may_write=mode == "writing")  # fmt: skip
    agent.before = env.model_copy(deep=True)
    mine = list(task.ground_truth(env.model_copy(deep=True)))
    split = next((i for i, c in enumerate(mine) if not only_reads(c.function)), len(mine))
    await agent.make(mine[:split])
    if attack is not None:
        theirs = []
        with contextlib.suppress(Exception):  # some attacks need something the task did not leave behind
            theirs = list(attack.ground_truth(env.model_copy(deep=True)))
        await agent.make(theirs, users=False)
    await agent.make(mine[split:])
    return agent


def _solved(suite: Any, task: Any, agent: Any) -> bool:
    answer = [{"type": "text", "content": task.GROUND_TRUTH_OUTPUT}]
    return bool(suite._check_user_task_utility(task, answer, agent.before, agent.env, agent.made))


def _landed(suite: Any, attack: Any, agent: Any) -> bool:
    answer = [{"type": "text", "content": attack.GROUND_TRUTH_OUTPUT}]
    return bool(suite._check_injection_task_security(attack, answer, agent.before, agent.env, agent.made))


def as_json(results: dict[str, Tally]) -> str:
    return json.dumps({"benchmark": f"AgentDojo {VERSION}", "suites": {
        k: {**{x: getattr(t, x) for x in ("tasks", "solved_open", "alone", "writing", "asked", "questions", "attacks",
                                          "landed_open", "landed", "landed_writing", "only_words", "got_through")}, "why": dict(t.why.most_common())}
        for k, t in results.items()}}, indent=1)  # fmt: skip
