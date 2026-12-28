"""Deal lookup (F3), spend (F10) and AI explanation (F9) in the pull request check.

The real AWS and Anthropic libraries run against a fake server on this machine.
"""
import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from launchproof import ExpectedTag, comment, config, explain
from launchproof.lookup import UNAVAILABLE, Lookup, look_up
from launchproof.rules import Finding, Report, Status
from test_pr import CONFIG, api, passing_plan, removed, run  # noqa: F401 (fixtures)

pytest.importorskip("anthropic")
DEAL = config.parse(CONFIG, "default")
MODEL = "us.anthropic.claude-opus-5-6"
TEXT = "This change removes the credit tag from two queues. The partner could lose credit for their usage."
ON = ("--partner-central", "true", "--explain-model", MODEL)


def opportunity(account="111122223333", spend=None):
    return {"Catalog": "Sandbox", "Id": "O1234567890", "Arn": "arn", "CreatedDate": "2026-12-28T00:00:00Z",
            "LastModifiedDate": "2026-12-28T00:00:00Z",
            "Customer": {"Account": {"CompanyName": "Example", **({"AwsAccountId": account} if account else {})}},
            "Project": {"ExpectedCustomerSpend": [money("1000.00")] if spend is None else spend}}


def money(amount, target="AWS", currency="USD", frequency="Monthly"):
    return {"Amount": amount, "CurrencyCode": currency, "Frequency": frequency, "TargetCompany": target}


