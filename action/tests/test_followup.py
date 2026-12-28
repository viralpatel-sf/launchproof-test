"""Overrides (F12), stage changes on the pull request (F19) and the share reminder (F22)."""
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from launchproof import comment, config, override
from launchproof.rules import evaluate
from test_launch import ACCOUNT, CONFIG, OPP, VALUE, job, world  # noqa: F401 (fixtures)
from test_pr import EXPECTED, FIXTURES, api, removed, run  # noqa: F401 (fixtures)

MARK, SHA = comment.marker("default"), "d" * 40
REASON = "The customer deletes these queues tomorrow."
JAN = lambda day, hour=12: datetime(2027, 1, day, hour, tzinfo=timezone.utc)  # noqa: E731


def human(body, person="octocat", edited=False, kind="User"):
    return {"id": 90, "user": {"type": kind, "login": person}, "body": body,
            "created_at": "2026-12-28T10:00:00Z", "updated_at": "2026-12-28T10:05:00Z" if edited else "2026-12-28T10:00:00Z"}


# --- F12 in the check: it reads the comment itself ---

def check(removed, api, tmp_path, monkeypatch, *comments, plan="removed"):
    repo, base, head = removed
    monkeypatch.setenv("GITHUB_RUN_ID", "555")
    api.issue[:] = [c for c in api.issue if c["user"]["type"] == "Bot"] + [
        {**c, "id": 90 + i} for i, c in enumerate(comments)]
    done = run(repo, api, tmp_path, base, head, plan)
    return done, next(c["body"] for c in api.issue if c["user"]["type"] == "Bot")


@pytest.fixture
def code(removed, api, tmp_path, monkeypatch):
    done, body = check(removed, api, tmp_path, monkeypatch)
    assert done.returncode == 1
    found, run_id = override.read_marker(body)
    assert run_id == "555" and f"/launchproof override {found} why" in body and "<code>octocat</code>" in body
    return found


def test_override_allows_the_merge_and_records_who_why_and_when(removed, api, tmp_path, monkeypatch, code):
    done, body = check(removed, api, tmp_path, monkeypatch, human(f"/launchproof override {code} {REASON}"))
    assert done.returncode == 0, done.stderr
    assert body.split("\n")[1] == "<!-- launchproof-result:override -->"
    for text in ("Allowed by an override", "<code>octocat</code>", "2026-12-28T10&#58;00&#58;00Z", REASON, "queue.q"):
        assert text in body
    assert "✅" not in body and "How to fix" not in body and override.read_marker(body) is None
    assert f"Override {code} by octocat at 2026-12-28T10:00:00Z" in done.stdout and '"result": "fail"' in done.stdout


@pytest.mark.parametrize("make", [
    lambda c: human(f"/launchproof override {c} {REASON}", person="mallory"),
    lambda c: human(f"/launchproof override {c} {REASON}", edited=True),
    lambda c: human(f"/launchproof override {c} {REASON}", kind="Bot") | {"user": {"type": "App", "login": "octocat"}},
    lambda c: human(f"/launchproof override {'0' * 8} {REASON}"),
    lambda c: human(f"/launchproof override {c}"),
    lambda c: human(f"/launchproof override {c} ok"),
    lambda c: human(f"/launchproof override {c} " + "x" * 501),
    lambda c: human(f"> /launchproof override {c} {REASON}")],
    ids=["stranger", "edited", "app", "old code", "no reason", "short reason", "long reason", "quoted"])
def test_anything_less_than_a_clear_override_still_blocks(removed, api, tmp_path, monkeypatch, code, make):
    done, body = check(removed, api, tmp_path, monkeypatch, make(code))
    assert done.returncode == 1 and "Merge blocked" in body


def test_new_problems_need_a_new_override(removed, api, tmp_path, monkeypatch, code):
    said = human(f"/launchproof override {code} {REASON}")
    plan = json.loads((FIXTURES / "removed.json").read_text())
    extra = json.loads(json.dumps(next(c for c in plan["resource_changes"] if c["type"] == "aws_sqs_queue")))
    extra["address"] = "aws_sqs_queue.zzz"
    plan["resource_changes"].append(extra)
    path = tmp_path / "more.json"
    path.write_text(json.dumps(plan))
    done, body = check(removed, api, tmp_path, monkeypatch, said, plan=path)
    assert done.returncode == 1 and override.read_marker(body)[0] != code


