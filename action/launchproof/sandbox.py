"""Runs checks T1 and T2 against the real Partner Central sandbox.

check  read only: can this role reach deals, revenue IDs and the agent?
test   creates one invented deal, then
       T1: does the agent ask for approval, and does the deal then move to Launched?
       T2: can a revenue ID be made without a Marketplace listing and linked to that deal?

Every call uses the Sandbox catalog. Only deals this file created are ever changed.
Exit codes: 0 all passed, 1 something failed or is still open, 2 could not run.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from .agent import Agent, AgentError
from .config import ConfigError, Deal
from .flow import ask_for_launch
from .proposal import _flatten, _show, _stage, check_proposal, launch_message, other_changes
from .lookup import look_up
from .revenue import Stop, open_month, record_share, set_up
from .rules import ExpectedTag

TITLE = "LaunchProof sandbox test"
CUSTOMER_ACCOUNT = "111122223333"  # the example account ID from AWS's documentation
STAGES = ["Prospect", "Qualified", "Technical Validation", "Business Validation", "Committed"]
CATALOG = "Sandbox"  # this script makes deals, so it never uses the real catalog


class Report:
    """Prints each result, and adds it to the run's summary page on GitHub."""

    def __init__(self) -> None:
        self.failed = False

    def _write(self, text: str) -> None:
        # Hide real account IDs: these logs may become public with the repository.
        text = re.sub(r"(?<![0-9A-Za-z])\d{12}(?!\d)", lambda m: m[0] if m[0] == CUSTOMER_ACCOUNT else "[account]", text)
        text = "".join(c for c in text if c == "\n" or c.isprintable())
        # The leading space stops a line from being read as a GitHub workflow command.
        print("\n".join(" " + line for line in text.split("\n")), flush=True)
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text + "\n\n")

    def head(self, text: str) -> None:
        self._write(f"## {text}")

    def ok(self, text: str) -> None:
        self._write(f"✅ {text}")

    def open(self, text: str) -> None:
        self.failed = True
        self._write(f"⏸️ {text}")

    def bad(self, text: str) -> None:
        self.failed = True
        self._write(f"❌ {text}")

    def detail(self, text: str) -> None:
        self._write("\n".join("    " + line for line in text[:4000].split("\n")))


