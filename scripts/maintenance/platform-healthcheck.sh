#!/usr/bin/env bash
# Home/Oracle container health gate and timer-owned incident observations.
set -euo pipefail

PLATFORM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "${PLATFORM_DIR}/scripts/lib/platform-env.sh"
source "${PLATFORM_DIR}/scripts/lib/alert.sh"
# shellcheck source=scripts/lib/deploy-control.sh
source "${PLATFORM_DIR}/scripts/lib/deploy-control.sh"

DRY_RUN=0
GATE_ONLY=0
ORACLE=0
DEPLOYMENT_SNAPSHOT=0
SNAPSHOT_EXPECTED=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --gate-only) GATE_ONLY=1 ;;
    --oracle) ORACLE=1 ;;
    --deployment-snapshot) DEPLOYMENT_SNAPSHOT=1 ;;
    --expected-service)
      shift
      [[ $# -gt 0 && "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
        echo "ERROR: --expected-service requires a valid Compose service" >&2
        exit 2
      }
      SNAPSHOT_EXPECTED+=("$1")
      ;;
    *)
      echo "Usage: $0 [--dry-run|--gate-only] [--oracle] [--deployment-snapshot [--expected-service NAME]...]" >&2
      exit 2
      ;;
  esac
  shift
done

DECLARED_SERVICES=(
  adguard cloudflared crowdsec
  homeassistant
  immich-machine-learning immich-postgres immich-redis immich-server
  mcp-academic-papers
  paperless paperless-postgres paperless-redis scrutiny
  traefik vaultwarden wireguard-home
  mcp-paperless
)
ORACLE_EXPECTED=(wireguard-oracle oracle-traefik crowdsec-oracle)
EXPECTED=()
scope=home
if [[ $ORACLE -eq 1 ]]; then
  [[ $DEPLOYMENT_SNAPSHOT -eq 0 && ${#SNAPSHOT_EXPECTED[@]} -eq 0 ]] || {
    echo "ERROR: deployment snapshot options are not valid for Oracle health checks" >&2
    exit 2
  }
  scope=oracle
  EXPECTED=("${ORACLE_EXPECTED[@]}")
elif [[ $DEPLOYMENT_SNAPSHOT -eq 1 ]]; then
  EXPECTED=("${SNAPSHOT_EXPECTED[@]}")
elif [[ ${#SNAPSHOT_EXPECTED[@]} -gt 0 ]]; then
  echo "ERROR: --expected-service requires --deployment-snapshot" >&2
  exit 2
else
  qacey_validate_deploy_control || exit 1
  if qacey_deployment_is_held; then
    echo "Healthcheck deferred: authorized deployment hold is active"
    exit 0
  fi
  qacey_load_desired_services EXPECTED || exit 1

  declare -A declared=()
  for name in "${DECLARED_SERVICES[@]}"; do declared["$name"]=1; done
  for name in "${EXPECTED[@]}"; do
    if [[ -z "${declared[$name]+x}" ]]; then
      echo "CONTROL_ERROR: desired service is not declared by this platform revision: $name"
      exit 1
    fi
  done
fi

MONITOR=0
LOCKED=0
if [[ $DRY_RUN -eq 0 && $GATE_ONLY -eq 0 && $EUID -eq 0 ]]; then
  MONITOR=1
  # Hold the same lock as deployment while observing/recording state. Do
  # not wait behind maintenance or hold this lock while SMTP is in flight.
  if [[ $ORACLE -eq 1 ]]; then
    [[ -f "$PLATFORM_DIR/.env.oracle" ]] || { echo "Oracle configuration missing" >&2; exit 1; }
    umask 077
    exec 8>>/run/qacey-oracle-deploy.lock
    LOCKED=1
  elif [[ -f /run/lock/qacey-deploy.lock && ! -L /run/lock/qacey-deploy.lock ]]; then
    exec 8</run/lock/qacey-deploy.lock
    LOCKED=1
  fi
  if [[ $LOCKED -eq 1 ]] && ! flock -n -x 8; then
    echo "Healthcheck deferred: deployment holds lifecycle lock"
    exit 0
  fi
fi

samples=()
sample() {
  if [[ $MONITOR -eq 1 ]]; then
    samples+=("$scope.$1" "$2" "$3")
  fi
}

finish_incidents() {
  if [[ $MONITOR -eq 0 ]]; then return 0; fi
  if [[ ${#samples[@]} -gt 0 ]]; then
    /usr/bin/python3 -I -B "$PLATFORM_DIR/scripts/lib/incident.py" --queue-only --batch "${samples[@]}" ||
      echo "Container incident recording failed; retry next observation" >&2
  fi
  if [[ $LOCKED -eq 1 ]]; then
    flock -u 8
    exec 8>&-
  fi
  # Mail is outside lifecycle admission. Both scopes share the durable
  # transition implementation but have independent keys and host databases.
  if [[ $ORACLE -eq 1 ]]; then
    /usr/bin/timeout --kill-after=5s 90s /usr/bin/python3 -I -B "$PLATFORM_DIR/scripts/lib/incident.py" --flush oracle. ||
      echo "Oracle incident delivery deferred" >&2
  else
    if [[ -f /etc/libvirt/qacey-kiro-vm/monitor-enabled ]]; then
      /usr/bin/python3 -I -B "$PLATFORM_DIR/scripts/maintenance/kiro-vm-health.py" ||
        echo "Kiro maintenance incident recording failed; retry next observation" >&2
    fi
    if ! load_platform_env "$PLATFORM_DIR"; then return 0; fi
    /usr/bin/timeout --kill-after=5s 90s /usr/bin/python3 -I -B "$PLATFORM_DIR/scripts/lib/incident.py" --flush home. ||
      echo "Home incident delivery deferred" >&2
    if [[ -f /var/lib/qacey-dev-deploy/watchdog-incidents.sqlite ]]; then
      /usr/bin/timeout --kill-after=5s 90s /usr/bin/python3 -I -B "$PLATFORM_DIR/scripts/maintenance/watchdog_notify.py" ||
        echo "Watchdog incident mail delivery deferred; retained for retry" >&2
    fi
  fi
}

declare -A STATUS=()
if ! docker_output="$(docker ps -a --format $'{{.Names}}\t{{.Status}}' 2>&1)"; then
  printf '%s\n' "DOCKER_ERROR: ${docker_output:-docker ps failed}"
  sample docker-inspection failed "Local Docker inspection failed; inspect the daemon."
  for name in "${EXPECTED[@]}"; do
    [[ -n "$name" ]] && sample "container.$name" unknown "Docker inspection unavailable."
  done
  finish_incidents
  [[ $DRY_RUN -eq 1 ]] && exit 0
  exit 1
fi
sample docker-inspection healthy "Local Docker inspection succeeded."

while IFS=$'\t' read -r name status; do
  [[ -n "$name" ]] && STATUS["$name"]="$status"
done <<< "$docker_output"

problems=()
check_status() {
  local name="$1" status="$2" before="${#problems[@]}"
  if [[ "$status" == *"unhealthy"* ]]; then
    problems+=("UNHEALTHY: $name ($status)")
  elif [[ "$status" == Restarting* ]]; then
    problems+=("RESTARTING: $name ($status)")
  elif [[ "$status" != Up* ]]; then
    problems+=("DOWN: $name ($status)")
  fi
  if [[ ${#problems[@]} -gt $before ]]; then
    sample "container.$name" failed "${problems[-1]}"
  elif [[ "$status" == *"health: starting"* ]]; then
    sample "container.$name" unknown "$name is starting; readiness not confirmed."
  else
    sample "container.$name" healthy "$name is up."
  fi
}

for name in "${EXPECTED[@]}"; do
  status="${STATUS[$name]:-}"
  if [[ -z "$status" ]]; then
    problems+=("MISSING: $name")
    sample "container.$name" failed "Missing expected container: $name"
  else
    check_status "$name" "$status"
  fi
done

finish_incidents
if [[ ${#problems[@]} -eq 0 ]]; then exit 0; fi
printf '%s\n' "${problems[@]}"
[[ $DRY_RUN -eq 1 ]] && exit 0
exit 1
