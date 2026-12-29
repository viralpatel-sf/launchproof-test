"""Overview: status rules, then the whole command against fakes."""
import json
from datetime import timedelta
from html.parser import HTMLParser

import pytest

from launchproof import comment
from launchproof.overview import Group, build
from launchproof.page import headline, render
from test_launch import ACCOUNT, NOW, OPP, arn, checked, job, world  # noqa: F401


def opp(id=OPP, account=ACCOUNT, stage="Committed", title="Data platform", company="Example Corp"):
    return {"Id": id, "LifeCycle": {"Stage": stage}, "Project": {"Title": title},
            "Customer": {"Account": {"CompanyName": company, **({"AwsAccountId": account} if account else {})}}}


def place(id=OPP, failing=(), results=("verified",), pull=7, repo="o/r", age=0, account=ACCOUNT):
    return {"repository": repo, "workspace": "default", "opportunity_id": id, "account_id": account,
            "failing": list(failing), "checked_at": (NOW - timedelta(days=age)).isoformat(),
            "deploy": {"pull": pull, "deployed_at": "x", "results": list(results)} if results else None}


def one(opportunity, *places):
    (row,) = build([opportunity], list(places), NOW)
    return row


@pytest.mark.parametrize("opportunity, places, group, path", [
    (opp(), [place()], Group.COVERED, ("done", "done", "waiting")),
    (opp(stage="Launched"), [place()], Group.COVERED, ("done", "done", "done")),
    (opp(), [place(failing=[9])], Group.RISK, ("broken", "done", "waiting")),
    (opp(), [place(results=["verified", "missing"])], Group.RISK, ("done", "broken", "waiting")),
    (opp(), [place(results=["not verified"])], Group.RISK, ("done", "broken", "waiting")),
    (opp(account=None), [place()], Group.ACCOUNT, ("done", "done", "waiting")),
    (opp(account=None), [], Group.ACCOUNT, ("waiting", "waiting", "waiting")),
    (opp(account="999999999999"), [place()], Group.ACCOUNT, ("done", "done", "waiting")),
    (opp(account=None), [place(failing=[9])], Group.RISK, ("broken", "done", "waiting")),
    (opp(), [place(results=None)], Group.RISK, ("done", "waiting", "waiting")),
    (opp(), [], Group.RISK, ("waiting", "waiting", "waiting")),
    (opp(), [place(age=8)], Group.RISK, ("done", "done", "waiting")),
    (opp(), [place(), place(repo="o/two", results=None)], Group.RISK, ("done", "waiting", "waiting")),
    (opp(), [place(), place(repo="o/two", failing=[3])], Group.RISK, ("broken", "done", "waiting")),
])
def test_status_rules(opportunity, places, group, path):
    row = one(opportunity, *places)
    assert (row.group, (row.check, row.live, row.launched)) == (group, path)
    assert (row.group is Group.COVERED) == (not row.notes)


def test_every_reason_is_shown_when_a_deal_has_several():
    notes = " ".join(one(opp(account=None), place(failing=[9], results=["missing"])).notes)
    for text in ("open pull request would lose", "1 of 1 live resources", "AWS account ID"):
        assert text in notes


def test_outage_or_unknown_deal_is_never_covered():
    for opportunities in (None, []):
        (row,) = build(opportunities, [place()], NOW)
        assert row.group is Group.RISK and row.notes


def test_links_go_to_the_failing_and_the_deployed_pull_request():
    row = one(opp(), place(failing=[9], pull=7))
    page = render([row], NOW, None, "https://github.com")
    assert 'pull/9">o/r pull request 9</a> (failing)' in page and "pull request 7</a></li>" in page
    assert 'href="https://github.com/o/r/pull/9"' in page and 'href="https://github.com/o/r/pull/7"' in page


@pytest.mark.parametrize("groups, text", [
    ([], "no open deals"), ([Group.COVERED], "Your deal is covered"), ([Group.COVERED] * 2, "Every deal is covered"),
    ([Group.RISK, Group.COVERED], "1 of 2 deals is at risk"), ([Group.RISK] * 2, "2 of 2 deals are at risk"),
    ([Group.ACCOUNT, Group.COVERED], "1 deal needs an AWS")])
def test_headline(groups, text):
    rows = [one(opp()) for _ in groups]
    for row, group in zip(rows, groups):
        row.group = group
    assert text in headline(rows, None)


def test_page_is_well_formed_and_escapes_deal_names():
    evil = '<script>alert(1)</script>"&'
    page = render([one(opp(title=evil, company=evil), place(failing=[1]))], NOW, evil, "https://github.com")
    assert "<script" not in page
    stack = []

    class Check(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag != "meta":
                stack.append(tag)

        def handle_endtag(self, tag):
            assert stack.pop() == tag
    Check().feed(page)
    assert stack == []


# --- The whole command ---

@pytest.fixture
def deals(job, world, monkeypatch):  # noqa: F811
    """Fakes for the deal list and GitHub's open pull requests."""
    world.deals, world.open, world.pr_comments, world.offline = [opp()], [], {}, False

    def list_opportunities(**p):
        checked("partnercentral-selling", "ListOpportunities", p)
        assert p["Catalog"] == "Sandbox"
        if world.offline:
            raise OSError("down")
        start = int(p.get("NextToken", 0))
        page = {"OpportunitySummaries": [{"Id": d["Id"], "LifeCycle": d["LifeCycle"]} for d in world.deals[start:start + 1]]}
        return {**page, "NextToken": str(start + 1)} if start + 1 < len(world.deals) else page
    original = world.get_opportunity
    world.list_opportunities = list_opportunities
    world.get_opportunity = lambda **p: next((d for d in world.deals if d["Id"] == p["Identifier"]), None) or original(**p)

    def pages(self, path, query=""):
        if path == "/pulls":
            assert query == "state=open&"
            return iter([{"number": n} for n in world.open])
        if path.startswith("/issues/"):
            return iter(world.pr_comments.get(int(path.split("/")[2]), []))
        return iter(world.pulls)
    monkeypatch.setattr("launchproof.github.GitHub._pages", pages)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(job.dir / "summary.md"))
    return world