class Sandbox:
    def __init__(self, selling: Any, revenue: Any, agent: Agent, report: Report, today: date,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.selling, self.revenue, self.agent = selling, revenue, agent
        self.report, self.today, self.sleep = report, today, sleep

    def attempt(self, name: str, action: Callable[[], Any]) -> Any:
        """Runs one step. A failure is reported in AWS's own words and returns None."""
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            result = action()
        except (ClientError, BotoCoreError, AgentError, ConfigError, Stop) as error:
            self.report.bad(f"{name}: failed")
            self.report.detail(_explain(error))
            return None
        self.report.ok(name)
        return result if result is not None else True

    # --- check ---

    def check(self, opportunity_id: str = "") -> None:
        self.report.head("Access check (nothing is changed)")
        self.attempt("Read sandbox deals", lambda: self.selling.list_opportunities(Catalog=CATALOG, MaxResults=1))
        self.attempt("Read sandbox revenue IDs",
                     lambda: self.revenue.list_revenue_attributions(Catalog=CATALOG, MaxResults=1))
        if opportunity_id:
            deal = Deal("", opportunity_id, "", CUSTOMER_ACCOUNT, "", "", ExpectedTag("aws-apn-id", "unused"))
            found = self.attempt(f"Look up deal {opportunity_id} as the pull request check does",
                                 lambda: look_up(deal, self.selling))
            if found:
                self.report.detail(f"Account ID: {found.problem or 'matches'}")
                self.report.detail("Expected AWS spend: "
                                   + (f"{found.monthly:,.2f} {found.currency} a month" if found.monthly else "not available"))
        reply = self.attempt("Talk to the Partner Central agent", lambda: self.agent.ask(
            "This is a connection test. How many open opportunities do I have? Do not change anything."))
        if reply:
            self.report.detail(f"The agent said: {reply.text or '(nothing)'}")
            self.report.detail(f"Reply layout: {reply.layout}")

    # --- test ---

    def test(self, opportunity_id: str, approved_by: Optional[str]) -> None:
        self.report.head("Test deal")
        if opportunity_id:
            deal = self.attempt(f"Reuse deal {opportunity_id}", lambda: self._reuse(opportunity_id))
        else:
            deal = opportunity_id = self.attempt("Create an invented deal", self._create)
        if not deal or not self._prepare(opportunity_id):
            self.report.bad("T1 and T2 did not run, because there is no deal to test with")
            return
        self.report.head("T1: launch after approval")
        self._launch(opportunity_id, approved_by)
        self.report.head("T2: revenue ID linked to the deal")
        self._link(opportunity_id)

    # --- deal ---

    def deal(self, opportunity_id: str, account: str) -> None:
        """Makes an invented deal that is ready to launch, for the full test on a pull request."""
        self.report.head("Invented deal for the launch test")
        if opportunity_id:
            deal = self.attempt(f"Reuse deal {opportunity_id}", lambda: self._reuse(opportunity_id))
        else:
            deal = opportunity_id = self.attempt("Create an invented deal", lambda: self._create(account))
        if deal and self.attempt("Give it its own invented customer", lambda: self._own_customer(opportunity_id)) \
                and self._prepare(opportunity_id):
            self.report.ok(f"{opportunity_id} is at Committed and ready to launch")

    def _get(self, opportunity_id: str) -> dict[str, Any]:
        return self.selling.get_opportunity(Catalog=CATALOG, Identifier=opportunity_id)

    def _reuse(self, opportunity_id: str) -> dict[str, Any]:
        found = self._get(opportunity_id)
        if not str((found.get("Project") or {}).get("Title", "")).startswith(TITLE):
            raise Stop(f"{opportunity_id} was not created by this test, so it will not be changed.")
        return found

    def _create(self, account: str = CUSTOMER_ACCOUNT) -> str:
        found = self.selling.create_opportunity(**deal_fields(self.today, account), Catalog=CATALOG, ClientToken=str(uuid.uuid4()))
        self.report.detail(f"Deal ID: {found['Id']}")
        return found["Id"]

    def _prepare(self, opportunity_id: str) -> bool:
        """Submits the deal, plays AWS's part by approving it, then moves it to Committed.

        Skips whatever an earlier run already did.
        """
        found = self.attempt("Read the deal", lambda: self._get(opportunity_id))
        if found is None:
            return False
        review, stage = (found.get("LifeCycle") or {}).get("ReviewStatus"), _stage(found)
        steps: list[tuple[str, Callable[[], Any]]] = []
        if not (found.get("RelatedEntityIdentifiers") or {}).get("Solutions"):
            steps.append(("Attach a solution", lambda: self._attach_solution(opportunity_id)))
        if review == "Pending Submission":
            steps.append(("Submit the deal to AWS", lambda: self._submit(opportunity_id)))
        if review != "Approved":
            steps.append(("Simulate AWS approving the deal",
                          lambda: self._update(opportunity_id, ReviewStatus="Approved")))
        if stage in STAGES:
            steps += [(f"Move the deal to {later}", lambda later=later: self._update(opportunity_id, Stage=later))
                      for later in STAGES[STAGES.index(stage) + 1:]]
        return all(self.attempt(name, action) is not None for name, action in steps)

    def _own_customer(self, opportunity_id: str) -> str:
        """AWS refuses to submit a deal that looks like an earlier one, so the names carry the deal's ID."""
        found, name = self._get(opportunity_id), f"Example Launch Customer {opportunity_id}"
        waiting = (found.get("LifeCycle") or {}).get("ReviewStatus") == "Pending Submission"
        if waiting and found["Customer"]["Account"].get("CompanyName") != name:
            self._update(opportunity_id, {"Title": f"{TITLE} {opportunity_id}"},
                         {"CompanyName": name, "WebsiteUrl": f"https://{opportunity_id.lower()}.example.com"})
        return name

    def _submit(self, opportunity_id: str) -> None:
        # SubmitOpportunity alone is refused until the deal has an engagement. This task creates one, then submits.
        task = self.selling.start_engagement_from_opportunity_task(
            Catalog=CATALOG, ClientToken=str(uuid.uuid4()), Identifier=opportunity_id,
            AwsSubmission={"InvolvementType": "Co-Sell", "Visibility": "Full"})
        for _ in range(30):
            if task.get("TaskStatus") == "COMPLETE":
                return
            if task.get("TaskStatus") == "FAILED":
                raise Stop(f"{task.get('ReasonCode') or 'No reason given'}: {task.get('Message') or 'no message'}")
            self.sleep(5)
            found = self.selling.list_engagement_from_opportunity_tasks(
                Catalog=CATALOG, TaskIdentifier=[task["TaskId"]]).get("TaskSummaries") or []
            task = {**task, **(found[0] if found else {})}
        raise Stop("AWS was still submitting the deal after two and a half minutes.")

    def _attach_solution(self, opportunity_id: str) -> None:
        # AWS's docs suggest S-1234567 for sandbox tests, but the sandbox refuses it.
        active = self.selling.list_solutions(Catalog=CATALOG, Status=["Active"], MaxResults=1)["SolutionSummaries"]
        solution = active[0]["Id"] if active else "Other"
        self.report.detail(f"Solution: {solution}")
        if not active:
            self._update(opportunity_id, {"OtherSolutionDescription": "Invented solution for a sandbox test"})
        self.selling.associate_opportunity(
            Catalog=CATALOG, OpportunityIdentifier=opportunity_id, RelatedEntityType="Solutions",
            RelatedEntityIdentifier=solution)

    def _update(self, opportunity_id: str, project: Optional[dict[str, str]] = None,
                customer: Optional[dict[str, str]] = None, /, **life_cycle: str) -> None:
        # AWS clears any field an update leaves out, so send back everything it gave us.
        from botocore.exceptions import ClientError
        allowed = self.selling.meta.service_model.operation_model("UpdateOpportunity").input_shape.members
        for attempt in range(6):  # a new deal can take a moment to accept changes
            found = self._get(opportunity_id)
            body = {k: v for k, v in found.items() if k in allowed and k != "Catalog"}
            body["LifeCycle"] = {**(found.get("LifeCycle") or {}), **life_cycle}
            if project:
                body["Project"] = {**(found.get("Project") or {}), **project}
            if customer:
                old = found.get("Customer") or {}
                body["Customer"] = {**old, "Account": {**(old.get("Account") or {}), **customer}}
            try:
                self.selling.update_opportunity(**body, Catalog=CATALOG, Identifier=opportunity_id)
                break
            except ClientError as error:
                if attempt == 5 or error.response["Error"]["Code"] != "ConflictException":
                    raise
                self.sleep(5)
        now = self._get(opportunity_id).get("LifeCycle") or {}
        for name, wanted in life_cycle.items():
            if now.get(name) != wanted:
                raise Stop(f"AWS accepted the update, but {name} is {now.get(name)}, not {wanted}.")

    def _launch(self, opportunity_id: str, approved_by: Optional[str]) -> None:
        stage = self.attempt("Read the deal's stage", lambda: _stage(self._get(opportunity_id)))
        if stage is None:
            return
        if stage == "Launched":
            self.report.ok("The deal is already Launched, so there is nothing to approve")
            return
        evidence = f"Invented test evidence, {self.today}: 3 of 3 resources carry the tag aws-apn-id."
        asked = self.attempt("Ask the agent to propose Launched",
                             lambda: ask_for_launch(self.agent, launch_message(opportunity_id, evidence)))
        if not asked:
            return
        reply, concerns = asked
        if concerns:
            self.report.detail(f"The agent first raised: {concerns}")
        self.report.detail(f"The agent said: {reply.text or '(nothing)'}")
        before = self.attempt("Read the deal before the change", lambda: self._get(opportunity_id))
        if before is None:
            return
        if not reply.approvals:
            self.report.detail(f"No structured approval request. Reply layout: {reply.layout}")
            if not approved_by:
                self.report.open("T1: the agent asked in plain text, not with a structured request. " + self._how_to(opportunity_id))
                return
            answer = (f"Yes, approved: change only the stage of opportunity {opportunity_id} from {stage} to Launched. "
                      "This approval covers no other change.")
            session = reply.session_id
            reply = self.attempt(f"Answer yes to that one change, on behalf of {approved_by}",
                                 lambda: self.agent.confirm(session, answer, approved_by))
            if not reply:
                return self._result(opportunity_id, before)
            self.report.detail(f"The agent said: {reply.text or '(nothing)'}")
        if reply.approvals:
            self.report.detail(f"Structured approval request. Reply layout: {reply.layout}")
            for proposal in reply.approvals:
                self.report.detail("The agent proposed: " + _show(proposal))
            if len(reply.approvals) != 1:
                self.report.bad(f"T1: the agent asked for {len(reply.approvals)} approvals, not 1")
                return
            proposal, session = reply.approvals[0], reply.session_id
            if not self.attempt("The proposal launches exactly this deal", lambda: check_proposal(proposal, opportunity_id)):
                return
            extra = other_changes(check_proposal(proposal, opportunity_id), before)
            if extra:
                self.report.bad("T1: the proposal would change more than the stage, so it was not approved")
                self.report.detail("\n".join(extra))
                return
            if not approved_by:
                self.report.open("T1: waiting for your approval. " + self._how_to(opportunity_id))
                return
            reply = self.attempt(f"Approve, on behalf of {approved_by}", lambda: self.agent.approve(
                {"status": "approved", "decided_by": approved_by, "tool_use_id": proposal["toolUseId"],
                 "session_id": session}))
            if reply:
                self.report.detail(f"The agent said: {reply.text or '(nothing)'}")
                for proposal in reply.approvals:
                    self.report.detail("The agent proposed another change, which was not approved: " + _show(proposal))
        self._result(opportunity_id, before)

    def _how_to(self, opportunity_id: str) -> str:
        return f"To finish, run this again with deal {opportunity_id} and the approval box ticked"

    def _result(self, opportunity_id: str, before: dict[str, Any]) -> None:
        """Believes Partner Central, not the agent, about what changed."""
        after = self.attempt("Read the deal again", lambda: self._get(opportunity_id))
        if after is None:
            return
        old, new = dict(_flatten(before)), dict(_flatten(after))
        changed = [f"{name}: {_show(old.get(name))} -> {_show(new.get(name))}"
                   for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)]
        self.report.detail("Fields that changed in Partner Central:\n" + ("\n".join(changed) or "none"))
        if _stage(after) == "Launched":
            self.report.ok("T1 passed: the deal is Launched")
        else:
            self.report.bad(f"T1 failed: the deal's stage is {_stage(after)}")

    def _link(self, opportunity_id: str) -> None:
        """Runs the product's own setup and share code on the invented deal."""
        text = (f'# Invented\n[workspaces.default]\nopportunity_id = "{opportunity_id}"\n'
                f'customer_account_id = "{CUSTOMER_ACCOUNT}"\ndeal_owner = "octocat"\n')
        first = self.attempt("Setup makes a revenue ID with no Marketplace product",
                             lambda: set_up(text, "default", self.selling, self.revenue))
        if not first:
            return
        self.report.detail(f"Revenue ID: {first[1]} ({'created now' if first[2] else 'from an earlier run'})")
        again = self.attempt("Run setup again without the ID in the config file",
                             lambda: set_up(text, "default", self.selling, self.revenue))
        if not again:
            return
        if again[1:] != (first[1], False):
            self.report.bad(f"The second setup gave {again[1]}, so there may be two IDs")
            return
        self.report.ok("The second setup found the same ID and created nothing")
        stage = self.attempt("Read the deal's stage", lambda: _stage(self._get(opportunity_id)))
        if stage != "Launched":  # AWS refuses a share for any other stage
            self.report.open(f"T2: the revenue ID exists, but AWS links it only to a Launched deal, and this one is {stage}")
            return
        month = open_month(None, self.today)
        for percent in ("60", "100"):  # the second one changes the first
            share = self.attempt(f"Record a {percent}% share for {month:%Y-%m} and read it back", lambda: record_share(
                self.revenue, first[1], opportunity_id, CUSTOMER_ACCOUNT, month, Decimal(percent), self.sleep))
            if not share:
                return
            self.report.detail(f"{share.action}: this deal {share.percent}%, month total {share.total}%")
        self.report.ok("T2 passed: the revenue ID is linked to the Launched deal")


