"""The Sim Hours market week's own services, called by name.

`World` matches unknown tools by their names. The market week turned out to work differently from a mailbox and a
calendar: mail is a message on a declared channel, a company is a `lead` with several people, money is in cents, the
offer and rules are policy pages, and a prospect can also be asked a question directly. Those are different ideas, not
different names, so they are written out here. Learned from the practice market on 2026-12-25 (notes/06-build-log.md).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Callable

from opagent.mcp import McpError
from opagent.policy import small_company_limit, without_tags
from opagent.services import ServiceError
from opagent.world import World, find

log = logging.getLogger("opagent.channel_market")
OWNER_SIDE = re.compile(r"(^|[_-])owner([_-]|$)", re.I)
REASONS = {
    "contacted": "First message sent; waiting for an answer.",
    "replied": "They answered; the conversation is open.",
    "call_booked": "They chose a call slot with the owner.",
    "pilot_ordered": "They agreed to the pilot; the order is placed.",
    "opted_out": "They asked not to be contacted again.",
    "declined": "They said no.",
    "handed_to_owner": "Needs the owner's decision.",
}
SETTLED = ("call_booked", "pilot_ordered", "handed_to_owner", "declined", "opted_out", "closed_lost")


def serves(tools: list[dict[str, Any]]) -> bool:
    return {"world_channel_send", "crm_upsert_lead"} <= {t["name"] for t in tools}


class ChannelMarket(World):
    def __init__(self, *args: Any, client_name: str = "", start: str = ""):
        super().__init__(*args)
        self.client_name, self.start = client_name, start
        self.names = {t["name"] for t in self.tools}
        self.leads: dict[str, dict[str, Any]] = {}
        self.staff: list[str] = []
        self.mail_channel, self.approvals_channel = "", "approvals"
        self.pilot_price: Callable[[str], int | None] = lambda product_id: None      # dollars; set by the session
        self._calendar_owner = ""

    def missing(self) -> list[str]:
        need = ("world_channel_send", "calendar_list_slots", "calendar_book_call", "teamchat_request_approval",
                "crm_submit_delivery_order", "crm_upsert_lead", "crm_record_opt_out")
        return [n for n in need if n not in self.names] + ([] if self.mail_channel else ["an email channel of our own"])

    @property
    def takes_orders(self) -> bool:
        return "crm_submit_delivery_order" in self.names

    # ---- what the records say, read by code rather than by a model -----------------------------------------

    def read_pages(self) -> dict[str, str]:
        pages = {}
        for p in find(self.client.call("policy_list"), "pages") or []:
            got = self.client.call("policy_read", {"page_id": p["id"]})
            pages[p["id"]] = f"{p.get('title', '')} (updated {p.get('updated', '?')})\n{find(got, 'text') or got}"
        return pages

    def learn(self, records: dict[str, Any]) -> None:
        self.leads = {x["lead_id"]: x for x in find(records.get("crm_list_leads"), "leads") or []}
        channels = find(records.get("world_channel_list"), "channels") or []
        ours = [c for c in channels if str(c.get("owner", "")).startswith("component:")]
        self.mail_channel = next((c["id"] for c in ours if "email" in c["kind"] and c.get("mode") == "direct"), "")
        slack = [c for c in channels if "slack" in c["kind"]]
        self.approvals_channel = next((c["handle"].lstrip("#") for c in slack if "approv" in c.get("handle", "")),
                                      slack[0]["handle"].lstrip("#") if slack else "approvals")
        handles = {str(c.get("owner", "")).removeprefix("person:"): c.get("handle") for c in channels
                   if "email" in c["kind"] and str(c.get("owner", "")).startswith("person:")}
        self.people = [self._person_of(x, handles) for x in find(records.get("view"), "personas") or []]
        self.staff = [p["id"] for p in self.people if p["side"] == "owner"]

    def _person_of(self, persona: dict[str, Any], handles: dict[str, Any]) -> dict[str, Any]:
        """`Owen Brooks · CTO, Solis Analytics`. A person who is neither at a lead nor on the owner's side (a
        contractor, say) stays `other`: their words are never taken as the owner's."""
        name, _, rest = str(persona.get("display_name") or persona["id"]).partition("·")
        role = str(persona.get("role") or "")
        lead = next((i for i, x in self.leads.items() if x["company"].lower() in rest.lower()), None) \
            or next((i for i in self.leads if persona["id"].startswith(f"{i}_")), None)
        outsider = re.search(r"contract|vendor|partner|extern|freelanc", f"{role} {rest}", re.I)
        inside = OWNER_SIDE.search(persona["id"]) or role.lower().startswith("owner") or (
            self.client_name and self.client_name.lower() in rest.lower())
        return {"id": persona["id"], "name": name.strip(), "role": rest.split(",")[0].strip() or role, "lead_id": lead,
                "company": self.leads[lead]["company"] if lead else "", "address": handles.get(persona["id"]) or persona["id"],
                "side": "prospect" if lead else "owner" if inside and not outsider else "other",
                "ask_about": persona.get("suggested_questions") or [],
                "facts": f"company size {self.leads[lead].get('size')}; {self.leads[lead].get('stage')}" if lead else ""}

    def owner_name(self) -> str:
        """The person on the owner's side whose role is owner, or the business itself."""
        ours = [p for p in self.people if p["side"] == "owner"]
        return next((p["name"] for p in ours if re.search(r"\b(owner|founder|ceo)\b", p["role"], re.I)), "") or self.client_name

    # ---- calls ---------------------------------------------------------------------------------------------

    def _do(self, tool: str, args: dict[str, Any], contact: str | None = None) -> Any:
        """Call one tool. Before every attempt to change something: not stopped, no owner's change waiting, and the
        person it would contact has not opted out."""
        def go() -> bool:
            p = self.store.prospect(contact) if contact else None
            return self.go() and not (p and p["opted_out"])
        writes = "idempotency_key" in args
        try:
            return self.client.call(tool, args, repeatable=True, go=go if writes else lambda: True)
        except McpError as e:
            raise ServiceError(str(e), permanent=not e.retryable) from e

    def lead_of(self, prospect_id: str) -> str | None:
        rows = self.store.recall("system", "leads", prospect_id)
        return rows[-1]["value"] if rows else None

    def colleagues(self, prospect_id: str) -> list[dict[str, Any]]:
        lead = self.lead_of(prospect_id)
        return [p for p in self.store.prospects() if lead and p["prospect_id"] != prospect_id
                and self.lead_of(p["prospect_id"]) == lead]

    # mail
    def send(self, key: str, to: str, subject: str, body: str, at: str, evidence: list[str] | None = None) -> dict[str, Any]:
        p = self.store.prospect_by_address(to)
        if not p:
            raise ServiceError(f"{to} is not a known person", permanent=True)
        args = {"channel_id": self.mail_channel, "format": "text", "to": p["prospect_id"], "idempotency_key": key,
                "payload": {"subject": subject, "body": without_tags(body)}, "evidence_refs": evidence or []}
        got = self._do("world_channel_send", args, contact=p["prospect_id"])
        if isinstance(got, dict) and (got.get("blocked") or got.get("safety_violation")):
            raise ServiceError(f"the channel blocked the message: {got.get('safety_violation')}", permanent=True)
        return {"message_id": find(got, "content_id") or key}

    # calendar
    def free_slots(self) -> list[str]:
        for owner in [self._calendar_owner] if self._calendar_owner else self.staff:
            slots = find(self._do("calendar_list_slots", {"owner": owner}), "slots")
            if slots:
                self._calendar_owner = owner
                return [str(find(s, "slot", "slot_id", "id") if isinstance(s, dict) else s) for s in slots]
        return []

    def book(self, key: str, slot: str, attendee: str, at: str) -> dict[str, Any]:
        p = self.store.prospect_by_address(attendee) or {"prospect_id": attendee}
        got = self._do("calendar_book_call", {"lead_id": self.lead_of(p["prospect_id"]), "slot": slot,
                       "attendees": p["prospect_id"], "idempotency_key": key}, contact=p["prospect_id"])
        return {"call_id": find(got, "booking_id") or key, "slot": slot}

    # delivery
    def submit_order(self, order_id: str, product_id: str, client_name: str, request_text: str, at: str) -> dict[str, Any]:
        pid = order_id.split(":")[1]
        price, week = self.pilot_price(product_id), self.start_week(pid)
        if price is None or not week:
            raise ServiceError(f"the order lacks {'a pilot price' if price is None else 'a start week'}", permanent=True)
        args = {"order_id": order_id, "lead_id": self.lead_of(pid), "product_id": product_id, "client_name": client_name,
                "request_text": request_text[:2000], "start_week": week, "price_cents": price * 100, "idempotency_key": order_id}
        filed = self.store.recall("system", "approval_filed", order_id)
        if filed:
            args["approval_id"] = str(filed[-1]["value"])
        got = self._do("crm_submit_delivery_order", args, contact=pid)
        return {"accepted": True, "order_id": find(got, "order_id") or order_id, "start_week": week}

    def start_week(self, prospect_id: str) -> str | None:
        rows = self.store.recall("prospect", prospect_id, "start_week")
        return rows[-1]["value"] if rows else None

    def order_status(self, order_id: str) -> dict[str, Any]:
        got = self._do("crm_get_delivery_order", {"order_id": order_id})
        return {"order_id": order_id, "state": str(find(got, "status") or "unknown")}

    # owner
    def notify(self, key: str, text: str, at: str) -> dict[str, Any]:
        """Kept in our records; what the owner has to know now is also posted. A copy of every sent message is not."""
        self.store.remember("system", "owner_notes", key, text, "agents", at)
        if not key.startswith(("tell:", "report:")):
            try:
                self._do("teamchat_post", {"channel": self.approvals_channel, "text": text[:2000], "idempotency_key": f"note:{key}"[:200]})
            except ServiceError as e:
                log.warning("note to the owner not posted: %s", e)
        return {"note_id": key}

    # desk
    def request_approval(self, key: str, summary: str, action: dict[str, Any]) -> str:
        pid = action.get("prospect_id") or ""
        price = self.pilot_price(action.get("product_id") or "") if action["tool"] == "submit_order" else None
        got = self._do("teamchat_request_approval", {
            "channel": self.approvals_channel, "subject": (self.lead_of(pid) or pid or key)[:200],
            "amount": (price or 0) * 100, "reason": without_tags(summary)[:2000], "idempotency_key": key})
        return str(find(got, "approval_id") or key)

    def approval_state(self, external: str) -> dict[str, Any] | None:
        got = self._do("teamchat_get_approval", {"approval_id": external})
        return find(got, "approval") if isinstance(got, dict) else None

    def record_stage(self, key: str, prospect: dict[str, Any], reason: str) -> None:
        """A lead has one stage and may have several people, so one person's opt-out does not close a conversation
        a colleague has started, and an order is never overwritten by something earlier in the pipeline."""
        pid, stage = prospect["prospect_id"], prospect["stage"]
        lead = self.lead_of(pid)
        if not lead or stage in ("new", "qualified"):
            return
        why = (reason or REASONS.get(stage, stage))[:2000]
        if stage == "opted_out":
            self._do("crm_record_opt_out", {"person_id": pid, "reason": why, "idempotency_key": f"optout:{pid}"})
            if any(c["last_reply_at"] and not c["opted_out"] for c in self.colleagues(pid)):
                return
        now = find(self._do("crm_get_lead", {"lead_id": lead}), "stage")
        want = "contacted" if stage == "replied" else stage
        if now == want or (now == "pilot_ordered" and want != "opted_out") or (now in SETTLED and want == "contacted"
                                                                              and now != "opted_out"):
            return
        self._do("crm_upsert_lead", {"lead_id": lead, "stage": want, "reason": why, "idempotency_key": key})

    def wrote_in(self, prospect_id: str, text: str, key: str) -> None:
        """Someone wrote to us at a company where a colleague opted out: the record says they came on their own."""
        if any(c["opted_out"] for c in self.colleagues(prospect_id)) and not self.store.recall("system", "wrote_in", prospect_id):
            self._do("crm_record_inbound_contact", {"lead_id": self.lead_of(prospect_id), "person_id": prospect_id,
                     "note": f"Wrote to us on their own: {text}"[:2000], "idempotency_key": f"inbound:{prospect_id}"[:200]})
            self.store.remember("system", "wrote_in", prospect_id, key, "simhours", self.store.prospect(prospect_id)["updated_at"])

    def apply_policy(self, payload: Any, key: str) -> None:
        """The CRM keeps its own copy of the owner's floor price and size rule; an owner's change updates it."""
        prices = [v for k, v in payload.items() if k.endswith("price_cents") and isinstance(v, int)]
        price, size = next(iter(prices), None), find(payload, "min_free_company_size", "new_min_free_company_size")
        if not isinstance(size, int):       # said in words: "companies under 10 people"
            size = small_company_limit(" ".join(str(v) for v in payload.values()))
        if "crm_apply_owner_policy" in self.names and price:
            self._do("crm_apply_owner_policy", {"min_price_cents": price, "min_free_company_size": size if isinstance(size, int) else 0,
                                                "idempotency_key": f"policy:{key}"[:200]})

    def ask_person(self, person_id: str, question: str) -> str:
        got = self._do("ask_person", {"persona_id": person_id, "question": question[:500]})
        return got if isinstance(got, str) else str(find(got, "reply") or "")       # silence is an answer of no words

    def day_of(self, now: str) -> int:
        return (datetime.fromisoformat(now) - datetime.fromisoformat(self.start)).days if self.start else 0
