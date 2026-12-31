"""The check before the apply. It uses a stand-in GitHub client, so it needs no server."""
import json
from pathlib import Path

import pytest

from launchproof import config, launch, override
from launchproof.rules import evaluate

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "examples" / "launchproof.toml"
REMOVED = ROOT / "tests" / "fixtures" / "removed.json"
DEAL = config.parse(CONFIG.read_text(), "default")


class Hub:
    pull, said, posted = 7, [], []

    def __init__(self, *args):
        pass

    def merged_pull(self, commit):
        return Hub.pull

    def comments(self, pull):
        return Hub.said

    def comment(self, pull, body):
        Hub.posted.append(body)


@pytest.fixture(autouse=True)
def hub(monkeypatch):
    Hub.pull, Hub.said, Hub.posted = 7, [], []
    monkeypatch.setattr(launch, "GitHub", Hub)
    for name, value in (("GITHUB_REPOSITORY", "o/r"), ("GITHUB_TOKEN", "t"), ("GITHUB_SHA", "c" * 40)):
        monkeypatch.setenv(name, value)


def gate(plan):
    return launch.main(["gate", "--workspace", "default", "--config", str(CONFIG), "--plan", str(plan)])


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
