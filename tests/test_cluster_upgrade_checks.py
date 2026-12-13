"""Tests for CI check evaluation with one rerun."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from scripts.cluster_upgrade.checks import evaluate
from scripts.cluster_upgrade.model import CheckInfo


class Recorder:
    """Records callbacks and serves refetched statuses by context."""

    def __init__(
        self,
        refetched: Mapping[str, Sequence[Sequence[CheckInfo]]] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._refetched = {} if refetched is None else refetched
        self._indexes: dict[str, int] = {}

    def rerun(self, target_url: str) -> None:
        self.calls.append(f"rerun:{target_url}")

    def refetch(self, context: str) -> Sequence[CheckInfo]:
        self.calls.append(f"refetch:{context}")
        index = self._indexes.get(context, 0)
        self._indexes[context] = index + 1
        steps = self._refetched.get(context, ())
        if not steps:
            return ()
        return steps[min(index, len(steps) - 1)]

    def sleep(self, _seconds: float) -> None:
        self.calls.append("sleep")


def check(context: str, status: str, target_url: str = "/u") -> CheckInfo:
    return CheckInfo(context, status, target_url)


def test_success_checks_skip_rerun():
    rec = Recorder()
    assert (
        evaluate(
            [check("Python CI", "success")],
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == []


def test_failed_check_reruns_once_then_passes():
    rec = Recorder({"Tofu Plan": [[check("Tofu Plan", "success")]]})
    assert (
        evaluate(
            [check("Tofu Plan", "failure")],
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == ["rerun:/u", "refetch:Tofu Plan"]


def test_failed_check_ignores_stale_failure_after_rerun():
    rec = Recorder(
        {
            "Tofu Plan": [
                [check("Tofu Plan", "failure")],
                [check("Tofu Plan", "success")],
            ]
        }
    )
    assert (
        evaluate(
            [check("Tofu Plan", "failure")],
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == [
        "rerun:/u",
        "refetch:Tofu Plan",
        "sleep",
        "refetch:Tofu Plan",
    ]


def test_pending_check_reruns_once_when_it_fails():
    rec = Recorder(
        {
            "Tofu Plan": [
                [check("Tofu Plan", "pending")],
                [check("Tofu Plan", "failure", "/retry")],
                [check("Tofu Plan", "success", "/retry")],
            ]
        }
    )
    assert (
        evaluate(
            [check("Tofu Plan", "pending")],
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == [
        "refetch:Tofu Plan",
        "sleep",
        "refetch:Tofu Plan",
        "rerun:/retry",
        "sleep",
        "refetch:Tofu Plan",
    ]


def test_pending_check_waits_for_success_without_rerun():
    rec = Recorder(
        {
            "Tofu Plan": [
                [check("Tofu Plan", "pending")],
                [check("Tofu Plan", "success")],
            ]
        }
    )
    assert (
        evaluate(
            [check("Tofu Plan", "pending")],
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == ["refetch:Tofu Plan", "sleep", "refetch:Tofu Plan"]


def test_pending_check_times_out():
    rec = Recorder({"Tofu Plan": [[check("Tofu Plan", "pending")]]})
    assert evaluate(
        [check("Tofu Plan", "pending")],
        rerun=rec.rerun,
        refetch=rec.refetch,
        sleep=rec.sleep,
        attempts=2,
    ) == ["Tofu Plan"]
    assert rec.calls == ["refetch:Tofu Plan", "sleep", "refetch:Tofu Plan"]


def test_failed_check_stays_failing_after_rerun():
    rec = Recorder({"Tofu Plan": [[check("Tofu Plan", "failure")]]})
    assert evaluate(
        [check("Tofu Plan", "error")],
        rerun=rec.rerun,
        refetch=rec.refetch,
        sleep=rec.sleep,
    ) == ["Tofu Plan"]


def test_missing_status_is_failing():
    rec = Recorder()
    assert evaluate(
        [check("Tofu Plan", "failure")],
        rerun=rec.rerun,
        refetch=rec.refetch,
        sleep=rec.sleep,
    ) == ["Tofu Plan"]


def test_shared_target_url_reruns_once():
    rec = Recorder(
        {
            "Tofu Plan": [[check("Tofu Plan", "failure")]],
            "Tofu Lockfile": [[check("Tofu Lockfile", "failure")]],
        }
    )
    checks = [check("Tofu Plan", "failure"), check("Tofu Lockfile", "failure")]
    assert evaluate(
        checks,
        rerun=rec.rerun,
        refetch=rec.refetch,
        sleep=rec.sleep,
    ) == ["Tofu Plan", "Tofu Lockfile"]
    assert [call for call in rec.calls if call.startswith("rerun:")] == ["rerun:/u"]


def test_distinct_target_urls_rerun_independently():
    rec = Recorder(
        {
            "Tofu Plan": [[check("Tofu Plan", "success", "/plan")]],
            "Python CI": [[check("Python CI", "success", "/ci")]],
        }
    )
    checks = [
        check("Tofu Plan", "failure", "/plan"),
        check("Python CI", "error", "/ci"),
    ]
    assert (
        evaluate(
            checks,
            rerun=rec.rerun,
            refetch=rec.refetch,
            sleep=rec.sleep,
        )
        == []
    )
    assert rec.calls == [
        "rerun:/plan",
        "rerun:/ci",
        "refetch:Tofu Plan",
        "refetch:Python CI",
    ]
