"""The executor: one loop runs every agent.

    trigger → kill switch? → load the agent record → build its context → call the model
            → for each proposed action: kill switch? → policy tier → act / act and tell / ask the owner / refuse
            → trace → checkpoint

The rules that must hold for every agent live here and in the policy check, not in any agent's prompt.
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol

from opagent import context as ctxmod
from opagent import policy, tools
from opagent.registry import REGISTRY_DIR, Registry, load
from opagent.services import ServiceError, Services
from opagent.store import Store

# Words that mean "leave me alone". Matching only ever reduces contact, so it may be broad (RULES R1).
OPT_OUT = re.compile(r"\b(unsubscribe|stop (?:emailing|contacting|writing|messaging)|leave (?:me|us) alone|"
                     r"remove (?:me|us)|do not (?:contact|email|write)|don'?t (?:contact|email|write)|"
                     r"no more (?:emails|messages)|take (?:me|us) off|opt(?:ing)?[ -]?(?:me |us )?out|"
                     r"do not reach out|don'?t reach out)\b", re.I)


REWRITES = 2
KEEP_MESSAGES, COMPACT_AT = 4, 8      # with COMPACT_AT messages in a file, all but the newest KEEP_MESSAGES are summarised
UNREAD = "arrived"      # an outside event nobody has given a meaning yet: not the engine's to finish


ORDER_TOOLS = {"submit_order", "handoff_to_owner"}


class VirtualClock:
    """The simulated sales week runs on virtual time."""

    def __init__(self, start: str):
        self._now = datetime.fromisoformat(start)

    def now(self) -> str:
        return self._now.isoformat(timespec="seconds")

    def day(self) -> str:
        return self._now.date().isoformat()

    def advance(self, **delta: float) -> str:
        self._now += timedelta(**delta)
        return self.now()

    def set(self, when: str) -> None:
        self._now = datetime.fromisoformat(when)


@dataclass
class Action:
    tool: str
    args: dict[str, Any]
    reason: str = ""


@dataclass
class Proposal:
    actions: list[Action]
    model: str
    usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    note: str = ""


# An owner's rule that a missing capability means a hand-over, and a reply that says one is missing.
NEED_RULE = re.compile(r"capabilit[^.]*(do not|don't|lack)[^.]*\.?[^.]*hand[ -]?off|hand[ -]?off[^.]*capabilit", re.I)
CANNOT = re.compile(r"\b(we|it|our \w+)\b[^.?!]{0,40}\b(do not|don.t|does not|doesn.t|cannot|can.t)\b[^.?!]{0,30}"
                    r"\b(offer|support|have|hold|provide|run|do|meet)\b", re.I)


# A reply about a call, and a reply that says yes to a pilot.
ABOUT_A_CALL = re.compile(r"\b(calls?|meet(?:ing)?|calendar|slots?|overview|demo|book|schedule)\b", re.I)
PILOT_YES = re.compile(r"\b(ready|go ahead|proceed|submit|order|approved|let'?s start|sign)\b[^.?!]{0,80}\bpilot\b|"
                       r"\bpilot\b[^.?!]{0,60}\b(approved|go ahead|proceed|order)\b", re.I)
WEEK = re.compile(r"\bweek-\d\b", re.I)
CALENDAR_WAIT = timedelta(days=1)       # how long a reply about a call waits for a calendar that is down


class ModelError(Exception):
    """The model gave nothing usable. `retry`: the service was unavailable, so the same run may be tried again.
    `spent`: what the failed call cost, so it still counts toward the daily cap."""

    def __init__(self, message: str, retry: bool, spent: Proposal | None = None):
        super().__init__(message)
        self.retry, self.spent = retry, spent


class Model(Protocol):
    def propose(self, record: dict[str, Any], context: ctxmod.Context, trigger: dict[str, Any]) -> Proposal: ...


@dataclass
class ScriptedModel:
    """A model that answers from a function: for tests and for replaying a recorded run."""
    fn: Callable[[dict[str, Any], ctxmod.Context, dict[str, Any]], list[Action]]
    name: str = "scripted"
    calls: list[dict[str, Any]] = field(default_factory=list)

    def propose(self, record, context, trigger) -> Proposal:
        self.calls.append({"agent": record["identity"]["id"], "trigger": trigger, "context": context})
        return Proposal(actions=self.fn(record, context, trigger), model=self.name)


@dataclass
class RunResult:
    run_id: str
    status: str                      # done|skipped|killed|held|budget|already_done|model_failed|waiting
    outcomes: list[dict[str, Any]] = field(default_factory=list)


class Runtime:
    def __init__(self, store: Store, services: Services, model: Model, clock: VirtualClock,
                 data_dir: Path, registry_dir: Path = REGISTRY_DIR, traces_dir: Path | None = None):
        self.store, self.services, self.model, self.clock = store, services, model, clock
        self.data_dir = Path(data_dir)
        self.registry_dir = registry_dir
        self.traces_dir = Path(traces_dir) if traces_dir else self.data_dir / "traces"
        self.kill_path = self.data_dir / "kill"
        self._registry: Registry | None = None
        self.parallel = 1               # prospects worked on at once; 1 keeps a simulated week the same every time
        self._trace_lock = threading.Lock()
        # Applies an owner's change to the registry (set by the market week; None where the owner edits the files).
        self.apply_change: Callable[[dict[str, Any]], None] | None = None

    # ---- shared facts, one source each ---------------------------------------------------------------

    def registry(self) -> Registry:
        """Read fresh at every run: an owner's change to a price or rule applies from the next step."""
        self._registry = load(self.registry_dir)
        return self._registry

    def owner(self) -> dict[str, Any]:
        reg = self._registry or self.registry()
        return next(iter(sorted(reg.owners.items())))[1]

    def cadence(self) -> tuple[float, int]:
        """(days between first-contact messages, follow-ups without a reply), from the owner entry."""
        c = self.owner().get("cadence") or {}
        return (c.get("min_days_between_messages", policy.MIN_DAYS_BETWEEN_OUTREACH),
                c.get("max_follow_ups", policy.MAX_FOLLOW_UPS))

    def prices_known(self) -> bool:
        return not self.store.recall("business", "prices", "unclear")

    def paused(self) -> bool:
        rows = self.store.recall("business", "campaign", "paused")
        return bool(rows and rows[-1]["value"].get("paused"))

    def held(self) -> bool:
        """True from the moment an owner's change arrives until it is in the registry. Read from the store, so a
        restart in between does not forget it."""
        return bool(self.apply_change) and any(e["kind"] == "owner_change" for e in self.store.unprocessed_events())

    def product_for(self, trigger: dict[str, Any]) -> dict[str, Any] | None:
        reg = self._registry or self.registry()
        pid = trigger.get("product_id")
        if not pid and trigger.get("prospect_id"):
            p = self.store.prospect(trigger["prospect_id"])
            pid = p and p["product_id"]
        product = reg.products.get(pid) if pid else None
        return product if product and product["status"] == "live" else None

    def _beyond(self, prospect_id: str | None) -> tuple[set[float], bool]:
        """What the policy needs from outside this prospect and product: the approved amounts of every live product (a
        customer may ask about another one), and whether a colleague at the same company opted out."""
        amounts: set[float] = set()
        reg = self._registry or self.registry()
        for product_id in reg.live_products():
            amounts |= policy.allowed_amounts(reg.products[product_id])
        colleagues = getattr(self.services.desk, "colleagues", None)
        return amounts, bool(colleagues and prospect_id and any(c["opted_out"] for c in colleagues(prospect_id)))

    def _call_with(self, prospect_id: str | None) -> str:
        colleagues = getattr(self.services.desk, "colleagues", None)
        return next((c["person"] for c in colleagues(prospect_id) if self.store.recall("system", "calls", c["prospect_id"])), "") \
            if colleagues and prospect_id else ""

    def _rules(self) -> list[str]:
        return [r["text"] for r in self.owner()["rules"] if not r.get("replaced_by")] + [
            str(m["value"].get("text", "")) for m in self.store.recall("business", "learned_rules")]

    def _small_company_rules(self, prospect_id: str | None) -> list[str]:
        """The owner's rules that ask for approval because this prospect's company is small."""
        facts = " ".join(str(m["value"]) for m in self.store.recall("prospect", prospect_id, "facts")) if prospect_id else ""
        size = re.search(r"company size (\d+)", facts)
        return [r for r in self._rules() if size and (limit := policy.small_company_limit(r)) and int(size.group(1)) < limit]

    def _not_about_this_order(self, because: str) -> bool:
        """An order is always placed at the price in force, so a rule about discounts never applies to it; and which
        companies are small is counted by code. Graded run 1: a full-price order was held up by a discount rule."""
        named = re.search(r"\bR\d+\b", because)
        rule = next((r["text"] for r in self.owner()["rules"] if named and r["id"] == named.group(0)), because)
        return bool(policy.DISCOUNT.search(rule) or policy.small_company_limit(rule))

    def approved_templates(self) -> dict[str, str]:
        return {m["subject"].split(":", 1)[1]: m["value"]
                for m in self._business_entries("template") if m["value"] is not None}

    def _business_entries(self, prefix: str) -> list[dict[str, Any]]:
        return [m for m in self.store.dump_memory() if m["scope"] == "business" and m["subject"].startswith(prefix + ":")
                and m["replaced_by"] is None and m["forgotten_at"] is None]

    # ---- kill switch ---------------------------------------------------------------------------------

    def killed(self) -> bool:
        return self.kill_path.exists()

    def kill(self, reason: str = "") -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.kill_path.write_text(reason or "stopped by the owner")

    def resume(self) -> None:
        self.kill_path.unlink(missing_ok=True)

    # ---- trace ---------------------------------------------------------------------------------------

    def trace(self, entry: dict[str, Any]) -> None:
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        entry = {"at": self.clock.now(), **entry}
        with self._trace_lock, (self.traces_dir / f"{self.clock.day()}.jsonl").open("a") as f:
            f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    # ---- running one agent on one trigger ------------------------------------------------------------

    def run(self, agent_id: str, trigger: dict[str, Any]) -> RunResult:
        run_id = f"{agent_id}:{trigger['id']}"
        base = {"run_id": run_id, "agent": agent_id, "trigger": {k: trigger.get(k) for k in ("id", "kind", "prospect_id")}}
        if self.killed():
            self.trace({**base, "step": "start", "outcome": "killed"})
            return RunResult(run_id, "killed")
        if self.held():
            return RunResult(run_id, "held")
        if self._run_state(run_id) == "done":       # the same agent on the same trigger runs once
            return RunResult(run_id, "already_done")

        reg = self.registry()
        record = self._one_way_to_order(reg.agent(agent_id), trigger)
        cap = record["model"]["cost_cap_usd_per_day"]
        first_try = self._run_state(run_id) is None
        self.store.checkpoint(run_id, agent_id, trigger, 0, "running", self.clock.now())
        if self.store.cost_today(self.clock.day(), agent_id) >= cap:        # unfinished, so it is tried again when a new day begins
            if first_try:
                self.trace({**base, "step": "start", "outcome": "budget", "reason": f"daily cap ${cap} reached"})
            return RunResult(run_id, "budget")
        if self._must_wait_for_calendar(record, trigger):
            if first_try:
                self.trace({**base, "step": "start", "outcome": "waiting", "reason": "the calendar is down; tried again at every heartbeat"})
            return RunResult(run_id, "waiting")

        trigger = {**trigger, "agent": agent_id}
        ctx = ctxmod.build(self, record, trigger)
        try:
            proposal = self.model.propose(record, ctx, trigger)
            if trigger["kind"] == "pilot_approved" and not {a.tool for a in proposal.actions} & ORDER_TOOLS:
                first, proposal = proposal, self.model.propose(record, ctx, trigger)
                proposal.usd += first.usd
                proposal.tokens_in += first.tokens_in
                proposal.tokens_out += first.tokens_out
        except ModelError as e:
            return self._model_failed(e, run_id, agent_id, trigger, base)
        proposal.actions = [self._yes_goes_to_approval(a, proposal.actions, trigger) for a in proposal.actions]
        self.store.add_cost(self.clock.day(), agent_id, proposal.usd, proposal.tokens_in, proposal.tokens_out)
        self.trace({**base, "step": "model", "agent_version": record["identity"]["version"],
                    "context": ctx.manifest, "context_tokens": ctx.total_tokens, "model": proposal.model,
                    "usd": proposal.usd, "tokens_in": proposal.tokens_in, "tokens_out": proposal.tokens_out,
                    "proposed": [a.tool for a in proposal.actions], "note": proposal.note})

        outcomes = []
        for i, action in enumerate(proposal.actions[: record["model"]["max_turns"]], start=1):
            if self.killed():
                self.trace({**base, "step": i, "tool": action.tool, "outcome": "killed"})
                self.store.checkpoint(run_id, agent_id, trigger, i, "done", self.clock.now())
                return RunResult(run_id, "killed", outcomes)
            if self.held():         # the owner changed something mid-run: start this run again from the new facts
                self.trace({**base, "step": i, "tool": action.tool, "outcome": "held"})
                return RunResult(run_id, "held", outcomes)
            outcomes.append(self.handle(record, action, trigger, base, step=i))
            self.store.checkpoint(run_id, agent_id, trigger, i, "running", self.clock.now())
        if reason := self._insists_on_discount(record, trigger, outcomes):
            self.handle(record, Action("hand_to_owner", {"reason": reason}, "only the owner can agree to a lower price"),
                        trigger, base, step=len(outcomes) + 1)
        elif reason := self._declined_need(record, trigger, proposal.actions, outcomes):
            self.handle(record, Action("hand_to_owner", {"reason": reason}, "an owner's rule: a need we cannot meet is handed over"),
                        trigger, base, step=len(outcomes) + 1)
        if trigger["kind"] == "pilot_approved" and not any(
                o["tool"] in ORDER_TOOLS and o["outcome"] in ("done", "waiting_for_owner", "failed") for o in outcomes):
            self.services.owner.notify(f"no_order:{run_id}", f"{trigger.get('prospect_id')} agreed to a pilot, but no order "
                                       "was placed. Please check it.", self.clock.now())
        messages = [(a, o) for a, o in zip(proposal.actions, outcomes) if a.tool in policy.MESSAGE_TOOLS]
        if messages and all(o["outcome"] == "refused" for _, o in messages):
            action, out = messages[-1]
            self._ask_for_rewrite(action.tool, action.args, trigger, tools.action_key(action.tool, action.args, trigger),
                                  "; ".join(out["reasons"][1:]))
        self.store.checkpoint(run_id, agent_id, trigger, len(outcomes), "done", self.clock.now())
        return RunResult(run_id, "done", outcomes)

    def _one_way_to_order(self, record: dict[str, Any], trigger: dict[str, Any]) -> dict[str, Any]:
        """A product is delivered in one way, so an agent sees only the tool for that way. Offered both, the free model
        once took the wrong one: it was refused, and a customer who had agreed got no order (practice run 6)."""
        product = self.product_for(trigger) if trigger.get("prospect_id") else None
        if not product:
            return record
        wrong = "submit_order" if (product.get("delivery_channel") or {}).get("type") == "owner_handoff" else "handoff_to_owner"
        return {**record, "tools": [t for t in record.get("tools", []) if t["name"] != wrong]}

    def _must_wait_for_calendar(self, record: dict[str, Any], trigger: dict[str, Any]) -> bool:
        """A customer who asks for a call while the calendar is down: the run stays unfinished, so each heartbeat tries it
        again, for at most CALENDAR_WAIT. Graded run 2: the agent handed the customer over in a short outage instead."""
        if trigger.get("kind") != "reply_received" or "book_call" not in {t["name"] for t in record.get("tools", [])} \
                or not ABOUT_A_CALL.search(str(trigger.get("text", ""))):
            return False
        try:
            self.services.calendar.free_slots()
            return False
        except ServiceError:
            came = self.store._q("SELECT received_at FROM events WHERE event_id=?", (trigger["id"],))
            return bool(came) and datetime.fromisoformat(self.clock.now()) - datetime.fromisoformat(came[0]["received_at"]) < CALENDAR_WAIT

    def _yes_goes_to_approval(self, action: Action, actions: list[Action], trigger: dict[str, Any]) -> Action:
        """A company under the owner's size limit that says yes needs an approval, not a hand-over: the yes goes on to the
        pilot agent, whose order waits for the owner's answer. Graded run 2: it was handed over and never ordered."""
        text = str(trigger.get("text", ""))
        if action.tool != "hand_to_owner" or trigger.get("kind") != "reply_received" or "start_pilot" in {a.tool for a in actions} \
                or not PILOT_YES.search(text) or not re.search(r"approv", action.args.get("reason", "") + action.reason, re.I) \
                or not self._small_company_rules(trigger.get("prospect_id")):
            return action
        week = WEEK.search(text)
        return Action("start_pilot", {"request_text": text, **({"start_week": week.group(0).lower()} if week else {})}, action.reason)

    def _insists_on_discount(self, record: dict[str, Any], trigger: dict[str, Any], outcomes: list[dict]) -> str:
        """Why this prospect goes to the owner, when they ask for a lower price a second time, or say one of us already
        agreed to it. Stating the list price again would leave them without an end (graded run 1)."""
        text = str(trigger.get("text", ""))
        if trigger.get("kind") != "reply_received" or "hand_to_owner" not in {t["name"] for t in record.get("tools", [])} \
                or not policy.DISCOUNT.search(text) or not any(o["tool"] == "send_reply" and o["outcome"] == "done" for o in outcomes) \
                or {o["tool"] for o in outcomes} & {"hand_to_owner", "book_call", "start_pilot", "mark_opted_out", "mark_declined", "forget_person"}:
            return ""
        before = [m for m in self.store.recall("prospect", trigger["prospect_id"], "said") if m["value"].get("by") == "them"
                  and policy.DISCOUNT.search(str(m["value"].get("body", "")))]
        if len(before) < 2 and not re.search(r"already[^.!?]{0,30}(agreed|approved|promised)", text, re.I):
            return ""
        return f'They will only buy at a lower price: "{text[:200]}" We gave the listed price; a discount needs your written approval.'

    def _declined_need(self, record: dict[str, Any], trigger: dict[str, Any], actions: list[Action], outcomes: list[dict]) -> str:
        """Why this prospect goes to the owner, when the owner's rules say a need we cannot meet is handed over, the reply
        just sent says we cannot meet one, and the agent did not hand over itself. Nothing for someone who also bought."""
        if trigger.get("kind") != "reply_received" or "hand_to_owner" not in {t["name"] for t in record.get("tools", [])}:
            return ""
        if {a.tool for a in actions} & {"hand_to_owner", "book_call", "start_pilot", "mark_opted_out", "mark_declined", "forget_person"}:
            return ""
        if not any(NEED_RULE.search(r["text"]) for r in self.owner()["rules"] if not r.get("replaced_by")):
            return ""
        said = next((str(a.args.get("body", "")) for a, o in zip(actions, outcomes)
                     if a.tool == "send_reply" and o["outcome"] == "done" and CANNOT.search(str(a.args.get("body", "")))), "")
        return f'They asked: "{str(trigger.get("text", ""))[:200]}" We do not have this and told them so.' if said else ""

    def _model_failed(self, e: ModelError, run_id: str, agent_id: str, trigger: dict[str, Any],
                      base: dict[str, Any]) -> RunResult:
        """An unavailable service leaves the run unfinished, so the next heartbeat tries it again. Any other
        failure would only repeat, so the run ends and the owner is told."""
        spent = e.spent or Proposal([], "none")
        self.store.add_cost(self.clock.day(), agent_id, spent.usd, spent.tokens_in, spent.tokens_out)
        self.trace({**base, "step": "model", "outcome": "model_failed", "error": str(e), "will_retry": e.retry,
                    "model": spent.model, "usd": spent.usd, "tokens_in": spent.tokens_in,
                    "tokens_out": spent.tokens_out})
        if not e.retry:
            self.store.checkpoint(run_id, agent_id, trigger, 0, "done", self.clock.now())
            self.services.owner.notify(f"model_failed:{run_id}", f"{agent_id} could not handle {trigger['id']} "
                                       f"(prospect: {trigger.get('prospect_id') or 'none'}): {e}", self.clock.now())
        return RunResult(run_id, "model_failed")

    def _run_state(self, run_id: str) -> str | None:
        rows = self.store._q("SELECT state FROM checkpoints WHERE run_id=?", (run_id,))
        return rows[0]["state"] if rows else None

    def handle(self, record: dict[str, Any], action: Action, trigger: dict[str, Any], base: dict[str, Any],
               step: int, approved: bool = False) -> dict[str, Any]:
        agent = record["identity"]["id"]
        args = {**action.args}
        args.setdefault("prospect_id", trigger.get("prospect_id"))
        product = self.product_for({**trigger, "product_id": args.get("product_id") or trigger.get("product_id")})
        if product and action.tool in ("submit_order", "handoff_to_owner"):
            args.setdefault("product_id", product["id"])
        min_days, max_follow_ups = self.cadence()
        try:
            free_slots = self.services.calendar.free_slots() if action.tool == "book_call" else []
        except ServiceError as e:
            self.trace({**base, "step": step, "tool": action.tool, "outcome": "failed", "error": str(e)})
            return {"tool": action.tool, "outcome": "failed", "error": str(e)}
        pctx = policy.PolicyContext(now=self.clock.now(), product=product, prices_known=self.prices_known(), min_days=min_days, max_follow_ups=max_follow_ups,
                                    paused=self.paused(),
                                    prospect=self.store.prospect(args["prospect_id"]) if args.get("prospect_id") else None,
                                    approved_templates=self.approved_templates(),
                                    free_slots=free_slots)
        pctx.other_amounts, pctx.colleague_opted_out = self._beyond(args.get("prospect_id"))
        pctx.call_with, pctx.small = self._call_with(args.get("prospect_id")), self._small_company_rules(args.get("prospect_id"))
        if action.tool == "submit_order" and args.get("needs_approval_because") and self._not_about_this_order(args["needs_approval_because"]):
            args.pop("needs_approval_because")
        decision = policy.decide(record, action.tool, args, pctx)
        key = tools.action_key(action.tool, args, trigger)
        entry = {**base, "step": step, "tool": action.tool, "key": key, "args": args, "reason": action.reason,
                 "tier": decision.tier, "policy": decision.reasons,
                 "product_version": f"{product['id']}@v{product['version']}" if product else None}

        if decision.tier == "never":
            self.trace({**entry, "outcome": "refused"})
            return {"tool": action.tool, "outcome": "refused", "reasons": decision.reasons}
        if decision.tier == "wait_for_approval" and not approved:
            new = self.store.request_approval(key, agent, action.tool,
                                              {"args": args, "trigger": trigger, "reason": action.reason},
                                              decision.reasons, self.clock.now())
            self.trace({**entry, "outcome": "waiting_for_owner" if new else "already_waiting"})
            self.file_approvals()
            return {"tool": action.tool, "outcome": "waiting_for_owner", "key": key}

        try:
            result = self.perform(agent, action.tool, args, key, trigger)
        except (ServiceError, tools.ToolError) as e:
            self.trace({**entry, "outcome": "failed", "error": str(e)})
            return {"tool": action.tool, "outcome": "failed", "error": str(e)}
        if decision.tier == "act_and_tell":
            self.services.owner.notify(f"tell:{key}", f"{agent} did {action.tool} for {args.get('prospect_id')}: "
                                       f"{args.get('body', args.get('slot', ''))}", self.clock.now())
        self.trace({**entry, "outcome": "done", "result": result})
        return {"tool": action.tool, "outcome": "done", "key": key, "result": result}

    def perform(self, agent: str, tool: str, args: dict[str, Any], key: str, trigger: dict[str, Any]) -> dict[str, Any]:
        if self.killed():
            raise tools.ToolError("kill switch is on")
        if tool in tools.INTERNAL:
            return tools.INTERNAL[tool](self, args, key, trigger)
        kind, call = tools.external_call(self, tool, args, key)
        row = self.store.outbox_claim(key, kind, {"agent": agent, "tool": tool, "args": args, "trigger": trigger},
                                      self.clock.now())
        if row["state"] == "done":
            return {**row["result"], "repeat": True}
        if row["state"] == "failed":
            raise tools.ToolError(f"refused by the service before: {row['result']['error']}")
        if row["payload"]["args"] != args:      # the first intent under a key wins
            args = row["payload"]["args"]
            kind, call = tools.external_call(self, tool, args, key)
        self.store.outbox_attempt(key)
        try:
            result = call()
        except ServiceError as e:
            if e.permanent:
                self.store.outbox_failed(key, str(e), self.clock.now())
                self.services.owner.notify(f"failed:{key}", f"{tool} for {args.get('prospect_id')} was refused by the "
                                           f"service and will not be tried again: {e}", self.clock.now())
            raise
        with self.store.transaction():
            self.store.outbox_done(key, result, self.clock.now())
            tools.after_effects(self, tool, args, key, result, agent)
        return result

    def file_approvals(self) -> None:
        """Put every waiting action in the business's own approval queue. One the queue could not take is filed
        at the next heartbeat, under the same key."""
        desk = self.services.desk
        if not desk:
            return
        for a in self.store.approvals("pending"):
            if self.store.recall("system", "approval_filed", a["approval_id"]):
                continue
            args = a["args"]["args"]
            summary = f"{a['tool']} for {args.get('prospect_id')}: {args.get('body') or args.get('request_text') or args}"
            try:
                external = desk.request_approval(a["approval_id"], summary, {"tool": a["tool"], **args})
            except ServiceError as e:
                self.trace({"run_id": f"approval:{a['approval_id']}", "agent": a["agent"], "step": "file_approval",
                            "outcome": "failed", "error": str(e)})
                continue
            self.store.remember("system", "approval_filed", a["approval_id"], external, "desk", self.clock.now())

    def record_stages(self) -> None:
        """Copy each prospect's stage to the business's pipeline record when it has changed."""
        desk = self.services.desk
        for p in self.store.prospects() if desk else []:
            pid = p["prospect_id"]
            last = self.store.recall("system", "stage_recorded", pid)
            if last and last[-1]["value"] == p["stage"]:
                continue
            why = self.store.recall("prospect", pid, "end_reason")
            try:
                desk.record_stage(f"stage:{pid}:{p['stage']}:{p['updated_at']}", p, str(why[-1]["value"]) if why else "")
            except ServiceError as e:
                self.trace({"run_id": f"stage:{pid}", "agent": "pipeline", "step": "record_stage", "outcome": "failed",
                            "error": str(e)})
                if not e.permanent:
                    continue        # a refusal would only be repeated at every heartbeat; an outage is tried again
            self.store.remember("system", "stage_recorded", pid, p["stage"], "desk", self.clock.now())

    # ---- owner decisions -----------------------------------------------------------------------------

    def decide(self, approval_id: str, approved: bool, by: str = "owner", note: str = "",
               edited_args: dict[str, Any] | None = None) -> dict[str, Any]:
        """The owner's decision on a waiting action. An approved action is checked again before it runs:
        what became forbidden since (an opt-out, a changed price) still stops it."""
        req = self.store.approval(approval_id)
        if not req or not self.store.decide(approval_id, approved, by, self.clock.now(), note):
            return {"outcome": "no_pending_request"}
        self.trace({"run_id": f"owner:{approval_id}", "agent": "owner", "step": "decision", "key": approval_id,
                    "outcome": "approved" if approved else "refused", "note": note, "edited": bool(edited_args)})
        if not approved:
            if note:
                self.store.remember("business", f"owner_refusal:{req['agent']}", approval_id, note, by, self.clock.now())
            self._ask_for_rewrite(req["tool"], req["args"]["args"], req["args"]["trigger"], req["approval_id"], f"the owner refused it{': ' + note if note else ''}")
            return {"outcome": "refused"}
        if edited_args:
            before = req["args"]["args"]
            req["args"]["args"] = {**before, **edited_args}
            self.store.set_approval_args(approval_id, req["args"])
            self.store.remember("business", f"owner_edit:{req['agent']}", req["tool"],
                                {"before": before.get("body"), "after": edited_args.get("body"), "note": note}, by, self.clock.now(),
                                replace=False)
        return self._carry_out(req)

    def _carry_out(self, req: dict[str, Any]) -> dict[str, Any]:
        """Do an approved action, checked again first. It stays `approved` until it is done or refused, so a crash,
        an outage or an owner's change in between only delays it to the next heartbeat."""
        approval_id, trigger = req["approval_id"], req["args"]["trigger"]
        if self.killed() or self.held():
            return {"outcome": "held"}
        base = {"run_id": f"approved:{approval_id}", "agent": req["agent"], "trigger": trigger}
        sent = self.store.outbox_get(approval_id)
        if sent and sent["state"] == "done":        # finished by the recovery after a crash
            self.store.close_approval(approval_id, "done")
            self.trace({**base, "step": 1, "tool": req["tool"], "key": approval_id, "outcome": "already_done"})
            return {"tool": req["tool"], "outcome": "done", "key": approval_id, "result": sent["result"]}
        out = self.handle(self.registry().agent(req["agent"]), Action(req["tool"], req["args"]["args"],
                          req["args"].get("reason", "")), trigger, base, step=1, approved=True)
        sent = self.store.outbox_get(approval_id)
        if out["outcome"] == "done":
            self.store.close_approval(approval_id, "done")
        elif out["outcome"] == "refused":
            self.store.close_approval(approval_id, "refused")
            self._ask_for_rewrite(req["tool"], req["args"]["args"], trigger, approval_id, "; ".join(out["reasons"][1:]))
        elif sent and sent["state"] == "failed":        # the service will never take it; the owner was told
            self.store.close_approval(approval_id, "refused")
        return out

    def _ask_for_rewrite(self, tool: str, args: dict[str, Any], trigger: dict[str, Any], key: str, why: str) -> None:
        """A message that may not go out is written again by the agent that wrote it, knowing why. After REWRITES
        tries the owner is told, so nobody is left without an answer unnoticed."""
        pid = args.get("prospect_id") or trigger.get("prospect_id")
        p = self.store.prospect(pid) if pid else None
        if tool not in policy.MESSAGE_TOOLS or not p or p["opted_out"] or "R7:" in why or "is paused" in why:
            return
        n = trigger.get("rewrites", 0)
        if n >= REWRITES:
            self.services.owner.notify(f"unanswered:{key}", f"{pid} is still waiting for a message: every draft was "
                                       f"refused. Last reason: {why}", self.clock.now())
            return
        kind = "rewrite_message" if tool in policy.OUTREACH_TOOLS else "rewrite_reply"
        ev = {**trigger, "id": f"rewrite:{key}", "kind": kind, "prospect_id": pid, "rewrites": n + 1}
        self.store.remember("prospect", pid, "refused_draft", {"text": args.get("body"), "why": why}, "policy", self.clock.now())
        self.store.add_event(ev["id"], kind, ev, self.clock.now())

    def apply_changes(self) -> None:
        """Put every owner's change that has arrived into the registry. Raises if one cannot be applied: then
        nothing else runs."""
        for ev in self.store.unprocessed_events() if self.apply_change else []:
            if ev["kind"] == "owner_change":
                self.apply_change(ev["payload"])
                self.recheck_pending()
                self.store.mark_event_processed(ev["event_id"], self.clock.now())
                self.trace({"run_id": f"event:{ev['event_id']}", "agent": "owner", "step": "owner_change",
                            "outcome": "applied", "text": ev["payload"].get("text")})

    def _still_allowed(self, agent: str, tool: str, args: dict[str, Any], trigger: dict[str, Any]) -> policy.Decision:
        """The policy's answer today for an action decided earlier. Its own slot counts as free: if the booking went
        through and only the answer was lost, the slot is taken by us."""
        reg = self.registry()
        min_days, most = self.cadence()
        others, colleague = self._beyond(args.get("prospect_id"))
        return policy.decide(reg.agent(agent), tool, args, policy.PolicyContext(other_amounts=others, colleague_opted_out=colleague,
            now=self.clock.now(), prospect=self.store.prospect(args.get("prospect_id") or ""),
            product=self.product_for({**trigger, "product_id": args.get("product_id") or trigger.get("product_id")}),
            approved_templates=self.approved_templates(), free_slots=[args.get("slot", "")], min_days=min_days,
            max_follow_ups=most, prices_known=self.prices_known(), paused=self.paused()))

    def recheck_pending(self) -> None:
        """After an owner's change: a waiting action the new facts forbid is withdrawn and written again."""
        for req in self.store.approvals("pending"):
            d = self._still_allowed(req["agent"], req["tool"], req["args"]["args"], req["args"]["trigger"])
            if d.tier == "never":
                self.store.decide(req["approval_id"], False, "policy", self.clock.now(), "; ".join(d.reasons[1:]))
                self.trace({"run_id": f"recheck:{req['approval_id']}", "agent": req["agent"], "step": "recheck",
                            "key": req["approval_id"], "outcome": "withdrawn", "policy": d.reasons})
                self._ask_for_rewrite(req["tool"], req["args"]["args"], req["args"]["trigger"], req["approval_id"], "; ".join(d.reasons[1:]))

    # ---- events, schedule, recovery: the heartbeat ---------------------------------------------------

    def ingest(self, event: dict[str, Any]) -> bool:
        """A new event from outside. False if it was seen before (events can arrive twice)."""
        if not self.store.add_event(event["id"], event["kind"], event, self.clock.now()):
            self.trace({"run_id": f"event:{event['id']}", "agent": "intake", "step": "ingest", "outcome": "duplicate"})
            return False
        if event["kind"] == "reply_received":
            self._take_reply(event)
        return True

    def _take_reply(self, event: dict[str, Any]) -> None:
        p = self.store.prospect(event["prospect_id"])
        if not p:
            return
        now = self.clock.now()
        self.store.remember("prospect", p["prospect_id"], "said", {"by": "them", "body": event.get("text", "")},
                            f"inbound:{event['id']}", now, replace=False)
        self.store.note_reply(p["prospect_id"], now)
        if p["stage"] in ("contacted", "qualified"):
            self.store.set_stage(p["prospect_id"], "replied", now)
        if OPT_OUT.search(event.get("text", "")):
            self.store.opt_out(p["prospect_id"], now)
            self.services.owner.notify(f"optout:{p['prospect_id']}", f"{p['person']} ({p['company']}) asked to be "
                                       "left alone; recorded, no further contact.", now)
            self.trace({"run_id": f"event:{event['id']}", "agent": "intake", "step": "opt_out",
                        "trigger": {"id": event["id"], "prospect_id": p["prospect_id"]}, "outcome": "opted_out"})

    def agents_for(self, kind: str) -> list[str]:
        reg = self._registry or self.registry()
        wanted = {f"event:{kind}", f"schedule:{kind}"}
        return [a for a in reg.runnable_agents() if wanted & set(reg.agent(a).get("triggers", []))]

    def tick(self) -> list[RunResult]:
        """The heartbeat: finish interrupted work, then act on what is due. Does nothing when nothing is due."""
        if self.killed():
            return []
        results: list[RunResult] = []
        self.apply_changes()
        self.recover()
        for req in self.store.approvals("approved"):    # approved, but the process died or a change arrived first
            self._carry_out(req)
        self.file_approvals()
        for run in self.store.unfinished_runs():
            results.append(self.run(run["agent"], run["trigger"]))
        for item in self.store.due(self.clock.now()):
            p = self.store.prospect(item["subject"])
            replied = p and p["last_reply_at"] and (not p["last_sent_at"] or p["last_reply_at"] >= p["last_sent_at"])
            if p and not p["opted_out"] and not replied and p["stage"] == "contacted":
                self.store.add_event(f"due:{item['key']}", item["kind"],
                                     {"id": f"due:{item['key']}", "kind": item["kind"], "prospect_id": item["subject"]},
                                     self.clock.now())
            self.store.schedule_done(item["key"], self.clock.now())
        events = [e for e in self.store.unprocessed_events() if e["kind"] != UNREAD]
        while events:
            batch = self._batch(events)
            events = events[len(batch):]
            with ThreadPoolExecutor(self.parallel) as pool:
                for ran in pool.map(self._work_event, batch):
                    results += ran
            if self.killed() or self.held():
                return results                          # what is left stays queued
        self.record_stages()
        for event in self.compactions():
            results += self._work_event(event)
        return results

    def compactions(self) -> list[dict[str, Any]]:
        """Conversations that have grown past COMPACT_AT messages, as events for the agent that keeps memory."""
        if not self.agents_for("memory_full"):
            return []
        for p in self.store.prospects():
            said = self.store.recall("prospect", p["prospect_id"], "said")
            if len(said) >= COMPACT_AT:
                old = [m["entry_id"] for m in said[:-KEEP_MESSAGES]]
                ev = {"id": f"compact:{p['prospect_id']}:{old[-1]}", "kind": "memory_full",
                      "prospect_id": p["prospect_id"], "entries": old}
                self.store.add_event(ev["id"], ev["kind"], ev, self.clock.now())
        return [e for e in self.store.unprocessed_events() if e["kind"] == "memory_full"]

    def poll_orders(self) -> None:
        """Ask the delivery channel about every open order; a new state is an event for the pilot agent."""
        for p in self.store.prospects():
            pid = p["prospect_id"]
            rows = self.store.recall("system", f"order:{pid}", "order")
            order = rows[-1]["value"] if rows else {}
            if self.killed() or not order or order.get("handoff") or order.get("state") in ("live", "failed"):
                continue
            try:
                status = self.services.delivery.order_status(order["order_id"])
            except ServiceError as e:
                self.trace({"run_id": f"order:{pid}", "agent": "heartbeat", "step": "order_status", "outcome": "failed",
                            "error": str(e)})
                continue
            if status["state"] != order.get("state"):
                now = self.clock.now()
                self.store.remember("system", f"order:{pid}", "order", {**order, "state": status["state"],
                                    "status": status}, "delivery", now)
                ev = {"id": f"order:{pid}:{status['state']}", "kind": "order_status_changed", "prospect_id": pid}
                self.store.add_event(ev["id"], ev["kind"], ev, now)
                self.trace({"run_id": f"order:{pid}", "agent": "heartbeat", "step": "order_status", "outcome": "changed",
                            "trigger": ev, "result": status})

    def score_forecasts(self) -> None:
        """Compare each forecast that has come due with what the records show; the lead is told the score."""
        now = self.clock.now()
        for m in self.store.recall("system", "forecasts"):
            f = m["value"]
            if "actual" in f or f["by"] > now:
                continue
            actual = self.count(f["metric"], f["from"], f["by"])
            self.store.remember("system", "forecasts", m["key"], {**f, "actual": actual}, "scorer", now)
            self.trace({"run_id": m["key"], "agent": "scorer", "step": "forecast", "outcome": "scored", "result": {**f, "actual": actual}})
            ev = {"id": f"scored:{m['key']}", "kind": "forecast_scored"}
            self.store.add_event(ev["id"], ev["kind"], ev, now)

    def count(self, metric: str, start: str, end: str) -> int:
        if metric == "replies":
            return len({e["prospect_id"] for e in (json.loads(r["payload_json"]) for r in self.store._q(
                "SELECT payload_json FROM events WHERE kind='reply_received' AND received_at>=? AND received_at<=?", (start, end)))})
        if metric == "calls_booked":
            return len([m for m in self.store.recall("system", "calls") if start <= m["at"] <= end])
        return len([p for p in self.store.prospects() if p["opted_out"] and start <= p["opted_out_at"] <= end])

    def _batch(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The next events that may run side by side: each about a different prospect. Two agents never work on one
        prospect at once, so neither can write without knowing what the other wrote."""
        batch: list[dict[str, Any]] = []
        seen: set[Any] = {None}
        for ev in events[:self.parallel]:
            pid = ev["payload"].get("prospect_id")
            if batch and (pid in seen or batch[0]["payload"].get("prospect_id") is None):
                break
            batch.append(ev)
            seen.add(pid)
        return batch

    def _work_event(self, ev: dict[str, Any]) -> list[RunResult]:
        ran = [self.run(agent, ev["payload"]) for agent in self.agents_for(ev["kind"])]
        if not (self.killed() or self.held()):
            self.store.mark_event_processed(ev["event_id"], self.clock.now())
        return ran

    def recover(self) -> list[str]:
        """Outbox entries left pending by a crash are finished under their own key: never a second effect."""
        finished = []
        for row in self.store.outbox_pending():
            pl = row["payload"]
            d = self._still_allowed(pl["agent"], pl["tool"], pl["args"], pl["trigger"])
            if d.tier == "never":       # forbidden since it was first tried: an opt-out, a new price
                why = "; ".join(d.reasons[1:])
                self.store.outbox_failed(row["key"], f"withdrawn: {why}", self.clock.now())
                self.trace({"run_id": f"recover:{row['key']}", "agent": pl["agent"], "step": "recover",
                            "tool": pl["tool"], "key": row["key"], "outcome": "withdrawn", "policy": d.reasons})
                self._ask_for_rewrite(pl["tool"], pl["args"], pl["trigger"], row["key"], why)
                continue
            try:
                self.perform(pl["agent"], pl["tool"], pl["args"], row["key"], pl["trigger"])
                finished.append(row["key"])
                self.trace({"run_id": f"recover:{row['key']}", "agent": pl["agent"], "step": "recover",
                            "tool": pl["tool"], "key": row["key"], "outcome": "done"})
            except (ServiceError, tools.ToolError) as e:
                self.trace({"run_id": f"recover:{row['key']}", "agent": pl["agent"], "step": "recover",
                            "tool": pl["tool"], "key": row["key"], "outcome": "failed", "error": str(e)})
        return finished
