"""Tests for upgrade orchestration and the command line entry point."""

from __future__ import annotations

import json
import runpy
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts.cluster_upgrade import __main__ as entry
from scripts.cluster_upgrade import cli
from scripts.cluster_upgrade.model import CheckInfo, PinKind, PrInfo, RunStop

REPO_ROOT = Path(__file__).resolve().parents[1]

TALOS_PATH = "infrastructure/units/public/talos/talos-cluster/terragrunt.hcl"
ANSIBLE_PATH = "ansible/roles/proxmox_base/defaults/main.yaml"
PROVIDER_PATH = "infrastructure/catalogs/public/talos/main.tf"

TALOS_SHA = "sha216"
K8S_SHA = "sha219"
TALOS_MERGED_SHA = "merged216"
K8S_MERGED_SHA = "merged219"

TALOS_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -1,3 +1,3 @@
   cluster_name = "example"
-  version = "v1.14.6"
+  version = "v1.14.7"
--- a/{ANSIBLE_PATH}
+++ b/{ANSIBLE_PATH}
@@ -1,2 +1,2 @@
-proxmox_base_talos_iso_version: v1.14.6
+proxmox_base_talos_iso_version: v1.14.7
"""

K8S_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -1,3 +1,3 @@
   version = "v1.14.7"
-  kubernetes_version = "1.37.1"
+  kubernetes_version = "1.37.2"
"""

PROVIDER_DIFF = f"""\
--- a/{PROVIDER_PATH}
+++ b/{PROVIDER_PATH}
@@ -1,2 +1,2 @@
-  version = "0.11.0"
+  version = "0.12.0"
"""

talos_pr = PrInfo(216, TALOS_SHA, TALOS_DIFF)
k8s_pr = PrInfo(219, K8S_SHA, K8S_DIFF)
provider_pr = PrInfo(1, "sha1", PROVIDER_DIFF)

JOB_URL = "/example/planet-express/actions/runs/4281/jobs/4832"
PULL_COMMAND = "git switch main && git pull --rebase --autostash"
NODES_HEADER = (
    "NAME STATUS ROLES AGE VERSION INTERNAL-IP EXTERNAL-IP "
    "OS-IMAGE KERNEL-VERSION CONTAINER-RUNTIME"
)


