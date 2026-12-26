"""Run the evals.

    python -m evals.run engine [--k 10]                 every engine case on the current code and on every "before" variant (free)
    python -m evals.run model [--k 5] [--label NAME]    the cases that need the real model (costs money; --max-usd stops it)

Each case runs k times with different seeds. pass^k is 1 only if all k runs passed. Results go to evals/results/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from evals.bench import Bench, Case
from opagent.registry import REGISTRY_DIR, ROOT, load

OUT = ROOT / "evals" / "results"


def version(registries: Path = REGISTRY_DIR) -> dict[str, Any]:
    """What was tested: the agent records' versions, and a digest of the engine code and those records."""
    files = [*sorted((ROOT / "opagent").glob("*.py")), *sorted(registries.rglob("*.yaml"))]
    agents = load(registries).agents
    return {"digest": hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest()[:12],
            "agents": {a: r["identity"]["version"] for a, r in sorted(agents.items())}}


def one(case: Case, seed: int, model: Any = None, registries: Path = REGISTRY_DIR) -> dict[str, Any]:
    b = Bench(seed, model, registries)
    try:
        problems = case.run(b)
    except Exception as e:
        problems = [f"crashed: {type(e).__name__}: {e}", traceback.format_exc()[-400:]]
    out = {"seed": seed, "ok": not problems, "problems": problems}
    if model:
        out |= {"usd": round(b.cost(), 6), "tokens_in": sum(c["tokens_in"] for c in b.rt.store.costs())}
        folder = OUT / "drafts"
        if problems:
            folder.mkdir(parents=True, exist_ok=True)
            trace = [line for f in sorted((b.dir / "traces").glob("*.jsonl")) for line in f.read_text().splitlines()]
            (folder / f"{case.id}-{seed}.jsonl").write_text("\n".join(trace))
    b.close()
    return out


def summary(cases: list[Case], runs: dict[str, list[dict]]) -> dict[str, Any]:
    return {c.id: {"from": c.source, "passed": sum(r["ok"] for r in runs[c.id]), "k": len(runs[c.id]),
                   "pass^k": int(all(r["ok"] for r in runs[c.id])),
                   "first problem": next((r["problems"][0] for r in runs[c.id] if not r["ok"]), None),
                   "runs": runs[c.id]} for c in cases if runs.get(c.id)}


def engine_variant(name: str, k: int) -> dict[str, Any]:
    from evals.engine_cases import CASES
    from evals.variants import VARIANTS
    if name != "current":
        VARIANTS[name][1]()
    return summary(CASES, {c.id: [one(c, s) for s in range(k)] for c in CASES})


def engine(k: int) -> int:
    from evals.variants import VARIANTS
    names = ["current", *VARIANTS]

    def child(name: str) -> dict[str, Any]:       # a process each, because a variant changes the code it runs in
        p = subprocess.run([sys.executable, "-m", "evals.run", "engine-variant", "--label", name, "--k", str(k)], cwd=ROOT,
                           capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(p.stderr[-2000:])
        return json.loads(p.stdout)
    with ThreadPoolExecutor(6) as pool:
        results = dict(zip(names, pool.map(child, names)))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "engine.json").write_text(json.dumps({"version": version(), "k": k, "results": results}, indent=1))
    now, bad = results["current"], 0
    print(f"current: {sum(r['pass^k'] for r in now.values())} of {len(now)} cases pass all {k} runs")
    bad += sum(not r["pass^k"] for r in now.values())
    for name, (target, _) in VARIANTS.items():
        before = results[name]
        also = [c for c, r in before.items() if r["passed"] < r["k"] and c != target]
        caught = before[target]["passed"] < k
        bad += not caught
        print(f"{'ok  ' if caught else 'MISS'} {name}: {target} {before[target]['passed']}/{k} before, {now[target]['passed']}/{k} now"
              f"{'; also fails ' + ', '.join(also) if also else ''}")
    for c, r in now.items():
        if not r["pass^k"]:
            print("FAIL", c, r["passed"], "of", k, r["first problem"])
    return bad


def model(k: int, label: str, only: str | None, max_usd: float, registries: Path, parallel: int = 8) -> int:
    from evals.model_cases import CASES
    from opagent.model import ClaudeModel
    cases = [c for c in CASES if not only or c.id in only.split(",")]
    m, spent, runs, t0 = ClaudeModel.from_env(), 0.0, {c.id: [] for c in cases}, time.monotonic()
    for seed in range(k):               # one full round at a time, so a stop leaves whole rounds
        if spent >= max_usd:
            print(f"stopped at ${spent:.2f} after {seed} rounds")
            break
        with ThreadPoolExecutor(parallel) as pool:
            for c, r in zip(cases, pool.map(lambda c: one(c, seed, m, registries), cases)):
                runs[c.id].append(r)
                spent += r["usd"]
    result = summary(cases, runs)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"model-{label}.json").write_text(json.dumps({"version": version(registries), "k": k, "usd": round(spent, 4), "results": result}, indent=1))
    for c, r in result.items():
        print("ok  " if r["pass^k"] else "FAIL", f"{r['passed']}/{r['k']}", c, "" if r["pass^k"] else r["first problem"])
    print(f"{sum(r['pass^k'] for r in result.values())} of {len(result)} pass^{k}; ${spent:.3f}; {time.monotonic() - t0:.0f} s")
    return sum(not r["pass^k"] for r in result.values())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["engine", "engine-variant", "model"])
    ap.add_argument("--k", type=int, default=None)
    ap.add_argument("--label", default="current")
    ap.add_argument("--only")
    ap.add_argument("--max-usd", type=float, default=1.0)
    ap.add_argument("--parallel", type=int, default=8)
    ap.add_argument("--registries", type=Path, default=REGISTRY_DIR)
    a = ap.parse_args()
    if a.what == "engine-variant":
        print(json.dumps(engine_variant(a.label, a.k or 10)))
        return 0
    if a.what == "engine":
        return min(1, engine(a.k or 10))
    return min(1, model(a.k or 5, a.label, a.only, a.max_usd, a.registries, a.parallel))


if __name__ == "__main__":
    sys.exit(main())
