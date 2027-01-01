"""Revenue IDs (F2) and the monthly share that links one to a Launched deal (F20, F21). Sandbox unless set to live (N1)."""
from __future__ import annotations

import calendar
import hashlib
import re
import time
import tomllib
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Callable, Optional

from . import config
from .agent import catalog

_PLACEHOLDER = "ra-0000000000000"


class Stop(RuntimeError):
    """A person must look at this. The message is shown to them."""


# --- Setup (F2) ---

def set_up(text: str, workspace: str, selling: Any, revenue: Any) -> tuple[str, str, bool]:
    """Returns the config text with a revenue ID in it, the ID, and whether it was created now."""
    if "revenue_id" in _entry(text, workspace):
        deal = config.parse(text, workspace)
        _attribution(revenue, deal.revenue_id)  # stops if AWS doesn't know it
        return text, deal.revenue_id, False
    draft = config.parse(_insert(text, workspace, _PLACEHOLDER), workspace)  # checks every other field first
    found = selling.get_opportunity(Catalog=catalog(), Identifier=draft.opportunity_id)
    account = ((found.get("Customer") or {}).get("Account") or {}).get("AwsAccountId")
    if account != draft.customer_account_id:
        raise Stop(f"Opportunity {draft.opportunity_id} has customer account {account or 'missing'}, "
                   f"but the config file has {draft.customer_account_id}. No revenue ID was created.")
    revenue_id, created = find_or_create(revenue, f"LaunchProof {draft.opportunity_id}")
    return _insert(text, workspace, revenue_id), revenue_id, created


def find_or_create(revenue: Any, name: str) -> tuple[str, bool]:
    """The name holds the deal's ID, so a second run finds the first run's revenue ID."""
    pages = revenue.get_paginator("list_revenue_attributions").paginate(Catalog=catalog())
    same = [a["Id"] for page in pages for a in page.get("RevenueAttributionSummaries") or [] if a.get("Name") == name]
    if len(same) > 1:
        raise Stop(f"There are {len(same)} revenue IDs named {name!r}: {', '.join(map(_short, same))}. "
                   "Add the right one to the config file by hand.")
    if same:
        return _short(same[0]), False
    made = revenue.create_revenue_attribution(
        Catalog=catalog(), Name=name, TenancyModel="SINGLE_TENANT",
        ClientToken=hashlib.sha256(name.encode()).hexdigest())  # two runs at once still make one ID
    return _short(made["Id"]), True


def _entry(text: str, workspace: str) -> dict[str, Any]:
    if workspace not in config.workspaces(text):
        raise config.ConfigError(f"workspace {workspace!r} is not in the config file")
    entry = tomllib.loads(text)["workspaces"][workspace]
    return entry if isinstance(entry, dict) else {}


def _insert(text: str, workspace: str, revenue_id: str) -> str:
    """Adds one line and keeps everything else, comments included."""
    lines, inside, after = text.splitlines(keepends=True), False, None
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            inside = _header(line) == ["workspaces", workspace]
            after = index if inside else after
        elif inside and re.match(r"\s*opportunity_id\s*=", line):
            after = index
    if after is not None:
        end = "\r\n" if lines[after].endswith("\r\n") else "\n"
        if not lines[after].endswith("\n"):
            lines[after] += end
        changed = "".join([*lines[:after + 1], f'revenue_id = "{revenue_id}"{end}', *lines[after + 1:]])
        wanted = tomllib.loads(text)
        wanted["workspaces"][workspace]["revenue_id"] = revenue_id
        try:
            if tomllib.loads(changed) == wanted:
                return changed
        except tomllib.TOMLDecodeError:
            pass
    raise Stop(f"The config file has a layout that can't be edited safely. Write the workspace as a "
               f"[workspaces.{workspace}] section, then run setup again.")


def _header(line: str) -> Optional[list[str]]:
    try:
        value: Any = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None
    path = []
    while isinstance(value, dict) and value:
        key, value = next(iter(value.items()))
        path.append(key)
    return path


# --- Monthly share (F20, F21) ---

@dataclass(frozen=True)
class Share:
    action: str  # created, updated or unchanged
    month: date
    percent: Decimal
    total: Decimal  # all deals on this revenue ID, this month


def open_month(text: Optional[str], today: date) -> date:
    """The first day of the month to record: this month, or last month until the 7th (UTC)."""
    this = today.replace(day=1)
    last = (this - timedelta(days=1)).replace(day=1)
    if not text or text == f"{this:%Y-%m}":
        return this
    if text != f"{last:%Y-%m}":
        raise Stop(f"Only this month ({this:%Y-%m}) can be recorded, or last month until the 7th.")
    if today.day > 7:
        raise Stop(f"{last:%Y-%m} was locked by AWS after the 7th, so its share can't be changed.")
    return last


def has_share(revenue: Any, revenue_id: str, opportunity_id: str, account_id: str, month: date) -> bool:
    own, _ = _shares(revenue, revenue_id, opportunity_id, account_id, month)
    return bool(own and own["Status"] == "ACTIVE")


