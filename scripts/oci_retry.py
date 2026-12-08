"""Single-stack, fail-closed Resource Manager retry workflow."""

import base64
import hashlib
import hmac
import io
import json
import os
import re
import sys
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cost_guard import (DEFAULT_LIMIT, STOP_JOB_MINUTES, approvals, approved_limit,
                        billed_minutes, carry_over, charge, month_key, next_month, oci_headroom,
                        record_run, reminder_due, reserve, roll, script_budgets, select_approval,
                        settle, unrecorded)

REGION = "ap-osaka-1"
STACK = "ai-media-group"
# The 1/6 fallback stack (deploy/small-stack/main.tf), found by this exact name.
SMALL_STACK = "ai-media-a1-small"
SHAPE = "VM.Standard.A1.Flex"
STATE_BRANCH = "oci-auto-retry-state"
STATE_PATH = "state.json"
WORKFLOW_FILE = "oci-auto-retry.yml"
OCI_PROVIDERS = {"registry.terraform.io/oracle/oci", "registry.terraform.io/hashicorp/oci"}
NETWORK_TYPES = {"oci_core_vcn", "oci_core_subnet", "oci_core_internet_gateway",
                 "oci_core_default_route_table"}
ACTIVE = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
REPLAN_SECONDS = 30
TERMINAL = {"SUCCESS", "AUTH_ERROR", "PERMISSION_ERROR", "QUOTA_ERROR",
            "PLAN_VALIDATION_FAILED", "UNKNOWN_ERROR", "ALREADY_EXISTS", "MODE_CONFLICT",
            "SUBMIT_INVALID"}
# Resource Manager job display-name prefixes. Each operating mode refuses to submit while it
# sees jobs of the other mode, so GitHub Actions and the AMD Micro runner never both Apply.
GITHUB_PREFIX = "oci-retry-"
MICRO_PREFIX = "oci-micro-"
FOREIGN_WINDOW = timedelta(hours=24)
SECRETS = ("OCI_USER", "OCI_FINGERPRINT", "OCI_TENANCY", "OCI_REGION",
           "OCI_PRIVATE_KEY", "OCI_STACK_ID")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_request(request, timeout):
    return build_opener(NoRedirect()).open(request, timeout=timeout)


class Halt(Exception):
    pass


class Ambiguous(Exception):
    pass


class Throttled(Ambiguous):
    """A Plan or Apply request answered with HTTP 429. Its record stays, marked, so a later run
    sends the same request again (same name, same retry token) instead of waiting it out."""


class Rejected(Ambiguous):
    """OCI refused a job request outright (HTTP 400 or 409), so no job was made. Only an Apply
    for a Plan that is being applied again acts on this, after the job list confirms that no
    job of that name exists; every other caller treats it as Ambiguous, exactly as before."""

    def __init__(self, status, code=None):
        super().__init__(status)
        self.status = status
        self.code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z]{1,40}", code) else None


# Answers that mean OCI did not take the request. 429 is handled on its own, 401/403/404 halt.
REJECTED_STATUSES = (400, 409)


# A throttled Plan request is only sent again while its retry token is far from its documented
# 24-hour life; past this it is released like any other unseen Plan request.
THROTTLED_KEEP = timedelta(hours=2)
# A validated Plan may be applied again while capacity is short: for at most this long after it
# was made and for at most this many Apply requests in all. Two failed reuses in a row turn the
# reuse off until an operator turns it back on.
PLAN_REUSE_AGE = timedelta(minutes=60)
PLAN_REUSE_APPLIES = 3
REUSE_FAILURES_OFF = 2


class StateUnwritable(Exception):
    """The ledger could not be written, so this run must not reach OCI or record a halt."""


class AuthUnavailable(Exception):
    """Instance Principal credentials could not be obtained; nothing was sent to OCI APIs."""


def require(condition, status="PLAN_VALIDATION_FAILED"):
    if not condition:
        raise Halt(status)


def utcnow():
    return datetime.now(timezone.utc)


def timestamp():
    return utcnow().isoformat()


def archived_digest(blob):
    """Hash paths and file bytes independently of ZIP metadata."""
    digest = hashlib.sha256()
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        entries = sorted((entry for entry in archive.infolist() if not entry.is_dir()),
                         key=lambda entry: entry.filename)
        require(len({entry.filename for entry in entries}) == len(entries) > 0)
        require(sum(entry.file_size for entry in entries) <= 32 * 1024 * 1024)
        for entry in entries:
            name = entry.filename
            require(not name.startswith("/") and ".." not in name.split("/"))
            require((entry.external_attr >> 16) & 0o170000 != 0o120000)
            digest.update(json.dumps(name, ensure_ascii=True).encode() + b"\n")
            digest.update(hashlib.sha256(archive.read(entry)).digest())
    return digest.hexdigest()


def single_main_tf(blob):
    """sha256 of the only file of a configuration ZIP, which must be named main.tf (in any
    folder: the console stores an uploaded folder with its name)."""
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        entries = [entry for entry in archive.infolist() if not entry.is_dir()]
        require(len(entries) == 1 and entries[0].file_size <= 1024 * 1024)
        name = entries[0].filename
        require(name.split("/")[-1] == "main.tf" and not name.startswith("/")
                and ".." not in name.split("/"))
        require((entries[0].external_attr >> 16) & 0o170000 != 0o120000)
        return hashlib.sha256(archive.read(entries[0])).hexdigest()


def read_payload(response):
    data = response.data
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode()
    raw = data.raw
    try:
        payload = raw.read(32 * 1024 * 1024 + 1, decode_content=True)
        require(len(payload) <= 32 * 1024 * 1024)
        return payload
    finally:
        data.close()


def rows(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from rows(child)


KNOWN_FIELDS = ("display_name", "shape", "compartment_id", "availability_domain", "metadata")
COMPUTED_FIELDS = ("extended_metadata", "capacity_reservation_id", "dedicated_vm_host_id",
                   "compute_cluster_id", "instance_configuration_id", "launch_volume_attachments",
                   "licensing_configs", "cluster_placement_group_id")
KNOWN_NESTED = (
    ("shape_config", ("ocpus", "memory_in_gbs"), ()),
    ("source_details", ("source_type", "source_id", "boot_volume_size_in_gbs"),
     ("boot_volume_vpus_per_gb", "kms_key_id")),
    ("create_vnic_details", ("assign_public_ip", "subnet_id"), ("vlan_id",)),
)


def config_expressions(plan, address):
    """Attributes the configuration sets for a root-module resource; None when not found."""
    address = re.sub(r"\[[^\]]*\]$", "", str(address))
    module = (plan.get("configuration") or {}).get("root_module") or {}
    for resource in module.get("resources", []):
        if resource.get("address") == address and resource.get("mode", "managed") == "managed":
            return resource.get("expressions") or {}
    return None


def unset_in_config(expressions, field, block=None):
    if expressions is None:
        return False
    if block is None:
        return field not in expressions
    blocks = expressions.get(block)
    if not blocks:
        return True
    return (isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict)
            and field not in blocks[0])


def size(target):
    """(OCPU, GB) of the target: 2/12 unless the target is the 1/6 fallback."""
    return (1, 6) if target.get("small") else (2, 12)


def plan_image(plan):
    """The image OCID of the one instance the Plan creates."""
    for resource in plan.get("resource_changes", []):
        if resource.get("change", {}).get("actions") == ["create"]:
            source, = resource["change"]["after"]["source_details"]
            return source["source_id"]
    raise Halt("PLAN_VALIDATION_FAILED")


