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
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cost_guard import oci_headroom, reserve

REGION = "ap-osaka-1"
STACK = "ai-media-group"
SHAPE = "VM.Standard.A1.Flex"
# 크기 우선순위 (OCPU, GB). 무료 합계(2 OCPU·12 GB)를 넘는 값은 어디서도 허용하지 않는다.
TIERS = ((2, 12), (2, 8), (1, 6), (1, 4))
MAX_OCPUS, MAX_GB = 2, 12
VAR_OCPUS, VAR_MEMORY = "instance_ocpus", "instance_memory_gbs"
STATE_BRANCH = "oci-auto-retry-state"
STATE_PATH = "state.json"
NETWORK_TYPES = {"oci_core_vcn", "oci_core_subnet", "oci_core_internet_gateway",
                 "oci_core_default_route_table"}
ACTIVE = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
TERMINAL = {"SUCCESS", "AUTH_ERROR", "PERMISSION_ERROR", "QUOTA_ERROR",
            "PLAN_VALIDATION_FAILED", "UNKNOWN_ERROR", "ALREADY_EXISTS"}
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


def validate_plan(plan, target, tier=TIERS[0]):
    require(tier in TIERS and tier[0] <= MAX_OCPUS and tier[1] <= MAX_GB)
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
    require((resource.get("type"), resource.get("address"), resource.get("provider_name"))
            == ("oci_core_instance", target["address"], "registry.terraform.io/oracle/oci"))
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
    require(shape.get("ocpus") == tier[0] and shape.get("memory_in_gbs") == tier[1])
    # Fault Domain 은 지정하지 않고 OCI 가 자동 배치하게 둔다.
    require(not after.get("fault_domain"))
    source, = after["source_details"]
    require(source.get("source_type") == "image" and source.get("source_id") == target["image"])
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
    for field in ("display_name", "shape", "compartment_id", "availability_domain", "metadata",
                  "extended_metadata", "capacity_reservation_id", "dedicated_vm_host_id",
                  "compute_cluster_id", "instance_configuration_id", "launch_volume_attachments",
                  "licensing_configs", "cluster_placement_group_id"):
        require(not unknown.get(field))
    for block, fields in (
        ("shape_config", ("ocpus", "memory_in_gbs")),
        ("source_details", ("source_type", "source_id", "boot_volume_size_in_gbs",
                            "boot_volume_vpus_per_gb", "kms_key_id")),
        ("create_vnic_details", ("assign_public_ip", "subnet_id", "vlan_id")),
    ):
        values = unknown.get(block)
        if values:
            require(isinstance(values, list) and len(values) == 1)
            require(not any(values[0].get(field) for field in fields))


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


def can_wait_for_existing_job(error):
    if isinstance(error, (TimeoutError, ConnectionError, URLError)):
        return True
    if not type(error).__module__.startswith("oci."):
        return False
    return (type(error).__name__ == "RequestException"
            or getattr(error, "status", None) in {409, 429, 502, 503, 504})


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


