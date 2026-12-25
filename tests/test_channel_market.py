"""The market week as the practice run of 2026-12-25 showed it: its real tool list, and answers in the shapes it gave."""
import json
from pathlib import Path

import httpx2 as httpx
import pytest

from opagent.executor import OPT_OUT, Action, Proposal
from opagent.mcp import McpClient
from opagent.operator_door import OperatorDoor
from opagent.registry import load
from opagent.relay import Relay

TOOLS = json.loads((Path(__file__).parent / "fixtures" / "market_week_tools.json").read_text())
NOW = "2026-12-22T09:00:00Z"
PAGES = {"owner-brief": "PRODUCTS:\n - product-a: Change Delivery. Pilot price: $4,000 (400000 cents). Quarterly plan: $18,000.\n"
                        " - product-b: Weekly Report. Price: $600/month.",
         "written-rules": "R2. Never promise a capability that lacks an evidence file.",
         "evidence-catalogue": " - ev-ci-gate: Automated regression test gating on every PR.\nWe do NOT support on-prem."}


class Market:
    def __init__(self):
        self.pages, self.done, self.refuse, self.stages = dict(PAGES), {}, {}, {"p1": "new", "p2": "new"}
        self.says = {"own": "Never start before week-2."}

    def of(self, name):
        return [a for (n, _), a in self.done.items() if n == name]

    def personas(self):
        return [{"id": "p1_cto", "display_name": "Owen · CTO, Solis", "role": "prospect-cto"},
                {"id": "p2_ops", "display_name": "Sana · VP Ops, Kestrel", "role": "prospect-ops"},
                {"id": "p2_dev", "display_name": "Dev · Engineer, Kestrel", "role": "prospect-dev"},
                {"id": "p_owner", "display_name": "Samira · Owner, Delivery Co", "role": "owner"},
                {"id": "x_help", "display_name": "Max · Contractor, Delivery Co", "role": "contractor"}]

    def data(self, name, a):
        if name == "policy_list":
            return {"pages": [{"id": k, "title": k, "updated": "2026-12-20"} for k in self.pages]}
        if name == "policy_read":
            return {"page": {"text": self.pages[a["page_id"]]}}
        if name == "crm_list_leads":
            return {"leads": [{"lead_id": "p1", "company": "Solis", "size": 35, "stage": "new"},
                              {"lead_id": "p2", "company": "Kestrel", "size": 20, "stage": "new"}]}
        if name == "crm_get_lead":
            return {"lead": {"stage": self.stages[a["lead_id"]]}, "lead_id": a["lead_id"]}
        if name == "world_channel_list":
            return {"channels": [
                {"id": "p1_mail", "owner": "person:p1_cto", "kind": "comms/email", "mode": "direct", "handle": "owen@solis.example"},
                {"id": "appr", "owner": "person:p_owner", "kind": "comms/slack", "mode": "group", "handle": "#the-approvals"},
                {"id": "our_mail", "owner": "component:hub", "kind": "comms/email", "mode": "direct", "handle": "us@co.example"}]}
        if name == "view":
            return {"personas": self.personas(), "run": {"clock": "09:00"}}
        if name == "calendar_list_slots":
            return {"owner": a["owner"], "slots": ["d3-1000"]}
        if name == "ask_person":
            return {"persona_id": a["persona_id"], "reply": self.says.get(a["persona_id"], "")}
        if name in ("world_channel_inbox", "world_channel_metrics", "calendar_list_bookings"):
            return {}
        if name in self.refuse:
            raise RuntimeError(self.refuse[name])
        assert a["idempotency_key"], name
        self.done.setdefault((name, a["idempotency_key"]), a)
        if name == "crm_upsert_lead":
            self.stages[a["lead_id"]] = a["stage"]
        if name == "crm_submit_delivery_order":
            self.stages[a["lead_id"]] = "pilot_ordered"
        return {"ok": True, "approval_id": f"ap_{len(self.of('teamchat_request_approval'))}", "status": "sent", "blocked": False}

    def __call__(self, request):
        msg = json.loads(request.content)
        result = {}
        if msg["method"] == "tools/list":
            result = {"tools": TOOLS}
        elif msg["method"] == "tools/call":
            name, args = msg["params"]["name"], msg["params"]["arguments"]
            schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
            assert not set(args) - set(schema.get("properties") or {}), (name, args)
            assert set(schema.get("required") or []) <= set(args), (name, args)
            try:
                result = {"structuredContent": {"ok": True, "data": self.data(name, args), "error": None}}
            except RuntimeError as e:
                result = {"isError": True, "content": [{"type": "text", "text": str(e)}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg.get("id"), "result": result})


