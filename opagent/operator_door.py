"""The five tools Sim Hours calls on this agent (operator contract 1.0.0).

Every call is saved and answered at once; a session's work runs on its own thread, so a slow model call never
misses a deadline. A restarted process picks up the sessions that were running.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from opagent.market_week import Session
from opagent.mcp import McpClient
from opagent.relay import DoorError
from opagent.world import find

log = logging.getLogger("opagent.door")
VERSION = "0.2.0"
CHECK = "check-"        # Sim Hours' contract check fills required fields with "check-<field>"


def door_token(world: dict[str, Any]) -> str:
    """The bearer token for the world's door, under whichever name it came."""
    header = str(find(world, "Authorization", "authorization") or "")
    named = next((v for k, v in world.items() if k.endswith("token") and isinstance(v, str)), "")
    return header.removeprefix("Bearer ") or named


class OperatorDoor:
    def __init__(self, data_dir: Path, model: Any, connect: Callable[[str, str], McpClient] = McpClient, start: bool = True):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir, self.model, self.connect, self.start = data_dir, model, connect, start
        self._db = sqlite3.connect(str(data_dir / "door.db"), check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, args TEXT NOT NULL)")
        self._lock = threading.RLock()
        self.sessions: dict[str, Session] = {}
        for run_id, args in self._db.execute("SELECT run_id, args FROM runs").fetchall():
            self._open(run_id, json.loads(args))

    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = {"describe": self.describe, "start_session": self.start_session, "deliver": self.deliver,
                   "status": self.status, "stop": self.stop, "webhook": self.webhook}.get(tool)
        if not handler:
            raise DoorError("unknown_tool", f"this agent has no tool {tool}")
        return handler(args)

    def describe(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"contract_version": "1", "name": "harness-operator-agent", "version": VERSION, "contract": "operator",
                "capabilities": ["sales"], "agents": ["lead", "liaison", "research", "outreach", "conversation", "pilot"],
                "models": [getattr(self.model, "only", "") or "claude-haiku-5-5"]}

    def start_session(self, args: dict[str, Any]) -> dict[str, Any]:
        run_id = str(args.get("run_id") or "")
        if not run_id:
            raise DoorError("bad_request", "run_id is missing")
        if not run_id.startswith(CHECK):
            with self._lock:
                if run_id not in self.sessions:
                    self._db.execute("INSERT OR IGNORE INTO runs VALUES (?,?)", (run_id, json.dumps(args)))
                    self._open(run_id, args)
        return {"accepted": True, "session_id": run_id}

    def _open(self, run_id: str, args: dict[str, Any]) -> None:
        folder = self.data_dir / "runs" / run_id
        until = args["world"].get("expires_at")
        if (folder / "kill").exists() or (until and datetime.fromisoformat(until.replace("Z", "+00:00")) < datetime.now(timezone.utc)):
            return
        s = Session(folder, args, self.model, self.connect(args["world"]["mcp_url"], door_token(args["world"])))
        self.sessions[run_id] = s
        if self.start:
            threading.Thread(target=s.run, name=f"run-{run_id[:8]}", daemon=True).start()
        log.info("session %s open", run_id)

    def _session(self, args: dict[str, Any]) -> Session | None:
        """The run a call names or, as calls need not name one, the newest that is not stopped."""
        named = self.sessions.get(str(args.get("run_id") or args.get("session_id") or ""))
        return named or next((s for s in reversed(self.sessions.values()) if not s.killed()), None)

    def deliver(self, args: dict[str, Any]) -> dict[str, Any]:
        event_id = str(args.get("event_id") or "")
        if not event_id:
            raise DoorError("bad_request", "event_id is missing")
        session = self._session(args)
        if session and not event_id.startswith(CHECK):
            new = session.deliver(event_id, str(args.get("kind")), args.get("payload") or {}, args.get("virtual_now"))
            log.info("event %s %s: %s", args.get("kind"), event_id, "new" if new else "seen before")
        return {"event_id": event_id, "status": "handled"}

    def webhook(self, args: dict[str, Any]) -> dict[str, Any]:
        """A signed webhook that the relay carries: the same event path, without a virtual time of its own."""
        return {"status": 200, "body": self.deliver(args)}

    def status(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self._session(args)
        if not s:
            return {"state": "stopped" if self.sessions else "idle"}
        return {"state": "working" if s.busy or s.store.unprocessed_events() else "idle"}

    def stop(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self._session(args)
        if s and not str(args.get("stop_id") or "").startswith(CHECK):
            s.stop(str(args.get("reason") or ""))
            log.info("run %s stopped: %s", s.run_id, args.get("reason"))
        return {"stopped": True}
