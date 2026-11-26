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

from cost_guard import (approvals, month_key, oci_headroom, reminder_due, reserve,
                        select_approval, settle)

REGION = "ap-osaka-1"
STACK = "ai-media-group"
SHAPE = "VM.Standard.A1.Flex"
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
    require(shape.get("ocpus") == 2 and shape.get("memory_in_gbs") == 12)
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

    def check_cost(self, target, approval, inventory, now):
        _, a1, compartments, domains = inventory
        require(oci_headroom(approval, a1, 0, now), "COST_LIMIT_REACHED")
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
        require(oci_headroom(approval, a1, total, now), "COST_LIMIT_REACHED")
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

    def validate(self, job_id, target):
        self.reviewed_archive(target, job_id)
        payload = read_payload(self.rm.get_job_tf_plan(job_id, tf_plan_format="JSON"))
        try:
            validate_plan(json.loads(payload), target)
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
                and instance.shape_config.ocpus == 2 and instance.shape_config.memory_in_gbs == 12,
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
        return {"name": instance.display_name, "region": REGION, "ocpus": 2, "ram_gb": 12,
                "boot_gb": 100, "ip": addresses[0], "state": "RUNNING",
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

    def available(self, seconds):
        return time.monotonic() + seconds < self.deadline

    def submit(self, operation, plan_id=None):
        name = "oci-retry-" + str(uuid.uuid4())
        pending = {"name": name, "operation": operation, "time": timestamp()}
        if plan_id:
            pending["plan_id"] = plan_id
            self.state["attempts"] = self.state.get("attempts", 0) + 1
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
            self.api.check_cost(self.target, self.approval, inventory, utcnow())
            self.api.reviewed_archive(self.target)
            if not self.available(12):
                return "JOB_IN_PROGRESS"
            job = self.submit("PLAN")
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
        self.api.validate(job.id, self.target)
        self.api.reviewed_archive(self.target)
        inventory = self.api.inspect(self.target)
        if inventory[0]:
            return self.finish_instance(inventory[0])
        if any(current.lifecycle_state in ACTIVE for current in self.api.jobs()):
            return "JOB_IN_PROGRESS"
        self.api.check_cost(self.target, self.approval, inventory, utcnow())
        if not self.available(20):
            return "JOB_IN_PROGRESS"
        apply = self.submit("APPLY", job.id)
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
                return failure
            raise Halt(failure if failure != "CAPACITY_UNAVAILABLE" else "UNKNOWN_ERROR")
        raise Halt("UNKNOWN_ERROR")


def notify(env, text):
    token = env.get("TELEGRAM_BOT_TOKEN")
    chat = env.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        return
    payload = json.dumps({"chat_id": chat, "text": f"OCI auto retry: {text}"}).encode()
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


SLOTS = (17,)
FAST_SLOTS = (17, 37, 57)


def next_slot(now, fast):
    hour = now.replace(minute=0, second=0, microsecond=0)
    for offset in (0, 1):
        for minute in FAST_SLOTS if fast else SLOTS:
            slot = hour + timedelta(hours=offset, minutes=minute)
            if slot > now:
                return slot


def approval_expiry(now):
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


def summary(env, state, result, remaining, now, upcoming=None, stop=False):
    next_run = next_slot(now, env.get("OCI_RETRY_FAST") != "false")
    server = state.get("server")
    stopped = (state.get("halt") or (state.get("paused") and "수동 중단")
               or (result == "COST_LIMIT_REACHED" and "월별 비용 게이트"))
    lines = ["## OCI ARM 확보", f"- 실행 시각 · {time_pair(now)}",
             f"- 결과 · {result} · {REASONS[result]}",
             f"- 누적 Apply 시도 · {state.get('attempts', 0)}",
             f"- 다음 예약 예정 · {time_pair(next_run)}",
             f"- 서버 · {'RUNNING 확인' if server else 'RUNNING 확인 전'}",
             f"- 월간 저장소 예약 시간 · {state.get('usage', {}).get('minutes', 0)}분",
             f"- 월간 완료된 스크립트 시간 합계 · {state.get('usage', {}).get('script_seconds', 0)}초",
             f"- 저장소 예산 잔여 추정 · {remaining}분" if remaining is not None
             else "- 저장소 예산 잔여 추정 · 미산정",
             f"- 중단 · {stopped or '아니오'}"]
    if stop:
        lines.append("- 예약 · 자동 비활성화 요청 (재개하려면 원인 해결 후 Workflow를 다시 활성화)")
    if upcoming:
        lines.append(f"- 다음 달 승인 · {upcoming} 미등록 · 현재 승인 만료 "
                     f"{time_pair(approval_expiry(now))}")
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


def main(env=None):
    env = os.environ if env is None else env
    now = utcnow()
    deadline = time.monotonic() + 75
    remaining = None
    state = {}
    store = None
    terminal_now = False
    reserved = False
    persisted = False
    upcoming = None
    started = time.monotonic()
    try:
        store = GitHubState(env)
        state = store.data
        persisted = True
        try:
            choices = approvals(json.loads(env.get("MONTHLY_APPROVAL") or "{}"))
        except ValueError:
            choices = []
        approval = select_approval(choices, now)
        upcoming = reminder_due(choices, now)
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
    if store and terminal_now and result != "STOPPED":
        state["halt"] = result
    # Further scheduled runs cannot do useful work until an operator acts, so the workflow
    # disables its own schedule. Only decisions read from or recorded in state qualify.
    stop = bool(store and (state.get("halt") or state.get("paused")
                           or result in {"STOPPED", "COST_LIMIT_REACHED"}))
    remind = bool(store and upcoming and not stop and result != "STOPPED"
                  and state.get("approval_reminder") != now.strftime("%Y-%m-%d"))
    if store and result != "STOPPED":
        state["last"] = result
        if remind:
            state["approval_reminder"] = now.strftime("%Y-%m-%d")
        if reserved:
            usage = state["usage"]
            usage["script_seconds"] = usage.get("script_seconds", 0) + round(time.monotonic() - started)
            settle(state, env.get("JOB_STARTED_AT"), int(time.time()), stop)
        try:
            store.save()
        except Exception:
            # An old write-ahead record remains authoritative if this update was lost.
            result = "UNKNOWN_ERROR"
            terminal_now = True
            persisted = False
    stop = stop and persisted
    summary(env, state, result, remaining, now, upcoming, stop)
    if stop and env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write("stop=true\n")
    if terminal_now:
        notify(env, result + (" · 예약 자동 비활성화" if stop else ""))
    elif stop and result == "COST_LIMIT_REACHED":
        notify(env, f"{result} · 예약 자동 비활성화 · {month_key(now)} 승인 또는 분 예산 확인 후 "
                    "Workflow를 다시 활성화하세요")
    elif remind:
        notify(env, f"{upcoming} OCI_MONTHLY_APPROVAL 등록 필요 · 현재 승인 만료 "
                    f"{time_pair(approval_expiry(now))}")
    return int(terminal_now and result != "SUCCESS")


if __name__ == "__main__":
    sys.exit(main())