def validate_plan(plan, target):
    require(str(plan.get("format_version", "")).split(".")[0] == "1")
    require(plan.get("errored", False) is False and plan.get("complete", True) is True)
    require(not any(plan.get(key) for key in
                    ("resource_drift", "deferred_changes", "action_invocations")))
    changes = plan["resource_changes"]
    creates = []
    for resource in changes:
        detail = resource["change"]
        require(not resource.get("previous_address") and not detail.get("importing"))
        actions = detail["actions"]
        if actions == ["no-op"]:
            continue
        if actions == ["read"] and resource.get("mode") == "data":
            continue
        require(actions == ["create"] and resource.get("mode") == "managed")
        creates.append(resource)
    require(len(creates) == 1)
    resource = creates[0]
    require((resource.get("type"), resource.get("address"))
            == ("oci_core_instance", target["address"]))
    # A configuration without required_providers resolves `oci` to the legacy hashicorp/oci
    # address of Oracle's provider; Resource Manager supplies the provider binary either way.
    require(resource.get("provider_name") in OCI_PROVIDERS)
    if target.get("standalone"):
        # The 1/6 fallback stack owns nothing yet: its subnet is the main stack's, checked by
        # OCID here and through the network API before any Apply.
        prior = ((plan.get("prior_state") or {}).get("values") or {}).get("root_module") or {}
        require(not any(row.get("mode", "managed") == "managed" for row in rows(prior)))
        subnets = {target["subnet"]}
    else:
        before = list(rows(plan["prior_state"]["values"]["root_module"]))
        require(NETWORK_TYPES <= {row["type"] for row in before if row.get("mode") == "managed"})
        require(not any(row["type"] == "oci_core_instance" and row.get("mode") == "managed"
                        for row in before))
        subnets = {row["values"]["id"] for row in before
                   if row["type"] == "oci_core_subnet" and row.get("mode") == "managed"}
    change = resource["change"]
    require(change.get("before") is None)
    after = change["after"]
    for field, value in (("display_name", target["name"]), ("shape", SHAPE),
                         ("compartment_id", target["compartment"]),
                         ("availability_domain", target["ad"])):
        require(after.get(field) == value)
    shape, = after["shape_config"]
    require(shape.get("ocpus") == size(target)[0] and shape.get("memory_in_gbs") == size(target)[1])
    source, = after["source_details"]
    require(source.get("source_type") == "image")
    if target.get("image_from_plan"):
        # The fallback stack takes the newest Ubuntu image; its name and state are checked
        # through the compute API (check_image) before the Apply.
        require(str(source.get("source_id", "")).startswith("ocid1.image.oc1.ap-osaka-1."))
    else:
        require(source.get("source_id") == target["image"])
    require(source.get("boot_volume_size_in_gbs") in (100, "100"))
    require(source.get("boot_volume_vpus_per_gb") in (None, 0, 10, "0", "10"))
    require(not source.get("kms_key_id"))
    vnic, = after["create_vnic_details"]
    require(vnic.get("assign_public_ip") in (True, "true"))
    require(vnic.get("subnet_id") in subnets and vnic["subnet_id"] == target["subnet"])
    require(not vnic.get("vlan_id"))
    metadata = after.get("metadata") or {}
    require(set(metadata) == {"ssh_authorized_keys"})
    require(hmac.compare_digest(hashlib.sha256(metadata["ssh_authorized_keys"].strip().encode())
                                .hexdigest(), target["ssh_sha256"]))
    require(not after.get("extended_metadata"))
    for field in ("capacity_reservation_id", "dedicated_vm_host_id", "compute_cluster_id",
                  "instance_configuration_id", "launch_volume_attachments", "licensing_configs",
                  "cluster_placement_group_id", "ipv6_address_ipv6_subnet_cidr_pair_details"):
        require(not after.get(field))
    unknown = change.get("after_unknown", {})
    # Values that must be known now. Optional+computed attributes the configuration does not
    # set appear as "known after apply"; those may stay unknown, but only when the Plan's own
    # configuration shows they are unset, so no expression can feed them.
    expressions = config_expressions(plan, resource["address"])
    for field in KNOWN_FIELDS:
        require(not unknown.get(field))
    for field in COMPUTED_FIELDS:
        require(not unknown.get(field) or unset_in_config(expressions, field))
    for block, known, computed in KNOWN_NESTED:
        values = unknown.get(block)
        if values:
            require(isinstance(values, list) and len(values) == 1 and isinstance(values[0], dict))
            require(not any(values[0].get(field) for field in known))
            require(all(not values[0].get(field) or unset_in_config(expressions, field, block)
                        for field in computed))
    return len(creates)


def api_status(error):
    status = getattr(error, "status", None)
    code = getattr(error, "code", None)
    if status == 401 or code in {"NotAuthenticated", "InvalidSecurityToken"}:
        return "AUTH_ERROR"
    if status in (403, 404):
        return "PERMISSION_ERROR"
    if code in {"LimitExceeded", "QuotaExceeded", "ServiceLimitExceeded"}:
        return "QUOTA_ERROR"
    return "UNKNOWN_ERROR"


def describe_error(error):
    """What failed and where, safe to log: the exception type, the HTTP status and OCI error
    code when there are any, and the file and line that raised it. Never the message, which
    can quote identifiers and request values."""
    status = getattr(error, "status", None)
    code = getattr(error, "code", None)
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code) else "-"
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    where = "-" if frame is None else \
        f"{os.path.basename(frame.tb_frame.f_code.co_filename)}:{frame.tb_lineno}"
    return (f"type={type(error).__name__} status={status if isinstance(status, int) else '-'} "
            f"code={code} at={where}")


def can_wait_for_existing_job(error):
    if isinstance(error, (TimeoutError, ConnectionError, URLError)):
        return True
    if not type(error).__module__.startswith("oci."):
        return False
    return (type(error).__name__ == "RequestException"
            or getattr(error, "status", None) in {409, 429, 502, 503, 504})


WAIT_HEADERS = ("retry-after", "opc-retry-after", "x-ratelimit-reset", "ratelimit-reset")


def response_trace(error):
    """What OCI's answer says about itself, safe to log: its request number and any header
    that states how long to wait. Values are cut to plain characters and a fixed length, and
    anything that looks like an OCID is dropped, so no identifier or credential gets through."""
    def plain(value, limit):
        text = str(value)
        if "ocid1." in text or not re.fullmatch(r"[A-Za-z0-9/_:., -]{1,%d}" % limit, text):
            return "-"
        return text.replace(" ", "_")
    headers = getattr(error, "headers", None)
    try:
        headers = {str(key).lower(): value for key, value in dict(headers or {}).items()}
    except (TypeError, ValueError):
        headers = {}
    request = getattr(error, "request_id", None) or headers.get("opc-request-id")
    parts = [f"request_id={plain(request, 160) if request else '-'}"]
    waits = [f"{name}={plain(headers[name], 40)}" for name in WAIT_HEADERS if name in headers]
    parts.append(" ".join(waits) if waits else "wait_headers=none")
    return " ".join(parts)


def first_error_line(log, limit=200):
    """The first error line of a Terraform job log, safe to log and to send: colour codes
    dropped, OCIDs and IPv4 addresses cut to a tail, fixed length."""
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    found = re.search(r"(?im)error:\s*([^\r\n]+)", log)
    if not found:
        return "오류 줄 없음"
    line = re.sub(r"ocid1\.[A-Za-z0-9._-]+", lambda m: "…" + m.group(0)[-6:], found.group(1))
    line = re.sub(r"\b(\d+\.\d+)\.\d+\.\d+\b", r"\1.x.x", line)
    line = re.sub(r"\s+", " ", line).strip()
    return line if len(line) <= limit else line[:limit] + "…"


def tail(identifier):
    """An identifier as its last six characters, for log lines."""
    text = str(identifier or "")
    return "…" + text[-6:] if text else "-"


def job_failure(log):
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    errors = re.findall(r"(?im)error:\s*([^\r\n]+)", log)
    if errors and all(re.search(r"(?i)\bout of host capacity\b", line) for line in errors):
        return "CAPACITY_UNAVAILABLE"
    if re.search(r"(?i)\b(?:NotAuthenticated|401-NotAuthenticated)\b", log):
        return "AUTH_ERROR"
    if re.search(r"(?i)\b(?:NotAuthorizedOrNotFound|Forbidden)\b", log):
        return "PERMISSION_ERROR"
    if re.search(r"(?i)\b(?:LimitExceeded|QuotaExceeded|ServiceLimitExceeded)\b", log):
        return "QUOTA_ERROR"
    return "UNKNOWN_ERROR"


def failure_kind(error):
    """Where a failed call broke, as a category and exception type. Never the message."""
    name = type(error).__name__
    status, code = getattr(error, "status", None), getattr(error, "code", None)
    if isinstance(error, AuthUnavailable):
        return f"AUTH_INIT({error.args[0]})" if error.args else "AUTH_INIT"
    if isinstance(error, Halt):
        return str(error.args[0])
    if status == 401 or code in {"NotAuthenticated", "InvalidSecurityToken"}:
        return f"AUTH(HTTP {status} {code})"
    if status in (403, 404):
        return f"PERMISSION(HTTP {status} {code})"
    if status == 429:
        return "RATE_LIMIT(HTTP 429)"
    if isinstance(status, int) and status >= 500:
        return f"OCI_SERVER(HTTP {status})"
    bases = {base.__name__ for base in type(error).__mro__}
    if isinstance(error, (TimeoutError, ConnectionError, URLError, OSError)) or \
            bases & {"RequestException", "ConnectTimeout", "ReadTimeout", "HTTPError"}:
        timed_out = "Timeout" in name or isinstance(error, TimeoutError)
        return f"NETWORK_{'TIMEOUT' if timed_out else 'ERROR'}({name})"
    if isinstance(error, MemoryError):
        return "OUT_OF_MEMORY"
    return f"UNEXPECTED({name})"


