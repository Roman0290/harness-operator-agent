"""The market world's services, behind the same interfaces as the local sandbox.

The world's tool names and fields are read from its own tool list at the start of a run. Each service we need is
matched to one tool, and each field of that tool to one of our values. What cannot be matched is reported before the
first message (`missing`), never guessed at while sending. `registries/channels/simhours.yaml` can pin a match:

    mail_send: {tool: mail_send, fields: {thread_ref: thread_id}}
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from opagent.mcp import McpClient, McpError
from opagent.policy import without_tags
from opagent.registry import read_yaml
from opagent.services import ServiceError, Services, StaticMarket

# Each service: names that match it, best first.
SERVICES: dict[str, list[str]] = {
    "mail_send": [r"^e?mail_(send|reply)$", r"(send|reply|post)_(e?mail|message)", r"(e?mail|message|outbox).*(send|reply|post)"],
    "calendar_slots": [r"calendar.*(slot|free|avail)", r"(slot|avail)", r"calendar.*(list|get|view)"],
    "calendar_book": [r"calendar.*(book|create|schedule|add|hold)", r"book.*(call|meeting|slot)", r"schedule.*(call|meeting)"],
    "approval_request": [r"approv.*(request|submit|create|ask|add)", r"(request|submit|ask).*approv"],
    "approval_get": [r"approv.*(get|status|check|list|view)", r"(get|check|list).*approv"],
    "order_submit": [r"submit_order", r"(order|pilot|delivery).*(submit|place|create)"],
    "order_status": [r"order_status", r"(order|pilot|delivery).*(status|get)"],
    "stage_record": [r"(pipeline|crm).*(update|set|record|upsert|move|write|log)", r"(update|set|record).*(pipeline|stage|prospect|deal)"],
    "ask_person": [r"^ask_person$", r"^ask_"],
    "owner_note": [r"owner.*(note|notify|message|report|post|tell)", r"(notify|report|message|tell).*owner"],
}
NEEDED = ("mail_send", "calendar_slots", "calendar_book", "approval_request", "order_submit", "stage_record")

# A field of theirs → our values that can fill it, best first.
FIELDS: dict[str, list[str]] = {
    "idempotency_key": ["key"], "request_key": ["key"],
    "to": ["address", "person_id"], "to_address": ["address"], "recipient": ["address", "person_id"],
    "email": ["address"], "address": ["address"], "attendee": ["address", "person_id"], "attendee_email": ["address"],
    "attendees": ["address"], "to_person": ["person_id"], "person_id": ["person_id"], "persona_id": ["person_id"],
    "prospect_id": ["person_id"], "prospect": ["person_id"], "contact_id": ["person_id"], "lead_id": ["person_id"],
    "contact": ["person_id"], "with_person": ["person_id"], "person": ["person_id"],
    "company": ["company"], "company_id": ["company_id", "company"], "client_name": ["company"], "name": ["name"],
    "subject": ["subject"], "title": ["subject"], "body": ["body"], "text": ["body"], "message": ["body"], "content": ["body"],
    "question": ["body"], "thread_id": ["thread_id"], "in_reply_to": ["message_id"], "reply_to": ["message_id"],
    "slot_id": ["slot_id", "slot"], "slot": ["slot_id", "slot"], "start": ["slot"], "starts_at": ["slot"], "time": ["slot"],
    "at": ["slot"], "when": ["slot"],
    "order_id": ["order_id"], "run_id": ["run_id"], "request_text": ["body"], "product_id": ["product_id"],
    "product": ["product_id"], "action": ["action"], "kind": ["kind", "action"], "type": ["kind", "action"],
    "summary": ["body"], "details": ["body"], "description": ["body"], "note": ["body"], "notes": ["body"], "reason": ["body"],
    "stage": ["stage"], "status": ["stage"], "state": ["stage"], "outcome": ["stage"], "payload": ["payload"],
    "proposal": ["body"], "draft": ["body"], "amount": ["amount"], "amount_usd": ["amount"], "approval_id": ["approval_id"],
}
# Our stages → words a pipeline may use for them.
STAGES = {
    "new": ["new", "open", "prospect"], "qualified": ["qualified", "new", "open"], "contacted": ["contacted", "outreach", "active"],
    "replied": ["replied", "engaged", "in_conversation", "active", "contacted"],
    "call_booked": ["call_booked", "booked", "call", "meeting_booked"], "declined": ["declined", "lost", "closed_lost", "not_interested"],
    "opted_out": ["opted_out", "opt_out", "do_not_contact", "unsubscribed"],
    "handed_to_owner": ["handed_to_owner", "handed_off", "handoff", "owner", "escalated"],
    "pilot_ordered": ["pilot_ordered", "pilot", "won", "ordered", "closed_won"],
}
READS = re.compile(r"(^|_)(get|list|read|view|search|find|status|check|show|free|slots|history)(_|$)")


def properties(tool: dict[str, Any]) -> dict[str, Any]:
    return (tool.get("inputSchema") or {}).get("properties") or {}


def required(tool: dict[str, Any]) -> list[str]:
    return (tool.get("inputSchema") or {}).get("required") or []


def reads_only(tool: dict[str, Any]) -> bool:
    hint = (tool.get("annotations") or {}).get("readOnlyHint")
    if "idempotency_key" in properties(tool) or tool["name"].startswith("ask_"):
        return False
    return hint if hint is not None else bool(READS.search(tool["name"]))


def match(tools: list[dict[str, Any]], pins: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """service → its tool. A pinned service uses its pin; a pin to a tool that is not there matches nothing."""
    by_name = {t["name"]: t for t in tools}
    found: dict[str, dict[str, Any]] = {}
    for service, patterns in SERVICES.items():
        if service in pins:
            if pins[service].get("tool") in by_name:
                found[service] = by_name[pins[service]["tool"]]
            continue
        for pattern in patterns:
            hits = sorted((n for n in by_name if re.search(pattern, n)), key=len)
            if hits:
                found[service] = by_name[hits[0]]
                break
    return found


def fill(tool: dict[str, Any], values: dict[str, Any], renames: dict[str, str]) -> dict[str, Any]:
    """Our values under the tool's own field names. Raises if a required field has no value."""
    out: dict[str, Any] = {}
    for name, schema in properties(tool).items():
        if "const" in schema:
            out[name] = schema["const"]
            continue
        sources = [renames[name]] if name in renames else FIELDS.get(name, [])
        value = next((values[s] for s in sources if values.get(s) not in (None, "")), None)
        if value is None:
            continue
        allowed = schema.get("enum")
        if allowed and value not in allowed:
            words = [w for w in STAGES.get(str(value), []) if w in allowed]
            if not words:
                continue
            value = words[0]
        if schema.get("type") == "array" and not isinstance(value, list):
            value = [value]
        if schema.get("type") == "string" and not isinstance(value, str):
            value = json.dumps(value)
        out[name] = value
    lacking = [r for r in required(tool) if r not in out]
    if lacking:
        raise ServiceError(f"{tool['name']}: no value for required field(s) {lacking}", permanent=True)
    return out


