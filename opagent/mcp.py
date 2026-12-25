"""A small synchronous MCP client (Streamable HTTP), for the Sim Hours relay and the market world's door.

Adapted from my Week 2 client (verified-delivery-checks, harness/world.py). Kept from it: transient failures are
retried with backoff, a call that changes something is retried only under the same idempotency key, and Sim Hours'
answer envelope is unwrapped.
"""
from __future__ import annotations

import itertools
import json
import random
import re
import threading
import time
from typing import Any, Callable

import httpx2 as httpx

PROTOCOL = "2025-06-18"
RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}
RETRYABLE_TEXT = re.compile(r"\b(429|502|503|504)\b|unavailable|temporar|timed? ?out|try again|overloaded", re.I)


class McpError(Exception):
    """`retryable`: the service may work later. `not_processed`: the server certainly did not act on the request."""

    def __init__(self, message: str, retryable: bool = False, not_processed: bool = False, wait_s: float = 0.0):
        super().__init__(message)
        self.retryable, self.not_processed, self.wait_s = retryable, not_processed, wait_s


class McpClient:
    def __init__(self, url: str, token: str, *, timeout_s: float = 30, budget_s: float = 45, attempts: int = 6,
                 transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep):
        self.url, self._token = url, token
        self.budget_s, self.attempts, self._sleep = budget_s, attempts, sleep
        self._http = httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10), transport=transport)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._ready, self._session = False, None

    def close(self) -> None:
        self._http.close()

    def call(self, tool: str, args: dict[str, Any] | None = None, *, repeatable: bool = True,
             go: Callable[[], bool] = lambda: True) -> Any:
        """Call a tool. `repeatable`: a second identical call is harmless (it reads, or carries an idempotency
        key). A call that is not repeatable is retried only when the server certainly did not act on it. `go` is asked before every
        attempt: seconds can pass between two, and what was allowed at the first may not be at the next."""
        stop = time.monotonic() + self.budget_s
        for attempt in itertools.count(1):
            if not go():
                raise McpError(f"{tool}: stopped before it was sent: the owner stopped or changed something", True)
            try:
                self._initialize()
                return unwrap(tool, self._rpc("tools/call", {"name": tool, "arguments": args or {}}))
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                err = McpError(f"{tool}: cannot connect: {type(e).__name__}", True, not_processed=True)
            except httpx.TransportError as e:
                self._ready = False
                err = McpError(f"{tool}: {type(e).__name__}", True)
            except McpError as e:
                err = e
            wait = max(min(20.0, 2 ** (attempt - 1)) * (0.5 + random.random()), err.wait_s)
            if (not err.retryable or not (repeatable or err.not_processed) or attempt >= self.attempts
                    or time.monotonic() + wait > stop):
                raise err
            self._sleep(wait)

    def ping(self) -> None:
        self._initialize()
        self._rpc("ping", {})

    def list_tools(self) -> list[dict[str, Any]]:
        self._initialize()
        tools: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools += page.get("tools", [])
            cursor = page.get("nextCursor")
            if not cursor:
                return tools

    def _initialize(self) -> None:
        with self._lock:
            if self._ready:
                return
            self._session = None
            self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                     "clientInfo": {"name": "operator-agent", "version": "1"}})
            self._http.post(self.url, headers=self._headers(),
                            json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True

    def _headers(self) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self._token}", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": PROTOCOL}
        return {**h, "Mcp-Session-Id": self._session} if self._session else h

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        rid = next(self._ids)
        r = self._http.post(self.url, headers=self._headers(),
                            json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if r.status_code == 404 and self._session:
            self._ready = False
            raise McpError(f"{method}: session expired", True, not_processed=True)
        if r.status_code >= 400:
            after = r.headers.get("retry-after", "")
            raise McpError(f"{method}: HTTP {r.status_code}: {r.text[:300]}", r.status_code in RETRYABLE_HTTP,
                           wait_s=min(60.0, float(after)) if after.isdigit() else 0.0)
        self._session = r.headers.get("mcp-session-id") or self._session
        msg = _message(r, rid)
        if "error" in msg:
            text = str(msg["error"].get("message") or "")
            raise McpError(f"{method}: {text or 'error with no message'}", not text or bool(RETRYABLE_TEXT.search(text)))
        return msg.get("result", {})


def _message(r: httpx.Response, rid: int) -> dict[str, Any]:
    if not r.headers.get("content-type", "").startswith("text/event-stream"):
        return r.json()
    for block in r.text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.split("\n") if line.startswith("data:"))
        if data:
            msg = json.loads(data)
            if msg.get("id") == rid:
                return msg
    raise McpError("the answer stream ended without a response", True)


def unwrap(tool: str, result: dict[str, Any]) -> Any:
    """The tool's own answer, out of MCP's result and Sim Hours' {"ok", "data", "error"} envelope."""
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    if result.get("isError"):
        raise McpError(f"{tool}: {text[:500]}", bool(RETRYABLE_TEXT.search(text)))
    value = result.get("structuredContent")
    if value is None:
        try:
            value = json.loads(text)
        except ValueError:
            return text
    if isinstance(value, dict) and set(value) == {"result"}:
        value = value["result"]
    if not (isinstance(value, dict) and "ok" in value and "data" in value):
        return value
    data = value["data"]
    if value["ok"] is False or (value.get("error") and data is None):
        text = json.dumps(value.get("error"))
        raise McpError(f"{tool}: {text[:500]}", bool(RETRYABLE_TEXT.search(text)))
    if isinstance(data, dict) and "response" in data and "status" in data:
        if str(data["status"]).lower() not in ("ok", "success", "done"):
            text = json.dumps(data["response"])
            raise McpError(f"{tool}: {data['status']}: {text[:500]}", bool(RETRYABLE_TEXT.search(text)))
        return data["response"]
    return data
