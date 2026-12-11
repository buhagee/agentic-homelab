#!/usr/bin/env bash
# scripts/deploy/oracle-deploy.sh
# Deploy the Qacey Oracle VPS stack (reverse proxy).
#
# Architecture:
#   wireguard-oracle  — WireGuard server; home server connects as peer
#   oracle-traefik    — TLS termination for the configured domain; forwards via WireGuard
#
# Run ON the Oracle VPS:
#   sudo bash scripts/deploy/oracle-deploy.sh
#
# Pre-requisites:
#   1. sudo bash scripts/setup/server-setup-oracle.sh  (OS hardening + Docker)
#   2. Create the private .env.oracle as documented in docs/operations/deploy-runner.md
#
# Re-run any time to update config or pull new images.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DATA_DIR="/opt/qacey"
COMPOSE_FILE="$REPO_ROOT/docker-compose.oracle.yml"
ENV_FILE="$REPO_ROOT/.env.oracle"
VERSIONS_FILE="$REPO_ROOT/versions.env"

info()    { echo "  [INFO] $*"; }
success() { echo "  [OK]   $*"; }
warn()    { echo "  [WARN] $*"; }
error()   { echo "  [ERR]  $*" >&2; exit 1; }

# ── Require root ──────────────────────────────────────────────────────────────
[[ $EUID -eq 0 ]] || error "Run with sudo: sudo bash scripts/oracle-deploy.sh"

# ── Require .env.oracle ───────────────────────────────────────────────────────
source "$REPO_ROOT/scripts/lib/crowdsec.sh"
source "$REPO_ROOT/scripts/lib/render-config.sh"
check_oracle_env "$ENV_FILE"

cd "$REPO_ROOT"

# Serialize deployment with the optional Oracle health monitor. The lock
# is local to this VPS and is never removed while either participant runs.
previous_umask="$(umask)"
umask 077
exec 8>>/run/qacey-oracle-deploy.lock
umask "$previous_umask"
flock -x 8

# Required host values. Validate before any container is removed.
set +u
source <(grep -E "^QACEY_DOMAIN=|^HOME_LAN_CIDR=|^ORACLE_IP=|^CROWDSEC_ORACLE_LAPI_KEY=" "$ENV_FILE" 2>/dev/null || true)
set -u
if [[ -z "${QACEY_DOMAIN:-}" ]]; then
  error "QACEY_DOMAIN not set in .env.oracle"
fi
valid_routing_domain "$QACEY_DOMAIN" || error "Invalid QACEY_DOMAIN in .env.oracle"
if [[ -z "${HOME_LAN_CIDR:-}" ]]; then
  error "HOME_LAN_CIDR not set in .env.oracle"
fi

echo ""
echo "═══════════════════════════════════════════════════"
echo "  Qacey Oracle Deploy"
echo "═══════════════════════════════════════════════════"

# ── 1. Create data directories ────────────────────────────────────────────────
info "Creating /opt/qacey data directories..."
mkdir -p "$DATA_DIR/traefik/oracle"
mkdir -p "$DATA_DIR/traefik/oracle/dynamic"
mkdir -p "$DATA_DIR/traefik/oracle/logs"
touch "$DATA_DIR/traefik/oracle/logs/access.log"
mkdir -p "$DATA_DIR/wireguard/oracle"
mkdir -p "$DATA_DIR/crowdsec-oracle/config"
mkdir -p "$DATA_DIR/crowdsec-oracle/data"
success "Directories ready: $DATA_DIR"

# ── 2. Fix acme.json — must be a file, not a directory ────────────────────────
ACME_JSON="$DATA_DIR/traefik/oracle/acme.json"
if [[ -d "$ACME_JSON" ]]; then
  warn "Removing corrupted acme.json directory (Docker created it as a dir)..."
  rm -rf "$ACME_JSON"
fi
if [[ ! -f "$ACME_JSON" ]]; then
  touch "$ACME_JSON"
  chmod 600 "$ACME_JSON"
  success "acme.json created (fresh — certs will be issued on first request)"
else
  chmod 600 "$ACME_JSON"
  success "acme.json exists (existing certs preserved)"
fi

# ── 3. WireGuard key generation + config ─────────────────────────────────────
# Keys are generated once and stored in .env.oracle.
# If already present, they are preserved (idempotent).
# Config is written to /opt/qacey/wireguard/oracle/wg_confs/wg0.conf
# so linuxserver/wireguard picks it up directly (no auto-generation mode).
info "Checking WireGuard keys and writing server config..."

