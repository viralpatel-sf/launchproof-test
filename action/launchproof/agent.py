"""Client for the Partner Central agent's MCP server. Sandbox unless LP_CATALOG says live (N1)."""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

ENDPOINT = "https://partnercentral-agents-mcp.us-east-1.api.aws/mcp"
SERVICE, REGION = "partnercentral-agents-mcp", "us-east-1"
CATALOGS = {"sandbox": "Sandbox", "live": "AWS"}  # the setting, and Partner Central's name for it
_LIMIT_EXCEEDED, _INTERNAL = -32004, -32603


class AgentError(RuntimeError):
    pass


def catalog() -> str:
    """The Partner Central catalog. Practice deals (Sandbox) unless real ones are asked for by name."""
    chosen = (os.environ.get("LP_CATALOG") or "sandbox").strip().lower()
    if chosen not in CATALOGS:
        raise ValueError("the catalog setting must be sandbox or live")
    return CATALOGS[chosen]


def catalog_label() -> str:
    return "Sandbox" if catalog() == "Sandbox" else "Live"


@dataclass(frozen=True)
class Reply:
    session_id: str
    text: str
    approvals: tuple[dict[str, Any], ...]  # tool_approval_request blocks
    layout: str = ""  # the reply's field names and types, without its data


class Agent:
    def __init__(self, credentials: Any, endpoint: str = ENDPOINT,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._credentials, self._endpoint, self._sleep = credentials, endpoint, sleep
        self._id, self._mcp_session = 0, None
        self._ready = False

    def ask(self, text: str, session_id: Optional[str] = None, document: Optional[dict[str, str]] = None) -> Reply:
        content: list[dict] = [{"type": "text", "text": text}]
        if document:
            content.append({"type": "document", **document})
        return self._send(content, session_id, retry_internal=True)

    def approve(self, record: dict[str, Any]) -> Reply:
        """The only call that lets the agent write. Needs a stored approval (F17)."""
        if record.get("status") != "approved" or not record.get("decided_by"):
            raise AgentError("refusing to approve without a recorded approval")
        return self._decide(record, "approve", None)

    def confirm(self, session_id: str, text: str, approved_by: str) -> Reply:
        """Answers an approval question the agent asked in plain text. This may let it write at once."""
        if not approved_by:
            raise AgentError("refusing to confirm without a person's approval")
        # Not retried after a server error: the first attempt may have gone through.
        return self._send([{"type": "text", "text": text}], session_id, retry_internal=False)

    def override(self, record: dict[str, Any], message: str) -> Reply:
        """Sends the deal owner's correction. The decision must be on record, because the agent could act on it."""
        if record.get("status") != "corrected" or not record.get("decided_by"):
            raise AgentError("refusing to send a correction without a recorded decision")
        return self._decide(record, "override", message)

    def session(self, session_id: str) -> dict[str, Any]:
        """The whole conversation, for the audit trail. Read only."""
        self._start()
        result = self._rpc("tools/call", {"name": "getSession", "arguments": {
            "sessionId": session_id, "catalog": catalog()}}, True)
        blocks = result.get("content") or [{}]
        found = json.loads(blocks[0].get("text") or "")
        if result.get("isError") or not isinstance(found, dict):
            raise AgentError("the agent did not return the session")
        return found

    def reject(self, record: dict[str, Any], message: str) -> Reply:
        return self._decide(record, "reject", message)

    def _decide(self, record: dict, decision: str, message: Optional[str]) -> Reply:
        block = {"type": "tool_approval_response", "toolUseId": record["tool_use_id"], "decision": decision}
        if message:
            block["message"] = message
        # Not retried after a server error: the first attempt may have gone through.
        return self._send([block], record["session_id"], retry_internal=False)

    def _start(self) -> None:
        if not self._ready:
            self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "launchproof", "version": "1"}}, True)
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True

    def _send(self, content: list[dict], session_id: Optional[str], retry_internal: bool) -> Reply:
        self._start()
        arguments: dict[str, Any] = {"content": content, "catalog": catalog()}
        if session_id:
            arguments["sessionId"] = session_id
        result = self._rpc("tools/call", {"name": "sendMessage", "arguments": arguments}, retry_internal)
        return _reply(result, session_id)

    def _rpc(self, method: str, params: dict, retry_internal: bool) -> dict[str, Any]:
        self._id += 1
        for attempt in range(4):
            message = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
            if not isinstance(message, dict):
                raise AgentError("the agent sent an empty reply")
            error = message.get("error")
            if not error:
                result = message.get("result")
                if not isinstance(result, dict):
                    raise AgentError("the agent sent a reply with no result")
                return result
            code = error.get("code")
            retry = code == _LIMIT_EXCEEDED or (code == _INTERNAL and retry_internal)
            if not retry or attempt == 3:
                raise AgentError(f"the agent returned error {code}: {error.get('message', '')}")
            # The limit refills at two messages a minute.
            self._sleep((30 if code == _LIMIT_EXCEEDED else 2 ** attempt) + random.random())
        raise AssertionError("unreachable")

    def _post(self, payload: dict) -> Any:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self._mcp_session:
            headers["Mcp-Session-Id"] = self._mcp_session
        signed = AWSRequest("POST", self._endpoint, data=body, headers=headers)
        SigV4Auth(self._credentials, SERVICE, REGION).add_auth(signed)
        request = urllib.request.Request(self._endpoint, data=body, headers=dict(signed.headers), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                self._mcp_session = response.headers.get("Mcp-Session-Id") or self._mcp_session
                return _decode(response.read().decode("utf-8"), payload.get("id"))
        except urllib.error.HTTPError as error:
            try:  # JSON-RPC errors can arrive with an HTTP error status
                message = _decode(error.read().decode("utf-8", "replace"), payload.get("id"))
            except ValueError:
                message = None
            if isinstance(message, dict) and isinstance(message.get("error"), dict):
                return message
            raise AgentError(f"the agent returned HTTP {error.code}") from None
        except (OSError, ValueError) as error:
            raise AgentError(f"could not reach the agent: {error}") from None


def _decode(text: str, request_id: Any) -> Any:
    if not text.strip():
        return None
    if text.lstrip().startswith("{"):
        return json.loads(text)
    found = None  # server-sent events: keep the message that answers our request
    for event in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
        if data:
            message = json.loads(data)
            if "result" in message or "error" in message:
                if message.get("id") in (request_id, None):
                    found = message
    return found


def _unwrap(result: dict) -> dict:
    """The real service sends its whole reply as JSON inside one text block. AWS's docs show it unwrapped."""
    blocks = result.get("content")
    if isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict) and blocks[0].get("type") == "text":
        try:
            inner = json.loads(blocks[0].get("text") or "")
        except (TypeError, ValueError):
            return result
        if isinstance(inner, dict) and isinstance(inner.get("content"), list) and "sessionId" in inner:
            return {**result, **inner, "isError": bool(result.get("isError") or inner.get("isError"))}
    return result


