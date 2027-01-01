"""Runs on a schedule. Tells the pull request when its deal's stage changes (F19), and
warns the deal owner while last month's revenue share can still be recorded (F22).
Reads Partner Central and never changes it."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from . import comment, config
from .agent import catalog, catalog_label
from .comment import code
from .config import Deal
from .github import GitHub
from .revenue import has_share
from .store import Deals, Notes, Store


def run(text: str, aws: Any, github: GitHub, bucket: str, now: datetime) -> int:
    now = now.astimezone(timezone.utc)
    deals = [config.parse(text, name) for name in config.workspaces(text)]
    open_pulls = github.checked_pulls({d.workspace: comment.marker(d.workspace) for d in deals})
    s3, failed = aws.s3(), False
    deployed = {d["workspace"]: d["deploy"]["pull"] for d in Deals(s3, bucket).deploys(github.repository)}
    for deal in deals:
        try:
            _one(deal, open_pulls[deal.workspace], deployed.get(deal.workspace), aws, s3, github, bucket, now)
        except Exception as error:  # one deal's problem must not hide the others
            print(f"launchproof: {deal.workspace}: {type(error).__name__}: {error}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def _one(deal: Deal, open_pulls: list[int], deployed: int | None, aws: Any, s3: Any, github: GitHub, bucket: str,
         now: datetime) -> None:
    found = aws.selling().get_opportunity(Catalog=catalog(), Identifier=deal.opportunity_id)
    stage = (found.get("LifeCycle") or {}).get("Stage")
    if not stage:
        raise RuntimeError(f"Partner Central gave no stage for {deal.opportunity_id}")
    notes = Notes(s3, bucket, github.repository, deal.workspace)

    seen = notes.get("stage")
    state = {"opportunity_id": deal.opportunity_id, "stage": stage}
    if seen != state:
        if seen and seen["opportunity_id"] == deal.opportunity_id:
            for pull in sorted({*open_pulls, *([deployed] if deployed else [])}):
                mark = f"<!-- launchproof-deal:{comment.marker(deal.workspace)[17:33]} -->"
                github.upsert_comment(pull, mark, _stage_body(mark, deal, seen["stage"], stage, now))
                Store(s3, bucket, github.repository, pull, deals={deal.workspace: deal.opportunity_id}).log(
                    "stage_changed", "Partner Central", workspace=deal.workspace, before=seen["stage"], after=stage)
            print(f"{deal.workspace}: {seen['stage']} is now {stage}")
        notes.put("stage", state)  # last, so that a failed comment is tried again

    if stage == "Launched" and now.day <= 7:
        _remind(deal, deployed or max(open_pulls, default=None), aws, s3, github, bucket, notes, now)


def _remind(deal: Deal, pull: int | None, aws: Any, s3: Any, github: GitHub, bucket: str, notes: Notes,
            now: datetime) -> None:
    month = (now.replace(day=1) - timedelta(days=1)).date().replace(day=1)
    name = f"reminder-{month:%Y-%m}"
    if notes.get(name) or has_share(aws.revenue(), deal.revenue_id, deal.opportunity_id, deal.customer_account_id, month):
        return
    if pull is None:
        raise RuntimeError(f"{deal.opportunity_id} has no revenue share for {month:%Y-%m}, and there is no pull request "
                           "to warn its owner on. Record it by the 7th (UTC).")
    github.comment(pull, "\n".join([
        f"## ⏰ No revenue share for {month:%B %Y}", "",
        f"@{deal.deal_owner}, {code(deal.name)} has no revenue share for {month:%B %Y}. AWS locks that month after "
        f"{now:%B} 7 (UTC), and it can't be added later.", "",
        "To record it, reply with the share that belongs to this deal, for example:", "",
        f"```\n/launchproof share 100 {month:%Y-%m} {deal.workspace}\n```", "",
        "If the customer had no usage for this deal that month, you can ignore this. It's the only reminder."]))
    notes.put(name, {"sent_at": now.isoformat(timespec="seconds"), "pull": pull})
    Store(s3, bucket, github.repository, pull, deals={deal.workspace: deal.opportunity_id}).log("share_reminder", "launchproof", workspace=deal.workspace,
                                                   month=f"{month:%Y-%m}", owner=deal.deal_owner)


def _stage_body(mark: str, deal: Deal, before: str, after: str, now: datetime) -> str:
    return "\n".join([mark, f"## 🔄 {code(deal.name)} is now {code(after)}", "",
                      f"The deal's stage in Partner Central ({catalog_label()}) changed from {code(before)} to {code(after)}.", "",
                      f"<sub>{code(deal.opportunity_id)} · seen {now:%Y-%m-%d %H:%M} UTC</sub>"]) + "\n"
