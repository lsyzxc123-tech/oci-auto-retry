#!/usr/bin/env python3
"""A1(C2 후보)·Micro 네트워크 분리, 부트 볼륨 백업 — OCI Cloud Shell 에서 한 단계씩 실행.

  python3 c2_net.py check            읽기만: 두 서버의 들어오는 규칙·실제 22번 접속·키 지문·백업·Run Command 사용
  python3 c2_net.py backup           A1 부트 볼륨 백업 1개 (무료 5개 안, 홈 리전일 때만)
  python3 c2_net.py split            보안 목록 원본 저장 → Micro 전용 NSG(지금 22번 규칙 그대로 복사)를 Micro 에만 붙임
  python3 c2_net.py close22 FILE     (split 뒤) 공유 보안 목록에서 22번 규칙만 뺌. ICMP 등 다른 규칙은 그대로
  python3 c2_net.py rollback FILE    보안 목록 들어오는 규칙을 저장해 둔 원본으로 되돌림
  python3 c2_net.py micro open       Micro 22번을 지금 Cloud Shell 공인 IP 하나(/32)에만 엶 (IP 가 바뀌면 다시 실행)
  python3 c2_net.py micro close      Micro 22번을 닫음 (감시는 밖으로 나가는 연결만 써서 영향 없음)
  python3 c2_net.py a1 open IP       A1 22번을 그 공인 IP 하나(/32)에만 엶 (A1 전용 NSG, 사용자 승인 때만)
  python3 c2_net.py a1 close         A1 22번 규칙을 모두 뺌 (NSG 는 빈 채로 남김)

서버 재시작·중지·키·사양·IAM·Stack 은 건드리지 않는다. OCID 는 끝 6자만 출력한다.
"""
import json
import os
import socket
import subprocess
import sys
import time

A1, MICRO, NSG_NAME = "ai-media-a1-small", "oci-retry-micro", "c2-micro-ssh"
A1_NSG = "c2-a1-ssh"
BACKUP_NAME = "a1-c2-before-1209"
BACKUP_DIR = os.path.expanduser("~/c2-net-backup")


class Stop(Exception):
    pass


def oci(*args, write=False):
    out = subprocess.run(["oci", *args], capture_output=True, text=True, timeout=1800)
    if out.returncode != 0:
        msg = (out.stderr.strip().splitlines() or ["?"])[-1][:200]
        if write:
            raise Stop(f"OCI 쓰기 실패: {msg}")
        return {"_error": msg}
    try:
        return json.loads(out.stdout or "{}")
    except ValueError:
        return {"_error": "JSON 아님"}


def data(result):
    if "_error" in result:
        raise Stop(f"OCI 읽기 실패: {result['_error']}")
    return result.get("data")


def tail(ocid):
    return "…" + ocid[-6:] if ocid else "-"


