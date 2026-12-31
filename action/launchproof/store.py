"""Approval records and history in a private S3 bucket (N6).

Records are not kept in GitHub comments, because anyone with write access to
the repository can edit those.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import parallel


class Conflict(RuntimeError):
    """Someone else changed the record first."""


def _read(s3: Any, bucket: str, key: str) -> Optional[dict[str, Any]]:
    """The object, or None if there isn't one. It lists first: for a role that may only list its own
    prefix, S3 answers a read of a missing object with "access denied" instead of "not found"."""
    found = s3.list_objects_v2(Bucket=bucket, Prefix=key).get("Contents") or []
    if not any(item["Key"] == key for item in found):
        return None
    return s3.get_object(Bucket=bucket, Key=key)


class Store:
    def __init__(self, s3: Any, bucket: str, repository: str, pull: int | str, workspace: str = "",
                 deals: Optional[dict[str, str]] = None) -> None:
        """`deals` maps each workspace to its opportunity ID, so that the log names the deal."""
        self._s3, self._bucket, self._workspace, self._deals = s3, bucket, workspace, deals or {}
        self._prefix = f"launchproof/{repository}/{pull}"

    def load(self, workspace: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        reply = _read(self._s3, self._bucket, self._key(workspace))
        if reply is None:
            return None, None
        return json.loads(reply["Body"].read()), reply["ETag"]

    def save(self, record: dict[str, Any], etag: Optional[str]) -> str:
        """Writes only if the record is still the one that was read."""
        from botocore.exceptions import ClientError
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            return self._s3.put_object(Bucket=self._bucket, Key=self._key(record["workspace"]),
                                       Body=json.dumps(record).encode(), ContentType="application/json",
                                       **condition)["ETag"]
        except ClientError as error:
            if error.response["Error"]["Code"] in ("PreconditionFailed", "ConditionalRequestConflict", "412", "409"):
                raise Conflict("the approval record changed at the same time") from None
            raise

    def log(self, event: str, person: str, **details: Any) -> None:
        now = datetime.now(timezone.utc)
        entry = {"time": now.isoformat(), "event": event, "person": person, "workspace": self._workspace, **details}
        entry["opportunity_id"] = self._deals.get(entry["workspace"], "")
        self._s3.put_object(Bucket=self._bucket, ContentType="application/json", IfNoneMatch="*",
                            Key=f"{self._prefix}/log/{now:%Y%m%dT%H%M%S%f}-{uuid.uuid4().hex[:8]}.json",
                            Body=json.dumps(entry).encode())

    def save_evidence(self, name: str, text: str) -> None:
        """Keeps a copy of the evidence file (F13)."""
        self._save_file(f"evidence/{name}", text, "text/plain")

    def save_session(self, session_id: str, data: dict[str, Any]) -> None:
        self._save_file(f"sessions/{session_id}.json", json.dumps(data), "application/json")

    def _save_file(self, name: str, text: str, kind: str) -> None:
        self._s3.put_object(Bucket=self._bucket, Key=f"{self._prefix}/{name}", ContentType=kind, Body=text.encode())

    def _key(self, workspace: str) -> str:
        from urllib.parse import quote
        return f"{self._prefix}/{quote(workspace, safe='')}/current.json"


def history(s3: Any, bucket: str, repository: str, workspace: str, opportunity_id: str,
            revenue_id: str) -> list[dict[str, Any]]:
    """Every logged event for one deal, oldest first (N6). Each has the pull request it belongs to, or "setup"."""
    from urllib.parse import quote
    prefix, entries, token, requests = f"launchproof/{repository}/", [], {}, {}
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **token)
        for item in page.get("Contents") or []:
            pull, _, rest = item["Key"][len(prefix):].partition("/")
            if rest.startswith("log/"):
                body = s3.get_object(Bucket=bucket, Key=item["Key"])["Body"].read()
                entries.append({**json.loads(body), "pull": pull})
            elif rest == f"{quote(workspace, safe='')}/current.json":
                body = s3.get_object(Bucket=bucket, Key=item["Key"])["Body"].read()
                requests[pull] = json.loads(body).get("opportunity_id")
        if not page.get("IsTruncated"):
            break
        token = {"ContinuationToken": page["NextContinuationToken"]}

    def other_deal(entry: dict[str, Any]) -> bool:
        # A workspace can move on to a new deal. Entries logged before they named
        # their deal are matched by the pull request's launch request or the revenue ID.
        named = entry.get("opportunity_id") or requests.get(entry["pull"]) or opportunity_id
        return named != opportunity_id or entry.get("revenue_id", revenue_id) != revenue_id

    entries = [e for e in entries if not e.get("workspace") or (e["workspace"] == workspace and not other_deal(e))]
    # If nothing says which deal an entry is for, it can't be older than this deal's own setup.
    start = min((e["time"] for e in entries if e["pull"] == "setup"), default="")
    entries = [e for e in entries if e["time"] >= start or e.get("opportunity_id") or requests.get(e["pull"])]
    # Replies that were ignored name no deal, so they are shown with every deal on that pull request.
    pulls = {e["pull"] for e in entries if e.get("workspace") == workspace}
    return sorted((e for e in entries if e.get("workspace") or e["pull"] in pulls), key=lambda e: e["time"])


class Deals:
    """What the overview needs to know about each deal, from every repository
    that shares the bucket."""

    _PREFIX = "launchproof-overview/"

    def __init__(self, s3: Any, bucket: str) -> None:
        self._s3, self._bucket = s3, bucket

    def save_deploy(self, repository: str, deal: Any, pull: int, evidence: dict[str, Any]) -> None:
        self._save(repository, deal.workspace, "deploy", {
            "pull": pull, "deployed_at": evidence["deployed_at"],
            "results": [r["result"] for r in evidence["resources"]]})

    def save_check(self, repository: str, deal: Any, failing: list[int], checked_at: str) -> None:
        self._save(repository, deal.workspace, "check", {
            "repository": repository, "workspace": deal.workspace, "opportunity_id": deal.opportunity_id,
            "account_id": deal.customer_account_id, "failing": failing, "checked_at": checked_at})

    def load(self) -> list[dict[str, Any]]:
        """One entry per checked workspace, with its last deploy if there is one."""
        return [{**f["check.json"], "deploy": f.get("deploy.json")}
                for _, f in sorted(self._files(self._PREFIX).items()) if "check.json" in f]

    def deploys(self, repository: str) -> list[dict[str, Any]]:
        """The last deploy of each workspace in one repository."""
        from urllib.parse import unquote
        return [{"workspace": unquote(folder.rpartition("/")[2]), "deploy": f["deploy.json"]}
                for folder, f in self._files(f"{self._PREFIX}{repository}/").items() if "deploy.json" in f]

    def _files(self, prefix: str) -> dict[str, dict[str, Any]]:
        files: dict[str, dict[str, Any]] = {}
        token: dict[str, str] = {}
        while True:
            page = self._s3.list_objects_v2(Bucket=self._bucket, Prefix=prefix, **token)
            keys = [item["Key"] for item in page.get("Contents") or []]
            bodies = parallel.each(lambda k: self._s3.get_object(Bucket=self._bucket, Key=k)["Body"].read(), keys)
            for key, body in zip(keys, bodies):
                folder, _, name = key.rpartition("/")
                files.setdefault(folder, {})[name] = json.loads(body)
            if not page.get("IsTruncated"):
                return files
            token = {"ContinuationToken": page["NextContinuationToken"]}

    def _save(self, repository: str, workspace: str, name: str, data: dict[str, Any]) -> None:
        from urllib.parse import quote
        self._s3.put_object(Bucket=self._bucket, Body=json.dumps(data).encode(), ContentType="application/json",
                            Key=f"{self._PREFIX}{repository}/{quote(workspace, safe='')}/{name}.json")


class Notes:
    """What the scheduled watch has already seen and sent for one deal."""

    def __init__(self, s3: Any, bucket: str, repository: str, workspace: str) -> None:
        from urllib.parse import quote
        self._s3, self._bucket = s3, bucket
        self._prefix = f"launchproof-watch/{repository}/{quote(workspace, safe='')}"

    def get(self, name: str) -> Optional[dict[str, Any]]:
        reply = _read(self._s3, self._bucket, f"{self._prefix}/{name}.json")
        return None if reply is None else json.loads(reply["Body"].read())

    def put(self, name: str, data: dict[str, Any]) -> None:
        self._s3.put_object(Bucket=self._bucket, Key=f"{self._prefix}/{name}.json", ContentType="application/json",
                            Body=json.dumps(data).encode())
