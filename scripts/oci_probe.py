"""Read-only OCI inventory and Always Free headroom probe for the AMD Micro deployment plan.

Runs in GitHub Actions with the existing repository secrets, so the API key never leaves
GitHub. Every SDK request goes through a guard on BaseClient.call_api that allows only GET
and HEAD, plus the read-only POST RequestSummarizedUsages; anything else is refused before a
request is built. OCIDs and IP addresses are masked in the report, and errors are reported
as status codes only.
"""

import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import oci_retry as core  # noqa: E402

# The SDK passes operation names in snake_case.
READ_ONLY_POST = {"request_summarized_usages"}
MICRO_SHAPE = "VM.Standard.E2.1.Micro"
A1_SHAPE = "VM.Standard.A1.Flex"
FREE_STORAGE_GB = 200
MICRO_BOOT_GB = 50
ARM_BOOT_GB = 100
FREE_BACKUPS = 5
FREE_VCNS = 2
DG_NAME = "oci-retry-micro"
MICRO_NAME = "oci-retry-micro"
LIMITS = (
    ("compute", "vm-standard-e2-1-micro-count", True),
    ("compute", "standard-e2-micro-core-count", True),
    ("compute", "standard-a1-core-count", True),
    ("compute", "standard-a1-memory-count", True),
    # Resource Manager: tenancy-wide concurrent jobs (a 429 may come from this, 12-08 review).
    ("resource-manager", "concurrent-job-count", False),
)


class ReadOnlyViolation(Exception):
    pass


def install_guard(oci):
    """Refuse every non-read SDK request. Idempotent."""
    base = oci.base_client.BaseClient
    if guard_active(oci):
        return
    original = base.call_api

    def guarded(self, *args, **kwargs):
        method = str(kwargs.get("method", args[1] if len(args) > 1 else "")).upper()
        operation = kwargs.get("operation_name")
        if method not in ("GET", "HEAD") and not (method == "POST" and operation in READ_ONLY_POST):
            raise ReadOnlyViolation(f"{method} {operation}")
        return original(self, *args, **kwargs)

    guarded.read_only_guard = True
    base.call_api = guarded


def guard_active(oci):
    return getattr(oci.base_client.BaseClient.call_api, "read_only_guard", None) is True


def mask(value):
    text = str(value or "")
    if text.startswith("ocid1."):
        return "…" + text[-6:]
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", text):
        return ".".join(text.split(".")[:2]) + ".x.x"
    return text


FAILED_JOBS_READ = 2
ERROR_LINE_LIMIT = 200


def first_error(log):
    """The first error line of a Terraform job log, safe to print: colour codes dropped, OCIDs
    and IPv4 addresses masked, cut to a fixed length."""
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    found = re.search(r"(?im)error:\s*([^\r\n]+)", log)
    if not found:
        return "오류 줄 없음"
    line = re.sub(r"ocid1\.[A-Za-z0-9._-]+", lambda m: mask(m.group(0)), found.group(1))
    line = re.sub(r"\b\d+\.\d+\.\d+\.\d+\b", lambda m: mask(m.group(0)), line)
    line = re.sub(r"\s+", " ", line).strip()
    return line if len(line) <= ERROR_LINE_LIMIT else line[:ERROR_LINE_LIMIT] + "…"


def ad_suffix(name):
    return str(name).split(":")[-1]


class Report:
    def __init__(self):
        self.lines = []
        self.failures = 0

    def section(self, title):
        self.lines.append(f"\n### {title}")

    def row(self, name, value):
        self.lines.append(f"- {name} · {value}")

    def fail(self, name, error):
        self.failures += 1
        code = "READ_ONLY_GUARD" if isinstance(error, ReadOnlyViolation) else core.api_status(error)
        self.lines.append(f"- {name} · 확인 실패 · {code}")

    def text(self):
        return "\n".join(self.lines).strip() + "\n"


