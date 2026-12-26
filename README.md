# Harness operator agent

A team of agents that sells what its owner registers: it finds teams, writes to them, answers, books calls and places pilot orders. The
model proposes each action, and code decides whether it happens.

**Everything here is simulated.** No message leaves the sandbox, every company and person is made up, and no money moves.

> **Status, 26 December 2026:** two graded market weeks in Sim Hours (**83** of 100 submitted), one four-week sales run and 17 model cases are done.
> The sales run broke none of the owner's rules and **missed its goal: 3 calls of 6**.
> Start with [RESULTS.md](RESULTS.md), and read [CLAIMS.md](CLAIMS.md) for what we do not claim.

| read | for |
|---|---|
| [OFFER.md](OFFER.md), [RULES.md](RULES.md) | what is sold and the owner's rules, generated from the registries |
| [ARCHITECTURE.md](ARCHITECTURE.md) | the agents, how work moves, how runs survive a crash |
| [CONTEXT.md](CONTEXT.md) | what each agent sees, and how memory works |
| [AUTONOMY.md](AUTONOMY.md) | what the agents may do alone, what waits and what never happens |
| [RESULTS.md](RESULTS.md) | the sales run, the market scores, one agent against seven, and cost |
| [FAILURES.md](FAILURES.md) | the interim scenarios and our own bugs, before and after |
| [CLAIMS.md](CLAIMS.md) | what we claim, and every gap we know |

## Start

Needs Python 3.12.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run_tests.sh                                  # about 15 seconds, free
.venv/bin/python -m evals.run engine            # about 20 seconds, free
.venv/bin/python -m market.week --name dry --dry    # four weeks with fixed rules in place of a model: about 20 seconds, free
```

For the real model, put `OPENROUTER_API_KEY` or `ANTHROPIC_API_KEY` in `.env` (git-ignored). These cost money:

```bash
.venv/bin/python -m market.week --name main         # the four-week sales run
.venv/bin/python -m market.score data/sales/main    # what its records show, checked against the rules
.venv/bin/python -m evals.run model --k 5 --max-usd 1
.venv/bin/python -m evals.evidence collect render       # copy the evidence out of data/ and write the tables in RESULTS.md
```

Without a key, `OPAGENT_MODEL=claude-code` uses the Claude Code program you are signed in to. It is for your own runs, and they count toward your plan's limits.

A run that is stopped continues where it was when you start it again with the same `--name`.

**Stop everything:** create the file `kill` in the run's folder (`touch data/sales/main/kill`). Nothing acts until you delete it.

**Sim Hours market week:** put `SIMHOURS_RELAY_KEY` in `.env` and run `.venv/bin/python -m opagent.relay`.

## Change the business without changing code

Edit or add a file in `registries/products/`, `registries/owners/` or `registries/agents/`, then check it and update the documents:

```bash
.venv/bin/python -m opagent.registry && .venv/bin/python -m opagent.render
```

## What is where

| folder | holds |
|---|---|
| `registries/` | the owner, the products, the agents, and their schemas |
| `opagent/` | the engine, the policy, the store, and the Sim Hours connection |
| `market/` | 32 simulated teams, how they answer, the owner's script, the four-week run and its scorer |
| `evals/` | the cases, the "before" versions, a one-agent version to compare with, and results |
| `traces/`, `memory/` | what the agents did, and what they remembered, in the runs we report |
| `interim/` | the Sim Hours world and the public halves of its scenarios |
| `notes/` | design notes, and the build log with every bug found |

## Framework, models and credit

No agent framework: plain Python with SQLite, all written for this project. It uses these libraries: `anthropic` (model calls), `httpx2` (Sim Hours
connection), `PyYAML`, `jsonschema` and `pytest`. The patterns for idempotency keys and the stop file come from our own Week 2 harness.

| model | used by |
|---|---|
| `claude-haiku-5-5` | every agent and the simulated buyers: graded run 2, the four-week run and the model cases, through the owner's own Claude plan ([how](opagent/claude_code.py)); practice run 2 through OpenRouter |
| `nemotron-3.5-lightning` (free) | every agent in practice runs 3 to 6 and graded run 1, when there was no credit |

The evidence behind each product claim is in our Week 2 repository,
[verified-delivery-checks](https://github.com/Roman0290/verified-delivery-checks), at the commit named in [OFFER.md](OFFER.md).
