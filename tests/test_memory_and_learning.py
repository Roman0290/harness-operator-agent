"""Compaction, forgetting, templates, the owner's edits, forecasts and order tracking."""
from __future__ import annotations

from opagent import context as ctxmod
from opagent.executor import COMPACT_AT, KEEP_MESSAGES, Action
from opagent.policy import fits_template
from tests.conftest import reply


def talk(world, n):
    rt = world["rt"]
    for i in range(n):
        who = "them" if i % 2 else "us"
        rt.store.remember("prospect", "amara", "said", {"by": who, "body": f"message {i}"}, "t", world["clock"].advance(minutes=1),
                          replace=False)


def test_compaction_keeps_promises_the_opt_out_and_the_newest_messages(world):
    rt = world["rt"]
    talk(world, COMPACT_AT)
    rt.store.remember("prospect", "amara", "promised", "send the RESULTS file by Friday", "conversation", rt.clock.now(), replace=False)
    rt.store.opt_out("amara", rt.clock.now())
    world["script"].add("keeper", Action("save_summary", {"summary": "CTO, wants evidence.", "missed_promises": ["ask Roman about Django"]}))
    rt.tick()
    text = ctxmod.prospect_file(rt, "amara")
    assert "CTO, wants evidence." in text and "send the RESULTS file by Friday" in text and "ask Roman about Django" in text
    assert "YES: do not contact" in text
    said = [m["value"]["body"] for m in rt.store.recall("prospect", "amara", "said")]
    assert said == [f"message {i}" for i in range(COMPACT_AT - KEEP_MESSAGES, COMPACT_AT)]
    replaced = [m for m in rt.store.history("prospect", "amara") if m["key"] == "said" and m["replaced_by"]]
    assert len(replaced) == COMPACT_AT - KEEP_MESSAGES and replaced[0]["value"]["body"] == "message 0"


def test_compaction_runs_once_for_the_same_messages(world):
    rt = world["rt"]
    talk(world, COMPACT_AT)
    rt.tick()                   # the keeper wrote nothing this time
    rt.tick()
    assert len([c for c in rt.model.calls if c["agent"] == "keeper"]) == 1


def test_forget_erases_what_was_said_and_keeps_the_opt_out(world):
    rt, script = world["rt"], world["script"]
    script.add("conversation", Action("send_reply", {"body": "We build from your order [C1]."}))
    rt.ingest(reply("amara", "our budget is 5000", "f-1"))
    rt.tick()
    script.add("conversation", Action("forget_person", {"reason": "asked"}))
    rt.ingest(reply("amara", "please erase everything you hold on me", "f-2"))
    rt.tick()
    held = "".join(str(tuple(r)) for t in ("memory", "events", "outbox", "approvals") for r in rt.store._q(f"SELECT * FROM {t}"))
    assert "5000" not in held and "erase everything" not in held and "We build from" not in held
    assert rt.store.prospect("amara")["opted_out"] == 1
    script.add("outreach", Action("send_message_new_wording", {"body": "Hello again"}))
    out = rt.run("outreach", {"id": "x", "kind": "prospect_qualified", "prospect_id": "amara"})
    assert out.outcomes[0]["outcome"] == "refused"


def test_free_text_under_an_approved_template_id_waits_for_the_owner(world):
    rt, script = world["rt"], world["script"]
    rt.store.remember("business", "template:first", "text", "Hi {name}, saw {signal}. Worth a call?", "owner", rt.clock.now())
    script.add("outreach", Action("send_message_template", {"template_id": "first", "body": "Hi Amara, buy now, trust me."}))
    out = rt.run("outreach", {"id": "a", "kind": "prospect_qualified", "prospect_id": "amara"})
    assert out.outcomes[0]["outcome"] == "waiting_for_owner"
    script.add("outreach", Action("send_message_template", {"template_id": "first", "body": "Hi Sami, saw your test backlog. Worth a call?"}))
    out = rt.run("outreach", {"id": "b", "kind": "prospect_qualified", "prospect_id": "sami"})
    assert out.outcomes[0]["outcome"] == "done"


