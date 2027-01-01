"""One page that lists every deal as covered, at risk or missing an account ID (F23)."""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Optional

from . import comment, config, parallel
from .agent import catalog
from .evidence import MISSING, VERIFIED

STALE = timedelta(days=7)


class Group(Enum):
    RISK = "At risk"
    ACCOUNT = "Missing an account ID"
    COVERED = "Covered"


@dataclass
class Row:
    opportunity_id: str
    name: str
    company: str
    stage: str
    group: Group = Group.RISK
    notes: list[str] = field(default_factory=list)
    pulls: list[tuple[str, int, bool]] = field(default_factory=list)  # repository, number, failing
    # Each step is "done", "broken" or "waiting".
    check: str = "waiting"
    live: str = "waiting"
    launched: str = "waiting"


def record(text: str, deals: Any, github: Any, now: datetime) -> list[str]:
    """Saves what only this repository can see: its deals and failing pull requests.
    It reads nothing from Partner Central, so it is safe in a customer's repository."""
    names = config.workspaces(text)
    parsed = [config.parse(text, name) for name in names]
    failing = github.failing_pulls({name: comment.marker(name) for name in names})
    for deal in parsed:
        deals.save_check(github.repository, deal, failing[deal.workspace], now.isoformat(timespec="seconds"))
    return names


def run(text: str, selling: Any, deals: Any, github: Any, output: str, now: datetime) -> int:
    from .page import render, summary
    hide = config.hidden(text)
    names = record(text, deals, github, now)
    # A workspace taken out of this repository's config is no longer a deal here.
    known = [d for d in deals.load() if d["repository"] != github.repository or d["workspace"] in names]

    error, hidden = None, 0
    try:
        opportunities: Optional[list[dict]] = _opportunities(selling)
        # A deal with a repository always stays, so this can't hide lost credit.
        linked = {d["opportunity_id"] for d in known}
        shown = [o for o in opportunities if o["Id"] not in hide or o["Id"] in linked]
        opportunities, hidden = shown, len(opportunities) - len(shown)
    except Exception as problem:
        print(f"launchproof: Partner Central could not be read: {problem}", file=sys.stderr)
        opportunities, error = None, "Partner Central couldn't be reached, so no deal is shown as covered."
    rows = build(opportunities, known, now)
    with open(output, "w", encoding="utf-8") as handle:
        handle.write(render(rows, now, error, os.environ.get("GITHUB_SERVER_URL", "https://github.com"), hidden))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(summary(rows, error, hidden))
    print(f"{len(rows)} deals written to {output}")
    return 1 if error else 0


def _opportunities(selling: Any) -> list[dict]:
    ids, token = [], {}
    while True:
        page = selling.list_opportunities(Catalog=catalog(), MaxResults=100, **token)
        for item in page.get("OpportunitySummaries") or []:
            if (item.get("LifeCycle") or {}).get("Stage") != "Closed Lost":
                ids.append(item["Id"])
        if not page.get("NextToken"):
            # The list has no account ID, so each deal is read in full.
            return parallel.each(lambda i: selling.get_opportunity(Catalog=catalog(), Identifier=i), ids)
        token = {"NextToken": page["NextToken"]}


def build(opportunities: Optional[list[dict]], known: list[dict], now: datetime) -> list[Row]:
    """`opportunities` is None when Partner Central could not be read."""
    by_id: dict[str, list[dict]] = {}
    for deal in known:
        by_id.setdefault(deal["opportunity_id"], []).append(deal)
    rows = [_row(o, by_id.pop(o["Id"], []), now) for o in opportunities or []]
    for opportunity_id, places in by_id.items():
        row = _row({"Id": opportunity_id}, places, now, known=False)
        row.notes.append("Its Partner Central details are unavailable." if opportunities is None
                         else "Partner Central has no open deal with this ID. Check the config file.")
        rows.append(row)
    order = list(Group)
    return sorted(rows, key=lambda r: (order.index(r.group), r.name.lower(), r.opportunity_id))


def _row(opportunity: dict, places: list[dict], now: datetime, known: bool = True) -> Row:
    customer = (opportunity.get("Customer") or {}).get("Account") or {}
    account, stage = customer.get("AwsAccountId"), (opportunity.get("LifeCycle") or {}).get("Stage") or ""
    row = Row(opportunity["Id"], (opportunity.get("Project") or {}).get("Title") or opportunity["Id"],
              customer.get("CompanyName") or "", stage)
    row.launched = "done" if stage == "Launched" else "waiting"

    risks, waiting = [], []
    for place in places:
        repo, deploy = place["repository"], place.get("deploy")
        for number in place["failing"]:
            row.pulls.append((repo, number, True))
        if place["failing"]:
            count = len(place["failing"])
            risks.append(f"{'An open pull request' if count == 1 else f'{count} open pull requests'} would lose the tag. "
                         "Commit the suggested fix.")
        if deploy:
            if deploy["pull"] not in place["failing"]:
                row.pulls.append((repo, deploy["pull"], False))
            lost, good = deploy["results"].count(MISSING), deploy["results"].count(VERIFIED)
            total = len(deploy["results"])
            if lost or not good:
                risks.append(f"{lost or total} of {total} live resources {'have' if (lost or total) != 1 else 'has'} no confirmed tag. "
                             "Add the tag and deploy again.")
            elif good < total:
                row.notes.append(f"{good} of {total} live resources confirmed. AWS can't report tags for the rest.")
        else:
            waiting.append("No deploy has confirmed the tag yet.")
        if now - datetime.fromisoformat(place["checked_at"]) > STALE:
            waiting.append(f"{repo} was last checked on {_date(place['checked_at'])}. Run its report workflow.")
    if not places:
        waiting.append("No repository is linked to this deal. Add it to a .launchproof.toml file.")

    if places:
        row.check = "broken" if any(p["failing"] for p in places) else "done"
        live = [p["deploy"]["results"] if p.get("deploy") else None for p in places]
        if any(r is not None and (MISSING in r or VERIFIED not in r) for r in live):
            row.live = "broken"
        elif all(r is not None for r in live):
            row.live = "done"

    accounts = []
    if known and not re.fullmatch(r"[0-9]{12}", account or ""):
        accounts.append("Add the customer's AWS account ID in Partner Central.")
    elif known and any(p["account_id"] != account for p in places):
        accounts.append("The account ID in Partner Central doesn't match the config file. Correct whichever is wrong.")

    row.notes = risks + accounts + waiting + row.notes
    # Without proof that the tag is live, the credit is at risk.
    row.group = (Group.RISK if risks else Group.ACCOUNT if accounts
                 else Group.RISK if waiting or not known else Group.COVERED)
    return row


def _date(iso: str) -> str:
    when = datetime.fromisoformat(iso)
    return f"{when.day} {when:%B %Y}"
