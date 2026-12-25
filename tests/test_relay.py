"""The MCP client and the relay loop, against fake servers."""
import json

import httpx2 as httpx
import pytest

from opagent.mcp import McpClient, McpError, unwrap
from opagent.relay import Relay, redact


def server(answers):
    """An MCP server whose tools/call answers come from a list: a dict result, or an HTTP status."""
    seen = []

    def handle(request):
        msg = json.loads(request.content)
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {}})
        if msg["method"] != "tools/call":
            return httpx.Response(202)
        seen.append(msg["params"])
        answer = answers.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"structuredContent": answer}})
    client = McpClient("https://world.test/mcp", "tok", transport=httpx.MockTransport(handle), sleep=lambda s: None)
    return client, seen


def test_a_keyed_call_is_retried_with_the_same_arguments():
    client, seen = server([503, {"sent": True}])
    assert client.call("mail_send", {"idempotency_key": "k1"}) == {"sent": True}
    assert seen[0] == seen[1]


def test_a_call_that_may_have_acted_is_not_repeated():
    client, seen = server([503, {"sent": True}])
    with pytest.raises(McpError):
        client.call("ask_person", {}, repeatable=False)
    assert len(seen) == 1


def test_the_envelope_is_unwrapped_and_its_errors_raise():
    ok = {"structuredContent": {"ok": True, "data": {"status": "ok", "response": {"id": 1}}, "error": None}}
    assert unwrap("t", ok) == {"id": 1}
    with pytest.raises(McpError) as e:
        unwrap("t", {"structuredContent": {"ok": False, "data": None, "error": {"message": "503 unavailable"}}})
    assert e.value.retryable


class Control:
    def __init__(self):
        self.replies = []

    def call(self, tool, args):
        self.replies.append((tool, args))
        return {"status": "accepted"}


def test_an_item_offered_twice_is_handled_once_and_answered_the_same(tmp_path):
    calls, control = [], Control()

    class Door:
        def call(self, tool, args):
            calls.append(tool)
            return {"n": len(calls)}
    relay = Relay(Door(), None, control, tmp_path)
    item = {"message_id": "m1", "kind": "call", "tool": "deliver", "args": {"world_token": "s3cret"}}
    relay.take(item)
    relay.take(item)
    assert calls == ["deliver"]
    assert control.replies[0] == control.replies[1] == ("endpoint_reply", {"message_id": "m1", "output": {"n": 1}})
    assert "s3cret" not in (tmp_path / "inbox.jsonl").read_text()


def test_redact_hides_nested_credentials():
    assert redact({"world": {"app_token": "x", "url": "u"}}) == {"world": {"app_token": "***", "url": "u"}}
