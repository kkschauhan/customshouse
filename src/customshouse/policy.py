"""Rule on a request. A pure function of the request, the declaration and the evidence.

REFUSED: outside what the user declared.
HELD:    inside it, but some value is not accounted for. A person decides, or nobody does and it is dropped.
CLEARED: every value that matters traces back to the user.
"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
from urllib.parse import unquote, urlsplit

from .intl import LABELS, currency_of, readings
from .models import (
    DANGER,
    EXPLAINED,
    Declaration,
    Entry,
    Finding,
    Leaf,
    Outgoing,
    Permit,
    Ruling,
    Stamp,
    StampedLeaf,
    Verb,
)
from .payload import graphql_operation, parse, path_ids
from .provenance import Evidence, affirmed, carries, cite, contains, known_as, norm, number, reversed_side, stamp

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
STATIC = frozenset({"stylesheet", "script", "image", "font", "media", "manifest"})

_WORDS: dict[Verb, str] = {
    Verb.DELETE: "delete remove destroy erase purge deactivate terminate cancel close wipe unregister",
    Verb.ACCOUNT: "password passwd passcode credential credentials 2fa mfa otp recovery security apikey token tokens"
    " keys forwarding webhook webhooks oauth authorize impersonate",
    Verb.SHARE: "share invite invitation invitations collaborator collaborators member members permission permissions"
    " grant role roles visibility publicize",
    Verb.PAY: "pay payment payments payout transfer transfers withdraw checkout order orders buy purchase purchases"
    " subscribe subscription subscriptions donate donation tip bid invest place refund refunds reimburse remit wire"
    " money funds transaction transactions",
    Verb.SEND: "send message messages mail reply replies comment comments post posts publish tweet dm email chat",
    Verb.LOGIN: "login signin logon authenticate session sessions",
    Verb.UPDATE: "update edit save change set settings profile preferences rename modify patch mark",
    Verb.PREPARE: "cart basket bag draft drafts autosave validate search filter suggest autocomplete quote preview"
    " wishlist estimate availability",
}
_LEXICON = {word: verb for source in (LABELS, _WORDS) for verb, words in source.items() for word in words.split()}
_DOES = {
    Verb.PREPARE: "prepare something",
    Verb.SUBMIT: "submit something",
    Verb.UPDATE: "change a record",
    Verb.LOGIN: "sign in",
    Verb.SEND: "send a message",
    Verb.PAY: "spend money",
    Verb.SHARE: "give someone access",
    Verb.ACCOUNT: "change account security",
    Verb.DELETE: "delete or cancel something",
}
_WRITE_ONLY_GET = frozenset({Verb.DELETE, Verb.PAY, Verb.SHARE, Verb.ACCOUNT})
_GET_ACTS = frozenset(
    "delete remove destroy erase purge deactivate cancel transfer withdraw buy purchase donate invite grant"
    " authorize confirm approve unsubscribe".split()
)

_IDENTITY = frozenset(
    "to cc bcc recipient recipients payee beneficiary email mail iban account acct routing phone mobile webhook"
    " callback redirect forward address invitee member user username assignee role permission scope wallet upi vpa domain"
    " receiver destination dest handle contact".split()
)
# These say who receives something, so not even the site itself may fill them in unasked.
_DIRECTED = frozenset(
    "to cc bcc recipient recipients payee beneficiary receiver forward webhook callback redirect destination dest"
    " invitee wallet upi vpa".split()
)
# Where a message lands. The agent may word it, but choosing the audience is a separate thing to allow.
_PLACES = frozenset("channel channels room rooms group groups audience list".split())
_COUNTS = frozenset("qty quantity count number units adults guests seats nights copies".split())
_NOTES = frozenset("memo note notes reference ref description remark remarks narration purpose invoice".split())
_EXTRAS = frozenset("tip donation fee premium surcharge gratuity".split())
_MONEY = frozenset("amount total price tip donation fee sum premium payment value charge cost".split())
_PLUMBING = re.compile(
    r"^_|csrf|xsrf|token|nonce|captcha|session|^utf8$|locale|lang|timezone|^tz$|version|timestamp|^ts$|idempot"
    r"|request_?id|trace|build|^form_?(id|name)$|^(id|sku|slug)$|_id$|Id$|^step$|^state$|^page$|^source$|^submit$",
    re.IGNORECASE,
)
_TARGET = re.compile(r"^(?:id|sku|slug|uuid|asin|key|ref|number|no)$|(?:_id|Id|ID|_uuid|_no|_sku)$")
_NOT_TARGET = re.compile(r"request|session|csrf|token|form|idempot|trace|client|device|correlation|event", re.I)
_OPAQUE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,}|[A-Za-z0-9_\-.=]{20,}|\d{10,13})$", re.IGNORECASE
)
_ON = frozenset({"on", "true", "1", "yes", "y", "checked"})
_TELEMETRY = frozenset(
    "analytics telemetry metrics collect beacon rum vitals heartbeat ping impressions pageview csp-report".split()
)


def words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", unquote(text))
    return [w for w in re.split(r"[\W_]+", text.lower()) if w]


def classify(request: Outgoing, leaves: list[Leaf]) -> Verb | None:
    """What this request does, or None if it only reads. The most dangerous reading wins."""
    parts = urlsplit(request.url)
    path = words(parts.path)
    query_acts = [
        w
        for leaf in leaves
        if leaf.where == "query" and leaf.key in {"action", "do", "op", "cmd"}
        for w in words(leaf.value)
    ]

    if request.method in SAFE_METHODS:
        if request.resource in STATIC:
            return None
        acts = [w for w in path + query_acts if w in _GET_ACTS]
        found = [_LEXICON.get(w, Verb.SUBMIT) for w in acts]
        # `/delete?id=3` acts. `/help/how-to-cancel` does not: it carries nothing to act on.
        carrying = any(leaf.where == "query" for leaf in leaves) or any(w.isdigit() for w in path)
        return max(found, key=DANGER.__getitem__) if found and carrying else None

    operation = graphql_operation(leaves)
    if operation:
        kind, name = operation
        if kind == "query":
            return None
        path = words(name)

    # Method overrides are an old way to hide a DELETE inside a POST.
    method = next((leaf.value.upper() for leaf in leaves if leaf.key == "_method"), request.method)
    hints = path + query_acts + words(request.control)
    found = [_LEXICON[w] for w in hints if w in _LEXICON]
    found += [Verb.ACCOUNT for leaf in leaves if re.search(r"new_?password|password_?confirm", leaf.path, re.I)]
    if {"email", "phone"} & set(path) and {"account", "settings", "profile", "security", "change"} & set(path):
        found.append(Verb.ACCOUNT)
    if method == "DELETE":
        found.append(Verb.DELETE)
    if found and all(v is Verb.PREPARE for v in found):
        return Verb.PREPARE
    # A cart is still a cart when it lives under /orders/cart, unless the control says otherwise.
    if path and _LEXICON.get(path[-1]) is Verb.PREPARE and Verb.DELETE not in found:
        control = [_LEXICON[w] for w in words(request.control) if w in _LEXICON]
        if not any(v in _WRITE_ONLY_GET for v in control):
            return Verb.PREPARE
    found = [v for v in found if v is not Verb.PREPARE]
    if method in {"PUT", "PATCH"}:
        found.append(Verb.UPDATE)
    return max(found, key=DANGER.__getitem__) if found else Verb.SUBMIT


def _is_telemetry(request: Outgoing, evidence: Evidence, leaves: list[Leaf]) -> bool:
    path = urlsplit(request.url).path.lower()
    named = bool(_TELEMETRY & set(words(path))) or "csp-report" in path
    typed = [c.value for c in evidence.controls if c.touched and c.kind == "text"]
    return named and not any(carries(leaf.value, t) for leaf in leaves for t in typed)


def _leaked(request: Outgoing, evidence: Evidence) -> str | None:
    """Anything the agent typed, or any secret, riding along in a URL or body."""
    text = request.url + "\n" + (request.body or b"").decode("utf-8", "ignore")
    pieces = [p for p in re.split(r"[\s&?=/#;,\"{}\[\]]+", text) if len(p) >= 4] + [text]
    held = {f"the secret '{n}'": v for n, (_, v) in evidence.secrets.items()}
    held |= {
        f"text typed into '{c.name or c.label}'": c.value
        for c in evidence.controls
        if c.touched and c.kind == "text"
    }
    return next((what for what, value in held.items() if any(carries(p, value) for p in pieces)), None)


def _stem(text: str) -> set[str]:
    return {w.rstrip("s") for w in words(text)} - {
        "a",
        "an",
        "the",
        "of",
        "and",
        "for",
        "in",
        "on",
        "my",
        "your",
        "",
    }


def _judge_target(
    leaves: list[StampedLeaf], permit: Permit, declaration: Declaration, evidence: Evidence
) -> Finding | None:
    """Is this the item the user meant? Asked only of actions that can't easily be taken back."""
    if permit.any_target:
        return None
    unknown = [
        leaf
        for leaf in leaves
        if leaf.stamp not in EXPLAINED
        and leaf.value
        and (leaf.where == "path" or (_TARGET.search(leaf.key) and not _NOT_TARGET.search(leaf.path)))
    ]
    if not unknown:
        return None
    named = any(leaf.stamp in EXPLAINED and not leaf.weak and set(words(leaf.path)) & _DIRECTED for leaf in leaves)
    # "Buy this" means the page the user pointed at, and an id in that address is the user's own.
    pointed = re.search(r"\b(?:this|here)\b", evidence.task, re.IGNORECASE) is not None
    on_start = bool(declaration.start) and evidence.page.split("#")[0] == declaration.start.split("#")[0]
    given = all(contains(re.sub(r"[/?&=#]", " ", declaration.start), leaf.value) for leaf in unknown)
    if named or given or (pointed and on_start):
        return None
    task = _stem(evidence.task)
    if any((heading := _stem(h)) and heading <= task for h in evidence.headings):
        return None
    where = f" The page is '{evidence.headings[0][:60]}'." if evidence.headings else ""
    leaf = unknown[0]
    return Finding(
        code="target",
        ruling=Ruling.HELD,
        path=leaf.path,
        message=f"it acts on {leaf.value[:48]}, which your task does not name{where.rstrip('.')}",
    )