def deal_fields(today: date, account: str = CUSTOMER_ACCOUNT) -> dict[str, Any]:
    """An invented deal with every field AWS wants before a submission."""
    return {
        "Origin": "Partner Referral", "OpportunityType": "Net New Business", "NationalSecurity": "No",
        "PrimaryNeedsFromAws": ["Co-Sell - Deal Support"],
        "Customer": {
            "Account": {"CompanyName": "Example Test Company", "Industry": "Computers and Electronics",
                        "WebsiteUrl": "https://example.com", "AwsAccountId": account,
                        "Address": {"City": "Seattle", "StateOrRegion": "Washington", "PostalCode": "98101",
                                    "CountryCode": "US", "StreetAddress": "100 Example Street"}},
            "Contacts": [{"FirstName": "Test", "LastName": "Person", "Email": "test.person@example.com",
                          "BusinessTitle": "Engineer", "Phone": "+12065550100"}]},
        "Project": {
            "Title": f"{TITLE} {today}", "DeliveryModels": ["Professional Services"],
            "CustomerUseCase": "Containers & Serverless",
            "CustomerBusinessProblem": "Invented deal used to test an integration in the Partner Central sandbox. "
                                       "There is no real customer.",
            "SalesActivities": ["Initialized discussions with customer", "Customer has shown interest in solution"],
            "ExpectedCustomerSpend": [{"Amount": "1000.00", "CurrencyCode": "USD", "Frequency": "Monthly",
                                       "TargetCompany": "AWS"}]},
        "Marketing": {"Source": "None"},
        "LifeCycle": {"Stage": "Prospect", "TargetCloseDate": str(today + timedelta(days=30)),
                      "NextSteps": "Run the sandbox test"},
    }


