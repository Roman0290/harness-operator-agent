"""Claude through the signed-in Claude Code program: same request in, same answer out, and nothing else let in."""
import json
from types import SimpleNamespace

import pytest

from opagent.brief import in_dollars
from opagent.claude_code import ClaudeCode
from opagent.executor import ModelError
from opagent.model import ClaudeModel

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def program(out, seen):
    def run(command, **kw):
        seen.append((command, kw))
        return SimpleNamespace(stdout=out if isinstance(out, str) else json.dumps(out), stderr="")
    return run


def test_an_answer_becomes_tool_calls_and_its_tokens_are_counted(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    monkeypatch.setenv("CLAUDECODE", "1")
    seen = []
    out = {"structured_output": {"actions": [{"tool": "record", "input": {"n": 5}}]},
           "usage": {"input_tokens": 1000, "output_tokens": 200}}
    m = ClaudeModel(ClaudeCode(program(out, seen)))
    found, spent = m.extract("claude-haiku-5-5", "Read it.", "Five.", SCHEMA, 100)
    assert found == {"n": 5} and spent.usd == pytest.approx(0.0002)
    command, kw = seen[0]
    assert command[command.index("--tools") + 1] == "" and command[command.index("--setting-sources") + 1] == ""
    assert not {"OPENROUTER_API_KEY", "CLAUDECODE"} & set(kw["env"]) and kw["input"] == "Five."


@pytest.mark.parametrize("out", ["not json", {"is_error": True, "result": "You have reached your usage limit"}])
def test_no_answer_leaves_the_work_waiting_and_a_reached_limit_is_not_asked_again_at_once(out):
    seen = []
    m = ClaudeModel(ClaudeCode(program(out, seen)))
    for _ in range(2):
        with pytest.raises(ModelError) as e:
            m.extract("claude-haiku-5-5", "Read it.", "Five.", SCHEMA, 100)
        assert e.value.retry
    assert len(seen) == (1 if isinstance(out, dict) else 2)


@pytest.mark.parametrize("read, text, dollars", [
    (500000, "The pilot is now $5,000 (500000 cents).", 5000), (5000, "The pilot is now $5,000 (500000 cents).", 5000),
    (60000, "Price: $600/month (60000 cents)", 600), (500000, '{"new_pilot_price_cents": 500000}', 5000),
    (18000, "The plan is $18,000.", 18000), (None, "500000 cents", None)])
def test_a_price_read_in_cents_is_kept_in_dollars(read, text, dollars):
    """Haiku read "$5,000 (500000 cents)" as 500000, a hundred times the price."""
    assert in_dollars(read, text) == dollars
