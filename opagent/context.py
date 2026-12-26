"""Context assembly: what enters an agent's context, from which source, in what size.

Only the sources in the agent's recipe are built, so anything else (other prospects, traces, secrets) is kept
out by construction. Each source is cut to its own token budget, and the manifest of what went in
(source, version, tokens, whether it was cut) is written to the trace.

Shared facts have one source each: prices, offer, claims and limits come from the product registry, read fresh
at every run, so an owner's change applies from the next step and no agent keeps an older copy.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from opagent.services import ServiceError

if TYPE_CHECKING:
    from opagent.executor import Runtime

CUT_MARK = "\n[cut to fit the size budget]"

# Which instruction slot each source fills.
SLOT_FOR = {
    "owner.goal": "goal", "pipeline.summary": "pipeline_summary", "approvals.pending": "approvals",
    "forecasts.open": "forecasts", "product.delivers": "fit_signs", "market.company": "company_facts",
    "prospect.file": "prospect_file", "product.offer": "offer", "templates.approved": "templates",
    "product.claims": "claims", "product.limits": "limits", "calendar.free_slots": "free_slots",
    "inbound.reply": "reply", "product.delivery_channel": "delivery_channel", "system.order": "order_status",
    "owner.rules": "owner_rules", "owner.people": "owner_people", "person.answer": "answer",
    "pipeline.prospects": "prospects", "event.text": "event_text", "owner.edits": "owner_edits",
    "product.catalog": "catalog", "prospect.conversation": "conversation", "forecasts.scored": "forecasts_scored",
}


def tokens(text: str) -> int:
    """A rough count (4 characters a token); used for budgets, the same way every time."""
    return math.ceil(len(text) / 4)


def fit(text: str, max_tokens: int) -> tuple[str, bool]:
    if tokens(text) <= max_tokens:
        return text, False
    keep = max(0, max_tokens * 4 - len(CUT_MARK))
    return text[:keep] + CUT_MARK, True


def wrap_prospect_text(text: str) -> str:
    """A prospect's words as data: tags inside the text are neutralised so it cannot close the wrapper."""
    safe = text.replace("<", "‹").replace(">", "›")
    return f"<prospect_message>\n{safe}\n</prospect_message>"


@dataclass
class Context:
    instructions: str
    sources: dict[str, str] = field(default_factory=dict)
    manifest: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return tokens(self.instructions)


class _Slots(dict):
    def __missing__(self, key: str) -> str:
        return "(none)"


def build(rt: "Runtime", record: dict[str, Any], trigger: dict[str, Any]) -> Context:
    recipe = record.get("context_recipe", {})
    owner = rt.owner()
    product = rt.product_for(trigger)
    sources: dict[str, str] = {}
    manifest: list[dict[str, Any]] = []
    for s in recipe.get("sources", []):
        raw, version = _resolve(rt, s["source"], trigger, product)
        text, cut = fit(raw, s["max_tokens"])
        sources[s["source"]] = text
        manifest.append({"source": s["source"], "version": version, "tokens": tokens(text),
                         "budget": s["max_tokens"], "cut": cut})
    slots = _Slots({SLOT_FOR[k]: v for k, v in sources.items() if k in SLOT_FOR})
    slots.update(owner_name=owner["name"], owner_voice=owner["voice"], today=rt.clock.now(), trigger_kind=trigger.get("kind", ""),
                 product_name=(product or {}).get("name", "(none)"))
    instructions = record.get("instructions", "").format_map(slots)
    total = recipe.get("total_max_tokens")
    if total and tokens(instructions) > total:
        instructions, _ = fit(instructions, total)
        manifest.append({"source": "(whole context)", "tokens": tokens(instructions), "budget": total, "cut": True})
    return Context(instructions=instructions, sources=sources, manifest=manifest)


def answered(p: dict[str, Any]) -> str:
    """Whether their newest message has had an answer, so the lead need not guess it from two dates."""
    if not p["last_reply_at"]:
        return ""
    return ", answered" if (p["last_sent_at"] or "") >= p["last_reply_at"] else ", NOT answered yet: the conversation agent has it"


