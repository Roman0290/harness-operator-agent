"""Registries: owner, products and agents as schema-checked records.

An entry that fails its schema or a cross-check is never returned to an agent: `load()` raises on the
first problem, and `check()` returns every problem so a person can fix them all at once.

Run `python -m opagent.registry` to check the registries (and, with WEEK2_REPO set to a local checkout of a
product's evidence repository, that every evidence path exists at the pinned commit).
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_DIR = ROOT / "registries"
KINDS = ("owners", "products", "agents")
SCHEMA_FOR = {"owners": "owner.schema.json", "products": "product.schema.json", "agents": "agent.schema.json"}

# Fields a concrete (runnable) agent must have after its base record is merged in.
AGENT_RUNNABLE_FIELDS = ("role", "instructions", "model", "tools", "context_recipe", "memory", "triggers")
# Factory contract v1 tools a pilot order needs.
FACTORY_V1_TOOLS = {"submit_order", "order_status"}


class RegistryError(Exception):
    pass


@dataclass
class Registry:
    owners: dict[str, dict[str, Any]] = field(default_factory=dict)
    products: dict[str, dict[str, Any]] = field(default_factory=dict)
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)   # raw records, before extends

    def agent(self, agent_id: str) -> dict[str, Any]:
        """The runnable record: the agent merged over its base records."""
        rec = self.agents.get(agent_id)
        if rec is None:
            raise RegistryError(f"unknown agent {agent_id}")
        if rec["identity"].get("abstract"):
            raise RegistryError(f"agent {agent_id} is a base record and cannot run")
        return resolve_agent(agent_id, self.agents)

    def runnable_agents(self) -> list[str]:
        return sorted(a for a, r in self.agents.items() if not r["identity"].get("abstract"))

    def live_products(self) -> list[str]:
        return sorted(p for p, r in self.products.items() if r["status"] == "live")


# ---- merging a record with its base -----------------------------------------------------------------

def merge_agent(base: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """Child fields win, except where a base rule must survive any override:
    - instructions: base text first, then the child's (the base rules stay in every prompt)
    - context_recipe.keep_out and evals: the union (a child can add, never remove)
    - lineage and identity: the child's own
    """
    out = copy.deepcopy(base)
    for key, value in child.items():
        if key == "instructions" and base.get("instructions"):
            out[key] = base["instructions"].rstrip() + "\n\n" + value
        elif key == "context_recipe":
            merged = copy.deepcopy(base.get("context_recipe", {}))
            merged.update({k: v for k, v in value.items() if k != "keep_out"})
            merged["keep_out"] = _union(base.get("context_recipe", {}).get("keep_out", []), value.get("keep_out", []))
            out[key] = merged
        elif key == "evals":
            out[key] = _union(base.get("evals", []), value)
        else:
            out[key] = copy.deepcopy(value)
    out["identity"] = copy.deepcopy(child["identity"])
    out["lineage"] = copy.deepcopy(child["lineage"])
    return out


def resolve_agent(agent_id: str, raw: dict[str, dict[str, Any]], _seen: tuple[str, ...] = ()) -> dict[str, Any]:
    if agent_id in _seen:
        raise RegistryError(f"agent extends loop: {' -> '.join(_seen + (agent_id,))}")
    rec = raw[agent_id]
    parent = rec["identity"].get("extends")
    if not parent:
        return copy.deepcopy(rec)
    if parent not in raw:
        raise RegistryError(f"agent {agent_id} extends unknown agent {parent}")
    return merge_agent(resolve_agent(parent, raw, _seen + (agent_id,)), rec)


def _union(a: list, b: list) -> list:
    return list(dict.fromkeys([*a, *b]))


# ---- loading and checking ---------------------------------------------------------------------------

def _schemas(registry_dir: Path) -> dict[str, dict]:
    return {kind: json.loads((registry_dir / "schemas" / name).read_text()) for kind, name in SCHEMA_FOR.items()}


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Safe YAML, with dates kept as text: the schemas check them as ISO date strings."""


_Loader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


@lru_cache(maxsize=256)
def _parsed(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)


def read_yaml(path: Path) -> Any:
    """The file is read every time; only parsing the same text again is saved. So a changed price is never missed."""
    return copy.deepcopy(_parsed(path.read_text()))


def _read_entries(registry_dir: Path, kind: str) -> list[tuple[Path, Any]]:
    folder = registry_dir / kind
    return [(p, read_yaml(p)) for p in sorted(folder.glob("*.yaml"))]


def check(registry_dir: Path = REGISTRY_DIR) -> tuple[Registry, list[str]]:
    """Read every entry and return the registry of valid entries plus every problem found."""
    schemas = _schemas(registry_dir)
    problems: list[str] = []
    reg = Registry()

    for kind in KINDS:
        validator = jsonschema.Draft202012Validator(schemas[kind], format_checker=jsonschema.FormatChecker())
        for path, entry in _read_entries(registry_dir, kind):
            where = f"{kind}/{path.name}"
            errors = sorted(validator.iter_errors(entry), key=lambda e: list(e.path))
            if errors:
                problems += [f"{where}: {'/'.join(map(str, e.path)) or '(top)'}: {e.message}" for e in errors]
                continue
            entry_id = entry["identity"]["id"] if kind == "agents" else entry["id"]
            version = entry["identity"]["version"] if kind == "agents" else entry["version"]
            if path.stem != entry_id:
                problems.append(f"{where}: file name must be the id ({entry_id}.yaml)")
            if entry["lineage"][-1]["version"] != version:
                problems.append(f"{where}: last lineage entry is version {entry['lineage'][-1]['version']}, entry is version {version}")
            getattr(reg, kind)[entry_id] = entry

    problems += _cross_checks(reg)
    return reg, problems