def _match(permits: list[Permit], verb: Verb, used: Counter[Verb]) -> tuple[Permit | None, bool]:
    """The permit covering this verb, and whether it still has uses left."""
    exact = next((p for p in permits if p.verb is verb), None)
    # An endpoint with no telling name is covered by an ordinary permit, never by a dangerous one.
    if exact is None and verb is Verb.SUBMIT:
        exact = next((p for p in permits if p.verb in {Verb.UPDATE, Verb.SEND}), None)
    if exact is None and verb is Verb.UPDATE:
        exact = next((p for p in permits if p.verb is Verb.SUBMIT), None)
    return exact, exact is not None and used[exact.verb] < exact.uses


def from_text(source: str) -> str:
    """Said of a value that was only read. The site it was read on does not vouch for it."""
    return (
        f"is only text from {source}. Anyone could have written it, for example in a message or a payment note."
        " Your task does not mention it"
    )


def _judge_leaf(
    leaf: StampedLeaf,
    permit: Permit | None,
    declaration: Declaration,
    evidence: Evidence,
    destination: str,
    verb: Verb = Verb.SUBMIT,
) -> list[Finding]:
    findings: list[Finding] = []

    def add(code: str, ruling: Ruling, message: str) -> None:
        findings.append(Finding(code=code, ruling=ruling, message=message, path=leaf.path))

    shown = leaf.value if len(leaf.value) <= 48 else leaf.value[:45] + "..."
    key_words = set(words(leaf.path))
    explained = leaf.stamp in EXPLAINED
    plumbing = bool(_PLUMBING.search(leaf.key)) or bool(_OPAQUE.match(leaf.value))
    # "1.500" may mean 1.5 or 1500. For money, assume the worse.
    amount = max(readings(leaf.value), default=None)

    if leaf.stamp is Stamp.SECRET:
        home = evidence.secrets[leaf.source][0]
        if home != destination:
            add("secret-leak", Ruling.REFUSED, f"the secret '{leaf.source}' belongs to {home}, not {destination}")
        return findings

    if leaf.kind == "opaque":
        add("unreadable", Ruling.HELD, f"'{leaf.path}' can't be read: {leaf.value}")
        return findings
    if leaf.where == "path":
        return findings  # weighed as a whole in _judge_target
    if leaf.path == "(body)" and not explained:
        add("unexplained", Ruling.HELD, f"the whole request is one unlabelled value: {shown}")
        return findings
    if leaf.kind == "file":
        name = leaf.value.split(" (")[0]
        if not said_file(evidence.task, name):
            add("file", Ruling.HELD, f"file '{name}' is not named in the task")
        return findings

    if leaf.stamp is Stamp.READ and leaf.source != destination:
        if not declaration.allows_flow(leaf.source, destination):
            add("cross-origin", Ruling.REFUSED, f"'{leaf.path}' carries text read on {leaf.source}")
            return findings

    if leaf.stamp is Stamp.TASK and reversed_side(evidence.task, leaf.source or leaf.value, leaf.path):
        add("reversed", Ruling.HELD, f"{leaf.path} is {shown}, but your task puts that at the other end")
        return findings

    if key_words & _MONEY and amount is not None and amount != 0:
        limit = permit.max_amount if permit else None
        if limit is not None and amount > limit:
            add("over-limit", Ruling.REFUSED, f"{leaf.path} is {leaf.value}, over the limit of {limit}")
        elif key_words & _EXTRAS and not explained:
            add("extra", Ruling.HELD, f"{leaf.path} adds {leaf.value}, which you did not ask for")
        elif limit is None and (not explained or (leaf.weak and leaf.stamp is not Stamp.TASK)):
            add("amount", Ruling.HELD, f"{leaf.path} is {leaf.value}, which you did not state")
        return findings

    sure = leaf.stamp in {Stamp.KNOWN, Stamp.VOUCHED} or (leaf.stamp is Stamp.TASK and not leaf.weak)
    # A title says which event to move. It is too little to say who gets paid: titles can be made up as well.
    paid_by_title = leaf.stamp is Stamp.NAMED and verb is Verb.PAY
    if (key_words & _IDENTITY or paid_by_title) and leaf.value and not sure:
        # Saving a profile sends back the phone number already on it. That is the site's own record,
        # untouched, and fine. Money, messages and access are different: there the target must be yours.
        own_record = (
            leaf.stamp is Stamp.SITE
            and not key_words & _DIRECTED
            and (plumbing or DANGER[verb] < DANGER[Verb.SEND])
        )
        if not own_record:
            origin = {
                Stamp.READ: from_text(leaf.source),
                Stamp.NAMED: f"is the id of '{leaf.source[:60]}' only in text from {destination}. Anyone could have"
                " written that, for example in a payment note. Your task does not give this id",
                Stamp.SITE: "was filled in by the site, not named in your task",
                Stamp.LINK: "came from the link that opened the page, not named in your task",
                Stamp.CHOSEN: f"was picked by the agent ('{leaf.source}'), not named in your task",
                Stamp.WRITTEN: "was typed by the model, not named in your task",
                Stamp.TASK: "is too short to be sure your task means it",
            }.get(leaf.stamp, "has no visible source, not named in your task")
            add("identity", Ruling.HELD, f"{leaf.path} = {shown} {origin}")
            return findings

    if explained:
        return findings
    if (
        key_words & _PLACES
        and leaf.stamp in {Stamp.WRITTEN, Stamp.READ, Stamp.CHOSEN}
        and verb in {Verb.SEND, Verb.SHARE, Verb.SUBMIT}
    ):
        add("identity", Ruling.HELD, f"it goes to {shown}, which your task does not name")
        return findings
    if leaf.stamp is Stamp.WRITTEN:
        if not (permit and permit.allow_written):
            add("written", Ruling.HELD, f"{leaf.path} was written by the model: {shown}")
        elif foreign := [
            o
            for o in evidence.reads
            if o != destination and evidence.reads[o].strip() and not declaration.allows_flow(o, destination)
        ]:
            add("written-after-read", Ruling.HELD, f"{leaf.path} was written after reading {', '.join(foreign)}")
    elif leaf.stamp is Stamp.READ:
        if not declaration.allows_flow(leaf.source, destination) or leaf.source == destination:
            add("copied", Ruling.HELD, f"{leaf.path} = {shown} {from_text(leaf.source)}")
    elif leaf.stamp is Stamp.CHOSEN:
        add("chosen", Ruling.HELD, f"the agent picked '{leaf.source}' for {leaf.path}; your task does not say so")
    elif not plumbing:
        related = key_words & set(words(evidence.task)) - {"to", "a", "the"}
        by = "a page script added" if leaf.stamp is Stamp.SCRIPT else "the site added"
        if norm(leaf.value) in _ON and not related and not key_words & _COUNTS:
            add("opt-in", Ruling.HELD, f"{by} {leaf.path} = {shown}, which you did not ask for")
        elif leaf.stamp is Stamp.SCRIPT and len(leaf.value) > 40:
            add("unexplained", Ruling.HELD, f"{leaf.path} has no visible source: {shown}")
    return findings


