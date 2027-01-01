"""Launch job, end to end: a fake Partner Central agent and GitHub over HTTP,
and fake AWS clients that check every call against AWS's own API models."""
import hashlib
import io
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3
import pytest
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

from fake_revenue import Revenue
from launchproof import agent as agent_module
from launchproof import launch
from launchproof.agent import Agent, AgentError

ROOT = Path(__file__).parent.parent
CONFIG = (ROOT / "examples" / "launchproof.toml").read_text()
KEY, VALUE, OPP, ACCOUNT, SHA = "aws-apn-id", "ra-abc123def4567", "O1234567890", "111122223333", "c" * 40
NOW = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
CREDS = Credentials("AKIDEXAMPLE", "secret-example", "token-example").get_frozen_credentials()


def checked(service, operation, params):
    """Fails if a call has a wrong or missing parameter name or type."""
    model = MODELS.setdefault(service, boto3.client(
        service, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x").meta.service_model)
    validate_parameters(params, model.operation_model(operation).input_shape)


MODELS = {}


class FakeS3:
    def __init__(self):
        self.objects, self.before_put = {}, None

    def get_object(self, **p):
        checked("s3", "GetObject", p)
        if p["Key"] not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body = self.objects[p["Key"]]
        return {"Body": io.BytesIO(body), "ETag": hashlib.md5(body).hexdigest()}

    def put_object(self, **p):
        checked("s3", "PutObject", p)
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook()
        old = self.objects.get(p["Key"])
        if (p.get("IfNoneMatch") and old is not None) or (
                p.get("IfMatch") and (old is None or hashlib.md5(old).hexdigest() != p["IfMatch"])):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[p["Key"]] = p["Body"]
        return {"ETag": hashlib.md5(p["Body"]).hexdigest(), "VersionId": "v1"}

    def list_objects_v2(self, **p):
        checked("s3", "ListObjectsV2", p)
        keys = sorted(k for k in self.objects if k.startswith(p["Prefix"]))
        start = int(p.get("ContinuationToken", 0))
        more = start + 2 < len(keys)  # tiny pages, to exercise paging
        return {"Contents": [{"Key": k} for k in keys[start:start + 2]], "IsTruncated": more,
                **({"NextContinuationToken": str(start + 2)} if more else {})}

    @property
    def log(self):
        return [json.loads(v) for k, v in sorted(self.objects.items()) if "/log/" in k]

    @property
    def record(self):
        return json.loads(next(v for k, v in self.objects.items() if k.endswith("current.json")))


class World(ThreadingHTTPServer):
    """The agent (/mcp) and the GitHub API, sharing one opportunity."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.stage, self.account, self.version = "Committed", ACCOUNT, 1
        self.sent, self.comments, self.pulls = [], [], [{"number": 7, "merged_at": "x"}]
        self.errors, self.sse, self.uses, self.wrapped = [], False, 0, False
        self.change = {"opportunityId": OPP, "stage": "Launched"}
        self.on_ask = self.on_approve = self.on_override = None
        self.url = f"http://127.0.0.1:{self.server_port}"

    def get_opportunity(self, **p):
        checked("partnercentral-selling", "GetOpportunity", p)
        assert p == {"Catalog": "Sandbox", "Identifier": OPP}
        return {"Id": OPP, "LastModifiedDate": NOW + timedelta(seconds=self.version),
                "LifeCycle": {"Stage": self.stage, "TargetCloseDate": "2027-01-31"},
                "Customer": {"Account": {"AwsAccountId": self.account}}}

    def message(self, arguments):
        assert arguments["catalog"] == "Sandbox"
        self.sent.append(arguments)
        block = arguments["content"][0]
        if block["type"] == "text" and block["text"].startswith("Approved."):
            self.stage, self.version = "Launched", self.version + 1
            return {"content": [{"type": "text", "text": "Done."}], "status": "complete",
                    "sessionId": arguments["sessionId"]}
        done = {"content": [{"type": "text", "text": "Done."}], "status": "complete",
                "sessionId": arguments.get("sessionId", "session-1")}
        if block["type"] == "text":
            if self.on_ask:
                return self.on_ask()
            self.uses += 1
            return {**done, "status": "requires_approval", "content": [
                {"type": "text", "text": "I'd like to update it."},
                {"type": "tool_approval_request", "toolUseId": f"tool-{self.uses}",
                 "toolName": "update_opportunity_enhanced", "parameters": self.change}]}
        assert block["toolUseId"] == f"tool-{self.uses}"
        if block["decision"] == "override":
            if self.on_override:
                return self.on_override() or done
            self.uses += 1
            return {**done, "status": "requires_approval", "content": [
                {"type": "tool_approval_request", "toolUseId": f"tool-{self.uses}",
                 "toolName": "update_opportunity_enhanced", "parameters": self.change}]}
        if block["decision"] == "approve":
            if self.on_approve:
                return self.on_approve() or done
            self.stage, self.version = "Launched", self.version + 1
        return done


def nested(block):
    """The real service's block layout, as seen from the sandbox."""
    if block["type"] == "text":
        return {"type": "ASSISTANT_RESPONSE", "content": {"text": block["text"]}, "timestamp": "t"}
    return {"type": "tool_approval_request", "timestamp": "t", "content": {"text": json.dumps({
        "tool_use_id": block["toolUseId"], "tool_name": block["toolName"], "input": block["parameters"],
        "tool_description": "d", "requires_approval": None, "display_tool_activity": None})}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self._send(200, self.server.pulls if "/commits/" in self.path else [])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        world = self.server
        if self.path != "/mcp":
            world.comments.append(body["body"])
            return self._send(201, {})
        assert "partnercentral-agents-mcp/aws4_request" in self.headers["Authorization"]
        assert self.headers["X-Amz-Security-Token"] == "token-example"
        assert "text/event-stream" in self.headers["Accept"]
        if "id" not in body:
            return self._send(202, None)
        if body["method"] == "initialize":
            return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": {}}, session="mcp-1")
        assert self.headers["Mcp-Session-Id"] == "mcp-1"
        if world.errors:
            return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "error": world.errors.pop(0)})
        if body["params"]["name"] == "getSession":
            assert body["params"]["arguments"] == {"sessionId": "session-1", "catalog": "Sandbox"}
            text = json.dumps({"sessionId": "session-1", "events": ["said"], "eventCount": 1})
            return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": {"content": [{"type": "text", "text": text}]}})
        result = world.message(body["params"]["arguments"])
        if world.wrapped:  # how the real service answers
            result = {**result, "role": "assistant", "content": [nested(b) for b in result["content"]]}
            result = {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}
        self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": result},
                   sse=world.sse)

    def _send(self, status, data, session=None, sse=False):
        self.send_response(status)
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        if data is not None:
            text = json.dumps(data)
            if sse:
                note = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
                text = f"event: message\ndata: {note}\n\nevent: message\ndata: {text}\n\n"
            self.wfile.write(text.encode())


