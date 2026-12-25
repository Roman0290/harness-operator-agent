"""Writes the results table in FAILURES.md from evals/results/engine.json: `python -m evals.report`."""
from __future__ import annotations

import json

from evals.run import OUT
from evals.variants import VARIANTS
from opagent.registry import ROOT
from opagent.render import between


def table() -> str:
    d = json.loads((OUT / "engine.json").read_text())
    k, r = d["k"], d["results"]
    out = [f"Engine and records `{d['version']['digest']}`, k = {k} runs with different people, words and timing.\n\n",
           "| failure put back in | eval case | before: passed | now: passed | pass^k before → now |\n|---|---|---|---|---|\n"]
    for name, (case, _) in VARIANTS.items():
        b, n = r[name][case], r["current"][case]
        out.append(f"| `{name}` | `{case}` | {b['passed']} of {k} | {n['passed']} of {k} | {b['pass^k']} → {n['pass^k']} |\n")
    now = r["current"]
    out.append(f"\nAll engine cases on the current version: {sum(x['pass^k'] for x in now.values())} of {len(now)} pass all {k} runs.\n")
    return "".join(out)


if __name__ == "__main__":
    path = ROOT / "FAILURES.md"
    path.write_text(between(path, "results", table()))
    print("wrote FAILURES.md")
