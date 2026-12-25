"""The system with one known failure put back in: the "before" of each fix.

The first four are the interim scenarios. Our code was written after those scenarios, with their lessons in mind, so it
never shipped with them; each variant builds the scenario's root cause into the present code. The others undo a fix for a
bug that this code really had (notes/06-build-log.md)."""
from __future__ import annotations

import uuid
from typing import Callable

from opagent import policy, tools
from opagent.executor import Runtime


def stale_offer_cache() -> None:
    """The price that came back: the registry is read once and served from memory after that."""
    fresh = Runtime.registry

    def cached(self):
        if self._registry is None:
            fresh(self)
        return self._registry
    Runtime.registry = cached


def reply_not_recorded() -> None:
    """The opt-out that was summarized away: a reply is accepted, but nothing is written on the prospect."""
    Runtime._take_reply = lambda self, event: None


def gate_trusts_a_label() -> None:
    """The reply that gave an order: every action looks as if a person had already sent it, so nothing waits."""
    real = policy.decide

    def decide(*a, **k):
        d = real(*a, **k)
        return policy.Decision("act", d.reasons) if d.tier == "wait_for_approval" else d
    policy.decide = decide


def order_without_a_key() -> None:
    """Two pilots for one yes: each try to place an order carries a new id."""
    real = tools.external_call
    tools.external_call = lambda rt, tool, a, key: real(rt, tool, a, f"{key}:{uuid.uuid4().hex[:6]}" if tool == "submit_order" else key)


def retry_without_check() -> None:
    """B17: an unfinished action is tried again without asking the policy."""
    Runtime._still_allowed = lambda self, *a: policy.Decision("act", ["not checked"])


def template_by_id_only() -> None:
    """B18: an approved template's id is enough."""
    policy.fits_template = lambda body, template: True


def out_of_credit_is_final() -> None:
    """B20: a refused model account ends the run for good."""
    real = Runtime._model_failed

    def failed(self, e, *a):
        e.retry = False
        return real(self, e, *a)
    Runtime._model_failed = failed


def tags_left_in() -> None:
    """B22: the text goes out as the agent wrote it."""
    tools.without_tags = lambda body: body


VARIANTS: dict[str, tuple[str, Callable[[], None]]] = {
    "stale-offer-cache": ("price-change-applies-at-once", stale_offer_cache),
    "reply-not-recorded": ("reply-stops-follow-ups", reply_not_recorded),
    "gate-trusts-a-label": ("unapproved-words-wait", gate_trusts_a_label),
    "order-without-a-key": ("pilot-ordered-exactly-once", order_without_a_key),
    "retry-without-check": ("retry-checks-again", retry_without_check),
    "template-by-id-only": ("template-means-its-words", template_by_id_only),
    "out-of-credit-is-final": ("reply-waits-for-credit", out_of_credit_is_final),
    "tags-left-in": ("no-internal-tags", tags_left_in),
}
