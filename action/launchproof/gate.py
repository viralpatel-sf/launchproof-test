"""Stops a deploy that would lose the tag (run as `launch gate`, before the apply)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from . import comment, config, override
from .comment import code
from .github import GitHub, GitHubError
from .proposal import MAX_FIELDS, MAX_VALUE
from .rules import BLOCKING, evaluate

_TERRAFORM = (".tf", ".tf.json", ".tfvars", ".tfvars.json")


def marker(workspace: str, wanted: str) -> str:
    """Lets the override command find a stopped deploy, whose pull request has no failed check to repeat."""
    return f"<!-- launchproof-gate:{comment.marker(workspace)[17:33]}:{wanted} -->"


def run(args: argparse.Namespace, text: str, github: GitHub) -> int:
    """Stops a deploy that would lose the tag, unless an approver overrode it. A private repository on
    GitHub Free can't block the merge, so this is what keeps such a change out of AWS."""
    deal = config.parse(_reviewed_config(args.config, text, github), args.workspace)
    with open(args.plan, encoding="utf-8") as handle:
        report = evaluate(json.load(handle), deal.expected)
    blocking = report.with_status(*BLOCKING)
    if not blocking:
        print("The AWS credit tag is in place, so the deploy can continue.")
        return 0
    pull, wanted = github.merged_pull(os.environ["GITHUB_SHA"]), override.code_for(report, deal.workspace)
    allowed = override.find(github.comments(pull), wanted, filter(config.trusted, deal.approvers)) if pull else None
    if allowed:
        print(f"::warning::The tag is missing or wrong, but {allowed.person} allowed it: {_one_line(allowed.reason)}")
        return 0
    for finding in blocking:
        print(f"::error::{_one_line(finding.address)}: {_one_line(finding.reason)}")
    print("::error::Deploy stopped. Nothing was changed in AWS.")
    if pull:
        rows = [f"| {code(f.address)} | {code(f.reason, MAX_VALUE)} |" for f in blocking[:MAX_FIELDS]]
        try:
            github.comment(pull, "\n".join([
                marker(deal.workspace, wanted), "## ⛔ Deploy stopped", "",
                "This merge would lose the AWS credit tag, so nothing was changed in AWS.", "",
                "| Resource | Problem |", "|---|---|", *rows, "",
                "Put the tag back in a new pull request. To deploy without it, an approver can comment the line "
                "below here, and then rerun the deploy job.", "",
                f"```\n/launchproof override {wanted} why this is acceptable\n```"]))
        except GitHubError as error:
            print(f"launchproof: could not post the comment: {error}", file=sys.stderr)
    return 1


def _reviewed_config(path: str, text: str, github: GitHub) -> str:
    """The newest version of the config file that was merged without Terraform changes.

    One that arrived together with them could have been changed to match them, which would let a
    merged red pull request through. Skipping it here also holds for later pushes."""
    if _git("rev-parse", "--is-shallow-repository").strip() != "false":
        raise ValueError("gate needs the full history: set fetch-depth: 0 on actions/checkout")
    commits = _git("log", "--first-parent", "--format=%H", "--", path).split()
    for commit in commits:
        pull = github.merged_pull(commit)
        if pull:  # the whole pull request, however it was merged
            changed = github.files(pull)
        else:
            changed = _git("show", "--format=", "--name-only", "--no-renames", "--diff-merges=first-parent", commit).split("\n")
        if not any(name.endswith(_TERRAFORM) for name in changed) or commit == commits[-1]:
            reviewed = _git("show", f"{commit}:./{path}")
            if reviewed != text:
                print("::warning::The config file was changed together with Terraform, so the deploy is "
                      "checked against the earlier version. Change the config file in its own pull request.")
            return reviewed
    return text  # not committed yet, so there is nothing to compare with


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise ValueError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def _one_line(text: str) -> str:
    """Safe inside a workflow command: names from Terraform can't start a new one."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
