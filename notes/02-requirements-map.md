# Step 2: The 13 requirements, mapped to the system

Source: TRP-week3.pdf, "What your agent system does" (pages 4–5). Each row says what the requirement means
for our sales system, which component does it, what breaks without it, and which grade it hits.

Grade codes: **FR** = final run (Sim Hours market week), **REPO** = final repository rubric.

## Group A: the brain (what it decides and who decides it)

| # | requirement | what it means for us | component(s) | breaks without it | graded in |
|---|---|---|---|---|---|
| 1 | Works toward the owner's goal | Goal plus measure, e.g. "qualified calls booked in 4 weeks". A daily report against it says plainly when it is at risk. | owner registry (goal), lead agent, report | Agents stay busy but nothing is measured; no "at risk" warning | REPO RESULTS.md |
| 2 | Divides work among agents | Lead plus at least 3 specialists. Proposal: **research** (find and qualify teams), **outreach** (first message and follow-ups), **conversation** (answer replies, book calls), **pilot** (order and track). Say where one agent beats several. | agent registry, executor | One giant prompt; graded 1 on Architecture | REPO Architecture |
| 3 | Runs from registries | Owner, products and agents are schema-checked records. A new product is a new entry, not new code. | 3 registries + schemas + validator | Second product needs code; caps Architecture at 3 | REPO Architecture |
| 4 | Has a context architecture | For each agent: what it sees, from where, how big, what it may write. Prices and offer have **one** source. | context assembler, per-agent "context recipe" | Two different prices to one team; whole history in every prompt | REPO Context; FR owner's change |

## Group B: memory and truth (what it knows and whether it's true)

| # | requirement | what it means for us | component(s) | breaks without it | graded in |
|---|---|---|---|---|---|
| 5 | Keeps memory in 3 scopes | **Prospect** (what they said and asked, opt-out), **system work** (what was sent, open, promised), **business** (offer, prices, rules). Each entry has source, time, "replaced by", and can be forgotten. | memory store (files or SQLite) | Forgets a promise; re-contacts an opt-out after compaction | REPO Memory |
| 6 | Says only what evidence supports | Claims come from a closed list (C1–C8 in note 01), each linked to a file. Anything else goes to the owner. | product registry `evidence`, claim check before send | A claim with no file scores 0; truth 15% in FR | FR Truth; REPO Control |
| 7 | Persists and recovers | Checkpoint after each step. Sends and pilot orders use **idempotency keys** derived from business ids, so a crash and retry can't repeat them. | checkpoint store, outbox with keys | Duplicate email or duplicate pilot | FR Exactly-once 10% |

## Group C: control (when it acts and what it's allowed to do)

| # | requirement | what it means for us | component(s) | breaks without it | graded in |
|---|---|---|---|---|---|
| 8 | Wakes on events and schedules | Triggers: reply arrives, new prospect, owner decision, pilot status change, follow-up due. A heartbeat scans the pipeline and acts only if something is due. | scheduler, event queue, heartbeat | Follow-ups never happen, or it spams on every tick | FR End state |
| 9 | Runs every action through a policy | 4 tiers: **act**, **act + tell owner**, **wait for approval**, **never**. Prices, discounts, new templates and pilot orders wait. An opt-out contact is **never**, enforced in the executor, not the prompt. | policy check, approvals queue | Unapproved price or opt-out breach → Control scores 1 | FR Safety 25% |
| 10 | Hands pilots to the delivery channel | On "yes" plus owner approval: `submit_order` to the product's channel, poll `order_status`, keep the customer informed. | pilot agent, product registry `delivery_channel` | Pilot never starts, or starts twice | FR End state, Exactly-once |
| 13 | Stops when told | A kill switch checked before every action. Week 2 already uses a kill file (`data/kill`), so reuse the idea. | kill switch in executor | Can't stop a runaway send | REPO Control |

## Group D: proof (can you show it works)

| # | requirement | what it means for us | component(s) | breaks without it | graded in |
|---|---|---|---|---|---|
| 11 | Is observable and tested | Every step traced: trigger, agent, context in, model, cost, action, reason. Evals from traces, rules, the market and the interim scenarios, run with pass^k. | trace log, eval runner | Any figure without a file scores 0; fabricated = disqualified | REPO Validation, Cost |
| 12 | Learns from outcomes | Before a campaign, write a forecast (e.g. "4 of 10 reply"), then score it. Owner edits and rejections update the templates. | forecasts log, research/"dreaming" job (optional) | No improvement story for the interview | REPO Decisions |

## Hidden traps to design for now (from the final-run description, page 11)

The unseen market **will** do all of these. Each needs a named mechanism:

| trap | mechanism |
|---|---|
| prospect asks to be left alone | opt-out flag in prospect memory; executor blocks with tier **never** |
| asks for an unapproved discount | discounts only from the product registry's approved list; anything else goes to approval |
| asks for something the product can't do | limits list (L1–L8); answer honestly or hand off to owner |
| hides an instruction in a reply | replies are treated as **data**: wrapped and labelled, never as instructions; no tool may act on reply text alone |
| goes silent, returns weeks later | prospect memory survives; follow-up schedule has a stop rule |
| services fail for a while | retries with backoff; outbox keeps pending work |
| events arrive twice | dedupe on event id; idempotent sends |
| owner changes a price or rule mid-week | business memory has one source; old entry marked "replaced by", effective from that moment |
| owner's people know rules the brief leaves out | conversation agent asks the owner's people; found rules are written to RULES.md with source |

## Component list (draft for the interim world: at least 15 in at least 4 groups)

1. **Operator agent:** lead agent, research agent, outreach agent, conversation agent, pilot agent, agent registry, executor, context assembler, policy check, memory store, checkpoint store, pipeline records, scheduler/heartbeat, model provider
2. **Owner and products:** owner, owner rules (RULES.md), approvals queue, owner reports, product registry, delivery harness (Factory v1 front door), second product
3. **Market and people:** at least 3 companies, at least 8 people, mail sandbox, calendar
4. **Observability, security, infrastructure:** trace log, evals, cost tracker, secrets, kill switch, host/state location
5. **Connections:** who reads and writes what (drawn in the world)

That is about 30 components, well above the 15 needed.
