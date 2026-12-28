"""A stateful Revenue Measurement API with AWS's rules: Launched deals only, 100% a month, revisions."""
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

boto3.setup_default_session()


class Revenue:
    def __init__(self, stage):
        self.stage, self.ids, self.shares, self.calls = stage, {}, [], []
        self.task = self.before_start = self.on_task = None
        self.pending = 0  # how often the task still says IN_PROGRESS

    def client(self):
        made = boto3.client("partnercentral-revenue-measurement", region_name="us-east-1",
                            aws_access_key_id="x", aws_secret_access_key="x")
        model = made.meta.service_model

        def call(operation, params):
            validate_parameters(params, model.operation_model(operation).input_shape)
            assert params["Catalog"] == "Sandbox"
            self.calls.append(operation)
            return getattr(self, operation)(params)
        made._make_api_call = call
        return made

    def add(self, revenue_id, name="made by hand"):
        self.ids[revenue_id] = {"Id": revenue_id, "Name": name, "TenancyModel": "SINGLE_TENANT", "Revision": "1",
                                "LatestRevision": "1"}

    def share(self, revenue_id, deal, percent, month="2027-01", account="111122223333", status="ACTIVE"):
        self.shares.append({
            "RevenueAttributionAllocationId": f"alloc-{len(self.shares):013d}", "RevenueAttributionIdentifier": revenue_id,
            "EntityType": "OPPORTUNITY", "EntityIdentifier": deal, "CustomerAwsAccountId": account,
            "RevenueSharePercent": percent, "EffectiveFrom": f"{month}-01", "EffectiveUntil": f"{month}-28", "Status": status})

    @staticmethod
    def _page(items, p, name):  # tiny pages, to exercise paging
        start = int(p.get("NextToken", 0))
        more = {"NextToken": str(start + 1)} if start + 1 < len(items) else {}
        return {name: items[start:start + 1], **more}

    def ListRevenueAttributions(self, p):
        return self._page(list(self.ids.values()), p, "RevenueAttributionSummaries")

    def ListRevenueAttributionAllocations(self, p):
        items = [s for s in self.shares if s["RevenueAttributionIdentifier"] == p["RevenueAttributionIdentifier"]]
        return self._page(items, p, "RevenueAttributionAllocationSummaries")

    def GetRevenueAttribution(self, p):
        if p["Identifier"] not in self.ids:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "none"}}, "GetRevenueAttribution")
        return self.ids[p["Identifier"]]

    def CreateRevenueAttribution(self, p):
        assert "ProductIdentifier" not in p
        revenue_id = f"ra-{len(self.ids) + 1:013d}"
        self.add(revenue_id, p["Name"])
        return {**self.ids[revenue_id], "Id": f"arn:aws:partnercentral:us-east-1:999988887777:catalog/Sandbox/revenue-attribution/{revenue_id}"}

    def StartRevenueAttributionAllocationsTask(self, p):
        if self.before_start:
            self.before_start()
        record, (change,) = self.ids[p["RevenueAttributionIdentifier"]], p["RevenueShareAllocations"]
        assert p["RevenueAttributionRevision"] == record["LatestRevision"]
        month = change["EffectiveFrom"][:7]
        own = change.get("RevenueAttributionAllocationId")
        total = sum(Decimal(s["RevenueSharePercent"]) for s in self.shares if s["Status"] == "ACTIVE" and
                    s["EffectiveFrom"][:7] == month and s["RevenueAttributionAllocationId"] != own)
        error = None
        if self.stage() != "Launched":
            error = ("INVALID_VALUE", "The opportunity must be in the Launched stage.")
        elif total + Decimal(change["RevenueSharePercent"]) > 100:
            error = ("ALLOCATION_CAP_EXCEEDED", "over 100")
        self.task = {"TaskId": f"raatask-{len(self.calls):013d}", "Status": "COMPLETE", "ErrorDetailList": []}
        if error:
            self.task["ErrorDetailList"] = [{"ErrorCode": error[0], "ErrorMessage": error[1]}]
        elif change["Action"] == "UPDATE":
            entry = next(s for s in self.shares if s["RevenueAttributionAllocationId"] == own)
            entry.update(RevenueSharePercent=change["RevenueSharePercent"], Status=change["Status"])
        else:
            assert change["Action"] == "CREATE" and own is None
            self.share(p["RevenueAttributionIdentifier"], change["EntityIdentifier"], change["RevenueSharePercent"], month,
                       change["CustomerAwsAccountId"])
            self.shares[-1]["EffectiveUntil"] = change["EffectiveUntil"]
        record["LatestRevision"] = str(int(record["LatestRevision"]) + 1)
        return {**self.task, "Status": "IN_PROGRESS"}

    def GetRevenueAttributionAllocationsTask(self, p):
        if self.pending:
            self.pending -= 1
            return {**self.task, "Status": "IN_PROGRESS"}
        return self.on_task(self.task) if self.on_task else self.task
