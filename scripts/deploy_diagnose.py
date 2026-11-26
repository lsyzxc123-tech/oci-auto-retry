"""Runner-side diagnosis of the Micro's read-only check: what to collect, how to mask it, and
how one check attempt is classified (retry a little, or stop at once).

Nothing here changes the server. Every command is a read; the service account is only used
to test what it can read and import.
"""

import re

CHECK_UNIT = "oci-retry-check.service"
PY = "/opt/oci-retry/venv/bin/python"
APP = "/opt/oci-retry/current/scripts/micro_retry.py"

# ---------------------------------------------------------------------- masking

PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", re.S)
OCID = re.compile(r"ocid1\.[a-z0-9]+\.[a-z0-9]*\.[a-z0-9-]*\.[a-z0-9]+")
IPV4 = re.compile(r"\b(\d{1,3}\.\d{1,3})\.\d{1,3}\.\d{1,3}\b")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
BOT_TOKEN = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}")
KEY_BLOB = re.compile(r"\bAAAA[A-Za-z0-9+/]{40,}={0,3}")
SECRET_NAME = r"[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_?KEY|API_?KEY|CHAT_ID|" \
              r"FINGERPRINT|CREDENTIAL|AUTHORIZATION)[A-Za-z0-9_]*"
# A value that is already a marker (<set>, <empty>, <토큰가림>, …) is not a secret.
MARKER = re.compile(r"<[^<>\s]*>")
ASSIGNMENT = re.compile(rf"\b({SECRET_NAME})(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)", re.I)
BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")
# Any other long opaque string. Hex digests and file paths stay readable.
OPAQUE = re.compile(r"(?<![\w/.+=-])[A-Za-z0-9+/_-]{60,}={0,2}")


def _opaque(match):
    text = match.group(0)
    if re.fullmatch(r"[0-9a-f]+", text) or text.startswith("/"):
        return text
    return f"<가림{len(text)}자>"


def scrub(value, limit=4000):
    """Server output made safe to log: certificates and keys, tokens, OCIDs, IPs and the
    values of secret-looking variables are removed. The last `limit` characters are kept."""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    text = PEM.sub("<PEM블록가림>", text)
    text = JWT.sub("<토큰가림>", text)
    text = BOT_TOKEN.sub("<토큰가림>", text)
    text = BEARER.sub(lambda m: f"{m.group(1)} <가림>", text)
    text = ASSIGNMENT.sub(lambda m: m.group(0) if MARKER.fullmatch(m.group(3))
                          else f"{m.group(1)}{m.group(2)}<가림>", text)
    text = KEY_BLOB.sub("<키가림>", text)
    text = OCID.sub(lambda m: "…" + m.group(0)[-6:], text)
    text = IPV4.sub(r"\1.x.x", text)
    text = OPAQUE.sub(_opaque, text)
    return text[-limit:].strip()


# ---------------------------------------------------------------------- what to collect

SHOW_RESULT = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus",
               "ExecMainStartTimestamp", "ExecMainExitTimestamp", "InvocationID", "NRestarts",
               "UnitFileState", "CollectMode")
SHOW_SANDBOX = ("User", "Group", "Type", "TimeoutStartUSec", "MemoryMax", "MemoryHigh", "TasksMax",
                "Nice", "NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp",
                "PrivateDevices", "ProtectProc", "ProtectKernelTunables", "ProtectKernelModules",
                "ProtectControlGroups", "RestrictAddressFamilies", "RestrictNamespaces",
                "SystemCallFilter", "SystemCallErrorNumber", "CapabilityBoundingSet",
                "ReadWritePaths", "ReadOnlyPaths", "EnvironmentFiles", "UMask", "LimitCORE")
SERVICE_FILES = (PY, APP, "/opt/oci-retry/current/scripts/oci_retry.py", "/etc/oci-retry/target.json",
                 "/etc/oci-retry/approval.json", "/var/lib/oci-retry/state.json")


def show_command(properties, unit=CHECK_UNIT):
    return f"sudo -n systemctl show {unit} " + " ".join(f"-p {name}" for name in properties)


RESULT_COMMAND = show_command(("Result", "ExecMainCode", "ExecMainStatus", "ActiveState",
                               "InvocationID"))

