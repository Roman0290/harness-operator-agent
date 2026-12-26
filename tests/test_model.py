"""The model adapter, through the real SDK, against a fake HTTP server."""
import json

import anthropic
import httpx2
import pytest

from opagent.model import TOOLS, ClaudeModel
from opagent.registry import load
from tests.conftest import reply


class FakeApi:
    def __init__(self):
        self.requests, self.answers = [], []

    def answer(self, *blocks, stop="tool_use", status=200):
        self.answers.append((status, blocks, stop))

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append((request, body))
        status, blocks, stop = self.answers.pop(0)
        if status != 200:
            return httpx2.Response(status, json={"type": "error", "error": {"type": "api_error", "message": "no"}})
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": list(blocks),
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 200}})


def call(name, **args):
    return {"type": "tool_use", "id": "toolu_1", "name": name, "input": {"why": "because", **args}}


@pytest.fixture()
def api(world):
    fake = FakeApi()
    client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(
        transport=httpx2.MockTransport(fake)))
    world["rt"].model = ClaudeModel(client)
    return fake


def ask(rt, text="What does the pilot cost?"):
    rt.ingest(reply("amara", text, "e1"))
    return rt.tick()


def test_every_tool_in_the_registry_has_a_schema():
    reg = load()
    assert {t["name"] for a in reg.runnable_agents() for t in reg.agent(a).get("tools", [])} <= set(TOOLS)


def test_a_reply_is_answered_and_its_cost_recorded(world, api):
    rt = world["rt"]
    api.answer(call("send_reply", body="The pilot is $1,500."))
    ask(rt)
    assert [m["body"] for m in rt.sandbox.sent()] == ["The pilot is $1,500."]
    # Haiku: 1000 in at $0.10 and 200 out at $0.50 per million
    assert rt.store.cost_today(rt.clock.day(), "conversation") == pytest.approx(0.0002)
    _, body = api.requests[0]
    assert "What does the pilot cost?" in body["messages"][0]["content"]
    assert "What does the pilot cost?" not in body["system"]


def test_the_model_cannot_redirect_an_action_to_another_prospect(world, api):
    rt = world["rt"]
    api.answer(call("send_reply", body="Hello", prospect_id="sami"))
    ask(rt)
    assert rt.sandbox.sent() == []


def test_a_tool_outside_the_agents_record_is_dropped(world, api):
    api.answer(call("submit_order", request_text="do it"))
    ask(world["rt"])
    assert world["rt"].sandbox.orders() == [] and world["rt"].store.approvals("pending") == []


def test_an_unavailable_service_is_tried_again_at_the_next_heartbeat(world, api):
    rt = world["rt"]
    api.answer(status=529)
    api.answer(call("send_reply", body="The pilot is $1,500."))
    assert [r.status for r in ask(rt)] == ["model_failed"]
    rt.tick()
    rt.tick()
    assert len(rt.sandbox.sent()) == 1 and len(api.requests) == 2


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
def test_a_cut_off_or_refused_answer_runs_nothing_and_tells_the_owner(world, api, stop):
    rt = world["rt"]
    api.answer(call("send_reply", body="The pilot is"), stop=stop)
    ask(rt)
    rt.tick()
    assert rt.sandbox.sent() == [] and len(api.requests) == 1
    assert any("could not handle e1" in n["text"] for n in rt.sandbox.owner_inbox())
    assert rt.store.cost_today(rt.clock.day(), "conversation") > 0


def test_openrouter_key_is_read_from_env_file(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    with pytest.raises(RuntimeError, match="no model key"):
        ClaudeModel.from_env(env)
    env.write_text("OPENROUTER_API_KEY=abc\n")
    m = ClaudeModel.from_env(env)
    assert m.openrouter and str(m.client.base_url).startswith("https://openrouter.ai/api")


def test_openrouter_gets_its_own_model_name(world, api):
    world["rt"].model.openrouter = True
    api.answer(stop="end_turn")
    ask(world["rt"])
    assert api.requests[0][1]["model"] == "anthropic/claude-haiku-5.5"


def test_a_reply_waits_when_the_model_account_is_out_of_credit(world):
    """B20: a 402 ended the run for good, so the customer's reply was never answered."""
    from opagent.executor import ModelError, Proposal
    from tests.conftest import reply
    rt = world["rt"]
    broke = {"left": 1}
    scripted = rt.model.propose

    def propose(*a):
        if broke["left"]:
            broke["left"] -= 1
            client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=httpx2.Client(
                transport=httpx2.MockTransport(lambda r: httpx2.Response(402, json={"error": {"message": "more credits"}}))))
            return ClaudeModel(client).propose(*a)
        return scripted(*a)
    rt.model.propose = propose
    from opagent.executor import Action
    world["script"].add("conversation", Action("send_reply", {"body": "Here is the answer [C1]."}))
    rt.ingest(reply("amara", "a question", "q-1"))
    rt.tick()
    assert rt.sandbox.sent() == []
    rt.tick()
    assert [m["body"] for m in rt.sandbox.sent()] == ["Here is the answer."]