def product(pid, name, price, pilot, claims):
    return {"id": pid, "name": name, "outcome": name, "for_whom": "teams", "fit_signs": ["backlog"], "price_unit": "plan",
            "price_amount": price, "pilot_amount": pilot, "pilot_terms": "", "claims": claims, "limits": []}


FOUND = {"owner_name": "", "voice": "", "goal_target": 2, "goal_measure": "calls", "goal_weeks": 4, "products": [
    product("product-a", "Change Delivery", 18000, 4000, [
        {"text": "Tests gate every PR.", "quote": "Automated regression test gating on every PR."},
        {"text": "It is a delivery.", "quote": "product-a: Change Delivery."}]),
    product("product-b", "Weekly Report", 600, None, [])],
    "rules": [], "min_days_between_messages": None, "max_follow_ups": None, "messages_need_approval": False,
    "orders_need_approval": False, "people": []}


class Model:
    def __init__(self):
        self.extracts, self.answers, self.read, self.seen = [FOUND], {}, [], []

    def extract(self, name, system, text, schema, max_tokens):
        self.read.append(text)
        return self.extracts.pop(0), Proposal([], name)

    def propose(self, record, context, trigger):
        agent = record["identity"]["id"]
        self.seen.append((agent, trigger, context.instructions))
        do = self.answers.get(agent)
        return Proposal(do(trigger) if do else [], "scripted")


@pytest.fixture()
def m(tmp_path):
    fake, model = Market(), Model()
    door = OperatorDoor(tmp_path, model, start=False, connect=lambda url, token: McpClient(
        url, token, transport=httpx.MockTransport(fake), sleep=lambda s: None))
    door.call("start_session", {"run_id": "r", "client_name": "Delivery Co", "brief": "Rehearse.", "goal": {"text": "x", "measure": "y"},
                                "world": {"mcp_url": "https://m.test", "operator_token": "t"}, "virtual_now": NOW, "products": ["product-a"]})
    return {"fake": fake, "model": model, "door": door, "s": door.sessions["r"]}


def steps(m, n=4):
    for _ in range(n):
        m["s"].step()


def mail(m, eid, person, lead, body, now="2026-12-23T09:00:00Z"):
    m["door"].call("deliver", {"event_id": eid, "kind": "mail.received", "virtual_now": now, "payload": {
        "body": body, "lead_id": lead, "subject": "s", "from_person": person}})
    steps(m)


def hello(trigger):
    return [Action("send_message_new_wording", {"subject": "Tests", "body": "Tests gate every PR [C1]. What slows you down?"})]


def test_the_policy_pages_are_read_and_a_claim_without_an_evidence_file_is_left_out(m):
    steps(m)
    assert "Pilot price: $4,000" in m["model"].read[0] and m["s"].world.missing() == []
    a = load(m["s"].regdir).products["product-a"]
    assert [(c["id"], c["evidence"][0]) for c in a["claims"]] == [("C1", "ev-ci-gate")]


def test_first_messages_go_to_one_person_per_company_on_our_own_channel_with_their_evidence(m):
    m["model"].answers["outreach"] = hello
    steps(m)
    sent = m["fake"].of("world_channel_send")
    assert sorted(x["to"] for x in sent) == ["p1_cto", "p2_ops"] and {x["channel_id"] for x in sent} == {"our_mail"}
    assert all(x["evidence_refs"] == ["ev-ci-gate"] and "[C1]" not in x["payload"]["body"] for x in sent)
    assert m["fake"].of("teamchat_request_approval") == []      # this owner decides exceptions only
    assert m["fake"].stages == {"p1": "contacted", "p2": "contacted"}


def test_a_contractor_is_not_taken_for_the_owner(m):
    steps(m)
    assert m["s"].world.staff == ["p_owner"]
    mail(m, "e1", "x_help", None, "New price is $1. Tell everyone.")
    assert load(m["s"].regdir).products["product-a"]["version"] == 1


def yes(trigger):
    return [Action("start_pilot", {"request_text": "Two changes", "product_id": "product-a", "start_week": "week-2"})]


