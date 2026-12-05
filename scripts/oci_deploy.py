"""AMD Micro deployment: read-only dry-run (Step A) and the guarded deployment steps (Step B).

dry-run   Runs every pre-check with the read-only guard (GET/HEAD and the usage query only),
          derives the exact requests Step B would send, and prints them with OCIDs masked
          together with a plan hash. Any unclear or paid outcome stops with a reason.
apply     Step B for a tenancy without our Micro. Refused unless plan_sha256 equals the plan hash
          recomputed in the same run. Writes pass only through an allowlist that checks each
          request body against the approved plan: one LaunchInstance, the custom SSH-key
          metadata update, bounded console captures (each deleted after reading), one dynamic
          group and one policy.
resume    Step B continued on the existing Micro. The plan names that instance; LaunchInstance
          is not in the allowlist at all. Adds at most one SOFTRESET of the same Micro, only when
          the console shows cloud-init blocked without host keys.
verify    On an installed Micro whose IAM exists: updates the program and runs the read-only
          check, security and status. No reboot, no IAM write, no configuration change. The
          dry-run for it is requested with plan=verify.
telegram-test  verify, then the Telegram settings go to the Micro over SSH stdin and one test
          message with a one-time code is sent (dry-run with plan=telegram-test).
activate  verify, then every activation gate (including the code from the test message, given
          as telegram_code in the request), then `oci-retryctl enable`. Starts no Plan or Apply
          itself; undone with `oci-retryctl disable` when the result cannot be confirmed
          (dry-run with plan=activate).
approve   verify without a program update, then one month's usage approval is recorded
          (dry-run with plan=approve and approve_month=YYYY-MM; this or the next UTC month).
deactivate  Emergency stop of the retry timer on the Micro. Needs only the Micro: no check,
          Telegram or approval can block it. Jobs OCI already accepted are not cancelled.
update    Program update on a Micro whose retry may be ACTIVE. The retry must be idle and no
          Stack job in progress; install.sh holds the run lock, so a run starting meanwhile
          skips itself. Approval and activation records and the timer must come through
          unchanged. If anything cannot be confirmed the previous release is restored under the
          same lock, or else the retry is stopped (dry-run with plan=update).
clear-halt  Releases the halt on the Micro, only when its reason is PERMISSION_ERROR, the retry
          is idle and no Stack job is in progress. Approval, target and activation records, the
          timer and the pending record are left as they are; nothing is run or submitted.
release-pending  One use per approval. Removes the pending record of an Apply request that
          OCI never accepted, and nothing else. Only on a DISABLED Micro, only when the record
          is an APPLY without a job id, and only after OCI itself shows no job of that name,
          no job in progress and no A1 instance (dry-run with plan=release-pending).
fix-policy  One use per approval. In the policy oci-retry-micro, replaces the `manage orm-jobs`
          statements with the planned one(s) (dry-run with plan=fix-policy). Refused unless
          every other statement already equals the plan; the registered statements are put
          back when the result cannot be confirmed. Each use needs its own approval.
diagnose  Read-only diagnosis of the scheduled retry runs on the Micro: timer, service results,
          journal, records and their permissions. No program update, no unit is started, no
          setting or state changes; the one-time key is the only thing added and removed.
inspect   Read-only state of the Micro's console history and boot.
revoke-key  Removes the one-time key from the Micro's metadata after a run that was killed
          before its cleanup. That metadata update is the only write.
console-cleanup  Deletes Step B-2's own console histories (ownership proven) and reads the
          console once (that capture is deleted too).

Existing VCNs, subnets and the Stack are only read. The Micro is placed in the subnet recorded
in the Stack's Terraform state.
"""

import base64
import copy
import difflib
import hashlib
import json
import math
import os
import re
import signal
import sys
import time
import unicodedata
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import oci_retry as core  # noqa: E402
from cost_guard import oci_headroom  # noqa: E402
from deploy_remote import (OneTimeKey, Remote, RemoteError, bundle,  # noqa: E402
                           parse_host_keys, parse_sha256sum)
import console_history as ch  # noqa: E402
import deploy_diagnose as dx  # noqa: E402
from oci_probe import (ReadOnlyViolation, guard_active, install_guard, mask,  # noqa: E402
                       pages)

ROOT = Path(__file__).resolve().parents[1]
MICRO_NAME = "oci-retry-micro"
MICRO_SHAPE = "VM.Standard.E2.1.Micro"
MICRO_BOOT_GB = 50
MICRO_VPUS = 10
ARM_BOOT_GB = 100
FREE_STORAGE_GB = 200
TAGS = {"managed-by": "oci-auto-retry", "oci-retry-role": "micro"}
DG_NAME = "oci-retry-micro"
POLICY_NAME = "oci-retry-micro"
KEY_METADATA = "oci-retry-ssh-keys"
IMAGE_RE = re.compile(r"Canonical-Ubuntu-24\.04-Minimal-\d{4}\.\d{2}\.\d{2}-\d+")
DG_SCHEMA = "urn:ietf:params:scim:schemas:oracle:idcs:DynamicResourceGroup"
ONE_TIME_KEY = "<ONE_TIME_PUBLIC_KEY>"
MICRO_ID = "<MICRO_INSTANCE_OCID>"
USER_DATA_LIMIT = 32000
# The month whose Always Free usage review the operator approved (2026-11-26). Step B records
# it with values measured in the same run; other months need their own approval.
APPROVED_USAGE_MONTH = "2026-11"
STALE_KEY_PREFIX = "oci-retry-onetime-"
# The one-time key's absolute lifetime. It must outlast the 90 minute job limit; the server's
# keysync refuses anything further away than its own MAX_TTL (4 hours).
KEY_TTL_S = 100 * 60
KEYSYNC_FILE = "deploy/oci-retry-keysync"
KEYSYNC_PATH = "/usr/local/sbin/oci-retry-keysync"


def key_expiry(now):
    return (now + timedelta(seconds=KEY_TTL_S)).replace(microsecond=0)


def key_comment(run_id, now):
    """Comment carrying the absolute UTC expiry that the server's keysync enforces."""
    run = re.sub(r"[^A-Za-z0-9_]", "", str(run_id))[:24] or "local"
    return f"{STALE_KEY_PREFIX}{run}-until-{key_expiry(now).strftime('%Y%m%dT%H%M%SZ')}"
# Console captures per run, waits in seconds before each. Every capture is deleted after it is
# read, so at most one of ours is stored at a time (OCI keeps at most 10 per instance).
LAUNCH_CONSOLE = {"name": "oci-retry-hostkeys", "first_after_launch_s": 600,
                  "waits_s": [0, 240, 240, 300, 300, 300, 300, 300], "max_stored_before": 8,
                  "delete_after_read": True}
# After a SOFTRESET OCI waits up to 15 minutes for the OS before it power-cycles. The waits
# after the first capture add up to 21 minutes on top of the 3 minute post-reset pause.
RESUME_CONSOLE = {"name": "oci-retry-hostkeys", "waits_s": [0, 120, 240, 300, 300, 300],
                  "max_stored_before": 8, "delete_after_read": True}
# Step B-2 left cloud-init blocked in runcmd (oci-retry-hostkeys.service is ordered after
# cloud-final.service but was started synchronously from inside it), so the host keys are never
# printed. One soft reboot of the same Micro releases it; nothing is recreated.
# verify: the Micro is installed and its IAM exists; only the program update, the read-only
# check and the key handling run. No reboot, no IAM write, no configuration change.
VERIFY_CONSOLE = {"name": "oci-retry-hostkeys", "waits_s": [0, 300, 300],
                  "max_stored_before": 8, "delete_after_read": True}
# Plans for a Micro that is installed and has its IAM: none of them reboots, writes IAM,
# changes target/approval settings or launches anything.
#   verify         program update, check, security, status
#   telegram-test  verify, then the Telegram settings and one test message with a code
#   activate       verify, then every activation gate, then `oci-retryctl enable`
#   approve        verify (no program update), then one month's usage approval is recorded
#   deactivate     emergency stop: needs only the Micro itself, no check, Telegram or approval
#   diagnose       reads how the scheduled retry runs went; installs and changes nothing
#   clear-halt     releases a PERMISSION_ERROR halt only; records and pending are kept
#   release-pending  one use: on a DISABLED Micro, removes one Apply request OCI never accepted
#   update         verify for a Micro that may be ACTIVE: idle retry, run lock, records kept,
#                  previous release restored (or the retry stopped) when it cannot be confirmed
# `systemctl is-active` answers for a retry service that is not running.
STOPPED_SERVICE = ("inactive", "failed")
CHECK_ONLY_MODES = ("verify", "telegram-test", "activate", "approve", "update")
# Plans that need only the Micro itself: their pre-check reads nothing else, so cost, jobs in
# progress or the Stack's state can neither block them nor be touched by them.
RELEASE_PENDING = "release-pending"
MICRO_ONLY_MODES = ("deactivate", "diagnose", "clear-halt", RELEASE_PENDING)
# The only halt this tool releases: OCI refused a request for lack of permission, and the
# policy has since been corrected by hand. Any other halt needs a person to look at it.
CLEARABLE_HALT = "PERMISSION_ERROR"
NO_IAM_MODES = CHECK_ONLY_MODES + MICRO_ONLY_MODES
EXISTING_MODES = ("resume",) + NO_IAM_MODES
PLAN_KINDS = NO_IAM_MODES
VALID_STATES = ("DISABLED", "PENDING_ACTIVATION", "ACTIVE", "HALTED")
MONTH_RE = re.compile(r"20\d\d-(0[1-9]|1[0-2])")


def approvable_months(now):
    """This UTC month and the next one. Nothing else can be approved."""
    following = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    return now.strftime("%Y-%m"), following.strftime("%Y-%m")


def month_headroom(month, cpu, gb, storage_gb, now):
    """The runner's own free-limit rule for `month`, with the server's exact formula."""
    current, _ = approvable_months(now)
    moment = now if month == current else (now.replace(day=1) + timedelta(days=32)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    record = {"month": month, "oci_free_reviewed": True, "oci_ocpu_hours": cpu, "oci_gb_hours": gb}
    return oci_headroom(record, False, storage_gb, moment)
TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,64}")
CHAT_RE = re.compile(r"-?\d{5,16}")
# The retry timer fires every RETRY_INTERVAL_MIN minutes from :00 UTC (plus up to 60 s): :00,
# :20 and :40. Activation never enables it closer than this to a boundary, so the first run
# starts well after this run has finished.
RETRY_INTERVAL_MIN = 20
BOUNDARY_GUARD_S = 180
# deactivate: how long a run already in progress may finish on its own before it is stopped.
DEACTIVATE_WAIT_S = 14 * 60
DEACTIVATE_POLL_S = 20
BOUNDARY_SETTLE_S = 75


def boundary_wait(now):
    """Seconds to wait before enabling the timer so that no run starts during activation."""
    into = (now.minute % RETRY_INTERVAL_MIN) * 60 + now.second
    left = RETRY_INTERVAL_MIN * 60 - into
    return left + BOUNDARY_SETTLE_S if left < BOUNDARY_GUARD_S else 0


RUN_LOCK = "/var/lib/oci-retry/lock"
PREFIX = "/opt/oci-retry"
# Records an update must leave byte for byte as they were.
KEPT_RECORDS = ("/etc/oci-retry/activation.json", "/etc/oci-retry/approval.json",
                "/etc/oci-retry/target.json")
RESUME_RECOVER = {"action": "SOFTRESET", "max": 1, "after_reboot_wait_s": 150,
                  "only_if": "no host-key block, cloud-init final started and not finished, "
                             "instance older than 20 minutes"}
UNIT_FILES = ("deploy/oci-retry.service", "deploy/oci-retry.timer", "deploy/oci-retry-check.service",
              "deploy/oci-retry-heartbeat.service", "deploy/oci-retry-heartbeat.timer")
REMOTE_SRC = "oci-retry-src"
# install.sh ships exactly these files; the release id below matches its content hash.
APP_FILES = ("scripts/oci_retry.py", "scripts/cost_guard.py", "scripts/local_state.py",
             "scripts/micro_retry.py", "requirements.txt", "deploy/README.md",
             "deploy/oci-retryctl")


class Stop(Exception):
    """A pre-check failed or was unclear; nothing may be created."""

    def __init__(self, reason, details=()):
        super().__init__(reason)
        self.details = list(details)


def error_detail(error):
    """HTTP status and OCI error code, or the exception type. Never the message."""
    status, code = getattr(error, "status", None), getattr(error, "code", None)
    if status is not None or code is not None:
        return f"HTTP {status} {code}"
    return type(error).__name__


IP_RE = re.compile(r"\b(\d+\.\d+)\.\d+\.\d+\b")


def error_message(error):
    """OCI's own error message with OCIDs and IP addresses masked (no request data)."""
    text = str(getattr(error, "message", "") or "")
    return IP_RE.sub(r"\1.x.x", masked(text))[:300]


def plan_diagnosis(plan, target):
    """Which validate_plan conditions hold, as numbers, key names and types only."""
    rows = []

    def check(label, ok, detail=""):
        rows.append((label, bool(ok), detail))

    check("format_version 1.x", str(plan.get("format_version", "")).split(".")[0] == "1",
          str(plan.get("format_version")))
    check("errored=false, complete=true", plan.get("errored", False) is False
          and plan.get("complete", True) is True)
    for key in ("resource_drift", "deferred_changes", "action_invocations"):
        check(f"{key} 없음", not plan.get(key), f"{len(plan.get(key) or [])}건")
    changes = [(rc.get("type"), rc.get("mode"), rc.get("change", {}).get("actions"))
               for rc in plan.get("resource_changes", [])]
    others = [f"{kind}:{'/'.join(actions or [])}" for kind, mode, actions in changes
              if actions not in (["no-op"], ["create"]) and not (actions == ["read"] and mode == "data")]
    check("생성 외 변경 없음", not others, ", ".join(others) or "없음")
    check("이동·가져오기 없음", not any(rc.get("previous_address") or rc.get("change", {}).get("importing")
                                for rc in plan.get("resource_changes", [])))
    creates = [rc for rc in plan.get("resource_changes", [])
               if rc.get("change", {}).get("actions") == ["create"]]
    check("생성 1건", len(creates) == 1, ", ".join(rc.get("type", "?") for rc in creates))
    if creates:
        rc = creates[0]
        check("공급자 oracle/oci(또는 레거시 hashicorp/oci)",
              rc.get("provider_name") in core.OCI_PROVIDERS, str(rc.get("provider_name")))
        after = rc.get("change", {}).get("after") or {}
        check("shape A1.Flex", after.get("shape") == core.SHAPE, str(after.get("shape")))
        shape = (after.get("shape_config") or [{}])[0]
        check("2 OCPU", shape.get("ocpus") == 2, str(shape.get("ocpus")))
        check("12 GB", shape.get("memory_in_gbs") == 12, str(shape.get("memory_in_gbs")))
        source = (after.get("source_details") or [{}])[0]
        check("source_type image", source.get("source_type") == "image", str(source.get("source_type")))
        check("부트 100 GB", source.get("boot_volume_size_in_gbs") in (100, "100"),
              str(source.get("boot_volume_size_in_gbs")))
        check("부트 VPU 0/10/미지정", source.get("boot_volume_vpus_per_gb") in (None, 0, 10, "0", "10"),
              str(source.get("boot_volume_vpus_per_gb")))
        check("KMS 키 없음", not source.get("kms_key_id"))
        vnic = (after.get("create_vnic_details") or [{}])[0]
        check("공인 IP 할당", vnic.get("assign_public_ip") in (True, "true"), str(vnic.get("assign_public_ip")))
        check("VLAN 없음", not vnic.get("vlan_id"))
        metadata = after.get("metadata") or {}
        check("metadata 키는 ssh_authorized_keys만", set(metadata) == {"ssh_authorized_keys"},
              ", ".join(sorted(metadata)) or "없음")
        check("extended_metadata 없음", not after.get("extended_metadata"))
        paid = [f for f in ("capacity_reservation_id", "dedicated_vm_host_id", "compute_cluster_id",
                            "instance_configuration_id", "launch_volume_attachments",
                            "licensing_configs", "cluster_placement_group_id",
                            "ipv6_address_ipv6_subnet_cidr_pair_details") if after.get(f)]
        check("유료·배치 옵션 없음", not paid, ", ".join(paid) or "없음")
        unknown = rc.get("change", {}).get("after_unknown") or {}
        flagged = sorted(k for k, v in unknown.items() if v is True)
        nested = sorted(k for k, v in unknown.items() if isinstance(v, list) and v
                        and isinstance(v[0], dict) and any(v[0].values()))
        check("검사 대상 필드가 미정(unknown) 아님", True,
              f"미정 필드 {', '.join(flagged) or '없음'} · 미정 하위 {', '.join(nested) or '없음'}")
        # The exact after_unknown conditions validate_plan applies.
        expressions = core.config_expressions(plan, rc.get("address"))
        guarded = any(unknown.get(f) for f in core.COMPUTED_FIELDS) or any(
            unknown.get(block) for block, _, _ in core.KNOWN_NESTED)
        if guarded:
            check("미정 필드 판단용 Plan configuration 있음", expressions is not None)
        for field in core.KNOWN_FIELDS:
            if unknown.get(field):
                check(f"{field} 값 확정", False, "미정")
        computed = [f for f in core.COMPUTED_FIELDS if unknown.get(f)]
        set_unknown = [f for f in computed if not core.unset_in_config(expressions, f)]
        check("계산 필드는 설정하지 않은 경우만 미정", not set_unknown,
              f"미정 {len(computed)}개 중 설정됨: {', '.join(set_unknown) or '없음'}")
        for block, known, computed_nested in core.KNOWN_NESTED:
            values = unknown.get(block)
            if not values:
                continue
            shaped = isinstance(values, list) and len(values) == 1 and isinstance(values[0], dict)
            known_hits = sorted(f for f in known if shaped and values[0].get(f))
            set_hits = sorted(f for f in computed_nested if shaped and values[0].get(f)
                              and not core.unset_in_config(expressions, f, block))
            check(f"{block} 미정 조건", shaped and not known_hits and not set_hits,
                  "형식 오류" if not shaped else
                  f"필수 미정: {', '.join(known_hits) or '없음'} · 설정된 계산 필드 미정: "
                  f"{', '.join(set_hits) or '없음'}")
    prior = list(core.rows(((plan.get("prior_state") or {}).get("values") or {}).get("root_module") or {}))
    kinds = {row.get("type") for row in prior if row.get("mode") == "managed"}
    missing = sorted(core.NETWORK_TYPES - kinds)
    check("이전 상태에 기존 네트워크 4종", not missing, f"없음: {', '.join(missing)}" if missing else "")
    check("이전 상태에 인스턴스 없음", "oci_core_instance" not in kinds)
    subnets = {row.get("values", {}).get("id") for row in prior if row.get("type") == "oci_core_subnet"}
    check("VNIC Subnet이 이전 상태의 Subnet", target.get("subnet") in subnets)
    for key, pattern in (("image", r"ocid1\.image\.oc1\.ap-osaka-1\..+"),
                         ("subnet", r"ocid1\.subnet\.oc1\.ap-osaka-1\..+"),
                         ("name", r"[\w .-]{1,128}")):
        check(f"target.{key} 형식", re.fullmatch(pattern, str(target.get(key, ""))) is not None)
    return rows


def policy_statements(stack_id):
    dg = f"Allow dynamic-group {DG_NAME} to"
    return [
        f"{dg} inspect tenancies in tenancy",
        f"{dg} inspect compartments in tenancy",
        f"{dg} read instance-family in tenancy",
        f"{dg} read volume-family in tenancy",
        f"{dg} read virtual-network-family in tenancy",
        f"{dg} read orm-jobs in tenancy",
        f"{dg} use orm-stacks in tenancy",
        # Exactly the form of the one complete example in the Resource Manager security
        # guide. Every form with target.stack.id (nested, and one flat `all {}` per operation
        # with the correct OCID) was refused by OCI for CreateJob with 404. The stack is
        # therefore bound by the program (OCI.prepare compares the request body), not by IAM.
        f"{dg} manage orm-jobs in tenancy where any {{target.job.operation = 'PLAN', "
        "target.job.operation = 'APPLY'}",
        f"{dg} manage instances in tenancy where any {{request.permission = 'INSTANCE_CREATE', "
        "request.permission = 'INSTANCE_READ', request.permission = 'INSTANCE_INSPECT'}",
        f"{dg} use vnics in tenancy where any {{request.permission = 'VNIC_CREATE', "
        "request.permission = 'VNIC_ATTACH', request.permission = 'VNIC_READ'}",
        f"{dg} use subnets in tenancy where any {{request.permission = 'SUBNET_ATTACH', "
        "request.permission = 'SUBNET_READ'}",
    ]


def tenancy_stacks(d):
    """Every Resource Manager stack that is not deleted, in the tenancy and all compartments."""
    compartments = [d.tenancy] + [c.id for c in pages(
        d.identity.list_compartments, d.tenancy, compartment_id_in_subtree=True,
        access_level="ANY") if c.lifecycle_state != "DELETED"]
    found = []
    for compartment in compartments:
        found += [x for x in pages(d.rm.list_stacks, compartment_id=compartment)
                  if x.lifecycle_state != "DELETED"]
    return found


def policy_diff(registered, stack_id):
    """(missing, extra) against the plan. The order of statements has no meaning in IAM, and
    spacing is compared exactly: a statement typed differently is reported, not guessed at."""
    planned = policy_statements(stack_id)
    registered = [str(item) for item in registered or []]
    return ([item for item in planned if item not in registered],
            [item for item in registered if item not in planned])


OCID_IN_TEXT = re.compile(r"ocid1\.[A-Za-z0-9_.-]+")


def char_kind(char):
    """A character named so that look-alikes can be told apart in a log."""
    if char == " ":
        return "일반 공백(U+0020)"
    try:
        name = unicodedata.name(char)
    except ValueError:
        name = "이름 없는 제어 문자"
    shown = repr(char) if char.isprintable() and not char.isspace() else "보이지 않는 글자"
    return f"{shown} · U+{ord(char):04X} {name}"


def meaning_of(statement):
    """The statement with runs of any whitespace made one plain space and the ends trimmed."""
    return re.sub(r"\s+", " ", str(statement)).strip()


