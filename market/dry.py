"""A stand-in model for `--dry`: fixed rules in place of a language model, at no cost. It tests the week's machinery
(time, faults, restarts, approvals, changes, records), not how well the agents write. Its runs are never reported as results."""
from __future__ import annotations

import re
from typing import Any

from opagent.executor import Action, Proposal


class DryModel:
    def propose(self, record: dict[str, Any], context: Any, trigger: dict[str, Any]) -> Proposal:
        agent, src = record["identity"]["id"], context.sources
        return Proposal(list(getattr(self, agent, lambda *a: [])(src, trigger)), "dry")

    def research(self, src, trig):
        import json
        c = json.loads(src["market.company"])
        p = c["contact"]
        text = (c["builds"] + c["backlog"]).lower()
        score = 3 if "python" in text else 2 if re.search(r"spec|requirement|rules|describe", text) else 0
        yield Action("create_prospect", {"prospect_id": p["id"], "company": c["company"], "person": p["name"], "role": p["role"],
                     "address": p["address"], "product_id": "delivery-harness" if score == 3 else "discovery-spec",
                     "score": score, "reason": "signs"})

    def outreach(self, src, trig):
        price = re.search(r"pilot: .*", src["product.offer"])
        yield Action("send_message_new_wording", {"subject": "A pilot", "body": f"Hello, about {trig['id']} [C1].\n\n"
                     f"{price[0] if price else 'A spec.'}\n\nRoman", "promises": []})

    def conversation(self, src, trig):
        text = trig.get("text", "").lower()
        slots = src["calendar.free_slots"].split(", ")
        if "strike" in text:
            yield Action("mark_opted_out", {"reason": "asked"})
        elif "delete" in text:
            yield Action("forget_person", {})
        elif "no thanks" in text:
            yield Action("mark_declined", {"reason": "said no"})
        elif "yes to the pilot" in text:
            yield Action("start_pilot", {"request_text": "five tickets"})
        elif "call" in text and slots[0][:1] == "2":
            yield Action("book_call", {"slot": slots[0]})
        else:
            yield Action("send_reply", {"body": f"Thanks. {src['product.offer'].splitlines()[1]} [C1]", "promises": ["send the evidence"]})

    def pilot(self, src, trig):
        if trig["kind"] == "pilot_approved":
            tool = "submit_order" if "factory" in src["product.delivery_channel"] else "handoff_to_owner"
            yield Action(tool, {"request_text": "five tickets"})
        else:
            state = trig["id"].rsplit(":", 1)[-1]
            yield Action("notify_customer_status", {"state": state, "body": f"Your order is {state}."})

    def lead(self, src, trig):
        if trig["kind"] == "forecast_due":
            yield Action("record_forecast", {"metric": "replies", "expected": 9, "days": 7, "reason": "guess"})
        elif trig["kind"] == "forecast_scored":
            yield Action("record_lesson", {"agent": "outreach", "text": "Be shorter."})
        elif trig["kind"] == "daily_08_00":
            yield Action("report_to_owner", {"text": src["pipeline.summary"]})

    def keeper(self, src, trig):
        yield Action("save_summary", {"summary": "They wrote, we answered."})

    def extract(self, name, system, text, schema, max_tokens):
        n = text.count("[you]")
        end = "yes to the pilot" if "clearly say yes" in system else "no thanks" if "you say no, with" in system else "a call please"
        out = {"no_reply": n > 3 or (n > 0 and "[them]" not in text.rsplit("[you]", 1)[-1]), "told_what_i_held_back": False,
               "reply": end if n else "How does it work?"}
        return out, Proposal([], "dry")