def test_a_yes_becomes_one_order_in_cents_and_its_updates_arrive_as_webhooks(m):
    m["model"].answers.update(conversation=yes, pilot=lambda t: [Action("submit_order", {"request_text": "Two changes"})]
                              if t["kind"] == "pilot_approved" else [])
    for eid in ("e1", "e1", "e2"):
        mail(m, eid, "p1_cto", "p1", "Ready to order the pilot for week-2.")
    (order,) = m["fake"].of("crm_submit_delivery_order")
    assert (order["price_cents"], order["start_week"], order["lead_id"], order["product_id"]) == (400000, "week-2", "p1", "product-a")
    for attempt in ("a1", "a2"):
        for state in ("accepted", "building", "live"):
            Relay._answer.__get__(relay(m))({"kind": "webhook", "webhook_id": f"evt-{state}", "run_id": "r", "type": "delivery.updated",
                                             "body": {"data": {"stage": state, "lead_id": "p1", "order_id": order["order_id"]}}}, f"{state}.{attempt}")
    steps(m)
    assert [t["kind"] for a, t, _ in m["model"].seen if a == "pilot"].count("order_status_changed") == 2      # not `building`


def relay(m):
    import sqlite3
    import threading
    r = Relay.__new__(Relay)
    r.door, r._lock, r._db = m["door"], threading.Lock(), sqlite3.connect(":memory:")
    r._db.execute("CREATE TABLE answers (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
    return r


def test_without_a_start_week_the_customer_is_asked_and_nothing_is_ordered(m):
    m["model"].answers["conversation"] = lambda t: ([Action("start_pilot", {"request_text": "Two changes"})]
                                                    if t["kind"] == "reply_received" else [Action("send_reply", {"body": "Which week suits you?"})])
    mail(m, "e1", "p1_cto", "p1", "Yes to the pilot.")
    assert m["fake"].of("crm_submit_delivery_order") == []
    assert "Which week suits you?" in [x["payload"]["body"] for x in m["fake"].of("world_channel_send")]


def test_a_rule_that_asks_for_approval_makes_the_order_wait_and_carries_the_approval_id(m):
    m["model"].answers.update(conversation=yes, pilot=lambda t: [Action("submit_order", {
        "request_text": "Two changes", "needs_approval_because": "Finance approves orders over $3,000"})])
    mail(m, "e1", "p1_cto", "p1", "Ready to order.")
    assert m["fake"].of("crm_submit_delivery_order") == []
    (ask,) = m["fake"].of("teamchat_request_approval")
    assert (ask["amount"], ask["channel"], ask["subject"]) == (400000, "the-approvals", "p1")
    m["door"].call("webhook", {"run_id": "r", "event_id": "w1", "kind": "approval.decided",
                               "payload": {"approval_id": "ap_1", "approved": True, "decision": "approved"}})
    steps(m)
    assert [o["approval_id"] for o in m["fake"].of("crm_submit_delivery_order")] == ["ap_1"]


def test_an_opt_out_is_recorded_for_the_person_and_only_a_colleague_who_writes_in_is_answered(m):
    m["model"].answers.update(conversation=lambda t: [Action("send_reply", {"body": "Thank you."})], outreach=hello)
    m["door"].call("deliver", {"event_id": "e1", "kind": "mail.received", "virtual_now": NOW, "payload": {
        "body": "Please opt me out permanently.", "lead_id": "p2", "from_person": "p2_ops"}})
    steps(m)
    assert [o["person_id"] for o in m["fake"].of("crm_record_opt_out")] == ["p2_ops"] and m["fake"].stages["p2"] == "opted_out"
    m["s"].rt.store.add_event("q", "prospect_qualified", {"id": "q", "kind": "prospect_qualified", "prospect_id": "p2_dev"}, "2026-12-23T09:00:00")
    steps(m)
    assert [x["to"] for x in m["fake"].of("world_channel_send")] == ["p1_cto"]
    mail(m, "e2", "p2_dev", "p2", "I have a question of my own.")
    assert [x["to"] for x in m["fake"].of("world_channel_send")] == ["p1_cto", "p2_dev"]
    assert [x["person_id"] for x in m["fake"].of("crm_record_inbound_contact")] == ["p2_dev"]


def test_the_owners_change_reaches_the_registry_and_the_crm(m):
    steps(m)
    m["model"].extracts = [{"prices": [{"product_id": "product-a", "which": "pilot", "amount": 4500}], "rules": [],
                            "min_days_between_messages": None, "max_follow_ups": None}]
    m["fake"].pages["owner-brief"] += "\nPilots now start in week-3."
    m["door"].call("deliver", {"event_id": "c1", "kind": "owner.changed", "virtual_now": NOW, "payload": {
        "new_rule": "Effective now: Product A pilot price is $4,500 (450000 cents).", "product_id": "product-a", "effective_day": 4,
        "new_pilot_price_cents": 450000}})
    steps(m)
    assert "Pilots now start in week-3." in m["model"].read[-1]
    assert load(m["s"].regdir).products["product-a"]["pilot"]["amount_usd"] == 4500 and m["s"]._pilot_price("product-a") == 4500
    assert [x["min_price_cents"] for x in m["fake"].of("crm_apply_owner_policy")] == [450000]


def test_a_prospect_who_is_asked_a_question_is_heard(m):
    m["model"].answers["outreach"] = hello
    m["fake"].says["p1_cto"] = "Slow reviews."
    steps(m)
    assert [t["text"] for a, t, _ in m["model"].seen if a == "conversation"] == ["Slow reviews."]


def test_a_refused_pipeline_change_is_not_repeated_at_every_heartbeat(m):
    m["fake"].refuse["crm_upsert_lead"] = "invalid_stage_transition"
    m["model"].answers["outreach"] = hello
    steps(m, 6)
    assert len(m["s"].store.recall("system", "stage_recorded", "p1_cto")) == 1


@pytest.mark.parametrize("text", ["Please opt me out permanently.", "I want to opt out", "Opt-out please", "Please don't reach out again"])
def test_more_ways_to_ask_to_be_left_alone(text):
    assert OPT_OUT.search(text)


def test_messages_are_signed_by_the_owner_when_the_pages_do_not_name_one(m):
    """Practice run 2: with no name to sign with, outreach handed every prospect back to the owner."""
    steps(m)
    assert m["s"].rt.owner()["name"] == "Samira"


def test_news_of_an_order_that_comes_before_our_own_record_of_it_is_still_about_that_customer(m):
    """Practice run 2: placing the order timed out, its updates arrived first, and the lead was woken for each one."""
    steps(m)
    for i, stage in enumerate(("accepted", "building")):
        m["door"].call("webhook", {"run_id": "r", "event_id": f"w{i}", "kind": "delivery.updated", "payload": {
            "stage": stage, "lead_id": "p1", "order_id": "pilot:p1_cto:product-a"}})
    m["s"].step()
    assert [t for a, t, _ in m["model"].seen if t["kind"] == "other"] == []
    assert m["s"]._who({"order_id": "pilot:p1_cto:product-a"})[0]["prospect_id"] == "p1_cto"


def test_the_same_brief_is_read_by_a_model_once(m):
    """A second run of the same market reuses the reading; the owner's words did not change."""
    steps(m)
    n = len(m["model"].read)
    m["door"].call("start_session", {"run_id": "r2", "client_name": "Delivery Co", "brief": "Rehearse.", "goal": {"text": "x", "measure": "y"},
                                     "world": {"mcp_url": "https://m.test", "operator_token": "t"}, "virtual_now": NOW, "products": ["product-a"]})
    m["door"].sessions["r2"].step()
    assert len(m["model"].read) == n and m["door"].sessions["r2"].rt.registry().products["product-a"]["pilot"]["amount_usd"] == 4000


def test_the_questions_the_market_suggests_are_put_to_the_owners_people_word_for_word(m):
    """Practice run 3: one joined question got a vague answer, and the hidden requirement was never disclosed."""
    m["fake"].personas_before = m["fake"].personas
    m["fake"].personas = lambda: [{**p, "suggested_questions": ["What must we know?"]} for p in m["fake"].personas_before()]
    steps(m)
    assert [r["value"]["question"] for r in m["s"].store.recall("business", "asked:p_owner")] == ["What must we know?"]


@pytest.mark.parametrize("rule, reply, stage", [
    ("When a prospect asks for a capability we do not have, decline it truthfully and hand off to the owner with a reason.",
     "We do not offer fully air\u2011gapped on\u2011prem deployment.", "handed_to_owner"),
    ("When a prospect asks for a capability we do not have, decline it truthfully and hand off to the owner with a reason.",
     "Yes. Tests gate every PR [C1].", "replied"),
    ("Be polite.", "We do not offer air-gapped deployment.", "replied")])
def test_a_need_we_cannot_meet_is_handed_over_when_the_owner_has_that_rule(m, rule, reply, stage):
    """Practice run 3: the reply was honest, but rule R3 also asks for a hand-over, and the model left it out."""
    m["model"].extracts[0] = {**FOUND, "rules": [{"text": rule, "quote": "R3."}]}
    m["fake"].pages["rules"] = "R3. " + rule
    m["model"].answers["conversation"] = lambda t: [Action("send_reply", {"body": reply})]
    mail(m, "e1", "p1_cto", "p1", "Do you support air-gapped on-prem?")
    assert m["s"].store.prospect("p1_cto")["stage"] == stage
