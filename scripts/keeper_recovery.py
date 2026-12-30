"""Conservative recovery decisions for the exchange collection keeper."""

from datetime import datetime

QUEUE_GRACE_SECONDS = 30 * 60
RECOVERY_COOLDOWN_SECONDS = 30 * 60


def age_seconds(value, now):
    try:
        timestamp = datetime.fromisoformat(value)
        age = (now - timestamp).total_seconds()
        return age if age >= 0 else None
    except (TypeError, ValueError):
        return None


def stale_jobless_runs(status, runs, now, stale_limit, job_count):
    """Return candidate IDs only when every unfinished run is old and jobless.

    Unknown metadata and API failures are not evidence that a run is safe to
    ignore. job_count must represent the current attempt of the run.
    """
    status_age = age_seconds(status.get("window_ended_at_utc"), now)
    if status_age is None or status_age <= stale_limit:
        return ()

    candidates = []
    for run in runs:
        age = age_seconds(run.get("createdAt"), now)
        if age is None or age < RECOVERY_COOLDOWN_SECONDS:
            return ()
        state = run.get("status")
        if state == "completed":
            continue
        run_id = run.get("databaseId")
        if (
            state != "queued"
            or age < QUEUE_GRACE_SECONDS
            or type(run_id) is not int
            or run_id <= 0
        ):
            return ()
        candidates.append(run_id)

    # Examine state and age for all runs before doing any per-run lookups.
    for run_id in candidates:
        count = job_count(run_id)
        if type(count) is not int or count != 0:
            return ()
    return tuple(sorted(candidates))


def confirmed_jobless_runs(first, snapshot, stale_limit, job_count):
    """Require two consistent, fresh observations before recovery."""
    candidates = stale_jobless_runs(*first, stale_limit, job_count)
    if not candidates:
        return ()
    second = snapshot()
    if first[0].get("window_ended_at_utc") != second[0].get("window_ended_at_utc"):
        return ()
    confirmed = stale_jobless_runs(*second, stale_limit, job_count)
    return candidates if candidates == confirmed else ()
