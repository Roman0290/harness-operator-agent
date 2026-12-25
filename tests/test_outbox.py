"""An action that is already done answers with its first result."""
from opagent.executor import Action
from tests.conftest import reply


def test_a_second_send_for_the_same_reply_returns_the_first_result(world):
    rt = world["rt"]
    world["script"].add("conversation", Action("send_reply", {"body": "Hello."}), Action("send_reply", {"body": "Hello again."}))
    rt.ingest(reply("amara", "Hi", "e1"))
    first, second = rt.tick()[0].outcomes
    assert second["outcome"] == "done" and second["result"]["repeat"]
    assert [m["body"] for m in rt.sandbox.sent()] == ["Hello."]


def test_a_calendar_outage_does_not_stop_an_answer(world):
    from opagent.services import ServiceError
    rt = world["rt"]

    class Down:
        def free_slots(self):
            raise ServiceError("503")
    rt.services.calendar = Down()
    world["script"].add("conversation", Action("send_reply", {"body": "Hello."}))
    rt.ingest(reply("amara", "Hi", "e1"))
    rt.tick()
    assert len(rt.sandbox.sent()) == 1