class Tagging:
    def __init__(self, tags):
        self.tags, self.calls = tags, []

    def __call__(self, region):
        self.region = region
        return self

    def get_resources(self, **p):
        checked("resourcegroupstaggingapi", "GetResources", p)
        self.calls.append((self.region, p["ResourceARNList"]))
        return {"ResourceTagMappingList": [
            {"ResourceARN": a, "Tags": [{"Key": k, "Value": v} for k, v in self.tags[a].items()]}
            for a in p["ResourceARNList"] if a in self.tags]}


class Job:
    def __init__(self, tmp_path, monkeypatch, world):
        self.dir, self.world, self.s3, self.revenue = tmp_path, world, FakeS3(), Revenue(lambda: world.stage)
        self.sleeps, self.account, self.tagging = [], ACCOUNT, Tagging({arn("q"): {KEY: VALUE}})
        (tmp_path / "c.toml").write_text(CONFIG)
        for name, value in {"GITHUB_API_URL": world.url, "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t",
                            "GITHUB_SHA": SHA, "GITHUB_EVENT_PATH": str(tmp_path / "event.json")}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr("launchproof.evidence.time.sleep", self.sleeps.append)
        self.aws = launch.Aws(lambda: self.account, self.tagging, lambda: world, lambda: self.s3,
                              lambda: Agent(CREDS, world.url + "/mcp", self.sleeps.append),
                              self.revenue.client)

    def run(self, command, *extra, now=NOW):
        return launch.main([command, "--config", str(self.dir / "c.toml"), "--workspace", "default",
                            "--evidence", str(self.dir / "e.json"), "--state", str(self.dir / "s.json"),
                            "--state-bucket", "records", *extra], self.aws, lambda: now)

    def evidence(self, *resources):
        self.dir.joinpath("s.json").write_text(json.dumps(
            {"format_version": "1.0", "values": {"root_module": {"resources": list(resources) or [resource("q")]}}}))
        return self.run("evidence")

    def request(self, *extra):
        assert self.evidence() == 0
        return self.run("request", *extra)

    def reply(self, text, person="octocat", now=NOW, action="created"):
        self.dir.joinpath("event.json").write_text(json.dumps({
            "action": action, "issue": {"number": 7, "pull_request": {}},
            "comment": {"id": 1, "body": text, "user": {"login": person}}}))
        return self.run("reply", now=now)

    @property
    def code(self):
        return self.s3.record["code"]

    @property
    def decisions(self):
        return [m["content"][0].get("decision") for m in self.world.sent if m["content"][0]["type"] != "text"]


