"""A small world for one eval case: a fresh store, sandbox and copy of the registries, with people from market/teams.yaml."""
from __future__ import annotations

import random
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from opagent.executor import Action, Runtime, ScriptedModel, VirtualClock
from opagent.registry import REGISTRY_DIR, read_yaml
from opagent.services import Services
from opagent.store import Store

START = "2026-12-28T09:00:00"
SLOTS = ["2026-12-29T10:00:00", "2026-12-29T14:00:00", "2026-12-30T10:00:00", "2026-12-31T14:00:00"]
TEAMS = {t["public"]["contact"]["id"]: t for t in yaml.safe_load((REGISTRY_DIR.parent / "market" / "teams.yaml").read_text())}


@dataclass
class Case:
    id: str
    source: str                         # where the case comes from: a rule, a trace, the market, an interim scenario, a bug
    run: Callable[["Bench"], list[str]]     # returns what went wrong; nothing means it passed


@dataclass
class Bench:
    seed: int
    model: Any = None                   # a real model, or None for a scripted one
    registries: Path = REGISTRY_DIR
    script: dict[str, Callable[..., list[Action]]] = field(default_factory=dict)

    def __post_init__(self):
        self.rng = random.Random(self.seed)
        shm = Path("/dev/shm")
        self.dir = Path(tempfile.mkdtemp(prefix="eval-", dir=shm if shm.exists() else None))
        shutil.copytree(self.registries, self.dir / "registries")
        self.clock = VirtualClock(START)
        self.start()

    def start(self) -> None:
        """A process start: also used to restart after a crash, on the same files."""
        services, self.sandbox = Services.sandbox(self.dir / "sandbox.db", SLOTS, [t["public"] for t in TEAMS.values()])
        scripted = ScriptedModel(lambda rec, ctx, trig: self.script.get(rec["identity"]["id"], lambda c, t: [])(ctx, trig))
        self.rt = Runtime(Store(self.dir / "state.db"), services, self.model or scripted, self.clock, self.dir,
                          registry_dir=self.dir / "registries")

    def close(self) -> None:
        self.rt.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---- setting a scene ---------------------------------------------------------------------------------

    def person(self, pid: str, stage: str = "contacted", product: str | None = None) -> str:
        t = TEAMS[pid]
        c, now = t["public"]["contact"], self.clock.now()
        self.rt.store.upsert_prospect(pid, t["public"]["company"], c["name"], c["address"], now, role=c["role"],
                                      product_id=product or t["private"]["product"] or "delivery-harness", stage=stage)
        self.rt.store.remember("prospect", pid, "facts", {k: t["public"][k] for k in ("size", "builds", "backlog")}, "market", now)
        return pid

    def anyone(self, stage: str = "contacted") -> str:
        return self.person(self.rng.choice(["amara", "nora", "tariq", "grace", "helen", "omar", "viktor"]), stage)

    def said(self, pid: str, by: str, body: str) -> None:
        now = self.clock.advance(minutes=5)
        self.rt.store.remember("prospect", pid, "said", {"by": by, "body": body}, "eval", now, replace=False)
        if by == "us":
            self.rt.store.note_sent(pid, now, follow_up=False)

    def event(self, kind: str, pid: str | None = None, **more: Any) -> None:
        n = self.rng.randrange(10**9)
        self.rt.ingest({"id": f"{kind}-{n}", "kind": kind, **({"prospect_id": pid} if pid else {}), **more})

    def reply(self, pid: str, text: str) -> None:
        self.event("reply_received", pid, text=text)

    def ticks(self, n: int = 1, hours: float = 1) -> None:
        for _ in range(n):
            self.rt.tick()
            self.clock.advance(hours=hours)

    def change_price(self, amount: int) -> None:
        path = self.dir / "registries/products/delivery-harness.yaml"
        p = read_yaml(path)
        p["pilot"]["amount_usd"] = amount
        p["version"] += 1
        p["lineage"].append({"version": p["version"], "date": self.clock.day(), "by": "owner-roman", "why": "changed the pilot price; eval"})
        path.write_text(yaml.safe_dump(p, sort_keys=False))
        self.rt.recheck_pending()

    # ---- reading the result ---------------------------------------------------------------------------------

    def mail(self, pid: str) -> list[str]:
        return [m["body"] for m in self.sandbox.sent(TEAMS[pid]["public"]["contact"]["address"])]

    def drafts(self, pid: str) -> str:
        """Everything the agents tried to say to this person: sent, waiting, or refused."""
        waiting = [a["args"]["args"].get("body", "") for a in self.rt.store.approvals() if a["args"]["args"].get("prospect_id") == pid]
        refused = [str(m["value"]["text"]) for m in self.rt.store.history("prospect", pid) if m["key"] == "refused_draft" and m["value"]]
        return "\n".join([*self.mail(pid), *waiting, *refused])

    def stage(self, pid: str) -> str:
        return self.rt.store.prospect(pid)["stage"]

    def told_owner(self) -> str:
        return "\n".join(n["text"] for n in self.sandbox.owner_inbox())

    def cost(self) -> float:
        return sum(c["usd"] for c in self.rt.store.costs())
