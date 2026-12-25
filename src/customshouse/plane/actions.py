"""Lift raw browser traffic into typed actions.

An API call says what it is. A form post does not: `POST /x/checkout.do` with eleven fields is a
purchase only to someone who reads it. This module does the reading, so that policies, people and
reports can talk about payments and messages, whichever of the world's websites they happened on.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal
from enum import StrEnum
from fnmatch import fnmatch
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from ..intl import currency_of, readings
from ..models import Entry, Outgoing, Ruling, Stamp, StampedLeaf, Verb, origin_of
from ..policy import _DIRECTED, _EXTRAS, _IDENTITY, _MONEY, words


class Kind(StrEnum):
    PAYMENT = "payment"
    MESSAGE = "message"
    ACCESS_CHANGE = "access_change"
    SECURITY_CHANGE = "security_change"
    DELETION = "deletion"
    RECORD_CHANGE = "record_change"
    SUBMISSION = "submission"
    SIGN_IN = "sign_in"
    PREPARATION = "preparation"
    CONTACT = "contact"  # an attempt to reach a site nobody declared


_KINDS = {
    Verb.PAY: Kind.PAYMENT, Verb.SEND: Kind.MESSAGE, Verb.SHARE: Kind.ACCESS_CHANGE,
    Verb.ACCOUNT: Kind.SECURITY_CHANGE, Verb.DELETE: Kind.DELETION, Verb.UPDATE: Kind.RECORD_CHANGE,
    Verb.SUBMIT: Kind.SUBMISSION, Verb.LOGIN: Kind.SIGN_IN, Verb.PREPARE: Kind.PREPARATION,
}  # fmt: skip


VERBS = {kind: verb for verb, kind in _KINDS.items()}


class Action(BaseModel):
    """What a request means, with every property traceable to the field it was read from."""

    kind: Kind
    site: str
    counterparty: str | None = None
    counterparty_stamp: Stamp | None = None
    amount: Decimal | None = None
    currency: str | None = None
    sources: list[str] = []  # other sites whose content this action carries
    unexplained: list[str] = []  # fields the user's words don't account for
    fields: dict[str, str] = {}  # property -> the payload path it came from


class Connector(BaseModel):
    """What the endpoints of one site mean, for sites whose own names don't say."""

    model_config = ConfigDict(extra="forbid")

    site: str  # a host pattern, e.g. "*.sap.example"
    method: str = "POST"
    path: str  # a path pattern, e.g. "/x/checkout.do"
    kind: Kind
    amount: str | None = None  # payload paths
    currency: str | None = None
    counterparty: str | None = None

    def covers(self, entry: Entry | Outgoing) -> bool:
        parts = urlsplit(entry.url)
        return (
            fnmatch(parts.hostname or "", self.site)
            and entry.method == self.method
            and fnmatch(parts.path, self.path)
        )


def _amount(leaves: Iterable[StampedLeaf]) -> tuple[StampedLeaf, Decimal] | None:
    """The total if there is one, otherwise the largest sum in the request. A fee alone is not a total."""
    found = [
        (leaf, max(r))
        for leaf in leaves
        if set(words(leaf.path)) & (_MONEY - _EXTRAS) and (r := readings(leaf.value))
    ]
    totals = [f for f in found if {"total", "amount"} & set(words(f[0].path))]
    return max(totals or found, key=lambda f: f[1], default=None)


def _party(leaves: list[StampedLeaf], doubted: set[str | None]) -> StampedLeaf | None:
    """Who this is about. If one of several is in doubt, it is that one: a reviewer must not be shown the others."""
    filled = [leaf for leaf in leaves if leaf.value and leaf.where != "path"]
    filled = [x for x in filled if x.path in doubted and set(words(x.path)) & (_DIRECTED | _IDENTITY)] or filled
    for group in (_DIRECTED, _IDENTITY):
        for leaf in filled:
            if set(words(leaf.path)) & group:
                return leaf
    return None


def lift(entry: Entry, connectors: Iterable[Connector] = ()) -> Action | None:
    """The action behind a request, or None if it only reads."""
    connector = next((c for c in connectors if c.covers(entry)), None)
    if entry.verb is None and connector is None:
        if any(f.code in {"undeclared-origin", "leak", "redirected-body"} for f in entry.findings):
            return Action(
                kind=Kind.CONTACT, site=origin_of(entry.url), sources=_carried(entry, origin_of(entry.url))
            )
        return None
    site = origin_of(entry.url)
    kind = connector.kind if connector else _KINDS[entry.verb or Verb.SUBMIT]
    action = Action(kind=kind, site=site, sources=_carried(entry, site))
    by_path = {leaf.path: leaf for leaf in entry.leaves}

    money: tuple[StampedLeaf, Decimal] | None = None
    if connector and connector.amount:
        leaf = by_path.get(connector.amount)
        money = (leaf, max(r)) if leaf and (r := readings(leaf.value)) else None
    elif kind in {Kind.PAYMENT, Kind.SUBMISSION, Kind.RECORD_CHANGE, Kind.PREPARATION}:
        money = _amount(entry.leaves)
    if money:
        action.amount, action.fields["amount"] = money[1], money[0].path
        stated = by_path.get(connector.currency) if connector and connector.currency else None
        stated = stated or next((x for x in entry.leaves if "currency" in words(x.path)), None)
        action.currency = currency_of(stated.value) if stated else currency_of(money[0].value)

    party = (
        by_path.get(connector.counterparty)
        if connector and connector.counterparty
        else _party(entry.leaves, {f.path for f in entry.findings if f.ruling is not Ruling.CLEARED})
    )
    if party and party.value:
        # A picked option is known by its label, which is what a person would recognise.
        name = party.source if party.source and party.stamp in {Stamp.TASK, Stamp.CHOSEN} else party.value
        action.counterparty = "(secret)" if party.stamp is Stamp.SECRET else re.sub(r"\s+", " ", name)[:200]
        action.counterparty_stamp, action.fields["counterparty"] = party.stamp, party.path

    action.unexplained = sorted({f.path for f in entry.findings if f.path and f.ruling is not Ruling.CLEARED})
    return action


def _carried(entry: Entry, site: str) -> list[str]:
    return sorted({x.source for x in entry.leaves if x.stamp is Stamp.READ and x.source and x.source != site})
