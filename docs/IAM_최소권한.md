# OCI IAM 최소 권한 (복사용 초안 — 적용은 사용자 승인 뒤)

> 상태: 초안(12-07 사용자 검토 반영). 실제 OCI 계정에서 적용·시험하지 않았다 (NOT_RUN). 정책 문법은 Oracle 공식 [Resource Manager 정책 참조](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/resourcemanagerpolicyreference.htm) 기준. 적용하면 권한 확대이므로 승인 필요.
> 자리표시자: `<GROUP>` 자동화 그룹, `<STACK_COMP>` Stack 전용 구획 이름, `<STACK_OCID>` Stack OCID(`ocid1.ormstack...`), `<TARGET_COMP>` 인스턴스가 만들어지는 구획.

## 1. 새로 필요한 것
| 목적 | 권한 | 비고 |
|---|---|---|
| 크기 변수 변경 | `ORM_STACK_UPDATE` | 동사로는 `manage orm-stacks` 에만 들어 있음 → `request.permission` 조건으로 UPDATE 하나만 허용 |
| 용량 보고서(선택·기본 꺼짐) | `COMPUTE_CAPACITY_REPORT_CREATE` | 루트(테넌시) 구획 필요 |

## 2. 정책문 (복사용)
```
# Stack 읽기·사용: Stack 전용 구획 + KIX 로 제한 (orm-stacks 의 target.stack.id 는 공식 확인 안 됨 → 전용 구획이 경계)
Allow group <GROUP> to read orm-stacks in compartment <STACK_COMP> where request.region = 'kix'
Allow group <GROUP> to use orm-stacks in compartment <STACK_COMP> where request.region = 'kix'

# 새로 추가: UpdateStack 에 ORM_STACK_UPDATE 하나만. 생성·삭제·이동은 허용되지 않음
Allow group <GROUP> to manage orm-stacks in compartment <STACK_COMP> where all {request.region = 'kix', request.permission = 'ORM_STACK_UPDATE', request.operation = 'UpdateStack'}

# Job 읽기
Allow group <GROUP> to read orm-jobs in compartment <STACK_COMP> where all {request.region = 'kix', target.stack.id = '<STACK_OCID>'}

# Job 생성: 대상 Stack ID + CreateJob + PLAN/APPLY 만 (DESTROY 등 불허)
Allow group <GROUP> to manage orm-jobs in compartment <STACK_COMP> where all {request.region = 'kix', target.stack.id = '<STACK_OCID>', request.operation = 'CreateJob', any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}}

# Job 취소 (필요할 때만): 대상 Stack 의 Job 만
Allow group <GROUP> to manage orm-jobs in compartment <STACK_COMP> where all {request.region = 'kix', target.stack.id = '<STACK_OCID>', request.operation = 'CancelJob'}

# 선택(보류, 기본 꺼짐): 용량 보고서
Allow group <GROUP> to manage compute-capacity-reports in tenancy where all {request.region = 'kix', request.permission = 'COMPUTE_CAPACITY_REPORT_CREATE'}
```
- 공식 문서로 확인된 것(사용자 검토 12-07): `request.permission` 조건, orm-jobs 의 `target.stack.id`·`target.job.operation`, 리소스 이름 `compute-capacity-reports`, 권한 `COMPUTE_CAPACITY_REPORT_CREATE`. orm-stacks 의 `target.stack.id` 는 확인 안 됨 → 쓰지 않고 전용 구획으로 제한.
- `request.operation` 조건이 `UpdateStack`·`CreateJob`·`CancelJob` 이름과 정확히 맞는지는 적용 때 콘솔 정책 빌더로 한 번 확인한다. 안 맞으면 해당 조건만 빼고 나머지 조건은 유지.
- 불허로 남는 것: Stack 생성·삭제·이동, Destroy Job, 상태 가져오기, 다른 Stack(Job), 다른 리전.

### Destroy 차단 ≠ 리소스 삭제 차단
- **Destroy Job 차단**: 위 정책의 PLAN/APPLY 조건이 한다(IAM).
- **리소스 삭제 차단**은 별개다. APPLY 는 사용자 권한으로 리소스를 바꾸므로, Plan 에 삭제·교체가 들어 있으면 이론상 가능하다. 막는 곳: ① 코드의 Plan 검증(생성 1개 외 변경·삭제·교체 거부, 시험 있음) ② 사용자에게 삭제 권한을 주지 않는 것(대상 구획에 필요한 만큼만, 위 3절). IAM 만으로는 둘이 겹치지 않는다.
- **위험한 삭제 요청으로 권한을 시험하지 않는다.** 시험은 읽기 요청(GetStack, GetJob)과 정책 문장 검토로만 한다.

## 3. 반드시 알아둘 것 (범위 밖 권한)
- ORM Apply 는 **Job 을 만든 사용자의 권한**으로 리소스를 만든다. 그래서 같은 사용자에게 `<TARGET_COMP>` 에서 인스턴스·부트 볼륨·VNIC 생성 권한(예: `manage instance-family`, `use virtual-network-family`, `manage volume-family`)이 이미 있어야 한다. 이건 이 문서의 새 권한이 아니라 기존 권한이며 범위를 줄이려면 `<TARGET_COMP>`·`request.region = 'kix'` 로 제한한다 (확인 필요).
- 읽기 점검에 쓰는 기존 권한(스크립트 호출 기준): 테넌시 구획·AD·구독 리전 조회, 전체 구획 인스턴스 목록, 볼륨·부트 볼륨 목록, 서브넷·VNIC·이미지 조회. 모두 `inspect`/`read` 면 충분하다 (`manage` 불필요).

## 4. 기존 광범위 권한과 중복 점검
1. 콘솔 Identity & Security > Domains > (도메인) > User management 에서 자동화 사용자의 **그룹 목록** 확인. `Administrators` 또는 `*-admin` 그룹에 있으면 위 최소 정책은 의미가 없다 → 사용자를 전용 그룹으로 옮긴다.
2. 정책 전수 검색 (Cloud Shell):
   ```bash
   oci iam policy list --compartment-id <TENANCY_OCID> --all --query 'data[].{n:name,s:statements}' > /tmp/policies.json
   grep -n -i -E "<GROUP>|orm-|resource-manager|manage all-resources|manage instance-family" /tmp/policies.json
   ```
   하위 구획 정책도 포함하려면 구획마다 반복하거나 `--compartment-id-in-subtree true` 가 있는 목록 명령을 쓴다.
3. 겹치는 것(`manage all-resources`, `manage orm-family`, `manage orm-stacks`/`orm-jobs` 무조건 허용)이 있으면 승인 후 **제거하거나 위 조건 달린 문장으로 교체**한다. 제거 전에 현재 정책을 복사해 둔다(되돌리기).
4. 적용 뒤 확인은 읽기 요청(GetStack·GetJob)이 성공하는지만 본다. 금지 동작(삭제·Destroy·다른 Stack 변경)을 일부러 보내 시험하지 않는다.

## 5. 동시성 보호 (ETag)
- 코드 반영됨: Stack 변수 변경 때 `get_stack` 의 ETag 를 `If-Match` 로 보낸다. 읽은 뒤 누가 Stack 을 바꿨으면 OCI 가 거부(412)하고 자동화는 안전하게 멈춘다. 변경 직후에는 변수를 다시 읽어 계획한 크기와 같은지 확인한다.
- Apply 직전에는 구성 해시와 Stack 변수를 다시 확인한다 (기존).