def camel(obj):
    """get 출력(kebab-case)을 update 입력(camelCase)으로. 빈 값은 뺀다."""
    if isinstance(obj, list):
        return [camel(x) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if value is None:
                continue
            parts = key.split("-")
            out[parts[0] + "".join(p.title() for p in parts[1:])] = camel(value)
        return out
    return obj


def covers22(rule):
    """규칙이 TCP 22 를 여는지: 'exact'(22-22 만), 'wide'(전체 프로토콜·범위 포함), None."""
    proto = str(rule.get("protocol"))
    if proto == "all":
        return "wide"
    if proto != "6":
        return None
    rng = (rule.get("tcp-options") or {}).get("destination-port-range")
    if not rng:
        return "wide"
    if rng.get("min") == 22 and rng.get("max") == 22:
        return "exact"
    return "wide" if rng.get("min") <= 22 <= rng.get("max") else None


def find(name):
    items = data(oci("search", "resource", "structured-search", "--query-text",
                     f"query instance resources where displayName = '{name}'"))["items"]
    items = [i for i in items if i.get("lifecycle-state") != "TERMINATED"]
    if len(items) != 1:
        raise Stop(f"{name} 를 1개로 못 찾음 ({len(items)}개)")
    iid = items[0]["identifier"]
    vnics = data(oci("compute", "instance", "list-vnics", "--instance-id", iid))
    if len(vnics) != 1:
        raise Stop(f"{name} VNIC 가 1개가 아님 ({len(vnics)}개)")
    v = vnics[0]
    sub = data(oci("network", "subnet", "get", "--subnet-id", v["subnet-id"]))
    return {"name": name, "id": iid, "comp": items[0]["compartment-id"], "vnic": v, "subnet": sub}


def probe(ip):
    if not ip:
        return "공인 IP 없음"
    try:
        with socket.create_connection((ip, 22), timeout=6):
            return "연결됨(열림)"
    except OSError as exc:
        return f"연결 안 됨({type(exc).__name__})"


def nsg_rules(nsg_id):
    return data(oci("network", "nsg", "rules", "list", "--nsg-id", nsg_id, "--all")) or []


def describe(host):
    v, sub = host["vnic"], host["subnet"]
    print(f"[{host['name']}] 공인 {v.get('public-ip')} · 서브넷 {sub.get('display-name')} {tail(sub['id'])} · "
          f"보안 목록 {[tail(s) for s in sub.get('security-list-ids') or []]} · NSG {[tail(n) for n in v.get('nsg-ids') or []]}")
    for sl in sub.get("security-list-ids") or []:
        for r in data(oci("network", "security-list", "get", "--security-list-id", sl)).get("ingress-security-rules") or []:
            mark = covers22(r)
            print(f"   보안 목록 {tail(sl)}: {r.get('source')} 프로토콜 {r.get('protocol')} "
                  f"{(r.get('tcp-options') or {}).get('destination-port-range') or ''}{' ← 22번' if mark else ''}")
    for n in v.get("nsg-ids") or []:
        for r in nsg_rules(n):
            if r.get("direction") == "INGRESS":
                print(f"   NSG {tail(n)}: {r.get('source')} 프로토콜 {r.get('protocol')} "
                      f"{(r.get('tcp-options') or {}).get('destination-port-range') or ''}")
    print(f"   Cloud Shell → 22번 실제 접속: {probe(v.get('public-ip'))}")


def shared_users(sl_id, vcn_id, comp):
    subs = data(oci("network", "subnet", "list", "--compartment-id", comp, "--vcn-id", vcn_id, "--all")) or []
    return [s.get("display-name") for s in subs if sl_id in (s.get("security-list-ids") or [])]


def cmd_check():
    a1, mi = find(A1), find(MICRO)
    print("== 들어오는 규칙·실제 접속")
    describe(a1)
    describe(mi)
    same = a1["subnet"]["id"] == mi["subnet"]["id"]
    print(f"== 같은 서브넷: {same}")
    for sl in a1["subnet"].get("security-list-ids") or []:
        print(f"   보안 목록 {tail(sl)} 을 쓰는 서브넷: {shared_users(sl, a1['subnet']['vcn-id'], a1['subnet']['compartment-id'])}")
    print("== Cloud Shell 키 지문 (개인 키 파일 포함, 내용은 안 읽음)")
    home = os.path.expanduser("~/.ssh")
    for name in sorted(os.listdir(home)) if os.path.isdir(home) else []:
        out = subprocess.run(["ssh-keygen", "-lf", os.path.join(home, name)], capture_output=True, text=True)
        if out.returncode == 0:
            p = out.stdout.split()
            print(f"   {name}: {p[1]} {p[-1]}")
    print("   A1 에 넣은 키: SHA256:1eRNUYWKAgXHCt9phQUvD1Qj6ZJD+sEMGtrReFY572g (RSA)")
    print("== 백업·홈 리전")
    home_region = [r.get("region-name") for r in data(oci("iam", "region-subscription", "list")) if r.get("is-home-region")]
    print(f"   홈 리전: {home_region} · 지금 리전: {os.environ.get('OCI_REGION', '?')}")
    bk = data(oci("search", "resource", "structured-search", "--query-text",
                  "query bootvolumebackup, volumebackup resources where lifecycleState != 'TERMINATED'"))["items"]
    print(f"   테넌시 백업 수: {len(bk)} / 무료 5")
    print("== Run Command 사용 기록 (A1 구획)")
    cmds = oci("instance-agent", "command", "list", "--compartment-id", a1["comp"], "--all")
    print(f"   명령 수: {cmds.get('_error') or len(cmds.get('data') or [])}")
    print("== 끝 (쓴 것 없음)")


def cmd_backup():
    home_region = [r.get("region-name") for r in data(oci("iam", "region-subscription", "list")) if r.get("is-home-region")]
    if home_region != ["ap-osaka-1"]:
        raise Stop(f"홈 리전이 오사카가 아니면 무료가 아님: 홈 {home_region}")
    bk = data(oci("search", "resource", "structured-search", "--query-text",
                  "query bootvolumebackup, volumebackup resources where lifecycleState != 'TERMINATED'"))["items"]
    if any(i.get("display-name") == BACKUP_NAME for i in bk):
        raise Stop(f"이미 {BACKUP_NAME} 백업이 있음 — 새로 만들지 않음")
    if len(bk) >= 5:
        raise Stop(f"백업이 이미 {len(bk)}개 — 무료 5개를 넘으므로 중단")
    a1 = find(A1)
    inst = data(oci("compute", "instance", "get", "--instance-id", a1["id"]))
    if str(inst.get("region")).lower() not in ("ap-osaka-1", "kix"):
        raise Stop(f"A1 리전이 오사카가 아님: {inst.get('region')}")
    att = data(oci("compute", "boot-volume-attachment", "list", "--availability-domain", inst["availability-domain"],
                   "--compartment-id", a1["comp"], "--instance-id", a1["id"]))
    if len(att) != 1:
        raise Stop("부트 볼륨 연결이 1개가 아님")
    print(f"A1 부트 볼륨 {tail(att[0]['boot-volume-id'])} 백업 시작 (FULL, 수 분~수십 분, 서버는 계속 켜져 있음)")
    res = oci("bv", "boot-volume-backup", "create", "--boot-volume-id", att[0]["boot-volume-id"], "--type", "FULL",
              "--display-name", BACKUP_NAME, "--wait-for-state", "AVAILABLE", "--wait-for-state", "FAULTY",
              "--max-wait-seconds", "3600", write=True)["data"]
    print(f"백업 상태: {res.get('lifecycle-state')} · 크기 {res.get('size-in-gbs')} GB · 저장 {res.get('unique-size-in-gbs')} GB · "
          f"OCID {tail(res.get('id'))}")
    print("주의: 백업 성공 ≠ 복원 검증. 복원 시험은 별도 승인.")


def load_backup(path):
    with open(path) as fh:
        saved = json.load(fh)
    if not isinstance(saved, dict) or "id" not in saved or "ingress-security-rules" not in saved:
        raise Stop("원본 파일 형식이 아님")
    return saved


def cmd_split():
    a1, mi = find(A1), find(MICRO)
    sls = a1["subnet"].get("security-list-ids") or []
    if a1["subnet"]["id"] != mi["subnet"]["id"] or len(sls) != 1:
        raise Stop("A1·Micro 가 같은 서브넷·보안 목록 1개 구조가 아님 — 설계를 다시 봐야 함, 아무것도 안 바꿈")
    sl = data(oci("network", "security-list", "get", "--security-list-id", sls[0]))
    rules22 = [r for r in sl.get("ingress-security-rules") or [] if covers22(r)]
    if not rules22 or any(covers22(r) != "exact" for r in rules22):
        raise Stop("22번 규칙이 없거나 22-22 가 아닌 넓은 규칙 — 손으로 봐야 함, 아무것도 안 바꿈")
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f"security-list-{sls[0][-6:]}-{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w") as fh:
        json.dump(sl, fh, indent=1)
    os.chmod(path, 0o600)
    print(f"보안 목록 원본 저장: {path}")
    current = mi["vnic"].get("nsg-ids") or []
    existing = data(oci("network", "nsg", "list", "--compartment-id", mi["comp"], "--vcn-id", a1["subnet"]["vcn-id"],
                        "--display-name", NSG_NAME, "--all")) or []
    existing = [n for n in existing if n.get("lifecycle-state") == "AVAILABLE"]
    if len(existing) > 1:
        raise Stop(f"{NSG_NAME} 가 여러 개 — 손으로 봐야 함")
    if existing:
        nsg = existing[0]["id"]
        print(f"기존 {NSG_NAME} {tail(nsg)} 재사용")
    else:
        nsg = oci("network", "nsg", "create", "--compartment-id", mi["comp"], "--vcn-id", a1["subnet"]["vcn-id"],
                  "--display-name", NSG_NAME, "--wait-for-state", "AVAILABLE", write=True)["data"]["id"]
        print(f"NSG {NSG_NAME} {tail(nsg)} 생성")
    have = {(r.get("source"), str(r.get("protocol"))) for r in nsg_rules(nsg) if r.get("direction") == "INGRESS"}
    add = []
    for r in rules22:
        if (r.get("source"), "6") in have:
            continue
        rule = {"direction": "INGRESS", "protocol": "6", "source": r["source"],
                "sourceType": r.get("source-type") or "CIDR_BLOCK", "isStateless": bool(r.get("is-stateless")),
                "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
                "description": "Micro SSH (moved from shared security list)"}
        add.append(rule)
    if add:
        oci("network", "nsg", "rules", "add", "--nsg-id", nsg, "--security-rules", json.dumps(add), write=True)
        print(f"NSG 에 22번 규칙 {len(add)}개 추가: {[a['source'] for a in add]}")
    if nsg not in current:
        oci("network", "vnic", "update", "--vnic-id", mi["vnic"]["id"], "--nsg-ids", json.dumps(current + [nsg]),
            "--force", write=True)
        print("Micro VNIC 에 NSG 연결 (A1 은 그대로)")
    time.sleep(5)
    after = find(MICRO)
    if nsg not in (after["vnic"].get("nsg-ids") or []):
        raise Stop("Micro VNIC 에 NSG 가 안 붙음 — close22 하지 말 것")
    if nsg in (find(A1)["vnic"].get("nsg-ids") or []):
        raise Stop("A1 에도 NSG 가 붙어 있음 — 이상, close22 하지 말 것")
    print(f"확인: Micro 에만 {NSG_NAME} 연결됨. 아직 보안 목록은 안 바꿈.")
    print(f"다음: python3 c2_net.py close22 {path}")