def auth_config(oci, env):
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
    def __init__(self, env):
        import oci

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
        require(stack.id == self.stack_id and stack.display_name == STACK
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

    def set_tier(self, tier):
        """Stack 변수만 바꾼다 (이미 선언된 변수여야 함). 진행 중 Job 이 없을 때만 호출."""
        require(tier in TIERS)
        response = self.rm.get_stack(self.stack_id)
        stack = response.data
        etag = (getattr(response, "headers", None) or {}).get("etag")
        current = dict(getattr(stack, "variables", None) or {})
        require(VAR_OCPUS in current and VAR_MEMORY in current)
        want = {VAR_OCPUS: str(tier[0]), VAR_MEMORY: str(tier[1])}
        if all(str(current[key]) == value for key, value in want.items()):
            return
        details = self.oci.resource_manager.models.UpdateStackDetails(
            variables=dict(current, **want))
        # ETag 가 있으면 If-Match 로 보내, 읽은 뒤 누가 Stack 을 바꿨으면 거부(412)된다.
        if etag:
            self.rm.update_stack(self.stack_id, details, if_match=etag)
        else:
            self.rm.update_stack(self.stack_id, details)
        self.require_stack_tier(tier)

    def require_stack_tier(self, tier):
        """Stack 변수가 계획한 크기 그대로인지 다시 읽어 확인 (Plan~Apply 사이 변경 감지)."""
        current = dict(getattr(self.rm.get_stack(self.stack_id).data, "variables", None) or {})
        require(str(current.get(VAR_OCPUS)) == str(tier[0])
                and str(current.get(VAR_MEMORY)) == str(tier[1]))

    def capacity(self, target):
        """선택 기능. 크기별 가용 용량 보고서. 실패·미지원이면 None (순환으로 되돌아감)."""
        try:
            models = self.oci.core.models
            details = models.CreateComputeCapacityReportDetails(
                compartment_id=self.tenancy, availability_domain=target["ad"],
                shape_availabilities=[models.CreateCapacityReportShapeAvailabilityDetails(
                    instance_shape=SHAPE,
                    instance_shape_config=models.CapacityReportInstanceShapeConfig(
                        ocpus=o, memory_in_gbs=m)) for o, m in TIERS])
            report = self.compute.create_compute_capacity_report(details).data
            result = {}
            for item in report.shape_availabilities:
                config = item.instance_shape_config
                key = (int(config.ocpus), int(config.memory_in_gbs))
                if key in TIERS and item.availability_status == "AVAILABLE" \
                        and (item.available_count or 0) >= 1:
                    result[key] = result.get(key, 0) + item.available_count
            return result
        except Exception:
            return None

    def check_cost(self, target, approval, inventory, now, tier=TIERS[0]):
        _, a1, compartments, domains = inventory
        require(tier in TIERS)
        require(oci_headroom(approval, a1, 0, now, *tier), "COST_LIMIT_REACHED")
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
        require(oci_headroom(approval, a1, total, now, *tier), "COST_LIMIT_REACHED")
        subnet = self.network.get_subnet(target["subnet"]).data
        require(subnet.lifecycle_state == "AVAILABLE" and subnet.prohibit_public_ip_on_vnic is False)
        image = self.compute.get_image(target["image"]).data
        require(image.lifecycle_state == "AVAILABLE" and image.compartment_id is None
                and re.fullmatch(r"Canonical-Ubuntu-24\.04-Minimal-aarch64-[0-9.]+-\d+",
                                 image.display_name))

    def jobs(self):
        return list(self.pages(self.rm.list_jobs, stack_id=self.stack_id,
                               sort_by="TIMECREATED", sort_order="DESC"))

    def job(self, job_id):
        return self.rm.get_job(job_id).data

    def submit(self, operation, name, plan_id=None):
        models = self.oci.resource_manager.models
        if operation == "PLAN":
            details = models.PlanJobOperationDetails()
        else:
            details = models.ApplyJobOperationDetails(
                execution_plan_strategy="FROM_PLAN_JOB_ID", execution_plan_job_id=plan_id)
        request = models.CreateJobDetails(stack_id=self.stack_id, display_name=name,
                                          job_operation_details=details)
        return self.rm.create_job(request, opc_retry_token=name).data

    def reviewed_archive(self, target, job_id=None):
        response = (self.rm.get_job_tf_config(job_id) if job_id
                    else self.rm.get_stack_tf_config(self.stack_id))
        require(archived_digest(read_payload(response)) == target["config_sha256"])

    def validate(self, job_id, target, tier=TIERS[0]):
        self.reviewed_archive(target, job_id)
        payload = read_payload(self.rm.get_job_tf_plan(job_id, tf_plan_format="JSON"))
        try:
            validate_plan(json.loads(payload), target, tier)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Halt("PLAN_VALIDATION_FAILED") from None

    def failure(self, job_id):
        return job_failure(read_payload(self.rm.get_job_logs_content(job_id))
                           .decode("utf-8", errors="replace"))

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
                and instance.image_id == target["image"] and instance.shape == SHAPE
                and (instance.shape_config.ocpus, instance.shape_config.memory_in_gbs) in TIERS,
                "ALREADY_EXISTS")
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
        return {"name": instance.display_name, "region": REGION, "ocpus": instance.shape_config.ocpus,
                "ram_gb": instance.shape_config.memory_in_gbs,
                "fault_domain": getattr(instance, "fault_domain", None), "boot_gb": 100, "ip": "할당됨" if addresses[0] else None, "state": "RUNNING",  # 실제 주소는 공개 저장소에 남기지 않는다
                "created_at": instance.time_created.isoformat(), "confirmed_at": timestamp()}