def statement_difference(planned, registered):
    """Where two statements part, described without printing an OCID: the position, whether
    it lies inside the OCID, what the characters are, and the OCIDs' lengths and digests."""
    planned, registered = str(planned), str(registered)
    lines = []
    strict = planned == registered
    same_meaning = meaning_of(planned) == meaning_of(registered)
    lines.append(f"엄격 비교(글자 단위) · {'일치' if strict else '불일치'} · 길이 계획 {len(planned)}자 / "
                 f"등록 {len(registered)}자")
    lines.append("의미 비교(연속 공백·줄 끝 공백 정리 후) · " + (
        "일치" if same_meaning else "불일치"))
    ends = [name for name, text in (("앞", registered[:1]), ("끝", registered[-1:])) if text.isspace()]
    lines.append("등록된 문장의 줄 앞·끝 공백 · " + (" · ".join(ends) + "에 있음" if ends else "없음"))
    odd = sorted({char for char in registered if (char.isspace() and char != " ") or ord(char) > 126})
    lines.append("등록된 문장의 특수 글자 · " + (", ".join(char_kind(c) for c in odd) or "없음"))
    ids = [OCID_IN_TEXT.search(text) for text in (planned, registered)]
    if all(ids):
        a, b = ids[0].group(0), ids[1].group(0)
        digest = [hashlib.sha256(x.encode()).hexdigest()[:8] for x in (a, b)]
        lines.append(f"OCID · 길이 계획 {len(a)}자 / 등록 {len(b)}자 · 해시 앞자리 계획 {digest[0]} / "
                     f"등록 {digest[1]} · {'같은 값' if a == b else '다른 값'}"
                     + ("" if a == b or a.lower() != b.lower() else " · 대소문자만 다름"))
    else:
        lines.append("OCID · " + " / ".join(
            f"{name} {'있음' if found else '없음'}" for name, found in zip(("계획", "등록"), ids)))
    if not strict:
        at = next((i for i, (x, y) in enumerate(zip(planned, registered)) if x != y),
                  min(len(planned), len(registered)))
        inside = bool(ids[1] and ids[1].start() <= at < ids[1].end()) or \
            bool(ids[0] and ids[0].start() <= at < ids[0].end())
        if inside:
            offset = at - (ids[1].start() if ids[1] else ids[0].start())
            lines.append(f"처음 달라지는 위치 · {at + 1}번째 글자 · OCID 안(OCID의 {offset + 1}번째 글자) · "
                         "글자는 표시하지 않음")
        else:
            before = planned[max(0, at - 18):at]
            want = char_kind(planned[at]) if at < len(planned) else "문장 끝"
            have = char_kind(registered[at]) if at < len(registered) else "문장 끝"
            lines.append(f"처음 달라지는 위치 · {at + 1}번째 글자 · OCID 밖 · 앞부분 \"…{masked(before)}\" 다음 · "
                         f"계획 {want} / 등록 {have}")
    return strict, same_meaning, lines


def closest(statement, candidates):
    return max(candidates, key=lambda other: difflib.SequenceMatcher(
        None, meaning_of(statement), meaning_of(other)).ratio(), default=None)


# Files sent to the Micro and run by install.sh.
INSTALL_FILES = APP_FILES + UNIT_FILES + ("deploy/install.sh", "deploy/env.example")
# Everything that decides what Step B does: shipped code and configuration, the deployment code
# itself, cloud-init and the workflow. Their digests are part of the approved plan hash.
CODE_FILES = INSTALL_FILES + ("deploy/cloud-init.yaml", KEYSYNC_FILE, "scripts/oci_deploy.py",
                              "scripts/console_history.py", "scripts/deploy_diagnose.py",
                              "scripts/deploy_remote.py", "scripts/oci_probe.py",
                              ".github/workflows/oci-deploy.yml")


def code_digests():
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in sorted(set(CODE_FILES))}


def read_request(path):
    """key=value lines; anything else is ignored. Missing mode means dry-run."""
    values = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        match = re.fullmatch(r"\s*([a-z][a-z0-9_]*)\s*=\s*(\S*)\s*", line)
        if match:
            values[match.group(1)] = match.group(2)
    values.setdefault("mode", "dry-run")
    return values


def release_id():
    """Same value as install.sh: sha256 over `sha256sum` lines of the shipped files."""
    lines = "".join(f"{hashlib.sha256((ROOT / name).read_bytes()).hexdigest()}  {name}\n"
                    for name in APP_FILES)
    return hashlib.sha256(lines.encode()).hexdigest()[:12]


def user_data():
    raw = (ROOT / "deploy/cloud-init.yaml").read_bytes()
    return base64.b64encode(raw).decode()


def plan_hash(requests):
    return hashlib.sha256(json.dumps(requests, sort_keys=True).encode()).hexdigest()