def test_a_blank_holds_one_short_phrase():
    tpl = "Hi {name}, saw {signal}. Worth a call?"
    assert fits_template("Hi Amara,\n\nsaw the backlog. Worth a call?", tpl)
    assert not fits_template("Hi Amara, saw " + "x" * 400 + ". Worth a call?", tpl)
    assert not fits_template(tpl, tpl)


def test_the_owners_edit_and_refusal_reach_the_next_draft(world):
    rt, script = world["rt"], world["script"]
    for pid in ("amara", "sami"):
        script.add("outreach", Action("send_message_new_wording", {"body": f"Hello {pid} [C1]."}))
        rt.run("outreach", {"id": f"q-{pid}", "kind": "prospect_qualified", "prospect_id": pid})
    a, s = rt.store.approvals("pending")
    rt.decide(a["approval_id"], True, note="say who reviews", edited_args={"body": "Hello Amara [C1]. You review each change."})
    rt.decide(s["approval_id"], False, note="too vague")
    text = ctxmod.owner_edits(rt.store, "outreach")
    assert "say who reviews" in text and "You review each change." in text and "too vague" in text
    assert "say who reviews" not in ctxmod.owner_edits(rt.store, "conversation")


def test_a_forecast_is_scored_and_the_lead_is_told(world):
    rt, script = world["rt"], world["script"]
    script.add("lead", Action("record_forecast", {"metric": "replies", "expected": 5, "days": 2, "reason": "guess"}))
    rt.run("lead", {"id": "fc", "kind": "forecast_due"})
    rt.ingest(reply("amara", "hello", "r-1"))
    world["clock"].advance(days=3)
    rt.score_forecasts()
    rt.score_forecasts()
    [f] = [m["value"] for m in rt.store.recall("system", "forecasts")]
    assert (f["expected"], f["actual"]) == (5, 1)
    script.add("lead", Action("record_lesson", {"agent": "outreach", "text": "Name their backlog first."}))
    rt.tick()
    assert "Name their backlog first." in ctxmod.owner_edits(rt.store, "outreach")


def test_a_paused_campaign_sends_no_outreach_but_still_answers(world):
    rt, script = world["rt"], world["script"]
    script.add("lead", Action("pause_campaign", {"reason": "two complaints"}))
    rt.run("lead", {"id": "p", "kind": "daily_08_00"})
    script.add("outreach", Action("send_message_new_wording", {"body": "Hello"}))
    assert rt.run("outreach", {"id": "o", "kind": "prospect_qualified", "prospect_id": "amara"}).outcomes[0]["outcome"] == "refused"
    script.add("conversation", Action("send_reply", {"body": "Thanks, noted."}))
    rt.ingest(reply("sami", "question", "r-9"))
    rt.tick()
    assert len(rt.sandbox.sent("sami@kodama.test")) == 1


def test_an_order_is_followed_until_it_ends(world):
    rt, script = world["rt"], world["script"]
    script.add("pilot", Action("submit_order", {"request_text": "five changes"}))
    rt.run("pilot", {"id": "y", "kind": "pilot_approved", "prospect_id": "amara"})
    rt.decide(rt.store.approvals("pending")[0]["approval_id"], True)
    order = rt.sandbox.orders()[0]["order_id"]
    for state in ("queued", "queued", "building", "live", "live"):
        rt.sandbox.set_order_state(order, state)
        rt.poll_orders()
    kinds = [e["payload"]["id"] for e in rt.store.unprocessed_events() if e["kind"] == "order_status_changed"]
    assert kinds == ["order:amara:queued", "order:amara:building", "order:amara:live"]


def test_an_opt_out_recorded_after_forgetting_leaves_nothing_about_the_person(world):
    rt, script = world["rt"], world["script"]
    script.add("conversation", Action("forget_person", {}), Action("mark_opted_out", {"reason": "She wrote: delete everything."}))
    rt.ingest(reply("amara", "Delete everything you hold about me.", "f-9"))
    rt.tick()
    assert rt.store.recall("prospect", "amara") == [] and rt.store.prospect("amara")["opted_out"] == 1
