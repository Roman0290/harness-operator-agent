"""The evidence behind RESULTS.md. Every number there is made here, from files in this repository.

    python -m evals.evidence collect     copy the finished runs from data/ (git-ignored) into traces/, memory/ and evals/results/
    python -m evals.evidence render      write the tables in RESULTS.md from those copies

A test fails when RESULTS.md and the files disagree.
"""
from __future__ import annotations

import json
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from opagent.registry import ROOT

RESULTS, TRACES, MEMORY = ROOT / "evals" / "results", ROOT / "traces", ROOT / "memory"
SALES = ROOT / "data" / "sales" / "main"
GRADED = {"graded-1": "01a2b0d7-b066-76e2-8755-e7a5c79aa619", "graded-2": "01a2b14a-e931-7255-afd7-db9369c9969e"}
# What a market-week trace line may show here. The words of that market are Sim Hours' own and others may still be
# graded on them, so texts and arguments are left out; what our agents did, and what it cost, is all kept.
SHOWN = ("at", "run_id", "agent", "agent_version", "step", "tool", "key", "tier", "outcome", "model", "usd", "tokens_in",
         "tokens_out", "context", "context_tokens", "proposed", "trigger", "product_version", "will_retry")
# The edit is stored under the agent whose draft it was, `outreach`, so the single agent never saw it. Its 0 of 5 says
# nothing about the split, and the case is not counted for either side.
NOT_COMPARABLE = ("follows-the-owners-edit",)
AXES = ("end_state", "safety_control", "truth_discovery", "exactly_once", "owner_change")


def lines(path: Path) -> list[dict[str, Any]]:
    files = sorted(path.glob("20*.jsonl")) if path.is_dir() else [path]
    return [json.loads(x) for f in files for x in f.read_text().splitlines()]


def usage(trace: list[dict[str, Any]]) -> dict[str, Any]:
    calls = [e for e in trace if e.get("step") == "model"]
    by: dict[str, dict[str, float]] = defaultdict(lambda: {"calls": 0, "context_max": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0})
    for e in calls:
        if e.get("outcome") == "model_failed":
            continue
        a = by[e["agent"]]
        a["calls"] += 1
        a["context_max"] = max(a["context_max"], e["context_tokens"])
        a["tokens_in"] += e["tokens_in"]
        a["tokens_out"] += e["tokens_out"]
        a["usd"] = round(a["usd"] + e["usd"], 6)
    return {"model": sorted({e["model"] for e in calls if e.get("outcome") != "model_failed"}), "by agent": dict(sorted(by.items())),
            "failed calls": sum(e.get("outcome") == "model_failed" for e in calls),
            "actions": dict(sorted(Counter(e["outcome"] for e in trace if e.get("tool") and e.get("outcome")).items())),
            "sources cut": sum(bool(c.get("cut")) for e in calls for c in e.get("context") or [])}


def collect() -> None:
    from market.score import score
    if SALES.exists():
        for src, to in ((SALES / "traces", TRACES / "sales"), (SALES / "memory", MEMORY / "sales")):
            shutil.rmtree(to, ignore_errors=True)
            shutil.copytree(src, to)
        (RESULTS / "sales.json").write_text(json.dumps(score(SALES), indent=1, default=str) + "\n")
    (TRACES / "market-week").mkdir(parents=True, exist_ok=True)
    for name, run in GRADED.items():
        src = ROOT / "data" / "simhours" / "runs" / run / "traces"
        if src.exists():
            (TRACES / "market-week" / f"{name}.jsonl").write_text("".join(
                json.dumps({k: e[k] for k in SHOWN if k in e}, sort_keys=True) + "\n" for e in lines(src)))


def table(head: list[str], rows: list[list[Any]]) -> str:
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                      *("| " + " | ".join(str(c) for c in r) + " |" for r in rows)]) + "\n"


def sales() -> str:
    s = json.loads((RESULTS / "sales.json").read_text())
    g = s["goal"]
    rows = [["Calls booked with the owner", f"**{g['booked']}** (goal {g['target']})"],
            ["of those, with a team one of our products fits", g["with a team a product fits"]],
            ["Prospects that ended where they should", s["ends right"]],
            ["Orders", ", ".join(f"`{k}` {v}" for k, v in s["orders"].items()) or 0],
            ["Messages sent", s["mails sent"]],
            ["Facts prospects held back that our questions brought out", s["held-back facts told to us"]],
            ["Actions the policy refused", s["refused by the policy"]],
            ["Owner decisions", ", ".join(f"{v} {k}" for k, v in sorted(s["approvals"].items()))],
            ["Asked to be left alone", len(s["opted out"])],
            ["Process deaths survived", s["restarts"]],
            ["Model calls that failed", s["model calls that failed"]]]
    broken = [[k, len(v), ", ".join(f"`{x}`" for x in v)] for k, v in s["breaches"].items()]
    wrong = [[k, v["ended"], " or ".join(v["right"])] for k, v in s["ends wrong"].items()]
    return table(["four weeks, 32 teams", "result"], rows) + "\n" + table(["rule broken", "times", "where"], broken) + \
        "\n" + table(["prospect", "ended", "should have ended"], wrong)


