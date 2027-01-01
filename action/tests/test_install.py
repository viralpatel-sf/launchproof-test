"""The short install: one reusable workflow, two caller files and the customer account stack."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED = (ROOT.parent / ".github" / "workflows" / "client.yml").read_text()
CALLERS = [(ROOT / "examples" / "simple" / name).read_text() for name in ("launchproof.yml", "launchproof-watch.yml")]


def test_every_action_is_pinned_to_a_full_commit():
    used = re.findall(r"uses: (\S+)", SHARED)
    assert used and all(re.search(r"@[0-9a-f]{40}$", u) for u in used)


def test_every_command_of_the_separate_examples_is_offered():
    wanted = set()
    for path in (ROOT / "examples").glob("launchproof*.yml"):
        wanted |= set(re.findall(r"command: (\w+)", path.read_text()))
    assert set(re.findall(r"command: (\w+)", SHARED)) == wanted - {"overview"}


def test_callers_grant_what_the_jobs_ask_for():
    asked = set(re.findall(r"^      ([a-z-]+): write", SHARED, re.M))
    for caller in CALLERS:
        assert asked <= set(re.findall(r"^  ([a-z-]+): write", caller, re.M))


def test_comment_and_fork_guards_are_kept():
    assert SHARED.count("github.event.comment.author_association") == 2
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in SHARED


def test_customer_roles_never_trust_every_branch():
    roles = json.loads((ROOT / "aws" / "client-account.json").read_text())["Resources"]
    subjects = [roles[name]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]["StringEquals"]
                ["token.actions.githubusercontent.com:sub"]["Fn::Sub"] for name in ("PlanRole", "DeployRole")]
    assert subjects == ["repo:${Repository}:pull_request", "repo:${Repository}:environment:${Environment}"]
