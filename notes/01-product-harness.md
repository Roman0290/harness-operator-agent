# Step 1: The product we sell (Week 2 delivery harness)

Source repository: https://github.com/Roman0290/verified-delivery-checks
Evidence pinned at commit `8abb20ed69404378b20bfbc3e2b9fd101f71533b` (main, pushed).
Every path below is relative to that repository at that commit.

This note is the raw material for the `delivery-harness` entry in the product registry and for `OFFER.md`.

## What it delivers, in one line

It takes a client's order, asks the client's people questions, builds the product with agents,
checks it with tests the builder cannot see, runs it live, and ships changes while it keeps serving.

## Capability claims a sales agent may make (each with its evidence)

| id | claim (as it may be said to a prospect) | evidence file |
|---|---|---|
| C1 | It builds the product from the order: an agent writes the decision code on a runtime the harness provides. | `harness/factory/pipeline.py`; `transcripts/larkspur-pantry-f595547b/` |
| C2 | It asks your people before it builds: 57 to 58 questions per run. | `conversations/larkspur-pantry-f595547b.jsonl`; `docs/discovery.md` |
| C3 | Every rule it builds on names its source; rules nobody stated are marked DEFAULT for you to review. | `molds/larkspur-pantry-f595547b/mold.md` |
| C4 | The tests are written by a different model than the code, and the builder never sees them. | `harness/factory/models.py`; `builder_audit` in `gates/larkspur-pantry-f595547b.jsonl` |
| C5 | It ships a change to a live product without dropping traffic: 1.0.0 → 1.1.0 in 4 minutes for $1.41. | `ledger/larkspur-pantry-8e087369.jsonl`; `RESULTS.md` |
| C6 | Nothing acts twice: "exactly once" scored 100 and safety scored 100 in every scored Larkspur run. | `evidence/debriefs/larkspur-run1-01a28baa.txt`, `-run3-01a28cf2.txt`, `-run4-01a28de2.txt`, `-run5-01a28f10.txt` |
| C7 | Every commit traces to its issue, run, model and identity. | `docs/trace.md` |
| C8 | Costs are recorded per stage; a build costs about $2 to $2.75 in model calls. | `RESULTS.md` (summary table) |

## What it does NOT do, or has not shown (the agent must never claim these)

| id | limit | evidence file |
|---|---|---|
| L1 | Correctness is low: at most 11 of 42 graded cases right in one shift; best composite score 70. | `CLAIMS.md` "Note to the client"; `evidence/debriefs/larkspur-run3-01a28cf2.txt` |
| L2 | Its own tests can pass (40 of 40) while the product is wrong, because tests and code come from the same rules. | `CLAIMS.md` gap 1 |
| L3 | Tests miss planted bugs: caught 2–6 of 7–10 per run. | `mutation/larkspur-pantry-*.jsonl` |
| L4 | Only 1 of 5 runs shipped a change that served tickets. | `CLAIMS.md` gap 5 |
| L5 | It can release with failing tests (default setting). | `CLAIMS.md` gap 3 |
| L6 | Customer text leaves the machine for a model call (OpenRouter). | `CLAIMS.md` gap 10 |
| L7 | Tested on one product shape only (Python service on the Sim Hours world). No other stacks or languages. | `harness/factory/template/` |
| L8 | Week 2's own advice: a person should confirm each action at first. | `CLAIMS.md` "Note to the client" |

## Delivery channel (how a signed pilot is fulfilled)

Factory contract v1, implemented in `harness/frontdoor.py`:
- `submit_order`: starts a build or a change (idempotent on `order_id`)
- `order_status`: reports progress and the live release
- also `describe` and `deliver`

Transport: Sim Hours relay (`harness/relay.py`) or HTTPS (`harness/server.py`).

Order fields (from `harness/frontdoor.py`), which a pilot order must fill:

| tool | fields | notes |
|---|---|---|
| `submit_order` | `order_id`, `run_id`, `kind`, `client_name`, `request_text`, `world`, `virtual_now`, optional `product_id`, `model_gateway` | `kind` is `new_product` or `change`; the same `order_id` twice gives the first answer and starts nothing new |
| `order_status` | `order_id` | returns `state`, `stage`, `note`, and `release` (e.g. `"1.0.0"`) once live |

For Week 3: **the pilot agent's idempotency key is `order_id`.** Derive it from the prospect id and the pilot id, never generate it at random, so a retry after a crash cannot order twice.

## Capacity

One order at a time per harness process. A build takes about 12–20 minutes of stage time (`RESULTS.md`).

## Likely objections, and the honest answer backed by evidence

| objection | answer | evidence |
|---|---|---|
| "Who reviews the code?" | A second model writes hidden tests; a gate blocks failing builds and asks for repairs. But tests can share the builder's blind spot, so start with your own review. | C4, L2 |
| "Will it break production?" | Changes switch without dropping traffic, and nothing has acted twice in any scored run. | C5, C6 |
| "How good is it really?" | Best score 70; at most 11 of 42 cases right. Suited to a supervised pilot, not unattended work. | L1, L8 |
| "Does it work on our stack?" | Not shown beyond one Python service shape. | L7 |

## What this means for the Week 3 design

1. **The offer must be a supervised pilot.** The evidence does not support "fully automatic".
   An agent that oversells breaks the "truth" score (15%) and the gate on unbacked claims.
2. **Claims are a closed list.** Agents quote C1–C8 by id, never write new ones.
   Prospect questions outside the list go to the owner.
3. **Each claim points to a file at a pinned commit**, so the evidence can't move under the agent.
4. **Price is not in the Week 2 repo.** The owner (you) must set the price per accepted change and the pilot terms.

## Open questions for the owner (you)

- Price per accepted change, and pilot price and length?
- Which discounts, if any, may be offered without asking?
- What is the second product to register (required: at least one more, even a small one)?
