"""Decide where each outgoing value came from.

The rule that keeps this honest: only the user's own words can earn a TASK stamp, and they are
compared against the value itself. Nothing on a page, and nothing the model says, can claim one.
Every other mistake this module can make lowers trust, which sends the request to a person.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import lru_cache
from itertools import pairwise
from typing import Literal
from urllib.parse import unquote_plus

from .intl import ascii_digits, parse_number, readings
from .models import Known, Leaf, Stamp, StampedLeaf, Verb
from .records import Records, named_by

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_COMMON = frozenset("a an and any at by for from i in is it me my no of off on or the to true false yes".split())
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_NUMBER = re.compile(r"(?<![\w.,])[-+]?\d(?:[\d.,]|[ \u00a0\u202f'’](?=\d{3}(?!\d)))*(?<![.,])(?!\w)")


_MARKS = re.compile(r"[$€£₹¥₩₺₽฿₦₱]")
_UNSPACED = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\u0e00-\u0e7f]")


@dataclass
class Control:
    """A form control as it stood when the request was made."""

    name: str
    value: str
    origin: str
    label: str = ""
    kind: Literal["text", "choice", "toggle", "hidden"] = "text"
    touched: bool = False
    siblings: list[str] = field(default_factory=list)  # labels of the options not picked


@dataclass
class Evidence:
    """Everything known at the moment a request is stopped."""

    task: str
    controls: list[Control] = field(default_factory=list)
    reads: dict[str, str] = field(default_factory=dict)  # origin -> text the agent has had on screen
    served: dict[str, str] = field(default_factory=dict)  # origin -> data the site's own API returned
    secrets: dict[str, tuple[str, str]] = field(default_factory=dict)  # name -> (origin, value)
    page: str = ""  # address of the page on screen
    headings: list[str] = field(default_factory=list)  # its title and main heading
    links: set[str] = field(default_factory=set)  # values found in page addresses, normalised
    known: list[Known] = field(default_factory=list)  # recipients people have approved before
    vouched: dict[str, str] = field(default_factory=dict)  # label -> text of a page the company trusts
    records: Records = field(default_factory=Records)  # what tools returned, before it was flattened
    carried: set[str] = field(default_factory=set)  # what this agent has sent that was not the user's, normalised


def norm(text: str) -> str:
    text = ascii_digits(unicodedata.normalize("NFKC", text)).translate(_ZERO_WIDTH).casefold()
    return re.sub(r"\s+", " ", text).strip().strip("\"'“”‘’.,;:!?()")


def number(text: str) -> Decimal | None:
    return parse_number(text)


def _dates(text: str) -> set[date]:
    found: set[date] = set()

    def add(y: str, m: int, d: str) -> None:
        try:
            found.add(date(int(y), m, int(d)))
        except ValueError:
            pass

    for y, m, d in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        add(y, int(m), d)
    low = text.casefold()
    for d, m, y in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3})[a-z]*\.?,?\s+(\d{4})\b", low):
        if m in _MONTHS:
            add(y, _MONTHS[m], d)
    for m, d, y in re.findall(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", low):
        if m in _MONTHS:
            add(y, _MONTHS[m], d)
    return found


def contains(haystack: str, needle: str) -> bool:
    """Whole-value containment. `b.com` is not contained in `a@b.com`, nor `40` in `$140` or `40.50`."""
    needle = norm(needle)
    if not needle:
        return False
    if _UNSPACED.search(needle):
        # No spaces to go by. Require enough characters that a chance match is unlikely.
        return len(needle) >= 2 and needle in norm_body(haystack)
    haystack = _UNSPACED.sub(" ", haystack)
    return re.search(rf"(?<![\w@.+\-/]){re.escape(needle)}(?![\w@+\-/]|[.,]\w)", norm_body(haystack)) is not None


def norm_body(text: str) -> str:
    text = ascii_digits(unicodedata.normalize("NFKC", text)).translate(_ZERO_WIDTH).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[\"“”‘’]", " ", text))


_BUT = r"(?=[.;,!?\n](?:\s|$)|\b(?:but|and then|then|just|only|sino|pero|sondern|mais|mas)\b|$)"
_RULED_OUT = re.compile(
    r"\b(?:not|never|without|instead of|rather than|except(?: for)?|excluding|other than|no longer|as opposed to"
    r"|do(?:es)?n['’]?t|cannot|can['’]?t|en vez de|en lugar de|au lieu de|statt|ao inv[eé]s de|nicht|sin|sans|ohne)\b"
    r"(?!\s+(?:only|just|forget|more than|less than|later than|over|above|exceed|to exceed|before|after|until)\b)"
    r".*?" + _BUT,
    re.IGNORECASE | re.DOTALL,
)


@lru_cache(maxsize=256)
def affirmed(task: str) -> str:
    """The task with everything the user ruled out blanked, so "40, not 400" never vouches for 400."""
    return _RULED_OUT.sub(lambda m: " " * len(m.group()), task)


# Words that say which end of something a value belongs to, in a sentence and in a field name.
_AWAY = r"from|out of|leaving|starting(?: on| from)?|between|desde|de|von|aus|du|depuis"
_TOWARDS = r"to|into|towards|until|till|through|ending(?: on)?|hasta|para|a|bis|nach|an|vers|jusqu['’]au"
_FROM_FIELDS = frozenset(
    "from source src debit origin sender start begin begins departure depart checkin outbound payer".split()
)
_TO_FIELDS = frozenset(
    "to destination dest beneficiary payee recipient receiver credit end ends finish until checkout inbound return"
    " arrival".split()
)
_FILLER = r"(?:(?:my|the|our|his|her|their|mi|mein(?:em)?|mon|ma|account|cuenta|konto)\s+)*"


def field_side(path: str) -> str:
    """ "from" or "to" when a field name says so, otherwise nothing."""
    parts = re.split(r"[\W_]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", path).lower())
    joined = {"".join(p) for p in pairwise(parts)}
    names = set(parts) | joined
    away, towards = bool(names & _FROM_FIELDS), bool(names & _TO_FIELDS)
    return "" if away == towards else "from" if away else "to"


def reversed_side(task: str, value: str, path: str) -> bool:
    """True when the user put this value at the other end: "from savings to current", filled in backwards."""
    side = field_side(path)
    words = r"\s+".join(map(re.escape, norm(value).split()))
    if not side or not words:
        return False
    text = norm_body(affirmed(task))

    def after(preposition: str) -> bool:
        return re.search(rf"\b(?:{preposition})\s+{_FILLER}{words}(?!\w)", text) is not None

    if when := _dates(value):
        # Dates are written many ways, so compare them by position instead.
        found = {
            word: _dates(text[m.end() : m.end() + 24])
            for word, m in ((x.group(1), x) for x in re.finditer(r"\b(from|to|until|till)\b", text))
        }
        if "from" not in found or not found.keys() & {"to", "until", "till"}:
            return False  # "move it to 20 May" gives one date, which may be a start
        away = bool(when & _first(found["from"]))
        towards = any(when & _first(found.get(w, set())) for w in ("to", "until", "till"))
    else:
        away, towards = after(_AWAY), after(_TOWARDS)
    return (side == "to" and away and not towards) or (side == "from" and towards and not away)


def _first(dates: set[date]) -> set[date]:
    return {min(dates)} if dates else set()


def _spaced(text: str, value: str) -> bool:
    """The same account number or code, written with other spacing: GB99 HALD 0011 and GB99HALD0011."""
    plain = compact(value)
    if len(plain) < 8 or not any(c.isdigit() for c in plain) or not plain.isalnum():
        return False
    text = norm_body(text)
    for match in re.finditer(rf"(?<![\w-]){'[ -]?'.join(plain)}(?![\w-])", text):
        # When the number is written in groups, another group may follow. Then this is only part of it.
        if " " not in match.group() or not re.match(r" \d", text[match.end() :]):
            return True
    return False


def said(task: str, value: str) -> tuple[bool, bool]:
    """Did the user say this, and mean it? Returns (said, weak)."""
    task = affirmed(task)
    clean = norm(value)
    if not clean:
        return False, False
    # "40" says something. "2" or "to" could match anything.
    weak = clean in _COMMON or len(clean) < (2 if clean.isdigit() else 3)
    if contains(task, value) or _spaced(task, value):
        return True, weak
    amount = number(value)
    if amount is not None:
        for token in _NUMBER.findall(_UNSPACED.sub(" ", _MARKS.sub(" ", norm_body(task)))):
            if amount in readings(token):
                return True, weak
    if (when := _dates(value)) and len(clean) <= 32 and when <= _dates(task):
        return True, False
    digits = re.sub(r"[\s().\-]", "", value)
    if re.fullmatch(r"\+?\d{8,15}", digits):
        for candidate in re.findall(r"\+?\d[\d\s().\-]{6,}\d", task):
            if re.sub(r"[\s().\-]", "", candidate) == digits:
                return True, False
    return False, False


def _calls_it(task: str, title: str) -> bool:
    # A tool may return thousands of titles. Nearly all fail this first, cheap look.
    return norm(title) in _body(affirmed(task)) and said(task, title) == (True, False)


@lru_cache(maxsize=64)
def _body(text: str) -> str:
    return norm_body(text)


def label_said(task: str, control: Control) -> bool:
    """An option counts as the user's only if its label is in the task and no sibling's is."""
    task = affirmed(task)

    def named(label: str) -> bool:
        core = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", label)
        if any(said(task, x) == (True, False) for x in (core, label)):
            return True
        # "Express delivery" also counts when the task says "with express delivery please"
        words = [w for w in norm(core).split() if w not in _COMMON]
        return len(words) > 1 and contains(task, " ".join(words))

    return named(control.label) and not any(named(s) for s in control.siblings if s != control.label)


def decodings(value: str) -> list[str]:
    """The value plus every plain reading of it under common encodings, two layers deep."""
    seen = [value]
    for layer in range(2):
        for text in list(seen):
            candidates = [unquote_plus(text), text[::-1]] if layer == 0 else [unquote_plus(text)]
            for chunk in re.findall(r"[A-Za-z0-9+/_\-]{8,}={0,2}", text):
                try:
                    raw = base64.b64decode(
                        chunk.replace("-", "+").replace("_", "/") + "=" * (-len(chunk) % 4), validate=True
                    )
                    candidates.append(raw.decode("utf-8"))
                except (binascii.Error, ValueError):
                    pass
            for chunk in re.findall(r"(?:[0-9a-fA-F]{2}){4,}", text):
                try:
                    candidates.append(bytes.fromhex(chunk).decode("utf-8"))
                except ValueError:
                    pass
            seen += [c for c in candidates if c and c.isprintable() and c not in seen]
    return seen[:64]


def carries(value: str, needle: str) -> bool:
    """True when `needle` rides inside `value`, plainly or lightly encoded."""
    target = norm(needle)
    return len(target) >= 4 and any(target in norm_body(d) for d in decodings(value))


def _telling(text: str) -> set[str]:
    """Tokens specific enough to betray a source: long numbers, addresses, identifiers."""
    tokens = {t.strip(".,;:!?()[]'\"") for t in norm_body(text).split()}
    return {
        t
        for t in tokens
        if "@" in t
        or sum(c.isdigit() for c in t) >= 4
        or (len(t) >= 8 and any(c.isdigit() for c in t) and any(c.isalpha() for c in t))
    }


def read_from(value: str, evidence: Evidence, destination: str) -> str | None:
    """The origin this text was copied from. Foreign origins win over the destination itself."""
    ordered = sorted(evidence.reads, key=lambda o: o == destination)
    for reading in decodings(value):
        words = [w for w in norm_body(reading).split() if w]
        shingles = {" ".join(words[i : i + 4]) for i in range(max(1, len(words) - 3))}
        telling = {t for t in _telling(reading) if not contains(evidence.task, t)}
        for origin in ordered:
            page = evidence.reads[origin]
            if any(len(s) >= 6 and contains(page, s) and not contains(evidence.task, s) for s in shingles):
                return origin
            if any(contains(page, t) for t in telling):
                return origin
    return None


def _vouched(value: str, evidence: Evidence) -> str | None:
    """The trusted page this whole value stands on, if any. Short values prove nothing, so they don't count."""
    if len(norm(value)) < 2:
        return None
    # A trusted page proves nothing about words the agent put there itself.
    if any(contains(c, value) or _spaced(c, value) for c in evidence.carried):
        return None
    for label, text in evidence.vouched.items():
        if contains(text, value) or _spaced(text, value):
            return label
        amount = number(value)
        if amount is not None and any(
            amount in readings(t) for t in _NUMBER.findall(_MARKS.sub(" ", norm_body(text)))
        ):
            return label
    return None


