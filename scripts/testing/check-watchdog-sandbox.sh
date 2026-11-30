#!/usr/bin/env bash
# Exercise the real gateway lock implementation under the watchdog's systemd
# sandbox. Use an isolated, root-owned fixture on a disposable hosted CI VM.
set -euo pipefail
[[ "$#" == 1 && "$1" == --ci-fixture &&
   "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]] ||
  { echo "GitHub-hosted fixture only" >&2; exit 2; }
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
unit="$repo/infrastructure/dev-agent/qacey-dev-watchdog.service"
drop="$repo/infrastructure/dev-agent/qacey-dev-watchdog.service.d/90-gateway-lock.conf"
fixture="$(sudo -n mktemp -d /etc/qacey-ci-watchdog.XXXXXXXX)"
cleanup() { sudo -n rm -rf -- "$fixture"; }
trap cleanup EXIT
sudo -n install -d -m 0700 "$fixture/etc" "$fixture/etc/qacey-dev"
sudo -n install -m 0600 /dev/null "$fixture/etc/qacey-dev/web.lock"
sudo -n install -m 0600 /dev/null "$fixture/etc/qacey-dev/readonly"
mapfile -t sandbox < <(sed -nE '/^(User|UMask|NoNewPrivileges|PrivateTmp|ProtectSystem|ProtectHome)=/s/^/--property=/p' "$unit")
test "${#sandbox[@]}" = 6
exception="$(sed -n 's|^ReadWritePaths=/etc/qacey-dev/web.lock$|ReadWritePaths='"$fixture"'/etc/qacey-dev/web.lock|p' "$drop")"
test -n "$exception"
check="$(cat <<'PY'
import errno
import fcntl
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from web_config import gateway_lock
root = Path(sys.argv[2])
lock = root / "etc/qacey-dev/web.lock"
sibling = lock.with_name("readonly")

def expect_readonly(path):
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as error:
        assert error.errno == errno.EROFS, error
    else:
        os.close(fd)
        raise AssertionError(f"unexpected writable path: {path}")

expect_readonly(sibling)
if sys.argv[3] == "before":
    expect_readonly(lock)
    try:
        with gateway_lock(root):
            raise AssertionError("lock unexpectedly acquired")
    except OSError as error:
        assert error.errno == errno.EROFS, error
else:
    before = lock.stat()
    with gateway_lock(root):
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("second descriptor unexpectedly acquired lock")
        finally:
            os.close(fd)
    after = lock.stat()
    assert before.st_ino == after.st_ino and after.st_size == 0
    expect_readonly(sibling)
print("Watchdog sandbox gateway lock " + sys.argv[3] + ": PASS")
PY
)"
sudo -n systemd-run --wait --collect --pipe "${sandbox[@]}" \
  /usr/bin/python3 -I -B -c "$check" "$repo/infrastructure/dev-agent" "$fixture" before
sudo -n systemd-run --wait --collect --pipe "${sandbox[@]}" --property="$exception" \
  /usr/bin/python3 -I -B -c "$check" "$repo/infrastructure/dev-agent" "$fixture" after
