"""AMD Micro runner: one bounded Resource Manager retry per systemd timer tick.

The OCI safety logic is shared with the GitHub Actions runner (oci_retry.Retry, validate_plan,
Check, cost checks). This module replaces only what is specific to one always-on host:
Instance Principal auth, LocalState with flock, a per-run limit of one Plan and one Apply,
bounded HTTP 429 backoff, the mode interlock with GitHub Actions and Telegram operations.

Commands: run | check | heartbeat | status | validate-config | approve | clear-halt | probe-stack
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))

import oci_retry as core  # noqa: E402
from cost_guard import (approvals, month_key, next_month, oci_approved,  # noqa: E402
                        reminder_due, select_approval)
from local_state import Busy, LocalState, Lock, StateError, write_atomic  # noqa: E402

MICRO_SHAPE = "VM.Standard.E2.1.Micro"
# The systemd unit stops the process at 15 minutes. Waiting on OCI ends earlier so the run
# always records its result itself; committed work (validate, submit) may use a bit more.
WAIT_SECONDS = 11 * 60
WORK_SECONDS = 13 * 60
POLL_SECONDS = 15
MIN_FREE_MB = 50
AUTH_UNAVAILABLE_LIMIT = 3
STREAK_ALERT = 3
COOLDOWN_MINUTES = (20, 40, 80, 120)
# After consecutive runs whose Plan or Apply request ended with 429: no scheduled run is skipped
# (12-02~03 the old 30/50/110-minute waits skipped 13 runs while 429 stayed near 70% at any
# spacing). Only a long streak, six runs in a row, still waits 50 minutes (two runs) as a brake.
SUBMIT_COOLDOWN_MINUTES = (0, 0, 0, 0, 0, 50)
# An Apply request refused with 429 is sent once more inside the same run, as the same request
# (same name and retry token), after 60-120 seconds and every pre-submit check again.
QUICK_RESENDS = 1
# 12-07: 32 quick resends a day after 60-120 s; most Apply answers were 429 anyway, so the pause
# is longer (still inside the 11-minute wait; skipped when it does not fit).
QUICK_PAUSE = (150, 240)
# Time the resend pass needs after the pause: job list, validation, cost check and the request.
QUICK_MARGIN = 60
# 1 OCPU / 6 GB fallback: a second Resource Manager stack named core.SMALL_STACK whose only
# file is deploy/small-stack/main.tf with exactly these bytes. When that stack exists, a run
# whose 2/12 Apply ended with "Out of host capacity" goes on to a 1/6 Plan and Apply.
SMALL_MAIN_TF_SHA256 = "b3d6c86e0d1b46ef8f4cc8e2a6564beeff9217fc671440dc6d3dcdefa46a0dde"
SMALL_NAME = "ai-media-a1-small"
SMALL_ADDRESS = "oci_core_instance.small"
SMALL_DIR = "small"
# Waiting time a run must still have to start the fallback (Plan, validation, Apply).
SMALL_MIN_SECONDS = 4 * 60
# The 1/6 Plan and Apply follow the 2/12 requests of the same run within seconds; 12-07 sent
# 24 of them into 429. A pause before the 1/6 pass spreads the two request pairs apart. It is
# skipped when it would leave less than SMALL_MIN_SECONDS of waiting time.
SMALL_PAUSE = (90, 150)
# A new 1/6 pass starts at most every this many runs (2026-12-04: one pass per run sent 25
# Apply requests in a day, most of them refused with 429). An unclear 1/6 Apply is always
# followed up at once.
SMALL_EVERY = 3
STALL_AFTER = timedelta(hours=3)
# An Apply request without a job id is the one record that can hold every later attempt back.
STALL_AFTER_UNSEEN_APPLY = timedelta(hours=1)
REUSE_OFF_VALUES = ("0", "off", "false", "no")
RELEASED_KEPT = 20
BACKOFF_DELAYS = (5, 20)
STALE_MINUTES = 70
CONFIG_LIMIT = 256 * 1024
METADATA_URL = "http://169.254.169.254/opc/v2/instance/"

REASONS = dict(core.REASONS, **{
    "LOCKED": "다른 실행이 잠금을 보유 중이라 이번 실행은 건너뜁니다.",
    "NOT_ACTIVATED": "활성화 기록이 없어 OCI를 호출하지 않습니다(sudo oci-retryctl enable).",
    "PENDING_ACTIVATION": "활성화가 아직 확정되지 않아 OCI를 호출하지 않습니다.",
    "PENDING_EXPIRED": "활성화가 제때 확정되지 않아 OCI를 호출하지 않습니다.",
    "ACTIVATION_INVALID": "활성화 기록을 읽을 수 없거나 형식이 달라 OCI를 호출하지 않습니다.",
    "APPROVAL_REQUIRED": "이번 달 OCI 무료 사용량 승인이 없어 OCI를 호출하지 않습니다.",
    "CONFIG_INVALID": "/etc/oci-retry 설정 파일을 확인할 수 없어 OCI를 호출하지 않습니다.",
    "DISK_LOW": "상태 디스크 여유 공간이 부족해 OCI를 호출하지 않습니다.",
    "STATE_MISSING": "상태 파일이 없어 OCI를 호출하지 않습니다. 임의로 다시 만들지 마세요.",
    "STATE_UNREADABLE": "상태 파일을 읽을 수 없어 OCI를 호출하지 않습니다(권한 확인).",
    "STATE_CORRUPT": "상태 파일이 손상되어 OCI를 호출하지 않습니다. 파일을 보존하고 확인하세요.",
    "STATE_UNWRITABLE": "상태 파일을 저장하지 못했습니다. 사전 기록된 요청만 다음 실행에서 조회합니다.",
    "RATE_LIMITED": "OCI API 요청 한도(429)로 이번 실행을 중단하고 대기 시간을 늘렸습니다.",
    "COOLDOWN": "429 이후 대기 시간이라 OCI를 호출하지 않습니다.",
    "STALLED": "ACTIVE인데 Plan 제출이 오래 없습니다.",
    "SUBMIT_THROTTLED": "Job 요청이 429로 거절되어 다음 예약 실행에서 같은 요청을 다시 보냅니다.",
    "AUTH_UNAVAILABLE": "Instance Principal 인증서를 받지 못했습니다(메타데이터·네트워크).",
    "TRANSIENT_ERROR": "일시적인 OCI 조회 오류입니다. 제출된 요청이 없어 다음 실행에서 다시 확인합니다.",
    "SMALL_IN_PROGRESS": "1/6 대체 신청이 진행 중이라 이번 실행은 2/12를 신청하지 않습니다.",
})

FAILURES = {"STATE_MISSING", "STATE_UNREADABLE", "STATE_CORRUPT", "STATE_UNWRITABLE",
            "CONFIG_INVALID", "DISK_LOW", "CHECK_FAILED", "ACTIVATION_INVALID"}


class RunLimit(Exception):
    """A second Plan or Apply in the same run; raised before anything is recorded or sent."""


class ConfigError(Exception):
    pass


class Paths:
    def __init__(self, env):
        self.config = Path(env.get("OCI_RETRY_CONFIG_DIR") or "/etc/oci-retry")
        self.state = Path(env.get("STATE_DIRECTORY") or env.get("OCI_RETRY_STATE_DIR")
                          or "/var/lib/oci-retry")
        self.runtime = Path(env.get("RUNTIME_DIRECTORY") or env.get("OCI_RETRY_RUNTIME_DIR")
                            or "/run/oci-retry")


def read_json(path):
    with open(path, "rb") as handle:
        raw = handle.read(CONFIG_LIMIT + 1)
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("too large")
    return json.loads(raw.decode("utf-8"))


def parse_time(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else None


def load_target(paths, env):
    try:
        target = read_json(paths.config / "target.json")
    except (OSError, ValueError):
        raise ConfigError from None
    if not isinstance(target, dict):
        raise ConfigError
    try:
        core.validate_target(target)
    except core.Halt:
        raise ConfigError from None
    if not str(env.get("OCI_STACK_ID", "")).startswith("ocid1.ormstack."):
        raise ConfigError
    return target


def load_approvals(paths):
    """A missing or malformed approval file means no approval, never a guessed one."""
    try:
        return approvals(read_json(paths.config / "approval.json"))
    except (OSError, ValueError):
        return []


# Activation states. Only ACTIVE lets a run call OCI.
#   DISABLED            no activation record
#   PENDING_ACTIVATION  the timer was started but nobody has confirmed that it looks right;
#                       the record expires and the server then turns the timer off by itself
#   ACTIVE              confirmed
#   HALTED              ACTIVE, but a terminal result or a manual pause stopped the retries
PENDING_MINUTES = 10
PENDING_MAX = timedelta(minutes=30)
ACTIVATION_LIMIT = 4096


def activation_record(paths, now):
    """(state, record) from /etc/oci-retry/activation.json. A record that is unreadable or
    does not have exactly the expected shape is ACTIVATION_INVALID, never ACTIVE."""
    path = paths.config / "activation.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "DISABLED", {}
    except OSError:
        return "ACTIVATION_INVALID", {}
    try:
        data = json.loads(raw) if len(raw) <= ACTIVATION_LIMIT else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("github_disabled_confirmed") is not True:
        return "ACTIVATION_INVALID", {}
    requested = parse_time(data.get("requested_at"))
    if data.get("state") == "ACTIVE":
        activated, confirmed = parse_time(data.get("activated_at")), parse_time(data.get("confirmed_at"))
        if activated is None or confirmed is None or activated > now + timedelta(minutes=5):
            return "ACTIVATION_INVALID", {}
        return "ACTIVE", data
    if data.get("state") == "PENDING":
        expires = parse_time(data.get("expires_at"))
        if requested is None or expires is None or not timedelta(0) < expires - requested <= PENDING_MAX:
            return "ACTIVATION_INVALID", {}
        return ("PENDING_ACTIVATION" if now < expires else "PENDING_EXPIRED"), data
    return "ACTIVATION_INVALID", {}


def activation(paths):
    """When this mode was confirmed ACTIVE; None in every other state."""
    kind, record = activation_record(paths, core.utcnow())
    return parse_time(record.get("activated_at")) if kind == "ACTIVE" else None


def operating_state(paths, state, now):
    """The four operating states plus what is wrong when the record cannot be used."""
    kind, record = activation_record(paths, now)
    if kind == "ACTIVE" and state is not None and (state.get("halt") or state.get("paused")):
        return "HALTED", record
    return kind, record


def write_root_record(env, path, data):
    """Atomic write of a root-owned record that the service group may read."""
    write_atomic(path, (json.dumps(data, sort_keys=True) + "\n").encode(), mode=0o640)
    if os.geteuid() == 0:
        try:
            shutil.chown(path, user="root", group=env.get("OCI_RETRY_GROUP", "oci-retry"))
        except (LookupError, OSError):
            pass


def command_activation_pending(env, paths):
    """Root only. DISABLED -> PENDING_ACTIVATION. Any other state is left exactly as it is."""
    now = core.utcnow()
    kind, _ = activation_record(paths, now)
    if kind != "DISABLED":
        print(f"ACTIVATION_REFUSED · 현재 상태 {kind} · 변경 없음")
        return 3
    expires = now + timedelta(minutes=PENDING_MINUTES)
    write_root_record(env, paths.config / "activation.json", {
        "state": "PENDING", "requested_at": now.isoformat(), "expires_at": expires.isoformat(),
        "github_disabled_confirmed": True})
    print(f"ACTIVATION_PENDING · 만료 {core.time_pair(expires)} · 확정 전에는 OCI를 호출하지 않습니다")
    return 0


def command_activation_confirm(env, paths):
    """Root only. PENDING_ACTIVATION -> ACTIVE. Confirming an ACTIVE record changes nothing."""
    now = core.utcnow()
    kind, record = activation_record(paths, now)
    if kind == "ACTIVE":
        print(f"ACTIVATION_ALREADY_ACTIVE · {core.time_pair(parse_time(record['activated_at']))}")
        return 0
    if kind != "PENDING_ACTIVATION":
        print(f"ACTIVATION_NOT_CONFIRMED · 현재 상태 {kind} · 변경 없음")
        return 1
    write_root_record(env, paths.config / "activation.json", {
        "state": "ACTIVE", "requested_at": record["requested_at"], "activated_at": now.isoformat(),
        "confirmed_at": now.isoformat(), "github_disabled_confirmed": True})
    print(f"ACTIVATION_CONFIRMED · {core.time_pair(now)}")
    return 0


def command_activation_state(env, paths):
    now = core.utcnow()
    try:
        state = LocalState.read(paths.state)
    except StateError:
        state = None
    kind, record = operating_state(paths, state, now)
    expires = parse_time(record.get("expires_at"))
    print(f"ACTIVATION_STATE · {kind}" + (f" · 만료 {core.time_pair(expires)}" if expires else ""))
    return 0


def command_activation_guard(env, paths):
    """Root only, started by the server itself when a pending record should have been
    confirmed. An expired or unusable record is set aside; the caller turns the timer off."""
    now = core.utcnow()
    kind, _ = activation_record(paths, now)
    if kind not in ("PENDING_EXPIRED", "ACTIVATION_INVALID"):
        print(f"GUARD_OK · {kind}")
        return 0
    path = paths.config / "activation.json"
    try:
        os.replace(path, paths.config / "activation.json.rejected")
    except OSError:
        pass
    try:
        send(env_file_values(paths), f"{kind} · {REASONS[kind]} · 타이머를 끕니다")
    except Exception:
        pass  # the alert is best effort; the disable is not
    print(f"GUARD_DISABLE · {kind}")
    return 0


def command_activation_disable(env, paths):
    """Root only. Any state -> DISABLED, with a record of when. Safe to repeat."""
    now = core.utcnow()
    kind, _ = activation_record(paths, now)
    for name in ("activation.json", "activation.json.tmp"):
        try:
            (paths.config / name).unlink()
        except FileNotFoundError:
            pass
    write_root_record(env, paths.config / "disabled.json",
                      {"disabled_at": now.isoformat(), "previous_state": kind})
    print(f"ACTIVATION_DISABLED · 이전 상태 {kind} · {core.time_pair(now)}")
    return 0


def free_mb(directory):
    try:
        return shutil.disk_usage(directory).free // (1024 * 1024)
    except OSError:
        return 0


def min_free_mb(env):
    try:
        return max(MIN_FREE_MB, int(env.get("OCI_RETRY_MIN_FREE_MB", MIN_FREE_MB)))
    except ValueError:
        return MIN_FREE_MB


def is_transient(error):
    if isinstance(error, (TimeoutError, ConnectionError, URLError)):
        return True
    module = type(error).__module__
    if module.startswith("oci.") and any(base.__name__ == "RequestException"
                                         for base in type(error).__mro__):
        return True
    return module.startswith("oci.") and getattr(error, "status", None) in {
        409, 429, 500, 502, 503, 504}


# 429 diagnostics (12-08): API calls made by this process (epoch seconds), those of the last hour
# from earlier runs (loaded from the state file), and notes about this run. Nothing here sends a
# request; it only records what the run already does.
CALLS = []
PRIOR_CALLS = []
CTX = {"read_retries": 0}
THROTTLE_LOG_KEPT = 60
CALL_WINDOWS = (1, 5, 15, 60)


def calls_in_windows(now=None):
    now = time.time() if now is None else now
    stamps = list(PRIOR_CALLS) + list(CALLS)
    return {f"{minutes}m": sum(1 for stamp in stamps if now - stamp <= minutes * 60)
            for minutes in CALL_WINDOWS}


def clean_message(value, limit=120):
    text = re.sub(r"ocid1\.[A-Za-z0-9._-]+", lambda m: "…" + m.group(0)[-6:], str(value or ""))
    text = re.sub(r"\b(\d+\.\d+)\.\d+\.\d+\b", r"\1.x.x", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + "…"


class Backoff:
    """Proxy for an OCI SDK client that retries read calls (get_/list_) on HTTP 429 only.

    Job creation is never retried here: an unclear submission is handled by the write-ahead
    record and is never sent twice.
    """

    def __init__(self, client, deadline, sleep=time.sleep, delays=BACKOFF_DELAYS):
        self._client = client
        self._deadline = deadline
        self._sleep = sleep
        self._delays = delays

    def __getattr__(self, name):
        attribute = getattr(self._client, name)
        if not callable(attribute) or not name.startswith(("get_", "list_", "create_")):
            return attribute
        if name.startswith("create_"):
            def counted(*args, **kwargs):
                CALLS.append(time.time())
                return attribute(*args, **kwargs)
            return counted

        def call(*args, **kwargs):
            for delay in (*self._delays, None):
                CALLS.append(time.time())
                try:
                    return attribute(*args, **kwargs)
                except Exception as error:
                    if getattr(error, "status", None) != 429 or delay is None:
                        raise
                    CTX["read_retries"] += 1
                    pause = delay + random.uniform(0, delay / 4)
                    if time.monotonic() + pause > self._deadline:
                        raise
                    self._sleep(pause)
        return call


def make_api(oci_env, deadline):
    api = core.OCI(oci_env)
    for name in ("rm", "identity", "compute", "storage", "network"):
        setattr(api, name, Backoff(getattr(api, name), deadline))
    return api


class BoundedRetry(core.Retry):
    """The shared Retry with Micro limits: at most one Plan and one Apply per run."""

    job_prefix = core.MICRO_PREFIX
    foreign_prefix = core.GITHUB_PREFIX
    poll_seconds = POLL_SECONDS

    def __init__(self, *args, foreign_since=None, sleep=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.foreign_since = foreign_since
        self.submitted = set()
        self.quick_resends = 0
        self._sleep = sleep

    def on_throttle(self, operation, error, resend):
        """Keep what OCI said about this 429 and how busy this process was (bounded list)."""
        now = core.utcnow()
        jobs = list(getattr(self.api, "last_jobs", None) or [])
        active = sum(1 for job in jobs if job.lifecycle_state in core.ACTIVE)
        ended = [job.time_finished for job in jobs if getattr(job, "time_finished", None)]
        since_end = (round((now - max(ended)).total_seconds())
                     if ended else None)
        small = bool(self.target.get("small"))
        entry = {"at": now.isoformat(), "op": operation, "stack": "1/6" if small else "2/12",
                 "quick_resend": bool((resend or {}).get("throttled")) or self.quick_resends > 0,
                 "code": clean_message(getattr(error, "code", None), 40),
                 "message": clean_message(getattr(error, "message", None)),
                 "trace": core.response_trace(error),
                 "active_jobs": active, "since_last_job_end_s": since_end,
                 "calls": calls_in_windows(), "sdk_retries": 0,
                 "read_retries": CTX["read_retries"],
                 "small_pause": CTX.get("small_pause", "none") if small else "none"}
        log = self.state.get("throttle_log")
        log = log if isinstance(log, list) else []
        self.state["throttle_log"] = (log + [entry])[-THROTTLE_LOG_KEPT:]

    def submit(self, operation, plan_id=None, resend=None):
        # Checked before Retry.submit writes the pending record, so no phantom request remains.
        # A request sent again counts like any other: one Plan and one Apply per run. The one
        # exception is the quick resend below, which may send the refused Apply once more.
        if operation in self.submitted:
            raise RunLimit(operation)
        self.submitted.add(operation)
        return super().submit(operation, plan_id, resend)

    def run(self):
        while True:
            try:
                return self.bounded_run()
            except core.Throttled:
                if not self.quick_resend_due():
                    raise

    def bounded_run(self):
        try:
            return super().run()
        except RunLimit:
            pending = self.state.get("pending") or {}
            return ("CAPACITY_REPLANNED" if pending.get("operation") == "PLAN"
                    else "CAPACITY_UNAVAILABLE")

    def quick_resend_due(self):
        """After an Apply request was refused with 429: wait 60-120 seconds and allow that same
        request once more in this run. The next pass repeats every check (inventory, job list,
        the Plan still being the newest job, validation, cost) before it is sent. Only an Apply,
        only once, and only when the pause and the pass fit inside the run's waiting time."""
        pending = self.state.get("pending") or {}
        if (pending.get("operation") != "APPLY" or pending.get("id") or pending.get("external")
                or not pending.get("throttled") or self.quick_resends >= QUICK_RESENDS):
            return False
        pause = random.uniform(*QUICK_PAUSE)
        if not self.available(pause + QUICK_MARGIN):
            print(f"quick_resend skipped=time pause={round(pause)}s")
            return False
        self.quick_resends += 1
        self.state["quick_resends"] = self.state.get("quick_resends", 0) + 1
        print(f"quick_resend operation=APPLY name={core.tail(pending['name'])} "
              f"pause={round(pause)}s")
        (self._sleep or time.sleep)(pause)
        self.submitted.discard("APPLY")
        return True


