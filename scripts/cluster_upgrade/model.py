"""Shared data types for Talos and Kubernetes upgrade automation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class PinKind(StrEnum):
    """Category of a version pin changed by a pull request."""

    TALOS = "talos"
    K8S = "k8s"
    OTHER = "other"


@dataclass(frozen=True)
class PinChange:
    """One version pin difference found in a pull request diff."""

    path: str
    key: str
    old: str
    new: str


@dataclass(frozen=True)
class PrInfo:
    """Pull request facts needed to classify and order upgrade candidates."""

    number: int
    head_sha: str
    diff: str
    title: str = ""
    head_ref: str = ""


@dataclass(frozen=True)
class CheckInfo:
    """One commit status check reported by the forge."""

    context: str
    status: str
    target_url: str


@dataclass(frozen=True)
class RunStop(Exception):
    """Signal to stop the upgrade run and report the reason."""

    message: str

    def __str__(self) -> str:
        return self.message
