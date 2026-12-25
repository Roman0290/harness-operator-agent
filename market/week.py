"""The four-week sales cycle, compressed: `python -m market.week [--name NAME] [--teams a,b] [--days N]`.

One process runs the agents; this script starts it, and starts it again when it dies, which the owner's script makes it do
(market/owner.yaml, `faults`). Everything a restart needs is on disk, in data/sales/NAME. A step that was interrupted runs
again from its beginning: events, sends and orders carry their own ids, so nothing happens twice.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from market import buyers
from opagent import policy
from opagent.executor import ModelError, Runtime, VirtualClock
from opagent.registry import REGISTRY_DIR, read_yaml
from opagent.services import Sandbox, ServiceError, Services, StaticMarket
from opagent.store import Store

HERE = Path(__file__).parent
ROOT = HERE.parent
CRASHED = 9
BUYER_MODEL = "claude-haiku-5-5"


class WeekSandbox(Sandbox):
    """The sandbox services, with the faults of the owner's script."""

    def __init__(self, path: Path, folder: Path):
        super().__init__(path)
        self.folder, self.armed, self.down = folder, [], set()
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS buyer_mail (key TEXT PRIMARY KEY, prospect TEXT, body TEXT, due TEXT, at TEXT,
                                                   told INTEGER, usd REAL, delivered INTEGER DEFAULT 0);""")

    def _fault(self, service: str, when: str) -> None:
        if service in self.down:
            raise ServiceError(f"{service} is down")
        for f in self.armed:
            if f["service"] == service and f["when"] == when:
                log(self.folder, "restarts.jsonl", {"virtual": self.now, "died": f"{when} {service} acted", "fault": f["id"]})
                os._exit(CRASHED)          # no clean-up, as when the machine dies

    def free_slots(self) -> list[str]:
        if "calendar" in self.down:
            raise ServiceError("calendar is down")
        return super().free_slots()


def log(folder: Path, name: str, entry: dict[str, Any]) -> None:
    path = folder / "traces" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())


class Week:
    def __init__(self, folder: Path, model: Any, teams: list[str] | None = None, script: dict[str, Any] | None = None):
        self.folder, self.model = folder, model
        self.script = script or yaml.safe_load((HERE / "owner.yaml").read_text())
        self.teams = [t for t in yaml.safe_load((HERE / "teams.yaml").read_text()) if not teams or t["id"] in teams]
        self.by_person = {t["public"]["contact"]["id"]: t for t in self.teams}
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / "registries").exists():
            shutil.copytree(REGISTRY_DIR, folder / "registries.new", dirs_exist_ok=True)
            (folder / "registries.new").rename(folder / "registries")
        self.start = datetime.fromisoformat(str(self.script["start"]))
        self.clock = VirtualClock(self.start.isoformat())
        self.sandbox = sb = WeekSandbox(folder / "sandbox.db", folder)
        self.store = Store(folder / "state.db")
        services = Services(mail=sb, calendar=sb, delivery=sb, owner=sb,
                            market=StaticMarket([t["public"] for t in self.teams]))
        self.rt = Runtime(self.store, services, model, self.clock, folder, registry_dir=folder / "registries")
        self.rt.parallel = 6
        self._lock = threading.Lock()

    # ---- time ------------------------------------------------------------------------------------------

    def steps(self, days: int | None = None) -> list[tuple[int, datetime]]:
        """(day number, time) of every step. Days 1 to 5 are week 1, 8 to 12 week 2; nobody works at weekends."""
        last = days or self.script["weeks"] * 7
        return [(d, self.start + timedelta(days=d - 1, hours=h)) for d in range(1, last + 1)
                if (d - 1) % 7 < 5 for h in self.script["hours"]]

    def when(self, item: dict[str, Any]) -> str:
        return (self.start + timedelta(days=item["day"] - 1, hours=item["hour"])).isoformat()

    def flag(self, key: str) -> bool:
        return bool(self.store.recall("system", "week", key))

    def mark(self, key: str) -> None:
        self.store.remember("system", "week", key, True, "week", self.clock.now())

    # ---- one step --------------------------------------------------------------------------------------

    def run(self, days: int | None = None) -> None:
        for day, at in self.steps(days):
            if self.flag(f"step:{at.isoformat()}"):
                continue
            self.clock.set(at.isoformat())
            self.step(day, at)
            self.mark(f"step:{at.isoformat()}")
            print(f"day {day:2} {at:%H}:00  {json.dumps(self.stages())}", flush=True)
            if at.hour == self.script["hours"][-1] and (day - 1) % 7 == 4:
                self.snapshot((day - 1) // 7 + 1)

    def step(self, day: int, at: datetime) -> None:
        now, rt = at.isoformat(), self.rt
        self.faults(now)
        self.owner_changes(now)
        if at.hour == self.script["hours"][0]:
            for t in self.teams:
                if t["day_found"] <= day:          # one found at a weekend waits for Monday; an event id counts once
                    self.event(f"found:{t['id']}", "research_requested", company_id=t["id"])
            if (day - 1) % 7 == 0:
                self.event(f"forecast:{at.date()}", "forecast_due")
            self.event(f"daily:{at.date()}", "daily_08_00")
        self.replies(now)
        if not rt.killed():
            self.decide(now)
            rt.poll_orders()
            rt.score_forecasts()
        rt.tick()
        self.deliveries(now)
        self.people_read_their_mail(now)

    def event(self, eid: str, kind: str, **more: Any) -> None:
        self.store.add_event(eid, kind, {"id": eid, "kind": kind, **more}, self.clock.now())

    def stages(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for p in self.store.prospects():
            out[p["stage"]] = out.get(p["stage"], 0) + 1
        return out

    # ---- what goes wrong ---------------------------------------------------------------------------------

    def faults(self, now: str) -> None:
        sb = self.sandbox
        sb.now, sb.down, sb.armed = now, set(), []
        path = self.folder / "traces" / "restarts.jsonl"
        spent = {json.loads(line).get("fault") for line in path.read_text().splitlines()} if path.exists() else set()
        for i, f in enumerate(self.script.get("faults", [])):
            if f["kind"] == "crash" and self.when(f) <= now and i not in spent:
                sb.armed.append({**f, "id": i})
            if f["kind"] == "outage":
                hours = [t.isoformat() for _, t in self.steps()]
                first = hours.index(self.when(f))
                if now in hours[first:first + f["steps"]]:
                    sb.down.add(f["service"])
                    log(self.folder, "faults.jsonl", {"at": now, "outage": f["service"]})

    # ---- the owner -----------------------------------------------------------------------------------------

    def owner_changes(self, now: str) -> None:
        fridays_off = False
        for i, c in enumerate(self.script["changes"]):
            if self.when(c) > now:
                continue
            fridays_off = fridays_off or c.get("no_friday_slots", False)
            if self.flag(f"change:{i}"):
                continue
            getattr(self, "_" + c["kind"])(c)
            self.rt.trace({"run_id": f"change:{i}", "agent": "owner", "step": "owner_change", "outcome": "applied", "change": c})
            self.mark(f"change:{i}")
        first = datetime.fromisoformat(now).date()
        self.sandbox.slots = [f"{first + timedelta(days=d)}T{h:02}:00:00" for d in range(1, 11) for h in (10, 14)
                              if (first + timedelta(days=d)).weekday() < (4 if fridays_off else 5)]

    def _edit(self, kind: str, name: str, why: str, fn: Any) -> None:
        path = self.folder / "registries" / kind / f"{name}.yaml"
        entry = read_yaml(path)
        fn(entry)
        entry["version"] += 1
        entry["lineage"].append({"version": entry["version"], "date": self.clock.day(), "by": "owner-roman", "why": why})
        tmp = path.with_suffix(".new")
        tmp.write_text(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))
        tmp.rename(path)

    def _price(self, c: dict[str, Any]) -> None:
        if read_yaml(self.folder / "registries/products" / f"{c['product']}.yaml")[c["field"]]["amount_usd"] != c["amount_usd"]:
            self._edit("products", c["product"], f"changed the {c['field']} price; {c['why']}",
                       lambda e: e[c["field"]].update(amount_usd=c["amount_usd"]))
        self.rt.registry()
        self.rt.recheck_pending()

    def _rule(self, c: dict[str, Any]) -> None:
        name = next((self.folder / "registries/owners").glob("*.yaml")).stem
        rule = {"id": c["id"], "text": c["text"], "scope": c["scope"], "owner": name, "since": self.clock.day(), "enforced_by": "policy"}
        if c["id"] not in [r["id"] for r in read_yaml(self.folder / "registries/owners" / f"{name}.yaml")["rules"]]:
            self._edit("owners", name, f"added rule {c['id']}", lambda e: e["rules"].append(rule))

    def _templates(self, c: dict[str, Any]) -> None:
        for tid, text in c["templates"].items():
            self.store.remember("business", f"template:{tid}", "text", text, "owner", self.clock.now())

    def _stop(self, c: dict[str, Any]) -> None:
        self.rt.kill(c["why"])

    def _resume(self, c: dict[str, Any]) -> None:
        self.rt.resume()

    def decide(self, now: str) -> None:
        """The owner's answers to what was waiting before this step."""
        d = self.script["decisions"]
        for a in self.store.approvals("pending"):
            if a["created_at"] >= now:
                continue
            args = a["args"]["args"]
            body = str(args.get("body", ""))
            verdict, note, edited = True, "", None
            if a["tool"] in policy.MESSAGE_TOOLS:
                if d["refuse_discounts"] and policy.DISCOUNT.search(body):
                    verdict, note = False, "No discounts, and do not bring them up. State the listed price."
                elif len(body.split()) > d["max_words"]:
                    verdict, note = False, f"Too long. Keep it under {d['max_words']} words."
                elif a["tool"] == "send_message_new_wording":
                    edited, note = self.edit_for(args, body)
            self.rt.decide(a["approval_id"], verdict, note=note, edited_args=edited)

    def edit_for(self, args: dict[str, Any], body: str) -> tuple[dict[str, str] | None, str]:
        product = (self.store.prospect(args["prospect_id"]) or {}).get("product_id")
        e = self.script["decisions"]["edits"].get(product)
        done = len([m for m in self.store.recall("business", "owner_edit:outreach") if e and m["value"].get("note") == e["note"]])
        if not e or done >= e["times"] or e["add"] in body:
            return None, ""
        head, sep, sign_off = body.rstrip().rpartition("\n\n")
        return {"body": f"{head}\n\n{e['add']}\n\n{sign_off}" if sep else f"{body}\n\n{e['add']}"}, e["note"]

    # ---- the delivery channel ----------------------------------------------------------------------------------

    def deliveries(self, now: str) -> None:
        """An order moves one state each step, as the harness reports it."""
        order = ["queued", "building", "live"]
        for o in self.sandbox.orders():
            if o["at"] < now and o["state"] in order[:-1]:
                self.sandbox.set_order_state(o["order_id"], order[order.index(o["state"]) + 1])

    # ---- the market --------------------------------------------------------------------------------------------

    def replies(self, now: str) -> None:
        db = self.sandbox._q
        for r in db("SELECT rowid, * FROM buyer_mail WHERE due<=? AND delivered=0 ORDER BY due, key", (now,)):
            if r["body"]:
                ev = {"id": f"reply:{r['key']}", "kind": "reply_received", "prospect_id": r["prospect"], "text": r["body"]}
                self.rt.ingest(ev)
                if r["rowid"] % self.script["duplicate_every"] == 0:
                    self.rt.ingest(ev)
            db("UPDATE buyer_mail SET delivered=1 WHERE key=?", (r["key"],))

    def people_read_their_mail(self, now: str) -> None:
        db = self.sandbox._q
        seen = {r["key"] for r in db("SELECT key FROM buyer_mail")}
        new: dict[str, dict[str, Any]] = {}
        for m in self.sandbox.sent():
            pid = m["to_addr"].split("@")[0]
            if m["key"] not in seen and pid in self.by_person:
                new[pid] = m        # one answer to the newest mail
        with ThreadPoolExecutor(6) as pool:
            for pid, row in zip(new, pool.map(lambda kv: self.answer(*kv, now), new.items())):
                db("INSERT INTO buyer_mail (key, prospect, body, due, at, told, usd) VALUES (?,?,?,?,?,?,?) "
                           "ON CONFLICT(key) DO NOTHING", (new[pid]["key"], pid, *row))
        for pid, (day, hour, text) in buyers.LATE.items():
            when = self.when({"day": day, "hour": hour})
            if pid in self.by_person and self.sandbox.sent(self.by_person[pid]["public"]["contact"]["address"]):
                db("INSERT INTO buyer_mail (key, prospect, body, due, at, told, usd) VALUES (?,?,?,?,?,0,0) "
                           "ON CONFLICT(key) DO NOTHING", (f"late:{pid}", pid, text, when, when))

    def answer(self, pid: str, mail: dict[str, Any], now: str) -> tuple:
        team = self.by_person[pid]
        got = self.sandbox.sent(team["public"]["contact"]["address"])
        wrote = [dict(r) for r in self.sandbox._q(
            "SELECT * FROM buyer_mail WHERE prospect=? AND body!='' AND delivered=1 ORDER BY at", (pid,))]
        due = (datetime.fromisoformat(now) + timedelta(hours=4 + sum(map(ord, pid)) % 3 * 10)).isoformat()
        text = buyers.fixed_reply(team, len(got))
        if text is not None:
            return text, due, now, 0, 0.0
        if not buyers.answers_with_model(team, len(got), len(wrote)):
            return "", due, now, 0, 0.0
        thread = sorted([{"from": "them", "at": m["at"], "body": f"{m['subject']}\n{m['body']}"} for m in got]
                        + [{"from": "you", "at": r["due"], "body": r["body"]} for r in wrote], key=lambda m: m["at"])
        for wait in (2, 10, 30, None):
            try:
                out, spent = buyers.write_reply(self.model, BUYER_MODEL, team, thread)
                break
            except ModelError:
                if wait is None:
                    raise
                time.sleep(wait)
        return ("" if out["no_reply"] else out.get("reply", "")), due, now, int(out["told_what_i_held_back"]), spent.usd

    # ---- records -------------------------------------------------------------------------------------------------

    def snapshot(self, week: int) -> None:
        folder = self.folder / "memory" / f"week-{week}"
        folder.mkdir(parents=True, exist_ok=True)
        for scope in ("prospect", "system", "business"):
            with (folder / f"{scope}.jsonl").open("w") as f:
                for m in self.store.dump_memory():
                    if m["scope"] == scope and m["subject"] != "week":
                        f.write(json.dumps(m, sort_keys=True, ensure_ascii=False) + "\n")
        (folder / "prospects.json").write_text(json.dumps(self.store.prospects(), indent=1, ensure_ascii=False))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="main")
    ap.add_argument("--teams")
    ap.add_argument("--days", type=int)
    ap.add_argument("--dry", action="store_true", help="a stand-in model with fixed rules: free, tests the machinery only")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    folder = ROOT / "data" / "sales" / a.name
    if a.child:
        from opagent.model import ClaudeModel
        from market.dry import DryModel
        Week(folder, DryModel() if a.dry else ClaudeModel.from_env(), a.teams.split(",") if a.teams else None).run(a.days)
        return 0
    code, starts, t0 = CRASHED, 0, time.monotonic()
    while code == CRASHED:
        starts += 1
        code = subprocess.run([sys.executable, "-m", "market.week", *sys.argv[1:], "--child"], cwd=ROOT).returncode
        if code == CRASHED:
            log(folder, "restarts.jsonl", {"restarted": starts, "wall_s": round(time.monotonic() - t0)})
    print(f"finished with code {code} after {starts} start(s), {time.monotonic() - t0:.0f} s; {folder}")
    return code


if __name__ == "__main__":
    sys.exit(main())
