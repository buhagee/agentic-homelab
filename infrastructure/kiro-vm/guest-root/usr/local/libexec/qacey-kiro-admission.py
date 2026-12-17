#!/usr/bin/python3 -I
"""Guest-root work census, owner-verified admission and coordinated shutdown."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time

SYSTEMCTL = "/usr/bin/systemctl"
GATEWAY = "kirocrew.service"
AGENT = "kiro-agent"
FENCE = Path("/run/qacey-kiro-runtime-fence")
SHARED_LOCK = Path("/run/lock/qacey-kiro-maintenance.lock")
PACKAGE_LOCKS = tuple(Path(p) for p in (
    "/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock",
    "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock"))
PROC = Path("/proc")
FLAG = Path("/run/reboot-required")
OWNER_HELPER = "/usr/local/libexec/qacey-kiro-owner-gate.py"
BUSY = 75
LOGIN_MARK = Path("/run/qacey-kiro-login-fence")
RESTART_APP = Path("/run/qacey-kiro-restart-gateway")
LOGIN_UNIT = "systemd-user-sessions.service"
NOLOGIN = Path("/run/nologin")
LOCAL_NOLOGIN = Path("/etc/nologin")
SSH_PAM = Path("/etc/pam.d/sshd")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
POWER_RESULT = Path("/var/lib/qacey-kiro-maintenance/last-power.json")
SELF = "/usr/local/libexec/qacey-kiro-admission.py"
POWER_UNIT = "qacey-kiro-power-transition"
POWER_LOCK = Path("/run/qacey-kiro-power-transition.lock")
POWER_ACTIONS = {"guest-reboot": "reboot", "poweroff-for-host": "poweroff"}


class Deferred(Exception):
    pass


def command(*args, timeout=15):
    return subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=timeout, text=True).strip()


@contextlib.contextmanager
def locked(path, *, dpkg=False, expected_uid=0, wait=False):
    # dpkg uses POSIX record locks, not flock. Never unlink its lock files.
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o640 if dpkg else 0o600)
    try:
        data = os.fstat(fd)
        if not stat.S_ISREG(data.st_mode) or data.st_uid != expected_uid or data.st_nlink != 1 or data.st_mode & 0o022:
            raise Deferred("untrusted-lock")
        method = fcntl.lockf if dpkg else fcntl.flock
        method(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def systemd_properties():
    fields = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlGroup", "InvocationID")
    output = command(SYSTEMCTL, "show", "--property=" + ",".join(fields), GATEWAY)
    values = dict(line.split("=", 1) for line in output.splitlines())
    if set(values) != set(fields) or values["LoadState"] != "loaded":
        raise Deferred("unknown-gateway")
    return values


def identity():
    values = systemd_properties()
    if (values["ActiveState"], values["SubState"]) == ("inactive", "dead"):
        # An enabled but stopped service would be accidentally restarted by a reboot.
        status = subprocess.run([SYSTEMCTL, "is-enabled", GATEWAY], capture_output=True,
                                text=True, timeout=10)
        if status.stdout.strip() == "disabled":
            return None
        raise Deferred("gateway-deliberately-stopped-or-unknown")
    if (values["ActiveState"], values["SubState"]) != ("active", "running"):
        raise Deferred("gateway-transition")
    pid = int(values["MainPID"])
    if (pid < 2 or values["ControlGroup"] != "/system.slice/" + GATEWAY
            or len(values["InvocationID"]) != 32):
        raise Deferred("gateway-identity")
    base = PROC / str(pid)
    if int((base / "status").read_text().split("Uid:", 1)[1].split()[0]) != pwd.getpwnam(AGENT).pw_uid:
        raise Deferred("wrong-gateway-owner")
    # Linux tcp6 renders addresses as native-endian 32-bit words on this
    # x86_64 guest. ::1 ends in 01000000. Crew may open both loopbacks.
    loopbacks = {"tcp": "0100007F:1564", "tcp6": "00000000000000000000000001000000:1564"}
    listeners = {}
    for proto, expected in loopbacks.items():
        table = PROC / "net" / proto
        if proto == "tcp6" and not table.exists():
            continue
        for row in table.read_text().splitlines()[1:]:
            fields = row.split()
            if fields[3] != "0A" or int(fields[1].rsplit(":", 1)[1], 16) != 5476:
                continue
            if fields[1] != expected or proto in listeners:
                raise Deferred("gateway-listener")
            listeners[proto] = "socket:[" + fields[9] + "]"
    if "tcp" not in listeners:
        raise Deferred("gateway-listener")
    owned = set()
    for fd in (base / "fd").iterdir():
        try:
            owned.add(os.readlink(fd))
        except FileNotFoundError:
            # Descriptor churn is expected. Every listener still needs a match.
            continue
    if not set(listeners.values()) <= owned:
        raise Deferred("gateway-listener-owner")
    return (pid, values["InvocationID"])


def owner(action):
    result = subprocess.run([
        "/usr/bin/setpriv", "--reuid=" + AGENT, "--regid=" + AGENT, "--clear-groups",
        "--no-new-privs", "--", "/etc/qacey-kiro/current/bin/python", "-I", OWNER_HELPER, action,
    ], cwd="/", env={"HOME": "/home/kiro-agent", "USER": AGENT, "LOGNAME": AGENT, "PATH": "/usr/bin:/bin"},
       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
    if result.returncode:
        raise Deferred("gateway-busy-or-unverified")


def parent_pid(path):
    return int((path / "stat").read_text().rsplit(")", 1)[1].split()[1])


# Pinned Crew v0.14.3 isolated filesystem pool program. Unknown versions,
# busy workers and any unrelated Python -c program defer maintenance.
INDEX_DB = Path("/home/kiro-agent/.kiro/crew/sessions/.index/session_index.db")
FILESYSTEM_WORKER = "287785f4fca8ee99024202635c335687e003f030b4a88eb3d81ec99dbb466498"


def fd_mode(base, fd):
    info = (base / "fdinfo" / fd).read_text().splitlines()
    flags = next((line.partition(":")[2].strip() for line in info if line.startswith("flags:")), None)
    if flags is None:
        raise Deferred("unknown-fd-mode")
    return int(flags, 8) & os.O_ACCMODE


def waiting_for_parent_pipe(base, parent, fd):
    # x86_64 SYS_read. Require a single-threaded worker blocked on the exact
    # protocol pipe, with the service main process holding a write endpoint.
    if {t.name for t in (base / "task").iterdir()} != {base.name}:
        return False
    syscall = (base / "syscall").read_text().split()
    if len(syscall) < 2 or syscall[0] != "0" or int(syscall[1], 0) != fd:
        return False
    if (base / "wchan").read_text().strip() not in ("pipe_read", "anon_pipe_read"):
        return False
    number = str(fd)
    target = os.readlink(base / "fd" / number)
    if not re.fullmatch(r"pipe:\[\d+\]", target) or fd_mode(base, number) != os.O_RDONLY:
        return False
    for endpoint in (parent / "fd").iterdir():
        try:
            if os.readlink(endpoint) == target and fd_mode(parent, endpoint.name) == os.O_WRONLY:
                return True
        except FileNotFoundError:
            continue
    return False


def idle_index_database(base, uid):
    # The keyword indexer is the sole spawned child holding this exact derived
    # database, WAL and shared-memory file. Never open a user database as root.
    expected = {}
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(INDEX_DB) + suffix)
        if path.resolve() != path:
            return False
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
            return False
        expected[(info.st_dev, info.st_ino)] = suffix
    opened = set()
    for fd in (base / "fd").iterdir():
        target = os.readlink(fd)
        if re.fullmatch(r"(?:socket|pipe):\[\d+\]", target):
            continue
        info = fd.stat()
        if stat.S_ISREG(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if key not in expected:
                return False
            opened.add(key)
    if opened != expected.keys():
        return False
    readers = set()
    for row in (PROC / "locks").read_text().splitlines():
        cols = row.split()
        blocked = "->" in cols
        if blocked:
            cols.remove("->")
        major, minor, inode = cols[5].split(":")
        key = (os.makedev(int(major, 16), int(minor, 16)), int(inode))
        if key in expected and (blocked or cols[3] != "READ"):
            return False
        if cols[4] == base.name:
            if key not in expected or cols[1] != "POSIX" or cols[3] != "READ":
                return False
            readers.add(expected[key])
    return readers == {"", "-shm"}


def idle_index_threads(base):
    status = dict(line.split(":", 1) for line in (base / "status").read_text().splitlines() if ":" in line)
    # The upstream writer ignores SIGINT and handles SIGTERM to end its loop.
    if not int(status["SigIgn"], 16) & (1 << 1) or not int(status["SigCgt"], 16) & (1 << 14):
        return False
    waits = {}
    for thread in (base / "task").iterdir():
        if (thread / "children").read_text().strip():
            return False
        channel = (thread / "wchan").read_text().strip()
        syscall = (thread / "syscall").read_text().split()[0]
        waits[thread.name] = (channel, syscall)
    futex = ("futex_wait_queue", "202")
    if waits.pop(base.name, None) != futex:
        return False
    pause = ("hrtimer_nanosleep", "230")
    # The Noble guest can have just the main event wait and the sleeping
    # helper. Some runs also have a second futex waiter.
    return sorted(waits.values()) in ([pause], [futex, pause])


def idle_python_helper(base, parent, args, roles, uid):
    if os.readlink(base / "exe") != os.readlink(parent / "exe"):
        return False
    if any(os.readlink(base / "ns" / ns) != os.readlink(parent / "ns" / ns) for ns in ("pid", "mnt", "user")):
        return False
    if len(args) == 5 and args[1:4] == [b"-I", b"-S", b"-c"]:
        if hashlib.sha256(args[4]).hexdigest() != FILESYSTEM_WORKER:
            return False
        roles["filesystems"] = roles.get("filesystems", 0) + 1
        return roles["filesystems"] <= 8 and waiting_for_parent_pipe(base, parent, 0)
    if len(args) == 3 and args[1] == b"-c":
        tracker = re.fullmatch(rb"from multiprocessing\.resource_tracker import main;main\(([0-9]{1,7})\)", args[2])
        if tracker and "tracker" not in roles and waiting_for_parent_pipe(base, parent, int(tracker[1])):
            roles["tracker"] = os.readlink(base / "fd" / os.fsdecode(tracker[1]))
            return True
    if len(args) == 4 and args[1] == b"-c" and args[3] == b"--multiprocessing-fork" and "index" not in roles:
        spawn = re.fullmatch(rb"from multiprocessing\.spawn import spawn_main; spawn_main\(tracker_fd=([0-9]{1,7}), pipe_handle=[0-9]{1,7}\)", args[2])
        if spawn:
            fd = os.fsdecode(spawn[1])
            target = os.readlink(base / "fd" / fd)
            if (re.fullmatch(r"pipe:\[\d+\]", target) and fd_mode(base, fd) == os.O_WRONLY
                    and idle_index_threads(base) and idle_index_database(base, uid)):
                roles["index"] = target
                return True
    return False


def idle_gateway_child(base, gateway_pid, roles, uid):
    # Only the bundled ACP endpoint launched by this gateway is covered by its
    # work census. Detached children (including builds in the same cgroup)
    # are checked independently. An unrecognized runtime defers maintenance.
    args = (base / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    if parent_pid(base) != gateway_pid:
        return False
    if len(args) != 6 or args[1] != b"--experimental-wasm-modules":
        return idle_python_helper(base, PROC / str(gateway_pid), args, roles, uid)
    node = Path(os.fsdecode(args[0]))
    script = Path(os.fsdecode(args[2]))
    root = Path("/home/kiro-agent/.kiro/crew/engines/kas")
    return (node.is_relative_to(root) and ".." not in node.parts and node.name == "node"
            and os.readlink(base / "exe") == str(node) and script.is_relative_to(root)
            and ".." not in script.parts and str(script).endswith("/bundle/node_modules/@kiro/agent/dist/server/acp-server.js")
            and args[3:5] == [b"--transport=stdio", b"--auth=acp-callback"]
            and args[5].startswith(b"--cloud-config-endpoint="))


def user_manager(base):
    return (os.readlink(base / "exe") in ("/usr/lib/systemd/systemd", "/lib/systemd/systemd")
            and (base / "comm").read_text().strip() == "systemd"
            and b"--user" in (base / "cmdline").read_bytes().split(b"\0"))


def user_session_infrastructure(base, uid, group):
    expected = f"/user.slice/user-{uid}.slice/user@{uid}.service/init.scope"
    if group != expected:
        return False
    if user_manager(base):
        return True
    # On Noble the PAM worker retains systemd-executor as its executable.
    # It must be the direct child of this UID's real systemd --user manager.
    if ((base / "comm").read_text().strip() != "(sd-pam)"
            or os.readlink(base / "exe") not in ("/usr/lib/systemd/systemd-executor",
                                                "/usr/lib/systemd/systemd", "/lib/systemd/systemd")):
        return False
    parent = PROC / str(parent_pid(base))
    return ((parent / "cgroup").read_text().strip() == "0::" + expected
            and int((parent / "status").read_text().split("Uid:", 1)[1].split()[0]) == uid
            and user_manager(parent))


def check_processes(gateway, runtime):
    agent_uid = pwd.getpwnam(AGENT).pw_uid
    ancestors = set()
    parent = os.getpid()
    while parent > 1 and parent not in ancestors:
        ancestors.add(parent)
        parent = parent_pid(PROC / str(parent))
    roles = {}
    for base in PROC.iterdir():
        if not base.name.isdecimal() or int(base.name) in ancestors:
            continue
        pid = int(base.name)
        try:
            status = (base / "status").read_text()
            uid = int(status.split("Uid:", 1)[1].split()[0])
            group = (base / "cgroup").read_text().strip().removeprefix("0::")
            if group == "/system.slice/qacey-kiro-update.service":
                if not runtime:
                    raise Deferred("runtime-update")
                continue
            if gateway and pid == gateway[0]:
                continue
            if uid == agent_uid and gateway and group == "/system.slice/" + GATEWAY and idle_gateway_child(base, gateway[0], roles, uid):
                continue
            if user_session_infrastructure(base, uid, group):
                continue
            if (uid == agent_uid or 1000 <= uid < 65534 or group.startswith("/user.slice/") or group.startswith("/system.slice/run-")):
                raise Deferred("developer-process-or-session")
        except FileNotFoundError:
            if base.exists():
                raise Deferred("unstable-process")
    if "index" in roles and roles["index"] != roles.get("tracker"):
        raise Deferred("unverified-index-worker-tracker")
    if identity() != gateway:
        raise Deferred("gateway-changed")


def release(gateway):
    if gateway is None:
        return
    unit = systemd_properties()
    if unit["InvocationID"] == gateway[1] and unit["MainPID"] == str(gateway[0]) and identity() == gateway:
        owner("release")


def gate(runtime, commit):
    gateway = identity()
    if runtime and gateway is None:
        raise Deferred("gateway-stopped")
    check_processes(gateway, runtime)
    if gateway:
        owner("read")
        if commit:
            owner("commit")
    try:
        check_processes(gateway, runtime)
    except BaseException:
        if commit:
            release(gateway)
        raise
    return gateway


def runtime_fence(action):
    # The root update worker holds SHARED_LOCK over staging, activation and rollback.
    if action == "release-runtime":
        if not FENCE.exists():
            return
        saved = json.loads(FENCE.read_text())
        if time.monotonic() - saved["at"] < 115:
            release(tuple(saved["gateway"]))
        FENCE.unlink(missing_ok=True)
        return
    if LOGIN_MARK.exists() or RESTART_APP.exists():
        raise Deferred("guest-power-transition")
    if FENCE.exists():
        saved = json.loads(FENCE.read_text())
        if time.monotonic() - saved["at"] < 125:
            raise Deferred("previous-runtime-fence")
        FENCE.unlink()
    with contextlib.ExitStack() as stack:
        for path in PACKAGE_LOCKS:
            stack.enter_context(locked(path, dpkg=True))
        gateway = gate(runtime=True, commit=True)
        try:
            with FENCE.open("x") as state:
                json.dump({"gateway": gateway, "at": time.monotonic()}, state)
        except BaseException:
            release(gateway)
            raise


def restore_gateway():
    if not RESTART_APP.exists():
        return
    original = tuple(json.loads(RESTART_APP.read_text()))
    unit = systemd_properties()
    if unit["ActiveState"] in ("inactive", "deactivating", "failed"):
        command(SYSTEMCTL, "--no-block", "start", GATEWAY)
    elif unit["ActiveState"] == "active":
        release(original)
    elif unit["ActiveState"] != "activating":
        raise Deferred("gateway-restore-pending")
    RESTART_APP.unlink(missing_ok=True)


def reopen_logins():
    if not LOGIN_MARK.exists():
        return
    state = subprocess.run([SYSTEMCTL, "is-system-running"], timeout=10, capture_output=True, text=True)
    if state.stdout.strip() == "stopping":
        return
    if state.stdout.strip() not in ("running", "degraded", "starting"):
        raise Deferred("unknown-login-recovery-state")
    # Restore operator access even if the gateway needs separate recovery.
    command(SYSTEMCTL, "start", LOGIN_UNIT)
    restore_gateway()
    LOGIN_MARK.unlink(missing_ok=True)


@contextlib.contextmanager
def login_fence():
    # This dedicated guest's only remote Linux login is kiro-admin via PAM.
    # A new login is blocked before the final work census. A transient timer
    # reopens admission if this SSH helper disappears before shutdown.
    if any(path.exists() for path in (NOLOGIN, LOCAL_NOLOGIN, LOGIN_MARK, RESTART_APP)):
        raise Deferred("logins-already-inhibited")
    if command(SYSTEMCTL, "is-active", LOGIN_UNIT) != "active":
        raise Deferred("unknown-login-policy")
    pam = [line.split("#", 1)[0].split() for line in SSH_PAM.read_text().splitlines()]
    if not any(row == ["account", "required", "pam_nologin.so"] for row in pam):
        raise Deferred("unknown-ssh-pam-policy")
    if "usepam yes" not in command("/usr/sbin/sshd", "-T").splitlines():
        raise Deferred("unknown-ssh-pam-policy")
    recovery = "qacey-kiro-login-recover-" + str(os.getpid())
    # Arm recovery before publishing the marker or changing login admission.
    command("/usr/bin/systemd-run", "--quiet", "--collect", "--on-active=4min",
            "--unit=" + recovery, "/usr/bin/python3", "-I",
            "/usr/local/libexec/qacey-kiro-admission.py", "recover-logins")
    committed = False
    try:
        with LOGIN_MARK.open("x") as marker:
            marker.write("guest-maintenance\n")
        command(SYSTEMCTL, "stop", LOGIN_UNIT)
        if not NOLOGIN.is_file():
            raise Deferred("login-fence-unconfirmed")
        yield
        committed = True
    finally:
        if not committed:
            reopen_logins()
            # The fallback may still be useful if reopening failed.
            if not LOGIN_MARK.exists():
                command(SYSTEMCTL, "stop", recovery + ".timer")


def note_power(action, state, reason=None):
    directory = POWER_RESULT.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    record = {"boot_id": BOOT_ID.read_text().strip(), "action": action, "state": state,
              "at": int(time.time()), "reason": reason}
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".power-", delete=False) as file:
        stage = Path(file.name)
        try:
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(stage, POWER_RESULT)
        finally:
            stage.unlink(missing_ok=True)


def sessions_closed():
    # The management SSH session has to leave logind completely. Ignore only
    # explicit per-user manager sessions; all other session classes must exit.
    listing = command("/usr/bin/loginctl", "list-sessions", "--no-legend", "--no-pager")
    for line in listing.splitlines():
        sid = line.split()[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            raise Deferred("unknown-login-session")
        try:
            session_class = command("/usr/bin/loginctl", "show-session", sid, "--property=Class", "--value")
        except subprocess.CalledProcessError:
            # It can vanish between list and show as SSH exits. Re-sample.
            return False
        if session_class not in ("manager", "manager-early"):
            return False
    return True


def wait_for_logouts():
    deadline = time.monotonic() + 25
    while not sessions_closed():
        if time.monotonic() >= deadline:
            raise Deferred("guest-sessions-remain")
        time.sleep(1)


def submit_power(action):
    # The submitting SSH/PAM session must exit. Do not use --pipe, --wait
    # or an SSH background process. Only this boot's root systemd owns the
    # remaining transaction. Its lifetime ends before the four-minute recovery.
    command("/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec",
            "--unit=" + POWER_UNIT, "--property=RuntimeMaxSec=175s", "--property=TimeoutStopSec=5s",
            "/usr/bin/python3", "-I", SELF, "finish-" + action)


def guest_action(action):
    with contextlib.ExitStack() as stack:
        if action in POWER_ACTIONS:
            stack.enter_context(locked(POWER_LOCK))
        stack.enter_context(locked(SHARED_LOCK))
        for path in PACKAGE_LOCKS:
            stack.enter_context(locked(path, dpkg=True))
        if action == "guest-reboot" and not FLAG.exists():
            raise Deferred("guest-request-cleared")
        if action in POWER_ACTIONS:
            stack.enter_context(login_fence())
            wait_for_logouts()
        gateway = gate(runtime=False, commit=action != "check")
        if action == "check":
            return
        if action == "test-gate":
            release(gateway)
            return
        try:
            # Stop the verified invocation within Crew's 120-second committed
            # hold. A slow system shutdown cannot outlive the fence and admit
            # more work. A previously disabled gateway stays stopped.
            if gateway:
                if identity() != gateway:
                    raise Deferred("gateway-changed")
                # Arm guest-local recovery before sending stop. The login-fence
                # timer can restore the original activity if SSH dies here.
                with RESTART_APP.open("x") as marker:
                    json.dump(gateway, marker)
                command(SYSTEMCTL, "stop", GATEWAY, timeout=85)
            if not sessions_closed() or not NOLOGIN.is_file():
                raise Deferred("login-fence-changed")
            if action == "guest-reboot" and not FLAG.exists():
                raise Deferred("guest-request-cleared")
            # Package locks have been held continuously. Check the operating
            # system inhibitors at the point of action as the final authority.
            note_power(action, "requesting")
            command(SYSTEMCTL, "--check-inhibitors=yes", "--no-block", POWER_ACTIONS[action])
        except BaseException:
            if RESTART_APP.exists():
                restore_gateway()
            elif gateway:
                release(gateway)
            raise


def main(argv):
    if len(argv) != 1 or os.geteuid() != 0:
        return 2
    os.umask(0o077)
    action = argv[0]
    if action == "boot-id":
        print(BOOT_ID.read_text().strip())
        return 0
    if action in POWER_ACTIONS:
        if action == "guest-reboot" and not FLAG.exists():
            raise Deferred("guest-request-cleared")
        submit_power(action)
        return 0
    if action.startswith("finish-") and action[7:] in POWER_ACTIONS:
        request = action[7:]
        if (PROC / "self/cgroup").read_text().strip() != "0::/system.slice/" + POWER_UNIT + ".service":
            raise Deferred("unmanaged-power-worker")
        note_power(request, "checking")
        try:
            guest_action(request)
        except (Deferred, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, Deferred) else type(exc).__name__
            note_power(request, "deferred", reason)
            raise
        return 0
    if action == "recover-logins":
        # The submitting worker and login recovery must never own admission
        # simultaneously. This fallback fires after the bounded worker lifetime.
        if LOGIN_MARK.exists():
            with locked(POWER_LOCK, wait=True):
                reopen_logins()
                if not LOGIN_MARK.exists() and POWER_RESULT.exists():
                    saved = json.loads(POWER_RESULT.read_text())
                    if saved.get("action") in POWER_ACTIONS and saved.get("state") in ("checking", "requesting"):
                        note_power(saved["action"], "deferred", "power-transition-interrupted")
        return 0
    if action == "operational":
        state = subprocess.run([SYSTEMCTL, "is-system-running"], capture_output=True, text=True, timeout=10)
        return 0 if state.stdout.strip() in ("running", "degraded") and not LOGIN_MARK.exists() else BUSY
    if action == "pending":
        return 0 if FLAG.exists() else 3
    if action in ("acquire-runtime", "release-runtime"):
        runtime_fence(action)
    elif action in ("check", "test-gate"):
        guest_action(action)
    else:
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (Deferred, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(str(exc) if isinstance(exc, Deferred) else "maintenance-evidence-unavailable",
              file=sys.stderr)
        sys.exit(BUSY)
