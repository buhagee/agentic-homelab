#!/usr/bin/env bash
# Deploy a merged main commit with a pre-deploy database dump and health gate.
# Dry run: bash scripts/deploy/auto-deploy.sh --dry-run <sha>
set -euo pipefail

PLATFORM_DIR="${QACEY_DEPLOY_PLATFORM_DIR:-$HOME/projects/qacey-platform}"
LOG_FILE="${QACEY_DEPLOY_LOG:-/var/log/qacey-deploy.log}"
STATE_DIR="${HOME}/.local/state/qacey-deploy"
LOCK_FILE="${QACEY_DEPLOY_LOCK:-/var/lock/qacey-deploy.lock}"
DB_BACKUP_DIR="/mnt/hdd1/qacey/db-backups"
DRY_RUN=0
SHA=""

usage() {
  echo "Usage: $0 [--dry-run] <40-character-sha>" >&2
  exit 2
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage ;;
    *) SHA="$arg" ;;
  esac
done

[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR: invalid 40-character SHA: $SHA" >&2; exit 2; }
[[ -d "$PLATFORM_DIR/.git" ]] || { echo "ERROR: not a git repository: $PLATFORM_DIR" >&2; exit 1; }

cd "$PLATFORM_DIR"
mkdir -p "$STATE_DIR"
FAILED_SHA_FILE="$STATE_DIR/failed-sha"
LAST_GOOD_FILE="$STATE_DIR/last-good"

if [[ "$DRY_RUN" -eq 0 ]]; then
  exec >> "$LOG_FILE" 2>&1
  # Manual dispatch can run before tmpfiles has created the lock.
  saved_umask="$(umask)"
  umask 077
  exec 9>>"$LOCK_FILE"
  umask "$saved_umask"
  if ! flock -n 9; then
    echo "another deploy is running; skipping"
    exit 0
  fi

  # shellcheck source=scripts/lib/deploy-control.sh
  source scripts/lib/deploy-control.sh
  qacey_validate_deploy_control || exit 1
  if qacey_deployment_is_held; then
    echo "Deployment deferred: authorized hold is active at $QACEY_DEPLOY_HOLD_FILE"
    exit 0
  fi
fi

RECOVERING=0
[[ -f "$FAILED_SHA_FILE" ]] && RECOVERING=1

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "ERROR: tracked changes in $PLATFORM_DIR; commit or stash them before deploying" >&2
  exit 1
fi

git fetch --quiet origin main

if ! git cat-file -e "${SHA}^{commit}" 2>/dev/null; then
  echo "ERROR: commit not found: $SHA" >&2
  exit 1
fi

if ! git merge-base --is-ancestor "$SHA" origin/main; then
  echo "ERROR: target $SHA is not on origin/main" >&2
  exit 1
fi

TIP="$(git rev-parse origin/main)"
if [[ "$SHA" != "$TIP" ]]; then
  echo "target $SHA superseded by ${TIP}; skipping"
  exit 0
fi

if git show-ref --verify --quiet refs/heads/main; then
  if ! git merge-base --is-ancestor main "$SHA"; then
    echo "ERROR: local main has commits that are not on origin/main; reconcile before deploying" >&2
    exit 1
  fi
fi

PREVIOUS="$(git rev-parse HEAD)"
if [[ -f "$LAST_GOOD_FILE" ]]; then
  PREVIOUS="$(cat "$LAST_GOOD_FILE")"
fi

CHANGED="$(git diff --name-only "$PREVIOUS" "$SHA")"
STATEFUL=0

if grep -qx 'docker-compose.platform.yml' <<< "$CHANGED"; then
  STATEFUL=1
fi
if grep -qx 'versions.env' <<< "$CHANGED"; then
  VERSION_DIFF="$(git diff -U0 "$PREVIOUS" "$SHA" -- versions.env || true)"
  if grep -Eq '^[+-](IMMICH_VERSION|IMMICH_POSTGRES_VERSION|PAPERLESS_VERSION|POSTGRES_VERSION|REDIS_VERSION|VAULTWARDEN_VERSION|HOMEASSISTANT_VERSION|CROWDSEC_VERSION|ADGUARD_VERSION|WIREGUARD_VERSION)=' <<< "$VERSION_DIFF"; then
    STATEFUL=1
  fi
fi

if [[ "$RECOVERING" -eq 1 ]]; then
  STATEFUL=1
fi

ALREADY_DEPLOYED=0
if [[ -f "$LAST_GOOD_FILE" \
  && "$SHA" == "$(cat "$LAST_GOOD_FILE")" \
  && "$SHA" == "$(git rev-parse HEAD)" \
  && "$RECOVERING" -eq 0 ]]; then
  ALREADY_DEPLOYED=1
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "target=$SHA"
  echo "previous=$PREVIOUS"
  echo "stateful=$STATEFUL"
  echo "already_deployed=$ALREADY_DEPLOYED"
  echo "changed=$(tr '\n' ' ' <<< "$CHANGED" | sed 's/ $//')"
  exit 0
fi

if [[ -f "$FAILED_SHA_FILE" && "$(cat "$FAILED_SHA_FILE")" == "$SHA" ]]; then
  echo "$SHA previously failed; skipping until a fix-forward commit"
  exit 0
fi

# shellcheck source=scripts/lib/alert.sh
source scripts/lib/alert.sh

alert() {
  observe_incident platform-deploy failed "$1: $2"
}

die() {
  local message="$1"
  echo "ERROR: $message"
  alert "Qacey deploy failed" "$message"
  exit 1
}

compose() {
  local env_args=(--env-file versions.env --env-file .env)
  if [[ -f secrets/.env ]]; then
    env_args+=(--env-file secrets/.env)
  fi
  docker compose -f docker-compose.platform.yml \
    "${env_args[@]}" \
    --project-name qacey-platform "$@"
}

DESIRED_SERVICES=()
RUNNING_SERVICES=()
DEPLOY_SERVICES=()

snapshot_running_services() {
  local output service
  local -A seen=()

  if ! output="$(docker ps \
    --filter label=com.docker.compose.project=qacey-platform \
    --filter status=running \
    --format '{{.Label "com.docker.compose.service"}}')"; then
    echo "ERROR: cannot snapshot running qacey-platform services" >&2
    return 1
  fi

  RUNNING_SERVICES=()
  while IFS= read -r service; do
    [[ -n "$service" ]] || continue
    if [[ ! "$service" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
      echo "ERROR: invalid Compose service label in running-state snapshot" >&2
      return 1
    fi
    if [[ -z "${seen[$service]+x}" ]]; then
      RUNNING_SERVICES+=("$service")
      seen["$service"]=1
    fi
  done <<< "$output"
}

select_deploy_services() {
  local declared_output service
  local -A desired=() declared=()

  if ! declared_output="$(compose --profile '*' config --services)"; then
    echo "ERROR: cannot enumerate services in the target Compose configuration" >&2
    return 1
  fi
  while IFS= read -r service; do
    [[ -n "$service" ]] && declared["$service"]=1
  done <<< "$declared_output"
  for service in "${DESIRED_SERVICES[@]}"; do
    desired["$service"]=1
  done

  DEPLOY_SERVICES=()
  for service in "${RUNNING_SERVICES[@]}"; do
    if [[ -z "${desired[$service]+x}" ]]; then
      echo "Preserving unauthorized service without restarting it: $service"
    elif [[ -z "${declared[$service]+x}" ]]; then
      echo "Preserving removed service for explicit retirement: $service"
    else
      DEPLOY_SERVICES+=("$service")
    fi
  done
}

refresh_native_development() {
  local helper=/usr/local/sbin/qacey-dev-deploy output rc=1
  # A separate, explicit bootstrap installs this root-owned boundary. Never run
  # privileged native provisioning directly from this operator-owned checkout.
  if [[ ! -e "$helper" && ! -L "$helper" ]]; then
    return 0
  fi
  if [[ -x "$helper" ]]; then
    if output="$(sudo -n "$helper" apply "$SHA" 2>&1)"; then
      printf '%s\n' "$output"
      case "$output" in
        'Native development deployment: applied (verified).'|'Native development deployment: unchanged (inputs-unchanged-no-repair-attempted).')
          observe_incident native-deploy healthy "Native reconciliation verified for $SHA. This does not attest live application health." ;;
        *) observe_incident native-deploy unknown "Native update deferred; no recovery claimed." ;;
      esac
      return 0
    else
      rc=$?
      printf '%s\n' "$output"
      # Compatibility with the already-installed worker: only its exact
      # one-line lock contention error and exit 1 are a normal deferral.
      # Do not suppress sudo, trust, transaction or other failures.
      if [[ "$rc" -eq 1 && "$output" == 'Native development deployment: another-native-deployment-is-running' ]]; then
        observe_incident native-deploy unknown "Native update deferred: deployment lock busy; no recovery claimed."
        return 0
      fi
    fi
  fi
  echo "ERROR: platform $SHA is healthy; native development update requires attention"
  observe_incident native-deploy failed \
    "Platform $SHA is healthy. Native updating failed; inspect qacey-dev-deploy status. The platform was not rolled back."
  return 1
}

# Containers whose services were removed from Compose. Keep this list so the
# next deploy does not leave an orphan running.
RETIRED_SERVICES=(
  ollama
  mcp-intervals mcp-searxng mcp-crawl4ai searxng crawl4ai
  skillclaw
  opencode-v2 opencode-docker-control
  hermes-justin hermes-annique hermes-webui-justin hermes-webui-annique
  hermes-sandbox hermes-sandbox-oauth2-proxy mnemo-postgres
)

retire_containers() {
  local service ids id
  for service in "${RETIRED_SERVICES[@]}"; do
    ids="$(docker ps -aq \
      --filter label=com.docker.compose.project=qacey-platform \
      --filter "label=com.docker.compose.service=$service")" || return 1
    while IFS= read -r id; do
      [[ -n "$id" ]] || continue
      echo "Removing retired qacey-platform service: $service ($id)"
      docker rm -f "$id" || return 1
    done <<< "$ids"
  done
}

verify_fresh_dumps() {
  local prefix suffix paperless_suffix
  source scripts/lib/platform-env.sh
  paperless_suffix="$(paperless_dump_suffix "$PLATFORM_DIR")" || die "unknown Paperless backup format"
  for prefix in immich paperless; do
    suffix=sql.gz
    if [[ "$prefix" == paperless ]]; then suffix="$paperless_suffix"; fi
    if ! find "$DB_BACKUP_DIR" -maxdepth 1 -type f -name "${prefix}_*.${suffix}" \
      -newermt '-2 hours' -size +100c -print -quit | grep -q .; then
      die "no ${suffix} database dump newer than 2 hours for $prefix"
    fi
  done
}

build_images() {
  COMPOSE_ENV_FILE=.env bash scripts/testing/build-changed-images.sh "$PREVIOUS" "$SHA"
}

deploy_stack() {
  local service health_script="${1:-scripts/maintenance/platform-healthcheck.sh}"
  local health_args=(--gate-only --deployment-snapshot)
  # shellcheck source=scripts/lib/platform-env.sh
  source scripts/lib/platform-env.sh
  # shellcheck source=scripts/lib/render-config.sh
  source scripts/lib/render-config.sh
  load_platform_env "$PWD" || return 1
  render_traefik_dynamic "$PWD" || return 1
  select_deploy_services || return 1
  for service in "${DEPLOY_SERVICES[@]}"; do
    health_args+=(--expected-service "$service")
  done
  if [[ ${#DEPLOY_SERVICES[@]} -gt 0 ]]; then
    compose pull --ignore-buildable "${DEPLOY_SERVICES[@]}" \
      && compose up -d --no-deps --wait --wait-timeout 300 "${DEPLOY_SERVICES[@]}" \
      || return 1
  else
    echo "No running authorized services to restart; Compose activation skipped."
  fi
  bash "$health_script" "${health_args[@]}" \
    && retire_containers
}

if [[ "$ALREADY_DEPLOYED" -eq 1 ]]; then
  git checkout --force -B main "$SHA"
  echo "=== Qacey deploy no-op: $SHA already deployed ==="
  # The periodic root health monitor owns runtime outage mail. A failing
  # unchanged-revision health gate is not a separate deployment incident.
  bash scripts/maintenance/platform-healthcheck.sh --gate-only || {
    echo "ERROR: healthcheck failed for already-deployed SHA $SHA"; exit 1;
  }
  retire_containers || die "container retirement failed for already-deployed SHA $SHA"
  printf '%s\n' "$SHA" > "$LAST_GOOD_FILE"
  observe_incident platform-deploy healthy "Platform reconciliation healthy at $SHA."
  refresh_native_development || :
  exit 0
fi

echo ""
echo "=== Qacey deploy started: $(date '+%Y-%m-%dT%H:%M:%S%z') target=$SHA previous=$PREVIOUS stateful=$STATEFUL ==="

if ! qacey_load_desired_services DESIRED_SERVICES; then
  die "deployment desired-state admission failed"
fi
if qacey_deployment_is_held; then
  echo "Deployment deferred: authorized hold became active before lifecycle mutation"
  exit 0
fi
snapshot_running_services || die "running service snapshot failed"

sudo -n systemctl start qacey-db-backup.service || die "database dump service failed"
verify_fresh_dumps

git checkout --force -B main "$SHA"

if ! build_images; then
  printf '%s\n' "$SHA" > "$FAILED_SHA_FILE"
  git checkout --force -B main "$PREVIOUS"
  die "changed-image build failed; restored $PREVIOUS"
fi

if deploy_stack; then
  printf '%s\n' "$SHA" > "$LAST_GOOD_FILE"
  rm -f "$FAILED_SHA_FILE"
  echo "=== Qacey deploy succeeded: $SHA ==="
  observe_incident platform-deploy healthy "Platform reconciliation healthy at $SHA."
  # Native state has its own transaction. A failed or deferred native update
  # must never enter the platform rollback path below.
  refresh_native_development || :
  exit 0
fi

if [[ "$STATEFUL" -eq 1 ]]; then
  printf '%s\n' "$SHA" > "$FAILED_SHA_FILE"
  alert "Qacey deploy failed (stateful)" \
    "Target $SHA from $PREVIOUS failed. Containers were left in place; restore manually from $DB_BACKUP_DIR if needed."
  exit 1
fi

alert "Qacey deploy failed; rolling back" \
  "Target $SHA from $PREVIOUS failed; rolling back to $PREVIOUS."

printf '%s\n' "$SHA" > "$FAILED_SHA_FILE"

# Retain the scoped gate before restoring a revision predating snapshot support.
rollback_gate_dir=$(mktemp -d)
trap 'rm -rf -- "$rollback_gate_dir"' EXIT
mkdir -p "$rollback_gate_dir/scripts/"{maintenance,lib}
cp scripts/maintenance/platform-healthcheck.sh "$rollback_gate_dir/scripts/maintenance/"
cp scripts/lib/{platform-env,alert,deploy-control}.sh "$rollback_gate_dir/scripts/lib/"
git checkout --force -B main "$PREVIOUS"

if ! build_images; then
  die "rollback image build failed; inspect $PLATFORM_DIR"
fi

if deploy_stack "$rollback_gate_dir/scripts/maintenance/platform-healthcheck.sh"; then
  echo "=== Rolled back to $PREVIOUS ==="
  exit 1
fi

die "rollback to $PREVIOUS also failed"