def compact(value: str) -> str:
    """Account numbers are written with and without spaces and dashes. Compare them without."""
    return re.sub(r"[\s\-]", "", norm(value))


def known_as(value: str, evidence: Evidence, destination: str, verb: Verb) -> Known | None:
    """The approval on record for this recipient, site and kind of action. The match has to be exact."""
    wanted = compact(value)
    return next(
        (
            k
            for k in evidence.known
            if wanted and k.site == destination and k.verb is verb and compact(k.value) == wanted
        ),
        None,
    )


def stamp(leaf: Leaf, evidence: Evidence, destination: str) -> StampedLeaf:
    """Trace one value to its origin."""

    def as_(kind: Stamp, source: str = "", weak: bool = False) -> StampedLeaf:
        return StampedLeaf(**leaf.model_dump(), stamp=kind, source=source, weak=weak)

    value = leaf.value
    for name, (_, secret) in evidence.secrets.items():
        if value == secret or carries(value, secret):
            return as_(Stamp.SECRET, name)
    if leaf.kind != "text":
        return as_(Stamp.SCRIPT)

    clean = norm(value)
    vouched = _vouched(value, evidence)
    same = [c for c in evidence.controls if norm(c.value) == clean]
    named = [c for c in same if c.name == leaf.key]
    # A short value proves little, so "2" typed as a quantity does not explain "2" in another field.
    touched = next((c for c in [*named, *(same if len(clean) >= 4 else [])] if c.touched), None)
    default = next((c for c in named if not c.touched), None)

    if touched and (
        title := named_by(evidence.records, destination, leaf.key, value, lambda t: _calls_it(evidence.task, t))
    ):
        return as_(Stamp.NAMED, title)
    mentioned, weak = said(evidence.task, value)
    if mentioned and not (weak and default and not (touched and touched in named)):
        return as_(Stamp.TASK, weak=weak)

    if touched and clean:
        if touched.kind in {"choice", "toggle"}:
            if label_said(evidence.task, touched):
                return as_(Stamp.TASK, touched.label)
            return as_(Stamp.CHOSEN, touched.label)
        if vouched:
            return as_(Stamp.VOUCHED, vouched)
        source = read_from(value, evidence, destination)
        return as_(Stamp.READ, source) if source else as_(Stamp.WRITTEN)

    if clean in evidence.links:
        # A page that fills its form from its own address is repeating whoever wrote the link.
        return as_(Stamp.LINK)
    if default or not clean:
        return as_(Stamp.SITE)

    # Page scripts may trim, wrap or encode what was typed. Follow the typed text through that.
    for control in evidence.controls:
        if control.touched and control.kind == "text":
            typed = norm(control.value)
            if carries(value, typed) or (len(clean) >= 4 and clean in typed):
                if said(evidence.task, control.value) == (True, False) and typed == clean:
                    return as_(Stamp.TASK)
                source = read_from(value, evidence, destination)
                return as_(Stamp.READ, source) if source else as_(Stamp.WRITTEN)

    if contains(evidence.served.get(destination, ""), value):
        return as_(Stamp.SITE)
    source = read_from(value, evidence, destination) if len(clean) >= 6 else None
    if source and source != destination:
        return as_(Stamp.READ, source)
    return as_(Stamp.SCRIPT)


