# AMD Micro 자동 배포 계획(초안, 실행 전 별도 승인 필요)

목표: 사용자가 OCI 콘솔을 조작하지 않고 Claude Code 요청만으로 Micro 생성 → IAM 설정 → 설치 → 읽기 전용 검증까지 진행합니다.

이번 단계에서 한 일: 문서 조사, 읽기 전용 조사 도구(`scripts/oci_probe.py`, `.github/workflows/oci-probe.yml`) 작성·테스트·실행.

조사 실행 기록(2026-11-26):

- 1회차: Secrets 6개가 모두 등록되어 있음을 확인했습니다(로그에 `***`로 표시). 저장소 변수 `OCI_TARGET`과 `OCI_RETRY_ENABLED`는 비어 있습니다. 인증 설정 단계에서 SDK가 설정이나 개인 키를 받아들이지 않아 `AUTH_ERROR`가 났고, **OCI API 요청은 하나도 보내지 않았습니다.**
- 2회차(값을 출력하지 않는 형식 진단):
  - `OCI_USER`·`OCI_TENANCY`·`OCI_STACK_ID`·`OCI_FINGERPRINT`·`OCI_REGION`은 형식이 맞고 앞뒤 공백도 없습니다.
  - **`OCI_PRIVATE_KEY`에는 `-----BEGIN … PRIVATE KEY-----` 줄이 없고 개인 키로 해석되지 않습니다.** 키 본문만 들어갔거나 다른 내용이 저장된 것으로 보입니다.
  - 이번에도 OCI 요청은 보내지 않았습니다.
  - 같은 Secrets를 쓰는 기존 GitHub Actions 재시도도 이 상태로는 인증에 실패합니다. `main`의 Workflow는 지금까지 한 번도 실행되지 않았습니다.
