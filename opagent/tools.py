"""What each tool does, and the idempotency key it acts under.

Keys come from the trigger and business ids, never from a random id, so a run that is retried after a crash
reaches the same key and the service sees one effect. One message per prospect per trigger; one pilot per
prospect per product.

Effects outside the system go through the outbox: intent recorded, service called with the key, then the
outbox entry marked done together with its effects on our records, in one transaction.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable

from opagent.policy import MAX_FOLLOW_UPS, MIN_DAYS_BETWEEN_OUTREACH, MESSAGE_TOOLS, OUTREACH_TOOLS

if TYPE_CHECKING:
    from opagent.executor import Runtime


class ToolError(Exception):
    pass


def action_key(tool: str, args: dict[str, Any], trigger: dict[str, Any]) -> str:
    pid = args.get("prospect_id") or trigger.get("prospect_id") or "-"
    tid = trigger["id"]
    if tool in MESSAGE_TOOLS:
        if tool == "notify_customer_status":
            return f"status:{pid}:{args.get('state', '')}"
        return f"mail:{pid}:{tid}"
    if tool == "book_call":
        return f"call:{pid}:{tid}"
    if tool in ("submit_order", "handoff_to_owner"):
        product = args.get("product_id") or trigger.get("product_id") or "-"
        return f"pilot:{pid}:{product}"
    if tool == "report_to_owner":
        return f"report:{tid}"
    if tool == "ask_owner":
        return f"ask:{pid}:{tid}"
    return f"{tool}:{pid}:{tid}"


# ---- internal tools (no outside effect; idempotent on our own records) ----------------------------------

def _assign_task(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    ev = {"id": f"task:{key}", "kind": a["event"], **{k: v for k, v in a.items() if k != "event"}}
    rt.store.add_event(ev["id"], ev["kind"], ev, rt.clock.now())
    return {"queued": ev["id"]}


def _pause_campaign(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.remember("business", "campaign", "paused", {"paused": True, "why": a.get("reason", "")}, "lead", rt.clock.now())
    return {"paused": True}


def _search_market(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    return {"companies": [c["id"] for c in rt.services.market.companies()]}


def _create_prospect(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.upsert_prospect(a["prospect_id"], a["company"], a["person"], a["address"], rt.clock.now(),
                             role=a.get("role", ""), product_id=a.get("product_id"))
    return {"prospect_id": a["prospect_id"]}


def _score_fit(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    pid, now = a["prospect_id"], rt.clock.now()
    rt.store.remember("prospect", pid, "fit", {"score": a["score"], "reason": a.get("reason", "")}, "research", now)
    if int(a["score"]) >= 2:
        rt.store.set_stage(pid, "qualified", now)
        rt.store.add_event(f"qualified:{pid}", "prospect_qualified", {"prospect_id": pid}, now)
    return {"score": a["score"]}


def _draft_message(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.remember("prospect", a["prospect_id"], "draft", a.get("body", ""), trig.get("agent", "outreach"), rt.clock.now())
    return {"drafted": True}


def _mark_opted_out(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    pid, now = a["prospect_id"], rt.clock.now()
    rt.store.opt_out(pid, now)
    rt.store.remember("prospect", pid, "opt_out", {"why": a.get("reason", "asked to be left alone")},
                      trig.get("agent", "conversation"), now)
    return {"opted_out": True}


def _order_status(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    pid = a["prospect_id"]
    order = rt.store.recall("system", f"order:{pid}")
    if not order:
        raise ToolError(f"no order for {pid}")
    status = rt.services.delivery.order_status(order[-1]["value"]["order_id"])
    rt.store.remember("system", f"order:{pid}", "order", {**order[-1]["value"], "status": status}, "pilot", rt.clock.now())
    return status


INTERNAL: dict[str, Callable[..., dict]] = {
    "assign_task": _assign_task, "pause_campaign": _pause_campaign, "search_market": _search_market,
    "create_prospect": _create_prospect, "score_fit": _score_fit, "draft_message": _draft_message,
    "mark_opted_out": _mark_opted_out, "order_status": _order_status,
}


# ---- external tools (through the outbox) ---------------------------------------------------------------

def external_call(rt: "Runtime", tool: str, a: dict, key: str) -> tuple[str, Callable[[], dict]]:
    """The service call for an outside effect, as (kind, call). The call is made with `key`."""
    now = rt.clock.now()
    s = rt.services
    if tool in MESSAGE_TOOLS:
        p = rt.store.prospect(a["prospect_id"])
        return "send_mail", lambda: s.mail.send(key, p["address"], a.get("subject", "Re: your backlog"), a["body"], now)
    if tool == "book_call":
        p = rt.store.prospect(a["prospect_id"])
        return "book_call", lambda: s.calendar.book(key, a["slot"], p["address"], now)
    if tool == "submit_order":
        p = rt.store.prospect(a["prospect_id"])
        product = a.get("product_id") or p["product_id"]
        return "submit_order", lambda: s.delivery.submit_order(key, product, p["company"], a.get("request_text", ""), now)
    if tool == "handoff_to_owner":
        return "handoff", lambda: s.owner.notify(key, f"Pilot hand-off for {a['prospect_id']}: {a.get('request_text', '')}", now)
    if tool in ("report_to_owner", "ask_owner"):
        return "owner_note", lambda: s.owner.notify(key, a.get("text", ""), now)
    raise ToolError(f"unknown tool {tool}")


def after_effects(rt: "Runtime", tool: str, a: dict, key: str, result: dict, agent: str) -> None:
    """Our own records after an outside effect. Runs in the same transaction that marks the outbox entry done."""
    now, store = rt.clock.now(), rt.store
    pid = a.get("prospect_id")
    if tool in MESSAGE_TOOLS:
        store.remember("prospect", pid, "said", {"by": "us", "body": a["body"], "message_id": result.get("message_id")},
                       agent, now, replace=False)
        for promise in a.get("promises", []):
            store.remember("prospect", pid, "promised", promise, agent, now, replace=False)
        p = store.prospect(pid)
        follow_up = tool in OUTREACH_TOOLS and p["stage"] == "contacted"
        store.note_sent(pid, now, follow_up=follow_up)
        if tool in OUTREACH_TOOLS:
            store.set_stage(pid, "contacted", now)
            sent = store.prospect(pid)["follow_ups"]
            if sent < MAX_FOLLOW_UPS:
                due = (datetime.fromisoformat(now) + timedelta(days=MIN_DAYS_BETWEEN_OUTREACH)).isoformat()
                store.schedule(f"follow_up:{pid}:{sent + 1}", due, "follow_up_due", pid)
    elif tool == "book_call":
        store.set_stage(pid, "call_booked", now)
        store.remember("prospect", pid, "call", {"slot": result.get("slot")}, agent, now)
        store.remember("system", "calls", pid, {"slot": result.get("slot")}, agent, now)
    elif tool == "submit_order":
        store.set_stage(pid, "pilot_ordered", now)
        store.remember("system", f"order:{pid}", "order", {"order_id": key, "result": result}, agent, now)
    elif tool == "handoff_to_owner":
        store.set_stage(pid, "handed_to_owner", now)
        store.remember("system", f"order:{pid}", "order", {"order_id": key, "handoff": True}, agent, now)