class Alerts:
    """Once-per-period dedupe kept in tmpfs, usable when the state file is not."""

    def __init__(self, directory):
        self.path = Path(directory) / "alerts.json"

    def due(self, key, now, every=timedelta(days=1)):
        try:
            data = read_json(self.path)
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        last = parse_time(data.get(key))
        if last and now - last < every:
            return False
        data[key] = now.isoformat()
        try:
            write_atomic(self.path, json.dumps(data, sort_keys=True).encode())
        except OSError:
            pass
        return True


def send(env, text, state=None):
    sent = core.notify(env, "[Micro] " + text)
    if sent is False and state is not None:
        state["notify_failures"] = state.get("notify_failures", 0) + 1
    return sent


def report(result, state=None, elapsed=None):
    state = state or {}
    pending = (state.get("pending") or {}).get("operation", "-")
    parts = [f"result={result}", f"attempts={state.get('attempts', 0)}", f"pending={pending}"]
    if elapsed is not None:
        parts.append(f"elapsed={round(elapsed)}s")
    print(" ".join(parts) + " | " + REASONS.get(result, ""))


def success_text(server):
    return (f"SUCCESS · ARM 서버 확보 · {server['name']} · 공인 IP {server['ip'] or '미할당'} · "
            f"{server['ocpus']} OCPU / {server['ram_gb']} GB / {server['boot_gb']} GB · 생성 "
            f"{core.time_pair(datetime.fromisoformat(server['created_at']))}\n"
            "자동 재시도는 HALT 상태입니다. 타이머 정리: sudo oci-retryctl disable")


