"""Pull request check. Run by action.yml as `python3 -P -m launchproof.pr`.

Exit codes: 0 pass or warn, 1 fail, 2 could not be checked. The result comes
only from the rules. A problem with GitHub, Partner Central or the AI explanation
is reported but never changes it.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Callable

from . import comment, config, costs, explain, fixes, lookup, override
from .github import GitHub, GitHubError
from .rules import BLOCKING, PlanError, Status, evaluate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="launchproof.pr")
    parser.add_argument("--plan", default="")
    parser.add_argument("--no-changes", default="false", help="true when the pull request has no Terraform changes")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--config", default=".launchproof.toml", help="path from the repository root")
    parser.add_argument("--costs", default="", help="optional Infracost breakdown JSON")
    parser.add_argument("--partner-central", choices=["true", "false"], default="false",
                        help="read the deal, using the AWS credentials in the environment")
    parser.add_argument("--explain-model", default="", help="Bedrock model ID for an AI explanation; empty for none")
    args = parser.parse_args(argv)

    try:
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
            event = json.load(handle)
        pull = event["pull_request"]
        number, head, base = pull["number"], pull["head"]["sha"], pull["base"]["sha"]
        github = GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                        event["repository"]["full_name"], os.environ["GITHUB_TOKEN"])
    except (KeyError, TypeError, OSError, ValueError) as error:
        print(f"launchproof: this must run on a pull_request event: {error!r}", file=sys.stderr)
        return 2

    if args.no_changes == "true":
        # An earlier commit may have failed; do not leave that comment standing.
        try:
            github.upsert_comment(number, comment.marker(args.workspace),
                                  comment.render_no_changes(args.workspace), create=False)
        except GitHubError as error:
            print(f"launchproof: could not update the comment: {error}", file=sys.stderr)
        print("No Terraform changes, so there is nothing to check.")
        return 0

    try:
        body, exit_code = _check(args, github, number, head, base)
    except (config.ConfigError, PlanError, ValueError, OSError) as error:
        body, exit_code = comment.render_error(args.workspace, str(error)), 2
    except Exception as error:
        body, exit_code = comment.render_error(args.workspace, f"internal error: {type(error).__name__}"), 2
        print(f"launchproof: {error!r}", file=sys.stderr)

    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(body)
    try:
        github.upsert_comment(number, comment.marker(args.workspace), body)
    except GitHubError as error:
        print(f"launchproof: could not post the comment: {error}", file=sys.stderr)
    return exit_code


def _check(args: argparse.Namespace, github: GitHub, number: int, head: str, base: str) -> tuple[str, int]:
    notes: list[str] = []
    for commit in (base, head):
        if _git("cat-file", "-e", f"{commit}^{{commit}}") is None:
            raise ValueError("the checkout is missing commits; use fetch-depth: 0 with actions/checkout")
    text = _git("show", f"{base}:{args.config}")
    changed = _git("show", f"{head}:{args.config}")
    # Without a Terraform change no tag can be lost, so setting up a deal must not turn the check red.
    if (changed is not None and changed != text and config.adds_revenue_id(text, changed, args.workspace)
            and _git("diff", "--quiet", "--merge-base", base, head, "--",
                     "*.tf", "*.tf.json", "*.tfvars", "*.tfvars.json") is not None):
        return comment.render_setup(args.workspace), 0
    if text is None:
        with open(args.config, encoding="utf-8") as handle:
            text = handle.read()
        notes.append("The config file is new in this pull request. Check the deal details before merging.")
    elif _git("diff", "--quiet", "--merge-base", base, head, "--", args.config) is None:
        # Otherwise a pull request could change the expected tag to match itself.
        notes.append("This pull request edits the config file. The check used the version on the base branch.")
    deal = config.parse(text, args.workspace)

    if not args.plan:
        raise ValueError("no plan file was given")
    with open(args.plan, encoding="utf-8") as handle:
        report = evaluate(json.load(handle), deal.expected)
    blocking = report.with_status(*BLOCKING)

    spend = None
    if blocking and args.costs:
        try:
            with open(args.costs, encoding="utf-8") as handle:
                spend = costs.spend_at_risk(json.load(handle), [f.address for f in blocking])
        except (OSError, ValueError) as error:
            print(f"launchproof: no cost estimate: {error}", file=sys.stderr)

    allowed, override_code = None, override.code_for(report, deal.workspace)
    if blocking:
        comments = _optional("Override lookup", lambda: list(github.comments(number))) or []
        allowed = override.find(comments, override_code, filter(config.trusted, deal.approvers))
        if allowed:
            print(f"Override {override_code} by {allowed.person} at {allowed.time}: {json.dumps(allowed.reason)}")

    suggested, dropped = 0, False
    if report.with_status(Status.MISSING) and not allowed:
        diff = _git("diff", "--merge-base", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                    "--src-prefix=a/", "--dst-prefix=b/", "--unified=3", base, head, "--", "*.tf")
        if diff is None:
            print("launchproof: git diff failed, so no suggestion was made", file=sys.stderr)
        else:
            try:
                items = fixes.suggestions(diff, deal.expected, report.with_status(Status.MISSING))
                dropped = any(item.restores for item in items)
                suggested = github.suggest(number, head, items)
            except GitHubError as error:
                print(f"launchproof: could not post the suggestion: {error}", file=sys.stderr)

    found = None
    if args.partner_central == "true":
        found = _optional("Partner Central lookup", lambda: lookup.look_up(deal, lookup.client())) or lookup.UNAVAILABLE
    explanation = None
    if blocking and not allowed and args.explain_model:
        explanation = _optional("AI explanation",
                                lambda: explain.explain(report, deal, args.explain_model, explain.client()))

    print(json.dumps(report.to_dict(), indent=2))
    body = comment.render(report, deal, spend, suggested, tuple(notes), found, explanation, allowed, override_code,
                          os.environ.get("GITHUB_RUN_ID", ""), dropped)
    return body, 1 if blocking and not allowed else 0


def _optional(name: str, call: Callable[[], Any]) -> Any:
    """Extras must never stop the check, so any failure becomes a line in the log."""
    try:
        result = call()
    except Exception as error:
        print(f"launchproof: {name} failed: {type(error).__name__}: {str(error)[:300]}", file=sys.stderr)
        return None
    if result is None:
        print(f"launchproof: {name} gave no usable result", file=sys.stderr)
    return result


def _git(*args: str) -> str | None:
    done = subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace")
    return done.stdout if done.returncode == 0 else None


if __name__ == "__main__":
    sys.exit(main())
