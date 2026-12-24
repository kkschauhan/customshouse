"""Rule on a made-up request, with no browser. The website runs this in the visitor's own."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from .declare import draft
from .models import Outgoing
from .plane.actions import lift
from .policy import judge
from .provenance import Control, Evidence


def rule(
    task: str, url: str, page: str, fields: list[dict[str, str]], also: dict[str, str] | None = None
) -> dict[str, Any]:
    """`fields` are what the form holds. `by` says who filled each in: "agent" or "site"."""
    origin = "/".join(url.split("/")[:3])
    declaration = draft(task, origin, list(also or {}))
    controls = [
        Control(f["name"], f["value"], origin, touched=f.get("by", "agent") == "agent", kind="text")
        for f in fields
    ]
    evidence = Evidence(
        task, controls, {**(also or {}), origin: page}, page=origin, headings=[page.split("\n")[0]]
    )
    request = Outgoing(
        method="POST", url=url, body=urlencode([(f["name"], f["value"]) for f in fields]).encode(),
        content_type="application/x-www-form-urlencoded",
    )  # fmt: skip
    entry = judge(request, declaration, evidence)
    action = lift(entry)
    return {
        "ruling": entry.ruling.value, "site": origin, "task": task,
        "may": [{"verb": p.verb.value, "max": str(p.max_amount) if p.max_amount is not None else None}
                for p in declaration.permits],
        "leaves": [leaf.model_dump(mode="json") for leaf in entry.leaves],
        "findings": [f.model_dump(mode="json") for f in entry.findings],
        "action": action.model_dump(mode="json") if action else None,
    }  # fmt: skip
