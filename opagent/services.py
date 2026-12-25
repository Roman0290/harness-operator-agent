"""The services the agents work through, behind small interfaces.

Each changing call takes an idempotency key: the same key twice is one effect, and returns the first result.
These are the local sandbox versions (nothing leaves this machine). The Sim Hours adapters for the market week
implement the same methods with the tool names the operator contract gives.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class ServiceError(Exception):
    """A service failed; the action may be retried with the same key, unless the failure is permanent (the
    service refused the request itself, so asking again would only be refused again)."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


class Mail(Protocol):
    def send(self, key: str, to: str, subject: str, body: str, at: str, evidence: list[str] | None = None) -> dict[str, Any]: ...


class Calendar(Protocol):
    def free_slots(self) -> list[str]: ...
    def book(self, key: str, slot: str, attendee: str, at: str) -> dict[str, Any]: ...


class Delivery(Protocol):
    def submit_order(self, order_id: str, product_id: str, client_name: str, request_text: str, at: str) -> dict[str, Any]: ...
    def order_status(self, order_id: str) -> dict[str, Any]: ...


class OwnerChannel(Protocol):
    def notify(self, key: str, text: str, at: str) -> dict[str, Any]: ...


class Desk(Protocol):
    """What only an outside business has: its own approval queue, pipeline record, and people to ask."""
    def request_approval(self, key: str, summary: str, action: dict[str, Any]) -> str: ...
    def record_stage(self, key: str, prospect: dict[str, Any], reason: str) -> None: ...
    def ask_person(self, person_id: str, question: str) -> str: ...


class Market(Protocol):
    def companies(self) -> list[dict[str, Any]]: ...
    def company(self, company_id: str) -> dict[str, Any] | None: ...


_SANDBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail (key TEXT PRIMARY KEY, to_addr TEXT, subject TEXT, body TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS calls (key TEXT PRIMARY KEY, slot TEXT UNIQUE, attendee TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, product_id TEXT, client_name TEXT, request_text TEXT,
                                   state TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS owner_inbox (key TEXT PRIMARY KEY, text TEXT, at TEXT);
"""


class Sandbox:
    """One SQLite file for every local service, so a restart of the agent process keeps what was sent.

    `fail_next` makes the next changing call of a service raise after or before it acts, to test faults:
    {"mail": "after"} sends the mail and then raises, as a process that dies before recording the send.
    """

    def __init__(self, path: Path | str, slots: list[str] | None = None):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SANDBOX_SCHEMA)
        self._lock = threading.RLock()
        self.slots = list(slots or [])
        self.fail_next: dict[str, str] = {}

    def _fault(self, service: str, when: str) -> None:
        if self.fail_next.get(service) == when:
            del self.fail_next[service]
            raise ServiceError(f"{service} failed ({when} acting)")

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:            # several agents work at once on this one connection
            return self._db.execute(sql, args).fetchall()

    def _insert(self, service: str, sql: str, args: tuple) -> bool:
        self._fault(service, "before")
        with self._lock:
            new = self._db.execute(sql, args).rowcount == 1
        self._fault(service, "after")
        return new

    # mail
    def send(self, key: str, to: str, subject: str, body: str, at: str, evidence: list[str] | None = None) -> dict[str, Any]:
        new = self._insert("mail", "INSERT INTO mail VALUES (?,?,?,?,?) ON CONFLICT(key) DO NOTHING",
                           (key, to, subject, body, at))
        return {"message_id": key, "new": new}

    def sent(self, to: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mail" + (" WHERE lower(to_addr)=lower(?)" if to else "") + " ORDER BY at, rowid"
        return [dict(r) for r in self._q(sql, (to,) if to else ())]

    # calendar
    def free_slots(self) -> list[str]:
        booked = {r["slot"] for r in self._q("SELECT slot FROM calls")}
        return [s for s in self.slots if s not in booked]

    def book(self, key: str, slot: str, attendee: str, at: str) -> dict[str, Any]:
        existing = next(iter(self._q("SELECT * FROM calls WHERE key=?", (key,))), None)
        if existing:
            return {"call_id": key, "slot": existing["slot"], "new": False}
        if slot not in self.free_slots():
            raise ServiceError(f"slot {slot} is not free")
        if not self._insert("calendar", "INSERT INTO calls VALUES (?,?,?,?) ON CONFLICT DO NOTHING", (key, slot, attendee, at)):
            raise ServiceError(f"slot {slot} is not free")
        return {"call_id": key, "slot": slot, "new": True}

    def calls(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM calls ORDER BY at")]

    # delivery (Factory contract v1 shape)
    def submit_order(self, order_id: str, product_id: str, client_name: str, request_text: str, at: str) -> dict[str, Any]:
        new = self._insert("delivery", "INSERT INTO orders VALUES (?,?,?,?,'queued',?) ON CONFLICT(order_id) DO NOTHING",
                           (order_id, product_id, client_name, request_text, at))
        return {"accepted": True, "order_id": order_id, "new": new}

    def order_status(self, order_id: str) -> dict[str, Any]:
        r = next(iter(self._q("SELECT * FROM orders WHERE order_id=?", (order_id,))), None)
        if not r:
            raise ServiceError(f"unknown order {order_id}")
        return {"order_id": order_id, "state": r["state"]}

    def set_order_state(self, order_id: str, state: str) -> None:
        self._q("UPDATE orders SET state=? WHERE order_id=?", (state, order_id))

    def orders(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM orders ORDER BY at")]

    # owner
    def notify(self, key: str, text: str, at: str) -> dict[str, Any]:
        new = self._insert("owner", "INSERT INTO owner_inbox VALUES (?,?,?) ON CONFLICT(key) DO NOTHING", (key, text, at))
        return {"note_id": key, "new": new}

    def owner_inbox(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM owner_inbox ORDER BY at, rowid")]


@dataclass
class StaticMarket:
    """Companies the research agent can look at (from market/ files in the sales week)."""
    entries: list[dict[str, Any]] = field(default_factory=list)

    def companies(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self.entries]

    def company(self, company_id: str) -> dict[str, Any] | None:
        return next((dict(c) for c in self.entries if c.get("id") == company_id), None)


@dataclass
class Services:
    mail: Any
    calendar: Any
    delivery: Any
    owner: Any
    market: Any
    desk: Any = None        # None in the local sandbox: approvals stay in our own store

    @classmethod
    def sandbox(cls, path: Path | str, slots: list[str] | None = None,
                companies: list[dict[str, Any]] | None = None) -> tuple["Services", Sandbox]:
        sb = Sandbox(path, slots)
        return cls(mail=sb, calendar=sb, delivery=sb, owner=sb, market=StaticMarket(companies or [])), sb


def dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, default=str)
