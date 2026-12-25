# Architecture

The goal is 6 qualified calls booked with the owner in 4 weeks. The model proposes actions; code decides whether they happen.

## One loop for every agent

Each agent is a record in [registries/agents/](registries/agents/), and one executor ([opagent/executor.py](opagent/executor.py)) runs them all:

```
event or schedule → event queue (SQLite) → which agents does it start?
  → stopped? → load the record → build its context → one model call → proposed actions
  → for each action: stopped? → policy tier → act | act and tell | wait for the owner | refuse
  → outbox (one key per action) → service → our records, trace, checkpoint
```

An agent makes one model call per event, so it cannot look something up and then act in the same run. Agents never call each other: work
moves as events in the queue, so every hand-off is stored, survives a crash and shows in the trace.

| agent | job | started by | hands on |
|---|---|---|---|
| lead | plans, assigns, reports, forecasts | each morning, owner decisions, scored forecasts | tasks to research, outreach, pilot |
| research | finds the product that fits a team and scores the fit | a newly found team | a qualified prospect to outreach |
| outreach | first message and follow-ups | a qualified prospect, a follow-up that is due | – |
| conversation | answers, books calls, records opt-outs | a reply | an agreed pilot to pilot |
| pilot | places the order and reports its status | an agreed pilot, a new order state | – |
| keeper | shortens a long conversation | 8 messages in one file | – |
| liaison | asks the owner's people for unwritten rules | the market week's start, their answers | recorded rules to every agent |

## Where we split the work, and where we did not

| choice | reason | what it costs |
|---|---|---|
| research apart from outreach | it needs all products and one company's facts, and no conversation; a small model is enough | facts must be passed on. We first forgot to, and outreach guessed (B23) |
| outreach apart from conversation | first messages wait for the owner and use templates; replies have to be quick and need the limits and the calendar | two agents write to one person. They read the same prospect file, and never work on one prospect at once |
| lead sees stages, never messages | it plans over all prospects, the wrong place for a stranger's words | it cannot judge a conversation |
| **not** split: answering, objections, booking, opt-out | one reply often holds all of them, and two agents could contradict each other | the longest instructions of all |
| **no** agent for policy, sending, opt-out matching, forecast scores, order polling | these must be the same every time | – |

**The effect of the split is not measured yet.** [evals/one_agent.py](evals/one_agent.py) builds a single agent with every
instruction, tool and source; the same model cases will run on both. The result goes here, whichever wins.

## How runs persist and resume

One SQLite file holds memory, prospects, events, approvals, outbox, schedule, checkpoints and cost ([opagent/store.py](opagent/store.py)).

- **Before acting**, the intent is written to the outbox under a key made from business ids: `pilot:<prospect>:<product>`,
  `mail:<prospect>:<event>`. The service gets the same key, so a retry or a restart has one effect.
- **After acting**, the outbox entry and our own records change in one transaction.
- **On restart**, the heartbeat finishes pending outbox entries first, then unfinished runs, then new events. Each pending action goes
  through the policy again, because a price or an opt-out may have changed since (B17).
- **What this cannot do:** if a send succeeds unseen and is forbidden before the retry, we withdraw it and write again, so a
  person can get two different messages. We chose this over sending an old price.

## Policy tiers

| tier | meaning | examples |
|---|---|---|
| act | done at once | record an opt-out, score a fit |
| act and tell | done, and the owner is told | a reply with listed claims and prices, a booked call, an approved template |
| wait for approval | nothing happens until the owner decides | new wording in outreach, any mention of a discount, every pilot order |
| never | refused, and traced | contact after an opt-out, an unlisted claim id, an amount not in the registry, a slot that is not free |

The tier is the stricter of the agent's record and what the content asks for ([opagent/policy.py](opagent/policy.py)). No record or
prompt can lower it. The stop switch is a file checked before every action.

## How things enter the system

- **A product:** one file in `registries/products/`. Research reads every live product, so it is sold from the next run.
- **A price or rule:** the entry, with a new version and a lineage line. Entries are read again at every run, and waiting messages that
  break the new fact are withdrawn.
- **An agent:** one record with its triggers, tools and context.

An entry that fails its schema or a cross-check stops the system from loading it, so no agent reads a broken one. A rule that needs *new enforcement* still needs code. Without it, a new rule reaches the agents only as text in their context.

## Why no agent framework

The risks here are sending twice, an old price and a missing approval. We wanted those checks in code we can read and test. The price is that
we built recovery ourselves, and it had bugs (B7, B15, B17). One process on one machine is enough for tens of prospects; if it is off, nothing runs.
