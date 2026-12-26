"""An owner's brief, read into registry entries.

The market week's owner sends a brief as text. A model reads it into fields; code then checks every field against
the text before an agent may use it: a claim needs a quote that is really there, and a price has to be a number the
text names. What passes becomes ordinary registry entries, validated like the ones kept in registries/.
"""
from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from opagent.policy import amounts_in
from opagent.registry import REGISTRY_DIR, RegistryError, load, read_yaml

BASE_OWNER = REGISTRY_DIR / "owners" / "owner-roman.yaml"
SHARED_RULES = {f"R{n}" for n in range(1, 14)} - {"R10"}    # R10 is about one of our own products
QUOTE = "The exact words of the text that say this, copied without changes."


def _obj(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _list(item: Any, **kw: Any) -> dict[str, Any]:
    return {"type": "array", "items": item, **kw}


STR, NUM = {"type": "string"}, {"type": "number"}
SAID = _obj(text=STR, quote={"type": "string", "description": QUOTE})
OPTIONAL_NUM = {"type": ["number", "null"]}

BRIEF_SCHEMA = _obj(
    owner_name=STR,
    voice={"type": "string", "description": "How messages should sound. Empty if the text does not say."},
    goal_target={"type": ["integer", "null"], "minimum": 1}, goal_measure=STR, goal_weeks={"type": ["integer", "null"], "minimum": 1},
    products=_list(_obj(
        id={"type": "string", "description": "The id the text gives it, like product-a. Empty if none."}, name=STR, outcome=STR, for_whom=STR, fit_signs=_list(STR), price_unit=STR, price_amount=NUM,
        pilot_amount=OPTIONAL_NUM,
        pilot_terms={"type": "string", "description": "What the pilot covers and how long it lasts, without its price: "
                     "the exact words of the text, copied without changes. Empty if not stated."},
        claims={**_list(SAID), "description": "What the product does, one fact each, only where the text gives evidence. Leave out what must not "
                "be claimed. Evidence about the business as a whole belongs to every product it is true of."},
        limits={**_list(SAID), "description": "What it does not do, or is not shown to do."}), minItems=1),
    rules={**_list(SAID), "description": "Every rule about contact, prices, discounts, approvals, wording, or orders."},
    min_days_between_messages={**OPTIONAL_NUM, "description": "Only if the text sets it."},
    max_follow_ups={**OPTIONAL_NUM, "description": "Only if the text sets it."},
    messages_need_approval={"type": "boolean", "description": "True only if the text says the owner approves ordinary messages before they are sent."},
    orders_need_approval={"type": "boolean", "description": "True only if the text says the owner approves every order, even at the listed price."},
    people=_list(_obj(id=STR, name=STR, role=STR, company=STR, address=STR,
                      side={"enum": ["prospect", "owner"], "description": "owner: works for the business that sells."},
                      facts={"type": "string", "description": "What the text says about them and their company's need, "
                             "size, backlog and budget. Empty if nothing."})),
)
BRIEF_SYSTEM = """You read a business owner's brief and the records of the services that came with it, and record what \
they say. Record only what the text says; never fill a gap with a guess. Copy ids and addresses exactly. For a field \
the text does not cover, use an empty string, an empty list or null."""

CHANGE_SCHEMA = _obj(
    prices=_list(_obj(product_id=STR, which={"enum": ["price", "pilot"]}, amount=NUM)),
    rules=_list(_obj(text=STR, replaces={"type": ["string", "null"], "description": "The id of a rule this replaces."})),
    min_days_between_messages=OPTIONAL_NUM, max_follow_ups=OPTIONAL_NUM)
CHANGE_SYSTEM = """The owner of a business changed something. Record exactly what changes, using the ids you are \
given. Record nothing the message does not say. A rule that is new has no `replaces`."""


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text).lower().strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-") or "x"


def _whole(value: float, what: str) -> int:
    if value != int(value):
        raise RegistryError(f"{what} is {value}; the registry holds whole amounts")
    return int(value)


def in_dollars(value: float | None, text: str) -> float | None:
    """A price a model copied from the text in cents ("$5,000 (500000 cents)"), as dollars. Both numbers are in the text,
    so the check that a price is really there cannot tell them apart."""
    if value is None or float(value) in amounts_in(text):
        return value
    cents = {float(n.replace(",", "")) for pair in re.findall(r"(\d[\d,]*) cents|_cents\W+(\d[\d,]*)", text) for n in pair if n}
    return value / 100 if float(value) in cents else value


def _named(value: float, text: str) -> bool:
    """The number is in the text, as money or as a plain number."""
    plain = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text) if n.strip(",")}
    return float(value) in amounts_in(text) | plain


