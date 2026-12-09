#!/usr/bin/env python3
"""C2 호스트 후보(A1) 읽기 전용 점검 — OCI Cloud Shell 에서 실행.

사용: python3 c2_cloudshell_check.py [인스턴스 이름]   (기본 ai-media-a1-small)
- OCI 에 쓰는 호출이 없다 (get·list·search 만). 지문 계산용 임시 파일만 잠깐 만들고 지운다.
- OCID 는 끝 6자만, SSH 공개 키는 지문만 출력한다. 출력은 그대로 채팅에 붙여도 된다.
"""
import json
import os
import subprocess
import sys
import tempfile

NAME = sys.argv[1] if len(sys.argv) > 1 else "ai-media-a1-small"


def oci(*args):
    try:
        out = subprocess.run(["oci", *args], capture_output=True, text=True, timeout=120)
    except Exception as exc:  # noqa: BLE001
        return {"_error": type(exc).__name__}
    if out.returncode != 0:
        return {"_error": (out.stderr.strip().splitlines() or ["?"])[-1][:160]}
    try:
        return json.loads(out.stdout or "{}")
    except ValueError:
        return {"_error": "JSON 아님"}


def tail(ocid):
    return "…" + ocid[-6:] if isinstance(ocid, str) and ocid else "-"


def show(title, value):
    print(f"{title}: {value}")


def fingerprints(text):
    """공개 키 줄마다 'ssh-keygen -lf' 지문(SHA256)만 돌려준다. 주석·본문은 내보내지 않는다."""
    result = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".pub", delete=False) as fh:
            fh.write(line + "\n")
            path = fh.name
        try:
            out = subprocess.run(["ssh-keygen", "-lf", path], capture_output=True, text=True)
            parts = out.stdout.split()
            result.append((parts[1], parts[-1]) if len(parts) >= 2 else ("해석 불가", "?"))
        finally:
            os.unlink(path)
    return result


print(f"== C2 후보 점검 (읽기 전용) · 대상 {NAME}")
found = oci("search", "resource", "structured-search", "--query-text",
            f"query instance resources where displayName = '{NAME}'")
items = [i for i in found.get("data", {}).get("items", []) if i.get("lifecycle-state") != "TERMINATED"] \
    if "_error" not in found else []
if len(items) != 1:
    show("인스턴스 찾기", f"실패 (찾은 수 {len(items)}) {found.get('_error', '')}")
    sys.exit(1)
iid, comp = items[0]["identifier"], items[0]["compartment-id"]
inst = oci("compute", "instance", "get", "--instance-id", iid).get("data", {})
sc = inst.get("shape-config") or {}
src = inst.get("source-details") or {}
show("상태", f"{inst.get('lifecycle-state')} · 생성 {inst.get('time-created', '')[:19]}Z · OCID {tail(iid)}")
show("모양", f"{inst.get('shape')} · {sc.get('ocpus')} OCPU · {sc.get('memory-in-gbs')} GB · "
     f"AD {str(inst.get('availability-domain', '')).split(':')[-1]} · {inst.get('fault-domain')}")
img = oci("compute", "image", "get", "--image-id", src.get("image-id", "-")).get("data", {})
show("이미지", f"{img.get('display-name', '?')} ({img.get('operating-system', '?')} "
     f"{img.get('operating-system-version', '?')})")
meta = inst.get("metadata") or {}
show("메타데이터 키", sorted(meta) or "없음")
show("extended-metadata 키", sorted(inst.get("extended-metadata") or {}) or "없음")
show("user_data(cloud-init) 있음", "user_data" in meta)
agent = inst.get("agent-config") or {}
show("Cloud Agent", f"관리 꺼짐={agent.get('is-management-disabled')} 감시 꺼짐={agent.get('is-monitoring-disabled')} "
     f"플러그인 설정={[(p.get('name'), p.get('desired-state')) for p in agent.get('plugins-config') or []]}")
plugins = oci("instance-agent", "plugin", "list", "--instanceagent-id", iid, "--compartment-id", comp, "--all")
show("Cloud Agent 플러그인 실제", plugins.get("_error") or
     [(p.get("name"), p.get("status")) for p in plugins.get("data", [])] or "없음(에이전트 미설치·미보고)")
show("유지보수 재부팅", inst.get("time-maintenance-reboot-due") or "예정 없음")
show("복구 동작", (inst.get("availability-config") or {}).get("recovery-action"))

print("== SSH 키")
inst_keys = fingerprints(meta.get("ssh_authorized_keys", ""))
show("인스턴스에 넣은 공개 키", [f"{t} {fp}" for fp, t in inst_keys] or "없음")
home = os.path.expanduser("~/.ssh")
local = {}
for name in sorted(os.listdir(home)) if os.path.isdir(home) else []:
    if name.endswith(".pub"):
        try:
            with open(os.path.join(home, name)) as fh:
                for fp, _ in fingerprints(fh.read()):
                    local[fp] = name
        except OSError:
            pass
