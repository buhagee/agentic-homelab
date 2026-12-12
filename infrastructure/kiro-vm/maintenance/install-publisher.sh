#!/bin/sh
# Run explicitly from the reviewed root-owned provisioning checkout, after pairing SSH.
set -eu
test "$(id -u)" = 0
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
test -s /mnt/ssd/kiro-vm/admin/known_hosts
# Confirm the receiver is installed inside the guest before enrolling the timer.
ssh -F /mnt/ssd/kiro-vm/admin/ssh_config -T -oBatchMode=yes -oConnectTimeout=8 kiro-dev \
    'test -x /usr/local/sbin/qacey-kiro-receive-release'
install -d -o root -g root -m 0755 /usr/local/lib/qacey-kiro-maintenance
install -o root -g root -m 0644 "$src/publish-release.py" /usr/local/lib/qacey-kiro-maintenance/
install -o root -g root -m 0644 "$src/qacey-kiro-publish.service" "$src/qacey-kiro-publish.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl start qacey-kiro-publish.service
systemctl enable --now qacey-kiro-publish.timer
