"""Setup (F2) and the monthly revenue share (F20, F21)."""
import threading
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from fake_revenue import Revenue
from launchproof import config, launch, revenue
from launchproof.revenue import Stop, open_month, record_share, set_up
from test_launch import ACCOUNT, CONFIG, NOW, OPP, VALUE, Job, World

NEW = CONFIG.replace(f'revenue_id = "{VALUE}"\n', "")
JAN = date(2027, 1, 1)


@pytest.fixture
def world():
    server = World()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def job(tmp_path, monkeypatch, world):
    made = Job(tmp_path, monkeypatch, world)
    monkeypatch.setattr("launchproof.revenue.time.sleep", made.sleeps.append)
    monkeypatch.setattr(record_share, "__defaults__", (lambda s: made.sleeps.append(s),))
    made.revenue.add(VALUE)
    world.stage = "Launched"
    return made


# --- Setup (F2) ---

def setup(job, text):
    path = job.dir / "c.toml"
    path.write_bytes(text.encode())
    return job.run("setup"), path.read_bytes().decode()


def test_setup_creates_the_id_and_keeps_the_rest_of_the_file(job):
    status, text = setup(job, NEW)
    deal = config.parse(text, "default")
    assert status == 0 and deal.revenue_id in job.revenue.ids
    assert text.replace(f'revenue_id = "{deal.revenue_id}"\n', "") == NEW


def test_setup_twice_creates_one_id(job):
    _, first = setup(job, NEW)
    before = list(job.revenue.ids)
    assert job.run("setup") == 0 and (job.dir / "c.toml").read_text() == first
    _, again = setup(job, NEW)  # even if the first config change was never merged
    assert again == first and list(job.revenue.ids) == before
    assert job.revenue.calls.count("CreateRevenueAttribution") == 1


def test_setup_checks_the_account_before_creating(job, world):
    world.account = "999999999999"
    status, text = setup(job, NEW)
    assert status == 1 and text == NEW and "CreateRevenueAttribution" not in job.revenue.calls


def test_setup_checks_the_other_fields_before_creating(job, capsys):
    status, text = setup(job, NEW.replace('deal_owner = "octocat"\n', ""))
    assert status == 1 and text != "" and job.revenue.calls == [] and "deal_owner is missing" in capsys.readouterr().err


def test_setup_never_replaces_an_id(job, capsys):
    status, text = setup(job, CONFIG.replace(VALUE, "ra-zzzzzzzzzzzzz"))
    assert status == 1 and "ra-zzzzzzzzzzzzz" in text and "AWS has no revenue ID" in capsys.readouterr().err
    assert "CreateRevenueAttribution" not in job.revenue.calls


def test_setup_stops_when_two_ids_match(job):
    job.revenue.add("ra-aaaaaaaaaaaaa", f"LaunchProof {OPP}")
    job.revenue.add("ra-bbbbbbbbbbbbb", f"LaunchProof {OPP}")
    assert setup(job, NEW) == (1, NEW)


@pytest.mark.parametrize("text", [
    NEW.replace("\n", "\r\n"),
    NEW.replace("[workspaces.default]", '[ workspaces."default" ] # main'),
    NEW.rstrip("\n").replace('\n# tag_value = "a different value, if the tag should not hold the revenue ID"', ""),
    NEW.replace(OPP, "O555").replace("workspaces.default", "workspaces.other") + "\n" + NEW,
    NEW + "\n" + NEW.replace("workspaces.default", "workspaces.other"),
])
def test_setup_edits_only_its_own_section(job, text):
    status, after = setup(job, text)
    assert status == 0 and config.parse(after, "default").revenue_id in job.revenue.ids
    assert after.count("revenue_id = ") == 1 and ("\r\n" in text) == ("\r\n" in after) and "\n\n\n" not in after


def test_setup_refuses_a_layout_it_cannot_edit(job):
    text = f'workspaces = {{ default = {{ opportunity_id = "{OPP}", customer_account_id = "{ACCOUNT}", deal_owner = "octocat" }} }}\n'
    assert setup(job, text) == (1, text) and job.revenue.calls == []


