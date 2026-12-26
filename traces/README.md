# Traces

One line for each step an agent took, written by the engine as it ran. Nobody edits them.

| folder | what | texts |
|---|---|---|
| [sales/](sales/) | the four-week sales run, one file for each simulated working day | complete |
| [market-week/](market-week/) | our two graded runs in Sim Hours | left out: the words of that market belong to Sim Hours, and other trainees are graded on them. Every step, tool, tier, outcome, token count and cost is here |

**Reading a line:** `run_id` is agent and trigger. `step: model` is one model call: `context` lists each source that went in, with its version, size and
whether it was cut, and `proposed` lists what the model asked for. The next lines are those actions, each with its `tier`, the `policy` reasons, the
idempotency `key` and the `outcome`.

**Restarts:** [sales/restarts.jsonl](sales/restarts.jsonl) has each planned death of the process and each new start. The line after a restart with
`"step": "recover"` is the engine finishing what was left open, under the same key.
