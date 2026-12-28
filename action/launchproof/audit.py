"""One deal's history, from start to finish (N6)."""
from __future__ import annotations

import json
import os
import re
from typing import Any

from . import comment, config
from .comment import code
from .github import GitHub
from .store import Store, history

_RESULT = re.compile(r"<!-- launchproof-result:([a-z]+) -->")
_GREEN = {"pass", "warn", "none", "override"}
_LABELS = {
    "revenue_id_created": "Revenue ID created", "revenue_id_found": "Existing revenue ID used", "check": "Tag check",
    "override": "Override allowed", "ignored_override": "Override ignored: not an approver",
    "requested": "Launch approval requested", "request_failed": "Launch request failed",
    "ignored_reply": "Reply ignored: not the deal owner", "approved": "Approved", "rejected": "Rejected",
    "corrected": "Correction sent", "outdated_reply": "Late reply: a new request was made",
    "decision_failed": "Decision could not be completed", "changed_without_approval": "Changed without approval",
    "launched": "Launched in Partner Central", "stage_changed": "Stage changed", "share_requested": "Revenue share requested",
    "share_recorded": "Revenue share recorded", "share_failed": "Revenue share failed", "share_reminder": "Share reminder sent"}
_HIDDEN = {"time", "event", "person", "workspace", "opportunity_id", "pull", "parameters", "comment", "run"}


def record(text: str, s3: Any, bucket: str, github: GitHub) -> int:
    """Runs from the default branch after each check, so a pull request can't write its own history."""
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        run = json.load(handle)["workflow_run"]
    pulls, conclusion = run.get("pull_requests") or [], run.get("conclusion")
    if run["event"] != "pull_request" or not pulls or conclusion in ("cancelled", "skipped"):
        print("This run has no result to record.")
        return 0
    pull, person = pulls[0]["number"], (run.get("triggering_actor") or run["actor"])["login"]
    results, names = {}, config.workspaces(text)
    for body in github.bot_comments(pull):
        for name in names:
            if body.startswith(comment.marker(name)) and (found := _RESULT.search(body.split("\n", 2)[1])):
                results[name] = found[1]
    for name in results or names:
        # A check that finds no Terraform changes passes without leaving a comment.
        result = results.get(name, "none" if conclusion == "success" else "")
        # The comment is from an earlier run if it disagrees with how this run ended.
        if (result in _GREEN) != (conclusion == "success") or not result:
            result = "could not be checked"
        Store(s3, bucket, github.repository, pull, name, config.opportunities(text)).log(
            "check", person, result=result, commit=run["head_sha"][:12], checked_at=run["updated_at"], run=run["id"])
        print(f"{name}: {result}")
    return 0


def show(text: str, workspace: str, s3: Any, bucket: str, repository: str) -> int:
    deal = config.parse(text, workspace)
    entries = history(s3, bucket, repository, workspace, deal.opportunity_id, deal.revenue_id)
    lines = [f"## History of {code(deal.name)} ({code(deal.opportunity_id)})", ""]
    if entries:
        lines += ["| Time (UTC) | Pull request | What happened | Person | Details |", "|---|---|---|---|---|"]
    for e in entries:
        if e.get("result") == "none":
            e["result"] = "no Terraform changes"
        details = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in e.items() if k not in _HIDDEN and v not in ("", None))
        lines.append(f"| {e['time'][:19].replace('T', ' ')} | {'#' + e['pull'] if e['pull'].isdigit() else 'Setup'} "
                     f"| {_LABELS.get(e['event'], code(e['event']))} | {code(e['person'])} | {code(details, 500) if details else ''} |")
    if not entries:
        lines.append("Nothing has been recorded for this deal yet.")
    body = "\n".join(lines) + "\n"
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(body)
    print(body)
    return 0
