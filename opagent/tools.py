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

import hashlib

from opagent.policy import CLAIM_REF, MESSAGE_TOOLS, OUTREACH_TOOLS, without_tags

if TYPE_CHECKING:
    from opagent.executor import Runtime


ASK_ROUNDS = 2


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
    if tool == "assign_task":       # one run may assign several tasks
        return f"assign_task:{args.get('event')}:{args.get('company_id') or '-'}:{pid}:{tid}"
    if tool == "report_to_owner":
        return f"report:{tid}"
    if tool == "ask_owner":
        return f"ask:{pid}:{tid}"
    if tool in ("ask_person", "record_rule"):       # one run may ask or record several
        text = f"{args.get('person_id', '')}|{args.get('question', args.get('text', ''))}"
        return f"{tool}:{hashlib.sha256(text.encode()).hexdigest()[:16]}"
    if tool == "record_forecast":
        return f"forecast:{args.get('metric')}:{tid}"
    return f"{tool}:{pid}:{tid}"


# ---- internal tools (no outside effect; idempotent on our own records) ----------------------------------

def _assign_task(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    if a.get("prospect_id") and not rt.store.prospect(a["prospect_id"]):     # or the task would start on nobody
        raise ToolError(f"there is no prospect with the id {a['prospect_id']!r}")
    p = rt.store.prospect(a.get("prospect_id") or "")
    if a["event"] == "research_requested":      # graded run 2: half of all model calls were research with nothing to find
        if p:
            raise ToolError(f"{p['prospect_id']} is already a prospect; research finds new companies only")
        if not rt.services.market.company(a.get("company_id") or ""):
            raise ToolError(f"there is no company with the id {a.get('company_id')!r} to research")
    if p and a["event"] == "prospect_qualified" and p["stage"] not in ("new", "qualified"):
        raise ToolError(f"a first message is not due: {p['prospect_id']} is at stage {p['stage']}")
    if p and a["event"] == "pilot_approved" and rt.store.recall("system", f"order:{p['prospect_id']}", "order"):
        raise ToolError(f"{p['prospect_id']} already has an order")
    if p and any(e["kind"] == a["event"] and e["payload"].get("prospect_id") == p["prospect_id"] for e in rt.store.unprocessed_events()):
        return {"queued": "already"}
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
    company = rt.services.market.company(trig.get("company_id") or "")
    if company:         # what is publicly known, so the next agent need not guess
        facts = {k: v for k, v in company.items() if k in ("size", "builds", "backlog")}
        rt.store.remember("prospect", a["prospect_id"], "facts", facts, "market", rt.clock.now())
    return {"prospect_id": a["prospect_id"], **(_score_fit(rt, a, key, trig) if "score" in a else {})}


def _score_fit(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    pid, now = a["prospect_id"], rt.clock.now()
    rt.store.remember("prospect", pid, "fit", {"score": a["score"], "reason": a.get("reason", "")}, "research", now)
    if int(a["score"]) >= 2:
        rt.store.set_stage(pid, "qualified", now)
        rt.store.add_event(f"qualified:{pid}", "prospect_qualified",
                           {"id": f"qualified:{pid}", "kind": "prospect_qualified", "prospect_id": pid}, now)
    return {"score": a["score"]}


def _draft_message(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.remember("prospect", a["prospect_id"], "draft", a.get("body", ""), trig.get("agent", "outreach"), rt.clock.now())
    return {"drafted": True}


def _mark_opted_out(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    pid, now = a["prospect_id"], rt.clock.now()
    rt.store.opt_out(pid, now)
    if any(m["forgotten_at"] for m in rt.store.history("prospect", pid)):      # nothing new is written about someone we forgot
        return {"opted_out": True}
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


def _finish(stage: str) -> Callable[..., dict]:
    """End a prospect's story in `stage`, with the reason the pipeline record will show."""
    def end(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
        pid, now = a["prospect_id"], rt.clock.now()
        rt.store.remember("prospect", pid, "end_reason", a.get("reason", ""), trig.get("agent", "agent"), now)
        rt.store.set_stage(pid, stage, now)
        if stage == "handed_to_owner":
            rt.services.owner.notify(key, f"{pid} needs you: {a.get('reason', '')}", now)
        return {"stage": stage}
    return end


def _start_pilot(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    """The prospect said yes. The pilot agent takes over; its order still waits for the owner."""
    pid, now = a["prospect_id"], rt.clock.now()
    agent = trig.get("agent", "conversation")
    if a.get("product_id") in rt.registry().live_products():
        rt.store.set_product(pid, a["product_id"], now)
    if a.get("start_week"):
        rt.store.remember("prospect", pid, "start_week", a["start_week"], agent, now)
    elif hasattr(rt.services.desk, "start_week") and not rt.services.desk.start_week(pid):
        rt.store.remember("prospect", pid, "refused_draft", {"text": "", "why": "The pilot cannot be ordered yet: they have "
                          "not named a start week. Ask them which week they want to start."}, "policy", now)
        ev = {"id": f"start_week:{pid}", "kind": "rewrite_reply", "prospect_id": pid, "text": trig.get("text", "")}
        rt.store.add_event(ev["id"], ev["kind"], ev, now)
        return {"queued": ev["id"]}
    rt.store.remember("prospect", pid, "pilot_request", a["request_text"], agent, now)
    ev = {"id": f"pilot_agreed:{pid}", "kind": "pilot_approved", "prospect_id": pid}
    rt.store.add_event(ev["id"], ev["kind"], ev, now)
    return {"queued": ev["id"]}


def _ask_person(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    """Ask one of the owner's people. All answers to one run's questions come back together as one event, and there
    are ASK_ROUNDS rounds: without that limit an agent that always has one more question never lets selling start."""
    if not rt.services.desk:
        raise ToolError("there is nobody to ask here")
    if trig.get("round", 0) >= ASK_ROUNDS:
        raise ToolError("the rounds of questions are used up; work with the answers you have")
    subject = f"asked:{a['person_id']}"
    if any(m["key"] == key for m in rt.store.recall("business", subject)):
        return {"repeat": True}
    answer, now = rt.services.desk.ask_person(a["person_id"], a["question"]), rt.clock.now()
    rt.store.remember("business", subject, key, {"question": a["question"], "answer": answer}, a["person_id"], now)
    ev = {"id": f"answers:{trig['id']}", "kind": "person_answered", "round": trig.get("round", 0) + 1}
    rt.store.add_event(ev["id"], ev["kind"], ev, now)
    return {"answer": answer}


def _record_rule(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.remember("business", "learned_rules", key, {"text": a["text"], "said_by": a["person_id"]},
                      a["person_id"], rt.clock.now())
    return {"recorded": True}


def _save_summary(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    """Compaction. The summary replaces the messages it was made from; commitments are entries of their own and are
    never summarised, and the opt-out is a column on the prospect, so neither can be lost here."""
    pid, now = a["prospect_id"], rt.clock.now()
    with rt.store.transaction():
        new = rt.store.remember("prospect", pid, "summary", a["summary"], trig.get("agent", "keeper"), now)
        rt.store.replace_entries(trig["entries"], new)
        have = {str(m["value"]) for m in rt.store.recall("prospect", pid, "promised")}
        for promise in a.get("missed_promises", []):
            if promise not in have:
                rt.store.remember("prospect", pid, "promised", promise, trig.get("agent", "keeper"), now, replace=False)
    return {"replaced": len(trig["entries"])}


def _forget_person(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    """They asked us to forget them. That also ends contact."""
    pid, now = a["prospect_id"], rt.clock.now()
    rt.store.opt_out(pid, now)
    n = rt.store.forget_person(pid, now)
    rt.services.owner.notify(key, f"{pid} asked to be forgotten; {n} memory entries erased, no further contact.", now)
    return {"forgotten": n}


def _record_forecast(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    now = rt.clock.now()
    by = (datetime.fromisoformat(now) + timedelta(days=a["days"])).isoformat()
    rt.store.remember("system", "forecasts", key, {"metric": a["metric"], "expected": a["expected"], "from": now,
                      "by": by, "because": a["reason"]}, trig.get("agent", "lead"), now)
    return {"due": by}


def _record_lesson(rt: "Runtime", a: dict, key: str, trig: dict) -> dict:
    rt.store.remember("business", f"lesson:{a['agent']}", key, a["text"], trig.get("agent", "lead"), rt.clock.now())
    return {"recorded": True}


INTERNAL: dict[str, Callable[..., dict]] = {
    "assign_task": _assign_task, "pause_campaign": _pause_campaign, "search_market": _search_market,
    "create_prospect": _create_prospect, "score_fit": _score_fit, "draft_message": _draft_message,
    "mark_opted_out": _mark_opted_out, "order_status": _order_status, "start_pilot": _start_pilot,
    "mark_declined": _finish("declined"), "hand_to_owner": _finish("handed_to_owner"),
    "ask_person": _ask_person, "record_rule": _record_rule, "save_summary": _save_summary,
    "forget_person": _forget_person, "record_forecast": _record_forecast, "record_lesson": _record_lesson,
}


# ---- external tools (through the outbox) ---------------------------------------------------------------

def evidence_of(rt: "Runtime", product_id: str | None, body: str) -> list[str]:
    """The evidence files behind the claims a message cites, under the ids the owner's catalogue gives them."""
    product = rt.registry().products.get(product_id or "") or {"claims": []}
    cited = set(CLAIM_REF.findall(body))
    return sorted({c["evidence"][0] for c in product["claims"] if c["id"] in cited and c["evidence"][0].startswith("ev-")})


def external_call(rt: "Runtime", tool: str, a: dict, key: str) -> tuple[str, Callable[[], dict]]:
    """The service call for an outside effect, as (kind, call). The call is made with `key`."""
    now = rt.clock.now()
    s = rt.services
    if tool in MESSAGE_TOOLS:
        p = rt.store.prospect(a["prospect_id"])
        return "send_mail", lambda: s.mail.send(
            key, p["address"], without_tags(a.get("subject", "Re: your backlog")), without_tags(a["body"]), now,
            evidence=evidence_of(rt, p["product_id"], a["body"]))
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
            min_days, most = rt.cadence()
            if sent < most:
                due = (datetime.fromisoformat(now) + timedelta(days=min_days)).isoformat()
                store.schedule(f"follow_up:{pid}:{sent + 1}", due, "follow_up_due", pid)
    elif tool == "book_call":
        if store.prospect(pid)["stage"] != "pilot_ordered":     # a kick-off call does not undo an order
            store.set_stage(pid, "call_booked", now)
        store.remember("prospect", pid, "call", {"slot": result.get("slot")}, agent, now)
        store.remember("system", "calls", pid, {"slot": result.get("slot")}, agent, now)
    elif tool == "submit_order":
        store.set_stage(pid, "pilot_ordered", now)
        store.remember("system", f"order:{pid}", "order", {"order_id": key, "result": result}, agent, now)
    elif tool == "handoff_to_owner":
        store.set_stage(pid, "handed_to_owner", now)
        store.remember("system", f"order:{pid}", "order", {"order_id": key, "handoff": True}, agent, now)