def test_code_depends_on_the_problems_and_the_workspace():
    report = evaluate(json.loads((FIXTURES / "removed.json").read_text()), EXPECTED)
    assert override.code_for(report, "a") == override.code_for(report, "a") != override.code_for(report, "b")


def test_github_outage_never_grants_an_override(removed, api, tmp_path, monkeypatch, code):
    repo, base, head = removed
    api.issue.append({**human(f"/launchproof override {code} {REASON}")})
    api.down = True
    assert run(repo, api, tmp_path, base, head, "removed").returncode == 1


def test_broken_plans_cannot_be_overridden(removed, api, tmp_path, monkeypatch, code):
    path = tmp_path / "bad.json"
    path.write_text("{}")
    done, body = check(removed, api, tmp_path, monkeypatch, human(f"/launchproof override {code} {REASON}"), plan=path)
    assert done.returncode == 2 and "launchproof-result:error" in body


@pytest.mark.parametrize("value, good", [
    ('["alice", "bob"]', True), ("[]", False), ('"alice"', False), ('["@alice"]', False), ("[1]", False)])
def test_approvers_in_the_config(value, good):
    text = CONFIG + f"\noverride_approvers = {value}\n"
    if good:
        assert config.parse(text, "default").approvers == ("alice", "bob")
    else:
        with pytest.raises(config.ConfigError, match="override_approvers"):
            config.parse(text, "default")
    assert config.parse(CONFIG, "default").approvers == ("octocat",)


# --- GitHub for the comment command and the schedule ---

