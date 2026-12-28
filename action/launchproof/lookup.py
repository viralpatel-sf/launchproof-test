"""Reads the deal from Partner Central for the pull request check (F3, F10). Read only, Sandbox only (N1).

Nothing here changes pass or fail. If Partner Central is down, the comment says
the deal details are unavailable and the tag check still counts (N7).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .agent import CATALOG
from .config import Deal


@dataclass(frozen=True)
class Lookup:
    available: bool
    problem: str = ""  # what a person needs to correct
    monthly: Optional[Decimal] = None  # the whole deal's expected AWS spend
    currency: str = "USD"


UNAVAILABLE = Lookup(False)


def client() -> Any:
    import boto3
    from botocore.config import Config
    return boto3.client("partnercentral-selling", region_name="us-east-1",
                        config=Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2}))


def look_up(deal: Deal, selling: Any) -> Lookup:
    found = selling.get_opportunity(Catalog=CATALOG, Identifier=deal.opportunity_id)
    account = ((found.get("Customer") or {}).get("Account") or {}).get("AwsAccountId")
    if not account:
        problem = "Partner Central has no customer AWS account ID for this deal. Add it there."
    elif account != deal.customer_account_id:
        problem = ("The customer AWS account ID in Partner Central doesn't match the config file. "
                   "Correct whichever is wrong.")
    else:
        problem = ""
    monthly, currency = _monthly((found.get("Project") or {}).get("ExpectedCustomerSpend"))
    return Lookup(True, problem, monthly, currency)


def _monthly(entries: Any) -> tuple[Optional[Decimal], str]:
    """The expected monthly AWS spend, or None if there is no single clear figure."""
    total, currencies = Decimal(0), set()
    for entry in entries or []:
        # A deal can also list spend on other companies' products.
        if str(entry.get("TargetCompany", "")).casefold() not in ("aws", "amazon web services"):
            continue
        try:
            amount = Decimal(entry.get("Amount") or "")
        except InvalidOperation:
            return None, "USD"
        currency = str(entry.get("CurrencyCode"))
        if (entry.get("Frequency") != "Monthly" or not amount.is_finite() or amount < 0
                or not re.fullmatch(r"[A-Z]{3}", currency)):
            return None, "USD"
        total += amount
        currencies.add(currency)
    if len(currencies) != 1 or not total:
        return None, "USD"
    return total, currencies.pop()
