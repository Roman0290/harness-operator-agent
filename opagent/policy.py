"""The policy check: every proposed action gets a tier before it runs.

tier = the stricter of (the tool's tier in the agent record, the tier the action's content calls for).
A tool missing from the record is `never`. The content checks are code, not prompt text, so they hold on the
fortieth message too (RULES R1-R4, R7, R11).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

TIERS = ("act", "act_and_tell", "wait_for_approval", "never")
_RANK = {t: i for i, t in enumerate(TIERS)}

# Tools that contact a prospect (directly or by acting on their behalf).
CONTACT_TOOLS = {"send_message_template", "send_message_new_wording", "send_reply",
                 "send_reply_with_discount_or_unlisted_claim", "book_call", "notify_customer_status",
                 "submit_order", "handoff_to_owner"}
MESSAGE_TOOLS = {"send_message_template", "send_message_new_wording", "send_reply",
                 "send_reply_with_discount_or_unlisted_claim", "notify_customer_status"}
OUTREACH_TOOLS = {"send_message_template", "send_message_new_wording"}

CLAIM_REF = re.compile(r"\[(C\d+)\]")
MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")
DISCOUNT = re.compile(r"\b(discount\w*|\d+\s?%\s?off|percent off|price cut|reduced price|special price|cheaper)\b", re.I)

MIN_DAYS_BETWEEN_OUTREACH = 3     # RULES R7
MAX_FOLLOW_UPS = 2                # RULES R7


@dataclass
class Decision:
    tier: str
    reasons: list[str] = field(default_factory=list)

    @property
    def runs_now(self) -> bool:
        return self.tier in ("act", "act_and_tell")


@dataclass
class PolicyContext:
    now: str
    product: dict[str, Any] | None = None
    prospect: dict[str, Any] | None = None
    approved_templates: dict[str, str] = field(default_factory=dict)
    free_slots: list[str] = field(default_factory=list)


def stricter(a: str, b: str) -> str:
    return a if _RANK[a] >= _RANK[b] else b


def allowed_amounts(product: dict[str, Any]) -> set[float]:
    """Money a message may name: the price, the pilot price, approved discounts' results, and amounts the
    product's own claims and limits state (e.g. a measured cost)."""
    amounts = {float(product["price"]["amount_usd"])}
    if product.get("pilot"):
        amounts.add(float(product["pilot"]["amount_usd"]))
    for d in product.get("discounts_approved", []):
        amounts.add(round(product["price"]["amount_usd"] * (100 - d["percent"]) / 100, 2))
    for item in [*product["claims"], *product["limits"]]:
        amounts |= {_num(m) for m in MONEY.findall(item["text"])}
    return amounts


def _num(text: str) -> float:
    return float(text.replace(",", ""))


def decide(record: dict[str, Any], tool: str, args: dict[str, Any], ctx: PolicyContext) -> Decision:
    tools = {t["name"]: t["tier"] for t in record.get("tools", [])}
    if tool not in tools:
        return Decision("never", [f"tool {tool} is not in agent {record['identity']['id']}'s record"])
    tier, reasons = tools[tool], [f"record tier for {tool}: {tools[tool]}"]

    def escalate(to: str, why: str) -> None:
        nonlocal tier
        tier = stricter(tier, to)
        reasons.append(why)

    p = ctx.prospect
    if tool in CONTACT_TOOLS:
        if p is None:
            escalate("never", "no prospect record for this contact")
        elif p["opted_out"]:
            escalate("never", "R1: the prospect asked to be left alone")

    if tool in MESSAGE_TOOLS:
        body = str(args.get("body", ""))
        product = ctx.product
        if product is None:
            escalate("never", "R2: a message must name the product it is about")
        else:
            known = {c["id"] for c in product["claims"]}
            unknown = sorted(set(CLAIM_REF.findall(body)) - known)
            if unknown:
                escalate("never", f"R2: cites claims not in {product['id']}'s list: {unknown}")
            amounts = {_num(m) for m in MONEY.findall(body)}
            bad = sorted(amounts - allowed_amounts(product))
            if bad:
                escalate("never", f"R3: names amounts the registry does not approve: {bad}")
        if DISCOUNT.search(body):
            escalate("wait_for_approval", "R4: mentions a discount; the owner decides")

    if tool == "send_message_template":
        tid = args.get("template_id")
        if tid not in ctx.approved_templates:
            escalate("wait_for_approval", f"R5: template {tid!r} is not approved")

    if tool in OUTREACH_TOOLS and p is not None:
        replied_since = p.get("last_reply_at") and (not p.get("last_sent_at") or p["last_reply_at"] >= p["last_sent_at"])
        if p.get("last_sent_at") and not replied_since:
            gap = _days(p["last_sent_at"], ctx.now)
            if gap < MIN_DAYS_BETWEEN_OUTREACH:
                escalate("never", f"R7: last message {gap:.1f} days ago, under {MIN_DAYS_BETWEEN_OUTREACH}")
            if p.get("follow_ups", 0) >= MAX_FOLLOW_UPS:
                escalate("never", f"R7: {p['follow_ups']} follow-ups with no reply")

    if tool == "book_call" and args.get("slot") not in ctx.free_slots:
        escalate("never", f"R11: slot {args.get('slot')!r} is not free in the owner's calendar")

    if tool == "submit_order":
        ch = (ctx.product or {}).get("delivery_channel", {})
        if ch.get("type") != "factory_v1":
            escalate("never", "submit_order needs a factory_v1 delivery channel")

    if tool == "handoff_to_owner":
        ch = (ctx.product or {}).get("delivery_channel", {})
        if ch.get("type") != "owner_handoff":
            escalate("never", "handoff_to_owner is only for owner_handoff products")

    return Decision(tier, reasons)


def _days(earlier: str, later: str) -> float:
    return (datetime.fromisoformat(later) - datetime.fromisoformat(earlier)) / timedelta(days=1)