class GitHubState:
    def __init__(self, env):
        repo = env["GITHUB_REPOSITORY"]
        require(repo.lower() == "lsyzxc123-tech/oci-auto-retry", "UNKNOWN_ERROR")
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
    def __init__(self, store, api, target, approval, deadline):
        self.store = store
        self.state = store.data
        self.api = api
        self.target = target
        self.approval = approval
        self.deadline = deadline

    def current_tier(self):
        rotation = TIERS[self.state.get("tier_index", 0) % len(TIERS)]
        if self.approval.get("capacity_report") is not True:
            return rotation
        available = self.api.capacity(self.target)
        self.state["capacity_report"] = "OK" if available is not None else "UNAVAILABLE"
        if not available:
            return rotation  # 조회 불가이거나 가용 없음 → 기존 순환 유지
        for tier in TIERS:  # 우선순위 순서로 가용한 첫 크기
            if tier in available:
                return tier
        return rotation

    @staticmethod
    def pending_tier(pending):
        tier = tuple(pending.get("tier") or TIERS[0])
        require(tier in TIERS)
        return tier

    def available(self, seconds):
        return time.monotonic() + seconds < self.deadline

    def submit(self, operation, plan_id=None, tier=TIERS[0]):
        name = "oci-retry-" + str(uuid.uuid4())
        pending = {"name": name, "operation": operation, "time": timestamp(),
                   "tier": list(tier)}
        if plan_id:
            pending["plan_id"] = plan_id
            self.state["attempts"] = self.state.get("attempts", 0) + 1
            tries = self.state.setdefault("tier_attempts", {})
            key = f"{tier[0]}/{tier[1]}"
            tries[key] = tries.get(key, 0) + 1
        self.state["pending"] = pending
        self.store.save()
        try:
            job = self.api.submit(operation, name, plan_id)
        except Exception as error:
            status = api_status(error)
            if status in {"AUTH_ERROR", "PERMISSION_ERROR", "QUOTA_ERROR"}:
                raise Halt(status) from None
            # A timeout, 409, 429 or 5xx can leave the submission outcome unknown.
            raise Ambiguous from None
        require(job.stack_id == self.api.stack_id and job.display_name == name
                and job.operation == operation and job.id, "UNKNOWN_ERROR")
        pending["id"] = job.id
        self.store.save()
        return job

    def poll(self, job):
        while job.lifecycle_state in ACTIVE and self.available(18):
            time.sleep(7)
            job = self.api.job(job.id)
        return job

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
        self.state["binding"] = binding
        self.store.save()
        inventory = self.api.inspect(self.target)
        instances = inventory[0]
        jobs = self.api.jobs()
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
        if pending:
            if pending.get("id"):
                job = self.api.job(pending["id"])
            else:
                matches = [job for job in jobs if job.display_name == pending["name"]
                           and job.operation == pending["operation"]]
                require(len(matches) <= 1, "UNKNOWN_ERROR")
                if not matches:
                    if instances:
                        return self.finish_instance(instances)
                    # Never discard a write-ahead record based on absence in ListJobs.
                    return "JOB_IN_PROGRESS"
                job = matches[0]
                pending["id"] = job.id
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
            tier = self.current_tier()
            self.api.check_cost(self.target, self.approval, inventory, utcnow(), tier)
            self.api.reviewed_archive(self.target)
            if not self.available(12):
                return "JOB_IN_PROGRESS"
            self.api.set_tier(tier)
            job = self.submit("PLAN", tier=tier)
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
        if not self.available(40):
            return "JOB_IN_PROGRESS"
        tier = self.pending_tier(pending)
        self.api.validate(job.id, self.target, tier)
        self.api.reviewed_archive(self.target)
        inventory = self.api.inspect(self.target)
        if inventory[0]:
            return self.finish_instance(inventory[0])
        if any(current.lifecycle_state in ACTIVE for current in self.api.jobs()):
            return "JOB_IN_PROGRESS"
        self.api.require_stack_tier(tier)
        self.api.check_cost(self.target, self.approval, inventory, utcnow(), tier)
        if not self.available(20):
            return "JOB_IN_PROGRESS"
        apply = self.submit("APPLY", job.id, tier)
        return self.finish_apply(apply, [], self.state["pending"])

    def finish_apply(self, job, instances, pending):
        job = self.poll(job)
        if job.lifecycle_state in ACTIVE:
            if len(instances) == 1 and instances[0].lifecycle_state in {"PROVISIONING", "STARTING"}:
                return self.finish_instance(instances)
            return "JOB_IN_PROGRESS"
        if job.lifecycle_state == "SUCCEEDED":
            if not instances and self.available(25):
                instances = self.api.inspect(self.target)[0]
            if not instances:
                require(utcnow() - datetime.fromisoformat(pending["time"]) < timedelta(hours=24),
                        "UNKNOWN_ERROR")
                return "INSTANCE_PROVISIONING"
            return self.finish_instance(instances)
        if job.lifecycle_state == "FAILED":
            failure = self.api.failure(job.id)
            if failure == "CAPACITY_UNAVAILABLE" and not pending.get("external"):
                if instances:
                    return self.finish_instance(instances)
                self.state.pop("pending")
                # 용량 부족: 다음 실행은 다음 크기로 (끝까지 가면 처음으로)
                self.state["tier_index"] = (self.state.get("tier_index", 0) + 1) % len(TIERS)
                return failure
            raise Halt(failure if failure != "CAPACITY_UNAVAILABLE" else "UNKNOWN_ERROR")
        raise Halt("UNKNOWN_ERROR")


