"""Conservative reservation for this workflow, independent of GitHub billing."""

from datetime import datetime

DEFAULT_LIMIT = 1800
# Reserve the entire Linux job timeout, plus a minute for rounding/boundary overhead.
RESERVATION = 3


def reserve(state, approval, now: datetime):
    month = now.strftime("%Y-%m")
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


def oci_headroom(approval, current_a1, storage_gb, now: datetime, ocpus=2, memory_gb=12):
    """Review prior usage plus a conservative full remaining calendar month."""
    from calendar import monthrange

    cpu = approval.get("oci_ocpu_hours")
    ram = approval.get("oci_gb_hours")
    if (approval.get("oci_free_reviewed") is not True
            or approval.get("month") != now.strftime("%Y-%m")
            or type(cpu) is not int or type(ram) is not int
            or min(cpu, ram) < 0):
        return False
    hours = (monthrange(now.year, now.month)[1] - now.day + 1) * 24
    # No other A1 may exist; the tier must fit inside the free allowance for the whole month.
    return (not current_a1 and storage_gb + 100 <= 200
            and 0 < ocpus <= 2 and 0 < memory_gb <= 12
            and cpu + hours * ocpus <= 1500 and ram + hours * memory_gb <= 9000)
