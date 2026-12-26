"""A product that did not exist yesterday is sold by the same agents, from one new file and no new code."""
import yaml

from opagent.executor import Action
from tests.conftest import reply


def test_a_new_product_file_goes_from_a_found_team_to_one_placed_order(world):
    folder = world["regdir"] / "products"
    entry = yaml.safe_load((folder / "delivery-harness.yaml").read_text())
    entry.update(id="flaky-test-repair", name="Flaky test repair")
    entry["pilot"]["amount_usd"] = 900
    (folder / "flaky-test-repair.yaml").write_text(yaml.safe_dump(entry, sort_keys=False))

    rt, script = world["rt"], world["script"]
    rt.services.market.entries = [{"id": "oak", "company": "Oak", "size": 9, "builds": "payroll in Python", "backlog": "flaky tests"}]
    script.add("research", Action("create_prospect", {"prospect_id": "nora", "company": "Oak", "person": "Nora L", "address": "n@oak.test",
                                                      "product_id": "flaky-test-repair", "score": 3, "reason": "flaky tests"}))
    script.add("outreach", Action("send_message_new_wording", {"subject": "Flaky tests", "body": "Hi Nora, the pilot is $900. Worth a call?"}))
    rt.ingest({"id": "found", "kind": "research_requested", "company_id": "oak"})
    rt.tick()
    rt.tick()
    (first,) = rt.store.approvals("pending")        # new wording waits for the owner
    rt.decide(first["approval_id"], True)
    assert [m["to_addr"] for m in rt.sandbox.sent()] == ["n@oak.test"]

    script.add("conversation", Action("start_pilot", {"request_text": "Five flaky tests", "product_id": "flaky-test-repair"}))
    script.add("pilot", Action("submit_order", {"request_text": "Five flaky tests"}))
    rt.ingest(reply("nora", "Yes, let us start the pilot at $900.", "yes-1"))
    rt.tick()
    rt.tick()
    (order,) = rt.store.approvals("pending")        # so does the order
    assert rt.sandbox.orders() == []
    rt.decide(order["approval_id"], True)
    rt.tick()
    assert [o["order_id"] for o in rt.sandbox.orders()] == ["pilot:nora:flaky-test-repair"]
    assert {"research", "outreach", "conversation", "pilot"} <= {c["agent"] for c in rt.model.calls}
