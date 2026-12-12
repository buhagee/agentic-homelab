#!/usr/bin/python3 -I
"""An optional host coordinator for the existing Sydney maintenance timer."""
from contextlib import ExitStack, contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

STATE = Path("/var/lib/qacey-kiro-maintenance")
DEFERRED = STATE / "first-deferred"
RESTORE = Path("/run/qacey-kiro-restore-guest")
HOST_FLAG = Path("/run/reboot-required")
SSH_CONFIG = Path("/mnt/ssd/kiro-vm/admin/ssh_config")
VM = "db723851-602a-4c21-8d50-93b8844be5f6"
UNIT = "qacey-kiro-vm.service"
SERVICE = "/usr/bin/systemctl"
LIBVIRT = ["/usr/bin/virsh", "-c", "qemu:///system"]
GUEST = "/usr/local/libexec/qacey-kiro-admission.py"
PACKAGE_LOCKS = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock",
                 "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")


class Deferred(Exception):
    pass


def local(*args, timeout=15):
    return subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   text=True, env={**os.environ, "LC_ALL": "C"}, timeout=timeout).strip()


def ssh_command(action):
    return ["/usr/bin/ssh", "-nT", "-F", SSH_CONFIG, "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=8", "-o", "ServerAliveCountMax=2",
            "kiro-dev", "sudo", "-n", "--", GUEST, action]


def remote(action, timeout=30):
    return subprocess.run(ssh_command(action), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=timeout).returncode


