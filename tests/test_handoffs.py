"""Work that passes between agents: events one agent queues have to start the next one."""
from opagent.executor import Action


def test_a_qualified_prospect_starts_outreach(world):
    rt, script = world["rt"], world["script"]
    script.add("research", Action("score_fit", {"prospect_id": "amara", "score": 3, "reason": "backlog"}))
    rt.ingest({"id": "r1", "kind": "research_requested", "company_id": "brightlane"})
    rt.tick()
    rt.tick()
    assert "outreach" in [c["agent"] for c in rt.model.calls]


def test_two_research_tasks_in_one_run_are_both_queued(world):
    rt, script = world["rt"], world["script"]
    rt.services.market.entries = [{"id": "a"}, {"id": "b"}]
    script.add("lead", Action("assign_task", {"event": "research_requested", "company_id": "a"}),
               Action("assign_task", {"event": "research_requested", "company_id": "b"}))
    rt.run("lead", {"id": "day1", "kind": "daily_08_00"})
    assert sorted(e["payload"]["company_id"] for e in rt.store.unprocessed_events()) == ["a", "b"]


def test_research_scores_in_the_same_step_and_outreach_sees_the_public_facts(world):
    from opagent import context as ctxmod
    rt, script = world["rt"], world["script"]
    rt.services.market.entries = [{"id": "oak", "company": "Oak", "size": 9, "builds": "payroll in Python", "backlog": "70 tickets"}]
    script.add("research", Action("create_prospect", {"prospect_id": "nora", "company": "Oak", "person": "Nora L", "address": "n@oak.test",
                                                      "product_id": "delivery-harness", "score": 3, "reason": "a backlog"}))
    rt.run("research", {"id": "f", "kind": "research_requested", "company_id": "oak"})
    assert rt.store.prospect("nora")["stage"] == "qualified"
    assert "70 tickets" in ctxmod.prospect_file(rt, "nora")


def test_two_agents_booking_one_slot_at_once_make_one_call(world):
    from concurrent.futures import ThreadPoolExecutor

    from opagent.services import ServiceError
    sb = world["rt"].sandbox
    slot = sb.free_slots()[0]

    def book(i):
        try:
            return sb.book(f"k{i}", slot, f"p{i}@x.test", "2026-12-28T09:00:00")["new"]
        except ServiceError:
            return False
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(book, range(40))) == 1
    assert len(sb.calls()) == 1


def test_a_task_for_a_prospect_who_does_not_exist_is_refused(world):
    """From a model eval: the lead named "nora at Oakline" as an id, and the task would have started on nobody."""
    rt, script = world["rt"], world["script"]
    script.add("lead", Action("assign_task", {"event": "prospect_qualified", "prospect_id": "nora at Oakline"}))
    rt.run("lead", {"id": "day1", "kind": "daily_08_00"})
    assert rt.store.unprocessed_events() == []


def test_a_first_message_is_assigned_once_and_only_while_it_is_due(world):
    """Practice run 2: three lead runs assigned the same first message, one after the prospect was handed over."""
    rt, script = world["rt"], world["script"]
    task = Action("assign_task", {"event": "prospect_qualified", "prospect_id": "nora"})
    rt.store.upsert_prospect("nora", "Oak", "Nora L", "n@oak.test", rt.clock.now(), product_id="delivery-harness", stage="qualified")
    for i, stage in enumerate(("qualified", "qualified", "handed_to_owner")):
        rt.store.set_stage("nora", stage, rt.clock.now())
        script.add("lead", task)
        rt.run("lead", {"id": f"day{i}", "kind": "daily_08_00"})
    assert len([e for e in rt.store.unprocessed_events() if e["kind"] == "prospect_qualified"]) == 1
