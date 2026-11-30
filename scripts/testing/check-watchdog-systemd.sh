#!/usr/bin/env bash
# Disposable systemd integration fixture. Never use production units or sockets.
set -euo pipefail
[[ "$#" == 1 && "$1" == --ci-fixture &&
   "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted &&
   -n "${RUNNER_TEMP:-}" ]] || { echo "GitHub-hosted fixture only" >&2; exit 2; }
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fixture="$(mktemp -d "$RUNNER_TEMP/qacey-watchdog.XXXXXXXX")"
name="qacey-ci-watchdog-${fixture##*.}"
app="$name.service"
socket="$name.socket"
proxy="$name-proxy.service"
units=/etc/systemd/system
cleanup() {
  sudo -n systemctl stop "$socket" "$proxy" "$app" 2>/dev/null || true
  sudo -n rm -f "$units/$app" "$units/$socket" "$units/$proxy"
  sudo -n systemctl daemon-reload
}
trap cleanup EXIT

cat > "$fixture/inspect.py" <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0, str(Path(sys.argv[1]) / 'infrastructure/dev-agent'))
import deployment as core
from deployment_host import active_identity, parse_watchdog_app, crash_receipt_matches
core.APP = sys.argv[2]
directory = Path(sys.argv[3])
mode = sys.argv[4]
raw = subprocess.check_output(['/usr/bin/systemctl', 'show', '--no-pager', '-p',
    'LoadState,UnitFileState,FragmentPath,DropInPaths,User,Group,ActiveState,SubState,'
    'MainPID,ExecMainStartTimestampMonotonic,NRestarts,Result,InvocationID', core.APP], text=True)
app = parse_watchdog_app(raw, {'user': 'root'})
boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if mode == 'receipt':
    (directory / 'receipt').write_text(json.dumps(dict(boot=boot, when=time.monotonic(), app=app)))
elif mode == 'baseline':
    identity = active_identity(app)
    assert identity
    (directory / 'baseline').write_text(json.dumps(dict(boot=boot, when=time.monotonic(), app=identity)))
elif mode == 'guard':
    identity = active_identity(app)
    assert identity
    (directory / 'guard').write_text(json.dumps(dict(boot=boot, app=identity)))
elif mode == 'admit':
    assert json.loads((directory / 'guard').read_text()) == dict(boot=boot, app=active_identity(app))
    assert active_identity(app)
elif mode == 'explicit-stop':
    receipt = json.loads((directory / 'receipt').read_text())
    assert receipt['app']['active'] == 'active' and receipt['app']['result'] == 'success', receipt
elif mode == 'crash':
    receipt = json.loads((directory / 'receipt').read_text())
    baseline = json.loads((directory / 'baseline').read_text())
    assert crash_receipt_matches(receipt, baseline, active_identity(app), boot, time.monotonic()), (receipt, baseline, app)
PY
inspect() { sudo -n /usr/bin/python3 -B "$fixture/inspect.py" "$repo" "$app" "$fixture" "$1"; }
sudo -n tee "$units/$app" >/dev/null <<EOF
[Unit]
Description=Disposable watchdog test app
ConditionPathExists=!$fixture/guard
StartLimitIntervalSec=15min
StartLimitBurst=5
[Service]
Type=simple
User=root
Group=root
ExecStart=/usr/bin/sleep infinity
Restart=on-failure
RestartSec=8s
TimeoutStopSec=5s
EOF
sudo -n tee "$units/$socket" >/dev/null <<EOF
[Unit]
BindsTo=$app
After=$app
[Socket]
ListenStream=$fixture/backend.sock
RemoveOnStop=true
SocketMode=0600
Service=$proxy
TimeoutSec=10s
ExecStartPre=/bin/sh -c 'test ! -e $fixture/guard || exec /usr/bin/python3 -B $fixture/inspect.py $repo $app $fixture admit'
ExecStopPost=/usr/bin/python3 -B $fixture/inspect.py $repo $app $fixture receipt
EOF
sudo -n tee "$units/$proxy" >/dev/null <<EOF
[Unit]
Requisite=$app $socket
After=$app $socket
PartOf=$socket
[Service]
ExecStart=/usr/bin/sleep infinity
EOF
sudo -n systemctl daemon-reload
sudo -n systemctl start "$app" "$socket"
inspect guard
sudo -n systemctl stop "$socket"
inspect explicit-stop
sudo -n systemctl stop "$app"
# The stopped app must not be pulled in by the guarded socket start.
sudo -n systemctl --job-mode=fail start "$socket" || true
if systemctl is-active --quiet "$app"; then echo "Unexpected active fixture app" >&2; exit 1; fi
if systemctl is-active --quiet "$socket"; then echo "Unexpected active fixture socket" >&2; exit 1; fi
test "$(systemctl show "$app" -p MainPID --value)" = 0
test ! -S "$fixture/backend.sock"
sudo -n systemctl stop "$socket"
sudo -n systemctl reset-failed "$socket" "$app" 2>/dev/null || true
sudo -n rm -f "$fixture/guard"
sudo -n systemctl --job-mode=fail try-restart "$app"
if systemctl is-active --quiet "$app"; then echo "Unexpected active fixture app" >&2; exit 1; fi

# Observe a real automatic restart and the bound socket's stop-time evidence.
sudo -n systemctl start "$app" "$socket"
inspect baseline
sudo -n rm -f "$fixture/receipt"
sudo -n systemctl kill --kill-whom=main --signal=KILL "$app"
for ((i=0;i<100;i++)); do
  [[ -f "$fixture/receipt" ]] && systemctl is-active --quiet "$app" && break
  sleep .2
done
test -f "$fixture/receipt"
systemctl is-active --quiet "$app"
if systemctl is-active --quiet "$socket"; then echo "Unexpected active fixture socket" >&2; exit 1; fi
inspect crash
inspect guard
pid="$(systemctl show "$app" -p MainPID --value)"
sudo -n systemctl --job-mode=fail start "$socket"
systemctl is-active --quiet "$socket"
test "$pid" = "$(systemctl show "$app" -p MainPID --value)"
sudo -n systemctl stop "$app"
if systemctl is-active --quiet "$socket"; then echo "Unexpected active fixture socket" >&2; exit 1; fi
test ! -S "$fixture/backend.sock"
sudo -n rm -f "$fixture/guard"
echo "Guarded socket start, intentional stop, crash receipt and automatic restart: PASS"
