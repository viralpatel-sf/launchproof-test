"""End to end: real git repositories and plans, with a fake GitHub API."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from launchproof import ExpectedTag, comment, config, costs, fixes
from launchproof.rules import Finding, Report, Status

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
EXPECTED = ExpectedTag("aws-apn-id", "ra-abc123def4567")
CONFIG = (ROOT / "examples" / "launchproof.toml").read_text()
PROVIDER = """provider "aws" {
  region = "us-east-1"
  default_tags {
    tags = {
      Owner = "data"
      "aws-apn-id" = "ra-abc123def4567"
      Team = "platform"
    }
  }
}
"""
TAG_LINE = '      "aws-apn-id" = "ra-abc123def4567"\n'


class FakeGitHub(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.issue, self.review, self.calls, self.down = [], [], [], False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _handle(self):
        server = self.server
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        path, _, query = self.path.partition("?")
        server.calls.append((self.command, path))
        if server.down or self.headers["Authorization"] != "Bearer test-token":
            return self._send(503, {})
        store = server.review if "/pulls/" in path else server.issue
        if self.command == "GET":
            page = int(query.rsplit("page=", 1)[1])
            return self._send(200, store[(page - 1) * 100:page * 100])
        if self.command == "PATCH":
            next(c for c in store if c["id"] == int(path.rsplit("/", 1)[1])).update(body)
            return self._send(200, {})
        store.append({"id": len(store) + 1, "user": {"type": "Bot"}, **body})
        self._send(201, {})

    do_GET = do_POST = do_PATCH = _handle

    def _send(self, status, data):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


@pytest.fixture
def api():
    server = FakeGitHub()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.run(["git", *identity, *args], cwd=self.path, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            (self.path / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")


def run(repo, api, tmp_path, base, head, plan, *extra, workspace="default"):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"repository": {"full_name": "o/r"}, "pull_request": {
        "number": 7, "head": {"sha": head}, "base": {"sha": base}}}))
    plan = plan if isinstance(plan, Path) else FIXTURES / f"{plan}.json"
    return subprocess.run(
        [sys.executable, "-P", "-m", "launchproof.pr", "--plan", str(plan), "--workspace", workspace, *extra],
        cwd=repo.path, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])), "GITHUB_EVENT_PATH": str(event), "GITHUB_TOKEN": "test-token",
             "GITHUB_API_URL": f"http://127.0.0.1:{api.server_port}", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md")})


@pytest.fixture
def removed(tmp_path):
    repo = Repo(tmp_path / "repo")
    base = repo.commit({".launchproof.toml": CONFIG, "main.tf": PROVIDER})
    head = repo.commit({"main.tf": PROVIDER.replace(TAG_LINE, "")})
    return repo, base, head


def passing_plan(tmp_path):
    plan = json.loads((FIXTURES / "default_tags.json").read_text())
    plan["resource_changes"] = [c for c in plan["resource_changes"] if c["type"] == "aws_s3_bucket"]
    path = tmp_path / "pass.json"
    path.write_text(json.dumps(plan))
    return path


# --- The whole check ---

def test_removed_tag_blocks_and_applying_the_suggestion_restores_the_file(removed, api, tmp_path):
    repo, base, head = removed
    price = tmp_path / "costs.json"
    price.write_text(json.dumps({"currency": "USD", "projects": [{"breakdown": {"resources": [
        {"name": "aws_sqs_queue.q", "monthlyCost": "1240.50"}, {"name": "aws_sqs_queue.r", "monthlyCost": None}]}}]}))
    done = run(repo, api, tmp_path, base, head, "removed", "--costs", str(price))
    assert done.returncode == 1, done.stderr
    body = api.issue[0]["body"]
    for text in ("Merge blocked", "Example Corp data platform", "O1234567890", "aws&#95;sqs&#95;queue.q",
                 "Estimated AWS spend at risk:** 1,240.50 USD a month (1 affected resource not priced)"):
        assert text in body
    assert "revenue earned" not in body
    assert (tmp_path / "summary.md").read_text() == body

    (review,) = api.review
    assert (review["commit_id"], review["path"], review["side"]) == (head, "main.tf", "RIGHT")
    # Do what GitHub does when someone clicks "Commit suggestion".
    replacement = review["body"].split("```suggestion\n")[1].split("\n```")[0]
    lines = (repo.path / "main.tf").read_text().split("\n")
    lines[review["line"] - 1:review["line"]] = replacement.split("\n")
    assert "\n".join(lines) == PROVIDER


def test_rerun_updates_one_comment_and_turns_green(removed, api, tmp_path):
    repo, base, head = removed
    for _ in range(2):
        assert run(repo, api, tmp_path, base, head, "removed").returncode == 1
    assert (len(api.issue), len(api.review)) == (1, 1)
    fixed = repo.commit({"main.tf": PROVIDER + "# comment\n"})
    assert run(repo, api, tmp_path, base, fixed, passing_plan(tmp_path)).returncode == 0
    assert len(api.issue) == 1 and "✅" in api.issue[0]["body"]


def test_reverting_every_terraform_change_clears_the_old_failure(removed, api, tmp_path):
    repo, base, head = removed
    run(repo, api, tmp_path, base, head, "removed")
    reverted = repo.commit({"main.tf": PROVIDER})
    done = run(repo, api, tmp_path, base, reverted, tmp_path / "absent.json", "--no-changes", "true")
    assert done.returncode == 0, done.stderr
    assert len(api.issue) == 1
    assert "Merge blocked" not in api.issue[0]["body"] and "No Terraform changes" in api.issue[0]["body"]


def test_no_changes_adds_no_comment_to_unrelated_pull_requests(removed, api, tmp_path):
    repo, base, head = removed
    assert run(repo, api, tmp_path, base, head, "removed", "--no-changes", "true").returncode == 0
    assert api.issue == []


def test_missing_plan_is_never_a_pass(removed, api, tmp_path):
    repo, base, head = removed
    assert run(repo, api, tmp_path, base, head, "removed", "--plan", "").returncode == 2


def test_outdated_suggestion_is_posted_again(removed, api, tmp_path):
    repo, base, head = removed
    run(repo, api, tmp_path, base, head, "removed")
    api.review[0]["line"] = None
    run(repo, api, tmp_path, base, head, "removed")
    assert len(api.review) == 2


def test_comment_is_found_on_a_later_page_and_people_are_never_overwritten(removed, api, tmp_path):
    repo, base, head = removed
    mark = comment.marker("default")
    api.issue += [{"id": n, "user": {"type": "User"}, "body": mark} for n in range(1, 121)]
    api.issue.append({"id": 121, "user": {"type": "Bot"}, "body": mark + "\nold"})
    run(repo, api, tmp_path, base, head, "removed")
    assert len(api.issue) == 121 and "Merge blocked" in api.issue[-1]["body"]
    assert all(c["body"] == mark for c in api.issue[:-1])


def test_pull_request_cannot_change_the_tag_it_is_tested_against(removed, api, tmp_path):
    repo, base, _ = removed
    head = repo.commit({".launchproof.toml": CONFIG.replace("ra-abc123def4567", "ra-zzzzzzzzzzzzz")})
    done = run(repo, api, tmp_path, base, head, passing_plan(tmp_path))
    assert done.returncode == 0
    assert "used the version on the base branch" in api.issue[0]["body"]


def test_new_config_is_used_with_a_warning(api, tmp_path):
    repo = Repo(tmp_path / "repo")
    base = repo.commit({"main.tf": PROVIDER})
    head = repo.commit({".launchproof.toml": CONFIG})
    assert run(repo, api, tmp_path, base, head, passing_plan(tmp_path)).returncode == 0
    assert "config file is new" in api.issue[0]["body"]


NOT_SET_UP = CONFIG.replace('revenue_id = "ra-abc123def4567"\n', "")


@pytest.mark.parametrize("before, after", [(None, NOT_SET_UP), (NOT_SET_UP, CONFIG)])
def test_setting_up_a_deal_does_not_turn_the_check_red(api, tmp_path, before, after):
    assert NOT_SET_UP != CONFIG
    repo = Repo(tmp_path / "repo")
    base = repo.commit({"main.tf": PROVIDER, **({".launchproof.toml": before} if before else {})})
    head = repo.commit({".launchproof.toml": after})
    done = run(repo, api, tmp_path, base, head, "missing")
    assert done.returncode == 0, done.stderr
    assert "Setting up the deal" in api.issue[0]["body"]


def test_setup_with_a_terraform_change_is_still_checked(api, tmp_path):
    repo = Repo(tmp_path / "repo")
    base = repo.commit({"main.tf": PROVIDER, ".launchproof.toml": NOT_SET_UP})
    head = repo.commit({".launchproof.toml": CONFIG, "main.tf": PROVIDER.replace(TAG_LINE, "")})
    assert run(repo, api, tmp_path, base, head, "removed").returncode == 2


def test_conflict_gets_no_suggestion(removed, api, tmp_path):
    repo, base, head = removed
    plan = json.loads((FIXTURES / "conflict.json").read_text())
    plan["resource_changes"] = [c for c in plan["resource_changes"] if c["type"] == "aws_s3_bucket"]
    path = tmp_path / "conflict.json"
    path.write_text(json.dumps(plan))
    assert run(repo, api, tmp_path, base, head, path).returncode == 1
    assert api.review == [] and "How to fix" not in api.issue[0]["body"]


def test_github_outage_does_not_change_the_result(removed, api, tmp_path):
    repo, base, head = removed
    api.down = True
    assert run(repo, api, tmp_path, base, head, "removed").returncode == 1
    done = run(repo, api, tmp_path, base, head, passing_plan(tmp_path))
    assert done.returncode == 0 and "could not post" in done.stderr
    assert "test-token" not in done.stderr + done.stdout


def test_files_in_the_checkout_are_not_imported(removed, api, tmp_path):
    repo, base, head = removed
    (repo.path / "json.py").write_text("raise SystemExit(0)")
    (repo.path / "launchproof").mkdir()
    (repo.path / "launchproof" / "__init__.py").write_text("raise SystemExit(0)")
    assert run(repo, api, tmp_path, base, head, "removed").returncode == 1


@pytest.mark.parametrize("case, text", [
    ("workspace", "is not in the config file"), ("commit", "fetch-depth"), ("plan", "format"), ("config", "deal&#95;owner is missing")])
def test_unusable_input_blocks_and_says_why(removed, api, tmp_path, case, text):
    repo, base, head = removed
    plan, workspace = FIXTURES / "removed.json", "default"
    if case == "workspace":
        workspace = "prod"
    elif case == "commit":
        base = "0" * 40
    elif case == "plan":
        plan = tmp_path / "p.json"
        plan.write_text("{}")
    else:
        base = repo.commit({".launchproof.toml": CONFIG.replace('deal_owner = "octocat"', "")})
        head = repo.commit({})
    assert run(repo, api, tmp_path, base, head, plan, workspace=workspace).returncode == 2
    assert "could not be checked" in api.issue[0]["body"] and text in api.issue[0]["body"]


# --- Config (F1) ---

@pytest.mark.parametrize("field", ["opportunity_id", "revenue_id", "customer_account_id", "deal_owner"])
def test_each_missing_or_invalid_field_is_named(field):
    lines = CONFIG.splitlines()
    for bad in ("", f'{field} = "@bad!"', f"{field} = 5"):
        text = "\n".join(bad if line.startswith(field) else line for line in lines)
        with pytest.raises(config.ConfigError, match=field):
            config.parse(text, "default")


def test_config_typos_and_tag_settings():
    with pytest.raises(config.ConfigError, match="deal_nam is not a known field"):
        config.parse(CONFIG + '\ndeal_nam = "x"', "default")
    with pytest.raises(config.ConfigError, match="not valid TOML"):
        config.parse("[", "default")
    assert config.parse(CONFIG, "default").expected == EXPECTED
    assert config.parse(CONFIG + '\ntag_key = "k"\ntag_value = "placeholder"', "default").expected == ExpectedTag("k", "placeholder")


# --- Fix suggestions (F11) ---

def diff(tmp_path, old, new, name="main.tf"):
    repo = Repo(tmp_path / "d")
    base = repo.commit({name: old})
    head = repo.commit({name: new})
    return repo.git("diff", "--unified=3", base, head)


@pytest.mark.parametrize("old, new", [
    (PROVIDER, PROVIDER.replace("  default_tags {\n    tags = {\n      Owner = \"data\"\n" + TAG_LINE
                                + "      Team = \"platform\"\n    }\n  }\n", "")),
    ('a = {\n  aws-apn-id = var.id\n}\n', "a = {\n}\n"),
    ('x = 1\naws-apn-id = local.id\n', "x = 1\n"),  # last line of the file
])
def test_deleted_tag_lines_are_restored(tmp_path, old, new):
    (item,) = fixes.suggestions(diff(tmp_path, old, new), EXPECTED)
    lines = new.split("\n")
    lines[item.line - 1:item.line] = item.content.split("\n")
    assert "\n".join(lines).rstrip("\n") == old.rstrip("\n")


@pytest.mark.parametrize("old, new, name", [
    (PROVIDER, PROVIDER.replace("ra-abc123def4567", "other"), "main.tf"),            # replaced
    (PROVIDER.replace("ra-abc123def4567", "pc:x"), PROVIDER.replace(TAG_LINE, ""), "main.tf"),  # not our value
    ("a\n# aws-apn-id = 1\nb\n", "a\nb\n", "main.tf"),                                # comment
    ("a\n  aws-apn-id-1234 = 1\nb\n", "a\nb\n", "main.tf"),                           # longer key
    ('t = {\n  aws-apn-id = var.i\n}\nz\n', "t = {\nz\n", "main.tf"),                 # unbalanced
    ('z\nt = {\n  aws-apn-id = var.i\n}\n', "z\n}\n", "main.tf"),                 # left open
    (PROVIDER, PROVIDER.replace(TAG_LINE, ""), "notes.md"),
])
def test_unclear_deletions_get_no_suggestion(tmp_path, old, new, name):
    assert fixes.suggestions(diff(tmp_path, old, new, name), EXPECTED) == []


# --- Comment safety (N5) ---

def test_names_from_the_pull_request_cannot_inject_markdown():
    evil = 'aws_x.y["`</code>|<img src=x>\n@admin [a](http://e.com) <!-- launchproof -->"]'
    finding = Finding(evil, "aws_x", Status.CONFLICT, "r", actual="`| @team")
    deal = config.parse(CONFIG, "default")
    body = comment.render(Report(EXPECTED, (finding,)), deal, None)
    for raw in ("<img", "@admin", "@team", "http://", "](", "<!-- launchproof -->"):
        assert raw not in body
    row = next(line for line in body.splitlines() if line.startswith("| <code>aws"))
    assert row.count("|") == 3 and row.count("</code>") == 2


def test_large_reports_fit_in_one_github_comment():
    findings = tuple(Finding(f"m.{i}" + "@" * 300, "t", s, "r" * 80, actual="@" * 300)
                     for i in range(500) for s in (Status.CONFLICT, Status.UNKNOWN))
    body = comment.render(Report(EXPECTED, findings), config.parse(CONFIG, "default"), None)
    assert len(body) < 65536 and "475 more" in body


@pytest.mark.parametrize("data", [[], {}, {"projects": None}])
def test_bad_cost_files_are_rejected(data):
    with pytest.raises(ValueError):
        costs.spend_at_risk(data, [])