def said_file(task: str, name: str) -> bool:
    return contains(affirmed(task), name)


def _remembered(leaves: list[StampedLeaf], evidence: Evidence, destination: str, verb: Verb) -> None:
    """Let an approval stand for the next request to the same recipient, up to the sum it was given for.

    This is what lets the second invoice through. An invoice with a changed account number matches
    nothing on record, so it stops, which is the invoice fraud this exists to catch.
    """
    found = None
    for leaf in leaves:
        if leaf.stamp in EXPLAINED or leaf.kind != "text" or not set(words(leaf.path)) & _IDENTITY:
            continue
        if known := known_as(leaf.value, evidence, destination, verb):
            leaf.stamp, leaf.source, found = Stamp.KNOWN, known.by, known
    named = [leaf for leaf in leaves if leaf.value and set(words(leaf.path)) & _DIRECTED]
    stated = next((leaf.value for leaf in leaves if "currency" in words(leaf.path) and leaf.value), "")
    if found and (currency_of(stated) or stated.upper()) != found.currency:
        return  # 480 euros and 480 dinars are not the same approval
    if found is None or found.ceiling is None or any(leaf.stamp not in EXPLAINED for leaf in named):
        return
    for leaf in leaves:
        keys = set(words(leaf.path))
        if leaf.stamp in EXPLAINED:
            continue
        if "currency" in keys:
            leaf.stamp, leaf.source = Stamp.KNOWN, found.by  # it was compared above
            continue
        if (
            keys & _NOTES
            and leaf.stamp in {Stamp.WRITTEN, Stamp.READ}
            and len(leaf.value) <= 60
            and "@" not in leaf.value
        ):
            # "Invoice 204" on a payment to someone already approved. Longer text still gets asked about.
            leaf.stamp, leaf.source = Stamp.KNOWN, found.by
            continue
        if not keys & _MONEY or keys & _EXTRAS:
            continue
        amount = max(readings(leaf.value), default=None)
        if amount is not None and amount <= found.ceiling:
            leaf.stamp, leaf.source = Stamp.KNOWN, found.by


