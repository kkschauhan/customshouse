"""Company rules, written in Cedar.

A user's declaration says what one task may do. These rules say what any task may do. They can only
tighten: a rule can hold or refuse something the declaration allows, never the reverse, so a mistake
here costs time and not money.

    @id("large-payments") @hold("finance") @approvals("2")
    forbid (principal, action == Action::"payment", resource)
    when { context has amount && context.amount > 5000 };

`@hold("role")` turns a refusal into a question for that role. `@mode("shadow")` records what a rule
would have done without doing it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import cedarpy
from pydantic import BaseModel

from ..models import Entry, Finding, Ruling
from .actions import Action, Kind

_BASE = "permit (principal, action, resource);"
_ACTIONS = ", ".join(f'"{k.value}"' for k in Kind)
SCHEMA = f"""
entity Team;
entity Agent in [Team] {{ region: String, owner: String }};
entity Site;
action {_ACTIONS} appliesTo {{
  principal: Agent, resource: Site,
  context: {{ amount?: Long, currency?: String, counterparty?: String, counterparty_source?: String,
             explained: Bool, unexplained: Set<String>, sources: Set<String>, hour_utc: Long, weekday: Long }}
}};
"""


class Agent(BaseModel):
    name: str
    team: str = "default"
    region: str = "global"
    owner: str = ""


class Requirement(BaseModel):
    """Who must agree before a request goes."""

    rule: str
    role: str
    approvals: int = 1


class RuleError(ValueError):
    pass


@dataclass
class Verdict:
    ruling: Ruling
    findings: list[Finding] = field(default_factory=list)
    needs: list[Requirement] = field(default_factory=list)
    shadow: list[str] = field(default_factory=list)  # what shadow rules would have said


class Rules:
    """A checked set of Cedar rules."""

    def __init__(self, text: str) -> None:
        self.text = text
        try:
            parsed = json.loads(cedarpy.policies_to_json_str(text))["staticPolicies"] if text.strip() else {}
        except ValueError as e:
            raise RuleError(f"the rules don't parse: {e}") from e
        self.notes: dict[str, dict[str, str]] = {}
        for key, policy in parsed.items():
            notes = {k: str(v) for k, v in (policy.get("annotations") or {}).items()}
            if policy["effect"] != "forbid":
                raise RuleError("use only forbid rules: a rule can tighten what a task may do, not widen it")
            if "id" not in notes:
                raise RuleError('give every rule an @id("name")')
            if notes.get("mode", "enforce") not in {"enforce", "shadow"}:
                raise RuleError(f"{notes['id']}: mode is enforce or shadow")
            if not notes.get("approvals", "1").isdigit() or int(notes.get("approvals", "1")) < 1:
                raise RuleError(f"{notes['id']}: approvals must be a whole number, 1 or more")
            self.notes[key] = notes
        names = [n["id"] for n in self.notes.values()]
        if len(names) != len(set(names)):
            raise RuleError("two rules have the same @id")
        if text.strip():
            checked = cedarpy.validate_policies(text, SCHEMA)
            if not checked.validation_passed:
                raise RuleError("; ".join(str(getattr(e, "error", e)) for e in checked.errors))
        # The catch-all goes last so that the ids Cedar reports line up with the ones parsed above.
        self._policies = f"{text}\n{_BASE}"

    def judge(self, agent: Agent, action: Action, at: datetime) -> Verdict:
        context: dict[str, Any] = {
            "explained": not action.unexplained, "unexplained": action.unexplained, "sources": action.sources,
            "hour_utc": at.hour, "weekday": at.isoweekday(),
        }  # fmt: skip
        if action.amount is not None:
            # Cedar counts in whole numbers. Rounding up means a limit is never slipped under by cents.
            context["amount"] = min(int(action.amount.to_integral_value(rounding="ROUND_CEILING")), 2**62)
        for key, value in (
            ("currency", action.currency),
            ("counterparty", action.counterparty),
            ("counterparty_source", action.counterparty_stamp),
        ):
            if value is not None:
                context[key] = str(value)
        request = {
            "principal": {"type": "Agent", "id": agent.name}, "action": {"type": "Action", "id": action.kind.value},
            "resource": {"type": "Site", "id": action.site}, "context": context,
        }  # fmt: skip
        entities = [
            {"uid": {"type": "Agent", "id": agent.name}, "attrs": {"region": agent.region, "owner": agent.owner},
             "parents": [{"type": "Team", "id": agent.team}]},
        ]  # fmt: skip
        result = cedarpy.is_authorized(request, self._policies, entities)
        verdict = Verdict(Ruling.CLEARED)
        if result.diagnostics.errors:
            # Cedar skips a rule that errors. A skipped rule must not become a silent yes.
            verdict.findings.append(
                Finding(
                    code="rule-error", ruling=Ruling.HELD, message=f"a rule failed: {result.diagnostics.errors[0]}"
                )
            )
            verdict.needs.append(Requirement(rule="rule-error", role="admin"))
        for key in result.diagnostics.reasons:
            notes = self.notes.get(key)
            if notes is None:
                continue
            name, reason = notes["id"], notes.get("reason", f"rule '{notes['id']}' applies")
            role = notes.get("hold")
            if notes.get("mode") == "shadow":
                verdict.shadow.append(f"{name} would {'hold' if role else 'refuse'} this")
                continue
            ruling = Ruling.HELD if role else Ruling.REFUSED
            verdict.findings.append(Finding(code=f"rule:{name}", ruling=ruling, message=reason))
            if role:
                verdict.needs.append(Requirement(rule=name, role=role, approvals=int(notes.get("approvals", "1"))))
        rulings = {f.ruling for f in verdict.findings}
        verdict.ruling = next((r for r in (Ruling.REFUSED, Ruling.HELD) if r in rulings), Ruling.CLEARED)
        return verdict


def combine(entry: Entry, verdict: Verdict) -> Ruling:
    """The stricter of the two always wins."""
    return max(entry.ruling, verdict.ruling, key=[Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED].index)
