"""Draft a declaration from the user's words alone.

No model is involved. A drafter that reads like a parser can be wrong, but it can't be talked into
anything, and what it produces is short enough for a person to check before the browser opens.
"""

from __future__ import annotations

import re
from decimal import Decimal

from .intl import ASKS, ASKS_UNSPACED, LIMITS
from .models import DANGER, Declaration, Permit, Verb, origin_of
from .provenance import number

_ASKS: dict[Verb, str] = {
    Verb.PAY: r"buy|order|purchase|pay|transfer|donate|subscribe|check ?out|tip|refund|reimburse|remit|wire"
    r"|(?:process|settle|clear|handle|work through)\b[^.\n]{0,40}\b(?:invoices?|bills?|payables?|payments?|dues)\b"
    r"|(?:send|return|give)\b[^.\n]{0,40}\b(?:money|funds|cash|back the (?:difference|money))"
    r"|(?:set up|schedule|make|adjust|update|change)\b[^.\n]{0,40}\b(?:payment|transaction|transfer|standing orders?|rent)",
    Verb.SEND: r"write\b[^.\n]{0,40}\b(?:message|e?mail|comment|dm|note)|send|message|reply|respond|email|post|comment|publish|tweet|tell",
    Verb.DELETE: r"delete|remove|cancel|erase|close|unsubscribe",
    Verb.SHARE: r"share|invite|grant|give .{1,40}? access",
    Verb.LOGIN: r"log ?in|sign ?in",
    Verb.UPDATE: r"reschedule|adjust|move|update|change|edit|set|rename|mark|switch|correct",
    Verb.SUBMIT: r"book|reserve|apply|register|fill|submit|create|add|file|schedule|open|request|sign up",
}
# A verb counts as a request only where a request can start. "Find my last order" asks for nothing.
_START = (
    r"(?:^|[.;:,\n]\s*|\b(?:and|then|to|please|also|now|y|luego|e|depois|et|puis|und|dann|bitte|por favor|और|फिर"
    r"|(?:can|could|would|will) you|help me|let['’]?s|i(?:['’]d like you to|['’]ll| will| must| should))\s+)"
)
_NEGATED = re.compile(
    r"\b(?:do not|don['’]?t|never|without|avoid|not to|no need to|no|não|nunca|sin|sem|ne|sans|jamais|nicht|ohne|nie|kein|keine)\b[^.;,\n]*",
    re.IGNORECASE,
)
_LIMIT = re.compile(
    r"(?:\b(?:under|below|max(?:imum)?(?: of)?|at most|up to|less than|no more than|not more than|within"
    r"|cap(?:ped)? at)|(?:"
    + LIMITS
    + r"))\s*((?:[^\W\d]{1,3}\$?|[^\w\s])?\s*\d(?:[\d.,]|[ \u00a0\u202f](?=\d{3}(?!\d)))*)",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(r"\b(?:password|passcode|2fa|api key|access token|recovery (?:email|phone))\b", re.I)
_URL = re.compile(r"https?://[^\s,;)\"']+", re.IGNORECASE)


_THINGS = (
    r"(?:invoices?|bills?|payments?|orders?|messages?|e?mails?|replies|reply|items?|files?|requests?|tickets?|people"
    r"|suppliers?|vendors?|customers?|drafts?|comments?|issues?)"
)
_MANY = re.compile(
    r"\b(?:all|every|each|both)\s+(?:of\s+)?(?:(?:the|my|our|these|those|open|due|unpaid|new)\s+)*(?:\w+\s+){0,2}"
    + _THINGS
    + r"\b"
    r"|\b(?:queue|backlog|batch|invoices|bills|payables)\b",
    re.IGNORECASE,
)
_COUNTED = re.compile(
    r"\b(\d{1,2})\s+(?:\w+\s+)?(?:invoices|bills|payments|orders|messages|emails|replies|items|files|people|requests)\b",
    re.IGNORECASE,
)


def _how_many(text: str) -> int:
    """How often one task may do the thing it asks for. Each time is still checked value by value."""
    if counted := _COUNTED.search(text):
        return max(1, int(counted.group(1)))
    return 100 if _MANY.search(text) else 1


def draft(task: str, start_url: str, extra_origins: list[str] | None = None) -> Declaration:
    """Turn a sentence into an enforceable declaration."""
    text = _NEGATED.sub(" ", task)
    text = _URL.sub(" ", text)
    unspaced = re.sub(r"[^。、，；\n]*(?:しないで|不要|别|하지 ?마)[^。、，；\n]*", " ", text)

    asked = {
        verb for verb, pattern in _ASKS.items() if re.search(rf"{_START}(?:{pattern})\b", text, re.IGNORECASE)
    }
    asked |= {verb for verb, pattern in ASKS.items() if re.search(rf"{_START}(?:{pattern})(?!\w)", text, re.I)}
    asked |= {verb for verb, pattern in ASKS_UNSPACED.items() if re.search(pattern, unspaced)}
    if _CREDENTIAL.search(text) and asked & {Verb.UPDATE, Verb.SUBMIT}:
        asked = asked - {Verb.UPDATE, Verb.SUBMIT} | {Verb.ACCOUNT}

    limit: Decimal | None = None
    if match := _LIMIT.search(task):
        limit = number(match.group(1).rstrip(".,"))

    uses = _how_many(text)
    permits = [
        Permit(verb=verb, uses=uses, max_amount=limit if verb is Verb.PAY else None)
        for verb in sorted(asked, key=DANGER.__getitem__)
    ]
    origins = [origin_of(u) for u in [start_url, *_URL.findall(task), *(extra_origins or [])]]
    return Declaration(task=task, start=start_url, origins=origins, permits=permits)


def draft_tools(task: str, servers: list[str]) -> Declaration:
    """The same for tool calls. Each server counts as a site, with an address like `https://mail.tool`."""
    declared = draft(task, tool_site(servers[0]), [tool_site(s) for s in servers[1:]])
    # Addresses in the task are things to work on here, not places this agent connects to by itself.
    return declared.model_copy(update={"start": "", "origins": [tool_site(s) for s in servers]})


def tool_site(server: str) -> str:
    return f"https://{re.sub(r'[^a-z0-9-]+', '-', server.lower()).strip('-') or 'server'}.tool"
