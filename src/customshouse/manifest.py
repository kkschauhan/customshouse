"""An append-only record. Each line commits to the one before it, so an edit breaks the chain."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .models import Declaration, Entry, Stamp

GENESIS = "0" * 64


def _seal(previous: str, body: dict[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{previous}\n{canonical}".encode()).hexdigest()


class Manifest:
    """Every ruling made during a run, in order."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.head = GENESIS
        self.entries: list[Entry] = []
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")

    def open(self, declaration: Declaration) -> None:
        self._write({"type": "declaration", **declaration.model_dump(mode="json")})

    def add(self, entry: Entry) -> None:
        self.entries.append(entry)
        body = entry.model_dump(mode="json")
        for leaf in body["leaves"]:
            if leaf["stamp"] == Stamp.SECRET.value:
                leaf["value"] = "(secret)"
        if any(leaf["stamp"] == Stamp.SECRET.value and leaf["where"] == "query" for leaf in body["leaves"]):
            body["url"] = body["url"].split("?")[0]
        self._write({"type": "entry", **body})

    def _write(self, body: dict[str, Any]) -> None:
        self.head = _seal(self.head, body)
        if self.path:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"seal": self.head, "body": body}, ensure_ascii=False) + "\n")


def verify(path: Path, expected_head: str | None = None) -> tuple[bool, str]:
    """Walk the chain. A truncated file still walks, so pass the head you noted down to catch that."""
    previous, count = GENESIS, 0
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            record = json.loads(line)
            seal = _seal(previous, record["body"])
        except (ValueError, KeyError, TypeError):
            return False, f"line {number} is damaged"
        if seal != record["seal"]:
            return False, f"line {number} was changed after it was written"
        previous, count = seal, number
    if expected_head and previous != expected_head:
        return False, f"the chain ends at {previous[:12]}, not {expected_head[:12]}: lines are missing"
    return True, f"{count} lines intact, head {previous}"
