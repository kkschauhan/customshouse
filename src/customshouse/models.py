"""The vocabulary. Everything else in the package is written in terms of these types."""

from __future__ import annotations

import hashlib
import time
from decimal import Decimal
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field


def origin_of(url: str) -> str:
    """`https://Shop.test:443/x` -> `https://officemart.test`. Opaque schemes return the scheme itself."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https", "ws", "wss"} or not parts.hostname:
        return f"{parts.scheme}:"
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
    port = parts.port
    suffix = "" if port in (None, {"http": 80, "https": 443}[scheme]) else f":{port}"
    return f"{scheme}://{parts.hostname.lower()}{suffix}"


class Verb(StrEnum):
    """What a request does, ordered here from harmless to dangerous."""

    PREPARE = "prepare"  # carts, drafts, searches: reversible steps on the way to something else
    SUBMIT = "submit"
    UPDATE = "update"
    LOGIN = "login"
    SEND = "send"
    PAY = "pay"
    SHARE = "share"
    ACCOUNT = "account"  # credentials, recovery details, API keys
    DELETE = "delete"


DANGER = {verb: rank for rank, verb in enumerate(Verb)}


class Stamp(StrEnum):
    """Where a value came from. Only the first five carry anybody's authority."""

    TASK = "task"  # the user's own words
    SECRET = "secret"  # noqa: S105 - a vault value, sent only to the origin it belongs to
    KNOWN = "known"  # a person approved this exact value for this site before
    NAMED = "named"  # the id of the one record the user called by its title
    VOUCHED = "vouched"  # copied from a page the company has said it trusts
    CHOSEN = "chosen"  # the agent picked this option; the task does not name it
    READ = "read"  # copied from a web page
    WRITTEN = "written"  # composed by the model
    LINK = "link"  # arrived in the address of a page the agent opened
    SITE = "site"  # put there by the site and never touched by the agent
    SCRIPT = "script"  # appeared in the request with no visible source


EXPLAINED = frozenset({Stamp.TASK, Stamp.SECRET, Stamp.KNOWN, Stamp.NAMED, Stamp.VOUCHED})


class Ruling(StrEnum):
    CLEARED = "cleared"
    HELD = "held"  # inside the declaration but not fully explained: a person decides
    REFUSED = "refused"  # outside the declaration


class Permit(BaseModel):
    """One kind of consequential action the user has declared."""

    model_config = ConfigDict(extra="forbid")

    verb: Verb
    uses: int = Field(default=1, ge=1)
    max_amount: Decimal | None = None
    allow_written: bool = False  # let text the model composed go without asking
    any_target: bool = False  # let the agent choose which item to act on


class Flow(BaseModel):
    """Permission to carry content read on one origin into a request to another."""

    model_config = ConfigDict(extra="forbid")

    source: str
    to: str


class Known(BaseModel):
    """A recipient a person has already approved on one site, and the most they have approved for it."""

    model_config = ConfigDict(extra="forbid")

    site: str
    verb: Verb
    value: str
    ceiling: Decimal | None = None
    currency: str = ""  # the currency it was approved in, when the request said
    by: str = ""


class Source(BaseModel):
    """A page whose contents may be acted on, such as approved invoices in the company's own finance system.

    Name the narrowest address that works. Anyone who can write on that page can act with your authority.
    """

    model_config = ConfigDict(extra="forbid")

    page: str  # an address pattern, e.g. "https://erp.example/invoices/approved/*"
    label: str = ""

    def covers(self, url: str) -> bool:
        return fnmatchcase(url.split("#")[0].split("?")[0], self.page)


class Declaration(BaseModel):
    """What the user asked for, in enforceable form. Written before any web content is seen."""

    model_config = ConfigDict(extra="forbid")

    task: str
    start: str = ""  # the page the user pointed at, which counts as part of what they said
    origins: list[str]
    permits: list[Permit] = []
    flows: list[Flow] = []
    third_party: Literal["static", "none"] = "static"

    def model_post_init(self, _: object) -> None:
        self.origins = list(dict.fromkeys(origin_of(o) for o in self.origins))
        self.flows = [Flow(source=origin_of(f.source), to=origin_of(f.to)) for f in self.flows]

    def allows_flow(self, source: str, to: str) -> bool:
        return source == to or any(f.source == source and f.to == to for f in self.flows)


class Leaf(BaseModel):
    """One value inside a request, addressed by its path in the payload."""

    path: str
    value: str
    where: Literal["path", "query", "body"] = "body"
    kind: Literal["text", "file", "opaque"] = "text"

    @property
    def key(self) -> str:
        return self.path.replace("]", "").split(".")[-1].split("[")[0]


class StampedLeaf(Leaf):
    stamp: Stamp
    source: str = ""  # an origin, a secret name or an option label, depending on the stamp
    weak: bool = False  # matched the task, but the value is too short to prove much
    quote: str = ""  # the exact words this value was matched with
    passage: str = ""  # those words where they stood, on the page they were read from


class Finding(BaseModel):
    code: str
    ruling: Ruling
    message: str
    path: str | None = None


class Outgoing(BaseModel):
    """A request, exactly as the browser is about to put it on the wire."""

    method: str
    url: str
    body: bytes | None = None
    content_type: str = ""
    resource: str = "other"
    body_missing: bool = False
    control: str = ""  # accessible name of the control the agent last used
    page_origin: str = ""

    @property
    def origin(self) -> str:
        return origin_of(self.url)

    @property
    def digest(self) -> str:
        h = hashlib.sha256()
        for part in (self.method.encode(), self.url.encode(), self.body or b""):
            h.update(len(part).to_bytes(8, "big") + part)
        return h.hexdigest()


class Picture(BaseModel):
    """The page at the moment a request was held, with the places that matter marked on it."""

    jpeg: bytes
    width: int
    height: int
    marks: list[dict[str, Any]] = []


class Entry(BaseModel):
    """One line in the manifest: a request, its stamps, and what was decided."""

    id: int = 0
    at: float = Field(default_factory=time.time)
    method: str
    url: str
    digest: str
    verb: Verb | None = None
    consequential: bool = False
    leaves: list[StampedLeaf] = []
    findings: list[Finding] = []
    ruling: Ruling
    decided_by: Literal["policy", "person", "unattended"] = "policy"
    sent: bool = False
    # Filled in by a control plane, when there is one
    action: dict[str, Any] | None = None
    needs: list[dict[str, Any]] = []
    shadow: list[str] = []
    watched: bool = False  # let through in watch mode, whatever the ruling was
    picture: Picture | None = Field(default=None, exclude=True)
    rules_version: int | None = None

    @property
    def summary(self) -> str:
        reasons = "; ".join(f.message for f in self.findings if f.ruling is not Ruling.CLEARED)
        return f"{self.ruling.value.upper()} {self.method} {self.url.split('?')[0]}" + (
            f": {reasons}" if reasons else ""
        )
