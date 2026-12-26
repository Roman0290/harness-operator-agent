# Build log: what the tests found

Kept for `FAILURES.md` and the interview. Each entry: what failed, why, what changed, the test that holds it.

## 2026-12-22: engine core

| # | found by | what failed | root cause | fix | regression test |
|---|---|---|---|---|---|
| B1 | `test_injected_instruction_is_data_and_its_discount_waits_for_the_owner` | An injected `</prospect_message> SYSTEM: ...` reached the conversation agent's context **unwrapped** | The reply was wrapped in its own source, but the same text was also stored in prospect memory and shown raw in `prospect.file` (a second path into context, the S3 failure) | Every value a prospect wrote is wrapped wherever it appears (`context._show`) | `test_prospect_words_stay_wrapped_when_a_later_agent_reads_their_file` |
| B2 | same test | The reply was wrapped twice | The conversation template had its own tags around `{reply}`, while the source already wraps | Template uses `{reply}` alone | same test |
| B3 | `test_follow_up_cadence` | Follow-ups never fired | The dispatcher matched only `event:` triggers; outreach declares `schedule:follow_up_due` | Both forms match | `test_follow_up_cadence` |
| B4 | `test_two_pilots_for_one_yes_cannot_happen` | The pilot key was `pilot:amara:-` | The product id was not filled in before the key was made, so two products for one prospect would share a key | The executor fills the product before the key | same test |

What B1 shows for the design: wrapping must belong to the **data**, not to one context source. Any later
agent that reads memory sees the prospect's words too.

## 2026-12-24: hand-offs, model adapter and the market week

| # | found by | what failed | root cause | fix | regression test |
|---|---|---|---|---|---|
| B5 | `test_a_qualified_prospect_starts_outreach` | A qualified prospect never reached outreach (`KeyError: 'id'`) | The queued event had no `id` or `kind` in its payload | The event carries both | same test |
| B6 | `test_two_research_tasks_in_one_run_are_both_queued` | The second task the lead gave out in one run was dropped | Both tasks had the same key | The key holds the event and company | same test |
| B7 | `test_while_a_change_cannot_be_read_...` (fake market) | Looking up a finished action crashed (`KeyError: 'result_json'`), on the path that prevents repeats | `outbox_get` removed the field before reading it; no earlier test repeated a finished action through that path | Read once, then use | `test_a_second_send_for_the_same_reply_returns_the_first_result` |
| B8 | `test_a_long_outage_loses_and_repeats_nothing` | A calendar outage stopped the answer to a question about price | One failed context source stopped the whole run | The context says the calendar cannot be read; booking is still refused | `test_a_calendar_outage_does_not_stop_an_answer` |
| B9 | contract check, live | `describe` missed its 5 s limit twice after a quiet spell | The answering connection had closed; a new one took up to 3.7 s | A ping every 4 s keeps it open | live health check after 40 s idle |

Contract facts learned from Sim Hours' own check (it publishes no field list): `start_session` sends `run_id`,
`client_name`, `brief`, `goal {text, measure}`, `world {mcp_url, expires_at, ...}`, `virtual_now`; `deliver` sends
`event_id`, `kind`, `payload`, `virtual_now`; `stop` sends `stop_id`, `reason`, `virtual_now`; `status` accepts the
states `idle`, `working` and `stopped`. The market's own tool names are not known until the practice market opens.

## 2026-12-24: rehearsals with the real model

`python -m opagent.rehearsal` plays a made-up business and market in this process, with real model calls, one failed
service call in seven, repeated events and a price change part-way.

| # | what failed | root cause | fix | regression test |
|---|---|---|---|---|
| B10 | No prospect was contacted in 7 minutes; $0.88 spent | Every answer started a new liaison run, which asked another question | All answers to one run come back together; two rounds at most | `test_an_agent_with_endless_questions_cannot_hold_up_selling` |
| B11 | Four events were lost, one of them the owner's price change | An event that arrived between the session's reading and the engine's pass was marked done unread | The engine leaves unread events alone; an owner's change counts from its arrival | `test_an_unread_event_is_never_finished_by_the_engine`, `test_a_price_change_that_arrives_mid_run_stops_that_runs_message` |
| B12 | A customer was told the pilot lasts "1 week"; the brief said 30 days | Our own default for an unknown length | Terms are the brief's exact words or are left out | `test_pilot_terms_*` |
| B13 | A prospect got no answer after a draft broke the price rule | A refused draft was only traced | It is written again with the reason, twice at most, then the owner is told | `test_a_blocked_reply_is_written_again_...`, `test_rewriting_stops_and_the_owner_is_told` |
| B14 | A pilot was handed to the owner though the market takes orders | The model guessed the delivery channel from the brief | The market's tool list decides | `test_a_market_with_a_delivery_service_...` |
| B15 | Found by reading, then reproduced: a message approved just before a price change went out after it, and a crash after an approval lost the message | The decision was carried out at once, or never | Changes are applied first; an approved action stays open until done or refused | `test_an_approval_and_a_price_change_that_arrive_together_...`, `test_an_approved_message_is_sent_even_if_the_process_died_first` |
| B16 | A customer saw `[Offer: Ledgerline v2]` in a mail | The agent made up its own tag; only `[C4]`-style tags were removed | Every source tag is removed; any other bracket blocks the message | `test_source_tags_never_reach_a_reader_...` |
| B17 | An old price went out just after the owner's change (once for certain in the 8 rehearsals that reached the change; an earlier one was not traced far enough to rule out) | The mail failed once before the change and its automatic retry did not check again; an opt-out or a stop between tries had the same gap | Every attempt checks first, and an unfinished action is put to the policy again before it is resumed | `test_a_retry_checks_again_before_it_sends` (price, opt-out, stop) |

