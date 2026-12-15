# OCI 오사카 ARM 인스턴스 자동 확보

기존 Resource Manager Stack `ai-media-group`의 상태를 사용합니다. GitHub Actions가 오사카 `ap-osaka-1` AD-1에서 `VM.Standard.A1.Flex` 2 OCPU, 12 GB RAM, 100 GB 부트 볼륨, Ubuntu 24.04 Minimal ARM64, 공인 IPv4와 기존 SSH 공개 키를 확인합니다. 배포 시 기본값은 비활성입니다. 승인 후에도 계정 검토나 JSON Plan 검증이 실패하면 Apply 전에 멈춥니다.

## 크기 우선순위·Fault Domain·단일 확보 (12-07 개선)

- 크기 순서: 2 OCPU/12 GB → 2/8 → 1/6 → 1/4 (`oci_retry.TIERS`). 한 실행에 한 크기만 Plan→Apply 하고, 용량 부족(`Out of host capacity`)이면 다음 실행은 다음 크기, 끝까지 가면 처음으로 돌아갑니다. 간격(매시 17분)·승인 규칙은 그대로입니다. 한 번 시도한 크기는 `state.json`의 `tier_index`·`tier_attempts`에 남습니다.
- 크기 전달: Stack 변수 `instance_ocpus`·`instance_memory_gbs`만 바꿉니다(`update_stack`). Terraform 구성이 이 두 변수를 선언하고 `shape_config`에 쓰고 있어야 하며, 선언이 없으면 실행 전에 멈춥니다(구성 변경 뒤 `config_sha256` 재계산 필요).
- Fault Domain: 지정하지 않습니다. Plan 에 `fault_domain` 이 들어 있으면 거부하고, OCI 가 용량 있는 FD 에 자동 배치합니다. 성공 요약에 실제 FD 를 표시합니다.
- 서버 하나 확보되면(SUCCESS) 중단값이 저장되어 이후 OCI 를 호출하지 않습니다. 이미 다른 A1 인스턴스가 있으면 모든 크기에서 새 생성을 차단합니다.
- 무료 초과 차단: 어떤 크기도 2 OCPU·12 GB 를 넘을 수 없고, 선택한 크기 기준으로 월 1,500 OCPU시간·9,000 GB시간·볼륨 200 GB 안인지 매번 확인합니다. 같은 이름·같은 Terraform 주소라 중복 생성은 불가합니다.
- 용량 보고서(선택, 기본 꺼짐): `OCI_MONTHLY_APPROVAL` 에 `"capacity_report": true` 를 넣으면 매 시도 전에 `CreateComputeCapacityReport` 로 4개 크기의 가용 여부를 한 번에 조회해 우선순위가 가장 높은 `AVAILABLE` 크기를 고릅니다. 권한(`COMPUTE_CAPACITY_REPORT_CREATE`)이 없거나 오류·무료 계정 미지원이면 조용히 건너뛰고 기존 순환을 씁니다. 보고서는 순간 스냅샷이며 생성을 보장하지 않습니다. 이 조회는 인스턴스를 만들지 않습니다. 요금 문서는 확인하지 못했습니다(미확인).
- Plan~Apply 사이 보호: Apply 직전에 Stack 구성 해시와 Stack 변수(계획한 크기)를 다시 확인하고, 달라졌으면 중단합니다. Apply 는 검증한 Plan ID 만 씁니다. 변수 변경 직후에도 읽어 확인합니다.
- 추가 권한: Stack 변수 변경에 `manage orm-stacks`(update) 권한이 필요합니다. 계정 소유자 승인 항목입니다.
- Terraform 쪽 예시:

  ```hcl
  variable "instance_ocpus"       { default = 2 }
  variable "instance_memory_gbs"  { default = 12 }
  # oci_core_instance.shape_config { ocpus = var.instance_ocpus  memory_in_gbs = var.instance_memory_gbs }
  # fault_domain 은 쓰지 않는다
  ```

## 동작

