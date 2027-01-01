"""Writes the pull request comment. Everything from the PR is escaped (N5)."""
from __future__ import annotations

import hashlib
import html
from typing import Optional

from .agent import catalog_label
from . import config
from .config import Deal
from .costs import Spend
from .lookup import Lookup
from .override import Override
from .override import marker as override_marker
from .rules import BLOCKING, Finding, Report, Status

# Together these keep the worst case under GitHub's 65,536 character limit.
MAX_ROWS = 25
MAX_TEXT = 120
MAX_ERROR = 1500


def marker(workspace: str) -> str:
    return f"<!-- launchproof:{hashlib.sha256(workspace.encode()).hexdigest()[:16]} -->"


def result_marker(result: str) -> str:
    """Lets the overview read the result without parsing the text."""
    return f"<!-- launchproof-result:{result} -->"


def code(text: object, limit: int = MAX_TEXT) -> str:
    """Safe inside a Markdown table: no HTML, mentions, links or column breaks."""
    return f"<code>{escape(text, limit)}</code>"


def escape(text: object, limit: int = MAX_TEXT) -> str:
    clean = " ".join(str(text).split())
    if len(clean) > limit:
        clean = clean[:limit] + "…"
    return "".join(f"&#{ord(c)};" if c in "|`*_[]\\~@#:<>&\"'" else c for c in clean)


def render(report: Report, deal: Deal, spend: Optional[Spend], suggested: int = 0,
           notes: tuple[str, ...] = (), found: Optional[Lookup] = None, explanation: Optional[str] = None,
           override: Optional[Override] = None, override_code: str = "", run_id: str = "",
           dropped: bool = False) -> str:
    """`dropped`: the pull request deletes the tag from the code, whether or not it is live yet."""
    if found and not found.available:
        notes += ("Deal details are unavailable because Partner Central could not be read. "
                  "The tag check above does not depend on it.",)
    elif found and found.problem:
        notes += (found.problem,)
    blocking = report.with_status(*BLOCKING)
    lines = [marker(deal.workspace), result_marker("override" if override else report.result)]
    if blocking and override_code and run_id and not override:
        lines.append(override_marker(override_code, run_id))
    if override:
        lines.append("## ⚠️ Allowed by an override: the AWS credit tag is still missing or wrong")
    elif blocking:
        lost = dropped or any(f.lost for f in blocking)
        lines.append("## ❌ Merge blocked. This change "
                     + ("drops AWS credit on a live deal." if lost else "is missing the AWS credit tag."))
    elif report.result == "warn" or (found and found.problem):
        lines.append("## ⚠️ AWS credit tag: passed with warnings")
    else:
        lines.append("## ✅ AWS credit tag is in place")
    lines += ["", f"**Deal:** {code(deal.name)} ({code(deal.opportunity_id)}) · **Workspace:** {code(deal.workspace)}"]
    if blocking:
        lines += [f"**Estimated AWS spend at risk:** {_spend(spend, found)}"]
    lines += [f"**Expected tag:** {code(report.expected.key)} = {code(report.expected.value)}"]

    if blocking:
        lines += ["", "| Resource | Problem |", "|---|---|"]
        lines += [f"| {code(f.address)} | {_problem(f)} |" for f in blocking[:MAX_ROWS]]
        if len(blocking) > MAX_ROWS:
            lines += ["", f"…and {len(blocking) - MAX_ROWS} more. The job log has the full list."]
        if override:
            lines += ["", f"**Override by {code(override.person)}** at {code(override.time)}: "
                          f"{escape(override.reason, 600)}", "",
                      "It covers only the problems above. If they change, the check fails again."]
        elif explanation:
            lines += ["", f"**Explanation, written by AI:** {escape(explanation, 1000)}"]
        if not override:
            lines += _how_to_fix(report, suggested)
            if override_code:
                lines += _how_to_override(deal, override_code)

    unknown = report.with_status(Status.UNKNOWN)
    if unknown or report.warnings or notes:
        lines += ["", "**Warnings**", ""]
        lines += [f"- {html.escape(w)}" for w in (*report.warnings, *notes)]
        lines += [f"- {code(f.address)}: {html.escape(f.reason)}" for f in unknown[:MAX_ROWS]]
        if len(unknown) > MAX_ROWS:
            lines += [f"- …and {len(unknown) - MAX_ROWS} more"]

    counts = ", ".join(f"{len(report.with_status(s))} {s.value}" for s in
                       (Status.COVERED, Status.MISSING, Status.CONFLICT, Status.UNKNOWN, Status.SKIPPED))
    source = (f"The customer account ID was checked against Partner Central ({catalog_label()})." if found and found.available
              else "Deal details come from the config file and were not checked against Partner Central.")
    lines += ["", f"<sub>{counts}. Fixed rules decide the result. {source}</sub>"]
    return "\n".join(lines) + "\n"