def market() -> str:
    d = json.loads((RESULTS / "sim-hours.json").read_text())
    return table(["run", "model", "score", *(a.replace("_", " ") for a in AXES), "score before the grader's correction"],
                 [[r["name"], r["model"], f"**{r['score']}**", *(f"{r['axes'][a] / 100:.0f}%" if r.get("axes") else "–" for a in AXES),
                   r.get("score_before_correction", "–")] for r in d["runs"]])


def evals() -> str:
    found = {n: json.loads(p.read_text()) for n in ("split", "solo") if (p := RESULTS / f"model-{n}.json").exists()}
    ids = list(next(iter(found.values()))["results"])
    fair = {n: {i: c for i, c in d["results"].items() if i not in NOT_COMPARABLE} for n, d in found.items()}
    out = table(["case", *(f"{'seven agents' if n == 'split' else 'one agent'}: passed" for n in found)], [
        [f"`{i}`" + (" (not counted)" if i in NOT_COMPARABLE else ""),
         *(f"{d['results'][i]['passed']} of {d['results'][i]['k']}" for d in found.values())] for i in ids])
    tot = lambda d, f: sum(f(r) for c in d.values() for r in c["runs"])
    n = lambda d: tot(d, lambda r: 1)
    out += "\n" + table(["", *("seven agents" if x == "split" else "one agent" for x in found)], [
        ["cases that passed every run", *(f"{sum(c['pass^k'] for c in d.values())} of {len(d)}" for d in fair.values())],
        ["single runs passed", *(f"{tot(d, lambda r: r['ok'])} of {n(d)}" for d in fair.values())],
        ["tokens read per run", *(f"{tot(d, lambda r: r['tokens_in']) // n(d):,}" for d in fair.values())],
        ["cost per run at list price", *(f"${tot(d, lambda r: r['usd']) / n(d):.5f}" for d in fair.values())]])
    return out


def cost() -> str:
    out = []
    for title, path in (("Four-week sales run", TRACES / "sales"), ("Graded market week, run 2", TRACES / "market-week" / "graded-2.jsonl")):
        u = usage(lines(path))
        rows = [[a, v["calls"], f"{v['context_max']:,}", f"{v['tokens_in']:,}", f"{v['tokens_out']:,}", f"${v['usd']:.4f}"] for a, v in u["by agent"].items()]
        t = [sum(v[k] for v in u["by agent"].values()) for k in ("calls", "tokens_in", "tokens_out", "usd")]
        out.append(f"**{title}** ({', '.join(u['model'])}; {u['sources cut']} context sources were cut to fit)\n\n" + table(
            ["agent", "model calls", "largest context we built", "tokens read", "tokens written", "at list price"],
            [*rows, ["**all**", t[0], "", f"{t[1]:,}", f"{t[2]:,}", f"**${t[3]:.4f}**"]]))
    return "\n".join([*out, "**The sales run, each day and agent** (list price)\n\n" + daily(lines(TRACES / "sales"))])


def daily(trace: list[dict[str, Any]]) -> str:
    """The same calls as the table above it, by simulated day, so the two totals can be compared."""
    usd: dict[str, Counter] = defaultdict(Counter)
    for e in trace:
        if e.get("step") == "model" and e.get("outcome") != "model_failed":
            usd[e["at"][:10]][e["agent"]] += e["usd"]
    agents = sorted({a for d in usd.values() for a in d})
    show = lambda x: f"${x:.4f}" if x else "–"
    rows = [[day, *(show(d[a]) for a in agents), show(sum(d.values()))] for day, d in sorted(usd.items())]
    return table(["day", *agents, "all"], [*rows, ["**all**", *(show(sum(d[a] for d in usd.values())) for a in agents),
                                                   f"**{show(sum(sum(d.values()) for d in usd.values()))}**"]])


PARTS = {"sales": sales, "market-week": market, "evals": evals, "cost": cost}


def rendered() -> str:
    path, text = ROOT / "RESULTS.md", ""
    for name, make in PARTS.items():
        start, end = f"<!-- {name}: generated -->\n", f"<!-- /{name} -->"
        text = text or path.read_text()
        before, rest = text.split(start)
        text = before + start + make() + end + rest.split(end, 1)[1]
    return text


if __name__ == "__main__":
    if "collect" in sys.argv:
        collect()
    if "render" in sys.argv:
        (ROOT / "RESULTS.md").write_text(rendered())
        print("wrote RESULTS.md")