def test_the_free_model_replaces_the_one_in_every_record_only_when_asked(world, api, tmp_path):
    from opagent.model import FREE
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_API_KEY=abc\n")
    assert ClaudeModel.from_env(env).only == ""
    env.write_text("OPENROUTER_API_KEY=abc\nOPAGENT_MODEL=free\n")
    assert ClaudeModel.from_env(env).only == FREE
    world["rt"].model.openrouter, world["rt"].model.only = True, FREE
    api.answer(stop="end_turn")
    ask(world["rt"])
    assert api.requests[0][1]["model"] == FREE


def test_the_paid_model_answers_customers_until_its_allowance_ends_and_then_the_free_one(world, api):
    from opagent.model import CALL_AT_MOST, FREE, KEPT_FOR_READING
    m = world["rt"].model
    m.openrouter, m.only, m.paid_usd = True, FREE, KEPT_FOR_READING + CALL_AT_MOST + 0.0001
    for i in range(2):
        api.answer(stop="end_turn")
        world["rt"].ingest(reply("amara", "What does it cost?", f"e{i}"))
        world["rt"].tick()
    assert [b["model"] for _, b in api.requests] == ["anthropic/claude-haiku-5.5", FREE]


def test_customer_messages_leave_enough_credit_to_read_an_owner_change(world, api):
    """A price change can come late in the run; messages before it must not have spent what reads it."""
    from opagent.model import FREE, KEPT_FOR_READING
    m = world["rt"].model
    m.openrouter, m.only, m.paid_usd = True, FREE, KEPT_FOR_READING
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    api.answer(stop="end_turn")
    world["rt"].ingest(reply("amara", "What does it cost?", "e0"))
    world["rt"].tick()
    for _ in range(2):
        api.answer(call("record", n=1))
        m.extract("claude-haiku-5-5", "Read it.", "The price is now $1.", schema, 4000)
    assert [b["model"] for _, b in api.requests] == [FREE] + ["anthropic/claude-haiku-5.5"] * 2


def test_when_the_free_model_reaches_its_daily_limit_the_paid_one_answers_and_the_free_one_is_left_alone(world, api):
    """Graded run 1: the limit came late, credit was left, and the last two customers got no answer."""
    from opagent.model import CALL_AT_MOST, FREE
    from opagent.executor import ModelError
    m = world["rt"].model
    m.openrouter, m.only, m.paid_usd, m.hedge_s = True, FREE, CALL_AT_MOST + 0.001, 0.0
    real = m._create

    def limited(name, *ask):
        if name == FREE and not m.free_from:
            api.requests.append((None, {"model": FREE}))
            m.free_from = 9e12
            raise ModelError("limit", retry=True)
        return real(name, *ask)
    m._create = limited
    for i in range(2):
        api.answer(call("send_reply", body="The pilot is $1,500."))
        world["rt"].ingest(reply("amara", "What does it cost?", f"e{i}"))
        world["rt"].tick()
    assert [b["model"] for _, b in api.requests] == [FREE, "anthropic/claude-haiku-5.5", "anthropic/claude-haiku-5.5"]


def test_the_free_model_is_asked_once_what_a_message_still_needs(world, api):
    """Practice run 3: a customer asked for a call and a pilot; the free model started the pilot and stopped."""
    from opagent.model import FREE
    m = world["rt"].model
    m.openrouter, m.only = True, FREE
    api.answer(call("ask_owner", text="They want a pilot."))
    api.answer(call("ask_owner", text="Again."), call("send_reply", body="The pilot is $1,500."))
    ask(world["rt"])
    assert [x["body"] for x in world["rt"].sandbox.sent()] == ["The pilot is $1,500."]
    assert len(api.requests) == 2 and "ask_owner" in api.requests[1][1]["messages"][0]["content"].split("already called")[1]


def test_values_written_as_text_are_read_as_the_schema_asks():
    from opagent.model import tidy
    s = {"type": "object", "properties": {"weeks": {"type": ["integer", "null"]}, "n": {"type": "number"}, "name": {"type": "string"},
                                          "tags": {"type": "array", "items": {"type": "string"}}}}
    assert tidy({"weeks": "None", "n": "4", "name": "None", "tags": '["a"]'}, s) == {"weeks": None, "n": 4, "name": "None", "tags": ["a"]}


def test_a_stalled_free_model_is_asked_again_and_the_first_answer_is_used():
    """Practice run 4: one answer took about five minutes, and most of the market passed meanwhile."""
    import threading
    import time
    from types import SimpleNamespace

    from opagent.model import FREE
    n, gate = [], threading.Event()

    def create(**request):
        n.append(1)
        if len(n) == 1:
            gate.wait(5)
            return "late"
        return "quick"
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    client.with_options = lambda **kw: client
    m = ClaudeModel(client, openrouter=True, only=FREE)
    m.hedge_s, t = 0.05, time.monotonic()
    assert m._send(FREE)(model=FREE) == "quick" and time.monotonic() - t < 2
    gate.set()
