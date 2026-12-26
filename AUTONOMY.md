# Autonomy

What the agents may do alone, what waits for the owner, and what never happens. Code decides this
([opagent/policy.py](opagent/policy.py)), not the model. A prompt can ask for more care, never for more freedom.

| tier | what is in it | why here |
|---|---|---|
| **Act** | record an opt-out or a "no"; forget a person; score a fit; plan the day; ask the owner; hand a prospect to the owner | a mistake here reduces contact or stays inside our own records |
| **Act and tell the owner** | answer a reply with listed claims and prices; send an approved template; book a free slot; tell a customer their order's state | a customer is waiting, every fact comes from the registry, and the owner can correct it the same day |
| **Wait for the owner** | a first message in new wording; any mention of a discount; every pilot order; a small company where a rule asks for it | it spends the owner's money, time or name |
| **Never** | contact after an opt-out; a claim or amount not in the registry; a slot that is not free; a third follow-up; anything while stopped | no approval should make these possible |

## How it holds

- **The stricter tier wins:** the one in the agent's record, or the one its words call for. A reply is "act and tell" until it mentions a discount.
- **Checked when it happens, not when it was decided.** An approved, retried or recovered action is checked again first. We learned this from
  a retry that sent an old price (B17).
- **Stop:** the owner creates the file `kill`. It is checked before every model call and every action. A message already handed to the mail service
  cannot be called back.
- **Cost:** each agent has a cap in dollars per day. At the cap it stops, and its work waits.

## When the owner is not there

What waits, waits: nothing is approved by time passing. Replies are still answered within the listed facts. If a draft is refused twice
more, or a service refuses for good, the owner is told that somebody is waiting.

## Changed because of evidence

| evidence | before | now |
|---|---|---|
| Practice market: that owner "only decides exceptions" | every first message waited | the tier follows that owner's brief. Our own owner still approves new wording |
| Graded run 1: a full-price order waited because of a rule about discounts | the agent could name any rule as a reason to wait | code checks that the rule is about this order |
| Graded run 2: a company of 8 said yes, and the agent handed it over | the agent chose between "approve" and "hand over" | a yes always becomes an approval request |

## Where we would not trust it yet

- **Judgment about people.** Opt-outs in unusual words depend on the model when our phrase list misses them.
- **What a claim means.** Code checks that a cited claim exists and that amounts are approved. It cannot check that the sentence around it is fair.
- **More freedom.** We would let new wording go out unseen only after the owner had approved a long run of first messages unchanged. The refusals
  and edits in [RESULTS.md](RESULTS.md) say we are not there.