def notify(env, result):
    token = env.get("TELEGRAM_BOT_TOKEN")
    chat = env.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        return
    payload = json.dumps({"chat_id": chat, "text": f"OCI auto retry: {result}"}).encode()
    try:
        request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                          headers={"Content-Type": "application/json"})
        with open_request(request, timeout=4):
            pass
    except Exception:
        print("Telegram delivery could not be confirmed.")


def time_pair(moment):
    return f"{moment:%Y-%m-%d %H:%M:%S} UTC / {moment.astimezone(timezone(timedelta(hours=9))):%Y-%m-%d %H:%M:%S} KST"


REASONS = {
    "SUCCESS": "실행 중인 서버와 Stack 소속을 확인했습니다.",
    "STOPPED": "자동화 중단 상태가 저장되어 있습니다.",
    "ALREADY_EXISTS": "동일 이름의 서버가 이미 있으며 소속 또는 상태 확인이 필요합니다.",
    "CAPACITY_UNAVAILABLE": "실패한 Apply 로그에 Out of host capacity가 기록되었습니다.",
    "JOB_IN_PROGRESS": "기존 Job 진행 중, 실행 시간 부족 또는 제출 결과 확인 대기 중입니다.",
    "INSTANCE_PROVISIONING": "서버 프로비저닝 또는 OCI 조회 결과 반영을 기다리는 중입니다.",
    "AUTH_ERROR": "OCI 자격 증명 확인에 실패했습니다.",
    "PERMISSION_ERROR": "OCI 읽기 또는 Job 권한을 확인할 수 없습니다.",
    "QUOTA_ERROR": "OCI 서비스 한도 또는 할당량 오류가 확인되었습니다.",
    "PLAN_VALIDATION_FAILED": "대상 Stack, 구성 또는 JSON Plan 안전 조건을 확인할 수 없습니다.",
    "COST_LIMIT_REACHED": "월별 승인, OCI 무료 한도 또는 저장소 시간 예산을 확인하세요.",
    "UNKNOWN_ERROR": "예상치 못한 오류입니다. 원본 응답은 출력하지 않습니다.",
}


