#!/usr/bin/env bash
# C2 호스트 후보 서버 안에서 도는 읽기 전용 점검. 서버에 파일을 남기지 않고, 설정·서비스를 바꾸지 않는다.
# 사용 (Cloud Shell 에서, 서버에 내려받지 않고 흘려 보냄):
#   ssh -i <개인 키> ubuntu@<공인 IP> 'bash -s' < c2_host_check.sh
# 출력에는 비밀값 이름·개수만 나오고 값은 나오지 않는다.
set -u
LC_ALL=C
S() { sudo -n "$@" 2>/dev/null; }
h() { printf '\n== %s\n' "$1"; }

h "OS·아키텍처"
. /etc/os-release 2>/dev/null; echo "OS: ${PRETTY_NAME:-?} · 커널 $(uname -r) · 아키텍처 $(uname -m) · 부팅 $(uptime -s 2>/dev/null)"
echo "부팅 식별자 끝: $(cut -c1-8 /proc/sys/kernel/random/boot_id) · 시간 동기화: $(timedatectl show -p NTPSynchronized --value 2>/dev/null) · 시간대 $(timedatectl show -p Timezone --value 2>/dev/null)"
echo "재부팅 필요: $([ -f /var/run/reboot-required ] && echo 예 || echo 아니오) · cloud-init: $(cloud-init status 2>/dev/null | tr '\n' ' ')"

h "CPU·메모리·디스크"
echo "CPU 수: $(nproc) · 모델: $(lscpu 2>/dev/null | awk -F: '/Model name/{gsub(/^ +/,"",$2);print $2;exit}')"
free -m | awk 'NR<=3'
echo "부하(1·5·15분): $(cut -d' ' -f1-3 /proc/loadavg)"
df -hT -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null
lsblk -o NAME,SIZE,TYPE,MOUNTPOINT 2>/dev/null | grep -v loop
echo "inode 사용(/): $(df -i / | awk 'NR==2{print $5}')"

h "소프트웨어 (hq_core 는 표준 라이브러리 + Python 3.12)"
echo "python3: $(python3 --version 2>&1) · sqlite: $(python3 -c 'import sqlite3;print(sqlite3.sqlite_version)' 2>&1)"
for c in git ffmpeg docker podman node pip3 uv systemd-run unshare iptables nft ufw snap; do
  printf '%s=%s ' "$c" "$(command -v "$c" >/dev/null && echo 있음 || echo 없음)"; done; echo
echo "apt 업그레이드 대기: $(apt list --upgradable 2>/dev/null | grep -c upgradable) · 자동 보안 업데이트: $(systemctl is-enabled unattended-upgrades 2>/dev/null)"
echo "Oracle Cloud Agent: $(snap list 2>/dev/null | awk '/oracle-cloud-agent/{print $2}' | head -1)$(systemctl is-active oracle-cloud-agent 2>/dev/null)"

h "돌고 있는 서비스·예약 (미디어 업무 등 기존 작업 확인)"
systemctl list-units --type=service --state=running --no-legend --plain 2>/dev/null | awk '{print $1}' | tr '\n' ' '; echo
echo "-- 타이머:"; systemctl list-timers --all --no-legend 2>/dev/null | awk '{print $(NF-1)}' | tr '\n' ' '; echo
echo "-- crontab(ubuntu): $(crontab -l 2>/dev/null | grep -vc '^#') 줄 · root: $(S crontab -l | grep -vc '^#') 줄 · /etc/cron.d: $(ls /etc/cron.d 2>/dev/null | tr '\n' ' ')"
echo "-- 사람이 만든 폴더: /opt=$(ls /opt 2>/dev/null | tr '\n' ' ') /srv=$(ls /srv 2>/dev/null | tr '\n' ' ') home=$(ls /home | tr '\n' ' ')"
echo "-- 상위 메모리 프로세스:"; ps -eo rss,comm --sort=-rss | head -6

h "SSH·방화벽"
echo "-- 열린 포트(들어옴 대기):"; ss -tulnH 2>/dev/null | awk '{print $1, $5}' | sort -u
S sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|pubkeyauthentication|authorizedkeysfile|permitemptypasswords|x11forwarding|allowtcpforwarding) '
echo "authorized_keys(ubuntu): $(grep -c . ~/.ssh/authorized_keys 2>/dev/null) 줄 · 지문:"
ssh-keygen -lf ~/.ssh/authorized_keys 2>/dev/null | awk '{print "  " $1, $2, $NF}'
echo "로그인 가능 계정: $(awk -F: '$7 !~ /(nologin|false)$/ {print $1}' /etc/passwd | tr '\n' ' ')"
echo "비밀번호 있는 계정 수: $(S awk -F: '$2 ~ /^\$/ {n++} END{print n+0}' /etc/shadow)"
echo "sudo 권한(ubuntu): $(S grep -rh '^ubuntu' /etc/sudoers.d/ | head -2 | tr '\n' ' ')"
echo "-- iptables INPUT (Oracle 이미지 기본 규칙):"; S iptables -S INPUT | head -15
echo "ufw: $(S ufw status | head -1) · nft 규칙 줄 수: $(S nft list ruleset | wc -l)"
echo "fail2ban: $(systemctl is-active fail2ban 2>/dev/null) · 최근 24h SSH 실패: $(S journalctl -u ssh --since -24h --no-pager | grep -ci 'invalid user\|failed')"

h "비밀값 (이름·개수만)"
echo "~/.oci: $([ -e ~/.oci ] && echo 있음 || echo 없음) · ~/.aws: $([ -e ~/.aws ] && echo 있음 || echo 없음) · ~/.git-credentials: $([ -e ~/.git-credentials ] && echo 있음 || echo 없음) · ~/.config/gh: $([ -e ~/.config/gh ] && echo 있음 || echo 없음) · ~/.claude: $([ -e ~/.claude ] && echo 있음 || echo 없음)"
echo "개인 키 모양 파일(ubuntu 홈): $(grep -rlI -- '-----BEGIN .*PRIVATE KEY' ~ 2>/dev/null | wc -l) · /etc,/opt,/srv: $(S grep -rlI -- '-----BEGIN .*PRIVATE KEY' /opt /srv /etc/oci-retry 2>/dev/null | wc -l)"
echo ".env 파일 수: $(S find / -xdev -name '.env' -type f 2>/dev/null | wc -l) · 비밀 모양 환경 변수 이름: $(env | cut -d= -f1 | grep -Ei 'token|secret|key|pass' | tr '\n' ' ')"
echo "메타데이터 서비스(169.254.169.254) 접근: $(curl -s -m 3 -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer Oracle' http://169.254.169.254/opc/v2/instance/id)"

h "데이터 영속성·재부팅 복구 준비"
echo "/ 파일시스템: $(findmnt -no FSTYPE,OPTIONS / ) · /tmp: $(findmnt -no FSTYPE /tmp 2>/dev/null || echo '루트와 같음')"
echo "journal 영구 저장: $([ -d /var/log/journal ] && echo 예 || echo 아니오) · 기록된 부팅 수: $(S journalctl --list-boots --no-pager | grep -c .)"
echo "스왑: $(swapon --show --noheadings 2>/dev/null | wc -l)개 · OOM 기록(이번 부팅): $(S dmesg | grep -ci 'out of memory')"
echo "부팅 시 켜지는 사용자 서비스: $(systemctl list-unit-files --type=service --state=enabled --no-legend 2>/dev/null | wc -l)개 · lingering 사용자: $(ls /var/lib/systemd/linger 2>/dev/null | tr '\n' ' ')"
echo "== 끝 (서버에 쓴 것 없음)"
