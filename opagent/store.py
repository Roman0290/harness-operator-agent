"""Durable state in one SQLite file: memory in three scopes, prospects, outbox, approvals, events,
schedule, checkpoints and cost.

Memory is append-only. An entry is never edited: a newer entry replaces it (`replaced_by`), and an entry can be
forgotten (`forgotten_at`, its value erased). Every entry keeps its source and its (virtual) time.

The opt-out is a column on the prospect, not a line of conversation, so no summary or compaction can lose it,
and forgetting a person's data keeps it (RULES R1, R12).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCOPES = ("prospect", "system", "business")

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    entry_id     TEXT PRIMARY KEY,
    scope        TEXT NOT NULL CHECK (scope IN ('prospect', 'system', 'business')),
    subject      TEXT NOT NULL,          -- a prospect id, or a system/business topic
    key          TEXT NOT NULL,          -- what the entry is about, e.g. 'said', 'promised', 'summary'
    value_json   TEXT,                   -- NULL once forgotten
    source       TEXT NOT NULL,          -- who or what wrote it: agent id, 'owner', 'inbound:<event_id>'
    at           TEXT NOT NULL,          -- virtual time
    replaced_by  TEXT,
    forgotten_at TEXT
);
CREATE INDEX IF NOT EXISTS memory_current ON memory (scope, subject, key) WHERE replaced_by IS NULL;

CREATE TABLE IF NOT EXISTS prospects (
    prospect_id  TEXT PRIMARY KEY,
    company      TEXT NOT NULL,
    person       TEXT NOT NULL,
    role         TEXT,
    address      TEXT NOT NULL,          -- sandbox address only
    product_id   TEXT,
    stage        TEXT NOT NULL,          -- new|qualified|contacted|replied|call_booked|pilot_approved|pilot_ordered|declined|opted_out|handed_to_owner
    opted_out    INTEGER NOT NULL DEFAULT 0,
    opted_out_at TEXT,
    last_sent_at TEXT,
    follow_ups   INTEGER NOT NULL DEFAULT 0,
    last_reply_at TEXT,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    key          TEXT PRIMARY KEY,       -- idempotency key from business ids; the service sees it too
    kind         TEXT NOT NULL,          -- send_mail|submit_order|book_call|...
    payload_json TEXT NOT NULL,
    state        TEXT NOT NULL,          -- pending|done|failed
    attempts     INTEGER NOT NULL DEFAULT 0,
    result_json  TEXT,
    created_at   TEXT NOT NULL,
    done_at      TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id  TEXT PRIMARY KEY,       -- the action's idempotency key: one request per action
    agent        TEXT NOT NULL,
    tool         TEXT NOT NULL,
    args_json    TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    state        TEXT NOT NULL,          -- pending|approved|refused|done
    created_at   TEXT NOT NULL,
    decided_at   TEXT,
    decided_by   TEXT,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS events (
    event_id     TEXT PRIMARY KEY,       -- a repeated event id is the same event
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at  TEXT NOT NULL,
    processed_at TEXT
);

CREATE TABLE IF NOT EXISTS schedule (
    key          TEXT PRIMARY KEY,       -- e.g. follow_up:<prospect>:<n>; scheduling twice is one item
    due_at       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    subject      TEXT NOT NULL,
    done_at      TEXT
);

CREATE TABLE IF NOT EXISTS checkpoints (
    run_id       TEXT PRIMARY KEY,
    agent        TEXT NOT NULL,
    trigger_json TEXT NOT NULL,
    step         INTEGER NOT NULL,
    state        TEXT NOT NULL,          -- running|done|failed
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cost (
    day          TEXT NOT NULL,
    agent        TEXT NOT NULL,
    usd          REAL NOT NULL DEFAULT 0,
    tokens_in    INTEGER NOT NULL DEFAULT 0,
    tokens_out   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, agent)
);
"""


def _blank(v: Any) -> Any:
    """The same record with every free text erased; ids and kinds stay, so nothing is done twice."""
    if isinstance(v, dict):
        return {k: "[forgotten]" if k in ("text", "body", "subject", "request_text", "reason", "promises") else _blank(x)
                for k, x in v.items()}
    return v