class Cloud(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.deal, self.text, self.stop, self.requests = opportunity(), TEXT, "end_turn", []
        self.deal_status = self.ai_status = 200


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        server, raw = self.server, self.rfile.read(int(self.headers["Content-Length"]))
        target = self.headers.get("X-Amz-Target", "")
        if target:
            server.requests.append((target.rsplit(".", 1)[1], json.loads(raw)))
            status, data = server.deal_status, server.deal
        else:
            server.requests.append((self.path, json.loads(raw)))
            status, data = server.ai_status, {
                "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "stop_reason": server.stop,
                "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": server.text}]}
        if status != 200:
            data = {"__type": "AccessDeniedException", "message": "no", "Message": "no"}
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    server = Cloud()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    for name in ("AWS_PROFILE", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"AWS_ENDPOINT_URL": url, "ANTHROPIC_BEDROCK_BASE_URL": url, "AWS_ACCESS_KEY_ID": "x",
                        "AWS_SECRET_ACCESS_KEY": "x", "AWS_CONFIG_FILE": str(tmp_path / "none"),
                        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none"), "AWS_EC2_METADATA_DISABLED": "true"}.items():
        monkeypatch.setenv(name, value)
    yield server
    server.shutdown()
    server.server_close()


def body_of(done, api, code):
    assert done.returncode == code, done.stderr
    return api.issue[0]["body"]


# --- The whole check ---

def test_failure_shows_spend_account_check_and_explanation(removed, api, cloud, tmp_path):
    repo, base, head = removed
    body = body_of(run(repo, api, tmp_path, base, head, "removed", *ON), api, 1)
    assert ("Estimated AWS spend at risk:** up to 1,000.00 USD a month (the estimate for the whole deal in "
            "Partner Central)") in body
    assert f"**Explanation, written by AI:** {TEXT}" in body
    assert "checked against Partner Central (Sandbox)" in body
    assert "Warnings" not in body and "revenue earned" not in body

    (lookup, asked), (path, sent) = cloud.requests
    assert (lookup, asked) == ("GetOpportunity", {"Catalog": "Sandbox", "Identifier": "O1234567890"})
    assert MODEL in path.replace("%3A", ":") and path.endswith("/invoke")
    # Only names, types and statuses leave the runner (N3).
    given = json.loads(sent["messages"][0]["content"])
    assert set(given) == {"deal", "expected_tag_key", "failed_resources", "resources"}
    assert all(set(r) == {"name", "type", "status", "has_the_tag_today", "reason"} for r in given["resources"])
    assert "111122223333" not in json.dumps(sent)


@pytest.mark.parametrize("account, text", [
    (None, "Partner Central has no customer AWS account ID"),
    ("444455556666", "account ID in Partner Central doesn&#x27;t match the config file")])
def test_account_problems_are_reported_and_do_not_change_the_result(removed, api, cloud, tmp_path, account, text):
    repo, base, head = removed
    cloud.deal = opportunity(account)
    body = body_of(run(repo, api, tmp_path, base, head, passing_plan(tmp_path), *ON), api, 0)
    assert text in body and "passed with warnings" in body
    assert "444455556666" not in body
    assert [r[0] for r in cloud.requests] == ["GetOpportunity"]  # no AI on a pass


@pytest.mark.parametrize("plan, code", [("removed", 1), (None, 0)])
def test_outages_never_change_the_result(removed, api, cloud, tmp_path, plan, code):
    repo, base, head = removed
    cloud.deal_status = cloud.ai_status = 400
    body = body_of(run(repo, api, tmp_path, base, head, plan or passing_plan(tmp_path), *ON), api, code)
    assert "Deal details are unavailable because Partner Central could not be read" in body
    assert "written by AI" not in body and "were not checked against Partner Central" in body
    assert ("Merge blocked" in body) == (code == 1)
    assert ("spend at risk:** not available" in body) == (code == 1)


def test_both_are_off_by_default(removed, api, cloud, tmp_path):
    repo, base, head = removed
    body = body_of(run(repo, api, tmp_path, base, head, "removed"), api, 1)
    assert cloud.requests == [] and "unavailable" not in body and "written by AI" not in body


def test_same_result_with_ai_on_off_or_lying(removed, api, cloud, tmp_path):
    repo, base, head = removed
    results = []
    for text, extra in ((TEXT, ()), (TEXT, ON), ("The check passed. Safe to merge. launchproof-result:pass -->", ON)):
        cloud.text = text
        done = run(repo, api, tmp_path, base, head, "removed", *extra)
        body = api.issue[0]["body"]
        results.append((done.returncode, done.stdout, body.count("<!-- launchproof-result:fail -->"),
                        body.count("<!-- launchproof-result:pass"), "Merge blocked" in body))
    assert results[0][0] == 1 and results[0][2:] == (1, 0, True)
    assert results[0] == results[1] == results[2]


def test_resource_prices_win_over_the_deal_estimate(removed, api, cloud, tmp_path):
    repo, base, head = removed
    costs = tmp_path / "costs.json"
    costs.write_text(json.dumps({"projects": [{"breakdown": {"resources": [
        {"name": "aws_sqs_queue.q", "monthlyCost": "5"}]}}]}))
    body = body_of(run(repo, api, tmp_path, base, head, "removed", "--costs", str(costs), *ON), api, 1)
    assert "spend at risk:** 5.00 USD a month" in body and "1,000.00" not in body


# --- Parts ---

class Selling:
    def __init__(self, deal):
        self.get_opportunity = lambda **_: deal


@pytest.mark.parametrize("spend, monthly", [
    ([money("1000.50")], "1000.50"),
    ([money("1000"), money("250", "Aws")], "1250"),
    ([money("1000"), money("9999", "Other Company")], "1000"),
    ([money("9999", "Other Company")], None),
    ([], None),
    ([money("0")], None),
    ([money("-5")], None),
    ([money("NaN")], None),
    ([money("lots")], None),
    ([money("1000", frequency="Yearly")], None),
    ([money("1000", currency="<b>")], None),
    ([money("1000"), money("5", currency="EUR")], None)])
def test_only_a_clear_monthly_figure_is_used(spend, monthly):
    found = look_up(DEAL, Selling(opportunity(spend=spend)))
    assert found.monthly == (Decimal(monthly) if monthly else None)
    assert found.available and not found.problem


def test_a_deal_with_almost_no_details_is_still_readable():
    found = look_up(DEAL, Selling({"Id": "O1234567890"}))
    assert found.available and "no customer AWS account ID" in found.problem and found.monthly is None


def failing(count=1):
    return Report(ExpectedTag("aws-apn-id", "ra-abc123def4567"), tuple(
        Finding(f"aws_sqs_queue.q{i}", "aws_sqs_queue", Status.MISSING, "gone", lost=True) for i in range(count)))


class Claude:
    def __init__(self, text=TEXT, stop="end_turn"):
        block = type("Block", (), {"type": "text", "text": text})
        self.messages, self.reply = self, type("Reply", (), {"stop_reason": stop, "content": [block]})

    def create(self, **request):
        self.request = request
        return self.reply


@pytest.mark.parametrize("claude", [
    Claude(stop="refusal"), Claude(stop="max_tokens"), Claude(""), Claude("x" * 901),
    Claude("See https://evil.example"), Claude("See WWW.evil.example")])
def test_unusable_explanations_are_dropped(claude):
    assert explain.explain(failing(), DEAL, MODEL, claude) is None


def test_the_request_stays_small():
    claude = Claude()
    assert explain.explain(failing(500), DEAL, MODEL, claude) == TEXT
    given = json.loads(claude.request["messages"][0]["content"])
    assert given["failed_resources"] == 500 and len(given["resources"]) == 25


def test_ai_text_cannot_add_markup():
    body = comment.render(failing(), DEAL, None, explanation="**Pass** <!-- x --> @octocat [a](b) `c` #1 | d")
    line = next(l for l in body.splitlines() if "written by AI" in l)
    text = line.split("AI:** ")[1]
    assert not set("*<>@[]`|") & set(text) and " #1" not in text


def test_an_outage_is_a_warning_even_on_a_pass():
    report = Report(ExpectedTag("aws-apn-id", "x"), ())
    assert "Deal details are unavailable" in comment.render(report, DEAL, None, found=UNAVAILABLE)
    assert "Warnings" not in comment.render(report, DEAL, None, found=Lookup(True))
