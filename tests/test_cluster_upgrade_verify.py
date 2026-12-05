"""Tests for version parsing and Argo CD health verification."""

from __future__ import annotations

import json

import pytest

from scripts.cluster_upgrade.verify import (
    health_regressions,
    health_snapshot,
    versions,
)

NODES_HEADER = (
    "NAME STATUS ROLES AGE VERSION INTERNAL-IP EXTERNAL-IP "
    "OS-IMAGE KERNEL-VERSION CONTAINER-RUNTIME"
)


def nodes_output(*node_versions: str) -> str:
    """Return realistic ``kubectl get nodes -o wide`` output."""
    rows = [
        f"talos-node-{index:02d} Ready "
        f"{'control-plane' if index == 1 else 'worker'} 42d {version} "
        f"192.0.2.{10 + index} <none> Talos 1.14.7 6.6.0-talos containerd://2.0.0"
        for index, version in enumerate(node_versions, start=1)
    ]
    return "\n".join([NODES_HEADER, *rows]) + "\n"


def application(
    name: str, namespace: str, health: str, sync: str = "Synced"
) -> dict[str, object]:
    return {
        "metadata": {"name": name, "namespace": namespace},
        "status": {
            "health": {"status": health},
            "sync": {"status": sync},
        },
    }


def test_versions_parse_server_tag_and_kubelet():
    talos = "Client:\n  Tag: v1.14.6\nServer:\n  Tag: v1.14.7\n"
    assert versions(talos, nodes_output("v1.37.2")) == ("v1.14.7", ("v1.37.2",))


def test_versions_reads_version_column_not_container_runtime():
    # -o wide puts CONTAINER-RUNTIME after VERSION; the trailing column is
    # not the kubelet version.
    talos = "Server:\n  Tag: v1.14.7\n"
    observed = versions(talos, nodes_output("v1.37.2"))
    assert observed[1] == ("v1.37.2",)
    assert not any("containerd" in version for version in observed[1])


def test_versions_reads_every_node_row():
    talos = "Server:\n  Tag: v1.14.7\n"
    nodes = nodes_output("v1.37.2", "v1.37.2", "v1.37.1")
    assert versions(talos, nodes) == (
        "v1.14.7",
        ("v1.37.2", "v1.37.2", "v1.37.1"),
    )


def test_versions_missing_server_section_raises():
    with pytest.raises(ValueError, match="Server tag"):
        versions("Client:\n  Tag: v1.14.6\n", nodes_output("v1.37.2"))


def test_versions_missing_tag_in_server_section_raises():
    with pytest.raises(ValueError, match="Server tag"):
        versions("Server:\n  SHA: abc123\n", nodes_output("v1.37.2"))


def test_versions_ignores_blank_lines():
    nodes = "\n" + nodes_output("v1.37.2", "v1.37.2") + "\n"
    assert versions("Server:\n  Tag: v1.14.7\n", nodes)[1] == (
        "v1.37.2",
        "v1.37.2",
    )


def test_versions_missing_node_header_raises():
    with pytest.raises(ValueError, match="kubelet version"):
        versions("Server:\n  Tag: v1.14.7\n", "talos-node-01 Ready v1.37.2\n")


def test_versions_missing_version_column_raises():
    nodes = (
        "NAME STATUS ROLES AGE CONTAINER-RUNTIME\n"
        "talos-node-01 Ready control-plane 42d containerd://2.0.0\n"
    )
    with pytest.raises(ValueError, match="kubelet version"):
        versions("Server:\n  Tag: v1.14.7\n", nodes)


def test_versions_without_node_rows_raises():
    with pytest.raises(ValueError, match="kubelet version"):
        versions("Server:\n  Tag: v1.14.7\n", NODES_HEADER + "\n")


def test_versions_with_short_node_row_raises():
    nodes = NODES_HEADER + "\ntalos-node-01 Ready\n"
    with pytest.raises(ValueError, match="kubelet version"):
        versions("Server:\n  Tag: v1.14.7\n", nodes)


def test_health_snapshot_maps_namespace_name_to_health_and_sync():
    payload = {"items": [application("gitea", "gitea", "Healthy")]}
    assert health_snapshot(json.dumps(payload)) == {
        "gitea/gitea": ("Healthy", "Synced")
    }


def test_health_snapshot_defaults_missing_status_fields():
    payload = {
        "items": [
            {
                "metadata": {"name": "gitea", "namespace": "gitea"},
                "status": {},
            }
        ]
    }
    assert health_snapshot(json.dumps(payload)) == {
        "gitea/gitea": ("Unknown", "Missing")
    }


def test_health_snapshot_collects_multiple_apps():
    payload = {
        "items": [
            application("gitea", "gitea", "Healthy"),
            application("minio", "storage", "Degraded", "OutOfSync"),
        ]
    }
    assert health_snapshot(json.dumps(payload)) == {
        "gitea/gitea": ("Healthy", "Synced"),
        "storage/minio": ("Degraded", "OutOfSync"),
    }


def test_health_snapshot_without_items_is_empty():
    assert health_snapshot(json.dumps({"items": []})) == {}


def test_health_regression_ignores_baseline_unhealthy():
    status = ("Degraded", "Synced")
    assert health_regressions({"a/a": status}, {"a/a": status}) == []


def test_health_regression_detects_healthy_to_unhealthy():
    assert health_regressions(
        {"a/a": ("Healthy", "Synced")}, {"a/a": ("Degraded", "Synced")}
    ) == ["a/a"]


def test_health_regression_detects_synced_to_out_of_sync():
    assert health_regressions(
        {"a/a": ("Healthy", "Synced")}, {"a/a": ("Healthy", "OutOfSync")}
    ) == ["a/a"]


def test_health_regression_accepts_baseline_out_of_sync():
    status = ("Healthy", "OutOfSync")
    assert health_regressions({"a/a": status}, {"a/a": status}) == []


def test_health_regression_ignores_new_apps():
    assert health_regressions({}, {"a/a": ("Degraded", "OutOfSync")}) == []


def test_health_regression_ignores_still_healthy():
    status = ("Healthy", "Synced")
    assert health_regressions({"a/a": status}, {"a/a": status}) == []


def test_health_regression_ignores_improvement():
    assert (
        health_regressions(
            {"a/a": ("Degraded", "OutOfSync")}, {"a/a": ("Healthy", "Synced")}
        )
        == []
    )


def test_health_regression_flags_missing_baseline_app():
    assert health_regressions({"a/a": ("Healthy", "Synced")}, {}) == ["a/a"]


def test_health_regression_flags_missing_unhealthy_baseline_app():
    assert health_regressions({"a/a": ("Degraded", "Synced")}, {}) == ["a/a"]


def test_health_regression_uses_baseline_order():
    before = {
        "a/a": ("Healthy", "Synced"),
        "b/b": ("Healthy", "Synced"),
        "c/c": ("Degraded", "Synced"),
    }
    after = {
        "a/a": ("Progressing", "Synced"),
        "b/b": ("Healthy", "Synced"),
        "c/c": ("Degraded", "Synced"),
    }
    assert health_regressions(before, after) == ["a/a"]