KST = timedelta(hours=9)
DAILY_KEPT = 2
CAPACITY_RESULTS = ("CAPACITY_UNAVAILABLE", "CAPACITY_REPLANNED")


def counters(state):
    return {key: state.get(key, 0) for key in ("plans", "attempts", "submit_429", "created",
                                               "reuses", "reuse_failed", "quick_resends")}


def plan_reuse(env, state):
    """Whether this run may apply a kept Plan again: off unless the env file sets
    OCI_RETRY_PLAN_REUSE=1 (OCI refused a second Apply of the same Plan with HTTP 400 on
    2026-11-30), and never after two failed reuses in a row turned it off. The setting is noted in the state file so that
    `status`, which cannot read the root-only env file, can show it."""
    configured = str(env.get("OCI_RETRY_PLAN_REUSE", "0")).strip().lower() not in REUSE_OFF_VALUES
    reuse = state.get("reuse") if isinstance(state.get("reuse"), dict) else {}
    if reuse.get("configured") != configured:
        reuse["configured"] = configured
        state["reuse"] = reuse
    return configured and not reuse.get("off")


def reuse_text(state):
    reuse = state.get("reuse") if isinstance(state.get("reuse"), dict) else {}
    if reuse.get("off"):
        return (f"꺼짐(재사용 실패 {core.REUSE_FAILURES_OFF}회 연속 · {str(reuse['off'])[:16]} UTC · "
                "다시 켜기: sudo oci-retryctl plan-reuse-on --yes)")
    if reuse.get("configured") is False:
        return "꺼짐(설정 OCI_RETRY_PLAN_REUSE)"
    return "켜짐" if reuse.get("configured") else "기록 없음(다음 실행에서 결정)"


def tally(state, now, before, result):
    """Per-day (KST) counts for the daily summary: what was really submitted and how the runs
    ended. Kept for two days inside the state file; nothing is sent from here."""
    day = (now + KST).strftime("%Y-%m-%d")
    daily = state.get("daily") if isinstance(state.get("daily"), dict) else {}
    row = dict(daily.get(day) or {})
    after = counters(state)
    for name, key in (("plans", "plans"), ("applies", "attempts"), ("rate", "submit_429"),
                      ("reuses", "reuses"), ("reuse_failed", "reuse_failed"),
                      ("quick", "quick_resends"), ("accepted", "created")):
        row[name] = row.get(name, 0) + max(0, after[key] - before[key])
    sent = max(0, after["attempts"] - before["attempts"])
    if sent:
        hours = row.get("hours") if isinstance(row.get("hours"), dict) else {}
        hour = (now + KST).strftime("%H")
        hours[hour] = hours.get(hour, 0) + sent
        row["hours"] = hours
    if result == "RATE_LIMITED":
        row["rate"] += 1
    # Consecutive runs that met a 429, and the longest such run of the day.
    throttled = after["submit_429"] > before["submit_429"] or result == "RATE_LIMITED"
    state["rate_run"] = state.get("rate_run", 0) + 1 if throttled else 0
    row["rate_streak"] = max(row.get("rate_streak", 0), state["rate_run"])
    row["capacity"] = row.get("capacity", 0) + (result in CAPACITY_RESULTS)
    row["runs"] = row.get("runs", 0) + 1
    row["last"] = result
    daily[day] = row
    state["daily"] = {key: daily[key] for key in sorted(daily)[-DAILY_KEPT:]}


def pending_text(pending):
    if not pending:
        return "없음"
    return (f"{pending.get('operation')} ({str(pending.get('time', ''))[:16]} UTC)"
            + (f" · 오류 {pending['error']}" if pending.get("error") else ""))


def stall(state, now, since, before):
    """A quiet standstill: the retry is ACTIVE and ends its runs normally, yet no Plan request
    has gone out for hours. Returns the one message for it, or None. The same standstill is
    reported once; a Plan request going out again resets it."""
    if state.get("plans", 0) > before["plans"]:
        state["last_plan_at"] = now.isoformat()
        state.pop("stall_alerted", None)
        return None
    moments = [moment for moment in (parse_time(state.get("last_plan_at")), since) if moment]
    if not moments:
        return None
    last = max(moments)
    if now - last <= stall_limit(state) or state.get("stall_alerted"):
        return None
    state["stall_alerted"] = now.isoformat()
    return stall_text(state, now, last)


def stall_limit(state):
    pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    # A 429-refused Apply request is sent again by the next runs, so it is not held back; with
    # 429 waits it would otherwise pass the one-hour mark on its own.
    unseen_apply = (pending.get("operation") == "APPLY" and not pending.get("id")
                    and not pending.get("external") and not pending.get("throttled"))
    return STALL_AFTER_UNSEEN_APPLY if unseen_apply else STALL_AFTER