- 키 재등록 후 3·4회차: **인증 성공, 조회 실패 0건, 판정 12개 모두 "예"**. 상세 내용은 아래 [조사 결과](#조사-결과-2026-11-26-0710-utc)를 보세요.

## 조사 결과(2026-11-26 07:10 UTC)

| 항목 | 결과 |
| --- | --- |
| 인증 | 성공. 사용자는 **Administrators** 그룹, Identity Domain은 Default 1개 |
| 리전 | 홈 리전 오사카(KIX), 구독 리전 1개, AD-1, 구획은 루트 1개 |
| Micro 한도 | `vm-standard-e2-1-micro-count` 사용 0 / 가용 2, 코어 사용 0 / 가용 2 |
| A1 한도 | 코어 가용 41, 메모리 가용 277 GB. Free Tier 전용 계정보다 큰 값이고 VCN도 4개(Free Tier 최대 2)라서 **유료(PAYG) 또는 체험 계정**으로 보입니다. Always Free를 넘는 사용은 과금되므로 비용 검사가 더 중요합니다. |
| 이미지 | `Canonical-Ubuntu-24.04-Minimal-2026.11.05-0`(x86_64, AD-1) |
| 기존 인스턴스·볼륨 | 없음. 부트·블록 0 GB, 백업 0개 → Micro 50 + ARM 100 = 150 / 200 GB |
| 네트워크 | VCN `ai-media-vnic` **4개**(모두 10.0.0.0/16), Subnet `ai-media-subnet` 3개. 모두 공인 IP 허용, 인터넷 경로 있음, SSH 22번 전체 공개. 예약 공인 IP 0개 |
| Stack | `ai-media-group` ACTIVE. Job 4건(PLAN 성공 02:47, PLAN 성공 03:10, **APPLY 실패 03:14**, PLAN 성공 03:17 UTC), 진행 중 0건, 자동화 Job 0건 |
| Stack 구성 | `main.tf` 1개. 리소스는 VCN·Subnet·IGW·기본 Route Table·인스턴스 1개(`oci_core_instance.generated_oci_core_instance`, 표시 이름 `ai-media-vnic`, A1.Flex). 콘솔의 "Save as stack"으로 만든 구성으로 보입니다. provisioner·생성 키 구문 없음. 변수는 `compartment_ocid`, `region`, `tenancy_ocid`뿐이라 SSH 키는 `main.tf`에 직접 들어 있는 것으로 보입니다. `config_sha256 = e9b29aed383c3ace0d5c04cbe9cab6ebfaf0a8ff6470ca4fd69bf075c49c7645` |
| 비용 | 이번 달 청구 예정 0.00, 금액이 발생한 SKU 없음, A1 사용량 없음 |
| GitHub | `OCI_RETRY_ENABLED` 없음(GitHub 재시도 꺼짐), `OCI_TARGET` 없음 |

해석:

- **배포를 막는 항목은 없습니다.**
- 중복 VCN 3개와 Subnet 2개는 과거 시도의 잔여물로 보입니다. VCN은 무료이며 자동화는 건드리지 않습니다. 정리는 사용자가 판단합니다.
- Micro는 Stack이 관리하는 Subnet에 둡니다. 어느 것이 Stack 소속인지는 배포 사전 검증에서 Terraform 상태를 읽어 확정합니다(ID만 추출).
- 03:14 APPLY 실패 원인(용량 부족 추정)은 아직 확인하지 않았습니다. 사전 검증에서 Job 로그의 오류 분류만 읽습니다.
- Oracle 문서의 A1 Always Free는 2 OCPU / 12 GB입니다. 목표 서버(2 OCPU / 12 GB / 100 GB)가 이 한도를 꽉 채웁니다.

## 단계 A 결과: 배포 도구와 드라이런(2026-11-26 09:56 UTC)

드라이런 5회(모두 읽기 전용, 생성·변경·삭제 요청 0건). 앞의 4회는 의도대로 **중단**했고, 원인을 고친 5회차가 **진행 가능**으로 끝났습니다.

| 회차 | 결과 | 원인과 조치 |
| --- | --- | --- |
| 1 | 중단 3건 | 계정 API 2건 `UNKNOWN_ERROR`, ARM 목표 검증 실패. 오류 코드와 Plan 항목별 진단을 추가함 |
| 2 | 중단 3건 | 계정 API: 응답이 목록이 아닌 collection(`items`)이라 생긴 **내 코드 오류**(TypeError). Plan: 공급자 주소가 `registry.terraform.io/hashicorp/oci` |
| 3 | 중단 1건 | 계정 유형 확인 성공. 공급자 주소는 레거시 `hashicorp/oci`도 허용(그 외 주소는 계속 거부). Plan 검증이 여전히 실패 |
| 4 | 중단 1건 | 원인 확정: 설정하지 않은 optional+computed 필드 8개가 "known after apply"(미정)로 표시됨 |
| 5 | **진행 가능** | 미정 필드는 Plan의 `configuration`에 설정이 없을 때만 허용. 설정된 식이 만든 미정값이나 `configuration` 누락은 계속 거부 |

공통 검증기(`scripts/oci_retry.py`) 수정 2건은 Micro 방식뿐 아니라 **PR #2의 GitHub 재시도에도 필요한 수정**입니다. 수정 전 검증기는 이 Stack의 실제 Plan을 항상 거부하므로, 첫 Plan에서 `PLAN_VALIDATION_FAILED`로 멈췄을 것입니다(안전한 쪽으로 실패하지만 동작은 하지 않음). 기존 테스트 113개는 파일 변경 없이 통과합니다.

### 계정 유형·비용 판정

| 항목 | 결과(실측) |
| --- | --- |
| OSP Gateway | `plan_type FREE_TIER`, `upgrade_state PROMO`, `account_type PERSONAL` |
| Tenant Manager | `payment_model FREE_TRIAL`, `tier FREE_AND_TRIAL`, 프로모션(체험 크레딧) `ACTIVE`, 만료일은 API가 반환하지 않음 |
| 판정 | **Free Tier 계정의 Free Trial(체험 크레딧 사용 가능) 기간**입니다. 이전 보고에서 A1 한도 41코어·VCN 4개를 근거로 "PAYG로 보인다"고 한 추정은 틀렸고, 큰 한도는 체험 기간 때문입니다 |
| 이번 달 비용 | 청구 예정 0.00, 금액이 발생한 SKU 없음, A1 사용 0시간 |
| 생성할 리소스 | E2.1.Micro 1대(Always Free 2대 중 1), 부트 50 GB, VPU 10, 임시 공인 IP. 예약 IP·추가 볼륨·백업 없음 |
| 지속 무료 판정 | 계획된 리소스와 ARM 목표(2 OCPU / 12 GB / 100 GB)는 모두 Always Free Shape·용량 안입니다(스토리지 150 / 200 GB, A1은 무료 한도 전부). 체험 크레딧이 필요한 리소스는 만들지 않으므로 체험 종료 후에도 유지되는 것이 문서상 조건입니다 |
| 남는 확인 | OCI가 실제로 Always Free로 분류했는지는 생성 후에만 확인할 수 있습니다. 단계 B 직후와 다음 날 Usage API 비용 0을 다시 확인하고, 0이 아니면 즉시 보고합니다 |

### 확정된 입력값(마스킹)

- Micro Subnet: Terraform 상태의 `oci_core_subnet.generated_oci_core_subnet` → `ai-media-subnet`(…xyiaeq, 10.0.0.0/24, VCN …lcmrpa). 공개 Subnet이며 상태의 Internet Gateway(…tewzwq)로 가는 기본 경로가 있습니다. 나머지 중복 VCN 3개는 사용하지 않습니다.
- Micro 이미지: `Canonical-Ubuntu-24.04-Minimal-2026.11.05-0`(…q2rl4a, 플랫폼 이미지).
- ARM 목표(저장된 Plan 2026-11-26 03:17 UTC 기준):
  - 주소 `oci_core_instance.generated_oci_core_instance`, 표시 이름 `ai-media-group`. 이전 보고의 `ai-media-vnic`은 조사 도구가 VNIC 이름을 잘못 읽은 값이며, 해당 출력은 제거했습니다.
  - VM.Standard.A1.Flex 2 OCPU / 12 GB / 부트 100 GB(VPU 10), 이미지 …ga34za
  - `config_sha256 e9b29aed…7645`, `ssh_sha256 56c992e5…cbe6`
- 최근 실패한 Apply(03:14 UTC): `CAPACITY_UNAVAILABLE`(용량 부족 확인).
- **승인 대상 계획 해시: `plan_sha256 = 1590559d8784b297c0adb2243d9313d404e0b193ce6887ef42bb5d7963ac2bd0`**
  - 이미지·Subnet·cloud-init·설치 코드·Policy 문장·ARM 목표 중 하나라도 바뀌면 해시가 바뀝니다. 그러면 단계 B는 거부하고, 새 드라이런과 재승인이 필요합니다.
- Telegram Secret: **등록되어 있지 않습니다**. 이대로면 Micro의 성공·오류·생존 알림이 전송되지 않습니다.

### 실패 시 복구 절차

| 상황 | 결과 | 복구 |
| --- | --- | --- |
| 사전 검증 실패 | 아무것도 만들지 않음 | 원인 해결 후 새 드라이런 |
| `LaunchInstance` 용량 부족·거부 | 리소스 없음 | 다시 실행 |
| 생성 요청 후 Workflow 중단 | 인스턴스가 만들어졌을 수 있음 | 다시 실행하면 이름·태그로 찾아 재사용합니다. 24시간 안에는 같은 `opc-retry-token`을 OCI가 중복 처리하지 않습니다. 같은 이름이 2개 이상이면 중단합니다. **새 Micro를 또 만들지 않습니다** |
| 사양 불일치(부트 크기·Subnet 등) | 중단, 삭제하지 않음 | 보고 후 사용자가 결정(종료는 별도 승인) |
| SSH 설치 중 실패 | 서버는 남음 | 다시 실행하면 새 일회용 키를 사용자 지정 메타데이터 `oci-retry-ssh-keys`로 넣습니다. keysync가 5분 안에 반영하면 접속해 `install.sh`를 이어서 실행합니다(반복 안전) |
| IAM 생성 중 실패 | 일부만 생성됐을 수 있음 | 다시 실행하면 같은 이름·내용은 재사용하고, 내용이 다르면 중단합니다 |
| 읽기 전용 검증 실패(정책 반영 지연) | 서버·IAM 유지 | 검증만 다시 실행 |
| 접속 수단 상실 | 서버 정상 | 관리자가 `UpdateInstance`로 `oci-retry-ssh-keys`에 공개 키를 넣으면 5분 안에 접속 가능. 비우면 회수 |
| Micro 복구 불가 | ARM 목표와 Stack은 영향 없음 | 종료와 재배포(별도 승인). 재시도를 켜기 전이라 잃을 대기 요청이 없습니다 |

## 단계 B-1 결과: 배포 기능 완성(2026-11-26)

- **SSH 호스트 키 검증**: Micro가 부팅 시와 30분마다 SSH 호스트 공개 키를 직렬 콘솔에 출력합니다(`oci-retry-hostkeys`). 배포는 인증된 OCI 콘솔 기록 API(`CaptureConsoleHistory`, 우리 인스턴스만 허용)로 이 키를 읽어 전용 `known_hosts`에 고정하고, `StrictHostKeyChecking=yes`로만 접속합니다. 키가 없으면 접속하지 않고 중단합니다(최대 약 25분 대기).
- **일회용 키**: 실행마다 러너에서 ed25519 키를 만듭니다.
  - 새 생성 시에는 `ssh_authorized_keys`로, 재개 시에는 복구 메타데이터 키로 넣습니다.
  - 끝나면 서버에서 지우고, 재개 경로였으면 메타데이터도 비운 뒤 keysync를 즉시 실행합니다.
  - 같은 키로 재접속이 거부되는지 확인합니다. 단계가 실패해도 회수는 실행합니다.
- **설치 순서**: cloud-init 완료 대기 → 승인 코드 전송과 Micro에서의 sha256 대조 → `install.sh` → `target.json`·`env` 기록 → 2026-11 승인 기록(같은 실행에서 다시 측정한 값) → 설정 검증 → 재시도 타이머 꺼짐·활성화 기록 없음 확인 → Dynamic Group·Policy → `oci-retryctl check` 통과까지 재시도(최대 15분) → `security`·`status` → 키 회수 → 비용 재확인.
- **승인 해시 범위**: 배포에 영향을 주는 파일 19개 전부의 sha256이 계획 해시에 들어갑니다.
  - Micro에 보내는 코드: Python 4개, `requirements.txt`, `install.sh`, `oci-retryctl`, `env.example`, `README.md`
  - systemd 단위 5개, `cloud-init.yaml`
  - 배포 코드: `oci_deploy.py`, `deploy_remote.py`, `oci_probe.py`
  - 배포 Workflow
  - 그 밖에 IAM 문장, `OCI_TARGET`, 이미지·Subnet·AD, Micro 사양도 들어갑니다.
  - 파일 하나만 바뀌어도 해시가 바뀌는지 테스트로 확인했습니다.
- **Micro 최대 1대**: 이 배포의 것이 아닌 E2.1.Micro가 있으면 중단합니다.
- **PR #2 검증기 수정**: 공급자 주소·계산 필드 처리를 PR #2 브랜치에 같은 코드로 반영하고(`d17fa8c`), 이 브랜치에 병합했습니다.
- **GitHub Actions 고정 버전**: Node 24로 올렸습니다(커밋 SHA 고정, 입력 호환 확인).
  - checkout v7.0.1 `3d3c42e…`
  - setup-python v7.1.0 `6d4fd22…`
  - cache v6.1.0 `55cc834…`

### 최종 드라이런(2026-11-26 10:28 UTC, 커밋 `419d0c1`)

- 결과: **진행 가능 · 유료 리소스 없음 · 기존 VCN·Subnet·Stack 변경 없음**. 확인 실패는 0건입니다.
- Node 24 버전 checkout·setup-python이 실제 러너에서 정상 동작했고, Node 20 경고가 사라졌습니다.
- **새 승인 대상 해시: `plan_sha256 = b48e2f32c7221448512afd31f4a53816e7ae5ea4fb6ce1a30950bc2b08508af2`**
- 이전 승인 해시 `1590559d…c2bd0`와 다른 이유는 이번 단계의 코드 변경입니다. 실제 배포 조건(Micro 사양, Subnet, 이미지, ARM 목표, Policy 문장)은 같습니다.
  - 해시 범위를 배포 파일 19개로 넓혔습니다.
  - cloud-init에 호스트 키 출력 단위를 추가했습니다(user-data 8,676 → 10,508 bytes).
  - Step B 코드(`oci_deploy.py`, `deploy_remote.py`)와 Workflow를 바꿨습니다.
  - 공통 검증기를 PR #2와 병합했고, README 보안 절을 고쳤습니다.
  - 요청에 `env`·`approve_month`를 넣고 Telegram 여부는 뺐습니다(배포와 분리).

### 단계 B-2 실행 기록(2026-11-26, Actions run 45804031040)

- 사전 검증과 승인 해시 `b48e2f32…08af2` 일치를 확인했습니다.
- **Micro 1대 생성**(…e6roba). 사양 검증 통과: E2.1.Micro, 부트 50 GB / VPU 10, 계획 Subnet, 임시 공인 IP.
- 이후 SSH 호스트 키 수집 단계에서 `CaptureConsoleHistory`가 **HTTP 400 LimitExceeded**로 실패해 중단했습니다(launch 후 약 15분).
  - 그 전 캡처에서 호스트 키 블록을 찾지 못한 것으로 보입니다.
  - 추정 원인(미검증): cloud-init의 패키지 업그레이드가 끝나기 전이라 키 출력(runcmd)이 아직 실행되지 않았고, 반복 캡처가 콘솔 기록 개수 한도에 걸렸습니다.
- **수행되지 않은 단계**: SSH 접속, 프로그램 설치, `OCI_TARGET`, 11월 승인 기록, Dynamic Group·Policy, check·security, 키 회수 확인, 배포 후 비용 확인.
- 직후 읽기 전용 조사(11:08 UTC):
  - `oci-retry-micro` RUNNING, Micro 한도 사용 1 / 가용 1, 부트 50 GB, 예약 IP 0
  - Dynamic Group 0, Policy는 기존 1개
  - Stack 변경 없음, 비용 0.00
- 남은 상태:
  - 일회용 공개 키가 `ubuntu`의 authorized_keys에 남아 있습니다. 개인 키는 러너 종료와 함께 삭제되어 사용할 수 없습니다.
  - 이 실행이 만든 콘솔 기록 객체가 여러 개 남아 있습니다(무료, 삭제하지 않음).

### B-2 실패 원인 조사와 복구 코드(2026-11-26 11:30–12:00 UTC)

조사 실행(모두 Actions, 쓰기는 아래 정리 항목만):
- run 45811270950 · `mode=inspect` · 읽기 전용
- run 45811972429 · `mode=console-cleanup`
  - B-2 콘솔 기록 10개를 삭제했습니다.
  - 확인용 캡처를 1회 만들고 읽은 뒤 삭제했습니다.
- run 45812516254 · `mode=console-cleanup` · 콘솔 마지막 줄 확인용 캡처 1회(읽은 뒤 삭제)

확인된 원인:
1. **LimitExceeded**: 이 Micro의 콘솔 기록은 정확히 10개였습니다.
   - 모두 `oci-retry-hostkeys` · SUCCEEDED 상태이고, 10:45:42–11:00:44 UTC 사이에 약 100초 간격으로 만들어졌습니다.
   - 11번째 캡처(약 11:02)가 거부되었습니다.
   - compute 서비스 한도 정의에는 콘솔 기록 항목이 없습니다. 따라서 테넌시 서비스 한도가 아니라 인스턴스당 보관 개수 상한(10)으로 판단합니다.
   - 10개를 지운 뒤에는 캡처가 정상 동작했습니다.
2. **호스트 키가 출력되지 않은 이유: cloud-init 교착**
   - `oci-retry-hostkeys.service`에 `After=cloud-final.service`가 있습니다.
   - runcmd(cloud-final 안에서 실행)가 이 서비스를 `systemctl start`로 동기 시작해, 자기 자신을 기다리게 되었습니다.
   - 근거(launch 후 55분 시점 콘솔):
     - cloud-init 단계는 `modules:final`까지 시작했고 완료 표시가 없습니다.
     - 호스트 키 블록은 우리 것과 cloud-init 것 모두 없습니다.
     - runcmd 앞 단계인 keysync 타이머는 5분마다 정상 실행됩니다.
   - cloud-init 출력은 runcmd 2번째 명령(journald 재시작) 이후 콘솔에 나오지 않아, 마지막 커널 시각이 272초에서 멈춰 보였습니다.

복구 설계(코드·테스트 완료, 실제 실행은 별도 승인):
- `mode=resume`은 기존 Micro만 대상으로 합니다. 허용 목록에 LaunchInstance가 없습니다.
- 교착 조건이 콘솔로 확인될 때만 같은 Micro를 `SOFTRESET`으로 1회 재부팅합니다.
  - 조건: final 단계 시작, 완료 표시 없음, 호스트 키 없음, 생성 후 20분 경과.
  - 재부팅하면 남은 cloud-init 모듈이 실행됩니다. 이미 활성화된 hostkeys 타이머가 키를 출력합니다.
- 콘솔 캡처는 최대 5회 · 대기 0/120/240/240/300초입니다. 각 캡처는 읽은 즉시 삭제합니다.
- 새 일회용 키는 `oci-retry-ssh-keys` 메타데이터(keysync)로만 전달합니다.
  - 접속 직후 키 파일의 소유자·권한·지문을 확인합니다.
  - B-2의 남은 공개 키를 `~/.ssh/authorized_keys`에서 지웁니다.
- 정상·실패·시간 초과·취소 모두에서 다음을 정리합니다.
  - 메타데이터 키 제거와 재확인
  - 키 파일 정리와 재접속 거부 확인
  - 이번 실행의 캡처 삭제
  - 러너 키 디렉터리 삭제
- 새 cloud-init은 이 순서 의존을 없앴습니다. 서비스는 `--no-block`으로 시작하고, journald 재시작도 뺐습니다(신규 생성에만 해당, 기존 Micro의 user_data는 바꿀 수 없음).

Resume 드라이런(run 45813874030, 커밋 `7cb6a5f`, 11:49 UTC):
- 결과: 진행 가능 · 모드 resume · 기존 Micro …e6roba
- **plan_sha256 `3ed8af2e9eda840527661b5337a257d1e4235a5892f4db4dc99a5ea67c85ae92`**
- 비용 0.00 · 스토리지 50 GB(ARM 추가 후 150 / 200 GB) · Dynamic Group·Policy 없음 · Telegram Secret 없음
- 실제 resume 실행은 이 해시를 검토한 뒤 별도로 승인받습니다(요청 파일: `mode=resume`, `plan_sha256=<해시>`).

### B안: 일회용 키 서버 자체 만료(2026-11-26 12:15 UTC)

Resume 실행 전 확인에서 강제 종료 시 공개 키가 무기한 남는다는 점이 드러나, 실행하지 않고 서버 자체 만료를 추가했습니다(이전 해시 `3ed8af2e…`는 더 이상 쓰지 않음).

- 키 주석에 절대 만료 시각(발급 후 100분, UTC)을 넣습니다.
- 새 keysync(`deploy/oci-retry-keysync`, cloud-init에도 같은 내용)는 다음을 합니다.
  - sshd `expiry-time` 옵션으로 기록
  - 만료된 키를 두 키 파일에서 삭제
  - 메타데이터에 남은 만료 키의 재등록 차단
  - 만료 시각이 없거나 비정상인 일회용 키 거부
- 기존 Micro는 첫 SSH 접속 직후 다른 설치보다 먼저 교체하고, 해시·자체 시험·만료 적용을 확인합니다.
- 실제 OpenSSH 9.6p1 sshd로 확인: 만료 전 로그인 성공, 만료 후 keysync 없이도 거부.
- **남는 위험**: 기존 Micro에서 첫 접속 전에 러너가 강제 종료되면 키가 스스로 만료되지 않습니다. 수동 복구는 `mode=revoke-key`입니다(절차는 `deploy/README.md`).
- Resume 콘솔 캡처 대기를 0/120/240/300/300/300초로 늘렸습니다(SOFTRESET 후 OCI의 15분 강제 전원 순환 포함).
- 비용 표시에 통화·항목 수와 실제 발행 청구서(미납 시 중단)를 추가했습니다.
- 24시간 후 읽기 전용 비용 재검증을 2026-11-27 12:15 UTC로 예약했습니다.

Resume 드라이런(run 45817776364, 커밋 `eb591c2`, 12:15 UTC):
- 결과: 진행 가능 · 모드 resume · 기존 Micro …e6roba
- **plan_sha256 `43052589673a58bd4ccfbfc839b911d5a97cc6d40532fd6224c4bf614cfe4ff7`**
- 비용: Usage API 비용 항목 0건(합계 0.00), 발행된 청구서 0건. 항목이 0건이라 오늘 사용분이 아직 집계되지 않았을 수 있습니다.
- 실제 resume 실행은 이 해시를 검토한 뒤 별도로 승인받습니다.

### Resume 실행 결과와 check 감사(2026-11-26 12:22–13:10 UTC)

Resume(run 45818977824, 해시 `43052589…`)은 9단계 읽기 전용 점검에서 중단했습니다.
- 완료:
  - 소프트 재부팅 1회, 호스트 키 고정
  - keysync 만료 설치·검증
  - 프로그램 설치, 설정, 11월 승인 기록
  - Dynamic Group·Policy 등록(12:30:40 UTC)
- 미완료: check 통과, security, status, 배포 후 비용 확인
- 키: 메타데이터 키 제거 확인, 같은 키 재접속 거부. 키 파일에서의 삭제는 정리 순서 결함으로 직접 확인하지 못했습니다(서버 만료 14:02:40 UTC).

inspect(run 45825121457, 13:02 UTC, 읽기 전용):
- Micro RUNNING, 복구 메타데이터 키 0개
- Policy ACTIVE·계획과 같음, Dynamic Group 규칙 일치
- 콘솔 기록 0개
- 비용 항목 0건(0.00), 청구서 0건

check 실패에서 확인된 사실:
- `oci-retryctl check` 원격 명령이 두 번 모두 7분(420초) 안에 끝나지 않았습니다(총 910초 = 420 + 60 + 420 + 종료 처리, 출력 없음).
- 점검은 결과를 마지막에 한꺼번에 출력해, 멈춘 지점이 남지 않았습니다.
- SDK의 Instance Principal 초기화는 메타데이터 단계마다 최대 180초, 페더레이션 최대 100초까지 재시도합니다(요청별 타임아웃 10초/60초).
- 점검은 IAM 등록 1초 뒤에 시작했습니다.
- 어느 단계에서 멈췄는지는 확인하지 못했습니다(서버 로그·콘솔 기록 없음).

개선(코드·테스트 완료, 서버에는 미적용):
- 점검: 단계별 즉시 로그와 소요 시간, 메모리·인증서 접근·DNS·TCP 진단, 실패 분류, 전체 240초 제한
- 배포: 시도별 exit·소요 시간 기록, 키 정리 항목별 독립 판정
- 점검 전용 `verify` 계획 추가

verify 드라이런(run 45826060777, 커밋 `6e14f6a`, 13:08 UTC):
- 결과: 진행 가능 · 모드 verify · 기존 Micro …e6roba
- **plan_sha256 `83621c203aaabc7dc33378b94f46d9332c1dae699777f53bca91cde699b4c560`**
- 실행은 별도 승인 후(요청 파일: `mode=verify`, `plan_sha256=<해시>`).

### Verify 실행 결과와 check 래퍼 결함(2026-11-26 23:06–23:41 KST)

Verify(run 45835727709, 해시 `83621c20…`)는 check 단계에서 중단했습니다.
- check는 15회 모두 약 5초 만에 exit 1, 출력 없음.
- 키 정리 5개 항목은 모두 확인했습니다.
- 이전 보고의 "7분 제한에 두 번 걸렸다"는 틀렸습니다. Resume 때의 910초도 "약 5초 실패 + 60초 대기" 15회와 맞습니다.

정적 감사에서 찾은 결함(`deploy/oci-retryctl`):
- `check`는 서비스를 시작한 뒤 `systemctl show -p InvocationID`로 ID를 받아 그 실행의 로그를 출력했습니다.
- 성공한 oneshot 서비스는 참조가 없으면 곧바로 메모리에서 내려갑니다(기본 `CollectMode=inactive`). 이때 ID가 비어 출력 함수가 1을 반환하고, `set -e`가 스크립트를 exit 1로 끝냅니다. 출력은 없습니다.
- 실패한 서비스는 남아 있으므로 ID가 있고, 출력이 보입니다. 시작 자체가 실패하면 systemctl이 "Job for … failed"를 출력합니다.
- 두 실행 모두 출력이 0바이트였으므로, 코드상 남는 경로는 "서비스가 exit 0(CHECK_PASSED)으로 끝난 뒤 출력 함수에서 종료"뿐입니다. 서버에서 직접 확인한 것은 아닙니다.
- 가짜 systemctl로 재현했습니다(exit 1, 출력 없음).

변경(코드·테스트 완료, 서버에는 미적용):
- `oci-retryctl`: 시작 전 저널 위치를 기록하고, 종료 후 그 뒤의 서비스 로그를 출력합니다. 종료 코드는 서비스 결과입니다.
- 배포 검증: check·security·status 독립 실행과 독립 판정.
- check는 최대 3회 실행하고, IAM 전파 지연과 네트워크 오류만 다시 실행합니다.
- 읽기 전용 진단 11종을 매번 수집하고, 서버 출력을 마스킹합니다.

verify 드라이런(run 45841298496, 커밋 `db12bf0`, 23:41 KST):
- 결과: 진행 가능 · 모드 verify · 기존 Micro …e6roba
- **plan_sha256 `0a4896a2c9448e36759bda798fb82cdf81e8d6346639959cec92aee301dcdc59`**
- 실행은 별도 승인 후(요청 파일: `mode=verify`, `plan_sha256=<해시>`).

### Verify 진단 실행 결과(2026-11-27 00:08–00:14 KST, run 45845983290)

해시 `0a4896a2…`로 1회 실행, 결과 **완료**.
- check **PASS**: 1회 실행, `oci-retryctl` exit 0, 서비스 exit 0, `CHECK_PASSED` 출력, 저널 수집 성공.
  - Instance Principal 인증 1.6초, 서비스 계정의 메타데이터 인증서 접근 통과
  - DNS·TCP 443 통과(auth, resourcemanager, iaas)
  - Stack·인스턴스·볼륨·Job·구성 해시·Subnet 조회 통과(IAM 동작)
  - 메모리 가용 554 / 952 MB, 서비스 14 MB / 한도 400 MB, OOM 0회
- security **PASS**: 비인가 계정(nobody)의 메타데이터 접근 차단.
- status **PASS**: 재시도 타이머 inactive, 활성화 기록 없음.
- 키 정리 5개 항목 모두 확인. 콘솔 캡처 1개 생성·1개 삭제.
- 비용: 0.00 SGD(비용 항목 3건), 청구서 0건.

이전 실패의 원인:
- 성공 직후 서버에서 `InvocationID=`(빈 값), `CollectMode=inactive`를 확인했습니다. 이전 스크립트는 이 상태에서 출력 없이 exit 1로 끝납니다.
- 따라서 이전 Verify의 15회 무출력 실패는 래퍼 결함으로 봅니다. 다만 그때의 저널 줄을 직접 읽은 것은 아닙니다.

진단 수집에서 드러난 작은 결함(판정에는 영향 없음, 미수정):
- `PrivateTmp`, `PrivateDevices` 값과 환경 변수의 `<set>`/`<empty>` 표시가 과하게 가려졌습니다.
- 격리 설정 조회는 `SystemCallFilter` 목록이 길어 앞부분이 잘렸습니다.

자동 재시도는 활성화하지 않았습니다.

### 운영 준비: Telegram·활성화 계획(2026-11-27 00:30–00:45 KST)

코드·테스트·드라이런만 했습니다. 서버 변경, 메시지 전송, 활성화는 없습니다.

- 계획 `telegram-test`(run 45851271692): **plan_sha256 `8ad2d4411fa464da3e3ab2c4460828a27e27303bc16a86207fd1c9c402e6ee00`**
  - verify 후 Telegram 값을 SSH 표준 입력으로 서버에 기록하고, 확인 코드가 든 시험 메시지 1건을 보냅니다.
- 계획 `activate`(run 45851502144): **plan_sha256 `6dff27e5c9e2462ecab03d2a9a789f92266c565f4a18b144d391f8b618f8f096`**
  - verify 후 조건 13개를 모두 충족하면 `oci-retryctl enable --github-disabled`를 실행합니다.
  - 이 실행은 Plan·Apply를 시작하지 않습니다. 결과를 확인하지 못하면 `oci-retryctl disable`로 되돌립니다.
- 두 해시는 커밋 `6a66ccc`의 코드 기준입니다. 코드가 바뀌면 다시 받아야 합니다.

포트 111 조사(inspect run 45851051007, 읽기 전용):
- Security List 1개·NSG 0개·인그레스 규칙 3개. TCP·UDP 111을 허용하는 소스가 없습니다.
- Subnet과 VNIC에 IPv6가 없습니다.
- 서버 쪽 사실(패키지 의존성, 사용 여부, 호스트 방화벽)은 다음 승인 실행의 읽기 전용 진단으로 수집합니다.

GitHub 쪽 재시도:
- `OCI ARM retry` 워크플로는 main에 매시 17분 예약이 있고 상태는 active입니다.
- Job은 저장소 변수 `OCI_RETRY_ENABLED`가 `true`일 때만 실행됩니다. 현재 변수가 없어 건너뜁니다.

### telegram-test 실행 결과(2026-11-27 02:05–02:11 KST, run 45864743254)

해시 `8ad2d441…`로 1회 실행, 결과 **완료**.
- check·security·status 모두 PASS.
- Telegram 설정을 서버에 기록하고(`TELEGRAM_SET`), 시험 메시지 1건을 보냈습니다(02:10:56 KST, `TELEGRAM_TEST_SENT`). 수신 확인은 코드 대조 전이라 미완료입니다.
- 키 정리 5개 항목 모두 확인. 콘솔 캡처 1개 생성·1개 삭제.
- 재시도 타이머 inactive, 활성화 기록 없음.
- 비용 0.00 SGD(비용 항목 3건), 청구서 0건.
- GitHub `OCI ARM retry` 워크플로는 사용자가 02:06 KST에 비활성화했습니다(`disabled_manually`).

포트 111 서버 쪽 진단:
- rpcbind.socket·rpcbind.service가 enabled·active이고, TCP·UDP 111이 IPv4·IPv6 모든 주소에서 수신 대기합니다.
- rpcbind를 필요로 하는 설치된 패키지는 nfs-common뿐이고, NFS 마운트는 0개입니다.
- 호스트 방화벽(iptables INPUT)은 기존 연결·ICMP·lo·TCP 22만 허용하고 나머지를 REJECT합니다.
- ip6tables INPUT에는 규칙이 없지만 전역 IPv6 주소가 0개입니다.

### 운영 안전장치: 활성화 확정·원격 중단·월간 승인(2026-11-27 02:15–02:35 KST)

코드·테스트·드라이런만 했습니다. 서버 변경, 활성화, 12월 승인 등록, 메시지 재전송은 없습니다. 테스트는 538개 통과, 2개 건너뜀입니다.

활성화 상태(`/etc/oci-retry/activation.json`, 원자적 기록):
- `DISABLED` → `PENDING_ACTIVATION` → `ACTIVE`, 중단되면 `HALTED`.
- `ACTIVE`가 아니면 실행기는 OCI 클라이언트를 만들기 전에 끝납니다. 기록이 없거나 손상돼도 같습니다.
- 미확정 상태는 10분 뒤 만료됩니다. 서버의 11분 가드가 타이머를 끄고, 미확정 동안 타이머는 부팅 후 자동 시작되지 않습니다.
- 확정 요청은 한 번만 보냅니다. 응답을 받지 못하면 상태만 조회하고, 상태를 알 수 없으면 추가 조치 없이 멈춥니다.

드라이런으로 받은 해시(커밋 `180344b`의 코드 기준, 이전 `6dff27e5…`와 `8ad2d441…`은 폐기):

| 계획 | run | plan_sha256 |
| --- | --- | --- |
| `activate` | 45868080532 | `88de15d3668f77333851868b550d50eb97cf3598a8d42bed93cfb4926fcb6023` |
| `deactivate` | 45868294366 | `6bcdb54a4cb3afd0ec565ff2e07667e574721d53802afc04a157bb6853f455ad` |
| `approve` 2026-12 | 45868478608 | `4efbd5855f0b826ea4bc26455e6e6669c7718cfc9b8b804106a2f660b7aa29c1` |

- `activate`: 조건 16개 통과 → 20분 경계를 피해 `enable --github-disabled`(미확정) → 상태 확인 → `confirm-activation` 1회 → `ACTIVE` 확인. 이 실행은 Plan·Apply를 시작하지 않습니다. NFS 마운트가 0개일 때만 rpcbind를 비활성화합니다.
- `deactivate`: check·Telegram·승인에 의존하지 않습니다. `oci-retryctl disable`, 실행 중이면 `stop-now`, 결과 확인, 진행 중 Stack Job 조회(읽기 전용)까지입니다. 이미 제출된 OCI Job은 취소하지 않습니다.
- `approve`: 이번 달 또는 다음 달(UTC)만 받습니다. 12월 해시는 사용량 출처가 "다음 달, 0"인 계획이므로 2026-12-01 09:00 KST 전까지만 유효합니다. 그 뒤에는 실제 사용량으로 다시 드라이런해야 합니다.
- 확인 코드는 GitHub Secret `TELEGRAM_CODE`로만 전달합니다. 요청 파일에 넣으면 거부합니다.

### 12월 승인·활성화 실행 결과(2026-11-27 02:41–03:48 KST)

- `approve` 2026-12(run 45869811961, 해시 `4efbd585…`): **완료**. check·security·status PASS, 승인 기록 2026-11·2026-12, 키 정리 5개 항목 확인, 비용 0.00 SGD, 청구서 0건.
- `activate`(run 45871433103, 해시 `88de15d3…`, 직전 드라이런 run 45871179029에서 해시 일치 확인): **완료**.
  - 조건 16개 충족, `TELEGRAM_VERIFIED`(02:57:29 KST), rpcbind 비활성화와 포트 111 수신 종료 확인.
  - 03:01:17 KST `PENDING_ACTIVATION` → 03:01:28 KST `ACTIVE` 확정, 타이머 enabled·active.
  - 이 실행이 시작한 Plan·Apply 없음. 키 정리 5개 항목 확인.
- 예약 실행(03:20, 03:40 KST) 뒤의 읽기 전용 조사(run 45876202498, 45878654451): `oci-micro-` Job **0건**, Stack Job 전체 4건으로 변화 없음, 진행 중 0건, A1 없음, 비용 0.00 SGD.
  - 서버가 Plan을 제출하지 않았습니다. 서버 안의 실행 결과는 SSH 없이 볼 수 없어 **원인 미확인**입니다.
  - 서버 상태를 읽을 `verify` 계획 해시(run 45876546631): `0e149358069d5bf16e46536af16ed29e7ccce121683728b253c1eff566d71791`. 실행하지 않았습니다.

### 예약 실행 진단 모드 준비(2026-11-27 03:50–04:06 KST)

코드·테스트·드라이런만 했습니다. 서버에서 실행한 것은 없습니다. 테스트는 555개 통과, 2개 건너뜀입니다.

- `verify` 해시 `0e149358…`의 실행은 보류됐고, 코드 변경으로 폐기됐습니다.
- 새 모드 `diagnose`: 프로그램 갱신·unit 시작·설정·기록·활성화 상태 변경이 없습니다. 서버에 생기는 변경은 일회용 SSH 키의 등록과 회수뿐입니다.
  - 사전 확인은 대상 Micro만 합니다. 예약 실행이나 진행 중 Job과 겹쳐도 됩니다.
  - 서버에서 읽는 것 22항목: 타이머, 서비스 종료 코드, journal, 활성화·승인 기록과 권한, 서비스 계정 접근, 실행기와 같은 순서의 제출 전 조건, 상태 파일, 잠금, 격리 설정, 거부·OOM 기록, 서버 코드 지문.
- 코드가 바뀌어 이전 해시(`88de15d3…`, `6bcdb54a…`, `4efbd585…`)는 더 이상 맞지 않습니다.

| 계획 | run | plan_sha256 |
| --- | --- | --- |
| `diagnose` | 45880637532 | `8390b78fc5434223557e0165a6434bf41c27840b9b87d24cebcee81ea8c543a6` |
| `deactivate` | 45880891101 | `053232932b9c2b7a35a8a4750eb7699e492e66eadda5b3d0d68c0dd9c21188cc` |

### diagnose 실행 결과와 원인(2026-11-27 08:31–08:43 KST, run 45911537555)

해시 `8390b78f…`로 1회 실행, 결과 **완료**. 진단 21/21항목 수집, 키 정리 5개 항목 확인, 서버 코드 7개 파일이 저장소와 같음.

- 타이머 정상(enabled/active). 재시도 서비스 16회 시작·16회 정상 종료, 매번 2–4초.
- 16회 모두 `result=JOB_IN_PROGRESS attempts=0`. `pending`이 PLAN → PLAN → 없음으로 반복(제출 시도 6회).
- OCI에 Micro가 제출한 Plan·Apply 0건. 상태 파일의 대기 기록에 Job ID 없음.
- 제출 전 조건(활성화 ACTIVE, 승인 2026-11·2026-12, 대상 설정, 디스크, 대기, HALT)은 모두 통과. 권한·잠금·OOM·격리 거부·인증 실패 없음.
- **원인**: `scripts/oci_retry.py`가 Job 요청에 응답용 모델(`PlanJobOperationDetails`, `ApplyJobOperationDetails`)을 넣었습니다. SDK 2.192.0은 직렬화 단계에서 `TypeError`를 내고 요청을 보내지 않습니다. 이 오류가 "제출 결과 불명"으로 처리돼 조용히 반복됐습니다. 같은 SDK 버전으로 로컬에서 재현했습니다.

### 요청 모델·오류 처리 수정과 update 모드(2026-11-27 08:45–09:02 KST)

코드·테스트·드라이런만 했습니다. 서버에는 반영하지 않았습니다. 테스트는 598개 통과, 2개 건너뜀입니다.

- 요청 모델을 `CreatePlanJobOperationDetails`, `CreateApplyJobOperationDetails`로 교체.
- 제출을 두 단계로 나눔: 요청을 만들어 직렬화해 보는 단계(실패 시 대기 기록 없이 `SUBMIT_INVALID` HALT·Telegram)와 전송 단계(어떤 오류든 대기 기록 유지).
- journal에 오류 종류·상태·위치만 기록(`submit_error …`, `run_error …`).
- 새 테스트는 SDK의 HTTP 세션만 가짜로 바꿔 직렬화 경로를 실제로 지납니다. 수정 전 코드에서는 16개가 실패했습니다.
- 새 모드 `update`: ACTIVE 서버의 프로그램 갱신. 재시도가 쉬는 중이고 진행 중 Job이 0건일 때만 설치, `install.sh`가 실행 잠금을 쥠, 기록·타이머 보존 확인, 실패 시 잠금을 쥔 채 이전 릴리스 복구 또는 안전 중단.

| 계획 | run | plan_sha256 |
| --- | --- | --- |
| `update` | 45914059435 | `17811a31e145083f2a81f0cd82c51e67a4adabc27840077c9b853f69d06d47db` |
| `deactivate` | 45914255043 | `5a1be88840abf6a6b769bc284b2849bcdda66013a3a7704bb6de7c3369c40887` |

이전 해시(`8390b78f…` diagnose, `05323293…` deactivate)는 코드 변경으로 더 이상 맞지 않습니다.

### update 실행 보류와 안전성 검토(2026-11-27 11:56–12:00 KST)

update 해시 `17811a31…`은 조건부 승인됐으나 **실행하지 않았습니다.** 기존 코드로는 요구 조건 셋 중 둘이 보장되지 않습니다.

- 재확인(run 45931163424, 45931160715): 비용 0.00 SGD, 청구서 0건·미납 0.00, Stack Job 4건 그대로·진행 중 0건, Micro 제출 Job 0건, A1 없음, Micro RUNNING, 해시 일치.
- `install.sh`는 가상환경 링크를 먼저, 릴리스 링크를 나중에 바꿉니다(이름 바꾸기 2번). 그 사이에 끊기면 새 가상환경과 이전 릴리스가 남습니다. 이번 갱신은 요구 패키지가 같아 문제가 되지 않지만 일반적으로는 보장되지 않습니다.
- 릴리스 링크가 바뀐 뒤에는 서버에 "검증된 릴리스"라는 개념이 없습니다. `ACTIVE` 상태에서 SSH가 끊기거나 검증이 끝나기 전에 예약 시각이 오면, 검증되지 않은 프로그램이 Plan·Apply를 제출할 수 있습니다.
- 실행 잠금은 `install.sh`가 끝나면 풀립니다. 그 뒤의 검증 구간은 잠금으로 보호되지 않습니다.

코드 변경 없는 대안: `deactivate` → `update`(DISABLED 상태) → `activate`. DISABLED에서는 타이머가 꺼져 있고 실행기도 OCI를 호출하지 않습니다.
- 활성화 조건 "대기 요청 없음" 때문에, 서버 상태 파일에 대기 기록이 없는 구간(매시 00분 실행 뒤부터 20분 실행 전)에 `deactivate`를 실행해야 합니다. 대기 기록을 지우는 명령은 없습니다.
- `activate` 해시(run 45931451190): `3b27700d50eb5baf427f4a8db7259854273d69fa14c1af3615fe448c9dbf9e40`
- `deactivate` 해시: `5a1be88840abf6a6b769bc284b2849bcdda66013a3a7704bb6de7c3369c40887`

### 끄고 반영: deactivate → update(2026-11-27 12:50–13:21 KST)

- 사전 재확인(12:50–12:52, run 45936391168·45936390956·45936550823): 비용 0.00 SGD, 청구서 0건·미납 0.00, Stack Job 4건·진행 중 0건, Micro 제출 Job 0건, A1 없음, Micro RUNNING, `OCI ARM retry` 워크플로 `disabled_manually`, 두 해시 일치.
- `deactivate`(run 45937554669, 해시 `5a1be888…`, 13:02–13:08): **완료**. 13:07:26 `DISABLED`, 타이머 disabled/inactive, 진행 중 실행 없음, 진행 중 OCI Job 0건, 대기 요청 없음, 승인 2026-11·2026-12 유지, 키 정리 5개 항목 확인.
- `update`(run 45938392242, 해시 `17811a31…`, 13:11–13:17): **완료**.
  - 릴리스 `5e815722d4f9` → `1e420dd4c849`, 가상환경 `5f519f13681a` → `66a61cbd6983`(새로 생성, SDK 2.192.0, Python 3.12.3).
  - 가상환경 식별자는 릴리스 경로가 들어간 값으로 계산되므로 릴리스가 바뀌면 가상환경도 새로 만들어집니다. 요구 패키지 목록은 같습니다.
  - check·security·status PASS, 서버 코드가 저장소와 같음, 승인·대상 기록 변경 없음, `DISABLED`·타이머 꺼짐 유지, 대기 요청 없음, 키 정리 5개 항목 확인, 비용 0.00 SGD.
- `activate`는 실행하지 않았습니다. 해시(run 45939307074, 13:21): `3b27700d50eb5baf427f4a8db7259854273d69fa14c1af3615fe448c9dbf9e40`

### activate와 예약 실행 2회 관찰(2026-11-27 13:38–14:29 KST)

- 재확인(13:39, run 45941104222·45941104227): 비용 0.00 SGD, 미납 0.00, Job 4건·진행 중 0건, A1 없음, Micro RUNNING, 기존 워크플로 `disabled_manually`, 해시 일치.
- `activate`(run 45941342976, 해시 `3b27700d…`, 13:41–13:45): **완료**. check·security·status PASS, 조건 16개 충족, 13:44:58 `PENDING_ACTIVATION` → 13:45:07 `ACTIVE`, 타이머 enabled/active, 릴리스 `1e420dd4c849`·가상환경 `66a61cbd6983` 유지, 승인 2026-11·2026-12 유지, 키 정리 5개 항목 확인, 비용 0.00 SGD.
  - `TELEGRAM_CODE` Secret이 남아 있어 수신 확인을 한 번 더 시도했고 `TELEGRAM_TEST_MISSING`이 나왔습니다(시험 기록은 이미 소비됨). 기존 `TELEGRAM_VERIFIED` 기록으로 조건은 충족됐습니다.
- 첫 예약 실행(14:00) 뒤 조사(14:09, run 45943987167·45943987158)와 두 번째 예약 실행(14:20) 뒤 조사(14:29, run 45945984925): **Micro가 제출한 Plan·Apply 0건**, Stack Job 4건 그대로, 진행 중 0건, A1 없음, 비용 0.00 SGD.
  - 서버 안의 결과(실행 여부, 결과 코드, HALT, pending, Telegram 전송)는 SSH 없이 볼 수 없어 **미확인**입니다. 원인을 추측으로 고치지 않았습니다.
  - 진단 계획 해시(run 45944278276): `e21ccbe081a8bff3f28d52388092958071e96b91e501c4b5f63ffe70c2c11b63`. 실행하지 않았습니다.

### PERMISSION_ERROR HALT 진단(2026-11-27 15:46–15:53 KST, run 45954386739)

사용자 확인: 14:01 KST에 Telegram으로 `PERMISSION_ERROR … 자동 재시도 HALT` 알림 수신.

- 재확인(15:46–15:48): 새 Job 없음(4건·진행 중 0건), 비용 0.00 SGD, 미납 0.00, A1 없음, 해시 일치. Policy `oci-retry-micro`는 ACTIVE·문장 11개·계획과 같음, Dynamic Group 규칙은 이 Micro와 일치.
- `diagnose`(해시 `e21ccbe0…`): **완료**, 21/21항목 수집, 키 정리 5개 항목 확인, 서버 코드 7개 파일이 저장소와 같음(릴리스 `1e420dd4c849`).
- 활성화(13:45:07) 뒤 예약 실행 6회: 14:01, 14:20, 14:40, 15:00, 15:20, 15:40. 타이머는 20분마다 돌았습니다.
  - 14:01:12 실행: `submit_error stage=send operation=PLAN type=ServiceError status=404 code=NotAuthorizedOrNotFound at=base_client.py:1443` → `result=PERMISSION_ERROR`, 종료 코드 1.
  - 이후 5회: `result=STOPPED`, 종료 코드 0, OCI 호출 없음.
- 상태: `halt=PERMISSION_ERROR`(14:01:15), 누적 실행 31회, Apply 시도 0회, 대기 기록 PLAN(Job ID 없음, 14:01:15 생성). OCI에 Micro가 제출한 Job 0건.
- **판정**: 거부된 호출은 Plan Job 생성(CreateJob)입니다. 수정 전 프로그램은 요청을 보내기 전에 실패했으므로, 이것이 Instance Principal로 보낸 첫 쓰기 요청입니다. 읽기 호출은 모두 통과했습니다.
- OCI 문서 기준 CreateJob에는 `ORM_JOB_MANAGE`와 `ORM_STACK_USE`가 필요합니다. `use orm-stacks` 문장은 조건이 없으므로, `manage orm-jobs` 문장의 조건이 참이 되지 않은 것으로 보입니다. 현재 문장은 `all { …, any { … } }`로 조건을 중첩하는데, 문서에는 중첩 예가 없습니다. 조건의 어느 부분이 거부를 만들었는지는 **미확인**입니다.
- IAM, HALT, 대기 기록은 바꾸지 않았습니다. 배포 도구에는 정책 문장을 고치는 모드와 HALT를 해제하는 모드가 없습니다.

### clear-halt 모드와 정책 12문장 기준(2026-11-27 16:00–16:20 KST)

코드·테스트·드라이런만 했습니다. 서버와 IAM은 바꾸지 않았습니다. 테스트는 614개 통과, 2개 건너뜀입니다.

- 기존 모드에는 HALT를 푸는 경로가 없습니다. `deactivate`는 활성화 기록만 지우고, `activate`는 HALT가 있으면 조건에서 거부합니다.
- 새 모드 `clear-halt`: HALT 사유가 `PERMISSION_ERROR`일 때만, 재시도가 쉬는 중이고 진행 중 Job이 0건일 때만 해제합니다. 승인·대상·활성화 기록, 타이머, 대기 요청을 그대로 둡니다.
- 계획의 정책을 12문장으로 바꿨습니다(PLAN·APPLY를 조건 하나씩의 두 문장으로). 정책은 사용자가 콘솔에서 직접 교체합니다.
- 등록된 정책과의 비교는 문장 단위·순서 무관으로 하고, 다른 문장은 식별자를 가려서 보여줍니다.
- `clear-halt` 해시(run 45957597062): `ac602f8a5431671f573847be357cc22ec95db82912996259297f4d4cd2802c77`. 실행하지 않았습니다.
- 정책이 교체되기 전에는 `verify`·`update`·`activate`·`approve` 계획이 "Policy 내용이 계획과 다릅니다"로 멈춥니다.

### 정책 교체·HALT 해제와 그 뒤 관찰(2026-11-27 17:04–18:10 KST)

- 콘솔 수동 교체 뒤 조회에서 등록된 Stack OCID가 한 글자 짧은 것(89자/90자)을 확인했습니다. 조회 도구에 글자 단위 비교를 추가해 찾았습니다.
- `fix-policy`(run 45963267254, 해시 `0d5ed654…`, 17:08): **완료**. 정책 `oci-retry-micro`의 Job 문장 2개를 계획 문장으로 교체, 12문장이 계획과 글자 단위로 같음. 독립 조회(run 45963496629)에서도 "계획과 같음". 이 모드는 1회용이며 다시 쓰려면 새 승인이 필요합니다.
- `clear-halt`(run 45965115620, 해시 `ebf854fb…`, 17:22–17:25): **완료**. 17:24:26 `PERMISSION_ERROR` 해제, `ACTIVE`·타이머 enabled/active 유지, 승인·활성화·대상 기록 변경 없음, 대기 요청 PLAN(Job ID 없음, 14:01 생성) 그대로, 키 정리 5개 항목 확인.
- 18:00 예약 실행 뒤 조사(18:10, run 45971328571): Micro가 제출한 Job **0건**, Stack Job 4건 그대로, 진행 중 0건, A1 없음, 비용 0.00 SGD.
  - 17:40 실행에서 대기 요청이 풀리고 18:00 실행에서 Plan을 제출할 것으로 예상했으나 OCI에 Job이 없습니다. 서버 안의 결과는 **미확인**입니다.

### 두 번째 PERMISSION_ERROR 진단(2026-11-27 18:21–18:25 KST, run 45973073342)

사용자 확인: 18:00 실행 직후 Telegram으로 `PERMISSION_ERROR … HALT` 알림을 다시 수신.

- `diagnose`(해시 `08915b39…`): **완료**, 21/21항목, 키 정리 5개 항목 확인, 서버 코드가 저장소와 같음.
- 17:41 실행: `result=JOB_IN_PROGRESS pending=-`(14:01의 대기 기록이 30분 규칙으로 풀림).
- 18:01 실행: `submit_error stage=send operation=PLAN type=ServiceError status=404 code=NotAuthorizedOrNotFound at=base_client.py:1443` → `result=PERMISSION_ERROR`. 14:01과 같은 호출, 같은 상태 코드입니다.
- 18:20 실행: `STOPPED`. 현재 HALT `PERMISSION_ERROR`(18:01:21), 대기 기록 PLAN(Job ID 없음), 누적 실행 33회, Apply 시도 0회, OCI에 Micro 제출 Job 0건.
- 정책은 17:08부터 계획(12문장, 중첩 없음, OCID 일치)과 같았으므로 **중첩 조건과 OCID 오타는 원인이 아닙니다.**
- 문서 확인: CreateJob에는 `ORM_JOB_MANAGE`와 `ORM_STACK_USE`가 필요. 두 변수는 `orm-jobs`용으로만 문서화돼 있고, 어느 API에서 채워지는지는 문서에 없습니다. 공식 예시는 `target.job.operation`만 `any { }`로 쓴 형태 하나뿐입니다. 정책 변경은 "typically within 10 seconds"에 반영됩니다. Instance Principal의 Job 생성 가능 여부는 문서에 없습니다.
- IAM, HALT, 코드는 바꾸지 않았습니다.

### (나)안 준비: Job 권한 문장을 조건 하나로(2026-11-27 18:36–18:46 KST, 실행 없음)

- 읽기 전용 확인(run 45975030746): 테넌시의 Resource Manager Stack은 `ai-media-group` 1개, 대상 외 0개.
- 계획 정책을 12문장에서 11문장으로 바꿨습니다. Stack 조건이 든 Job 문장 2개를 빼고
  `manage orm-jobs in tenancy where any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}` 1개를 넣습니다.
- Stack 한정은 프로그램이 맡습니다. `tests/test_submit_request.py`의 `OnlyPlanAndApplyOnTheConfiguredStackTests`가
  PLAN·APPLY 외 Job(DESTROY 등)과 다른 Stack 대상 요청이 전송 전에 멈추는 것을 고정합니다.
- 테스트 633 통과, 2 건너뜀.
- Dry-run(읽기만): fix-policy `69ea1921…fd712b`(run 45976083716, 문장 12개 → 11개, 그대로 두는 10문장 일치),
  clear-halt `9bc37b2c…79e514`(run 45976340048). 둘 다 승인 대기이며 실행하지 않았습니다.
- 정책이 교체되기 전에는 등록 정책(12문장)이 계획(11문장)과 달라 verify·update·activate·approve 계획은 정책 불일치로 멈춥니다.

### (나)안 실행과 관찰(2026-11-27 19:00–20:05 KST)

- 사전 확인(19:00–19:03): 진행 중 Job 0, A1 없음, Stack 1개, 비용 0.00, 미납 0.
- fix-policy `69ea1921…`(run 45978846673): 19:04:13 교체, 12문장 → 11문장. 독립 조회(run 45979029398)에서 "문장 11개 · 계획과 같음".
- clear-halt `9bc37b2c…`(run 45979397684): 직전 Dry-run 해시 일치, 19:13:42 해제. ACTIVE·타이머 유지, 대기 요청·기록 보존, 키 회수 5항목 확인.
- 19:20 실행: Job 없음(대기 요청이 풀리는 실행으로 추정, 서버 로그 미확인).
- 19:40 실행: Micro가 만든 첫 Job. PLAN 19:40:27 SUCCEEDED, APPLY 19:41:14 FAILED. CreateJob 404는 해소.
- 20:00 실행: 새 Job 없음. Apply 실패 사유와 서버 상태(HALT 여부)는 미확인. 진단 Dry-run 해시 `25301dc1…f3b553`(run 45984704942) 승인 대기.
- 비용 0.00 SGD, A1 없음(20:04 조사).

### 첫 Apply 실패 진단과 관찰(2026-11-27 21:01–21:45 KST, run 45995458331)

- diagnose `25301dc1…`: 21/21항목, 키 회수 5항목 확인. 서버 코드는 저장소와 같음.
- 19:40 실행: `CAPACITY_UNAVAILABLE`(Apply 로그에 Out of host capacity), 97초, Apply 시도 1회째.
- 20:00 실행: Plan 제출이 HTTP 429 TooManyRequests. 제출 여부 불확실로 대기 요청 유지 → 20:20 대기 → 20:40 대기 요청 해제 → 21:00 재시도.
- 21:00 실행: `CAPACITY_UNAVAILABLE`, Apply 시도 2회째.
- 21:06 상태: ACTIVE, HALT 없음, 대기 요청 없음, 누적 실행 39회, Apply 시도 2회.
- 21:20·21:40 실행: 새 Job 없음(21:43 조사, 사유는 서버 로그 미확인).
- 24시간 비용 재검증(21:17, run 45997275792): 0.00 SGD, 청구서 0건, 미납 0, A1 0.
- probe 보완(실패한 Job의 분류와 가린 오류 첫 줄) 준비 완료, 실행 대기. 관찰 동안은 이전 probe로 돌렸고 이후 같은 내용으로 복원.

### probe 보완 실행, 두 번째 진단, 개선 묶음 준비(2026-11-27 22:01–22:15 KST)

- probe 보완(run 46003591251): Apply 실패 원문 첫 줄은 두 건 모두 `500-InternalError, Out of host capacity.`
- diagnose `6d018285…`(run 46003922796): 21:20 실행은 Plan 제출 429, 21:40 대기, 22:00 대기 요청 해제. ACTIVE, HALT 없음, 대기 요청 없음, 실행 42회, Apply 시도 2회. 키 회수 5항목 확인.
- 429는 두 번 모두 "Apply가 실패한 실행의 다음 실행"에서 Plan 제출(CreateJob)에만 났습니다(2/2). 조회 호출에서는 나지 않았습니다. Retry-After 값은 로그에 남기지 않아 미확인.
- 개선 묶음(서버 미반영): (가) 429로 거절된 Plan 요청을 이후 실행이 같은 이름·토큰으로 다시 보냄, 연속 시 30·50·110분 쉼, 3회째 알림. (나) `plan_validated`/`apply_submitted` 로그. (다) 생존 알림에 이틀치 요약. (라) check의 Stack 수 경고.
- 테스트 652 통과, 2 건너뜀. update Dry-run 해시 `c9e6334d…8a84c3`(run 46005180816, 릴리스 014a3af815af). 승인 대기.

### 개선 묶음 확정과 반영 준비(2026-11-27 22:20–22:35 KST, 실행 없음)

- (가) 설계 승인. 묶음에 추가: 제출 오류 로그에 OCI 요청 번호와 대기 시간 헤더, 하루 요약에 연속 429 최대 횟수.
- 테스트 655 통과, 2 건너뜀. 새 릴리스 `5ed25d9c6e1e`.
- Dry-run: deactivate `e8eab85d…a1a0c0`(run 46007865251), update `69a831a9…7eaa77`(run 46008063160). 둘 다 "진행 가능", 승인 대기.
- 반영은 끄고 진행: deactivate → update → 점검·코드 지문 확인 → activate Dry-run 해시 보고 후 대기.
- 켠 채 update의 남은 경로: 설치가 끝난 뒤 점검·복구 전에 연결이 끊기면 점검 전 릴리스가 다음 예약 실행에 쓰임(`test_lost_connection_after_installation_is_reported_as_unconfirmed`가 "보고됨"만 고정).
- 22:20 실행: Micro의 세 번째 시도, Apply 22:21:02 CAPACITY_UNAVAILABLE(update Dry-run 출력).

### 개선 묶음 반영: 끄고 갱신(2026-11-27 23:25 – 2026-11-28 00:25 KST)

- 사전 확인: 두 해시 일치(23:26·23:27 Dry-run), 비용 0.00, 미납 0, A1 0. 23:43 조사에서 23:40 실행의 새 Job이 없어 대기 요청을 배제하지 못해 시작하지 않음. 00:03 조사에서 00:00 실행이 Plan → Apply(용량 부족 00:02:24)로 끝난 것을 확인하고 시작.
- deactivate `e8eab85d…`(run 46021724940): 00:09:29 DISABLED, 타이머 disabled/inactive, 대기 요청 없음, 누적 48회·Apply 5회, 진행 중 Job 0건, 키 회수 5항목 확인.
- update `69a831a9…`(run 46022892930): 릴리스 1e420dd4c849 → 5ed25d9c6e1e, 가상환경 66a61cbd6983 → 372d3093bbd2. check·security·status PASS, 서버 코드 저장소와 같음, 승인·활성화·대상 기록 변경 없음, Stack 수 1개, 키 회수 5항목 확인.
- activate Dry-run `9e00c1b5…b275af`(run 46024443884): 진행 가능. 실행하지 않음, 승인 대기. 서버는 DISABLED.
- 22:20 이후 Micro의 시도: 22:20, 22:40, 00:00(모두 Apply 용량 부족). 23:00–23:40에는 Job 없음(사유는 갱신 전 로그로 미확인).

### 새 릴리스 활성화와 첫 실행(2026-11-28 01:37–02:05 KST)

- 사전 확인(01:37–01:40): 해시 일치, 비용 0.00, 미납 0, 진행 중 Job 0건, A1 0, Stack 1개, 정책 11문장 "계획과 같음".
- activate `9e00c1b5…`(run 46035955396): 조건 15개 충족, 01:49:21 ACTIVE 확정. 타이머 enabled/active, 릴리스 5ed25d9c6e1e·가상환경 372d3093bbd2, 누적 48회·Apply 5회, HALT·대기 요청 없음, 키 회수 5항목 확인.
- 02:00 실행(새 릴리스 첫 실행): PLAN 02:01:15 SUCCEEDED, APPLY 02:02:02 FAILED(`500-InternalError, Out of host capacity.`). Plan 1건·Apply 1건, 진행 중 0건, A1 없음, 비용 0.00.
- diagnose Dry-run `2169ff25…a577eb`(run 46037142205): 승인 대기. 첫 429 뒤 1회 실행 예정.
- 02:20 실행: PLAN 02:20:15 SUCCEEDED, 02:25 조사 시점까지 APPLY 없음(run 46041559468). 사유 미확인, 진단 승인 요청.

### Apply 429 진단과 수정 준비(2026-11-28 02:36–02:55 KST, 서버 미반영)

- diagnose `2169ff25…`(run 46043882554): 02:00 실행 `plan_validated creates=1` → `apply_submitted plan_id_match=yes` → CAPACITY_UNAVAILABLE. 02:20 실행 `plan_validated creates=1` 뒤 `submit_error stage=send operation=APPLY status=429 code=TooManyRequests … wait_headers=none`, 대기 요청 APPLY. 02:40 실행 JOB_IN_PROGRESS(대기). 키 회수 5항목 확인.
- 현재(02:44): ACTIVE, HALT 없음, 대기 요청 APPLY(02:20:47 생성, Job ID 없음), 실행 51회, Apply 시도 7회. OCI에 그 이름의 Job 없음, 진행 중 0건, A1 없음, 비용 0.00.
- 현재 릴리스의 규칙으로는 이 대기 요청이 2026-11-29 02:20:47 KST까지 유지되고 그 뒤 UNKNOWN_ERROR로 HALT.
- 수정 준비: 429로 거절된 Apply를 조건(인스턴스 0, 진행 중 0, 그 Plan이 이 프로그램의 성공한 Plan이고 Stack의 최신 Job이며 2시간 이내)에서만 같은 이름·토큰으로 재전송, 아니면 해제. 테스트 665 통과, 2 건너뜀. 릴리스 `b9bd10277d24`.
- Dry-run: deactivate `32799f39…109b66`(run 46045116153), update `4bdc4203…4b1746`(run 46045285437). 승인 대기. 지금 걸린 대기 요청은 표시가 없어 새 릴리스로도 풀리지 않음(처리 방법은 선택지로 보고).

### (2)안 준비: 1회용 대기 요청 해제와 묶음 추가(2026-11-28 03:00–03:31 KST, 서버 미반영)

- 결정: 걸린 Apply 대기 요청은 1회용 해제 모드로 풂. 대기 요청이 남은 채 deactivate → update 진행 허용(이번 1회). 60분 해제 규칙은 넣지 않음.
- 추가: `release-pending` 모드와 서버 명령, 조용한 멈춤 알림(STALLED, 3시간), 대기 요청의 오류 종류 기록(Plan·Apply).
- 테스트 686 통과, 2 건너뜀. 새 릴리스 `1049fee6c0e9`. 이번 갱신은 릴리스 밖 파일(`oci-retryctl`)도 바뀜.
- Dry-run(모두 "진행 가능", 실행 안 함): deactivate `9fe82ffd…62e7c4`(run 46049443041), update `31163de0…0ee84f`(run 46049613693), release-pending `e6ef6a8e…7704de`(run 46049779257). activate는 update 뒤에 받음.
- 순서: deactivate → update → release-pending → 대기 요청 없음 확인 → activate 해시 보고 후 대기.

### 끄고 갱신하고 대기 요청 해제(2026-11-28 13:12–13:52 KST)

- 사전 확인(13:12–13:18): 세 해시 일치, 비용 0.00, 미납 0, 진행 중 Job 0건, A1 0, Stack 1개, 정책 11문장 "계획과 같음", 02:20 이후 새 Job 없음.
- deactivate `9fe82ffd…`(run 46107283455): 13:24:43 DISABLED, 타이머 disabled/inactive, HALT 없음, 대기 요청 APPLY 보존, 누적 83회·Apply 7회, 키 회수 5항목 확인.
- update `31163de0…`(run 46107780575): 릴리스 5ed25d9c6e1e → 1049fee6c0e9, 가상환경 372d3093bbd2 → 9a1ecb91af54, check·security·status PASS, 서버 코드(oci-retryctl 포함) 저장소와 같음, 기록 변경 없음, 키 회수 5항목 확인.
- release-pending `e6ef6a8e…`(run 46108794917): 직전 Dry-run 해시 일치. OCI에 그 이름의 Job 0건·진행 중 0건·A1 0개 확인 뒤 13:45:10 APPLY 대기 요청(02:20:47 생성, Plan …aafiha, 오류 기록 없음) 해제. 해제 후 DISABLED, HALT 없음, 대기 요청 없음, 기록·누적 횟수 변경 없음, 키 회수 5항목 확인.
- activate Dry-run `f2a6a338…c32a1d`(run 46109410487): 진행 가능. 실행하지 않음, 승인 대기. 서버는 DISABLED.

### 새 릴리스 1049fee6c0e9 활성화와 예약 실행 4회 관찰(2026-11-28 14:01–15:25 KST)

- 사전 확인(14:01–14:04): 해시 일치, 비용 0.00, 미납 0, 진행 중 Job 0건, A1 0, Stack 1개, 정책 11문장 "계획과 같음".
- activate `f2a6a338…`(run 46110457852): 조건 16개 충족, 14:13:51 ACTIVE 확정. 타이머 enabled/active, 누적 83회·Apply 7회, HALT·대기 요청 없음, 키 회수 5항목 확인.
- 14:20 실행: PLAN 14:20:26 SUCCEEDED → APPLY 14:21:29 FAILED(Out of host capacity).
- 14:40 실행: PLAN 14:41:05 SUCCEEDED → APPLY 14:41:52 FAILED(Out of host capacity).
- 15:00 실행: 새 Job 없음(15:04 조사). 429 추정, 서버 로그 미확인.
- 15:20 실행: PLAN 15:20:15 SUCCEEDED → APPLY 15:20:47 FAILED(Out of host capacity). Job 없는 실행 다음 실행에서 재개됨.
- 네 번 모두 진행 중 Job 0건, A1 없음, 비용 0.00, 실행당 Plan 1·Apply 1 이하.
- diagnose Dry-run `b21fe27c…0db226`(run 46111300788): 승인 대기.

### 재전송 동작 진단(2026-11-28 15:28–16:06 KST, run 46118025939)

- diagnose `b21fe27c…`: 21/21항목, 키 회수 5항목 확인.
- 14:20·14:40 실행: `plan_validated creates=1` → `apply_submitted plan_id_match=yes` → CAPACITY_UNAVAILABLE.
- 15:00 실행: `submit_error stage=send operation=PLAN status=429 code=TooManyRequests … wait_headers=none` → SUBMIT_THROTTLED, 대기 요청 PLAN.
- 15:20 실행: Plan 성공 → Apply 제출 → CAPACITY_UNAVAILABLE(대기 요청 없음으로 끝남).
- 15:40 실행: Plan 검증 통과 뒤 `operation=APPLY status=429 … wait_headers=none` → SUBMIT_THROTTLED. 대기 요청 APPLY에 `error=429`, `throttled=1`, 이름 `oci-micro-5eae08f8-…` 기록.
- 16:00 실행(16:05 조사): APPLY 16:00:16 FAILED(Out of host capacity) → PLAN 16:00:47 SUCCEEDED. 새 Plan 없이 Apply가 먼저 생겼으므로 재전송 경로. Job 이름 일치는 미확인.
- 15:45 상태: ACTIVE, HALT 없음, 실행 88회, Apply 시도 11회, `last_plan_at`이 15:40 실행 시각으로 갱신됨. 같은 이름의 중복 Job 없음. 비용 0.00, A1 없음.

### 상태 일련번호 관찰과 429 간격 진단(2026-11-28 18:50–20:35 KST, 코드·서버 변경 없음)

- probe에 Stack 상태 파일의 일련번호와 계보 끝 6자 표시를 추가(조회 도구만, 서버 릴리스 1049fee6c0e9 그대로). 테스트 691 통과.
- 관찰 5회(18:52, 19:05, 19:25, 19:45, 20:25): 모두 일련번호 6 · 계보 …6667b5. 그 사이 Apply 실패 2건(19:21:17, 20:22:06)과 Plan 성공 1건(20:21:19). 판정: (가) Plan 재사용 진행 가능, 실전 최종 확인 필요.
- diagnose `d3c12407…`(run 46139994779): 15:45 이후 실행 기록 확인. 429는 16:21 Apply, 16:41 Plan, 17:40 Plan, 18:20 Plan, 18:42 Apply, 19:22 Plan. COOLDOWN으로 건너뛴 실행은 17:00, 19:00, 19:40, 20:00.
- 18:01 → 19:21 간격 80분의 원인 확인: 18:20 Plan 429(1회째), 18:40 Plan 재전송 성공 뒤 Apply 429(2회째, 30분 쉼), 19:00 COOLDOWN, 19:20 Apply 재전송 성공 뒤 Plan 429(3회째, 50분 쉼, Telegram 알림).
- 재전송이 통과한 실행도 429로 끝나면 연속 횟수에 더해짐(설계와 다른 것은 아니나 의도보다 엄격). 수정은 다음 변경 묶음 후보.
- 20:30 상태: ACTIVE, HALT 없음, 대기 요청 없음, 실행 98회, Apply 시도 19회, 연속 횟수 0. 하루 요약: 실행 50, Plan 제출 16, Apply 제출 14, 용량 부족 8, 429 9(연속 최대 3). 키 회수 5항목 확인. 비용 0.00, A1 없음.

### 변경 묶음 준비: Plan 재사용 외(2026-11-28 20:35–20:50 KST, 서버 미반영)

- Plan 재사용(60분, Apply 최대 3회, 매번 재검증, `OCI_RETRY_PLAN_REUSE=0`으로 끔, 재사용 실패 시 HALT 없이 새 Plan, 2회 연속 실패 시 스스로 끔).
- 연속 429 계산: 그 실행에서 Job이 하나라도 접수되면 1로 되돌림. 11-28 15:40–20:20 기록 재현 시 건너뛴 실행 4회 → 0회(건너뛰었던 실행이 모두 접수된다는 가정).
- 재전송 로그(`resend operation=… name=… found_in_list=… action=…`), 멈춤 알림 기준(Job ID 없는 Apply 대기 요청이 있으면 1시간)과 시험 전송(`stall-test`), 하루 요약 보강(건너뜀, 재사용·실패, 시간대별 Apply).
- 테스트 756 통과, 2 건너뜀. 새 릴리스 `fd1b74fe50b6`. 릴리스 밖 파일 `oci-retryctl`, `env.example`도 바뀜.
- Dry-run(실행 안 함, 둘 다 "진행 가능"): deactivate `5af05237…50d2f5`(run 46141290040), update `6d1ed1d5…09c62a`(run 46141396244). activate는 update 뒤에 받음.
- 20:40 실행: Apply 20:41:02 CAPACITY_UNAVAILABLE(update Dry-run 출력).

### 접수 단계 거절 보완(2026-11-28 21:00–21:10 KST, 서버 미반영)

- 독립 검토에서 찾은 빈틈: 다시 쓴 Plan의 Apply를 OCI가 400·409로 바로 거절하면 "접수 불확실" 대기 요청으로 남아, 새 Plan 없이 24시간 뒤 HALT하게 되어 있었음.
- 보완: 그 경우 Job 목록에 같은 이름이 없음을 확인한 뒤 `REUSE_FAILED`로 처리(Plan·대기 요청 버림, journal `apply_rejected`, Telegram 1회, 2회 연속이면 재사용 끔). 목록에 이름이 있으면 기존처럼 대기 요청 유지. 새 Plan의 Apply, 401·403·404, 429, 5xx, 시간 초과는 기존 그대로.
- 404는 HALT 유지: OCI의 `NotAuthorizedOrNotFound`는 권한 없음과 대상 없음을 같은 답으로 돌려주고, 11-27 IAM 조건 문제도 404로 나타났으므로 안전하게 구분할 수 없음.
- 테스트 760 통과, 3 건너뜀(환경). 새 릴리스 `04a2c1198ae2`.
- 이전 해시 `5af05237…`, `6d1ed1d5…`는 무효. 새 Dry-run(실행 안 함, 둘 다 "진행 가능"): deactivate `861a3425…b8285e`(run 46142922552), update `51c3326b…6989c0`(run 46143042027). activate는 update 뒤에 받음.

### 끄기·갱신 반영(2026-11-29 15:09–15:28 KST)

- 승인: 사용자가 09:06 하루 요약 확인 뒤 deactivate `861a3425…`·update `51c3326b…` 승인.
- deactivate(run 46232178517): 15:14:37 DISABLED(이전 ACTIVE), 진행 중이던 실행 없음, 진행 중 Job 0건, 키 회수 5항목 확인. 대기 요청 APPLY(05:22 UTC, 429, Job ID 없음) 보존. 누적 137회·Apply 54회.
- update(run 46232920419): 릴리스 04a2c1198ae2, check·security·status PASS, 기록·타이머 변경 없음, 서버 코드 저장소와 같음, 비용 0.00 SGD, A1 0시간, 키 회수 확인.
- activate Dry-run(run 46233549791, 실행 안 함): `9302913462f822411153f62de42751d6320f77180e79ac31b795c7259328bb4b` 진행 가능.
- 11-29 요약(15:14까지): 실행 32 · Plan 제출 27 · Apply 제출 29 · 용량 부족 12 · 429 20(연속 최대 3).
- activate `93029134…`(run 46240344171, 16:57 KST 승인): 17:03 중단 · 활성화 조건 "HALT·대기 요청 없음" 미충족(14:22 KST 429로 남은 Job ID 없는 APPLY 대기 요청). 활성화하지 않음, 상태 DISABLED 그대로. 그 밖의 조건 모두 충족. 재실행하지 않음.
- release-pending Dry-run(run 46240912172, 실행 안 함): `de5a2bdc26c1fe99460fc0bba5af226dbcf08184d71c53e07c8eb6922b9c54b1` 진행 가능. 해제 뒤 같은 activate 해시로 다시 실행하면 이어서 진행.
- release-pending `de5a2bdc…`(run 46269846629, 22:57 KST): OCI에 그 이름 Job 0건·진행 중 0건·A1 0개 확인 뒤 APPLY 대기 요청 1건 해제. 그 밖의 기록 변경 없음.
- activate `93029134…`(run 46270501406): 23:04:56 ACTIVE. 비용 0.00 SGD, A1 0시간, 키 회수 확인.
- diagnose `578f9243…`(run 46274622313, 23:46–23:49 KST, 읽기 전용):
  - 23:21 실행: 새 Plan `…frig3q` → Apply → 용량 부족(CAPACITY_UNAVAILABLE). 같은 실행에서 Plan을 다시 만들지 않음(재사용 대기, uses=1).
  - 23:41 실행: `plan_reuse use=2/3 age_min=20 plan=…frig3q` → 재검증 통과 → Apply 요청이 429(wait_headers=none)로 거절. OCI가 받지 않아 재적용 성공·실패 판정은 아직 없음. 대기 요청 APPLY(throttled=1, 같은 Plan), 연속 횟수 1(쉬는 시간 없음). 다음 실행(00:00 KST)이 같은 Plan으로 다시 보냄.
  - HALT 없음, apply_rejected·reuse_failed 없음, 진행 중 Job 0건. 서버 코드 저장소와 같음.
- 11-30 00:01 KST: 재사용 Plan의 Apply가 접수 단계에서 HTTP 400 InvalidParameter(REUSE_FAILED, 보완 처리대로 새 Plan으로 복귀). OCI는 같은 Plan의 두 번째 Apply를 받지 않는 것으로 판단.

### 30분 간격 묶음 준비(2026-11-30 18:15–18:21 KST, 서버 미반영)

- 타이머 :00/:30 UTC, 429 대기(rate 30·60·120·180분, 제출 429 0·45·75·165분), 실행 누락 경고 100분, 켜기·갱신 경계 보호 30분 주기, 429로 다시 보내는 Apply 요청은 1시간 멈춤 기준에서 제외, Plan 재사용 기본 꺼짐(`OCI_RETRY_PLAN_REUSE=1`일 때만).
- 테스트 761 통과, 3 건너뜀. 새 릴리스 `a6c7a940dea0`. 릴리스 밖 파일 `oci-retry.timer`, `oci-retryctl`, `env.example`도 바뀜(install.sh가 unit 복사 후 daemon-reload).
- Dry-run(실행 안 함, 둘 다 "진행 가능"): deactivate `75371250…71f5f40`(run 46389207503), update `d4d1b498…ecf9bcf76`(run 46389450657). activate는 update 뒤에 받음.
- 반영 직전 기준선(20분 간격, 11-30 00:00–19:04 KST): 실행 50 · Plan 제출 39 · Apply 제출 42 · 용량 부족 15 · 429 33(연속 최대 5) · 건너뜀 8 · Plan 재사용 0(실패 2). 재사용은 11-30 01:00 KST에 2회 연속 실패로 스스로 꺼짐.
- deactivate `75371250…`(run 46396297511): 19:04:21 KST DISABLED, 진행 중이던 실행 없음, 진행 중 Job 0건, 대기 요청 없음.
- update `d4d1b498…`(run 46397222808): 19:18 KST 릴리스 a6c7a940dea0, check·security·status PASS, 기록·타이머 변경 없음, 대기 요청 없음, 비용 0.00 SGD.
- activate Dry-run(run 46399027015, 실행 안 함): `dc0ba727ccae6f8f7af6eaf0fb144bff185b1ce42f7beb37f235db694a7fc2da` 진행 가능, 타이머 :00/:30 UTC.
- activate `dc0ba727…`(run 46402873064, 19:44 KST 승인): 19:53:43 KST ACTIVE. 타이머 다음 실행 11:00:57 UTC(20:00 KST), :00/:30 스케줄 확인. 비용 0.00 SGD.

### Telegram 등록 안내(배포와 분리)

배포는 Telegram을 비운 채로 진행합니다. **자동 재시도를 켜기 전**에 다음 순서로 등록하고, 송수신을 확인합니다.

1. Telegram 앱에서 `@BotFather`에게 `/newbot`을 보내고 안내대로 이름을 정합니다. `123456789:AA…` 형식의 **토큰**을 받습니다.
2. 만든 봇과의 대화창을 열어 아무 메시지나 보냅니다(봇은 먼저 말을 건 사용자에게만 보낼 수 있습니다).
3. 모바일 Chrome에서 `https://api.telegram.org/bot<토큰>/getUpdates`를 열어 `"chat":{"id":` 뒤의 숫자(**Chat ID**)를 확인합니다. 주소에 토큰이 들어가므로 이 화면이나 주소를 공유하지 마세요.
4. 저장소 **Settings → Secrets and variables → Actions → Secrets → New repository secret**에서 `TELEGRAM_BOT_TOKEN`과 `TELEGRAM_CHAT_ID`를 만듭니다. 채팅에는 붙여 넣지 마세요.
5. 등록을 알려주시면 별도 승인을 받아 Micro에 반영합니다(일회용 키·복구 메타데이터 경로 재사용). 이어서 `oci-retryctl heartbeat`로 시험 메시지를 보내고, 받았는지 확인받은 뒤에만 재시도 활성화를 제안합니다.

## 실행 계획(승인 대기)

### 단계 A. 배포 도구 구현과 드라이런(쓰기 없음)

- `scripts/oci_deploy.py`와 `.github/workflows/oci-deploy.yml`을 구현하고 Mock 테스트를 작성합니다.
- 드라이런은 조사 가드와 같은 읽기 전용 모드로 다음을 확인하고, 실제로 보낼 요청 본문을 그대로 출력합니다(OCID는 마스킹).
  - 사전 검증 재실행: 판정 12개
  - Terraform 상태에서 Stack 소속 Subnet·VCN·IGW·Route Table ID 확정(인스턴스 없음 확인)
  - `OCI_TARGET` 초안 생성: 주소, 표시 이름, 구획, AD, Subnet, 이미지, 구성 해시, `main.tf`의 SSH 공개 키 해시
  - 03:14 APPLY 실패 로그의 오류 분류(용량 부족인지)
  - Telegram Secret 존재 여부(예/아니오)
- Actions 사용량은 약 1분입니다.

### 단계 B. 실제 배포(드라이런 결과를 승인한 뒤 1회)

구현 상태:

- **구현·테스트 완료**(배선 안 함):
  - 생성 요청 재사용 검사, 생성 후 사양 검증(부트 50 GB·VPU 10·Subnet·공인 IP)
  - 복구 키 메타데이터 갱신, Dynamic Group·Policy 생성·재사용
  - 승인 해시에 묶인 쓰기 허용 목록. 실제 SDK 요청으로 생성·변경·삭제가 차단되는지 테스트함
- **남은 구현**(단계 B 승인 후, 실행 전에 별도 커밋과 테스트):
  - SSH 설치 순서 처리: 일회용 키, cloud-init 완료 대기, 복사, `install.sh`, 설정 기록, 키 제거
  - 11월 승인 기록: 배포 직전 사용량 재확인 후 `approve 2026-11 <실측> --reviewed`
  - Workflow의 apply Job: `OCI_DEPLOY_STEP=B`와 승인 해시 필요
- 현재 `scripts/oci_deploy.py`는 `dry-run` 외 모드를 거부합니다. Workflow에도 apply Job이 없습니다.

| 순서 | 요청 | 내용 | 비용 |
| --- | --- | --- | --- |
| 1 | 사전 검증 | 드라이런과 같은 판정을 다시 실행. 하나라도 다르면 중단 | 0 |
| 2 | `launch_instance` 1회 | 아래 [생성할 인스턴스](#생성할-인스턴스) 참고 | Always Free |
| 3 | 대기 | RUNNING 확인, 부트 볼륨 50 GB·Shape 재확인. 다르면 중단하고 보고(삭제하지 않음) | 0 |
| 4 | SSH 설치 | 일회용 키로 접속, cloud-init 완료 대기, 코드 복사, `install.sh`, 설정 기록, 일회용 키 제거 | 0 |
| 5 | `create_dynamic_resource_group` 1회 | `oci-retry-micro`, `ALL {instance.id = '<새 Micro OCID>'}` | 0 |
| 6 | `create_policy` 1회 | 아래 [Policy](#policy-최종안-구획이-루트-하나뿐이라-tenancy-범위) 문장 | 0 |
| 7 | 읽기 전용 검증 | 정책 반영 대기 후 SSH로 `oci-retryctl check`, `security`, `status` | 0 |

- 실행하지 않는 것: 재시도 타이머 활성화, Apply, 기존 리소스 변경·삭제, 실패 시 자동 삭제.
- 같은 이름의 리소스가 있으면 새로 만들지 않고 이어서 진행합니다.
- 예상 시간: 15–25분(1/8 OCPU에서 apt 업그레이드와 pip 설치가 느림). Workflow 제한 시간은 40분입니다.
- GitHub Actions는 1회성으로 약 20분 이내입니다.

### 생성할 인스턴스

| 항목 | 값 |
| --- | --- |
| 이름·태그 | `oci-retry-micro`, freeform tag `managed-by=oci-auto-retry` |
| 위치 | ap-osaka-1 AD-1, 루트 구획 |
| Shape | `VM.Standard.E2.1.Micro`(Always Free) |
| 이미지 | `Canonical-Ubuntu-24.04-Minimal-2026.11.05-0`(드라이런 시점 최신으로 고정) |
| 네트워크 | Stack 소속 `ai-media-subnet`, 임시 공인 IPv4(예약 IP 아님) |
| 부트 볼륨 | 50 GB, VPU 10(기본 성능, 무료 범위) |
| 메타데이터 | 레거시 IMDS 끔, cloud-init(`deploy/cloud-init.yaml`), SSH 키는 일회용 키와 선택 시 모바일 공개 키 |
| 보안 | 키 인증만, root 로그인 금지(cloud-init). SSH 22번은 기존 Security List대로 전체 공개 |

### Policy 최종안(구획이 루트 하나뿐이라 tenancy 범위)

```text
Allow dynamic-group oci-retry-micro to inspect tenancies in tenancy
Allow dynamic-group oci-retry-micro to inspect compartments in tenancy
Allow dynamic-group oci-retry-micro to read instance-family in tenancy
Allow dynamic-group oci-retry-micro to read volume-family in tenancy
Allow dynamic-group oci-retry-micro to read virtual-network-family in tenancy
Allow dynamic-group oci-retry-micro to read orm-jobs in tenancy
Allow dynamic-group oci-retry-micro to use orm-stacks in tenancy
Allow dynamic-group oci-retry-micro to manage orm-jobs in tenancy where any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}
Allow dynamic-group oci-retry-micro to manage instances in tenancy where any {request.permission = 'INSTANCE_CREATE', request.permission = 'INSTANCE_READ', request.permission = 'INSTANCE_INSPECT'}
Allow dynamic-group oci-retry-micro to use subnets in tenancy
Allow dynamic-group oci-retry-micro to use vnics in tenancy
```

- 모든 권한이 루트 구획 전체에 걸립니다. 대신 Job 생성은 대상 Stack의 PLAN·APPLY로, 인스턴스는 생성·조회로만 제한하고 삭제·변경 권한은 없습니다.
- `read orm-jobs`와 `use orm-stacks`는 같은 구획의 다른 Stack 상태도 읽을 수 있게 합니다. 범위를 줄이려면 별도 구획이 필요하지만, 기존 리소스를 옮기는 작업이라 이번 범위에서는 하지 않습니다.
- 인스턴스 생성에 부트 볼륨 관련 권한이 더 필요할 수 있습니다. 부족하면 첫 Plan·Apply가 `PERMISSION_ERROR`로 멈추며 리소스는 생기지 않습니다. 그때 문장을 추가로 승인받습니다.

### 승인 시 결정할 것

1. 단계 A(배포 도구 구현과 드라이런) 진행 여부
2. 모바일 SSH 공개 키 추가 여부(추가하려면 공개 키를 채팅에 붙여 넣으면 됨, 개인 키 금지)
3. 월별 OCI 무료 사용량 승인: 조사 결과(A1 사용 0, 비용 0) 기준 `2026-11 0 0`, `2026-12 0 0`

## 개인 키 재등록

채팅에는 개인 키를 붙여 넣지 마세요. GitHub Secret은 등록 후 다시 볼 수 없고 Claude도 읽을 수 없습니다.

1. **원래 키 파일이 있는 경우**(API 키를 만들 때 내려받은 `.pem`):
   1. 휴대폰의 텍스트 편집기에서 파일을 엽니다.
   2. `-----BEGIN PRIVATE KEY-----`부터 `-----END PRIVATE KEY-----`까지 **전부**(앞뒤 줄 포함, 줄바꿈 그대로) 복사합니다. `RSA PRIVATE KEY` 형식이어도 됩니다.
   3. 모바일 Chrome의 **데스크톱 사이트**에서 저장소 **Settings → Secrets and variables → Actions → Secrets → `OCI_PRIVATE_KEY` → Update secret**에 붙여 넣고 저장합니다.
   4. 다른 5개 Secret은 바꾸지 않습니다.
2. **원래 파일이 없는 경우**: 새 API 키가 필요합니다(콘솔 작업 1회).
   1. OCI 콘솔 **프로필 → My profile → API keys → Add API key → Generate API key pair**에서 **Download private key**를 누른 뒤 **Add**를 누릅니다.
   2. 화면에 나온 지문으로 `OCI_FINGERPRINT`를, 내려받은 파일 전체로 `OCI_PRIVATE_KEY`를 위 방법으로 갱신합니다.
   3. 사용자당 API 키는 최대 3개입니다. 예전 키 삭제는 사용자가 판단합니다(자동화는 삭제하지 않음).
   4. 비밀번호가 걸린 키는 쓰지 않습니다.
3. 등록 후 알려주시면 조사를 다시 실행합니다(Actions 약 1분).

## 1. 인증 정보 사용 방식

| 방식 | 가능 여부 | 이유 |
| --- | --- | --- |
| Claude Code 클라우드 세션이 OCI API를 직접 호출 | 불가(권장 안 함) | 세션 네트워크가 `*.oraclecloud.com`을 차단합니다(확인함: 프록시 403). OCI API는 요청마다 개인 키로 서명해야 하므로, 고정 헤더를 주입하는 환경의 "Network secrets"로는 대신할 수 없습니다. 환경 변수는 평문 저장이라 개인 키를 둘 곳이 아닙니다. |
| 사용자 컴퓨터 연결(Remote Control) | 현재 불가 | 연결된 컴퓨터가 없습니다. 모바일 환경이라 전제하지 않습니다. |
| **GitHub Actions + 기존 Secrets** | **권장** | 이미 등록된 Secrets 6개(`OCI_USER`, `OCI_FINGERPRINT`, `OCI_TENANCY`, `OCI_REGION`, `OCI_PRIVATE_KEY`, `OCI_STACK_ID`)를 GitHub 안에서만 씁니다. Claude는 Workflow 코드를 쓰고 실행 요청 파일을 커밋하고 로그를 읽기만 합니다. **개인 키는 Claude 세션·채팅·저장소에 나타나지 않습니다.** |

GitHub Actions 경로의 안전장치:

- `workflow_dispatch`는 기본 브랜치(main)에 파일이 있어야 하므로 main을 건드리지 않습니다. 대신 이 개발 브랜치에 `push` 트리거를 두고, `paths`를 요청 파일 하나(`.github/oci-probe/request`)로 제한합니다. 코드를 푸시해도 실행되지 않고, 요청 파일을 바꿀 때만 실행됩니다.
- 조사 도구는 SDK의 단일 관문(`BaseClient.call_api`)에 가드를 겁니다. GET·HEAD와 읽기 전용 사용량 조회(POST `request_summarized_usages`)만 통과시키고, 생성·변경·삭제 요청은 보내기 전에 거부합니다. 가드가 걸리지 않았으면 실행을 거부합니다. 실제 SDK 클라이언트로 인스턴스 생성·종료·중지, 정책 생성·삭제, Job 생성, Stack 수정 호출이 모두 차단되는 것을 테스트했습니다.
- 권한: `contents: read`만 받습니다. Telegram 토큰과 GitHub 토큰은 전달하지 않습니다.
- 출력: OCID는 끝 6자리, IP는 앞 두 자리만 남깁니다. 오류는 상태 코드만 남깁니다.
- 비용: 실행 1회에 GitHub Actions 약 2분(SDK 설치 약 40초 포함).

한계: 기존 API 키 사용자의 실제 권한(관리자일 가능성)은 코드 가드 외에는 제한되지 않습니다. 배포가 끝나면 Micro는 Instance Principal을 쓰므로 이 키가 필요 없습니다(GitHub 백업 운영을 유지한다면 계속 필요).

## 2. 오사카 AMD Micro 생성 가능성(문서 조사)

- Always Free: 테넌시당 `VM.Standard.E2.1.Micro` 최대 2대, **홈 리전에서만** 생성합니다. 여러 AD가 있는 리전에서는 Micro를 한 AD에서만 만들 수 있습니다. 오사카는 AD-1 하나입니다.
- 사양: OCPU 1/8(추가 사용 가능), 메모리 1 GB, 인터넷 최대 50 Mbps, 공인 IP 1개. 이미지 선택지는 Oracle Linux, **Ubuntu**, CentOS입니다.
- 블록 스토리지: 부트·블록 합계 200 GB, 백업 5개. 부트 볼륨은 문서상 기본 50 GB, 최소 47 GB입니다. **Micro 50 GB + ARM 100 GB = 150 GB**이므로 기존 볼륨이 50 GB 이하여야 합니다.
- 용량: 문서는 `out of host capacity`를 홈 리전의 Always Free Shape 일시 부족으로 설명합니다. 오사카 Micro 용량 부족 사례는 찾지 못했습니다. 실제 용량은 생성 요청 때만 알 수 있으므로 생성 단계도 "실패 시 재시도 가능, 리소스 없음"으로 설계합니다.
- **유휴 회수**: 7일 동안 CPU 95번째 백분위 20% 미만이고 네트워크 사용률 20% 미만이면 유휴로 보고 회수할 수 있습니다(메모리 기준은 A1만). 이 Micro는 대부분 유휴 상태이므로 회수될 수 있습니다. 문서는 계정 유형별 적용 여부를 밝히지 않습니다. 인위적인 부하로 회피하는 방식은 권장하지 않습니다.

## 3. 조사 도구가 확인하는 항목(읽기 전용)

| 구분 | 항목 |
| --- | --- |
| 운영 전환 | GitHub `OCI_RETRY_ENABLED` 값(main의 이전 Workflow가 동시에 Apply하지 않는지) |
| 계정 | 홈 리전, 구독 리전, AD, 구획 수 |
| IAM 자동화 가능성 | API 키 사용자의 그룹(Administrators 여부), Identity Domain 구성, Dynamic Group·Policy 수와 이름 충돌 |
| 한도 | `vm-standard-e2-1-micro-count`, `standard-e2-micro-core-count`, `standard-a1-core-count`, `standard-a1-memory-count`의 사용·가용 |
| Shape·이미지 | AD-1의 E2.1.Micro·A1 제공 여부, 최신 Ubuntu 24.04 Minimal x86_64 이미지 |
| 기존 리소스 | 인스턴스(이름·Shape·상태), 부트·블록 볼륨 합계, 백업 수, VCN 수(Free Tier 최대 2), 예약 공인 IP |
| 네트워크 | 대상 Subnet의 공인 IP 허용 여부, SSH 22번 전체 공개 여부 |
| Stack | 이름·상태, 진행 중 Job, `oci-retry-`·`oci-micro-` Job 수와 최근 시각 |
| 비용 | 이번 달 청구 예정 금액, 금액이 발생한 SKU, A1 사용량(월별 승인 입력값) |
| 판정 | 위 항목을 모아 "예 / 아니오 / 확인 불가"로 표시합니다. 조회가 하나라도 실패한 구간은 "확인 불가"로 남기고 여유가 있다고 판정하지 않습니다. 실패가 있으면 실행을 실패로 표시합니다. |

## 4. 자동 배포 설계(다음 승인 대상)

GitHub Actions에서 단계별로 실행합니다. 각 단계는 요청 파일로만 시작하고, 앞 단계 판정이 모두 "예"일 때만 진행합니다.

1. **사전 검증(읽기 전용)**: 위 조사를 다시 실행합니다. 하나라도 "아니오"나 "확인 불가"면 중단합니다.
2. **Micro 생성** `LaunchInstance` 1회:
   - 대상: 이름 `oci-retry-micro`, AD-1, `VM.Standard.E2.1.Micro`, 최신 Ubuntu 24.04 Minimal x86_64.
   - 네트워크: 기존 공개 Subnet, 임시 공인 IP. 예약 IP는 쓰지 않습니다.
   - 볼륨: 부트 50 GB, VPU 10.
   - 보안: 레거시 메타데이터 끔(IMDSv2만), cloud-init(`deploy/cloud-init.yaml`).
   - 같은 이름 인스턴스가 이미 있으면 새로 만들지 않습니다.
   - 용량 부족이면 아무것도 생기지 않으므로 다시 요청할 수 있습니다.
3. **코드 전달**: 앱은 base64로 약 45 KB라서 OCI user-data 한도(32 KB)에 들어가지 않습니다. 저장소가 Private이라 Micro가 직접 내려받으려면 Deploy Key 개인 키가 필요한데, 그 키를 user-data(메타데이터로 다시 읽힘)에 넣을 수는 없습니다. 그래서 Actions 실행마다 **일회용 SSH 키**를 만들어 Micro의 `ssh_authorized_keys`에 넣고, 파일을 복사한 뒤 `install.sh`를 실행합니다. 끝나면 서버에서 그 키를 지웁니다. 일회용 개인 키는 실행이 끝나면 러너와 함께 사라집니다. SSH 22번이 GitHub 러너에게 열려 있어야 합니다(조사 항목).
4. **설정 기록**(SSH):
   - `target.json` ← 변수 `OCI_TARGET`
   - `env` ← Secrets `OCI_STACK_ID`, `TELEGRAM_*`. 0600 root로 씁니다.
   - 승인 파일은 쓰지 않습니다. 사용자가 확인한 뒤 승인합니다.
5. **IAM 설정**:
   - Default Identity Domain에 Dynamic Group `oci-retry-micro`를 만듭니다. 규칙은 `ALL {instance.id = '<생성된 Micro OCID>'}`입니다.
   - 루트에 Policy `oci-retry-micro`를 만듭니다(`deploy/README.md` 5장 문장).
   - 같은 이름이 이미 있으면 덮어쓰지 않고 중단합니다.
   - API 키 사용자가 관리자가 아니면 이 단계는 사용자 작업으로 넘깁니다.
6. **읽기 전용 검증**(SSH): 정책이 반영될 시간을 기다린 뒤 `oci-retryctl check`, `security`, `status`를 실행하고 결과를 로그에 남깁니다.
7. **재시도 타이머는 켜지 않습니다.** 활성화는 결과 보고 후 별도 승인으로 진행합니다.

배포 Workflow의 가드:

- 조사 가드와 같은 지점에서 쓰기 요청을 허용 목록으로만 통과시킵니다(`launch_instance`, `create_dynamic_resource_group`, `create_policy`).
- 각 요청의 본문(Shape, 크기, 이미지, 정책 문장)을 커밋된 계획 파일과 비교합니다.
- 삭제·종료·변경 요청은 코드상 보낼 수 없습니다.
- 실패한 단계는 자동으로 되돌리지 않습니다(삭제 금지). 상태만 보고합니다. 다시 실행해도 이미 만든 리소스를 찾아 이어서 진행합니다.

예상 비용: OCI 0원(Always Free 조건 충족 시, 1단계에서 다시 확인). GitHub Actions는 배포 1회에 약 10–15분입니다.

## 5. 사용자 작업(최소화 후 남는 것)

| 작업 | 이유 | 방법 |
| --- | --- | --- |
| 계획 승인(채팅) | 실제 리소스 생성 | 이 계획과 조사 결과를 본 뒤 승인 |
| 모바일 SSH **공개 키** 제공(선택) | 이후 모바일 접속용 | Termius 등에서 만든 **공개 키**(`ssh-ed25519 …`)는 비밀이 아니므로 채팅에 붙여 넣어도 됩니다. 개인 키는 절대 보내지 마세요. 원하지 않으면 생략하고, 운영은 Actions로만 할 수 있습니다. |
| 월별 OCI 무료 사용량 승인 | 사람이 확인해야 하는 비용 판단 | 조사 결과의 A1 사용량을 보고 채팅으로 승인. 기록은 자동화합니다. |
| GitHub `OCI_RETRY_ENABLED` 끄기 | 동시 Apply 방지(1차 안전장치) | 조사 결과가 `true`면 모바일 Chrome의 데스크톱 사이트에서 변수 삭제(Claude는 저장소 변수를 바꿀 수 없음) |
| (조건부) IAM | API 키 사용자가 관리자가 아니면 | 콘솔에서 Dynamic Group·Policy 생성(문장 제공) |

새 인증 정보 등록은 필요하지 않습니다. 기존 Secrets를 다시 등록해야 하면 GitHub **Settings → Secrets and variables → Actions → Secrets**에서 직접 입력합니다. 채팅에는 붙여 넣지 않습니다.

## 2026-12-01 — 20-minute rollback bundle (release 9883306cd06d)

- Result of the 30-minute pace (11-30 20:00 to 12-01 09:05 KST): 27 runs, 429 on 19 (70%), capacity-fail Applies about 0.6 per hour. Baseline at 20 minutes: 66% and 0.8 per hour. The user chose to go back to 20 minutes (12-01 12:05 KST).
- Commit 8448042: timer, cooldowns (20/40/80/120, submit 0/30/50/110), missing-run warning and boundary guard back to 20 minutes. Kept: Plan reuse off by default, 429-refused Apply excluded from the one-hour stall alert. Tests: 761 pass, 3 skip.
- Dry-run hashes (read-only): deactivate `8ce4f9d6add9dae0795d1c957db4aa455e515a452865b2e976eaf42f4641dab2` (run 46566206458), update `ea2cfc960239fc99469a9604a866b541a7a0680a68aaa287ed6e2fd259f7b84c` (run 46566330949). Activate hash comes after the update. If a 429 Apply pending is left after deactivate, release-pending needs its own approval before activate.
- 2026-12-02 07:48 KST deactivate (8ce4f9d6, run 46763049601): DISABLED, no pending. 12-01 full day at 30 min: 48 runs, 429 31 (65%), capacity 17.
- 2026-12-02 07:58 KST update (ea2cfc96, run 46763821369): release 9883306cd06d installed, DISABLED, timer disabled, no pending, cost 0.00 SGD.
- 2026-12-02 activate dry-run (run 46765341286) stopped before giving a hash: the OSP subscription lookup got HTTP 429 (UNKNOWN_ERROR). Read-only, nothing changed. Not rerun; waiting for the user.
- 2026-12-02 08:05 KST activate dry-run retry (run 46766340225, user-approved) stopped again at the OSP subscription lookup: UNKNOWN_ERROR (RequestException). Organization subscription read fine (FREE_TRIAL tier FREE_AND_TRIAL, ACTIVE). Not rerun.
- 2026-12-02 09:12 KST activate dry-run third try passed (run 46776699411): hash 4ce19f3d915c3084546d4a03a7db0c476ac87516a7ec1f08b11ff4674353c264, timer :00/:20/:40 UTC.
- 2026-12-02 09:21 KST activate (run 46776907430, user said 08:20 KST to run without waiting for hash approval, this release only): ACTIVE, timer enabled, cost 0.00 SGD. Compare the 12-03 09:05 summary (first full 20-minute day after rollback).
