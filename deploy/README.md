# AMD Micro 서버 운영 방식

OCI Always Free AMD Micro 서버(`VM.Standard.E2.1.Micro`)에서 20분마다 오사카 ARM 서버(`VM.Standard.A1.Flex` 2 OCPU / 12 GB / 100 GB) 확보를 재시도합니다. GitHub Actions 사용 시간은 쓰지 않습니다. OCI 안전 검증 코드(`scripts/oci_retry.py`의 Plan JSON 검증, 무료 한도 검사, 요청 사전 기록, 재계획 규칙)는 GitHub Actions 방식과 **같은 코드**를 사용합니다.

> 이 문서의 절차는 실제 Micro 서버에서 아직 실행해 보지 않았습니다. 저장소의 Mock 테스트와 `systemd-analyze verify`, shellcheck만 통과한 상태입니다. 서버를 확보한 뒤 [읽기 전용 검증](#5-읽기-전용-검증)부터 진행하세요.

## 1. 구성

| 항목 | 위치 | 권한 |
| --- | --- | --- |
| 코드(릴리스별, 내용 해시) | `/opt/oci-retry/releases/<id>`, `current` 링크 | root 0755, 읽기 전용 |
| Python 가상환경 | `/opt/oci-retry/venvs/<id>`, `venv` 링크 | root 0755 |
| 환경 파일(Stack OCID, Telegram) | `/etc/oci-retry/env` | root:root 0600, systemd만 읽음 |
| 대상·승인·활성화 기록 | `/etc/oci-retry/{target,approval,activation}.json` | root:oci-retry 0640 |
| 상태(사전 기록) | `/var/lib/oci-retry/state.json`, `lock` | oci-retry 0600 |
| 알림 중복 방지 | `/run/oci-retry/` (tmpfs) | oci-retry 0700 |
| 운영 명령 | `/usr/local/sbin/oci-retryctl` | root 0755 |

systemd 단위:

| 단위 | 역할 | 설치 시 |
| --- | --- | --- |
| `oci-retry.timer` → `oci-retry.service` | 20분마다(UTC :00/:20/:40, 최대 60초 분산) 1회 실행, 최대 15분 | **꺼진 상태** |
| `oci-retry-heartbeat.timer` → `.service` | 매일 09:05 KST 생존 알림. OCI를 호출하지 않음. HALT·비활성 중에도 동작 | 켜짐 |
| `oci-retry-check.service` | 읽기 전용 점검(수동). 상태 디렉터리를 쓸 수 없게 격리 | 수동 실행 |

## 2. 실행 1회의 동작

1. `flock`으로 잠금을 잡습니다. 다른 실행이 잡고 있으면 `LOCKED`로 바로 끝납니다. 설치 스크립트도 같은 잠금을 잡습니다.
2. 상태 파일을 읽습니다. 없거나(`STATE_MISSING`) 읽을 수 없거나(`STATE_UNREADABLE`) 손상되었으면(`STATE_CORRUPT`) OCI를 호출하지 않고 끝납니다. 상태 파일을 자동으로 다시 만들지 않습니다. 사전 기록된 Apply 요청이 사라지면 중복 Apply 위험이 생기기 때문입니다.
3. 다음 중 하나면 OCI를 호출하지 않고 끝납니다.
   - `halt` 기록 있음(`STOPPED`). 서버 확보 성공도 `halt=SUCCESS`입니다.
   - 활성화 기록 없음(`NOT_ACTIVATED`). systemd 단위도 같은 파일이 없으면 시작하지 않습니다.
   - 설정 오류(`CONFIG_INVALID`), 디스크 여유 50 MB 미만(`DISK_LOW`), 429 대기 시간 중(`COOLDOWN`).
   - 이번 달(UTC) OCI 무료 사용량 승인 없음(`APPROVAL_REQUIRED`). Telegram으로 하루 한 번 알립니다.
4. 실행 기록을 먼저 저장합니다. 저장에 실패하면 OCI를 호출하지 않습니다.
5. Instance Principal로 인증하고 공통 `Retry` 로직을 실행합니다. 이 방식에서만 추가되는 제한:
   - **Plan 최대 1회, Apply 최대 1회**. 두 번째 제출은 요청 사전 기록 *전에* 막으므로 기록만 남은 가짜 요청이 생기지 않습니다.
   - OCI Job 대기는 시작 후 11분까지, 검증·제출은 13분까지입니다. systemd가 15분에 강제 종료합니다.
   - Job 상태 조회 간격은 15초입니다.
   - 읽기 API(`get_*`, `list_*`)가 HTTP 429를 받으면 5초, 20초(지터 포함) 후 최대 2회 다시 시도합니다. Job 생성(`create_job`)은 다시 보내지 않습니다.
6. 결과를 기록합니다.

| 결과 | 처리 |
| --- | --- |
| `SUCCESS` | `halt=SUCCESS` 기록, Telegram에 서버 이름·공인 IP·사양 전송. 이후 실행은 OCI를 호출하지 않음 |
| 치명적 오류(`AUTH_ERROR`, `PERMISSION_ERROR`, `QUOTA_ERROR`, `PLAN_VALIDATION_FAILED`, `COST_LIMIT_REACHED`, `ALREADY_EXISTS`, `UNKNOWN_ERROR`, `MODE_CONFLICT`) | `halt` 기록, Telegram 알림, 이후 자동 중단 |
| `CAPACITY_UNAVAILABLE`, `CAPACITY_REPLANNED`, `JOB_IN_PROGRESS`, `INSTANCE_PROVISIONING` | 다음 실행에서 계속 |
| `AUTH_UNAVAILABLE`(메타데이터·인증서 수신 실패) | 계속. 3회 연속이면 `AUTH_ERROR`로 중단 |
| `RATE_LIMITED`(재시도 후에도 429) | 대기 시간을 20→40→80→120분으로 늘림. 3회째 Telegram 알림. 429가 아닌 실행이 끝나면 초기화 |
| `SUBMIT_THROTTLED`(Plan 또는 Apply 요청이 429로 거절) | Apply는 같은 실행에서 150~240초 뒤(12-07 전엔 60~120초) 같은 이름(재시도 토큰)으로 한 번 더 보냄(모든 점검 다시). 그래도 거절이면 대기 기록을 남기고 다음 실행이 다시 보냄. 연속 5회까지는 쉬지 않고, 연속 6회째부터 50분 쉼(브레이크). 3회째·6회째 Telegram. 다른 결과로 끝나면 초기화 |
| `TRANSIENT_ERROR`(제출 요청이 없는 상태의 일시 오류) | 계속. 3회 연속이면 Telegram 한 번 |
| `STATE_UNWRITABLE` | 중단 기록 없이 끝남. 이미 제출된 요청은 사전 기록된 이름으로 다음 실행이 찾음 |

강제 종료나 재부팅이 있어도 상태 파일은 이전 내용이나 새 내용 중 하나로 남습니다(같은 디렉터리의 임시 파일 → `fsync` → 원자적 교체 → 디렉터리 `fsync`). 잠금은 프로세스가 죽으면 커널이 풀어 줍니다. 제출 중에 끊긴 Apply는 다음 실행이 이름으로 찾아 기다리며, 끝내 목록에 나타나지 않으면 24시간 후 `UNKNOWN_ERROR`로 중단해 운영자 확인을 받습니다.

- 1/6 대체 신청은 2/12 요청과 붙지 않게, 시작 전에 90~150초 쉰다(남은 대기 시간이 4분 미만이 되면 쉬지 않고 바로 진행).

### 429 진단 기록 (12-08)
429 를 받을 때마다 상태 파일(2/12는 `state.json`, 1/6은 `small/state.json`)의 `throttle_log`(최근 60건)에 남긴다: 작업 종류(PLAN/APPLY)·즉시 재신청 여부·오류 코드·정리된 메시지·요청 ID·Retry-After 등 대기 헤더·활성 Job 수·직전 Job 종료 후 경과 초·최근 1/5/15/60분 API 호출 수(이 프로그램이 보낸 것)·SDK 내부 재시도(항상 0, 끔)·읽기 재시도 수·1/6 쉼 적용/생략. 새 요청은 보내지 않고 이미 하는 일만 기록한다(OCID·IP는 잘라 저장). `sudo oci-retryctl throttle-log` 로 읽는다. 일일 요약에 `Job 정상 접수`(1/6 포함)가 추가됐다.

## 3. GitHub Actions 방식과의 전환 안전장치

두 방식은 상태 저장소가 달라 서로의 사전 기록을 볼 수 없습니다. 그래서 OCI에서 보이는 흔적으로 서로를 막습니다.

- Job 이름 접두사가 다릅니다. GitHub Actions는 `oci-retry-`, AMD Micro는 `oci-micro-`.
- AMD Micro는 활성화(`oci-retryctl enable`) 시각 이후에 만들어진 `oci-retry-` Job을 보면 `MODE_CONFLICT`로 중단합니다. 활성화 이전의 GitHub 기록은 무시합니다.
- 이 브랜치의 GitHub Actions 코드는 최근 24시간 안의 `oci-micro-` Job을 보면 `MODE_CONFLICT`로 중단합니다. **현재 `main`에 병합된 이전 버전 Workflow에는 이 검사가 없습니다.** 그러니 GitHub 쪽 끄기가 1차 안전장치입니다.
- 두 검사는 Plan 제출 전과 Apply 제출 직전에 모두 실행됩니다. 진행 중인 다른 Job이 있으면 공통 로직이 기다립니다.
- `enable`은 `--github-disabled`를 붙여야 실행되며, 이 플래그는 아래 1–2를 사람이 확인했다는 기록입니다.

전환 순서(GitHub → Micro):

1. GitHub 저장소 **Settings → Secrets and variables → Actions → Variables**에서 `OCI_RETRY_ENABLED`를 삭제하거나 `false`로 저장합니다.
2. **Actions → OCI ARM retry → ⋯ → Disable workflow**를 누르고, 진행 중 실행이 없는지 확인합니다.
3. OCI 콘솔 **Resource Manager → Stacks → ai-media-group → Jobs**에 진행 중 Job이 없는지 확인합니다.
4. Micro에서 `sudo oci-retryctl enable --github-disabled`.

되돌리기(Micro → GitHub, 백업 운영): `sudo oci-retryctl disable` → 마지막 `oci-micro-` Job 후 24시간이 지난 뒤 GitHub 변수 `OCI_RETRY_ENABLED=true`와 **Enable workflow**.

`MODE_CONFLICT`가 났다면: 두 방식 중 하나를 끄고, Stack Job 목록을 확인하고, `sudo oci-retryctl clear-halt --yes` 후 `sudo oci-retryctl enable --github-disabled`로 활성화 시각을 새로 기록합니다.

## 4. 설치(모바일 SSH 기준)

### 4.1 Micro 서버 만들기(별도 승인 후, 사람이 직접)

모바일 Chrome의 **데스크톱 사이트**로 OCI 콘솔을 엽니다. **Compute → Instances → Create instance**:

- Name `oci-retry-micro`, 구획은 대상과 같은 곳, AD `AP-OSAKA-1-AD-1`.
- Image **Canonical Ubuntu 24.04 Minimal**(x86_64), Shape **VM.Standard.E2.1.Micro**(Always Free 표시 확인).
- Network: 기존 `ai-media-group` VCN의 공개 Subnet, 공인 IPv4 할당.
- SSH 키: 모바일 SSH 앱(Termius 등)에서 만든 **공개 키**를 붙여 넣습니다.
- Boot volume: 기본 크기(문서상 기본 50 GB, 최소 47 GB)를 **늘리지 마세요**. 무료 블록 스토리지 200 GB에 포함되며 ARM 100 GB와 합쳐 약 150 GB입니다. 다른 볼륨이 50 GB를 넘으면 ARM Apply는 `COST_LIMIT_REACHED`로 막힙니다.
- **Show advanced options → Management**: Instance metadata service를 **Version 2 only**로 두고, cloud-init 입력란에 [`cloud-init.yaml`](cloud-init.yaml) 내용을 붙여 넣습니다. 이 파일에는 비밀값이 없고 저장소를 내려받거나 타이머를 켜지 않습니다.

### 4.2 접속

- 모바일 SSH 앱: 호스트 = 공인 IP, 사용자 `ubuntu`, 위에서 등록한 키. 처음 몇 분은 cloud-init이 패키지를 설치합니다(`cloud-init status --wait`).
- 대안: OCI 콘솔 상단 **Cloud Shell**에서 `ssh ubuntu@<공인 IP>`(Cloud Shell에 개인 키가 필요).

### 4.3 읽기 전용 Deploy Key로 내려받기

```bash
ssh-keygen -t ed25519 -f ~/.ssh/oci-retry-deploy -N "" -C oci-retry-micro
cat ~/.ssh/oci-retry-deploy.pub
```

GitHub(모바일 Chrome 데스크톱 사이트) **저장소 Settings → Deploy keys → Add deploy key**에 붙여 넣습니다. **Allow write access는 체크하지 않습니다.** 이 키는 이 저장소 하나만 읽을 수 있으므로 저장소에 비밀값을 넣지 마세요.

```bash
printf 'Host github-oci-retry\n  HostName github.com\n  User git\n  IdentityFile ~/.ssh/oci-retry-deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config
chmod 600 ~/.ssh/config
git clone --branch <검토한 브랜치> git@github-oci-retry:lsyzxc123-tech/oci-auto-retry.git
cd oci-auto-retry && git log -1 --format=%H   # 검토한 커밋과 같은지 확인
sudo ./deploy/install.sh
```

cloud-init이 `/etc/ssh/ssh_known_hosts`에 GitHub의 공개 호스트 키를 넣습니다. 첫 접속 지문이 GitHub 문서의 `SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU`와 다르면 중단하세요.

설치 스크립트는 반복 실행해도 안전합니다. 같은 내용이면 아무것도 바꾸지 않고, 기존 설정·상태 파일(손상된 것 포함)을 덮어쓰지 않으며, 파일 권한만 원래대로 맞춥니다. **재시도 타이머는 켜지도 끄지도 않습니다.** 재시도 실행 중에는 설치를 거부합니다. 코드 업데이트는 `git pull && sudo ./deploy/install.sh`입니다. 이전 릴리스 2개는 롤백용으로 남습니다.

### 4.4 설정

```bash
sudo oci-retryctl edit env       # OCI_STACK_ID, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
sudo oci-retryctl edit target    # GitHub의 OCI_TARGET과 같은 JSON(../README.md 3단계)
sudo oci-retryctl approve 2026-12 0 0 --reviewed   # 아래 승인 설명 참고
sudo oci-retryctl heartbeat      # Telegram 수신 확인
```

**월별 승인**: OCI Billing에서 이번 달(UTC) A1 누적 사용량을 확인한 뒤 `approve <YYYY-MM> <OCPU시간> <GB시간> --reviewed`로 기록합니다. GitHub 분 예산 항목은 필요 없습니다. 이번 달과 다음 달만 받습니다. UTC 기준 그달 마지막 3일에 다음 달 승인이 없으면 하루 한 번 알립니다. 승인이 없는 달에는 OCI를 호출하지 않고 기다립니다(타이머는 꺼지지 않음).

## 5. IAM 정책 최종 초안

**아직 등록하지 않았습니다.** 실제 동작은 서버 확보 후 아래 읽기 전용 검증으로 확인합니다. `<…>`는 실제 값으로 바꿉니다.

> 이 테넌시(구획이 루트 하나)에 실제로 보낼 문장은 `scripts/oci_deploy.py`의 `policy_statements()`가 기준입니다. 아래 초안과 달리 tenancy 범위이며, `use vnics`·`use subnets`도 `request.permission`으로 생성·연결·조회만 허용하도록 좁혔습니다(`use vnics`에 포함된 `VNIC_DELETE`·`VNIC_UPDATE` 제외). 근거는 Core Services 정책 문서의 `LaunchInstance` 필요 권한(`INSTANCE_CREATE`, `INSTANCE_IMAGE_READ`, `VNIC_CREATE`, `VNIC_ATTACH`, `SUBNET_ATTACH`)입니다.

**Dynamic Group** `oci-retry-micro` (Identity → Domains → Default → Dynamic groups). 인스턴스 하나만 맞도록 OCID로 지정합니다. 구획 조건(`instance.compartment.id`)은 같은 구획의 다른 인스턴스까지 포함하므로 쓰지 않습니다.

```text
ALL {instance.id = '<MICRO_INSTANCE_OCID>'}
```

**Policy** `oci-retry-micro` (루트 구획). 무료 한도는 테넌시 전체에 적용되므로 인벤토리 조회만 테넌시 범위이고 나머지는 구획·Stack으로 제한합니다.

```text
# A. 테넌시 전체 인벤토리(목록 조회만): 홈 리전, 구획, A1 인스턴스, 부트·블록 볼륨 합계
Allow dynamic-group oci-retry-micro to inspect tenancies in tenancy
Allow dynamic-group oci-retry-micro to inspect compartments in tenancy
Allow dynamic-group oci-retry-micro to inspect instances in tenancy
Allow dynamic-group oci-retry-micro to inspect volumes in tenancy

# B. 대상 구획 읽기: 이미지·부트 볼륨·VNIC 연결 확인, Plan 시 기존 네트워크 refresh
Allow dynamic-group oci-retry-micro to read instance-family in compartment <TARGET_COMPARTMENT>
Allow dynamic-group oci-retry-micro to read volumes in compartment <TARGET_COMPARTMENT>
Allow dynamic-group oci-retry-micro to read virtual-network-family in compartment <NETWORK_COMPARTMENT>

# C. Resource Manager: CreateJob에는 ORM_JOB_MANAGE와 ORM_STACK_USE가 모두 필요합니다(문서 확인).
#    target.stack.id·target.job.operation은 orm-jobs 변수이며, 조건은 Job 목록·조회에 적용되지
#    않으므로 문서 권고대로 read orm-jobs를 조건 없이 따로 둡니다.
Allow dynamic-group oci-retry-micro to read orm-jobs in compartment <STACK_COMPARTMENT>
Allow dynamic-group oci-retry-micro to use orm-stacks in compartment <STACK_COMPARTMENT>
Allow dynamic-group oci-retry-micro to manage orm-jobs in compartment <STACK_COMPARTMENT> where any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}

# D. Apply가 인스턴스 하나를 만드는 데 필요한 최소 권한(삭제·변경 없음)
Allow dynamic-group oci-retry-micro to manage instances in compartment <TARGET_COMPARTMENT> where any {request.permission = 'INSTANCE_CREATE', request.permission = 'INSTANCE_READ', request.permission = 'INSTANCE_INSPECT'}
Allow dynamic-group oci-retry-micro to use subnets in compartment <NETWORK_COMPARTMENT>
Allow dynamic-group oci-retry-micro to use vnics in compartment <TARGET_COMPARTMENT>
# 기존 구성이 NSG를 쓰는 경우에만:
# Allow dynamic-group oci-retry-micro to use network-security-groups in compartment <NETWORK_COMPARTMENT>
```

의도적으로 **주지 않는** 권한: `INSTANCE_DELETE`와 인스턴스 변경, `manage instance-family`, 네트워크·볼륨 생성·변경·삭제(`manage virtual-network-family`, `manage volume-family`), Stack 수정·삭제·구성 변경(`manage orm-stacks`), `DESTROY`·`IMPORT_TF_STATE` 등 다른 Job, IAM·Vault·Object Storage 등 다른 모든 서비스. 정책에 `Allow … to manage all-resources`가 없어야 합니다.

검토 결과와 확인이 필요한 점(문서·테스트로 확정하지 못함):

1. **Apply Job 안의 Terraform 권한**: Resource Manager Job은 Job을 만든 주체의 권한으로 Terraform을 실행하는 것으로 알려져 있습니다. 그래서 D가 필요합니다. Instance Principal이 만든 Job에서도 같게 동작하는지는 실제 Plan으로만 확인됩니다. 권한이 부족하면 Plan이 실패해 `PERMISSION_ERROR`로 중단되며 리소스는 생기지 않습니다.
2. **조건 변수(문서 확인)**: Resource Manager 정책 문서에 `orm-jobs` 변수로 `target.job.operation`, `target.stack.id`가 있습니다. 문서 예시는 PLAN·APPLY 제한에 `read orm-jobs`를 따로 두라고 안내합니다(조건 변수가 목록·조회에는 적용되지 않음). `orm-stacks`용 Stack 변수는 문서에 없습니다. 그래서 `use orm-stacks`는 구획 범위입니다. 이 권한은 같은 구획의 다른 Stack 구성·상태 읽기를 허용하고, Job 생성은 위 세 번째 줄의 Stack 조건이 막습니다.
3. **Terraform 상태 노출**: 문서에 따르면 `ORM_JOB_READ` 권한이 있으면 Terraform 상태 파일에 접근할 수 있습니다. 대상 Stack을 다른 Stack과 다른 구획에 두면 노출 범위가 이 Stack으로 줄어듭니다.
4. **Stack 범위 실제 확인**: `sudo oci-retryctl probe-stack <다른 Stack OCID>`는 위 이유로 같은 구획의 Stack이면 **허용**으로 나옵니다. Job 생성 범위는 읽기 전용으로 확인할 수 없고 첫 Plan에서 확인됩니다.
4. **조회 범위 트레이드오프**: A의 `inspect`는 이름·상태·Shape 같은 메타데이터 목록만 허용합니다. 이 기능은 무료 한도 확인에 꼭 필요하지만, 테넌시 전체 인스턴스 이름이 이 서버에 노출됩니다.
5. **Terraform 상태 읽기**: 성공 확인 시 Stack의 Terraform 상태를 내려받습니다(기존 설계). 상태에 비밀값을 만드는 리소스(예: `tls_private_key`)가 있으면 그것도 이 서버에서 읽을 수 있게 됩니다. 구성 검토 때 함께 확인하세요.

## 6. 읽기 전용 검증

```bash
sudo oci-retryctl check
```

Job 생성, 상태 변경, HALT, Telegram 전송이 없습니다. systemd가 이 단위의 상태 디렉터리를 쓰기 금지로 격리합니다. 확인하는 항목:

- 로컬: 설정 형식, 승인, 활성화 기록, 상태 파일, 디스크 여유, 자동화 서버 Shape·리전(메타데이터), 이 서버의 OCID(Dynamic Group 규칙에 쓰는 값).
- OCI(공통 점검): Instance Principal 인증, Stack 이름·상태, 홈 리전·AD·구획, 같은 이름 인스턴스와 A1 인스턴스, 볼륨 합계, 승인 기준 무료 한도, Stack Job, 검토한 구성 해시, Subnet·이미지 조건.
- 전환 안전장치: GitHub Actions Job 수와 최근 시각, 활성화 이후 GitHub Job 여부.

`PERMISSION_ERROR`가 난 항목은 위 정책 A–C 중 해당 줄을 확인합니다. 정책 반영에는 몇 분이 걸릴 수 있습니다. 정책 D(생성 권한)는 읽기 전용으로 확인할 수 없으며, 활성화 후 첫 Plan에서 확인됩니다.

추가 읽기 전용 점검:

```bash
sudo oci-retryctl probe-stack <다른 Stack OCID>   # Stack 범위 제한 확인
sudo oci-retryctl security                        # SSH 설정, 파일 권한, 메타데이터 노출, 열린 포트, systemd 격리 점수
sudo oci-retryctl status                          # 상태 요약
```

## 7. 활성화와 중단

| 하려는 일 | 명령 |
| --- | --- |
| 자동 재시도 시작(별도 승인 후) | `sudo oci-retryctl enable --github-disabled` |
| 자동 재시도 중지 | `sudo oci-retryctl disable` (진행 중 실행은 최대 15분 안에 끝남) |
| 진행 중 실행 즉시 종료 | `sudo oci-retryctl stop-now` (사전 기록으로 다음 실행이 복구. 이미 접수된 OCI Job은 콘솔에서 확인) |
| 상태 보기 | `sudo oci-retryctl status`, `sudo oci-retryctl logs 60` |
| HALT 해제(원인 해결 후) | `sudo oci-retryctl clear-halt --yes` (SUCCESS는 `--force` 필요) |

서버 확보에 성공하면 `halt=SUCCESS`가 기록되어 이후 실행은 OCI를 호출하지 않습니다. 타이머는 스스로 꺼지지 않으므로(서비스 계정에 systemd 권한이 없음) 생존 알림의 안내대로 `sudo oci-retryctl disable`을 실행하세요. 이후 Micro를 계속 둘지(생존 알림), 종료해 부트 볼륨 50 GB를 돌려받을지 결정합니다.

## 8. 보안

- **API 개인 키 없음**: Instance Principal은 메타데이터 서비스에서 받은 단기 인증서를 씁니다. `/etc/oci-retry/env`에는 Stack OCID와 Telegram 값만 있으며 root만 읽습니다.
- **비밀값 출력 금지**: 오류는 유형 코드만 출력하고 예외 메시지·원본 응답을 출력하지 않습니다. core dump를 끕니다(`LimitCORE=0`). 테스트가 토큰 문자열이 출력·상태 파일에 없음을 확인합니다.
- **systemd 격리**: 전용 계정 `oci-retry`(로그인 불가), `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`, 권한 없음, `MemoryMax=400M`.
- **SSH**: 키 인증만, root 로그인 금지, `MaxAuthTries 3`(cloud-init). 모바일 통신사 IP는 자주 바뀌므로 22번 포트를 특정 IP로 막기 어렵습니다. 가능하면 이 서버에 NSG를 따로 붙여 22번만 허용하고, ARM 서버와 같은 Security List 규칙을 넓히지 마세요.
- **메타데이터 접근 위험**: 메타데이터 서비스는 Instance Principal 인증서를 내주므로, 접근할 수 있는 로컬 프로세스는 위 정책 권한을 얻습니다. cloud-init이 설치하는 `oci-retry-imds-guard.service`가 `169.254.169.254:80`(TCP) 접근을 root와 `oci-retry` 계정으로만 제한합니다(iptables owner 규칙, `install.sh`가 서비스 계정 생성 후 다시 적용). DNS(53)·NTP(123)는 영향이 없습니다. root 권한을 얻은 공격자는 막지 못하므로 정책에 삭제 권한을 두지 않고, 서버에 다른 서비스를 올리지 않습니다. 실제 차단 여부는 `sudo oci-retryctl security`의 "nobody" 항목으로 확인합니다(서버에서 미검증). 해제: `sudo systemctl disable --now oci-retry-imds-guard.service && sudo iptables -D OUTPUT -d 169.254.169.254/32 -p tcp --dport 80 -j OCI_RETRY_IMDS`.
- **복구 접속(개인 키 보관 없음)**: `ssh_authorized_keys` 메타데이터는 생성 후 바꿀 수 없습니다. 그래서 cloud-init이 root 타이머 `oci-retry-keysync`(5분 간격)를 설치합니다. 이 타이머는 사용자 지정 메타데이터 키 `oci-retry-ssh-keys`의 공개 키(최대 5개, 형식 검사)를 `/etc/ssh/oci-retry-keys/ubuntu`에 반영합니다. 관리자가 `UpdateInstance`로 이 키를 바꾸면 SSH 키 없이도 접속을 부여·회수할 수 있습니다. 값이 비거나 키가 없으면 회수되고, 메타데이터를 읽지 못하면 기존 키를 유지합니다.
- **SSH 호스트 키 검증(자동 배포)**: 첫 접속도 키를 그냥 믿지 않습니다. cloud-init이 설치한 `oci-retry-hostkeys` 타이머가 부팅 시와 30분마다 SSH 호스트 공개 키를 직렬 콘솔에 출력합니다. cloud-init 자체의 `SSH HOST KEY KEYS` 블록도 읽고, 두 블록이 모두 있으면 ed25519 키가 같아야 합니다. 배포 Workflow는 인증된 OCI 콘솔 기록 API로 이 키를 읽어 전용 `known_hosts`에 고정하고 `StrictHostKeyChecking=yes`로만 접속합니다. 키를 확인하지 못하면 접속하지 않고 중단합니다.
- **콘솔 기록 한도**: OCI는 인스턴스당 콘솔 기록을 10개까지만 보관합니다(Step B-2에서 10개가 쌓인 뒤 11번째 캡처가 `HTTP 400 LimitExceeded`로 거부됨). 배포는 실행마다 캡처 횟수와 대기 간격을 계획(해시)에 고정하고, 캡처는 읽은 즉시 삭제합니다. 이미 8개를 넘게 쌓여 있으면 캡처하지 않고 중단합니다. 삭제는 이번 실행이 만든 기록만 대상으로 합니다.
- **일회용 키**: 배포마다 Actions 러너에서 새 ed25519 키를 만듭니다. 개인 키는 러너의 임시 디렉터리에만 있고 실행이 끝나면 디렉터리째 지웁니다.
  - 신규 배포(apply): `ssh_authorized_keys`로 전달합니다. 끝나면 `~/.ssh/authorized_keys`에서 지우고, 같은 키로 재접속이 거부되는지 확인합니다.
  - 재개(resume): 메타데이터 키 `oci-retry-ssh-keys`로만 전달합니다. 접속 직후 `/etc/ssh/oci-retry-keys/ubuntu`가 root:root 644이고 이번 키 1개만 담고 있는지 지문으로 확인합니다. 이전 실행의 일회용 키(`oci-retry-onetime-*`)는 `~/.ssh/authorized_keys`에서 지웁니다.
  - 정리(정상·실패·취소 공통): 메타데이터 키를 OCI API로 지우고 결과를 다시 읽어 확인합니다. SSH로 접속했던 경우에는 두 키 파일에서도 지운 뒤 재접속 거부를 확인합니다. 접속 전에 멈췄다면 Micro의 keysync가 5분 안에 파일에서 지웁니다.
- **일회용 키의 서버 자체 만료**: 일회용 키의 주석에는 절대 만료 시각(UTC)이 들어 있습니다. 형식은 `oci-retry-onetime-<실행>-until-<YYYYMMDDTHHMMSSZ>`이고, 수명은 발급 후 100분입니다.
  - Micro의 `oci-retry-keysync`가 이 키를 sshd의 `expiry-time` 옵션과 함께 키 파일에 씁니다. 만료 시각이 지나면 sshd가 그 키를 거부합니다.
  - keysync는 5분마다(부팅 1분 뒤 포함) 만료된 일회용 키를 두 키 파일에서 지웁니다. 메타데이터에 같은 키가 남아 있어도 다시 등록하지 않습니다. 메타데이터를 읽지 못해도 만료된 키는 지웁니다.
  - 만료 시각이 없거나, 형식이 틀리거나, 4시간보다 먼 일회용 키는 등록하지 않습니다.
  - 상태는 키 파일과 스크립트뿐이라 재부팅해도 유지됩니다.
  - 신규 인스턴스는 cloud-init이 같은 스크립트를 설치합니다. 기존 Micro는 배포가 SSH 접속 직후, 다른 설치보다 먼저 스크립트를 교체하고 자체 시험(`--selftest`)과 해시로 검증합니다.
- **읽기 전용 점검의 진단**: `oci-retryctl check`는 단계마다 시작·종료 줄과 소요 시간을 바로 출력합니다.
  - 순서: 로컬 설정, 인스턴스 메타데이터, 메모리(호스트와 서비스 cgroup, OOM 종료 횟수), 서비스 계정의 메타데이터 인증서 접근, DNS, TCP 443, Instance Principal 인증, OCI 조회.
  - 실패는 종류와 예외 유형만 표시합니다(`AUTH`, `PERMISSION`, `NETWORK_TIMEOUT`, `NETWORK_ERROR`, `OCI_SERVER`, `OUT_OF_MEMORY`). 오류 메시지와 OCID는 출력하지 않습니다.
  - 전체 제한은 240초입니다(서비스 자체 제한 5분보다 짧음). 넘으면 멈춘 단계를 표시하고 `CHECK_FAILED`로 끝납니다.
  - 점검에서는 Instance Principal 초기화 재시도를 2회·20초로 줄입니다. 실제 재시도 실행(`run`)의 인증 설정은 그대로입니다.
- **점검 출력 수집**: `oci-retryctl check`와 `heartbeat`는 서비스를 시작하기 전에 저널 위치를 기록하고, 끝난 뒤 그 위치 이후의 서비스 로그를 출력합니다. 종료 코드는 서비스의 결과 그대로입니다.
  - 이전에는 실행이 끝난 뒤 systemd에 InvocationID를 물었습니다. 성공한 oneshot 서비스는 곧바로 메모리에서 내려가 ID가 비고, 그 때문에 **통과한 점검이 출력 없이 exit 1**로 끝났습니다. 실패한 점검만 출력이 보였습니다.
- **배포의 검증 단계**: check, security, status를 각각 실행하고 따로 판정합니다. 하나가 실패해도 나머지는 실행하고, 셋 모두 통과해야 성공입니다. 실행하지 못한 항목은 `NOT_RUN`입니다.
  - check는 최대 3회 실행합니다. 다시 실행하는 경우는 IAM 전파 지연(HTTP 403/404, 90초·180초 대기)과 일시적 네트워크 오류(30초·60초 대기)뿐입니다.
  - 실행 경로, 파일·권한, Python 초기화, systemd 서비스 실행, 메모리 부족, 그 밖의 점검 항목 실패, 원인 불명은 1회 실행 후 진단을 수집하고 멈춥니다.
  - 진단(읽기 전용)은 결과와 관계없이 수집합니다: 서비스 상태와 결과 코드, 서비스 로그, 적용된 unit과 격리 설정, Python 실행 파일, 서비스 계정의 파일 접근과 모듈 불러오기, 환경 변수 이름, 메모리, 커널 OOM 기록.
  - 서버 출력은 로그에 쓰기 전에 인증서·개인 키, 토큰, SSH 키, OCID, IP, 비밀 변수의 값을 가립니다.
- **Telegram 설정과 수신 확인(자동 배포)**: 값은 GitHub Secrets `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`에만 둡니다.
  - `mode=telegram-test` 실행에서만 워크플로가 값을 프로세스에 넘깁니다. 값은 SSH 표준 입력으로 `oci-retryctl telegram-set`에 전달되어 `/etc/oci-retry/env`(root 0600)에 기록됩니다. 명령줄, 저장소 파일, 로그에는 나오지 않습니다.
  - `oci-retryctl telegram-test`가 6자리 확인 코드가 든 시험 메시지 1건을 보냅니다. 코드는 서버에 해시로만 남습니다.
  - 받은 코드를 `oci-retryctl telegram-verify`(표준 입력)에 넣어야 수신이 확인됩니다. 3회 틀리거나 토큰·채팅 ID가 바뀌면 다시 시험해야 합니다.
- **알림 정책**: 메시지를 보내는 경우는 다음뿐입니다.
  - ARM 서버 확보(SUCCESS)
  - 자동 재시도가 HALT되는 오류(인증·권한·한도·Plan 검증 실패·운영 방식 충돌 등)
  - 이번 달 승인 없음(하루 1회), 다음 달 승인 필요(월말 3일 전부터 하루 1회)
  - 429 또는 조회 오류가 3회 연속될 때
  - 설정·상태 파일·디스크 문제(하루 1회)
  - 매일 09:05 KST 생존 알림
  용량 부족(`CAPACITY_UNAVAILABLE`)은 정상적인 재시도 결과라 개별 메시지를 보내지 않습니다.
- **활성화 상태**: `DISABLED` → `PENDING_ACTIVATION` → `ACTIVE`(→ `HALTED`). OCI를 호출하는 것은 `ACTIVE`뿐입니다.
  - `oci-retryctl enable --github-disabled`는 미확정 기록을 쓰고 타이머를 **이번 부팅 동안만** 시작합니다. 미확정 상태의 실행은 OCI를 호출하지 않습니다.
  - `oci-retryctl confirm-activation`이 타이머를 영구 등록하고 `ACTIVE`로 확정합니다.
  - 10분 안에 확정하지 않으면 서버가 스스로 타이머를 끄고 기록을 치웁니다(`oci-retryctl guard`, 11분 뒤 실행되도록 예약). 재부팅하면 타이머가 시작되지 않습니다.
  - 활성화 기록이 없거나, 읽을 수 없거나, 형식이 다르면 실행하지 않습니다. 기록은 원자적으로 씁니다.
  - `HALTED`는 `ACTIVE`에서 종료 결과나 수동 중단으로 재시도가 멈춘 상태입니다.
- **활성화 전용 실행(activate)**: `mode=dry-run` + `plan=activate`로 해시를 받고, `mode=activate` + `plan_sha256`으로 실행합니다. 시험 메시지의 확인 코드는 GitHub Secret `TELEGRAM_CODE`로 전달합니다(요청 파일에 적지 않음).
  - 먼저 서버 보안을 보완합니다. NFS 마운트가 없으면 `rpcbind.socket`·`rpcbind.service`를 끄고 포트 111 수신 종료를 확인합니다. env 파일이 root 600이고 서비스 계정이 읽지 못하는지 확인합니다.
  - 조건 16개를 모두 충족해야 진행합니다: 승인 해시·대상 Micro, check·security·status PASS, 활성화 상태 DISABLED, GitHub 재시도 꺼짐, 진행 중 Job 0건, A1·같은 이름 인스턴스 없음, 이번 달 승인 유효, HALT·대기 요청 없음, 미활성 기록, 비용·무료 한도, Telegram 수신 확인, 일회용 키 서버 만료, env 파일 root 전용, 포트 111 정리.
  - 미확정으로 켠 뒤 상태를 확인하고, 확정을 **한 번만** 보냅니다. 응답이 유실되면 확정을 다시 보내지 않고 서버 상태를 조회합니다.
  - 이 실행은 Plan·Apply를 시작하지 않습니다. 타이머는 :00/:20/:40(UTC)에만 실행되고, 경계 3분 전부터는 경계가 지난 뒤에 켭니다.
  - 확인하지 못하거나 일회용 키가 여전히 접속되면 `oci-retryctl disable`로 되돌립니다.
- **원격 중단(deactivate)**: `mode=dry-run` + `plan=deactivate`로 해시를 받고, `mode=deactivate` + `plan_sha256`으로 실행합니다.
  - 필요한 것은 대상 Micro뿐입니다. 비용·점검·Telegram·승인 상태가 중단을 막지 않습니다.
  - `oci-retryctl disable`로 타이머를 끄고 활성화 기록을 지웁니다. 실행 중인 재시도가 있으면 스스로 끝나기를 최대 14분(20초 간격 확인) 기다리고, 그래도 돌고 있으면 `stop-now`로 종료합니다. 타이머는 먼저 꺼지므로 새 실행은 시작되지 않습니다(중간에 끊으면 unit이 failed로 남고 Plan 기록이 남던 문제, 2026-12-03).
  - **이미 OCI에 접수된 Job은 취소되지 않습니다.** 진행 중인 Job 수를 조회해 보고만 합니다.
  - 타이머·서비스·활성화 기록을 다시 확인합니다. 반복 실행해도 결과가 같습니다.
- **운영 중 프로그램 갱신(update)**: `mode=dry-run` + `plan=update`로 해시를 받고, `mode=update` + `plan_sha256`으로 실행합니다. 활성화 상태가 `ACTIVE`여도 됩니다.
  - 재시도 서비스가 쉬는 중이고 진행 중인 Stack Job이 0건일 때만 설치를 시작합니다. 아니면 아무것도 바꾸지 않고 끝냅니다.
  - `install.sh`는 실행기가 쓰는 잠금(`/var/lib/oci-retry/lock`)을 끝까지 쥡니다. 그 사이 시작된 예약 실행은 잠금을 얻지 못해 상태를 읽지도, OCI를 호출하지도 않고 끝납니다. 예약 시각을 피하는 대기는 보조 장치일 뿐입니다.
  - 릴리스와 가상환경은 각각 한 번의 원자적 이름 바꾸기로 전환되므로 절반만 설치된 프로그램이 실행되지 않습니다.
  - 승인·활성화·대상 기록, env 파일 권한, 활성화 상태, 타이머가 갱신 전과 같아야 합니다. 대기 요청 기록은 고치지 않습니다.
  - check·security·status가 모두 통과하지 않거나 위 항목이 달라지면, 같은 잠금을 쥔 채 이전 릴리스로 되돌립니다. 되돌림을 확인하지 못하면 `oci-retryctl disable`로 재시도를 끕니다.
  - 이 실행은 재시도를 강제로 실행하지 않고 Plan·Apply를 시작하지 않습니다.
- **Job 요청 오류 처리**: Plan·Apply 요청은 보내기 전에 먼저 만들어 직렬화해 봅니다.
  - 이 단계에서 실패하면 요청이 나가지 않은 것이 확실하므로 대기 기록을 쓰지 않고 `SUBMIT_INVALID`로 HALT하며 Telegram으로 알립니다.
  - 전송 단계에서 생긴 오류는 종류와 관계없이 대기 기록을 유지합니다(시간 초과, 응답 유실, 409, 5xx). 같은 요청을 다시 보내지 않습니다.
  - 예외는 429입니다. 대기 기록에 표시를 남기고, 이후 예약 실행이 Job 목록에 그 이름이 없음을 확인한 뒤 같은 이름·같은 재시도 토큰으로 한 번 다시 보냅니다. Apply만 예외로, 같은 실행 안에서 60~120초 쉰 뒤 한 번 더 보냅니다(`quick_resend`). 쉬는 시간과 다시 점검할 시간이 실행의 대기 한도(11분) 안에 들어올 때만이고, 그 사이 인스턴스·같은 이름 Job·더 새 Job이 보이면 보내지 않습니다. 그 외에는 다시 보낸 요청도 그 실행의 Plan 1회·Apply 1회로 셉니다. 2시간이 지난 기록은 다시 보내지 않고 풉니다.
  - Apply를 다시 보내는 조건은 더 좁습니다. 인스턴스 0개, 진행 중 Job 0건이고, 그 Apply가 가리키는 Plan이 이 프로그램이 만든 성공한 Plan이며 Stack의 가장 최근 Job이고 2시간 이내일 때만 보냅니다. 보내기 전에 Plan 검증·구성 확인·비용 확인을 다시 합니다. 조건이 맞지 않으면 기록을 풀고 다음 실행이 새 Plan부터 시작합니다.
  - 시간 초과와 5xx는 위 규칙 그대로입니다(Plan은 30분 뒤 해제, Apply는 다시 보내지도 풀지도 않고 24시간 뒤 HALT).
  - journal에는 `submit_error stage=… type=… status=… code=… at=파일:줄`과, 전송 단계라면 OCI 요청 번호(`request_id=`)와 대기 시간 헤더(`retry-after=` 등, 없으면 `wait_headers=none`)만 남깁니다. 오류 메시지, 인증 헤더, OCID는 남기지 않습니다.
  - Plan 검증을 통과하면 `plan_validated creates=1 plan=…끝6자`, Apply를 제출하면 `apply_submitted plan=…끝6자 plan_id_match=yes`를 남깁니다.
- **대기 요청의 오류 종류**: 전송 단계에서 불확실해진 요청은 대기 기록에 오류 종류(`429`, `503`, `TimeoutError` 등)를 남기고 `status`에 함께 보여 줍니다.
- **조용한 멈춤 알림**: ACTIVE인데 Plan 요청이 3시간 넘게(Job ID 없는 Apply 대기 요청이 남아 있으면 1시간 넘게. 429로 거절돼 다음 실행이 다시 보내는 요청은 제외) 나가지 않으면 Telegram으로 한 번 알립니다(`STALLED`, 대기 요청 종류·생성 시각·오류 종류 포함). 같은 멈춤에는 다시 보내지 않고, Plan 요청이 다시 나가면 초기화합니다.
- **대기 요청 해제(release-pending, 승인 1회당 1회)**: `mode=dry-run` + `plan=release-pending`으로 해시를 받고, `mode=release-pending` + `plan_sha256`으로 실행합니다.
  - OCI가 받지 않은 Apply 요청의 대기 기록 1건만 지웁니다. 서버가 DISABLED이고, 대기 요청이 Job ID 없는 APPLY이며, OCI에 그 이름의 Job 0건·진행 중 Job 0건·A1 인스턴스 0개일 때만 진행합니다. 하나라도 아니면 아무것도 바꾸지 않습니다.
  - HALT, 승인·대상·활성화 기록, 누적 횟수, 타이머는 건드리지 않고, 해제 뒤 그대로인지 다시 읽어 확인합니다. 지운 내용(종류, 생성 시각, Plan 끝 6자, 오류 종류)은 상태 파일의 `pending_released`에 남깁니다.
  - Plan 요청, Job ID가 있는 요청, HALT는 이 모드로 풀 수 없습니다. 해제 뒤에는 풀 대상이 없어 스스로 멈추며, **다시 쓰려면 새 승인이 필요합니다.**
- **Plan 재사용(기본 꺼짐)**: 2026-11-30 00:01 KST, OCI가 한 번 Apply에 쓴 Plan의 두 번째 Apply를 접수 단계에서 HTTP 400 InvalidParameter로 거절해 기본값을 끔으로 바꿨습니다. `OCI_RETRY_PLAN_REUSE=1`일 때만 아래처럼 동작합니다. 검증된 Plan 하나로 Apply를 최대 3번, Plan을 만든 뒤 60분 안에서만 냅니다. Job 생성 요청을 줄여 429를 피하기 위한 것입니다.
  - 다시 쓸 때마다 Plan 내용(생성 1건뿐인지)과 구성 지문, 인스턴스·진행 중 Job·비용을 처음과 똑같이 다시 확인하고, 실행당 Apply는 1건입니다. journal에 `plan_reuse use=2/3 age_min=20 plan=…끝6자`가 남습니다.
  - 그 Plan이 이 프로그램이 만든 성공한 Plan이 아니거나, 그 뒤에 이 프로그램의 실패한 Apply가 아닌 다른 Job이 있거나, 60분이 지났거나, 3번을 다 썼으면 버리고 새 Plan을 만듭니다. Stack 구성이나 대상 설정이 바뀐 경우는 재사용 여부와 관계없이 기존처럼 HALT합니다.
  - 다시 쓴 Plan의 Apply가 용량 부족도, 권한·인증·한도 오류도 아닌 이유로 실패하면 HALT하지 않고(`REUSE_FAILED`) 그 Plan을 버린 뒤 다음 실행이 새 Plan부터 시작합니다. 오류 첫 줄(OCID·IP 가림)을 journal에 남기고 Telegram을 1회 보냅니다. 새로 만든 Plan의 Apply가 그렇게 실패하면 기존처럼 HALT합니다.
  - 다시 쓴 Plan의 Apply 요청을 OCI가 접수 단계에서 400·409로 거절하고, Job 목록에도 그 이름이 없으면 같은 `REUSE_FAILED` 처리를 합니다(오류 첫 줄 대신 `접수 거절 HTTP 400 코드`, journal에 `apply_rejected`). 목록에 그 이름이 보이면 기존처럼 대기 요청으로 남깁니다. 401·403·404는 기존처럼 HALT, 429·5xx·시간 초과는 기존 규칙 그대로이고, 새로 만든 Plan의 Apply에는 이 처리가 없습니다.
  - 재사용 실패가 2회 연속이면 재사용을 스스로 끄고 예전 방식(매번 새 Plan)으로 계속 돕니다. `status`와 하루 요약에 표시되며 `sudo oci-retryctl plan-reuse-on --yes`로 다시 켭니다.
  - 기본은 꺼짐이며, 꺼져 있으면 이 기능이 없던 릴리스와 같은 요청만 나갑니다.
- **연속 429 계산**: 그 실행에서 Job이 하나라도 접수됐으면 연속 횟수를 1로 되돌립니다. 같은 요청이 계속 거절돼도 연속 5회까지는 쉬지 않습니다(2026-12-02~03 이전 규칙 30·50·110분 쉼으로 13회를 건너뛰었고, 429 비율은 간격과 상관없이 약 70%). 연속 6회째부터 50분 쉬고, 3회째·6회째에 알립니다.
- **재전송 기록**: 429로 거절됐던 요청을 처리할 때 `resend operation=… name=…끝6자 found_in_list=no|yes action=send|adopt|release`를 journal에 남깁니다.
- **알림과 하루 요약**: 용량 부족(`CAPACITY_UNAVAILABLE`)은 재시도 대상이라 알림을 보내지 않습니다. 서버 확보(`SUCCESS`)와 HALT는 즉시 알립니다. 매일 생존 알림에 최근 이틀(KST)의 요약이 붙습니다: 실행 수, Plan·Apply 제출 수, 용량 부족·429 횟수(연속 최대 횟수 포함), 429 뒤 건너뛴 실행 수, 같은 실행 안 즉시 재신청 수, Plan 재사용 횟수와 실패 횟수, 마지막 결과, 시간대별 Apply 제출 수. `sudo oci-retryctl stall-test`는 멈춤 알림 문구를 시험으로 1회 보내며 상태는 바꾸지 않습니다.
- **Stack 수 경고**: `oci-retryctl check`는 대상 구획과 루트 구획의 Stack을 세어 2개 이상이면 경고합니다(실패로 치지 않음). Job 권한 문장이 Stack을 한정하지 않기 때문입니다.
- **Job 권한 문장**: `manage orm-jobs … where any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}` 한 문장입니다. Resource Manager 보안 문서의 예시와 같은 형태입니다.
  - `target.stack.id`를 넣은 형태(중첩, 작업별 `all { }`)는 실제 Job 생성에서 모두 404로 거부됐습니다.
  - Stack 제한은 IAM이 아니라 프로그램이 합니다. 요청을 보내기 전에 본문의 Stack, 작업 종류, Plan ID가 정해진 값과 같은지 비교하고, PLAN·APPLY 외의 작업은 만들 수 없습니다.
- **정책 문장 교체(fix-policy, 승인 1회당 1회)**: `mode=dry-run` + `plan=fix-policy`로 해시를 받고, `mode=fix-policy` + `plan_sha256`으로 실행합니다.
  - 정책 `oci-retry-micro`의 `manage orm-jobs` 문장만 계획 문장으로 바꿉니다. 나머지 문장이 계획과 글자 단위로 같을 때만 진행합니다.
  - 다른 문장, 다른 정책, 동적 그룹, 사용자, 한도 변경은 쓰기 가드가 막습니다.
  - 교체 후 전체 문장이 계획과 같아야 성공입니다. 확인하지 못하면 원래 문장으로 되돌립니다.
  - 2026-11-27에 두 번 승인받아 쓴 모드입니다. 교체 뒤에는 할 일이 없어 스스로 멈추며, **다시 쓰려면 새 승인이 필요합니다.**
- **HALT 해제(clear-halt)**: `mode=dry-run` + `plan=clear-halt`로 해시를 받고, `mode=clear-halt` + `plan_sha256`으로 실행합니다.
  - HALT 사유가 `PERMISSION_ERROR`일 때만 해제합니다. 다른 사유는 거부합니다.
  - 재시도 서비스가 쉬는 중이고 진행 중인 Stack Job이 0건일 때만 실행합니다.
  - 승인·대상·활성화 기록, 타이머, 대기 요청 기록을 그대로 둡니다. 실행을 시작하지 않고 Plan·Apply를 제출하지 않습니다.
  - 해제 뒤의 동작은 예약 실행이 정합니다. OCI에 없는 Plan 요청 기록은 30분이 지나야 풀립니다.
- **예약 실행 진단(diagnose)**: `mode=dry-run` + `plan=diagnose`로 해시를 받고, `mode=diagnose` + `plan_sha256`으로 실행합니다.
  - 타이머의 마지막·다음 실행 시각, 재시도 서비스의 종료 코드와 journal, 활성화·승인 기록과 권한, 상태 파일, 잠금, 보안 격리 설정을 읽습니다.
  - 프로그램을 갱신하지 않고, unit을 시작하지 않고, 설정·기록·활성화 상태를 바꾸지 않습니다. 서버에서 OCI를 호출하지 않습니다.
  - 서버에 생기는 변경은 일회용 SSH 키의 등록과 회수뿐입니다. 사전 확인은 대상 Micro만 하므로 예약 실행과 겹쳐도 됩니다.
  - 출력은 토큰·키·OCID·IP를 가린 뒤 기록합니다.
- **월간 승인(approve)**: `mode=dry-run` + `plan=approve` + `approve_month=YYYY-MM`으로 해시를 받고, 같은 값과 `plan_sha256`으로 실행합니다.
  - 이번 달 또는 다음 달(UTC)만 받습니다. 과거 월과 형식이 다른 값은 거부합니다.
  - 이번 달은 Usage API로 측정한 A1 사용량을, 다음 달은 0을 기록합니다. 비용 0, 미납 청구서 없음, 무료 한도 여유를 먼저 확인합니다.
  - 해시에 월과 사용량이 들어 있어, 해시 승인이 곧 그 월의 승인입니다. 승인 없이 자동으로 갱신하지 않습니다.
  - 프로그램은 갱신하지 않습니다. 기록 후 다시 읽어 대상 월 기록과 다른 달 기록의 보존을 확인합니다.
- **일회용 키 정리 판정**: 정리는 다음 순서로 하고, 항목마다 따로 판정합니다. 확인하지 못한 항목은 "미확인"으로 남기고 완료로 처리하지 않습니다.
  1. 메타데이터 키 제거 후 OCI API로 다시 읽기
  2. 한 SSH 세션 안에서 키 삭제와 남은 일회용 키 수 확인
  3. 그 세션 종료
  4. 같은 키로 새 접속: sshd가 키를 거부한 경우만 "거부 확인"(네트워크 실패는 미확인)
  5. 러너의 개인 키 디렉터리 삭제 확인
- **점검만 실행(verify)**: 설치와 IAM 등록이 끝난 Micro에서 프로그램 갱신과 check·security·status만 실행합니다. 요청은 `mode=dry-run` + `plan=verify`로 해시를 받고, `mode=verify` + `plan_sha256`으로 실행합니다. 허용되는 쓰기는 일회용 키 메타데이터 갱신과 콘솔 캡처(읽은 뒤 삭제)뿐입니다. 재부팅·IAM 쓰기·설정 변경·LaunchInstance는 허용 목록에 없습니다.
- **남는 위험과 수동 복구**: Step B-2가 만든 기존 Micro는 첫 접속으로 keysync가 교체되기 전까지 만료 규칙이 없는 이전 keysync를 씁니다. 그 전에 러너가 강제 종료되면(SIGKILL, 러너 회수) 공개 키가 메타데이터와 키 파일에 남고 스스로 만료되지 않습니다. 개인 키는 러너와 함께 사라지지만, 아래 절차로 지워야 합니다.
  1. `.github/oci-deploy/request`를 `mode=revoke-key`로 커밋합니다. 이 실행은 Micro 메타데이터에서 `oci-retry-ssh-keys`만 지우고 다시 읽어 확인합니다. 다른 쓰기는 차단됩니다.
  2. Micro의 keysync가 5분 안에 키 파일에서도 지웁니다.
  3. `mode=inspect`로 `복구 키(oci-retry-ssh-keys) · 0개`를 확인합니다.
  GitHub를 쓸 수 없으면 OCI Cloud Shell에서 같은 메타데이터 갱신을 할 수 있습니다. 이때 `ssh_authorized_keys`와 `user_data`는 기존 값 그대로 보내야 합니다.
  배포가 한 번 성공해 keysync가 교체된 뒤에는 이 위험이 없습니다.
- **재개(resume)와 조건부 재부팅**: 기존 Micro가 있으면 계획은 resume이 되고, 허용 목록에 `LaunchInstance`가 아예 없습니다. 아래 조건이 모두 맞을 때만 같은 Micro를 `SOFTRESET`으로 최대 1회 재부팅합니다.
  - 콘솔에 cloud-init final 단계가 시작되었으나 끝나지 않았다.
  - 호스트 키가 없다.
  - 생성 후 20분이 지났다.
  Step B-2의 Micro는 runcmd 안의 `systemctl start oci-retry-hostkeys.service`가 자기 자신(cloud-final)을 기다려 cloud-init이 멈춘 상태입니다. 새 cloud-init은 이 순서 의존을 없애고 `--no-block`으로 시작합니다.
- **cloud-init user-data에 비밀값 금지**: user-data는 메타데이터로 다시 읽힙니다.

## 9. 비용과 자원

| 항목 | 예상 | 근거·조건 |
| --- | --- | --- |
| Micro 인스턴스 | 0원 | Always Free E2.1.Micro(테넌시당 2개, 홈 리전) |
| Micro 부트 볼륨 50 GB | 0원 | 무료 블록 스토리지 200 GB 안(ARM 100 GB 포함 150 GB) |
| 네트워크 | 0원 | OCI API·Telegram·apt·git 전송은 무료 외부 전송 한도 대비 매우 작음 |
| Dynamic Group·Policy·Resource Manager | 0원 | 별도 요금 없음 |
| GitHub Actions | 0분 | Workflow를 실행하지 않음. Deploy Key `git pull`은 Actions 사용 시간이 아님 |

0원은 계정이 Always Free 대상이고 Shape·볼륨 크기를 위 표대로 둔 경우의 **예상치**입니다. 공인 IPv4 요금 정책과 계정 유형은 OCI 콘솔에서 확인하세요.

메모리(측정, Mock 실행): 재시도 실행 최대 약 80–95 MB(OCI SDK 로딩과 클라이언트 생성 약 76 MB, 5 MB Plan JSON 파싱 시 약 93 MB), 생존 알림·상태 약 18 MB. 1 GB RAM에서 Ubuntu Minimal 기본 사용량을 더해도 여유가 있으며, 설치(pip) 중 부족을 막기 위해 cloud-init이 1 GB 스왑을 만듭니다. 실제 서버에서의 값은 `systemctl status oci-retry.service`의 `Memory:` 줄로 확인하세요.

## 10. 남은 위험

- 실제 Micro 서버에서 설치·Instance Principal 인증·IAM 정책·systemd 동작·Telegram 전송을 아직 실행하지 않았습니다.
- Apply Job의 Terraform이 Instance Principal 권한으로 인스턴스를 만들 수 있는지(5장 1번)는 첫 Plan 전에는 알 수 없습니다.
- 현재 `main`의 이전 GitHub Workflow에는 `MODE_CONFLICT` 검사가 없습니다. GitHub 쪽 끄기를 반드시 먼저 합니다.
- Oracle 문서: "Idle Always Free compute instances may be reclaimed". 7일 동안 CPU 95번째 백분위 20% 미만이고 네트워크 사용률 20% 미만이면 유휴로 봅니다(메모리 기준은 A1만). 이 Micro는 대부분 유휴 상태입니다. 같은 페이지는 계정 유형별 적용 여부를 밝히지 않습니다. 생존 알림이 오지 않으면 콘솔에서 인스턴스 상태를 확인하세요.
- 생존 알림은 "오지 않음"을 스스로 알릴 수 없습니다. 하루 알림이 빠졌는지 사람이 알아차려야 합니다.
- Telegram 전송 실패는 기록·재시도하지 않으며 다음 알림에 실패 횟수만 표시합니다.
