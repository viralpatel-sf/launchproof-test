"""The T1 and T2 sandbox test, run against a simulated Partner Central."""
import json
import re
import threading
from datetime import date
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from fake_revenue import Revenue
from launchproof import sandbox
from launchproof.agent import Agent
from test_launch import CREDS, OPP, World, checked

ROOT = Path(__file__).parent.parent
RA = "ra-abc123def4567"
boto3.setup_default_session()  # made now, before the tests replace boto3.Session


class Aws(World):
    """A stateful sandbox. Deals follow AWS's documented rules."""

    def __init__(self):
        super().__init__()
        self.deal, self.calls, self.deny, self.conflicts = None, [], {}, 0
        self.submission, self.solutions, self.revenue = {"TaskStatus": "COMPLETE"}, ["S-0000001"], Revenue(lambda: self.stage)

    def client(self, service):
        made = boto3.client(service, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        made._make_api_call = lambda operation, params: self.call(service, operation, params)
        return made

    @property
    def stage(self):
        return self.deal["LifeCycle"]["Stage"] if self.deal else "none"

    @stage.setter
    def stage(self, value):
        if getattr(self, "deal", None):
            self.deal["LifeCycle"]["Stage"] = value

    def call(self, service, operation, p):
        checked(service, operation, p)
        assert p["Catalog"] == "Sandbox"
        self.calls.append(operation)
        if operation in self.deny:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": self.deny[operation]}}, operation)
        return getattr(self, "do_" + operation)(p)

    def do_ListOpportunities(self, p): return {"OpportunitySummaries": []}

    def do_CreateOpportunity(self, p):
        self.deal = {k: v for k, v in p.items() if k not in ("ClientToken", "Origin")}
        self.deal |= {"Id": OPP, "Arn": "arn", "LastModifiedDate": "2026-12-28T00:00:00Z", "CreatedDate": "2026-12-28"}
        self.deal["LifeCycle"] = {**p["LifeCycle"], "ReviewStatus": "Pending Submission"}
        return {"Id": OPP}

    def do_ListSolutions(self, p):
        assert p["Status"] == ["Active"]
        return {"SolutionSummaries": [{"Id": i} for i in self.solutions]}

    def do_AssociateOpportunity(self, p):
        wanted = p["RelatedEntityIdentifier"]
        if wanted not in self.solutions and not (wanted == "Other" and self.deal["Project"].get("OtherSolutionDescription")):
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "not Valid"}}, "AssociateOpportunity")
        self.deal["RelatedEntityIdentifiers"] = {"Solutions": [wanted]}
        return {}

    def do_ListEngagementFromOpportunityTasks(self, p):
        assert p["TaskIdentifier"] == ["task-1"]
        if self.submission["TaskStatus"] == "COMPLETE":
            self.deal["LifeCycle"]["ReviewStatus"] = "Submitted"
        return {"TaskSummaries": [self.submission]}

    def do_StartEngagementFromOpportunityTask(self, p):
        assert self.deal["RelatedEntityIdentifiers"]["Solutions"] and self.deal["LifeCycle"]["ReviewStatus"] == "Pending Submission"
        return {"TaskId": "task-1", "TaskStatus": "IN_PROGRESS"}

    def do_GetOpportunity(self, p):
        assert p["Identifier"] == OPP
        return json.loads(json.dumps(self.deal))

    def do_UpdateOpportunity(self, p):
        if self.conflicts:
            self.conflicts -= 1
            raise ClientError({"Error": {"Code": "ConflictException", "Message": "busy"}}, "UpdateOpportunity")
        if self.deal["LifeCycle"]["ReviewStatus"] == "Pending Submission":  # names may change until it is submitted
            assert p["Customer"]["Account"].keys() == self.deal["Customer"]["Account"].keys()
            self.deal["Customer"] = p["Customer"]
        else:
            assert p["Customer"] == self.deal["Customer"] and p["Project"].items() >= self.deal["Project"].items()  # nothing wiped
        self.deal["Project"] = p["Project"]
        self.deal["LifeCycle"] = p["LifeCycle"]
        return {}

    def __getattr__(self, name):  # revenue calls go to the shared fake
        if name.startswith("do_") and "Revenue" in name:
            return getattr(self.revenue, name[3:])
        raise AttributeError(name)


