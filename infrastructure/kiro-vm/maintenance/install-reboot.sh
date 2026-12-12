#!/bin/sh
# Operator terminal, from a reviewed root-controlled checkout. This enrolls
# two drop-ins; the platform's original maintenance units stay in place.
set -eu
if [ "$(id -u)" != 0 ] || [ "$#" != 1 ]; then
    echo "Usage (root): install-reboot.sh --apply|--remove" >&2
    exit 2
fi
case "$1" in --apply|--remove) ;; *) exit 2 ;; esac
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
units=/etc/systemd/system
service=$units/qacey-maintenance-reboot.service
timer=$units/qacey-maintenance-reboot.timer
name=50-qacey-kiro.conf
lib=/usr/local/lib/qacey-kiro-maintenance
state=/var/lib/qacey-kiro-maintenance
private() {
    [ -d "$1" ] && [ ! -L "$1" ] && [ -z "$(find "$1" -maxdepth 0 \( ! -uid 0 -o -perm /022 \) -print)" ]
}
check_existing() {
    if [ -L "$2" ] || { [ -e "$2" ] && {
        [ ! -f "$2" ] || [ -n "$(find "$2" -maxdepth 0 \( ! -uid 0 -o -perm /022 \) -print)" ] ||
        ! cmp -s -- "$1" "$2";
    }; }; then
        echo "Existing destination requires operator review: $2" >&2
        exit 1
    fi
}
for path in "$service.d" "$timer.d" "$lib" "$state"; do
    if [ -L "$path" ] || { [ -e "$path" ] && ! private "$path"; }; then
        echo "Untrusted destination: $path" >&2
        exit 1
    fi
done
check_existing "$src/reboot-service.conf" "$service.d/$name"
check_existing "$src/reboot-timer.conf" "$timer.d/$name"
check_existing "$src/reboot-coordinator.py" "$lib/reboot-coordinator.py"
if systemctl is-active --quiet qacey-maintenance-reboot.service; then
    echo "Maintenance already running; retry once it finishes." >&2
    exit 1
fi
if [ "$1" = --remove ]; then
    if [ -e /run/qacey-kiro-restore-guest ]; then
        echo "Guest shutdown recovery is pending; inspect before unenrolling." >&2
        exit 1
    fi
    rm -f -- "$service.d/$name" "$timer.d/$name" "$state/first-deferred"
else
    # The service override clears the platform's single reboot-required
    # condition. Never clear other operator-defined safeguards implicitly.
    cmp -s -- "$src/../../maintenance/qacey-maintenance-reboot.service" "$service"
    cmp -s -- "$src/../../maintenance/qacey-maintenance-reboot.timer" "$timer"
    for unit in qacey-maintenance-reboot.service qacey-maintenance-reboot.timer; do
        drops=$(systemctl show --property=DropInPaths --value "$unit")
        case "$drops" in ''|"$units/$unit.d/$name") ;; *)
            echo "Review existing $unit overrides before enrollment." >&2; exit 1 ;;
        esac
    done
    test -s /mnt/ssd/kiro-vm/admin/known_hosts
    # Confirm pinned SSH plus the root guest helper before replacing the timer.
    result=0
    /usr/bin/ssh -nT -F /mnt/ssd/kiro-vm/admin/ssh_config -o BatchMode=yes -o ConnectTimeout=6 \
        kiro-dev sudo -n -- /usr/local/libexec/qacey-kiro-admission.py pending \
        </dev/null >/dev/null 2>&1 || result=$?
    case "$result" in 0|3) ;; *) echo "Pinned guest maintenance helper unavailable." >&2; exit 1 ;; esac
    install -d -o root -g root -m 0755 "$lib" "$service.d" "$timer.d"
    install -d -o root -g root -m 0700 "$state"
    install -o root -g root -m 0644 "$src/reboot-coordinator.py" "$lib/reboot-coordinator.py"
    install -o root -g root -m 0644 "$src/reboot-service.conf" "$service.d/$name"
    install -o root -g root -m 0644 "$src/reboot-timer.conf" "$timer.d/$name"
fi
systemctl daemon-reload
# Preserve an intentionally stopped or disabled maintenance timer.
systemctl try-restart qacey-maintenance-reboot.timer
