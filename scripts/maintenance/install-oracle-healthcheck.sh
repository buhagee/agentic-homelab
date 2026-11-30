#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run on Oracle as root" >&2; exit 1; }
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
[[ "$root" =~ ^/[A-Za-z0-9_./-]+$ && -f "$root/.env.oracle" ]] ||
  { echo "A reviewed Oracle checkout with .env.oracle is required" >&2; exit 1; }
for name in qacey-oracle-healthcheck.service qacey-oracle-healthcheck.timer; do
  install -o root -g root -m 0644 "$root/infrastructure/health/$name" "/etc/systemd/system/$name"
  sed -i "s|__PLATFORM_DIR__|$root|g" "/etc/systemd/system/$name"
done
systemctl daemon-reload
systemctl enable --now qacey-oracle-healthcheck.timer
systemctl list-timers qacey-oracle-healthcheck.timer --no-pager
