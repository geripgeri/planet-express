"""Tests for the Gitea REST adapter."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Self, cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from scripts.cluster_upgrade.discovery import changed_pins
from scripts.cluster_upgrade.forge import RERUN_ACTION_PATH, GiteaClient
from scripts.cluster_upgrade.model import CheckInfo, PinChange, RunStop

BASE_URL = "https://forge.example.com"
REPO = "example/planet-express"

TALOS_PATH = "infrastructure/units/public/talos/talos-cluster/terragrunt.hcl"

# Shape of a real Gitea diff pack: diff --git, index, ---, +++, @@, -/+ lines.
REAL_DIFF = f"""\
diff --git a/{TALOS_PATH} b/{TALOS_PATH}
index 6c9a6c6..0fddf03 100644
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -17,7 +17,7 @@ terraform {{
 inputs = {{
-  version = "v1.14.6"
+  version = "v1.14.7"
"""

JOB_URL = "/example/planet-express/actions/runs/4281/jobs/4832"


class _Response:
    """Minimal stand-in for urllib's HTTPResponse."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class FakeOpener:
    """Records Request objects and serves bytes from a handler."""

    def __init__(self, handler: Callable[[Request], bytes]) -> None:
        self.requests: list[Request] = []
        self._handler = handler

    def __call__(self, request: Request) -> _Response:
        self.requests.append(request)
        return _Response(self._handler(request))


def make_client(handler: Callable[[Request], bytes]) -> tuple[GiteaClient, FakeOpener]:
    opener = FakeOpener(handler)
    return GiteaClient(BASE_URL, "tok", REPO, opener=opener), opener


def pr_payload(
    number: int, sha: str, labels: tuple[str, ...] = ("renovate", "cluster-upgrade")
) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Talos pin bump",
        "head": {"sha": sha, "ref": "renovate/talos"},
        "labels": [{"name": name} for name in labels],
    }


def test_commit_statuses_reads_status_field():
    # Gitea 1.27 GET /commits/{ref}/statuses returns Array<CommitStatus>,
    # not an object with a "statuses" key.
    payload = [
        {"context": "Tofu Plan", "status": "failure", "target_url": "/u"},
    ]
    client, opener = make_client(lambda _req: json.dumps(payload).encode())
    assert client.commit_statuses("sha") == [CheckInfo("Tofu Plan", "failure", "/u")]
    assert opener.requests[-1].full_url == (
        f"{BASE_URL}/api/v1/repos/{REPO}/commits/sha/statuses?sort=oldest"
    )
    assert "sort=oldest" in opener.requests[-1].full_url


def test_commit_statuses_accepts_documented_bare_array():
    payload = [
        {
            "creator": {"login": "bot"},
            "status": "pending",
            "context": "Tofu Plan",
            "target_url": "/u",
            "description": "running",
        },
        {
            "creator": {"login": "bot"},
            "status": "success",
            "context": "Python CI",
            "target_url": "/v",
        },
    ]
    client, _opener = make_client(lambda _req: json.dumps(payload).encode())
    assert client.commit_statuses("sha") == [
        CheckInfo("Tofu Plan", "pending", "/u"),
        CheckInfo("Python CI", "success", "/v"),
    ]


def test_open_prs_reads_all_open_prs():
    listing = json.dumps(
        [
            pr_payload(216, "d110da3"),
            pr_payload(219, "beef", ("cluster-upgrade",)),
            pr_payload(220, "cafe", ("renovate",)),
        ]
    ).encode()

    def handler(request: Request) -> bytes:
        if "/pulls?" in request.full_url:
            assert "state=open" in request.full_url
            assert "labels=" not in request.full_url
            return listing
        return REAL_DIFF.encode()

    client, opener = make_client(handler)
    prs = client.open_prs()
    assert [p.number for p in prs] == [216, 219, 220]
    assert prs[0].title == "Talos pin bump"
    assert prs[0].head_ref == "renovate/talos"
    assert all(p.diff == REAL_DIFF for p in prs)
    assert not any("labels=" in r.full_url for r in opener.requests)


def test_open_prs_reads_every_page():
    full_page = [pr_payload(number, f"sha{number}") for number in range(200, 250)]
    last_page = [pr_payload(300, "sha300")]

    def handler(request: Request) -> bytes:
        if "/pulls?" in request.full_url:
            if "page=2" in request.full_url:
                return json.dumps(last_page).encode()
            return json.dumps(full_page).encode()
        return REAL_DIFF.encode()

    client, opener = make_client(handler)
    prs = client.open_prs()
    assert [p.number for p in prs] == list(range(200, 250)) + [300]
    listing_urls = [r.full_url for r in opener.requests if "/pulls?" in r.full_url]
    assert any("page=1" in url for url in listing_urls)
    assert any("page=2" in url for url in listing_urls)


def test_pull_request_returns_head_sha():
    payload = pr_payload(216, "d110da3")

    def handler(request: Request) -> bytes:
        if request.full_url.endswith("/pulls/216"):
            return json.dumps(payload).encode()
        return REAL_DIFF.encode()

    client, _opener = make_client(handler)
    pr = client.pull_request(216)
    assert pr.head_sha == "d110da3"
    assert pr.diff == REAL_DIFF


def test_pull_diff_returns_real_pack_unchanged():
    client, opener = make_client(lambda _req: REAL_DIFF.encode())
    assert client.pull_diff(216) == REAL_DIFF
    assert opener.requests[-1].full_url.endswith("/pulls/216.diff")
    assert changed_pins(REAL_DIFF) == (PinChange(TALOS_PATH, "version", "v1.14.7"),)


def test_merge_pr_posts_to_merge_endpoint():
    client, opener = make_client(lambda _req: b"{}")
    client.merge_pr(216, "rebase")
    assert opener.requests[-1].get_method() == "POST"
    assert "/pulls/216/merge" in opener.requests[-1].full_url
    assert json.loads(cast(bytes, opener.requests[-1].data))["Do"] == "rebase"


def test_merged_commit_sha_reads_gitea_api_field():
    def handler(request: Request) -> bytes:
        assert request.full_url.endswith("/pulls/216")
        return json.dumps(
            {
                "number": 216,
                "sha": "d110da3",
                "merge_commit_sha": "rebased216",
            }
        ).encode()

    client, opener = make_client(handler)
    assert client.merged_commit_sha(216) == "rebased216"
    assert opener.requests[-1].get_method() == "GET"


@pytest.mark.parametrize(
    "payload",
    [{}, {"merge_commit_sha": ""}, {"merged_commit_id": "rebased216"}],
)
def test_merged_commit_sha_missing_raises_run_stop(
    payload: dict[str, Any],
) -> None:
    client, opener = make_client(lambda _req: json.dumps(payload).encode())
    with pytest.raises(RunStop, match="merged commit SHA"):
        client.merged_commit_sha(216)
    assert len(opener.requests) == 1


def test_rerun_action_uses_run_id_from_target_url():
    client, opener = make_client(lambda _req: b"{}")
    client.rerun_action(JOB_URL)
    expected = RERUN_ACTION_PATH.format(run_id=4281)
    assert expected in opener.requests[-1].full_url
    assert opener.requests[-1].get_method() == "POST"


def test_create_revert_pr_returns_number():
    def handler(request: Request) -> bytes:
        assert request.get_method() == "POST"
        assert json.loads(cast(bytes, request.data)) == {
            "base": "main",
            "head": "revert-cluster-upgrade",
            "title": "t",
            "body": "b",
        }
        return json.dumps({"number": 220}).encode()

    client, _opener = make_client(handler)
    assert client.create_revert_pr("main", "revert-cluster-upgrade", "t", "b") == 220


@pytest.mark.parametrize(
    "target_url", ["", "/example/planet-express/actions/jobs/4832"]
)
def test_rerun_action_rejects_url_without_run_id(target_url: str) -> None:
    client, opener = make_client(lambda _req: b"{}")
    with pytest.raises(RunStop, match="run id"):
        client.rerun_action(target_url)
    assert opener.requests == []


def test_commit_count_reads_pull_commits():
    client, opener = make_client(lambda _req: b'[{"sha":"a"},{"sha":"b"}]')
    assert client.commit_count(216) == 2
    assert opener.requests[-1].full_url.endswith("/pulls/216/commits")


def test_http_error_names_method_and_url():
    def fail(_request: Request):
        raise HTTPError(
            "https://forge.example.com/api/v1/repos/example/planet-express/pulls",
            405,
            "Method Not Allowed",
            {},
            None,
        )

    client, _opener = make_client(fail)
    with pytest.raises(RunStop, match="GET https://forge.example.com/.* 405"):
        client.open_prs()


def test_default_opener_is_urlopen():
    client = GiteaClient(BASE_URL, "tok", REPO)
    assert client._opener is urlopen


def test_authorization_header_sent_on_every_request():
    client, opener = make_client(lambda _req: b"[]")
    client.open_prs()
    assert opener.requests[0].get_header("Authorization") == "token tok"
