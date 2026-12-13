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
    *,
    rerun_urls: set[str],
    stale: CheckInfo | None = None,
    rerun: Callable[[str], None] | None = None,
) -> bool:
    """Wait until one context reports success or the attempts run out.

    A status equal to ``stale`` comes from the run that already triggered a
    rerun. Ignore it until the rerun reports a different status.
    """
    for attempt in range(attempts):
        statuses = refetch(context)
        current = latest_status(statuses).get(context)
        if current is not None:
            if stale is not None and (current.status, current.target_url) == (
                stale.status,
                stale.target_url,
            ):
                pass
            elif current.status == _SUCCESS:
                return True
            elif current.status in _FAILURE:
                if rerun is not None and stale is None:
                    if current.target_url in rerun_urls:
                        return False
                    rerun(current.target_url)
                    rerun_urls.add(current.target_url)
                    stale = current
                else:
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
    stale: dict[str, CheckInfo] = {}
    for context, check in latest.items():
        if check.status in _FAILURE and check.target_url not in rerun_urls:
            rerun(check.target_url)
            rerun_urls.add(check.target_url)
            stale[context] = check
    still_failing: list[str] = []
    for context in latest:
        if latest[context].status == _SUCCESS:
            continue
        if not _wait_for_success(
            context,
            refetch,
            sleep,
            attempts,
            interval,
            stale=stale.get(context),
            rerun=None if context in stale else rerun,
            rerun_urls=rerun_urls,
        ):
            still_failing.append(context)
    return still_failing