def _resolve(rt: "Runtime", source: str, trigger: dict[str, Any], product: dict | None) -> tuple[str, str]:
    store, owner = rt.store, rt.owner()
    pid = trigger.get("prospect_id")
    pver = f"{product['id']}@v{product['version']}" if product else "none"

    if source == "owner.goal":
        g = owner["goal"]
        return f"{g['target']} {g['measure']} in {g['period_weeks']} weeks", f"{owner['id']}@v{owner['version']}"
    if source == "pipeline.summary":
        counts: dict[str, int] = {}
        for p in store.prospects():
            k = f"{p['product_id'] or 'unassigned'}/{p['stage']}"
            counts[k] = counts.get(k, 0) + 1
        return json.dumps(counts, sort_keys=True), "store"
    if source == "pipeline.prospects":
        return "\n".join(f"- prospect_id {p['prospect_id']} (company {p['company']}): {p['stage']}, product {p['product_id'] or 'none'}, "
                         f"last sent {p['last_sent_at'] or 'never'}, last reply {p['last_reply_at'] or 'never'}{answered(p)}"
                         for p in store.prospects()) or "none yet", "store"
    if source == "owner.rules":
        current = [f"[{r['id']}] {r['text']}" for r in owner["rules"] if not r.get("replaced_by")]
        learned = [f"[from {m['value']['said_by']}] {m['value']['text']}"
                   for m in store.recall("business", "learned_rules")]
        return "\n".join([*learned, *current]), f"{owner['id']}@v{owner['version']}"
    if source == "event.text":
        return wrap_prospect_text(str(trigger["text"])) if trigger.get("text") else "nothing", f"event:{trigger.get('id')}"
    if source == "owner.people":
        return "\n".join(f"- {m['key']}: {m['value']}" for m in store.recall("business", "owner_people")) or "none", "store"
    if source == "person.answer":
        rows = [m for m in store.dump_memory() if m["scope"] == "business" and m["subject"].startswith("asked:")
                and m["value"] and not m["replaced_by"]]
        return "\n".join(f"- {m['source']} was asked: {m['value']['question']}\n  answered: {m['value']['answer']}"
                         for m in rows) or "(nothing asked yet)", "store"
    if source == "approvals.pending":
        rows = store.approvals("pending")
        return "\n".join(f"- {a['tool']} for {a['args'].get('prospect_id', '-')}: {'; '.join(a['reasons'][1:])}"
                         for a in rows) or "none", "store"
    if source in ("forecasts.open", "forecasts.scored"):
        scored = source == "forecasts.scored"
        rows = [m["value"] for m in store.recall("system", "forecasts") if ("actual" in m["value"]) == scored]
        return "\n".join(f"- {f['metric']} from {f['from']} to {f['by']}: expected {f['expected']}"
                         + (f", happened {f['actual']}" if scored else "") + f" (because: {f['because']})"
                         for f in rows[-6:]) or "none", "store"
    if source == "owner.edits":
        return owner_edits(store, trigger.get("agent", "")), "store"
    if source == "product.catalog":
        live = [p for p in rt.registry().products.values() if p["status"] == "live"]
        return "\n".join(f"{p['id']}: {p['delivers']['outcome']} For: {p['delivers']['for_whom']}\n"
                         + "\n".join(f"  - {s}" for s in p["delivers"]["fit_signs"]) for p in live), \
            ", ".join(f"{p['id']}@v{p['version']}" for p in live)
    if source == "prospect.conversation":
        return "\n".join(f"- {m['at']}: {_show(m['value'])}" for m in store.recall("prospect", pid)
                         if m["key"] in ("summary", "said")) or "none", "store"
    if source == "product.delivers":
        if not product:
            return "(no product)", pver
        return "\n".join(f"- {s}" for s in product["delivers"]["fit_signs"]), pver
    if source == "market.company":
        company = rt.services.market.company(trigger.get("company_id", ""))
        return json.dumps(company, sort_keys=True) if company else "(unknown company)", "market"
    if source == "prospect.file":
        return prospect_file(rt, pid), "store"
    if source == "product.offer":
        others = [p for p in rt.registry().products.values() if p["status"] == "live" and p is not product
                  and p["id"] != (product or {}).get("id")]
        return "\n\n".join([offer_text(product), *(offer_text(p) for p in others)]), pver
    if source == "templates.approved":
        tpls = rt.approved_templates()
        return "\n".join(f"- {k}: {v}" for k, v in tpls.items()) or "none approved yet", "store"
    if source == "product.claims":
        return "\n".join(f"[{c['id']}] {c['text']}" for c in (product or {}).get("claims", [])), pver
    if source == "product.limits":
        return "\n".join(f"[{x['id']}] {x['text']}" for x in (product or {}).get("limits", [])), pver
    if source == "calendar.free_slots":
        try:
            return ", ".join(rt.services.calendar.free_slots()[:5]) or "none", "calendar"
        except ServiceError:        # a calendar that is down must not stop an answer about something else
            return "the calendar cannot be read right now; offer no times", "calendar"
    if source == "inbound.reply":
        return wrap_prospect_text(str(trigger.get("text", ""))), f"inbound:{trigger.get('id')}"
    if source == "product.delivery_channel":
        ch = (product or {}).get("delivery_channel", {})
        return json.dumps(ch, sort_keys=True), pver
    if source == "system.order":
        rows = store.recall("system", f"order:{pid}")
        return json.dumps(rows[-1]["value"]) if rows else "no order yet", "store"
    raise KeyError(f"unknown context source {source}")


