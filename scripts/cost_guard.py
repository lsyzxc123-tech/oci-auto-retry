"""Conservative reservation for this workflow, independent of GitHub billing."""

import math
from calendar import monthrange
from datetime import datetime, timedelta

DEFAULT_LIMIT = 1800
# Reserve the entire Linux job timeout, plus a minute for rounding/boundary overhead.
RESERVATION = 3
# Job setup before the first step plus post steps (checkout cleanup, cache save on a miss).
UNMEASURED_SECONDS = 20
# Script end targets, in seconds after the first step, that keep the job inside one or two
# billed minutes: 60 * n - UNMEASURED_SECONDS - 5 seconds of slack.
TARGET_ENDS = (35, 95)
MIN_SCRIPT_SECONDS = 10
# Runs this ledger has seen, so runs that died before reaching it can be found and charged.
RECORDED_RUNS = 200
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


def elapsed_since(started_at, now_epoch):
    try:
        elapsed = now_epoch - int(started_at)
    except (TypeError, ValueError):
        return None
    return elapsed if 0 <= elapsed <= RESERVATION * 60 else None


def billed_minutes(started_at, now_epoch):
    """Measured job time rounded up to whole minutes; the worst case when unmeasured."""
    elapsed = elapsed_since(started_at, now_epoch)
    if elapsed is None:
        return RESERVATION
    return max(1, min(RESERVATION, math.ceil((elapsed + UNMEASURED_SECONDS) / 60)))


def script_budgets(started_at, now_epoch):
    """Seconds left for waiting on OCI (one billed minute) and for committed work (two)."""
    elapsed = elapsed_since(started_at, now_epoch)
    if elapsed is None:
        return 25, 75
    usable = [end - elapsed for end in TARGET_ENDS if end - elapsed >= MIN_SCRIPT_SECONDS]
    if not usable:
        return 0, 0
    return usable[0], usable[-1]


def settle(state, started_at, now_epoch, stop_job):
    """Replace this run's worst-case reservation with its measured, rounded-up duration."""
    ledger = state["usage"]
    ledger["minutes"] -= RESERVATION - billed_minutes(started_at, now_epoch)
    if stop_job:
        ledger["minutes"] += STOP_JOB_MINUTES


def charge(state, started_at, now_epoch, stop_job):
    """Charge a run that was not given a reservation (blocked or already stopped)."""
    minutes = billed_minutes(started_at, now_epoch) + (STOP_JOB_MINUTES if stop_job else 0)
    state["usage"]["minutes"] += minutes
    return minutes


def roll(state, now: datetime):
    """The ledger for this UTC month; a run that ended after the boundary is carried over."""
    month = month_key(now)
    ledger = state.get("usage") or {}
    if ledger.get("month") != month:
        carry = ledger.get("carry") or {}
        ledger = {"month": month,
                  "minutes": carry.get("minutes", 0) if carry.get("month") == month else 0,
                  "runs": ledger.get("runs", []), "reconciled_at": ledger.get("reconciled_at")}
    state["usage"] = ledger
    return ledger


def carry_over(state, end: datetime, minutes):
    """GitHub may bill a run that crosses midnight UTC to the next month: count it there too."""
    ledger = state["usage"]
    if month_key(end) != ledger["month"]:
        carry = ledger.get("carry") or {}
        if carry.get("month") != month_key(end):
            carry = {"month": month_key(end), "minutes": 0}
        carry["minutes"] += minutes
        ledger["carry"] = carry


def record_run(ledger, key):
    runs = [run for run in ledger.get("runs", []) if run != key] + [key]
    ledger["runs"] = runs[-RECORDED_RUNS:]


def unrecorded(ledger, runs, current):
    """Completed, non-skipped runs this ledger never saw: charge each the worst case."""
    seen = set(ledger.get("runs", []))
    missing = []
    for run in runs:
        key = f"{run.get('id')}.{run.get('run_attempt', 1)}"
        if (run.get("status") != "completed" or run.get("conclusion") == "skipped"
                or key == current or key in seen):
            continue
        missing.append(key)
        seen.add(key)
    for key in missing:
        record_run(ledger, key)
    ledger["minutes"] += RESERVATION * len(missing)
    ledger["unrecorded_runs"] = ledger.get("unrecorded_runs", 0) + len(missing)
    return missing


def approved_limit(approval, now: datetime):
    limit = approval.get("github_minutes")
    if (approval.get("month") != month_key(now) or approval.get("github_stop_usage") is not True
            or type(limit) is not int or limit <= 0):
        return None
    return min(limit, DEFAULT_LIMIT)


def reserve(state, approval, now: datetime):
    ledger = roll(state, now)
    limit = approved_limit(approval, now)
    if limit is None:
        return False, 0
    if ledger["minutes"] + RESERVATION > limit:
        return False, max(0, limit - ledger["minutes"])
    ledger["minutes"] += RESERVATION
    return True, limit - ledger["minutes"]


def oci_approved(approval, now: datetime):
    """This UTC month's OCI Always Free review, independent of any GitHub minute budget."""
    cpu = approval.get("oci_ocpu_hours")
    ram = approval.get("oci_gb_hours")
    return (approval.get("oci_free_reviewed") is True
            and approval.get("month") == month_key(now)
            and type(cpu) is int and type(ram) is int and min(cpu, ram) >= 0)


def oci_headroom(approval, current_a1, storage_gb, now: datetime, ocpus=2, memory_gbs=12):
    """Review prior usage plus a conservative full remaining calendar month."""
    if not oci_approved(approval, now):
        return False
    cpu = approval["oci_ocpu_hours"]
    ram = approval["oci_gb_hours"]
    hours = (monthrange(now.year, now.month)[1] - now.day + 1) * 24
    # The target fills the conservative simultaneous A1 allowance.
    return (not current_a1 and storage_gb + 100 <= 200
            and cpu + hours * ocpus <= 1500 and ram + hours * memory_gbs <= 9000)
