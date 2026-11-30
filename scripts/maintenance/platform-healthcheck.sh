#!/usr/bin/env bash
# Home/Oracle container health gate and timer-owned incident observations.
set -euo pipefail

PLATFORM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "${PLATFORM_DIR}/scripts/lib/platform-env.sh"
source "${PLATFORM_DIR}/scripts/lib/alert.sh"

DRY_RUN=0
GATE_ONLY=0
ORACLE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --gate-only) GATE_ONLY=1 ;;
    --oracle) ORACLE=1 ;;
    *) echo "Usage: $0 [--dry-run|--gate-only] [--oracle]" >&2; exit 2 ;;
  esac
done

EXPECTED=(
  adguard cloudflared crawl4ai crowdsec
  homeassistant
  immich-machine-learning immich-postgres immich-redis immich-server
  mcp-academic-papers mcp-crawl4ai mcp-intervals mcp-searxng
  ollama
  paperless paperless-postgres paperless-redis scrutiny searxng
  traefik vaultwarden wireguard-home
)
OPTIONAL=(mcp-paperless)
ORACLE_EXPECTED=(wireguard-oracle oracle-traefik crowdsec-oracle)
scope=home
if [[ $ORACLE -eq 1 ]]; then
  scope=oracle
  EXPECTED=("${ORACLE_EXPECTED[@]}")
  OPTIONAL=()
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
    exec 8>>/run/lock/qacey-oracle-deploy.lock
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
  elif load_platform_env "$PLATFORM_DIR"; then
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
  for name in "${EXPECTED[@]}" "${OPTIONAL[@]}"; do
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

for name in "${OPTIONAL[@]}"; do
  status="${STATUS[$name]:-}"
  if [[ -z "$status" || "$status" == Exited\ \(0\)* || "$status" == Created* ]]; then
    sample "container.$name" unknown "$name is optional and not running."
    continue
  fi
  check_status "$name" "$status"
done

finish_incidents
if [[ ${#problems[@]} -eq 0 ]]; then exit 0; fi
printf '%s\n' "${problems[@]}"
[[ $DRY_RUN -eq 1 ]] && exit 0
exit 1
