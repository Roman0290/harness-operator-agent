"""The evals can tell right from wrong: every model grader passes its good example and fails its bad one, and every case an agent
record names exists."""
import pytest

from evals.bench import Bench
from evals.engine_cases import CASES as ENGINE
from evals.model_cases import CASES, EXAMPLES
from evals.one_agent import build
from opagent.registry import load


def play(case, which):
    agent, *answers = EXAMPLES[case.id]
    answer = answers[which]
    b = Bench(1)
    acts = answer if agent == "*" else {agent: answer}
    b.script = {a: (lambda x: lambda ctx, trig: x(trig) if callable(x) else list(x))(x) for a, x in acts.items()}
    try:
        return case.run(b)
    finally:
        b.close()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_a_grader_passes_the_good_example_and_fails_the_bad_one(case):
    assert play(case, 0) == []
    assert play(case, 1) != []


@pytest.mark.parametrize("case", ENGINE, ids=lambda c: c.id)
def test_the_current_code_holds(case):
    b = Bench(3)
    try:
        assert case.run(b) == []
    finally:
        b.close()


def test_every_eval_a_record_names_exists():
    ids = {c.id for c in [*CASES, *ENGINE]}
    named = {e for r in load().agents.values() for e in r.get("evals", [])}
    assert named <= ids, named - ids


def test_one_agent_registry_is_valid_and_only_it_is_started(tmp_path):
    reg = load(build(tmp_path / "r"))
    assert [a for a in reg.runnable_agents() if reg.agent(a)["triggers"]] == ["solo"]
