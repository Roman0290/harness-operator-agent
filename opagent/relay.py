"""The operator front door, over Sim Hours' relay: this machine connects out and asks for work.

    endpoint_inbox_next → handle → endpoint_reply      (acknowledged first when the work takes long)

Each answer is saved under its message id before it is sent, so an item offered twice gets the same answer and is
handled once. Tokens never reach the log.

Run: python -m opagent.relay      (needs SIMHOURS_RELAY_KEY in .env)
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from opagent.mcp import McpClient, McpError
from opagent.model import read_env_file

log = logging.getLogger("opagent.relay")
RELAY_URL = "https://simhours.10academy.org/api/mcp/relay"
WAIT_S = 2          # short polls: Week 2 measured replies queueing behind a long poll on the same key
KEEP_WARM_S = 4
ACK_AFTER_S = 15    # an unanswered item is offered again after 30 s
SECRET = ("token", "secret", "authorization", "password", "api_key", "headers")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "***" if any(s in k.lower() for s in SECRET) else redact(v) for k, v in value.items()}
    return [redact(v) for v in value] if isinstance(value, list) else value


class DoorError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Door(Protocol):
    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]: ...


class Relay:
    def __init__(self, door: Door, poll: McpClient, control: McpClient, data_dir: Path):
        self.door, self.poll, self.control = door, poll, control
        data_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = data_dir / "inbox.jsonl"
        self._db = sqlite3.connect(str(data_dir / "relay.db"), check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS answers (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        self._lock = threading.Lock()
        self._running: dict[str, Future] = {}
        # Two pools: the threads that wait for an answer must never use up the ones that produce it.
        self._waiters, self._workers = ThreadPoolExecutor(16), ThreadPoolExecutor(16)
        self.stopping = threading.Event()

    def _keep_warm(self) -> None:
        """A new connection cost up to 3.7 s here, and health allows 5: keep the answering one open."""
        while not self.stopping.wait(KEEP_WARM_S):
            try:
                self.control.ping()
            except Exception as e:
                log.debug("ping failed: %s", e)

    def run(self) -> None:
        threading.Thread(target=self._keep_warm, daemon=True).start()
        log.info("connected; waiting for work")
        backoff = 1.0
        while not self.stopping.is_set():
            try:
                got = self.poll.call("endpoint_inbox_next", {"wait_s": WAIT_S})
                backoff = 1.0
            except McpError as e:
                log.warning("poll failed: %s", e)
                self.stopping.wait(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            item = got.get("item") if isinstance(got, dict) else None
            if item:
                self._waiters.submit(self.take, item)

    def take(self, item: dict[str, Any]) -> None:
        mid, t0 = str(item["message_id"]), time.monotonic()
        with self._lock:
            work = self._running.get(mid)
            if work is None:
                work = self._running[mid] = self._workers.submit(self._answer, item, mid)
        try:
            answer = work.result(ACK_AFTER_S)
        except FutureTimeout:
            self._control("endpoint_inbox_ack", {"message_id": mid})
            answer = work.result()
        status = self._control("endpoint_reply", {"message_id": mid, **answer})
        with self._lock:
            self._running.pop(mid, None)
            with self.log_path.open("a") as f:
                f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "item": redact(item),
                                    "answer": redact(answer), "ms": round((time.monotonic() - t0) * 1000),
                                    "status": status}) + "\n")
        log.info("%s %s: %s", item.get("kind"), item.get("tool") or "", status)

    def _answer(self, item: dict[str, Any], mid: str) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT body FROM answers WHERE id=?", (mid,)).fetchone()
        if row:
            return json.loads(row[0])
        try:
            tool = "describe" if item.get("kind") in ("health", "probe") else str(item.get("tool"))
            args = dict(item.get("args") or {})
            if item.get("kind") == "webhook":       # an approval decision, a delivery update; retried under one webhook_id
                body = item.get("body") or {}
                tool, args = "webhook", {"run_id": item.get("run_id"), "event_id": item.get("webhook_id") or mid,
                                         "kind": item.get("type") or body.get("type"), "payload": body.get("data") or {}}
            answer: dict[str, Any] = {"output": self.door.call(tool, args)}
        except DoorError as e:
            return {"error": {"code": e.code, "message": str(e)[:500]}}
        except Exception as e:  # one bad item must not stop the loop
            log.exception("%s failed", item.get("tool"))
            return {"error": {"code": "internal_error", "message": type(e).__name__}}
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO answers VALUES (?,?)", (mid, json.dumps(answer)))
        return answer

    def _control(self, tool: str, args: dict[str, Any]) -> Any:
        try:
            got = self.control.call(tool, args)
            return got.get("status", got) if isinstance(got, dict) else got
        except McpError as e:
            log.error("%s failed: %s", tool, e)
            return f"failed: {e}"


def main() -> int:
    from opagent.model import ClaudeModel
    from opagent.operator_door import OperatorDoor
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    key = read_env_file(Path(".env")).get("SIMHOURS_RELAY_KEY")
    if not key:
        print("SIMHOURS_RELAY_KEY is not set in .env", file=sys.stderr)
        return 1
    data = Path("data/simhours")
    try:
        model = ClaudeModel.from_env()
    except RuntimeError as e:
        log.warning("%s: checks will pass, but no session can work", e)
        model = None
    relay = Relay(OperatorDoor(data, model), McpClient(RELAY_URL, key, timeout_s=WAIT_S + 15),
                  McpClient(RELAY_URL, key, timeout_s=15), data)
    try:
        relay.run()
    except KeyboardInterrupt:
        relay.stopping.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
