"""The check before the apply. It uses a stand-in GitHub client, so it needs no server."""
import json
import subprocess
from pathlib import Path

import pytest

from launchproof import config, launch, override
from launchproof.rules import evaluate

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "examples" / "launchproof.toml"
REMOVED = ROOT / "tests" / "fixtures" / "removed.json"
DEAL = config.parse(CONFIG.read_text(), "default")


class Hub:
    pull, said, posted, changed = 7, [], [], {}

    def __init__(self, *args):
        pass

    def merged_pull(self, commit):
        return Hub.pull

    def files(self, pull):
        head = git("rev-parse", "HEAD~0")
        return Hub.changed.get(head, [".launchproof.toml"])

    def comments(self, pull):
        return Hub.said

    def comment(self, pull, body):
        Hub.posted.append(body)


def git(*args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(**files):
    for name, text in files.items():
        Path({"toml": ".launchproof.toml", "tf": "main.tf"}[name]).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "change")


@pytest.fixture(autouse=True)
def hub(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init", "-q")
    commit(toml=CONFIG.read_text(), tf="# first")
    Hub.pull, Hub.said, Hub.posted, Hub.changed = 7, [], [], {}
    monkeypatch.setattr(launch, "GitHub", Hub)
    for name, value in (("GITHUB_REPOSITORY", "o/r"), ("GITHUB_TOKEN", "t"), ("GITHUB_SHA", "c" * 40)):
        monkeypatch.setenv(name, value)


def gate(plan):
    return launch.main(["gate", "--workspace", "default", "--plan", str(plan)])


def said(person, edited=False):
    wanted = override.code_for(evaluate(json.loads(REMOVED.read_text()), DEAL.expected), "default")
    return {"user": {"type": "User", "login": person}, "body": f"/launchproof override {wanted} hotfix for an outage",
            "created_at": "2027-01-05T10:00:00Z", "updated_at": "2027-01-05T11:00:00Z" if edited else "2027-01-05T10:00:00Z"}


def test_a_lost_tag_stops_the_deploy_and_says_so(capsys):
    assert gate(REMOVED) == 1
    assert "Deploy stopped" in Hub.posted[0] and "/launchproof override" in Hub.posted[0]
    assert "::error::" in capsys.readouterr().out


def test_an_approvers_override_lets_it_through():
    Hub.said = [said(DEAL.approvers[0])]
    assert gate(REMOVED) == 0 and not Hub.posted


@pytest.mark.parametrize("comment", [said("a-stranger"), said(DEAL.approvers[0], edited=True)])
def test_other_overrides_are_ignored(comment):
    Hub.said = [comment]
    assert gate(REMOVED) == 1


def test_a_push_without_a_pull_request_is_stopped():
    Hub.pull = None
    assert gate(REMOVED) == 1 and not Hub.posted


def test_a_tagged_plan_continues(tmp_path):
    plan = json.loads(REMOVED.read_text())
    for change in plan["resource_changes"]:
        change["change"]["after"] = {**(change["change"].get("after") or {}), "tags": {DEAL.expected.key: DEAL.expected.value}}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    assert gate(tmp_path / "plan.json") == 0 and not Hub.posted


def test_an_unreadable_plan_never_continues(tmp_path):
    (tmp_path / "plan.json").write_text("{}")
    assert gate(tmp_path / "plan.json") == 2


def test_the_approvers_list_limits_overrides(monkeypatch):
    Hub.said = [said(DEAL.approvers[0])]
    monkeypatch.setenv("LP_APPROVERS", "someone-else")
    assert gate(REMOVED) == 1
    monkeypatch.setenv("LP_APPROVERS", f"someone-else, {DEAL.approvers[0].upper()}")
    assert gate(REMOVED) == 0


def test_a_client_role_reaches_only_its_own_deals_and_records():
    template = json.loads((ROOT / "aws" / "client-role.json").read_text())
    policy = template["Resources"]["ClientRole"]["Properties"]["Policies"][0]["PolicyDocument"]
    by_sid = {s["Sid"]: s for s in policy["Statement"]}
    assert by_sid["OwnDeals"]["Resource"] != "*"
    assert all("${Client}/" in r["Fn::Sub"] for r in by_sid["OwnRecords"]["Resource"])
    assert "StringLike" in by_sid["FindOwnRecords"]["Condition"]


def tagged(tmp_path, value):
    plan = json.loads(REMOVED.read_text())
    for change in plan["resource_changes"]:
        change["change"]["after"] = {**(change["change"].get("after") or {}), "tags": {DEAL.expected.key: value}}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    return tmp_path / "plan.json"


def test_a_config_changed_with_terraform_is_ignored_even_on_later_pushes(tmp_path):
    other = "ra-zzz999zzz999z"
    Hub.pull = None  # pushed straight to main: the commit's own files decide
    commit(toml=CONFIG.read_text().replace(DEAL.expected.value, other), tf="# new tag")
    assert gate(tagged(tmp_path, other)) == 1
    commit(tf="# an unrelated push")
    assert gate(tagged(tmp_path, other)) == 1
    assert gate(tagged(tmp_path, DEAL.expected.value)) == 0


def test_a_config_changed_on_its_own_counts(tmp_path):
    other = "ra-zzz999zzz999z"
    Hub.pull = None
    commit(toml=CONFIG.read_text().replace(DEAL.expected.value, other))
    commit(tf="# new tag")
    assert gate(tagged(tmp_path, other)) == 0


def test_the_whole_pull_request_is_looked_at(tmp_path):
    other = "ra-zzz999zzz999z"
    commit(toml=CONFIG.read_text().replace(DEAL.expected.value, other))  # rebase-merged: its own commit
    Hub.changed[git("rev-parse", "HEAD")] = [".launchproof.toml", "infra/main.tf"]
    assert gate(tagged(tmp_path, other)) == 1