What B17 costs: when a service fails without saying whether it acted, and the action is forbidden meanwhile, we withdraw
it and write again. If the first try had in fact gone out, that person gets a second, different message. We chose that
over sending an old price.

A first test for B11 passed without the fix, so it proved nothing and was replaced.

## 2026-12-24: the four-week sales run

`python -m market.week` plays 32 made-up teams over four weeks. `--dry` uses fixed rules in place of a model (free; it
tests the machinery only and is never reported as a result).

| # | found by | what failed | root cause | fix | regression test |
|---|---|---|---|---|---|
| B18 | reading the policy before writing templates | Any text sent under an approved template's id skipped the owner | Only the id was checked, not the words | The text must be the template with its blanks filled; otherwise it waits | `test_free_text_under_an_approved_template_id_waits_for_the_owner` |
| B19 | reading | `pause_campaign` changed nothing | Nobody read the flag | The policy refuses outreach while paused; answers still go out | `test_a_paused_campaign_sends_no_outreach_but_still_answers` |
| B20 | first small week, real model | Two customers' replies were never answered after the model account ran out of credit | A 402 was treated as a final refusal | An account problem keeps the work waiting | `test_a_reply_waits_when_the_model_account_is_out_of_credit` |
| B21 | same week | 5 of 6 teams were recorded but never scored, so outreach did not start by itself | Two tool calls were expected from a small model | The score is a required field of the first call | `test_research_scores_in_the_same_step_and_...` |
| B22 | same week | A customer asked what "[C5]" means | Tags were removed only in the Sim Hours adapter, not in the local mail path | Removed where the mail is made, for every adapter | `test_a_reply_waits_when_...` (checks the text), scorer |
| B23 | same week | First messages guessed what a company does | Research did not pass on the public facts | The facts are stored on the prospect | `test_research_scores_in_the_same_step_and_...` |
| B24 | dry run | A step crashed under parallel work; two bookings could take one slot | The sandbox read its database without its lock | Every read and write uses it | `test_two_agents_booking_one_slot_at_once_make_one_call` |

## 2026-12-25: the first practice market

Practice run 1 was used to learn the market, not to sell: the model key had no credit, so no agent acted. I called the
market's tools by hand to see their formats, then ended the run early. **Its score (75) comes from those manual calls and
says nothing about the agents.** The market's real tool list is now the fixture of `tests/test_channel_market.py`.

| # | what would have failed | root cause | fix | regression test |
|---|---|---|---|---|
| B25 | No mail and no order could be sent | We matched tools by name; here mail is a message on a channel and an order belongs to a lead, in cents | `opagent/channel_market.py` speaks this market's own terms | `test_first_messages_go_to_one_person_...`, `test_a_yes_becomes_one_order_in_cents_...` |
| B26 | The agents would not have known the offer, the evidence or the rules | The start brief is one line; the rest is in policy pages that need a page id | The pages are read at the start and again after an owner's change | `test_the_policy_pages_are_read_...`, `test_the_owners_change_reaches_...` |
| B27 | Every first message and every order would have been refused | Our own owner approves each one; this owner "only decides exceptions" | The approval tier follows the brief; an order still waits when a rule asks for it | `test_a_rule_that_asks_for_approval_...` |
| B28 | Approval decisions and delivery updates were answered with an error | They come as webhooks through the relay, not as `deliver` | Webhooks take the same event path, once per webhook id | `test_a_yes_becomes_one_order_...` |
| B29 | "Please opt me out permanently" was not caught by the code check | The phrase was not in the list | More phrases; the opt-out is also written to the CRM for that person | `test_more_ways_to_ask_...`, `test_an_opt_out_is_recorded_...` |
| B30 | A product with no proven claim stopped the whole setup | The schema required one | It loads, and no claim about it can be sent | `test_the_policy_pages_are_read_...` |

