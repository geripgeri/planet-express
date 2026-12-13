"""Classify and order Talos and Kubernetes upgrade pull requests."""

from __future__ import annotations

import re
from collections.abc import Sequence

from scripts.cluster_upgrade.model import PinChange, PinKind, PrInfo, RunStop

_TALOS_HCL = "infrastructure/units/public/talos/talos-cluster/terragrunt.hcl"
_ANSIBLE_DEFAULTS = "ansible/roles/proxmox_base/defaults/main.yaml"

_EXPECTED_PIN_KIND: dict[tuple[str, str], PinKind] = {
    (_TALOS_HCL, "version"): PinKind.TALOS,
    (_TALOS_HCL, "kubernetes_version"): PinKind.K8S,
    (_ANSIBLE_DEFAULTS, "proxmox_base_talos_iso_version"): PinKind.TALOS,
}
_KIND_RANK: dict[PinKind, int] = {PinKind.TALOS: 0, PinKind.K8S: 1}

_PIN_LINE = re.compile(r"^\s*(?P<key>[A-Za-z0-9_.-]+)\s*[=:]\s*(?P<value>[^\s#]+)")


def _parse_pin_line(line: str) -> tuple[str, str] | None:
    """Return the key and value of a removed or added assignment line."""
    match = _PIN_LINE.match(line[1:])
    if match is None:
        return None
    return match.group("key"), match.group("value").strip("\"'")


def changed_pins(diff: str) -> tuple[PinChange, ...]:
    """Return the version pin assignments changed by a unified diff."""
    changes: list[PinChange] = []
    path = ""
    old: tuple[str, str] | None = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[4:].removeprefix("a/")
            old = None
        elif line.startswith("@@"):
            old = None
            continue
        elif line.startswith("+++ "):
            continue
        elif line.startswith("-"):
            old = _parse_pin_line(line)
        elif line.startswith("+") and old is not None:
            new = _parse_pin_line(line)
            if new is not None and new[0] == old[0]:
                changes.append(PinChange(path, old[0], new[1]))
            old = None
    return tuple(changes)


def _unexpected_changes(diff: str) -> bool:
    """Return True when a diff edits anything except an expected version pin."""
    path = ""
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[4:].removeprefix("a/")
        elif line.startswith(("+++ ", "@@")):
            continue
        elif line.startswith(("-", "+")):
            parsed = _parse_pin_line(line)
            if parsed is None or (path, parsed[0]) not in _EXPECTED_PIN_KIND:
                return True
    return False


_REVERT_TITLE = "Revert cluster upgrade"
_REVERT_REF = "revert-cluster-upgrade"


def _is_revert(pr: PrInfo) -> bool:
    """Return True for a revert PR created by this tool."""
    return pr.title.startswith(_REVERT_TITLE) or pr.head_ref == _REVERT_REF


def classify(pr: PrInfo) -> PinKind:
    """Return the upgrade kind of a pull request, or OTHER when out of scope."""
    if _is_revert(pr):
        return PinKind.OTHER
    changes = changed_pins(pr.diff)
    kinds = {_EXPECTED_PIN_KIND.get((change.path, change.key)) for change in changes}
    if not changes or None in kinds or len(kinds) != 1 or _unexpected_changes(pr.diff):
        return PinKind.OTHER
    kind = kinds.pop()
    assert kind is not None
    if kind is PinKind.TALOS and not any(
        change.path == _TALOS_HCL and change.key == "version" for change in changes
    ):
        return PinKind.OTHER
    return kind


def order(prs: Sequence[PrInfo]) -> tuple[list[PrInfo], list[PrInfo]]:
    """Return in-scope PRs in apply order and out-of-scope PRs."""
    ranked: list[tuple[int, PrInfo]] = []
    out_of_scope: list[PrInfo] = []
    seen: dict[PinKind, list[int]] = {}
    for pr in prs:
        kind = classify(pr)
        if kind is PinKind.OTHER:
            out_of_scope.append(pr)
            continue
        seen.setdefault(kind, []).append(pr.number)
        ranked.append((_KIND_RANK[kind], pr))
    for kind, numbers in seen.items():
        if len(numbers) > 1:
            raise RunStop(f"two {kind.value} upgrade PRs: {numbers[0]}, {numbers[1]}")
    ranked.sort(key=lambda item: item[0])
    return [pr for _, pr in ranked], out_of_scope