def cmd_close22(path):
    saved = load_backup(path)
    a1, mi = find(A1), find(MICRO)
    sl = data(oci("network", "security-list", "get", "--security-list-id", saved["id"]))
    if sl.get("ingress-security-rules") != saved["ingress-security-rules"]:
        raise Stop("보안 목록이 원본 저장 뒤에 바뀜 — split 부터 다시")
    if saved["id"] not in (a1["subnet"].get("security-list-ids") or []):
        raise Stop("A1 서브넷의 보안 목록이 아님")
    nsgs = [n for n in mi["vnic"].get("nsg-ids") or []
            if data(oci("network", "nsg", "get", "--nsg-id", n)).get("display-name") == NSG_NAME]
    if len(nsgs) != 1:
        raise Stop(f"Micro 에 {NSG_NAME} 가 없음 — split 먼저")
    nsg_src = {r.get("source") for r in nsg_rules(nsgs[0]) if r.get("direction") == "INGRESS"
               and covers22(r) == "exact"}
    rules = sl.get("ingress-security-rules") or []
    drop = [r for r in rules if covers22(r)]
    if any(covers22(r) != "exact" for r in drop) or not {r.get("source") for r in drop} <= nsg_src:
        raise Stop("Micro NSG 가 빠질 22번 규칙을 다 덮지 못함 — 중단")
    keep = [r for r in rules if not covers22(r)]
    oci("network", "security-list", "update", "--security-list-id", saved["id"],
        "--ingress-security-rules", json.dumps(camel(keep)), "--force", write=True)
    print(f"보안 목록에서 22번 규칙 {len(drop)}개 뺌, 남은 규칙 {len(keep)}개(ICMP 등 그대로)")
    time.sleep(10)
    print("== 바뀐 뒤")
    describe(find(A1))
    describe(find(MICRO))
    print(f"되돌리기: python3 c2_net.py rollback {path}")