class Hub(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.open, self.said, self.reruns, self.fail = [7], {7: []}, [], set()
        self.run = {"event": "pull_request", "head_sha": SHA}

    def bodies(self, pull=7):
        return [c["body"] for c in self.said.get(pull, []) if c["id"] >= 1000]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _handle(self):
        hub, size = self.server, int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        path = self.path.partition("?")[0].removeprefix("/repos/o/r")
        if any(part in path and self.command != "GET" for part in hub.fail):
            return self._send(500, {})
        if match := re.fullmatch(r"/issues/(\d+)/comments", path):
            said = hub.said.setdefault(int(match[1]), [])
            if self.command == "GET":
                return self._send(200, said)
            said.append({"id": 1000 + sum(map(len, hub.said.values())), "user": {"type": "Bot"}, **body})
            return self._send(201, {})
        if match := re.fullmatch(r"/issues/comments/(\d+)", path):
            next(c for said in hub.said.values() for c in said if c["id"] == int(match[1])).update(body)
            return self._send(200, {})
        if path == "/pulls":
            return self._send(200, [{"number": n} for n in hub.open])
        if path == "/pulls/7":
            return self._send(200, {"state": "open" if 7 in hub.open else "closed", "head": {"sha": SHA}})
        if path == "/actions/runs/555":
            return self._send(200, hub.run)
        assert (self.command, path) == ("POST", "/actions/runs/555/rerun")
        hub.reruns.append(555)
        self._send(201, None)

    do_GET = do_POST = do_PATCH = _handle

    def _send(self, status, data):
        self.send_response(status)
        self.end_headers()
        if data is not None:  # GitHub answers a rerun with an empty body
            self.wfile.write(json.dumps(data).encode())


@pytest.fixture
def hub(job, monkeypatch):  # noqa: F811
    server = Hub()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    yield server
    server.shutdown()
    server.server_close()


def failed_check(code="abcdef12", run_id="555"):
    return {"id": 1, "user": {"type": "Bot"}, "body": "\n".join([
        MARK, comment.result_marker("fail"), override.marker(code, run_id), "## Merge blocked"])}


# --- F12: the comment command ---

def comments(job, text, person="octocat", action="created", bucket="records"):  # noqa: F811
    job.dir.joinpath("event.json").write_text(json.dumps({
        "action": action, "issue": {"number": 7, "pull_request": {}}, "comment": human(text, person)}))
    return job.run("override", "--state-bucket", bucket)


@pytest.mark.parametrize("bucket", ["records", ""])
def test_override_is_recorded_and_the_check_repeats(job, hub, capsys, bucket):  # noqa: F811
    hub.said[7].append(failed_check())
    assert comments(job, f"/launchproof override abcdef12 {REASON}", bucket=bucket) == 0
    (body,) = hub.bodies()
    assert "Override recorded" in body and "octocat" in body and REASON in body and "10&#58;00" in body
    assert hub.reruns == [555] and REASON in capsys.readouterr().out
    if bucket:
        (entry,) = job.s3.log
        assert (entry["event"], entry["person"], entry["reason"], entry["commented_at"]) == (
            "override", "octocat", REASON, "2026-12-28T10:00:00Z")
    else:
        assert job.s3.objects == {}


def test_strangers_are_ignored_but_logged(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    assert comments(job, f"/launchproof override abcdef12 {REASON}", person="mallory") == 0
    assert hub.bodies() == [] and hub.reruns == [] and job.s3.log[0]["event"] == "ignored_override"


@pytest.mark.parametrize("text, answer", [
    ("/launchproof override abcdef12", "couldn't read"), ("/launchproof override abcdef12 ok", "couldn't read"),
    (f"/launchproof override 00000000 {REASON}", "doesn't match")])
def test_unusable_overrides_get_help_and_change_nothing(job, hub, text, answer):  # noqa: F811
    hub.said[7].append(failed_check())
    assert comments(job, text) == 0
    assert answer in hub.bodies()[0] and hub.reruns == [] and job.s3.log == []


@pytest.mark.parametrize("wrong", [{"head_sha": "e" * 40}, {"event": "workflow_dispatch"}])
def test_only_this_pull_requests_check_can_be_repeated(job, hub, wrong):  # noqa: F811
    hub.said[7].append(failed_check())
    hub.run |= wrong
    assert comments(job, f"/launchproof override abcdef12 {REASON}") == 1
    assert hub.reruns == [] and "by hand" in hub.bodies()[0]


def test_edits_and_other_commands_are_left_alone(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    assert comments(job, f"/launchproof override abcdef12 {REASON}", action="edited") == 0
    assert comments(job, "/launchproof approve abcdef12") == 0
    assert job.reply(f"/launchproof override abcdef12 {REASON}") == 0  # the approval workflow stays quiet
    assert hub.bodies() == [] and hub.reruns == []


# --- F19: stage changes ---

def watch(job, now=JAN(20)):  # noqa: F811
    return job.run("watch", now=now)


def deployed(job, pull=5):  # noqa: F811
    job.s3.objects["launchproof-overview/o/r/default/deploy.json"] = json.dumps({"pull": pull, "results": []}).encode()


def test_new_stage_appears_on_open_and_deployed_pull_requests(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    deployed(job)
    assert watch(job) == 0 and hub.bodies(7) == hub.bodies(5) == []  # first look: nothing has changed yet
    job.world.stage = "Launched"
    assert watch(job) == 0
    for pull in (5, 7):
        (body,) = hub.bodies(pull)
        assert "is now <code>Launched</code>" in body and "from <code>Committed</code>" in body
    assert [(e["event"], e["before"], e["after"]) for e in job.s3.log] == [("stage_changed", "Committed", "Launched")] * 2
    before = json.dumps(hub.said)
    assert watch(job) == 0 and json.dumps(hub.said) == before  # quiet until the next change

    job.world.stage = "Closed Lost"
    assert watch(job) == 0
    (body,) = hub.bodies(7)  # one comment, kept up to date
    assert "Closed Lost" in body


def test_pull_requests_of_other_deals_are_not_told(job, hub):  # noqa: F811
    hub.said[7].append({"id": 1, "user": {"type": "Bot"}, "body": comment.marker("another") + "\nx"})
    hub.said[7].append({"id": 2, "user": {"type": "User"}, "body": MARK + "\nx"})
    watch(job)
    job.world.stage = "Launched"
    assert watch(job) == 0 and hub.bodies() == []


def test_failed_comment_is_tried_again(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    watch(job)
    job.world.stage, hub.fail = "Launched", {"/comments"}
    assert watch(job) == 1
    hub.fail = set()
    assert watch(job) == 0 and "Launched" in hub.bodies()[0]


def test_changing_the_deal_in_the_config_is_not_a_stage_change(job, hub):  # noqa: F811
    hub.said[7].append(failed_check())
    job.s3.objects["launchproof-watch/o/r/default/stage.json"] = json.dumps(
        {"opportunity_id": "O999", "stage": "Qualified"}).encode()
    assert watch(job) == 0 and hub.bodies() == []


def test_one_unreadable_deal_does_not_hide_the_others(job, hub):  # noqa: F811
    text = CONFIG.replace("[workspaces.default]", "[workspaces.a]").replace(OPP, "O999")
    (job.dir / "c.toml").write_text(text + "\n" + CONFIG)
    hub.said[7].append(failed_check())
    watch(job)
    job.world.stage = "Launched"
    assert watch(job) == 1 and "Launched" in hub.bodies()[0]


# --- F22: last month's share ---

@pytest.fixture
def launched(job, hub):  # noqa: F811
    job.world.stage = "Launched"
    job.revenue.add(VALUE)
    deployed(job, 7)
    return job


def test_one_warning_however_often_it_runs(launched, hub):
    for day, hour in ((1, 0), (1, 1), (3, 9), (7, 23)):
        assert watch(launched, JAN(day, hour)) == 0
    (body,) = hub.bodies()
    for text in ("December 2026", "@octocat", "January 7 (UTC)", "/launchproof share 100 2026-12 default"):
        assert text in body
    (entry,) = launched.s3.log
    assert (entry["event"], entry["month"], entry["owner"]) == ("share_reminder", "2026-12", "octocat")
    assert watch(launched, datetime(2027, 2, 2, tzinfo=timezone.utc)) == 0
    assert len(hub.bodies()) == 2 and "January 2027" in hub.bodies()[1]


def test_the_command_in_the_warning_works(launched, hub):
    watch(launched, JAN(2))
    command = re.search(r"/launchproof share .*", hub.bodies()[0])[0]
    assert launched.reply(command, now=JAN(2)) == 0
    assert [s["EffectiveFrom"] for s in launched.revenue.shares] == ["2026-12-01"]


@pytest.mark.parametrize("case", ["recorded", "not launched", "too late"])
def test_no_warning_when_there_is_nothing_to_do(launched, hub, case):
    if case == "recorded":
        launched.revenue.share(VALUE, OPP, "100", "2026-12")
    if case == "not launched":
        launched.world.stage = "Committed"
    assert watch(launched, JAN(8 if case == "too late" else 2)) == 0 and hub.bodies() == []


@pytest.mark.parametrize("share", [
    {"deal": "O777"}, {"deal": OPP, "month": "2026-11"}, {"deal": OPP, "status": "INACTIVE"},
    {"deal": OPP, "account": "444455556666"}])
def test_other_shares_do_not_count(launched, hub, share):
    launched.revenue.share(VALUE, percent="50", **{"month": "2026-12", **share})
    assert watch(launched, JAN(2)) == 0 and len(hub.bodies()) == 1


def test_utc_decides_the_deadline(launched, hub):
    india = datetime.fromisoformat("2027-01-08T03:00:00+05:30")  # still January 7 in UTC
    assert watch(launched, india) == 0 and len(hub.bodies()) == 1


def test_no_pull_request_to_warn_on_is_a_failure_not_silence(launched, hub, capsys):
    launched.s3.objects.clear()
    hub.open = []
    assert watch(launched, JAN(2)) == 1 and "2026-12" in capsys.readouterr().err


def test_failed_warning_is_tried_again(launched, hub):
    hub.fail = {"/comments"}
    assert watch(launched, JAN(2)) == 1
    hub.fail = set()
    assert watch(launched, JAN(2)) == 0 and len(hub.bodies()) == 1


def test_the_watch_never_changes_partner_central(launched, hub):
    watch(launched, JAN(2))
    assert launched.world.sent == [] and set(launched.revenue.calls) == {"ListRevenueAttributionAllocations"}