@pytest.fixture(autouse=True)
def runbook_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the runbook version update out of the real repository."""
    path = tmp_path / "runbook.md"
    path.write_text("Current cluster Talos version: v1.14.6.\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_RUNBOOK", path)
    return path


def applications(health: str = "Healthy", sync: str = "Synced") -> str:
    payload = {
        "items": [
            {
                "metadata": {"namespace": "argocd", "name": "gitea"},
                "status": {
                    "health": {"status": health},
                    "sync": {"status": sync},
                },
            }
        ]
    }
    return json.dumps(payload)


def talos_output(tag: str) -> str:
    return f"Client:\n  Tag: v1.14.6\nServer:\n  Tag: {tag}\n"


def nodes_output(version: str, *, lagging: str | None = None) -> str:
    """Return realistic ``kubectl get nodes -o wide`` output for three nodes."""
    node_versions = [version, version, lagging or version]
    rows = [
        f"talos-node-{index:02d} Ready "
        f"{'control-plane' if index == 1 else 'worker'} 42d {node_version} "
        f"192.0.2.{10 + index} <none> Talos 1.14.7 6.6.0-talos containerd://2.0.0"
        for index, node_version in enumerate(node_versions, start=1)
    ]
    return "\n".join([NODES_HEADER, *rows]) + "\n"


def normal_versions() -> tuple[list[str], list[str]]:
    return (
        [talos_output("v1.14.6"), talos_output("v1.14.7"), talos_output("v1.14.7")],
        [nodes_output("v1.37.1"), nodes_output("v1.37.1"), nodes_output("v1.37.2")],
    )


class Runner:
    """Records shell commands and serves captured version output."""

    def __init__(
        self,
        talos: Sequence[str] = (),
        nodes: Sequence[str] = (),
        *,
        fail_on: str | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.commands: list[str] = []
        self.captures: list[str] = []
        self.events = events if events is not None else []
        self._talos = list(talos)
        self._nodes = list(nodes)
        self._talos_index = 0
        self._nodes_index = 0
        self.fail_on = fail_on

    def __call__(self, command: str) -> int:
        self.commands.append(command)
        self.events.append(command)
        if self.fail_on is not None and self.fail_on in command:
            return 3
        return 0

    def capture(self, command: str) -> str:
        self.captures.append(command)
        self.events.append(command)
        if "stats/summary" in command:
            return "talos-node-01 6000000000\n"
        if command.startswith("talosctl version"):
            index = min(self._talos_index, len(self._talos) - 1)
            self._talos_index += 1
            return self._talos[index]
        index = min(self._nodes_index, len(self._nodes) - 1)
        self._nodes_index += 1
        return self._nodes[index]


class FakeForge:
    """Records forge calls and serves PRs, checks, and merge results."""

    def __init__(
        self,
        prs: Sequence[PrInfo],
        *,
        statuses: dict[str, list[CheckInfo]] | None = None,
        refetched: dict[str, list[CheckInfo]] | None = None,
        stale: int | None = None,
        events: list[str] | None = None,
        merged_shas: dict[int, str] | None = None,
        commit_counts: dict[int, int] | None = None,
    ) -> None:
        self.events = events if events is not None else []
        self.prs = list(prs)
        self.statuses = statuses or {}
        self.refetched = refetched or {}
        self.stale = stale
        self.merged: list[int] = []
        self.merge_methods: list[str] = []
        self.revert_prs: list[dict[str, Any]] = []
        self.status_calls: list[str] = []
        self.reruns: list[str] = []
        self.merged_shas = merged_shas or {
            216: TALOS_MERGED_SHA,
            219: K8S_MERGED_SHA,
        }
        self.commit_counts = commit_counts or {}

    def open_prs(self) -> list[PrInfo]:
        return list(self.prs)

    def pull_request(self, number: int) -> PrInfo:
        if number == self.stale:
            return PrInfo(number, "changed-sha", K8S_DIFF)
        return next(pr for pr in self.prs if pr.number == number)

    def commit_statuses(self, sha: str) -> list[CheckInfo]:
        self.status_calls.append(sha)
        if self.status_calls.count(sha) > 1:
            return list(self.refetched.get(sha, self.statuses.get(sha, [])))
        return list(self.statuses.get(sha, []))

    def rerun_action(self, target_url: str) -> None:
        self.reruns.append(target_url)

    def merge_pr(self, number: int, method: str) -> None:
        self.merged.append(number)
        self.merge_methods.append(method)
        self.events.append(f"merge:{number}")

    def merged_commit_sha(self, number: int) -> str:
        self.events.append(f"merged_sha:{number}")
        return self.merged_shas[number]

    def commit_count(self, number: int) -> int:
        return self.commit_counts.get(number, 1)

    def create_revert_pr(self, base: str, head: str, title: str, body: str) -> int:
        self.events.append("create_revert_pr")
        targets_line = next(
            line for line in body.splitlines() if line.startswith("Revert commits: ")
        )
        targets = targets_line.removeprefix("Revert commits: ").split(", ")
        self.revert_prs.append(
            {
                "base": base,
                "head": head,
                "title": title,
                "body": body,
                "targets": targets,
            }
        )
        return 220


class Health:
    """Serves health snapshots in call order."""

    def __init__(self, snapshots: Sequence[str]) -> None:
        self.snapshots = list(snapshots)
        self.calls = 0

    def __call__(self) -> str:
        index = min(self.calls, len(self.snapshots) - 1)
        self.calls += 1
        return self.snapshots[index]


def make_deps(
    prs: Sequence[PrInfo] = (talos_pr, k8s_pr),
    *,
    forge: FakeForge | None = None,
    runner: Runner | None = None,
    health: Sequence[str] | None = None,
) -> tuple[cli.Deps, FakeForge, Runner, Health]:
    talos, nodes = normal_versions()
    if forge is None:
        forge = FakeForge(prs)
    if runner is None:
        runner = Runner(talos, nodes)
    reader = Health([applications(), applications()] if health is None else health)
    return (
        cli.Deps(
            forge=forge,
            run=runner,
            capture=runner.capture,
            read_health=reader,
            sleep=lambda _seconds: None,
        ),
        forge,
        runner,
        reader,
    )


def test_happy_path_merges_then_applies_then_verifies():
    deps, forge, runner, _reader = make_deps()
    assert cli.main(deps) == 0
    assert forge.merged == [216, 219]
    assert any("talos-vms" in command for command in runner.commands)
    assert any("argocd" in command for command in runner.commands)
    assert forge.revert_prs == []


def test_k8s_only_upgrade_skips_runbook_edit(runbook_file):
    deps, _forge, _runner, _reader = make_deps(prs=[k8s_pr])
    assert cli.main(deps) == 0
    assert "Current cluster Talos version: v1.14.7." not in runbook_file.read_text()


def test_final_health_polls_until_two_stable_clean_samples():
    snapshots = [
        applications(),
        applications(health="Degraded"),
        applications(sync="OutOfSync"),
        applications(),
        applications(),
    ]
    deps, forge, _runner, reader = make_deps(health=snapshots)
    deps = cli.Deps(
        forge=deps.forge,
        run=deps.run,
        capture=deps.capture,
        read_health=reader,
        sleep=deps.sleep,
    )
    assert cli.main(deps) == 0
    assert reader.calls == len(snapshots)
    assert forge.revert_prs == []


def test_health_poll_requires_two_stable_samples(monkeypatch):
    monkeypatch.setattr(cli, "_HEALTH_ATTEMPTS", 1)
    snapshots = [applications(), applications()]
    deps, forge, _runner, reader = make_deps(health=snapshots)
    deps = cli.Deps(
        forge=deps.forge,
        run=deps.run,
        capture=deps.capture,
        read_health=reader,
        sleep=deps.sleep,
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]


def test_persistent_health_regression_still_reverts_after_polling():
    deps, forge, _runner, reader = make_deps(
        health=[applications(), applications(health="Degraded")]
    )
    deps = cli.Deps(
        forge=deps.forge,
        run=deps.run,
        capture=deps.capture,
        read_health=reader,
        sleep=deps.sleep,
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]
    assert reader.calls == 1 + cli._HEALTH_ATTEMPTS


def test_unlabeled_pin_prs_are_processed():
    unlabeled_talos = PrInfo(216, TALOS_SHA, TALOS_DIFF)
    unlabeled_k8s = PrInfo(219, K8S_SHA, K8S_DIFF)
    deps, forge, _runner, _reader = make_deps(prs=[unlabeled_talos, unlabeled_k8s])
    assert cli.main(deps) == 0
    assert forge.merged == [216, 219]


def test_k8s_health_regression_reverts_both_pins():
    deps, forge, _runner, _reader = make_deps(
        health=[applications(), applications("Degraded")]
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]


def test_sync_regression_reverts_both_pins():
    deps, forge, _runner, _reader = make_deps(
        health=[applications(), applications(sync="OutOfSync")]
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]


def test_stop_reports_baseline_node_disk(capsys):
    deps, _forge, _runner, _reader = make_deps(
        health=[applications(), applications("Degraded")]
    )
    assert cli.main(deps) == 1
    output = capsys.readouterr().out
    assert "Baseline node disk free bytes: talos-node-01 6000000000" in output


def test_baseline_out_of_sync_stays_acceptable():
    deps, forge, _runner, _reader = make_deps(
        health=[applications(sync="OutOfSync"), applications(sync="OutOfSync")]
    )
    assert cli.main(deps) == 0
    assert forge.revert_prs == []


def test_precondition_failure_stops_before_merge():
    talos, nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(talos, nodes, fail_on="command -v")
    )
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []


def test_stale_head_sha_stops_before_merge():
    deps, forge, _runner, _reader = make_deps(
        forge=FakeForge([talos_pr, k8s_pr], stale=216)
    )
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []


def test_provider_bump_only_exits_zero_and_reports(capsys):
    provider = PrInfo(
        1,
        "sha1",
        PROVIDER_DIFF,
        "chore(deps): update terraform talos",
        "renovate/terraform-talos",
    )
    deps, forge, runner, _reader = make_deps(prs=[provider])
    assert cli.main(deps) == 0
    assert forge.merged == []
    output = capsys.readouterr().out
    assert "#1" in output
    assert "chore(deps): update terraform talos" in output
    assert "renovate/terraform-talos" in output
    assert runner.commands == []


def test_entrypoint_reads_env_and_calls_main(monkeypatch):
    calls: list[int] = []

    def fake_main(deps: cli.Deps) -> int:
        assert deps.forge._base == "https://forge.example.com"
        assert deps.forge._repo == "example/planet-express"
        assert deps.forge._token == "token"
        calls.append(0)
        return 0

    monkeypatch.setenv("FORGE_URL", "https://forge.example.com")
    monkeypatch.setenv("FORGE_TOKEN", "token")
    monkeypatch.setenv("FORGE_REPO", "example/planet-express")
    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(
        entry.subprocess,
        "check_output",
        lambda *_args, **_kwargs: json.dumps({"talos-controller-01": "192.0.2.30"}),
    )
    monkeypatch.delitem(sys.modules, "scripts.cluster_upgrade.__main__")
    with pytest.raises(SystemExit) as raised:
        runpy.run_module("scripts.cluster_upgrade", run_name="__main__")
    assert raised.value.code == 0
    assert calls == [0]


def test_entrypoint_controller_ip_reads_live_topology(monkeypatch):
    seen: dict[str, object] = {}

    def fake_check_output(command: Sequence[str], *, text: bool) -> str:
        seen["command"] = list(command)
        seen["text"] = text
        return json.dumps(
            {
                "talos-controller-01": "192.0.2.30",
                "talos-worker-01": "192.0.2.31",
            }
        )

    monkeypatch.setattr(entry.subprocess, "check_output", fake_check_output)
    assert entry.controller_ip() == "192.0.2.30"
    assert seen["command"] == [
        "terragrunt",
        "output",
        "-json",
        "ip_addresses",
        "--working-dir=infrastructure/units/public/proxmox/talos-vms",
    ]
    assert seen["text"] is True


class FakeProcess:
    """Minimal Popen stand-in that supports the context manager protocol."""

    def __init__(self, text: str, code: int, on_wait=None) -> None:
        self.stdout = iter([text] if text else [])
        self.code = code
        self.on_wait = on_wait

    def __enter__(self):
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def wait(self) -> int:
        if self.on_wait is not None:
            self.on_wait()
        return self.code


def test_entrypoint_reports_missing_forge_env(monkeypatch, capsys):
    monkeypatch.setenv("FORGE_URL", "https://forge.example.com")
    monkeypatch.setenv("FORGE_REPO", "example/planet-express")
    monkeypatch.delenv("FORGE_TOKEN", raising=False)
    assert entry.bootstrap() == 1
    assert "FORGE_TOKEN is not set" in capsys.readouterr().out


def test_entrypoint_capture_returns_stdout(monkeypatch):
    monkeypatch.setattr(
        entry.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess("cmd", 0, "v1.14.7", ""),
    )
    assert entry.capture("cmd") == "v1.14.7"


def test_entrypoint_capture_stops_on_failure(monkeypatch):
    monkeypatch.setattr(
        entry.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess("cmd", 3, "", "bad"),
    )
    with pytest.raises(RunStop, match="command failed with 3"):
        entry.capture("cmd")


def test_entrypoint_resolves_controller_ip_once(monkeypatch):
    calls: list[str] = []
    commands: list[str] = []
    monkeypatch.setenv("FORGE_URL", "https://forge.example.com")
    monkeypatch.setenv("FORGE_TOKEN", "token")
    monkeypatch.setenv("FORGE_REPO", "example/planet-express")
    monkeypatch.setattr(
        entry, "controller_ip", lambda: calls.append("read") or "192.0.2.30"
    )
    monkeypatch.setattr(
        entry.subprocess,
        "Popen",
        lambda command, **_kwargs: commands.append(command) or FakeProcess("", 0),
    )

    def fake_main(deps: cli.Deps) -> int:
        deps.run("talosctl -n <controller-ip> version")
        deps.run("kubectl -n <controller-ip> get pods")
        return 0

    monkeypatch.setattr(entry, "main", fake_main)
    assert entry.bootstrap() == 0
    assert calls == ["read"]
    assert all("192.0.2.30" in command for command in commands)


def test_entrypoint_shell_run_streams_output_before_wait(monkeypatch, capsys):
    seen: dict[str, str] = {}
    process = FakeProcess(
        "first line\nsecond line\n",
        0,
        on_wait=lambda: seen.__setitem__("at_wait", capsys.readouterr().out),
    )
    monkeypatch.setattr(entry.subprocess, "Popen", lambda *_args, **_kwargs: process)
    assert entry.shell_run("kubectl get nodes", "192.0.2.30") == 0
    assert seen["at_wait"] == "first line\nsecond line\n"


def test_entrypoint_shell_run_resolves_placeholder(monkeypatch):
    seen: dict[str, object] = {}
    monkeypatch.setattr(entry, "controller_ip", lambda: "192.0.2.30")

    def fake_popen(command: str, **kwargs: object):
        seen["command"] = command
        seen["shell"] = kwargs.get("shell")
        return FakeProcess("", 7)

    monkeypatch.setattr(entry.subprocess, "Popen", fake_popen)
    assert entry.shell_run("talosctl -n <controller-ip> version", "192.0.2.30") == 7
    assert seen == {"command": "talosctl -n 192.0.2.30 version", "shell": True}


def test_entrypoint_shell_run_without_placeholder_skips_topology(monkeypatch):
    monkeypatch.setattr(entry, "controller_ip", lambda: pytest.fail("topology read"))
    monkeypatch.setattr(
        entry.subprocess,
        "Popen",
        lambda *_args, **_kwargs: FakeProcess("nodes ready\n", 0),
    )
    assert entry.shell_run("kubectl get nodes", "192.0.2.30") == 0


def test_entrypoint_lock_release_404_is_non_fatal(monkeypatch):
    seen: list[object] = []

    def fake_run(command: object, **_kwargs: object):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, "{}", "")

    def fake_popen(*_args: object, **_kwargs: object):
        return FakeProcess(
            "Error releasing the state lock: failed to retrieve s3 lock info: "
            "NoSuchKey: Key not found",
            1,
        )

    monkeypatch.setattr(entry.subprocess, "run", fake_run)
    monkeypatch.setattr(entry.subprocess, "Popen", fake_popen)
    command = "(cd infrastructure/units/public/talos/talos-cluster && terragrunt apply)"
    assert entry.shell_run(command, "192.0.2.30") == 0
    assert seen == [
        [
            "terragrunt",
            "state",
            "pull",
            "--working-dir=infrastructure/units/public/talos/talos-cluster",
        ]
    ]


def test_entrypoint_other_apply_failure_stays_fatal(monkeypatch):
    run_mock = Mock()

    def fake_popen(*_args: object, **_kwargs: object):
        return FakeProcess("Error: provisioner failed", 1)

    monkeypatch.setattr(entry.subprocess, "run", run_mock)
    monkeypatch.setattr(entry.subprocess, "Popen", fake_popen)
    assert entry.shell_run("terragrunt apply", "192.0.2.30") == 1
    run_mock.assert_not_called()


def test_entrypoint_read_health_uses_kubectl(monkeypatch):
    seen: dict[str, object] = {}

    def fake_check_output(command: Sequence[str], *, text: bool) -> str:
        seen["command"] = list(command)
        seen["text"] = text
        return "{}"

    monkeypatch.setattr(entry.subprocess, "check_output", fake_check_output)
    assert entry.read_health() == "{}"
    assert seen == {
        "command": ["kubectl", "get", "applications", "-A", "-o", "json"],
        "text": True,
    }


def test_revert_pr_from_previous_run_is_not_merged():
    revert = PrInfo(
        226,
        TALOS_SHA,
        TALOS_DIFF,
        "Revert cluster upgrade",
        "revert-cluster-upgrade",
    )
    deps, forge, _runner, _reader = make_deps(prs=[revert, talos_pr, k8s_pr])
    assert cli.main(deps) == 0
    assert forge.merged == [216, 219]


def test_out_of_scope_prs_are_reported_without_stopping(capsys):
    deps, forge, runner, _reader = make_deps(prs=[provider_pr, talos_pr, k8s_pr])
    assert cli.main(deps) == 0
    assert forge.merged == [216, 219]
    assert "#1" in capsys.readouterr().out
    assert any("argocd" in command for command in runner.commands)


def test_merge_method_is_pinned():
    deps, forge, _runner, _reader = make_deps()
    assert cli.main(deps) == 0
    assert forge.merge_methods == ["rebase", "rebase"]


def test_checks_use_latest_status_per_context_and_rerun_once():
    failing = CheckInfo("Tofu Plan", "failure", JOB_URL)
    stale_success = CheckInfo("Tofu Plan", "success", "/old")
    forge = FakeForge(
        [talos_pr, k8s_pr],
        # Gitea is queried with sort=oldest, so the last entry is current.
        statuses={TALOS_SHA: [stale_success, failing]},
        refetched={TALOS_SHA: [CheckInfo("Tofu Plan", "success", JOB_URL)]},
    )
    deps, forge, runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 0
    assert forge.reruns == [JOB_URL]
    assert forge.merged == [216, 219]
    assert runner.commands


def test_still_failing_check_stops_before_merge():
    failing = CheckInfo("Tofu Plan", "failure", JOB_URL)
    forge = FakeForge(
        [talos_pr, k8s_pr],
        statuses={TALOS_SHA: [failing]},
        refetched={TALOS_SHA: [failing]},
    )
    deps, forge, _runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []
    assert forge.reruns == [JOB_URL]


def test_stale_head_on_second_pr_reverts_merged_talos_pin():
    deps, forge, _runner, _reader = make_deps(
        forge=FakeForge([talos_pr, k8s_pr], stale=219)
    )
    assert cli.main(deps) == 1
    assert forge.merged == [216]
    assert forge.revert_prs[0]["body"].find(TALOS_MERGED_SHA) >= 0
    assert forge.revert_prs[0]["head"] == "revert-cluster-upgrade"
    assert forge.revert_prs[0]["base"] == "main"


def test_talos_tag_mismatch_reverts_talos_pin():
    talos = [talos_output("v1.14.6"), talos_output("v1.14.6"), talos_output("v1.14.6")]
    _talos, nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(runner=Runner(talos, nodes))
    assert cli.main(deps) == 1
    assert forge.merged == [216]
    assert TALOS_MERGED_SHA in forge.revert_prs[0]["body"]


def test_talos_phase_waits_for_new_server_tag():
    talos = [
        talos_output("v1.14.6"),
        talos_output("v1.14.6"),
        talos_output("v1.14.7"),
    ]
    nodes = [
        nodes_output("v1.37.1"),
        nodes_output("v1.37.1"),
        nodes_output("v1.37.1"),
        nodes_output("v1.37.2"),
    ]
    deps, forge, _runner, _reader = make_deps(runner=Runner(talos, nodes))
    assert cli.main(deps) == 0
    assert forge.revert_prs == []


def test_talos_phase_kubelet_mismatch_reverts_talos_pin():
    talos, _nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(
            talos,
            [nodes_output("v1.37.1"), nodes_output("v1.38.0"), nodes_output("v1.38.0")],
        )
    )
    assert cli.main(deps) == 1
    assert forge.merged == [216]
    assert TALOS_MERGED_SHA in forge.revert_prs[0]["body"]


def test_k8s_phase_kubelet_mismatch_reverts_both_pins():
    talos, _nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(
            talos,
            [nodes_output("v1.37.1"), nodes_output("v1.37.1"), nodes_output("v1.37.1")],
        )
    )
    assert cli.main(deps) == 1
    assert forge.merged == [216, 219]
    assert TALOS_MERGED_SHA in forge.revert_prs[0]["body"]
    assert K8S_MERGED_SHA in forge.revert_prs[0]["body"]


def test_k8s_phase_waits_for_lagging_node():
    talos, _nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(
            talos,
            [
                nodes_output("v1.37.1"),
                nodes_output("v1.37.1"),
                nodes_output("v1.37.2", lagging="v1.37.1"),
                nodes_output("v1.37.2"),
            ],
        )
    )
    assert cli.main(deps) == 0
    assert forge.merged == [216, 219]
    assert forge.revert_prs == []


def test_persistent_lagging_node_stops_k8s_phase():
    talos, _nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(
            talos,
            [
                nodes_output("v1.37.1"),
                nodes_output("v1.37.1"),
                nodes_output("v1.37.2", lagging="v1.37.1"),
            ],
        )
    )
    assert cli.main(deps) == 1
    assert forge.merged == [216, 219]
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]


def test_revert_targets_are_merged_commit_shas_not_head_shas():
    deps, forge, _runner, _reader = make_deps(
        health=[applications(), applications("Degraded")]
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]
    assert TALOS_SHA not in forge.revert_prs[0]["targets"]
    assert K8S_SHA not in forge.revert_prs[0]["targets"]


def test_multi_commit_pr_stops_before_merge():
    forge = FakeForge([talos_pr, k8s_pr], commit_counts={216: 2})
    deps, forge, _runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []


def test_merge_retries_after_forge_reports_not_mergeable():
    class RetryForge(FakeForge):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.attempts = 0

        def merge_pr(self, number: int, method: str) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise RunStop("POST /pulls/216/merge 405: Method Not Allowed")
            super().merge_pr(number, method)

    forge = RetryForge([talos_pr, k8s_pr])
    deps, _forge, _runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 0
    assert forge.attempts == 3


def test_merge_does_not_retry_other_forge_errors():
    class FailForge(FakeForge):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.attempts = 0

        def merge_pr(self, number: int, method: str) -> None:
            self.attempts += 1
            raise RunStop("POST /pulls/216/merge 500: Server Error")

    forge = FailForge([talos_pr, k8s_pr])
    deps, _forge, _runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 1
    assert forge.attempts == 1
    assert forge.merged == []


def test_merge_stops_after_retry_limit():
    class FailForge(FakeForge):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.attempts = 0

        def merge_pr(self, number: int, method: str) -> None:
            self.attempts += 1
            raise RunStop("POST /pulls/216/merge 405: Method Not Allowed")

    forge = FailForge([talos_pr, k8s_pr])
    deps, _forge, _runner, _reader = make_deps(forge=forge)
    assert cli.main(deps) == 1
    assert forge.attempts == 2


def test_merged_sha_fetched_immediately_after_merge():
    events: list[str] = []
    talos, nodes = normal_versions()
    forge = FakeForge([talos_pr, k8s_pr], events=events)
    runner = Runner(talos, nodes, events=events)
    deps, _forge, _runner, _reader = make_deps(forge=forge, runner=runner)
    assert cli.main(deps) == 0

    merge = events.index("merge:216")
    assert events[merge + 1] == "merged_sha:216"
    assert events[merge + 2] == PULL_COMMAND
    second_merge = events.index("merge:219")
    assert events[second_merge + 1] == "merged_sha:219"
    assert events[second_merge + 2] == PULL_COMMAND


def test_revert_policy_lives_in_cli():
    assert cli.revert_targets.__module__ == cli.__name__
    assert cli.revert_body.__module__ == cli.__name__
    assert cli.revert_targets(PinKind.TALOS, ["sha216", "sha219"]) == ["sha216"]
    assert cli.revert_targets(PinKind.K8S, ["sha216", "sha219"]) == [
        "sha216",
        "sha219",
    ]
    assert "Talos does not downgrade" in cli.revert_body(["sha216"], "stop reason")


def test_talos_phase_updates_runbook_version(runbook_file):
    deps, _forge, _runner, _reader = make_deps()
    assert cli.main(deps) == 0
    assert "Current cluster Talos version: v1.14.7." in runbook_file.read_text()


def test_runbook_version_edit_is_committed(runbook_file):
    deps, _forge, runner, _reader = make_deps()
    assert cli.main(deps) == 0
    expected = (
        f"git add {shlex.quote(str(runbook_file))} && "
        'git commit -m "docs: record upgraded Talos version"'
    )
    assert expected in runner.commands


def test_runbook_commit_failure_after_health_passes_opens_no_revert_pr(capsys):
    talos, nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(talos, nodes, fail_on="git commit")
    )
    assert cli.main(deps) == 1
    assert forge.merged == [216, 219]
    assert forge.revert_prs == []
    assert "Stopped: command failed with 3: git add" in capsys.readouterr().out


def test_unexpected_runbook_error_after_health_passes_opens_no_revert_pr(
    monkeypatch, capsys
):
    def broken_update(_path: Path, _version: str) -> None:
        raise ValueError("runbook line missing")

    monkeypatch.setattr(cli, "update_runbook_version", broken_update)
    deps, forge, _runner, _reader = make_deps()
    assert cli.main(deps) == 1
    assert forge.merged == [216, 219]
    assert forge.revert_prs == []
    assert "unexpected ValueError: runbook line missing" in capsys.readouterr().out


def test_unexpected_health_error_after_merge_still_opens_revert_pr(monkeypatch, capsys):
    original = cli.health_snapshot
    calls = 0

    def flaky_snapshot(payload: str) -> dict[str, tuple[str, str]]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyError("health")
        return original(payload)

    monkeypatch.setattr(cli, "health_snapshot", flaky_snapshot)
    deps, forge, _runner, _reader = make_deps()
    assert cli.main(deps) == 1
    assert forge.merged == [216, 219]
    assert forge.revert_prs[0]["targets"] == [TALOS_MERGED_SHA, K8S_MERGED_SHA]
    assert "unexpected KeyError: 'health'" in capsys.readouterr().out


def test_duplicate_revert_pr_reports_cleanly(monkeypatch, capsys):
    deps, forge, _runner, _reader = make_deps(
        health=[applications(), applications("Degraded")]
    )

    def duplicate(base, head, title, body):
        raise RunStop("POST /pulls 422: pull request already exists")

    monkeypatch.setattr(forge, "create_revert_pr", duplicate)
    assert cli.main(deps) == 1
    output = capsys.readouterr().out
    assert "Argo CD health regression" in output
    assert "Revert preparation failed: POST /pulls 422" in output


def test_revert_preparation_failure_reports_both_errors(capsys):
    talos, nodes = normal_versions()
    deps, forge, _runner, _reader = make_deps(
        runner=Runner(talos, nodes, fail_on="git revert"),
        health=[applications(), applications("Degraded")],
    )
    assert cli.main(deps) == 1
    assert forge.revert_prs == []
    output = capsys.readouterr().out
    assert "Stopped: Argo CD health regression:" in output
    assert "Revert preparation failed: command failed with 3: git revert" in output


def test_new_pin_defaults_to_empty_string():
    assert cli._new_pin(talos_pr, "kubernetes_version") == ""
    assert cli._new_pin(talos_pr, "version") == "v1.14.7"


def test_current_status_keeps_last_entry_per_context():
    stale = CheckInfo("Tofu Plan", "failure", "/old")
    success = CheckInfo("Tofu Plan", "success", JOB_URL)
    other = CheckInfo("Python CI", "success", "/ci")
    assert cli.latest_status([stale, success, other]) == {
        "Tofu Plan": success,
        "Python CI": other,
    }


def test_capture_failure_stops():
    deps, forge, _runner, _reader = make_deps()

    def broken_capture(_command: str) -> str:
        raise RunStop("command failed with 3: talosctl version")

    deps = cli.Deps(
        forge=deps.forge,
        run=deps.run,
        capture=broken_capture,
        read_health=deps.read_health,
        sleep=deps.sleep,
    )
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []


def test_two_prs_of_same_kind_stop_without_revert():
    deps, forge, _runner, _reader = make_deps(prs=[talos_pr, talos_pr])
    assert cli.main(deps) == 1
    assert forge.merged == []
    assert forge.revert_prs == []


def test_main_is_pulled_after_each_merge_before_apply():
    events: list[str] = []
    talos, nodes = normal_versions()
    forge = FakeForge([talos_pr, k8s_pr], events=events)
    runner = Runner(talos, nodes, events=events)
    deps, _forge, _runner, _reader = make_deps(forge=forge, runner=runner)
    assert cli.main(deps) == 0

    assert events.count(PULL_COMMAND) == 2
    for merge in ("merge:216", "merge:219"):
        pull_index = events.index(PULL_COMMAND, events.index(merge))
        assert pull_index == events.index(merge) + 2

    talos_apply = next(
        index
        for index, event in enumerate(events)
        if "talos-vms" in event and "terragrunt apply" in event
    )
    assert events.index(PULL_COMMAND) < talos_apply
    k8s_apply = [
        index
        for index, event in enumerate(events)
        if "talos-cluster" in event and "terragrunt apply" in event
    ][-1]
    assert events.index(PULL_COMMAND, events.index("merge:219")) < k8s_apply


def test_revert_branch_created_and_pushed_before_pr():
    events: list[str] = []
    talos, nodes = normal_versions()
    forge = FakeForge([talos_pr, k8s_pr], events=events)
    runner = Runner(talos, nodes, events=events)
    deps, _forge, _runner, _reader = make_deps(
        forge=forge,
        runner=runner,
        health=[applications(), applications("Degraded")],
    )
    assert cli.main(deps) == 1

    after_second_merge = events[events.index("merge:219") + 1 :]
    git_events = [
        event
        for event in after_second_merge
        if event.startswith("git ") or event == "create_revert_pr"
    ]
    assert git_events == [
        PULL_COMMAND,
        "git switch -C revert-cluster-upgrade main",
        f"git revert --no-edit {TALOS_MERGED_SHA}",
        f"git revert --no-edit {K8S_MERGED_SHA}",
        "git push --force-with-lease -u origin revert-cluster-upgrade",
        "git switch main",
        "create_revert_pr",
    ]
    assert not any(
        "reset --hard" in event or "checkout --" in event for event in events
    )


def test_runbook_documents_automation_entry_point():
    runbook = (REPO_ROOT / "docs/runbooks/talos-k8s-upgrade.md").read_text(
        encoding="utf-8"
    )
    assert "uv run python -m scripts.cluster_upgrade" in runbook


def test_adr_for_automated_upgrade_exists():
    adr = REPO_ROOT / "docs/decisions/ADR-024-automated-cluster-upgrades.md"
    assert adr.is_file()