def view(job, now=NOW):  # noqa: F811
    code = job.run("overview", "--output", str(job.dir / "deals.html"), now=now)
    return code, (job.dir / "deals.html").read_text()


def failed(kind="Bot", result="fail"):
    return [{"user": {"type": kind}, "body": f"{comment.marker('default')}\n{comment.result_marker(result)}\ntext"}]


def test_deal_becomes_covered_after_a_deploy(job, deals):  # noqa: F811
    deals.deals = [opp()]
    assert "1 of 1 deal" in view(job)[1]
    deals.get_opportunity = lambda **p: {**opp(), "LastModifiedDate": NOW}
    assert job.request() == 0
    code, page = view(job)
    assert code == 0 and "Your deal is covered" in page and "/o/r/pull/7" in page
    assert "Your deal is covered" in (job.dir / "summary.md").read_text()


def test_deploy_with_a_missing_live_tag_shows_as_at_risk(job, deals):  # noqa: F811
    job.tagging.tags = {arn("q"): {}}
    assert job.request() == 1
    assert "at risk" in view(job)[1]


def test_open_failing_pull_request_shows_as_at_risk(job, deals):  # noqa: F811
    deals.open = [9, 10, 11]
    deals.pr_comments = {9: failed(), 10: failed(result="pass"), 11: failed(kind="User")}
    page = view(job)[1]
    assert "1 of 1 deals is at risk" in page or "1 of 1 deal is at risk" in page
    assert "/pull/9" in page and "/pull/10" not in page and "/pull/11" not in page


def test_lists_every_page_of_deals_but_not_closed_lost(job, deals):  # noqa: F811
    deals.deals = [opp(f"O{i}", title=f"Deal {i}") for i in range(3)] + [opp("O9", stage="Closed Lost", title="Gone")]
    page = view(job)[1]
    assert all(f"Deal {i}" in page for i in range(3)) and "Gone" not in page


def test_other_repositories_are_shown_and_removed_workspaces_are_not(job, deals):  # noqa: F811
    for repo, workspace, target in (("o/r", "old", "O5"), ("o/two", "default", "O6")):
        job.s3.objects[f"launchproof-overview/{repo}/{workspace}/check.json"] = json.dumps(
            {**place(target, repo=repo), "workspace": workspace}).encode()
    page = view(job)[1]
    assert "O6" in page and "O5" not in page


def test_partner_central_outage_fails_and_says_so(job, deals):  # noqa: F811
    deals.get_opportunity = lambda **p: {**opp(), "LastModifiedDate": NOW}
    job.request()
    deals.offline = True
    code, page = view(job)
    assert code == 1 and "couldn&#x27;t be reached" in page and 'class="covered"' not in page


def test_report_records_failing_pull_requests_without_partner_central(job, deals):  # noqa: F811
    deals.open, deals.pr_comments = [9], {9: failed()}
    deals.offline = True  # listing deals would raise
    assert job.run("report") == 0
    saved = json.loads(job.s3.objects["launchproof-overview/o/r/default/check.json"])
    assert saved["failing"] == [9]
    assert not (job.dir / "deals.html").exists()


def test_real_comments_carry_the_result_marker():
    assert comment.render_error("default", "x").startswith(failed(result="error")[0]["body"][:-4])
    assert comment.render_no_changes("default").startswith(failed(result="none")[0]["body"][:-4])


def test_only_the_three_statuses_in_the_requirements():
    assert [g.value for g in Group] == ["At risk", "Missing an account ID", "Covered"]


def test_outage_does_not_claim_a_loss():
    rows = build(None, [place()], NOW)
    assert headline(rows, "down") == "Deal details are unavailable right now"


def overview(job, deals, hide):  # noqa: F811
    path = job.dir / "c.toml"
    path.write_text(path.read_text() + f"\n[overview]\nhide = {hide}\n")
    return view(job)


def test_chosen_deals_are_hidden_and_counted(job, deals):  # noqa: F811
    deals.deals = [opp(), opp("O5", title="Old one"), opp("O6", title="Old two"), opp("O7", title="Kept")]
    code, page = overview(job, deals, '["O5", "O6"]')
    assert code == 0 and "Old one" not in page and "Old two" not in page and "Kept" in page
    assert "2 deals without a repository are hidden by the config file." in page and "of 2 deals" in page
    assert "2 deals without a repository are hidden" in (job.dir / "summary.md").read_text()


def test_a_deal_with_a_repository_cannot_be_hidden(job, deals):  # noqa: F811
    deals.deals = [opp()]
    page = overview(job, deals, f'["{OPP}"]')[1]
    assert OPP in page and "hidden by" not in page


@pytest.mark.parametrize("hide", ['"O5"', '["5"]', "[5]"])
def test_wrong_hide_list_is_an_error(job, deals, hide):  # noqa: F811
    path = job.dir / "c.toml"
    path.write_text(path.read_text() + f"\n[overview]\nhide = {hide}\n")
    assert job.run("overview", "--output", str(job.dir / "deals.html")) == 2  # could not run