# (label, command, timeout seconds). All read-only. `; true` keeps informational exit codes
# (systemctl status returns 3 for an inactive unit) from looking like failures.
DIAGNOSTICS = (
    ("systemctl status", f"sudo -n systemctl status {CHECK_UNIT} --no-pager --full -n 20; true", 30),
    ("systemctl show(결과)", show_command(SHOW_RESULT), 30),
    ("journalctl(서비스 실행 로그·stdout·stderr)",
     f"sudo -n journalctl -u {CHECK_UNIT} --no-pager -o short-iso --utc -n 80; true", 30),
    ("적용된 unit 설정", f"sudo -n systemctl cat {CHECK_UNIT} --no-pager; true", 30),
    ("systemd 보안 격리 설정", show_command(SHOW_SANDBOX), 30),
    ("Python 실행 파일·가상환경",
     f"ls -ld /opt/oci-retry/venv /opt/oci-retry/current {PY}; "
     f"readlink -f {PY} /opt/oci-retry/venv /opt/oci-retry/current; "
     f"test -x {PY} && echo PYTHON_EXECUTABLE=yes || echo PYTHON_EXECUTABLE=no; "
     f"{PY} -I -c 'import sys; print(\"python\", sys.version.split()[0], sys.prefix)'; true", 30),
    ("서비스 계정의 파일 접근",
     "id oci-retry; sudo -n runuser -u oci-retry -- sh -c '"
     + "for f in " + " ".join(SERVICE_FILES) + "; do "
     + "if [ -r \"$f\" ]; then echo \"READABLE $f\"; else echo \"NOT_READABLE $f\"; fi; done; "
     + "if [ -r /etc/oci-retry/env ]; then echo \"READABLE /etc/oci-retry/env(unexpected)\"; "
     + "else echo \"ROOT_ONLY /etc/oci-retry/env(expected)\"; fi'; "
     + "sudo -n stat -c '%a %U:%G %n' /etc/oci-retry /etc/oci-retry/env /etc/oci-retry/target.json "
       "/var/lib/oci-retry /var/lib/oci-retry/state.json /opt/oci-retry/current/scripts; true", 30),
    ("서비스 계정의 모듈 불러오기",
     f"sudo -n runuser -u oci-retry -- {PY} -I -B -c '"
     "import sys; sys.path.insert(0, \"/opt/oci-retry/current/scripts\"); "
     "import oci, micro_retry; print(\"IMPORT_OK oci\", oci.__version__)'; "
     "echo IMPORT_EXIT=$?", 90),
    ("환경 파일의 변수 이름(값은 읽지 않음)",
     "sudo -n awk -F= '/^[A-Za-z_][A-Za-z0-9_]*=/ {print $1 \"=\" ($2 == \"\" ? \"<empty>\" : \"<set>\")}' "
     "/etc/oci-retry/env; true", 30),
    ("메모리", "free -m; true", 30),
    ("포트 111(rpcbind) 조사",
     "ss -H -lntu 2>/dev/null | grep -E ':111[[:space:]]' || echo 'LISTEN_111=none'; "
     "systemctl is-enabled rpcbind.socket rpcbind.service 2>&1; "
     "systemctl is-active rpcbind.socket rpcbind.service 2>&1; "
     "dpkg-query -W -f='${Package} ${Status}\\n' rpcbind nfs-common 2>&1; "
     "apt-cache rdepends --installed rpcbind 2>/dev/null | head -n 12; "
     "echo NFS_MOUNTS=$(grep -cE '[[:space:]]nfs4?[[:space:]]' /proc/mounts); "
     "sudo -n iptables -S INPUT 2>&1 | head -n 20; "
     "sudo -n ip6tables -S INPUT 2>&1 | head -n 12; "
     "echo GLOBAL_IPV6=$(ip -6 addr show scope global 2>/dev/null | grep -c inet6); true", 30),
    ("커널 OOM 기록",
     "sudo -n journalctl -k --no-pager -o short-iso --utc "
     "-g 'out of memory|oom-kill|oom_reaper|killed process' -n 20 2>/dev/null "
     "|| echo 'OOM 기록 없음'", 30),
)


# ---------------------------------------------------------------------- retry run diagnosis
# mode=diagnose: why the scheduled retry runs do what they do. Every command below only
# reads. Nothing starts a unit, takes the run lock, calls OCI from the Micro or writes a file,
# so it may overlap a scheduled run without changing it.

