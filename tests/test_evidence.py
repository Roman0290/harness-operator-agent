"""The documents a reader judges us by: their numbers come from files, their links lead somewhere, and nothing real or secret is in them."""
import json
import re

import pytest

from evals import evidence
from opagent.registry import ROOT

PAGES = [p for p in [*ROOT.glob("*.md"), *ROOT.glob("memory/*.md"), *ROOT.glob("traces/*.md")]]


def test_the_tables_in_results_are_made_from_the_files():
    assert (ROOT / "RESULTS.md").read_text() == evidence.rendered(), "run python -m evals.evidence render"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_link_to_a_file_leads_somewhere(page):
    links = re.findall(r"\]\((?!https?://|#)([^)#]+)", page.read_text())
    assert [x for x in links if not (page.parent / x).exists()] == []


def test_every_test_the_build_log_names_exists():
    tests = "".join(p.read_text() for p in (ROOT / "tests").glob("test_*.py"))
    named = re.findall(r"`(test_\w+?)_?(?:\.\.\.)?`", (ROOT / "notes" / "06-build-log.md").read_text())
    assert [n for n in named if f"def {n}" not in tests] == []


def test_every_message_and_address_in_the_evidence_stayed_in_the_sandbox():
    text = "".join(p.read_text() for d in ("traces", "memory") for p in (ROOT / d).rglob("*.json*"))
    addresses = set(re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text))
    assert {a for a in addresses if not a.endswith((".test", ".local", ".example"))} == set()
    assert not re.search(r"sk-[\w-]{12,}|shr_\w{8,}|Bearer ", text)


def test_the_sim_hours_traces_hold_no_words_of_that_market():
    for path in (ROOT / "traces" / "market-week").glob("*.jsonl"):
        for line in path.read_text().splitlines():
            assert set(json.loads(line)) <= set(evidence.SHOWN)