def find(value: Any, *names: str) -> Any:
    """The first value under any of `names`, at any depth."""
    if isinstance(value, dict):
        for n in names:
            if value.get(n) not in (None, ""):
                return value[n]
    for v in value.values() if isinstance(value, dict) else value if isinstance(value, list) else []:
        got = find(v, *names)
        if got is not None:
            return got
    return None


def records(value: Any) -> list[Any]:
    """The first list in an answer."""
    if isinstance(value, list):
        return value
    for v in value.values() if isinstance(value, dict) else []:
        got = records(v)
        if got:
            return got
    return []


class World:
    """One run's market. Implements mail, calendar, delivery, owner and desk."""

    def __init__(self, client: McpClient, tools: list[dict[str, Any]], run_id: str, store: Any, pins: dict[str, Any]):
        self.client, self.tools, self.run_id, self.store, self.pins = client, tools, run_id, store, pins
        self.found = match(tools, pins)
        self._slot_ids: dict[str, Any] = {}
        self.go: Callable[[], bool] = lambda: True      # asked before every attempt to change something

    def missing(self) -> list[str]:
        return [s for s in NEEDED if s not in self.found]

    def services(self, companies: list[dict[str, Any]]) -> Services:
        return Services(mail=self, calendar=self, delivery=self, owner=self, market=StaticMarket(companies), desk=self)

    def _use(self, service: str, values: dict[str, Any]) -> Any:
        tool = self.found.get(service)
        if not tool:
            raise ServiceError(f"this market has no tool for {service}", permanent=True)
        args = fill(tool, values, self.pins.get(service, {}).get("fields", {}))
        repeatable = reads_only(tool) or "idempotency_key" in args
        try:
            return self.client.call(tool["name"], args, repeatable=repeatable,
                                    go=lambda: reads_only(tool) or (self.go() and not self._opted_out(values)))
        except McpError as e:
            raise ServiceError(str(e), permanent=not e.retryable) from e

    def _opted_out(self, values: dict[str, Any]) -> bool:
        """Whether a call would contact someone who asked to be left alone. Our own pipeline record may name them."""
        p = self.store.prospect_by_address(values.get("address") or "") if "stage" not in values else None
        return bool(p and p["opted_out"])

    def _person(self, address: str) -> dict[str, Any]:
        p = self.store.prospect_by_address(address) or {}
        last = self.store.recall("prospect", p["prospect_id"], "thread") if p else []
        return {"address": address, "person_id": p.get("prospect_id"), "name": p.get("person"), "company": p.get("company"),
                **(last[-1]["value"] if last else {})}

    # mail
    def send(self, key: str, to: str, subject: str, body: str, at: str, evidence: list[str] | None = None) -> dict[str, Any]:
        # Claim ids are for our own check and trace; the reader sees plain sentences.
        got = self._use("mail_send", {**self._person(to), "key": key, "subject": subject, "body": without_tags(body)})
        return {"message_id": find(got, "message_id", "mail_id", "id") or key}

    # calendar
    def free_slots(self) -> list[str]:
        slots = []
        for s in records(self._use("calendar_slots", {})):
            if isinstance(s, dict):
                if s.get("available") is False or s.get("free") is False or str(s.get("status", "free")).lower() not in (
                        "free", "open", "available"):
                    continue
                start = find(s, "start", "starts_at", "start_at", "time", "slot", "at", "slot_id", "id")
                self._slot_ids[str(start)] = find(s, "slot_id", "id") or start
                s = start
            slots.append(str(s))
        return slots

    def book(self, key: str, slot: str, attendee: str, at: str) -> dict[str, Any]:
        got = self._use("calendar_book", {**self._person(attendee), "key": key, "slot": slot,
                                          "slot_id": self._slot_ids.get(slot), "subject": "Call with the owner",
                                          "body": "Call booked by the prospect"})
        return {"call_id": find(got, "booking_id", "call_id", "event_id", "id") or key, "slot": slot}

    # delivery
    def submit_order(self, order_id: str, product_id: str, client_name: str, request_text: str, at: str) -> dict[str, Any]:
        got = self._use("order_submit", {"key": order_id, "order_id": order_id, "run_id": self.run_id,
                                         "product_id": product_id, "company": client_name, "body": request_text,
                                         "kind": "new_product"})
        if isinstance(got, dict) and got.get("accepted") is False:
            raise ServiceError(f"the order was not accepted: {got}", permanent=True)
        return {"accepted": True, "order_id": find(got, "order_id") or order_id}

    def order_status(self, order_id: str) -> dict[str, Any]:
        got = self._use("order_status", {"order_id": order_id})
        return got if isinstance(got, dict) else {"order_id": order_id, "state": str(got)}

    # owner
    def notify(self, key: str, text: str, at: str) -> dict[str, Any]:
        """A note for the owner. Kept in our own records when the market has no place for one."""
        self.store.remember("system", "owner_notes", key, text, "agents", at)
        if "owner_note" in self.found:
            try:
                self._use("owner_note", {"key": key, "body": text, "subject": "Note from your agents"})
            except ServiceError:
                pass        # a note never stops the work it is about; it is in our records
        return {"note_id": key}

    # desk
    def request_approval(self, key: str, summary: str, action: dict[str, Any]) -> str:
        p = self.store.prospect(action.get("prospect_id") or "") or {}
        got = self._use("approval_request", {
            "key": key, "body": summary, "subject": summary[:120], "action": action["tool"], "payload": action,
            "person_id": p.get("prospect_id"), "company": p.get("company"), "address": p.get("address"),
            "product_id": action.get("product_id") or p.get("product_id"),
            "kind": "pilot_order" if action["tool"] in ("submit_order", "handoff_to_owner") else "message"})
        return str(find(got, "approval_id", "request_id", "id") or key)

    def approval_state(self, external: str) -> dict[str, Any] | None:
        """The queue's current record of one request, or None if the market has no way to look."""
        tool = self.found.get("approval_get")
        if not tool:
            return None
        got = self._use("approval_get", {"approval_id": external})
        if "approval_id" in properties(tool):
            return got if isinstance(got, dict) else None
        return next((r for r in records(got) if isinstance(r, dict) and external in map(str, r.values())), None)

    def record_stage(self, key: str, prospect: dict[str, Any], reason: str) -> None:
        self._use("stage_record", {"key": key, "person_id": prospect["prospect_id"], "address": prospect["address"],
                                   "company": prospect["company"], "stage": prospect["stage"],
                                   "body": reason or f"{prospect['stage']} on {prospect['updated_at']}"})

    def wrote_in(self, prospect_id: str, text: str, key: str) -> None:
        """Nothing to record here; a market with several people per company overrides this."""

    def apply_policy(self, payload: Any, key: str) -> None:
        """Nothing outside our own registry holds a price here."""

    def ask_person(self, person_id: str, question: str) -> str:
        got = self._use("ask_person", {"person_id": person_id, "body": question})
        return got if isinstance(got, str) else str(find(got, "reply", "answer", "text", "message") or json.dumps(got))


def pins(path: Path) -> dict[str, Any]:
    return (read_yaml(path) or {}) if path.exists() else {}
