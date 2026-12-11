#!/bin/sh
# Run from a root-controlled checkout before defining the guest. Never enable
# native libvirt autostart; the dedicated boot unit checks the firewall first.
set -eu
if [ "$(id -u)" != 0 ] || [ "$#" != 2 ] || [ "$1" != "--blocked-cidrs" ]; then
    echo "Usage (operator root): install-guard.sh --blocked-cidrs /path/to/site-ipv4-list" >&2
    exit 2
fi
site=$2
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
cfg=/etc/libvirt/qacey-kiro-vm
hook=/etc/libvirt/hooks/qemu.d/50-qacey-kiro-vm
unit=/etc/systemd/system/qacey-kiro-vm.service
/usr/bin/python3 -I "$src/guard.py" --check --template "$src/guard.nft" --blocked-cidrs "$site"

# Refuse to replace foreign or changed destinations. Retrying a partial first
# installation checks the completed files. Updates require operator review.
check_file() {
    if [ -L "$2" ] || { [ -e "$2" ] && {
        [ ! -f "$2" ] || [ -n "$(find "$2" -maxdepth 0 \( ! -uid 0 -o -perm /022 \) -print)" ] ||
        ! cmp -s -- "$1" "$2";
    }; }; then
        echo "Existing destination requires operator review: $2" >&2
        exit 1
    fi
}
for dir in /etc/libvirt /etc/libvirt/hooks /etc/libvirt/hooks/qemu.d "$cfg"; do
    if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then
        echo "Unexpected destination directory: $dir" >&2
        exit 1
    fi
    if [ -d "$dir" ] && [ -n "$(find "$dir" -maxdepth 0 \( ! -uid 0 -o -perm /022 \) -print)" ]; then
        echo "Root ownership and private writes required: $dir" >&2
        exit 1
    fi
done
check_file "$src/guard.nft" "$cfg/guard.nft"
check_file "$src/guard.py" "$cfg/guard.py"
check_file "$site" "$cfg/blocked-public-v4"
check_file "$src/qemu-hook" "$hook"
check_file "$src/qacey-kiro-vm.service" "$unit"
install -d -o root -g root -m 0755 "$cfg"
for dir in /etc/libvirt/hooks /etc/libvirt/hooks/qemu.d; do
    if [ ! -d "$dir" ]; then install -d -o root -g root -m 0755 "$dir"; fi
done
install -o root -g root -m 0644 "$src/guard.nft" "$src/guard.py" "$cfg/"
if [ ! "$site" -ef "$cfg/blocked-public-v4" ]; then
    install -o root -g root -m 0600 "$site" "$cfg/blocked-public-v4"
fi
install -o root -g root -m 0755 "$src/qemu-hook" "$hook"
install -o root -g root -m 0644 "$src/qacey-kiro-vm.service" "$unit"
/usr/bin/python3 -I "$cfg/guard.py" --apply
systemctl daemon-reload
