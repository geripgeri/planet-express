"""Orchestrate the two-phase Talos and Kubernetes upgrade."""

from __future__ import annotations

import shlex
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.cluster_upgrade.checks import evaluate, latest_status
from scripts.cluster_upgrade.discovery import changed_pins, classify, order
from scripts.cluster_upgrade.forge import GiteaClient
from scripts.cluster_upgrade.model import CheckInfo, PinKind, PrInfo, RunStop
from scripts.cluster_upgrade.runbook import (
    apply_commands,
    post_upgrade_commands,
    preconditions,
    run_all,
    update_runbook_version,
)
from scripts.cluster_upgrade.verify import health_regressions, health_snapshot, versions

_MERGE_METHOD = "rebase"
_BASE_BRANCH = "main"
_REVERT_BRANCH = "revert-cluster-upgrade"
_REVERT_TITLE = "Revert cluster upgrade"
_RUNBOOK_COMMIT_MESSAGE = "docs: record upgraded Talos version"
_PULL_COMMAND = "git switch main && git pull --rebase --autostash"
_RUNBOOK = Path("docs/runbooks/talos-k8s-upgrade.md")
_TALOS_VERSION_COMMAND = "talosctl version"
_NODES_VERSION_COMMAND = "kubectl get nodes -o wide"
_HEALTH_ATTEMPTS = 12
_HEALTH_INTERVAL = 10.0
_HEALTH_STABLE_SAMPLES = 2
_VERSION_ATTEMPTS = 12
_VERSION_INTERVAL = 10.0
_MERGE_ATTEMPTS = 2
_DISK_COMMAND = (
    "for n in $(kubectl get nodes -o name | sed 's|node/||'); do "
    "printf '%s ' \"$n\"; "
    "kubectl get --raw /api/v1/nodes/$n/proxy/stats/summary "
    "| jq -r '.node.fs.availableBytes // 0'; "
    "done || true"
)


@dataclass(frozen=True)
class Deps:
    """Injected boundaries of the upgrade run."""

    forge: GiteaClient
    run: Callable[[str], int]
    capture: Callable[[str], str]
    read_health: Callable[[], str]
    sleep: Callable[[float], None] = time.sleep


def _version_outputs(deps: Deps) -> tuple[str, str]:
    """Return the live Talos version text and the live node list text."""
    return (
        deps.capture(_TALOS_VERSION_COMMAND),
        deps.capture(_NODES_VERSION_COMMAND),
    )


def _new_pin(pr: PrInfo, key: str) -> str:
    """Return the new value of a pin changed by a pull request."""
    return next(
        (change.new for change in changed_pins(pr.diff) if change.key == key), ""
    )


def _poll_health(deps: Deps, baseline: dict[str, tuple[str, str]]) -> list[str]:
    """Wait for Argo CD health to settle, then return remaining regressions.

    A clean result must hold for two consecutive samples. A transient
    regression clears when later samples are clean. A regression that stays
    through every attempt is returned at the end.
    """
    regressions: list[str] = []
    stable = 0
    for attempt in range(_HEALTH_ATTEMPTS):
        after = health_snapshot(deps.read_health())
        regressions = health_regressions(baseline, after)
        if regressions:
            stable = 0
        else:
            stable += 1
            if stable >= _HEALTH_STABLE_SAMPLES:
                return []
        if attempt < _HEALTH_ATTEMPTS - 1:
            deps.sleep(_HEALTH_INTERVAL)
    return regressions or ["Argo CD health did not stabilize"]


def _stop_reason(error: Exception) -> str:
    """Return the reason reported for a stopped upgrade run."""
    if isinstance(error, RunStop):
        return error.message
    return f"unexpected {type(error).__name__}: {error}"


def _gate(deps: Deps, pr: PrInfo) -> None:
    """Rerun each failing check once and stop when one still fails."""
    sha = pr.head_sha

    def refetch(context: str) -> Sequence[CheckInfo]:
        current = latest_status(deps.forge.commit_statuses(sha)).get(context)
        return [current] if current is not None else []

    failing = evaluate(
        list(latest_status(deps.forge.commit_statuses(sha)).values()),
        rerun=deps.forge.rerun_action,
        refetch=refetch,
        sleep=deps.sleep,
    )
    if failing:
        raise RunStop(f"PR #{pr.number} checks still failing: {', '.join(failing)}")


def _runbook_commit_command() -> str:
    """Return the command that commits the runbook version edit."""
    return (
        f"git add {shlex.quote(str(_RUNBOOK))} && "
        f'git commit -m "{_RUNBOOK_COMMIT_MESSAGE}"'
    )