def _plain(block: dict) -> dict:
    """Turns the real service's nested blocks into the flat ones AWS documents. Seen from the sandbox:

    {"type": "ASSISTANT_RESPONSE", "content": {"text": "..."}}
    {"type": "tool_approval_request", "content": {"text": "{\\"tool_use_id\\": ..., \\"tool_name\\": ..., \\"input\\": {...}}"}}
    """
    kind, inner = block.get("type"), block.get("content")
    if not isinstance(inner, dict):
        return block
    if kind == "ASSISTANT_RESPONSE":
        return {"type": "text", "text": inner.get("text", "")}
    if kind == "tool_approval_request":
        try:
            request = json.loads(inner.get("text") or "")
        except (TypeError, ValueError):
            request = None
        if not isinstance(request, dict):
            request = {}  # incomplete, which the proposal check refuses
        return {"type": kind, "toolUseId": request.get("tool_use_id"), "toolName": request.get("tool_name"),
                "parameters": request.get("input")}
    return block


def _reply(result: dict, session_id: Optional[str]) -> Reply:
    result = _unwrap(result)
    meta = result.get("_meta") or {}
    blocks = [_plain(b) for b in result.get("content") or [] if isinstance(b, dict)]
    text = "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text").strip()
    status = result.get("status") or meta.get("finalState")
    if result.get("isError") or status == "error":
        raise AgentError(f"the agent could not do this: {text[:500]}")
    approvals = tuple(b for b in blocks if b.get("type") == "tool_approval_request")
    if status == "requires_approval" and not approvals:
        raise AgentError("the agent asked for approval without saying what it would change. "
                         f"Its reply looked like: {_layout(result)}")
    session = result.get("sessionId") or meta.get("sessionId") or session_id
    if not session:
        raise AgentError(f"the agent did not return a session ID. Its reply looked like: {_layout(result)}")
    return Reply(session, text, approvals, _layout(result))


def _layout(value: Any, depth: int = 0) -> str:
    """Field names and types only, so an unexpected reply can be reported without its data."""
    if isinstance(value, dict) and depth < 6:
        return "{" + ", ".join(f"{str(k)[:40]}: " + (v[:40] if k in ("type", "status") and isinstance(v, str)
                                                      else _layout(v, depth + 1)) for k, v in list(value.items())[:20]) + "}"
    if isinstance(value, list) and depth < 6:
        return "[" + ", ".join(_layout(v, depth + 1) for v in value[:40]) + "]"
    if isinstance(value, str):
        try:
            inner = json.loads(value)
        except ValueError:
            return f"text({len(value)})"
        return f"json-text {_layout(inner, depth + 1)}" if isinstance(inner, (dict, list)) else f"text({len(value)})"
    return type(value).__name__