def cmd_rollback(path):
    saved = load_backup(path)
    oci("network", "security-list", "update", "--security-list-id", saved["id"],
        "--ingress-security-rules", json.dumps(camel(saved["ingress-security-rules"])), "--force", write=True)
    now = data(oci("network", "security-list", "get", "--security-list-id", saved["id"]))
    ok = camel(now.get("ingress-security-rules")) == camel(saved["ingress-security-rules"])
    print(f"보안 목록 원본으로 되돌림: {'일치' if ok else '불일치 — 콘솔에서 확인'} (Micro NSG 는 그대로 둠, 추가 허용만이라 영향 없음)")


def micro_nsg():
    mi = find(MICRO)
    nsgs = [n for n in mi["vnic"].get("nsg-ids") or []
            if data(oci("network", "nsg", "get", "--nsg-id", n)).get("display-name") == NSG_NAME]
    if len(nsgs) != 1:
        raise Stop(f"Micro 에 {NSG_NAME} 가 없음 — split 먼저")
    return mi, nsgs[0]


def my_ip():
    out = subprocess.run(["curl", "-fsS", "-m", "10", "https://checkip.amazonaws.com"], capture_output=True, text=True)
    ip = out.stdout.strip()
    parts = ip.split(".")
    if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        raise Stop("Cloud Shell 공인 IP 를 못 알아냄")
    return ip


