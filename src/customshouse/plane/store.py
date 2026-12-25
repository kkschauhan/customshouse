"""Everything the control plane remembers, in one SQLite file."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

_TABLES = """
create table if not exists runs (
  id text primary key, agent text, team text, region text, task text, declaration text,
  started_by text, started real, ended real, status text);
create table if not exists actions (
  run text, n integer, at real, agent text, kind text, site text, counterparty text, amount text, currency text,
  ruling text, sent integer, decided_by text, body text, primary key (run, n));
create index if not exists actions_at on actions (at desc);
create table if not exists approvals (run text, n integer, person text, yes integer, at real, digest text, seconds real,
  needless integer not null default 0);
create table if not exists drills (id text primary key, person text, caught integer, at real, seconds real);
create table if not exists pictures (run text, n integer, jpeg blob, width integer, height integer, marks text,
  primary key (run, n));
create table if not exists rules (version integer primary key autoincrement, text text, person text, at real, note text);
create table if not exists audit (seq integer primary key autoincrement, at real, person text, what text, body text,
  seal text);
create table if not exists stops (agent text primary key, person text, at real, reason text);
create table if not exists known (site text, agent text, verb text, value text, name text, ceiling text,
  person text, at real, run text, n integer, currency text not null default '',
  primary key (site, agent, verb, value));
"""


class Store:
    def __init__(self, path: Path | str = ":memory:") -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("pragma journal_mode=wal;" + _TABLES)
        if "needless" not in {c["name"] for c in self.all("pragma table_info(approvals)")}:  # made by 0.1.0
            self.db.execute("alter table approvals add column needless integer not null default 0")
        if "currency" not in {c["name"] for c in self.all("pragma table_info(known)")}:  # made by 0.2.0
            self.db.execute("alter table known add column currency text not null default ''")

    def all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def put(self, table: str, **values: Any) -> None:
        # Table and column names come from this package, never from a request.
        columns, marks = ", ".join(values), ", ".join("?" * len(values))
        self.db.execute(f"insert or replace into {table} ({columns}) values ({marks})", tuple(values.values()))  # noqa: S608

    def audit(self, person: str, what: str, **body: Any) -> None:
        """Record what a person did. Each row commits to the one before it."""
        last = self.one("select seal from audit order by seq desc limit 1")
        at, text = time.time(), json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
        self.put("audit", at=at, person=person, what=what, body=text,
                 seal=_seal(last["seal"] if last else "", at, person, what, text))  # fmt: skip

    def audit_intact(self) -> bool:
        previous = ""
        for row in self.all("select * from audit order by seq"):
            if row["seal"] != _seal(previous, row["at"], row["person"], row["what"], row["body"]):
                return False
            previous = row["seal"]
        return True


def _seal(previous: str, *parts: Any) -> str:
    return hashlib.sha256(json.dumps([previous, *parts], ensure_ascii=False).encode()).hexdigest()
