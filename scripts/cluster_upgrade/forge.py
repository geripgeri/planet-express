"""Gitea REST adapter for Talos and Kubernetes upgrade automation.

This module is the only forge boundary: it keeps every HTTP detail in one
place. A later Forgejo adapter can implement the same public method set.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from scripts.cluster_upgrade.model import CheckInfo, PrInfo, RunStop

# Gitea 1.27.3: POST /repos/{owner}/{repo}/actions/runs/{run}/rerun.
# Verified against the 1.27 API docs and routers/api/v1/repo/action.go.
RERUN_ACTION_PATH = "/actions/runs/{run_id}/rerun"

_PR_PAGE_SIZE = 50
_RUN_ID = re.compile(r"/actions/runs/(\d+)")


def _match_id(pattern: re.Pattern[str], target_url: str, label: str) -> str:
    """Return the id captured from a check target URL."""
    match = pattern.search(target_url)
    if match is None:
        raise RunStop(f"{label} not found in check target URL: {target_url}")
    return match.group(1)


class GiteaClient:
    """Minimal Gitea REST client with an injectable opener."""

    def __init__(
        self,
        base_url: str,
        token: str,
        repo: str,
        opener: Callable[[Request], Any] | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._repo = repo
        self._opener = urlopen if opener is None else opener

    def _url(self, path: str) -> str:
        return f"{self._base}/api/v1/repos/{self._repo}{path}"

    def _send(self, request: Request) -> str:
        try:
            with self._opener(request) as response:
                return response.read().decode()
        except HTTPError as error:
            raise RunStop(
                f"{request.get_method()} {request.full_url} {error.code}: {error.reason}"
            ) from error

    def _get(self, path: str) -> str:
        request = Request(
            self._url(path),
            headers={"Authorization": f"token {self._token}"},
        )
        return self._send(request)

    def _post(self, path: str, payload: dict[str, str]) -> str:
        request = Request(
            self._url(path),
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"token {self._token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        return self._send(request)

    def _pr_info(self, payload: dict[str, Any], diff: str) -> PrInfo:
        return PrInfo(
            payload["number"],
            payload["head"]["sha"],
            diff,
            payload.get("title", ""),
            payload["head"].get("ref", ""),
        )

    def open_prs(self) -> list[PrInfo]:
        """Return open pull requests. The caller's diff guard decides scope."""
        prs: list[PrInfo] = []
        page = 1
        while True:
            query = urlencode({"state": "open", "limit": _PR_PAGE_SIZE, "page": page})
            payload = json.loads(self._get(f"/pulls?{query}"))
            prs.extend(
                self._pr_info(pr, self.pull_diff(pr["number"])) for pr in payload
            )
            if len(payload) < _PR_PAGE_SIZE:
                return prs
            page += 1

    def pull_request(self, number: int) -> PrInfo:
        """Return one pull request with its current head SHA and diff."""
        payload = json.loads(self._get(f"/pulls/{number}"))
        return self._pr_info(payload, self.pull_diff(number))

    def pull_diff(self, number: int) -> str:
        """Return the unified diff text of a pull request unchanged."""
        return self._get(f"/pulls/{number}.diff")

    def commit_statuses(self, sha: str) -> list[CheckInfo]:
        """Return commit statuses, reading the Gitea ``status`` field."""
        # sort=oldest makes the last status for a context the current one.
        payload = json.loads(self._get(f"/commits/{sha}/statuses?sort=oldest"))
        return [
            CheckInfo(item["context"], item["status"], item["target_url"])
            for item in payload
        ]

    def rerun_action(self, target_url: str) -> None:
        """Rerun the whole workflow run linked by a check target URL."""
        run_id = _match_id(_RUN_ID, target_url, "run id")
        self._post(RERUN_ACTION_PATH.format(run_id=run_id), {})

    def merge_pr(self, number: int, method: str) -> None:
        """Merge a pull request with the given Gitea merge method."""
        self._post(f"/pulls/{number}/merge", {"Do": method})

    def commit_count(self, number: int) -> int:
        """Return the number of commits in a pull request."""
        payload = json.loads(self._get(f"/pulls/{number}/commits"))
        return len(payload)

    def merged_commit_sha(self, number: int) -> str:
        """Return the commit SHA created on the base branch by a merged PR."""
        payload = json.loads(self._get(f"/pulls/{number}"))
        sha = payload.get("merge_commit_sha") or ""
        if not sha:
            raise RunStop(f"PR #{number} has no merged commit SHA")
        return str(sha)

    def create_revert_pr(self, base: str, head: str, title: str, body: str) -> int:
        """Open a pull request and return its number."""
        payload = json.loads(
            self._post(
                "/pulls",
                {"base": base, "head": head, "title": title, "body": body},
            )
        )
        return payload["number"]