match = [local[fp] for fp, _ in inst_keys if fp in local]
if match:
    priv = os.path.join(home, match[0][:-4])
    show("Cloud Shell 에 맞는 키", f"있음 ~/.ssh/{match[0]} (개인 키 파일 {'있음' if os.path.exists(priv) else '없음'})")
else:
    show("Cloud Shell 에 맞는 키", f"없음 (Cloud Shell 공개 키 {len(local)}개와 다름)")

print("== 네트워크 (들어오는 규칙)")
vnics = oci("compute", "instance", "list-vnics", "--instance-id", iid).get("data", [])
for v in vnics:
    pip = v.get("public-ip")
    life = oci("network", "public-ip", "get", "--public-ip-address", pip).get("data", {}).get("lifetime") \
        if pip else "-"
    show("VNIC", f"공인 {pip or '없음'} ({life}) · 사설 {v.get('private-ip')} · NSG {len(v.get('nsg-ids') or [])}개 · "
         f"서브넷 {tail(v.get('subnet-id'))}")
    sub = oci("network", "subnet", "get", "--subnet-id", v.get("subnet-id", "-")).get("data", {})
    for sl in sub.get("security-list-ids") or []:
        rules = oci("network", "security-list", "get", "--security-list-id", sl).get("data", {})
        for r in rules.get("ingress-security-rules") or []:
            tcp = r.get("tcp-options") or {}
            rng = tcp.get("destination-port-range") or {}
            ports = f"{rng.get('min')}-{rng.get('max')}" if rng else "전체"
            show("  들어옴 허용", f"{r.get('source')} · 프로토콜 {r.get('protocol')} · 포트 {ports}")
    for nsg in v.get("nsg-ids") or []:
        nr = oci("network", "nsg", "rules", "list", "--nsg-id", nsg, "--all").get("data", [])
        show("  NSG 규칙 수", f"{tail(nsg)} {len(nr)}개")

print("== 인스턴스 권한 (Dynamic Group 규칙 중 이 서버·구획을 가리키는 것)")
dgs = oci("iam", "dynamic-group", "list", "--compartment-id", os.environ.get("OCI_TENANCY", ""), "--all")
if "_error" in dgs:
    show("Dynamic Group 조회", dgs["_error"])
for g in dgs.get("data", []):
    rule = g.get("matching-rule") or ""
    if not rule:
        show(f"  {g.get('name')}", "규칙 못 읽음 (콘솔 Identity → Domains → Dynamic groups 에서 확인)")
        continue
    hits = []
    if iid in rule:
        hits.append("이 서버 OCID 포함")
    if comp in rule:
        hits.append("이 구획 전체 포함")
    show(f"  {g.get('name')}", ", ".join(hits) or "이 서버와 무관")

print("== 디스크·백업")
bva = oci("compute", "boot-volume-attachment", "list", "--availability-domain", inst.get("availability-domain", ""),
          "--compartment-id", comp, "--instance-id", iid).get("data", [])
for a in bva:
    bv = oci("bv", "boot-volume", "get", "--boot-volume-id", a.get("boot-volume-id")).get("data", {})
    show("부트 볼륨", f"{bv.get('size-in-gbs')} GB · VPU {bv.get('vpus-per-gb')} · 암호화 키 "
         f"{'고객 키' if bv.get('kms-key-id') else 'Oracle 관리'}")
    pol = oci("bv", "volume-backup-policy-assignment", "get-volume-backup-policy-asset-assignment",
              "--asset-id", a.get("boot-volume-id"))
    show("자동 백업 정책", pol.get("_error") or (len(pol.get("data") or []) and "있음") or "없음")
    bks = oci("bv", "boot-volume-backup", "list", "--compartment-id", comp,
              "--boot-volume-id", a.get("boot-volume-id"), "--all")
    show("이 부트 볼륨 백업 수", bks.get("_error") or len(bks.get("data") or []))
att = oci("compute", "volume-attachment", "list", "--compartment-id", comp, "--instance-id", iid).get("data", [])
show("추가 블록 볼륨", len(att))
allbk = oci("search", "resource", "structured-search", "--query-text",
            "query bootvolumebackup, volumebackup resources where lifecycleState != 'TERMINATED'")
show("테넌시 전체 백업 수(무료 5개)", allbk.get("_error") or len((allbk.get("data") or {}).get("items") or []))

print("== 감시용 Micro")
micro = oci("search", "resource", "structured-search", "--query-text",
            "query instance resources where displayName = 'oci-retry-micro'")
for m in micro.get("data", {}).get("items", []):
    show("Micro", f"{m.get('lifecycle-state')} · OCID {tail(m.get('identifier'))}")
print("== 끝 (OCI 에 쓴 것 없음)")
