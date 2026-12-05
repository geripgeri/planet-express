"""Evaluate CI checks and rerun failed checks once."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from scripts.cluster_upgrade.model import CheckInfo

_SUCCESS = "success"
_FAILURE = frozenset({"failure", "error"})
_ATTEMPTS = 6
_INTERVAL = 5.0


def latest_status(checks: Sequence[CheckInfo]) -> dict[str, CheckInfo]:
    latest: dict[str, CheckInfo] = {}
    for check in checks:
        latest[check.context] = check
    return latest


def _wait_for_success(
    context: str,
    refetch: Callable[[str], Sequence[CheckInfo]],
    sleep: Callable[[float], None],
    attempts: int,
    interval: float,
) -> bool:
    """Wait until one context reports success or the attempts run out."""
    for attempt in range(attempts):
        statuses = refetch(context)
        current = latest_status(statuses).get(context)
        if current is not None:
            if current.status == _SUCCESS:
                return True
            if current.status in _FAILURE:
                return False
        if attempt < attempts - 1:
            sleep(interval)
    return False


def evaluate(
    checks: Sequence[CheckInfo],
    *,
    rerun: Callable[[str], None],
    refetch: Callable[[str], Sequence[CheckInfo]],
    sleep: Callable[[float], None],
    attempts: int = _ATTEMPTS,
    interval: float = _INTERVAL,
) -> list[str]:
    """Return contexts that do not reach success after one rerun.

    A failed check reruns once. A pending check waits for a terminal status.
    Refetch returns the current status for one context.
    """
    latest = latest_status(checks)
    rerun_urls: set[str] = set()
    for context, check in latest.items():
        if check.status in _FAILURE and check.target_url not in rerun_urls:
            rerun(check.target_url)
            rerun_urls.add(check.target_url)
    still_failing: list[str] = []
    for context, check in latest.items():
        if check.status == _SUCCESS:
            continue
        if not _wait_for_success(context, refetch, sleep, attempts, interval):
            still_failing.append(context)
    return still_failing