def owner_edits(store: Any, agent: str) -> str:
    """What the owner changed or refused in this agent's drafts, and lessons from scored forecasts, newest last."""
    rows = []
    for m in store.recall("business", f"owner_edit:{agent}")[-3:]:
        v = m["value"]
        rows.append(f"- The owner edited a draft{': ' + v['note'] if v.get('note') else ''}\n"
                    f"  you wrote: {_short(v.get('before'))}\n  the owner sent: {_short(v.get('after'))}")
    for m in store.recall("business", f"owner_refusal:{agent}")[-3:]:
        rows.append(f"- The owner refused a draft: {m['value']}")
    rows += [f"- Lesson: {m['value']}" for m in store.recall("business", f"lesson:{agent}")[-3:]]
    return "\n".join(rows) or "none yet"


def _short(text: Any, n: int = 700) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[:n] + " ..."


def prospect_file(rt: "Runtime", prospect_id: str | None) -> str:
    """One prospect only. Flags and commitments first, so a size cut never drops them."""
    p = rt.store.prospect(prospect_id) if prospect_id else None
    if not p:
        return "(no prospect)"
    lines = [f"person: {p['person']} ({p['role'] or 'role unknown'}) at {p['company']}",
             f"stage: {p['stage']}; opted out: {'YES: do not contact' if p['opted_out'] else 'no'}",
             f"messages sent since last reply: {p['follow_ups']}; last sent: {p['last_sent_at'] or 'never'}"]
    if who := rt._call_with(prospect_id):
        lines.append(f"{who}, a colleague, already has a call booked for this company: do not book another; they can join it")
    mem = rt.store.recall("prospect", prospect_id)
    for key, title in (("promised", "open commitments (keep these)"), ("facts", "publicly known facts"),
                       ("fit", "why they may need it (our own view, they did not say it)"),
                       ("pilot_request", "pilot they agreed to"), ("start_week", "agreed start week"),
                       ("refused_draft", "a draft that may not be sent, and why; write a different one"), ("asked", "asked for"),
                       ("summary", "summary of the conversation"), ("said", "recent messages")):
        items = [m for m in mem if m["key"] == key]
        if key == "said":
            items = items[-4:]
        if items:
            lines.append(f"{title}:")
            lines += [f"- {m['at']}: {_show(m['value'])}" for m in items]
    return "\n".join(lines)


def _show(value: Any) -> str:
    """A memory value for the context. Anything a prospect wrote is wrapped as data, wherever it appears."""
    if isinstance(value, dict) and value.get("by") == "them":
        return "they wrote: " + wrap_prospect_text(str(value.get("body", "")))
    if isinstance(value, dict) and value.get("by") == "us":
        return "we wrote: " + str(value.get("body", ""))
    return str(value)


def offer_text(product: dict | None) -> str:
    if not product:
        return "(no product)"
    lines = [f"{product['name']} (id {product['id']}, v{product['version']}): {product['delivers']['outcome']}",
             f"price: ${product['price']['amount_usd']:,} per {product['price']['unit']}"]
    if product.get("pilot"):
        pl = product["pilot"]
        if "units" in pl:
            lines.append(f"pilot: {pl['units']} x {product['price']['unit']} for ${pl['amount_usd']:,} over {pl['weeks']} weeks")
        else:       # never fill in a length or size the owner did not state
            lines.append(f"pilot: {pl.get('terms') or 'terms not stated, ask the owner'}, ${pl['amount_usd']:,}")
    if product["version"] > 1:
        last = product["lineage"][-1]
        what = re.match(r"changed the ([a-z ]+);", last["why"])
        lines.append(f"The owner changed the {what[1] if what else 'price or terms'} on {last['date']}; nothing else changed. "
                     "If an earlier message to this person shows the old one, say it has changed since and give the one "
                     "above. Never name the old amount.")
    lines.append("discounts: " + (", ".join(f"{d['percent']}% when {d['condition']}" for d in product["discounts_approved"])
                                  or "none; any request goes to the owner"))
    return "\n".join(lines)
