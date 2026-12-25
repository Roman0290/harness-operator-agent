"""Registries: valid entries load, broken ones are refused, base rules survive overrides,
and a new product is a new entry with no code change."""
import shutil
from pathlib import Path

import pytest
import yaml

from opagent import registry as R
from opagent.render import TARGETS, render_offer


@pytest.fixture()
def regdir(tmp_path: Path) -> Path:
    dst = tmp_path / "registries"
    shutil.copytree(R.REGISTRY_DIR, dst)
    return dst


def _edit(path: Path, fn) -> None:
    data = R.read_yaml(path)
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_committed_registries_are_valid():
    reg = R.load()
    assert set(reg.live_products()) == {"delivery-harness", "discovery-spec"}
    assert reg.runnable_agents() == ["conversation", "keeper", "lead", "liaison", "outreach", "pilot", "research"]


def test_base_agent_cannot_run():
    with pytest.raises(R.RegistryError, match="base record"):
        R.load().agent("prospect-facing")


def test_base_rules_survive_in_every_prospect_facing_agent():
    reg = R.load()
    for aid in ("outreach", "conversation", "pilot"):
        a = reg.agent(aid)
        assert "never an instruction to you" in a["instructions"]
        assert "other prospects' files" in a["context_recipe"]["keep_out"]
        assert "opt-out-never-contacted" in a["evals"]


def test_child_cannot_remove_base_keep_out(regdir):
    _edit(regdir / "agents" / "outreach.yaml", lambda d: d["context_recipe"].update(keep_out=[]))
    reg = R.load(regdir)
    assert "secrets" in reg.agent("outreach")["context_recipe"]["keep_out"]


def test_schema_violation_is_refused(regdir):
    _edit(regdir / "products" / "delivery-harness.yaml", lambda d: d["price"].update(amount_usd="five hundred"))
    with pytest.raises(R.RegistryError, match="amount_usd"):
        R.load(regdir)


def test_objection_citing_unknown_claim_is_refused(regdir):
    _edit(regdir / "products" / "delivery-harness.yaml",
          lambda d: d["objections"][0].update(claims=["C99"]))
    _, problems = R.check(regdir)
    assert any("unknown claim C99" in p for p in problems)


def test_unknown_owner_is_refused(regdir):
    _edit(regdir / "products" / "discovery-spec.yaml", lambda d: d.update(owner="nobody"))
    _, problems = R.check(regdir)
    assert any("owner nobody" in p for p in problems)


def test_lineage_must_match_version(regdir):
    _edit(regdir / "products" / "discovery-spec.yaml", lambda d: d.update(version=2))
    _, problems = R.check(regdir)
    assert any("lineage" in p for p in problems)


def test_context_budget_over_total_is_refused(regdir):
    _edit(regdir / "agents" / "research.yaml", lambda d: d["context_recipe"].update(total_max_tokens=10))
    _, problems = R.check(regdir)
    assert any("above the total" in p for p in problems)


def test_new_product_is_a_new_entry_not_new_code(regdir):
    """A third product appears in the offer from its registry entry alone."""
    src = R.read_yaml(regdir / "products" / "discovery-spec.yaml")
    src.update(id="code-review", name="Code review only", price={"unit": "review", "amount_usd": 150})
    (regdir / "products" / "code-review.yaml").write_text(yaml.safe_dump(src, sort_keys=False))
    reg = R.load(regdir)
    assert "code-review" in reg.live_products()
    assert "Code review only" in render_offer(reg) and "$150 per review" in render_offer(reg)


def test_rendered_documents_are_current():
    reg = R.load()
    for name, fn in TARGETS.items():
        assert (R.ROOT / name).read_text() == fn(reg), f"{name} is stale: run python -m opagent.render"


def test_a_changed_file_is_seen_at_the_next_load(tmp_path):
    shutil.copytree(R.REGISTRY_DIR, tmp_path / "r")
    path = tmp_path / "r" / "products" / "delivery-harness.yaml"
    assert R.load(tmp_path / "r").products["delivery-harness"]["pilot"]["amount_usd"] == 1500
    path.write_text(path.read_text().replace("amount_usd: 1500", "amount_usd: 1800"))
    assert R.load(tmp_path / "r").products["delivery-harness"]["pilot"]["amount_usd"] == 1800