- Linux 러너에서 매시간 17분 UTC에 예약되고 `workflow_dispatch`를 지원합니다. 예약은 기본 브랜치에서만 작동하며 지연 또는 누락될 수 있습니다. 하루 24회, 7일 168회, 30일 720회, 31일 744회는 예약 슬롯 수입니다. 수동 실행을 포함해 같은 concurrency 그룹에서 진행 중인 실행을 새 실행으로 취소하지 않습니다. GitHub는 대기 중인 실행을 교체할 수 있습니다. [스케줄 문서](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- 대상 Stack, 오사카 홈 리전·AD, 전체 계층의 같은 이름 인스턴스, 현재 A1/저장소 사용량과 진행 중인 Stack Job을 확인합니다. 이 버전은 전체 리전의 사용량을 추정하지 않도록 오사카 외 구독 리전이 있으면 차단합니다.
- 새로운 Plan을 제출하고 공식 JSON을 검사합니다. 기존 VCN·Subnet·Internet Gateway·기본 Route Table이 이전 Terraform 상태에 있어야 합니다. 목표 주소에 OCI 인스턴스 하나만 추가할 수 있고 변경, 삭제, 교체, 가져오기, 이동, 드리프트 등은 차단됩니다. Subnet OCID, 공인 IPv4, 이미지 OCID·이름, SSH 키 해시, 사양 및 비용 관련 옵션을 확인합니다. 검토한 Stack 구성 및 해당 Plan Job의 구성 해시가 일치해야 합니다. Apply에는 검증한 Plan ID만 지정합니다. 제출 후 두 시간이 지난 Plan은 차단합니다. [JSON Plan API](https://docs.oracle.com/en-us/iaas/Content/ResourceManager/Tasks/get-job-tf-plan.htm) · [Apply 모델](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/resource_manager/models/oci.resource_manager.models.ApplyJobOperationDetails.html)
- 전용 상태 브랜치에 요청 식별자를 먼저 기록하고 OCI 재시도 토큰과 Job 표시 이름으로 사용합니다. 제출 결과가 불명확하면 조회만 합니다. 조회에 Job이 아직 나타나지 않아도 요청 기록을 삭제하거나 같은 요청을 다시 제출하지 않습니다. 완료된 자체 Apply의 콘솔 로그에서 `Out of host capacity`가 명확할 때만 다음 주기에 새 Plan을 만듭니다. 단순 HTTP 500은 용량 부족으로 간주하지 않습니다. GitHub 실행 시간이 먼저 끝나도 OCI Job을 다음 실행에서 확인합니다.
- 최종 성공에는 실제 `RUNNING` 상태, Stack의 Terraform 상태에서 리소스 주소에 묶인 인스턴스 OCID, 실측 사양과 부트 볼륨, 기본 VNIC가 필요합니다. 공인 IP 미할당은 Summary에 별도로 나타납니다. SSH 접속 자체는 검증하지 않습니다. 성공이나 치명적 오류는 상태 브랜치에 중단값이 저장됩니다. 이후 OCI를 호출하지 않습니다. 자동 Workflow 비활성화에는 추가 Actions 쓰기 권한이 필요하므로 운영자가 필요 시 직접 비활성화합니다.

## 비용

OCI의 목표 증분 비용은 월 0원입니다. 공식 Always Free 표에 있는 보수적인 1,500 OCPU시간·9,000 GB시간과 부트·블록 볼륨 200 GB를 사용합니다. 31일 연속 실행 시 목표 VM은 각각 1,488 OCPU시간, 8,928 GB시간을 사용합니다. 오사카 홈 리전의 부트·블록 볼륨 기존 합계가 100 GB 이하여야 합니다. 계정 검토 당시의 이번 달 누적 A1 사용량에 남은 날짜 전체를 더하고, OCI 인벤토리에서 다른 A1이 있으면 Apply를 차단합니다. Resource Manager 자체에는 별도 이용료가 없습니다. [Always Free 문서](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) · [Resource Manager 가격](https://www.oracle.com/cloud/cloud-native/resource-manager/)

실제 계정 유형, 이미지의 무료 적격성, 부트 볼륨 성능 등급, 공인 IPv4의 적용 가격, 기존 VCN/Subnet/IGW/Route Table, 백업·복제, 다른 서비스와 외부 전송을 OCI 콘솔에서 확인한 경우에만 월별 승인을 입력하세요. Free Trial 크레딧이 필요한 항목은 승인 대상에서 제외합니다. 일반 플랫폼 이미지 안내와 ARM64 Minimal 이미지 카탈로그가 다르게 표기되므로, 기존 이미지 OCID가 오사카에서 해당 A1 Shape에 사용 가능하고 무료인지 함께 확인하세요. 외부 전송 등 실행 후 사용량은 Workflow가 관리하지 않습니다. [OCI 이미지 카탈로그](https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/) · [플랫폼 이미지 안내](https://docs.oracle.com/en-us/iaas/Content/Compute/References/images.htm) · [공인 IP 안내](https://docs.oracle.com/en-us/iaas/Content/Network/Tasks/assign-public-ip-instance-launch.htm)

GitHub Free 문서는 월 `$12` 컴퓨트 사용량을 제공하며, 표준 Linux x64 2코어 `$0.006/분`만 사용하면 2,000분 상당입니다. 이 한도는 저장소 소유자의 다른 사용과 공유됩니다. 저장소 `GITHUB_TOKEN`으로 개인 계정 전체 잔여 컴퓨트를 확인할 수 없습니다. 실제 플랜과 월별 잔여량은 Billing에서 확인합니다. [Actions 과금](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [토큰 범위](https://docs.github.com/en/actions/concepts/security/github_token)

| 실행당 과금 분 | 30일 720회 | 31일 744회 |
| ---: | ---: | ---: |
| 1 | 720 | 744 |
| 2 | 1,440 | 1,488 |
| 3 | 2,160 | 2,232 |
| 4 | 2,880 | 2,976 |
| 5 | 3,600 | 3,720 |

목표는 러너 실행당 1–2분이며 실제 계정에서 실측하지 않았습니다. 2분 Job 제한, 3초 연결·8초 읽기 타임아웃, 시간 예산 내 7초 Job 폴링, 버전 고정 SDK, pip 캐시를 사용합니다. OCI Job에는 이 러너 제한이 적용되지 않습니다.

UTC 달 기준 월별 승인으로 남겨 둔 시간과 1,800분 중 작은 값을 적용합니다. 스크립트 예산 검사에 도달한 예약·수동·재실행은 각 3분을 먼저 예약합니다. 기본 한도에서 상태 검사까지 포함해 최대 600회 예약할 수 있습니다. 집계에는 예산 검사 전 실패, 초기 설치, 이미 중단된 후 실행, 별도 Workflow·저장소, 캐시 비용이 빠질 수 있습니다. Summary의 예약 분과 완료 스크립트 시간은 청구 데이터와 별개입니다. 예약 한도 또는 월별 승인이 만료되면 해당 기간 새 OCI 작업을 제한합니다. 새 달에 이 게이트가 초기화되어도 성공 및 치명적 중단 기록은 유지됩니다.

Android 브라우저의 GitHub **Settings → Billing & licensing → Budgets and alerts**에서 계정 전체에 적용되는 Actions의 유료 초과 지출 제한을 설정하세요. 선택 가능한 경우 **Stop usage when budget limit is reached** 또는 **Limit usage when budget limit is reached**를 켜고, 유료 초과분과 Actions 저장·캐시 SKU의 적용 범위를 확인해야 합니다. 계정에 실효성 있는 차단을 설정할 수 없으면 활성화하지 마세요. 런타임은 Billing 설정을 읽거나 강제할 권한이 없습니다. [GitHub 지출 제한](https://docs.github.com/en/billing/how-tos/set-up-budgets)

## 승인 후 처음 설정하기

Android에서 메뉴가 숨겨지면 Chrome의 **데스크톱 사이트**를 사용하세요. 다음 설정은 실제 생성 승인 이후 진행합니다.

1. 검토를 마친 PR을 수동으로 병합합니다. Workflow가 기본 브랜치에 있어야 예약과 수동 실행이 표시됩니다. 처음에는 `OCI_RETRY_ENABLED`를 만들지 않거나 `false`로 둡니다.
2. 저장소 **Code → 브랜치 선택**에서 `main`으로부터 `oci-auto-retry-state`를 만듭니다. 반드시 그 브랜치로 전환하고 **Add file → Create new file**에서 루트 `state.json`에 `{"version":1}`을 커밋합니다. 파일을 덮어쓰거나 main으로 병합하지 마세요. GitHub Actions 토큰은 이 파일에만 쓰며, 브랜치 규칙에서 그 쓰기가 차단되면 OCI 요청 전에 실행이 실패합니다. Workflow는 저장소 권한 `contents: write` 한 개를 사용합니다.
3. OCI 콘솔에서 Stack의 Terraform 구성 ZIP을 내려받고 내용을 검토합니다. 외부 스크립트나 provisioner, 변동 가능한 원격 모듈이나 공급자 설정, 유료 옵션, 외부 자격 증명이 없는지 확인합니다. 구성에서 오사카와 기존 공개 키를 확인하세요. 구성 ZIP, Terraform Plan, 공개 키 파일을 GitHub에 올릴 필요가 없습니다. 이 저장소를 로컬에 내려받은 뒤 오프라인으로 해시를 계산할 수 있습니다.

   ```bash
   PYTHONPATH=scripts python -c 'from pathlib import Path; from oci_retry import archived_digest; import sys; print(archived_digest(Path(sys.argv[1]).read_bytes()))' stack.zip
   python -c 'from pathlib import Path; import hashlib,sys; print(hashlib.sha256(Path(sys.argv[1]).read_text().strip().encode()).hexdigest())' existing.pub
   ```

4. **Settings → Secrets and variables → Actions → Variables**에서 `OCI_TARGET`을 만듭니다. 아래 예시의 모든 자리표시자를 기존 구성의 값으로 바꿉니다. `address`는 JSON Plan의 전체 Terraform 리소스 주소(모듈/인덱스 포함), `name`은 OCI 표시 이름, `ad`는 테넌시 접두사를 포함한 전체 OCI AD 이름입니다. `compartment`는 인스턴스가 생성되는 구획입니다.

   ```json
   {
     "name": "기존 Terraform display_name",
     "address": "oci_core_instance.example",
     "compartment": "ocid1.compartment.oc1..example",
     "ad": "PREFIX:AP-OSAKA-1-AD-1",
     "subnet": "ocid1.subnet.oc1.ap-osaka-1.example",
     "image": "ocid1.image.oc1.ap-osaka-1.example",
     "config_sha256": "구성 ZIP 해시",
     "ssh_sha256": "기존 SSH 공개 키 해시"
   }
   ```

5. 같은 페이지에 `OCI_MONTHLY_APPROVAL`을 만듭니다. UTC 현재 월, 이번 달 이 Workflow에 배정할 수 있는 무료 표준 Linux 분, OCI Billing의 이번 달 누적 사용량을 입력합니다. 소수인 사용량은 정수로 올림하세요. 두 확인 항목은 계정을 실제 확인한 경우에만 `true`로 둡니다. 아래 값은 형식 예시입니다.

   ```json
   {
     "month": "2026-12",
     "github_minutes": 1800,
     "github_stop_usage": true,
     "oci_free_reviewed": true,
     "oci_ocpu_hours": 0,
     "oci_gb_hours": 0
   }
   ```

6. 이미 등록한 OCI Secrets 6개를 재사용합니다. 계정 소유자가 IAM에서 테넌시 전체 인벤토리 읽기, 대상 Stack 및 Job 읽기, 해당 Stack에 Job 생성, 그리고 인스턴스·부트 볼륨·VNIC 확인에 필요한 권한만 확인합니다. 이 자동화가 OCI 권한이나 키를 새로 만들지 않습니다. 자동화 중 동일 Stack의 구성 변경, 수동 Apply, 별도 OCI 작성자에 의한 A1·볼륨 생성은 피하세요. Stack 동시 실행과 저장된 Plan은 경쟁 위험을 낮추지만 계정 전체에 잠금을 걸지는 않습니다.
7. 별도 승인이 끝난 후 `OCI_RETRY_ENABLED=true`를 저장합니다. 즉시 실행하려면 **Actions → OCI ARM retry → Run workflow → main**을 선택합니다. 이 실행 역시 검증을 통과하면 실제 Apply를 제출할 수 있습니다.

## 모바일에서 중단 및 결과 확인

- 즉시 새 작업을 막으려면 `OCI_RETRY_ENABLED=false`로 저장하고 **Actions → OCI ARM retry → ⋯ → Disable workflow**를 선택합니다. 대기·진행 중 러너는 해당 실행 상세의 **Cancel workflow**로 취소합니다. 이미 OCI에 접수된 Job은 OCI Resource Manager에서 별도로 상태를 확인해야 합니다.
- 완료 상태는 **Actions → 실행 → Summary**에서 UTC/KST, 누적 Apply 요청 의도, 최근 결과, 다음 예약 예정, 시간 추정, 중단 여부를 확인합니다. 성공 시 서버 사양과 공인 IP·미할당 상태를 표시합니다.
- GitHub **Settings → Notifications → Actions**에서 알림을 받을 수 있습니다. 직접 시작한 실행의 성공 알림도 해당 설정에서 실패 전용 옵션을 끄면 받을 수 있습니다. GitHub 문서의 보장 범위는 사용자가 트리거한 실행이므로 예약 성공·오류의 푸시 수신은 보장할 수 없습니다. 치명적 상태는 저장 후 Workflow 실패로 표시합니다. 선택적으로 두 Secret `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`를 모두 설정하면 첫 성공 또는 치명적 상태 코드만 전송합니다. 전송 실패는 OCI 작업을 반복하지 않습니다. [Workflow 알림 범위](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs)
- `STOPPED`가 지속되면 먼저 중단 이유와 OCI Job 이력 및 실제 인스턴스를 확인하세요. 결과가 모호하거나 상태 파일 쓰기가 실패한 경우 기존 Job을 식별할 때까지 `pending`을 보존하세요. 성공 상태는 유지하세요. 위험이 해소되었다고 검토한 뒤에만, 비활성 상태에서 운영자가 `halt` 등의 중단값을 직접 정리하고 재승인합니다. 달 갱신만으로 치명적 오류는 해제되지 않습니다.

## 검증과 API

```bash
python -m pip install -r requirements.txt   # 해시까지 확인 (다르면 설치가 멈춤)
python -m pip install PyYAML==6.0.3          # 시험 전용, 따로 설치
python -m unittest discover -s tests -v
actionlint
```

- Resource Manager SDK `get_stack`, `list_jobs`, `get_job`, `create_job`, `get_stack_tf_config`, `get_job_tf_config`, `get_job_tf_plan`, `get_job_logs_content`, `get_stack_tf_state`. Apply는 `ApplyJobOperationDetails(execution_plan_strategy="FROM_PLAN_JOB_ID", execution_plan_job_id=…)`를 사용합니다. [Resource Manager SDK](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/resource_manager/client/oci.resource_manager.ResourceManagerClient.html)
- Identity `list_region_subscriptions`, `list_availability_domains`, `list_compartments`. Compute `list_instances`, `get_image`, `list_boot_volume_attachments`, `list_vnic_attachments`. Block Storage `list_volumes`, `list_boot_volumes`, `get_boot_volume`. Virtual Network `get_subnet`, `get_vnic`.
- PEM은 전용 단계 환경에서 SDK 서명자에 메모리로 전달합니다. 인증 파일·Artifacts·원본 OCI 오류 출력은 발생하지 않습니다. GitHub API에는 상태와 GitHub 토큰만 전달되며 선택적 Telegram에는 해당 토큰과 상태 코드만 전달됩니다. 등록된 OCI 인증과 실계정의 JSON Plan, ZIP 해시, 서비스 호환성은 이 테스트에서 확인되지 않았습니다.
