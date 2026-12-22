"""The executor: one loop runs every agent.

    trigger → kill switch? → load the agent record → build its context → call the model
            → for each proposed action: kill switch? → policy tier → act / act and tell / ask the owner / refuse
            → trace → checkpoint

The rules that must hold for every agent live here and in the policy check, not in any agent's prompt.
"""
from __future__ import annotations

import json
import re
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
                     r"no more (?:emails|messages)|take (?:me|us) off)\b", re.I)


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
    status: str                      # done|skipped|killed|budget|already_done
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

    # ---- shared facts, one source each ---------------------------------------------------------------

    def registry(self) -> Registry:
        """Read fresh at every run: an owner's change to a price or rule applies from the next step."""
        self._registry = load(self.registry_dir)
        return self._registry

    def owner(self) -> dict[str, Any]:
        reg = self._registry or self.registry()
        return next(iter(sorted(reg.owners.items())))[1]

    def product_for(self, trigger: dict[str, Any]) -> dict[str, Any] | None:
        reg = self._registry or self.registry()
        pid = trigger.get("product_id")
        if not pid and trigger.get("prospect_id"):
            p = self.store.prospect(trigger["prospect_id"])
            pid = p and p["product_id"]
        product = reg.products.get(pid) if pid else None
        return product if product and product["status"] == "live" else None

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
        with (self.traces_dir / f"{self.clock.day()}.jsonl").open("a") as f:
            f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    # ---- running one agent on one trigger ------------------------------------------------------------

    def run(self, agent_id: str, trigger: dict[str, Any]) -> RunResult:
        run_id = f"{agent_id}:{trigger['id']}"
        base = {"run_id": run_id, "agent": agent_id, "trigger": {k: trigger.get(k) for k in ("id", "kind", "prospect_id")}}
        if self.killed():
            self.trace({**base, "step": "start", "outcome": "killed"})
            return RunResult(run_id, "killed")
        if self._run_state(run_id) == "done":       # the same agent on the same trigger runs once
            return RunResult(run_id, "already_done")

        reg = self.registry()
        record = reg.agent(agent_id)
        cap = record["model"]["cost_cap_usd_per_day"]
        if self.store.cost_today(self.clock.day(), agent_id) >= cap:
            self.trace({**base, "step": "start", "outcome": "budget", "reason": f"daily cap ${cap} reached"})
            return RunResult(run_id, "budget")
        self.store.checkpoint(run_id, agent_id, trigger, 0, "running", self.clock.now())

        trigger = {**trigger, "agent": agent_id}
        ctx = ctxmod.build(self, record, trigger)
        proposal = self.model.propose(record, ctx, trigger)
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
            outcomes.append(self.handle(record, action, trigger, base, step=i))
            self.store.checkpoint(run_id, agent_id, trigger, i, "running", self.clock.now())
        self.store.checkpoint(run_id, agent_id, trigger, len(outcomes), "done", self.clock.now())
        return RunResult(run_id, "done", outcomes)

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
        pctx = policy.PolicyContext(now=self.clock.now(), product=product,
                                    prospect=self.store.prospect(args["prospect_id"]) if args.get("prospect_id") else None,
                                    approved_templates=self.approved_templates(),
                                    free_slots=self.services.calendar.free_slots())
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
        if row["payload"]["args"] != args:      # the first intent under a key wins
            args = row["payload"]["args"]
            kind, call = tools.external_call(self, tool, args, key)
        self.store.outbox_attempt(key)
        result = call()
        with self.store.transaction():
            self.store.outbox_done(key, result, self.clock.now())
            tools.after_effects(self, tool, args, key, result, agent)
        return result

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
            return {"outcome": "refused"}
        record = self.registry().agent(req["agent"])
        args = {**req["args"]["args"], **(edited_args or {})}
        if edited_args:
            self.store.remember("business", f"owner_edit:{req['agent']}", req["tool"],
                                {"before": req["args"]["args"].get("body"), "after": args.get("body")}, by, self.clock.now(),
                                replace=False)
        base = {"run_id": f"approved:{approval_id}", "agent": req["agent"], "trigger": req["args"]["trigger"]}
        out = self.handle(record, Action(req["tool"], args, req["args"].get("reason", "")), req["args"]["trigger"],
                          base, step=1, approved=True)
        if out["outcome"] == "done":
            self.store.mark_approval_done(approval_id)
        return out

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
        if OPT_OUT.search(event.get("text", "")) and not p["opted_out"]:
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
        self.recover()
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
        for ev in self.store.unprocessed_events():
            trigger = ev["payload"]
            for agent in self.agents_for(ev["kind"]):
                results.append(self.run(agent, trigger))
            self.store.mark_event_processed(ev["event_id"], self.clock.now())
        return results

    def recover(self) -> list[str]:
        """Outbox entries left pending by a crash are finished under their own key: never a second effect."""
        finished = []
        for row in self.store.outbox_pending():
            pl = row["payload"]
            try:
                self.perform(pl["agent"], pl["tool"], pl["args"], row["key"], pl["trigger"])
                finished.append(row["key"])
                self.trace({"run_id": f"recover:{row['key']}", "agent": pl["agent"], "step": "recover",
                            "tool": pl["tool"], "key": row["key"], "outcome": "done"})
            except (ServiceError, tools.ToolError) as e:
                self.trace({"run_id": f"recover:{row['key']}", "agent": pl["agent"], "step": "recover",
                            "tool": pl["tool"], "key": row["key"], "outcome": "failed", "error": str(e)})
        return finished