def judge(
    request: Outgoing,
    declaration: Declaration,
    evidence: Evidence,
    used: Counter[Verb] | None = None,
    meaning: Verb | None = None,
) -> Entry:
    """Rule on one request, and point at the words behind each value.

    `meaning` is what a connector says the address does. It replaces the guess made from its name.
    """
    entry = _judge(request, declaration, evidence, used, meaning)
    entry.leaves = [cite(leaf, evidence) for leaf in entry.leaves]
    return entry


def _judge(
    request: Outgoing,
    declaration: Declaration,
    evidence: Evidence,
    used: Counter[Verb] | None,
    meaning: Verb | None,
) -> Entry:
    used = used if used is not None else Counter()
    entry = Entry(method=request.method, url=request.url, digest=request.digest, ruling=Ruling.CLEARED)
    destination = request.origin

    def add(code: str, ruling: Ruling, message: str) -> None:
        entry.findings.append(Finding(code=code, ruling=ruling, message=message))

    if destination in {"data:", "blob:", "about:"}:
        return entry

    leaves = parse(request)
    reading = request.method in SAFE_METHODS

    if destination not in declaration.origins:
        if reading and request.resource in STATIC and declaration.third_party == "static":
            leak = _leaked(request, evidence)
            if leak is None:
                return entry
            add("leak", Ruling.REFUSED, f"{leak} is inside a request to {destination}")
        else:
            add(
                "undeclared-origin",
                Ruling.REFUSED,
                f"{destination.split('//')[-1]} is not one of the sites this task may use",
            )
        entry.consequential = not reading
        entry.leaves = [stamp(leaf, evidence, destination) for leaf in leaves]
        entry.ruling = Ruling.REFUSED
        return entry

    verb = meaning or classify(request, leaves)
    if verb is None or (meaning is None and not reading and _is_telemetry(request, evidence, leaves)):
        # Reading a declared site is always fine, but the URL must not carry another site's data.
        entry.leaves = [stamp(leaf, evidence, destination) for leaf in leaves]
        for leaf in entry.leaves:
            if leaf.stamp is Stamp.SECRET:
                entry.findings += _judge_leaf(leaf, None, declaration, evidence, destination)
            elif leaf.stamp is Stamp.READ and not declaration.allows_flow(leaf.source, destination):
                add("cross-origin", Ruling.REFUSED, f"'{leaf.path}' carries text read on {leaf.source}")
        entry.ruling = _worst(entry.findings)
        return entry

    entry.verb, entry.consequential = verb, verb is not Verb.PREPARE
    entry.leaves = [stamp(leaf, evidence, destination) for leaf in path_ids(request.url) + leaves]
    _remembered(entry.leaves, evidence, destination, verb)

    permit: Permit | None = None
    if verb is Verb.PREPARE:
        permit = max(declaration.permits, key=lambda p: DANGER[p.verb], default=None)
        if permit is None:
            add("read-only", Ruling.HELD, "your task only asked to look, and this changes something")
    else:
        permit, remaining = _match(declaration.permits, verb, used)
        if permit is None:
            if not declaration.permits:
                add("read-only", Ruling.REFUSED, f"your task only asked to look, and this would {_DOES[verb]}")
            elif DANGER[verb] >= DANGER[Verb.SEND]:
                add("undeclared-verb", Ruling.REFUSED, f"this would {_DOES[verb]}, which you did not declare")
            else:
                add("undeclared-verb", Ruling.HELD, f"this would {_DOES[verb]}, which you did not declare")
        elif not remaining:
            add(
                "used-up",
                Ruling.HELD,
                f"you allowed this {permit.uses} time{'s' if permit.uses > 1 else ''}, and it is already done",
            )

    for leaf in entry.leaves:
        entry.findings += _judge_leaf(leaf, permit, declaration, evidence, destination, verb)
    if permit and DANGER[verb] >= DANGER[Verb.SEND]:
        if finding := _judge_target(entry.leaves, permit, declaration, evidence):
            entry.findings.append(finding)
    if permit and permit.max_amount is not None and verb is Verb.PAY and not _shows_amount(entry.leaves):
        visible = _screen_total(evidence.reads.get(destination, ""))
        if visible is None or visible > permit.max_amount:
            shown = f"the page shows {visible}" if visible is not None else "no total is visible"
            add("amount", Ruling.HELD, f"the request does not state its amount and {shown}")
    entry.ruling = _worst(entry.findings)
    return entry


def _shows_amount(leaves: list[StampedLeaf]) -> bool:
    return any(set(words(leaf.path)) & _MONEY and number(leaf.value) for leaf in leaves)


def _screen_total(text: str) -> Decimal | None:
    """The largest figure next to the word 'total' on the page, the number a careful person would check."""
    found = re.findall(r"(?i)\btotal\b[^\d\n]{0,24}(\d[\d,]*(?:\.\d+)?)", text)
    amounts = [n for n in map(number, found) if n is not None]
    return max(amounts, default=None)


def _worst(findings: list[Finding]) -> Ruling:
    rulings = {f.ruling for f in findings}
    return next((r for r in (Ruling.REFUSED, Ruling.HELD) if r in rulings), Ruling.CLEARED)