RETRY_UNIT = "oci-retry.service"
RETRY_TIMER = "oci-retry.timer"
JOURNAL_SINCE = "-48h"
SHOW_TIMER = ("ActiveState", "SubState", "UnitFileState", "Result", "LastTriggerUSec",
              "NextElapseUSecRealtime", "Persistent", "RandomizedDelayUSec", "AccuracyUSec")
SHOW_RUN = SHOW_RESULT + ("ConditionResult", "ConditionTimestamp", "AssertResult",
                          "StateChangeTimestamp", "InactiveEnterTimestamp", "ExecMainPID")
RECORD_FILES = ("/etc/oci-retry/activation.json", "/etc/oci-retry/approval.json",
                "/etc/oci-retry/target.json", "/var/lib/oci-retry/state.json")
# Installed file -> the repository file it must equal (compared on the runner).
SERVER_CODE = (
    ("/opt/oci-retry/current/scripts/micro_retry.py", "scripts/micro_retry.py"),
    ("/opt/oci-retry/current/scripts/oci_retry.py", "scripts/oci_retry.py"),
    ("/opt/oci-retry/current/scripts/local_state.py", "scripts/local_state.py"),
    ("/opt/oci-retry/current/scripts/cost_guard.py", "scripts/cost_guard.py"),
    ("/usr/local/sbin/oci-retryctl", "deploy/oci-retryctl"),
    ("/etc/systemd/system/oci-retry.service", "deploy/oci-retry.service"),
    ("/etc/systemd/system/oci-retry.timer", "deploy/oci-retry.timer"),
)
CODE_COMMAND = ("readlink -f /opt/oci-retry/current; sudo -n sha256sum "
                + " ".join(path for path, _ in SERVER_CODE) + " 2>&1; true")

# Run as the service account, from stdin. The same pre-submit conditions as a scheduled run,
# in the same order, using the installed program's own read functions. It prints verdicts
# only: no file content, no OCI call, no lock, no write.
GATE_PROBE = r"""
import os, sys
sys.path.insert(0, "/opt/oci-retry/current/scripts")
import micro_retry as m
import oci_retry as core
from cost_guard import month_key, oci_approved, select_approval

paths, now, state = m.Paths(os.environ), core.utcnow(), {}


def gate(name, action):
    try:
        print(f"GATE {name} = {action()}")
    except BaseException as error:
        print(f"GATE {name} = ERROR {type(error).__name__} {getattr(error, 'code', '')}".rstrip())


def read_state():
    state.update(m.LocalState.read(paths.state))
    pending = (state.get("pending") or {}).get("operation", "-")
    return (f"readable halt={state.get('halt') or '-'} paused={bool(state.get('paused'))} "
            f"runs={state.get('runs', 0)} attempts={state.get('attempts', 0)} pending={pending} "
            f"last={state.get('last', '-')} last_started={str(state.get('last_started_at', '-'))[:19]} "
            f"auth_unavailable={state.get('auth_unavailable', 0)} "
            f"notify_failures={state.get('notify_failures', 0)}")


def approval():
    choices = m.load_approvals(paths)
    chosen = select_approval(choices, now)
    months = ",".join(sorted(str(item.get("month")) for item in choices)) or "none"
    return f"records={months} month={month_key(now)} approved={bool(oci_approved(chosen, now))}"


def cooldown():
    until = m.parse_time((state.get("rate_limit") or {}).get("until"))
    return f"active until {until.isoformat()[:19]}" if until and now < until else "none"


gate("1 state file", read_state)
gate("2 activation record", lambda: m.activation_record(paths, now)[0])
gate("3 target.json", lambda: core.validate_target(m.read_json(paths.config / "target.json")) or "valid")
gate("4 free disk MB", lambda: f"{m.free_mb(paths.state)} (minimum {m.min_free_mb({})})")
gate("5 429 cooldown", cooldown)
gate("6 month approval", approval)
gate("7 state directory writable", lambda: os.access(paths.state, os.W_OK))
"""


def _journal(unit, tail):
    return (f"sudo -n journalctl -u {unit} --no-pager -o short-iso --utc "
            f"--since={JOURNAL_SINCE} {tail}; true")