def evidence_id(quote: str, text: str) -> str | None:
    """The catalogue id (`ev-ci-gate`) on the line the quote is from."""
    want = _norm(quote)
    for line in text.splitlines():
        got = re.search(r"\bev-[a-z0-9-]+", line)
        if got and want and (want in _norm(line) or _norm(line) in want):
            return got[0]
    return None


def write_entries(found: dict[str, Any], text: str, run_id: str, day: str, registry_dir: Path, takes_orders: bool) -> list[str]:
    """`takes_orders`: the market has a delivery service, so a pilot is ordered there, not handed to the owner.
    Write the brief as registry entries under `registry_dir` and validate them. Returns what was left out and why.
    Raises RegistryError when a price is not in the text or the entries do not fit their schemas."""
    problems: list[str] = []
    body = _norm(text)

    def backed(items: list[dict[str, str]], what: str) -> list[dict[str, str]]:
        keep = []
        for it in items:
            if _norm(it["quote"]) and _norm(it["quote"]) in body:
                keep.append(it)
            else:
                problems.append(f"{what} left out, its quote is not in the brief: {it['text']}")
        return keep

    catalogue = bool(re.search(r"\bev-[a-z0-9]", text))

    def claims(p: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for c in backed(p["claims"], "claim"):
            file = evidence_id(c["quote"], text) if catalogue else None
            if catalogue and not file:
                problems.append(f"claim left out, no evidence file is named for it: {c['text']}")
                continue
            out.append({"id": f"C{len(out) + 1}", "text": c["text"], "evidence": [*([file] if file else []), c["quote"]]})
        return out

    def terms(p: dict[str, Any]) -> dict[str, str]:
        if not p["pilot_terms"]:
            return {}
        if _norm(p["pilot_terms"]) in body:
            return {"terms": p["pilot_terms"]}
        problems.append(f"pilot terms left out, not the brief's words: {p['pilot_terms']}")
        return {}

    shutil.rmtree(registry_dir, ignore_errors=True)
    for sub in ("schemas", "agents"):
        shutil.copytree(REGISTRY_DIR / sub, registry_dir / sub)
    (registry_dir / "owners").mkdir()
    (registry_dir / "products").mkdir()
    oid = "owner-" + _slug(found["owner_name"] or "market")
    source = {"repo": f"simhours-run:{run_id}", "commit": hashlib.sha256(text.encode()).hexdigest()[:40]}
    lineage = [{"version": 1, "date": day, "by": oid, "why": "read from the owner's brief"}]

    if takes_orders:
        relax(registry_dir / "agents", [t for t, needed in (("send_message_new_wording", found["messages_need_approval"]),
                                                             ("submit_order", found["orders_need_approval"])) if not needed])
    for p in found["products"]:
        p = p | {k: in_dollars(p[k], text) for k in ("price_amount", "pilot_amount")}
        for what, amount in (("price", p["price_amount"]), ("pilot price", p["pilot_amount"])):
            if amount is not None and not _named(amount, text):
                raise RegistryError(f"{p['name']}: the {what} {amount} is not in the brief")
        entry = {
            "id": _slug(p["id"] or p["name"]) if (p["id"] or p["name"])[:1].isalpha() else "p-" + _slug(p["name"]),
            "version": 1, "status": "live", "owner": oid, "name": p["name"],
            "delivers": {"outcome": p["outcome"], "for_whom": p["for_whom"], "fit_signs": p["fit_signs"] or [p["for_whom"]]},
            "price": {"unit": p["price_unit"], "amount_usd": _whole(p["price_amount"], "the price")},
            "pilot": None if p["pilot_amount"] is None else {
                "amount_usd": _whole(p["pilot_amount"], "the pilot price"), **terms(p)},
            "discounts_approved": [], "evidence_source": source,
            "claims": claims(p),
            "limits": [{"id": f"L{n}", "text": c["text"], "evidence": [c["quote"]]}
                       for n, c in enumerate(backed(p["limits"], "limit"), 1)],
            "delivery_channel": {"type": "factory_v1", "tools": ["submit_order", "order_status"]}
            if takes_orders else {"type": "owner_handoff"},
            "capacity": {"pilots_at_once": 1}, "lineage": lineage}
        _write(registry_dir / "products" / f"{entry['id']}.yaml", entry)

    base = read_yaml(BASE_OWNER)
    not_here = set() if not takes_orders else {r for r, needed in (
        ("R5", found["messages_need_approval"]), ("R6", found["orders_need_approval"])) if not needed}
    rules = [{**r, "owner": oid, "since": day} for r in base["rules"] if r["id"] in SHARED_RULES - not_here]
    rules += [{"id": f"R{100 + n}", "text": r["text"], "scope": "business", "owner": oid, "since": day,
               "enforced_by": "instructions"} for n, r in enumerate(backed(found["rules"], "rule"), 1)]
    owner = {**base, "id": oid, "version": 1, "name": found["owner_name"] or "the owner", "contact": "the approval queue",
             "goal": {"measure": found["goal_measure"], "target": found["goal_target"] or 1, "period_weeks": found["goal_weeks"] or 4},
             "voice": found["voice"] or base["voice"], "rules": rules, "lineage": lineage}
    set_cadence(owner, found)
    _write(registry_dir / "owners" / f"{oid}.yaml", owner)
    load(registry_dir)
    return problems


def relax(agents: Path, tools: list[str]) -> None:
    """This owner decides exceptions only, so what our own owner approves one by one is done and reported here. The
    policy's content checks (opt-outs, prices, claims, discounts) stay as they are."""
    for path in agents.glob("*.yaml"):
        entry = read_yaml(path)
        hit = [t for t in entry.get("tools", []) if t["name"] in tools and t["tier"] == "wait_for_approval"]
        for t in hit:
            t.update(tier="act_and_tell", note="this owner approves exceptions only")
        if hit:
            _write(path, entry)


def set_cadence(owner: dict[str, Any], found: dict[str, Any]) -> None:
    days, most = found["min_days_between_messages"], found["max_follow_ups"]
    if days is not None or most is not None:
        old = owner.get("cadence") or {"min_days_between_messages": 3, "max_follow_ups": 2}
        owner["cadence"] = {"min_days_between_messages": old["min_days_between_messages"] if days is None else days,
                            "max_follow_ups": old["max_follow_ups"] if most is None else int(most)}


def change_text(message: str, registry_dir: Path) -> str:
    reg = load(registry_dir)
    products = [f"- {p['id']}: {p['name']}, ${p['price']['amount_usd']} per {p['price']['unit']}"
                + (f", pilot ${p['pilot']['amount_usd']}" if p.get("pilot") else "") for p in reg.products.values()]
    rules = [f"- {r['id']}: {r['text']}" for o in reg.owners.values() for r in o["rules"] if not r.get("replaced_by")]
    return "Products now:\n" + "\n".join(products) + "\n\nRules now:\n" + "\n".join(rules) + \
        f"\n\nThe owner's message:\n{message}"


def write_change(found: dict[str, Any], message: str, day: str, registry_dir: Path) -> None:
    """Apply an owner's change as new versions of the entries it touches. All of it is written, or none."""
    reg = load(registry_dir)
    changed: dict[Path, dict[str, Any]] = {}

    def bump(kind: str, entry: dict[str, Any], what: str) -> None:
        path = registry_dir / kind / f"{entry['id']}.yaml"
        if path in changed:
            entry["lineage"][-1]["why"] = entry["lineage"][-1]["why"].replace("changed the ", f"changed the {what} and ", 1)
        else:
            entry["version"] += 1
            entry["lineage"].append({"version": entry["version"], "date": day, "by": next(iter(reg.owners)),
                                     "why": f"changed the {what}; the owner's message: {message[:200]}"})
        changed[path] = entry

    for p in found["prices"]:
        p = p | {"amount": in_dollars(p["amount"], message)}
        product = reg.products.get(p["product_id"])
        if not product or not _named(p["amount"], message):
            raise RegistryError(f"cannot apply the price change {p}: unknown product, or not in the message")
        field = product["pilot"] if p["which"] == "pilot" else product["price"]
        if field is None:
            raise RegistryError(f"{p['product_id']} has no pilot to price")
        field["amount_usd"] = _whole(p["amount"], "the price")
        bump("products", product, "pilot price" if p["which"] == "pilot" else "price")
    owner = next(iter(reg.owners.values()))
    if found["rules"] or found["min_days_between_messages"] is not None or found["max_follow_ups"] is not None:
        ids = {r["id"]: r for r in owner["rules"]}
        for r in found["rules"]:
            new = f"R{max(int(i[1:]) for i in ids) + 1}" if max(int(i[1:]) for i in ids) >= 100 else "R101"
            ids[new] = {"id": new, "text": r["text"], "scope": "business", "owner": owner["id"], "since": day,
                        "enforced_by": "instructions"}
            owner["rules"].append(ids[new])
            # A rule kept by code stays: a message can add to it, not switch it off.
            if r["replaces"] in ids and int(r["replaces"][1:]) >= 100:
                ids[r["replaces"]]["replaced_by"] = new
        set_cadence(owner, found)
        bump("owners", owner, "rules")
    if not changed:
        raise RegistryError("the owner's message was read as changing nothing")
    before = {path: path.read_text() for path in changed}
    try:
        for path, entry in changed.items():
            _write(path, entry)
        load(registry_dir)
    except Exception:
        for path, old in before.items():
            path.write_text(old)
        raise


def _write(path: Path, entry: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))
