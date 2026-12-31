"""The few GitHub API calls the check needs."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Iterator

from . import parallel
from .fixes import Suggestion

SUGGESTION_MARKER = "<!-- launchproof:suggestion -->"


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, api_url: str, repository: str, token: str) -> None:
        self._base = f"{api_url.rstrip('/')}/repos/{repository}"
        self._token = token
        self.repository = repository

    def upsert_comment(self, pull: int, marker: str, body: str, create: bool = True) -> None:
        for comment in self._pages(f"/issues/{pull}/comments"):
            # Only bots: a person could paste our marker to have their comment overwritten.
            if (comment.get("user") or {}).get("type") == "Bot" and (comment.get("body") or "").startswith(marker):
                self._call("PATCH", f"/issues/comments/{comment['id']}", {"body": body})
                return
        if create:
            self._call("POST", f"/issues/{pull}/comments", {"body": body})

    def comment(self, pull: int, body: str) -> None:
        self._call("POST", f"/issues/{pull}/comments", {"body": body})

    def merged_pull(self, commit: str) -> int | None:
        """The merged pull request that brought in this commit."""
        merged = [p["number"] for p in self._pages(f"/commits/{commit}/pulls") if p.get("merged_at")]
        return max(merged, default=None)

    def files(self, pull: int) -> list[str]:
        """The paths a pull request changes."""
        return [name for f in self._pages(f"/pulls/{pull}/files")
                for name in (f["filename"], f.get("previous_filename")) if name]

    def failing_pulls(self, markers: dict[str, str]) -> dict[str, list[int]]:
        """Open pull requests whose latest LaunchProof result blocks, by workspace."""
        return self.checked_pulls(markers, ("\n<!-- launchproof-result:fail -->", "\n<!-- launchproof-result:error -->"))

    def checked_pulls(self, markers: dict[str, str], results: tuple[str, ...] = ("",)) -> dict[str, list[int]]:
        """Open pull requests that LaunchProof has commented on, by workspace."""
        found: dict[str, list[int]] = {name: [] for name in markers}
        numbers = [pull["number"] for pull in self._pages("/pulls", "state=open&")]
        for number, bodies in zip(numbers, parallel.each(lambda n: list(self.bot_comments(n)), numbers)):
            for body in bodies:
                for name, marker in markers.items():
                    if body.startswith(tuple(marker + result for result in results)):
                        found[name].append(number)
        return found

    def comments(self, pull: int) -> Iterator[dict]:
        return self._pages(f"/issues/{pull}/comments")

    def bot_comments(self, pull: int) -> Iterator[str]:
        return (c.get("body") or "" for c in self.comments(pull) if (c.get("user") or {}).get("type") == "Bot")

    def rerun(self, pull: int, run_id: str) -> None:
        """Repeats a check, but only one that belongs to this pull request's latest commit."""
        run, now = self._call("GET", f"/actions/runs/{run_id}"), self._call("GET", f"/pulls/{pull}")
        if now["state"] != "open" or run["event"] != "pull_request" or run["head_sha"] != now["head"]["sha"]:
            raise GitHubError("the check belongs to an older commit")
        self._call("POST", f"/actions/runs/{run_id}/rerun")

    def suggest(self, pull: int, commit: str, items: list[Suggestion]) -> int:
        """Posts new suggestions. Returns how many are now on the pull request."""
        if not items:
            return 0
        current = {(c.get("path"), c.get("body")) for c in self._pages(f"/pulls/{pull}/comments")
                   if c.get("line") is not None}  # no line: outdated
        for item in items:
            body = _suggestion_body(item)
            if (item.path, body) not in current:
                self._call("POST", f"/pulls/{pull}/comments", {
                    "body": body, "commit_id": commit, "path": item.path, "line": item.line, "side": "RIGHT",
                    **({"start_line": item.start, "start_side": "RIGHT"} if item.start else {})})
        return len(items)

    def _pages(self, path: str, query: str = "") -> Iterator[dict]:
        page = 1
        while True:
            batch = self._call("GET", f"{path}?{query}per_page=100&page={page}")
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def _call(self, method: str, path: str, payload: Any = None) -> Any:
        request = urllib.request.Request(
            self._base + path, method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                     "User-Agent": "launchproof"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            raise GitHubError(f"{method} {path.split('?')[0]} returned {error.code}") from None
        except (OSError, ValueError) as error:
            raise GitHubError(f"{method} {path.split('?')[0]} failed: {error}") from None


def _suggestion_body(item: Suggestion) -> str:
    fence = "```"
    while fence in item.content:
        fence += "`"
    what = ("puts back the AWS credit tag that this pull request removes" if item.restores
            else "adds the AWS credit tag to this new resource")
    return (f"{SUGGESTION_MARKER}\nThis {what}.\n\n"
            f"{fence}suggestion\n{item.content}\n{fence}")
