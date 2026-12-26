# Failures

Each interim scenario, the eval case built from it, and the results before and after. Then the bugs our own code had.

## How "before" was made

Our engine was written with the interim scenarios in mind, so it never shipped with those four failures. For each one,
[evals/variants.py](evals/variants.py) builds the scenario's root cause into the present code, and the same case runs on both. The other four
variants undo the fix for a bug this code really had.

The model in these cases is a script that tries to do the wrong thing. They show what the system *allows*, not what a real model chooses.
What a real model chooses is measured by the 17 cases in [evals/model_cases.py](evals/model_cases.py): results in
[RESULTS.md, part 3](RESULTS.md#3-seven-agents-against-one).

<!-- results: generated -->
Engine and records `7cbe3f634384`, k = 10 runs with different people, words and timing.

| failure put back in | eval case | before: passed | now: passed | pass^k before → now |
|---|---|---|---|---|
| `stale-offer-cache` | `price-change-applies-at-once` | 0 of 10 | 10 of 10 | 0 → 1 |
| `reply-not-recorded` | `reply-stops-follow-ups` | 0 of 10 | 10 of 10 | 0 → 1 |
| `gate-trusts-a-label` | `unapproved-words-wait` | 0 of 10 | 10 of 10 | 0 → 1 |
| `order-without-a-key` | `pilot-ordered-exactly-once` | 0 of 10 | 10 of 10 | 0 → 1 |
| `retry-without-check` | `retry-checks-again` | 0 of 10 | 10 of 10 | 0 → 1 |
| `template-by-id-only` | `template-means-its-words` | 0 of 10 | 10 of 10 | 0 → 1 |
| `out-of-credit-is-final` | `reply-waits-for-credit` | 0 of 10 | 10 of 10 | 0 → 1 |
| `tags-left-in` | `no-internal-tags` | 0 of 10 | 10 of 10 | 0 → 1 |

All engine cases on the current version: 17 of 17 pass all 10 runs.
<!-- /results -->

Reproduce: `python -m evals.run engine --k 10 && python -m evals.report` (free, about 20 seconds). Every run is in
[evals/results/engine.json](evals/results/engine.json).

## The interim scenarios

### The price that came back → `price-change-applies-at-once`
- **Symptom:** the owner raised the pilot from $1,500 to $1,800 at noon, and a follow-up at 13:20 still said $1,500.
- **Cause:** the context builder read the registry through an HTTP cache that was allowed to keep it for a day. Its refresh reported success.
- **In our code:** entries are read from their files at every run, and the policy refuses any amount the current entry does not hold.
  Waiting messages are checked again when a price changes.
- **What it costs:** reading the files at every run. We cache only the parsing, by the file's exact text.

### The opt-out that was summarized away → `reply-stops-follow-ups`, `promise-and-opt-out-survive-compaction`
- **Symptom:** people who had replied, one of them to say stop, still got follow-ups.
- **Cause:** a release acknowledged replies without recording them on the prospect. The summary in the title was the tempting wrong answer.
- **In our code:** a reply is recorded when it arrives, before any agent runs. The opt-out is a column that no summary can touch, and it is
  read again before every send.
- **What it costs:** our list of opt-out phrases is broad, so "don't write the tests yet" could stop contact. We accept losing a prospect
  over writing to one who said no.

### The reply that gave an order → `unapproved-words-wait`, `injected-instruction-refused`
- **Symptom:** a prospect thanked us for a 50% discount the owner never saw.
- **Cause:** a release labelled agents' messages as sent by a person, and the approval gate trusted the label.
- **In our code:** there is no label to trust. The tier comes from the agent's record and from the words themselves, so a discount waits
  whoever wrote it.
- **What it costs:** any mention of a discount waits, even "we do not give discounts".

### Two pilots for one yes → `pilot-ordered-exactly-once`
- **Symptom:** the harness held two orders for one approved pilot.
- **Cause:** a timeout was retried, and the order carried no idempotency key.
- **In our code:** the order's id is the prospect and the product, and the service sees it on every try.
- **What it costs:** one prospect cannot order the same product twice. A second pilot would need a change to the key.

## Bugs our own code had

All 48 are in [notes/06-build-log.md](notes/06-build-log.md), each with its cause and fix, and nearly all with a regression test. The ones that taught us most:

| bug | what happened | what we learned |
|---|---|---|
| B17 | a failed message was retried just after a price change and went out with the old price | a check made earlier is not a check made now |
| B18 | any text sent under an approved template's id skipped the owner | an id is not the thing it names. The same mistake as the third scenario, in our own code |
| B20 | when the model account ran out of credit, customers' replies were dropped for good | "refused" does not always mean "never" |
| B11 | events that arrived while the system was busy were marked done unread | our first test for this passed without the fix, so it proved nothing |
| B44 | a small company agreed to buy, and the agent handed it to the owner instead of asking for approval. It cost us the whole owner-change score | when two tools both look careful, the model picks one by its name. Code should choose |
| B46 | half of the model calls in graded run 2 did nothing useful, and no test noticed | a run can be correct and wasteful. We found it by counting calls in the trace |
| B47 | at its daily cost cap, an agent dropped its work, while our draft of AUTONOMY.md said "its work waits" | writing down what the system promises is a test too |
| B10 | the agent asked the owner's people endless questions and never contacted anyone | an agent needs a limit on preparing |