def _explain(error: Exception) -> str:
    text = str(error)
    response = getattr(error, "response", None) or {}
    details = [str(response[k]) for k in ("Reason", "ErrorList") if response.get(k)]
    return "\n".join([text, *details])


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="launchproof.sandbox")
    parser.add_argument("command", choices=["check", "test", "deal"])
    parser.add_argument("--opportunity", default="", help="reuse a deal from an earlier run")
    parser.add_argument("--approve", choices=["true", "false"], default="false",
                        help="approve the launch if the agent proposes exactly that")
    parser.add_argument("--role", default="", help="deploy role ARN; its account becomes the new deal's customer account")
    args = parser.parse_args(argv)
    if args.opportunity and not re.fullmatch(r"O[0-9]{1,19}", args.opportunity):
        print("launchproof: the deal ID must look like O1234567", file=sys.stderr)
        return 2
    account = re.fullmatch(r"arn:aws:iam::([0-9]{12}):role/.+", args.role)
    if args.command == "deal" and not account:
        print("launchproof: LAUNCHPROOF_DEPLOY_ROLE_ARN is missing or isn't a role ARN", file=sys.stderr)
        return 2
    person = os.environ.get("GITHUB_ACTOR", "")
    if args.approve == "true" and not person:
        print("launchproof: no person to record as the approver", file=sys.stderr)
        return 2
    report = Report()
    os.environ["LP_CATALOG"] = "sandbox"
    try:
        import boto3
        session = boto3.Session(region_name="us-east-1")
        sandbox = Sandbox(session.client("partnercentral-selling"), session.client("partnercentral-revenue-measurement"),
                          Agent(session.get_credentials().get_frozen_credentials()), report,
                          datetime.now(timezone.utc).date())
        if args.command == "check":
            sandbox.check(args.opportunity)
        elif args.command == "deal":
            sandbox.deal(args.opportunity, account[1])
        else:
            sandbox.test(args.opportunity, person if args.approve == "true" else None)
    except Exception as error:
        report.bad(f"The test stopped unexpectedly: {type(error).__name__}")
        report.detail(_explain(error))
        return 2
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