def _poll_versions(
    deps: Deps,
    kubelet_pin: str | None,
    baseline_kubelets: Sequence[str],
    *,
    talos_pin: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Wait for live versions to settle, then return the observed values."""
    observed = versions(*_version_outputs(deps))
    for attempt in range(_VERSION_ATTEMPTS):
        live_talos, kubelets = observed
        matching = (
            (
                kubelet_pin is not None
                and all(version == kubelet_pin for version in kubelets)
            )
            or (kubelet_pin is None and kubelets == tuple(baseline_kubelets))
        ) and (talos_pin is None or live_talos == talos_pin)
        if matching:
            return observed
        if attempt < _VERSION_ATTEMPTS - 1:
            deps.sleep(_VERSION_INTERVAL)
            observed = versions(*_version_outputs(deps))
    return observed


def _verify_phase(
    deps: Deps, pr: PrInfo, kind: PinKind, baseline_kubelets: Sequence[str]
) -> None:
    """Compare the live cluster with the pins of the merged phase."""
    if kind is PinKind.TALOS:
        talos_pin = _new_pin(pr, "version")
        live_talos, live_kubelets = _poll_versions(
            deps, None, baseline_kubelets, talos_pin=talos_pin
        )
        if live_talos != talos_pin:
            raise RunStop(f"Talos tag {live_talos} does not match pin {talos_pin}")
        if live_kubelets != tuple(baseline_kubelets):
            raise RunStop(
                f"kubelet versions {', '.join(live_kubelets)} changed in the Talos phase"
            )
        return
    kubelet_pin = "v" + _new_pin(pr, "kubernetes_version")
    _, live_kubelets = _poll_versions(deps, kubelet_pin, baseline_kubelets)
    if any(live != kubelet_pin for live in live_kubelets):
        raise RunStop(
            f"kubelet versions {', '.join(live_kubelets)} "
            f"do not match pin {kubelet_pin}"
        )
    run_all(post_upgrade_commands(), deps.run)


def _merge(deps: Deps, number: int) -> None:
    """Merge one PR, retrying once while Gitea recalculates mergeability."""
    attempt = 1
    while True:
        try:
            deps.forge.merge_pr(number, _MERGE_METHOD)
            return
        except RunStop as error:
            if "405" not in str(error) or attempt >= _MERGE_ATTEMPTS:
                raise
            attempt += 1
            deps.sleep(_VERSION_INTERVAL)


def revert_targets(failed: PinKind, merged_shas: Sequence[str]) -> list[str]:
    """Return the merged commits to revert for the failed phase."""
    if failed == PinKind.TALOS:
        return list(merged_shas[:1])
    if failed == PinKind.K8S:
        return list(merged_shas)
    return []


def revert_body(targets: Sequence[str], reason: str) -> str:
    """Build the revert pull request body."""
    lines = [
        f"Stop reason: {reason}",
        f"Revert commits: {', '.join(targets)}",
        "Talos does not downgrade; this revert restores declared git state.",
    ]
    return "\n\n".join(lines)


def _prepare_revert_branch(deps: Deps, targets: Sequence[str]) -> None:
    """Build and push the branch used as the revert pull request head.

    ``switch -C`` starts from main after the runbook version edit was
    committed there. The revert commits touch only the merged pin commits,
    and switching back to main leaves the operator on the base branch.
    """
    commands = [
        f"git switch -C {_REVERT_BRANCH} {_BASE_BRANCH}",
        *(f"git revert --no-edit {sha}" for sha in targets),
        f"git push --force-with-lease -u origin {_REVERT_BRANCH}",
        f"git switch {_BASE_BRANCH}",
    ]
    run_all(commands, deps.run)


def main(deps: Deps) -> int:
    """Merge, apply, and verify each in-scope upgrade PR.

    Return zero on success. On any stop, open a revert PR when a pin commit
    was already merged and return one.
    """
    merged_shas: list[str] = []
    talos_pin = ""
    baseline_disk = ""
    failed = PinKind.OTHER
    try:
        in_scope, out_of_scope = order(deps.forge.open_prs())
        for pr in out_of_scope:
            print(
                f"Out of scope PR #{pr.number} {pr.title!r} ({pr.head_ref}): "
                "left for manual work"
            )
        if not in_scope:
            print("No upgrade PRs in scope.")
            return 0

        run_all(preconditions(), deps.run)
        baseline = health_snapshot(deps.read_health())
        baseline_disk = deps.capture(_DISK_COMMAND)
        baseline_kubelets = versions(*_version_outputs(deps))[1]

        for pr in in_scope:
            kind = classify(pr)
            failed = kind
            if kind is PinKind.TALOS:
                talos_pin = _new_pin(pr, "version")
            current = deps.forge.pull_request(pr.number)
            if current.head_sha != pr.head_sha:
                raise RunStop(f"PR #{pr.number} head changed since discovery")
            _gate(deps, current)
            if deps.forge.commit_count(pr.number) != 1:
                raise RunStop(f"PR #{pr.number} has more than one commit")
            _merge(deps, pr.number)
            merged_shas.append(deps.forge.merged_commit_sha(pr.number))
            run_all([_PULL_COMMAND], deps.run)
            run_all(apply_commands(kind), deps.run)
            _verify_phase(deps, current, kind, baseline_kubelets)

        failed = PinKind.K8S
        regressions = _poll_health(deps, baseline)
        if regressions:
            raise RunStop(f"Argo CD health regression: {', '.join(regressions)}")
        if talos_pin:
            # Health passed. A bookkeeping failure here must not revert pins.
            failed = PinKind.OTHER
            update_runbook_version(_RUNBOOK, talos_pin)
            run_all([_runbook_commit_command()], deps.run)
        print("Upgrade complete.")
        return 0
    except Exception as error:  # noqa: BLE001 - any failure must reach the revert path
        reason = _stop_reason(error)
        print(f"Stopped: {reason}")
        if baseline_disk:
            print(f"Baseline node disk free bytes: {baseline_disk.strip()}")
        targets = revert_targets(failed, merged_shas)
        if targets:
            try:
                _prepare_revert_branch(deps, targets)
                number = deps.forge.create_revert_pr(
                    _BASE_BRANCH,
                    _REVERT_BRANCH,
                    _REVERT_TITLE,
                    revert_body(targets, reason),
                )
            except Exception as revert_error:  # noqa: BLE001 - report any revert failure
                print(f"Revert preparation failed: {_stop_reason(revert_error)}")
                return 1
            print(f"Revert PR #{number}: {', '.join(targets)}")
        return 1
