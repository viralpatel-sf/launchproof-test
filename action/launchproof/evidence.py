"""Reads live tags after a deploy and builds the evidence (F13).

Terraform state holds secrets, so only addresses, types, ARNs, regions and the
one expected tag are ever taken from it.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterator

from .config import Deal

VERIFIED, MISSING, UNREADABLE = "verified", "missing", "not verified"


class EvidenceError(ValueError):
    pass


def build(state: Any, deal: Deal, commit: str, deployed_at: str, account_id: str,
          tagging: Callable[[str], Any], sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    """`tagging` returns a Resource Groups Tagging API client for a region."""
    if account_id != deal.customer_account_id:
        raise EvidenceError(f"the deploy ran in account {account_id}, but the deal is for {deal.customer_account_id}")
    if not isinstance(state, dict) or "planned_values" in state or not str(state.get("format_version", "")).startswith("1."):
        raise EvidenceError("this is not state output; run `terraform show -json` after the apply")

    resources = sorted(_taggable(state, deal.expected.key), key=lambda r: r["address"])
    if not resources:
        raise EvidenceError("the Terraform state has no AWS resources that can be tagged")
    live: dict[str, dict[str, str]] = {}
    for attempt in range(3):
        waiting = [r for r in resources if r["arn"] and r["arn"] not in live]
        if not waiting:
            break
        if attempt:
            (sleep or time.sleep)(10)  # new tags can take a moment to appear
        live.update(_read_tags(waiting, tagging))

    key, value = deal.expected.key, deal.expected.value
    rows = []
    for r in resources:
        if r["arn"] in live:
            result = VERIFIED if live[r["arn"]].get(key) == value else MISSING
        else:  # the API skips some resource types, so silence proves nothing
            result = UNREADABLE if r["planned"] == value else MISSING
        rows.append({"address": r["address"], "type": r["type"], "arn": r["arn"], "result": result})
    return {"workspace": deal.workspace, "commit": commit, "deployed_at": deployed_at, "account_id": account_id,
            "tag_key": key, "tag_value": value, "resources": rows}


def problems(evidence: dict[str, Any]) -> list[str]:
    rows = evidence["resources"]
    found = [f"{r['address']} does not carry the tag" for r in rows if r["result"] == MISSING]
    if not found and not any(r["result"] == VERIFIED for r in rows):
        found.append("no live tag could be read back")
    return found


def as_text(evidence: dict[str, Any]) -> str:
    rows = evidence["resources"]
    count = {s: sum(r["result"] == s for r in rows) for s in (VERIFIED, UNREADABLE, MISSING)}
    lines = ["LaunchProof deployment evidence", "",
             f"Commit: {evidence['commit']}", f"Deployed at: {evidence['deployed_at']}",
             f"Customer AWS account: {evidence['account_id']}",
             f"Tag: {evidence['tag_key']} = {evidence['tag_value']}",
             "Result: " + ", ".join(f"{n} {s}" for s, n in count.items()), "", "Resources:"]
    lines += [f"- {r['result']}: {r['address']} ({r['type']}) {r['arn'] or 'no ARN'}" for r in rows]
    return "\n".join(lines) + "\n"


def _taggable(state: dict, key: str) -> Iterator[dict[str, Any]]:
    def walk(module: dict) -> Iterator[dict]:
        yield from module.get("resources") or []
        for child in module.get("child_modules") or []:
            yield from walk(child)

    for res in walk((state.get("values") or {}).get("root_module") or {}):
        values = res.get("values") or {}
        provider = str(res.get("provider_name", ""))
        if res.get("mode") != "managed" or not provider.endswith(("hashicorp/aws", "hashicorp/awscc")):
            continue
        if provider.endswith("hashicorp/awscc"):
            tags = values.get("tags")
            if "tags" not in values or not isinstance(tags, (list, dict, type(None))):
                continue  # no tags attribute that can be read
            if isinstance(tags, list):
                planned = next((t.get("value") for t in tags if isinstance(t, dict) and t.get("key") == key), None)
            else:
                planned = (tags or {}).get(key)
        elif res.get("type") == "aws_autoscaling_group":
            planned = next((t.get("value") for t in values.get("tag") or [] if t.get("key") == key), None)
        elif "tags_all" in values:
            planned = (values["tags_all"] or {}).get(key)
        else:
            continue
        arn = values.get("arn") or ""
        parts = arn.split(":")
        region = (parts[3] if len(parts) > 5 else "") or values.get("region") or "us-east-1"
        yield {"address": res["address"], "type": res["type"], "arn": arn, "region": region, "planned": planned}


def _read_tags(resources: list[dict], tagging: Callable[[str], Any]) -> dict[str, dict[str, str]]:
    by_region: dict[str, list[str]] = {}
    for r in resources:
        by_region.setdefault(r["region"], []).append(r["arn"])
    found = {}
    for region, arns in sorted(by_region.items()):
        client = tagging(region)
        for start in range(0, len(arns), 100):  # the API takes 100 ARNs at a time
            reply = client.get_resources(ResourceARNList=arns[start:start + 100])
            for item in reply.get("ResourceTagMappingList") or []:
                found[item["ResourceARN"]] = {t["Key"]: t["Value"] for t in item.get("Tags") or []}
    return found