# (label, command, timeout seconds, characters kept, stdin or None). All read-only.
RETRY_DIAGNOSTICS = (
    ("시각·가동 시간",
     "date -u '+NOW %Y-%m-%dT%H:%M:%SZ'; uptime -s; "
     "timedatectl show -p NTPSynchronized -p Timezone 2>&1; true", 30, 1000, None),
    ("재시도 타이머(마지막·다음 실행)",
     "systemctl list-timers 'oci-retry*' --all --no-pager; "
     + show_command(SHOW_TIMER, RETRY_TIMER) + "; true", 30, 4000, None),
    ("재시도 타이머 journal", _journal(RETRY_TIMER, "-n 40"), 30, 6000, None),
    ("재시도 서비스 상태·종료 코드",
     f"sudo -n systemctl status {RETRY_UNIT} --no-pager --full -n 0; "
     + show_command(SHOW_RUN, RETRY_UNIT) + "; true", 30, 4000, None),
    ("재시도 서비스 journal(처음 80줄)", _journal(RETRY_UNIT, "| head -n 80"), 60, 16000, None),
    # No --since here: this one must still answer if the relative time were ever refused.
    ("재시도 서비스 journal(마지막 240줄)",
     f"sudo -n journalctl -u {RETRY_UNIT} --no-pager -o short-iso --utc -n 240; true",
     60, 40000, None),
    ("실행 횟수·결과 집계(journal)",
     f"J=$(sudo -n journalctl -u {RETRY_UNIT} --no-pager -o cat --since={JOURNAL_SINCE}); "
     "count() { printf '%s\\n' \"$J\" | grep -c -- \"$1\"; }; "
     "echo \"STARTS=$(count '^Starting ')\"; echo \"FINISHED=$(count '^Finished ')\"; "
     "echo \"FAILED=$(count 'Failed with result')\"; "
     "echo \"CONDITION_SKIPPED=$(count 'unmet condition')\"; "
     "echo \"TIMEOUT=$(count 'timed out')\"; "
     "printf '%s\\n' \"$J\" | grep -o 'result=[A-Z_0-9]*' | sort | uniq -c; true", 60, 4000, None),
    ("기록 파일의 소유권·권한과 활성화·승인 기록 내용",
     "sudo -n stat -c '%a %U:%G %s bytes · %y · %n' /etc/oci-retry /etc/oci-retry/env "
     + " ".join(RECORD_FILES) + " /etc/oci-retry/telegram-verified.json /var/lib/oci-retry "
     "/run/oci-retry 2>&1; "
     "echo '--- activation.json'; sudo -n cat /etc/oci-retry/activation.json 2>&1; echo; "
     "echo '--- approval.json'; sudo -n cat /etc/oci-retry/approval.json 2>&1; true", 30, 6000, None),
    ("서비스 계정의 파일 접근",
     "id oci-retry; sudo -n runuser -u oci-retry -- sh -c '"
     + "for f in " + " ".join(RECORD_FILES) + "; do "
     + "if [ -r \"$f\" ]; then echo \"READABLE $f\"; else echo \"NOT_READABLE $f\"; fi; done; "
     + "for d in /var/lib/oci-retry /run/oci-retry; do "
     + "if [ -w \"$d\" ]; then echo \"WRITABLE $d\"; else echo \"NOT_WRITABLE $d\"; fi; done; "
     + "if [ -r /etc/oci-retry/env ]; then echo \"READABLE /etc/oci-retry/env(unexpected)\"; "
     + "else echo \"ROOT_ONLY /etc/oci-retry/env(expected)\"; fi'; true", 30, 4000, None),
    ("서비스 계정이 보는 제출 전 조건(실행기와 같은 순서, 읽기만)",
     f"sudo -n runuser -u oci-retry -- {PY} -I -B -; echo GATE_PROBE_EXIT=$?", 90, 4000,
     GATE_PROBE.encode()),
    ("상태 파일·실행 흔적·알림 기록",
     "sudo -n cat /var/lib/oci-retry/state.json 2>&1; echo; "
     "sudo -n ls -la --time-style=long-iso /var/lib/oci-retry /run/oci-retry 2>&1; "
     "for f in tick.json alerts.json heartbeat.json; do echo \"--- $f\"; "
     "sudo -n cat /run/oci-retry/$f 2>&1; echo; done; true", 30, 8000, None),
    ("파일 잠금·실행 중 프로세스",
     "sudo -n lslocks --notruncate 2>&1 | grep -E 'COMMAND|oci-retry|micro_retry|python' "
     "|| echo 'LOCKS=none'; pgrep -a -u oci-retry || echo 'PROCESSES=none'; true", 30, 4000, None),
    ("재시도 서비스의 적용된 unit 설정",
     f"sudo -n systemctl cat {RETRY_UNIT} {RETRY_TIMER} --no-pager; true", 30, 8000, None),
    ("재시도 서비스의 systemd 보안 격리", show_command(SHOW_SANDBOX, RETRY_UNIT), 30, 4000, None),
    ("커널의 접근 거부 기록",
     f"sudo -n journalctl -k --no-pager -o short-iso --utc --since={JOURNAL_SINCE} "
     "-g 'apparmor|seccomp|denied|audit' -n 30 2>/dev/null || echo '거부 기록 없음'", 30, 6000, None),
    ("커널 OOM 기록",
     "sudo -n journalctl -k --no-pager -o short-iso --utc "
     "-g 'out of memory|oom-kill|oom_reaper|killed process' -n 20 2>/dev/null "
     "|| echo 'OOM 기록 없음'", 30, 4000, None),
    ("메모리", "free -m; true", 30, 1000, None),
    ("환경 파일의 변수 이름(값은 읽지 않음)",
     "sudo -n awk -F= '/^[A-Za-z_][A-Za-z0-9_]*=/ {print $1 \"=\" ($2 == \"\" ? \"<empty>\" : \"<set>\")}' "
     "/etc/oci-retry/env; echo \"STACK_ID_SHAPE_OK=$(sudo -n grep -cE "
     "'^OCI_STACK_ID=\"?ocid1\\.ormstack\\.' /etc/oci-retry/env)\"; true", 30, 2000, None),
    ("직전 읽기 전용 check의 로그(인증·비용·무료 한도 검사 결과)",
     f"sudo -n journalctl -u {CHECK_UNIT} --no-pager -o short-iso --utc -n 60; true", 30, 12000, None),
    ("생존 알림 서비스 로그",
     "sudo -n journalctl -u oci-retry-heartbeat.service --no-pager -o short-iso --utc -n 20; true",
     30, 6000, None),
    ("oci-retryctl status(읽기 전용)", "sudo -n oci-retryctl status; true", 60, 4000, None),
)


