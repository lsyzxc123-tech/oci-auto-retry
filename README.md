# OCI 오사카 ARM 인스턴스 자동 확보

기존 Resource Manager Stack `ai-media-group`의 상태를 사용합니다. GitHub Actions가 오사카 `ap-osaka-1` AD-1에서 `VM.Standard.A1.Flex` 2 OCPU, 12 GB RAM, 100 GB 부트 볼륨, Ubuntu 24.04 Minimal ARM64, 공인 IPv4와 기존 SSH 공개 키를 확인합니다. 배포 시 기본값은 비활성입니다. 승인 후에도 계정 검토나 JSON Plan 검증이 실패하면 Apply 전에 멈춥니다.

## 운영 방식

| 방식 | 상태 | 문서 |
| --- | --- | --- |
| **AMD Micro 서버**(Always Free `VM.Standard.E2.1.Micro`, systemd 20분 타이머, Instance Principal) | 주 운영 방식(서버 확보·별도 승인 후 활성화) | [deploy/README.md](deploy/README.md) |
| GitHub Actions(이 문서) | 백업 운영 수단으로 보존 | 아래 |

두 방식은 OCI 안전 검증 코드를 공유합니다. 동시에 Apply하지 않도록 Job 이름 접두사(`oci-retry-` / `oci-micro-`)로 서로의 Stack Job을 감지해 `MODE_CONFLICT`로 중단합니다. 전환 순서는 [deploy/README.md 3장](deploy/README.md#3-github-actions-방식과의-전환-안전장치)을 따릅니다.

## 동작

- 기본 간격은 **60분**입니다. 매시간 17분(UTC)에 실행되고, 저장소 변수 `OCI_RETRY_FAST`가 정확히 `true`일 때만 37·57분 실행이 더해져 **20분** 간격이 됩니다. 변수가 없거나 `false`·`TRUE` 등 다른 값이면 60분입니다. 37·57분 예약은 Job 조건에서 건너뛰므로 Runner가 할당되지 않고 과금되지 않습니다. 이것은 GitHub의 건너뛴 Job 동작에 따른 것이며 저장소 테스트는 조건식만 검증합니다. 예약은 기본 브랜치에서만 작동하며 지연 또는 누락될 수 있습니다. 같은 concurrency 그룹에서 진행 중인 실행은 취소하지 않으며, GitHub는 대기 중인 실행을 교체할 수 있습니다. [스케줄 문서](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- 수동 실행(**Run workflow**)의 기본값은 `check`(읽기 전용 점검)입니다. `apply`를 고르면 예약 실행과 같이 동작하며 `OCI_RETRY_ENABLED=true`가 필요합니다.
- 대상 Stack, 오사카 홈 리전·AD, 전체 계층의 같은 이름 인스턴스, 현재 A1/저장소 사용량과 진행 중인 Stack Job을 확인합니다. 이 버전은 전체 리전의 사용량을 추정하지 않도록 오사카 외 구독 리전이 있으면 차단합니다.
- 새로운 Plan을 제출하고 공식 JSON을 검사합니다. 기존 VCN·Subnet·Internet Gateway·기본 Route Table이 이전 Terraform 상태에 있어야 합니다. 목표 주소에 OCI 인스턴스 하나만 추가할 수 있고 변경, 삭제, 교체, 가져오기, 이동, 드리프트 등은 차단됩니다. Subnet OCID, 공인 IPv4, 이미지 OCID·이름, SSH 키 해시, 사양 및 비용 관련 옵션을 확인합니다. 검토한 Stack 구성 및 해당 Plan Job의 구성 해시가 일치해야 합니다. Apply에는 검증한 Plan ID만 지정합니다. 제출 후 두 시간이 지난 Plan은 차단합니다. [JSON Plan API](https://docs.oracle.com/en-us/iaas/Content/ResourceManager/Tasks/get-job-tf-plan.htm) · [Apply 모델](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/resource_manager/models/oci.resource_manager.models.ApplyJobOperationDetails.html)
- 상태 브랜치에 요청 식별자를 먼저 기록하고 OCI 재시도 토큰과 Job 표시 이름으로 사용합니다. 제출 결과가 불명확하면 조회만 하고 같은 요청을 다시 제출하지 않습니다. 목록에 끝내 나타나지 않는 요청은 Plan이면 30분 후 해제합니다(Plan은 리소스를 만들지 않음). Apply이면 해제하지 않고 24시간 후 `UNKNOWN_ERROR`로 중단해 운영자 확인을 요구합니다. 단순 HTTP 500은 용량 부족으로 간주하지 않습니다.
- **용량 부족 재시도**: 완료된 자체 Apply의 로그에서 `Out of host capacity`만 확인되면, 같은 실행에서 한 번만 새 Plan을 제출합니다(`CAPACITY_REPLANNED`). 새 Plan 전에 인스턴스 존재, 진행 중 Job, OCI 무료 한도와 저장소, Subnet·이미지, 검토한 구성 해시를 다시 확인합니다. 새 Plan은 다음 실행에서 JSON 검증을 통과한 경우에만 Apply로 이어집니다. 그 사이 용량 부족이 다시 확인되더라도 같은 실행에서 더 반복하지 않습니다. 용량 부족 외 오류는 즉시 중단합니다. 따라서 Apply 1회에 실행 2회가 필요합니다(이전 3회).
- 최종 성공에는 실제 `RUNNING` 상태, Stack의 Terraform 상태에서 리소스 주소에 묶인 인스턴스 OCID, 실측 사양과 부트 볼륨, 기본 VNIC가 필요합니다. SSH 접속 자체는 검증하지 않습니다. 성공이나 치명적 오류는 상태 브랜치에 `halt`로 저장되고, 이후 실행은 OCI를 호출하지 않습니다.

## 자동 중지

| 상황 | OCI Apply | Workflow 비활성화 | 비고 |
| --- | --- | --- | --- |
| 서버 생성 성공 | 이후 차단(`halt=SUCCESS`) | 요청 | 저장에 성공한 경우에만 요청 |
| 치명적 오류 | 이후 차단(`halt`) | 요청 | 저장에 성공한 경우에만 요청 |
| 월 비용 한도·월별 승인 없음 | OCI 호출 전 차단 | 요청 | 원장 또는 변수로 판단하므로 저장 실패와 무관 |
| 수동 중단(`paused`) | 차단 | 요청 | |
| 비활성화 API 실패 | 상태 기록으로 계속 차단 | 다음 실행이 다시 요청 | 15분 넘게 지난 예약 실행이면 Telegram으로 한 번 경고 |
| 상태 브랜치 기록 실패 | OCI 호출 전 중단 | 요청 안 함 | `halt`를 남기지 않고 다음 예약에서 재시도 |
| 강제 취소·Runner 타임아웃 | 사전 기록된 요청만 다음 실행에서 조회 | 요청 안 함 | 해당 실행은 3분 예약이 그대로 남음 |
| 용량 부족·진행 중 Job | 계속 재시도 | 요청 안 함 | |

`stop-schedule` Job만 `actions: write` 권한을 가지며 실행 시간은 1분 이하입니다. 비활성화되면 이후 실행이 없으므로 **월말 승인 알림도 오지 않습니다**. 비용 한도로 멈출 때 보내는 알림에 재개 시각과 다음 달 승인 등록 여부가 포함됩니다.

## 비용

OCI의 목표 증분 비용은 월 0원입니다. 공식 Always Free 표에 있는 보수적인 1,500 OCPU시간·9,000 GB시간과 부트·블록 볼륨 200 GB를 사용합니다. 31일 연속 실행 시 목표 VM은 각각 1,488 OCPU시간, 8,928 GB시간을 사용합니다. 오사카 홈 리전의 부트·블록 볼륨 기존 합계가 100 GB 이하여야 합니다. 계정 검토 당시의 이번 달 누적 A1 사용량에 남은 날짜 전체를 더하고, OCI 인벤토리에서 다른 A1이 있으면 Apply를 차단합니다. Resource Manager 자체에는 별도 이용료가 없습니다. [Always Free 문서](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) · [Resource Manager 가격](https://www.oracle.com/cloud/cloud-native/resource-manager/)

실제 계정 유형, 이미지의 무료 적격성, 부트 볼륨 성능 등급, 공인 IPv4의 적용 가격, 기존 VCN/Subnet/IGW/Route Table, 백업·복제, 다른 서비스와 외부 전송을 OCI 콘솔에서 확인한 경우에만 월별 승인을 입력하세요. Free Trial 크레딧이 필요한 항목은 승인 대상에서 제외합니다. 일반 플랫폼 이미지 안내와 ARM64 Minimal 이미지 카탈로그가 다르게 표기되므로, 기존 이미지 OCID가 오사카에서 해당 A1 Shape에 사용 가능하고 무료인지 함께 확인하세요. 외부 전송 등 실행 후 사용량은 Workflow가 관리하지 않습니다. [OCI 이미지 카탈로그](https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/) · [플랫폼 이미지 안내](https://docs.oracle.com/en-us/iaas/Content/Compute/References/images.htm) · [공인 IP 안내](https://docs.oracle.com/en-us/iaas/Content/Network/Tasks/assign-public-ip-instance-launch.htm)

GitHub Free의 비공개 저장소는 월 2,000분(표준 Linux) 상당이 포함되며 계정의 다른 저장소·Workflow와 공유됩니다. 저장소 `GITHUB_TOKEN`으로는 계정 전체 사용량을 볼 수 없으므로, 이 자동화는 **비용 0원을 보장하지 않습니다**. 0원 보장은 아래 GitHub Billing 차단 설정으로만 가능합니다. [Actions 과금](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [토큰 범위](https://docs.github.com/en/actions/concepts/security/github_token)

| 모드 | 월 실행 수(30일/31일) | 실행당 1분 | 실행당 2분 | 1,800분 원장 도달 |
| --- | ---: | ---: | ---: | --- |
| 60분(기본) | 720 / 744 | 720 / 744분 | 1,440 / 1,488분 | 도달 안 함 |
| 20분(`OCI_RETRY_FAST=true`) | 2,160 / 2,232 | 2,160 / 2,232분 | 4,320 / 4,464분 | 1분이면 약 25일, 2분이면 12.5일째 |

여기에 비활성화 Job 1분(최대 몇 회), 수동 `check` 실행, SDK 캐시가 없을 때의 2분 실행이 더해집니다. 실행당 1분은 목표이며 실제 GitHub에서 측정하지 않았습니다.

**1분 목표 설계**: 설치된 SDK 가상환경(약 300 MB, 압축 약 43 MB)을 `actions/cache`로 복원해 pip 설치를 건너뜁니다. 캐시가 없거나 깨졌을 때만 고정 버전을 설치합니다. 표준 라이브러리만 쓰는 게이트 단계가 SDK 준비 전에 실행을 기록하고, 중단·비용 한도 실행은 SDK를 준비하지 않고 끝납니다. OCI Job을 **기다리는** 시간은 첫 단계 후 35초 이내로 제한합니다. 이미 검증한 Plan의 Apply 제출처럼 **진행 중인 작업**은 95초까지 허용해 2분째로 넘어갈 수 있습니다. OCI Job은 러너와 무관하게 계속 진행되고 다음 실행에서 확인합니다.

**분 원장**(상태 브랜치 `usage`):

- 기록되는 실행: 게이트 단계에 도달한 모든 실행(예약·수동·재실행·`check`·이미 중단된 실행·비용 한도로 막힌 실행).
- 정산 방식: OCI 작업 전 3분을 예약하고, 끝나면 첫 단계부터의 실측 시간에 준비·정리 시간 20초를 더해 분 단위로 올립니다(1–3분). 비활성화 Job이 실행되면 1분을 더합니다.
- 중간에 끊긴 실행(취소·타임아웃·설치 실패)은 3분이 그대로 남습니다.
- 게이트 전에 실패한 실행: 다음 실행이 이 Workflow의 실행 목록과 대조해, 기록에 없는 완료 실행(건너뜀 제외)을 각 3분으로 추가합니다. 대기 중 취소된 실행도 포함되므로 과다 계상될 수 있습니다.
- 자정(UTC)을 넘긴 실행은 다음 달 원장에도 반영합니다.
- 한도: 월별 승인의 `github_minutes`와 1,800 중 작은 값입니다. 원장이 한도에 닿으면 OCI 호출 전에 막고 Workflow를 비활성화합니다. 비활성화가 실패하면 막힌 실행 자체가 실행당 약 1분씩 계속 쓰므로 원장이 한도를 넘을 수 있습니다.

**GitHub Billing에서 유료 사용 차단(필수 확인)**: 모바일 Chrome의 **데스크톱 사이트**에서 GitHub **Settings → Billing and licensing → Budgets and alerts**로 이동합니다. Actions 예산이 `$0`이고 **Stop usage when budget limit is reached**가 켜져 있는지 확인하고, 없으면 **New budget**에서 Actions, `$0`, 사용 중지 옵션으로 만듭니다. 결제 수단이 등록되지 않은 GitHub Free 계정은 포함 사용량을 넘으면 Actions가 멈추지만, 실제 상태는 같은 화면에서 확인하세요. 이 확인을 마친 경우에만 승인값 `github_stop_usage`를 `true`로 둡니다. [GitHub 지출 제한](https://docs.github.com/en/billing/how-tos/set-up-budgets)

## 모바일 설정 절차

GitHub 앱에는 변수·Secret 메뉴가 없으므로 모바일 Chrome에서 **데스크톱 사이트**로 저장소를 엽니다. 변수는 **Settings → Secrets and variables → Actions → Variables 탭 → New repository variable**, Secret은 같은 화면의 **Secrets 탭 → New repository secret**에서 만듭니다. 값은 따옴표 없이 그대로 입력합니다.

1. **상태 브랜치 초기화**: **Code → 브랜치 선택(main) → 입력란에 `oci-auto-retry-state` → Create branch**. 브랜치가 `oci-auto-retry-state`로 바뀐 것을 확인하고 **Add file → Create new file**에서 이름 `state.json`, 내용 `{"version":1}`를 입력합니다. **Commit directly to the oci-auto-retry-state branch**로 커밋합니다. 이 브랜치는 main으로 병합하거나 삭제하지 마세요. 브랜치 보호 규칙이 Actions의 쓰기를 막으면 실행은 OCI 호출 전에 실패합니다.
2. OCI 콘솔에서 Stack의 Terraform 구성 ZIP을 내려받고 내용을 검토합니다. 외부 스크립트나 provisioner, 변동 가능한 원격 모듈이나 공급자 설정, 유료 옵션, 외부 자격 증명이 없는지 확인합니다. 구성에서 오사카와 기존 공개 키를 확인하세요. 구성 ZIP, Terraform Plan, 공개 키 파일을 GitHub에 올릴 필요가 없습니다. 이 저장소를 로컬에 내려받은 뒤 오프라인으로 해시를 계산할 수 있습니다.

   ```bash
   PYTHONPATH=scripts python -c 'from pathlib import Path; from oci_retry import archived_digest; import sys; print(archived_digest(Path(sys.argv[1]).read_bytes()))' stack.zip
   python -c 'from pathlib import Path; import hashlib,sys; print(hashlib.sha256(Path(sys.argv[1]).read_text().strip().encode()).hexdigest())' existing.pub
   ```

3. **Settings → Secrets and variables → Actions → Variables**에서 `OCI_TARGET`을 만듭니다. 아래 예시의 모든 자리표시자를 기존 구성의 값으로 바꿉니다. `address`는 JSON Plan의 전체 Terraform 리소스 주소(모듈/인덱스 포함), `name`은 OCI 표시 이름, `ad`는 테넌시 접두사를 포함한 전체 OCI AD 이름입니다. `compartment`는 인스턴스가 생성되는 구획입니다.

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

4. `OCI_MONTHLY_APPROVAL`: UTC 월 기준입니다(경계는 KST 1일 09:00). 이번 달과 다음 달을 배열로 함께 넣어 두면 월이 바뀌어도 멈추지 않습니다. `github_minutes`는 이번 달 이 Workflow에 배정할 분(계정의 다른 사용을 뺀 값, 최대 1,800)입니다. `oci_ocpu_hours`·`oci_gb_hours`는 OCI Billing의 이번 달 A1 누적 사용량을 정수로 올림한 값입니다. 다음 달 항목은 그달 시작 전이므로 보통 `0`입니다. 두 `true` 항목은 실제로 확인한 경우에만 `true`로 둡니다. 2026-11-26 기준 예시는 다음과 같습니다.

   ```json
   [{"month":"2026-11","github_minutes":1800,"github_stop_usage":true,"oci_free_reviewed":true,"oci_ocpu_hours":0,"oci_gb_hours":0},
    {"month":"2026-12","github_minutes":1800,"github_stop_usage":true,"oci_free_reviewed":true,"oci_ocpu_hours":0,"oci_gb_hours":0}]
   ```

   UTC 기준 그달 마지막 3일에 다음 달 항목이 없으면 Summary에 표시하고 Telegram으로 하루 한 번 알립니다. 같은 달 항목이 둘이거나 JSON 형식이 틀리면 승인 없음으로 처리됩니다.
5. 이미 등록한 OCI Secrets 6개를 재사용합니다. 계정 소유자가 IAM에서 테넌시 전체 인벤토리 읽기, 대상 Stack 및 Job 읽기, 해당 Stack에 Job 생성, 그리고 인스턴스·부트 볼륨·VNIC 확인에 필요한 권한만 확인합니다. 이 자동화가 OCI 권한이나 키를 새로 만들지 않습니다. 자동화 중 동일 Stack의 구성 변경, 수동 Apply, 별도 OCI 작성자에 의한 A1·볼륨 생성은 피하세요. Stack 동시 실행과 저장된 Plan은 경쟁 위험을 낮추지만 계정 전체에 잠금을 걸지는 않습니다.
6. **Telegram(선택)**: Telegram에서 `@BotFather`에게 `/newbot`을 보내 봇을 만들고 토큰(`123456789:AA…` 형식)을 받습니다. 만든 봇에게 아무 메시지나 보낸 뒤, 브라우저에서 `https://api.telegram.org/bot<토큰>/getUpdates`를 열어 `"chat":{"id":…}`의 숫자를 확인합니다. 이 페이지는 토큰이 주소에 들어가므로 공유하지 마세요. Secret `TELEGRAM_BOT_TOKEN`(토큰)과 `TELEGRAM_CHAT_ID`(숫자)를 둘 다 만들면 사용됩니다. 전송되는 내용은 다음 네 가지뿐입니다.
   - 성공 또는 치명적 오류 상태 코드
   - 비용 한도로 인한 비활성화와 재개 안내
   - 비활성화 미적용 경고
   - 다음 달 승인 갱신 안내
7. **읽기 전용 점검**: 아래 [읽기 전용 점검](#읽기-전용-점검)을 실행해 모든 항목이 통과하는지 확인합니다. 이 단계까지는 `OCI_RETRY_ENABLED`가 없거나 `false`여야 합니다.
8. **운영 시작(별도 승인 후)**: `OCI_RETRY_ENABLED` = `true`. 기본 60분 간격이며 20분이 필요할 때만 `OCI_RETRY_FAST` = `true`를 추가합니다. 60분으로 돌아가려면 `OCI_RETRY_FAST`를 삭제하거나 `false`로 바꿉니다.

| 변수 | 값 | 의미 |
| --- | --- | --- |
| `OCI_RETRY_ENABLED` | 없음 또는 `false` → 운영 시 `true` | `true`일 때만 예약 실행과 수동 `apply`가 동작 |
| `OCI_RETRY_FAST` | 없음(권장) 또는 `true` | 정확히 `true`일 때만 20분 간격 |
| `OCI_MONTHLY_APPROVAL` | 위 JSON | 월 승인과 분 한도 |
| `OCI_TARGET` | 위 JSON | 검토한 대상 |

## 읽기 전용 점검

**Actions → OCI ARM retry → Run workflow → Branch `main`, mode `check` → Run workflow**를 선택합니다. `OCI_RETRY_ENABLED`와 월별 승인이 없어도 실행되며, 실행 시간은 1,800분 원장에 기록됩니다.

- **확인 항목**: OCI 인증, Stack 이름과 상태, 오사카 홈 리전과 AD, 구획, 같은 이름의 인스턴스와 A1 인스턴스, 볼륨 합계, 이번 달 승인 기준 무료 한도(승인이 있을 때), 진행 중 Stack Job, 검토한 구성 해시, Subnet과 이미지 조건, 상태 브랜치 쓰기.
- **실행하지 않는 것**: Plan·Apply Job을 만들지 않습니다. 읽기 전용 모드의 OCI 클라이언트는 Job 생성 요청 자체를 거부합니다. `halt`·`pending`을 바꾸지 않고, Workflow를 비활성화하지도 않습니다.
- **결과 확인**: 실행 Summary의 `점검 · … · 통과/실패/정보` 줄에서 봅니다. 실패한 항목이 있으면 실행이 실패로 표시됩니다.

## 모바일에서 중단 및 결과 확인

- 즉시 새 작업을 막으려면 `OCI_RETRY_ENABLED=false`로 저장하고 **Actions → OCI ARM retry → ⋯ → Disable workflow**를 선택합니다. 대기·진행 중 러너는 해당 실행 상세의 **Cancel workflow**로 취소합니다. 이미 OCI에 접수된 Job은 OCI Resource Manager에서 별도로 확인해야 합니다.
- 자동 비활성화 후 재개하려면 원인에 따라 다음 순서로 합니다.
  - **월 분 예산 소진**: 다음 달 1일 09:00(KST) 이후, 다음 달 승인이 등록되어 있는지 확인하고 **Enable workflow**를 누릅니다. 그 전에 다시 켜면 즉시 다시 멈춥니다.
  - **월별 승인 없음**: 이번 달 승인을 등록하고 **Enable workflow**를 누릅니다.
  - **성공·치명적 오류**: 위험을 검토한 뒤, 비활성 상태에서 상태 브랜치 `state.json`의 `halt`를 직접 정리하고 다시 켭니다. 달이 바뀌어도 `halt`는 해제되지 않습니다.
- 실행 Summary에서 확인할 수 있는 항목: UTC/KST 시각, 결과, 누적 Apply 시도, 현재 예약 간격과 다음 예약, 월간 원장 분과 잔여 추정, 원장 밖에서 끝난 실행 수, 중단·비활성화 요청 여부, 다음 달 승인 상태. 성공 시 서버 사양과 공인 IP·미할당 상태도 표시합니다.
- GitHub 알림(**Settings → Notifications → Actions**)은 예약 실행의 성공·오류 푸시를 보장하지 않습니다. 확실한 알림이 필요하면 Telegram을 설정하세요. 전송에 실패해도 OCI 작업을 반복하지 않습니다. [Workflow 알림 범위](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs)
- 결과가 모호하거나 상태 파일 쓰기가 실패한 경우, 기존 Job을 식별할 때까지 `pending`을 지우지 마세요.

## 검증과 API

```bash
python -m pip install -r requirements.txt PyYAML==6.0.3
python -m unittest discover -s tests -v
actionlint
```

| 테스트 파일 | 범위 |
| --- | --- |
| `tests/test_oci_retry.py` | 공통 OCI 안전성(`PlanTests`, `AuthenticationTests`, `OrchestrationTests`, `ReadOnlyCheckTests`)과 GitHub 전용(`EntryPoint`, `ScheduleAndReminder`, `LedgerAndStop`, `GitHubRoundTrip`, `ScheduleExpression`, `Workflow`) |
| `tests/test_cost_guard.py` | 월 승인·원장·무료 한도 |
| `tests/test_micro_oci_safety.py` | 공통 `OrchestrationTests`를 AMD Micro 실행기로 재실행, 실행당 Plan·Apply 1회 제한, 전환 안전장치, Instance Principal, 429 backoff |
| `tests/test_local_state.py` | LocalState 전용: 원자적 저장·fsync, 손상, 디스크 부족, SIGKILL, flock |
| `tests/test_micro_retry.py` | AMD Micro 실행기 전체 흐름(실제 상태 파일, 가짜 OCI·Telegram) |
| `tests/test_deploy.py` | systemd 단위(`systemd-analyze verify`), 설치 스크립트 반복 실행, cloud-init, shellcheck |

`systemd-analyze`·`shellcheck`가 없으면 해당 테스트는 건너뜁니다. 설치 스크립트 테스트는 root가 필요하며, 실제 가상환경 생성 테스트는 `OCI_RETRY_INSTALL_VENV_TEST=1`일 때만 실행됩니다.

- Resource Manager SDK `get_stack`, `list_jobs`, `get_job`, `create_job`, `get_stack_tf_config`, `get_job_tf_config`, `get_job_tf_plan`, `get_job_logs_content`, `get_stack_tf_state`. Apply는 `ApplyJobOperationDetails(execution_plan_strategy="FROM_PLAN_JOB_ID", execution_plan_job_id=…)`를 사용합니다. [Resource Manager SDK](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/resource_manager/client/oci.resource_manager.ResourceManagerClient.html)
- Identity `list_region_subscriptions`, `list_availability_domains`, `list_compartments`. Compute `list_instances`, `get_image`, `list_boot_volume_attachments`, `list_vnic_attachments`. Block Storage `list_volumes`, `list_boot_volumes`, `get_boot_volume`. Virtual Network `get_subnet`, `get_vnic`.
- PEM은 전용 단계 환경에서 SDK 서명자에 메모리로 전달합니다. 인증 파일·Artifacts·원본 OCI 오류 출력은 발생하지 않습니다. GitHub API에는 상태와 GitHub 토큰만 전달되며 선택적 Telegram에는 해당 토큰과 상태 코드만 전달됩니다. 등록된 OCI 인증과 실계정의 JSON Plan, ZIP 해시, 서비스 호환성은 이 테스트에서 확인되지 않았습니다.
- GitHub API: 상태 파일 `contents` 읽기·쓰기, 이 Workflow의 실행 목록 읽기(`actions: read`), 비활성화(`stop-schedule` Job의 `actions: write`). 선택적 Telegram에는 위 네 종류의 안내만 전달됩니다.
