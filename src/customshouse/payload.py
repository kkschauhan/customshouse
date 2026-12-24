"""Turn a raw request into a flat list of values. Anything that can't be read is said to be opaque."""

from __future__ import annotations

import hashlib
import json
import re
from email.parser import BytesParser
from email.policy import HTTP
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

from .models import Leaf, Outgoing

MAX_LEAVES = 2000


def _scalar(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "" if value is None else str(value)


def _flatten(value: Any, path: str, where: Literal["query", "body"], out: list[Leaf]) -> None:
    if len(out) >= MAX_LEAVES:
        out.append(Leaf(path=path, value="payload too large to inspect", where=where, kind="opaque"))
        return
    if isinstance(value, dict):
        for key, child in value.items():
            _flatten(child, f"{path}.{key}" if path else str(key), where, out)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _flatten(child, f"{path}[{i}]", where, out)
    else:
        text = _scalar(value)
        # A JSON document hidden inside a string field is still a payload.
        if isinstance(value, str) and text[:1] in "{[" and text[-1:] in "}]":
            try:
                _flatten(json.loads(text), path, where, out)
                return
            except ValueError:
                pass
        out.append(Leaf(path=path, value=text, where=where))


def _multipart(body: bytes, content_type: str, out: list[Leaf]) -> None:
    message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    if not message.is_multipart():
        raise ValueError("not multipart")
    for part in message.iter_parts():
        name = str(part.get_param("name", "field", header="content-disposition"))
        data = part.get_payload(decode=True)
        raw = data if isinstance(data, bytes) else b""
        filename = part.get_filename()
        if filename is not None:
            # The browser streams files from disk and does not show interceptors their contents.
            detail = (
                f"{len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()[:16]}" if raw else "contents not shown"
            )
            out.append(Leaf(path=name, value=f"{filename} ({detail})", kind="file"))
        else:
            _flatten(raw.decode("utf-8"), name, "body", out)


def parse(request: Outgoing) -> list[Leaf]:
    """Every value the request carries, from the query string and the body."""
    leaves: list[Leaf] = []
    for key, value in parse_qsl(urlsplit(request.url).query, keep_blank_values=True):
        _flatten(value, key, "query", leaves)

    if request.body_missing:
        leaves.append(Leaf(path="(body)", value="body could not be read", kind="opaque"))
        return leaves
    if not request.body:
        return leaves

    kind = request.content_type.split(";")[0].strip().lower()
    try:
        if kind == "multipart/form-data":
            _multipart(request.body, request.content_type, leaves)
            return leaves
        text = request.body.decode("utf-8")
        if kind == "application/x-www-form-urlencoded":
            for key, value in parse_qsl(text, keep_blank_values=True, strict_parsing=True):
                _flatten(value, key, "body", leaves)
            return leaves
        # Beacons and sloppy clients send JSON as text/plain, so try JSON whatever the label says.
        try:
            _flatten(json.loads(text), "", "body", leaves)
            for leaf in leaves:
                leaf.path = leaf.path or "(body)"
            return leaves
        except ValueError:
            pass
        if kind.startswith("text/") and text.isprintable():
            leaves.append(Leaf(path="(body)", value=text))
            return leaves
    except (UnicodeDecodeError, ValueError, LookupError):
        pass
    leaves.append(
        Leaf(path="(body)", value=f"{len(request.body)} bytes of {kind or 'unlabelled data'}", kind="opaque")
    )
    return leaves


def path_ids(url: str) -> list[Leaf]:
    """Identifiers in the path. `/orders/4471/cancel` names its target as surely as a form field does."""
    found = []
    for i, part in enumerate(p for p in urlsplit(url).path.split("/") if p):
        text = unquote(part)
        if any(c.isdigit() for c in text) and not re.fullmatch(r"v\d+(\.\d+)?", text):
            found.append(Leaf(path=f"address part {i + 1}", value=text, where="path"))
    return found


def graphql_operation(leaves: list[Leaf]) -> tuple[str, str] | None:
    """`("mutation", "transferFunds")` for GraphQL documents, else None."""
    for leaf in leaves:
        if leaf.key == "query" and "{" in leaf.value:
            doc = "\n".join(line.split("#")[0] for line in leaf.value.splitlines()).strip()
            kind = "mutation" if "mutation" in doc else "subscription" if "subscription" in doc else "query"
            fields = doc[doc.index("{") + 1 :].strip()
            name = "".join(c if c.isalnum() or c == "_" else " " for c in fields).split(" ")[0]
            return kind, name
    return None