def code_matches(output, digests):
    """[(repository file, True/False/None)] from the sha256sum output of CODE_COMMAND:
    None when the installed file was not listed."""
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
    seen = dict(reversed(line.split(None, 1)) for line in text.splitlines()
                if re.fullmatch(r"[0-9a-f]{64}\s+\S+", line.strip()))
    return [(name, None if path not in seen else seen[path] == digests.get(name))
            for path, name in SERVER_CODE]


def parse_show(output):

    """key=value lines of `systemctl show` as a dict."""
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


# ---------------------------------------------------------------------- classification

# kind -> (retryable, what it means)
KINDS = {
    "PASS": (False, "통과"),
    "IAM_PROPAGATION": (True, "IAM 전파 지연으로 볼 수 있는 권한 거부(HTTP 403/404)"),
    "NETWORK": (True, "일시적인 네트워크·OCI 서버 오류"),
    "EXEC_PATH": (False, "실행 경로 오류"),
    "FILE_PERMISSION": (False, "파일·권한 오류"),
    "PYTHON_INIT": (False, "Python 초기화 오류"),
    "SERVICE_FAILURE": (False, "systemd 서비스 실행 오류"),
    "OUT_OF_MEMORY": (False, "메모리 부족"),
    "CHECK_FAILED": (False, "점검 항목 실패(재시도로 나아지지 않음)"),
    "UNKNOWN": (False, "원인 불명"),
}
MAX_CHECK_RUNS = 3
# Seconds to wait before run 2 and run 3. IAM changes take minutes to reach every service.
RETRY_WAITS = {"IAM_PROPAGATION": (90, 180), "NETWORK": (30, 60)}

IAM_MARKS = ("PERMISSION(HTTP", "PERMISSION_ERROR")
NETWORK_MARKS = ("NETWORK_TIMEOUT", "NETWORK_ERROR", "OCI_SERVER(", "RATE_LIMIT(")
PYTHON_MARKS = ("Traceback (most recent call last)", "ModuleNotFoundError", "ImportError",
                "SyntaxError", "UNKNOWN_ERROR", "No module named")