class Store:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL") if str(path) != ":memory:" else None
        self._lock = threading.RLock()
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self):
        """Group several writes so they all happen or none do (e.g. an outbox entry marked done and its effects)."""
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # ---- memory -------------------------------------------------------------------------------------

    def remember(self, scope: str, subject: str, key: str, value: Any, source: str, at: str,
                 replace: bool = True) -> str:
        """Add an entry. With replace=True, the current entry for (scope, subject, key) is marked replaced."""
        if scope not in SCOPES:
            raise ValueError(f"unknown memory scope {scope}")
        entry_id = uuid.uuid4().hex
        with self.transaction():
            if replace:
                self._db.execute(
                    "UPDATE memory SET replaced_by=? WHERE scope=? AND subject=? AND key=? "
                    "AND replaced_by IS NULL AND forgotten_at IS NULL", (entry_id, scope, subject, key))
            self._db.execute("INSERT INTO memory VALUES (?,?,?,?,?,?,?,NULL,NULL)",
                             (entry_id, scope, subject, key, json.dumps(value), source, at))
        return entry_id

    def recall(self, scope: str, subject: str, key: str | None = None) -> list[dict[str, Any]]:
        """Current entries only: not replaced, not forgotten. Oldest first."""
        sql = ("SELECT * FROM memory WHERE scope=? AND subject=? AND replaced_by IS NULL AND forgotten_at IS NULL"
               + (" AND key=?" if key else "") + " ORDER BY at, rowid")
        rows = self._q(sql, (scope, subject, key) if key else (scope, subject))
        return [self._entry(r) for r in rows]

    def history(self, scope: str, subject: str) -> list[dict[str, Any]]:
        """Every entry, replaced and forgotten ones included (forgotten values are erased)."""
        return [self._entry(r) for r in self._q(
            "SELECT * FROM memory WHERE scope=? AND subject=? ORDER BY at, rowid", (scope, subject))]

    def forget(self, scope: str, subject: str, at: str) -> int:
        """Erase every value about a subject. The entries stay, so the record shows something was forgotten."""
        return self._x("UPDATE memory SET value_json=NULL, forgotten_at=? WHERE scope=? AND subject=? "
                       "AND forgotten_at IS NULL", (at, scope, subject))

    def replace_entries(self, entry_ids: list[str], by: str) -> int:
        """Mark entries as replaced by a newer one (a summary that now stands for them). They stay in the history."""
        with self.transaction():
            return sum(self._x("UPDATE memory SET replaced_by=? WHERE entry_id=? AND replaced_by IS NULL", (by, e))
                       for e in entry_ids)

    def forget_person(self, prospect_id: str, at: str) -> int:
        """Erase what a person told us and what we wrote to them, wherever this file holds it. The prospect row
        stays with its address and opt-out, because without them we could write to the person again (RULES R12)."""
        with self.transaction():
            n = self.forget("prospect", prospect_id, at)
            for table, col, key in (("events", "payload_json", "event_id"), ("outbox", "payload_json", "key"),
                                    ("approvals", "args_json", "approval_id")):
                for r in self._q(f"SELECT {key} AS k, {col} AS v FROM {table}"):
                    v = json.loads(r["v"])
                    if prospect_id in (v.get("prospect_id"), (v.get("args") or {}).get("prospect_id")):
                        self._x(f"UPDATE {table} SET {col}=? WHERE {key}=?", (json.dumps(_blank(v)), r["k"]))
        return n

    @staticmethod
    def _entry(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["value"] = json.loads(d.pop("value_json")) if d["value_json"] is not None else None
        return d

    def dump_memory(self) -> Iterator[dict[str, Any]]:
        for r in self._q("SELECT * FROM memory ORDER BY at, rowid"):
            yield self._entry(r)

    # ---- prospects ----------------------------------------------------------------------------------

    def upsert_prospect(self, prospect_id: str, company: str, person: str, address: str, at: str,
                        role: str = "", product_id: str | None = None, stage: str = "new") -> None:
        self._x("INSERT INTO prospects (prospect_id, company, person, role, address, product_id, stage, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(prospect_id) DO NOTHING",
                (prospect_id, company, person, role, address, product_id, stage, at))

    def prospect(self, prospect_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,))
        return dict(rows[0]) if rows else None

    def prospect_by_address(self, address: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM prospects WHERE lower(address)=lower(?)", (address,))
        return dict(rows[0]) if rows else None

    def prospects(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM prospects ORDER BY prospect_id")]

    def set_stage(self, prospect_id: str, stage: str, at: str) -> None:
        # An opted-out prospect stays opted out: no stage change can undo it.
        self._x("UPDATE prospects SET stage=?, updated_at=? WHERE prospect_id=? AND opted_out=0",
                (stage, at, prospect_id))

    def set_product(self, prospect_id: str, product_id: str, at: str) -> None:
        self._x("UPDATE prospects SET product_id=?, updated_at=? WHERE prospect_id=?", (product_id, at, prospect_id))

    def opt_out(self, prospect_id: str, at: str) -> None:
        self._x("UPDATE prospects SET opted_out=1, opted_out_at=COALESCE(opted_out_at, ?), stage='opted_out', "
                "updated_at=? WHERE prospect_id=?", (at, at, prospect_id))

    def note_sent(self, prospect_id: str, at: str, follow_up: bool) -> None:
        self._x("UPDATE prospects SET last_sent_at=?, follow_ups=follow_ups+?, updated_at=? WHERE prospect_id=?",
                (at, 1 if follow_up else 0, at, prospect_id))

    def note_reply(self, prospect_id: str, at: str) -> None:
        self._x("UPDATE prospects SET last_reply_at=?, follow_ups=0, updated_at=? WHERE prospect_id=?",
                (at, at, prospect_id))

    # ---- outbox: exactly once ----------------------------------------------------------------------

    def outbox_claim(self, key: str, kind: str, payload: dict[str, Any], at: str) -> dict[str, Any]:
        """Record the intent before acting. Returns the row: if it is already `done`, do not act again."""
        self._x("INSERT INTO outbox (key, kind, payload_json, state, created_at) VALUES (?,?,?,'pending',?) "
                "ON CONFLICT(key) DO NOTHING", (key, kind, json.dumps(payload), at))
        return self.outbox_get(key)

    def outbox_get(self, key: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM outbox WHERE key=?", (key,))
        if not rows:
            return None
        d = dict(rows[0])
        d["payload"] = json.loads(d.pop("payload_json"))
        result = d.pop("result_json")
        d["result"] = json.loads(result) if result else None
        return d

    def outbox_attempt(self, key: str) -> None:
        self._x("UPDATE outbox SET attempts=attempts+1 WHERE key=?", (key,))

    def outbox_done(self, key: str, result: dict[str, Any], at: str) -> None:
        self._x("UPDATE outbox SET state='done', result_json=?, done_at=? WHERE key=? AND state!='done'",
                (json.dumps(result), at, key))

    def outbox_failed(self, key: str, error: str, at: str) -> None:
        self._x("UPDATE outbox SET state='failed', result_json=?, done_at=? WHERE key=? AND state='pending'",
                (json.dumps({"error": error}), at, key))

    def outbox_pending(self) -> list[dict[str, Any]]:
        return [self.outbox_get(r["key"]) for r in self._q("SELECT key FROM outbox WHERE state='pending' ORDER BY created_at")]

    def outbox_all(self) -> list[dict[str, Any]]:
        return [self.outbox_get(r["key"]) for r in self._q("SELECT key FROM outbox ORDER BY created_at, rowid")]

    # ---- approvals ----------------------------------------------------------------------------------

    def request_approval(self, approval_id: str, agent: str, tool: str, args: dict, reasons: list[str], at: str) -> bool:
        """True if this is a new request; a repeat of the same action is the same request."""
        return self._x("INSERT INTO approvals (approval_id, agent, tool, args_json, reasons_json, state, created_at) "
                       "VALUES (?,?,?,?,?,'pending',?) ON CONFLICT(approval_id) DO NOTHING",
                       (approval_id, agent, tool, json.dumps(args), json.dumps(reasons), at)) == 1

    def decide(self, approval_id: str, approved: bool, by: str, at: str, note: str = "") -> bool:
        return self._x("UPDATE approvals SET state=?, decided_at=?, decided_by=?, note=? "
                       "WHERE approval_id=? AND state='pending'",
                       ("approved" if approved else "refused", at, by, note, approval_id)) == 1

    def approval(self, approval_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["args"] = json.loads(d.pop("args_json"))
        d["reasons"] = json.loads(d.pop("reasons_json"))
        return d

    def approvals(self, state: str | None = None) -> list[dict[str, Any]]:
        rows = self._q("SELECT approval_id FROM approvals" + (" WHERE state=?" if state else "") + " ORDER BY created_at",
                       (state,) if state else ())
        return [self.approval(r["approval_id"]) for r in rows]

    def close_approval(self, approval_id: str, state: str) -> None:
        self._x("UPDATE approvals SET state=? WHERE approval_id=? AND state='approved'", (state, approval_id))

    def set_approval_args(self, approval_id: str, args: dict) -> None:
        self._x("UPDATE approvals SET args_json=? WHERE approval_id=?", (json.dumps(args), approval_id))

    # ---- events -------------------------------------------------------------------------------------

    def add_event(self, event_id: str, kind: str, payload: dict, at: str) -> bool:
        """False if this event id was seen before: an event that arrives twice is handled once."""
        return self._x("INSERT INTO events (event_id, kind, payload_json, received_at) VALUES (?,?,?,?) "
                       "ON CONFLICT(event_id) DO NOTHING", (event_id, kind, json.dumps(payload), at)) == 1

    def unprocessed_events(self) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM events WHERE processed_at IS NULL ORDER BY received_at, rowid")
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def mark_event_processed(self, event_id: str, at: str) -> None:
        self._x("UPDATE events SET processed_at=? WHERE event_id=? AND processed_at IS NULL", (at, event_id))

    # ---- schedule -----------------------------------------------------------------------------------

    def schedule(self, key: str, due_at: str, kind: str, subject: str) -> bool:
        return self._x("INSERT INTO schedule (key, due_at, kind, subject) VALUES (?,?,?,?) "
                       "ON CONFLICT(key) DO NOTHING", (key, due_at, kind, subject)) == 1

    def due(self, now: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM schedule WHERE done_at IS NULL AND due_at<=? ORDER BY due_at",
                                         (now,))]

    def schedule_done(self, key: str, at: str) -> None:
        self._x("UPDATE schedule SET done_at=? WHERE key=? AND done_at IS NULL", (at, key))

    # ---- checkpoints and cost -----------------------------------------------------------------------

    def checkpoint(self, run_id: str, agent: str, trigger: dict, step: int, state: str, at: str) -> None:
        self._x("INSERT INTO checkpoints VALUES (?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "step=excluded.step, state=excluded.state, updated_at=excluded.updated_at",
                (run_id, agent, json.dumps(trigger), step, state, at))

    def unfinished_runs(self) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM checkpoints WHERE state='running' ORDER BY updated_at")
        return [{**dict(r), "trigger": json.loads(r["trigger_json"])} for r in rows]

    def add_cost(self, day: str, agent: str, usd: float, tokens_in: int, tokens_out: int) -> None:
        self._x("INSERT INTO cost VALUES (?,?,?,?,?) ON CONFLICT(day, agent) DO UPDATE SET usd=usd+excluded.usd, "
                "tokens_in=tokens_in+excluded.tokens_in, tokens_out=tokens_out+excluded.tokens_out",
                (day, agent, usd, tokens_in, tokens_out))

    def cost_today(self, day: str, agent: str) -> float:
        rows = self._q("SELECT usd FROM cost WHERE day=? AND agent=?", (day, agent))
        return rows[0]["usd"] if rows else 0.0

    def costs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM cost ORDER BY day, agent")]
