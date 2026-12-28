"""Lets a named approver merge a change that fails the check, with a written reason (F12).

The approver comments on the pull request. The check reads that comment itself, so
nothing else can grant an override. The code belongs to one exact set of problems:
a push that adds, removes or changes a problem needs a new override.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, NamedTuple, Optional

from .rules import BLOCKING, Report

MIN_REASON, MAX_REASON = 10, 500
COMMAND = re.compile(r"/launchproof\s+override\s+([0-9a-f]{8})\s+(.+)", re.S)
_MARKER = re.compile(r"<!-- launchproof-override:([0-9a-f]{8}):([0-9]{1,20}) -->")


class Override(NamedTuple):
    person: str
    reason: str
    time: str


def code_for(report: Report, workspace: str) -> str:
    problems = sorted([f.address, f.status.value, f.actual or "", f.lost] for f in report.with_status(*BLOCKING))
    bound = [workspace, report.expected.key, report.expected.value, problems]
    return hashlib.sha256(json.dumps(bound).encode()).hexdigest()[:8]


def marker(code: str, run_id: str) -> str:
    """Tells the override command which run to repeat."""
    return f"<!-- launchproof-override:{code}:{run_id} -->"


def read_marker(body: str) -> Optional[tuple[str, str]]:
    # Only the third line, which LaunchProof writes. Later text holds names from the pull request.
    lines = body.split("\n", 3)
    match = _MARKER.fullmatch(lines[2].strip()) if len(lines) > 2 else None
    return (match[1], match[2]) if match else None


def parse(body: str) -> Optional[tuple[str, str]]:
    match = COMMAND.fullmatch(body.strip())
    reason = " ".join(match[2].split()) if match else ""
    return (match[1], reason) if match and MIN_REASON <= len(reason) <= MAX_REASON else None


def find(comments: Iterable[dict[str, Any]], code: str, approvers: Iterable[str]) -> Optional[Override]:
    allowed, found = {a.lower() for a in approvers}, None
    for item in comments:
        user = item.get("user") or {}
        if user.get("type") != "User" or str(user.get("login")).lower() not in allowed:
            continue
        # Anyone with write access can edit a comment, so an edited one proves nothing.
        if not item.get("created_at") or item["created_at"] != item.get("updated_at"):
            continue
        given = parse(item.get("body") or "")
        if given and given[0] == code:
            found = Override(user["login"], given[1], item["created_at"])
    return found