def arn(name, service="sqs", region="us-east-1"):
    return f"arn:aws:{service}:{region}:{ACCOUNT}:{name}"


def resource(name, planned=VALUE, type="aws_sqs_queue", **values):
    return {"address": f"{type}.{name}", "mode": "managed", "type": type,
            "provider_name": "registry.terraform.io/hashicorp/aws",
            "values": {"arn": arn(name), "tags_all": {KEY: planned} if planned else {}, "password": "hunter2", **values}}


@pytest.fixture
def world():
    server = World()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def job(tmp_path, monkeypatch, world):
    return Job(tmp_path, monkeypatch, world)


# --- F13: evidence ---

def test_evidence_holds_what_is_needed_and_no_secrets(job, capsys):
    assert job.evidence() == 0
    saved = (job.dir / "e.json").read_text()
    shown = capsys.readouterr().out
    for text in (SHA, "2027-01-05T12:00:00+00:00", ACCOUNT, "aws_sqs_queue.q", "verified"):
        assert text in saved and text in shown
    assert "hunter2" not in saved + shown


def test_live_tag_missing_is_reported_and_never_sent_to_the_agent(job, world):
    job.tagging.tags = {arn("q"): {KEY: "other"}}  # state says fine, AWS disagrees
    assert job.request() == 1
    assert "aws&#95;sqs&#95;queue.q does not carry the tag" in world.comments[0] and world.sent == []


def test_types_the_tag_api_cannot_read_are_reported_not_assumed(job):
    odd = resource("web", type="aws_autoscaling_group", tag=[{"key": KEY, "value": VALUE}])
    assert job.evidence(resource("q"), odd) == 0
    rows = {r["address"]: r["result"] for r in json.loads((job.dir / "e.json").read_text())["resources"]}
    assert rows == {"aws_sqs_queue.q": "verified", "aws_autoscaling_group.web": "not verified"}
    assert job.sleeps == [10, 10]  # waited for slow tags first
    assert job.evidence(odd) == 0 and job.run("request") == 1 and job.world.sent == []  # nothing confirmed


def test_evidence_groups_by_region_and_hundred(job):
    many = [resource(f"n{i}") for i in range(150)]
    west = resource("w", arn="arn:aws:s3:::w", region="us-west-2")
    job.tagging.tags = {r["values"]["arn"]: {KEY: VALUE} for r in [*many, west]}
    assert job.evidence(*many, west) == 0
    assert [(region, len(arns)) for region, arns in job.tagging.calls] == [("us-east-1", 100), ("us-east-1", 50), ("us-west-2", 1)]


def test_wrong_account_or_a_plan_file_is_refused(job):
    job.account = "999999999999"
    assert job.evidence() == 2
    job.account = ACCOUNT
    (job.dir / "s.json").write_text((ROOT / "tests/fixtures/default_tags.json").read_text())
    assert job.run("evidence") == 2


# --- F14, F15: request ---