def render_error(workspace: str, message: str) -> str:
    return (f"{marker(workspace)}\n{result_marker('error')}\n## ❌ The AWS credit tag could not be checked\n\n"
            f"{code(message, MAX_ERROR)}\n\nThe merge stays blocked until this is fixed.\n")


def render_no_changes(workspace: str) -> str:
    return (f"{marker(workspace)}\n{result_marker('none')}\n## ✅ No Terraform changes to check\n\n"
            "This pull request no longer changes any Terraform, so the earlier result does not apply.\n")


def render_setup(workspace: str) -> str:
    return (f"{marker(workspace)}\n{result_marker('none')}\n## ✅ Setting up the deal\n\n"
            "This pull request only sets up the config file and changes no Terraform, so there is no tag "
            "to check yet. The check starts once the revenue ID is merged.\n")


def _problem(finding: Finding) -> str:
    text = html.escape(finding.reason)
    if finding.status is Status.CONFLICT and finding.actual:
        text += f" Found {code(finding.actual)}."
    return text


def _spend(spend: Optional[Spend], found: Optional[Lookup]) -> str:
    if spend is None or not spend.priced:
        if found and found.monthly:
            return (f"up to {found.monthly:,.2f} {found.currency} a month "
                    "(the estimate for the whole deal in Partner Central)")
        return "not available"
    text = f"{spend.total:,.2f} {html.escape(spend.currency)} a month"
    if spend.unpriced:
        text += f" ({spend.unpriced} affected resource{'s' if spend.unpriced != 1 else ''} not priced)"
    return text


def _how_to_fix(report: Report, suggested: int) -> list[str]:
    missing = report.with_status(Status.MISSING)
    lines: list[str] = []
    if missing:
        lines += ["", "### How to fix it", ""]
        if suggested:
            lines += ["Commit the suggestion LaunchProof left on the pull request. The check then runs again.",
                      "", "If you prefer to edit it yourself:", ""]
        key, value = _hcl(report.expected.key), _hcl(report.expected.value)
        awscc = [f for f in missing if f.type.startswith("awscc_")]
        if any(f.type != "aws_autoscaling_group" and f not in awscc for f in missing):
            lines += ["Add this inside the `aws` provider block, or add the tag to each resource:", "",
                      "```hcl", "default_tags {", "  tags = {", f"    {key} = {value}", "  }", "}", "```"]
        if any(f.type == "aws_autoscaling_group" for f in missing):
            lines += ["", "Add this to each Auto Scaling group:", "",
                      "```hcl", "tag {", f"  key                 = {key}", f"  value               = {value}",
                      "  propagate_at_launch = true", "}", "```"]
        if awscc:
            lines += ["", "`awscc` resources have no default tags. Add the tag to each one. Most use a list:", "",
                      "```hcl", "tags = [{", f"  key   = {key}", f"  value = {value}",
                      *(["  propagate_at_launch = true"] if any(f.type.endswith("auto_scaling_group") for f in awscc) else []),
                      "}]", "```"]
    if report.with_status(Status.CONFLICT):
        lines += ["", "Resources with a different value are never changed automatically. "
                      "Ask the deal owner which value to keep."]
    return lines


def _how_to_override(deal: Deal, override_code: str) -> list[str]:
    names = (", ".join(code(name) for name in deal.approvers if config.trusted(name))
             or "nobody. Check the LAUNCHPROOF&#95;APPROVERS variable")
    return ["", "<details><summary>Need to merge without the tag?</summary>", "",
            f"One of these people can allow it by commenting with a reason: {names}", "",
            f"```\n/launchproof override {override_code} why this is acceptable\n```", "", "</details>"]


def _hcl(text: str) -> str:
    text = " ".join(text.split()).replace("\\", "\\\\").replace('"', '\\"').replace("`", "")
    return '"' + text.replace("${", "$${").replace("%{", "%%{") + '"'