@pytest.fixture
def aws(monkeypatch, tmp_path):
    world = Aws()
    threading.Thread(target=world.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    session = type("S", (), {"client": lambda self, name: world.client(name),
                             "get_credentials": lambda self: type("C", (), {"get_frozen_credentials": lambda s: CREDS})()})
    monkeypatch.setattr(boto3, "Session", lambda **k: session())
    monkeypatch.setattr(sandbox, "Agent", lambda c: Agent(c, world.url + "/mcp", lambda s: None))
    monkeypatch.setattr(sandbox.Sandbox.__init__, "__defaults__", (lambda s: None,))
    monkeypatch.setenv("GITHUB_ACTOR", "octocat")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    world.summary = tmp_path / "summary.md"
    yield world
    world.shutdown()
    world.server_close()


def decisions(aws):
    return [m["content"][0]["decision"] for m in aws.sent if m["content"][0]["type"] != "text"]


def test_check_changes_nothing(aws):
    assert sandbox.main(["check"]) == 0
    assert aws.calls == ["ListOpportunities", "ListRevenueAttributions"]
    assert decisions(aws) == []


def test_check_reports_every_problem_not_just_the_first(aws):
    aws.deny = {"ListOpportunities": "no deals for you"}
    aws.errors = [{"code": -31004, "message": "needs partnercentral:UseSession"}]
    assert sandbox.main(["check"]) == 1
    text = aws.summary.read_text()
    assert "no deals for you" in text and "UseSession" in text and "✅ Read sandbox revenue IDs" in text


def test_approved_run_passes_both(aws):
    assert sandbox.main(["test", "--approve", "true"]) == 0
    text = aws.summary.read_text()
    assert "T1 passed" in text and "T2 passed" in text
    assert aws.stage == "Launched" and decisions(aws) == ["approve"]
    (share,) = aws.revenue.shares
    assert share["RevenueSharePercent"] == "100" and share["EffectiveFrom"].endswith("-01")


def test_without_approval_the_deal_is_not_launched(aws):
    assert sandbox.main(["test"]) == 1
    text = aws.summary.read_text()
    assert aws.stage == "Committed" and decisions(aws) == []
    assert "waiting for your approval" in text and "only to a Launched deal" in text and "passed" not in text


def test_second_run_reuses_the_deal(aws):
    sandbox.main(["test"])
    assert sandbox.main(["test", "--opportunity", OPP, "--approve", "true"]) == 0
    assert aws.calls.count("CreateOpportunity") == 1 and aws.calls.count("CreateRevenueAttribution") == 1


def test_never_touches_a_deal_it_did_not_create(aws):
    sandbox.main(["test"])
    aws.deal["Project"]["Title"] = "Real work"
    aws.calls, aws.sent = [], []
    assert sandbox.main(["test", "--opportunity", OPP, "--approve", "true"]) == 1
    assert aws.calls == ["GetOpportunity"] and aws.sent == []


@pytest.mark.parametrize("change", [
    {"opportunityId": "O999", "stage": "Launched"},
    {"opportunityId": OPP, "stage": "Closed Lost"},
    {"opportunityId": OPP},
])
def test_a_wrong_proposal_is_never_approved(aws, change):
    aws.change = change
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert decisions(aws) == [] and aws.stage == "Committed"


def test_agent_that_does_not_ask_fails_t1(aws):
    aws.on_ask = lambda: {"content": [{"type": "text", "text": "Which deal?"}], "status": "complete", "sessionId": "s"}
    assert sandbox.main(["test", "--approve", "true"]) == 1
    text = aws.summary.read_text()
    assert "T1 failed" in text and "Which deal?" in text and aws.stage == "Committed"


def test_agent_saying_done_is_not_proof(aws):
    aws.on_approve = lambda: None
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert "T1 failed: the deal's stage is Committed" in aws.summary.read_text()


def test_setup_stops_at_the_first_failed_step(aws):
    aws.deny = {"StartEngagementFromOpportunityTask": "missing a permission"}
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert "UpdateOpportunity" not in aws.calls and aws.sent == []
    assert "T1 and T2 did not run" in aws.summary.read_text()


def test_update_retries_a_conflict(aws):
    aws.conflicts = 2
    assert sandbox.main(["test", "--approve", "true"]) == 0


def test_update_gives_up_on_a_lasting_conflict(aws):
    aws.conflicts = 99
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert "busy" in aws.summary.read_text()


def test_t2_makes_a_revenue_id_even_when_t1_fails(aws):
    aws.change = {"opportunityId": OPP}
    sandbox.main(["test", "--approve", "true"])
    assert "this one is Committed" in aws.summary.read_text() and aws.revenue.ids and not aws.revenue.shares


def test_failed_share_is_reported(aws):
    aws.revenue.on_task = lambda task: {**task, "ErrorDetailList": [{"ErrorCode": "INVALID_VALUE", "ErrorMessage": "bad account"}]}
    assert sandbox.main(["test", "--approve", "true"]) == 1
    text = aws.summary.read_text()
    assert "INVALID_VALUE: bad account" in text and "T2 passed" not in text


def test_missing_link_fails_t2(aws):
    aws.revenue.on_task = lambda task: aws.revenue.shares.clear() or task
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert "doesn't read back" in aws.summary.read_text()


def test_real_account_ids_are_hidden(aws, capsys):
    aws.deny = {"ListOpportunities": "arn:aws:sts::999988887777:assumed-role/x\n::error::boo"}
    sandbox.main(["check"])
    out = capsys.readouterr().out + aws.summary.read_text()
    assert "999988887777" not in out and "[account]" in out
    assert not re.search(r"^::", out, re.M)


@pytest.mark.parametrize("bad", ["X1", "O1; rm", "O"])
def test_bad_deal_id_is_refused(aws, bad):
    assert sandbox.main(["test", "--opportunity", bad]) == 2
    assert aws.calls == []


def test_policy_is_sandbox_only_and_covers_every_call(aws):
    sandbox.main(["check"])
    sandbox.main(["test", "--approve", "true"])
    policy = json.loads((ROOT / "aws" / "sandbox-test-policy.json").read_text())["Statement"]
    allowed = {a.split(":")[1] for s in policy for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
    assert set(aws.calls) | {"UseSession"} <= allowed
    assert all(s["Condition"]["StringEquals"] == {"partnercentral:Catalog": "Sandbox"} for s in policy)


def test_trust_policy_allows_only_main_of_the_test_repository():
    condition = json.loads((ROOT / "aws" / "github-trust-policy.json").read_text())["Statement"][0]["Condition"]
    assert condition == {"StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub":
            "repo:himanshuSeaflux@152153808/launchproof-test@1510048765:ref:refs/heads/main"}}


def test_deal_dates_and_share_dates():
    assert sandbox.deal_fields(date(2026, 12, 28))["LifeCycle"]["TargetCloseDate"] == "2027-01-27"


# --- Cases found by breaking the rules on purpose ---

def test_moving_stage_keeps_the_close_date(aws):
    sandbox.main(["test"])
    assert aws.deal["LifeCycle"]["TargetCloseDate"] and aws.deal["LifeCycle"]["ReviewStatus"] == "Approved"


def test_update_that_aws_ignores_is_not_a_pass(aws):
    aws.do_UpdateOpportunity = lambda p: {}
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert "ReviewStatus is Submitted, not Approved" in aws.summary.read_text() and aws.sent == []


def test_no_line_can_be_a_workflow_command(aws, capsys):
    sandbox.Report().ok("fine\n::error::boo")
    assert "\n::" not in capsys.readouterr().out


def test_without_a_solution_it_uses_other(aws):
    aws.solutions = []
    assert sandbox.main(["test", "--approve", "true"]) == 0
    assert aws.deal["RelatedEntityIdentifiers"]["Solutions"] == ["Other"]


@pytest.mark.parametrize("step", ["ListSolutions", "AssociateOpportunity", "StartEngagementFromOpportunityTask", "UpdateOpportunity"])
def test_a_stopped_run_can_be_resumed(aws, step):
    aws.deny = {step: "not yet"}
    assert sandbox.main(["test"]) == 1
    aws.deny, aws.calls = {}, []
    assert sandbox.main(["test", "--opportunity", OPP, "--approve", "true"]) == 0
    assert "CreateOpportunity" not in aws.calls
    assert ("StartEngagementFromOpportunityTask" in aws.calls) == (step != "UpdateOpportunity")


def test_failed_submission_gives_awss_reason(aws):
    aws.submission = {"TaskStatus": "FAILED", "ReasonCode": "EngagementAccessDenied", "Message": "missing a permission"}
    assert sandbox.main(["test"]) == 1
    assert "EngagementAccessDenied: missing a permission" in aws.summary.read_text() and aws.sent == []


def test_submission_that_never_finishes_stops(aws):
    aws.submission = {"TaskStatus": "IN_PROGRESS"}
    assert sandbox.main(["test"]) == 1
    assert "still submitting" in aws.summary.read_text() and aws.sent == []


def hesitant(aws, then=None):
    """The real agent's first answer: a list of concerns and a question, with no proposal."""
    def answer():
        aws.on_ask = then
        return {"content": [{"type": "text", "text": "No Marketplace offer."}], "status": "complete", "sessionId": "s-9"}
    aws.on_ask = answer


def test_agent_with_concerns_gets_one_follow_up(aws):
    hesitant(aws)
    assert sandbox.main(["test"]) == 1
    assert aws.sent[1]["sessionId"] == "s-9" and len(aws.sent) == 2
    text = aws.summary.read_text()
    assert "first raised: No Marketplace offer." in text and "waiting for your approval" in text
    assert decisions(aws) == [] and aws.stage == "Committed"


def plain(aws, on_yes):
    """The real agent: concerns, then a plain-text question, then whatever on_yes does."""
    def say(text, then):
        def answer():
            aws.on_ask = then
            return {"content": [{"type": "text", "text": text}], "status": "complete", "sessionId": "s-9"}
        return answer
    aws.on_ask = say("Some concerns.", say("Do I have your approval?", on_yes))


def test_plain_question_is_not_answered_without_approval(aws):
    plain(aws, None)
    assert sandbox.main(["test"]) == 1
    assert len(aws.sent) == 2 and aws.stage == "Committed"
    assert "asked in plain text" in aws.summary.read_text()


def test_yes_that_changes_the_deal_at_once(aws):
    def write():
        aws.stage = "Launched"
        return {"content": [{"type": "text", "text": "Done."}], "status": "complete", "sessionId": "s-9"}
    plain(aws, write)
    assert sandbox.main(["test", "--approve", "true"]) == 0
    yes = aws.sent[2]
    assert yes["sessionId"] == "s-9" and f"only the stage of opportunity {OPP} from Committed to Launched" in yes["content"][0]["text"]
    assert "LifeCycle.Stage: Committed -> Launched" in aws.summary.read_text()


def test_yes_that_leads_to_a_structured_request(aws):
    aws.wrapped = True
    plain(aws, None)
    assert sandbox.main(["test", "--approve", "true"]) == 0
    assert decisions(aws) == ["approve"] and "T2 passed" in aws.summary.read_text()


def test_yes_does_not_cover_a_different_structured_request(aws):
    aws.change = {"opportunityId": OPP, "stage": "Closed Lost"}
    plain(aws, None)
    assert sandbox.main(["test", "--approve", "true"]) == 1
    assert decisions(aws) == [] and aws.stage == "Committed"


def test_confirm_needs_a_person(aws):
    from launchproof.agent import AgentError
    with pytest.raises(AgentError):
        Agent(CREDS, aws.url + "/mcp").confirm("s", "yes", "")
    assert aws.sent == []


@pytest.mark.parametrize("extra, approved", [
    ({"payload": {"Identifier": OPP, "Catalog": "Sandbox", "LifeCycle": {"Stage": "Launched", "ReviewStatus": "Approved"}}}, True),
    ({"payload": {"Identifier": OPP, "LifeCycle": {"Stage": "Launched", "NextSteps": "Customer signed"}}}, False),
    ({"payload": {"Identifier": OPP, "LifeCycle": {"Stage": "Launched"}, "NationalSecurity": "Yes"}}, False),
])
def test_approval_covers_the_stage_and_nothing_else(aws, extra, approved):
    aws.wrapped, aws.change = True, extra
    assert sandbox.main(["test", "--approve", "true"]) == (0 if approved else 1)
    assert decisions(aws) == (["approve"] if approved else [])


def test_check_can_look_up_one_deal(capsys):
    aws = Aws()
    aws.deal = {"Id": OPP, "Customer": {"Account": {"AwsAccountId": "111122223333"}}, "Project": {
        "ExpectedCustomerSpend": [{"Amount": "1000.00", "CurrencyCode": "USD", "Frequency": "Monthly", "TargetCompany": "AWS"}]}}
    aws.do_GetOpportunity = lambda p: aws.deal
    aws.deny["ListOpportunities"] = "no"  # one failure must not stop the rest

    class Quiet:
        def ask(self, text): raise sandbox.AgentError("off")

    sandbox.Sandbox(aws.client("partnercentral-selling"), aws.client("partnercentral-revenue-measurement"),
                    Quiet(), sandbox.Report(), date(2026, 12, 28)).check(OPP)
    out = capsys.readouterr().out
    assert "Account ID: matches" in out and "1,000.00 USD a month" in out
    assert not [c for c in aws.calls if not c.startswith(("Get", "List"))]


ROLE = "arn:aws:iam::444455556666:role/LaunchProofDeploy"


def test_launch_test_deal_is_ready_but_not_launched(aws, capsys):
    assert sandbox.main(["deal", "--role", ROLE]) == 0
    assert aws.stage == "Committed" and aws.deal["LifeCycle"]["ReviewStatus"] == "Approved"
    assert aws.deal["Customer"]["Account"]["AwsAccountId"] == "444455556666"
    out = capsys.readouterr().out
    assert OPP in out and "444455556666" not in out
    assert not [c for c in aws.calls if "Revenue" in c]
    before = len(aws.calls)
    assert sandbox.main(["deal", "--role", ROLE, "--opportunity", OPP]) == 0  # a second run makes no second deal
    assert "CreateOpportunity" not in aws.calls[before:]


@pytest.mark.parametrize("role", ["", "444455556666", "arn:aws:iam::44:role/x"])
def test_launch_test_deal_needs_the_deploy_account(aws, role):
    assert sandbox.main(["deal", "--role", role]) == 2 and aws.calls == []


def template(name):
    return json.loads((ROOT / "aws" / f"{name}.json").read_text())


def test_templates_give_each_role_one_way_in():
    base = json.loads((ROOT / "aws" / "github-trust-policy.json").read_text())
    subject = next(v for k, v in base["Statement"][0]["Condition"]["StringEquals"].items() if k.endswith(":sub"))
    for name, role, end in (("test-account", "PlanRole", "pull_request"), ("test-account", "DeployRole", "ref:refs/heads/main"),
                            ("partner-account", "ApprovalRole", "ref:refs/heads/main")):
        data = template(name)
        (rule,) = data["Resources"][role]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        given = next(v for k, v in rule["Condition"]["StringEquals"].items() if k.endswith(":sub"))["Fn::Sub"]
        full = given.replace("${Repository}", data["Parameters"]["Repository"]["Default"])
        assert full == subject.replace("ref:refs/heads/main", end)


def test_template_permissions_are_narrow():
    def statements(name, role):
        return template(name)["Resources"][role]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    actions = lambda s: s["Action"] if isinstance(s["Action"], list) else [s["Action"]]  # noqa: E731
    approval = statements("partner-account", "ApprovalRole")
    for s in approval:
        assert "*" not in "".join(actions(s))
        if actions(s)[0].startswith("partnercentral"):
            assert s["Condition"]["StringEquals"] == {"partnercentral:Catalog": {"Ref": "Catalog"}}  # Sandbox by default
    given = {a.split(":")[1] for s in approval for a in actions(s)}
    assert given >= {"GetOpportunity", "UpdateOpportunity", "UseSession", "GetObject", "PutObject", "ListBucket",
                     "CreateRevenueAttribution", "ListRevenueAttributions", "ListRevenueAttributionAllocations", "GetRevenueAttribution",
                     "StartRevenueAttributionAllocationsTask", "GetRevenueAttributionAllocationsTask"}
    assert "ListOpportunities" not in given  # linked repositories can't list every deal
    reader = {a.split(":")[1] for s in statements("partner-account", "OverviewRole") for a in actions(s)}
    assert reader == {"ListOpportunities", "GetOpportunity", "GetObject", "PutObject", "ListBucket"}
    for s in statements("test-account", "PlanRole"):
        assert all(a.split(":")[1].startswith(("Get", "List")) for a in actions(s))


def test_launch_test_deal_does_not_look_like_an_earlier_one(aws):
    assert sandbox.main(["deal", "--role", ROLE]) == 0
    account = aws.deal["Customer"]["Account"]
    assert OPP in account["CompanyName"] and OPP in aws.deal["Project"]["Title"] and OPP.lower() in account["WebsiteUrl"]
    assert account["AwsAccountId"] == "444455556666" and account["Address"]["CountryCode"] == "US"  # the rest is kept
    assert aws.calls.index("UpdateOpportunity") < aws.calls.index("StartEngagementFromOpportunityTask")