def test_request_shows_every_field_and_changes_nothing(job, world):
    world.change = {"opportunityId": OPP, "stage": "Launched", "nested": {"targetCloseDate": "2027-02-01"}, "list": [1, None]}
    assert job.request() == 0
    (body,) = world.comments
    for text in ("@octocat", "| <code>stage</code> | <code>Committed</code> | <code>Launched</code> |",
                 "<code>nested.targetCloseDate</code> | <code>2027-01-31</code> | <code>2027-02-01</code>",
                 "list&#91;0&#93;", "list&#91;1&#93;", f"/launchproof approve {job.code}"):
        assert text in body
    sent = world.sent[0]["content"]
    assert SHA in sent[0]["text"] and [b["type"] for b in sent] == ["text", "document"]
    assert world.stage == "Committed" and job.decisions == []


def test_upload_bucket_attaches_a_versioned_file(job, world):
    assert job.request("--upload-bucket", "uploads") == 0
    document = world.sent[0]["content"][1]
    assert document["type"] == "document" and document["filename"].endswith(".txt")
    assert document["s3Uri"].startswith(f"s3://uploads/{ACCOUNT}/") and document["s3Uri"].endswith("?versionId=v1")


@pytest.mark.parametrize("change", [
    {"opportunityId": "O999", "stage": "Launched"}, {"stage": "Launched"}, {"opportunityId": OPP, "stage": "Closed Lost"},
    {"opportunityId": OPP}, {"opportunityId": OPP, "stage": "Launched", "other": {"id": "O999"}},
    {"opportunityId": OPP, "stage": "Launched", "x": "y" * 2000}, {}, None])
def test_wrong_or_oversized_proposals_are_never_offered(job, world, change):
    world.change = change
    assert job.request() == 1
    assert "could not be requested" in world.comments[0] and "/launchproof approve" not in world.comments[0]


def test_agent_that_does_not_ask_first_is_a_failure(job, world):
    world.on_ask = lambda: {"content": [{"type": "text", "text": "All done!"}], "status": "complete", "sessionId": "s"}
    assert job.request() == 1
    assert "did not ask for approval" in world.comments[0]


def ask_in_words():
    return {"content": [{"type": "text", "text": "Please reply with an explicit approval."}], "status": "complete",
            "sessionId": "session-1"}


def test_request_in_words_waits_for_the_owner_then_confirms(job, world):
    world.on_ask = ask_in_words
    assert job.request() == 0
    assert world.stage == "Committed" and "asked in plain text" in world.comments[-1]
    assert job.reply(f"/launchproof approve {job.code}") == 0
    assert world.stage == "Launched" and "Changed field" in world.comments[-1]
    assert world.sent[-1]["content"][0]["text"].startswith("Approved.") and job.decisions == []


def test_request_in_words_can_be_rejected_without_telling_the_agent(job, world):
    world.on_ask = ask_in_words
    job.request()
    asked = len(world.sent)
    assert job.reply(f"/launchproof reject {job.code}") == 0
    assert len(world.sent) == asked and world.stage == "Committed"


def test_customer_account_mismatch_and_launched_deals_stop_early(job, world):
    world.account = "999999999999"
    assert job.request() == 1 and world.sent == [] and ACCOUNT in world.comments[0]
    world.account, world.stage = ACCOUNT, "Launched"
    assert job.request() == 0 and world.sent == [] and len(world.comments) == 1


def test_evidence_from_another_deploy_or_no_pull_request_is_refused(job, world, monkeypatch):
    world.pulls = [{"number": 7, "merged_at": None}]
    assert job.request() == 2
    monkeypatch.setenv("GITHUB_SHA", "d" * 40)
    assert job.run("request") == 2 and world.sent == []


# --- F16, F17: reply ---

def test_approval_launches_the_deal(job, world):
    job.request()
    assert job.reply(f"/launchproof approve {job.code}", person="OctoCat") == 0
    assert world.stage == "Launched" and "is Launched" in world.comments[-1]
    assert [e["event"] for e in job.s3.log] == ["requested", "approved", "launched"]
    assert job.s3.log[1]["person"] == "OctoCat"


def test_only_the_deal_owner_can_decide_and_others_are_logged(job, world):
    job.request()
    assert job.reply(f"/launchproof approve {job.code}", person="mallory") == 0
    assert world.stage == "Committed" and len(world.comments) == 1 and job.decisions == []
    assert (job.s3.log[-1]["event"], job.s3.log[-1]["person"]) == ("ignored_reply", "mallory")


