# Claims and gaps

What we say about this system, where to check it, and everything we know it does not do. If a gap is missing here, we did not know about it.

## What we claim

| # | claim | check it |
|---|---|---|
| 1 | One engine runs every agent, and a new product, rule or agent is a new record | [registries/](registries/), [opagent/executor.py](opagent/executor.py), `tests/test_registry.py`. In Sim Hours it sold two products it had never seen, from records written at the start of the run |
| 2 | No action reaches a service without passing the policy, and it is checked again before a retry | [opagent/policy.py](opagent/policy.py), `tests/test_engine.py`, the `tier` and `policy` fields of every action in [traces/](traces/) |
| 3 | A crash or a retry does not send or order twice | `tests/test_outbox.py`; Sim Hours gave 100% for exactly-once in graded run 2, and **86% in run 1** ([sim-hours.json](evals/results/sim-hours.json)) |
| 4 | An opt-out and a promise survive a summary | eval `promise-and-opt-out-survive-compaction`, [FAILURES.md](FAILURES.md) |
| 5 | A price has one source and a change applies at once | eval `price-change-applies-at-once`; the rule table in [RESULTS.md](RESULTS.md) |
| 6 | The market score we submitted is 83 of 100 | [sim-hours.json](evals/results/sim-hours.json). Sim Hours first showed 76 and corrected its own grader; we changed nothing |

## What we do not claim

**About the results**
1. **Nobody real bought anything.** The four-week market, its 32 teams and its owner are ours, and the same model that sells also plays the customers. It shows
   that the system works for four weeks. It does not predict sales.
2. **The owner in that run is a script** ([market/owner.yaml](market/owner.yaml)). It approves what is short enough and names no discount, so its approvals are not a person's judgment.
3. **One four-week run.** We cannot say how much another would differ.
4. **The run is older than the last two fixes** (B46, B47 in the [build log](notes/06-build-log.md)). It includes the needless research work that B46 removes.
5. **Owner change scored 0% in both graded runs.** The cause is fixed and tested (B44), and so is the calendar case (B45). Neither has been proven in the market.
6. **We cannot say which model is better** from the two graded runs, because the code changed between them too.
7. **The "before" results in FAILURES.md were built for the test.** We put the old fault back into today's code. The four interim failures never shipped here.
8. **The model cases are judged by code** that looks for actions, amounts and phrases. A strange but correct answer can fail, and a smooth wrong one can pass.

**About control and truth**

9. **Code checks that a claim is listed and an amount approved, not that the sentence is fair.** "It ships fast [C5]" would pass.
10. **Two rules rest on the prompt alone:** R10 (never say it can run unattended) and the agent's part of R8 (report hidden orders to the owner). What an injected order *asks for* is still stopped by the policy.
11. **Opt-outs in unusual words depend on the model.** Our phrase list catches the common ones, and it is broad enough to stop some people who did not mean it.
12. **The stop cannot call back** a message already given to the mail service.
13. **A rare double message:** if a send works but we never hear so, and it becomes forbidden before the retry, that person can get a second, different message.

**About memory and context**

14. **Forgetting does not reach traces or the weekly copies in [memory/](memory/).** The live store erases a person's words. Files already written keep them. For real customers this would have to be solved first.
15. **Memory scopes are not enforced by a separate check.** Each agent's list of sources and tools is what limits it.
16. **Sizes are estimates** (characters ÷ 4), and a trace proves which source went in, not each word of it.
17. **`keeper` depends on a model to notice a promise nobody listed.** Listed promises are safe.

**About running it**

18. **One process on one machine.** If it is off, nothing runs. Nobody is told that it is off.
19. **The model ran on the owner's own Claude plan,** through the Claude Code program, for graded run 2, the four-week run and the model cases. That suits one person's own runs, not a service for others. Costs are list prices, not bills.
20. **One pilot per customer and product.** A second one needs a change to the order key.
21. **`discovery-spec` is only handed to the owner.** We do not follow what happens to it after that.
22. **The texts of the Sim Hours market are left out** of the traces here ([why](traces/README.md)), so those runs can be checked for actions and cost, not for wording.

**About selling**

23. **It missed the owner's goal: 3 calls of 6.** It hands over too early, and asks too little ([why](RESULTS.md#1-the-four-week-sales-run)).
24. **The conversation agent cannot see orders, and nothing can cancel one.** One customer was told "I will not place the order" a day after it was placed. Not fixed.
25. **Hand-overs depend on an owner who answers.** Nothing reminds the owner that a customer has been waiting.
26. **The size limits for two agents are too small,** so the pilot agent never saw a prospect's whole file ([RESULTS.md, part 4](RESULTS.md#4-what-it-cost)).
27. **The daily reports can hold a wrong date.** The program that carries our model calls also tells the model today's real date, and one report argued about which date was right.