def _cross_checks(reg: Registry) -> list[str]:
    problems: list[str] = []

    for pid, p in reg.products.items():
        where = f"products/{pid}"
        if p["owner"] not in reg.owners:
            problems.append(f"{where}: owner {p['owner']} is not in the owner registry")
        claim_ids = [c["id"] for c in p["claims"]]
        limit_ids = [lim["id"] for lim in p["limits"]]
        for label, ids in (("claim", claim_ids), ("limit", limit_ids)):
            dupes = {i for i in ids if ids.count(i) > 1}
            if dupes:
                problems.append(f"{where}: repeated {label} ids {sorted(dupes)}")
        for o in p.get("objections", []):
            for cid in o.get("claims", []):
                if cid not in claim_ids:
                    problems.append(f"{where}: objection '{o['question']}' cites unknown claim {cid}")
            for lid in o.get("limits", []):
                if lid not in limit_ids:
                    problems.append(f"{where}: objection '{o['question']}' cites unknown limit {lid}")
        ch = p["delivery_channel"]
        if ch["type"] == "factory_v1" and not FACTORY_V1_TOOLS <= set(ch.get("tools", [])):
            problems.append(f"{where}: a factory_v1 channel needs tools {sorted(FACTORY_V1_TOOLS)}")
        if p["pilot"] and "units" in p["pilot"] and p["pilot"]["units"] * p["price"]["amount_usd"] < p["pilot"]["amount_usd"]:
            problems.append(f"{where}: the pilot costs more than its units at the normal price")

    for oid, o in reg.owners.items():
        ids = [r["id"] for r in o["rules"]]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            problems.append(f"owners/{oid}: repeated rule ids {sorted(dupes)}")
        for r in o["rules"]:
            kind, _, target = r["scope"].partition(":")
            if kind == "product" and target not in reg.products:
                problems.append(f"owners/{oid}: rule {r['id']} names unknown product {target}")
            if kind == "agent" and target not in reg.agents:
                problems.append(f"owners/{oid}: rule {r['id']} names unknown agent {target}")
            if r.get("replaced_by") and r["replaced_by"] not in ids:
                problems.append(f"owners/{oid}: rule {r['id']} is replaced by unknown rule {r['replaced_by']}")

    for aid, a in reg.agents.items():
        try:
            resolved = resolve_agent(aid, reg.agents)
        except RegistryError as e:
            problems.append(f"agents/{aid}: {e}")
            continue
        if a["identity"].get("abstract"):
            continue
        missing = [f for f in AGENT_RUNNABLE_FIELDS if f not in resolved]
        if missing:
            problems.append(f"agents/{aid}: a runnable agent needs {missing} (in itself or its base)")
        tools = [t["name"] for t in resolved.get("tools", [])]
        dupes = {t for t in tools if tools.count(t) > 1}
        if dupes:
            problems.append(f"agents/{aid}: repeated tools {sorted(dupes)}")
        recipe = resolved.get("context_recipe", {})
        total = recipe.get("total_max_tokens")
        parts = sum(s["max_tokens"] for s in recipe.get("sources", []))
        if total is not None and parts > total:
            problems.append(f"agents/{aid}: context sources add up to {parts} tokens, above the total of {total}")

    return problems


def check_evidence(reg: Registry, repo_path: Path) -> list[str]:
    """Every evidence path of every product exists in `repo_path` at the product's pinned commit."""
    problems: list[str] = []
    for pid, p in reg.products.items():
        commit = p["evidence_source"]["commit"]
        try:
            listed = subprocess.run(["git", "-C", str(repo_path), "ls-tree", "-r", "--name-only", commit],
                                    capture_output=True, text=True, check=True).stdout.splitlines()
        except subprocess.CalledProcessError as e:
            problems.append(f"products/{pid}: cannot list commit {commit} in {repo_path}: {e.stderr.strip()}")
            continue
        files = set(listed)
        for item in [*p["claims"], *p["limits"]]:
            for path in item["evidence"]:
                found = path in files if not path.endswith("/") else any(f.startswith(path) for f in files)
                if not found:
                    problems.append(f"products/{pid}: {item['id']} evidence {path} is not in commit {commit[:8]}")
    return problems


def load(registry_dir: Path = REGISTRY_DIR) -> Registry:
    reg, problems = check(registry_dir)
    if problems:
        raise RegistryError("registry has problems:\n  " + "\n  ".join(problems))
    return reg


def main() -> int:
    reg, problems = check()
    repo = os.environ.get("WEEK2_REPO")
    if repo and not problems:
        problems += check_evidence(reg, Path(repo))
    if problems:
        print("FAILED")
        for p in problems:
            print(f"  {p}")
        return 1
    print(f"ok: {len(reg.owners)} owner(s), {len(reg.products)} product(s), "
          f"{len(reg.runnable_agents())} runnable agent(s) of {len(reg.agents)} record(s)"
          + (f"; evidence checked in {repo}" if repo else "; evidence not checked (set WEEK2_REPO)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