@pytest.mark.parametrize("text", ["approve", "approve CODE", "approve {code} but change the date", "approve {code} {code}",
                                  "correct {code}", "yes {code}", "approve 00000000", "approve {code}\n> quoted"])
def test_unclear_replies_change_nothing(job, world, text):
    job.request()
    assert job.reply("/launchproof " + text.format(code=job.code)) == 0
    assert job.decisions == [] and job.s3.record["status"] == "pending" and len(world.comments) == 2


def test_ordinary_or_edited_comments_are_ignored(job, world):
    job.request()
    assert job.reply(f"please /launchproof approve {job.code}") == 0
    assert job.reply(f"/launchproof approve {job.code}", action="edited") == 0
    assert job.decisions == [] and len(world.comments) == 1


def test_reject_changes_nothing(job, world):
    job.request()
    assert job.reply(f"/launchproof reject {job.code} not live yet") == 0
    assert world.sent[-1]["content"][0]["message"] == "not live yet"
    assert world.stage == "Committed" and "was not changed" in world.comments[-1]


def test_correction_gets_a_new_request_that_needs_its_own_approval(job, world):
    job.request()
    first = job.code
    world.change = {**world.change, "targetCloseDate": "2027-01-15"}
    assert job.reply(f"/launchproof correct {first} close date is 15 January") == 0
    assert job.decisions == ["override"] and world.stage == "Committed"
    assert "close date is 15 January" in world.sent[-1]["content"][0]["message"] and world.sent[-1]["sessionId"] == "session-1"
    assert job.code != first and "2027-01-15" in world.comments[-1]
    job.reply(f"/launchproof approve {first}")
    assert world.stage == "Committed"
    job.reply(f"/launchproof approve {job.code}")
    assert world.stage == "Launched"


def test_one_request_is_only_answered_once(job, world):
    job.request()
    code = job.code
    job.reply(f"/launchproof reject {code}")
    job.reply(f"/launchproof approve {code}")
    assert job.decisions == ["reject"] and "already answered" in world.comments[-1]


def test_two_replies_at_once_cannot_both_act(job, world):
    job.request()
    path = next(k for k in job.s3.objects if k.endswith("current.json"))
    changed = json.dumps({**job.s3.record, "status": "rejected"}).encode()
    job.s3.before_put = lambda: job.s3.objects.update({path: changed})
    assert job.reply(f"/launchproof approve {job.code}") == 0
    assert job.decisions == [] and "same time" in world.comments[-1]


def test_edited_record_is_refused(job, world):
    job.request()
    path = next(k for k in job.s3.objects if k.endswith("current.json"))
    job.s3.objects[path] = json.dumps({**job.s3.record, "tool_use_id": "tool-9"}).encode()
    assert job.reply(f"/launchproof approve {job.code}") == 1 and job.decisions == []


def test_agent_refuses_to_approve_without_a_record():
    for record in ({}, {"status": "pending", "decided_by": "x"}, {"status": "approved"}):
        with pytest.raises(AgentError, match="recorded approval"):
            Agent(CREDS).approve(record)


# --- F18: late replies ---

@pytest.mark.parametrize("why", ["expired", "changed"])
def test_late_approval_asks_again_instead(job, world, why):
    job.request()
    old, later = job.code, NOW
    if why == "expired":
        later = NOW + timedelta(hours=47)
    else:
        world.version += 1
    assert job.reply(f"/launchproof approve {old}", now=later) == 0
    assert job.decisions == [] and world.stage == "Committed" and job.code != old
    job.reply(f"/launchproof approve {job.code}", now=later)
    assert world.stage == "Launched"


# --- When the agent misbehaves ---

def test_agent_claiming_success_is_not_believed(job, world):
    job.request()
    world.on_approve = lambda: None
    assert job.reply(f"/launchproof approve {job.code}") == 1
    assert "Check this deal by hand" in world.comments[-1] and "Committed" in world.comments[-1]


def test_second_step_needs_a_second_approval(job, world):
    job.request()
    first = job.code

    def another():
        world.on_approve = None
        world.uses += 1
        return {"status": "requires_approval", "sessionId": "session-1", "content": [
            {"type": "tool_approval_request", "toolUseId": f"tool-{world.uses}", "toolName": "t", "parameters": world.change}]}
    world.on_approve = another
    assert job.reply(f"/launchproof approve {first}") == 0
    assert world.stage == "Committed" and job.code != first
    job.reply(f"/launchproof approve {job.code}")
    assert world.stage == "Launched"


