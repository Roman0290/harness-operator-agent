import shutil
from pathlib import Path

import pytest

from opagent.executor import Action, Runtime, ScriptedModel, VirtualClock
from opagent.registry import REGISTRY_DIR
from opagent.services import Services
from opagent.store import Store

START = "2026-12-28T09:00:00"
SLOTS = ["2026-12-29T10:00:00", "2026-12-29T14:00:00", "2026-12-30T10:00:00"]


class Script:
    """Per agent, a queue of action lists the scripted model returns, one list per run."""

    def __init__(self):
        self.queue: dict[str, list[list[Action]]] = {}

    def add(self, agent: str, *actions: Action) -> None:
        self.queue.setdefault(agent, []).append(list(actions))

    def __call__(self, record, context, trigger):
        q = self.queue.get(record["identity"]["id"], [])
        return q.pop(0) if q else []


@pytest.fixture()
def world(tmp_path: Path):
    """A runtime on a temporary store and sandbox, with two prospects."""
    regdir = tmp_path / "registries"
    shutil.copytree(REGISTRY_DIR, regdir)
    script = Script()

    def make_runtime() -> Runtime:
        store = Store(tmp_path / "state.db")
        services, sandbox = Services.sandbox(tmp_path / "sandbox.db", slots=SLOTS)
        rt = Runtime(store, services, ScriptedModel(script), clock, tmp_path / "data", registry_dir=regdir)
        rt.sandbox = sandbox
        return rt

    clock = VirtualClock(START)
    rt = make_runtime()
    rt.store.upsert_prospect("amara", "Brightlane", "Amara Okafor", "amara@brightlane.test", START,
                             role="CTO", product_id="delivery-harness", stage="qualified")
    rt.store.upsert_prospect("sami", "Kodama", "Sami Haddad", "sami@kodama.test", START,
                             role="founder", product_id="delivery-harness", stage="qualified")
    return {"rt": rt, "script": script, "clock": clock, "regdir": regdir, "restart": make_runtime, "tmp": tmp_path}


def reply(prospect_id: str, text: str, event_id: str) -> dict:
    return {"id": event_id, "kind": "reply_received", "prospect_id": prospect_id, "text": text}
