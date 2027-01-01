"""Setup (F2), launch job (F13 to F18), monthly share (F20, F21) and overview (F23). Run by launch/action.yml:

setup     by hand, once per deal: create its revenue ID and write it to the config file
gate      before a deploy applies its plan: stop it if the tag would be lost
evidence  after a deploy, with the customer account's role: read live tags back
request   with the partner account's role: ask the agent to propose Launched
reply     on a pull request comment: approve, reject or correct the proposal,
          or record the month's revenue share
report    on a schedule, in each linked repository: record its deals and failing pull requests
overview  on a schedule, in the partner's own repository: write one page that lists every deal
watch     on a schedule: report stage changes and missing revenue shares
override  on a pull request comment: record an approver's override and repeat the check
record    after each check: add its result to the deal's history
history   by hand: show everything that happened to one deal, from start to finish

Exit codes: 0 done, 1 stopped for a reason a person must look at, 2 could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from . import audit, comment, config, evidence as ev, gate, marketplace, overview, override, watch
from .agent import Agent, AgentError
from .comment import code
from .config import Deal
from .flow import UPLOAD_BUCKET, Flow
from .github import GitHub, GitHubError
from .proposal import MAX_NOTE, MAX_VALUE, _stage, _usage, check_proposal
from .revenue import Stop, open_month, record_share, set_up
from .store import Conflict, Deals, Notes, Store

_SHARE = re.compile(r"/launchproof\s+share\s+([0-9]{1,3}(?:\.[0-9]{1,2})?)\s*%?(?:\s+([0-9]{4}-[0-9]{2}))?(?:\s+(\S+))?")
_COMMAND = re.compile(r"/launchproof\s+(approve|reject|correct)\s+([0-9a-f]{8})(?:\s+(.*))?", re.S)


@dataclass
class Aws:
    """Everything that talks to AWS, so tests can replace it."""
    account_id: Callable[[], str]
    tagging: Callable[[str], Any]
    selling: Callable[[], Any]
    s3: Callable[[], Any]
    agent: Callable[[], Agent]
    revenue: Callable[[], Any]
    marketplace: Optional[Callable[[], Any]] = None


def real_aws() -> Aws:
    import boto3
    from botocore.config import Config
    session = boto3.Session(region_name="us-east-1")
    return Aws(
        account_id=lambda: session.client("sts").get_caller_identity()["Account"],
        tagging=lambda region: session.client("resourcegroupstaggingapi", region_name=region),
        selling=lambda: session.client("partnercentral-selling",
                                       config=Config(retries={"mode": "adaptive", "max_attempts": 8})),
        s3=lambda: session.client("s3", region_name=os.environ.get("LP_BUCKET_REGION") or "us-east-1"),
        agent=lambda: Agent(session.get_credentials().get_frozen_credentials()),
        revenue=lambda: session.client("partnercentral-revenue-measurement"),
        marketplace=marketplace.client)


def main(argv: Optional[list[str]] = None, aws: Optional[Aws] = None,
         now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    parser = argparse.ArgumentParser(prog="launchproof.launch")
    parser.add_argument("command", choices=["setup", "evidence", "request", "reply", "overview", "watch", "override",
                                            "record", "history", "report",
                                            "gate"])
    parser.add_argument("--config", default=".launchproof.toml")
    parser.add_argument("--workspace", default="")
    parser.add_argument("--state", default="", help="output of `terraform show -json` after the apply")
    parser.add_argument("--plan", default="", help="output of `terraform show -json` for the plan, for gate")
    parser.add_argument("--evidence", default="evidence.json")
    parser.add_argument("--state-bucket", default="", help="private S3 bucket for approval records")
    parser.add_argument("--upload-bucket", default="", help="where the agent reads files from")
    parser.add_argument("--output", default="deals.html", help="where overview writes its page")
    args = parser.parse_args(argv)
    try:
        with open(args.config, encoding="utf-8", newline="") as handle:  # setup keeps the line endings
            text = handle.read()
        if args.command == "gate":  # needs no AWS access
            return gate.run(args, text, _github())
        aws = aws or real_aws()
        if args.command == "setup":
            return _setup(args, text, aws)
        if args.command == "evidence":
            return _evidence(args, config.parse(text, args.workspace), aws, now())
        if not args.state_bucket and args.command != "override":
            raise ValueError("--state-bucket is required")
        github = _github()
        if args.command == "request":
            return _request(args, config.parse(text, args.workspace), aws, github, now())
        if args.command == "override":
            return _override(args, text, aws, github)
        if args.command == "record":
            return audit.record(text, aws.s3(), args.state_bucket, github)
        if args.command == "history":
            return audit.show(text, args.workspace, aws.s3(), args.state_bucket, github.repository)
        if args.command == "watch":
            return watch.run(text, aws, github, args.state_bucket, now())
        if args.command == "report":
            names = overview.record(text, Deals(aws.s3(), args.state_bucket), github, now())
            print(f"Recorded {len(names)} workspace(s) for the deals overview.")
            return 0
        if args.command == "overview":
            return overview.run(text, aws.selling(), Deals(aws.s3(), args.state_bucket), github, args.output, now())
        return _reply(args, text, aws, github, now())
    except Exception as error:
        print(f"launchproof: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


def _github() -> GitHub:
    return GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                  os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])


def _setup(args: argparse.Namespace, text: str, aws: Aws) -> int:
    try:
        changed, revenue_id, created = set_up(text, args.workspace, aws.selling(), aws.revenue())
    except (Stop, config.ConfigError) as error:
        print(f"launchproof: {error}", file=sys.stderr)
        return 1
    if changed != text:
        with open(args.config, "w", encoding="utf-8", newline="") as handle:
            handle.write(changed)
    print(f"{'Created' if created else 'Found'} revenue ID {revenue_id}. "
          + ("It is now in the config file." if changed != text else "The config file already has it."))
    if args.state_bucket:  # running setup by hand is the approval, so the log names who ran it
        Store(aws.s3(), args.state_bucket, os.environ["GITHUB_REPOSITORY"], "setup", args.workspace,
              config.opportunities(text)).log(
            "revenue_id_created" if created else "revenue_id_found", os.environ.get("GITHUB_ACTOR", "unknown"),
            revenue_id=revenue_id)
    return 0


# --- After the deploy ---

def _evidence(args: argparse.Namespace, deal: Deal, aws: Aws, now: datetime) -> int:
    with open(args.state, encoding="utf-8") as handle:
        state = json.load(handle)
    built = ev.build(state, deal, os.environ["GITHUB_SHA"], now.isoformat(timespec="seconds"),
                     aws.account_id(), aws.tagging)
    with open(args.evidence, "w", encoding="utf-8") as handle:
        json.dump(built, handle)
    print(ev.as_text(built))
    return 0


def _request(args: argparse.Namespace, deal: Deal, aws: Aws, github: GitHub, now: datetime) -> int:
    with open(args.evidence, encoding="utf-8") as handle:
        evidence = json.load(handle)
    if evidence["commit"] != os.environ["GITHUB_SHA"] or evidence["workspace"] != deal.workspace:
        raise ValueError("the evidence is for a different deploy")
    pull = github.merged_pull(evidence["commit"])
    if pull is None:
        raise ValueError("this commit has no merged pull request, so there is nowhere to ask for approval")
    flow = Flow(args, deal, aws, github, pull, now)
    Deals(aws.s3(), args.state_bucket).save_deploy(github.repository, deal, pull, evidence)
    try:
        if found := ev.problems(evidence):
            raise Stop("The change was deployed, but the live tags are not right: " + "; ".join(found[:20]) + ".")
        opportunity = flow.opportunity()
        notes = Notes(aws.s3(), args.state_bucket, github.repository, deal.workspace)
        if not notes.get("stage"):  # so that the first change after this deploy is reported (F19)
            notes.put("stage", {"opportunity_id": deal.opportunity_id, "stage": _stage(opportunity)})
        if _stage(opportunity) == "Launched":
            print("The opportunity is already Launched, so there is nothing to ask for.")
            return 0
        flow.propose(evidence, opportunity)
        return 0
    except (Stop, AgentError) as error:
        flow.say(f"## ❌ The launch could not be requested\n\n{code(error, MAX_VALUE)}\n\n"
                 "Nothing in Partner Central was approved or changed by LaunchProof.")
        flow.store.log("request_failed", "launchproof", reason=str(error))
        return 1


# --- When someone comments ---

def _reply(args: argparse.Namespace, text: str, aws: Aws, github: GitHub, now: datetime) -> int:
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        event = json.load(handle)
    body, person = event["comment"]["body"] or "", event["comment"]["user"]["login"]
    pull = event["issue"]["number"]
    if event.get("action") != "created" or "pull_request" not in event["issue"] or not body.startswith("/launchproof"):
        return 0
    if re.match(r"/launchproof\s+override\b", body):  # its own workflow handles these
        return 0
    deals = [config.parse(text, name) for name in config.workspaces(text)]
    owners = {d.deal_owner.lower() for d in deals}
    store = Store(aws.s3(), args.state_bucket, github.repository, pull, deals=config.opportunities(text))
    if person.lower() not in owners or not config.trusted(person):  # F16: ignored, but on the record
        store.log("ignored_reply", person, comment=event["comment"].get("id"))
        print(f"{person} is not a deal owner or not on the approvers list, so the comment was ignored.")
        return 0

    if re.match(r"/launchproof\s+share\b", body):
        return _share(args, body, [d for d in deals if d.deal_owner.lower() == person.lower()], aws, github, store,
                      pull, person, now)
    match = _COMMAND.fullmatch(body.strip())
    note = " ".join((match[3] or "").split()) if match else ""
    # "approve" takes no note: "approve CODE but change the date" is not an approval.
    readable = match and len(note) <= MAX_NOTE and (match[1] == "reject" or bool(note) == (match[1] == "correct"))
    if not readable:
        github.comment(pull, f"I couldn't read that. Use one of these, with the code from the request:\n\n{_usage('CODE')}")
        return 0
    decision, wanted = match[1], match[2]

    for deal in deals:
        record, etag = store.load(deal.workspace)
        if record and record["code"] == wanted:
            break
    else:
        github.comment(pull, f"{code(wanted)} is not the latest request, so nothing was changed. "
                             "Use the code from the newest one.")
        return 0
    if person.lower() != deal.deal_owner.lower():
        store.log("ignored_reply", person, workspace=deal.workspace, code=wanted)
        return 0
    if record["status"] != "pending":
        github.comment(pull, f"Request {code(wanted)} was already answered, so nothing was changed.")
        return 0

    flow = Flow(args, deal, aws, github, pull, now)
    try:
        return flow.decide(record, etag, decision, note, person)
    except Conflict:
        github.comment(pull, f"Request {code(wanted)} was answered at the same time by another reply.")
        return 0
    except Exception as error:  # the request is already claimed, so the owner must be told
        try:
            store.log("decision_failed", person, workspace=deal.workspace, code=wanted, decision=decision, reason=str(error))
        except Exception as problem:
            print(f"launchproof: the failure was not logged: {type(problem).__name__}", file=sys.stderr)
        flow.say(f"## ⚠️ Check this deal by hand\n\n{code(error, MAX_VALUE)}\n\n{flow.stage_now()} "
                 f"Request {code(wanted)} can't be used again. Rerun the deploy workflow to make a new one.")
        return 1 if isinstance(error, (Stop, AgentError)) else 2


def _override(args: argparse.Namespace, text: str, aws: Aws, github: GitHub) -> int:
    """Records the override (F12), then repeats the check, which reads the comment and decides."""
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        event = json.load(handle)
    said, pull = event["comment"], event["issue"]["number"]
    body, person = said["body"] or "", said["user"]["login"]
    if (event.get("action") != "created" or "pull_request" not in event["issue"]
            or not re.match(r"/launchproof\s+override\b", body)):
        return 0
    store = Store(aws.s3(), args.state_bucket, github.repository, pull, deals=config.opportunities(text)) if args.state_bucket else None
    deals = [config.parse(text, name) for name in config.workspaces(text)]
    mine = [d for d in deals if config.trusted(person) and person.lower() in {a.lower() for a in d.approvers}]
    if not mine:
        if store:
            store.log("ignored_override", person, comment=said.get("id"))
        print(f"{person} is not an override approver, so the comment was ignored.")
        return 0
    given = override.parse(body)
    if not given:
        github.comment(pull, "I couldn't read that. Use the code from the failed check, and give a reason of "
                             f"{override.MIN_REASON} to {override.MAX_REASON} characters:\n\n"
                             "```\n/launchproof override CODE why this is acceptable\n```")
        return 0
    wanted, reason = given
    bodies = list(github.bot_comments(pull))
    for deal in mine:  # a stopped deploy: the merged pull request has no check to repeat
        if any(b.startswith(gate.marker(deal.workspace, wanted)) for b in bodies):
            if store:
                store.log("override", person, code=wanted, workspace=deal.workspace, reason=reason,
                          commented_at=said["created_at"])
            github.comment(pull, f"## 📝 Override recorded\n\n{code(person)}: {code(reason, MAX_NOTE)}\n\n"
                                 "Rerun the deploy job to deploy. Keep the override comment as it is.")
            return 0
    for deal in mine:
        found = [m for b in bodies if b.startswith(comment.marker(deal.workspace)) and (m := override.read_marker(b))]
        if found and found[0][0] == wanted:
            break
    else:
        github.comment(pull, f"{code(wanted)} doesn't match a failed check that you can override, so nothing was changed. "
                             "Use the code from the latest result.")
        return 0
    if store:
        store.log("override", person, code=wanted, workspace=deal.workspace, reason=reason, commented_at=said["created_at"])
    print(f"Override {wanted} for {deal.workspace} by {person} at {said['created_at']}: {json.dumps(reason)}")
    record = (f"## 📝 Override recorded\n\n| Person | Time | Reason |\n|---|---|---|\n"
              f"| {code(person)} | {code(said['created_at'])} | {code(reason, MAX_NOTE)} |\n\n")
    try:
        github.rerun(pull, found[0][1])
    except GitHubError as error:
        github.comment(pull, record + f"The check could not be repeated ({code(error)}). Rerun the LaunchProof check by hand.")
        return 1
    github.comment(pull, record + "The check is running again and will take this into account. "
                                  "Keep the override comment as it is: editing or deleting it cancels the override.")
    return 0


def _share(args: argparse.Namespace, body: str, deals: list[Deal], aws: Aws, github: GitHub, store: Store,
           pull: int, person: str, now: datetime) -> int:
    """The owner's comment is the approval: it names the exact percentage (F20)."""
    match = _SHARE.fullmatch(body.strip())
    if not match:
        github.comment(pull, "I couldn't read that. For example, to give this deal 100% of this month:\n\n"
                             "```\n/launchproof share 100\n```\n\nYou can add a month and a workspace: "
                             "`/launchproof share 40 2026-12 default`")
        return 0
    if match[3]:
        deals = [d for d in deals if d.workspace == match[3]]
    elif len(deals) > 1:  # prefer the deal that was launched on this pull request
        deals = [d for d in deals if store.load(d.workspace)[0]] or deals
    if len(deals) != 1:
        github.comment(pull, "I can't tell which deal you mean. Add its workspace and month, for example: "
                             "`/launchproof share 40 2026-12 default`")
        return 0
    flow, percent = Flow(args, deals[0], aws, github, pull, now), Decimal(match[1])
    deal, details = flow.deal, {"workspace": deals[0].workspace, "percent": match[1], "revenue_id": deals[0].revenue_id}
    try:
        month = open_month(match[2], now.astimezone(timezone.utc).date())
        details["month"] = f"{month:%Y-%m}"
        stage = _stage(flow.opportunity())
        if stage != "Launched":
            raise Stop(f"AWS links revenue only to a Launched deal, and {deal.opportunity_id} is {stage}.")
        store.log("share_requested", person, **details)
        share = record_share(aws.revenue(), deal.revenue_id, deal.opportunity_id, deal.customer_account_id, month, percent)
    except Exception as error:
        store.log("share_failed", person, **details, reason=str(error))
        github.comment(pull, f"## ❌ The revenue share was not confirmed\n\n{code(error, MAX_VALUE)}")
        if isinstance(error, Stop):
            return 1
        raise
    store.log("share_recorded", person, **details, action=share.action, total=str(share.total))
    title = "was already recorded" if share.action == "unchanged" else f"{share.action}"
    github.comment(pull, "\n".join([
        f"## ✅ Revenue share {title}", "", "Read back from Partner Central:", "",
        "| Deal | Customer account | Month | Share | Month's total |", "|---|---|---|---|---|",
        f"| {code(deal.opportunity_id)} | {code(deal.customer_account_id)} | {share.month:%Y-%m} | {share.percent}% "
        f"| {share.total}% |", "",
        f"Revenue ID {code(deal.revenue_id)}. {100 - share.total}% of this month is left. "
        "AWS needs a share for every month, so send this command again next month."]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
