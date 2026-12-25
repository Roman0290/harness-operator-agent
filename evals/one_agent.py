"""One agent that does everything, to measure what splitting the work gives us: `python -m evals.one_agent FOLDER` writes a copy
of the registries in which a single record, `solo`, has every agent's instructions, tools, context and triggers. The engine,
the policy, the model and the evals stay the same, so a difference comes from the split alone."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import yaml

from opagent.registry import REGISTRY_DIR, load

SPLIT = ["conversation", "keeper", "lead", "liaison", "outreach", "pilot", "research"]
MODEL = "claude-haiku-5-5"          # the same model as the split agents, so only the split differs


def build(folder: Path) -> Path:
    shutil.copytree(REGISTRY_DIR, folder)
    reg = load(REGISTRY_DIR)
    records = {a: reg.agent(a) for a in SPLIT}
    base = reg.agents["prospect-facing"]["instructions"].rstrip()
    tools, sources, jobs = {}, {}, []
    for a, r in records.items():
        tools |= {t["name"]: t for t in r["tools"]}
        for s in r["context_recipe"]["sources"]:
            if s["source"] not in sources or s["max_tokens"] > sources[s["source"]]["max_tokens"]:
                sources[s["source"]] = s
        own = reg.agents[a]["instructions"].strip()
        jobs.append(f"## When this run was started by {', '.join(t.split(':', 1)[1] for t in r['triggers'])}\n{own}")
    solo = {
        "identity": {"id": "solo", "version": 1},
        "role": {"purpose": "Run the whole sales job: plan, research, write, answer, book, order, report.", "serves_measure": "qualified calls booked with the owner"},
        "instructions": base + "\n\nThis run was started by {trigger_kind}. Do only the job below that names it.\n\n" + "\n\n".join(jobs),
        "model": {"name": MODEL, "max_tokens_per_step": 3000, "max_turns": 16, "cost_cap_usd_per_day": 5.0},
        "tools": list(tools.values()),
        "context_recipe": {"sources": list(sources.values()), "keep_out": ["secrets", "raw traces"], "total_max_tokens": 60000},
        "memory": {"read": ["prospect", "system", "business"], "write": ["prospect", "system", "business"]},
        "triggers": sorted({t for r in records.values() for t in r["triggers"]}),
        "evals": sorted({e for r in records.values() for e in r["evals"]}),
        "lineage": [{"version": 1, "date": "2026-12-24", "by": "owner-roman", "why": "comparison only: one agent against several"}],
    }
    (folder / "agents" / "solo.yaml").write_text(yaml.safe_dump(solo, sort_keys=False, allow_unicode=True, width=120))
    for a in SPLIT:             # kept, because the owner's rules name them, but nothing starts them
        path = folder / "agents" / f"{a}.yaml"
        entry = yaml.safe_load(path.read_text())
        entry["triggers"] = []
        for x in entry["lineage"]:
            x["date"] = str(x["date"])
        path.write_text(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))
    load(folder)
    return folder


if __name__ == "__main__":
    print(build(Path(sys.argv[1])))
