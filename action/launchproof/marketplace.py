"""Shows the customer's AWS Marketplace agreement in the approval request. Read only, and it never stops the flow.

The offer comes from the deal in Partner Central, or from marketplace_offer_id in the config file.
AWS Marketplace has no test catalog, so a Sandbox deal is looked up in the real one too.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Optional

from .comment import code
from .config import Deal

MAX_OFFERS = 3


def client() -> Any:
    import boto3
    from botocore.config import Config
    return boto3.client("marketplace-agreement", region_name="us-east-1",
                        config=Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2}))


def offer_ids(deal: Deal, opportunity: dict[str, Any]) -> list[str]:
    linked = (opportunity.get("RelatedEntityIdentifiers") or {}).get("AwsMarketplaceOffers") or []
    # Partner Central gives offer ARNs; the agreement search takes the ID at the end.
    found = [str(arn).rsplit("/", 1)[-1] for arn in linked]
    return list(dict.fromkeys(i for i in [deal.marketplace_offer_id, *found] if i))[:MAX_OFFERS]


def _agreements(agreements: Any, offer: str, customer: str) -> list[dict[str, Any]]:
    # Only this customer's agreements: other buyers of the same offer are none of the pull request's business.
    wanted = {"PartyType": "Proposer", "AgreementType": "PurchaseAgreement", "OfferId": offer,
              "AcceptorAccountId": customer}
    page = agreements.search_agreements(catalog="AWSMarketplace", maxResults=10,
                                        filters=[{"name": k, "values": [v]} for k, v in wanted.items()])
    return page.get("agreementViewSummaries") or []


def section(deal: Deal, opportunity: dict[str, Any], connect: Optional[Callable[[], Any]]) -> list[str]:
    if connect is None:
        return []
    offers = offer_ids(deal, opportunity)
    if not offers:
        return ["**Marketplace:** no offer is linked to this deal.", ""]
    lines = ["**Marketplace agreement**", "", "| Offer | Agreement | Status | Accepted |", "|---|---|---|---|"]
    try:
        agreements = connect()
        for offer in offers:
            found = _agreements(agreements, offer, deal.customer_account_id)
            for item in found:
                accepted = item.get("acceptanceTime")
                lines.append(f"| {code(offer)} | {code(item.get('agreementId', ''))} | {code(item.get('status', ''))} "
                             f"| {f'{accepted:%Y-%m-%d}' if accepted else '—'} |")
            if not found:
                lines.append(f"| {code(offer)} | none from this customer's account | — | — |")
    except Exception as error:
        print(f"launchproof: the Marketplace agreement was not read: {type(error).__name__}: {str(error)[:300]}",
              file=sys.stderr)
        named = ", ".join(code(offer) for offer in offers)
        return [f"**Marketplace:** offer {named} is linked, but its agreement could not be read.", ""]
    return [*lines, ""]
