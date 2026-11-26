#!/usr/bin/env bash
# Idempotent installer for the OCI ARM retry runner on the AMD Micro server.
#
#   sudo ./deploy/install.sh
#
# Safe to run again: existing configuration and state are never overwritten, and the
# retry timer (oci-retry.timer) is never enabled, started, disabled or stopped here.
# Enable it explicitly with: sudo oci-retryctl enable --github-disabled
set -euo pipefail
umask 022

# Test hooks: install under a scratch root with a fake systemctl.
ROOT="${OCI_RETRY_ROOT:-}"
SVC_USER="${OCI_RETRY_USER:-oci-retry}"
SYSTEMCTL="${OCI_RETRY_SYSTEMCTL:-systemctl}"
PYTHON="${OCI_RETRY_PYTHON:-python3}"
SKIP_VENV="${OCI_RETRY_SKIP_VENV:-0}"

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PREFIX="$ROOT/opt/oci-retry"
ETC="$ROOT/etc/oci-retry"
STATE="$ROOT/var/lib/oci-retry"
UNITS="$ROOT/etc/systemd/system"
SBIN="$ROOT/usr/local/sbin"
UNIT_FILES=(oci-retry.service oci-retry.timer oci-retry-check.service
            oci-retry-heartbeat.service oci-retry-heartbeat.timer)
APP_FILES=(scripts/oci_retry.py scripts/cost_guard.py scripts/local_state.py
           scripts/micro_retry.py requirements.txt deploy/README.md deploy/oci-retryctl)