FILE_MARKS = ("PermissionError", "Permission denied", "FileNotFoundError",
              "No such file or directory", "CONFIG_INVALID", "STATE_MISSING", "STATE_UNREADABLE",
              "STATE_CORRUPT", "설치되지 않았습니다", "Failed to load environment files")
SERVICE_RESULTS = {"timeout", "signal", "core-dump", "watchdog", "start-limit-hit", "resources",
                   "protocol", "exec-condition"}


def failed_items(text):
    return [line for line in text.splitlines() if line.startswith("- 실패 · ")]


def item_kind(line):
    if any(mark in line for mark in NETWORK_MARKS):
        return "NETWORK"
    if any(mark in line for mark in IAM_MARKS):
        return "IAM_PROPAGATION"
    if "OUT_OF_MEMORY" in line or "메모리 부족" in line:
        return "OUT_OF_MEMORY"
    if any(mark in line for mark in FILE_MARKS):
        return "FILE_PERMISSION"
    return "CHECK_FAILED"


def classify_check(code, output, unit=None):
    """Kind of one check attempt from its exit code, its output and the unit's last result.

    Retried: only an attempt whose every failed item is an IAM-propagation or network item.
    Anything about how the program is started or what it can read stops at once, and so does
    whatever cannot be explained."""
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
    unit = unit or {}
    if code == 0 and "CHECK_PASSED" in text:
        return "PASS"
    if code == 255:
        return "NETWORK"  # SSH itself failed between the runner and the Micro
    status, result = unit.get("ExecMainStatus", ""), unit.get("Result", "")
    if "CHECK_FAILED" in text:
        kinds = {item_kind(line) for line in failed_items(text)} or {"CHECK_FAILED"}
        for stop in ("OUT_OF_MEMORY", "FILE_PERMISSION", "CHECK_FAILED"):
            if stop in kinds:
                return stop
        return "IAM_PROPAGATION" if "IAM_PROPAGATION" in kinds else "NETWORK"
    if result == "oom-kill" or "oom-kill" in text:
        return "OUT_OF_MEMORY"
    if status == "203" or "command not found" in text:
        return "EXEC_PATH"
    if status.isdigit() and 200 <= int(status) <= 243:
        return "SERVICE_FAILURE"  # systemd could not set the service up (namespace, user, …)
    if result in SERVICE_RESULTS:
        return "SERVICE_FAILURE"
    if any(mark in text for mark in FILE_MARKS):
        return "FILE_PERMISSION"
    if any(mark in text for mark in PYTHON_MARKS):
        return "PYTHON_INIT"
    if "Job for " in text and " failed" in text and result not in ("", "success"):
        return "SERVICE_FAILURE"
    return "UNKNOWN"


# ---------------------------------------------------------------------- activation gates

GATE_NAMES = ("plan hash and Micro", "check PASS", "security PASS", "status PASS",
              "activation state DISABLED", "GitHub retry off",
              "no Resource Manager job in progress", "no A1 instance", "month approval valid",
              "no HALT or pending request", "not activated yet", "OCI cost and free limits",
              "Telegram receipt verified", "one-time key expiry", "env file root-only",
              "port 111 closed or NFS in use")


def check_gates(text, month):
    """Activation conditions read from a passing check's own result lines:
    (name, ok, the lines that were required)."""
    lines = {line.strip() for line in str(text).splitlines()}

    def gate(name, *needed):
        return name, all(line in lines for line in needed), " / ".join(
            line.removeprefix("- ") + ("" if line in lines else "(없음)") for line in needed)
    return [
        gate("진행 중 Resource Manager Job 0건", "- 정보 · 진행 중 Stack Job · 0건"),
        gate("기존 A1·같은 이름 인스턴스 없음", "- 정보 · A1 인스턴스 존재 · 아니오",
             "- 정보 · 같은 이름 인스턴스 · 0개"),
        gate(f"{month} 운영 승인 유효", f"- 정보 · 승인 · {month} · 등록",
             "- 통과 · 이번 달 승인 기준 OCI 무료 한도"),
        gate("HALT·대기 요청 없음", "- 정보 · 상태 · HALT · 없음", "- 정보 · 상태 · 대기 요청 · 없음"),
        gate("아직 활성화되지 않음", "- 정보 · 활성화 기록 · 없음"),
    ]