def cmd_micro(action):
    mi, nsg = micro_nsg()
    old = [r for r in nsg_rules(nsg) if r.get("direction") == "INGRESS" and covers22(r)]
    add = []
    if action == "open":
        src = my_ip() + "/32"
        if [r.get("source") for r in old] == [src]:
            print(f"이미 {src} 에만 열려 있음")
            return
        add = [{"direction": "INGRESS", "protocol": "6", "source": src, "sourceType": "CIDR_BLOCK",
                "isStateless": False, "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
                "description": "Micro SSH from current Cloud Shell only"}]
        oci("network", "nsg", "rules", "add", "--nsg-id", nsg, "--security-rules", json.dumps(add), write=True)
    if old:
        oci("network", "nsg", "rules", "remove", "--nsg-id", nsg,
            "--security-rule-ids", json.dumps([r["id"] for r in old]), write=True)
    now = [r.get("source") for r in nsg_rules(nsg) if r.get("direction") == "INGRESS" and covers22(r)]
    print(f"Micro 22번 허용: {now or '없음(닫힘)'} (뺀 것 {[r.get('source') for r in old]})")
    time.sleep(5)
    print(f"Cloud Shell → Micro 22번 실제 접속: {probe(mi['vnic'].get('public-ip'))}")


def public_ipv4(ip):
    import ipaddress
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        raise Stop(f"IPv4 주소가 아님: {ip}")
    if not addr.is_global:
        raise Stop(f"공인 IP 가 아님: {ip}")
    return str(addr)


def a1_nsg(create):
    a1 = find(A1)
    vcn, comp = a1["subnet"]["vcn-id"], a1["comp"]
    found = [n for n in data(oci("network", "nsg", "list", "--compartment-id", comp, "--vcn-id", vcn,
                                 "--display-name", A1_NSG, "--all")) or [] if n.get("lifecycle-state") == "AVAILABLE"]
    if len(found) > 1:
        raise Stop(f"{A1_NSG} 가 여러 개 — 손으로 봐야 함")
    if found:
        nsg = found[0]["id"]
    elif create:
        nsg = oci("network", "nsg", "create", "--compartment-id", comp, "--vcn-id", vcn, "--display-name", A1_NSG,
                  "--wait-for-state", "AVAILABLE", write=True)["data"]["id"]
        print(f"NSG {A1_NSG} {tail(nsg)} 생성")
    else:
        raise Stop(f"{A1_NSG} 없음 — 이미 닫혀 있음")
    current = a1["vnic"].get("nsg-ids") or []
    if create and nsg not in current:
        oci("network", "vnic", "update", "--vnic-id", a1["vnic"]["id"], "--nsg-ids", json.dumps(current + [nsg]),
            "--force", write=True)
        print("A1 VNIC 에 NSG 연결 (Micro·공유 보안 목록은 그대로)")
    return a1, nsg


def cmd_a1(action, ip=None):
    src = public_ipv4(ip) + "/32" if action == "open" else None
    a1, nsg = a1_nsg(create=action == "open")
    old = [r for r in nsg_rules(nsg) if r.get("direction") == "INGRESS" and covers22(r)]
    if action == "open" and [r.get("source") for r in old] != [src]:
        oci("network", "nsg", "rules", "add", "--nsg-id", nsg, "--security-rules", json.dumps([{
            "direction": "INGRESS", "protocol": "6", "source": src, "sourceType": "CIDR_BLOCK", "isStateless": False,
            "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
            "description": "A1 SSH temporary, close after check (c2_net.py a1 close)"}]), write=True)
    stale = [r for r in old if r.get("source") != src]
    if stale:
        oci("network", "nsg", "rules", "remove", "--nsg-id", nsg,
            "--security-rule-ids", json.dumps([r["id"] for r in stale]), write=True)
    now = [r.get("source") for r in nsg_rules(nsg) if r.get("direction") == "INGRESS" and covers22(r)]
    print(f"A1 22번 허용: {now or '없음(닫힘)'}")
    if action == "close":
        time.sleep(5)
        print(f"Cloud Shell → A1 22번 실제 접속: {probe(a1['vnic'].get('public-ip'))} (연결 안 됨이 정상)")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "check"
    try:
        if cmd == "check":
            cmd_check()
        elif cmd == "backup":
            cmd_backup()
        elif cmd == "split":
            cmd_split()
        elif cmd == "a1" and len(argv) == 4 and argv[2] == "open":
            cmd_a1("open", argv[3])
        elif cmd == "a1" and len(argv) == 3 and argv[2] == "close":
            cmd_a1("close")
        elif cmd == "micro" and len(argv) == 3 and argv[2] in ("open", "close"):
            cmd_micro(argv[2])
        elif cmd in ("close22", "rollback") and len(argv) == 3:
            (cmd_close22 if cmd == "close22" else cmd_rollback)(argv[2])
        else:
            print(__doc__)
            return 2
    except Stop as exc:
        print(f"중단: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