def instance_principal_config(oci, env):
    """Instance Principal signer for the AMD Micro runner: no API key is stored on the host."""
    require(env.get("OCI_STACK_ID"), "AUTH_ERROR")
    options = {}
    if env.get("OCI_AUTH_BOUNDED"):
        # The read-only check must answer quickly: the SDK's defaults retry the metadata
        # endpoint for up to 180 s per stage and the federation call for up to 100 s.
        bounded = oci.retry.RetryStrategyBuilder().add_max_attempts(max_attempts=2) \
            .add_total_elapsed_time(total_elapsed_time_seconds=20) \
            .add_service_error_check(service_error_retry_config={-1: []},
                                     service_error_retry_on_any_5xx=True).get_retry_strategy()
        options = {"retry_strategy": bounded, "federation_client_retry_strategy": bounded}
    try:
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner(log_requests=False,
                                                                        **options)
        region, tenancy = signer.region, signer.tenancy_id
    except Exception as error:
        # The metadata or federation endpoint was unreachable: no Resource Manager request was
        # made, so the caller may count this and try again on a later run.
        raise AuthUnavailable(failure_kind(error)) from None
    require(region == REGION, "PLAN_VALIDATION_FAILED")
    require(isinstance(tenancy, str) and tenancy.startswith("ocid1.tenancy."), "AUTH_ERROR")
    return {"region": region, "tenancy": tenancy, "log_requests": False}, signer


def auth_config(oci, env):
    if env.get("OCI_AUTH") == "instance_principal":
        return instance_principal_config(oci, env)
    require(all(env.get(key) for key in SECRETS), "AUTH_ERROR")
    require(env["OCI_REGION"] == REGION, "PLAN_VALIDATION_FAILED")
    config = {"user": env["OCI_USER"], "fingerprint": env["OCI_FINGERPRINT"],
              "tenancy": env["OCI_TENANCY"], "region": env["OCI_REGION"],
              "key_content": env["OCI_PRIVATE_KEY"], "log_requests": False}
    try:
        oci.config.validate_config(config)
        signer = oci.signer.Signer(config["tenancy"], config["user"], config["fingerprint"],
                                   None, private_key_content=env["OCI_PRIVATE_KEY"])
    except Exception:
        raise Halt("AUTH_ERROR") from None
    return config, signer


class OCI:
    read_only = False

    def __init__(self, env, read_only=False):
        import oci

        self.read_only = read_only
        self.oci = oci
        config, signer = auth_config(oci, env)
        options = {"signer": signer, "timeout": (3, 8),
                   "retry_strategy": oci.retry.NoneRetryStrategy()}
        self.rm = oci.resource_manager.ResourceManagerClient(config, **options)
        self.identity = oci.identity.IdentityClient(config, **options)
        self.compute = oci.core.ComputeClient(config, **options)
        self.storage = oci.core.BlockstorageClient(config, **options)
        self.network = oci.core.VirtualNetworkClient(config, **options)
        self.tenancy = config["tenancy"]
        self.stack_id = env["OCI_STACK_ID"]

    def pages(self, method, *args, **kwargs):
        for _ in range(100):
            response = method(*args, **kwargs)
            yield from response.data
            if not response.next_page:
                return
            kwargs["page"] = response.next_page
        raise Halt("UNKNOWN_ERROR")

    def inspect(self, target):
        stack = self.rm.get_stack(self.stack_id).data
        require(stack.id == self.stack_id
                and stack.display_name == (SMALL_STACK if target.get("small") else STACK)
                and stack.lifecycle_state == "ACTIVE")
        subscriptions = list(self.pages(self.identity.list_region_subscriptions, self.tenancy))
        require(any(s.is_home_region and s.region_name == REGION and s.status == "READY"
                    for s in subscriptions), "COST_LIMIT_REACHED")
        require(all(s.region_name == REGION for s in subscriptions), "COST_LIMIT_REACHED")
        domains = list(self.pages(self.identity.list_availability_domains, self.tenancy))
        require(any(ad.name == target["ad"] and ad.name.endswith(":AP-OSAKA-1-AD-1")
                    for ad in domains))
        compartments = [self.tenancy]
        compartments.extend(c.id for c in self.pages(
            self.identity.list_compartments, self.tenancy, compartment_id_in_subtree=True,
            access_level="ANY") if c.lifecycle_state != "DELETED")
        require(target["compartment"] in compartments and stack.compartment_id in compartments)
        matches = []
        a1 = False
        for compartment in compartments:
            for instance in self.pages(self.compute.list_instances, compartment):
                if instance.lifecycle_state == "TERMINATED":
                    continue
                a1 |= instance.shape == SHAPE
                if instance.display_name == target["name"]:
                    matches.append(instance)
        return matches, a1, compartments, domains

    def check_cost(self, target, approval, inventory, now):
        a1 = inventory[1]
        cpu, ram = size(target)
        require(oci_headroom(approval, a1, 0, now, cpu, ram), "COST_LIMIT_REACHED")
        total = self.storage_total(inventory)
        require(oci_headroom(approval, a1, total, now, cpu, ram), "COST_LIMIT_REACHED")
        self.check_network_image(target)
        return total

    def storage_total(self, inventory):
        _, _, compartments, domains = inventory
        total = 0
        for compartment in compartments:
            for volume in self.pages(self.storage.list_volumes, compartment_id=compartment):
                if volume.lifecycle_state != "TERMINATED":
                    total += volume.size_in_gbs
            for domain in domains:
                for volume in self.pages(self.storage.list_boot_volumes,
                                         availability_domain=domain.name, compartment_id=compartment):
                    if volume.lifecycle_state != "TERMINATED":
                        total += volume.size_in_gbs
        return total

    def check_network_image(self, target):
        subnet = self.network.get_subnet(target["subnet"]).data
        require(subnet.lifecycle_state == "AVAILABLE" and subnet.prohibit_public_ip_on_vnic is False)
        if not target.get("image_from_plan"):
            self.check_image(target["image"])

    def check_image(self, image_id):
        image = self.compute.get_image(image_id).data
        require(image.lifecycle_state == "AVAILABLE" and image.compartment_id is None
                and re.fullmatch(r"Canonical-Ubuntu-24\.04-Minimal-aarch64-[0-9.]+-\d+",
                                 image.display_name))

    def jobs(self):
        found = list(self.pages(self.rm.list_jobs, stack_id=self.stack_id,
                                sort_by="TIMECREATED", sort_order="DESC"))
        self.last_jobs = found  # for the 429 diagnostics only; no extra request is made
        return found

    def job(self, job_id):
        return self.rm.get_job(job_id).data

    def job_request(self, operation, name, plan_id=None):
        """The request model. The Create* classes are the request side of the SDK; the classes
        without that prefix describe what OCI returns and are refused by its serializer."""
        models = self.oci.resource_manager.models
        if operation == "PLAN":
            details = models.CreatePlanJobOperationDetails()
        else:
            details = models.CreateApplyJobOperationDetails(
                execution_plan_strategy="FROM_PLAN_JOB_ID", execution_plan_job_id=plan_id)
        return models.CreateJobDetails(stack_id=self.stack_id, display_name=name,
                                       job_operation_details=details)

    def prepare(self, operation, name, plan_id=None):
        """Proves, without sending anything, that the SDK can serialize the job request and
        that the body is exactly the intended one. A failure here means nothing was sent."""
        require(not self.read_only, "UNKNOWN_ERROR")
        expected = {"operation": "PLAN"} if operation == "PLAN" else {
            "operation": "APPLY", "executionPlanStrategy": "FROM_PLAN_JOB_ID",
            "executionPlanJobId": plan_id}
        if operation not in ("PLAN", "APPLY") or (operation == "APPLY" and not plan_id):
            raise ValueError("job operation")
        body = self.rm.base_client.sanitize_for_serialization(
            self.job_request(operation, name, plan_id))
        if body != {"stackId": self.stack_id, "displayName": name, "jobOperationDetails": expected}:
            raise ValueError("job request body")

    def submit(self, operation, name, plan_id=None):
        # The read-only check mode must never be able to create a Resource Manager job.
        require(not self.read_only, "UNKNOWN_ERROR")
        return self.rm.create_job(self.job_request(operation, name, plan_id),
                                  opc_retry_token=name).data

    def reviewed_archive(self, target, job_id=None):
        response = (self.rm.get_job_tf_config(job_id) if job_id
                    else self.rm.get_stack_tf_config(self.stack_id))
        blob = read_payload(response)
        if target.get("main_tf_sha256"):
            require(single_main_tf(blob) == target["main_tf_sha256"])
        else:
            require(archived_digest(blob) == target["config_sha256"])

    def validate(self, job_id, target):
        self.reviewed_archive(target, job_id)
        payload = read_payload(self.rm.get_job_tf_plan(job_id, tf_plan_format="JSON"))
        try:
            plan = json.loads(payload)
            creates = validate_plan(plan, target)
            image = plan_image(plan) if target.get("image_from_plan") else None
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Halt("PLAN_VALIDATION_FAILED") from None
        if image:
            self.check_image(image)
        return creates

    def failure(self, job_id):
        return job_failure(read_payload(self.rm.get_job_logs_content(job_id))
                           .decode("utf-8", errors="replace"))

    def failure_detail(self, job_id):
        """The failure category and the masked first error line, from one read of the log."""
        log = read_payload(self.rm.get_job_logs_content(job_id)).decode("utf-8", errors="replace")
        return job_failure(log), first_error_line(log)

    def inspect_instance(self, instance, target):
        state = json.loads(read_payload(self.rm.get_stack_tf_state(self.stack_id)))
        require(state.get("version") == 4)
        # Resource addresses in raw Terraform state are reconstructed from module/name/index.
        bindings = []
        for resource in state["resources"]:
            if resource["mode"] != "managed" or resource["type"] != "oci_core_instance":
                continue
            address = ".".join(part for part in (resource.get("module"), resource["type"],
                                                  resource["name"]) if part)
            for item in resource["instances"]:
                suffix = "[" + json.dumps(item["index_key"], ensure_ascii=False) + "]" \
                    if "index_key" in item else ""
                if not item.get("deposed") and address + suffix == target["address"]:
                    bindings.append(item["attributes"]["id"])
        require(bindings == [instance.id], "ALREADY_EXISTS")
        require(instance.compartment_id == target["compartment"]
                and instance.availability_domain == target["ad"]
                and (target.get("image_from_plan") or instance.image_id == target["image"])
                and instance.shape == SHAPE
                and (instance.shape_config.ocpus, instance.shape_config.memory_in_gbs)
                == size(target), "ALREADY_EXISTS")
        volumes = [v for v in self.pages(self.compute.list_boot_volume_attachments,
                                          target["ad"], target["compartment"], instance_id=instance.id)
                   if v.lifecycle_state == "ATTACHED"]
        require(len(volumes) == 1, "ALREADY_EXISTS")
        boot = self.storage.get_boot_volume(volumes[0].boot_volume_id).data
        require(boot.size_in_gbs == 100, "ALREADY_EXISTS")
        addresses = []
        for attachment in self.pages(self.compute.list_vnic_attachments, target["compartment"],
                                     instance_id=instance.id):
            if attachment.lifecycle_state == "ATTACHED":
                vnic = self.network.get_vnic(attachment.vnic_id).data
                if vnic.is_primary and vnic.subnet_id == target["subnet"]:
                    addresses.append(vnic.public_ip)
        require(len(addresses) == 1, "ALREADY_EXISTS")
        return {"name": instance.display_name, "region": REGION, "ocpus": size(target)[0],
                "ram_gb": size(target)[1],
                "boot_gb": 100, "ip": addresses[0], "state": "RUNNING",
                "created_at": instance.time_created.isoformat(), "confirmed_at": timestamp()}


