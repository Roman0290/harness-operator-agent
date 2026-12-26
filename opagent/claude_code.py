"""Claude through the Claude Code program this computer is signed in to, for when there is no API credit.

It stands in for the Anthropic client: `messages.create` takes the same request and gives the same answer shape, so
everything else (schemas, policy, costs) stays as it is. The program is started without tools, settings, project files
or a saved session: it can only answer. The sign-in stays with the program; this code never reads it.

For its owner's own use on their own computer: usage counts toward their plan's limits.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from types import SimpleNamespace
from typing import Any

from opagent.executor import ModelError

TIMEOUT_S = 90
LIMIT_WAIT_S = 120      # after the plan's limit is reached, how long before it is asked again
OURS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY")

HOW = """

You act by filling in `actions`: a list of tool calls, in order, each with the tool's name and its input. Everything the
situation needs goes in this one answer: you are not asked again. An empty list means nothing should be done.
Your tools:
{tools}"""


def answer_schema(tools: list[dict[str, Any]]) -> dict[str, Any]:
    each = [{"type": "object", "properties": {"tool": {"const": t["name"]}, "input": t["input_schema"]},
             "required": ["tool", "input"], "additionalProperties": False} for t in tools]
    return {"type": "object", "properties": {"actions": {"type": "array", "items": {"anyOf": each}}},
            "required": ["actions"], "additionalProperties": False}


class ClaudeCode:
    def __init__(self, run: Any = subprocess.run):
        self._run, self._from = run, 0.0
        self._empty = tempfile.mkdtemp(prefix="opagent-")       # so no project file is ever read
        self.messages = SimpleNamespace(create=self.create)

    def create(self, *, model: str, max_tokens: int, system: str, tools: list, messages: list,
               output_config: dict[str, Any]) -> Any:
        if time.time() < self._from:
            raise ModelError("the plan's limit is reached", retry=True)
        told = system + HOW.format(tools="\n".join(f"- {t['name']}: {t['description']}" for t in tools) or "(none)")
        command = ["claude", "-p", "--model", model, "--effort", output_config["effort"], "--output-format", "json",
                   "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
                   "--no-session-persistence", "--system-prompt", told, "--json-schema", json.dumps(answer_schema(tools))]
        try:
            ran = self._run(command, input=messages[0]["content"], capture_output=True, text=True, timeout=TIMEOUT_S,
                            cwd=self._empty, env={k: v for k, v in os.environ.items() if k in OURS})
        except subprocess.TimeoutExpired as e:
            raise ModelError(f"no answer in {TIMEOUT_S} s", retry=True) from e
        except FileNotFoundError as e:
            raise ModelError("the claude program is not installed", retry=True) from e
        try:
            got = json.loads(ran.stdout)
        except ValueError:
            got = {"is_error": True, "result": (ran.stdout or ran.stderr)[-300:]}
        said = got.get("structured_output")
        if got.get("is_error") or not isinstance(said, dict):
            why = str(got.get("result") or got.get("subtype") or "no answer")[:300]
            if "limit" in why.lower():
                self._from = time.time() + LIMIT_WAIT_S
            raise ModelError(f"Claude Code gave no answer: {why}", retry=True)
        u = got.get("usage") or {}
        content = [SimpleNamespace(type="tool_use", name=a["tool"], input=a["input"]) for a in said.get("actions", [])]
        return SimpleNamespace(content=content, model=model, stop_reason="tool_use" if content else "end_turn",
                               usage=SimpleNamespace(input_tokens=u.get("input_tokens", 0), output_tokens=u.get("output_tokens", 0),
                                                     cache_read_input_tokens=u.get("cache_read_input_tokens", 0),
                                                     cache_creation_input_tokens=u.get("cache_creation_input_tokens", 0)))