# --- Monthly share (F20, F21) ---

def test_owner_records_this_months_share(job, world):
    assert job.reply("/launchproof share 100") == 0
    entry = job.revenue.shares[0]
    assert (entry["EntityIdentifier"], entry["CustomerAwsAccountId"], entry["RevenueSharePercent"]) == (OPP, ACCOUNT, "100")
    assert (entry["EffectiveFrom"], entry["EffectiveUntil"]) == ("2027-01-01", "2027-01-31")
    said = world.comments[-1]
    assert "Revenue share created" in said and OPP in said and ACCOUNT in said and "2027-01" in said and "100%" in said
    assert [e["event"] for e in job.s3.log] == ["share_requested", "share_recorded"]
    assert job.s3.log[-1]["person"] == "octocat" and job.s3.log[-1]["percent"] == "100"


def test_over_100_shows_the_total_and_what_is_left(job, world):
    job.revenue.share(VALUE, "O222", "45.50")
    job.revenue.share(VALUE, "O333", "20")
    assert job.reply("/launchproof share 40") == 1
    said = world.comments[-1]
    assert "65.50%" in said and "34.50% is left" in said and "StartRevenueAttributionAllocationsTask" not in job.revenue.calls
    assert job.reply("/launchproof share 34.5") == 0 and "0.00% of this month is left" in world.comments[-1]


def test_other_months_and_inactive_shares_do_not_count(job):
    job.revenue.share(VALUE, "O222", "100", month="2026-12")
    job.revenue.share(VALUE, "O222", "100", status="INACTIVE")
    assert job.reply("/launchproof share 100") == 0


def test_same_command_twice_records_once(job, world):
    job.reply("/launchproof share 40")
    assert job.reply("/launchproof share 40.0%") == 0 and "already recorded" in world.comments[-1]
    assert job.revenue.calls.count("StartRevenueAttributionAllocationsTask") == 1


def test_a_new_percentage_updates_the_same_entry(job, world):
    job.reply("/launchproof share 40")
    assert job.reply("/launchproof share 90") == 0 and "updated" in world.comments[-1]
    assert [s["RevenueSharePercent"] for s in job.revenue.shares] == ["90"]


def test_an_inactive_entry_is_switched_back_on(job):
    job.revenue.share(VALUE, OPP, "50", status="INACTIVE")
    assert job.reply("/launchproof share 50") == 0
    assert [(s["RevenueSharePercent"], s["Status"]) for s in job.revenue.shares] == [("50", "ACTIVE")]


def test_another_customer_account_counts_toward_the_total(job, world):
    job.revenue.share(VALUE, OPP, "80", account="444455556666")
    assert job.reply("/launchproof share 30") == 1 and "20% is left" in world.comments[-1]


def test_share_recorded_by_someone_else_at_the_same_time(job, world):
    job.revenue.before_start = lambda: job.revenue.share(VALUE, "O222", "70")
    assert job.reply("/launchproof share 50") == 1
    assert "already have 70%" in world.comments[-1] and "30% is left" in world.comments[-1]


@pytest.mark.parametrize("stage", ["Committed", "Closed Lost"])
def test_only_a_launched_deal_can_have_a_share(job, world, stage):
    world.stage = stage
    assert job.reply("/launchproof share 100") == 1 and stage in world.comments[-1] and job.revenue.calls == []


def test_wrong_customer_account_stops_the_share(job, world):
    world.account = "999999999999"
    assert job.reply("/launchproof share 100") == 1 and job.revenue.calls == []


def test_nobody_else_can_record_a_share(job, world):
    assert job.reply("/launchproof share 100", person="mallory") == 0
    assert job.revenue.calls == [] and world.comments == [] and job.s3.log[-1]["event"] == "ignored_reply"


def test_owner_of_another_deal_cannot_record_this_one(job):
    (job.dir / "c.toml").write_text(CONFIG + CONFIG.replace("workspaces.default", "workspaces.other").replace("octocat", "hubot"))
    assert job.reply("/launchproof share 100 default", person="hubot") == 0 and job.revenue.calls == []


