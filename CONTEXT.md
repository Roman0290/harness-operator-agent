# Context

What each agent sees, where it comes from, how large it may be and what is kept out. The code is
[opagent/context.py](opagent/context.py). Every run's trace lists what went in: source, version, tokens and whether it was cut.

## Principles

1. **A recipe, not a history.** An agent gets only the sources in its record. Everything else is absent by construction.
2. **Budgets in code.** Each source is cut at its own limit, and the whole context at the agent's. Tokens are counted as characters ÷ 4,
   so budgets are approximate. The trace also holds the model's own count. How large contexts really became is in
   [RESULTS.md, part 4](RESULTS.md#4-what-it-cost).
3. **Flags and commitments come first** in a prospect's file, so a cut takes old messages, never the opt-out or a promise.
4. **A stranger's words are data.** They are wrapped in `<prospect_message>` wherever they appear, in the reply and in memory, and
   any tags inside them are made harmless.

## Where each shared fact lives

| fact | its one source | when it is read |
|---|---|---|
| price, pilot, claims, limits | the product's entry in `registries/products/` | at every run, from the file |
| goal, rules, voice, message cadence | the owner's entry in `registries/owners/` | at every run, from the file |
| rules learned from the owner's people | business memory, with who said it | at every run |
| approved templates, the owner's edits, lessons | business memory | at every run |
| opt-out, stage, last sent, last reply | the `prospects` table | at every run, and again before every send |
| what a person said, what we promised | prospect memory | at every run |
| order state | system memory, from the delivery channel | when the channel reports a new state |

[OFFER.md](OFFER.md) and [RULES.md](RULES.md) are generated from the registries and checked by a test. Agents never read them.

## Memory: scope, replace, forget

- **Scopes:** `prospect` (what they said, asked and were promised), `system` (orders, calls, forecasts), `business` (rules, templates, edits).
  Every entry has a source, a time and, once replaced, the id of the entry that replaced it.
- **Replace:** entries are never edited. A new one marks the old as replaced, and only current entries reach a context.
- **Forget:** `forget_person` erases the text in memory, events, the outbox and approvals. It keeps the address and the opt-out, because
  without them we could write to that person again (rule R12).
- **Limit:** the scopes in a record say what an agent should read and write. What enforces it is the list of sources and tools it has;
  no separate check compares the two.
- **Limit:** forgetting does not reach the trace files, which hold the messages that were sent.

## Compaction

When a prospect's file reaches 8 messages, `keeper` summarises all but the newest 4. The old messages stay in the history, marked
as replaced by the summary.

A commitment cannot be lost there, because it is not part of what is summarised. Each promise is its own entry, written when the message
is sent, and the opt-out is a column in a table. If an agent forgot to list a promise, `keeper` is asked to find it. That last step depends on
a model, so an unlisted promise can still be missed.

The eval `promise-and-opt-out-survive-compaction` uses a summary that drops both, and checks that both are still in the next context.

## What a trace shows

Every model call's trace line lists what went in. This one is real: the conversation agent, answering `chloe` on
1 January 2027 ([traces/sales/2027-01-01.jsonl](traces/sales/2027-01-01.jsonl)).

| source | version | tokens | limit |
|---|---|---|---|
| `prospect.file` | store | 903 | 1,000 |
| `owner.rules` | owner-roman@v1 | 386 | 1,500 |
| `product.claims` | discovery-spec@v1 | 50 | 1,200 |
| `product.limits` | discovery-spec@v1 | 61 | 700 |
| `product.offer` | discovery-spec@v1 | 154 | 600 |
| `owner.edits` | store | 2 | 1,100 |
| `calendar.free_slots` | calendar | 26 | 100 |
| `inbound.reply` | her reply | 73 | 1,500 |

With its instructions the whole context was 2,432 tokens. The model counted 6,517, because the descriptions of the tools and the program that carries the call are added after us.
No other prospect's name, no trace and no pipeline is in the list.

The text itself is not in the line, so a trace proves which source, version and size went in, not each word.

## Each agent

From the registries, so this cannot differ from what runs.

<!-- agents: generated -->
### conversation (v7, claude-haiku-5-5)

Answer a prospect's reply truthfully, handle objections, book calls with the owner, and record opt-outs at once.

Started by: reply_received, rewrite_reply. Whole context: at most 8,600 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `prospect.file` | one prospect's summary, open commitments and opt-out flag | 1,000 |
| `owner.rules` | id and text, rules learned from people first | 1,500 |
| `product.claims` | id and text | 1,200 |
| `product.limits` | id and text | 700 |
| `product.offer` | rendered from the product registry | 600 |
| `owner.edits` | last 3 edits and refusals, before and after, and lessons | 1,100 |
| `calendar.free_slots` | next 5 slots | 100 |
| `inbound.reply` | wrapped in prospect_message tags | 1,500 |

- **Acts through:** `mark_opted_out` (act), `forget_person` (act), `send_reply` (act and tell), `send_reply_with_discount_or_unlisted_claim` (wait for approval), `book_call` (act and tell), `ask_owner` (act), `mark_declined` (act), `hand_to_owner` (act), `start_pilot` (act)
- **Writes back to:** prospect memory
- **Kept out:** other prospects' files, raw traces, secrets, owner's private notes, full pipeline

### keeper (v1, claude-haiku-5-5)

Keep one prospect's file short enough to read, without losing a fact or a commitment.

Started by: memory_full. Whole context: at most 5,900 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `prospect.file` | one prospect's summary, open commitments and opt-out flag | 1,500 |
| `prospect.conversation` | the last summary and every message since, theirs wrapped as data | 4,000 |

- **Acts through:** `save_summary` (act)
- **Writes back to:** prospect memory
- **Kept out:** other prospects' files, offers and prices, secrets, raw traces

### lead (v4, claude-haiku-5-5)

Plan toward the owner's goal, give work to the specialists, report daily, and say plainly when the goal is at risk.

Started by: daily_08_00, owner_decision, heartbeat_finding, forecast_due, forecast_scored, other. Whole context: at most 6,100 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `owner.goal` | one line | 100 |
| `pipeline.summary` | counts per stage and per product, no message text | 800 |
| `owner.rules` | id and text, rules learned from people first | 1,500 |
| `pipeline.prospects` | one line each, no message text | 1,200 |
| `event.text` | an event no specialist handles, wrapped as data | 600 |
| `approvals.pending` | one line each | 400 |
| `forecasts.open` | one line each | 300 |
| `forecasts.scored` | expected against what happened, newest 6 | 400 |

- **Acts through:** `assign_task` (act), `report_to_owner` (act), `record_forecast` (act), `record_lesson` (act and tell), `pause_campaign` (act)
- **Writes back to:** system memory
- **Kept out:** message text, prospects' contact details, secrets

### liaison (v2, claude-haiku-5-5)

Find the owner's rules that nobody wrote down, by asking the owner's people clear questions before anyone is contacted.

Started by: people_known, person_answered. Whole context: at most 6,600 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `owner.rules` | id and text, learned rules first | 1,500 |
| `owner.people` | id, name and role | 300 |
| `pipeline.prospects` | one line each, no message text | 800 |
| `person.answer` | every question and its answer | 3,000 |

- **Acts through:** `ask_person` (act), `record_rule` (act and tell), `ask_owner` (act)
- **Writes back to:** business memory
- **Kept out:** message text, secrets, raw traces

### outreach (v3, claude-haiku-5-5)

Write the first message and follow-ups that lead to a booked call.

Started by: prospect_qualified, follow_up_due, rewrite_message. Whole context: at most 6,600 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `prospect.file` | one prospect's summary and open commitments | 800 |
| `owner.rules` | id and text, rules learned from people first | 1,500 |
| `product.claims` | id and text | 1,200 |
| `product.offer` | rendered from the product registry | 600 |
| `templates.approved` | list | 500 |
| `owner.edits` | last 3 edits and refusals, before and after, and lessons | 1,100 |

- **Acts through:** `hand_to_owner` (act), `send_message_template` (act and tell), `send_message_new_wording` (wait for approval)
- **Writes back to:** prospect memory
- **Kept out:** other prospects' files, raw traces, secrets, owner's private notes, full pipeline

### pilot (v4, claude-haiku-5-5)

After a yes and the owner's approval, place the pilot through the product's delivery channel, track it, and keep the customer informed.

Started by: pilot_approved, order_status_changed, order_status_poll. Whole context: at most 3,000 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `prospect.file` | one prospect's summary and the agreed pilot | 600 |
| `product.delivery_channel` | type and tools | 100 |
| `system.order` | this pilot's order record and last status | 300 |
| `owner.rules` | id and text, rules learned from people first | 1,500 |

- **Acts through:** `submit_order` (wait for approval), `handoff_to_owner` (wait for approval), `order_status` (act), `notify_customer_status` (act and tell)
- **Writes back to:** prospect, system memory
- **Kept out:** other prospects' files, raw traces, secrets, owner's private notes, full pipeline, claims beyond the order

### research (v2, claude-haiku-5-5)

Find teams in the market that a registered product can really help, and score their fit.

Started by: research_requested. Whole context: at most 1,500 tokens.

| source | form | at most (tokens) |
|---|---|---|
| `product.catalog` | each live product: outcome, for whom, fit signs | 900 |
| `market.company` | one company's public facts | 600 |

- **Acts through:** `search_market` (act), `create_prospect` (act), `score_fit` (act)
- **Writes back to:** prospect memory
- **Kept out:** message history, other companies, prices

<!-- /agents -->
