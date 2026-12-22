# Step 3: Owner decisions

Decided by the owner on 2026-12-21. Simulated money only: no real payment moves.
These values become the owner and product registry entries; agents read them from there only.

## Products and prices

| product id | what it delivers | price | pilot |
|---|---|---|---|
| `delivery-harness` | accepted software changes, built and released by the Week 2 harness | **$500 per accepted change** | **5 changes for $1,500, over 2 weeks** |
| `discovery-spec` | an interview of the team's people and a written spec: every rule names its source, unstated rules marked DEFAULT; nothing is built | **$300 per spec** | none (the spec itself is the small first step) |

## Discounts

**No discount without the owner's approval.** Any discount request goes to the approvals queue.
The agent may not offer, hint at or accept one. (Policy tier: *wait for approval*.)

## Second product: evidence and limits

Evidence, from the Week 2 repository at commit `8abb20e`:
- C2 in note 01: it asked 57–58 questions per run (`conversations/larkspur-pantry-f595547b.jsonl`; `docs/discovery.md`).
- C3 in note 01: every rule names its source, and unstated rules are marked DEFAULT (`molds/larkspur-pantry-f595547b/mold.md`).

Limits (must be told honestly):
- When nobody answered (Larkspur run 1), the spec was all defaults and found 0 of 7 hidden requirements (`CLAIMS.md` gap 11).
- A wrong reading of the client can still produce a confident spec (`CLAIMS.md` gap 1: the run 3 mold misread where prices live).
- Delivery channel: the harness has no spec-only order kind (`ORDER_KINDS` is `new_product`, `change`).
  So `discovery-spec` is delivered by **owner hand-off**: the pilot agent sends the request to the owner,
  not to `submit_order`. This is a different `delivery_channel` type in the product schema.