def test_two_deals_need_a_name(job, world):
    (job.dir / "c.toml").write_text(CONFIG + CONFIG.replace("workspaces.default", "workspaces.other"))
    assert job.reply("/launchproof share 100") == 0 and "which deal" in world.comments[-1] and job.revenue.calls == []
    assert job.reply("/launchproof share 100 2027-01 other") == 0 and job.s3.log[-1]["workspace"] == "other"


@pytest.mark.parametrize("text", ["share", "share all", "share -5", "share 50 but only if legal agrees", "share 33.333",
                                  "share 1000", "share 50 January"])
def test_unclear_commands_change_nothing(job, text):
    job.reply("/launchproof " + text)
    assert "StartRevenueAttributionAllocationsTask" not in job.revenue.calls


@pytest.mark.parametrize("percent", ["0", "0.00", "100.01", "999"])
def test_impossible_percentages(job, world, percent):
    assert job.reply(f"/launchproof share {percent}") == 1 and "at most 100%" in world.comments[-1]
    assert job.revenue.shares == []


@pytest.mark.parametrize("day, ok", [(7, True), (8, False)])
def test_last_month_locks_after_the_7th(job, world, day, ok):
    now = datetime(2027, 1, day, 23, 59, tzinfo=timezone.utc)
    assert job.reply("/launchproof share 100 2026-12", now=now) == (0 if ok else 1)
    assert bool(job.revenue.shares) == ok and ("locked" in world.comments[-1]) != ok
    if ok:
        assert job.revenue.shares[0]["EffectiveUntil"] == "2026-12-31"


@pytest.mark.parametrize("month", ["2026-11", "2027-02", "2027-13"])
def test_other_months_are_refused(month):
    with pytest.raises(Stop):
        open_month(month, date(2027, 1, 5))


def test_waits_for_aws_and_then_gives_up(job, world):
    job.revenue.pending = 2
    assert job.reply("/launchproof share 100") == 0 and job.sleeps == [5, 5]
    job.revenue.pending = 99
    assert job.reply("/launchproof share 50") == 1 and "still processing" in world.comments[-1]


def test_a_task_that_did_nothing_is_not_reported_as_recorded(job, world):
    job.revenue.on_task = lambda task: job.revenue.shares.clear() or task
    assert job.reply("/launchproof share 100") == 1 and "read back as recorded" in world.comments[-1]


def test_failed_task_shows_awss_reason(job, world):
    job.revenue.on_task = lambda task: {**task, "Status": "FAILED", "Description": "try later"}
    assert job.reply("/launchproof share 100") == 1 and "try later" in world.comments[-1]


def test_a_later_task_does_not_hide_the_result(job):
    job.revenue.on_task = lambda task: {**task, "TaskId": "raatask-other00000000", "Status": "IN_PROGRESS"}
    assert job.reply("/launchproof share 100") == 0


def test_unknown_revenue_id_is_explained(job, world):
    job.revenue.ids.clear()
    assert job.reply("/launchproof share 100") == 1 and "AWS has no revenue ID" in world.comments[-1]


def test_unexpected_error_is_reported_and_logged(job, world):
    job.revenue.before_start = lambda: 1 / 0
    assert job.reply("/launchproof share 100") == 2
    assert "not confirmed" in world.comments[-1] and job.s3.log[-1]["event"] == "share_failed"


def test_launch_comment_offers_the_next_step(job, world):
    world.stage = "Committed"
    job.request()
    job.reply(f"/launchproof approve {job.code}")
    assert "/launchproof share 100" in world.comments[-1] and job.revenue.shares == []
    assert job.reply("/launchproof share 100") == 0 and job.revenue.shares


def test_a_different_percentage_read_back_is_not_a_success(job, world):
    job.revenue.on_task = lambda task: job.revenue.shares[0].update(RevenueSharePercent="10") or task
    assert job.reply("/launchproof share 100") == 1 and "read back as recorded" in world.comments[-1]