def summary(env, state, result, remaining, now):
    next_run = now.replace(minute=17, second=0, microsecond=0)
    if next_run <= now:
        next_run += timedelta(hours=1)
    server = state.get("server")
    stopped = (state.get("halt") or (state.get("paused") and "수동 중단")
               or (result == "COST_LIMIT_REACHED" and "월별 비용 게이트"))
    lines = ["## OCI ARM 확보", f"- 실행 시각 · {time_pair(now)}",
             f"- 결과 · {result} · {REASONS[result]}",
             f"- 누적 Apply 시도 · {state.get('attempts', 0)}",
             f"- 다음 예약 예정 · {time_pair(next_run)}",
             f"- 서버 · {'RUNNING 확인' if server else 'RUNNING 확인 전'}",
             f"- 크기별 Apply 시도 · {state.get('tier_attempts', {})} · 다음 시도 {TIERS[state.get('tier_index', 0) % len(TIERS)]}",
             f"- 월간 저장소 예약 시간 · {state.get('usage', {}).get('minutes', 0)}분",
             f"- 월간 완료된 스크립트 시간 합계 · {state.get('usage', {}).get('script_seconds', 0)}초",
             f"- 저장소 예산 잔여 추정 · {remaining}분" if remaining is not None
             else "- 저장소 예산 잔여 추정 · 미산정",
             f"- 중단 · {stopped or '아니오'}"]
    if server:
        lines += [f"- 서버 · {server['name']} · {server['region']} · {server['state']}",
                  f"- 사양 · {server['ocpus']} OCPU / {server['ram_gb']} GB / {server['boot_gb']} GB · FD {server.get('fault_domain') or '미확인'}",
                  f"- 공인 IP · {server['ip'] or '미할당'} (주소는 OCI 콘솔에서 확인)",
                  f"- 인스턴스 생성 시각 · {time_pair(datetime.fromisoformat(server['created_at']))}",
                  f"- RUNNING 확인 시각 · {time_pair(datetime.fromisoformat(server['confirmed_at']))}"]
    text = "\n".join(lines) + "\n"
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text)
    else:
        print(result)


def main(env=None):
    env = os.environ if env is None else env
    now = utcnow()
    deadline = time.monotonic() + 75
    remaining = None
    state = {}
    store = None
    terminal_now = False
    reserved = False
    started = time.monotonic()
    try:
        store = GitHubState(env)
        state = store.data
        approval = json.loads(env.get("MONTHLY_APPROVAL") or "{}")
        allowed, remaining = reserve(state, approval, now)
        if state.get("halt"):
            result = "STOPPED"
        elif state.get("paused"):
            result = "STOPPED"
        elif not allowed:
            result = "COST_LIMIT_REACHED"
        else:
            store.save()
            reserved = True
            target = json.loads(env.get("OCI_TARGET") or "{}")
            validate_target(target)
            api = OCI(env)
            result = Retry(store, api, target, approval, deadline).run()
            terminal_now = result in TERMINAL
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
    if store and result != "STOPPED":
        if terminal_now:
            state["halt"] = result
        state["last"] = result
        if reserved:
            usage = state["usage"]
            usage["script_seconds"] = usage.get("script_seconds", 0) + round(time.monotonic() - started)
        try:
            store.save()
        except Exception:
            # An old write-ahead record remains authoritative if this update was lost.
            result = "UNKNOWN_ERROR"
            terminal_now = True
    summary(env, state, result, remaining, now)
    if terminal_now:
        notify(env, result)
    return int(terminal_now and result != "SUCCESS")


if __name__ == "__main__":
    sys.exit(main())