# Source current env to check for existing keys
set +u
# shellcheck disable=SC1090
source <(grep -E "^WIREGUARD_|^ORACLE_IP" "$ENV_FILE" 2>/dev/null || true)
set -u

if [[ -z "${WIREGUARD_ORACLE_PRIVATE_KEY:-}" ]]; then
  info "  Generating Oracle WireGuard private key..."
  WIREGUARD_ORACLE_PRIVATE_KEY="$(wg genkey)"
  WIREGUARD_ORACLE_PUBLIC_KEY="$(echo "$WIREGUARD_ORACLE_PRIVATE_KEY" | wg pubkey)"
  save_env_settings "$ENV_FILE" WIREGUARD_ORACLE_PRIVATE_KEY WIREGUARD_ORACLE_PUBLIC_KEY
  success "  Oracle WireGuard keys generated."
else
  success "  Oracle WireGuard keys already present."
fi

# Require home server public key — must be set in .env.oracle after first oracle-deploy run
HOME_PUBLIC_KEY="${WIREGUARD_HOME_PUBLIC_KEY:-}"
if [[ -z "$HOME_PUBLIC_KEY" ]]; then
  warn "  WIREGUARD_HOME_PUBLIC_KEY not set in .env.oracle yet."
  warn "  After deploying the home server, add to .env.oracle:"
  warn "    WIREGUARD_HOME_PUBLIC_KEY=<value from home server .env>"
  warn "  Then re-run oracle-deploy.sh to write the complete WireGuard config."
else
  info "  Home server public key found — writing complete WireGuard server config..."
fi

# Write wg0.conf for Oracle WireGuard server
# linuxserver/wireguard reads from /config/wg_confs/wg0.conf when present
WG_DIR="$DATA_DIR/wireguard/oracle/wg_confs"
mkdir -p "$WG_DIR"
chmod 700 "$DATA_DIR/wireguard/oracle"

WG_CONF="$WG_DIR/wg0.conf"
cat > "$WG_CONF" <<EOF
[Interface]
# Oracle VPS WireGuard server
# Tunnel IP: 10.100.0.1/24
Address = 10.100.0.1/24
PrivateKey = ${WIREGUARD_ORACLE_PRIVATE_KEY}
ListenPort = 51820

# Enable IP forwarding so traffic can reach the home server
PostUp   = iptables -A FORWARD -i wg0 -j ACCEPT; iptables -A FORWARD -o wg0 -j ACCEPT; iptables -t nat -A POSTROUTING -o eth0 -j MASQUERADE
PostDown = iptables -D FORWARD -i wg0 -j ACCEPT; iptables -D FORWARD -o wg0 -j ACCEPT; iptables -t nat -D POSTROUTING -o eth0 -j MASQUERADE

[Peer]
# Home server
PublicKey = ${HOME_PUBLIC_KEY:-PLACEHOLDER_SET_WIREGUARD_HOME_PUBLIC_KEY_IN_ENV_ORACLE}
# Route both the tunnel subnet AND the home LAN subnet through this peer
# This allows Oracle Traefik to reach 192.0.2.10 (home Traefik) via the tunnel
AllowedIPs = 10.100.0.2/32, ${HOME_LAN_CIDR}
EOF
chmod 600 "$WG_CONF"
success "  WireGuard server config written to $WG_CONF"

# ── 4. Stop any pre-existing named containers ─────────────────────────────────
for cname in oracle-traefik wireguard-oracle pangolin gerbil crowdsec-oracle cs-oracle-bouncer; do
  if docker ps -a --format '{{.Names}}' | grep -q "^${cname}$"; then
    info "Removing existing container: $cname..."
    docker rm -f "$cname"
    success "Removed $cname"
  fi
done

# ── 6. Deploy stack ───────────────────────────────────────────────────────────
info "Pulling latest images..."
docker compose -f "$COMPOSE_FILE" --env-file "$VERSIONS_FILE" --env-file "$ENV_FILE" pull --quiet

# Start crowdsec-oracle first so we can register the bouncer key before oracle-traefik starts
info "Starting crowdsec-oracle first (to register bouncer key before Traefik starts)..."
docker compose -f "$COMPOSE_FILE" --env-file "$VERSIONS_FILE" --env-file "$ENV_FILE" up -d crowdsec-oracle

# ── 7. Register CrowdSec bouncer key + install AppSec collections ─────────────
echo ""
info "Configuring CrowdSec..."