def guest_boot_id():
    # Trusted SSH pins the peer. Read only the one Linux-generated identifier;
    # a guest can supply neither an unbounded host buffer nor command text.
    with subprocess.Popen(ssh_command("boot-id"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            code = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise Deferred("guest-boot-id-unavailable")
        record = proc.stdout.read(38)
    if code or not re.fullmatch(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\n", record):
        raise Deferred("guest-boot-id-unavailable")
    return record[:-1]


def verified_guest_reboot():
    before = guest_boot_id()
    code = remote("guest-reboot")
    if code not in (0, 255):
        raise Deferred("guest-reboot-not-queued")
    # No SSH sessions while the worker is draining logind; virsh waits locally.
    # A quick reset can precede subscription. After the transient worker's
    # 175s lifetime + 5s stop timeout it is safe to compare even without an event.
    quiet_until = time.monotonic() + 185
    try:
        event = subprocess.run([*LIBVIRT, "event", "--domain", VM, "--event", "reboot", "--timeout", "185"],
                               timeout=195, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        observed = event.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        observed = False
    if not observed:
        time.sleep(max(0, quiet_until - time.monotonic()))
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        try:
            if guest_boot_id() != before:
                return
        except Deferred:
            pass
        time.sleep(3)
    raise Deferred("guest-reboot-unconfirmed")


def guest_state():
    if local(*LIBVIRT, "domuuid", "kiro-dev") != VM:
        raise Deferred("unknown-guest-identity")
    state = local(*LIBVIRT, "domstate", VM)
    if state not in ("running", "shut off"):
        raise Deferred("unknown-guest-state")
    return state


def enabled_boot():
    result = subprocess.run([SERVICE, "is-enabled", UNIT], capture_output=True, text=True, timeout=10)
    if result.stdout.strip() not in ("enabled", "disabled"):
        raise Deferred("unknown-boot-policy")
    return result.stdout.strip() == "enabled"


def guest_pending():
    code = remote("pending")
    if code not in (0, 3):
        raise Deferred("guest-reboot-request-unknown")
    return code == 0


@contextmanager
def locked(path, *, package=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640 if package else 0o600)
    try:
        data = os.fstat(fd)
        if data.st_uid != 0 or not stat.S_ISREG(data.st_mode) or data.st_nlink != 1 or data.st_mode & 0o022:
            raise Deferred("invalid-lock")
        (fcntl.lockf if package else fcntl.flock)(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def restore_if_needed():
    if not RESTORE.exists():
        return
    # The receipt is created only before a host-requested shutdown of a VM
    # observed running and enabled. A new host boot clears /run naturally.
    status = subprocess.run([SERVICE, "is-system-running"], capture_output=True, text=True, timeout=10)
    if status.stdout.strip() == "stopping":
        return
    if status.stdout.strip() not in ("running", "degraded"):
        raise Deferred("host-transition")
    if not enabled_boot():
        RESTORE.unlink()
        return
    if guest_state() == "shut off":
        local("/usr/bin/python3", "-I", "/etc/libvirt/qacey-kiro-vm/guard.py", "--boot", timeout=120)
    else:
        receipt = RESTORE.read_text().strip()
        age = (time.time() - RESTORE.stat().st_mtime if receipt == "previously-running"
               else time.monotonic() - float(receipt))
        if age < 185 or remote("operational") != 0:
            raise Deferred("guest-shutdown-recovery-pending")
    RESTORE.unlink()


def wait_off():
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if guest_state() == "shut off":
            return
        time.sleep(2)
    raise Deferred("guest-shutdown-unconfirmed")


def host_inhibitors():
    # Detect a known veto before a clean guest shutdown. logind checks again
    # when systemctl actually requests the host reboot.
    reply = json.loads(local("/usr/bin/busctl", "--system", "--json=short", "call",
                             "org.freedesktop.login1", "/org/freedesktop/login1",
                             "org.freedesktop.login1.Manager", "ListInhibitors"))
    if (not isinstance(reply, dict) or reply.get("type") != "a(ssssuu)"
            or not isinstance(reply.get("data"), list) or len(reply["data"]) != 1):
        raise Deferred("host-inhibitors-unknown")
    locks = reply["data"][0]
    if not isinstance(locks, list):
        raise Deferred("host-inhibitors-unknown")
    for item in locks:
        if not isinstance(item, list) or len(item) != 6 or not isinstance(item[0], str):
            raise Deferred("host-inhibitors-unknown")
        if item[3] not in ("block", "block-weak", "delay"):
            raise Deferred("host-inhibitors-unknown")
        if "shutdown" in item[0].split(":") and item[3] != "delay":
            raise Deferred("host-shutdown-inhibited")


def requested(check):
    if not (SSH_CONFIG.parent / "known_hosts").is_file():
        raise Deferred("guest-host-key-unpinned")
    host_due = HOST_FLAG.exists()
    state = guest_state()
    if state == "shut off":
        if not host_due:
            return "guest-off"
        if enabled_boot():
            raise Deferred("stopped-guest-would-start-on-host-reboot")
        return "host-reboot"
    guest_due = guest_pending()
    if check or host_due or guest_due:
        if remote("check", timeout=60):
            raise Deferred("guest-work-or-unknown")
    if host_due:
        if not enabled_boot():
            raise Deferred("running-guest-would-stay-off-after-host-reboot")
        return "guest-poweroff-then-host-reboot"
    return "guest-reboot" if guest_due else "no-request"


def run(check):
    with ExitStack() as stack:
        stack.enter_context(locked(STATE / "coordinator.lock"))
        if not check:
            restore_if_needed()
        action = requested(check)
        if check or "host-reboot" in action:
            host_inhibitors()
            for path in PACKAGE_LOCKS:
                stack.enter_context(locked(path, package=True))
        if check:
            print("Checked maintenance action:", action)
            return
        if action == "guest-reboot":
            verified_guest_reboot()
        elif action in ("guest-poweroff-then-host-reboot", "host-reboot"):
            if not HOST_FLAG.exists():
                raise Deferred("host-request-cleared")
            if action == "guest-poweroff-then-host-reboot":
                # Sole authority for the HOST action is its local package flag.
                # An SSH response is never accepted as evidence the VM is off.
                with RESTORE.open("x") as receipt:
                    receipt.write(str(time.monotonic()) + "\n")
                code = remote("poweroff-for-host")
                if code not in (0, 255):
                    raise Deferred("guest-poweroff-deferred")
                wait_off()
            if guest_state() != "shut off" or not HOST_FLAG.exists():
                raise Deferred("host-conditions-changed")
            local(SERVICE, "--check-inhibitors=yes", "--no-block", "reboot")
            RESTORE.unlink(missing_ok=True)
        print("Maintenance result:", action)
        DEFERRED.unlink(missing_ok=True)


def record_deferral():
    now = int(time.time())
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, prefix=".deferred-") as stage:
        stage.write(str(now) + "\n")
        stage.flush()
        try:
            os.link(stage.name, DEFERRED)
        except FileExistsError:
            pass
    return now - int(DEFERRED.read_text()) >= 86400


def main(argv):
    if os.geteuid() or argv not in (["--check"], ["--run"], ["--recover"], ["--guest-reboot-only"]):
        return 2
    os.umask(0o077)
    if argv == ["--recover"]:
        with locked(STATE / "coordinator.lock"):
            restore_if_needed()
        return 0
    if argv == ["--guest-reboot-only"]:
        try:
            with locked(STATE / "coordinator.lock"):
                if guest_state() != "running" or not guest_pending():
                    print("No running guest requesting a reboot.")
                    return 75
                if remote("check", timeout=60):
                    raise Deferred("guest-work-or-unknown")
                verified_guest_reboot()
                if not HOST_FLAG.exists():
                    DEFERRED.unlink(missing_ok=True)
                print("Confirmed guest reboot from a changed boot ID.")
            return 0
        except (OSError, ValueError, subprocess.SubprocessError, Deferred) as exc:
            print("Guest reboot deferred:", str(exc) if isinstance(exc, Deferred) else type(exc).__name__)
            record_deferral()
            return 75
    check = argv == ["--check"]
    if not check and datetime.now(ZoneInfo("Australia/Sydney")).hour != 2:
        print("Outside the Sydney reboot window.")
        return 0
    try:
        run(check)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError, Deferred) as exc:
        reason = str(exc) if isinstance(exc, Deferred) else type(exc).__name__
        print("Maintenance deferred:", reason)
        if check:
            return 75
        overdue = record_deferral()
        if overdue:
            print("Maintenance has been deferred for at least 24 hours.")
        return 75 if overdue else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, Deferred, subprocess.SubprocessError) as exc:
        sys.exit("Maintenance state needs operator review (" + type(exc).__name__ + ")")
