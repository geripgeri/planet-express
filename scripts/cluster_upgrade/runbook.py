"""Commands from the Talos and Kubernetes upgrade runbook."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from pathlib import Path

from scripts.cluster_upgrade.model import PinKind, RunStop

_PRECONDITIONS = (
    (
        "for tool in tofu terragrunt talosctl kubectl; do "
        'command -v "$tool" >/dev/null || exit 1; done'
    ),
    'test -z "$(git status --porcelain)"',
    "awk '/^[[:space:]]*talos-controller-01[[:space:]]*=[[:space:]]*[{]/{inside=1} inside && /vcores[[:space:]]*=/{match($0, /[0-9]+[[:space:]]*$/); cores=substr($0, RSTART, RLENGTH)+0} inside && /vram[[:space:]]*=/{match($0, /[0-9]+[[:space:]]*$/); ram=substr($0, RSTART, RLENGTH)+0} inside && /^[[:space:]]*[}][,]?[[:space:]]*$/{exit} END{exit !(cores>=4 && ram>=4096)}' infrastructure/units/public/proxmox/talos-vms/terragrunt.hcl",
    "grep -Fq 'version = \"0.12.0\"' infrastructure/catalogs/public/talos/main.tf",
    "uv run python scripts/check_provider_locks.py --check",
    "kubectl get nodes -o wide",
    "! kubectl get pods -n kube-system | grep -q CrashLoopBackOff",
)

_TALOS_APPLY = (
    "mkdir -p /tmp/talos-upgrade-backup",
    (
        "(cd infrastructure/units/public/talos/talos-cluster && "
        "terragrunt state pull > /tmp/talos-upgrade-backup/talos-cluster.tfstate)"
    ),
    (
        "cp -a ~/.talos/talos-cluster-01.yaml "
        "~/.talos/talos-cluster-01-$(date +%Y%m%d).yaml"
    ),
    (
        "sha256sum ~/.talos/talos-cluster-01*.yaml | "
        "tee /tmp/talos-upgrade-backup/talosconfig-sha256.txt"
    ),
    "talosctl -n <controller-ip> etcd snapshot /tmp/etcd-before-upgrade.snapshot",
    "(cd infrastructure/units/public/proxmox/talos-vms && terragrunt plan)",
    "(cd infrastructure/units/public/talos/talos-cluster && terragrunt plan)",
    "(cd infrastructure/units/public/proxmox/talos-vms && terragrunt apply)",
    "(cd infrastructure/units/public/talos/talos-cluster && terragrunt apply)",
)

_K8S_APPLY = (
    "(cd infrastructure/units/public/talos/talos-cluster && terragrunt apply)",
)

_POST_UPGRADE = (
    "kubectl get nodes -o wide",
    "kubectl get pods -A | grep -v Running | grep -v Completed",
    "talosctl -n <controller-ip> version",
    "kubectl -n argocd rollout restart deployment/argocd-server",
    "kubectl -n argocd rollout status deployment/argocd-server",
    "kubectl -n argocd rollout restart deployment/argocd-repo-server",
    "kubectl -n argocd rollout status deployment/argocd-repo-server",
    "kubectl -n argocd get applications",
    "kubectl -n kube-system get cronjob coredns-upstream-keeper",
    (
        "kubectl -n kube-system get cm coredns -o jsonpath='{.data.Corefile}' "
        "| grep -c 'forward . '"
    ),
    "kubectl run dnsok --rm -i --restart=Never --image=busybox:1.36 -- nslookup example.com",
    "kubectl -n kube-system get pods -l k8s-app=kube-dns",
)

_VERSION_LINE = r"(Current cluster Talos version: )v\d+\.\d+\.\d+"


def preconditions() -> list[str]:
    """Return commands that verify the runbook preconditions before a merge."""
    return list(_PRECONDITIONS)


def apply_commands(kind: PinKind) -> list[str]:
    """Return the apply commands for the given pin category."""
    if kind is PinKind.TALOS:
        return list(_TALOS_APPLY)
    if kind is PinKind.K8S:
        return list(_K8S_APPLY)
    return []


def post_upgrade_commands() -> list[str]:
    """Return the runbook section 6 verification commands."""
    return list(_POST_UPGRADE)


def run_all(commands: Sequence[str], runner: Callable[[str], int]) -> None:
    """Run each command in order and stop on the first non-zero return code."""
    for command in commands:
        return_code = runner(command)
        if return_code != 0:
            raise RunStop(f"command failed with {return_code}: {command}")


def update_runbook_version(path: Path, version: str) -> None:
    """Replace the current Talos version line in the runbook with ``version``."""
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(
        _VERSION_LINE, lambda match: match.group(1) + version, text, count=1
    )
    if count == 0:
        raise ValueError("Current cluster Talos version line not found")
    path.write_text(updated, encoding="utf-8")
