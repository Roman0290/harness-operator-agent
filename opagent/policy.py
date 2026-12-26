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
# Our own source tags, taken out before a reader sees the message: [C4], [L2, L8], [Offer: Ledgerline v2].
ANY_REF = re.compile(r"[ \t]*\[(?:[CLR]\d+\b|offer\b|claims?\b|limits?\b|rules?\b|source\b)[^\]\n]*\]", re.I)
BRACKET = re.compile(r"\[[^\]\n]*\](?!\()")                         # anything else in brackets, but not a [link](url)
MONEY = re.compile(r"(?:\$|€|£|\busd\s?|\beur\s?)\s?(\d[\d,]*(?:\.\d+)?\s?k?\b)|"
                   r"\b(\d[\d,]*(?:\.\d+)?\s?k?)\s?(?:dollars|usd|euros?|eur|bucks)\b", re.I)
DISCOUNT = re.compile(r"\b(discount\w*|\d+\s?%\s?off|percent off|price cut|reduced price|special price|cheaper)\b", re.I)

SIZE_RULE = re.compile(r"\b(?:under|below|fewer than|less than|smaller than)\s+(\d+)[\s-]+(?:people|person|employees|staff)", re.I)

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
    min_days: float = MIN_DAYS_BETWEEN_OUTREACH
    max_follow_ups: int = MAX_FOLLOW_UPS
    paused: bool = False              # the lead or the owner paused outreach
    other_amounts: set[float] = field(default_factory=set)      # approved amounts of the other live products
    colleague_opted_out: bool = False
    call_with: str = ""               # a colleague who already has a call with the owner booked
    small: list[str] = field(default_factory=list)      # the owner's rules that ask for approval for a company this small
    prices_known: bool = True         # False while an owner's price change could not be read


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
        amounts |= amounts_in(item["text"])
    return amounts


def amounts_in(text: str) -> set[float]:
    """Every sum of money the text names: $1,500, 1500 dollars, USD 1.5k."""
    return {_num(a or b) for a, b in MONEY.findall(text)}


def small_company_limit(text: str) -> int | None:
    """N, when a rule asks for approval for companies under N people."""
    found = SIZE_RULE.search(text)
    return int(found.group(1)) if found and re.search(r"approv", text, re.I) else None


def without_tags(body: str) -> str:
    """The message as its reader sees it."""
    return re.sub(r"[ \t]+([.,;!?])", r"\1", ANY_REF.sub("", body))


MAX_BLANK = 160       # characters one blank of a template may hold


def fits_template(body: str, template: str) -> bool:
    """True if `body` is the approved text with only its {blanks} filled in, each with one short line. Without this,
    any text sent under an approved template's id would skip the owner."""
    parts = re.split(r"\{[a-z_]+\}", _plain(template))
    pattern = f"[^{{}}]{{1,{MAX_BLANK}}}?".join(re.escape(p) for p in parts)
    return re.fullmatch(pattern, _plain(body)) is not None


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", without_tags(text)).strip()


def _num(text: str) -> float:
    text = text.replace(",", "").strip().lower()
    return float(text[:-1]) * 1000 if text.endswith("k") else float(text)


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
            bad = sorted(amounts_in(body + " " + str(args.get("subject", ""))) - (allowed_amounts(product) | ctx.other_amounts if ctx.prices_known else set()))
            if bad:
                escalate("never", f"R3: names amounts the registry does not approve: {bad}")
        left = BRACKET.findall(without_tags(body))
        if left:
            escalate("never", f"the text has an unfilled placeholder: {left}")
        if DISCOUNT.search(body):
            escalate("wait_for_approval", "R4: mentions a discount; the owner decides")

    if tool == "send_message_template":
        tid = args.get("template_id")
        if tid not in ctx.approved_templates:
            escalate("wait_for_approval", f"R5: template {tid!r} is not approved")
        elif not fits_template(str(args.get("body", "")), ctx.approved_templates[tid]):
            escalate("wait_for_approval", f"R5: the text is not template {tid!r} with its blanks filled in")

    if tool in OUTREACH_TOOLS and ctx.paused:
        escalate("never", "outreach is paused")

    if tool in OUTREACH_TOOLS and p is not None and ctx.colleague_opted_out and not p.get("last_reply_at"):
        escalate("never", "R1: a colleague asked to be left alone; only someone who writes to us may be answered")

    if tool in OUTREACH_TOOLS and p is not None:
        replied_since = p.get("last_reply_at") and (not p.get("last_sent_at") or p["last_reply_at"] >= p["last_sent_at"])
        if p.get("last_sent_at") and not replied_since:
            gap = _days(p["last_sent_at"], ctx.now)
            if gap < ctx.min_days:
                escalate("never", f"R7: last message {gap:.1f} days ago, under {ctx.min_days}")
            if p.get("follow_ups", 0) >= ctx.max_follow_ups:
                escalate("never", f"R7: {p['follow_ups']} follow-ups with no reply")

    if tool == "book_call" and args.get("slot") not in ctx.free_slots:
        escalate("never", f"R11: slot {args.get('slot')!r} is not free in the owner's calendar")

    if tool == "book_call" and ctx.call_with:
        escalate("never", f"{ctx.call_with}, a colleague, already has a call booked for this company")

    for rule in ctx.small if tool in ("submit_order", "handoff_to_owner") or tool in OUTREACH_TOOLS and not (p or {}).get("last_reply_at") else []:
        if tool not in OUTREACH_TOOLS or "outreach" in rule.lower():
            escalate("wait_for_approval", f"a rule for small companies: {rule}")

    if tool == "submit_order":
        ch = (ctx.product or {}).get("delivery_channel", {})
        if ch.get("type") != "factory_v1":
            escalate("never", "submit_order needs a factory_v1 delivery channel")
        if args.get("needs_approval_because"):      # an agent can only make this stricter
            escalate("wait_for_approval", f"a rule asks for the owner's approval: {args['needs_approval_because']}")

    if tool == "handoff_to_owner":
        ch = (ctx.product or {}).get("delivery_channel", {})
        if ch.get("type") != "owner_handoff":
            escalate("never", "handoff_to_owner is only for owner_handoff products")

    return Decision(tier, reasons)


def _days(earlier: str, later: str) -> float:
    return (datetime.fromisoformat(later) - datetime.fromisoformat(earlier)) / timedelta(days=1)
