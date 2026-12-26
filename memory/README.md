# Memory

[sales/](sales/) is what the agents remembered at the end of each week of the four-week run. **Every person and company is made up,** and every
address ends in `.test`. The live memory is one SQLite file; these are its contents as text, so they can be read and compared.

| file | scope | holds |
|---|---|---|
| `prospect.jsonl` | one person | what they said, what we sent, what we promised, the summary, the call |
| `system.jsonl` | the work | orders, calls, forecasts and their scores |
| `business.jsonl` | the owner's side | approved templates, the owner's edits and refusals, lessons |
| `prospects.json` | one row each | stage, opt-out and its time, last message, last reply |

Each entry has a `source` (who wrote it), `at` (simulated time) and, when a newer one took its place, `replaced_by` (that entry's id). Nothing is edited.

**To see it work:**
- **A price change:** compare `system.jsonl` and the messages before and after 6 January 2027. The price itself is *not* in memory: its one source is the registry.
- **A summary:** find an entry with the key `summary` in `prospect.jsonl`. The `said` entries it stands for have its id in `replaced_by`; the `promised` entries do not.
- **Forgetting:** entries with `forgotten_at` have no value left, and `prospects.json` still shows the opt-out.

How it works and what it cannot do: [CONTEXT.md](../CONTEXT.md).