def pages(method, *args, **kwargs):
    for _ in range(50):
        response = method(*args, **kwargs)
        data = response.data
        # Some list APIs return a collection object with `items` instead of a list.
        yield from (data if isinstance(data, list) else data.items)
        if not getattr(response, "next_page", None):
            return
        kwargs["page"] = response.next_page


class Probe:
    def __init__(self, oci, config, signer, env, now):
        options = {"signer": signer, "timeout": (5, 20),
                   "retry_strategy": oci.retry.NoneRetryStrategy()}
        self.oci = oci
        self.env = env
        self.now = now
        self.tenancy = config["tenancy"]
        self.config = config
        self.options = options
        self.identity = oci.identity.IdentityClient(config, **options)
        self.compute = oci.core.ComputeClient(config, **options)
        self.storage = oci.core.BlockstorageClient(config, **options)
        self.network = oci.core.VirtualNetworkClient(config, **options)
        self.limits = oci.limits.LimitsClient(config, **options)
        self.quotas = oci.limits.QuotasClient(config, **options)
        self.rm = oci.resource_manager.ResourceManagerClient(config, **options)
        self.usage = oci.usage_api.UsageapiClient(config, **options)
        self.report = Report()
        self.facts = {}

    def step(self, name, action):
        try:
            return action()
        except Exception as error:
            self.report.fail(name, error)
            return None

    # ------------------------------------------------------------------ sections

    def account(self):
        r = self.report
        r.section("계정·리전")
        enabled = self.env.get("OCI_RETRY_ENABLED", "")
        r.row("GitHub OCI_RETRY_ENABLED", enabled or "없음")
        self.facts["github_off"] = enabled != "true"
        tenancy = self.step("테넌시", lambda: self.identity.get_tenancy(self.tenancy).data)
        subscriptions = self.step("리전 구독", lambda: list(pages(
            self.identity.list_region_subscriptions, self.tenancy)))
        if subscriptions is not None:
            home = [s.region_name for s in subscriptions if s.is_home_region]
            r.row("홈 리전", ", ".join(home) or "?")
            r.row("구독 리전", ", ".join(sorted(s.region_name for s in subscriptions)))
            self.facts["home_osaka"] = home == [core.REGION]
        if tenancy is not None:
            r.row("홈 리전 키", tenancy.home_region_key)
        domains = self.step("가용성 도메인", lambda: list(pages(
            self.identity.list_availability_domains, self.tenancy)))
        self.domains = domains or []
        r.row("가용성 도메인", ", ".join(ad_suffix(d.name) for d in self.domains) or "?")
        compartments = self.step("구획", lambda: [c for c in pages(
            self.identity.list_compartments, self.tenancy, compartment_id_in_subtree=True,
            access_level="ANY") if c.lifecycle_state == "ACTIVE"])
        self.compartments = [self.tenancy] + [c.id for c in compartments or []]
        r.row("활성 구획 수(루트 포함)", len(self.compartments))

    def caller(self):
        r = self.report
        r.section("API 키 사용자 권한(IAM 자동 설정 가능 여부)")
        user = self.env.get("OCI_USER", "")
        memberships = self.step("그룹 멤버십", lambda: list(pages(
            self.identity.list_user_group_memberships, self.tenancy, user_id=user)))
        if memberships is not None:
            names = []
            for item in memberships:
                group = self.step("그룹 이름", lambda: self.identity.get_group(item.group_id).data)
                if group is not None:
                    names.append(group.name)
            r.row("소속 그룹", ", ".join(sorted(names)) or "없음(Identity Domain 그룹일 수 있음)")
            self.facts["admin"] = "Administrators" in names
        domains = self.step("Identity Domain", lambda: list(pages(
            self.identity.list_domains, self.tenancy)))
        self.identity_domains = domains or []
        if domains is not None:
            r.row("Identity Domain", ", ".join(f"{d.display_name}({d.type}, {d.lifecycle_state})"
                                              for d in domains) or "없음(레거시 IAM)")
        default = [d for d in self.identity_domains if d.display_name == "Default"]
        if default:
            client = self.oci.identity_domains.IdentityDomainsClient(
                self.config, service_endpoint=default[0].url, **self.options)
            groups = self.step("Dynamic Group 목록", lambda: client.list_dynamic_resource_groups(
                attributes="displayName", count=200).data)
            if groups is not None:
                names = [g.display_name for g in groups.resources or []]
                r.row("Dynamic Group 수", len(names))
                r.row(f"이름 '{DG_NAME}' 사용 중", "예" if DG_NAME in names else "아니오")
        else:
            groups = self.step("Dynamic Group 목록(레거시)", lambda: list(pages(
                self.identity.list_dynamic_groups, self.tenancy)))
            if groups is not None:
                r.row("Dynamic Group 수", len(groups))
                r.row(f"이름 '{DG_NAME}' 사용 중",
                      "예" if any(g.name == DG_NAME for g in groups) else "아니오")
        policies = self.step("루트 Policy 목록", lambda: list(pages(
            self.identity.list_policies, self.tenancy)))
        if policies is not None:
            r.row("루트 구획 Policy 수", len(policies))
            r.row(f"이름 '{DG_NAME}' 사용 중",
                  "예" if any(p.name == DG_NAME for p in policies) else "아니오")
            dynamic = sum("dynamic-group" in s.lower() for p in policies for s in p.statements)
            r.row("dynamic-group 문장 수", dynamic)

    def limit_rows(self):
        r = self.report
        r.section("서비스 한도(사용/가용)")
        ad = self.domains[0].name if self.domains else None
        for service, name, per_ad in LIMITS:
            def read(service=service, name=name, per_ad=per_ad):
                kwargs = {"availability_domain": ad} if per_ad and ad else {}
                value = self.limits.get_resource_availability(
                    service, name, self.tenancy, **kwargs).data
                return value.used, value.available
            got = self.step(f"{service}/{name}", read)
            if got is not None:
                r.row(f"{service}/{name}", f"사용 {got[0]} · 가용 {got[1]}")
                self.facts[name] = got
        # Optional: the Quotas API may be unavailable for this account type, which is not a
        # failure of the probe. Type and HTTP status only, no raw text.
        try:
            quotas = list(pages(self.quotas.list_quotas, self.tenancy))
            r.row("구획 quota 정책 수", len(quotas))
            for quota in quotas[:10]:
                r.row("quota", f"{quota.name} · {quota.lifecycle_state}")
        except Exception as error:
            r.row("구획 quota 정책", f"확인 불가 · {type(error).__name__} "
                  f"HTTP {getattr(error, 'status', '-')} {str(getattr(error, 'code', '-'))[:40]}")

    def shapes_images(self):
        r = self.report
        r.section("Shape·이미지(AD-1)")
        ad = self.domains[0].name if self.domains else None
        shapes = self.step("Shape 목록", lambda: list(pages(
            self.compute.list_shapes, self.tenancy, availability_domain=ad)))
        if shapes is not None:
            names = {s.shape for s in shapes}
            for shape in (MICRO_SHAPE, A1_SHAPE):
                r.row(f"{shape} 제공", "예" if shape in names else "아니오")
                self.facts[shape] = shape in names
        images = self.step("Ubuntu 24.04 Minimal x86_64 이미지", lambda: self.compute.list_images(
            self.tenancy, operating_system="Canonical Ubuntu",
            operating_system_version="24.04 Minimal", shape=MICRO_SHAPE,
            sort_by="TIMECREATED", sort_order="DESC", limit=3).data)
        if images is not None:
            latest = next((i for i in images if "aarch64" not in i.display_name), None)
            r.row("Micro용 최신 이미지", f"{latest.display_name} ({mask(latest.id)})"
                  if latest else "없음")
            self.facts["micro_image"] = latest is not None

    def inventory(self):
        r = self.report
        before = r.failures
        r.section("기존 인스턴스")
        instances = []
        for compartment in self.compartments:
            found = self.step("인스턴스 목록", lambda: [i for i in pages(
                self.compute.list_instances, compartment) if i.lifecycle_state != "TERMINATED"])
            instances.extend(found or [])
        for item in instances:
            config = item.shape_config
            spec = f"{config.ocpus} OCPU / {config.memory_in_gbs} GB" if config else ""
            r.row(item.display_name, f"{item.shape} · {spec} · {item.lifecycle_state} · "
                                     f"{ad_suffix(item.availability_domain)}")
        complete = r.failures == before and bool(self.domains)
        if not instances:
            r.row("인스턴스", "없음" if complete else "목록 불완전")
        if complete:
            self.facts["micro_count"] = sum(i.shape == MICRO_SHAPE for i in instances)
            self.facts["a1_count"] = sum(i.shape == A1_SHAPE for i in instances)
        # The deployment's own Micro already holds its 50 GB boot volume: count it once.
        ours = any(i.display_name == MICRO_NAME and i.shape == MICRO_SHAPE for i in instances)
        before = r.failures
        r.section("블록 스토리지(무료 200 GB, 백업 5개)")
        boot = block = backups = 0
        for compartment in self.compartments:
            for domain in self.domains:
                for volume in self.step("부트 볼륨", lambda: list(pages(
                        self.storage.list_boot_volumes, availability_domain=domain.name,
                        compartment_id=compartment))) or []:
                    if volume.lifecycle_state != "TERMINATED":
                        boot += volume.size_in_gbs
            for volume in self.step("블록 볼륨", lambda: list(pages(
                    self.storage.list_volumes, compartment_id=compartment))) or []:
                if volume.lifecycle_state != "TERMINATED":
                    block += volume.size_in_gbs
            for lister in (self.storage.list_boot_volume_backups, self.storage.list_volume_backups):
                backups += len([b for b in self.step("볼륨 백업", lambda: list(pages(
                    lister, compartment))) or [] if b.lifecycle_state != "TERMINATED"])
        if r.failures != before or not self.domains:
            r.row("볼륨 합계", "일부 조회 실패 · 합계를 판정하지 않음")
            return
        planned = boot + block + (0 if ours else MICRO_BOOT_GB) + ARM_BOOT_GB
        r.row("부트 볼륨 합계", f"{boot} GB")
        r.row("블록 볼륨 합계", f"{block} GB")
        r.row("백업 수", f"{backups} / {FREE_BACKUPS}")
        if ours:
            r.row(f"ARM 100 GB 추가 후({MICRO_NAME} 50 GB는 현재 합계에 포함)",
                  f"{planned} / {FREE_STORAGE_GB} GB")
        else:
            r.row("Micro 50 GB + ARM 100 GB 추가 후", f"{planned} / {FREE_STORAGE_GB} GB")
        self.facts["storage_after"] = planned
        self.facts["backups"] = backups

    def ssh_open(self, subnet):
        """Whether any security list of the subnet admits TCP 22 from anywhere."""
        for list_id in subnet.security_list_ids or []:
            rules = self.step("Security List", lambda: self.network.get_security_list(
                list_id).data.ingress_security_rules)
            for rule in rules or []:
                ports = getattr(rule.tcp_options, "destination_port_range", None) \
                    if rule.protocol == "6" and rule.tcp_options else None
                if rule.source == "0.0.0.0/0" and (rule.protocol == "all" or (
                        rule.protocol == "6" and (ports is None or ports.min <= 22 <= ports.max))):
                    return True
        return False

    def internet_route(self, subnet):
        table = self.step("Route Table", lambda: self.network.get_route_table(
            subnet.route_table_id).data)
        return any(str(rule.network_entity_id).startswith("ocid1.internetgateway.")
                   and rule.destination == "0.0.0.0/0" for rule in (table.route_rules if table else []))

    def subnets(self, vcns):
        r = self.report
        r.section("Subnet(Micro 배치 후보: 공인 IP 허용 + 인터넷 경로)")
        before = r.failures
        candidates = 0
        for vcn in vcns:
            found = self.step("Subnet 목록", lambda: list(pages(
                self.network.list_subnets, vcn.compartment_id, vcn_id=vcn.id))) or []
            for subnet in found:
                if subnet.lifecycle_state != "AVAILABLE":
                    continue
                public = subnet.prohibit_public_ip_on_vnic is False
                internet = self.internet_route(subnet)
                ssh = self.ssh_open(subnet)
                candidates += public and internet
                r.row(f"{vcn.display_name} / {subnet.display_name} ({mask(subnet.id)})",
                      f"{subnet.cidr_block} · 공인 IP {'허용' if public else '금지'} · "
                      f"인터넷 경로 {'있음' if internet else '없음'} · "
                      f"SSH 22 전체 공개 {'예' if ssh else '아니오'}")
        if not vcns:
            r.row("Subnet", "VCN 없음")
        if r.failures == before:
            self.facts["public_subnets"] = candidates

    def networking(self):
        r = self.report
        r.section("네트워크")
        before = r.failures
        vcns = []
        reserved = 0
        for compartment in self.compartments:
            vcns.extend(self.step("VCN 목록", lambda: list(pages(
                self.network.list_vcns, compartment))) or [])
            reserved += len(self.step("예약 공인 IP", lambda: list(pages(
                self.network.list_public_ips, "REGION", compartment,
                lifetime="RESERVED"))) or [])
        if r.failures == before:
            r.row("VCN 수", f"{len(vcns)} (Free Tier 계정 최대 {FREE_VCNS})")
            r.row("예약 공인 IP 수", reserved)
            for vcn in vcns:
                r.row(f"VCN {vcn.display_name} ({mask(vcn.id)})", vcn.cidr_block)
        self.subnets(vcns)
        try:
            target = json.loads(self.env.get("OCI_TARGET") or "{}")
        except ValueError:
            target = {}
        subnet_id = target.get("subnet") if isinstance(target, dict) else None
        if not subnet_id:
            r.row("대상 Subnet", "OCI_TARGET 변수 없음 · 건너뜀")
            return
        subnet = self.step("대상 Subnet", lambda: self.network.get_subnet(subnet_id).data)
        if subnet is None:
            return
        r.row("대상 Subnet", f"{subnet.display_name} · {subnet.cidr_block} · "
                            f"공인 IP {'금지' if subnet.prohibit_public_ip_on_vnic else '허용'}")
        self.facts["public_subnet"] = subnet.prohibit_public_ip_on_vnic is False
        open_ssh = self.ssh_open(subnet)
        r.row("SSH 22 전체 공개(0.0.0.0/0)", "예" if open_ssh else "아니오")

    def stack(self):
        r = self.report
        r.section("Resource Manager")
        stack_id = self.env.get("OCI_STACK_ID", "")
        stack = self.step("대상 Stack", lambda: self.rm.get_stack(stack_id).data)
        if stack is not None:
            r.row("Stack", f"{stack.display_name} · {stack.lifecycle_state} · "
                           f"구획 {mask(stack.compartment_id)}")
            self.facts["stack_ok"] = (stack.display_name == core.STACK
                                      and stack.lifecycle_state == "ACTIVE")
            r.row("Stack 상태 파일", self.state_marks(stack_id))
        jobs = self.step("Stack Job", lambda: list(pages(
            self.rm.list_jobs, stack_id=stack_id, sort_by="TIMECREATED", sort_order="DESC")))
        if jobs is not None:
            active = [j for j in jobs if j.lifecycle_state in core.ACTIVE]
            r.row("Job 전체 / 진행 중", f"{len(jobs)} / {len(active)}")
            for prefix in (core.GITHUB_PREFIX, core.MICRO_PREFIX):
                mine = [j for j in jobs if str(j.display_name).startswith(prefix)]
                latest = max((j.time_created for j in mine), default=None)
                r.row(f"'{prefix}' Job", f"{len(mine)}건" + (
                    f" · 최근 {core.time_pair(latest)}" if latest else ""))
            self.facts["active_jobs"] = len(active)
            for job in jobs[:5]:
                created = getattr(job, "time_created", None)
                r.row(f"최근 Job · {core.time_pair(created) if created else '?'}",
                      f"{getattr(job, 'operation', '?')} · {job.lifecycle_state}")
            for job in [j for j in jobs[:5] if j.lifecycle_state == "FAILED"][:FAILED_JOBS_READ]:
                created = getattr(job, "time_created", None)
                r.row(f"실패 사유 · {core.time_pair(created) if created else '?'}",
                      f"{getattr(job, 'operation', '?')} · {self.failure_line(job)}")
        if stack is not None:
            self.step("OCI_TARGET 초안", lambda: self.target_draft(stack))

    def state_marks(self, stack_id):
        """Read-only: the serial and the last six characters of the lineage of the Stack's
        Terraform state, and nothing else of it. The state is held in memory only for these two
        values; it is never printed, stored or kept. A missing or unreadable state is said so
        and never fails the probe."""
        try:
            state = json.loads(core.read_payload(self.rm.get_stack_tf_state(stack_id)))
            serial, lineage = state["serial"], state["lineage"]
        except Exception as error:
            if getattr(error, "status", None) == 404:
                return "상태 없음"
            code = core.api_status(error) if getattr(error, "status", None) else type(error).__name__
            return f"읽기 불가({code})"
        finally:
            state = None
        if not isinstance(serial, int) or isinstance(serial, bool) or not isinstance(lineage, str):
            return "읽기 불가(형식)"
        tail = re.sub(r"[^0-9A-Za-z-]", "", lineage)[-6:]
        return f"일련번호 {serial} · 계보 …{tail}"

    def failure_line(self, job):
        """Read-only: why a failed job failed, as the program's own category plus the first
        error line of the job log with identifiers and addresses masked. A log that cannot be
        read is said to be unread; it never fails the probe."""
        try:
            log = core.read_payload(self.rm.get_job_logs_content(job.id)).decode(
                "utf-8", errors="replace")
        except Exception as error:
            return f"사유 미확인(로그 읽기 실패 · {core.api_status(error)})"
        return f"{core.job_failure(log)} · {first_error(log)}"

    def target_draft(self, stack):
        """OCI_TARGET inputs from the Stack. Prints resource names and hashes, never values."""
        import hashlib
        import io
        import zipfile

        r = self.report
        r.section("OCI_TARGET 초안 재료(값 대신 이름·해시만)")
        variables = stack.variables or {}
        r.row("Stack 변수 이름", ", ".join(sorted(variables)) or "없음")
        for name, value in sorted(variables.items()):
            text = str(value or "").strip()
            if text.startswith(("ssh-", "ecdsa-")):
                r.row(f"SSH 공개 키 변수 {name} · ssh_sha256",
                      hashlib.sha256(text.encode()).hexdigest())
        blob = self.step("Stack 구성 ZIP", lambda: core.read_payload(
            self.rm.get_stack_tf_config(stack.id)))
        if blob is None:
            return
        digest = self.step("구성 해시", lambda: core.archived_digest(blob))
        if digest:
            r.row("config_sha256", digest)
        try:
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                sources = {name: archive.read(name).decode("utf-8", "replace")
                           for name in archive.namelist() if name.endswith(".tf")}
        except (zipfile.BadZipFile, OSError, ValueError):
            r.row("구성 파일", "해석 불가")
            return
        r.row("Terraform 파일", ", ".join(sorted(sources)) or "없음")
        kinds = {}
        for text in sources.values():
            for kind, name in re.findall(r'resource\s+"([\w-]+)"\s+"([\w-]+)"', text):
                kinds.setdefault(kind, []).append(name)
        for kind in sorted(kinds):
            r.row(f"리소스 {kind}", ", ".join(sorted(kinds[kind])))
        for text in sources.values():
            for match in re.finditer(r'resource\s+"oci_core_instance"\s+"([\w-]+)"\s*\{', text):
                # A text scan cannot tell the instance's display_name from a nested block's,
                # so only the address is shown; oci_deploy.py reads the real values from the Plan.
                r.row(f"oci_core_instance.{match.group(1)}", "정확한 값은 배포 드라이런의 Plan 기준")
        for flag in ("provisioner", "remote-exec", "local-exec", "tls_private_key", "module "):
            if any(flag in text for text in sources.values()):
                r.row("검토 필요 구문", flag.strip())

    def billing(self):
        r = self.report
        r.section("이번 달 사용량·비용(Usage API, UTC 월)")
        models = self.oci.usage_api.models
        start = self.now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (self.now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

        def query(kind):
            details = models.RequestSummarizedUsagesDetails(
                tenant_id=self.tenancy, time_usage_started=start, time_usage_ended=end,
                granularity="MONTHLY", query_type=kind, group_by=["skuName", "unit"],
                is_aggregate_by_time=True)
            return self.usage.request_summarized_usages(details).data.items or []

        costs = self.step("비용", lambda: query("COST"))
        if costs is not None:
            total = sum(float(item.computed_amount or 0) for item in costs)
            currency = next((item.currency for item in costs if item.currency), "")
            r.row("이번 달 청구 예정 금액", f"{total:.2f} {currency}".strip())
            paid = sorted({item.sku_name for item in costs if float(item.computed_amount or 0) > 0})
            r.row("금액이 발생한 SKU", ", ".join(paid) or "없음")
            self.facts["cost_total"] = total
        usage = self.step("사용량", lambda: query("USAGE"))
        if usage is not None:
            a1 = [item for item in usage if "Ampere A1" in str(item.sku_name)]
            for item in a1:
                r.row(f"A1 · {item.sku_name}", f"{float(item.computed_quantity or 0):.1f} "
                                               f"{item.unit or ''}".strip())
            if not a1:
                r.row("A1 사용량", "없음")

    def verdict(self):
        r = self.report
        f = self.facts
        r.section("판정")
        micro_limit = f.get("vm-standard-e2-1-micro-count")
        checks = [
            ("GitHub 자동 재시도 꺼짐(동시 Apply 방지)", f.get("github_off")),
            ("홈 리전이 오사카", f.get("home_osaka")),
            ("E2.1.Micro Shape 제공", f.get(MICRO_SHAPE)),
            ("Micro 배치 가능한 공개 Subnet 있음",
             f["public_subnets"] > 0 if "public_subnets" in f else None),
            ("E2.1.Micro 한도 여유", micro_limit[1] >= 1 if micro_limit else None),
            ("Ubuntu 24.04 Minimal x86_64 이미지", f.get("micro_image")),
            ("무료 스토리지 200 GB 안(Micro+ARM 추가 후)",
             f["storage_after"] <= FREE_STORAGE_GB if "storage_after" in f else None),
            ("기존 A1 인스턴스 없음", f.get("a1_count") == 0 if "a1_count" in f else None),
            ("대상 Stack ACTIVE", f.get("stack_ok")),
            ("진행 중 Stack Job 없음", f.get("active_jobs") == 0 if "active_jobs" in f else None),
            ("이번 달 비용 0", f.get("cost_total") == 0 if "cost_total" in f else None),
            ("API 키 사용자가 Administrators(IAM 자동 설정 가능)", f.get("admin")),
        ]
        for name, ok in checks:
            r.row(name, {True: "예", False: "아니오", None: "확인 불가"}[ok])
        r.row("확인 실패 항목 수", r.failures)
        return checks

    def run(self):
        for section in (self.account, self.caller, self.limit_rows, self.shapes_images,
                        self.inventory, self.networking, self.stack, self.billing):
            try:
                section()
            except Exception as error:
                self.report.fail(section.__name__, error)
        self.verdict()
        return self.report


def credential_diagnosis(env):
    """Yes/no checks on the API key secrets. Never returns or prints a value."""
    import hashlib

    from cryptography.hazmat.primitives import serialization

    values = {key: env.get(key) or "" for key in core.SECRETS}
    pem = values["OCI_PRIVATE_KEY"]
    checks = [("Secrets 6개 모두 있음", all(values.values())),
              ("OCI_REGION = ap-osaka-1", values["OCI_REGION"] == core.REGION)]
    for key in ("OCI_USER", "OCI_TENANCY", "OCI_FINGERPRINT", "OCI_REGION", "OCI_STACK_ID"):
        checks.append((f"{key} 앞뒤 공백·줄바꿈 없음", values[key] == values[key].strip()))
    checks += [
        ("OCI_USER 형식(ocid1.user.oc1..)", values["OCI_USER"].strip().startswith("ocid1.user.oc1.")),
        ("OCI_TENANCY 형식(ocid1.tenancy.oc1..)",
         values["OCI_TENANCY"].strip().startswith("ocid1.tenancy.oc1.")),
        ("OCI_STACK_ID 형식(ocid1.ormstack.)",
         values["OCI_STACK_ID"].strip().startswith("ocid1.ormstack.")),
        ("OCI_FINGERPRINT 형식(aa:bb:… 16바이트)",
         re.fullmatch(r"([0-9a-f]{2}:){15}[0-9a-f]{2}", values["OCI_FINGERPRINT"].strip()) is not None),
        ("개인 키 PEM 시작 줄", "-----BEGIN" in pem),
        ("개인 키 실제 줄바꿈 포함", pem.count("\n") >= 3),
        ("개인 키에 문자 그대로의 \\n 없음", "\\n" not in pem),
        ("개인 키 암호 없음(ENCRYPTED 아님)", "ENCRYPTED" not in pem),
        ("OCI_API_KEY 표시 줄 없음", "OCI_API_KEY" not in pem),
    ]
    key = None
    try:
        key = serialization.load_pem_private_key(pem.strip().encode(), password=None)
    except Exception:
        pass
    checks.append(("개인 키 해석 가능", key is not None))
    if key is not None:
        der = key.public_key().public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        digest = hashlib.md5(der, usedforsecurity=False).hexdigest()
        derived = ":".join(digest[i:i + 2] for i in range(0, 32, 2))
        checks.append(("개인 키 지문 = OCI_FINGERPRINT", derived == values["OCI_FINGERPRINT"].strip()))
    return checks


def main(env=None):
    env = os.environ if env is None else env
    now = core.utcnow()
    header = f"## OCI 읽기 전용 조사 · {core.time_pair(now)} · 생성·변경·삭제 요청 없음\n"
    try:
        import oci

        install_guard(oci)
        if not guard_active(oci):
            raise ReadOnlyViolation("guard not active")
        config, signer = core.auth_config(oci, env)
        report = Probe(oci, config, signer, env, now).run()
        text = header + report.text()
        code = int(report.failures > 0)
    except core.Halt as error:
        lines = [f"- 인증 설정 · {error.args[0]}", "", "### 인증 정보 형식 진단(값은 출력하지 않음)"]
        try:
            lines += [f"- {name} · {'예' if ok else '아니오'}" for name, ok in credential_diagnosis(env)]
        except Exception as failure:
            lines.append(f"- 진단 실패 · {type(failure).__name__}")
        text, code = header + "\n".join(lines) + "\n", 1
    except Exception as error:
        text, code = header + f"- 조사 중단 · {type(error).__name__}\n", 1
    print(text)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