CROWDSEC_ORACLE_NET_IP="172.19.0.10"
save_env_settings "$ENV_FILE" CROWDSEC_ORACLE_NET_IP

# Wait for CrowdSec LAPI to be ready
info "  Waiting for CrowdSec LAPI to be ready (up to 45s)..."
WAITED=0
until docker exec crowdsec-oracle cscli bouncers list &>/dev/null; do
  sleep 3; WAITED=$((WAITED+3))
  [[ $WAITED -lt 45 ]] || error "CrowdSec not ready. Check docker logs crowdsec-oracle."
done

ensure_bouncer crowdsec-oracle oracle-traefik-bouncer "$ENV_FILE" CROWDSEC_ORACLE_LAPI_KEY "$CROWDSEC_ORACLE_NET_IP" ||
  error "Could not verify or register the Oracle bouncer. Check docker logs crowdsec-oracle."
render_oracle_dynamic "$REPO_ROOT/infrastructure/traefik/oracle/dynamic/passthrough.yml" \
  "$DATA_DIR/traefik/oracle/dynamic/passthrough.yml"
success "  Rendered Oracle edge routes with the current bouncer credential."

# Install AppSec collections (U-12 — virtual patching + generic attack rules)
info "  Installing AppSec collections..."
docker exec crowdsec-oracle cscli collections install \
  crowdsecurity/appsec-virtual-patching \
  crowdsecurity/appsec-generic-rules 2>/dev/null \
  && success "  AppSec collections installed." \
  || warn "  AppSec install failed — run manually after deploy."

# Restart CrowdSec to pick up AppSec acquisition (acquis.yaml has appsec listener on :7422)
info "  Restarting crowdsec-oracle to activate AppSec listener..."
docker restart crowdsec-oracle
sleep 5

# Now start the rest of the stack — oracle-traefik starts with key already registered
info "Starting remaining oracle stack services..."
docker compose -f "$COMPOSE_FILE" --env-file "$VERSIONS_FILE" --env-file "$ENV_FILE" up -d

# Retire only the old Compose container and preserve its named data volume.
retired_container="$(docker ps -aq --filter 'name=^/uptime-kuma$' \
  --filter label=com.docker.compose.project=qacey \
  --filter label=com.docker.compose.service=uptime-kuma)"
if [[ -n "$retired_container" ]]; then
  docker rm -f "$retired_container"
fi

echo ""
success "Oracle stack deployed"
echo ""
docker compose -f "$COMPOSE_FILE" --env-file "$VERSIONS_FILE" --env-file "$ENV_FILE" ps

sleep 8
BOUNCER_ERRORS="$(docker logs oracle-traefik --tail 10 2>&1 | grep -i "error\|bouncer\|crowdsec" || true)"
if [[ -z "$BOUNCER_ERRORS" ]]; then
  success "  No recent Oracle Traefik errors found."
else
  warn "  oracle-traefik log output:"
  echo "$BOUNCER_ERRORS"
fi

# ── 8. Show status and next steps ────────────────────────────────────────────
echo ""
echo "═══════════════════════════════════════════════════"
echo "  WireGuard Status"
echo "═══════════════════════════════════════════════════"
echo ""
docker exec wireguard-oracle wg show 2>/dev/null || warn "WireGuard not ready yet — check: docker logs wireguard-oracle"

echo ""
echo "═══════════════════════════════════════════════════"
echo "  CrowdSec Status"
echo "═══════════════════════════════════════════════════"
echo ""
docker exec crowdsec-oracle cscli bouncers list 2>/dev/null || true

echo ""
echo "═══════════════════════════════════════════════════"
echo "  Next steps"
echo "═══════════════════════════════════════════════════"
echo ""
echo "  1. On the home server, run:"
echo "     sudo bash scripts/setup/server-setup-home.sh"
echo "     sudo bash scripts/setup/setup-wireguard-home.sh"
echo "     bash scripts/start.sh"
echo ""
echo "  2. Verify tunnel from Oracle VPS:"
echo "     docker exec wireguard-oracle wg show"
echo "     (should show home server peer with a recent handshake)"
echo ""
echo "  3. Cloudflare DNS cutover:"
echo "     - Add wildcard A record: *.${QACEY_DOMAIN} → ${ORACLE_IP:-<oracle-public-ip>} (grey cloud)"
echo ""
echo "  4. Verify external access:"
echo "     curl -I https://vault.${QACEY_DOMAIN}"
echo ""
echo "  5. Enable AdGuard DHCP in the AdGuard admin UI"
echo ""