class GitHubState:
    def __init__(self, env):
        repo = env["GITHUB_REPOSITORY"]
        require(repo.lower() == "lsyzxc123-tech/oci-auto-retry", "UNKNOWN_ERROR")
        self.repo = repo
        self.url = f"https://api.github.com/repos/{repo}/contents/{STATE_PATH}"
        self.headers = {"Authorization": "Bearer " + env["GH_TOKEN"],
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}
        response = self.request(f"{self.url}?ref={STATE_BRANCH}")
        self.sha = response["sha"]
        self.data = json.loads(base64.b64decode(response["content"]))
        require(self.data.get("version") == 1, "UNKNOWN_ERROR")

    def request(self, url, body=None):
        headers = dict(self.headers, **{"Content-Type": "application/json"})
        payload = json.dumps(body).encode() if body is not None else None
        with open_request(Request(url, data=payload, headers=headers,
                             method="PUT" if payload else "GET"), timeout=6) as response:
            return json.load(response)

    def runs_since(self, since):
        """Completed and pending runs of this workflow created at or after `since` (UTC ISO)."""
        runs = []
        base = (f"https://api.github.com/repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                f"?per_page=100&exclude_pull_requests=true&created={quote('>=' + since, safe='')}")
        for page in range(1, 6):
            response = self.request(f"{base}&page={page}")
            batch = response.get("workflow_runs", [])
            runs.extend({key: run.get(key) for key in
                         ("id", "run_attempt", "status", "conclusion", "created_at")}
                        for run in batch)
            if len(batch) < 100:
                return runs
        raise Halt("UNKNOWN_ERROR")

    def save(self):
        payload = base64.b64encode(json.dumps(self.data, sort_keys=True).encode()).decode()
        response = self.request(self.url, {"message": "Record OCI retry state",
                                           "branch": STATE_BRANCH, "sha": self.sha,
                                           "content": payload})
        self.sha = response["content"]["sha"]


def validate_target(target):
    require(all(isinstance(target.get(key), str) and target[key] for key in
                ("name", "address", "compartment", "ad", "subnet", "image",
                 "config_sha256", "ssh_sha256")))
    require(all(re.fullmatch(r"[0-9a-f]{64}", target[key])
                for key in ("config_sha256", "ssh_sha256")))
    require(re.fullmatch(r"[\w .-]{1,128}", target["name"]))
    require(target["image"].startswith("ocid1.image.oc1.ap-osaka-1."))
    require(target["subnet"].startswith("ocid1.subnet.oc1.ap-osaka-1."))


class Retry:
    job_prefix = GITHUB_PREFIX
    # Jobs whose names start with this prefix belong to the other operating mode.
    foreign_prefix = None
    foreign_since = None
    poll_seconds = 7

    def __init__(self, store, api, target, approval, deadline, work_deadline=None,
                 plan_reuse=False):
        # Off unless the caller turns it on: without it nothing below keeps or reads a Plan
        # record and every run makes its own Plan, as before.
        self.plan_reuse = plan_reuse
        self.plan_kept = False
        self.store = store
        self.state = store.data
        self.api = api
        self.target = target
        self.approval = approval
        # Waiting on OCI is bounded by the one-billed-minute target. Committed work (validate
        # and submit) may run into a second minute so a validated Plan is never starved.
        self.deadline = deadline
        self.work_deadline = max(deadline, work_deadline or deadline)

    def available(self, seconds, work=False):
        limit = self.work_deadline if work else self.deadline
        return time.monotonic() + seconds < limit

    def submit(self, operation, plan_id=None, resend=None):
        # A throttled Plan request is sent again under its own name, which is also its retry
        # token, so OCI can recognise it if the first one was accepted after all.
        name = resend["name"] if resend else self.job_prefix + str(uuid.uuid4())
        if resend:
            print(f"resend operation={operation} name={tail(name)} found_in_list=no action=send")
        # Stage 1, local: the request is built and serialized before anything is recorded. A
        # failure here is a program error and nothing has been sent, so no pending record is
        # written (an earlier one is left alone) and the run halts instead of trying again.
        try:
            self.api.prepare(operation, name, plan_id)
        except Halt:
            raise
        except Exception as error:
            print(f"submit_error stage=prepare operation={operation} {describe_error(error)}")
            raise Halt("SUBMIT_INVALID") from None
        pending = {"name": name, "operation": operation, "time": timestamp()}
        if plan_id:
            pending["plan_id"] = plan_id
            self.state["attempts"] = self.state.get("attempts", 0) + 1
        else:
            self.state["plans"] = self.state.get("plans", 0) + 1
        self.state["pending"] = pending
        self.store.save()
        # Stage 2, the request itself. Whatever is raised from here on, of whatever type, may
        # have happened after OCI accepted the job, so the pending record always stays.
        try:
            job = self.api.submit(operation, name, plan_id)
        except Exception as error:
            print(f"submit_error stage=send operation={operation} {describe_error(error)} "
                  f"{response_trace(error)}")
            status = api_status(error)
            if status in {"AUTH_ERROR", "PERMISSION_ERROR", "QUOTA_ERROR"}:
                raise Halt(status) from None
            # What kind of answer left this request unclear, for the operator and the
            # one-use release: the HTTP status, or the exception type when there is none.
            http = getattr(error, "status", None)
            pending["error"] = str(http) if isinstance(http, int) else type(error).__name__[:40]
            if getattr(error, "status", None) == 429:
                self.state["submit_429"] = self.state.get("submit_429", 0) + 1
                pending["throttled"] = (resend or {}).get("throttled", 0) + 1
                try:
                    self.on_throttle(operation, error, resend)
                except Exception:  # diagnostics must never change what the run does
                    pass
                self.store.save()
                raise Throttled from None
            if http in REJECTED_STATUSES:
                raise Rejected(http, getattr(error, "code", None)) from None
            # A timeout or 5xx can leave the submission outcome unknown.
            raise Ambiguous from None
        require(job.stack_id == self.api.stack_id and job.display_name == name
                and job.operation == operation and job.id, "UNKNOWN_ERROR")
        pending["id"] = job.id
        self.state["created"] = self.state.get("created", 0) + 1
        self.store.save()
        return job

    def on_throttle(self, operation, error, resend):
        """Hook for 429 diagnostics (no-op here)."""

    def kept_plan(self, jobs):
        """The Plan job that may be applied once more, or None. The record of a Plan that may
        not is dropped, so the caller makes a new Plan. It may be applied again only when it is
        this program's own succeeded Plan for the same Stack and target, still young, not used
        up, and nothing but this program's own failed Apply requests for it came after it."""
        record = self.state.get("plan")
        if record is None:
            return None
        job = self.plan_still_good(record, jobs) if self.plan_reuse else None
        if job is None:
            self.state.pop("plan")
        return job

    def plan_still_good(self, record, jobs):
        if (not isinstance(record, dict) or not isinstance(record.get("applies"), list)
                or not isinstance(record.get("uses"), int)
                or record["uses"] >= PLAN_REUSE_APPLIES
                or record.get("binding") != self.state.get("binding")
                or any(not getattr(job, "time_created", None) for job in jobs)):
            return None
        plan = next((job for job in jobs if job.id == record.get("id")), None)
        if (plan is None or plan.operation != "PLAN" or plan.lifecycle_state != "SUCCEEDED"
                or plan.stack_id != self.api.stack_id
                or not str(plan.display_name or "").startswith(self.job_prefix)
                or utcnow() - plan.time_created > PLAN_REUSE_AGE):
            return None
        later = [job for job in jobs if job.time_created > plan.time_created]
        if any(job.operation != "APPLY" or job.lifecycle_state != "FAILED"
               or job.display_name not in record["applies"] for job in later):
            return None
        return plan

    def note_apply(self, plan, name):
        """After an Apply request for `plan` was accepted: how often the Plan has been used."""
        if not self.plan_reuse:
            return
        record = self.state.get("plan")
        if not isinstance(record, dict) or record.get("id") != plan.id:
            record = {"id": plan.id, "time": plan.time_created.isoformat(), "uses": 0,
                      "applies": [], "binding": self.state.get("binding")}
        record["uses"] += 1
        if name not in record["applies"]:
            record["applies"].append(name)
        self.state["plan"] = record
        if record["uses"] > 1:
            self.state["pending"]["reuse"] = record["uses"] - 1
            self.state["reuses"] = self.state.get("reuses", 0) + 1
        self.store.save()

    def resendable_plan(self, pending, jobs):
        """The Plan a throttled Apply request was made for, when sending that request again is
        still right: it is this program's own succeeded Plan, the newest job of the Stack, and
        not older than the limit a Plan is trusted for. None otherwise."""
        record = self.state.get("plan")
        if (self.plan_reuse and isinstance(record, dict) and pending.get("plan_id")
                and record.get("id") == pending["plan_id"]
                and utcnow() - datetime.fromisoformat(pending["time"]) <= THROTTLED_KEEP):
            kept = self.plan_still_good(record, jobs)
            if kept is not None:
                return kept
        dated = [job for job in jobs if getattr(job, "time_created", None)]
        newest = max(dated, key=lambda job: job.time_created, default=None)
        if (newest is None or len(dated) != len(jobs) or not pending.get("plan_id")
                or newest.id != pending["plan_id"] or newest.operation != "PLAN"
                or newest.lifecycle_state != "SUCCEEDED"
                or newest.stack_id != self.api.stack_id
                or not str(newest.display_name or "").startswith(self.job_prefix)):
            return None
        now = utcnow()
        if (now - newest.time_created > THROTTLED_KEEP
                or now - datetime.fromisoformat(pending["time"]) > THROTTLED_KEEP):
            return None
        return newest

    def poll(self, job):
        while job.lifecycle_state in ACTIVE and self.available(self.poll_seconds + 11):
            time.sleep(self.poll_seconds)
            job = self.api.job(job.id)
        return job

    def check_foreign(self, jobs):
        """Stop when the other operating mode created Stack jobs inside the guarded window."""
        if not self.foreign_prefix:
            return
        for job in jobs:
            if not str(getattr(job, "display_name", "") or "").startswith(self.foreign_prefix):
                continue
            created = getattr(job, "time_created", None)
            if self.foreign_since is None or created is None or created >= self.foreign_since:
                raise Halt("MODE_CONFLICT")

    def finish_instance(self, instances):
        require(len(instances) == 1, "ALREADY_EXISTS")
        instance = instances[0]
        if instance.lifecycle_state in {"PROVISIONING", "STARTING"}:
            self.state.setdefault("instance_seen_at", timestamp())
            return "INSTANCE_PROVISIONING"
        require(instance.lifecycle_state == "RUNNING", "ALREADY_EXISTS")
        self.state["server"] = self.api.inspect_instance(instance, self.target)
        return "SUCCESS"

    def run(self):
        binding = hashlib.sha256(json.dumps([self.api.stack_id, self.target],
                                            sort_keys=True).encode()).hexdigest()
        require(self.state.get("binding", binding) == binding)
        if self.state.get("binding") != binding:
            self.state["binding"] = binding
            self.store.save()
        result = self.attempt()
        if (result != "CAPACITY_UNAVAILABLE" or self.plan_kept
                or not self.available(REPLAN_SECONDS, work=True)):
            return result
        # Exactly one more pass, never a loop: the released Apply record is gone, so the pass
        # repeats every pre-submit check (inventory, active jobs, cost, reviewed config) and
        # may only submit a new Plan. The Plan is validated in a later pass before any Apply.
        self.state["capacity_seen_at"] = timestamp()
        result = self.attempt()
        pending = self.state.get("pending") or {}
        if result == "JOB_IN_PROGRESS" and pending.get("operation") == "PLAN":
            return "CAPACITY_REPLANNED"
        if result == "JOB_IN_PROGRESS" and not pending:
            return "CAPACITY_UNAVAILABLE"
        return result

    def attempt(self):
        inventory = self.api.inspect(self.target)
        instances = inventory[0]
        jobs = self.api.jobs()
        self.check_foreign(jobs)
        pending = self.state.get("pending")
        active = [job for job in jobs if job.lifecycle_state in ACTIVE]
        # Observe previously unknown (including manually launched) jobs, without submitting.
        external = [job for job in active
                    if pending is None or job.display_name != pending["name"]]
        if external:
            if not pending and len(external) == 1 and external[0].operation == "APPLY":
                job = external[0]
                self.state["pending"] = {"name": job.display_name, "id": job.id,
                                         "operation": "APPLY", "time": timestamp(),
                                         "external": True}
            return "JOB_IN_PROGRESS"
        resend = None
        if (pending and not pending.get("id") and pending["operation"] == "PLAN"
                and pending.get("throttled") and not instances
                and not any(job.display_name == pending["name"] for job in jobs)):
            # OCI answered this Plan request with 429 and no job of that name exists. It is
            # sent again below, after every pre-submit check, as this run's one Plan request.
            if utcnow() - datetime.fromisoformat(pending["time"]) > THROTTLED_KEEP:
                self.state.pop("pending")
                return "JOB_IN_PROGRESS"
            resend, pending = pending, None
        resend_apply = None
        if (pending and not pending.get("id") and pending["operation"] == "APPLY"
                and pending.get("throttled") and not pending.get("external") and not instances
                and not any(job.display_name == pending["name"] for job in jobs)):
            # OCI answered this Apply request with 429 and no job of that name exists. It is
            # sent again only for the very Plan it was made for, and only while that Plan is
            # still the newest job of the Stack and fresh; the checks below run again first.
            # Otherwise the record is released and the next run starts from a new Plan.
            job = self.resendable_plan(pending, jobs)
            if job is None:
                print(f"resend operation=APPLY name={tail(pending['name'])} found_in_list=no "
                      "action=release")
                self.state.pop("pending")
                return "JOB_IN_PROGRESS"
            resend_apply, pending = pending, {"time": job.time_created.isoformat()}
        if resend_apply:
            pass
        elif pending:
            if pending.get("id"):
                job = self.api.job(pending["id"])
            else:
                matches = [job for job in jobs if job.display_name == pending["name"]
                           and job.operation == pending["operation"]]
                require(len(matches) <= 1, "UNKNOWN_ERROR")
                if not matches:
                    if instances:
                        return self.finish_instance(instances)
                    age = utcnow() - datetime.fromisoformat(pending["time"])
                    if pending["operation"] == "PLAN" and age > timedelta(minutes=30):
                        # A Plan creates nothing, so an unseen Plan request may be released. If
                        # it shows up later it is not ours and is only waited on while active.
                        self.state.pop("pending")
                        return "JOB_IN_PROGRESS"
                    # An unseen Apply request is never released or resubmitted; after a day
                    # it needs an operator instead of waiting silently forever.
                    require(age < timedelta(hours=24), "UNKNOWN_ERROR")
                    return "JOB_IN_PROGRESS"
                job = matches[0]
                pending["id"] = job.id
                if pending.get("throttled"):
                    print(f"resend operation={pending['operation']} name={tail(pending['name'])} "
                          "found_in_list=yes action=adopt")
            require(job.stack_id == self.api.stack_id and job.operation == pending["operation"]
                    and job.display_name == pending["name"], "UNKNOWN_ERROR")
            if job.operation == "APPLY":
                return self.finish_apply(job, instances, pending)
            if instances:
                return self.finish_instance(instances)
        else:
            if instances:
                return self.finish_instance(instances)
            if self.state.get("instance_seen_at"):
                seen = datetime.fromisoformat(self.state["instance_seen_at"])
                require(utcnow() - seen < timedelta(hours=24), "UNKNOWN_ERROR")
                return "INSTANCE_PROVISIONING"
            self.api.check_cost(self.target, self.approval, inventory, utcnow())
            self.api.reviewed_archive(self.target)
            if not self.available(12, work=True):
                return "JOB_IN_PROGRESS"
            kept = None if resend else self.kept_plan(jobs)
            if kept is not None:
                # No new Plan: the kept one goes through every check below again.
                record = self.state["plan"]
                age = int((utcnow() - kept.time_created).total_seconds() // 60)
                print(f"plan_reuse use={record['uses'] + 1}/{PLAN_REUSE_APPLIES} "
                      f"age_min={age} plan={tail(kept.id)}")
                job, pending = kept, {"time": kept.time_created.isoformat()}
            else:
                job = self.submit("PLAN", resend=resend)
                pending = self.state["pending"]
        job = self.poll(job)
        if job.lifecycle_state in ACTIVE:
            return "JOB_IN_PROGRESS"
        if job.lifecycle_state != "SUCCEEDED":
            failure = self.api.failure(job.id)
            raise Halt(failure if failure in TERMINAL and failure != "UNKNOWN_ERROR"
                       else "PLAN_VALIDATION_FAILED")
        if utcnow() - datetime.fromisoformat(pending["time"]) > timedelta(hours=2):
            raise Halt("PLAN_VALIDATION_FAILED")
        if not self.available(40, work=True):
            return "JOB_IN_PROGRESS"
        creates = self.api.validate(job.id, self.target)
        # One line for the journal: what was validated. Identifiers are cut to their tail.
        print(f"plan_validated creates={creates} plan={tail(job.id)}")
        self.api.reviewed_archive(self.target)
        inventory = self.api.inspect(self.target)
        if inventory[0]:
            return self.finish_instance(inventory[0])
        current_jobs = self.api.jobs()
        self.check_foreign(current_jobs)
        if any(current.lifecycle_state in ACTIVE for current in current_jobs):
            return "JOB_IN_PROGRESS"
        self.api.check_cost(self.target, self.approval, inventory, utcnow())
        if not self.available(20, work=True):
            return "JOB_IN_PROGRESS"
        record = self.state.get("plan")
        reusing = (self.plan_reuse and isinstance(record, dict) and record.get("id") == job.id
                   and isinstance(record.get("uses"), int) and record["uses"] >= 1)
        try:
            apply = self.submit("APPLY", job.id, resend=resend_apply)
        except Rejected as refused:
            if not reusing:
                raise
            return self.reuse_rejected(refused, record["uses"])
        self.note_apply(job, apply.display_name)
        sent = self.state["pending"].get("plan_id")
        print(f"apply_submitted plan={tail(sent)} "
              f"plan_id_match={'yes' if sent == job.id else 'no'}")
        return self.finish_apply(apply, [], self.state["pending"])

    def finish_apply(self, job, instances, pending):
        job = self.poll(job)
        if job.lifecycle_state in ACTIVE:
            if len(instances) == 1 and instances[0].lifecycle_state in {"PROVISIONING", "STARTING"}:
                return self.finish_instance(instances)
            return "JOB_IN_PROGRESS"
        if job.lifecycle_state == "SUCCEEDED":
            if not instances and self.available(25, work=True):
                instances = self.api.inspect(self.target)[0]
            if not instances:
                require(utcnow() - datetime.fromisoformat(pending["time"]) < timedelta(hours=24),
                        "UNKNOWN_ERROR")
                return "INSTANCE_PROVISIONING"
            return self.finish_instance(instances)
        if job.lifecycle_state == "FAILED":
            # One read of the job log gives the category and its first error line; an API
            # object without that method gives the category alone.
            if callable(getattr(type(self.api), "failure_detail", None)):
                failure, line = self.api.failure_detail(job.id)
            else:
                failure, line = self.api.failure(job.id), "-"
            if failure == "CAPACITY_UNAVAILABLE" and not pending.get("external"):
                if instances:
                    return self.finish_instance(instances)
                self.state.pop("pending")
                self.after_capacity(pending)
                return failure
            if (self.plan_reuse and pending.get("reuse") and failure == "UNKNOWN_ERROR"
                    and not instances and not pending.get("external")):
                # Only a Plan that was applied again gets this second chance, and only for a
                # failure that is neither capacity nor a named terminal one (authentication,
                # permission, quota): the Plan is dropped and the next run makes a new one.
                return self.reuse_failed(pending, line)
            raise Halt(failure if failure != "CAPACITY_UNAVAILABLE" else "UNKNOWN_ERROR")
        raise Halt("UNKNOWN_ERROR")


def _reuse_methods():
    def after_capacity(self, pending):
        """A capacity failure is the normal end of an Apply. A reused Plan that reached it has
        worked; a Plan that is used up or too old is dropped so a new one is made."""
        if not self.plan_reuse:
            return
        if pending.get("reuse"):
            (self.state.get("reuse") or {}).pop("failures", None)
        record = self.state.get("plan")
        if not isinstance(record, dict):
            return
        age = utcnow() - datetime.fromisoformat(record["time"])
        if record.get("uses", PLAN_REUSE_APPLIES) >= PLAN_REUSE_APPLIES or age > PLAN_REUSE_AGE:
            self.state.pop("plan")
        else:
            self.plan_kept = True

    def reuse_failed(self, pending, line):
        reuse = self.state.get("reuse") if isinstance(self.state.get("reuse"), dict) else {}
        reuse["failures"] = reuse.get("failures", 0) + 1
        reuse["last_error"] = line
        reuse["last_failed_at"] = timestamp()
        if reuse["failures"] >= REUSE_FAILURES_OFF:
            reuse["off"] = timestamp()
        self.state["reuse"] = reuse
        self.state["reuse_failed"] = self.state.get("reuse_failed", 0) + 1
        print(f"reuse_failed use={pending['reuse'] + 1}/{PLAN_REUSE_APPLIES} "
              f"plan={tail(pending.get('plan_id'))} failures={reuse['failures']} "
              f"off={'yes' if reuse.get('off') else 'no'} error={line}")
        self.state.pop("pending")
        self.state.pop("plan", None)
        return "REUSE_FAILED"

    def reuse_rejected(self, refused, uses):
        """OCI refused the Apply request for a Plan that was being applied again. When the job
        list confirms that no job of that name exists, this ends like a failed reuse: the Plan
        and the request record are dropped and the next run makes a new Plan. Anything less
        certain keeps the request record, as for every other unclear submission."""
        pending = self.state["pending"]
        if not self.available(10, work=True):
            raise Ambiguous from None
        try:
            jobs = self.api.jobs()
        except Exception:
            raise Ambiguous from None
        if any(job.display_name == pending["name"] for job in jobs):
            raise Ambiguous from None
        print(f"apply_rejected status={refused.status} code={refused.code or '-'} "
              f"name={tail(pending['name'])} found_in_list=no reuse=yes")
        line = f"접수 거절 HTTP {refused.status}" + (f" {refused.code}" if refused.code else "")
        return self.reuse_failed(dict(pending, reuse=uses), line)

    Retry.after_capacity = after_capacity
    Retry.reuse_failed = reuse_failed
    Retry.reuse_rejected = reuse_rejected


_reuse_methods()


def notify(env, text):
    """Send a Telegram message. Returns None when not configured, else whether it was sent."""
    token = env.get("TELEGRAM_BOT_TOKEN")
    chat = env.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return None
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        return None
    payload = json.dumps({"chat_id": chat, "text": f"OCI auto retry: {text}"}).encode()
    try:
        request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                          headers={"Content-Type": "application/json"})
        with open_request(request, timeout=4):
            pass
    except Exception:
        print("Telegram delivery could not be confirmed.")
        return False
    return True


def time_pair(moment):
    return f"{moment:%Y-%m-%d %H:%M:%S} UTC / {moment.astimezone(timezone(timedelta(hours=9))):%Y-%m-%d %H:%M:%S} KST"


REASONS = {
    "SUCCESS": "실행 중인 서버와 Stack 소속을 확인했습니다.",
    "STOPPED": "자동화 중단 상태가 저장되어 있습니다.",
    "ALREADY_EXISTS": "동일 이름의 서버가 이미 있으며 소속 또는 상태 확인이 필요합니다.",
    "CAPACITY_UNAVAILABLE": "실패한 Apply 로그에 Out of host capacity가 기록되었습니다.",
    "CAPACITY_REPLANNED": "Apply 로그에서 용량 부족을 확인하고 같은 실행에서 새 Plan을 제출했습니다.",
    "JOB_IN_PROGRESS": "기존 Job 진행 중, 실행 시간 부족 또는 제출 결과 확인 대기 중입니다.",
    "INSTANCE_PROVISIONING": "서버 프로비저닝 또는 OCI 조회 결과 반영을 기다리는 중입니다.",
    "AUTH_ERROR": "OCI 자격 증명 확인에 실패했습니다.",
    "PERMISSION_ERROR": "OCI 읽기 또는 Job 권한을 확인할 수 없습니다.",
    "QUOTA_ERROR": "OCI 서비스 한도 또는 할당량 오류가 확인되었습니다.",
    "PLAN_VALIDATION_FAILED": "대상 Stack, 구성 또는 JSON Plan 안전 조건을 확인할 수 없습니다.",
    "COST_LIMIT_REACHED": "월별 승인, OCI 무료 한도 또는 저장소 시간 예산을 확인하세요.",
    "CHECK_PASSED": "읽기 전용 점검 항목을 모두 통과했습니다. OCI Job은 만들지 않았습니다.",
    "CHECK_FAILED": "읽기 전용 점검에서 실패한 항목이 있습니다. OCI Job은 만들지 않았습니다.",
    "UNKNOWN_ERROR": "예상치 못한 오류입니다. 원본 응답은 출력하지 않습니다.",
    "MODE_CONFLICT": "다른 운영 방식(GitHub Actions/AMD Micro)의 Stack Job이 확인되어 중단했습니다.",
    "REUSE_FAILED": "다시 쓴 Plan의 Apply가 용량 부족이 아닌 이유로 실패하거나 접수 단계에서 거절돼 "
                    "그 Plan을 버렸습니다. "
                    "다음 실행이 새 Plan부터 시작합니다.",
    "SUBMIT_INVALID": "Job 요청을 만들지 못했습니다(프로그램 오류). OCI로 보낸 요청은 없습니다.",
}


SLOTS = (17,)
FAST_SLOTS = (17, 37, 57)


def fast_mode(env):
    # Opt-in only: anything other than the exact string "true" keeps the hourly schedule.
    return env.get("OCI_RETRY_FAST") == "true"


def next_slot(now, fast):
    hour = now.replace(minute=0, second=0, microsecond=0)
    for offset in (0, 1):
        for minute in FAST_SLOTS if fast else SLOTS:
            slot = hour + timedelta(hours=offset, minutes=minute)
            if slot > now:
                return slot


def month_start(now):
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def approval_expiry(now):
    return (month_start(now) + timedelta(days=32)).replace(day=1)


class Check:
    """Read-only preflight. Every OCI call is a GET or LIST; the client refuses to submit."""

    def __init__(self, env, approval, now):
        self.env = env
        self.approval = approval
        self.now = now
        self.items = []
        self.api = None

    def step(self, name, action):
        try:
            value = action()
        except Halt as error:
            self.items.append((name, error.args[0], False))
            return None
        except AuthUnavailable:
            self.items.append((name, "AUTH_UNAVAILABLE", False))
            return None
        except Exception as error:
            self.items.append((name, api_status(error), False))
            return None
        self.items.append((name, "PASS", True))
        return value

    def info(self, name, value):
        self.items.append((name, value, None))

    def run(self):
        target = json.loads(self.env.get("OCI_TARGET") or "{}")
        if self.step("OCI_TARGET 형식", lambda: validate_target(target)) is None and \
                self.items[-1][2] is False:
            return self.result()
        api = self.api = self.step("OCI 인증 정보와 서명 키", lambda: OCI(self.env, read_only=True))
        if api is None:
            return self.result()
        inventory = self.step("Stack·홈 리전·AD·구획·인스턴스 조회", lambda: api.inspect(target))
        if inventory is not None:
            self.info("같은 이름 인스턴스", f"{len(inventory[0])}개")
            self.info("A1 인스턴스 존재", "예" if inventory[1] else "아니오")
            total = self.step("부트·블록 볼륨 합계 조회", lambda: api.storage_total(inventory))
            if total is not None:
                self.info("볼륨 합계", f"{total} GB")
                if self.approval:
                    self.step("이번 달 승인 기준 OCI 무료 한도",
                              lambda: require(oci_headroom(self.approval, inventory[1], total,
                                                           self.now), "COST_LIMIT_REACHED"))
                else:
                    self.info("이번 달 승인 기준 OCI 무료 한도", "건너뜀 · 이번 달 승인 없음")
        jobs = self.step("Stack Job 조회", api.jobs)
        if jobs is not None:
            self.info("진행 중 Stack Job",
                      f"{sum(job.lifecycle_state in ACTIVE for job in jobs)}건")
        self.step("검토한 Stack 구성 해시", lambda: api.reviewed_archive(target))
        self.step("Subnet·이미지 조건", lambda: api.check_network_image(target))
        return self.result()

    def result(self):
        return "CHECK_FAILED" if any(ok is False for _, _, ok in self.items) else "CHECK_PASSED"


def summary(env, state, result, remaining, now, upcoming=None, stop=False, check=None):
    next_run = next_slot(now, fast_mode(env))
    server = state.get("server")
    stopped = (state.get("halt") or (state.get("paused") and "수동 중단")
               or (result == "COST_LIMIT_REACHED" and "월별 비용 게이트"))
    usage = state.get("usage", {})
    lines = ["## OCI ARM 확보" + (" · 읽기 전용 점검" if check is not None else ""),
             f"- 실행 시각 · {time_pair(now)}",
             f"- 결과 · {result} · {REASONS[result]}",
             f"- 누적 Apply 시도 · {state.get('attempts', 0)}",
             f"- 예약 간격 · {'20분 (OCI_RETRY_FAST=true)' if fast_mode(env) else '60분'}",
             f"- 다음 예약 예정 · {time_pair(next_run)}",
             f"- 서버 · {'RUNNING 확인' if server else 'RUNNING 확인 전'}",
             f"- 월간 저장소 원장 · {usage.get('minutes', 0)}분",
             f"- 월간 완료된 스크립트 시간 합계 · {usage.get('script_seconds', 0)}초",
             f"- 저장소 예산 잔여 추정 · {remaining}분" if remaining is not None
             else "- 저장소 예산 잔여 추정 · 미산정",
             f"- 중단 · {stopped or '아니오'}"]
    if usage.get("unrecorded_runs"):
        lines.append(f"- 원장 밖에서 끝난 실행 · {usage['unrecorded_runs']}회 (각 3분 반영)")
    if usage.get("reconcile_failures"):
        lines.append(f"- 실행 목록 대조 실패 · {usage['reconcile_failures']}회")
    if stop:
        lines.append("- 예약 · 자동 비활성화 요청 (재개하려면 원인 해결 후 Workflow를 다시 활성화)")
    if upcoming:
        lines.append(f"- 다음 달 승인 · {upcoming} 미등록 · 현재 승인 만료 "
                     f"{time_pair(approval_expiry(now))}")
    for name, value, ok in check or []:
        mark = {True: "통과", False: "실패", None: "정보"}[ok]
        lines.append(f"- 점검 · {name} · {mark}{'' if value == 'PASS' else ' · ' + value}")
    if server:
        lines += [f"- 서버 · {server['name']} · {server['region']} · {server['state']}",
                  f"- 사양 · {server['ocpus']} OCPU / {server['ram_gb']} GB / {server['boot_gb']} GB",
                  f"- 공인 IP · {server['ip'] or '미할당'}",
                  f"- 인스턴스 생성 시각 · {time_pair(datetime.fromisoformat(server['created_at']))}",
                  f"- RUNNING 확인 시각 · {time_pair(datetime.fromisoformat(server['confirmed_at']))}"]
    text = "\n".join(lines) + "\n"
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text)
    else:
        print(result)