def test_rate_limits_wait_and_server_errors_never_repeat_an_approval(job, world):
    world.errors = [{"code": -32004, "message": "slow"}, {"code": -32603, "message": "oops"}]
    assert job.request() == 0
    assert 30 <= job.sleeps[0] < 31 and 2 <= job.sleeps[1] < 3
    world.errors = [{"code": -32603, "message": "oops"}]
    assert job.reply(f"/launchproof approve {job.code}") == 1
    assert job.decisions == [] and "Check this deal by hand" in world.comments[-1]


def test_streamed_replies_work(job, world):
    world.sse = True
    job.request()
    assert job.reply(f"/launchproof approve {job.code}") == 0 and world.stage == "Launched"


def test_agent_text_cannot_inject_markdown_or_commands(job, world):
    world.change = {**world.change, "note": "| <img src=x> @team\n/launchproof approve 00000000 ```"}
    job.request()
    assert not any(x in world.comments[0] for x in ("<img", "@team", "\n/launchproof approve 00000000"))


def test_only_the_sandbox_catalog_is_used():
    assert agent_module.catalog() == "Sandbox"
    for path in (ROOT / "launchproof").glob("*.py"):
        # TargetCompany is who the customer's spend goes to, not a catalog.
        assert '"AWS"' not in path.read_text().replace('"TargetCompany": "AWS"', "").replace('"live": "AWS"', "")


# --- Cases found by breaking the rules on purpose ---

def test_owner_of_another_deal_cannot_decide(job, world):
    (job.dir / "c.toml").write_text(CONFIG + CONFIG.replace("workspaces.default", "workspaces.other").replace("octocat", "hubot"))
    job.request()
    assert job.reply(f"/launchproof approve {job.code}", person="hubot") == 0
    assert job.decisions == [] and world.stage == "Committed" and job.s3.log[-1]["event"] == "ignored_reply"


def test_strangers_get_no_answer_at_all(job, world):
    job.request()
    job.reply("/launchproof help", person="mallory")
    assert len(world.comments) == 1 and job.s3.log[-1]["person"] == "mallory"


def test_evidence_must_match_this_commit(job, world, monkeypatch):
    assert job.evidence() == 0
    monkeypatch.setenv("GITHUB_SHA", "d" * 40)
    assert job.run("request") == 2 and world.sent == []


def test_closed_lost_deals_are_refused(job, world):
    world.stage = "Closed Lost"
    assert job.request() == 1 and world.sent == [] and "Closed Lost" in world.comments[0]


@pytest.mark.parametrize("blocks, reason", [
    ([], "without saying what"),
    ([{"type": "tool_approval_request", "toolUseId": f"t{i}", "parameters": {"opportunityId": OPP, "stage": "Launched"}}
      for i in range(2)], "several changes at once")])
def test_empty_or_multiple_approval_requests_are_refused(job, world, blocks, reason):
    world.on_ask = lambda: {"status": "requires_approval", "sessionId": "s", "content": blocks}
    assert job.request() == 1 and reason in world.comments[0]


def test_untagged_resource_the_api_cannot_read_counts_as_missing(job, world):
    job.evidence(resource("q"), resource("bare", planned=None))
    assert job.run("request") == 1 and "queue.bare does not carry" in world.comments[0]


def test_unexpected_reply_is_described_without_its_data(world):
    world.on_ask = lambda: {"content": [{"type": "text", "text": json.dumps({"secret": "Acme Corp"})}]}
    with pytest.raises(AgentError) as error:
        Agent(CREDS, world.url + "/mcp").ask("hi")
    assert "json-text {secret: text(9)}" in str(error.value) and "Acme" not in str(error.value)


def test_launch_works_with_the_real_services_wrapped_replies(job, world):
    world.wrapped = True
    assert job.request() == 0
    assert "I'd like" not in world.comments[-1] and job.s3.record["session_id"] == "session-1"
    assert job.reply(f"/launchproof approve {job.code}") == 0
    assert world.stage == "Launched" and job.decisions == ["approve"]