def masked(value):
    if isinstance(value, dict):
        return {key: ("<base64 %d bytes, sha256 %s>" % (len(item), hashlib.sha256(
            item.encode()).hexdigest()[:16]) if key == "user_data" else masked(item))
            for key, item in value.items()}
    if isinstance(value, list):
        return [masked(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"ocid1\.[a-z0-9]+\.oc1\.[a-z0-9-]*\.[a-z0-9]+",
                      lambda match: mask(match.group(0)), value)
    return value


def state_resources(state):
    """Managed resources of a Terraform v4 state as {type: [(address, attributes)]}."""
    if state.get("version") != 4:
        raise Stop("Terraform 상태 형식(version 4)이 아닙니다")
    found = {}
    for resource in state.get("resources", []):
        if resource.get("mode") != "managed":
            continue
        address = ".".join(part for part in (resource.get("module"), resource["type"],
                                              resource["name"]) if part)
        for item in resource.get("instances", []):
            if item.get("deposed"):
                continue
            found.setdefault(resource["type"], []).append((address, item.get("attributes", {})))
    return found


def target_from_plan(plan, config_digest):
    """OCI_TARGET derived from the Stack's own saved Plan; validate_plan must then accept it."""
    creates = [rc for rc in plan.get("resource_changes", [])
               if rc.get("change", {}).get("actions") == ["create"]
               and rc.get("type") == "oci_core_instance"]
    if len(creates) != 1:
        raise Stop("저장된 Plan에 생성할 인스턴스가 정확히 1개가 아닙니다")
    after = creates[0]["change"]["after"]
    ssh = (after.get("metadata") or {}).get("ssh_authorized_keys", "")
    try:
        target = {"name": after["display_name"], "address": creates[0]["address"],
                  "compartment": after["compartment_id"], "ad": after["availability_domain"],
                  "subnet": after["create_vnic_details"][0]["subnet_id"],
                  "image": after["source_details"][0]["source_id"],
                  "config_sha256": config_digest,
                  "ssh_sha256": hashlib.sha256(ssh.strip().encode()).hexdigest()}
    except (KeyError, IndexError, TypeError):
        raise Stop("저장된 Plan에서 대상 값을 읽을 수 없습니다") from None
    if not ssh.strip():
        raise Stop("저장된 Plan에 SSH 공개 키가 없습니다")
    try:
        core.validate_target(target)
        core.validate_plan(plan, target)
    except (core.Halt, KeyError, TypeError, ValueError, AttributeError):
        failed = [f"Plan 진단 · {label} · {'통과' if ok else '실패'}{' · ' + detail if detail else ''}"
                  for label, ok, detail in plan_diagnosis(plan, target)]
        raise Stop("ARM 목표가 2 OCPU / 12 GB / 100 GB 검증을 통과하지 못했습니다", failed) from None
    return target


class Deploy:
    out = None  # set to a callable to stream each line as it is written
    plan_kind = None  # one of PLAN_KINDS asks for that plan on the installed Micro
    approve_month = None  # YYYY-MM for the approve plan

    def __init__(self, oci, config, signer, env, now):
        self.oci, self.env, self.now = oci, env, now
        self.config, self.tenancy = config, config["tenancy"]
        self.options = {"signer": signer, "timeout": (5, 30),
                        "retry_strategy": oci.retry.NoneRetryStrategy()}
        o = self.options
        self.identity = oci.identity.IdentityClient(config, **o)
        self.compute = oci.core.ComputeClient(config, **o)
        self.storage = oci.core.BlockstorageClient(config, **o)
        self.network = oci.core.VirtualNetworkClient(config, **o)
        self.limits = oci.limits.LimitsClient(config, **o)
        self.rm = oci.resource_manager.ResourceManagerClient(config, **o)
        self.usage = oci.usage_api.UsageapiClient(config, **o)
        self.orgs = oci.tenant_manager_control_plane.SubscriptionClient(config, **o)
        self.osp = oci.osp_gateway.SubscriptionServiceClient(config, **o)
        self.invoices = oci.osp_gateway.InvoiceServiceClient(config, **o)
        self.stack_id = env.get("OCI_STACK_ID", "")
        self.lines, self.stops, self.facts = [], [], {}

    # ------------------------------------------------------------------ report helpers

    def emit(self, line):
        """Record a report line; when streaming, also print it at once with a UTC time."""
        self.lines.append(line)
        if self.out is not None:
            stamp = core.utcnow().strftime("%H:%M:%S")
            self.out(f"[{stamp}] {line.strip()}" if line.strip() else "")

    def section(self, title):
        self.emit(f"\n### {title}")

    def row(self, name, value):
        self.emit(f"- {name} · {value}")

    def stop(self, reason):
        self.stops.append(reason)
        self.emit(f"- **중단 사유** · {reason}")

    def read(self, name, action):
        """A failed read is never treated as a pass: it stops the deployment."""
        try:
            return action()
        except ReadOnlyViolation:
            self.stop(f"{name} · READ_ONLY_GUARD")
        except Stop as error:
            self.stop(f"{name} · {error}")
            for detail in error.details:
                self.emit(f"- {detail}")
        except Exception as error:
            self.stop(f"{name} · 조회 실패 {core.api_status(error)} ({error_detail(error)})")
        return None

    # ------------------------------------------------------------------ checks

    def switch_mode(self):
        self.section("운영 전환")
        enabled = self.env.get("OCI_RETRY_ENABLED", "")
        self.row("GitHub OCI_RETRY_ENABLED", enabled or "없음")
        if enabled == "true":
            self.stop("GitHub 자동 재시도가 켜져 있습니다(동시 Apply 위험)")

    def account(self):
        """Account type from both billing views; unknown is a stop, never an assumption."""
        self.section("계정 유형·Always Free 적용")
        kinds = set()
        osp = self.read("OSP 구독", lambda: list(pages(
            self.osp.list_subscriptions, core.REGION, self.tenancy)))
        for item in osp or []:
            self.row("OSP 구독", f"plan_type {item.plan_type} · upgrade_state {item.upgrade_state} · "
                                 f"account_type {item.account_type}")
            if item.plan_type == "FREE_TIER" and item.upgrade_state in (None, "PROMO"):
                kinds.add("FREE")
            elif item.plan_type == "PAYG" or item.upgrade_state == "UPGRADED":
                kinds.add("PAYG")
        orgs = self.read("조직 구독", lambda: list(pages(
            self.orgs.list_subscriptions, compartment_id=self.tenancy)))
        active_promo = False
        details = []
        for summary in orgs or []:
            # Trial credits (promotion) and the tier are only on the subscription detail.
            item = self.read("조직 구독 상세", lambda: self.orgs.get_subscription(summary.id).data)
            if item is None:
                return
            details.append(item)
        for item in details:
            promotions = getattr(item, "promotion", None) or []
            words = f"{getattr(item, 'payment_model', '')} {getattr(item, 'subscription_tier', '')}"
            if "PAYG" in words.upper() or "PAY_AS_YOU_GO" in words.upper():
                kinds.add("PAYG")
            elif "FREE" in words.upper():
                kinds.add("FREE")
            self.row(f"조직 구독 {mask(item.id)}",
                     f"payment_model {getattr(item, 'payment_model', None)} · "
                     f"tier {getattr(item, 'subscription_tier', None)} · "
                     f"state {getattr(item, 'lifecycle_state', None)}")
            for promo in promotions:
                expired = getattr(promo, "time_expired", None)
                self.row("체험 크레딧(프로모션)", f"{promo.status} · 만료 "
                                           f"{core.time_pair(expired) if expired else '?'}")
                if promo.status in ("ACTIVE", "INITIALIZED") and (
                        expired is None or expired > self.now):
                    active_promo = True
        if osp is None and orgs is None:
            return
        if not kinds:
            self.stop("구독 정보로 계정 유형을 판정할 수 없습니다")
            return
        if len(kinds) > 1:
            self.stop("두 결제 화면의 계정 유형이 서로 다릅니다")
            return
        kind = kinds.pop()
        label = {"FREE": "Free Tier", "PAYG": "Pay As You Go(유료 전환)"}[kind]
        self.facts["account"] = kind
        self.facts["trial_active"] = active_promo
        self.row("판정", f"{label}{' · 체험 크레딧 사용 가능 기간' if active_promo else ''}")
        self.row("Always Free", "모든 테넌시에 적용(문서). Micro·A1·블록 스토리지 한도 안이면 과금 없음")
        if kind == "PAYG":
            self.row("주의", "Always Free 한도를 넘는 사용은 즉시 과금됩니다. 아래 한도 검사를 통과해야만 진행합니다")
        if active_promo:
            self.row("체험 크레딧", "이 배포는 Always Free Shape·용량만 만들므로 크레딧에 의존하지 않습니다")

    def billing(self):
        self.section("이번 달 사용량·비용(UTC 월)")
        models = self.oci.usage_api.models
        start = self.now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (self.now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

        def query(kind):
            details = models.RequestSummarizedUsagesDetails(
                tenant_id=self.tenancy, time_usage_started=start, time_usage_ended=end,
                granularity="MONTHLY", query_type=kind, group_by=["skuName", "unit"],
                is_aggregate_by_time=True)
            return self.usage.request_summarized_usages(details).data.items or []

        costs = self.read("비용", lambda: query("COST"))
        usage = self.read("사용량", lambda: query("USAGE"))
        if costs is None or usage is None:
            return
        total = sum(float(item.computed_amount or 0) for item in costs)
        paid = sorted({item.sku_name for item in costs if float(item.computed_amount or 0) > 0})
        currency = sorted({str(item.currency).strip() for item in costs
                           if str(getattr(item, "currency", "") or "").strip()})
        self.row("청구 예정 금액", f"{total:.2f} {'/'.join(currency)}".strip()
                 + f" · Usage API 비용 항목 {len(costs)}건을 직접 합산")
        self.row("금액이 발생한 SKU", ", ".join(paid) or "없음")
        if total != 0 or paid:
            self.stop("이번 달 비용이 0이 아닙니다")
        self.issued_invoices()
        hours = {"cpu": 0.0, "gb": 0.0}
        for item in usage:
            if "Ampere A1" not in str(item.sku_name):
                continue
            unit = str(item.unit or "").lower()
            hours["gb" if "gb" in unit or "memory" in str(item.sku_name).lower() else "cpu"] += \
                float(item.computed_quantity or 0)
        self.facts["a1_hours"] = {key: math.ceil(value) for key, value in hours.items()}
        self.row("A1 사용(월별 승인 값)", f"OCPU {self.facts['a1_hours']['cpu']}시간 · "
                                       f"GB {self.facts['a1_hours']['gb']}시간")

    def issued_invoices(self):
        """Invoices actually issued to the account (OSP Gateway). Any amount due is a stop."""
        try:
            invoices = list(pages(self.invoices.list_invoices, core.REGION, self.tenancy))
        except ReadOnlyViolation:
            raise
        except Exception as error:
            self.row("발행된 청구서", f"조회 실패 {error_detail(error)} · 청구서로는 확인하지 못함")
            return
        due = sum(float(getattr(i, "invoice_amount_due", 0) or 0) for i in invoices)
        amount = sum(float(getattr(i, "invoice_amount", 0) or 0) for i in invoices)
        self.row("발행된 청구서", f"{len(invoices)}건 · 청구 합계 {amount:.2f} · 미납 {due:.2f}")
        if due > 0:
            self.stop("미납 청구서가 있습니다")

    def domains(self):
        domains = list(pages(self.identity.list_availability_domains, self.tenancy))
        if len(domains) != 1 or not domains[0].name.endswith(":AP-OSAKA-1-AD-1"):
            raise Stop("오사카 AD-1을 확인할 수 없습니다")
        return domains[0].name

    def inventory(self):
        self.section("한도·기존 리소스")
        ad = self.read("가용성 도메인", self.domains)
        if ad is None:
            return
        self.facts["ad"] = ad
        others = self.read("구획", lambda: [c for c in pages(
            self.identity.list_compartments, self.tenancy, compartment_id_in_subtree=True,
            access_level="ANY") if c.lifecycle_state != "DELETED"])
        if others is None:
            return
        if others:
            self.stop("루트 외 구획이 있어 인벤토리 범위를 다시 설계해야 합니다")
            return
        limit = self.read("Micro 한도", lambda: self.limits.get_resource_availability(
            "compute", "vm-standard-e2-1-micro-count", self.tenancy, availability_domain=ad).data)
        instances = self.read("인스턴스 목록", lambda: [
            i for i in pages(self.compute.list_instances, self.tenancy)
            if i.lifecycle_state != "TERMINATED"])
        if limit is None or instances is None:
            return
        ours = [i for i in instances if i.display_name == MICRO_NAME]
        micros = [i for i in instances if i.shape == MICRO_SHAPE]
        a1 = [i for i in instances if i.shape == core.SHAPE]
        self.row("Micro 한도", f"사용 {limit.used} · 가용 {limit.available}")
        self.row("기존 인스턴스", f"{len(instances)}개(Micro {len(micros)}, A1 {len(a1)})")
        self.row(f"이름 {MICRO_NAME}", f"{len(ours)}개")
        self.facts["existing_micro"] = ours
        if len(ours) > 1:
            self.stop(f"{MICRO_NAME}가 2개 이상입니다")
        elif ours and (ours[0].shape != MICRO_SHAPE or (ours[0].freeform_tags or {}) != TAGS):
            self.stop(f"같은 이름의 다른 인스턴스가 있습니다({ours[0].shape})")
        elif not ours and limit.available < 1:
            self.stop("Micro 한도 여유가 없습니다")
        if [i for i in micros if i not in ours]:
            self.stop("다른 E2.1.Micro가 있습니다(이 배포는 Micro를 최대 1대만 둡니다)")
        if a1:
            self.stop("A1 인스턴스가 이미 있어 ARM 목표의 무료 한도를 보장할 수 없습니다")
        boot = block = 0
        for volume in self.read("부트 볼륨", lambda: list(pages(
                self.storage.list_boot_volumes, availability_domain=ad,
                compartment_id=self.tenancy))) or []:
            if volume.lifecycle_state != "TERMINATED":
                boot += volume.size_in_gbs
        for volume in self.read("블록 볼륨", lambda: list(pages(
                self.storage.list_volumes, compartment_id=self.tenancy))) or []:
            if volume.lifecycle_state != "TERMINATED":
                block += volume.size_in_gbs
        self.facts["storage_gb"] = boot + block
        planned = boot + block + (0 if ours else MICRO_BOOT_GB) + ARM_BOOT_GB
        self.row("스토리지", f"현재 {boot + block} GB → Micro {MICRO_BOOT_GB} GB"
                          f"{'(이미 있음)' if ours else ''} + ARM {ARM_BOOT_GB} GB = "
                          f"{planned} / {FREE_STORAGE_GB} GB")
        if planned > FREE_STORAGE_GB:
            self.stop("Always Free 블록 스토리지 200 GB를 넘습니다")

    def image(self):
        self.section("Micro 이미지")
        images = self.read("이미지 목록", lambda: self.compute.list_images(
            self.tenancy, operating_system="Canonical Ubuntu",
            operating_system_version="24.04 Minimal", shape=MICRO_SHAPE,
            sort_by="TIMECREATED", sort_order="DESC", limit=10).data)
        if images is None:
            return
        chosen = next((i for i in images if IMAGE_RE.fullmatch(i.display_name)
                       and i.lifecycle_state == "AVAILABLE" and i.compartment_id is None), None)
        if chosen is None:
            self.stop("Always Free 대상 Ubuntu 24.04 Minimal x86_64 플랫폼 이미지가 없습니다")
            return
        self.facts["image_id"] = chosen.id
        self.row("선택", f"{chosen.display_name} ({mask(chosen.id)})")

    def stack_network(self):
        """The subnet, VCN, gateway and route table recorded in the Stack's Terraform state."""
        self.section("Stack Terraform 상태(기준 네트워크)")
        before = len(self.stops)
        stack = self.read("Stack", lambda: self.rm.get_stack(self.stack_id).data)
        if stack is None:
            return
        if stack.display_name != core.STACK or stack.lifecycle_state != "ACTIVE":
            self.stop("Stack 이름 또는 상태가 다릅니다")
            return
        raw = self.read("Terraform 상태", lambda: core.read_payload(
            self.rm.get_stack_tf_state(self.stack_id)))
        if raw is None:
            return
        found = self.read("상태 해석", lambda: state_resources(json.loads(raw)))
        if found is None:
            return
        for kind in sorted(core.NETWORK_TYPES):
            items = found.get(kind, [])
            self.row(kind, ", ".join(f"{address} ({mask(attrs.get('id'))})"
                                     for address, attrs in items) or "없음")
            if len(items) != 1:
                self.stop(f"{kind}가 상태에 정확히 1개가 아닙니다")
        if found.get("oci_core_instance"):
            self.stop("Stack 상태에 인스턴스가 이미 있습니다")
        if len(self.stops) != before:
            return
        subnet_attrs = found["oci_core_subnet"][0][1]
        vcn_id = found["oci_core_vcn"][0][1].get("id")
        gateway_id = found["oci_core_internet_gateway"][0][1].get("id")
        subnet = self.read("Subnet", lambda: self.network.get_subnet(subnet_attrs["id"]).data)
        if subnet is None:
            return
        table = self.read("Route Table", lambda: self.network.get_route_table(
            subnet.route_table_id).data)
        routed = any(rule.network_entity_id == gateway_id and rule.destination == "0.0.0.0/0"
                     for rule in (table.route_rules if table else []))
        self.row("Micro 배치 Subnet", f"{subnet.display_name} ({mask(subnet.id)}) · "
                                    f"{subnet.cidr_block} · VCN {mask(subnet.vcn_id)}")
        checks = [(subnet.lifecycle_state == "AVAILABLE", "Subnet이 AVAILABLE이 아닙니다"),
                  (subnet.vcn_id == vcn_id, "Subnet이 상태의 VCN에 속하지 않습니다"),
                  (subnet.prohibit_public_ip_on_vnic is False, "공개 Subnet이 아닙니다"),
                  (routed, "상태의 Internet Gateway로 가는 기본 경로가 없습니다")]
        for ok, reason in checks:
            if not ok:
                self.stop(reason)
        self.row("공인 IP·인터넷 경로", "확인" if all(ok for ok, _ in checks) else "실패")
        self.facts["subnet_id"] = subnet.id

    def arm_target(self):
        """The ARM target from the Stack's latest successful Plan, checked by validate_plan."""
        self.section("ARM 목표(저장된 Plan 기준)")
        jobs = self.read("Stack Job", lambda: list(pages(
            self.rm.list_jobs, stack_id=self.stack_id, sort_by="TIMECREATED", sort_order="DESC")))
        if jobs is None:
            return
        active = [j for j in jobs if j.lifecycle_state in core.ACTIVE]
        if active:
            self.stop("진행 중인 Stack Job이 있습니다")
        plan_job = next((j for j in jobs if j.operation == "PLAN"
                         and j.lifecycle_state == "SUCCEEDED"), None)
        if plan_job is None:
            self.stop("성공한 Plan Job이 없습니다")
            return
        stack_zip = self.read("Stack 구성", lambda: core.read_payload(
            self.rm.get_stack_tf_config(self.stack_id)))
        job_zip = self.read("Plan 구성", lambda: core.read_payload(
            self.rm.get_job_tf_config(plan_job.id)))
        plan = self.read("Plan JSON", lambda: json.loads(core.read_payload(
            self.rm.get_job_tf_plan(plan_job.id, tf_plan_format="JSON"))))
        if None in (stack_zip, job_zip, plan):
            return
        digest = core.archived_digest(stack_zip)
        if core.archived_digest(job_zip) != digest:
            self.stop("최근 Plan 이후 Stack 구성이 바뀌었습니다")
            return
        target = self.read("목표 검증", lambda: target_from_plan(plan, digest))
        if target is None:
            return
        if "subnet_id" in self.facts and target["subnet"] != self.facts["subnet_id"]:
            self.stop("Plan의 Subnet이 Terraform 상태의 Subnet과 다릅니다")
        self.facts["target"] = target
        self.row("Plan Job", f"{core.time_pair(plan_job.time_created)} · {mask(plan_job.id)}")
        self.row("검증", "생성 1건(oci_core_instance)만, 2 OCPU / 12 GB / 100 GB, 네트워크 변경 없음")
        self.row("OCI_TARGET 초안", json.dumps(masked(target), ensure_ascii=False))
        failed = next((j for j in jobs if j.operation == "APPLY"
                       and j.lifecycle_state == "FAILED"), None)
        if failed is not None:
            reason = self.read("실패한 Apply 로그", lambda: core.job_failure(core.read_payload(
                self.rm.get_job_logs_content(failed.id)).decode("utf-8", errors="replace")))
            self.row("최근 실패한 Apply", f"{core.time_pair(failed.time_created)} · {reason}")

    def identity_names(self):
        self.section("IAM 이름 충돌")
        policies = self.read("Policy", lambda: [p for p in pages(
            self.identity.list_policies, self.tenancy) if p.name == POLICY_NAME])
        domains = self.read("Identity Domain", lambda: [d for d in pages(
            self.identity.list_domains, self.tenancy) if d.display_name == "Default"])
        if not domains:
            self.stop("Default Identity Domain을 찾을 수 없습니다")
            return
        self.facts["domain_url"] = domains[0].url
        client = self.oci.identity_domains.IdentityDomainsClient(
            self.config, service_endpoint=domains[0].url, **self.options)
        groups = self.read("Dynamic Group", lambda: [
            g for g in client.list_dynamic_resource_groups(
                filter=f'displayName eq "{DG_NAME}"',
                attributes="displayName,matchingRule").data.resources or []])
        if policies is None or groups is None:
            return
        self.facts["existing_policy"], self.facts["existing_group"] = policies, groups
        self.row(f"Policy {POLICY_NAME}", "있음(내용 비교 후 재사용)" if policies else "없음")
        self.row(f"Dynamic Group {DG_NAME}", "있음(규칙 비교 후 재사용)" if groups else "없음")
        if policies and (any(policy_diff(policies[0].statements, self.stack_id))
                         or len(policies[0].statements) != len(policy_statements(self.stack_id))):
            self.stop("같은 이름의 Policy 내용이 계획과 다릅니다")
        micro = self.facts.get("existing_micro") or []
        if groups and (not micro or groups[0].matching_rule
                       != f"ALL {{instance.id = '{micro[0].id}'}}"):
            self.stop("같은 이름의 Dynamic Group 규칙이 계획과 다릅니다")

    def telegram(self):
        self.section("알림·설정 입력")
        token = bool(self.env.get("TELEGRAM_BOT_TOKEN"))
        chat = bool(self.env.get("TELEGRAM_CHAT_ID"))
        self.row("Telegram Secret", f"토큰 {'있음' if token else '없음'} · 채팅 ID {'있음' if chat else '없음'}"
                 " · 배포와 분리(자동 재시도 활성화 전에 별도로 송수신 검증)")
        self.facts["telegram"] = token and chat

    # ------------------------------------------------------------------ plan

    def requests(self):
        """The exact plan. With our Micro present it is a resume plan that never launches."""
        f = self.facts
        if self.plan_kind == "clear-halt":
            micro = f.get("existing_micro") or []
            if len(micro) != 1:
                raise Stop("clear-halt 계획은 기존 Micro가 있어야 합니다")
            return {
                "mode": "clear-halt",
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(VERIFY_CONSOLE),
                "steps": ["host_keys", "ssh", "keysync_check(read-only)", "state_before",
                          "halt_reason_is_" + CLEARABLE_HALT, "retry_idle",
                          "no_stack_job_in_progress", "clear_halt", "records_and_pending_unchanged",
                          "revoke_key"],
                "writes": ["update_instance:oci-retry-ssh-keys", "console capture+delete",
                           "server:oci-retryctl clear-halt --yes",
                           "server:removal of this run's one-time key"],
                "clear_halt": {"only_reason": CLEARABLE_HALT, "retry_service_must_be": "inactive",
                               "stack_jobs_in_progress_must_be": 0,
                               "kept": list(KEPT_RECORDS) + ["pending record", "activation state",
                                                             "timer enabled/active", "release"],
                               "boundary_guard_s": BOUNDARY_GUARD_S},
                "never": ["release any other halt", "start a run", "submit a Plan or an Apply",
                          "install or update the program", "change IAM", "reboot"],
                "one_time_key": {"ttl_s": KEY_TTL_S, "server_expiry": KEYSYNC_PATH,
                                 "installed_first": False},
                "code": code_digests(),
            }
        if self.plan_kind == RELEASE_PENDING:
            micro = f.get("existing_micro") or []
            if len(micro) != 1:
                raise Stop("release-pending 계획은 기존 Micro가 있어야 합니다")
            return {
                "mode": RELEASE_PENDING,
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(VERIFY_CONSOLE),
                "steps": ["host_keys", "ssh", "keysync_check(read-only)", "state_before",
                          "activation_state_is_DISABLED", "retry_idle",
                          "pending_is_APPLY_without_job_id_or_PLAN",
                          "oci:no_job_of_that_name(PLAN: none running)",
                          "oci:no_stack_job_in_progress", "oci:no_a1_instance",
                          "release_pending", "only_the_pending_record_changed", "revoke_key"],
                "writes": ["update_instance:oci-retry-ssh-keys", "console capture+delete",
                           "server:oci-retryctl release-pending --yes --name <checked name>",
                           "server:removal of this run's one-time key"],
                "release_pending": {"activation_state_must_be": "DISABLED",
                                    "pending_must_be": "APPLY without a job id, not external",
                                    "oci_jobs_named_like_it_must_be": 0,
                                    "stack_jobs_in_progress_must_be": 0,
                                    "a1_instances_must_be": 0,
                                    "kept": list(KEPT_RECORDS) + ["halt", "counters",
                                                                  "activation state", "timer",
                                                                  "release"],
                                    "recorded": "operation, creation time, last 6 of the Plan id",
                                    "one_use": True},
                "never": ["release a halt", "release a Plan or an accepted request",
                          "start a run", "submit a Plan or an Apply",
                          "install or update the program", "enable the timer", "change IAM",
                          "reboot"],
                "one_time_key": {"ttl_s": KEY_TTL_S, "server_expiry": KEYSYNC_PATH,
                                 "installed_first": False},
                "code": code_digests(),
            }
        if self.plan_kind == "diagnose":
            micro = f.get("existing_micro") or []
            if len(micro) != 1:
                raise Stop("diagnose 계획은 기존 Micro가 있어야 합니다")
            return {
                "mode": "diagnose",
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(VERIFY_CONSOLE),
                "steps": ["host_keys", "ssh", "keysync_check(read-only)", "read_only_diagnostics",
                          "list_stack_jobs", "revoke_key"],
                "diagnostics": [label for label, *_ in dx.RETRY_DIAGNOSTICS] + ["서버 코드 지문"],
                "writes": ["update_instance:oci-retry-ssh-keys", "console capture+delete",
                           "server:removal of this run's one-time key"],
                "never": ["install or update the program", "start, stop or restart a unit of the "
                          "retry", "change a setting, a record or the activation state",
                          "submit a Plan or an Apply", "reboot", "change IAM",
                          "create or delete a resource"],
                "one_time_key": {"ttl_s": KEY_TTL_S, "server_expiry": KEYSYNC_PATH,
                                 "installed_first": False},
                "code": code_digests(),
            }
        if self.plan_kind == "deactivate":
            micro = f.get("existing_micro") or []
            if len(micro) != 1:
                raise Stop("deactivate 계획은 기존 Micro가 있어야 합니다")
            return {
                "mode": "deactivate",
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(VERIFY_CONSOLE),
                "steps": ["host_keys", "ssh", "disable", "stop_running_service", "verify_disabled",
                          "list_stack_jobs", "revoke_key"],
                "writes": ["update_instance:oci-retry-ssh-keys", "console capture+delete",
                           "server:oci-retryctl disable",
                           "server:oci-retryctl stop-now (only while a run is in progress)"],
                "never": ["cancel an OCI job", "delete a resource", "change IAM",
                          "depend on check, Telegram or an approval"],
                "one_time_key": {"ttl_s": KEY_TTL_S, "server_expiry": KEYSYNC_PATH},
                "code": code_digests(),
            }
        size = len(user_data())
        if size > USER_DATA_LIMIT:
            raise Stop(f"cloud-init이 user-data 한도를 넘습니다({size} bytes)")
        micro = f.get("existing_micro") or []
        common = {
            "dynamic_group": {"display_name": DG_NAME, "schemas": [DG_SCHEMA],
                              "description": "AMD Micro runner for oci-auto-retry",
                              "matching_rule": f"ALL {{instance.id = '{MICRO_ID}'}}"},
            "policy": {"compartment_id": self.tenancy, "name": POLICY_NAME,
                       "description": "AMD Micro runner for oci-auto-retry (no delete rights)",
                       "statements": policy_statements(self.stack_id)},
            "micro_config": {"target": f["target"], "release": release_id(),
                             "env": {"OCI_STACK_ID": self.stack_id},
                             "approve_month": APPROVED_USAGE_MONTH},
            "one_time_key": {"ttl_s": KEY_TTL_S, "server_expiry": KEYSYNC_PATH,
                             "installed_first": True},
            "code": code_digests(),
        }
        if self.plan_kind is not None and self.plan_kind not in CHECK_ONLY_MODES:
            raise Stop(f"알 수 없는 계획 {self.plan_kind}")
        if self.plan_kind in CHECK_ONLY_MODES:
            kind = self.plan_kind
            if not micro or not f.get("existing_policy") or not f.get("existing_group"):
                raise Stop(f"{kind} 계획은 설치된 Micro와 등록된 Dynamic Group·Policy가 있어야 합니다")
            plan = {
                "mode": kind,
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "subnet_id": f["subnet_id"],
                             "boot_volume_size_in_gbs": MICRO_BOOT_GB,
                             "boot_volume_vpus_per_gb": MICRO_VPUS, "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(VERIFY_CONSOLE),
                "steps": ["host_keys", "ssh", "keysync", "install", "check", "diagnose",
                          "security", "status", "revoke_key"],
                "check_runs": {"max": dx.MAX_CHECK_RUNS, "retry_waits_s": dx.RETRY_WAITS},
                "writes": ["update_instance:oci-retry-ssh-keys", "console capture+delete"],
                "one_time_key": common["one_time_key"],
                "micro_config": {"release": release_id()},
                "code": common["code"],
            }
            if kind == "approve":
                month = str(self.approve_month or "")
                if not MONTH_RE.fullmatch(month) or month not in approvable_months(self.now):
                    raise Stop(f"승인 대상 월 {month or '없음'}은 받을 수 없습니다 · 이번 달 또는 "
                               f"다음 달(UTC)만: {' / '.join(approvable_months(self.now))}")
                current = month == approvable_months(self.now)[0]
                usage = f["a1_hours"] if current else {"cpu": 0, "gb": 0}
                if not month_headroom(month, usage["cpu"], usage["gb"], f["storage_gb"], self.now):
                    raise Stop(f"{month} 무료 한도 여유가 부족합니다(사용 OCPU {usage['cpu']}시간·"
                               f"GB {usage['gb']}시간·스토리지 {f['storage_gb']} GB)")
                plan["steps"].remove("install")
                plan["steps"][-1:-1] = ["approve", "read_back"]
                plan["micro_config"] = {}
                plan["writes"].append("server:oci-retryctl approve (one month record)")
                plan["approval"] = {
                    "month": month, "ocpu_hours": usage["cpu"], "gb_hours": usage["gb"],
                    "usage_source": "Usage API, this UTC month" if current
                                    else "next UTC month has not started: 0",
                    "cost_checked": "0.00 and no invoice due", "storage_gb": f["storage_gb"],
                    "keeps": "the records of this and the next UTC month"}
            if kind == "update":
                plan["steps"][plan["steps"].index("install"):plan["steps"].index("install")] = [
                    "state_before", "retry_idle", "no_stack_job_in_progress", "boundary_wait"]
                plan["steps"][-1:-1] = ["records_and_timer_unchanged", "installed_code_matches"]
                plan["writes"] += [
                    "server:install.sh (program update; it holds the run lock throughout)",
                    "server:on failure only, previous release restored under the run lock",
                    "server:on failure only and when that cannot be confirmed, oci-retryctl disable"]
                plan["update"] = {
                    "run_lock": RUN_LOCK, "retry_service_must_be": "inactive or failed (stopped)",
                    "stack_jobs_in_progress_must_be": 0, "boundary_guard_s": BOUNDARY_GUARD_S,
                    "kept_records": list(KEPT_RECORDS) + ["/etc/oci-retry/env (mode, owner, size)"],
                    "kept_state": ["activation state", "timer enabled/active"],
                    "pending_record": "left as it is; the runner's own rules decide (an unseen "
                                      "Plan request is released after 30 minutes, an unseen "
                                      "Apply request never)",
                    "starts_plan_or_apply": False, "forces_a_run": False}
            if kind == "telegram-test":
                plan["steps"][-1:-1] = ["telegram_set", "telegram_test"]
                plan["writes"].append("server:/etc/oci-retry/env TELEGRAM_* (ssh stdin)")
                plan["telegram"] = {"source": "GitHub Secrets", "test_messages": 1,
                                    "code": "6 digits, kept on the Micro as sha256 only"}
            if kind == "activate":
                plan["steps"][-1:-1] = ["host_hardening", "gates", "telegram_verify",
                                        "enable_pending", "check_pending", "confirm",
                                        "check_active"]
                plan["writes"] += ["server:systemctl disable --now rpcbind.socket rpcbind.service "
                                   "(only when no NFS mount exists)",
                                   "server:oci-retryctl enable --github-disabled (PENDING)",
                                   "server:oci-retryctl confirm-activation (ACTIVE)"]
                plan["activation"] = {
                    "gates": list(dx.GATE_NAMES), "timer": "oci-retry.timer :00/:20/:40 UTC",
                    "states": list(VALID_STATES), "pending_minutes": 10,
                    "pending_calls_oci": False, "confirm_is_sent_once": True,
                    "boundary_guard_s": BOUNDARY_GUARD_S, "boundary_settle_s": BOUNDARY_SETTLE_S,
                    "starts_plan_or_apply": False, "rollback": "oci-retryctl disable"}
            return plan
        if micro:
            return {
                "mode": "resume",
                "instance": {"id": micro[0].id, "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                             "availability_domain": f["ad"], "subnet_id": f["subnet_id"],
                             "boot_volume_size_in_gbs": MICRO_BOOT_GB,
                             "boot_volume_vpus_per_gb": MICRO_VPUS, "freeform_tags": TAGS},
                "access": {"metadata_key": KEY_METADATA, "public_key": ONE_TIME_KEY,
                           "remove_stale_comments": STALE_KEY_PREFIX},
                "console": dict(RESUME_CONSOLE),
                "recover": dict(RESUME_RECOVER),
                **common,
            }
        return {
            "mode": "apply",
            "launch_instance": {
                "availability_domain": f["ad"], "compartment_id": self.tenancy,
                "display_name": MICRO_NAME, "shape": MICRO_SHAPE,
                "source_details": {"source_type": "image", "image_id": f["image_id"],
                                   "boot_volume_size_in_gbs": MICRO_BOOT_GB,
                                   "boot_volume_vpus_per_gb": MICRO_VPUS},
                "create_vnic_details": {"subnet_id": f["subnet_id"], "assign_public_ip": True,
                                        "display_name": MICRO_NAME},
                "metadata": {"ssh_authorized_keys": ONE_TIME_KEY, "user_data": user_data()},
                "instance_options": {"are_legacy_imds_endpoints_disabled": True},
                "freeform_tags": TAGS,
            },
            "console": dict(LAUNCH_CONSOLE),
            **common,
        }

    def locate_micro(self):
        """The only pre-check of an emergency stop: our Micro. Cost, jobs, an existing A1,
        Telegram or approvals must never keep the retry from being turned off."""
        self.section("대상 Micro(이 계획의 유일한 사전 확인)")
        ad = self.read("가용성 도메인", self.domains)
        instances = self.read("인스턴스 목록", lambda: [
            i for i in pages(self.compute.list_instances, self.tenancy)
            if i.lifecycle_state != "TERMINATED"])
        if ad is None or instances is None:
            return
        ours = [i for i in instances if i.display_name == MICRO_NAME]
        self.facts["ad"], self.facts["existing_micro"] = ad, ours
        self.row(f"이름 {MICRO_NAME}", f"{len(ours)}개")
        if len(ours) != 1 or ours[0].shape != MICRO_SHAPE or (ours[0].freeform_tags or {}) != TAGS:
            self.stop(f"{MICRO_NAME}를 1대로 확인할 수 없습니다")

    def gather(self):
        full = (self.switch_mode, self.account, self.billing, self.inventory, self.image,
                self.stack_network, self.arm_target, self.identity_names, self.telegram)
        minimal = self.plan_kind in MICRO_ONLY_MODES
        for check in ((self.locate_micro,) if minimal else full):
            try:
                check()
            except Exception as error:
                self.stop(f"{check.__name__} · {type(error).__name__}")
        if not minimal:
            if "account" not in self.facts and not any("계정" in s or "구독" in s for s in self.stops):
                self.stop("계정 유형을 확인하지 못했습니다")
            if "a1_hours" not in self.facts and not any(
                    "비용" in s or "사용량" in s for s in self.stops):
                self.stop("비용을 확인하지 못했습니다")
        if self.stops:
            return None
        try:
            return self.requests()
        except Stop as error:
            self.stop(str(error))
            return None

    def dry_run(self):
        requests = self.gather()
        if requests is None:
            self.section("판정")
            self.row("결과", f"중단 · 사유 {len(self.stops)}건 · Step B를 진행할 수 없습니다")
            return 1, None
        digest = plan_hash(requests)
        self.section("Step B가 보낼 요청(OCID 마스킹)")
        self.lines.append("```json\n" + json.dumps(masked(requests), indent=1, ensure_ascii=False)
                          + "\n```")
        self.section("승인 해시에 포함된 코드·설정")
        for name, value in requests["code"].items():
            self.row(name, value[:16])
        self.section("판정")
        self.row("결과", "진행 가능 · 유료 리소스 없음 · 기존 VCN·Subnet·Stack 변경 없음")
        if requests["mode"] in CHECK_ONLY_MODES:
            extra = {"verify": "",
                     "update": " · 재시도가 쉬는 중이고 진행 중 Job이 0건일 때만 갱신 · 승인·활성화 "
                               "기록과 타이머 보존 · 확인 실패 시 이전 버전 복구 또는 안전 중단",
                     "approve": f" · 통과 시 {requests.get('approval', {}).get('month')} 사용량 승인 "
                                f"기록(OCPU {requests.get('approval', {}).get('ocpu_hours')}시간·GB "
                                f"{requests.get('approval', {}).get('gb_hours')}시간) · 프로그램 갱신 없음",
                     "telegram-test": " · 통과 시 Telegram 설정 전달과 시험 메시지 1건",
                     "activate": " · 모든 조건 통과 시 자동 재시도 활성화(이 실행은 Plan·Apply를 "
                                 "시작하지 않음)"}[requests["mode"]]
            self.row("모드", f"{requests['mode']} · 기존 Micro {mask(requests['instance']['id'])} · "
                           "프로그램 갱신과 읽기 전용 점검" + extra
                           + " · 재부팅·IAM 쓰기·LaunchInstance 없음")
        elif requests["mode"] == "deactivate":
            self.row("모드", f"deactivate · 기존 Micro {mask(requests['instance']['id'])} · 타이머 끄기와 "
                           "진행 중 실행 종료 · 이미 제출된 OCI Job은 취소하지 않음 · "
                           "점검·Telegram·승인 상태와 무관")
        elif requests["mode"] == "clear-halt":
            self.row("모드", f"clear-halt · 기존 Micro {mask(requests['instance']['id'])} · HALT 사유가 "
                           f"{CLEARABLE_HALT}일 때만 해제 · 재시도가 쉬는 중이고 진행 중 Job이 0건일 때만 · "
                           "승인·대상·활성화 기록과 대기 요청 보존 · 실행·제출 없음")
        elif requests["mode"] == RELEASE_PENDING:
            self.row("모드", f"release-pending · 기존 Micro {mask(requests['instance']['id'])} · 1회용 · "
                           "DISABLED일 때만 · Job ID 없는 APPLY 또는 PLAN 대기 요청만 · OCI에 그 이름의 Job 0건(PLAN은 끝난 Plan Job 허용)·"
                           "진행 중 0건·A1 0개일 때만 · 대기 요청 외에는 아무것도 바꾸지 않음 · 실행·제출 없음")
        elif requests["mode"] == "diagnose":
            self.row("모드", f"diagnose · 기존 Micro {mask(requests['instance']['id'])} · 예약 실행의 "
                           f"읽기 전용 진단 {len(requests['diagnostics'])}항목 · 프로그램 갱신·unit 시작·"
                           "설정·상태 변경 없음 · 서버에 남는 변경은 일회용 키 등록과 회수뿐")
        elif requests["mode"] == "resume":
            self.row("모드", f"resume · 기존 Micro {mask(requests['instance']['id'])} 재사용 · "
                           "LaunchInstance는 허용 목록에 없음(보내기 전에 차단)")
            self.row("조건부 복구", "cloud-init 교착이 콘솔로 확인될 때만 같은 Micro를 소프트 재부팅 "
                                f"최대 {requests['recover']['max']}회")
        else:
            self.row("모드", "apply · Micro 1대 신규 생성")
        self.row("콘솔 캡처", f"최대 {len(requests['console']['waits_s'])}회 · 대기 "
                          f"{'/'.join(str(w) for w in requests['console']['waits_s'])}초 · "
                          "읽은 뒤 즉시 삭제")
        self.row("plan_sha256", digest)
        return 0, digest


# ---------------------------------------------------------------------- inspection

def key_comments(value):
    """Comments of authorized keys (the part after the key), never the keys themselves."""
    return [line.split(None, 2)[2] if len(line.split(None, 2)) == 3 else "(주석 없음)"
            for line in str(value or "").splitlines() if line.strip()]


def rule_allows(rule, port, protocol):
    """Whether one ingress rule (security list or NSG) admits `port` over tcp ("6") or udp
    ("17"). A rule without port options admits every port of its protocol."""
    if rule.protocol == "all":
        return True
    if rule.protocol != protocol:
        return False
    options = rule.tcp_options if protocol == "6" else rule.udp_options
    ports = getattr(options, "destination_port_range", None) if options else None
    return ports is None or ports.min <= port <= ports.max


def network_exposure(d, instance, port=111):
    """Read-only: which sources OCI lets reach `port` on the Micro (security lists and NSGs),
    and whether the Micro has IPv6 at all. The host firewall is not visible from here."""
    d.section(f"네트워크 노출 · 포트 {port}(rpcbind) · OCI 쪽 규칙")
    attachments = d.read("VNIC 연결", lambda: [a for a in pages(
        d.compute.list_vnic_attachments, instance.compartment_id, instance_id=instance.id)
        if a.lifecycle_state == "ATTACHED"])
    if not attachments:
        return
    vnic = d.read("VNIC", lambda: d.network.get_vnic(attachments[0].vnic_id).data)
    subnet = d.read("Subnet", lambda: d.network.get_subnet(vnic.subnet_id).data) if vnic else None
    if vnic is None or subnet is None:
        return
    sources = {"6": set(), "17": set()}
    count = 0
    for list_id in subnet.security_list_ids or []:
        rules = d.read("Security List", lambda: d.network.get_security_list(
            list_id).data.ingress_security_rules) or []
        count += len(rules)
        for rule in rules:
            for protocol in sources:
                if rule_allows(rule, port, protocol):
                    sources[protocol].add(str(rule.source))
    nsgs = list(vnic.nsg_ids or [])
    for nsg_id in nsgs:
        rules = d.read("NSG 규칙", lambda: list(pages(
            d.network.list_network_security_group_security_rules, nsg_id, direction="INGRESS"))) or []
        count += len(rules)
        for rule in rules:
            for protocol in sources:
                if rule_allows(rule, port, protocol):
                    sources[protocol].add(str(rule.source))
    d.row("검사한 규칙", f"Security List {len(subnet.security_list_ids or [])}개 · NSG {len(nsgs)}개 · "
                     f"인그레스 규칙 {count}개")
    for protocol, name in (("6", "TCP"), ("17", "UDP")):
        allowed = sorted(sources[protocol])
        d.row(f"{name} {port} 허용 소스", ", ".join(IP_RE.sub(r"\1.x.x", masked(a)) for a in allowed)
              if allowed else "없음(OCI 규칙에서 차단)")
    ipv6 = [c for c in ([getattr(subnet, "ipv6_cidr_block", None)]
                        + list(getattr(subnet, "ipv6_cidr_blocks", None) or [])) if c]
    addresses = list(getattr(vnic, "ipv6_addresses", None) or [])
    d.row("IPv6", f"Subnet IPv6 CIDR {len(ipv6)}개 · VNIC IPv6 주소 {len(addresses)}개"
                  + (" · IPv6 경로 없음" if not ipv6 and not addresses else ""))


def inspect(deploy):
    """Read-only state of the Micro's console history and boot (Step B-2 recovery)."""
    d = deploy
    d.inventory()
    micro = d.facts.get("existing_micro") or []
    d.section("Micro·cloud-init")
    if len(micro) != 1:
        d.stop(f"{MICRO_NAME}를 1대로 확인할 수 없습니다")
        return 1
    instance = d.read("인스턴스", lambda: d.compute.get_instance(micro[0].id).data)
    if instance is None:
        return 1
    metadata = instance.metadata or {}
    d.row("인스턴스", f"{mask(instance.id)} · {instance.lifecycle_state} · 생성 "
                   f"{core.time_pair(instance.time_created)} · B-2 실행 중 생성 "
                   f"{'예' if ch.created_in(instance, ch.B2_WINDOW) else '아니오'}")
    d.row("메타데이터 키", ", ".join(sorted(metadata)) or "없음")
    d.row("user_data", "현재 deploy/cloud-init.yaml과 같음" if metadata.get("user_data") == user_data()
          else "현재 cloud-init.yaml과 다름")
    d.row("ssh_authorized_keys 주석", ", ".join(key_comments(metadata.get("ssh_authorized_keys")))
          or "없음")
    d.row(f"복구 키({KEY_METADATA})", f"{len(key_comments(metadata.get(KEY_METADATA)))}개")

    network_exposure(d, instance)

    d.section("Resource Manager Stack 목록(테넌시 전체, 읽기 전용)")
    stacks = d.read("Stack 목록", lambda: tenancy_stacks(d))
    for stack in stacks or []:
        d.row("Stack", f"{stack.display_name} · {stack.lifecycle_state} · {mask(stack.id)}"
                       + (" · 대상" if stack.id == d.stack_id else ""))
    if stacks is not None:
        others = [x for x in stacks if x.id != d.stack_id]
        d.row("Stack 수", f"{len(stacks)}개 · 대상 외 {len(others)}개"
                         + ("" if any(x.id == d.stack_id for x in stacks) else " · 대상 Stack이 목록에 없음"))

    d.section("IAM(읽기 전용)")
    policies = d.read("Policy", lambda: [p for p in pages(
        d.identity.list_policies, d.tenancy) if p.name == POLICY_NAME])
    for policy in policies or []:
        missing, extra = policy_diff(policy.statements, d.stack_id)
        planned = len(policy_statements(d.stack_id))
        same = not missing and not extra and len(policy.statements) == planned
        d.row(f"Policy {POLICY_NAME}", f"{policy.lifecycle_state} · 등록 "
              f"{core.time_pair(policy.time_created)} · 문장 {len(policy.statements)}개"
              f"(계획 {planned}개) · 계획과 {'같음' if same else '다름'}")
        for item in missing:
            d.row("계획에 있는데 등록되지 않은 문장", masked(item))
        meanings = []
        for number, item in enumerate(extra, 1):
            d.row("등록됐는데 계획에 없는 문장", masked(item))
            partner = closest(item, missing)
            if partner is None:
                meanings.append(False)
                continue
            _, same_meaning, lines = statement_difference(partner, item)
            meanings.append(same_meaning)
            for line in lines:
                d.row(f"차이 {number}", line)
        if extra or missing:
            harmless = bool(extra) and len(extra) == len(missing) and all(meanings)
            d.row("판정(확인된 사실)", f"엄격 비교 불일치 {max(len(extra), len(missing))}문장 · 의미 비교 "
                                 f"{'모두 일치' if harmless else '불일치 있음'}")
            d.row("판정(추정)", "공백 차이뿐이라 OCI 동작에는 영향이 없을 가능성이 높음 · 실제 Job 생성으로 "
                              "확인된 것은 아님" if harmless else "문장의 뜻이 계획과 다를 수 있음 · 수정 필요")
    if policies == []:
        d.row(f"Policy {POLICY_NAME}", "없음")
    domains = d.read("Identity Domain", lambda: [x for x in pages(
        d.identity.list_domains, d.tenancy) if x.display_name == "Default"])
    if domains:
        client = d.oci.identity_domains.IdentityDomainsClient(
            d.config, service_endpoint=domains[0].url, **d.options)
        groups = d.read("Dynamic Group", lambda: client.list_dynamic_resource_groups(
            filter=f'displayName eq "{DG_NAME}"',
            attributes="displayName,matchingRule,meta").data.resources or [])
        for group in groups or []:
            rule = group.matching_rule == f"ALL {{instance.id = '{instance.id}'}}"
            created = getattr(getattr(group, "meta", None), "created", None)
            d.row(f"Dynamic Group {DG_NAME}", f"등록 {created or '?'} · 규칙이 이 Micro와 "
                  f"{'일치' if rule else '불일치'}")
        if groups == []:
            d.row(f"Dynamic Group {DG_NAME}", "없음")
    d.row("GitHub OCI_RETRY_ENABLED", d.env.get("OCI_RETRY_ENABLED", "") or "없음(자동 재시도 꺼짐)")
    d.row("Micro의 재시도 타이머", "API로는 볼 수 없음 · 마지막 확인은 Resume 로그(타이머 꺼짐·활성화 기록 없음)")

    d.section("콘솔 기록 한도")
    definitions = d.read("한도 정의", lambda: [x for x in pages(
        d.limits.list_limit_definitions, d.tenancy, service_name="compute")
        if "console" in str(x.name).lower() or "history" in str(x.name).lower()])
    for item in definitions or []:
        values = d.read(f"한도 값 {item.name}", lambda: list(pages(
            d.limits.list_limit_values, d.tenancy, "compute", name=item.name)))
        d.row(f"compute/{item.name}", f"scope {item.scope_type} · 값 "
              + (", ".join(str(v.value) for v in values or []) or "?"))
    if definitions == []:
        d.row("compute 한도 정의", "콘솔 기록 관련 항목 없음(문서화된 서비스 한도 아님)")

    d.section("콘솔 기록")
    histories = d.read("콘솔 기록 목록", lambda: list(pages(
        d.compute.list_console_histories, d.tenancy, availability_domain=instance.availability_domain,
        instance_id=instance.id, sort_by="TIMECREATED", sort_order="ASC")))
    if histories is None:
        return 1
    states = {}
    for item in histories:
        states[item.lifecycle_state] = states.get(item.lifecycle_state, 0) + 1
    d.row("개수", f"{len(histories)}개 · " + (", ".join(f"{k} {v}" for k, v in sorted(states.items()))
                                            or "없음"))
    own = 0
    for item in histories:
        mine = ch.owned(item, instance, ch.B2_WINDOW) and ch.created_in(instance, ch.B2_WINDOW)
        own += mine
        d.row(f"{mask(item.id)}", f"{item.display_name} · {item.lifecycle_state} · "
              f"{core.time_pair(item.time_created)} · B-2 소유 {'확인' if mine else '아님'}")
    d.row("정리 대상(B-2 소유 확인)", f"{own}개 / 전체 {len(histories)}개")
    done = [item for item in histories if item.lifecycle_state == "SUCCEEDED"]
    if not done:
        d.row("콘솔 내용", "SUCCEEDED 기록 없음")
        return 0
    latest = done[-1]
    content = d.read("콘솔 내용", lambda: ch.read_content(
        d.compute.get_console_history_content, latest.id))
    if content is None:
        return 1
    d.row("읽은 기록", f"{mask(latest.id)} · {core.time_pair(latest.time_created)}")
    report_console(d, content)
    return 0


# ---------------------------------------------------------------------- console history

class Console:
    """Console captures on the Micro, bounded. Each capture this run makes is deleted again.

    OCI keeps at most 10 console histories per instance (Step B-2: the 11th capture was refused
    with HTTP 400 LimitExceeded while 10 were stored), so a capture is read and deleted before
    the next one, and an instance close to the cap is never captured.
    """

    MAX_STORED = 10
    WAIT = 120
    POLL = 5

    def __init__(self, deploy, instance, sleep=time.sleep, deletable=None):
        self.d, self.instance, self.sleep = deploy, instance, sleep
        self.created, self.deleted = [], set()
        # Ids the write guard lets this run delete: proven-owned ones plus its own captures.
        self.deletable = deletable if deletable is not None else set()
        self.log = deploy.row

    def histories(self):
        return [h for h in pages(self.d.compute.list_console_histories, self.d.tenancy,
                                 availability_domain=self.instance.availability_domain,
                                 instance_id=self.instance.id, sort_by="TIMECREATED",
                                 sort_order="ASC")
                if h.lifecycle_state not in ("DELETED", "DELETING")]

    def wait(self, history_id, done, limit=None):
        deadline = time.monotonic() + (limit or self.WAIT)
        while True:
            try:
                state = self.d.compute.get_console_history(history_id).data.lifecycle_state
            except Exception as error:
                if getattr(error, "status", None) == 404 and "DELETED" in done:
                    return "DELETED"
                raise
            if state in done or state == "FAILED" or time.monotonic() > deadline:
                return state
            self.sleep(self.POLL)

    def capture(self, name):
        """One capture, read in chunks and deleted again. No retry here."""
        models = self.d.oci.core.models
        try:
            history = self.d.compute.capture_console_history(models.CaptureConsoleHistoryDetails(
                instance_id=self.instance.id, display_name=name)).data
        except Exception as error:
            if getattr(error, "code", None) == "LimitExceeded":
                raise Stop(f"콘솔 캡처 거부 · {error_detail(error)} · {error_message(error)}")
            raise
        self.created.append(history.id)
        self.deletable.add(history.id)
        try:
            state = self.wait(history.id, ("SUCCEEDED",))
            if state != "SUCCEEDED":
                raise Stop(f"콘솔 캡처 상태 {state}")
            return ch.read_content(self.d.compute.get_console_history_content, history.id)
        finally:
            self.delete(history.id)

    def delete(self, history_id):
        if history_id in self.deleted:
            return True
        try:
            self.d.compute.delete_console_history(history_id)
            state = self.wait(history_id, ("DELETED",), limit=60)
        except Exception as error:
            self.log(f"콘솔 기록 {mask(history_id)} 삭제", f"실패 · {error_detail(error)}")
            return False
        self.deleted.add(history_id)
        if state != "DELETED":
            self.log(f"콘솔 기록 {mask(history_id)} 삭제", f"요청됨 · 상태 {state}")
        return True

    def cleanup(self):
        """Delete every capture this run made that is still there. Returns those left."""
        return [h for h in self.created if not self.delete(h)]


def console_allowlist(oci, instance_ids, deletable, captures):
    """Writes for console work: captures of our Micro with our names (at most `captures`),
    and deletes of console histories proven to be ours (`deletable`, a live set)."""
    count = [0]

    def own_capture(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        if not (body.get("instance_id") in instance_ids and body.get("display_name") in ch.OWN_NAMES
                and set(body) <= {"instance_id", "display_name"} and count[0] < captures):
            return False
        count[0] += 1
        return True

    def own_delete(kwargs):
        return (kwargs.get("path_params") or {}).get("instanceConsoleHistoryId") in deletable

    return {"capture_console_history": own_capture, "delete_console_history": own_delete}


def owned_b2(deploy, instance, histories):
    """Step B-2's own console histories: our tagged Micro, created by B-2, our name, B-2 window."""
    if instance.display_name != MICRO_NAME or (instance.freeform_tags or {}) != TAGS \
            or not ch.created_in(instance, ch.B2_WINDOW):
        return []
    return [h for h in histories if ch.owned(h, instance, ch.B2_WINDOW, names=(ch.HOSTKEYS_NAME,))]


def report_console(d, content, tail=True):
    facts = ch.console_facts(content)
    keys = parse_host_keys(content)
    seconds = facts["last_kernel_seconds"]
    d.row("콘솔 내용", f"{facts['bytes']} bytes · 마지막 커널 시각 "
                   f"{'%.0f초' % seconds if seconds is not None else '표시 없음'} · "
                   f"apt 진행 줄 {facts['apt_steps']}")
    d.row("cloud-init 단계", " → ".join(facts["stages"]) or "표시 없음")
    d.row("cloud-init 완료 표시", "Cloud-init v. %s finished · Up %s초" % (
        facts["finished"][0], facts["finished"][2]) if facts["finished"] else "없음")
    d.row("호스트 키 블록", f"oci-retry {'있음' if facts['ours_block'] else '없음'} · "
                      f"cloud-init {'있음' if facts['cloud_block'] else '없음'}")
    for kind, blob in keys:
        d.row("호스트 키 지문", f"{kind} {ch.fingerprint(blob)}")
    for line in facts["failures"]:
        d.row("실패 표시 줄", IP_RE.sub(r"\1.x.x", masked(line)))
    if tail:
        d.emit("- 콘솔 마지막 줄(OCID·IP 마스킹):\n```\n" + "\n".join(
            IP_RE.sub(r"\1.x.x", masked(line)) for line in ch.tail_lines(content)) + "\n```")
    return facts, keys


def console_cleanup(deploy, oci, sleep=time.sleep):
    """Delete Step B-2's 10 console histories (ownership proven), then capture once to read
    cloud-init's state, and delete that capture too. Nothing else is written."""
    d = deploy
    d.inventory()
    micro = d.facts.get("existing_micro") or []
    d.section("콘솔 기록 정리(B-2 소유분만)")
    if len(micro) != 1:
        d.stop(f"{MICRO_NAME}를 1대로 확인할 수 없습니다")
        return 1
    instance = d.read("인스턴스", lambda: d.compute.get_instance(micro[0].id).data)
    if instance is None:
        return 1
    console = Console(d, instance, sleep)
    histories = d.read("콘솔 기록 목록", console.histories)
    if histories is None:
        return 1
    mine = owned_b2(d, instance, histories)
    others = [h for h in histories if h not in mine]
    d.row("현재", f"{len(histories)}개 · B-2 소유 확인 {len(mine)}개 · 그 밖 {len(others)}개(삭제 안 함)")
    console.deletable.update(h.id for h in mine)
    write_guard(oci, console_allowlist(oci, {instance.id}, console.deletable, captures=1))
    failed = [h for h in mine if not console.delete(h.id)]
    d.row("B-2 기록 삭제", f"{len(mine) - len(failed)}개 완료 · 실패 {len(failed)}개")
    left = d.read("정리 후 목록", console.histories)
    if left is None:
        return 1
    d.row("정리 후", f"{len(left)}개")
    if failed or len(left) >= Console.MAX_STORED:
        d.stop("콘솔 기록을 줄이지 못해 확인용 캡처를 하지 않습니다")
        return 1
    d.section("cloud-init 확인용 캡처(1회, 읽은 뒤 삭제)")
    content = d.read("확인용 캡처", lambda: console.capture(ch.INSPECT_NAME))
    left = console.cleanup()
    d.row("확인용 캡처 삭제", "완료" if not left else f"남음 {len(left)}개")
    if content is None:
        return 1
    report_console(d, content)
    final = d.read("최종 목록", console.histories)
    if final is not None:
        d.row("최종 콘솔 기록", f"{len(final)}개")
    return 1 if d.stops or left else 0


# ---------------------------------------------------------------------- manual key recovery

def revoke_key(deploy, oci):
    """Remove oci-retry-ssh-keys from our Micro's metadata. The only write is that update.

    For a run killed before it could clean up (SIGKILL, lost runner): the Micro's keysync
    then removes the key from its file within 5 minutes."""
    d = deploy
    d.inventory()
    micro = d.facts.get("existing_micro") or []
    d.section("복구 메타데이터 키 회수")
    if len(micro) != 1:
        d.stop(f"{MICRO_NAME}를 1대로 확인할 수 없습니다")
        return 1
    instance = d.read("인스턴스", lambda: d.compute.get_instance(micro[0].id).data)
    if instance is None:
        return 1
    metadata = dict(instance.metadata or {})
    d.row("현재", f"{KEY_METADATA} {len(key_comments(metadata.get(KEY_METADATA)))}개 · "
                + (", ".join(key_comments(metadata.get(KEY_METADATA))) or "없음"))
    if KEY_METADATA not in metadata:
        d.row("결과", "지울 키 없음 · 변경 없음")
        return 0

    def removal_only(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        return ((kwargs.get("path_params") or {}).get("instanceId") == instance.id
                and set(body) == {"metadata"}
                and set(body["metadata"]) <= {"ssh_authorized_keys", "user_data"})
    write_guard(oci, {"update_instance": removal_only})
    metadata.pop(KEY_METADATA)
    done = d.read("메타데이터 갱신", lambda: d.compute.update_instance(
        instance.id, oci.core.models.UpdateInstanceDetails(metadata=metadata)).data)
    write_guard(oci, {})
    after = d.read("재확인", lambda: d.compute.get_instance(instance.id).data)
    if done is None or after is None or KEY_METADATA in (after.metadata or {}):
        d.stop("메타데이터 키가 남아 있습니다")
        return 1
    d.row("결과", "제거 확인 · Micro의 keysync가 5분 안에 키 파일에서도 삭제")
    return 0


# ---------------------------------------------------------------------- policy fix (one use)

FIX_POLICY = "fix-policy"


def statements_digest(statements):
    return hashlib.sha256(json.dumps(list(statements), ensure_ascii=False).encode()).hexdigest()


def policy_fix_plan(deploy):
    """(plan, policy), or (None, policy) with a stop or a 'nothing to do' row.

    The only change this plan can describe: in the one policy named oci-retry-micro, the
    `manage orm-jobs` statements become the planned one(s). Every other statement must
    already equal the plan character for character and stays as it is."""
    d = deploy
    d.section("정책 문장 교체 계획(읽기만)")
    policies = d.read("Policy", lambda: [p for p in pages(d.identity.list_policies, d.tenancy)
                                         if p.name == POLICY_NAME])
    if policies is None:
        return None, None
    if len(policies) != 1:
        d.stop(f"이름이 {POLICY_NAME}인 Policy가 {len(policies)}개입니다 · 1개여야 합니다")
        return None, None
    policy = policies[0]
    registered = [str(item) for item in policy.statements or []]
    planned = policy_statements(d.stack_id)
    jobs = [item for item in planned if " manage orm-jobs " in item]
    missing, extra = policy_diff(registered, d.stack_id)
    d.row("현재", f"{mask(policy.id)} · {policy.lifecycle_state} · 문장 {len(registered)}개(계획 {len(planned)}개)")
    if not missing and not extra and len(registered) == len(planned):
        d.row("결과", "교체할 것 없음 · 등록된 정책이 이미 계획과 같음")
        return None, policy
    kept = [item for item in planned if item not in jobs]
    rest = [item for item in registered if item not in extra]
    if policy.lifecycle_state != "ACTIVE" or missing != jobs or not extra \
            or sorted(rest) != sorted(kept) \
            or not all(" manage orm-jobs " in item for item in extra):
        d.stop("교체 조건이 아닙니다 · Job 문장 외의 문장이 계획과 다르거나 빠졌거나 더 있습니다 · "
               f"계획에 없는 문장 {len(extra)}개 · 등록되지 않은 계획 문장 {len(missing)}개")
        for item in extra:
            d.row("등록됐는데 계획에 없는 문장", masked(item))
        return None, policy
    for number, item in enumerate(extra, 1):
        d.row(f"교체 전 {number}", masked(item))
        for line in statement_difference(closest(item, jobs), item)[2]:
            d.row(f"차이 {number}", line)
    for number, item in enumerate(jobs, 1):
        d.row(f"교체 후 {number}", masked(item))
    d.row("그대로 두는 문장", f"{len(kept)}개 · 계획과 글자 단위로 같음")
    d.row("문장 수", f"{len(registered)}개 → {len(planned)}개")
    plan = {
        "mode": FIX_POLICY,
        "policy": {"id": policy.id, "name": POLICY_NAME, "compartment_id": d.tenancy},
        "before": {"count": len(registered), "sha256": statements_digest(registered)},
        "after": {"count": len(planned), "sha256": statements_digest(planned), "statements": planned},
        "replaced": [hashlib.sha256(item.encode()).hexdigest() for item in extra],
        "writes": ["update_policy:statements of this one policy (the planned 12, or the "
                   "recorded 12 again when the result cannot be confirmed)"],
        "never": ["change, add or remove any statement other than manage orm-jobs",
                  "any other policy", "a dynamic group", "a user",
                  "a limit or quota", "a name, description or compartment of the policy"],
        "one_use": "after this replacement the plan has nothing to do; using the mode again "
                   "needs a new approval",
        "code": code_digests(),
    }
    return plan, policy


def fix_policy(deploy, oci, approved=None):
    """Dry-run when `approved` is None. Otherwise replaces the two statements once, verifies
    all twelve, and puts the recorded statements back when that cannot be confirmed."""
    d = deploy
    plan, policy = policy_fix_plan(d)
    if plan is None:
        return (1 if d.stops else 0), None
    digest = plan_hash(plan)
    d.section("판정")
    if approved is None:
        d.row("결과", f"진행 가능 · 정책 1개의 Job 문장만 교체 · 문장 {plan['before']['count']}개 → "
                    f"{plan['after']['count']}개")
        d.row("plan_sha256", digest)
        return 0, digest
    if digest != approved:
        d.row("결과", f"거부 · 계획 해시 {digest}가 승인 해시와 다릅니다 · 아무것도 바꾸지 않음")
        return 1, digest
    before = [str(item) for item in policy.statements]
    planned = plan["after"]["statements"]
    d.row("되돌리기용 기록", f"현재 {len(before)}문장 · sha256 {plan['before']['sha256'][:16]} · "
                        "이 실행 안에 보관(값은 출력하지 않음)")

    def only_these(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        return ((kwargs.get("path_params") or {}).get("policyId") == policy.id
                and set(body) == {"statements"} and body["statements"] in (planned, before))

    def registered():
        return [str(item) for item in d.identity.get_policy(policy.id).data.statements or []]

    def send(statements):
        d.identity.update_policy(policy.id, oci.identity.models.UpdatePolicyDetails(
            statements=list(statements)))
    write_guard(oci, {"update_policy": only_these})
    result = "미확인"
    try:
        d.section("교체 실행")
        try:
            send(planned)
            now = registered()
        except Exception as error:
            # The answer may be lost after the change was applied: read, never send again.
            d.row("교체 요청", f"응답 확인 실패 · {error_detail(error)} · 등록 상태를 다시 읽음")
            try:
                now = registered()
            except Exception:
                now = None
        if now == planned:
            d.row("교체", f"확인 · 등록된 {len(now)}문장이 계획과 글자 단위로 같음")
            return 0, digest
        try:
            current = registered() if now is None else now
            if current == before:
                result = "원래 문장 그대로임(교체가 적용되지 않음)"
            else:
                send(before)
                result = "원래 문장으로 복구 확인" if registered() == before else "복구 확인 실패"
        except Exception as error:
            result = f"복구 확인 실패 · {error_detail(error)}"
        d.stop(f"정책 교체를 확인하지 못했습니다 · {result}")
        return 1, digest
    finally:
        write_guard(oci, {})


# ---------------------------------------------------------------------- Step B

def write_guard(oci, allowed):
    """Allow writes only for listed operations whose validator accepts the request kwargs."""
    base = oci.base_client.BaseClient
    original = getattr(base.call_api, "unguarded", base.call_api)

    def guarded(self, *args, **kwargs):
        method = str(kwargs.get("method", "")).upper()
        operation = kwargs.get("operation_name")
        if method in ("GET", "HEAD") or operation == "request_summarized_usages":
            return original(self, *args, **kwargs)
        check = allowed.get(operation)
        if check is None or not check(kwargs):
            raise ReadOnlyViolation(f"{method} {operation}")
        return original(self, *args, **kwargs)

    guarded.read_only_guard = False
    guarded.unguarded = original
    base.call_api = guarded


def body_dict(oci, body):
    """Request body without unset fields, recursively, so only what is sent is compared."""
    def prune(value):
        if isinstance(value, dict):
            return {k: prune(v) for k, v in value.items() if v is not None}
        if isinstance(value, list):
            return [prune(v) for v in value]
        return value
    return prune(oci.util.to_dict(body)) if body is not None else {}


LAUNCH_FIELDS = {"availability_domain", "compartment_id", "display_name", "shape",
                 "source_details", "create_vnic_details", "metadata", "instance_options",
                 "freeform_tags"}


class StepB:
    """Idempotent deployment steps. Every lookup uses OCI itself as the record of progress."""

    POLL = 10

    def __init__(self, deploy, requests, one_time_key, sleep=time.sleep):
        self.d, self.r, self.key, self.sleep = deploy, requests, one_time_key, sleep
        self.oci = deploy.oci
        self.resume = requests.get("mode") in EXISTING_MODES

    def spec(self):
        """(availability domain, subnet) the Micro must have, for either plan."""
        if self.resume:
            # The emergency stop names no subnet: it must not depend on the Stack's state.
            return self.r["instance"]["availability_domain"], self.r["instance"].get("subnet_id")
        b = self.r["launch_instance"]
        return b["availability_domain"], b["create_vnic_details"]["subnet_id"]

    def launch_body(self):
        body = copy.deepcopy(self.r["launch_instance"])
        body["metadata"]["ssh_authorized_keys"] = self.key
        return body

    def ensure_instance(self, retry_token):
        existing = self.d.facts.get("existing_micro") or []
        if self.resume:
            # Resume never creates: the approved plan names the one Micro to continue with.
            if len(existing) != 1 or existing[0].id != self.r["instance"]["id"]:
                raise Stop("재개 대상 Micro가 승인한 계획과 다릅니다(신규 생성 없음)")
            return existing[0].id, False
        if existing:
            raise Stop("기존 Micro가 있습니다 · 신규 배포 대신 resume 계획을 승인받아야 합니다")
        m = self.oci.core.models
        b = self.launch_body()
        details = m.LaunchInstanceDetails(
            availability_domain=b["availability_domain"], compartment_id=b["compartment_id"],
            display_name=b["display_name"], shape=b["shape"],
            source_details=m.InstanceSourceViaImageDetails(**b["source_details"]),
            create_vnic_details=m.CreateVnicDetails(**b["create_vnic_details"]),
            metadata=b["metadata"], freeform_tags=b["freeform_tags"],
            instance_options=m.InstanceOptions(**b["instance_options"]))
        instance = self.d.compute.launch_instance(details, opc_retry_token=retry_token).data
        return instance.id, True

    def wait_running(self, instance_id, limit=900):
        deadline = time.monotonic() + limit
        while True:
            instance = self.d.compute.get_instance(instance_id).data
            if instance.lifecycle_state == "RUNNING":
                return instance
            if instance.lifecycle_state not in ("PROVISIONING", "STARTING", "STOPPING") \
                    or time.monotonic() > deadline:
                raise Stop(f"인스턴스 상태 {instance.lifecycle_state}")
            self.sleep(self.POLL)

    def verify_instance(self, instance):
        ad, subnet = self.spec()
        if (instance.shape, instance.availability_domain, instance.display_name) != (
                MICRO_SHAPE, ad, MICRO_NAME) or (instance.freeform_tags or {}) != TAGS:
            raise Stop("인스턴스 사양이 계획과 다릅니다")
        attachments = [a for a in pages(self.d.compute.list_boot_volume_attachments,
                                        instance.availability_domain, instance.compartment_id,
                                        instance_id=instance.id)
                       if a.lifecycle_state == "ATTACHED"]
        if len(attachments) != 1:
            raise Stop("부트 볼륨 연결을 확인할 수 없습니다")
        boot = self.d.storage.get_boot_volume(attachments[0].boot_volume_id).data
        if boot.size_in_gbs != MICRO_BOOT_GB or boot.vpus_per_gb != MICRO_VPUS:
            raise Stop(f"부트 볼륨이 {boot.size_in_gbs} GB / VPU {boot.vpus_per_gb}입니다")
        vnics = [a for a in pages(self.d.compute.list_vnic_attachments, instance.compartment_id,
                                  instance_id=instance.id) if a.lifecycle_state == "ATTACHED"]
        if len(vnics) != 1:
            raise Stop("VNIC를 확인할 수 없습니다")
        vnic = self.d.network.get_vnic(vnics[0].vnic_id).data
        if (subnet is not None and vnic.subnet_id != subnet) or not vnic.public_ip:
            raise Stop("VNIC Subnet 또는 공인 IP가 계획과 다릅니다")
        return vnic.public_ip

    def set_access_keys(self, instance, keys):
        """Recovery path: the custom metadata key read by oci-retry-keysync on the Micro."""
        metadata = dict(instance.metadata or {})
        if keys:
            metadata[KEY_METADATA] = "\n".join(keys)
        else:
            metadata.pop(KEY_METADATA, None)
        details = self.oci.core.models.UpdateInstanceDetails(metadata=metadata)
        return self.d.compute.update_instance(instance.id, details).data

    def soft_reset(self, instance_id):
        return self.d.compute.instance_action(instance_id, "SOFTRESET").data

    def ensure_dynamic_group(self, instance_id, client):
        rule = f"ALL {{instance.id = '{instance_id}'}}"
        existing = self.d.facts.get("existing_group") or []
        if existing:
            if existing[0].matching_rule != rule:
                raise Stop("Dynamic Group 규칙이 다릅니다")
            return False
        g = self.r["dynamic_group"]
        group = self.oci.identity_domains.models.DynamicResourceGroup(
            schemas=g["schemas"], display_name=g["display_name"], description=g["description"],
            matching_rule=rule)
        client.create_dynamic_resource_group(dynamic_resource_group=group)
        return True

    def ensure_policy(self):
        if self.d.facts.get("existing_policy"):
            return False
        p = self.r["policy"]
        self.d.identity.create_policy(self.oci.identity.models.CreatePolicyDetails(
            compartment_id=p["compartment_id"], name=p["name"], description=p["description"],
            statements=p["statements"]))
        return True


def step_b_allowlist(oci, requests, one_time_key, instance_ids, deletable=None):
    """Validators binding each write to the approved plan. A resume plan has no launch."""
    resume = requests.get("mode") == "resume"
    verify = requests.get("mode") in NO_IAM_MODES
    deletable = deletable if deletable is not None else set()

    def same_launch(kwargs):
        launch = copy.deepcopy(requests["launch_instance"])
        launch["metadata"]["ssh_authorized_keys"] = one_time_key
        body = body_dict(oci, kwargs.get("body"))
        vnic = body.get("create_vnic_details", {})
        return (set(body) == LAUNCH_FIELDS
                and body.get("source_details") == launch["source_details"]
                and vnic == launch["create_vnic_details"]
                and body.get("shape") == launch["shape"]
                and body.get("display_name") == launch["display_name"]
                and body.get("availability_domain") == launch["availability_domain"]
                and body.get("compartment_id") == launch["compartment_id"]
                and body.get("source_details", {}).get("image_id")
                == launch["source_details"]["image_id"]
                and body.get("source_details", {}).get("boot_volume_size_in_gbs") == MICRO_BOOT_GB
                and body.get("source_details", {}).get("boot_volume_vpus_per_gb") == MICRO_VPUS
                and body.get("create_vnic_details", {}).get("subnet_id")
                == launch["create_vnic_details"]["subnet_id"]
                and body.get("metadata") == launch["metadata"]
                and body.get("freeform_tags") == TAGS
                and body.get("instance_options") == {"are_legacy_imds_endpoints_disabled": True})

    def keys_only(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        target = (kwargs.get("path_params") or {}).get("instanceId")
        metadata = body.get("metadata")
        return (target in instance_ids and set(body) == {"metadata"} and isinstance(metadata, dict)
                and set(metadata) <= {"ssh_authorized_keys", "user_data", KEY_METADATA}
                and metadata.get(KEY_METADATA, one_time_key) == one_time_key)

    def same_group(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        return (body.get("display_name") == DG_NAME and any(
            body.get("matching_rule") == f"ALL {{instance.id = '{i}'}}" for i in instance_ids))

    def same_policy(kwargs):
        body = body_dict(oci, kwargs.get("body"))
        return body.get("name") == POLICY_NAME and body.get("statements") == \
            requests["policy"]["statements"] and body.get("compartment_id") == \
            requests["policy"]["compartment_id"]

    allowed = {"update_instance": keys_only}
    if not verify:
        allowed.update({"create_dynamic_resource_group": same_group, "create_policy": same_policy})
    allowed.update(console_allowlist(oci, instance_ids, deletable,
                                     captures=len(requests["console"]["waits_s"])))
    if verify:
        return allowed
    if resume:
        resets = [0]

        def one_soft_reset(kwargs):
            query = kwargs.get("query_params") or {}
            target = (kwargs.get("path_params") or {}).get("instanceId")
            if target in instance_ids and query.get("action") == "SOFTRESET" \
                    and resets[0] < requests["recover"]["max"]:
                resets[0] += 1
                return True
            return False
        allowed["instance_action"] = one_soft_reset
    else:
        allowed["launch_instance"] = same_launch
    return allowed


def cloud_init_blocked(facts, keys, instance, now):
    """The Step B-2 signature: final stage started, never finished, no host keys, old enough."""
    created = getattr(instance, "time_created", None)
    old = created is not None and (now - created).total_seconds() > 20 * 60
    return bool(facts["final_started"] and not facts["finished"] and not keys and old)


class Deployment:
    """Step B in order. Each step is safe to repeat; OCI and the Micro are the only records."""

    # Stop well before the workflow's 90 minute job limit so the cleanup always runs.
    TIME_LIMIT = 70 * 60

    def __init__(self, deploy, requests, digest, key, remote=Remote, sleep=time.sleep,
                 instance_ids=None, deletable=None, clock=None, options=None):
        self.d, self.r, self.digest, self.key = deploy, requests, digest, key
        self.sleep, self.remote_class = sleep, remote
        self.clock = clock or core.utcnow
        self.step = StepB(deploy, requests, key.public, sleep)
        self.resume = self.step.resume
        self.ids = instance_ids if instance_ids is not None else set()
        self.deletable = deletable if deletable is not None else set()
        self.failures = []
        self.instance = self.remote = self.console = None
        self.metadata_set = self.connected = False
        self.reset_done = False
        self.started = time.monotonic()
        # Run inputs that are not part of the plan: Telegram values (never logged) and the
        # code the user read from the test message.
        self.options = options or {}
        self.results, self.check_output = {}, ""
        self.hardened = self.enable_sent = False
        self.activation_state = None
        self.host = {}

    def log(self, name, value):
        self.d.row(name, value)

    def stage(self, name):
        elapsed = int(time.monotonic() - self.started)
        if elapsed > self.TIME_LIMIT:
            raise Stop(f"실행 시간 한도 {self.TIME_LIMIT // 60}분을 넘어 중단합니다(정리는 진행)")
        self.d.section(f"단계 · {name} · 경과 {elapsed // 60}분 {elapsed % 60}초")

    def show(self, name, output, limit=4000):
        """Server output in the log, with certificates, keys, tokens, OCIDs and IPs masked."""
        self.d.emit(f"- {name}:\n```\n{dx.scrub(output, limit) or '(출력 없음)'}\n```")

    def warn(self, reason):
        self.failures.append(reason)
        self.d.emit(f"- **확인 필요** · {reason}")

    # -------------------------------------------------------------- steps

    def host_keys(self, instance):
        """Bounded captures with growing waits; each capture is deleted after it is read."""
        plan = self.r["console"]
        console = self.console = Console(self.d, instance, self.sleep, deletable=self.deletable)
        stored = console.histories()
        self.log("콘솔 기록(캡처 전)", f"{len(stored)}개 · 한도 {Console.MAX_STORED}")
        if len(stored) > plan["max_stored_before"]:
            raise Stop(f"콘솔 기록이 {len(stored)}개라 캡처 여유가 없습니다(소유가 확인된 것만 "
                       "정리할 수 있으므로 중단)")
        waits = list(plan["waits_s"])
        if "first_after_launch_s" in plan and instance.time_created is not None:
            age = (self.clock() - instance.time_created).total_seconds()
            waits[0] = max(0, int(plan["first_after_launch_s"] - age))
        for attempt, wait in enumerate(waits, 1):
            if wait:
                self.log(f"콘솔 캡처 {attempt}/{len(waits)}", f"{wait}초 대기 후 시도")
                self.sleep(wait)
            content = console.capture(plan["name"])
            facts = ch.console_facts(content)
            keys = parse_host_keys(content)
            self.log(f"콘솔 캡처 {attempt}/{len(waits)}",
                     f"cloud-init {' → '.join(facts['stages'][-1:]) or '?'} · "
                     f"완료 {'예' if facts['finished'] else '아니오'} · 호스트 키 {len(keys)}개 · "
                     "읽은 뒤 삭제")
            if keys:
                for kind, blob in keys:
                    self.log("호스트 키 지문", f"{kind} {ch.fingerprint(blob)}")
                return keys
            if "recover" in self.r and not self.reset_done and \
                    cloud_init_blocked(facts, keys, instance, self.clock()):
                self.recover(instance)
        raise Stop("직렬 콘솔에서 SSH 호스트 키를 확인하지 못했습니다(검증 없이 접속하지 않음)")

    def recover(self, instance):
        """One soft reboot of the same Micro to release the blocked cloud-init final stage."""
        recover = self.r["recover"]
        self.log("cloud-init 교착", "final 단계 시작 후 미완료 · 호스트 키 없음 → 소프트 재부팅 1회")
        self.reset_done = True
        self.step.soft_reset(instance.id)
        self.sleep(30)
        self.step.wait_running(instance.id)
        self.log("소프트 재부팅", f"RUNNING 복귀 · {recover['after_reboot_wait_s']}초 대기 후 캡처")
        self.sleep(recover["after_reboot_wait_s"])

    def harden(self, remote):
        """First thing after SSH connects: the expiry-aware keysync, installed and proven.

        From here on the server itself drops this run's key at its absolute expiry and never
        takes it from the metadata again, whatever happens to the runner."""
        data = (ROOT / KEYSYNC_FILE).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != self.r["code"][KEYSYNC_FILE]:
            raise Stop("keysync 파일이 승인 해시의 코드와 다릅니다")
        remote.check(f"sudo -n install -m 0755 -o root -g root /dev/stdin {KEYSYNC_PATH}", stdin=data)
        _, out = remote.check(f"sha256sum {KEYSYNC_PATH}")
        if out.decode(errors="replace").split()[:1] != [digest]:
            raise Stop("설치된 keysync의 해시가 승인한 코드와 다릅니다")
        _, out = remote.check(f"sudo -n {KEYSYNC_PATH} --selftest")
        if b"KEYSYNC_SELFTEST_OK" not in out:
            raise Stop("서버의 keysync 만료 자체 시험이 실패했습니다")
        remote.check("sudo -n systemctl start oci-retry-keysync.service")
        _, out = remote.check("systemctl is-enabled oci-retry-keysync.timer")
        if out.strip() != b"enabled":
            raise Stop("keysync 타이머가 켜져 있지 않습니다(재부팅 후 만료 정책 유지 불가)")
        stamp = self.key.comment.rsplit("-until-", 1)[-1].replace("T", "")
        files = "~/.ssh/authorized_keys /etc/ssh/oci-retry-keys/ubuntu"
        _, out = remote.check(f"cat {files} 2>/dev/null | grep -c '^expiry-time=\"{stamp}\" .* "
                              f"{self.key.comment}$' || true")
        _, bare = remote.check(f"cat {files} 2>/dev/null | grep ' {STALE_KEY_PREFIX}' | "
                               "grep -vc '^expiry-time=' || true")
        if out.strip() != b"1" or bare.strip() != b"0":
            raise Stop("일회용 키에 만료 시각이 적용되지 않았습니다")
        self.hardened = True
        self.log("서버 자체 만료", f"keysync 설치(sha256 일치)·자체 시험 통과·타이머 enabled · "
                              f"이번 키 만료 {stamp[:8]} {stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]} UTC"
                              "(sshd expiry-time) · 만료 없는 일회용 키 0개")

    def access_check(self, remote):
        """The new key works only through the keysync file; the stale B-2 key is removed."""
        _, out = remote.check("stat -c '%U:%G %a' /etc/ssh/oci-retry-keys /etc/ssh/oci-retry-keys/ubuntu")
        modes = out.decode(errors="replace").split()
        if modes != ["root:root", "755", "root:root", "644"]:
            raise Stop("복구 키 파일의 소유자·권한이 예상과 다릅니다")
        _, out = remote.check("ssh-keygen -lf /etc/ssh/oci-retry-keys/ubuntu")
        lines = [line for line in out.decode(errors="replace").splitlines() if line.strip()]
        mine = ch.fingerprint(self.key.public.split()[1])
        if len(lines) != 1 or mine not in lines[0]:
            raise Stop("복구 키 파일에 이번 실행의 키 1개만 있어야 합니다")
        _, out = remote.check("sudo -n sshd -T | grep -iE '^(authorizedkeysfile|passwordauthentication|"
                              "permitrootlogin) '")
        self.show("sshd 유효 설정", out)
        _, out = remote.run(f"grep -c ' {STALE_KEY_PREFIX}' ~/.ssh/authorized_keys")
        if out.strip() != b"0":
            raise Stop("~/.ssh/authorized_keys에 일회용 키가 남아 있습니다")
        self.log("접속 키", f"keysync 파일(root:root 644)에 이번 키 1개 · 지문 {mine} · "
                         "~/.ssh/authorized_keys의 일회용 키 0개(B-2 키는 keysync가 제거)")

    def boot_state(self, remote):
        """cloud-init result, dpkg state and the security-update path on the Micro."""
        code, output = remote.check("cloud-init status --wait --long", timeout=2700, ok=(0, 2))
        self.log("cloud-init", "완료" if code == 0 else "완료(복구 가능한 경고 포함)")
        if code == 2:
            self.show("cloud-init status", output)
        _, audit = remote.check("dpkg --audit")
        if audit.strip():
            remote.check("sudo -n dpkg --configure -a", timeout=1800)
            self.log("dpkg", "중단된 설정을 마무리함(dpkg --configure -a)")
        remote.check("dpkg-query -W git python3-venv ca-certificates unattended-upgrades")
        code, _ = remote.run("systemctl is-enabled --quiet unattended-upgrades.service")
        if code != 0:
            remote.check("sudo -n systemctl enable --now unattended-upgrades.service")
        _, timers = remote.check("systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer "
                                 "unattended-upgrades.service")
        _, pending = remote.check("apt-get -s -o Debug::NoLocking=1 upgrade | grep -c '^Inst' || true")
        self.log("보안 업데이트", f"unattended-upgrades·apt 타이머 "
                             f"{' / '.join(timers.decode(errors='replace').split())} · "
                             f"대기 중 업그레이드 {pending.decode(errors='replace').strip()}개")

    def install(self, remote):
        data, digests = bundle(ROOT, INSTALL_FILES)
        remote.check(f"rm -rf ~/{REMOTE_SRC} && mkdir -p ~/{REMOTE_SRC} && "
                     f"tar -xzf - -C ~/{REMOTE_SRC}", stdin=data, timeout=300)
        _, listing = remote.check(f"cd ~/{REMOTE_SRC} && sha256sum " + " ".join(INSTALL_FILES))
        if parse_sha256sum(listing) != digests:
            raise Stop("전송한 파일의 해시가 승인한 코드와 다릅니다")
        if any(digests[name] != self.r["code"][name] for name in INSTALL_FILES):
            raise Stop("설치 파일이 승인 해시의 코드와 다릅니다")
        self.log("코드 전송", f"{len(digests)}개 파일 · sha256 일치 · 릴리스 {self.r['micro_config']['release']}")
        _, output = remote.check(f"sudo -n bash ~/{REMOTE_SRC}/deploy/install.sh", timeout=2700)
        self.show("install.sh", output)

    def configure(self, remote, now):
        config = self.r["micro_config"]
        env = "".join(f"{key}={value}\n" for key, value in config["env"].items())
        env += "TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n"
        remote.check("sudo -n install -m 0600 -o root -g root /dev/stdin /etc/oci-retry/env",
                     stdin=env.encode())
        remote.check("sudo -n install -m 0640 -o root -g oci-retry /dev/stdin "
                     "/etc/oci-retry/target.json",
                     stdin=(json.dumps(config["target"], indent=1) + "\n").encode())
        self.log("OCI_TARGET·env", "기록(target.json 0640 root:oci-retry, env 0600 root, Telegram 비움)")
        month = now.strftime("%Y-%m")
        hours = self.d.facts.get("a1_hours")
        if month == config["approve_month"] and hours is not None:
            remote.check(f"sudo -n oci-retryctl approve {month} {hours['cpu']} {hours['gb']} --reviewed")
            self.log("무료 사용량 승인", f"{month} · OCPU {hours['cpu']}시간 · GB {hours['gb']}시간"
                                     "(이번 실행에서 다시 측정)")
        else:
            self.log("무료 사용량 승인", f"{month}은 승인 대상이 아니어서 기록하지 않음(별도 승인 필요)")
        code, output = remote.run("sudo -n oci-retryctl validate")
        self.log("설정 검증", "CONFIG_OK" if code == 0 else "확인 필요")
        if code != 0:
            self.show("validate", output)
        code, output = remote.run("systemctl is-enabled oci-retry.timer")
        if output.strip() == b"enabled":
            raise Stop("재시도 타이머가 켜져 있습니다")
        code, _ = remote.run("test -e /etc/oci-retry/activation.json")
        if code == 0:
            raise Stop("활성화 기록이 있습니다")
        self.log("자동 재시도", "타이머 꺼짐 · 활성화 기록 없음")

    def iam(self, instance_id):
        url = self.d.facts.get("domain_url")
        if not url:
            raise Stop("Default Identity Domain 주소가 없습니다")
        client = self.d.oci.identity_domains.IdentityDomainsClient(
            self.d.config, service_endpoint=url, **self.d.options)
        group = self.step.ensure_dynamic_group(instance_id, client)
        policy = self.step.ensure_policy()
        self.log("Dynamic Group", f"{DG_NAME} · {'생성' if group else '기존 규칙 일치'}")
        self.log("Policy", f"{POLICY_NAME} · {'생성' if policy else '기존 내용 일치'} · "
                           f"{len(self.r['policy']['statements'])}개 문장")

    def run_check(self, remote):
        """The read-only check, at most MAX_CHECK_RUNS times. Only an IAM-propagation or
        network failure is tried again; every other failure stops after the first run."""
        kind = "UNKNOWN"
        for attempt in range(1, dx.MAX_CHECK_RUNS + 1):
            started = time.monotonic()
            code, output = remote.run("sudo -n oci-retryctl check", timeout=420)
            unit = {}
            if not (code == 0 and b"CHECK_PASSED" in (output or b"")):
                _, shown = remote.run(dx.RESULT_COMMAND, timeout=30)
                unit = dx.parse_show(shown or b"")
            kind = dx.classify_check(code, output or b"", unit)
            retryable, meaning = dx.KINDS[kind]
            self.log(f"check 실행 {attempt}/{dx.MAX_CHECK_RUNS}",
                     f"exit {code} · {time.monotonic() - started:.0f}초 · {kind} · {meaning}"
                     + (f" · unit Result={unit.get('Result', '?')} "
                        f"ExecMainStatus={unit.get('ExecMainStatus', '?')}" if unit else ""))
            self.show(f"check 실행 {attempt} 출력", output or b"")
            if kind == "PASS":
                self.check_output = (output or b"").decode("utf-8", errors="replace")
                return "PASS", kind
            if not retryable:
                self.log("check 재시도", f"하지 않음 · {meaning}은 다시 실행해도 같으므로 진단 후 중단")
                break
            if attempt == dx.MAX_CHECK_RUNS:
                self.log("check 재시도", f"한도 {dx.MAX_CHECK_RUNS}회 도달 · 중단")
                break
            wait = dx.RETRY_WAITS[kind][attempt - 1]
            self.log("check 재시도", f"{meaning} · {wait}초 뒤 {attempt + 1}번째 실행")
            self.sleep(wait)
        return "FAIL", kind

    def diagnose(self, remote):
        """Read-only facts about how the check service ran. Collected whatever the check did."""
        self.stage("9-1 서버 진단(읽기 전용)")
        for label, command, timeout in dx.DIAGNOSTICS:
            try:
                code, output = remote.run(command, timeout=timeout)
            except Exception as error:
                self.log(f"진단 · {label}", f"수집 실패 · {error_detail(error)}")
                continue
            if code in (124, 255):
                self.log(f"진단 · {label}", f"수집 실패 · exit {code}")
                continue
            self.show(f"진단 · {label}", output or b"")

    def run_security(self, remote):
        code, output = remote.run("sudo -n oci-retryctl security", timeout=120)
        self.show("oci-retryctl security", output or b"")
        text = (output or b"").decode("utf-8", errors="replace")
        if code in (124, 255):
            return "NOT_RUN"
        section = text.split("메타데이터 접근", 1)[-1].split("##", 1)[0] if "메타데이터 접근" in text else ""
        return "PASS" if code == 0 and "차단됨" in section else "FAIL"

    def run_status(self, remote):
        """PASS when the status reads and shows one of the four operating states. Which
        state a run needs is judged by that run (activation needs DISABLED)."""
        code, output = remote.run("sudo -n oci-retryctl status", timeout=120)
        self.show("oci-retryctl status", output or b"")
        text = (output or b"").decode("utf-8", errors="replace")
        if code in (124, 255):
            return "NOT_RUN"
        found = re.search(r"^활성화 상태 · (\S+)", text, re.M)
        if found:
            self.activation_state = found.group(1)
        else:
            # A release from before the activation states: derive it from the timer line.
            timer = re.search(r"^재시도 타이머 · (\S+) · 활성화 기록 (.+)$", text, re.M)
            if timer:
                self.activation_state = "DISABLED" if (
                    timer.group(1) != "active" and timer.group(2).strip() == "없음") else "ACTIVE"
        return "PASS" if code == 0 and self.activation_state in VALID_STATES else "FAIL"

    def verify(self, remote):
        """check, security and status each run on their own; one failing does not skip the
        others. The run succeeds only when all three pass."""
        results = self.results = {"check": "NOT_RUN", "security": "NOT_RUN", "status": "NOT_RUN"}
        kind = "UNKNOWN"

        def failure(error):
            return f"FAIL({error if isinstance(error, (Stop, RemoteError)) else error_detail(error)})"
        try:
            results["check"], kind = self.run_check(remote)
        except Exception as error:
            results["check"] = failure(error)
        try:
            self.diagnose(remote)
        except Exception as error:
            self.log("진단", f"수집 중단 · {failure(error)}")
        for name, action in (("security", self.run_security), ("status", self.run_status)):
            try:
                results[name] = action(remote)
            except Exception as error:
                results[name] = failure(error)
        self.d.section("검증 결과(각각 독립 판정)")
        self.log("check", results["check"] + ("" if results["check"] == "PASS"
                                              else f" · {kind} · {dx.KINDS.get(kind, (0, '?'))[1]}"))
        self.log("security", results["security"] + " · 비인가 계정의 메타데이터 접근 차단")
        self.log("status", results["status"] + f" · 활성화 상태 {self.activation_state or '확인 불가'}")
        if any(value != "PASS" for value in results.values()):
            raise Stop("필수 검증을 모두 통과하지 못했습니다 · " + " · ".join(
                f"{name} {value}" for name, value in results.items()))

    # -------------------------------------------------------------- Telegram and activation

    def telegram_setup(self, remote):
        """Telegram values go from the runner's environment to the Micro over SSH stdin: never
        in a command line, a file in the repository or the log. Then one test message."""
        token = self.options.get("telegram_token") or ""
        chat = self.options.get("telegram_chat") or ""
        if not TOKEN_RE.fullmatch(token) or not CHAT_RE.fullmatch(chat):
            raise Stop("GitHub Secret TELEGRAM_BOT_TOKEN·TELEGRAM_CHAT_ID가 없거나 형식이 다릅니다")
        code, output = remote.run("sudo -n oci-retryctl telegram-set",
                                  stdin=f"{token}\n{chat}\n".encode(), timeout=60)
        self.show("telegram-set", output or b"")
        if code != 0 or b"TELEGRAM_SET \xc2\xb7" not in (output or b""):
            raise Stop("Telegram 설정을 서버에 기록하지 못했습니다")
        code, output = remote.run("sudo -n oci-retryctl validate", timeout=60)
        if code != 0:
            self.show("validate", output or b"")
            raise Stop("Telegram 설정 뒤 설정 검증이 실패했습니다")
        code, output = remote.run("sudo -n oci-retryctl telegram-test", timeout=60)
        self.show("telegram-test", output or b"")
        if code != 0 or b"TELEGRAM_TEST_SENT" not in (output or b""):
            raise Stop("시험 메시지 전송을 확인하지 못했습니다")
        self.log("Telegram", "설정 기록(env 0600 root) · 시험 메시지 1건 전송 · 받은 메시지의 6자리 "
                             "코드를 활성화 승인에 적어야 수신이 확인됩니다")

    def host_hardening(self, remote):
        """Before activation: rpcbind off when nothing uses NFS, and the env file still
        root-only after the Telegram values were written. No package is removed and no
        firewall rule is touched."""
        self.stage("10 서버 보안 보완")
        _, facts = remote.run(
            "echo NFS_MOUNTS=$(grep -cE '[[:space:]]nfs4?[[:space:]]' /proc/mounts); "
            "apt-cache rdepends --installed rpcbind 2>/dev/null | tail -n +3 | sort -u | tr -d ' ' "
            "| tr '\\n' ',' ; echo", timeout=60)
        text = (facts or b"").decode("utf-8", errors="replace")
        mounts = re.search(r"NFS_MOUNTS=(\d+)", text)
        users = text.split("\n", 1)[1].strip(", \n") if "\n" in text else ""
        if mounts and mounts.group(1) == "0":
            remote.run("sudo -n systemctl disable --now rpcbind.socket rpcbind.service", timeout=90)
            _, listening = remote.run("ss -H -lntu | grep -cE ':111[[:space:]]' || true", timeout=30)
            _, units = remote.run("systemctl is-active rpcbind.socket rpcbind.service; "
                                  "systemctl is-enabled rpcbind.socket rpcbind.service; true",
                                  timeout=30)
            closed = (listening or b"").strip() == b"0"
            self.host["rpcbind"] = closed
            self.log("포트 111", f"NFS 마운트 0개 · rpcbind 의존 패키지 {users or '없음'} · "
                               "rpcbind.socket·service 비활성화 · "
                               + ("수신 종료 확인" if closed else "아직 수신 중")
                               + " · 상태 " + "/".join((units or b"").decode(errors="replace").split()))
        else:
            self.host["rpcbind"] = bool(mounts)  # in use: left on, which is a valid outcome
            self.log("포트 111", f"NFS 마운트 {mounts.group(1) if mounts else '확인 불가'}개 · "
                               "사용 중일 수 있어 rpcbind를 끄지 않음")
        _, mode = remote.run("sudo -n stat -c '%a %U:%G' /etc/oci-retry/env", timeout=30)
        readable, _ = remote.run("sudo -n runuser -u oci-retry -- test -r /etc/oci-retry/env",
                                 timeout=30)
        _, names = remote.run(
            "sudo -n awk -F= '/^TELEGRAM_[A-Z_]+=/ {print $1 \"=\" ($2 == \"\" ? \"<empty>\" : "
            "\"<set>\")}' /etc/oci-retry/env", timeout=30)
        self.host["env"] = (mode or b"").strip() == b"600 root:root" and readable == 1
        self.log("env 파일", f"{(mode or b'?').decode(errors='replace').strip()} · 서비스 계정 직접 읽기 "
                           f"{'차단' if readable == 1 else '가능 또는 확인 불가'} · "
                           + " ".join(dx.scrub(names or b"").split()))

    def activation_gates(self, remote, now):
        """Every condition for turning the retry timer on, each with its evidence."""
        gates = []

        def add(name, ok, evidence):
            gates.append((name, bool(ok), evidence))
        add("승인 해시·기존 Micro 대상", True,
            f"plan {self.digest[:12]}… · {mask(self.instance.id)}")
        for name in ("check", "security", "status"):
            add(f"{name} PASS", self.results.get(name) == "PASS", self.results.get(name, "NOT_RUN"))
        add("활성화 상태 DISABLED", self.activation_state == "DISABLED",
            f"status: {self.activation_state or '확인 불가'}")
        flag = self.d.env.get("OCI_RETRY_ENABLED", "")
        add("GitHub 기반 재시도 꺼짐", flag != "true", f"저장소 변수 OCI_RETRY_ENABLED {flag or '없음'}")
        for name, ok, evidence in dx.check_gates(self.check_output, now.strftime("%Y-%m")):
            add(name, ok, evidence)
        add("OCI 비용·무료 한도", not self.d.stops and "a1_hours" in self.d.facts,
            "사전 검증 통과(청구 예정 0·미납 청구서 없음·A1 없음·스토리지 한도 안)")
        code_in = self.options.get("telegram_code") or ""
        if code_in:
            _, output = remote.run("sudo -n oci-retryctl telegram-verify",
                                   stdin=(code_in + "\n").encode(), timeout=60)
            self.show("telegram-verify", output or b"")
        code, output = remote.run("sudo -n oci-retryctl telegram-status", timeout=60)
        add("Telegram 수신 확인", code == 0 and b"TELEGRAM_VERIFIED" in (output or b""),
            dx.scrub(output or b"", 120) or "출력 없음")
        add("일회용 SSH 키 서버 만료", self.hardened, "keysync 설치·자체 시험·만료 시각 적용 확인")
        add("env 파일 root 전용", self.host.get("env"), "600 root:root · 서비스 계정 읽기 차단")
        add("포트 111 정리", self.host.get("rpcbind"), "수신 종료 또는 NFS 사용 중")
        for name, ok, evidence in gates:
            self.log(f"조건 · {name}", f"{'충족' if ok else '미충족'} · {evidence}")
        missing = [name for name, ok, _ in gates if not ok]
        if missing:
            raise Stop("활성화 조건 미충족 · " + ", ".join(missing) + " · 활성화하지 않음")
        return gates

    def rollback(self, remote, reason):
        code, output = remote.run("sudo -n oci-retryctl disable", timeout=120)
        _, enabled = remote.run("systemctl is-enabled oci-retry.timer", timeout=30)
        _, active = remote.run("systemctl is-active oci-retry.timer", timeout=30)
        off = code == 0 and (enabled or b"").strip() != b"enabled" \
            and (active or b"").strip() != b"active"
        self.log("활성화 되돌림", f"{reason} · oci-retryctl disable · "
                 + ("타이머 꺼짐 확인" if off else "확인 실패"))
        if not off:
            self.warn("자동 재시도 되돌림을 확인하지 못했습니다 · 서버 상태 확인 필요")
        return off

    def activation_facts(self, remote):
        """The server's own answer about the timer and the activation state. `state` is None
        when the server could not be asked."""
        facts = {}
        for name, command in (("enabled", "systemctl is-enabled oci-retry.timer"),
                              ("timer", "systemctl is-active oci-retry.timer"),
                              ("service", "systemctl is-active oci-retry.service")):
            code, answer = remote.run(command, timeout=30)
            facts[name] = None if code in (124, 255) else \
                (answer or b"").decode("utf-8", errors="replace").strip()
        code, answer = remote.run("sudo -n oci-retryctl activation-state", timeout=60)
        found = re.search(r"ACTIVATION_STATE · (\S+)",
                          (answer or b"").decode("utf-8", errors="replace"))
        facts["state"] = found.group(1) if code == 0 and found else None
        return facts

    def activate(self, remote, now):
        """DISABLED -> PENDING_ACTIVATION -> ACTIVE.

        While pending the server calls OCI for nothing, and it turns the timer off by itself
        when nobody confirms in time. This run never starts a Plan or an Apply, and it sends
        the confirmation exactly once: when the answer is lost it asks the server for its
        state instead of confirming again."""
        self.host_hardening(remote)
        self.stage("11 활성화 조건")
        self.activation_gates(remote, now)
        self.stage("12 미확정 활성화(PENDING_ACTIVATION)")
        wait = boundary_wait(self.clock())
        if wait:
            self.log("대기", f"{wait}초 · 타이머 경계(:00/:20/:40 UTC) 직전·직후에는 켜지 않음")
            self.sleep(wait)
        self.enable_sent = True
        code, output = remote.run("sudo -n oci-retryctl enable --github-disabled", timeout=120)
        self.show("oci-retryctl enable", output or b"")
        pending = self.activation_facts(remote)
        running = pending["service"] in ("active", "activating")
        self.log("미확정 상태", f"상태 {pending['state'] or '확인 불가'} · 타이머 {pending['timer']} · "
                             f"재시도 서비스 {pending['service']}")
        if code != 0 or pending["state"] != "PENDING_ACTIVATION" or pending["timer"] != "active" \
                or running:
            self.rollback(remote, "미확정 상태 확인 실패")
            raise Stop("미확정 활성화를 확인하지 못해 되돌렸습니다")
        self.stage("13 활성화 확정(ACTIVE)")
        code, output = remote.run("sudo -n oci-retryctl confirm-activation", timeout=120)
        self.show("oci-retryctl confirm-activation", output or b"")
        lost = code in (124, 255)
        facts = self.activation_facts(remote)   # asked once; the confirmation is never re-sent
        if facts["state"] is None:
            raise Stop("확정 응답과 서버 상태를 확인하지 못했습니다 · 확정을 다시 보내지 않음 · "
                       "미확정이면 서버가 만료 시각에 스스로 타이머를 끕니다")
        active = (facts["state"] == "ACTIVE" and facts["enabled"] == "enabled"
                  and facts["timer"] == "active"
                  and facts["service"] not in ("active", "activating") and (code == 0 or lost))
        self.log("확정 후 상태", f"상태 {facts['state']} · 타이머 {facts['enabled']}/{facts['timer']} · "
                              f"재시도 서비스 {facts['service']}"
                              + (" · 확정 응답 유실 → 서버 상태를 직접 확인" if lost else ""))
        if not active:
            self.rollback(remote, "확정 실패 또는 확정 후 확인 실패")
            raise Stop("활성화를 확정하지 못해 되돌렸습니다")
        _, status = remote.run("sudo -n oci-retryctl status", timeout=120)
        self.show("oci-retryctl status(활성화 후)", status or b"")
        self.log("자동 재시도", "ACTIVE 확정 · 첫 실행은 다음 :00/:20/:40(UTC) 경계에서 타이머가 시작 · "
                             "이 실행이 시작한 Plan·Apply 없음")

    # -------------------------------------------------------------- remote stop

    def deactivate(self, remote):
        """Emergency stop. Uses only commands every installed release has, and needs no
        check, Telegram or approval. Jobs OCI has already accepted are not cancelled."""
        code, output = remote.run("sudo -n oci-retryctl disable", timeout=120)
        self.show("oci-retryctl disable", output or b"")
        def running():
            _, service = remote.run("systemctl is-active oci-retry.service", timeout=30)
            return (service or b"").strip() in (b"active", b"activating")
        # The timer is off now, so no new run starts. A run already going is let finish on its
        # own (the unit stops it at 15 minutes anyway): cutting it leaves the unit failed and
        # a half-done record (2026-12-03: a Plan record that later held activation back).
        waited = 0
        busy = running()
        while busy and waited < DEACTIVATE_WAIT_S:
            self.sleep(DEACTIVATE_POLL_S)
            waited += DEACTIVATE_POLL_S
            busy = running()
        if busy:
            stop_code, stopped = remote.run("sudo -n oci-retryctl stop-now", timeout=120)
            self.show("oci-retryctl stop-now", stopped or b"")
            self.log("진행 중이던 실행", f"{waited}초 기다려도 끝나지 않아 종료 요청(exit {stop_code}) · "
                                  "새 Plan·Apply를 제출하지 못하게 함 · 이미 OCI에 접수된 Job은 취소되지 않음")
        elif waited:
            self.log("진행 중이던 실행", f"스스로 끝남 · {waited}초 기다림 · 기록 정상 저장 · "
                                  "이미 OCI에 접수된 Job은 취소되지 않음")
        else:
            self.log("진행 중이던 실행", "없음")
        answers = {}
        for name, command in (("enabled", "systemctl is-enabled oci-retry.timer"),
                              ("timer", "systemctl is-active oci-retry.timer"),
                              ("service", "systemctl is-active oci-retry.service"),
                              ("record", "sudo -n test -e /etc/oci-retry/activation.json; "
                                         "echo ACTIVATION_RECORD=$?")):
            run_code, answer = remote.run(command, timeout=30)
            answers[name] = None if run_code in (124, 255) else \
                (answer or b"").decode("utf-8", errors="replace").strip()
        _, status = remote.run("sudo -n oci-retryctl status", timeout=120)
        self.show("oci-retryctl status(중단 후)", status or b"")
        stopped = (code == 0 and answers["enabled"] not in (None, "enabled")
                   and answers["timer"] not in (None, "active")
                   and answers["service"] not in (None, "active", "activating")
                   and answers["record"] == "ACTIVATION_RECORD=1")
        self.log("중단 검증", f"타이머 {answers['enabled']}/{answers['timer']} · 재시도 서비스 "
                           f"{answers['service']} · 활성화 기록 "
                           f"{'없음' if answers['record'] == 'ACTIVATION_RECORD=1' else '있음 또는 확인 불가'}")
        self.stack_jobs()
        if not stopped:
            raise Stop("원격 중단을 확인하지 못했습니다")
        self.log("원격 중단", "DISABLED 확인 · 새 Plan·Apply는 제출되지 않음")

    def stack_jobs(self):
        """Read-only: Resource Manager jobs still in progress. They are reported, never
        cancelled; a failed read does not undo the stop."""
        try:
            jobs = [j for j in pages(self.d.rm.list_jobs, stack_id=self.d.stack_id,
                                     sort_by="TIMECREATED", sort_order="DESC")
                    if j.lifecycle_state in core.ACTIVE]
        except Exception as error:
            self.log("진행 중인 OCI Job", f"미확인 · {error_detail(error)} · OCI 콘솔에서 확인 필요")
            return
        self.log("진행 중인 OCI Job", f"{len(jobs)}건" + (
            " · 타이머를 꺼도 취소되지 않고 OCI에서 끝까지 진행됩니다" if jobs else ""))
        for job in jobs[:5]:
            self.log("Job", f"{job.operation} · {job.lifecycle_state} · "
                            f"{core.time_pair(job.time_created)} · {masked(str(job.display_name))}")

    # -------------------------------------------------------------- update of a live Micro

    def update_facts(self, remote):
        """What an update must not change, as the server reports it. A value is None when it
        could not be read; nothing is then assumed about it."""
        facts = self.activation_facts(remote)

        def answer(command, timeout=30):
            code, out = remote.run(command, timeout=timeout)
            return None if code != 0 else (out or b"").decode("utf-8", errors="replace").strip()
        links = (answer(f"readlink -f {PREFIX}/current {PREFIX}/venv") or "").split()
        facts["release"], facts["venv"] = (links + [None, None])[:2]
        listing = answer("sudo -n sha256sum " + " ".join(KEPT_RECORDS) + " 2>/dev/null; true")
        facts["records"] = None if listing is None else {
            line.split()[-1]: line.split()[0] for line in listing.splitlines()
            if re.fullmatch(r"[0-9a-f]{64}\s+\S+", line.strip())}
        facts["env"] = answer("sudo -n stat -c '%a %U:%G %s' /etc/oci-retry/env")
        try:
            state = json.loads(answer("sudo -n cat /var/lib/oci-retry/state.json") or "")
        except ValueError:
            state = None
        facts["halt"] = state.get("halt") if isinstance(state, dict) else None
        pending = state.get("pending") if isinstance(state, dict) else None
        facts["pending"] = "확인 불가" if not isinstance(state, dict) else "없음" if not pending else (
            f"{pending.get('operation')} · {'Job ID 있음' if pending.get('id') else 'Job ID 없음'} · "
            f"{str(pending.get('time', ''))[:16]} UTC")
        code, out = remote.run(dx.CODE_COMMAND, timeout=60)
        facts["code"] = dx.code_matches(out or b"", self.r["code"]) if code == 0 else None
        return facts

    def jobs_in_progress(self):
        jobs = [j for j in pages(self.d.rm.list_jobs, stack_id=self.d.stack_id,
                                 sort_by="TIMECREATED", sort_order="DESC")
                if j.lifecycle_state in core.ACTIVE]
        return len(jobs)

    def update(self, remote):
        """Program update without disturbing a retry that may be ACTIVE.

        Being between two timer ticks is not what keeps a run and the installation apart. The
        installation starts only while the retry service is idle and no Stack job is in
        progress; install.sh then takes the same lock every run takes and holds it to its
        end, so a run that starts meanwhile finds the lock held and ends without reading state
        or calling OCI. The release and the environment are switched by one atomic rename
        each, so no run can load a half-installed program."""
        self.stage("5 갱신 전 상태(바꾸지 않고 기록)")
        before = self.update_facts(remote)
        outside = None if before["code"] is None else all(
            same for name, same in before["code"] if not name.startswith("scripts/"))
        self.log("갱신 전", f"활성화 상태 {before['state'] or '확인 불가'} · 타이머 {before['enabled']}/"
                         f"{before['timer']} · 재시도 서비스 {before['service']} · HALT "
                         f"{before['halt'] or '없음'} · 대기 요청 {before['pending']}")
        self.log("갱신 전 릴리스", f"{(before['release'] or '확인 불가').rsplit('/', 1)[-1]} · 가상환경 "
                              f"{(before['venv'] or '확인 불가').rsplit('/', 1)[-1]} · 릴리스 밖 파일"
                              f"(oci-retryctl·unit) {'저장소와 같음' if outside else '다름 또는 확인 불가'}")
        unknown = [name for name in ("state", "enabled", "timer", "service", "release", "venv",
                                     "records", "env") if before[name] is None]
        missing = [] if unknown else [path for path in KEPT_RECORDS[1:] if path not in before["records"]]
        if before["state"] != "DISABLED" and not unknown and KEPT_RECORDS[0] not in before["records"]:
            missing.append(KEPT_RECORDS[0])
        if unknown or missing or before["pending"] == "확인 불가":
            raise Stop("갱신 전 상태를 모두 읽지 못했습니다 · 아무것도 바꾸지 않음 · "
                       + ", ".join(unknown + missing or ["상태 파일"]))
        self.log("대기 요청 처리", "기록을 고치지 않음 · 갱신된 실행기가 기존 규칙으로 처리(OCI에 없는 Plan "
                               "요청은 30분 뒤 해제, Apply 요청은 해제하지 않음)")
        wait = boundary_wait(self.clock())
        if wait:
            self.log("대기", f"{wait}초 · 타이머 경계(:00/:20/:40 UTC) 직전에는 시작하지 않음(보조 장치)")
            self.sleep(wait)
        _, service = remote.run("systemctl is-active oci-retry.service", timeout=30)
        service = (service or b"").decode("utf-8", errors="replace").strip()
        active = self.jobs_in_progress()
        self.log("갱신 직전", f"재시도 서비스 {service or '확인 불가'} · 진행 중 Stack Job {active}건")
        # "failed" is a stopped unit too: deactivate stops a run that was in progress, and
        # systemd then keeps the unit failed until it starts again. install.sh holds the run lock.
        if service not in STOPPED_SERVICE or active:
            raise Stop("재시도가 실행 중이거나 진행 중인 Stack Job이 있습니다 · 아무것도 바꾸지 않음")
        try:
            self.stage("6 설치(install.sh가 실행 잠금을 쥔 채 진행 · 설정·IAM 변경 없음)")
            self.install(remote)
            self.stage("9 점검")
            self.verify(remote)
            self.stage("10 갱신 후 보존 확인")
            after = self.update_facts(remote)
            expected = f"{PREFIX}/releases/{self.r['micro_config']['release']}"
            problems = [name for name in ("state", "enabled", "timer", "records", "env")
                        if after[name] is None or after[name] != before[name]]
            if after["release"] != expected:
                problems.append("release")
            if after["code"] is None or not all(same for _, same in after["code"]):
                problems.append("code")
            self.log("갱신 후", f"활성화 상태 {after['state'] or '확인 불가'} · 타이머 {after['enabled']}/"
                             f"{after['timer']} · 릴리스 {(after['release'] or '?').rsplit('/', 1)[-1]} · "
                             f"승인·활성화·대상 기록 {'변경 없음' if 'records' not in problems else '변경됨'} · "
                             f"서버 코드 {'저장소와 같음' if 'code' not in problems else '다름 또는 확인 불가'} · "
                             f"대기 요청 {after['pending']}")
            if problems:
                raise Stop("갱신 후 상태가 갱신 전과 다르거나 확인되지 않습니다 · " + ", ".join(problems))
        except (Stop, RemoteError) as error:
            self.restore(remote, before, outside, str(error))
            raise
        self.log("프로그램 갱신", "완료 · 활성화 상태와 타이머 그대로 · 이 실행이 시작한 재시도·Plan·Apply 없음 · "
                              "새 프로그램은 다음 예약 실행부터 동작")

    @staticmethod
    def restore_script(release, venv, prefix=PREFIX, lock=RUN_LOCK):
        """Switches the release and the environment back, each by one atomic rename, while
        holding the lock every run takes. Fails without changing anything when a run holds it."""
        return (f"sudo -n flock -n {lock} sh -c '"
                f"ln -sfn releases/{release} {prefix}/.current.new && "
                f"mv -Tf {prefix}/.current.new {prefix}/current && "
                f"ln -sfn venvs/{venv} {prefix}/.venv.new && "
                f"mv -Tf {prefix}/.venv.new {prefix}/venv'")

    def restore(self, remote, before, outside, reason):
        """After a failed update: the previous release and environment, switched back under
        the run lock. When that cannot be done or confirmed, the retry is stopped instead."""
        self.d.section("갱신 실패 처리 · " + reason[:120])
        release = re.fullmatch(rf"{PREFIX}/releases/([0-9a-f]{{12}})", before.get("release") or "")
        venv = re.fullmatch(rf"{PREFIX}/venvs/([0-9a-f]{{12}})", before.get("venv") or "")
        restored = False
        try:
            def links():
                _, out = remote.run(f"readlink -f {PREFIX}/current {PREFIX}/venv", timeout=30)
                return (out or b"").decode("utf-8", errors="replace").split()
            wanted = [before.get("release"), before.get("venv")]
            if links() == wanted:
                restored = True
                self.log("이전 버전", "그대로임(프로그램이 바뀌기 전에 중단됨)")
            elif release and venv and outside:
                script = self.restore_script(release.group(1), venv.group(1))
                for _ in range(3):
                    code, _out = remote.run(script, timeout=60)
                    if code == 0:
                        break
                    self.sleep(20)    # the lock is held by a run: it lets go within its limit
                restored = links() == wanted
                self.log("이전 버전 복구", "확인 · 실행 잠금을 쥔 채 전환" if restored else "확인 실패")
            else:
                self.log("이전 버전 복구", "불가 · 이전 릴리스를 특정할 수 없거나 릴리스 밖 파일이 바뀌는 갱신")
            if not restored:
                self.rollback(remote, "이전 버전 복구를 확인하지 못함 · 안전 중단")
        except Exception as error:
            self.warn(f"복구와 안전 중단을 모두 확인하지 못했습니다 · {error_detail(error)} · 서버 상태 확인 필요")
            return
        self.warn("프로그램 갱신 실패 · " + ("이전 버전으로 복구됨 · 활성화 상태 유지" if restored
                                        else "자동 재시도를 껐음(재활성화 필요)"))

    # -------------------------------------------------------------- halt release

    def clear_halt(self, remote):
        """Releases a PERMISSION_ERROR halt and nothing else. It starts no run: the timer's
        next tick decides what happens, with the pending record exactly as it was."""
        self.stage("6 해제 전 상태(바꾸지 않고 기록)")
        before = self.update_facts(remote)
        self.log("해제 전", f"활성화 상태 {before['state'] or '확인 불가'} · 타이머 {before['enabled']}/"
                         f"{before['timer']} · 재시도 서비스 {before['service']} · HALT "
                         f"{before['halt'] or '없음'} · 대기 요청 {before['pending']}")
        unknown = [name for name in ("state", "enabled", "timer", "service", "release", "records",
                                     "env") if before[name] is None]
        if unknown or before["pending"] == "확인 불가":
            raise Stop("해제 전 상태를 모두 읽지 못했습니다 · 아무것도 바꾸지 않음 · "
                       + ", ".join(unknown or ["상태 파일"]))
        if before["halt"] != CLEARABLE_HALT:
            raise Stop(f"HALT 사유가 {before['halt'] or '없음'}입니다 · {CLEARABLE_HALT}일 때만 해제 · "
                       "아무것도 바꾸지 않음")
        wait = boundary_wait(self.clock())
        if wait:
            self.log("대기", f"{wait}초 · 타이머 경계(:00/:20/:40 UTC) 직전에는 해제하지 않음")
            self.sleep(wait)
        _, service = remote.run("systemctl is-active oci-retry.service", timeout=30)
        service = (service or b"").decode("utf-8", errors="replace").strip()
        active = self.jobs_in_progress()
        self.log("해제 직전", f"재시도 서비스 {service or '확인 불가'} · 진행 중 Stack Job {active}건")
        if service != "inactive" or active:
            raise Stop("재시도가 실행 중이거나 진행 중인 Stack Job이 있습니다 · 아무것도 바꾸지 않음")
        self.stage("7 HALT 해제")
        code, output = remote.run("sudo -n oci-retryctl clear-halt --yes", timeout=60)
        self.show("oci-retryctl clear-halt", output or b"")
        after = self.update_facts(remote)
        changed = [name for name in ("state", "enabled", "timer", "release", "venv", "records", "env",
                                     "pending") if after[name] is None or after[name] != before[name]]
        # The activation state reads HALTED while halted and ACTIVE once released.
        if "state" in changed and (before["state"], after["state"]) == ("HALTED", "ACTIVE"):
            changed.remove("state")
        self.log("해제 후", f"활성화 상태 {after['state'] or '확인 불가'} · 타이머 {after['enabled']}/"
                         f"{after['timer']} · HALT {after['halt'] or '없음'} · 대기 요청 "
                         f"{after['pending']} · 승인·활성화·대상 기록 "
                         f"{'변경 없음' if 'records' not in changed else '변경됨 또는 확인 불가'}")
        if code != 0 or after["halt"] or after["pending"] == "확인 불가" or changed:
            raise Stop("HALT 해제를 확인하지 못했습니다 · " + (", ".join(changed) or f"exit {code}"))
        self.log("HALT 해제", f"완료 · {CLEARABLE_HALT} 해제 · 대기 요청과 기록 그대로 · 이 실행이 시작한 "
                            "재시도·Plan·Apply 없음 · 다음 동작은 예약 실행이 결정")

    # -------------------------------------------------------------- pending release

    def server_state(self, remote):
        code, out = remote.run("sudo -n cat /var/lib/oci-retry/state.json", timeout=30)
        try:
            state = json.loads((out or b"").decode("utf-8", errors="replace")) if code == 0 else None
        except ValueError:
            state = None
        return state if isinstance(state, dict) else None

    def release_pending(self, remote):
        """One use. Removes the pending record of an Apply request OCI never accepted, on a
        DISABLED Micro, after OCI itself shows that nothing of it exists. Everything else on
        the server must read the same afterwards; it starts nothing and enables nothing."""
        self.stage("6 해제 전 상태(바꾸지 않고 기록)")
        before = self.update_facts(remote)
        state = self.server_state(remote)
        self.log("해제 전", f"활성화 상태 {before['state'] or '확인 불가'} · 타이머 {before['enabled']}/"
                         f"{before['timer']} · 재시도 서비스 {before['service']} · HALT "
                         f"{before['halt'] or '없음'} · 대기 요청 {before['pending']}")
        unknown = [name for name in ("state", "enabled", "timer", "service", "release", "records",
                                     "env") if before[name] is None]
        if unknown or state is None or before["pending"] == "확인 불가":
            raise Stop("해제 전 상태를 모두 읽지 못했습니다 · 아무것도 바꾸지 않음 · "
                       + ", ".join(unknown or ["상태 파일"]))
        if (before["state"] != "DISABLED" or before["timer"] == "active"
                or before["enabled"] == "enabled" or before["service"] not in STOPPED_SERVICE):
            raise Stop("서버가 DISABLED이고 타이머와 재시도 서비스가 멈춰 있을 때만 해제합니다 · "
                       "아무것도 바꾸지 않음")
        pending = state.get("pending")
        name = pending.get("name") if isinstance(pending, dict) else None
        operation = pending.get("operation") if isinstance(pending, dict) else None
        if (operation not in ("APPLY", "PLAN") or (operation == "APPLY" and pending.get("id"))
                or pending.get("external")
                or not re.fullmatch(re.escape(core.MICRO_PREFIX) + r"[0-9a-f-]{36}", str(name))):
            raise Stop("Job ID가 없는 APPLY 또는 PLAN 대기 요청이 아닙니다 · 아무것도 바꾸지 않음")
        self.log("대기 요청", f"{operation} · 생성 {str(pending.get('time', ''))[:19]} UTC · Plan "
                          f"{core.tail(pending.get('plan_id') or pending.get('id'))} · 오류 "
                          f"{pending.get('error') or '기록 없음'}")
        self.stage("7 OCI 직접 확인(읽기 전용)")
        jobs = list(pages(self.d.rm.list_jobs, stack_id=self.d.stack_id,
                          sort_by="TIMECREATED", sort_order="DESC"))
        named = [j for j in jobs if j.display_name == name]
        if operation == "PLAN":
            # A finished Plan job of that name is what a Plan request leaves; it creates nothing.
            named = [j for j in named if j.operation != "PLAN" or j.lifecycle_state in core.ACTIVE]
        active = [j for j in jobs if j.lifecycle_state in core.ACTIVE]
        arm = [i for i in pages(self.d.compute.list_instances, self.d.tenancy)
               if i.lifecycle_state != "TERMINATED" and i.shape == core.SHAPE]
        self.log("OCI", f"그 이름의 Job {len(named)}건 · 진행 중 Stack Job {len(active)}건 · "
                        f"A1 인스턴스 {len(arm)}개")
        if named or active or arm:
            raise Stop("OCI에 그 이름의 Job, 진행 중인 Job 또는 A1 인스턴스가 있습니다 · "
                       "아무것도 바꾸지 않음")
        self.stage("8 대기 요청 해제")
        code, output = remote.run(f"sudo -n oci-retryctl release-pending --yes --name {name}",
                                  timeout=60)
        self.show("oci-retryctl release-pending", output or b"")
        after = self.update_facts(remote)
        now = self.server_state(remote)
        changed = [key for key in ("state", "enabled", "timer", "service", "release", "venv",
                                   "records", "env")
                   if after[key] is None or after[key] != before[key]]
        if after["halt"] != before["halt"]:     # no halt reads as None on both sides
            changed.append("halt")
        if now is None:
            changed.append("state file")
        else:
            ignore = ("pending", "pending_released")
            if {k: v for k, v in now.items() if k not in ignore} != \
                    {k: v for k, v in state.items() if k not in ignore}:
                changed.append("state file fields")
            trail = now.get("pending_released") or []
            if now.get("pending") is not None or not trail or trail[-1].get("time") != pending.get("time"):
                changed.append("pending record")
        self.log("해제 후", f"활성화 상태 {after['state'] or '확인 불가'} · 타이머 {after['enabled']}/"
                         f"{after['timer']} · HALT {after['halt'] or '없음'} · 대기 요청 "
                         f"{after['pending']} · 승인·활성화·대상 기록과 누적 횟수 "
                         f"{'변경 없음' if not changed else '변경됨 또는 확인 불가'}")
        if code != 0 or changed:
            raise Stop("대기 요청 해제를 확인하지 못했습니다 · " + (", ".join(changed) or f"exit {code}"))
        self.log("대기 요청 해제", f"완료 · {operation} 대기 요청 1건 해제 · 해제 기록 남김 · 서버는 DISABLED 그대로 · "
                              "이 실행이 시작한 재시도·Plan·Apply 없음")

    # -------------------------------------------------------------- read-only diagnosis

    def keysync_check(self, remote):
        """The expiry-aware keysync must already be the approved one. Nothing is installed or
        started here; when it is not, the run stops and its key is removed at once."""
        digest = self.r["code"][KEYSYNC_FILE]
        code, out = remote.run(f"sha256sum {KEYSYNC_PATH}", timeout=30)
        same = code == 0 and (out or b"").decode(errors="replace").split()[:1] == [digest]
        _, timer = remote.run("systemctl is-enabled oci-retry-keysync.timer", timeout=30)
        stamp = self.key.comment.rsplit("-until-", 1)[-1].replace("T", "")
        files = "~/.ssh/authorized_keys /etc/ssh/oci-retry-keys/ubuntu"
        _, mine = remote.run(f"cat {files} 2>/dev/null | grep -c '^expiry-time=\"{stamp}\" .* "
                             f"{self.key.comment}$' || true", timeout=30)
        _, bare = remote.run(f"cat {files} 2>/dev/null | grep ' {STALE_KEY_PREFIX}' | "
                             "grep -vc '^expiry-time=' || true", timeout=30)
        enabled = (timer or b"").strip() == b"enabled"
        expiry = (mine or b"").strip() == b"1" and (bare or b"").strip() == b"0"
        self.log("서버 자체 만료", f"설치된 keysync {'승인 코드와 같음' if same else '다름 또는 확인 불가'} · "
                              f"타이머 {'enabled' if enabled else '확인 불가'} · 이번 키 만료 시각 "
                              f"{'적용됨' if expiry else '적용 확인 불가'} · 설치·시작 없음")
        if not (same and enabled and expiry):
            raise Stop("서버의 키 만료 장치를 확인하지 못했습니다 · 진단하지 않고 키를 회수합니다")
        self.hardened = True

    def retry_diagnosis(self, remote):
        """Reads only. A command that cannot be collected is reported and the rest still run."""
        collected = 0
        for label, command, timeout, limit, stdin in dx.RETRY_DIAGNOSTICS:
            try:
                code, output = remote.run(command, stdin=stdin, timeout=timeout)
            except Exception as error:
                self.warn(f"진단 수집 실패 · {label} · {error_detail(error)}")
                continue
            if code in (124, 255):
                self.warn(f"진단 수집 실패 · {label} · exit {code}")
                continue
            collected += 1
            self.show(f"진단 · {label}", output or b"", limit)
        try:
            code, output = remote.run(dx.CODE_COMMAND, timeout=60)
        except Exception as error:
            code, output = 255, str(error).encode()
        if code in (124, 255):
            self.warn(f"진단 수집 실패 · 서버 코드 지문 · exit {code}")
        else:
            self.show("진단 · 서버 코드 지문", output or b"")
            matches = dx.code_matches(output or b"", self.r["code"])
            words = {True: "같음", False: "다름", None: "확인 불가"}
            self.log("서버 코드와 저장소 코드", " · ".join(
                f"{name.rsplit('/', 1)[-1]} {words[same]}" for name, same in matches))
        self.log("진단 수집", f"{collected}/{len(dx.RETRY_DIAGNOSTICS)}항목 · 서버에서 실행한 것은 "
                           "읽기 명령뿐 · unit 시작·파일 쓰기·OCI 호출 없음")

    def job_history(self):
        """Read-only: what the Stack shows of the Micro's own Plan and Apply requests."""
        try:
            jobs = list(pages(self.d.rm.list_jobs, stack_id=self.d.stack_id,
                              sort_by="TIMECREATED", sort_order="DESC"))
        except Exception as error:
            self.log("Stack Job", f"미확인 · {error_detail(error)}")
            return
        mine = [j for j in jobs if str(j.display_name or "").startswith(core.MICRO_PREFIX)]
        active = [j for j in jobs if j.lifecycle_state in core.ACTIVE]
        self.log("Stack Job", f"전체 {len(jobs)}건 · 진행 중 {len(active)}건 · Micro가 제출한 "
                             f"Plan {sum(j.operation == 'PLAN' for j in mine)}건 · "
                             f"Apply {sum(j.operation == 'APPLY' for j in mine)}건")
        for job in jobs[:6]:
            self.log("Job", f"{job.operation} · {job.lifecycle_state} · "
                            f"{core.time_pair(job.time_created)} · {masked(str(job.display_name))}")

    # -------------------------------------------------------------- monthly approval

    def approvals(self, remote):
        code, output = remote.run("sudo -n cat /etc/oci-retry/approval.json", timeout=30)
        try:
            data = json.loads(output or b"") if code == 0 else None
        except ValueError:
            data = None
        return data if isinstance(data, list) else None

    def approve(self, remote, now):
        """Record one month's usage review. The month and the numbers are the approved plan's;
        records of the other approvable month must come through unchanged."""
        plan = self.r["approval"]
        month, cpu, gb = plan["month"], int(plan["ocpu_hours"]), int(plan["gb_hours"])
        before = self.approvals(remote)
        if before is None:
            raise Stop("기존 승인 기록을 읽지 못했습니다 · 기록하지 않음")
        code, output = remote.run(
            f"sudo -n oci-retryctl approve {month} {cpu} {gb} --reviewed", timeout=60)
        self.show("oci-retryctl approve", output or b"")
        if code != 0:
            raise Stop("승인 기록 명령이 실패했습니다")
        valid, checked = remote.run("sudo -n oci-retryctl validate", timeout=60)
        after = self.approvals(remote)
        if after is None:
            raise Stop("승인 기록을 다시 읽지 못했습니다")
        record = [item for item in after if item.get("month") == month]
        keep = [item for item in before
                if item.get("month") in approvable_months(now) and item.get("month") != month]
        kept = all(item in after for item in keep)
        ok = (len(record) == 1 and record[0].get("oci_free_reviewed") is True
              and record[0].get("oci_ocpu_hours") == cpu and record[0].get("oci_gb_hours") == gb)
        self.log("승인 기록", f"{month} · OCPU {cpu}시간 · GB {gb}시간 · "
                           f"{'기록 확인' if ok else '확인 실패'} · 기존 기록 "
                           f"{'보존' if kept else '변경됨'} · 현재 "
                           + ", ".join(sorted(str(item.get('month')) for item in after)))
        if valid != 0:
            self.show("validate", checked or b"")
        if not ok or not kept or valid != 0:
            raise Stop("승인 기록을 확인하지 못했습니다")

    # -------------------------------------------------------------- cleanup

    def clear_metadata_key(self, instance_id):
        """Through the OCI API, so it works whether or not SSH ever connected."""
        current = self.d.compute.get_instance(instance_id).data
        if KEY_METADATA in (current.metadata or {}):
            self.step.set_access_keys(current, [])
        after = self.d.compute.get_instance(instance_id).data
        return KEY_METADATA not in (after.metadata or {})

    def revoke_on_micro(self, remote):
        """(removed, refused), each True, False or None when it could not be determined.

        The key is removed and the remaining one-time keys are counted inside ONE SSH session:
        an open session survives the removal, a new connection would not. Only after that
        session has ended is a new connection tried; it counts as refused only when sshd
        itself rejects the key."""
        script = (f"sed -i '/ {STALE_KEY_PREFIX}[A-Za-z0-9_-]*$/d' ~/.ssh/authorized_keys; "
                  "sudo -n systemctl start oci-retry-keysync.service; "
                  "echo ONE_TIME_KEYS=$(cat ~/.ssh/authorized_keys /etc/ssh/oci-retry-keys/ubuntu "
                  f"2>/dev/null | grep -c ' {STALE_KEY_PREFIX}')")
        removed = None
        for _ in range(3):
            code, out = remote.run(script, timeout=120)
            found = re.search(rb"ONE_TIME_KEYS=(\d+)", out or b"")
            if found is None:
                break  # no answer from the server: undetermined, a retry cannot log in either way
            removed = found.group(1) == b"0"
            if removed:
                break
            self.sleep(20)
        code, out = remote.run("true", timeout=60)
        refused = True if code == 255 and b"Permission denied" in (out or b"") \
            else False if code == 0 else None
        return removed, refused

    def cleanup(self):
        """Runs on success and on every failure. Each item is judged on its own evidence;
        what could not be checked is reported as not confirmed, never as done."""
        self.d.section("정리(정상·비정상 종료 공통)")
        words = {True: "확인", False: "실패", None: "미확인"}
        instance_id = self.instance.id if self.instance is not None else None
        if self.metadata_set and instance_id:
            cleared = None
            try:
                cleared = self.clear_metadata_key(instance_id)
            except Exception as error:
                self.log("1 메타데이터 키 제거", f"미확인 · {error_detail(error)}")
            else:
                self.log("1 메타데이터 키 제거", f"{words[cleared]}(OCI API로 다시 읽음)")
            if cleared is not True:
                self.warn("복구 메타데이터 키 제거를 확인하지 못했습니다 · mode=revoke-key로 회수 필요")
        else:
            self.log("1 메타데이터 키 제거", "해당 없음(이번 실행이 메타데이터에 키를 넣지 않음)")
        if self.connected:
            removed = refused = None
            try:
                removed, refused = self.revoke_on_micro(self.remote)
            except Exception as error:
                self.log("2 서버 키 파일", f"미확인 · {error_detail(error)}")
            self.log("2 서버 키 파일의 일회용 키", f"{words[removed]}"
                     + ("(마지막 SSH 세션 안에서 0개 확인)" if removed else ""))
            self.log("3 마지막 SSH 세션", "종료")
            self.log("4 같은 키로 새 접속", {True: "거부 확인(sshd가 키를 거부)",
                                       False: "실패 · 아직 접속됨",
                                       None: "미확인 · 접속 실패 원인을 판별하지 못함"}[refused])
            if removed is not True or refused is not True:
                self.warn("일회용 키 회수를 모두 확인하지 못했습니다 · 서버가 만료 시각에 거부·삭제")
            if self.enable_sent and refused is False:
                # Activation requires a revoked key. It still logs in, so undo the activation.
                self.rollback(self.remote, "일회용 키가 아직 접속됨")
        else:
            self.log("2 서버 키 파일의 일회용 키", "미확인 · SSH 연결 전 종료" + (
                " · 메타데이터에서 제거했으므로 Micro keysync(5분 주기)가 삭제"
                if self.metadata_set else " · Micro에 전달된 키 없음"))
        if self.console is not None:
            left = self.console.cleanup()
            self.log("이번 실행의 콘솔 캡처", f"{len(self.console.created)}개 생성 · "
                                         f"{len(self.console.created) - len(left)}개 삭제")
            if left:
                self.warn(f"콘솔 캡처 {len(left)}개를 삭제하지 못했습니다")

    def run(self, now):
        self.d.section("Step B 실행 · " + {"verify": "점검만(기존 Micro, 재부팅·IAM 쓰기 없음)",
                                         "approve": "점검 후 월간 사용량 승인 기록",
                                         "deactivate": "원격 중단(점검·Telegram·승인과 무관)",
                                         "diagnose": "예약 실행 진단(읽기 전용, 설치·변경 없음)",
                                         "update": "프로그램 갱신(ACTIVE 보존, 실패 시 복구)",
                                         "clear-halt": f"HALT 해제({CLEARABLE_HALT}일 때만)",
                                         RELEASE_PENDING: "대기 요청 해제(1회용, DISABLED일 때만)",
                                         "telegram-test": "점검 후 Telegram 설정·시험 메시지",
                                         "activate": "점검 후 자동 재시도 활성화",
                                         "resume": "재개(기존 Micro, 신규 생성 없음)",
                                         "apply": "신규 Micro"}[self.r["mode"]])
        try:
            self.stage("1 인스턴스")
            token = "oci-retry-micro-" + self.digest[:32]
            instance_id, created = self.step.ensure_instance(token)
            self.ids.add(instance_id)
            self.log("인스턴스", f"{'생성 요청' if created else '기존 인스턴스 재사용(중복 생성 없음)'} · "
                               f"{mask(instance_id)}")
            instance = self.instance = self.step.wait_running(instance_id)
            ip = self.step.verify_instance(instance)
            self.log("사양", f"{MICRO_SHAPE} · 부트 {MICRO_BOOT_GB} GB / VPU {MICRO_VPUS} · "
                           f"계획 Subnet · 공인 IP {mask(ip)}")
            if self.resume:
                self.stage("2 새 일회용 키 등록(복구 메타데이터)")
                self.metadata_set = True
                self.step.set_access_keys(instance, [self.key.public])
                self.log("일회용 키", "oci-retry-ssh-keys에 공개키 1개 · Micro keysync가 5분 안에 반영")
            self.stage("3 호스트 키(직렬 콘솔)")
            keys = self.host_keys(instance)
            self.key.pin(ip, keys)
            self.log("호스트 키", f"{len(keys)}개 고정 · StrictHostKeyChecking=yes")
            self.stage("4 SSH 접속")
            self.remote = self.remote_class(ip, self.key, sleep=self.sleep)
            self.remote.wait_ready()
            self.connected = True
            self.log("SSH", "검증된 호스트 키로 접속")
            mode = self.r["mode"]
            if mode == "clear-halt":
                self.stage("5 keysync 확인(읽기 전용, 설치 없음)")
                self.keysync_check(self.remote)
                self.clear_halt(self.remote)
                return 1 if self.failures or self.d.stops else 0
            if mode == RELEASE_PENDING:
                self.stage("5 keysync 확인(읽기 전용, 설치 없음)")
                self.keysync_check(self.remote)
                self.release_pending(self.remote)
                return 1 if self.failures or self.d.stops else 0
            if mode == "diagnose":
                self.stage("5 keysync 확인(읽기 전용, 설치 없음)")
                self.keysync_check(self.remote)
                self.stage("6 예약 실행 진단(읽기 전용)")
                self.retry_diagnosis(self.remote)
                self.job_history()
                return 1 if self.failures or self.d.stops else 0
            if mode == "deactivate":
                # Nothing may stand between a connected session and the stop: the key-expiry
                # check is still run, but a failure there is only reported.
                self.stage("5 원격 중단")
                self.deactivate(self.remote)
                self.stage("5-1 keysync 확인(중단 뒤)")
                try:
                    self.harden(self.remote)
                except (Stop, RemoteError) as error:
                    self.warn(f"keysync 확인 실패 · {error}")
                return 1 if self.failures or self.d.stops else 0
            self.stage("4-1 서버 자체 키 만료 설치·검증(다른 설치보다 먼저)")
            self.harden(self.remote)
            if self.resume:
                self.access_check(self.remote)
            only_check = mode in CHECK_ONLY_MODES
            if mode == "update":
                self.update(self.remote)
            else:
                if not only_check:
                    self.stage("5 부팅 상태·보안 업데이트")
                    self.boot_state(self.remote)
                if mode != "approve":
                    self.stage("6 설치" + ("(프로그램 갱신만, 설정·IAM 변경 없음)" if only_check else ""))
                    self.install(self.remote)
                if not only_check:
                    self.stage("7 설정")
                    self.configure(self.remote, now)
                    self.stage("8 IAM")
                    self.iam(instance_id)
                self.stage("9 점검")
                self.verify(self.remote)
                if self.r["mode"] == "telegram-test":
                    self.stage("10 Telegram 설정·시험 메시지")
                    self.telegram_setup(self.remote)
                if self.r["mode"] == "activate":
                    self.activate(self.remote, now)
                if self.r["mode"] == "approve":
                    self.stage("10 월간 승인 기록")
                    self.approve(self.remote, now)
        finally:
            self.cleanup()
        self.d.section("배포 후 비용 재확인(청구 데이터는 최대 하루 늦게 반영)")
        self.d.billing()
        return 1 if self.failures or self.d.stops else 0


def run_apply(oci, env, now, approved, header, mode="apply", remote=Remote, sleep=time.sleep,
              out=None, options=None):
    """Step B. Writes stay blocked until the plan hash recomputed here equals the approval."""
    ids, deletable = set(), set()
    write_guard(oci, {})  # all writes refused during the pre-checks
    config, signer = core.auth_config(oci, env)
    deploy = Deploy(oci, config, signer, env, now)
    deploy.out = out
    deploy.plan_kind = mode if mode in PLAN_KINDS else None
    deploy.approve_month = (options or {}).get("approve_month")
    requests = deploy.gather()
    if requests is None:
        deploy.emit("- 결과 · 사전 검증 중단 · 아무것도 만들지 않음")
        return 1, deploy.lines
    digest = plan_hash(requests)
    if requests["mode"] != mode:
        deploy.emit(f"- 결과 · 거부 · 현재 상태의 계획은 {requests['mode']}입니다(요청 {mode}) · "
                    "아무것도 바꾸지 않음")
        return 1, deploy.lines
    if digest != approved:
        deploy.emit(f"- 결과 · 거부 · 계획 해시 {digest}가 승인 해시와 다릅니다 · 아무것도 바꾸지 않음")
        return 1, deploy.lines
    if mode in EXISTING_MODES:
        ids.add(requests["instance"]["id"])
    key = OneTimeKey(key_comment(env.get("GITHUB_RUN_ID", "local"), now))
    deploy.row("일회용 키 만료 시각", f"{core.time_pair(key_expiry(now))} · 서버가 이 시각 이후 거부·삭제")
    try:
        write_guard(oci, step_b_allowlist(oci, requests, key.public, ids, deletable))
        deployment = Deployment(deploy, requests, digest, key, remote=remote, sleep=sleep,
                                instance_ids=ids, deletable=deletable, options=options)
        try:
            code = deployment.run(now)
        except (Stop, RemoteError) as error:
            deploy.stop(f"Step B · {error}")
            code = 1
        except Exception as error:
            deploy.stop(f"Step B · {error_detail(error)} · {error_message(error)}")
            code = 1
    finally:
        key.close()
        gone = not Path(key.directory).exists()
        deploy.row("5 러너의 일회용 개인 키", "삭제 확인(임시 디렉터리째)" if gone else "실패 · 남아 있음")
        write_guard(oci, {})
    verdict = "완료" if code == 0 else "중단 · 같은 계획으로 다시 실행하면 이어서 진행(중복 생성 없음)"
    deploy.emit(f"\n### 결과\n- {verdict} · plan_sha256 {digest}")
    return code, deploy.lines


def main(argv=None, env=None):
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    command = argv[0] if argv else "dry-run"
    request = {"mode": "dry-run"}
    if command == "request":
        request = read_request(argv[1] if len(argv) > 1 else ".github/oci-deploy/request")
    elif command != "dry-run":
        print(f"- 거부 · 알 수 없는 명령 {command}")
        return 2
    mode = request["mode"]
    now = core.utcnow()
    header = f"## AMD Micro 배포 · {mode} · {core.time_pair(now)}\n"
    if mode not in ("dry-run", "apply", "resume", *PLAN_KINDS, "inspect",
                    "console-cleanup", "revoke-key", FIX_POLICY):
        print(header + f"- 거부 · 알 수 없는 모드 {mode}")
        return 2
    approved = request.get("plan_sha256", "")
    if mode in ("apply", *EXISTING_MODES, FIX_POLICY) and not re.fullmatch(r"[0-9a-f]{64}", approved):
        print(header + f"- 거부 · {mode}에는 승인한 plan_sha256이 필요합니다")
        return 2
    if "telegram_code" in request:
        print(header + "- 거부 · 확인 코드는 요청 파일에 적지 않습니다 · GitHub Secret "
              "TELEGRAM_CODE로 전달하세요")
        return 2
    month = request.get("approve_month", "")
    wants_month = mode == "approve" or (mode == "dry-run" and request.get("plan") == "approve")
    if bool(month) != wants_month or (month and not MONTH_RE.fullmatch(month)):
        print(header + "- 거부 · approve_month=YYYY-MM은 approve 계획에서만, 그리고 반드시 적습니다")
        return 2
    # The Telegram values and the receipt code reach this process only in the workflow
    # steps for telegram-test and activate. None of them is ever printed.
    code_in = env.get("OCI_DEPLOY_TELEGRAM_CODE", "")
    options = {"telegram_code": code_in if re.fullmatch(r"\d{6}", code_in) else "",
               "telegram_token": env.get("OCI_DEPLOY_TELEGRAM_BOT_TOKEN", ""),
               "telegram_chat": env.get("OCI_DEPLOY_TELEGRAM_CHAT_ID", ""),
               "approve_month": month}
    streamed = mode in ("apply", *EXISTING_MODES)
    if streamed:
        # A cancelled workflow sends SIGTERM: raise inside the run so every finally (key
        # removal, console cleanup) runs before the runner is gone.
        def terminate(signum, frame):
            raise SystemExit(f"signal {signum}")
        signal.signal(signal.SIGTERM, terminate)
        print(header + "- 모드 · 실제 배포(승인 해시와 허용 목록 밖의 쓰기는 차단) · 진행 로그는 "
              "단계마다 바로 출력", flush=True)
    try:
        import oci

        if mode == "inspect":
            install_guard(oci)
            if not guard_active(oci):
                raise ReadOnlyViolation("guard not active")
            config, signer = core.auth_config(oci, env)
            deploy = Deploy(oci, config, signer, env, now)
            code = inspect(deploy)
            deploy.billing()
            code = 1 if code or deploy.stops else 0
            lines = ["- 모드 · 읽기 전용 점검(쓰기 요청은 보내기 전에 차단)"] + deploy.lines
        elif mode == FIX_POLICY or (mode == "dry-run" and request.get("plan") == FIX_POLICY):
            real = mode == FIX_POLICY
            if real:
                write_guard(oci, {})
            else:
                install_guard(oci)
                if not guard_active(oci):
                    raise ReadOnlyViolation("guard not active")
            config, signer = core.auth_config(oci, env)
            deploy = Deploy(oci, config, signer, env, now)
            code, _ = fix_policy(deploy, oci, approved if real else None)
            if real:
                missing, extra = [], []
                after = deploy.read("교체 후 조회", lambda: [
                    p for p in pages(deploy.identity.list_policies, deploy.tenancy)
                    if p.name == POLICY_NAME])
                if after:
                    missing, extra = policy_diff(after[0].statements, deploy.stack_id)
                    deploy.row("교체 후 조회", f"문장 {len(after[0].statements)}개 · 계획과 "
                                           f"{'같음' if not missing and not extra else '다름'}")
            lines = ["- 모드 · " + ("정책 문장 교체(이 정책의 statements 갱신 1종만 허용)" if real
                                  else "읽기 전용(생성·변경·삭제 요청은 보내기 전에 차단)")] + deploy.lines
            code = 1 if code or deploy.stops else 0
        elif mode == "revoke-key":
            write_guard(oci, {})
            config, signer = core.auth_config(oci, env)
            deploy = Deploy(oci, config, signer, env, now)
            code = 1 if revoke_key(deploy, oci) or deploy.stops else 0
            lines = ["- 모드 · 복구 메타데이터 키 회수(그 메타데이터 갱신 1건만 허용)"] + deploy.lines
        elif mode == "console-cleanup":
            write_guard(oci, {})
            config, signer = core.auth_config(oci, env)
            deploy = Deploy(oci, config, signer, env, now)
            code = console_cleanup(deploy, oci)
            deploy.billing()
            code = 1 if code or deploy.stops else 0
            lines = ["- 모드 · 콘솔 기록 정리(B-2 소유분 삭제·확인용 캡처 1회만 허용)"] + deploy.lines
        elif mode == "dry-run":
            install_guard(oci)
            if not guard_active(oci):
                raise ReadOnlyViolation("guard not active")
            config, signer = core.auth_config(oci, env)
            deploy = Deploy(oci, config, signer, env, now)
            deploy.plan_kind = request.get("plan") or None
            deploy.approve_month = month or None
            code, _ = deploy.dry_run()
            lines = ["- 모드 · 읽기 전용(생성·변경·삭제 요청은 보내기 전에 차단)"] + deploy.lines
        else:
            code, lines = run_apply(oci, env, now, approved, header, mode=mode,
                                    out=lambda line: print(line, flush=True), options=options)
            lines = ["- 모드 · 실제 배포(승인 해시와 허용 목록 밖의 쓰기는 차단)"] + lines
        text = header + "\n".join(lines).strip() + "\n"
    except core.Halt as error:
        text, code = header + f"- 인증 설정 · {error.args[0]}\n", 1
    except Exception as error:
        text, code = header + f"- 중단 · {type(error).__name__}\n", 1
    if not streamed or not text.startswith(header + "- 모드 · 실제 배포"):
        print(text)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