def run_key(env):
    return f"{env.get('GITHUB_RUN_ID', 'local')}.{env.get('GITHUB_RUN_ATTEMPT', '1')}"


def write_output(env, **values):
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for key, value in values.items():
                out.write(f"{key}={value}\n")


def load_approvals(env):
    try:
        return approvals(json.loads(env.get("MONTHLY_APPROVAL") or "{}"))
    except ValueError:
        return []


def check_approval(approval, now):
    # A manual read-only check needs no monthly approval but still counts against the cap.
    if approved_limit(approval, now) is not None:
        return approval
    return {"month": month_key(now), "github_minutes": DEFAULT_LIMIT, "github_stop_usage": True}


def gate(store, mode, approval, key, now):
    """Charge this run before any OCI SDK work. Returns a result when the run must stop here."""
    state = store.data
    ledger = roll(state, now)
    try:
        since = datetime.fromisoformat(ledger.get("reconciled_at") or month_start(now).isoformat())
        since = (since - timedelta(hours=2)).astimezone(timezone.utc)
        unrecorded(ledger, store.runs_since(since.strftime("%Y-%m-%dT%H:%M:%SZ")), key)
        ledger["reconciled_at"] = now.isoformat()
    except Exception:
        ledger["reconcile_failures"] = ledger.get("reconcile_failures", 0) + 1
    # A reservation left open by a cancelled or timed-out run stays charged in full.
    ledger.pop("open", None)
    record_run(ledger, key)
    if mode == "check":
        allowed, _ = reserve(state, check_approval(approval, now), now)
    elif state.get("halt") or state.get("paused"):
        return "STOPPED"
    else:
        allowed, _ = reserve(state, approval, now)
    if not allowed:
        return "COST_LIMIT_REACHED"
    ledger["open"] = key
    try:
        store.save()
    except Exception:
        raise StateUnwritable from None
    return None