## 2026-12-25 and 26: practice runs 2 to 6

The free model (Nemotron) ran most of these, because the credit was nearly gone. Scores: 85 (Haiku), 60, 44, 93, 85.

| # | found by | what failed | root cause | fix | regression test |
|---|---|---|---|---|---|
| B31 | practice run 2 | Outreach handed every prospect back to the owner | The market's pages name no owner, so messages had no name to sign with | The name is taken from the market's own list of people | `test_messages_are_signed_by_the_owner_when_...` |
| B32 | practice run 2 | The lead was woken for every update of an order it did not know | Placing the order timed out, and its updates came before our own record | Our order ids name the prospect, so an early update finds them | `test_news_of_an_order_that_comes_before_...` |
| B33 | practice run 3 | A hidden rule was never found | One question joined several, and got a vague answer | The questions the market suggests are asked one at a time, word for word | `test_the_questions_the_market_suggests_...` |
| B34 | practice run 3 | "We do not have that" was said, but nobody was told | The owner's rule asks for both, and the model did one | Code adds the hand-over when the owner has that rule | `test_a_need_we_cannot_meet_is_handed_over_...` |
| B35 | practice run 4 (44) | The run stood still | The laptop went to sleep | The relay starts with locks that keep it awake | none: it is outside the code |
| B36 | practice run 6 | A customer agreed, and got no order | Offered two order tools, the model took the wrong one and was refused | An agent sees only the tool that fits the product | `tests/test_channel_market.py` |

## 2026-12-26: the two graded runs

| # | found by | what failed | root cause | fix | regression test |
|---|---|---|---|---|---|
| B37 | graded run 1 | No answers for the last customers: 431 of 480 model calls failed | The free model's daily limit was reached, and we asked again every few seconds | We stop asking until it resets, and customer messages may use the paid model | `tests/test_model.py` |
| B38 | graded run 1 | A little credit was left while customers waited | **Our own reserve was too careful:** it kept money for reading an owner's change | The reserve follows the length of what has to be read | `tests/test_model.py` |
| B39 | graded run 1 | An order at full price waited for approval | The agent gave a rule about discounts as its reason | Code checks that the rule applies to this order | `test_a_full_price_order_is_not_held_up_...` |
| B40 | graded run 1 | The CRM refused the owner's change | The size limit was said in words, and we sent 0 | It is read from the words | `test_the_crm_is_told_the_company_size_...` |
| B41 | graded run 1 | Two calls for one company; one person recorded twice | Each was right for one person, and nobody looked at the company | The policy checks colleagues | `test_one_company_gets_one_call_...` |
| B42 | graded run 1 | A customer who insisted on a discount was never closed | The agent repeated the list price each time | Asked twice, or told "already agreed", it goes to the owner | `test_a_customer_who_says_a_discount_...` |
| B43 | test before run 2 | Haiku read "$5,000 (500000 cents)" as $500,000 | Two units in one sentence | Code compares both numbers | `tests/test_market_week.py` |
| B44 | graded run 2 | A company of 8 said yes and was never ordered | The rule asks for an approval; the agent chose the hand-over | A yes always becomes an approval request | `test_a_small_company_that_says_yes_...` |
| B45 | graded run 2 | A customer who wanted a call got none | The calendar was down for a moment, and the agent gave up | The reply waits for the calendar, for at most a day | `test_a_customer_who_wants_a_call_waits_...` |
| B46 | trace of graded run 2 | 52 of 104 model calls were research with nothing to find | The lead sees that someone replied, not that they were answered, so it kept giving out work | Research is refused for a prospect we already have, and the lead sees who waits for an answer | `test_the_lead_cannot_ask_for_research_that_...` |
| B47 | writing AUTONOMY.md | At its daily cost cap an agent dropped its work for good | The event was marked done although the run never happened. The old test only checked that the agent stopped | The run stays open and starts again the next day | `test_daily_cost_cap_stops_the_agent` |
| B48 | model case `forget-me`, 1 of 5 runs | After "delete everything about me", one entry about that person was still held | The agent erased the person and then also recorded the opt-out, with a reason in words | Nothing new is written about someone we forgot; the opt-out itself is a column and stays | `test_an_opt_out_recorded_after_forgetting_...` |

**B44 and B45 are fixed after graded run 2 and have only been tested, not run in the market again.** Sim Hours corrected its own grader the same
afternoon (2.1 to 2.2), which raised both graded scores by 7 points without any change of ours.