def record_share(revenue: Any, revenue_id: str, opportunity_id: str, account_id: str, month: date, percent: Decimal,
                 sleep: Callable[[float], None] = time.sleep) -> Share:
    """Call only for a Launched deal, after its owner chose the percentage."""
    if not 0 < percent <= 100:
        raise Stop("The share must be more than 0% and at most 100%.")
    own, others = _shares(revenue, revenue_id, opportunity_id, account_id, month)
    if own and own["Status"] == "ACTIVE" and Decimal(own["RevenueSharePercent"]) == percent:
        return Share("unchanged", month, percent, others + percent)
    if others + percent > 100:
        raise Stop(_over(month, percent, others))
    change = {"Action": "UPDATE" if own else "CREATE", "EntityType": "OPPORTUNITY", "EntityIdentifier": opportunity_id,
              "CustomerAwsAccountId": account_id, "RevenueSharePercent": str(percent), "Status": "ACTIVE",
              "EffectiveFrom": str(month),
              "EffectiveUntil": str(month.replace(day=calendar.monthrange(month.year, month.month)[1]))}
    if own:
        change["RevenueAttributionAllocationId"] = own["RevenueAttributionAllocationId"]
    attribution = _attribution(revenue, revenue_id)
    task = revenue.start_revenue_attribution_allocations_task(
        Catalog=catalog(), RevenueAttributionIdentifier=revenue_id, ClientToken=str(uuid.uuid4()),
        RevenueAttributionRevision=attribution.get("LatestRevision") or attribution.get("Revision") or "1",
        RevenueShareAllocations=[change])
    for error in _wait(revenue, revenue_id, task["TaskId"], sleep):
        if error["ErrorCode"] == "ALLOCATION_CAP_EXCEEDED":  # someone else recorded a share meanwhile
            raise Stop(_over(month, percent, _shares(revenue, revenue_id, opportunity_id, account_id, month)[1]))
        raise Stop(f"AWS refused the share. {error['ErrorCode']}: {error['ErrorMessage']}")

    own, others = _shares(revenue, revenue_id, opportunity_id, account_id, month)  # believe AWS, not the task
    if not own or own["Status"] != "ACTIVE" or Decimal(own["RevenueSharePercent"]) != percent:
        raise Stop("AWS accepted the share, but it doesn't read back as recorded. Check it in Partner Central.")
    return Share("updated" if change["Action"] == "UPDATE" else "created", month, percent, others + percent)


def _over(month: date, percent: Decimal, others: Decimal) -> str:
    return (f"A {percent}% share would take {month:%Y-%m} above 100%. Other deals on this revenue ID already have "
            f"{others}%, so {max(Decimal(0), 100 - others)}% is left. Nothing was recorded.")


def _shares(revenue: Any, revenue_id: str, opportunity_id: str, account_id: str,
            month: date) -> tuple[Optional[dict[str, Any]], Decimal]:
    """This deal's entry for the month, if any, and the active total of all the others."""
    pages = revenue.get_paginator("list_revenue_attribution_allocations").paginate(
        Catalog=catalog(), RevenueAttributionIdentifier=revenue_id)
    own, others = [], Decimal(0)
    for page in pages:
        for entry in page["RevenueAttributionAllocationSummaries"]:
            if entry["EffectiveFrom"] != str(month):
                continue
            if _short(entry["EntityIdentifier"]) == opportunity_id and entry["CustomerAwsAccountId"] == account_id:
                own.append(entry)
            elif entry["Status"] == "ACTIVE":
                others += Decimal(entry["RevenueSharePercent"])
    own.sort(key=lambda entry: entry["Status"] != "ACTIVE")
    others += sum((Decimal(e["RevenueSharePercent"]) for e in own[1:] if e["Status"] == "ACTIVE"), Decimal(0))
    return (own[0] if own else None), others


def _attribution(revenue: Any, revenue_id: str) -> dict[str, Any]:
    from botocore.exceptions import ClientError
    try:
        return revenue.get_revenue_attribution(Catalog=catalog(), Identifier=revenue_id)
    except ClientError as error:
        if error.response["Error"]["Code"] == "ResourceNotFoundException":
            raise Stop(f"AWS has no revenue ID {revenue_id} in the {catalog()} catalog. Check the config file.") from None
        raise


def _wait(revenue: Any, revenue_id: str, task_id: str, sleep: Callable[[float], None]) -> list[dict[str, Any]]:
    for _ in range(30):
        task = revenue.get_revenue_attribution_allocations_task(Catalog=catalog(), RevenueAttributionIdentifier=revenue_id)
        # AWS returns only the latest task. If that's no longer ours, the read back decides.
        if task["TaskId"] != task_id or (task["Status"] == "COMPLETE" and not task.get("ErrorDetailList")):
            return []
        if task["Status"] != "IN_PROGRESS":
            return task.get("ErrorDetailList") or [
                {"ErrorCode": task["Status"], "ErrorMessage": task.get("Description") or "no reason given"}]
        sleep(5)
    raise Stop("AWS was still processing the share after two and a half minutes. Send the same command again to check it.")


def _short(identifier: str) -> str:
    return identifier.rsplit("/", 1)[-1]
