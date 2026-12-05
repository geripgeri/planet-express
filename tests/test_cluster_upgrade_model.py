"""Shared data types for cluster upgrade automation."""

from dataclasses import FrozenInstanceError

import pytest

from scripts.cluster_upgrade.model import (
    CheckInfo,
    PinChange,
    PinKind,
    RunStop,
)


def test_pin_kind_values():
    assert (PinKind.TALOS.value, PinKind.K8S.value, PinKind.OTHER.value) == (
        "talos",
        "k8s",
        "other",
    )


def test_dataclasses_are_frozen():
    change = PinChange("a.tf", "version", "v1.14.6", "v1.14.7")
    with pytest.raises(FrozenInstanceError):
        change.key = "kubernetes_version"
    assert CheckInfo("Tofu Plan", "failure", "/u").status == "failure"


def test_run_stop_carries_message():
    assert str(RunStop("stop reason")) == "stop reason"
