#!/usr/bin/env bash
# OCI Cloud Shell 에서 한 번 실행하는 읽기 전용 백업·점검 스크립트 (OCI 인증은 Cloud Shell 이 이미 가짐).
# 사용: bash cloudshell_backup.sh <STACK_OCID>
# 결과는 Cloud Shell 홈의 ~/oci-backup-<날짜>/ 에만 저장한다. GitHub 등 외부로 올리지 않는다.
set -euo pipefail
STACK="${1:?사용: cloudshell_backup.sh <STACK_OCID>}"
T="${OCI_TENANCY:-$(oci iam compartment list --all --compartment-id-in-subtree false --query 'data[0]."compartment-id"' --raw-output)}"
D=~/oci-backup-$(date +%Y%m%d-%H%M)
mkdir -p "$D" && chmod 700 "$D" && cd "$D"
echo "== 정책 (루트 + 하위 구획)"
oci iam policy list -c "$T" --all > policies-root.json
for C in $(oci iam compartment list -c "$T" --compartment-id-in-subtree true --access-level ANY --all --query 'data[?"lifecycle-state"==`ACTIVE`].id' --raw-output | tr -d '[]," '); do
  oci iam policy list -c "$C" --all > "policies-$(echo "$C" | tail -c 9).json"
done
echo "== Stack 정보·구성 ZIP·Terraform 상태"
oci resource-manager stack get --stack-id "$STACK" > stack.json
oci resource-manager stack get-stack-tf-config --stack-id "$STACK" --file stack-config.zip
oci resource-manager stack get-stack-tf-state --stack-id "$STACK" --file terraform.tfstate
echo "== 겹치는 광범위 정책 후보 (원문은 위 파일)"
grep -h -i -o -E "[^\"]*(all-resources|orm-family|orm-stacks|orm-jobs|manage instance-family)[^\"]*" policies-*.json | sort -u || true
echo "== 기존 인스턴스·볼륨 (무료 한도·중복 점검)"
oci search resource structured-search --query-text "query instance resources where lifecycleState != 'TERMINATED'" \
  --query 'data.items[].{name:"display-name",state:"lifecycle-state"}' --output table || true
oci search resource structured-search --query-text "query volume, bootvolume resources where lifecycleState != 'TERMINATED'" \
  --query 'data.items[].{type:"resource-type",name:"display-name"}' --output table || true
echo "== Resource Manager 한도·quota (읽기 전용, 동시 Job 한도 확인)"
oci limits value list -c "$T" --service-name resource-manager --all \
  --query 'data[].{name:name,value:value,scope:"scope-type"}' --output table 2>&1 | head -20 || true
# 테넌시·리전 전체 동시 Job 한도와 잔여량(진단 로그의 active_jobs 는 Stack 별 값이라 이것과 다르다)
oci limits resource-availability get --service-name resource-manager --limit-name concurrent-job-count \
  -c "$T" --availability-domain "" 2>&1 | head -12 || oci limits resource-availability get \
  --service-name resource-manager --limit-name concurrent-job-count -c "$T" 2>&1 | head -12 || true
oci limits quota list -c "$T" --all --query 'data[].{name:name,state:"lifecycle-state"}' --output table 2>&1 | head -20 || true
oci resource-manager job list --stack-id "$STACK" --all --query 'data[?"lifecycle-state"==`IN_PROGRESS` || "lifecycle-state"==`ACCEPTED`].id' 2>&1 | head -5 || true
echo "== 구성 점검·해시 (공개 저장소의 오프라인 도구)"
git clone -q --depth 1 https://github.com/lsyzxc123-tech/oci-auto-retry.git repo
python3 repo/scripts/prepare_target.py stack-config.zip || true  # ssh_sha256 은 인스턴스에 쓸 공개 키 파일로 따로 계산
chmod 600 ./* 2>/dev/null || true
echo "완료: $D (이 폴더는 외부에 올리지 말 것). 위 'config_problems'·해시 출력만 Claude 에게 붙여 줘."
