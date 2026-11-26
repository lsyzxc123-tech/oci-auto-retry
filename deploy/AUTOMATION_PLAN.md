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
Allow dynamic-group oci-retry-micro to manage orm-jobs in tenancy where all {target.stack.id = '<STACK_OCID>', any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}}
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