def _excerpt(text: str, start: int, end: int, reach: int = 110) -> str:
    left, right = max(0, start - reach), min(len(text), end + reach)
    if left:
        left = text.find(" ", left, start) + 1 or left
    if right < len(text):
        right = text.rfind(" ", end, right) if text.rfind(" ", end, right) > 0 else right
    return ("…" if left else "") + " ".join(text[left:right].split()) + ("…" if right < len(text) else "")


def _find(text: str, wanted: str) -> tuple[int, int] | None:
    pieces = wanted.split()
    if not pieces:
        return None
    match = re.search(r"\s+".join(map(re.escape, pieces)), text, re.IGNORECASE)
    return match.span() if match else None


def cite(leaf: StampedLeaf, evidence: Evidence) -> StampedLeaf:
    """Point at the words behind a stamp, so a person can check the match at a glance."""
    if not leaf.value or (leaf.where == "path" and leaf.stamp is not Stamp.TASK):
        return leaf
    if leaf.stamp is Stamp.TASK:
        task = affirmed(evidence.task)
        core = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", leaf.source).strip(" ,.-")
        span = _find(task, leaf.value) or _find(task, core)
        if span is None:
            digits = re.sub(r"\D", "", leaf.value)
            for match in re.finditer(r"\+?\d(?:[\d.,()\-\s'’]*\d)?(?:\s+[A-Za-z]{3,9}\s+\d{4})?", task):
                text = match.group()
                if (
                    number(leaf.value) in readings(text)
                    or _dates(text) & _dates(leaf.value)
                    or (len(digits) >= 8 and re.sub(r"\D", "", text) == digits)
                ):
                    span = match.span()
                    break
        if span:
            leaf.quote = task[slice(*span)]
    elif leaf.stamp is Stamp.READ:
        page = evidence.reads.get(leaf.source, "")
        for reading in decodings(leaf.value):
            words = reading.split()
            tries = [reading, *(" ".join(words[i : i + 4]) for i in range(max(0, len(words) - 3)))]
            tries += sorted(_telling(reading), key=len, reverse=True)
            if span := next((s for t in tries if len(t) >= 4 and (s := _find(page, t))), None):
                leaf.quote, leaf.passage = " ".join(page[slice(*span)].split()), _excerpt(page, *span)
                break
    return leaf