def cost_stop_message(choices, approval, now):
    if approved_limit(approval, now) is None:
        return (f"COST_LIMIT_REACHED · 예약 자동 비활성화 · {month_key(now)} OCI_MONTHLY_APPROVAL을 "
                "등록한 뒤 Workflow를 다시 활성화하세요")
    upcoming = next_month(now)
    ready = "등록됨" if any(item.get("month") == upcoming for item in choices) else "미등록"
    return (f"COST_LIMIT_REACHED · 이번 달 분 예산 소진으로 예약 자동 비활성화 · {upcoming} 승인 "
            f"{ready} · {time_pair(approval_expiry(now))} 이후 Workflow를 다시 활성화하세요")


def main(env=None, phase="all"):
    env = os.environ if env is None else env
    mode = "check" if env.get("OCI_RETRY_MODE") == "check" else "apply"
    now = utcnow()
    key = run_key(env)
    started = time.monotonic()
    choices = load_approvals(env)
    approval = select_approval(choices, now)
    state = {}
    store = None
    result = None
    terminal_now = False
    loaded_stop = False
    unreserved = False
    unwritable = False
    report = None
    try:
        store = GitHubState(env)
        state = store.data
        loaded_stop = bool(state.get("halt") or state.get("paused"))
        if phase in ("all", "gate"):
            result = gate(store, mode, approval, key, now)
            if result is None and phase == "gate":
                write_output(env, proceed="true")
                return 0
        if result is not None:
            pass
        elif state.get("usage", {}).get("open") != key:
            # The gate step did not reserve this run; never touch OCI without a reservation.
            unreserved = True
            result = "UNKNOWN_ERROR"
        elif mode == "check":
            report = Check(env, approval, now)
            result = report.run()
        elif loaded_stop:
            result = "STOPPED"
        elif approved_limit(approval, now) is None:
            # The UTC month changed between the gate step and this step.
            result = "COST_LIMIT_REACHED"
        else:
            target = json.loads(env.get("OCI_TARGET") or "{}")
            validate_target(target)
            wait, work = script_budgets(env.get("JOB_STARTED_AT"), int(time.time()))
            api = OCI(env)
            clock = time.monotonic()
            runner = Retry(store, api, target, approval, clock + wait, clock + work)
            # Mode interlock: AMD Micro jobs from the last day block GitHub Actions submissions.
            runner.foreign_prefix, runner.foreign_since = MICRO_PREFIX, now - FOREIGN_WINDOW
            result = runner.run()
            terminal_now = result in TERMINAL
    except StateUnwritable:
        result = "UNKNOWN_ERROR"
        unwritable = True
    except Halt as error:
        result = error.args[0]
        terminal_now = True
    except Ambiguous:
        result = "JOB_IN_PROGRESS"
    except Exception as error:
        if state.get("pending") and can_wait_for_existing_job(error):
            result = "JOB_IN_PROGRESS"
        else:
            result = api_status(error)
            terminal_now = True
    check = mode == "check"
    if check and terminal_now:
        # A read-only check never records a halt.
        result, terminal_now = "CHECK_FAILED", False
    new_halt = bool(store and terminal_now and result != "STOPPED")
    if new_halt:
        state["halt"] = result
    gate_cost = result == "COST_LIMIT_REACHED" and not terminal_now
    # Further scheduled runs cannot do useful work until an operator acts, so the workflow
    # disables its own schedule. A new halt qualifies only once it is saved (checked below).
    stop = bool(store and not check and (loaded_stop or gate_cost or new_halt))
    upcoming = reminder_due(choices, now) if store and not check else None
    remind = bool(upcoming and not stop and result != "STOPPED"
                  and state.get("approval_reminder") != now.strftime("%Y-%m-%d"))
    first_request = alert_disable = False
    if store and not check:
        if stop:
            first = state.get("stop_requested")
            first_request = first is None
            # A scheduled run after a stop request means the disable call did not take effect.
            if (first and env.get("GITHUB_EVENT_NAME") == "schedule"
                    and not state.get("stop_alerted")
                    and now - datetime.fromisoformat(first) > timedelta(minutes=15)):
                state["stop_alerted"] = now.isoformat()
                alert_disable = True
            state.setdefault("stop_requested", now.isoformat())
        else:
            state.pop("stop_requested", None)
            state.pop("stop_alerted", None)
    persisted = False
    if store and "usage" in state and not unwritable:
        ledger = state["usage"]
        end = int(time.time())
        if ledger.get("open") == key:
            ledger["script_seconds"] = ledger.get("script_seconds", 0) + round(time.monotonic() - started)
            settle(state, env.get("JOB_STARTED_AT"), end, stop)
            ledger.pop("open")
            billed = billed_minutes(env.get("JOB_STARTED_AT"), end) + (STOP_JOB_MINUTES if stop else 0)
        else:
            billed = charge(state, env.get("JOB_STARTED_AT"), end, stop)
        carry_over(state, utcnow(), billed)
        if check:
            state["last_check"] = {"at": now.isoformat(), "result": result}
        elif result != "STOPPED":
            state["last"] = result
        if remind:
            state["approval_reminder"] = now.strftime("%Y-%m-%d")
        try:
            store.save()
            persisted = True
        except Exception:
            # An old write-ahead record remains authoritative if this update was lost.
            if result != "STOPPED" and not check:
                result = "UNKNOWN_ERROR"
                terminal_now = True
    if new_halt and not persisted:
        stop = False
    remaining = None
    if store and "usage" in state:
        limit = approved_limit(check_approval(approval, now) if check else approval, now)
        if limit is not None:
            remaining = max(0, limit - state["usage"]["minutes"])
    summary(env, state, result, remaining, now, upcoming, stop,
            report.items if report is not None else None)
    if stop:
        write_output(env, stop="true")
    if alert_disable:
        notify(env, "예약 자동 비활성화가 적용되지 않았습니다 · Actions에서 Disable workflow를 직접 "
                    "선택하세요 · 상태 기록으로 OCI Apply는 계속 차단됩니다")
    elif terminal_now:
        notify(env, result + (" · 예약 자동 비활성화" if stop else ""))
    elif stop and gate_cost and first_request:
        notify(env, cost_stop_message(choices, approval, now))
    elif remind:
        notify(env, f"{upcoming} OCI_MONTHLY_APPROVAL 등록 필요 · 현재 승인 만료 "
                    f"{time_pair(approval_expiry(now))}")
    failed = ((terminal_now and result != "SUCCESS") or unreserved or unwritable
              or result == "CHECK_FAILED")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(phase=sys.argv[1] if len(sys.argv) > 1 else "all"))
