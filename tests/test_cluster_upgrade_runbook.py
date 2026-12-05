"""Tests for runbook command sets and runbook version updates."""

from __future__ import annotations

import pytest

from scripts.cluster_upgrade.model import PinKind, RunStop
from scripts.cluster_upgrade.runbook import (
    apply_commands,
    post_upgrade_commands,
    preconditions,
    run_all,
    update_runbook_version,
)


def test_preconditions_include_size_provider_lock_and_clean_tree():
    cmds = preconditions()
    assert any("kubectl get nodes" in c for c in cmds)
    assert any("check_provider_locks.py" in c for c in cmds)
    assert any("git status --porcelain" in c for c in cmds)


def test_preconditions_enforce_controller_size_from_controller_block():
    cmds = preconditions()
    size_cmds = [c for c in cmds if "vcores" in c and "vram" in c]
    assert len(size_cmds) == 1
    cmd = size_cmds[0]
    assert "talos-controller-01" in cmd
    assert "cores>=4" in cmd
    assert "ram>=4096" in cmd


def test_preconditions_pin_talos_provider():
    cmds = preconditions()
    assert any("0.12.0" in c for c in cmds)


def test_preconditions_check_required_tools():
    cmds = preconditions()
    assert any("command -v" in c for c in cmds)


def test_talos_apply_sequence():
    cmds = apply_commands(PinKind.TALOS)
    assert any("state pull" in c for c in cmds)
    assert any("etcd snapshot" in c for c in cmds)
    assert any("talos-vms" in c for c in cmds)
    assert any("talos-cluster" in c for c in cmds)


def test_talos_apply_order_plans_before_apply_and_vms_before_cluster():
    cmds = apply_commands(PinKind.TALOS)
    vms_plan = next(i for i, c in enumerate(cmds) if "talos-vms" in c and "plan" in c)
    cluster_plan = next(
        i for i, c in enumerate(cmds) if "talos-cluster" in c and "plan" in c
    )
    vms_apply = next(i for i, c in enumerate(cmds) if "talos-vms" in c and "apply" in c)
    cluster_apply = next(
        i for i, c in enumerate(cmds) if "talos-cluster" in c and "apply" in c
    )
    assert vms_plan < cluster_plan < vms_apply < cluster_apply


def test_talos_apply_backs_up_talosconfig():
    cmds = apply_commands(PinKind.TALOS)
    assert any("talosconfig" in c for c in cmds)


def test_k8s_apply_only_cluster():
    cmds = apply_commands(PinKind.K8S)
    assert any("talos-cluster" in c for c in cmds)
    assert not any("talos-vms" in c for c in cmds)


def test_other_apply_has_no_commands():
    assert apply_commands(PinKind.OTHER) == []


def test_post_upgrade_steps_include_argocd_and_dns():
    cmds = post_upgrade_commands()
    assert any("argocd" in c for c in cmds)
    assert any("coredns" in c.lower() for c in cmds)


def test_post_upgrade_restarts_and_checks_both_argocd_deployments():
    cmds = post_upgrade_commands()
    for deployment in ("argocd-server", "argocd-repo-server"):
        assert any(f"rollout restart deployment/{deployment}" in c for c in cmds)
        assert any(f"rollout status deployment/{deployment}" in c for c in cmds)
    assert any("get applications" in c for c in cmds)


def test_post_upgrade_checks_coredns_forward_and_resolution():
    cmds = post_upgrade_commands()
    assert any("forward ." in c for c in cmds)
    assert any("nslookup" in c for c in cmds)


def test_post_upgrade_dns_check_uses_upstream_name():
    expected = (
        "kubectl run dnsok --rm -i --restart=Never --image=busybox:1.36 "
        "-- nslookup example.com"
    )
    assert expected in post_upgrade_commands()


def test_run_all_passes_each_command_to_runner():
    seen: list[str] = []
    assert run_all(["one", "two"], lambda cmd: seen.append(cmd) or 0) is None
    assert seen == ["one", "two"]


def test_run_all_stops_on_nonzero():
    with pytest.raises(RunStop):
        run_all(["one"], lambda cmd: 1)


def test_run_all_stops_before_later_commands():
    seen: list[str] = []
    with pytest.raises(RunStop) as raised:
        run_all(["one", "two"], lambda cmd: seen.append(cmd) or 3)
    assert seen == ["one"]
    assert "one" in raised.value.message
    assert "3" in raised.value.message


def test_update_runbook_version_replaces_current_line(tmp_path):
    path = tmp_path / "runbook.md"
    path.write_text("Current cluster Talos version: v1.14.6. More text.")
    update_runbook_version(path, "v1.14.7")
    assert "v1.14.7" in path.read_text()
    assert "v1.14.6" not in path.read_text()


def test_update_runbook_version_replaces_mid_line_current_version(tmp_path):
    path = tmp_path / "runbook.md"
    original = (
        "bottom. Current cluster Talos version: v1.14.6. "
        "The worked example below uses v1.12.4.\n"
    )
    path.write_text(original)
    update_runbook_version(path, "v1.14.7")
    assert path.read_text() == original.replace(
        "bottom. Current cluster Talos version: v1.14.6.",
        "bottom. Current cluster Talos version: v1.14.7.",
    )


def test_update_runbook_version_keeps_surrounding_text(tmp_path):
    path = tmp_path / "runbook.md"
    original = "Title\nCurrent cluster Talos version: v1.14.6. More text.\nEnd\n"
    path.write_text(original)
    update_runbook_version(path, "v1.15.0")
    assert path.read_text() == original.replace("v1.14.6", "v1.15.0")


def test_update_runbook_version_without_current_line_raises(tmp_path):
    path = tmp_path / "runbook.md"
    path.write_text("No version line here.\n")
    with pytest.raises(ValueError, match="Current cluster Talos version"):
        update_runbook_version(path, "v1.14.7")
    assert path.read_text() == "No version line here.\n"