log() { printf '[install] %s\n' "$*"; }
die() { printf '[install] 오류: %s\n' "$*" >&2; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "sudo ./deploy/install.sh 로 실행하세요"
for file in "${APP_FILES[@]}" "${UNIT_FILES[@]/#/deploy/}" deploy/env.example; do
  [[ -f "$SRC/$file" ]] || die "저장소 파일 없음: $file"
done
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Python 3.10 이상 필요"

# 1. Service account without login or home directory.
if ! id -u "$SVC_USER" >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /var/lib/oci-retry \
    --shell /usr/sbin/nologin "$SVC_USER"
  log "서비스 계정 생성: $SVC_USER"
fi

# 2. Directories and the lock. A run holding the lock makes the installer stop here, and the
#    held lock makes any run that starts during installation skip itself.
install -d -m 0755 -o root -g root "$PREFIX" "$PREFIX/releases" "$PREFIX/venvs" "$UNITS" "$SBIN"
install -d -m 0750 -o root -g "$SVC_USER" "$ETC"
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$STATE"
if [[ ! -e "$STATE/lock" ]]; then
  install -m 0600 -o "$SVC_USER" -g "$SVC_USER" /dev/null "$STATE/lock"
fi
exec 9<>"$STATE/lock"
flock -n 9 || die "재시도 실행 중입니다. 끝난 뒤 다시 실행하세요"
if [[ -z "$ROOT" ]] && "$SYSTEMCTL" is-active --quiet oci-retry.service; then
  die "oci-retry.service 실행 중입니다. 끝난 뒤 다시 실행하세요"
fi

# 3. Content-addressed release: the same files always map to the same directory.
release_id="$(cd "$SRC" && sha256sum "${APP_FILES[@]}" | sha256sum | cut -c1-12)"
release="$PREFIX/releases/$release_id"
if [[ ! -f "$release/.complete" ]]; then
  rm -rf "$release"
  stage="$(mktemp -d "$PREFIX/releases/.stage.XXXXXX")"
  for file in "${APP_FILES[@]}"; do
    install -D -m 0644 -o root -g root "$SRC/$file" "$stage/$file"
  done
  chmod 0755 "$stage" "$stage/scripts" "$stage/deploy"
  git -c safe.directory="$SRC" -C "$SRC" rev-parse HEAD > "$stage/COMMIT" 2>/dev/null ||
    echo unknown > "$stage/COMMIT"
  chmod 0644 "$stage/COMMIT"
  touch "$stage/.complete"
  mv -T "$stage" "$release"
  log "릴리스 설치: $release_id"
else
  log "릴리스 유지: $release_id"
fi

# 4. Python environment keyed by requirements and interpreter; rebuilt only when they change.
if [[ "$SKIP_VENV" != 1 ]]; then
  venv_id="$( { sha256sum "$release/requirements.txt"; "$PYTHON" -VV; } | sha256sum | cut -c1-12)"
  venv="$PREFIX/venvs/$venv_id"
  if [[ ! -f "$venv/.complete" ]]; then
    rm -rf "$venv"
    log "Python 가상환경 생성(수 분 소요): $venv_id"
    "$PYTHON" -m venv "$venv"
    "$venv/bin/python" -m pip install --quiet --no-cache-dir --disable-pip-version-check \
      --require-virtualenv -r "$release/requirements.txt"
    "$venv/bin/python" -I -c 'import oci' || die "OCI SDK 설치 확인 실패"
    touch "$venv/.complete"
  else
    log "Python 가상환경 유지: $venv_id"
  fi
  ln -sfn "venvs/$venv_id" "$PREFIX/.venv.new" && mv -Tf "$PREFIX/.venv.new" "$PREFIX/venv"
fi
ln -sfn "releases/$release_id" "$PREFIX/.current.new" && mv -Tf "$PREFIX/.current.new" "$PREFIX/current"

# 5. Configuration: created once from templates, never overwritten; permissions enforced.
if [[ ! -e "$ETC/env" ]]; then
  install -m 0600 -o root -g root "$SRC/deploy/env.example" "$ETC/env"
  log "생성: $ETC/env (편집 필요)"
fi
if [[ ! -e "$ETC/target.json" ]]; then
  printf '{}\n' > "$ETC/target.json"
  log "생성: $ETC/target.json (편집 필요)"
fi
if [[ ! -e "$ETC/approval.json" ]]; then
  printf '[]\n' > "$ETC/approval.json"
fi
chown root:root "$ETC/env"
chmod 0600 "$ETC/env"
for file in target.json approval.json activation.json; do
  if [[ -e "$ETC/$file" ]]; then
    chown "root:$SVC_USER" "$ETC/$file"
    chmod 0640 "$ETC/$file"
  fi
done

# 6. State: initialised once. An existing file, even a corrupt one, is left untouched.
if [[ ! -e "$STATE/state.json" ]]; then
  printf '{"version": 1}\n' > "$STATE/.state.json.install"
  chown "$SVC_USER:$SVC_USER" "$STATE/.state.json.install"
  chmod 0600 "$STATE/.state.json.install"
  mv -n "$STATE/.state.json.install" "$STATE/state.json"
  log "상태 파일 초기화"
fi

# 7. Units and the operator command, replaced only when their content changed.
changed=0
for unit in "${UNIT_FILES[@]}"; do
  if ! cmp -s "$SRC/deploy/$unit" "$UNITS/$unit"; then
    install -m 0644 -o root -g root "$SRC/deploy/$unit" "$UNITS/$unit"
    changed=1
  fi
done
if ! cmp -s "$SRC/deploy/oci-retryctl" "$SBIN/oci-retryctl"; then
  install -m 0755 -o root -g root "$SRC/deploy/oci-retryctl" "$SBIN/oci-retryctl"
fi
if [[ -z "$ROOT" ]] && command -v systemd-analyze >/dev/null; then
  (cd "$UNITS" && systemd-analyze verify "${UNIT_FILES[@]}") || die "systemd 설정 검증 실패"
fi
if [[ "$changed" == 1 ]]; then
  "$SYSTEMCTL" daemon-reload
fi

# 8. The metadata guard (installed by cloud-init) must now also admit the service account.
"$SYSTEMCTL" try-restart oci-retry-imds-guard.service >/dev/null 2>&1 || true

# 9. The daily heartbeat is local-only and makes no OCI calls, so it is enabled here.
"$SYSTEMCTL" enable --now oci-retry-heartbeat.timer >/dev/null

# 10. Keep the current and two previous releases/environments for rollback.
current_venv="$(readlink "$PREFIX/venv" 2>/dev/null || true)"
for kind in releases venvs; do
  find "$PREFIX/$kind" -mindepth 1 -maxdepth 1 -name '.stage.*' -exec rm -rf {} +
  find "$PREFIX/$kind" -mindepth 1 -maxdepth 1 ! -name '.*' -printf '%T@ %f\n' |
    sort -rn | tail -n +4 | cut -d' ' -f2 | while read -r old; do
    if [[ "$kind/$old" != "releases/$release_id" && "$kind/$old" != "$current_venv" ]]; then
      rm -rf "${PREFIX:?}/$kind/$old"
    fi
  done
done

timer="$("$SYSTEMCTL" is-enabled oci-retry.timer 2>/dev/null || true)"
log "완료 · 릴리스 $release_id · 커밋 $(cut -c1-12 "$release/COMMIT")"
log "재시도 타이머: ${timer:-disabled} (설치 스크립트는 변경하지 않음)"
log "다음: sudo oci-retryctl edit env → edit target → approve → check"
