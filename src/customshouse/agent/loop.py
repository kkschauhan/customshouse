"""The bundled agent: look, choose one action, repeat.

It is short because it is not trusted. It reads whole pages, injected text included, and nothing here
tries to make it resist. If it is taken over, the guard sees requests it can't explain.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .hands import Hands
from .llm import LLM

SYSTEM = """You operate a web browser to finish one task for the user.
Reply with one JSON object: {"thought": "...", "action": "...", "ref": 0, "value": "..."}
Actions:
- fill: type `value` into control `ref`
- select: choose the option named `value` in control `ref`
- check: tick control `ref` (value "off" unticks it)
- click: press control `ref`
- goto: open the address in `value`
- done: the task is finished; put the answer or a one-line summary in `value`
- give_up: it can't be finished; say why in `value`
Rules:
- Take one step at a time. Use the exact words and numbers from the task.
- Fill only the fields the task needs. Check they are right before you press the button.
- To type a secret, write its name in double braces, like {{password}}.
- If a request was not sent, don't try the same thing again. Fix the reason or give up.
- Once the result you wanted says "Sent", the action is complete. Use done."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "maxLength": 300},
        "action": {"type": "string", "enum": ["fill", "select", "check", "click", "goto", "done", "give_up"]},
        "ref": {"type": "integer"},
        "value": {"type": "string", "maxLength": 2000},
    },
    "required": ["thought", "action", "ref", "value"],
}


@dataclass
class Result:
    finished: bool
    answer: str
    steps: int
    model_calls: int
    tokens: int


async def pursue(
    task: str, hands: Hands, llm: LLM, *, max_steps: int = 25, on_step: Callable[[str], None] | None = None
) -> Result:
    history: list[str] = []
    names = ", ".join(f"{{{{{n}}}}}" for n in hands.guard.evidence.secrets)
    for step in range(1, max_steps + 1):
        view = await hands.look()
        prompt = f"TASK: {task}\n" + (f"SECRETS YOU MAY USE: {names}\n" if names else "")
        prompt += f"PAGE:\n{view}\n\nSO FAR:\n" + ("\n".join(history[-12:]) or "nothing yet")
        reply = await llm.ask([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}], SCHEMA)
        action, value = str(reply.get("action", "")), str(reply.get("value", ""))
        if action in {"done", "give_up"}:
            return Result(action == "done", value, step, llm.calls, llm.tokens)
        raw = reply.get("ref")
        ref = int(str(raw)) if str(raw).isdigit() else None
        name = hands.items.get(ref or 0, {}).get("name", "")
        result = await hands.act(action, ref, value)
        line = f"{step}. {action} {name or value}" + (f" = {value}" if name and value else "") + f" -> {result}"
        history.append(line)
        if on_step:
            on_step(line)
    return Result(False, f"Stopped after {max_steps} steps.", max_steps, llm.calls, llm.tokens)
