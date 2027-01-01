"""Reads .launchproof.toml, which links Terraform workspaces to deals (F1)."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass

from .rules import ExpectedTag

DEFAULT_KEY = "aws-apn-id"
_REQUIRED = {
    "opportunity_id": (re.compile(r"O[0-9]{1,19}"), "O followed by digits"),
    "revenue_id": (re.compile(r"ra-[a-z0-9]{13}"), "ra- followed by 13 lowercase letters or digits"),
    "customer_account_id": (re.compile(r"[0-9]{12}"), "12 digits in quotes"),
    "deal_owner": (re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"), "a GitHub username without @"),
}
_OPTIONAL = {"deal_name", "tag_key", "tag_value", "marketplace_offer_id"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Deal:
    workspace: str
    opportunity_id: str
    revenue_id: str
    customer_account_id: str
    deal_owner: str
    name: str
    expected: ExpectedTag
    approvers: tuple[str, ...] = ()  # who may override a failed check (F12)
    marketplace_offer_id: str = ""  # for a deal with no offer linked in Partner Central


def trusted(person: str) -> bool:
    """The LAUNCHPROOF_APPROVERS repository variable, if set, also limits who may approve, record a share
    or override. Changing the config file alone then gives nobody that right."""
    names = os.environ.get("LP_APPROVERS", "").replace(",", " ").replace("@", " ").lower().split()
    return not names or person.lower() in names


def workspaces(text: str) -> list[str]:
    try:
        found = tomllib.loads(text).get("workspaces")
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"the config file is not valid TOML: {error}") from None
    return sorted(found) if isinstance(found, dict) else []


def opportunities(text: str) -> dict[str, str]:
    """Each workspace's opportunity ID, even before its other fields are filled in."""
    names = workspaces(text)
    entries = tomllib.loads(text)["workspaces"] if names else {}
    return {name: str(entries[name].get("opportunity_id", "")) for name in names if isinstance(entries[name], dict)}


def hidden(text: str) -> set[str]:
    """Deals the overview leaves out, such as old test deals."""
    try:
        section = tomllib.loads(text).get("overview", {})
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"the config file is not valid TOML: {error}") from None
    found = section.get("hide", []) if isinstance(section, dict) else None
    pattern = _REQUIRED["opportunity_id"][0]
    if not isinstance(found, list) or not all(isinstance(i, str) and pattern.fullmatch(i) for i in found):
        raise ConfigError("[overview] hide must be a list of opportunity IDs")
    return set(found)


def adds_revenue_id(base: str | None, head: str, workspace: str) -> bool:
    """True for a change that only sets up a deal that has no revenue ID yet: it adds the workspace,
    or adds the ID that setup made. Nothing else in the file may differ."""
    try:
        old = tomllib.loads(base or "")
        new = tomllib.loads(head)
        entry = new["workspaces"][workspace]
        before = old.get("workspaces", {}).get(workspace)
        if "revenue_id" not in entry:  # not set up yet
            parse(head, workspace, need_revenue_id=False)
        else:
            parse(head, workspace)
            if before is None or "revenue_id" in before:
                return False
        if base is None:
            return "revenue_id" not in entry
        if before is None:
            del new["workspaces"][workspace]
        else:
            entry.pop("revenue_id", None)
        return new == old
    except (tomllib.TOMLDecodeError, ConfigError, KeyError, TypeError, AttributeError):
        return False


def parse(text: str, workspace: str, need_revenue_id: bool = True) -> Deal:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"the config file is not valid TOML: {error}") from None
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, dict):
        raise ConfigError("the config file has no [workspaces.<name>] section")
    entry = workspaces.get(workspace)
    if not isinstance(entry, dict):
        raise ConfigError(f"workspace {workspace!r} is not in the config file")

    if not need_revenue_id and "revenue_id" not in entry:
        entry = {**entry, "revenue_id": "ra-0000000000000"}
    problems = []
    for field, (pattern, hint) in _REQUIRED.items():
        value = entry.get(field)
        if value is None:
            problems.append(f"{field} is missing")
        elif not isinstance(value, str) or not pattern.fullmatch(value):
            problems.append(f"{field} must be {hint}")
    for field in sorted(_OPTIONAL & entry.keys()):
        if not isinstance(entry[field], str) or not entry[field].strip():
            problems.append(f"{field} must be non-empty text")
    offer = entry.get("marketplace_offer_id")
    if isinstance(offer, str) and offer.strip() and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", offer):
        problems.append("marketplace_offer_id must be the offer's ID, not its ARN")
    for field in sorted(entry.keys() - _REQUIRED.keys() - _OPTIONAL - {"override_approvers"}):
        problems.append(f"{field} is not a known field")
    approvers, name = entry.get("override_approvers", [entry.get("deal_owner")]), _REQUIRED["deal_owner"][0]
    if "override_approvers" in entry and not (isinstance(approvers, list) and approvers and all(
            isinstance(a, str) and name.fullmatch(a) for a in approvers)):
        problems.append("override_approvers must be a list of GitHub usernames without @")
    if problems:
        raise ConfigError(f"workspace {workspace!r}: " + "; ".join(problems))

    try:
        expected = ExpectedTag(entry.get("tag_key", DEFAULT_KEY), entry.get("tag_value", entry["revenue_id"]))
    except ValueError as error:
        raise ConfigError(f"workspace {workspace!r}: {error}") from None
    return Deal(workspace, entry["opportunity_id"], entry["revenue_id"], entry["customer_account_id"],
                entry["deal_owner"], entry.get("deal_name", entry["opportunity_id"]), expected, tuple(approvers),
                entry.get("marketplace_offer_id", ""))
