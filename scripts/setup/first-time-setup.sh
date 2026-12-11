#!/usr/bin/env bash
# =============================================================================
# first-time-setup.sh — Qacey Platform first-time setup  ⚠️  RUN ONCE ONLY
# =============================================================================
# Runs from qacey-platform directory:
#   - Creates Docker networks
#   - Generates secrets and writes .env file
#   - Creates required host directories
#   - Starts all services via docker compose
#
# An interrupted bootstrap can be retried. An initialized instance should use
# the individual post-deployment setup scripts.
# =============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
START_SCRIPT="${PLATFORM_DIR}/scripts/start.sh"
SENTINEL="${PLATFORM_DIR}/.qacey-initialized"

# ── Colours ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()    { echo -e "${BLUE}[INFO]${NC}  $*"; }
success() { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; }
die()     { error "$*"; exit 1; }

# ── Sanity checks ─────────────────────────────────────────────────────────────
[[ "$(uname -s)" == "Linux" ]] || die "Must run on Linux."
[[ "${PWD}" != /mnt/c/* ]] || die "Do not run from Windows filesystem (/mnt/c/...). Use native Linux path."
command -v docker >/dev/null 2>&1 || die "Docker not found. Install Docker first."
command -v python3 >/dev/null 2>&1 || die "python3 not found."

exec {setup_lock}<"${PLATFORM_DIR}"
flock -n "${setup_lock}" || die "Another first-time setup is running."

if [[ -f "${SENTINEL}" ]]; then
  warn "Already initialised (.qacey-initialized exists). Run reset.sh first to start over."
  exit 1
fi

echo ""
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║           Qacey Platform — First-Time Setup                 ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo ""

info "Platform repo: ${PLATFORM_DIR}"


# Validate the complete environment before replacing either operator file.
python3 "${SCRIPT_DIR}/bootstrap-env.py" "${PLATFORM_DIR}"
# shellcheck source=scripts/lib/platform-env.sh
source "${PLATFORM_DIR}/scripts/lib/platform-env.sh"
# Only retain the settings used by bootstrap. Other subprocesses (including
# sudo) have no need for the database passwords, SMTP password or backup keys.
mapfile -d '' -t setup_values < <(
  load_platform_env "${PLATFORM_DIR}" || exit 1
  printf '%s\0' "$QACEY_DOMAIN" "$ADMIN_EMAIL" "${CROWDSEC_ENROLLMENT_TOKEN:-}" "$CROWDSEC_LAPI_KEY"
)
[[ ${#setup_values[@]} == 4 ]] || die "Could not load the bootstrap settings."
QACEY_DOMAIN="${setup_values[0]}"
ADMIN_EMAIL="${setup_values[1]}"
CROWDSEC_ENROLLMENT_TOKEN="${setup_values[2]}"
CROWDSEC_LAPI_KEY="${setup_values[3]}"
unset setup_values

# ── Create host directories ───────────────────────────────────────────────────
info "Creating host directories..."
sudo mkdir -p /opt/qacey/traefik/certs
sudo touch /opt/qacey/traefik/certs/acme.json
sudo chmod 600 /opt/qacey/traefik/certs/acme.json

# ── U-08: Home Assistant data directory + trusted proxy config ───────────────
sudo mkdir -p /opt/qacey/homeassistant/config
# Write base configuration.yaml with trusted_proxies for Traefik reverse proxy.
# Only write if it doesn't already exist (preserve any existing HA config).
HA_CONFIG="/opt/qacey/homeassistant/config/configuration.yaml"
if [[ ! -f "$HA_CONFIG" ]]; then
  sudo tee "$HA_CONFIG" > /dev/null << HACFG
# Loads default set of integrations. Do not remove.
default_config:

# Load frontend themes from the themes folder
frontend:
  themes: !include_dir_merge_named themes

homeassistant:
  external_url: "https://ha.${QACEY_DOMAIN}"
  internal_url: "http://localhost:8123"

http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 172.16.0.0/12   # Docker bridge networks (Traefik)
    - 127.0.0.1

automation: !include automations.yaml
script: !include scripts.yaml
scene: !include scenes.yaml
HACFG
  success "Home Assistant configuration.yaml written."
else
  warn "Home Assistant configuration.yaml already exists — skipping."
fi

# ── U-08: UFW rules for Home Assistant (Docker → host port 8123) ─────────────
if command -v ufw &>/dev/null && sudo ufw status | grep -q "Status: active"; then
  info "Adding UFW rules for Home Assistant (Docker → port 8123)..."
  sudo ufw allow from 172.16.0.0/12 to any port 8123 comment "Docker networks → Home Assistant" 2>/dev/null || true
  success "UFW rules for port 8123 added."
fi

# ── U-10: CrowdSec data directories ─────────────────────────────────────────
sudo mkdir -p /opt/qacey/crowdsec/config
sudo mkdir -p /opt/qacey/crowdsec/data
sudo mkdir -p /opt/qacey/traefik/logs
sudo touch /opt/qacey/traefik/logs/access.log

success "Host directories created."

# ── Create Docker networks ────────────────────────────────────────────────────
info "Creating Docker networks..."
docker network create qacey-proxy    2>/dev/null && success "Created qacey-proxy."    || warn "qacey-proxy already exists."
docker network create qacey-internal 2>/dev/null && success "Created qacey-internal." || warn "qacey-internal already exists."

# ── Start services ────────────────────────────────────────────────────────────
info "Starting all services (this may take a few minutes for first pull)..."
[[ -f "${START_SCRIPT}" ]] || die "Missing start script: ${START_SCRIPT}"
bash "${START_SCRIPT}"
success "Services started."

# Register using cscli's private raw output, then render the generated credential.
source "${PLATFORM_DIR}/scripts/lib/crowdsec.sh"
source "${PLATFORM_DIR}/scripts/lib/render-config.sh"
info "Registering CrowdSec Traefik bouncer..."
MAX_CS=30; WAITED=0
until docker exec crowdsec cscli bouncers list >/dev/null 2>&1; do
  sleep 2; WAITED=$((WAITED+2))
  [[ ${WAITED} -lt ${MAX_CS} ]] || die "CrowdSec LAPI unavailable. Check docker logs crowdsec."
done
crowdsec_ip="$(docker inspect --format '{{with index .NetworkSettings.Networks "qacey-proxy"}}{{.IPAddress}}{{end}}' crowdsec)"
[[ -n "$crowdsec_ip" ]] || die "CrowdSec has no address on qacey-proxy."
ensure_bouncer crowdsec traefik-bouncer "${PLATFORM_DIR}/secrets/.env" CROWDSEC_LAPI_KEY "$crowdsec_ip" ||
  die "Could not verify or register the CrowdSec bouncer."
render_traefik_dynamic "${PLATFORM_DIR}"
success "traefik-bouncer ready."

# Install AppSec collections (U-12)
info "Installing CrowdSec AppSec collections..."
if docker exec crowdsec cscli version >/dev/null 2>&1; then
  docker exec crowdsec cscli collections install \
    crowdsecurity/appsec-virtual-patching \
    crowdsecurity/appsec-generic-rules 2>/dev/null \
    && success "AppSec collections installed." \
    || warn "AppSec collection install failed — run manually after start."
fi

# ── U-10: CrowdSec cloud enrollment ─────────────────────────────────────────
if [[ -n "${CROWDSEC_ENROLLMENT_TOKEN:-}" ]]; then
  info "Enrolling CrowdSec with cloud console..."
  docker exec crowdsec cscli console enroll "${CROWDSEC_ENROLLMENT_TOKEN}" \
    && docker exec crowdsec cscli console enable community-blocklist \
    && docker restart crowdsec \
    && success "CrowdSec cloud enrollment complete." \
    || warn "CrowdSec enrollment failed — run manually: docker exec crowdsec cscli console enroll \$CROWDSEC_ENROLLMENT_TOKEN"
else
  info "CROWDSEC_ENROLLMENT_TOKEN not set — skipping cloud enrollment."
fi

# ── Baby Buddy: promote admin user to staff/superuser ────────────────────────
# oauth2-proxy creates Django users with Google's numeric ID as the username.
# By default these are non-staff — they can log in but cannot add children or
# create entries. We wait for Baby Buddy to be ready then promote BABY_ADMIN_EMAIL.
BABY_ADMIN_EMAIL="${BABY_ADMIN_EMAIL:-${ADMIN_EMAIL:-}}"
if [[ -n "${BABY_ADMIN_EMAIL}" ]]; then
  info "Waiting for Baby Buddy to be ready..."
  MAX_WAIT=60; WAITED=0
  until docker exec babybuddy curl -sf http://localhost:8000/ >/dev/null 2>&1; do
    sleep 3; WAITED=$((WAITED+3))
    [[ ${WAITED} -lt ${MAX_WAIT} ]] || { warn "Baby Buddy not ready — skipping staff promotion. Run scripts/setup-babybuddy-admin.sh manually after first login."; break; }
    echo -n "."
  done
  echo ""
  # NOTE: the user record is only created on first login, so we can't promote
  # here — we emit a reminder instead. The user must log in first.
  warn "Baby Buddy: after your first login at https://baby.${QACEY_DOMAIN},"
  warn "run:  bash scripts/setup-babybuddy-admin.sh ${BABY_ADMIN_EMAIL}"
  warn "This grants full staff/superuser access (required to add children and entries)."
fi

# ── Mark initialised ─────────────────────────────────────────────────────────
touch "${SENTINEL}"

echo ""
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║                  Setup Complete!                            ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo ""
echo "  ── U-02: Google OAuth redirect URIs ─────────────────────────"
echo "  Register these at console.cloud.google.com → APIs & Services → Credentials"
echo ""
info "Google OAuth redirect URIs to register:"
echo "   https://media.${QACEY_DOMAIN}/auth/login                           (Immich)"
echo "   https://baby.${QACEY_DOMAIN}/oauth2/callback                       (Baby Buddy)"
echo "   https://vault.${QACEY_DOMAIN}/identity/connect/oidc-signin         (Vaultwarden)"
echo ""
echo "  Next step: run scripts/smoke-test.sh to verify."
echo ""
