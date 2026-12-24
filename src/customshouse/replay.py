"""Record a run once, then repeat it with no model at all.

A healed selector could press anything, so replays usually trade safety for convenience. Here a replay
runs under a declaration drafted afresh from the user's new values, and each write must also have the
same shape on the wire as the one recorded. A site that starts asking for more stops the run.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel

from .agent.hands import Hands, Step
from .declare import draft
from .manifest import Manifest
from .models import Declaration, Entry, origin_of


class Shape(BaseModel):
    """What one write looked like, without its values."""

    method: str
    origin: str
    path: str
    fields: list[str]

    @classmethod
    def of(cls, entry: Entry) -> Shape:
        parts = urlsplit(entry.url)
        return cls(
            method=entry.method,
            origin=origin_of(entry.url),
            path=re.sub(r"/(?:\d+|[0-9a-f-]{16,})(?=/|$)", "/*", parts.path),
            fields=sorted({re.sub(r"\[\d+\]", "[]", leaf.path) for leaf in entry.leaves}),
        )


class Recording(BaseModel):
    version: int = 1
    template: str  # the task, with {placeholders}
    params: dict[str, str]
    start: str
    declaration: Declaration
    steps: list[Step]
    shapes: list[Shape]

    @classmethod
    def capture(cls, template: str, params: dict[str, str], start: str, hands: Hands) -> Recording:
        steps = [step.model_copy(update={"value": _lift(step.value, params)}) for step in _settled(hands.steps)]
        return cls(
            template=template,
            params=params,
            start=start,
            declaration=hands.guard.declaration,
            steps=steps,
            shapes=shapes(hands.guard.manifest),
        )

    def save(self, path: Path) -> None:
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> Recording:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))

    def declare(self, params: dict[str, str]) -> Declaration:
        """The new values join the task as the user's words. Everything else stays as first approved."""
        unknown = set(params) - set(self.params)
        if unknown:
            raise ValueError(f"unknown parameters: {', '.join(sorted(unknown))}")
        values = self.params | params
        fresh = draft(fill(self.template, values), self.start)
        kept = self.declaration.model_copy(deep=True)
        kept.task, kept.start = fresh.task, fresh.start
        for permit in kept.permits:
            match = next((p for p in fresh.permits if p.verb is permit.verb), None)
            if match and match.max_amount is not None:
                permit.max_amount = match.max_amount
        return kept


def _settled(steps: list[Step]) -> list[Step]:
    """Drop second thoughts: if a field was filled three times before a click, only the last one counts."""
    out: list[Step] = []
    for step in steps:
        if step.action in {"fill", "select", "check"}:
            for i in range(len(out) - 1, -1, -1):
                if out[i].action in {"click", "goto"}:
                    break
                if out[i].target == step.target:
                    del out[i]
                    break
        out.append(step)
    return out


def shapes(manifest: Manifest) -> list[Shape]:
    return [Shape.of(e) for e in manifest.entries if e.sent and e.consequential]


def fill(template: str, params: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: params.get(m.group(1), m.group(0)), template)


def _lift(value: str, params: dict[str, str]) -> str:
    for name, actual in sorted(params.items(), key=lambda p: -len(p[1])):
        if value == actual or (len(actual) >= 3 and actual in value):
            value = value.replace(actual, f"{{{name}}}")
    return value


class Drift(RuntimeError):
    """The site no longer behaves the way it did when the run was recorded."""


async def replay(recording: Recording, params: dict[str, str], hands: Hands) -> int:
    """Run the recorded steps. Returns the number of writes sent."""
    values = recording.params | params
    expected = list(recording.shapes)

    def check(entry: Entry) -> str | None:
        shape = Shape.of(entry)
        if expected and shape == expected[0]:
            expected.pop(0)
            return None
        want = expected[0] if expected else None
        if want and (want.method, want.origin, want.path) == (shape.method, shape.origin, shape.path):
            new = sorted(set(shape.fields) - set(want.fields))
            gone = sorted(set(want.fields) - set(shape.fields))
            return (
                "the form changed since it was recorded"
                + (f", new: {', '.join(new)}" if new else "")
                + (f", missing: {', '.join(gone)}" if gone else "")
            )
        return f"{shape.method} {shape.path} was not part of the recording"

    hands.guard.contract = check
    sent = len(shapes(hands.guard.manifest))
    await hands.page.goto(recording.start, wait_until="domcontentloaded")
    for step in recording.steps:
        result = await hands.perform(step.model_copy(update={"value": fill(step.value, values)}))
        if result.startswith(("Not", "That did not work")) or "Not sent:" in result:
            raise Drift(result)
    if expected:
        raise Drift(f"{expected[0].method} {expected[0].path} never happened")
    return len(shapes(hands.guard.manifest)) - sent
