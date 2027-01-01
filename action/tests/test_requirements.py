"""Behaviour the requirements doc names, beyond what the other files cover."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from launchproof import comment, launch
from launchproof.agent import Agent, AgentError
from launchproof.fixes import suggestions
from launchproof.rules import ExpectedTag, Finding, Status
from test_launch import ACCOUNT, CREDS, NOW, OPP, VALUE, job, world  # noqa: F401 (fixtures)
from test_pr import api, removed, run as pr_run  # noqa: F401 (fixtures)
from test_followup import MARK, failed_check, hub, watch  # noqa: F401 (fixtures)

ROOT = Path(__file__).parent.parent
TAG = ExpectedTag("aws-apn-id", VALUE)


# --- "Correct" maps to override with a message ---

def test_correction_the_agent_applies_at_once_is_reported(job, world):  # noqa: F811
    job.request()

    def applies():
        world.on_ask, world.version = (lambda: {"content": [], "status": "complete", "sessionId": "session-1"}), world.version + 1
    world.on_override = applies
    assert job.reply(f"/launchproof correct {job.code} close date is 15 January") == 1
    assert "before anyone approved" in world.comments[-1]
    assert "changed_without_approval" in [e["event"] for e in job.s3.log]


def test_agent_that_only_talks_after_a_correction_is_asked_once_more(job, world):  # noqa: F811
    job.request()
    first = job.code
    world.on_override = lambda: {"content": [{"type": "text", "text": "Is that date right?"}], "status": "complete",
                                 "sessionId": "session-1"}
    assert job.reply(f"/launchproof correct {first} close date is 15 January") == 0
    assert job.code != first and "Is that date right?" in world.comments[-1] and world.stage == "Committed"


def test_correction_after_the_session_ended_starts_a_new_one(job, world):  # noqa: F811
    job.request()
    first = job.code
    assert job.reply(f"/launchproof correct {first} new date", now=NOW + timedelta(hours=47)) == 0
    assert job.decisions == [] and "sessionId" not in world.sent[-1] and job.code != first


def test_override_needs_a_recorded_correction():
    for record in ({}, {"status": "approved", "decided_by": "x"}, {"status": "corrected"}):
        with pytest.raises(AgentError, match="recorded decision"):
            Agent(CREDS).override(record, "x")


# --- F13, F14: an evidence file, linked with its version ---

def test_agent_gets_the_evidence_as_a_file(job, world):  # noqa: F811
    job.request()
    file = world.sent[0]["content"][1]
    assert file["type"] == "document" and file["filename"].endswith(".txt")
    assert re.fullmatch(rf"s3://{launch.UPLOAD_BUCKET}/{ACCOUNT}/launchproof-.+\.txt\?versionId=v1", file["s3Uri"])
    text = next(v for k, v in job.s3.objects.items() if "/evidence/" in k).decode()  # our own copy
    for part in ("Commit:", "Deployed at:", "Customer AWS account:", "verified: aws_sqs_queue.q"):
        assert part in text


def test_failed_upload_does_not_stop_the_request(job, world, capsys):  # noqa: F811
    real = job.s3.put_object

    def refuse(**p):
        if p["Bucket"] == launch.UPLOAD_BUCKET:
            raise RuntimeError("AccessDenied")
        return real(**p)
    job.s3.put_object = refuse
    assert job.request() == 0
    assert [b["type"] for b in world.sent[0]["content"]] == ["text"] and "AccessDenied" in capsys.readouterr().err


def test_template_lets_the_role_write_only_its_own_evidence():
    role = json.loads((ROOT / "aws" / "partner-account.json").read_text())["Resources"]["ApprovalRole"]["Properties"]
    (rule,) = [x for x in role["Policies"][0]["PolicyDocument"]["Statement"] if launch.UPLOAD_BUCKET in json.dumps(x)]
    assert rule["Action"] == "s3:PutObject" and rule["Resource"]["Fn::Sub"].endswith(f"{launch.UPLOAD_BUCKET}/${{AWS::AccountId}}/*")


def test_agent_that_cannot_read_the_file_still_gets_the_text(job, world):  # noqa: F811
    world.errors = [{"code": -32602, "message": "cannot read document"}]
    assert job.request() == 0
    assert [len(m["content"]) for m in world.sent] == [1] and "verified" in world.sent[0]["content"][0]["text"]


def test_request_shows_the_stage_aws_has(job, world):  # noqa: F811
    world.get_aws_opportunity_summary = lambda **p: {"LifeCycle": {"Stage": "Business Validation"}}
    job.request()
    assert "AWS's own stage for this deal: <code>Business Validation</code>" in world.comments[-1]


# --- F19: opportunity events ---

def test_first_change_after_a_deploy_is_reported(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    job.s3.objects.clear()
    launch.Notes(job.s3, "records", "o/r", "default").put("stage", {"opportunity_id": OPP, "stage": "Committed"})
    job.world.stage = "Launched"
    assert watch(job) == 0 and "Launched" in hub.bodies()[0]


def test_request_notes_the_stage(job, world):  # noqa: F811
    job.request()
    assert launch.Notes(job.s3, "records", "o/r", "default").get("stage") == {"opportunity_id": OPP, "stage": "Committed"}


def test_event_rule_matches_only_sandbox_deals():
    data = json.loads((ROOT / "aws" / "opportunity-events.json").read_text())
    rule = data["Resources"]["OpportunityChanged"]["Properties"]
    assert rule["EventPattern"]["source"] == ["aws.partnercentral-selling"]
    assert rule["EventPattern"]["detail"] == {"catalog": [{"Ref": "Catalog"}]}
    assert data["Parameters"]["Catalog"]["Default"] == "Sandbox"
    assert data["Parameters"]["GitHubToken"]["NoEcho"] is True
    assert "launchproof-watch.yml/dispatches" in json.dumps(data) and json.loads(rule["Targets"][0]["Input"]) == {"ref": "main"}
    assert "workflow_dispatch" in (ROOT / "examples" / "launchproof-watch.yml").read_text()


# --- N6: one deal's history, start to finish ---

def checked(job, result="pass", conclusion="success", **run):  # noqa: F811
    job.dir.joinpath("event.json").write_text(json.dumps({"workflow_run": {
        "id": 5, "event": "pull_request", "conclusion": conclusion, "head_sha": "a" * 40, "updated_at": "2027-01-05T12:00:00Z",
        "actor": {"login": "someone"}, "triggering_actor": {"login": "engineer"}, "pull_requests": [{"number": 7}], **run}}))
    return job.run("record")


def said(result):
    return {"id": 1, "user": {"type": "Bot"}, "body": f"{MARK}\n{comment.result_marker(result)}\ntext"}


@pytest.mark.parametrize("result, conclusion, logged", [
    ("pass", "success", "pass"), ("fail", "failure", "fail"), ("override", "success", "override"), ("error", "failure", "error"),
    ("pass", "failure", "could not be checked"), ("fail", "success", "could not be checked"), (None, "failure", "could not be checked"),
    (None, "success", "none")])
def test_every_check_is_recorded(job, hub, result, conclusion, logged):  # noqa: F811
    if result:
        hub.said[7].append(said(result))
    assert checked(job, conclusion=conclusion) == 0
    (entry,) = job.s3.log
    assert (entry["event"], entry["person"], entry["result"], entry["workspace"]) == ("check", "engineer", logged, "default")
    assert entry["time"] and entry["checked_at"] == "2027-01-05T12:00:00Z"


def test_a_person_cannot_fake_a_result(job, hub):  # noqa: F811
    hub.said[7].append({**said("override"), "user": {"type": "User"}})
    checked(job, conclusion="success")
    assert job.s3.log[0]["result"] == "none"  # the fake override is ignored


@pytest.mark.parametrize("run", [{"event": "push"}, {"pull_requests": []}, {"conclusion": "cancelled"}])
def test_runs_without_a_result_are_not_recorded(job, hub, run):  # noqa: F811
    assert checked(job, **run) == 0 and job.s3.log == []


def test_history_reads_from_start_to_finish(job, world, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("GITHUB_ACTOR", "setup-person")
    monkeypatch.setattr("launchproof.launch.set_up", lambda text, *a: (text, VALUE, True))
    assert job.run("setup") == 0
    job.request()
    job.reply("/launchproof approve 00000000", person="mallory")
    job.reply(f"/launchproof approve {job.code}")
    launch.Store(job.s3, "records", "o/r", 99, "another").log("check", "other-person", result="pass")
    capsys.readouterr()
    assert job.run("history") == 0
    out = capsys.readouterr().out
    steps = ["Revenue ID created", "Launch approval requested", "Reply ignored", "Approved", "Launched in Partner Central"]
    assert [out.index(s) for s in steps] == sorted(out.index(s) for s in steps)
    for text in ("setup-person", "mallory", "octocat", "#7", "Setup"):
        assert text in out
    assert "other-person" not in out


@pytest.mark.parametrize("named", [True, False])
def test_history_leaves_out_an_earlier_deal_on_the_same_workspace(job, world, capsys, named):  # noqa: F811
    old = {"default": "O999"} if named else {}
    store = launch.Store(job.s3, "records", "o/r", 3, "default", old)
    store.save({"workspace": "default", "opportunity_id": "O999"}, None)
    store.log("approved", "earlier-person")
    launch.Store(job.s3, "records", "o/r", "setup", "default", old).log(
        "revenue_id_created", "earlier-person", revenue_id="ra-0000000000000")
    if named:  # nothing else says which deal this pull request was for
        launch.Store(job.s3, "records", "o/r", 4, "default", old).log("check", "earlier-engineer", result="pass")
    launch.Store(job.s3, "records", "o/r", 3).log("ignored_reply", "earlier-stranger")
    launch.Store(job.s3, "records", "o/r", 5, "default").log("check", "engineer", result="fail")  # deal not known
    job.request()
    assert {e["opportunity_id"] for e in job.s3.log if e["event"] == "requested"} == {OPP}
    capsys.readouterr()
    assert job.run("history") == 0
    out = capsys.readouterr().out
    assert "earlier-" not in out and "Launch approval requested" in out and "engineer" in out


def test_entries_that_name_no_deal_start_at_this_deals_setup(job, world, capsys):  # noqa: F811
    launch.Store(job.s3, "records", "o/r", 5, "default").log("check", "before-setup", result="fail")
    launch.Store(job.s3, "records", "o/r", "setup", "default", {"default": OPP}).log("revenue_id_created", "x", revenue_id=VALUE)
    launch.Store(job.s3, "records", "o/r", 6, "default").log("check", "after-setup", result="none")
    assert job.run("history") == 0
    out = capsys.readouterr().out
    assert "before-setup" not in out and "after-setup" in out and "no Terraform changes" in out


def test_every_entry_for_a_deal_names_it(job, world):  # noqa: F811
    job.request()
    job.reply(f"/launchproof approve {job.code}")
    assert {(e["workspace"], e["opportunity_id"]) for e in job.s3.log} == {("default", OPP)}


def test_agent_conversation_is_kept(job, world):  # noqa: F811
    job.request()
    job.reply(f"/launchproof approve {job.code}")
    saved = json.loads(next(v for k, v in job.s3.objects.items() if "/sessions/" in k))
    assert saved["events"] == ["said"]


# --- F11: the fix as a commit, for resources this pull request adds ---

def diff(*added, path="main.tf", context=()):
    body = [f" {c}" for c in context] + [f"+{a}" for a in added]
    return "\n".join([f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}",
                      f"@@ -1,{len(context)} +1,{len(body)} @@", *body, ""])


def missing(address="aws_sqs_queue.q", type="aws_sqs_queue"):
    return Finding(address=address, type=type, status=Status.MISSING, reason="r")


NEW = ('resource "aws_sqs_queue" "q" {', '  name = "q"', "}")


@pytest.mark.parametrize("address", ["aws_sqs_queue.q", "aws_sqs_queue.q[0]", 'module.a["x"].aws_sqs_queue.q["k"]'])
def test_new_resource_gets_a_tags_block(address):
    (s,) = suggestions(diff(*NEW, context=["# top"]), TAG, [missing(address)])
    assert (s.path, s.line) == ("main.tf", 2)
    assert s.content.split("\n") == [NEW[0], "  tags = {", f'    "aws-apn-id" = "{VALUE}"', "  }", ""]


def test_new_resource_with_tags_gets_one_more_line():
    (s,) = suggestions(diff(NEW[0], "  tags = {", '    team = "x"', "  }", "}"), TAG, [missing()])
    assert s.line == 2 and s.content == f'  tags = {{\n    "aws-apn-id" = "{VALUE}"'


@pytest.mark.parametrize("text, found", [
    (diff(*NEW), []), (diff(*NEW), [missing("aws_sqs_queue.other")]),
    (diff(NEW[0], "  tags = local.tags", "}"), [missing()]), (diff(NEW[0], '  tags = { a = "b" }', "}"), [missing()]),
    (diff(NEW[0], '  name = "q"'), [missing()]),  # not all of it is new
    (diff(*NEW) + diff(*NEW, path="other/main.tf"), [missing()]),
    (diff('resource "aws_autoscaling_group" "q" {', "}"), [missing("aws_autoscaling_group.q", "aws_autoscaling_group")])],
    ids=["covered", "other", "expression", "one line", "partial", "two folders", "asg"])
def test_no_suggestion_when_it_could_be_wrong(text, found):
    assert suggestions(text, TAG, found) == []


def test_renamed_resource_is_left_to_a_person():
    text = "\n".join(["diff --git a/main.tf b/main.tf", "--- a/main.tf", "+++ b/main.tf", "@@ -1,3 +1,3 @@",
                      '-resource "aws_sqs_queue" "old" {', f"+{NEW[0]}", f" {NEW[1]}", " }", ""])
    assert suggestions(text, TAG, [missing()]) == []


def test_no_partial_fix():
    assert suggestions(diff(*NEW), TAG, [missing(), missing("aws_sqs_queue.old")]) == []


BLOCK = ["      owner        = \"data-team\"", f'      "aws-apn-id" = "{VALUE}"', '      project      = "x"']


def realigned(*added, removed=BLOCK):
    return "\n".join(["diff --git a/main.tf b/main.tf", "--- a/main.tf", "+++ b/main.tf", "@@ -1,5 +1,4 @@", "     tags = {",
                      *(f"-{t}" for t in removed), *(f"+{t}" for t in added), "     }", ""])


def test_deleted_tag_is_restored_after_terraform_fmt_realigns_its_neighbours():
    text = realigned('      owner   = "data-team"', '      project = "x"') + diff(*NEW, path="new.tf")
    (s,) = suggestions(text, TAG, [missing(), missing("aws_sqs_queue.old")])
    assert (s.path, s.start, s.line, s.restores) == ("main.tf", 2, 3, True) and s.content.split("\n") == BLOCK


def test_one_realigned_neighbour_is_a_single_line_suggestion():
    (s,) = suggestions(realigned('      owner = "data-team"', removed=BLOCK[:2]), TAG)
    assert (s.start, s.line) == (None, 2)


@pytest.mark.parametrize("added", [['      owner   = "someone-else"', '      project = "x"'], ['      owner = "data-team"'],
                                   ['      project = "x"', '      owner   = "data-team"']])
def test_neighbours_that_really_changed_are_left_to_a_person(added):
    assert suggestions(realigned(*added), TAG) == []


def test_multi_line_suggestions_name_both_ends(monkeypatch):
    from launchproof.fixes import Suggestion
    from launchproof.github import GitHub
    sent, hub = [], object.__new__(GitHub)
    hub._pages = lambda *a: iter(())
    hub._call = lambda method, path, payload=None: sent.append(payload)
    hub.suggest(7, "c", [Suggestion("a.tf", 3, "x", start=2), Suggestion("a.tf", 9, "y", restores=False)])
    assert (sent[0]["start_line"], sent[0]["line"], sent[0]["start_side"]) == (2, 3, "RIGHT") and "puts back" in sent[0]["body"]
    assert "start_line" not in sent[1] and "new resource" in sent[1]["body"]


# --- Demo script, N9 ---

@pytest.mark.parametrize("deleted, words", [(True, "drops AWS credit on a live deal."), (False, "is missing the AWS credit tag.")])
def test_heading_says_whether_the_change_deletes_the_tag(removed, api, tmp_path, deleted, words):  # noqa: F811
    repo, base, head = removed
    if not deleted:
        repo.git("checkout", "-q", base)
        head = repo.commit({"other.tf": "# x\n"})
    assert pr_run(repo, api, tmp_path, base, head, "missing").returncode == 1
    assert f"Merge blocked. This change {words}" in api.issue[0]["body"]


def test_red_check_uses_the_demo_wording():
    assert '"## ❌ Merge blocked. This change "' in (ROOT / "launchproof" / "comment.py").read_text()
    assert '"drops AWS credit on a live deal."' in (ROOT / "launchproof" / "comment.py").read_text()
