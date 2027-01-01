"""The Sandbox or live setting, and the Marketplace agreement shown in the approval request."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.validate import validate_parameters

from launchproof import agent, config, flow, marketplace
from launchproof.revenue import Stop

ROOT = Path(__file__).parent.parent
CONFIG = (ROOT / "examples" / "launchproof.toml").read_text()
ARN = "arn:aws:aws-marketplace:us-east-1:111111111111:AWSMarketplace/Offer/offer-linked"


def deal(extra=""):
    return config.parse(CONFIG.replace("[workspaces.default]\n", "[workspaces.default]\n" + extra), "default")


class Agreements:
    def __init__(self, found=(), error=None):
        self.found, self.error, self.calls = list(found), error, []
        self.model = boto3.client("marketplace-agreement", region_name="us-east-1", aws_access_key_id="x",
                                  aws_secret_access_key="x").meta.service_model

    def search_agreements(self, **p):
        validate_parameters(p, self.model.operation_model("SearchAgreements").input_shape)
        self.calls.append(p)
        if self.error:
            raise self.error
        return {"agreementViewSummaries": self.found}


@pytest.mark.parametrize("setting,expected", [(None, "Sandbox"), ("", "Sandbox"), ("sandbox", "Sandbox"),
                                              ("Live", "AWS")])
def test_catalog_is_sandbox_unless_live_is_named(monkeypatch, setting, expected):
    monkeypatch.delenv("LP_CATALOG", raising=False)
    if setting is not None:
        monkeypatch.setenv("LP_CATALOG", setting)
    assert agent.catalog() == expected


def test_unknown_catalog_is_refused(monkeypatch):
    monkeypatch.setenv("LP_CATALOG", "production")
    with pytest.raises(ValueError):
        agent.catalog()


def test_offers_come_from_the_config_file_and_the_deal():
    linked = {"RelatedEntityIdentifiers": {"AwsMarketplaceOffers": [ARN]}}
    assert marketplace.offer_ids(deal(), linked) == ["offer-linked"]
    assert marketplace.offer_ids(deal('marketplace_offer_id = "offer-mine"\n'), linked) == ["offer-mine", "offer-linked"]
    assert marketplace.offer_ids(deal(), {}) == []


def test_offer_arn_in_the_config_file_is_refused():
    with pytest.raises(config.ConfigError):
        deal(f'marketplace_offer_id = "{ARN}"\n')


def test_no_offer_needs_no_marketplace_access():
    def connect():
        raise AssertionError("nothing to look up")
    assert "no offer is linked" in marketplace.section(deal(), {}, connect)[0]


def test_agreement_is_shown_for_this_customer_only():
    item = {"agreementId": "agmt-1", "status": "ACTIVE", "acceptanceTime": datetime(2027, 1, 2, tzinfo=timezone.utc)}
    fake, ours = Agreements([item]), deal('marketplace_offer_id = "offer-mine"\n')
    text = "\n".join(marketplace.section(ours, {}, lambda: fake))
    assert "agmt-1" in text and "ACTIVE" in text and "2027-01-02" in text
    wanted = {f["name"]: f["values"] for f in fake.calls[0]["filters"]}
    assert wanted["AcceptorAccountId"] == [ours.customer_account_id] and wanted["PartyType"] == ["Proposer"]


def test_missing_and_unreadable_agreements_do_not_stop_the_request():
    ours = deal('marketplace_offer_id = "offer-mine"\n')
    assert "none from this customer" in "\n".join(marketplace.section(ours, {}, lambda: Agreements()))
    assert "could not be read" in marketplace.section(ours, {}, lambda: Agreements(error=RuntimeError("no")))[0]


def request_body():
    record = {"evidence": {"resources": [], "commit": "c" * 40}, "tool_name": "update", "code": "0" * 8}
    self = SimpleNamespace(deal=deal('marketplace_offer_id = "offer-mine"\n'), _aws_view=lambda: [],
                           aws=SimpleNamespace(marketplace=lambda: Agreements()))
    return flow.Flow._request_body(self, record, [("stage", "Launched")], {}, "")


def test_request_says_when_the_deal_is_real(monkeypatch):
    monkeypatch.delenv("LP_CATALOG", raising=False)
    body = request_body()
    assert "Sandbox catalog" in body and "real deal" not in body and "offer-mine" in body
    monkeypatch.setenv("LP_CATALOG", "live")
    assert "This is a real deal" in request_body() and "Live catalog" in request_body()


def test_approval_from_the_other_catalog_is_refused(monkeypatch):
    monkeypatch.setenv("LP_CATALOG", "live")
    record = {"workspace": "default", "opportunity_id": deal().opportunity_id, "session_id": "s",
              "tool_use_id": "t", "tool_name": "u", "parameters": {}}
    record["code"] = flow._digest(record)
    with pytest.raises(Stop, match="catalog setting changed"):
        flow.Flow.decide(SimpleNamespace(deal=deal()), record, None, "approve", "", "octocat")


def test_aws_templates_default_to_sandbox():
    for name in ("client-role", "partner-account", "opportunity-events"):
        text = (ROOT / "aws" / f"{name}.json").read_text()
        assert json.loads(text)["Parameters"]["Catalog"]["Default"] == "Sandbox"
        assert "catalog/Sandbox" not in text and '"partnercentral:Catalog": "Sandbox"' not in text


def test_every_workflow_passes_the_catalog_setting():
    for path in [ROOT.parent / ".github" / "workflows" / "client.yml", *ROOT.glob("examples/**/*.yml")]:
        text = path.read_text()
        uses = len(re.findall(r"uses:\s+\S+/action(?:/launch)?@", text))
        assert text.count("catalog: ${{ vars.LAUNCHPROOF_CATALOG }}") == uses, path
