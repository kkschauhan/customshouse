"""Draft a declaration from the user's words alone.

No model is involved. A drafter that reads like a parser can be wrong, but it can't be talked into
anything, and what it produces is short enough for a person to check before the browser opens.
"""

from __future__ import annotations

import re
from decimal import Decimal

from .intl import ASKS, ASKS_UNSPACED, CODES, CURRENCIES, LIMITS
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


# "Send" with an amount is a payment, and "send 40 photos" isn't. What stands around the number decides.
_MARK = "|".join(re.escape(m) for m in sorted(CURRENCIES, key=len, reverse=True))
_CURRENCY = (
    rf"(?:(?:{_MARK})|(?:{'|'.join(sorted(CODES))})(?![A-Za-z])"
    r"|(?i:euros?|dollars?|bucks|pounds?|quid|rupees?|yen|yuan|francs?|pesos?|reais|real|kron(?:er|or|a)|z[lł]oty(?:s|ch)?"
    r"|dirhams?|riyals?|rand|naira|shillings?|baht|rupiah|ringgit|lira|hryvnias?|shekels?)(?!\w))"
)
_NUMBER = r"\d+(?:[.,]\d+)*"
_MONEY = re.compile(rf"(?:{_CURRENCY}\s?{_NUMBER}(?:\s?{_CURRENCY})?|{_NUMBER}\s?{_CURRENCY})(?![\w%])")
_BARE = re.compile(rf"{_NUMBER}(?![\w%:/\-]|[.,]\d)")
_SEND = re.compile(rf"{_START}send\s+", re.IGNORECASE)
_WHO = re.compile(
    r"(?i:me|him|her|them|us|(?:my|our|his|her|their) [^\W\d]+)(?!\w)|[^\W\d_][\w'’.-]*(?: [^\W\d_][\w'’.-]*){0,3}"
)
# Things that go in a message. "Send Bob invoice $40" and "Send Form 40" are not payments.
_PAPERS = re.compile(
    r"(?i)\b(?:"
    r"e?mails?|messages?|texts?|notes?|letters?|reminders?|repl(?:y|ies)|invoices?|bills?|receipts?|quotes?|quotations?"
    r"|offers?|estimates?|statements?|reports?|forms?|chapters?|sections?|pages?|versions?|drafts?|documents?|files?"
    r"|photos?|pictures?|images?|videos?|links?|cards?|vouchers?|coupons?|tickets?|orders?|items?|agreements?"
    r"|contracts?|leases?|rooms?|units?|parts?|issues?|cop(?:y|ies)|samples?|boxes|details|updates?|slides?|the|an?)\b"
)
_LATER = r"\b(?:and|then|please|now|today|tonight|tomorrow)\b"
_END = rf"\s*(?:[.!?;,\n]|$|{_LATER})"
_AFTER_MONEY = re.compile(rf"{_END}|\s*\b(?:to|into|from|for|via|by|on|using|as|back|over)\b", re.IGNORECASE)
_BANK = re.compile(
    r"\s*(?:in)?to\s+(?:(?!\d)[\w'’.-]+\s+){0,4}(?:(?:bank|savings?|current|checking|chequing|joint)\s+account\b"
    r"|account\s+(?:number\s+|no\.?\s+)?(?=[A-Z]*\d)|iban\b|(?-i:[A-Z]{2}\d{2}[A-Z0-9 ]{8,}))",
    re.IGNORECASE,
)
_TO_NAME = re.compile(
    rf"\s*to\s+((?!{_LATER})[^\W\d_][\w'’.-]*(?:\s+(?!{_LATER})[^\W\d_][\w'’.-]*){{0,3}}?)(?={_END})",
    re.IGNORECASE,
)
_POLITE = re.compile(
    r"(?i)\b(?:hi|hello|hey|please|thanks|thank you|can|could|would|will|you|i|now|today|tomorrow)\b|\W"
)
_ABOUT_MONEY = re.compile(rf"(?i:\b(?:money|bank|balance|owe[sd]?|rent|pay(?:ments?)?)\b)|{_MONEY.pattern}")


def _sends_money(text: str) -> bool:
    """Is "send" about money here?

    A currency or bank account next to the number settles it. A bare number has to pass more: it goes straight
    to somebody named, nothing says what is counted, and the rest of the task is empty or about money. So "I have
    120 photos. Send 40 to Elena Rossi." stays a message. A payment let through here is still held to the amount
    and the recipient in the task. A wrong no costs one rewording, so a doubt is a no.
    """
    for start in _SEND.finditer(text):
        rest = text[start.end() :]
        who = ""
        if not (rest[:1].isdigit() or _MONEY.match(rest)):
            # The recipient comes first: "send Elena Rossi 40". Take the shortest name an amount follows.
            for size in range(1, 5):
                named = re.match(rf"(?:[^\W\d_][\w'’.-]*\s+){{{size}}}(?=\d|{_CURRENCY})", rest)
                if named:
                    who, rest = named.group().strip(), rest[named.end() :]
                    break
            if not who or _PAPERS.search(who) or not _WHO.fullmatch(who):
                continue
        named_first = all(w[0].isupper() for w in who.split())
        if (money := _MONEY.match(rest)) and _AFTER_MONEY.match(rest, money.end()):
            if not who or named_first or re.match(r"(?i)(?:me|him|her|them|us|my|our|his|their)\b", who):
                return True
        if not (bare := _BARE.match(rest)):
            continue
        after = rest[bare.end() :]
        if not who and _BANK.match(after):
            return True
        around = text[: start.start()]
        if who:
            if not (named_first and len(who.split()) > 1 and re.match(_END, after, re.IGNORECASE)):
                continue
            around += " " + after
        else:
            if not (to := _TO_NAME.match(after)) or _PAPERS.search(to.group(1)):
                continue
            name = re.sub(r"['’]s? account$", "", to.group(1).rstrip("."))
            if not all(w[0].isupper() for w in name.split()):
                continue
            around += " " + after[to.end() :]
        if not _POLITE.sub("", around) or (_ABOUT_MONEY.search(around) and not _PAPERS.search(around)):
            return True
    return False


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
    if Verb.SEND in asked and _sends_money(text):
        asked.add(Verb.PAY)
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
