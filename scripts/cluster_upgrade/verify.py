"""Parse version output and compare Argo CD application health."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

_HEALTHY = "Healthy"
_SYNCED = "Synced"
_OUT_OF_SYNC = "OutOfSync"
_NOT_FOUND = "kubelet version not found in kubectl get nodes output"

_SERVER_TAG = re.compile(r"^[ \t]*Tag:[ \t]*(\S+)", re.MULTILINE)


def _server_tag(talos_output: str) -> str:
    """Return the Tag from the Server section of ``talosctl version``."""
    _, separator, server_block = talos_output.partition("Server:")
    if not separator:
        raise ValueError("Server tag not found in talosctl version output")
    match = _SERVER_TAG.search(server_block)
    if match is None:
        raise ValueError("Server tag not found in talosctl version output")
    return match.group(1)


def _kubelet_versions(nodes_output: str) -> tuple[str, ...]:
    """Return the VERSION column of every node row of ``kubectl get nodes``."""
    header: list[str] = []
    data: list[list[str]] = []
    for line in nodes_output.splitlines():
        columns = line.split()
        if not columns:
            continue
        if columns[0] == "NAME":
            header = columns
            continue
        data.append(columns)
    if "VERSION" not in header:
        raise ValueError(_NOT_FOUND)
    index = header.index("VERSION")
    if not data or any(len(row) <= index for row in data):
        raise ValueError(_NOT_FOUND)
    return tuple(row[index] for row in data)


def versions(talos_output: str, nodes_output: str) -> tuple[str, tuple[str, ...]]:
    """Return the Talos server tag and the kubelet version of every node."""
    return _server_tag(talos_output), _kubelet_versions(nodes_output)


def health_snapshot(applications_json: str) -> dict[str, tuple[str, str]]:
    """Map ``namespace/name`` to health and sync status for each application."""
    payload = json.loads(applications_json)
    snapshot: dict[str, tuple[str, str]] = {}
    for item in payload["items"]:
        metadata = item["metadata"]
        key = f"{metadata['namespace']}/{metadata['name']}"
        status = item.get("status", {})
        health = status.get("health") or {}
        sync = status.get("sync") or {}
        snapshot[key] = (
            str(health.get("status", "Unknown")),
            str(sync.get("status", "Missing")),
        )
    return snapshot


def health_regressions(
    before: Mapping[str, tuple[str, str]], after: Mapping[str, tuple[str, str]]
) -> list[str]:
    """Return baseline apps whose health or sync status regressed.

    A healthy app that is no longer healthy regresses. A synced app that is
    now out of sync regresses. A baseline that is already unhealthy or out of
    sync stays acceptable while it does not get worse.
    """
    regressions: list[str] = []
    for name, (health, sync) in before.items():
        current = after.get(name)
        if current is None:
            regressions.append(name)
            continue
        new_health, new_sync = current
        if (
            health == _HEALTHY
            and new_health != _HEALTHY
            or sync == _SYNCED
            and new_sync == _OUT_OF_SYNC
        ):
            regressions.append(name)
    return regressions
