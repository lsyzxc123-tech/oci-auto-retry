# 1 OCPU / 6 GB 대체 Stack

2/12 Apply가 용량 부족으로 끝난 실행에서, 같은 실행 안에 1/6 Plan·Apply를 이어서 냅니다.
이 Stack이 없으면 아무 일도 하지 않습니다(기존 동작 그대로).

## 만드는 법 (콘솔, 1회, 무료)
1. OCI 콘솔 → 개발자 서비스 → Resource Manager → 스택 → **스택 생성**.
2. **내 구성** → `main.tf` 파일 하나만 올립니다(이 폴더의 파일, 수정 금지. 서버가 바이트 단위로 비교).
3. 이름 **`ai-media-a1-small`** (정확히). 구획은 기존 Stack `ai-media-group`과 **같은 구획**.
4. 변수: `compartment_ocid`·`tenancy_ocid`·`region`은 자동. **`ssh_public_key`** 에 기존 Stack과 같은 공개 키를 붙여 넣습니다
   (기존 Stack → Terraform 구성 다운로드 → `main.tf`의 `ssh_authorized_keys` 값과 같아야 함. 다르면 Plan 검증에서 막힘).
5. 마지막 화면의 **적용 실행(Run apply)은 체크하지 않습니다.** 만들기만 합니다. Plan·Apply는 서버가 냅니다.

## 서버 동작
- 다음 실행부터 서버가 같은 구획에서 이름이 정확히 `ai-media-a1-small`인 ACTIVE Stack 1개를 찾습니다(0개·2개 이상이면 쓰지 않음).
- 구성은 `main.tf` 한 파일이고 sha256이 코드의 `SMALL_MAIN_TF_SHA256`과 같아야 합니다(Plan 전·후 모두 확인).
- Plan 검증: 인스턴스 1개 생성만, 1 OCPU / 6 GB / 부트 100 GB, 기존 Subnet·AD·구획·SSH 키 해시가 2/12 대상과 같음,
  Stack이 관리하는 다른 리소스 없음, 이미지는 Osaka의 Canonical Ubuntu 24.04 Minimal aarch64(이름·상태를 API로 확인).
- 비용 확인: A1 인스턴스가 하나라도 있으면 신청하지 않음, 블록 스토리지 합계 + 100 GB ≤ 200 GB, 월 OCPU·GB 시간 한도.
- 상태 파일은 `/var/lib/oci-retry/small/state.json`(따로). 1/6 Apply 결과가 불확실하면 그동안 2/12 요청을 내지 않음(`SMALL_IN_PROGRESS`).
- 1/6 성공 → 전체 HALT `SUCCESS`(2/12 재시도도 끝). 1/6 쪽 치명 오류 → 1/6만 꺼짐(`SMALL_OFF` 알림 1회), 2/12는 계속.
- 끄기: env 파일 `OCI_RETRY_SMALL=0`, 또는 Stack 삭제.
- 권한 추가 없음: 기존 정책의 `use orm-stacks`(구획)와 `manage orm-jobs`(PLAN·APPLY만)로 충분.
