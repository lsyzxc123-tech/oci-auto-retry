"""Conservative reservation for this workflow, independent of GitHub billing."""

import math
from calendar import monthrange
from datetime import datetime, timedelta

DEFAULT_LIMIT = 1800
# Reserve the entire Linux job timeout, plus a minute for rounding/boundary overhead.
RESERVATION = 3
# Job setup before the first step plus post steps (checkout cleanup, pip cache save).
UNMEASURED_SECONDS = 30
# The single-step job that disables the schedule bills at most one rounded minute.
STOP_JOB_MINUTES = 1
REMINDER_DAYS = 3


def month_key(moment: datetime):
    return moment.strftime("%Y-%m")


def next_month(moment: datetime):
    return month_key(moment.replace(day=1) + timedelta(days=32))


def approvals(raw):
    """Accept one approval object, or a list so next month can be approved in advance."""
    items = raw if isinstance(raw, list) else [raw]
    return [item for item in items if isinstance(item, dict)]


def select_approval(items, now: datetime):
    matches = [item for item in items if item.get("month") == month_key(now)]
    return matches[0] if len(matches) == 1 else {}


def reminder_due(items, now: datetime):
    """In the last days of a UTC month, the next month must already be approved."""
    if now.day <= monthrange(now.year, now.month)[1] - REMINDER_DAYS:
        return None
    upcoming = next_month(now)
    if any(item.get("month") == upcoming for item in items):
        return None
    return upcoming


def settle(state, started_at, now_epoch, stop_job):
    """Replace this run's worst-case reservation with its measured, rounded-up duration."""
    ledger = state["usage"]
    try:
        elapsed = now_epoch - int(started_at)
    except (TypeError, ValueError):
        elapsed = None
    if elapsed is not None and 0 <= elapsed <= RESERVATION * 60:
        billed = max(1, min(RESERVATION, math.ceil((elapsed + UNMEASURED_SECONDS) / 60)))
        ledger["minutes"] -= RESERVATION - billed
    if stop_job:
        ledger["minutes"] += STOP_JOB_MINUTES


def reserve(state, approval, now: datetime):
    month = month_key(now)
    ledger = state.get("usage", {})
    if ledger.get("month") != month:
        ledger = {"month": month, "minutes": 0}
    state["usage"] = ledger
    limit = approval.get("github_minutes")
    if (approval.get("month") != month or approval.get("github_stop_usage") is not True
            or type(limit) is not int or limit <= 0):
        return False, 0
    limit = min(limit, DEFAULT_LIMIT)
    if ledger["minutes"] + RESERVATION > limit:
        return False, max(0, limit - ledger["minutes"])
    ledger["minutes"] += RESERVATION
    return True, limit - ledger["minutes"]


def oci_headroom(approval, current_a1, storage_gb, now: datetime):
    """Review prior usage plus a conservative full remaining calendar month."""
    cpu = approval.get("oci_ocpu_hours")
    ram = approval.get("oci_gb_hours")
    if (approval.get("oci_free_reviewed") is not True
            or approval.get("month") != month_key(now)
            or type(cpu) is not int or type(ram) is not int
            or min(cpu, ram) < 0):
        return False
    hours = (monthrange(now.year, now.month)[1] - now.day + 1) * 24
    # The target fills the conservative simultaneous A1 allowance.
    return (not current_a1 and storage_gb + 100 <= 200
            and cpu + hours * 2 <= 1500 and ram + hours * 12 <= 9000)