def stall_text(state, now, last):
    hours = int(stall_limit(state).total_seconds() // 3600)
    minutes = int((now - last).total_seconds() // 60)
    return (f"STALLED · ACTIVE인데 Plan 제출이 {hours}시간 넘게 없습니다({minutes}분째) · 기준 "
            f"{core.time_pair(last)} · 대기 요청 {pending_text(state.get('pending'))} · "
            "확인: sudo oci-retryctl status")


def note_cooldown(state, now):
    """A run skipped because of a wait after 429 is counted for the day, and nothing else."""
    day = (now + KST).strftime("%Y-%m-%d")
    daily = state.get("daily") if isinstance(state.get("daily"), dict) else {}
    row = dict(daily.get(day) or {})
    row["cooldown"] = row.get("cooldown", 0) + 1
    daily[day] = row
    state["daily"] = {key: daily[key] for key in sorted(daily)[-DAILY_KEPT:]}


def summary_lines(state):
    daily = state.get("daily") if isinstance(state.get("daily"), dict) else {}
    lines = []
    for day, row in sorted(daily.items()):
        if not isinstance(row, dict):
            continue
        hours = row.get("hours") if isinstance(row.get("hours"), dict) else {}
        by_hour = " ".join(f"{hour}시 {count}" for hour, count in sorted(hours.items()))
        lines.append(
            f"요약 {day}(KST) · 실행 {row.get('runs', 0)}회 · Plan 제출 {row.get('plans', 0)} · "
            f"Apply 제출 {row.get('applies', 0)} · 용량 부족 {row.get('capacity', 0)} · "
            f"429 {row.get('rate', 0)}(연속 최대 {row.get('rate_streak', 0)}) · "
            f"건너뜀 {row.get('cooldown', 0)} · 즉시 재신청 {row.get('quick', 0)} · "
            f"Plan 재사용 {row.get('reuses', 0)}"
            f"(실패 {row.get('reuse_failed', 0)}) · "
            + (f"1/6 시도 {row.get('small_runs', '?')} · 1/6 Plan 제출 {row.get('small_plans', '?')} · "
               f"1/6 Apply 제출 {row.get('small_applies', 0)} · 1/6 429 {row.get('small_rate', '?')} · "
               f"1/6 용량 부족 {row.get('small_capacity', 0)} · "
               if "small_applies" in row else "")
            + f"마지막 결과 {row.get('last', '없음')}"
            + f" · Job 정상 접수 {row.get('accepted', 0)}"
            + (f" · 1/6 정상 접수 {row.get('small_accepted', 0)}" if "small_applies" in row else "")
            + (f"\n시간대별 Apply {day[5:]} · {by_hour}" if by_hour else ""))
    return lines


def execute(env, store, target, approval, since, started, stack_id=None, keep=None):
    """Returns (result, terminal, kind) where kind marks retryable error streaks. `keep`, a
    dict, receives the API object so that the fallback lookup needs no second client."""
    state = store.data
    oci_env = {"OCI_AUTH": "instance_principal",
               "OCI_STACK_ID": stack_id or env["OCI_STACK_ID"]}
    try:
        api = make_api(oci_env, started + WORK_SECONDS)
        if keep is not None:
            keep["api"] = api
        runner = BoundedRetry(store, api, target, approval, started + WAIT_SECONDS,
                              started + WORK_SECONDS, foreign_since=since,
                              plan_reuse=plan_reuse(env, state))
        result = runner.run()
        return result, result in core.TERMINAL, None
    except core.Halt as error:
        return error.args[0], True, None
    except core.Throttled:
        return "SUBMIT_THROTTLED", False, "submit_rate"
    except core.Ambiguous:
        return "JOB_IN_PROGRESS", False, None
    except core.AuthUnavailable:
        count = state["auth_unavailable"] = state.get("auth_unavailable", 0) + 1
        if count >= AUTH_UNAVAILABLE_LIMIT:
            return "AUTH_ERROR", True, None
        return "AUTH_UNAVAILABLE", False, "auth"
    except StateError:
        # A failed write-ahead save happens before the request it guards, so nothing was sent.
        return "STATE_UNWRITABLE", False, None
    except Exception as error:
        # Type, status and location only: the journal must be able to say what failed.
        print(f"run_error {core.describe_error(error)}")
        if getattr(error, "status", None) == 429:
            return "RATE_LIMITED", False, "rate"
        if is_transient(error):
            return ("JOB_IN_PROGRESS" if state.get("pending") else "TRANSIENT_ERROR"), False, \
                "transient"
        return core.api_status(error), True, None


def small_target(target):
    """The 1/6 target: the main target's compartment, AD, subnet and SSH key, its own name and
    address, the newest Ubuntu image (checked by name), and the pinned main.tf."""
    return dict(target, name=SMALL_NAME, address=SMALL_ADDRESS, small=True, standalone=True,
                image_from_plan=True, main_tf_sha256=SMALL_MAIN_TF_SHA256)


def find_small_stack(env, started, api=None):
    """OCID of the one ACTIVE stack named core.SMALL_STACK in the main stack's compartment, or
    None. Read calls only; any error means no fallback in this run."""
    try:
        api = api or make_api({"OCI_AUTH": "instance_principal",
                               "OCI_STACK_ID": env["OCI_STACK_ID"]}, started + WAIT_SECONDS)
        compartment = api.rm.get_stack(env["OCI_STACK_ID"]).data.compartment_id
        stacks = [stack for stack in api.pages(api.rm.list_stacks, compartment_id=compartment,
                                               display_name=core.SMALL_STACK)
                  if stack.lifecycle_state == "ACTIVE" and stack.display_name == core.SMALL_STACK]
    except Exception as error:
        print(f"small_lookup error {core.describe_error(error)}")
        return None
    if len(stacks) != 1 or not str(stacks[0].id).startswith("ocid1.ormstack."):
        print(f"small_lookup found={len(stacks)}")
        return None
    return stacks[0].id


def unsettled(pending):
    """An Apply request OCI may have taken: accepted (job id), or unclear for any reason but
    a 429 refusal."""
    return (pending.get("operation") == "APPLY"
            and (bool(pending.get("id")) or not pending.get("throttled")))


class Fallback:
    """The 1/6 fallback, with its own state file (small/state.json) so that its pending
    request, binding and counters never mix with the 2/12 ones. Its own halts turn only the
    fallback off (main state "small_off"); its success ends the whole retry."""

    def __init__(self, env, paths, state):
        self.env, self.paths, self.state = env, paths, state
        self.directory = paths.state / SMALL_DIR
        self.store = None
        self.stack_id = None
        self.ran = False
        self.keep = {}

    def allowed(self):
        setting = str(self.env.get("OCI_RETRY_SMALL", "1")).strip().lower()
        return setting not in REUSE_OFF_VALUES and not self.state.get("small_off")

    def open(self):
        """The fallback's own state; made once, never silently made again after that."""
        if self.store is not None:
            return self.store
        path = self.directory / "state.json"
        if not path.exists() and not self.state.get("small_store"):
            self.directory.mkdir(mode=0o700, exist_ok=True)
            write_atomic(path, b'{"version": 1}\n')
            self.state["small_store"] = core.timestamp()
        self.store = LocalState(self.directory, cleanup=True)
        return self.store

    def existing(self):
        """The fallback's state when it was ever made, else None (no file read error)."""
        if not self.state.get("small_store"):
            return None
        return self.open()

    def busy(self):
        """True while a 1/6 Apply request that OCI may have taken, or a new instance, is not
        finished: no 2/12 request then. An Apply refused with 429 was not taken (it is sent
        again under the same retry token, after the cost check sees no A1), so it does not
        hold 2/12 back; 2026-12-04 03-08 KST it did, and no 2/12 Apply went out."""
        store = self.existing()
        data = store.data if store else {}
        return unsettled(data.get("pending") or {}) or bool(data.get("instance_seen_at"))

    def due(self):
        """Whether a 1/6 pass may start in this run: every SMALL_EVERY runs, except that an
        unsettled Apply or a new instance is always followed up."""
        store = self.existing()
        if store and (unsettled(store.data.get("pending") or {})
                      or store.data.get("instance_seen_at")):
            return True
        last = self.state.get("small_last_run")
        return not isinstance(last, int) or self.state.get("runs", 0) - last >= SMALL_EVERY

    def has_pending(self):
        store = self.existing()
        return bool(store and (store.data.get("pending") or store.data.get("instance_seen_at")))

    def run(self, target, approval, since, started, clock, stagger=False):
        """One bounded 1/6 pass. Returns its result, or None when it did not run. With stagger
        it first waits a while, so its requests are not sent right behind the 2/12 ones."""
        if self.ran or not self.allowed():
            return None
        if unsettled(self.state.get("pending") or {}) or self.state.get("instance_seen_at"):
            return None
        if not self.due():
            print("small skipped=every")
            return None
        if clock() + SMALL_MIN_SECONDS > started + WAIT_SECONDS:
            print("small skipped=time")
            return None
        self.stack_id = self.stack_id or find_small_stack(self.env, started, self.keep.get("api"))
        if not self.stack_id:
            return None
        if stagger:
            pause = random.uniform(*SMALL_PAUSE)
            if clock() + pause + SMALL_MIN_SECONDS <= started + WAIT_SECONDS:
                print(f"small pause={round(pause)}s")
                CTX["small_pause"] = "applied"
                time.sleep(pause)
            else:
                print("small pause skipped=time")
                CTX["small_pause"] = "skipped"
        self.ran = True
        self.state["small_last_run"] = self.state.get("runs", 0)
        store = self.open()
        data = store.data
        before = counters(data)
        result, terminal, kind = execute(self.env, store, small_target(target), approval, since,
                                         started, stack_id=self.stack_id)
        data["last"] = result
        data["last_finished_at"] = core.utcnow().isoformat()
        if terminal and result != "SUCCESS":
            data["halt"] = result
            self.state["small_off"] = {"code": result, "at": core.timestamp()}
        store.save()
        after = counters(data)
        delta = {key: after[key] - before[key]
                 for key in ("attempts", "submit_429", "plans", "created")}
        print(f"small result={result} applies={delta['attempts']} rate={delta['submit_429']} "
              f"pending={(data.get('pending') or {}).get('operation', '-')}")
        self.note(result, delta)
        return result

    def note(self, result, delta):
        """Per-day 1/6 counts: passes run, Plan and Apply requests sent (429-refused ones
        included, as for 2/12), 429 answers, and capacity results."""
        day = (core.utcnow() + KST).strftime("%Y-%m-%d")
        daily = self.state.get("daily") if isinstance(self.state.get("daily"), dict) else {}
        row = dict(daily.get(day) or {})
        row["small_runs"] = row.get("small_runs", 0) + 1
        row["small_plans"] = row.get("small_plans", 0) + delta["plans"]
        row["small_applies"] = row.get("small_applies", 0) + delta["attempts"]
        row["small_rate"] = row.get("small_rate", 0) + delta["submit_429"]
        row["small_accepted"] = row.get("small_accepted", 0) + delta["created"]
        row["small_capacity"] = row.get("small_capacity", 0) + (result in CAPACITY_RESULTS)
        daily[day] = row
        self.state["daily"] = {key: daily[key] for key in sorted(daily)[-DAILY_KEPT:]}

    def server(self):
        store = self.existing()
        return (store.data.get("server") if store else None)


def state_failure(env, paths, code, now):
    report(code)
    if Alerts(paths.runtime).due(code, now):
        send(env, f"{code} · {REASONS[code]}")
    return 1


def command_run(env, paths, clock=time.monotonic):
    started = clock()
    now = core.utcnow()
    try:
        # Proof that the timer fires, for the heartbeat, even when the run exits early.
        write_atomic(paths.runtime / "tick.json", json.dumps({"at": now.isoformat()}).encode())
    except OSError:
        pass
    try:
        with Lock(paths.state):
            return locked_run(env, paths, now, started, clock)
    except Busy:
        report("LOCKED")
        return 0
    except OSError:
        return state_failure(env, paths, "STATE_UNREADABLE", now)


def locked_run(env, paths, now, started, clock):
    alerts = Alerts(paths.runtime)
    try:
        store = LocalState(paths.state, cleanup=True)
    except StateError as error:
        return state_failure(env, paths, error.code, now)
    state = store.data
    # 429 diagnostics: this run's call log starts empty; the last hour's calls come from the file.
    CALLS.clear()
    CTX.clear()
    CTX["read_retries"] = 0
    recent = state.get("api_calls") if isinstance(state.get("api_calls"), list) else []
    PRIOR_CALLS[:] = [stamp for stamp in recent if isinstance(stamp, int)
                      and time.time() - stamp <= 3600]
    if state.get("halt") or state.get("paused"):
        report("STOPPED", state)
        return 0
    # Only a confirmed ACTIVE record reaches OCI. Pending, expired, missing and damaged
    # records all stop here, before any client is created.
    kind, record = activation_record(paths, now)
    if kind != "ACTIVE":
        code = "NOT_ACTIVATED" if kind == "DISABLED" else kind
        report(code, state)
        if kind in ("PENDING_EXPIRED", "ACTIVATION_INVALID") and alerts.due(kind, now):
            send(env, f"{kind} · {REASONS[kind]}")
        return int(kind == "ACTIVATION_INVALID")
    since = parse_time(record["activated_at"])
    try:
        target = load_target(paths, env)
    except ConfigError:
        report("CONFIG_INVALID", state)
        if alerts.due("CONFIG_INVALID", now):
            send(env, "CONFIG_INVALID · " + REASONS["CONFIG_INVALID"])
        return 1
    if free_mb(paths.state) < min_free_mb(env):
        report("DISK_LOW", state)
        if alerts.due("DISK_LOW", now):
            send(env, f"DISK_LOW · 여유 {free_mb(paths.state)} MB · " + REASONS["DISK_LOW"])
        return 1
    waits = [parse_time((state.get(key) or {}).get("until"))
             for key in ("rate_limit", "submit_throttle")]
    cooldown = max((moment for moment in waits if moment), default=None)
    if cooldown and now < cooldown:
        note_cooldown(state, now)
        try:
            store.save()
        except StateError:
            pass
        report("COOLDOWN", state)
        return 0
    choices = load_approvals(paths)
    approval = select_approval(choices, now)
    today = now.strftime("%Y-%m-%d")
    if not oci_approved(approval, now):
        state["last"] = "APPROVAL_REQUIRED"
        if state.get("approval_missing_alert") != today:
            state["approval_missing_alert"] = today
            send(env, f"APPROVAL_REQUIRED · {month_key(now)} 승인 없음 · OCI 호출 없이 대기 중 · "
                      f"sudo oci-retryctl approve {month_key(now)} <OCPU시간> <GB시간> --reviewed",
                 state)
        try:
            store.save()
        except StateError:
            pass
        report("APPROVAL_REQUIRED", state)
        return 0

    state["runs"] = state.get("runs", 0) + 1
    state["last_started_at"] = now.isoformat()
    try:
        store.save()
    except StateError:
        return state_failure(env, paths, "STATE_UNWRITABLE", now)

    before = counters(state)
    fallback = Fallback(env, paths, state)
    small = None
    try:
        if fallback.allowed() and fallback.has_pending():
            # A 1/6 request from an earlier run is finished first.
            small = fallback.run(target, approval, since, started, clock)
        if small == "SUCCESS":
            result, terminal, kind = "SUCCESS", True, None
        elif fallback.busy():
            result, terminal, kind = "SMALL_IN_PROGRESS", False, None
        else:
            result, terminal, kind = execute(env, store, target, approval, since, started,
                                             keep=fallback.keep)
            if result in CAPACITY_RESULTS and fallback.allowed():
                small = fallback.run(target, approval, since, started, clock, stagger=True)
                if small == "SUCCESS":
                    result, terminal, kind = "SUCCESS", True, None
    except StateError as error:
        # The fallback's own file cannot be read or written. A 1/6 Apply it may record could
        # be unseen, so no 2/12 request goes out either (fail closed), as for the main file.
        print(f"small state_error {error.code}")
        try:
            store.save()
        except StateError:
            pass
        return state_failure(env, paths, error.code, now)
    if result == "SUCCESS" and small == "SUCCESS":
        state["server"] = fallback.server()
    finished = core.utcnow()
    tally(state, now, before, result)
    state["api_calls"] = [stamp for stamp in
                          PRIOR_CALLS + [int(value) for value in CALLS]
                          if time.time() - stamp <= 3600][-600:]
    stalled = stall(state, now, since, before)

    if kind != "auth":
        state.pop("auth_unavailable", None)
    if kind == "rate":
        strikes = state.get("rate_limit", {}).get("strikes", 0) + 1
        minutes = COOLDOWN_MINUTES[min(strikes, len(COOLDOWN_MINUTES)) - 1]
        state["rate_limit"] = {"strikes": strikes,
                               "until": (finished + timedelta(minutes=minutes)).isoformat()}
    else:
        state.pop("rate_limit", None)
    throttles = None
    if kind == "submit_rate":
        # Consecutive refusals count only while nothing gets through. A run that had a job
        # accepted before its next request was refused starts the count again at one.
        made = state.get("created", 0) > before["created"]
        throttles = 1 if made else state.get("submit_throttle", {}).get("strikes", 0) + 1
        minutes = SUBMIT_COOLDOWN_MINUTES[min(throttles, len(SUBMIT_COOLDOWN_MINUTES)) - 1]
        state["submit_throttle"] = {"strikes": throttles}
        if minutes:
            state["submit_throttle"]["until"] = (finished + timedelta(minutes=minutes)).isoformat()
    else:
        state.pop("submit_throttle", None)
    streak = None
    if kind == "transient":
        streak = state["transient_streak"] = state.get("transient_streak", 0) + 1
    else:
        state.pop("transient_streak", None)

    if terminal:
        state["halt"] = result
        state["halted_at"] = finished.isoformat()
    state["last"] = result
    state["last_finished_at"] = finished.isoformat()

    if terminal and result == "SUCCESS" and state.get("server"):
        send(env, success_text(state["server"]), state)
    elif terminal:
        send(env, f"{result} · {REASONS.get(result, '')} · 자동 재시도 HALT · "
                  "확인: sudo oci-retryctl status", state)
    elif kind == "rate" and state["rate_limit"]["strikes"] == STREAK_ALERT:
        send(env, "RATE_LIMITED · 429가 연속되어 대기 시간을 늘렸습니다", state)
    elif (state.get("small_off") or {}).get("code") and not state["small_off"].get("alerted"):
        state["small_off"]["alerted"] = True
        send(env, f"SMALL_OFF · 1/6 대체 신청 중단 · {state['small_off']['code']} · "
                  "2/12 재시도는 계속합니다", state)
    elif result == "REUSE_FAILED":
        reuse = state.get("reuse") or {}
        send(env, f"REUSE_FAILED · 다시 쓴 Plan의 Apply 실패 · {reuse.get('last_error', '-')} · "
                  "그 Plan을 버리고 새 Plan부터 계속합니다"
                  + (f" · 연속 {reuse.get('failures')}회라 Plan 재사용을 껐습니다"
                     if reuse.get("off") else ""), state)
    elif stalled:
        send(env, stalled, state)
    elif throttles in (STREAK_ALERT, len(SUBMIT_COOLDOWN_MINUTES)):
        send(env, f"SUBMIT_THROTTLED · Job 요청 429가 {throttles}회 연속"
                  + (" · 재시도 간격을 늘렸습니다" if state["submit_throttle"].get("until")
                     else " · 다음 예약 실행에서 다시 보냅니다"), state)
    elif streak == STREAK_ALERT:
        send(env, f"TRANSIENT_ERROR · OCI 조회 오류 {streak}회 연속 · 제출된 요청 없음", state)
    if not terminal:
        upcoming = reminder_due(choices, now)
        if upcoming and state.get("approval_reminder") != today:
            state["approval_reminder"] = today
            send(env, f"{upcoming} 승인 등록 필요 · 현재 승인 만료 "
                      f"{core.time_pair(core.approval_expiry(now))} · "
                      f"sudo oci-retryctl approve {upcoming} 0 0 --reviewed", state)

    try:
        store.save()
    except StateError:
        report("STATE_UNWRITABLE", state, clock() - started)
        if alerts.due("STATE_UNWRITABLE", finished):
            send(env, "STATE_UNWRITABLE · 실행 결과를 저장하지 못했습니다 · " + result)
        return 1
    report(result, state, clock() - started)
    return int((terminal and result != "SUCCESS") or result in FAILURES)


# ---------------------------------------------------------------- read-only commands


def instance_metadata(timeout=3):
    request = core.Request(METADATA_URL, headers={"Authorization": "Bearer Oracle"})
    with core.open_request(request, timeout) as response:
        return json.loads(response.read(256 * 1024))


def timer_state(unit="oci-retry.timer"):
    try:
        out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out or "unknown"


def meminfo():
    try:
        text = Path("/proc/meminfo").read_text()
        values = dict(re.findall(r"^(\w+):\s+(\d+) kB", text, re.M))
        return int(values["MemAvailable"]) // 1024, int(values["MemTotal"]) // 1024
    except (OSError, KeyError, ValueError):
        return None, None


def uptime_hours():
    try:
        return float(Path("/proc/uptime").read_text().split()[0]) / 3600
    except (OSError, ValueError, IndexError):
        return None


def last_tick(paths):
    try:
        return parse_time(read_json(paths.runtime / "tick.json").get("at"))
    except (OSError, ValueError, AttributeError):
        return None


def status_lines(env, paths, now):
    lines = [f"시각 · {core.time_pair(now)}"]
    since = activation(paths)
    active = timer_state()
    try:
        state = LocalState.read(paths.state)
    except StateError as error:
        state = None
        lines.append(f"상태 파일 · {error.code} · {REASONS[error.code]}")
    kind, record = operating_state(paths, state, now)
    expires = parse_time(record.get("expires_at"))
    lines.append(f"활성화 상태 · {kind}" + (f" · 만료 {core.time_pair(expires)}" if expires else ""))
    if state is not None:
        halt = state.get("halt")
        mode = (f"HALT {halt}" if halt else "수동 중단" if state.get("paused")
                else "재시도 중" if since and active == "active" else "비활성")
        lines.append(f"운영 · {mode}")
    lines.append(f"재시도 타이머 · {active} · 활성화 기록 "
                 f"{core.time_pair(since) if since else '없음'}")
    if state is not None:
        finished = parse_time(state.get("last_finished_at"))
        lines.append(f"마지막 결과 · {state.get('last', '없음')}"
                     + (f" · {core.time_pair(finished)}" if finished else ""))
        lines.append(f"누적 실행 {state.get('runs', 0)}회 · Apply 시도 {state.get('attempts', 0)}회")
        pending = state.get("pending")
        lines.append("대기 요청 · " + pending_text(pending))
        lines.append("Plan 재사용 · " + reuse_text(state))
        off = state.get("small_off") if isinstance(state.get("small_off"), dict) else {}
        lines.append("1/6 대체 신청 · " + (f"꺼짐({off.get('code')} · {str(off.get('at', ''))[:16]} UTC)"
                                       if off else f"켜짐(Stack {core.SMALL_STACK}가 있을 때 · "
                                                   f"{SMALL_EVERY}회차에 한 번)"))
        if state.get("small_store"):
            try:
                small = LocalState.read(paths.state / SMALL_DIR)
                lines.append(f"1/6 상태 · 마지막 결과 {small.get('last', '없음')} · 대기 요청 "
                             f"{pending_text(small.get('pending'))} · Apply 누적 "
                             f"{small.get('attempts', 0)}회 · 429 누적 {small.get('submit_429', 0)}회")
            except StateError as error:
                lines.append(f"1/6 상태 · {error.code}")
        lines.extend(summary_lines(state))
        if state.get("server"):
            server = state["server"]
            lines.append(f"서버 · {server['name']} · {server['ip'] or '공인 IP 미할당'} · "
                         f"{server['ocpus']} OCPU / {server['ram_gb']} GB / {server['boot_gb']} GB")
        if state.get("halt") == "SUCCESS" and active == "active":
            lines.append("안내 · 서버 확보 완료 · sudo oci-retryctl disable 로 타이머를 정리하세요")
        seen = [moment for moment in (parse_time(state.get("last_started_at")), last_tick(paths))
                if moment]
        hours = uptime_hours()
        booted_recently = hours is not None and hours * 60 < STALE_MINUTES
        if (not state.get("halt") and since and active == "active" and not booted_recently
                and (not seen or now - max(seen) > timedelta(minutes=STALE_MINUTES))):
            lines.append(f"경고 · 최근 {STALE_MINUTES}분 동안 재시도 타이머 실행 기록이 없습니다")
        if state.get("rate_limit"):
            lines.append(f"429 대기 · {state['rate_limit'].get('until', '')[:16]} UTC까지")
        if state.get("notify_failures"):
            lines.append(f"Telegram 전송 실패 누적 · {state['notify_failures']}회")
    choices = load_approvals(paths)
    lines.append(f"승인 · {month_key(now)} "
                 f"{'등록' if oci_approved(select_approval(choices, now), now) else '미등록'}")
    upcoming = reminder_due(choices, now)
    if upcoming:
        lines.append(f"승인 · {upcoming} 미등록 · 만료 {core.time_pair(core.approval_expiry(now))}")
    elif any(item.get("month") == next_month(now) for item in choices):
        lines.append(f"승인 · {next_month(now)} 등록")
    available, total = meminfo()
    hours = uptime_hours()
    lines.append(f"디스크 여유 · {free_mb(paths.state)} MB · 메모리 가용 "
                 f"{available if available is not None else '?'} / {total or '?'} MB · 가동 "
                 f"{f'{hours:.1f}시간' if hours is not None else '?'}")
    return lines


def command_status(env, paths):
    print("\n".join(status_lines(env, paths, core.utcnow())))
    return 0


def command_throttle_log(env, paths, count=20):
    """The last 429 records of both stacks (2/12 and 1/6), newest last. Local files only."""
    shown = 0
    for label, directory in (("2/12", paths.state), ("1/6", paths.state / SMALL_DIR)):
        try:
            data = LocalState.read(directory)
        except (StateError, OSError, ValueError):
            continue
        for entry in (data.get("throttle_log") or [])[-count:]:
            shown += 1
            print(f"[{label}] {entry.get('at', '')[:19]} {entry.get('op')} "
                  f"resend={entry.get('quick_resend')} code={entry.get('code')} "
                  f"msg={entry.get('message')} {entry.get('trace')} "
                  f"활성Job={entry.get('active_jobs')} 직전종료후={entry.get('since_last_job_end_s')}s "
                  f"호출(1/5/15/60분)={'/'.join(str(entry.get('calls', {}).get(k, '?')) for k in ('1m', '5m', '15m', '60m'))} "
                  f"SDK재시도={entry.get('sdk_retries')} 읽기재시도={entry.get('read_retries')} "
                  f"1/6쉼={entry.get('small_pause')}")
    if not shown:
        print("429 기록 없음")
    return 0


def command_heartbeat(env, paths):
    """Daily liveness, independent of the retry timer and of HALT. Never calls OCI APIs."""
    now = core.utcnow()
    lines = status_lines(env, paths, now)
    text = "\n".join(lines)
    print(text)
    sent = send(env, "생존 알림\n" + text)
    try:
        write_atomic(paths.runtime / "heartbeat.json",
                     json.dumps({"at": now.isoformat(), "sent": sent}).encode())
    except OSError:
        pass
    return 1 if sent is False else 0


CHECK_LIMIT_SECONDS = 240  # the unit's own TimeoutStartSec is 5 minutes
PROBE_TIMEOUT = 5
OCID_RE = re.compile(r"ocid1\.[a-z0-9]+\.[a-z0-9]*\.[a-z0-9-]*\.[a-z0-9]+")
ENDPOINTS = ("auth.{region}.oraclecloud.com", "resourcemanager.{region}.oraclecloud.com",
             "iaas.{region}.oraclecloud.com")


class CheckTimeout(BaseException):
    """The whole check ran out of time. BaseException so no step handler swallows it."""


def masked(text):
    return OCID_RE.sub(lambda match: "…" + match.group(0)[-6:], str(text))


class CheckLog:
    """Prints each step's start and end at once (flushed), with its duration."""

    def __init__(self, out=None, clock=time.monotonic):
        self.out = out or (lambda line: print(line, flush=True))
        self.clock, self.started, self.current = clock, clock(), None
        self.steps = []

    def stamp(self):
        return f"[+{self.clock() - self.started:6.1f}s]"

    def begin(self, name):
        self.current = (name, self.clock())
        self.out(f"{self.stamp()} 시작 · {name}")

    def end(self, name, outcome):
        started = self.current[1] if self.current and self.current[0] == name else self.clock()
        seconds = self.clock() - started
        self.current = None
        self.steps.append((name, seconds, outcome))
        self.out(f"{self.stamp()} 종료 · {name} · {seconds:.1f}s · {masked(outcome)}")

    def run(self, name, action):
        """(value, outcome). A failure is reported as category and exception type only."""
        self.begin(name)
        try:
            value = action()
        except Exception as error:
            outcome = core.failure_kind(error)
            self.end(name, f"실패 · {outcome}")
            return None, outcome
        self.end(name, "완료")
        return value, None


def read_int(path):
    try:
        text = Path(path).read_text().strip()
        return None if text == "max" else int(text)
    except (OSError, ValueError):
        return None


def cgroup_dir():
    try:
        line = Path("/proc/self/cgroup").read_text().splitlines()[0]
        return Path("/sys/fs/cgroup") / line.split("::", 1)[1].lstrip("/")
    except (OSError, IndexError):
        return None


def memory_report(low_mb=120):
    """(text, ok). Host memory and this unit's cgroup, to tell an out-of-memory stall apart."""
    try:
        values = {key: int(number) // 1024 for key, number in re.findall(
            r"^(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)}
    except OSError:
        return "메모리 정보를 읽지 못함", None
    available, swap = values.get("MemAvailable"), values.get("SwapFree")
    text = (f"가용 {available} MB / 전체 {values.get('MemTotal')} MB · 스왑 여유 {swap} MB / "
            f"{values.get('SwapTotal')} MB")
    group = cgroup_dir()
    kills = 0
    if group is not None:
        current, limit = read_int(group / "memory.current"), read_int(group / "memory.max")
        try:
            events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
            kills = int(events.get("oom_kill", 0))
        except (OSError, ValueError):
            events = {}
        if current is not None:
            text += (f" · 이 서비스 {current // 2**20} MB / 한도 "
                     f"{limit // 2**20 if limit else '없음'} MB · OOM 종료 {kills}회")
    low = available is not None and available + (swap or 0) < low_mb
    return text + (" · 메모리 부족" if low or kills else ""), not (low or kills)


def probe_memory(log, items, region):
    (report, _) = log.run("메모리 진단", memory_report)
    text, ok = report if report else ("확인 불가", None)
    items.append(("메모리", text, ok if ok is False else None))


def probe_identity(log, items, region):
    """The service account must reach the metadata identity endpoint (the firewall guard
    admits root and oci-retry only). The certificate itself is never printed."""
    def fetch():
        request = core.Request(METADATA_URL.replace("/instance/", "/identity/cert.pem"),
                               headers={"Authorization": "Bearer Oracle"})
        with core.open_request(request, 3) as response:
            return len(response.read(64 * 1024))
    size, failure = log.run("메타데이터 인증서 접근(서비스 계정)", fetch)
    items.append(("메타데이터 인증서 접근", f"{size} bytes" if size else failure or "빈 응답",
                  bool(size)))


def resolve(host, timeout=PROBE_TIMEOUT):
    """getaddrinfo has no timeout of its own: run it in a thread and stop waiting."""
    import socket
    import threading
    found = {}

    def work():
        try:
            found["addresses"] = {info[4][0] for info in socket.getaddrinfo(host, 443)}
        except Exception as error:  # reported by type only
            found["error"] = error
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError("dns")
    if "error" in found:
        raise found["error"]
    return sorted(found["addresses"])


def connect(host, timeout=PROBE_TIMEOUT):
    import socket
    with socket.create_connection((host, 443), timeout=timeout):
        return True


def probe_network(log, items, region):
    for template in ENDPOINTS:
        host = template.format(region=region)
        addresses, failure = log.run(f"DNS · {host}", lambda: resolve(host))
        items.append((f"DNS · {host}", f"{len(addresses)}개 주소" if addresses else failure,
                      bool(addresses)))
        if not addresses:
            continue
        _, failure = log.run(f"TCP 443 · {host}", lambda: connect(host))
        items.append((f"TCP 443 · {host}", failure or "PASS", failure is None))


HOST_PROBES = (probe_memory, probe_identity, probe_network)


class MicroCheck(core.Check):
    """The shared read-only check plus Micro host items. Never creates a job or writes state."""

    def __init__(self, env, approval, now, since, log=None):
        super().__init__(env, approval, now)
        self.since = since
        self.log = log or CheckLog()

    def step(self, name, action):
        """The shared step, with start/end lines and the failure's category and type."""
        seen = {}

        def traced():
            try:
                return action()
            except Exception as error:
                seen["error"] = error
                raise
        self.log.begin(name)
        value = super().step(name, traced)
        label, outcome, ok = self.items[-1]
        if "error" in seen:
            outcome = f"{outcome} · {core.failure_kind(seen['error'])}"
            self.items[-1] = (label, outcome, ok)
        self.log.end(name, outcome)
        return value

    def run(self):
        super().run()
        if self.api is not None:
            jobs = self.step("운영 방식 Job 흔적 조회", self.api.jobs)
            if jobs is not None:
                github = [job for job in jobs
                          if str(job.display_name or "").startswith(core.GITHUB_PREFIX)]
                latest = max((job.time_created for job in github
                              if getattr(job, "time_created", None)), default=None)
                self.info("GitHub Actions Job", f"{len(github)}건" + (
                    f" · 최근 {core.time_pair(latest)}" if latest else ""))
                if self.since and latest and latest >= self.since:
                    self.items.append(("활성화 이후 GitHub Job", "MODE_CONFLICT", False))
            self.stack_count()
        return self.result()

    def stack_count(self):
        """The job policy is not tied to one stack, so a second stack is worth a warning. A
        listing that cannot be read is said to be unread and never fails the check."""
        name = "Stack 수(정책이 Stack을 한정하지 않음)"
        self.log.begin(name)
        try:
            target = json.loads(self.env["OCI_TARGET"])
            places = dict.fromkeys((target["compartment"], self.api.tenancy))
            stacks = {stack.id for place in places
                      for stack in self.api.pages(self.api.rm.list_stacks, compartment_id=place)
                      if stack.lifecycle_state != "DELETED"}
        except Exception as error:
            outcome = f"확인 불가 · {core.failure_kind(error)}"
        else:
            outcome = (f"{len(stacks)}개" if len(stacks) <= 1 else
                       f"경고 · {len(stacks)}개 · Micro의 PLAN·APPLY 권한이 다른 Stack에도 적용됩니다")
        self.items.append((name, outcome, None))
        self.log.end(name, outcome)


def with_time_limit(seconds, action):
    """Run action; raise CheckTimeout in it when the whole check takes too long."""
    import signal

    def expired(signum, frame):
        raise CheckTimeout()
    if not hasattr(signal, "SIGALRM"):
        return action()
    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        return action()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def command_check(env, paths, limit=CHECK_LIMIT_SECONDS):
    """Read-only: no Resource Manager job, no state write, no HALT, no Telegram."""
    now = core.utcnow()
    items = []
    log = CheckLog()
    log.out(f"## 읽기 전용 점검 · {core.time_pair(now)} · OCI Job 생성 없음 · 전체 제한 {limit}초")

    def item(name, value, ok):
        items.append((name, value, ok))

    def body():
        target = None
        log.begin("로컬 설정·상태")
        try:
            target = load_target(paths, env)
            item("설정 · target.json·OCI_STACK_ID", "PASS", True)
        except ConfigError:
            item("설정 · target.json·OCI_STACK_ID", "CONFIG_INVALID", False)
        choices = load_approvals(paths)
        approval = select_approval(choices, now)
        item(f"승인 · {month_key(now)}", "등록" if oci_approved(approval, now) else "미등록", None)
        since = activation(paths)
        item("활성화 기록", core.time_pair(since) if since else "없음", None)
        try:
            state = LocalState.read(paths.state)
            item("상태 파일", "PASS", True)
            item("상태 · HALT", state.get("halt") or "없음", None)
            item("상태 · 대기 요청", (state.get("pending") or {}).get("operation", "없음"), None)
        except StateError as error:
            item("상태 파일", error.code, False)
        space = free_mb(paths.state)
        item("디스크 여유", f"{space} MB", space >= min_free_mb(env))
        log.end("로컬 설정·상태", "완료")
        data, failure = log.run("인스턴스 메타데이터", instance_metadata)
        if data is not None:
            item("자동화 서버 Shape", data.get("shape", "?"), data.get("shape") == MICRO_SHAPE)
            item("자동화 서버 리전", data.get("canonicalRegionName", "?"),
                 data.get("canonicalRegionName") == core.REGION)
            item("자동화 서버 OCID(Dynamic Group 규칙용)", data.get("id", "?"), None)
        else:
            item("인스턴스 메타데이터", f"조회 실패 · {failure}", False)
        for probe in HOST_PROBES:
            probe(log, items, core.REGION)
        if target is not None:
            oci_env = {"OCI_AUTH": "instance_principal", "OCI_AUTH_BOUNDED": "1",
                       "OCI_STACK_ID": env["OCI_STACK_ID"], "OCI_TARGET": json.dumps(target)}
            check = MicroCheck(oci_env, approval, now, since, log)
            try:
                check.run()
            finally:
                items.extend(check.items)

    timed_out = None
    try:
        with_time_limit(limit, body)
    except CheckTimeout:
        timed_out = log.current[0] if log.current else "단계 사이"
        log.out(f"{log.stamp()} 시간 제한 {limit}초 초과 · 진행 중이던 단계 · {timed_out}")
        item("전체 실행 시간", f"TIME_LIMIT · 멈춘 단계 · {timed_out}", False)
    failed = any(ok is False for _, _, ok in items)
    log.out("### 결과")
    for name, value, ok in items:
        mark = {True: "통과", False: "실패", None: "정보"}[ok]
        log.out(f"- {mark} · {masked(name)}" + ("" if value == "PASS" else f" · {masked(value)}"))
    slow = sorted(log.steps, key=lambda step: -step[1])[:3]
    log.out("- 정보 · 가장 오래 걸린 단계 · " + ", ".join(f"{n} {s:.1f}s" for n, s, _ in slow))
    log.out(f"- 정보 · 전체 소요 · {log.clock() - log.started:.1f}s")
    log.out("CHECK_FAILED" if failed else "CHECK_PASSED")
    return int(failed)


def command_validate(env, paths):
    """Local-only validation used before enabling the timer."""
    problems = []
    try:
        load_target(paths, env)
    except ConfigError:
        problems.append("target.json 또는 OCI_STACK_ID 형식")
    now = core.utcnow()
    if not oci_approved(select_approval(load_approvals(paths), now), now):
        problems.append(f"{month_key(now)} 승인(approval.json)")
    try:
        state = LocalState.read(paths.state)
        if state.get("halt"):
            problems.append(f"HALT {state['halt']} 기록(sudo oci-retryctl clear-halt)")
    except StateError as error:
        problems.append(error.code)
    for problem in problems:
        print(f"- 확인 필요 · {problem}")
    print("CONFIG_OK" if not problems else "CONFIG_INVALID")
    return int(bool(problems))


def command_approve(env, paths, args):
    """Record this or next UTC month's Always Free review after checking OCI Billing."""
    usage = "approve YYYY-MM <이번 달 A1 OCPU시간> <이번 달 A1 GB시간> --reviewed"
    values = [arg for arg in args if arg != "--reviewed"]
    if "--reviewed" not in args or len(values) != 3:
        print(usage)
        return 2
    month, cpu, ram = values
    now = core.utcnow()
    if month not in (month_key(now), next_month(now)) or not all(
            re.fullmatch(r"\d{1,6}", value) for value in (cpu, ram)):
        print("이번 달 또는 다음 달(UTC)과 0 이상의 정수만 받습니다.\n" + usage)
        return 2
    keep = [item for item in load_approvals(paths)
            if item.get("month") in (month_key(now), next_month(now)) and item.get("month") != month]
    keep.append({"month": month, "oci_free_reviewed": True,
                 "oci_ocpu_hours": int(cpu), "oci_gb_hours": int(ram)})
    keep.sort(key=lambda item: item["month"])
    path = paths.config / "approval.json"
    write_atomic(path, (json.dumps(keep, indent=1) + "\n").encode(), mode=0o640)
    if os.geteuid() == 0:
        try:
            shutil.chown(path, user="root", group=env.get("OCI_RETRY_GROUP", "oci-retry"))
        except (LookupError, OSError):
            pass
    print(f"승인 기록 · {month} · OCPU {cpu}시간 · GB {ram}시간")
    return 0


# ---------------------------------------------------------------- Telegram setup (root only)

TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,64}")
CHAT_RE = re.compile(r"-?\d{5,16}")
TELEGRAM_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
TELEGRAM_VERIFY_TRIES = 3


def env_file_values(paths):
    """KEY=value lines of the root-only env file. Values are never printed by any caller."""
    values = {}
    for line in (paths.config / "env").read_text().splitlines():
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def telegram_fingerprint(values):
    """Identifies one token and chat pair without revealing either."""
    import hashlib
    pair = f"{values.get('TELEGRAM_BOT_TOKEN', '')}\n{values.get('TELEGRAM_CHAT_ID', '')}"
    return hashlib.sha256(pair.encode()).hexdigest()[:32]


def code_digest(code, fingerprint):
    import hashlib
    return hashlib.sha256(f"{fingerprint}:{code}".encode()).hexdigest()


def command_telegram_set(env, paths, stdin=None):
    """Token and chat id arrive on stdin (two lines), never as arguments or in the output."""
    lines = (stdin or sys.stdin).read().splitlines()
    if len(lines) != 2 or not TOKEN_RE.fullmatch(lines[0]) or not CHAT_RE.fullmatch(lines[1]):
        print("TELEGRAM_SET_REFUSED · 형식 오류(1행 봇 토큰, 2행 채팅 ID)")
        return 2
    new = dict(zip(TELEGRAM_KEYS, lines))
    path = paths.config / "env"
    kept = [line for line in path.read_text().splitlines()
            if line.split("=", 1)[0] not in TELEGRAM_KEYS]
    text = "\n".join(kept + [f"{key}={new[key]}" for key in TELEGRAM_KEYS]) + "\n"
    write_atomic(path, text.encode(), mode=0o600)
    for name in ("telegram-test.json", "telegram-verified.json"):
        try:
            (paths.config / name).unlink()  # a new token or chat must be verified again
        except FileNotFoundError:
            pass
    print("TELEGRAM_SET · 토큰·채팅 ID 형식 확인 · env 0600 · 이전 검증 기록 제거")
    return 0


def command_telegram_test(env, paths):
    """Send one test message with a one-time code. The code is stored only as a hash."""
    import secrets
    values = env_file_values(paths)
    if not all(values.get(key) for key in TELEGRAM_KEYS):
        print("TELEGRAM_NOT_CONFIGURED")
        return 1
    now = core.utcnow()
    code = f"{secrets.randbelow(10 ** 6):06d}"
    sent = send(values, f"연결 시험 · 확인 코드 {code} · {core.time_pair(now)}\n"
                        "이 메시지를 받았다면 코드 6자리를 활성화 승인에 적어 주세요.")
    if sent is not True:
        print("TELEGRAM_TEST_FAILED · 전송을 확인하지 못했습니다")
        return 1
    fingerprint = telegram_fingerprint(values)
    record = {"sent_at": now.isoformat(), "settings": fingerprint, "tries": 0,
              "code_sha256": code_digest(code, fingerprint)}
    write_atomic(paths.config / "telegram-test.json", json.dumps(record).encode(), mode=0o600)
    print(f"TELEGRAM_TEST_SENT · {core.time_pair(now)} · 코드는 Telegram 메시지에만 있습니다")
    return 0


def command_telegram_verify(env, paths, stdin=None):
    """The code from the received message on stdin. Three tries, then a new test is needed."""
    code = (stdin or sys.stdin).read().strip()
    values = env_file_values(paths)
    fingerprint = telegram_fingerprint(values)
    path = paths.config / "telegram-test.json"
    try:
        record = read_json(path)
    except (OSError, ValueError):
        print("TELEGRAM_TEST_MISSING · 먼저 시험 메시지를 보내야 합니다")
        return 1
    if record.get("settings") != fingerprint or record.get("tries", 0) >= TELEGRAM_VERIFY_TRIES:
        path.unlink()
        print("TELEGRAM_TEST_EXPIRED · 설정이 바뀌었거나 시도 횟수를 넘었습니다 · 다시 시험하세요")
        return 1
    if not re.fullmatch(r"\d{6}", code) or code_digest(code, fingerprint) != record["code_sha256"]:
        record["tries"] = record.get("tries", 0) + 1
        write_atomic(path, json.dumps(record).encode(), mode=0o600)
        print(f"TELEGRAM_CODE_MISMATCH · {record['tries']}/{TELEGRAM_VERIFY_TRIES}")
        return 1
    now = core.utcnow()
    write_atomic(paths.config / "telegram-verified.json", json.dumps(
        {"verified_at": now.isoformat(), "settings": fingerprint,
         "test_sent_at": record.get("sent_at")}).encode(), mode=0o600)
    path.unlink()
    print(f"TELEGRAM_VERIFIED · {core.time_pair(now)}")
    return 0


def command_telegram_status(env, paths):
    values = env_file_values(paths)
    if not all(values.get(key) for key in TELEGRAM_KEYS):
        print("TELEGRAM_NOT_CONFIGURED")
        return 1
    try:
        record = read_json(paths.config / "telegram-verified.json")
    except (OSError, ValueError):
        pending = (paths.config / "telegram-test.json").exists()
        print("TELEGRAM_NOT_VERIFIED · " + ("시험 메시지 전송됨 · 코드 확인 대기" if pending
                                            else "시험 메시지를 보낸 적 없음"))
        return 1
    if record.get("settings") != telegram_fingerprint(values):
        print("TELEGRAM_NOT_VERIFIED · 검증 뒤 설정이 바뀌었습니다")
        return 1
    verified = parse_time(record.get("verified_at"))
    print(f"TELEGRAM_VERIFIED · {core.time_pair(verified) if verified else '?'}")
    return 0


def command_clear_halt(env, paths, args):
    if "--yes" not in args:
        print("clear-halt --yes  (SUCCESS는 --force 추가)")
        return 2
    now = core.utcnow()
    try:
        with Lock(paths.state):
            store = LocalState(paths.state, cleanup=True)
            halt = store.data.get("halt")
            if not halt:
                print("HALT 기록 없음")
                return 0
            if halt == "SUCCESS" and "--force" not in args:
                print("SUCCESS HALT입니다. 서버가 이미 있으므로 해제하지 않습니다(--force로만).")
                return 1
            history = store.data.get("halt_history", [])[-19:]
            store.data["halt_history"] = history + [{"halt": halt, "cleared_at": now.isoformat()}]
            store.data.pop("halt")
            store.data.pop("halted_at", None)
            store.save()
            pending = store.data.get("pending")
    except Busy:
        print("실행 중입니다. 끝난 뒤 다시 시도하세요.")
        return 1
    except StateError as error:
        print(error.code)
        return 1
    print(f"HALT {halt} 해제" + (f" · 대기 요청 {pending.get('operation')} 유지" if pending else ""))
    return 0


def command_release_pending(env, paths, args):
    """One-use operator release of an Apply request that OCI never accepted. The caller has
    checked OCI (no job of that name, none in progress, no A1 instance) and passes the name it
    checked; here the server is confirmed to be DISABLED and the record to be exactly that
    unseen Apply request. Only the pending record goes. Halt, approvals, target, activation
    and counters are not touched."""
    name = args[args.index("--name") + 1] if "--name" in args[:-1] else None
    if "--yes" not in args or not name:
        print("release-pending --yes --name <대기 요청의 Job 이름>")
        return 2
    now = core.utcnow()
    kind, _record = activation_record(paths, now)
    if kind != "DISABLED":
        print(f"거부 · 활성화 상태 {kind} · DISABLED일 때만 해제합니다")
        return 1
    try:
        with Lock(paths.state):
            store = LocalState(paths.state, cleanup=True)
            pending = store.data.get("pending")
            if not isinstance(pending, dict):
                print("거부 · 대기 요청 없음")
                return 1
            # A Plan request creates nothing, so it may go with or without a job id (the
            # deployment tool has checked that its job is not running).
            plan = pending.get("operation") == "PLAN"
            if ((not plan and (pending.get("operation") != "APPLY" or pending.get("id")))
                    or pending.get("external") or pending.get("name") != name):
                print("거부 · Job ID가 없는 APPLY 또는 PLAN 대기 요청이 아니거나 이름이 다릅니다")
                return 1
            released = {"operation": pending["operation"], "time": pending.get("time"),
                        "plan": core.tail(pending.get("plan_id")),
                        "error": pending.get("error"), "released_at": now.isoformat()}
            history = store.data.get("pending_released")
            history = history if isinstance(history, list) else []
            store.data["pending_released"] = history[-(RELEASED_KEPT - 1):] + [released]
            store.data.pop("pending")
            store.save()
    except Busy:
        print("실행 중입니다. 끝난 뒤 다시 시도하세요.")
        return 1
    except StateError as error:
        print(error.code)
        return 1
    print(f"대기 요청 {released['operation']} 해제 · 생성 {str(released['time'])[:19]} UTC · "
          f"Plan {released['plan'] or core.tail(pending.get('id'))}"
          + (f" · 오류 {released['error']}" if released["error"] else ""))
    return 0


def command_plan_reuse_on(env, paths, args):
    """Turns the Plan reuse back on after two failed reuses in a row turned it off. Only that
    mark is removed; the setting in the env file is not touched."""
    if "--yes" not in args:
        print("plan-reuse-on --yes")
        return 2
    try:
        with Lock(paths.state):
            store = LocalState(paths.state, cleanup=True)
            reuse = store.data.get("reuse") if isinstance(store.data.get("reuse"), dict) else {}
            if not reuse.get("off"):
                print("Plan 재사용이 꺼져 있지 않습니다 · " + reuse_text(store.data))
                return 0
            reuse.pop("off")
            reuse.pop("failures", None)
            reuse["turned_on_at"] = core.utcnow().isoformat()
            store.data["reuse"] = reuse
            store.save()
    except Busy:
        print("실행 중입니다. 끝난 뒤 다시 시도하세요.")
        return 1
    except StateError as error:
        print(error.code)
        return 1
    print("Plan 재사용 다시 켬 · 다음 예약 실행부터 적용")
    return 0


def command_stall_test(env, paths):
    """Sends the standstill message once, marked as a test, built from the state as it is.
    Reads only: the state file is not written and no alert mark is set or cleared."""
    values = env_file_values(paths)
    if not all(values.get(key) for key in TELEGRAM_KEYS):
        print("TELEGRAM_NOT_CONFIGURED")
        return 1
    now = core.utcnow()
    try:
        state = LocalState.read(paths.state)
    except StateError as error:
        print(error.code)
        return 1
    moments = [moment for moment in (parse_time(state.get("last_plan_at")), activation(paths))
               if moment]
    last = max(moments) if moments else now
    sent = send(values, "[시험 · 실제 멈춤 아님] " + stall_text(state, now, last))
    if sent is not True:
        print("STALL_TEST_FAILED · 전송을 확인하지 못했습니다")
        return 1
    print(f"STALL_TEST_SENT · {core.time_pair(now)} · 상태 파일과 알림 기록은 바꾸지 않았습니다")
    return 0


def command_probe_stack(env, paths, args):
    """Read-only IAM scope probe: a GET on a different Stack must be refused."""
    if len(args) != 1 or not args[0].startswith("ocid1.ormstack."):
        print("probe-stack <대상이 아닌 다른 Stack OCID>")
        return 2
    if args[0] == env.get("OCI_STACK_ID"):
        print("대상 Stack이 아닌 다른 Stack OCID를 넣으세요")
        return 2
    try:
        api = core.OCI({"OCI_AUTH": "instance_principal",
                        "OCI_STACK_ID": env.get("OCI_STACK_ID", "")}, read_only=True)
        api.rm.get_stack(args[0])
    except core.AuthUnavailable:
        print("AUTH_UNAVAILABLE · 판단 불가")
        return 1
    except core.Halt as error:
        print(f"{error.args[0]} · 판단 불가")
        return 1
    except Exception as error:
        status = core.api_status(error)
        if status == "PERMISSION_ERROR":
            print("PERMISSION_ERROR · 다른 Stack 조회 거부됨 · Stack 범위 제한이 동작합니다")
            return 0
        print(f"{status} · 판단 불가")
        return 1
    print("허용됨 · 다른 Stack을 읽을 수 있습니다 · 정책의 target.stack.id 조건을 확인하세요")
    return 1


COMMANDS = {"run": "command_run", "check": "command_check", "heartbeat": "command_heartbeat",
            "status": "command_status", "throttle-log": "command_throttle_log",
            "validate-config": "command_validate",
            "telegram-set": "command_telegram_set", "telegram-test": "command_telegram_test",
            "telegram-verify": "command_telegram_verify",
            "telegram-status": "command_telegram_status",
            "activation-pending": "command_activation_pending",
            "activation-confirm": "command_activation_confirm",
            "activation-state": "command_activation_state",
            "activation-guard": "command_activation_guard",
            "activation-disable": "command_activation_disable"}


def main(argv=None, env=None):
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    paths = Paths(env)
    command = argv[0] if argv else "status"
    try:
        if command == "approve":
            return command_approve(env, paths, argv[1:])
        if command == "clear-halt":
            return command_clear_halt(env, paths, argv[1:])
        if command == "release-pending":
            return command_release_pending(env, paths, argv[1:])
        if command == "plan-reuse-on":
            return command_plan_reuse_on(env, paths, argv[1:])
        if command == "stall-test":
            return command_stall_test(env, paths)
        if command == "probe-stack":
            return command_probe_stack(env, paths, argv[1:])
        if command not in COMMANDS:
            print("usage: micro_retry.py "
                  + " | ".join([*COMMANDS, "approve", "clear-halt", "release-pending", "plan-reuse-on", "stall-test",
                                         "probe-stack"]))
            return 2
        return globals()[COMMANDS[command]](env, paths)
    except Exception as error:
        # Never print exception text: it may echo request URLs or responses.
        print(f"UNKNOWN_ERROR · {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
