"""Reads monthly cost estimates from Infracost's breakdown JSON (optional)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, NamedTuple


class Spend(NamedTuple):
    total: Decimal
    currency: str
    priced: int
    unpriced: int


def spend_at_risk(costs: Any, addresses: Iterable[str]) -> Spend:
    if not isinstance(costs, dict) or not isinstance(costs.get("projects"), list):
        raise ValueError("the cost file is not Infracost breakdown JSON")
    prices: dict[str, Decimal] = {}
    for project in costs["projects"]:
        if not isinstance(project, dict) or not isinstance(project.get("breakdown") or {}, dict):
            raise ValueError("the cost file is not Infracost breakdown JSON")
        for resource in (project.get("breakdown") or {}).get("resources") or []:
            try:
                price = Decimal(resource["monthlyCost"])
            except (KeyError, TypeError, InvalidOperation):
                continue  # usage-based resources have no estimate
            if price.is_finite():
                prices[resource.get("name")] = price
    wanted = list(addresses)
    known = [prices[a] for a in wanted if a in prices]
    return Spend(sum(known, Decimal(0)), str(costs.get("currency") or "USD"), len(known), len(wanted) - len(known))