@pytest.mark.parametrize("status", ["error", "requires_approval"])
def test_wrapped_problem_is_still_a_problem(world, status):
    world.wrapped = True
    world.on_ask = lambda: {"content": [{"type": "text", "text": "x"}], "status": status, "sessionId": "session-1"}
    with pytest.raises(AgentError):
        Agent(CREDS, world.url + "/mcp").ask("hi")


def test_json_in_an_ordinary_answer_is_left_alone(world):
    text = json.dumps({"content": "not a reply"})
    world.on_ask = lambda: {"content": [{"type": "text", "text": text}], "status": "complete", "sessionId": "session-1"}
    assert Agent(CREDS, world.url + "/mcp").ask("hi").text == text


def test_wrapped_answer_text_is_read_and_tool_output_is_not(world):
    world.wrapped = True
    world.on_ask = lambda: {"content": [{"type": "text", "text": "You have 3."}], "status": "complete", "sessionId": "s"}
    assert Agent(CREDS, world.url + "/mcp").ask("hi").text == "You have 3."
    assert agent_module._plain({"type": "serverToolResult", "content": {"output": "x"}})["type"] == "serverToolResult"


def test_owner_sees_the_agents_concerns_before_approving(job, world):
    def hesitate():
        world.on_ask = None
        return {"content": [{"type": "text", "text": "**Gaps**\n\nNo <b>agreement</b> on file."}], "status": "complete", "sessionId": "s-9"}
    world.on_ask = hesitate
    assert job.request() == 0
    assert "raised these points first" in world.comments[-1] and "> <code>Gaps</code><br>\n> <code>No &#60;b&#62;agreement" in world.comments[-1]
    assert [m.get("sessionId") for m in world.sent] == [None, "s-9"]
    assert job.decisions == [] and world.stage == "Committed"
    assert job.reply(f"/launchproof approve {job.code}") == 0 and world.stage == "Launched"


@pytest.mark.parametrize("text", ["not json", "[]", None])
def test_unreadable_wrapped_request_is_refused(text):
    block = agent_module._plain({"type": "tool_approval_request", "content": {"text": text}})
    with pytest.raises(launch.Stop):
        launch.check_proposal(block, OPP)


def test_extra_fields_are_pointed_out_and_request_notes_are_left_out(job, world):
    real = world.get_opportunity
    world.get_opportunity = lambda **p: {**real(**p), "ResponseMetadata": {"RequestId": f"r{len(world.sent)}"}}
    world.change = {"opportunityId": OPP, "stage": "Launched", "projectTitle": "Renamed"}
    job.evidence()
    job.request()
    assert "changes more than the stage" in world.comments[-1] and "Renamed" in world.comments[-1]
    assert job.reply(f"/launchproof approve {job.code}") == 0
    assert "is Launched" in world.comments[-1] and "LifeCycle.Stage" in world.comments[-1]
    assert "ResponseMetadata" not in world.comments[-1]


def test_an_aws_error_after_the_approval_is_reported_and_logged(job, world, monkeypatch):
    assert job.request() == 0
    wanted = job.code

    def throttled(*args):
        raise RuntimeError("ThrottlingException")

    monkeypatch.setattr(launch.Flow, "_approve", throttled)
    assert job.reply(f"/launchproof approve {wanted}") == 2
    assert "Check this deal by hand" in world.comments[-1]
    assert job.s3.log[-1]["event"] == "decision_failed"


def test_override_after_a_stopped_deploy_is_recorded(job, world, monkeypatch):
    from launchproof import gate
    stopped = gate.marker("default", "0123abcd") + "\n## ⛔ Deploy stopped"
    monkeypatch.setattr(launch.GitHub, "bot_comments", lambda self, pull: [stopped])
    job.dir.joinpath("event.json").write_text(json.dumps({
        "action": "created", "issue": {"number": 7, "pull_request": {}},
        "comment": {"id": 1, "body": "/launchproof override 0123abcd hotfix for an outage",
                    "user": {"login": "octocat"}, "created_at": "2027-01-05T10:00:00Z"}}))
    assert job.run("override") == 0
    assert "Rerun the deploy job" in world.comments[-1] and job.s3.log[-1]["event"] == "override"
