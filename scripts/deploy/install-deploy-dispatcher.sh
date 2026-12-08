#!/usr/bin/env bash
# Install the allowlisted dispatcher and its sudoers rules.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
SOURCE="${SCRIPT_DIR}/homeserver-deploy"
TARGET="/usr/local/sbin/homeserver-deploy"
SUDOERS="/etc/sudoers.d/qacey-deploy"
LOG_FILE="/var/log/qacey-deploy.log"
LOCK_RULE="/etc/tmpfiles.d/qacey-deploy-lock.conf"
CONTROL_DIR="/etc/qacey-deploy"
DESIRED_SERVICES_FILE="${CONTROL_DIR}/desired-services"

id github-runner >/dev/null 2>&1 || {
  echo "Create the github-runner user first with install-github-runner.sh" >&2
  exit 1
}
id buhagiar >/dev/null 2>&1 || {
  echo "Missing host user: buhagiar" >&2
  exit 1
}

SYSTEMCTL="$(command -v systemctl)"
[[ -n "$SYSTEMCTL" ]] || {
  echo "systemctl not found" >&2
  exit 1
}

if [[ -L "$CONTROL_DIR" || ( -e "$CONTROL_DIR" && ! -d "$CONTROL_DIR" ) ]]; then
  echo "ERROR: deployment control path is not a real directory: $CONTROL_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0755 "$CONTROL_DIR"
if [[ ! -e "$DESIRED_SERVICES_FILE" && ! -L "$DESIRED_SERVICES_FILE" ]]; then
  running_services="$(docker ps \
    --filter label=com.docker.compose.project=qacey-platform \
    --filter status=running \
    --format '{{.Label "com.docker.compose.service"}}')" || {
      echo "ERROR: cannot snapshot running services for initial deployment desired state" >&2
      exit 1
    }
  desired_tmp="$(mktemp)"
  trap 'rm -f "$desired_tmp"' EXIT
  while IFS= read -r service; do
    [[ -n "$service" ]] || continue
    [[ "$service" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
      echo "ERROR: running container has an invalid Compose service label" >&2
      exit 1
    }
    printf '%s\n' "$service" >> "$desired_tmp"
  done <<< "$running_services"
  LC_ALL=C sort -u -o "$desired_tmp" "$desired_tmp"
  install -o root -g root -m 0644 "$desired_tmp" "$DESIRED_SERVICES_FILE"
  rm -f "$desired_tmp"
  trap - EXIT
fi

# shellcheck source=scripts/lib/deploy-control.sh
source "${PLATFORM_DIR}/scripts/lib/deploy-control.sh"
qacey_validate_deploy_control

install -o root -g root -m 0755 "$SOURCE" "$TARGET"
sed -i "s|__PLATFORM_DIR__|${PLATFORM_DIR}|g" "$TARGET"

cat > "$SUDOERS" <<EOF
github-runner ALL=(root) NOPASSWD: ${TARGET}
buhagiar ALL=(root) NOPASSWD: ${SYSTEMCTL} start qacey-db-backup.service
EOF
chmod 0440 "$SUDOERS"
visudo -cf "$SUDOERS"

install -o root -g root -m 0644 "${PLATFORM_DIR}/infrastructure/deploy/qacey-deploy-lock.conf" "$LOCK_RULE"
systemd-tmpfiles --create "$LOCK_RULE"

touch "$LOG_FILE"
chown buhagiar:buhagiar "$LOG_FILE"
chmod 0640 "$LOG_FILE"

echo "Installed ${TARGET}"
echo "Installed ${SUDOERS}"
echo "Prepared or validated ${DESIRED_SERVICES_FILE} (existing state preserved)"
echo "Prepared ${LOG_FILE} and deployment lock via ${LOCK_RULE}"
