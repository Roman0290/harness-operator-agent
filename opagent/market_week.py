"""One market-week session: Sim Hours' brief and events in, our agents' actions out.

    start_session → read the tool list and the services → write the brief as registry entries → ask the owner's
    people for unwritten rules → contact prospects → then work from events until stopped

Everything a restart needs is on disk under the session's folder, and each setup step is skipped once it is done.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from opagent import brief as briefmod
from opagent import channel_market
from opagent.executor import OPT_OUT, UNREAD, ModelError, Runtime, VirtualClock
from opagent.mcp import McpClient, McpError
from opagent.policy import without_tags
from opagent.registry import REGISTRY_DIR, RegistryError
from opagent.services import ServiceError
from opagent.store import Store
from opagent.world import World, find, pins, reads_only, required

log = logging.getLogger("opagent.market")
READER_MODEL = "claude-haiku-5-5"
CHANGE_TRIES = 3
SUGGESTED = 3         # questions the market suggests for one person
POLL_S = 15
PARALLEL = 4
DISCOVERY = ("people_known", "person_answered")
DECISION = r"approv|decision"
MAIL = r"mail|repl|messag|inbound|prospect"
QUIET_ORDER_STATES = ("queued", "building", "in_progress")      # not worth a message to the customer
ASK_TIMES = 3
TEXT = ("body", "text", "message", "content", "reply", "note", "summary")
SENDER = ("from", "from_person", "sender", "from_address", "person_id", "prospect_id", "persona_id", "by")
YES = {"approved", "approve", "granted", "accepted", "yes", "true", "ok"}
NO = {"refused", "rejected", "denied", "declined", "no", "false"}


def moment(text: str) -> str:
    """Virtual time without a zone: the engine compares its own times only."""
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).replace(tzinfo=None).isoformat(timespec="seconds")


class Session:
    def __init__(self, folder: Path, args: dict[str, Any], model: Any, client: McpClient):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder, self.args, self.model, self.client = folder, args, model, client
        self.run_id = args["run_id"]
        self.store = Store(folder / "state.db")
        self.clock = VirtualClock(moment(args["virtual_now"]))
        self.regdir = folder / "registries"
        self.rt: Runtime | None = None
        self.world: World | None = None
        self.busy, self.ended = False, threading.Event()
        self._wake = threading.Event()
        self._time_lock = threading.Lock()

    # ---- called by the front door: fast, and safe while the worker runs --------------------------------

    def deliver(self, event_id: str, kind: str, payload: dict[str, Any], virtual_now: str) -> bool:
        """Save an event. False if it, or the same thing under another id, was already delivered."""
        self._advance(virtual_now)
        same = {k: v for k, v in payload.items() if not re.search(r"(_at|time|event_id|delivery|attempt)$", k)}
        digest = hashlib.sha256(json.dumps([kind, same], sort_keys=True).encode()).hexdigest()[:24]
        with self.store.transaction():
            if self.store.recall("system", "delivered", event_id) or (
                    same and self.store.recall("system", "delivered", digest)):
                return False
            for k in {event_id, digest}:
                self.store.remember("system", "delivered", k, kind, "simhours", self.clock.now())
            # An owner's change counts from now, so it holds even a message being written at this moment. Anything
            # else is kept raw until `route` gives it its meaning; the engine leaves raw events alone.
            if self.rt and self._from_owner(kind.lower(), payload):
                ev = self._change(event_id, kind, payload)
            else:
                ev = {"id": event_id, "kind": UNREAD, "outside_kind": kind, "payload": payload}
            self.store.add_event(ev["id"], ev["kind"], ev, self.clock.now())
            # So does a wish to be left alone. The rest of what an opt-out needs happens when the event is worked on.
            person = self._who(payload)[0]
            if person and re.search(MAIL, kind.lower()) and OPT_OUT.search(str(find(payload, *TEXT) or "")):
                self.store.opt_out(person["prospect_id"], self.clock.now())
        self._wake.set()
        return True

    def stop(self, reason: str) -> None:
        (self.folder / "kill").write_text(reason or "stopped by the owner")
        self._wake.set()

    def killed(self) -> bool:
        return (self.folder / "kill").exists()

    def _advance(self, virtual_now: str | None) -> None:
        if virtual_now:
            with self._time_lock:
                now = moment(virtual_now)
                if now > self.clock.now():
                    self.clock.set(now)

    # ---- an outside event in our words -----------------------------------------------------------------

    def route(self, ev: dict[str, Any]) -> None:
        kind, payload = ev["outside_kind"].lower(), ev["payload"]
        if self._from_owner(kind, payload):
            self.rt.ingest(self._change(ev["id"], ev["outside_kind"], payload))
            return
        text = str(find(payload, *TEXT) or json.dumps(payload))
        prospect, _ = self._who(payload)
        mail = re.search(MAIL, kind)
        base = {"id": f"in:{ev['id']}", "text": text}
        if re.search(DECISION, kind) or find(payload, "approval_id"):
            if self._decision(payload):
                return
            out = {**base, "kind": "other"}
        elif re.search(r"order|pilot|deliver", kind) and prospect:
            state = str(find(payload, "stage", "state", "status") or "")
            rows = self.store.recall("system", f"order:{prospect['prospect_id']}", "order")
            if rows and state:
                self.store.remember("system", f"order:{prospect['prospect_id']}", "order",
                                    {**rows[-1]["value"], "state": state, "status": payload}, "delivery", self.clock.now())
            if state in QUIET_ORDER_STATES:
                return
            out = {**base, "kind": "order_status_changed", "prospect_id": prospect["prospect_id"]}
        elif mail:
            prospect = prospect or self._introduced(payload)
            if prospect:
                thread = {k: v for k in ("thread_id", "message_id") if (v := find(payload, k))}
                if thread:
                    self.store.remember("prospect", prospect["prospect_id"], "thread", thread, "simhours", self.clock.now())
                self.world.wrote_in(prospect["prospect_id"], text, ev["id"])
                self.rt.ingest({**base, "kind": "reply_received", "prospect_id": prospect["prospect_id"]})
                return
            out = {**base, "kind": "other"}
        elif re.search(r"tick|clock|heartbeat|day", kind):
            return
        else:
            out = {**base, "kind": "other", **({"prospect_id": prospect["prospect_id"]} if prospect else {})}
        self.rt.ingest(out)

    def _from_owner(self, kind: str, payload: dict[str, Any]) -> bool:
        """Whether an event is the owner (or the owner's people) telling us something. Mail from a stranger never is,
        whatever it says. The kind is Sim Hours' own word, so an owner's event that names no sender is the owner."""
        if re.search(DECISION, kind) or find(payload, "approval_id"):
            return False
        prospect, staff = self._who(payload)
        if staff or prospect:
            return staff
        if re.search(MAIL, kind):
            return "owner" in kind and find(payload, *SENDER) is None
        return bool(re.search(r"owner|price|rule|polic|offer|change|discount", kind))

    @staticmethod
    def _change(event_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        said = find(payload, "body", "text", "message", "new_rule", "rule", "note")
        cents = {k: v for k, v in payload.items() if k.endswith("_cents") and isinstance(v, int)}
        text = " ".join([str(said) if said else kind, f"Details: {json.dumps(payload)}" if cents or not said else "",
                         *(f"{k.removesuffix('_cents')} = ${v / 100:,.2f}".replace(".00", "") + "." for k, v in cents.items())])
        return {"id": f"in:{event_id}", "kind": "owner_change", "text": text.strip(), "payload": payload}

    def _who(self, payload: Any) -> tuple[dict[str, Any] | None, bool]:
        """(the prospect an event is about, whether it is from the owner's side)."""
        sender = find(payload, *SENDER)
        if isinstance(sender, dict):
            sender = find(sender, "address", "email", "id", "person_id")
        staff = {m["key"].lower() for m in self.store.recall("business", "owner_people")}
        staff |= {str(m["value"].get("address", "")).lower() for m in self.store.recall("business", "owner_people")}
        known = {str(v).lower(): p for p in self.store.prospects() for v in (p["prospect_id"], p["address"], p["person"])}
        if sender and str(sender).lower() in staff - {""} | {"owner"}:
            return None, True
        if sender and str(sender).lower() in known:
            return known[str(sender).lower()], False
        order = find(payload, "order_id")
        if order:
            for p in self.store.prospects():
                # our order ids name the prospect: news of an order can come before the answer to placing it
                if str(order).startswith(f"pilot:{p['prospect_id']}:") or any(
                        str(order) in json.dumps(m["value"]) for m in self.store.recall("system", f"order:{p['prospect_id']}")):
                    return p, False
        return None, False

    def _introduced(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Someone new who wrote to us, for example a colleague a prospect passed us to."""
        address = find(payload, "from", "from_person", "sender", "from_address", "person_id")
        if not isinstance(address, str):
            return None
        self.store.upsert_prospect(address, str(find(payload, "company", "company_name") or "unknown"),
                                   str(find(payload, "from_name", "name") or address), address, self.clock.now(),
                                   role=str(find(payload, "role") or ""), product_id=self._product(), stage="replied")
        if lead := find(payload, "lead_id"):
            self.store.remember("system", "leads", address, lead, "simhours", self.clock.now())
        return self.store.prospect(address)

    def _decision(self, payload: Any) -> bool:
        external = str(find(payload, "approval_id", "request_id", "id") or "")
        ours = next((m["key"] for m in self.store.recall("system", "approval_filed")
                     if external and external in (str(m["value"]), m["key"])), None)
        verdict = find(payload, "decision", "status", "state", "approved", "outcome")
        word = str(verdict).lower()
        if not ours or word not in YES | NO:
            return False
        edited = find(payload, "edited_body", "edited_text", "revised_body")
        self.rt.decide(ours, word in YES, note=str(find(payload, "note", "reason", "comment") or ""),
                       edited_args={"body": edited} if edited else None)
        return True

    # ---- setup -----------------------------------------------------------------------------------------

    def _saved(self, name: str, make: Callable[[], Any]) -> Any:
        path = self.folder / name
        if not path.exists():
            path.write_text(json.dumps(make(), indent=1, default=str))
        return json.loads(path.read_text())

    def setup(self) -> None:
        tools = self._saved("tools.json", self.client.list_tools)
        args = (self.client, tools, self.run_id, self.store, pins(REGISTRY_DIR / "channels" / "simhours.yaml"))
        known = channel_market.serves(tools)
        self.world = channel_market.ChannelMarket(*args, client_name=str(self.args.get("client_name") or ""),
                                                  start=moment(self.args["virtual_now"])) if known else World(*args)
        records = self._saved("records.json", self._read_records)
        text = f"Business: {self.args.get('client_name')}\n\nGoal: {json.dumps(self.args['goal'])}\n\n" \
               f"Brief:\n{self.args['brief']}\n\n"
        if known:
            self.world.learn(records)
            log.info("missing: %s", self.world.missing())
            pages = self._saved("pages.json", self.world.read_pages)
            text += "\n\n".join(f"Page {k}: {v}" for k, v in pages.items())
        else:
            log.info("services: %s; missing: %s", {s: t["name"] for s, t in self.world.found.items()}, self.world.missing())
            text += f"Records of the services:\n{json.dumps(records, indent=1)}"
        found = self._saved("brief.json", lambda: self._read_brief(text))
        if known and not found["owner_name"]:       # messages are signed with it; the pages may not say it
            found["owner_name"] = self.world.owner_name()
        if not (self.folder / "left_out.json").exists():
            try:
                left_out = briefmod.write_entries(found, text, self.run_id, self.clock.day(), self.regdir,
                                                    takes_orders=known or "order_submit" in self.world.found)
            except RegistryError:
                (self.folder / "brief.json").unlink()      # misread: read it again on the next try
                self._reading(text).unlink(missing_ok=True)
                raise
            self._saved("left_out.json", lambda: left_out)
        self.rt = Runtime(self.store, self.world.services([]), self.model, self.clock, self.folder, registry_dir=self.regdir)
        self.rt.apply_change = self._apply_change
        self.rt.parallel = PARALLEL
        self.world.go = lambda: not (self.killed() or self.rt.held())
        self.rt.registry()
        now = self.clock.now()
        if known:
            self.world.pilot_price = self._pilot_price
            self._meet(now)
            self._ask_what_they_offer(now)
        for person in found["people"] if not known else []:
            if person["side"] == "owner":
                if not self.store.recall("business", "owner_people", person["id"]):
                    self.store.remember("business", "owner_people", person["id"], {
                        k: person[k] for k in ("name", "role", "address")}, "brief", now)
            elif not self.store.prospect(person["id"]):
                self.store.upsert_prospect(person["id"], person["company"] or "unknown", person["name"],
                                           person["address"] or person["id"], now, role=person["role"],
                                           product_id=self._product(), stage="qualified")
                self.store.remember("prospect", person["id"], "facts", person["facts"], "brief", now)
        if "ask_person" in self.world.found and self.store.recall("business", "owner_people"):
            self.store.add_event("people", "people_known", {"id": "people", "kind": "people_known"}, now)

    def _meet(self, now: str) -> None:
        """People of a market whose records name them. One person per company is written to first; a colleague is
        answered when they write. An outsider is neither a prospect nor the owner's side."""
        first: set[str] = set()
        for p in self.world.people:
            if p["side"] == "owner":
                if not self.store.recall("business", "owner_people", p["id"]):
                    self.store.remember("business", "owner_people", p["id"], {k: p[k] for k in ("name", "role", "address", "ask_about")},
                                        "records", now)
            elif p["side"] == "prospect":
                if not self.store.prospect(p["id"]):
                    self.store.upsert_prospect(p["id"], p["company"], p["name"], p["address"], now, role=p["role"],
                                               product_id=self._product(), stage="new" if p["lead_id"] in first else "qualified")
                    self.store.remember("system", "leads", p["id"], p["lead_id"], "records", now)
                    self.store.remember("prospect", p["id"], "facts", p["facts"], "records", now)
                first.add(p["lead_id"])

    def _ask_what_they_offer(self, now: str) -> None:
        """The market lists what each person can be asked. Those questions are put to the owner's people word for word,
        before any agent asks its own: an answer nobody asked for is a rule nobody knows."""
        if "ask_person" not in self.world.found:
            return
        for p in self.world.people:
            asked = {m["value"]["question"] for m in self.store.recall("business", f"asked:{p['id']}")}
            for q in p["ask_about"][:SUGGESTED] if p["side"] == "owner" else []:
                if q in asked or self.killed():
                    continue
                try:
                    answer = self.world.ask_person(p["id"], q)
                except ServiceError as e:
                    log.info("run %s: %s did not answer: %s", self.run_id, p["id"], e)
                    continue
                self.store.remember("business", f"asked:{p['id']}", f"suggested:{q}"[:200], {"question": q, "answer": answer}, p["id"], now)

    def _pilot_price(self, product_id: str) -> int | None:
        product = self.rt.registry().products.get(product_id) or {}
        return (product.get("pilot") or product.get("price") or {}).get("amount_usd")

    def _read_records(self) -> dict[str, Any]:
        """What every read-only tool that needs no input says: the brief, people, prices, rules, pipeline."""
        out = {}
        for tool in self.world.tools:
            if reads_only(tool) and not required(tool) or tool["name"] == "view":
                try:
                    out[tool["name"]] = self.client.call(tool["name"])
                except McpError as e:
                    if e.retryable:
                        raise
                    out[tool["name"]] = f"(could not be read: {e})"
        return out

    def _product(self) -> str | None:
        return next(iter(self.rt.registry().live_products()), None) if self.rt else None

    def _reading(self, text: str) -> Path:
        return self.folder.parent.parent / "readings" / f"{hashlib.sha256(text.encode()).hexdigest()[:24]}.json"

    def _read_brief(self, text: str) -> Any:
        """The same words are read by a model once; a later run of the same market uses that reading. It is still
        checked against the text like a new one, and deleted if it fails."""
        path = self._reading(text)
        if not path.exists():
            found = self._extract(briefmod.BRIEF_SYSTEM, text, briefmod.BRIEF_SCHEMA, 16000)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(found, indent=1))
        return json.loads(path.read_text())

    def _extract(self, system: str, text: str, schema: dict[str, Any], max_tokens: int) -> Any:
        found, spent = None, None
        try:
            found, spent = self.model.extract(READER_MODEL, system, text, schema, max_tokens)
            return found
        except ModelError as e:
            spent = e.spent
            raise
        finally:
            if spent:
                self.store.add_cost(self.clock.day(), "brief-reader", spent.usd, spent.tokens_in, spent.tokens_out)

    def _apply_change(self, event: dict[str, Any]) -> None:
        """An owner's message, into the registry. If it cannot be read after a few tries, agents get its exact words
        as a rule and may name no price at all, which is safer than naming the old one."""
        text, now = event["text"], self.clock.now()
        if isinstance(self.world, channel_market.ChannelMarket):
            text += self._new_page_lines()
        tries = len(self.store.recall("system", f"change:{event['id']}"))
        try:
            found = self._extract(briefmod.CHANGE_SYSTEM, briefmod.change_text(text, self.regdir), briefmod.CHANGE_SCHEMA, 4000)
            if not (found["prices"] or found["rules"] or found["min_days_between_messages"] is not None
                    or found["max_follow_ups"] is not None):
                self._as_rule(event, now)
                return
            briefmod.write_change(found, text, self.clock.day(), self.regdir)
            self._tell_crm(event)
        except (ModelError, RegistryError) as e:
            self.store.remember("system", f"change:{event['id']}", "failed", str(e), "market", now, replace=False)
            if tries + 1 < CHANGE_TRIES:
                raise
            self._as_rule(event, now)
            self.store.remember("business", "prices", "unclear", str(e), "market", now)
            self.world.notify(f"change:{event['id']}", f"I could not apply your message, so no prices are being sent "
                              f"until you confirm them: {text}", now)

    def _new_page_lines(self) -> str:
        """What the owner's pages say now that they did not say at the start."""
        old = json.loads((self.folder / "pages.json").read_text())
        try:
            new = self.world.read_pages()
        except McpError as e:
            log.warning("run %s: the owner's pages could not be read again: %s", self.run_id, e)
            return ""
        lines = [f"{k}: {line}" for k, v in new.items() for line in v.splitlines()[1:] if line not in old.get(k, "")]
        return "\n\nThe owner's pages now also say:\n" + "\n".join(lines) if lines else ""

    def _tell_crm(self, event: dict[str, Any]) -> None:
        """Our registry already holds the change, so a CRM that is down must not undo it: the owner is told."""
        try:
            self.world.go = lambda: not self.killed()       # this is the change everything else waits for
            self.world.apply_policy(event.get("payload") or {}, event["id"])
        except ServiceError as e:
            log.warning("run %s: the CRM did not take the owner's change: %s", self.run_id, e)
        finally:
            self.world.go = lambda: not (self.killed() or self.rt.held())

    def _as_rule(self, event: dict[str, Any], now: str) -> None:
        self.store.remember("business", "learned_rules", event["id"], {"text": event["text"], "said_by": "the owner"},
                            "owner", now)

    # ---- the worker --------------------------------------------------------------------------------------

    def step(self) -> None:
        """One pass: route what arrived, then let the engine act on it."""
        if self.killed():
            return
        if not self.rt:
            self.setup()
        for ev in self.store.unprocessed_events():
            if ev["kind"] == UNREAD:
                self.rt.apply_changes()     # before an approval is carried out, not after
                self.route(ev["payload"])
                self.store.mark_event_processed(ev["event_id"], self.clock.now())
        self.rt.record_stages()     # an opt-out reaches the pipeline before any long agent work starts
        self._hear()
        waiting = {e["kind"] for e in self.store.unprocessed_events()}
        if not waiting & set(DISCOVERY) and not self.store.recall("system", "outreach_released"):
            now = self.clock.now()
            for p in self.store.prospects():
                if p["stage"] == "qualified":
                    ev = {"id": f"qualified:{p['prospect_id']}", "kind": "prospect_qualified", "prospect_id": p["prospect_id"]}
                    self.store.add_event(ev["id"], ev["kind"], ev, now)
            self.store.remember("system", "outreach_released", "done", True, "market", now)
        elif not waiting:
            daily = {"id": f"daily:{self.clock.day()}", "kind": "daily_08_00"}
            self.store.add_event(daily["id"], daily["kind"], daily, self.clock.now())
        self.rt.tick()

    def _hear(self) -> None:
        """In a market where people answer when spoken to, put the question of our last message to the person who got
        it. Their words then arrive like any other reply. At most ASK_TIMES per person."""
        if not isinstance(self.world, channel_market.ChannelMarket) or self.rt.held():
            return
        for p in self.store.prospects():
            pid = p["prospect_id"]
            asked = self.store.recall("system", "asked_prospects", pid)
            n = asked[-1]["value"]["n"] if asked else 0
            said = [m for m in self.store.recall("prospect", pid, "said")]
            if (p["opted_out"] or p["stage"] in channel_market.SETTLED or n >= ASK_TIMES or not said
                    or said[-1]["value"].get("by") != "us" or "?" not in said[-1]["value"]["body"] or self.killed()):
                continue
            message = said[-1]["entry_id"]
            if asked and asked[-1]["value"]["message"] == message:
                continue
            try:
                words = self.world.ask_person(pid, without_tags(said[-1]["value"]["body"])[-500:])
            except ServiceError as e:
                log.info("run %s: %s did not answer: %s", self.run_id, pid, e)
                words = ""
            self.store.remember("system", "asked_prospects", pid, {"n": n + 1, "message": message}, "market", self.clock.now())
            if words.strip():
                self.rt.ingest({"id": f"in:answer:{pid}:{message}", "kind": "reply_received", "prospect_id": pid, "text": words})

    def poll(self) -> None:
        """What may have changed without an event: the clock, and the owner's answers."""
        if not self.rt:
            return
        if any(t["name"] == "view" for t in self.world.tools):
            self._advance(find(self.client.call("view"), "virtual_now"))
        for a in self.store.approvals("pending"):
            filed = self.store.recall("system", "approval_filed", a["approval_id"])
            state = self.world.approval_state(filed[-1]["value"]) if filed else None
            if state:
                self._decision({**state, "approval_id": filed[-1]["value"]})

    def run(self) -> None:
        backoff, polled = 2.0, 0.0
        while not self.ended.is_set() and not self.killed():
            self._wake.clear()
            self.busy = True
            try:
                if time.monotonic() - polled > POLL_S:
                    polled = time.monotonic()
                    self.poll()
                self.step()
                backoff = 2.0
            except (ModelError, ServiceError, McpError) as e:
                log.warning("run %s: %s; trying again in %.0f s", self.run_id, e, backoff)
                self.ended.wait(backoff)
                backoff = min(60.0, backoff * 2)
            except Exception:
                log.exception("run %s: a step failed", self.run_id)
                self.ended.wait(backoff)
                backoff = min(60.0, backoff * 2)
            finally:
                self.busy = False
            self._wake.wait(3)
