#!/usr/bin/python3 -I
"""Upgrade the enrolled reboot coordinator between two reviewed Git revisions."""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

ROOT = Path(__file__).absolute().parents[3]
SRC = Path("infrastructure/kiro-vm/maintenance")
SERVICE = "qacey-maintenance-reboot.service"
TIMER = "qacey-maintenance-reboot.timer"
UNITS = Path("/etc/systemd/system")
TARGET = Path("/usr/local/lib/qacey-kiro-maintenance/reboot-coordinator.py")
STATE = Path("/var/lib/qacey-kiro-maintenance")
RECEIPT = Path("/run/qacey-kiro-restore-guest")
DROPS = {"reboot-service.conf": UNITS / f"{SERVICE}.d/50-qacey-kiro.conf",
         "reboot-timer.conf": UNITS / f"{TIMER}.d/50-qacey-kiro.conf"}
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C",
       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "XDG_CONFIG_HOME": "/dev/null"}


def trusted(path, kind, mode=None):
    info = path.lstat()
    if (not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
            or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
        raise ValueError(f"Unsafe ownership, mode or file type: {path}")


def check_dirs(path):
    for directory in (*reversed(path.parents), path):
        trusted(directory, stat.S_ISDIR)


def git(*args, check=True):
    return subprocess.run(["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                           "-C", ROOT, *args], env=ENV, stdout=subprocess.PIPE, check=check)


def revisions(previous):
    if not re.fullmatch("[0-9a-f]{40}", previous):
        raise ValueError("Supply the full previously enrolled commit SHA.")
    check_dirs(ROOT / SRC)
    trusted(ROOT / SRC / "upgrade-reboot.py", stat.S_ISREG)
    trusted(ROOT / ".git", stat.S_ISDIR)
    # A root-owned independent clone, including the object database, index and
    # local configuration used by Git. Reject links into other checkouts.
    for directory, dirs, files in os.walk(ROOT / ".git"):
        for name in dirs:
            trusted(Path(directory) / name, stat.S_ISDIR)
        for name in files:
            trusted(Path(directory) / name, stat.S_ISREG)
    if (ROOT / ".git/objects/info/alternates").exists():
        raise ValueError("Use an independent object database.")
    if (Path(os.fsdecode(git("rev-parse", "--show-toplevel").stdout).strip()) != ROOT
            or git("symbolic-ref", "-q", "HEAD", check=False).returncode != 1
            or git("status", "--porcelain=v1", "--untracked-files=normal").stdout):
        raise ValueError("Use a clean root-owned checkout detached at the reviewed new revision.")
    head = git("rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip()
    if git("cat-file", "-t", previous).stdout != b"commit\n":
        raise ValueError("Previous SHA must identify a commit.")
    git("merge-base", "--is-ancestor", previous, head)
    git("merge-base", "--is-ancestor", head, "refs/remotes/origin/main")

    def blob(revision, name):
        return git("cat-file", "blob", f"{revision}:{SRC}/{name}").stdout

    for name, target in DROPS.items():
        check_dirs(target.parent)
        trusted(target, stat.S_ISREG, 0o644)
        old = blob(previous, name)
        if old != blob(head, name) or target.read_bytes() != old:
            raise ValueError(f"Changed systemd drop-in requires separate migration: {target}")
    return head, blob(previous, TARGET.name), blob(head, TARGET.name)


def systemctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", *args], env=ENV, text=True, timeout=30).strip()


def prop(unit, name):
    return systemctl("show", "--value", "--property=" + name, unit)


def idle():
    if os.path.lexists(RECEIPT):
        raise ValueError("Guest shutdown recovery is pending.")
    if prop(SERVICE, "ActiveState") != "inactive" or prop(SERVICE, "Job") not in ("", "0"):
        raise ValueError("Reboot coordination has an outstanding service job.")


@contextmanager
def locked():
    fd = os.open(STATE / "coordinator.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("Invalid coordinator lock.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        idle()
        yield
    finally:
        os.close(fd)


def replace(old, new):
    trusted(TARGET, stat.S_ISREG, 0o644)
    if TARGET.read_bytes() != old:
        raise ValueError("Installed coordinator changed before replacement.")
    parent = os.open(TARGET.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with tempfile.TemporaryDirectory(prefix=".upgrade-", dir=TARGET.parent) as directory:
            prior = Path(directory) / "previous"
            following = Path(directory) / "next"
            for file, data in ((prior, old), (following, new)):
                with file.open("xb") as stage:
                    stage.write(data)
                    stage.flush()
                    os.fchown(stage.fileno(), os.geteuid(), os.getegid())
                    os.fchmod(stage.fileno(), 0o644)
                    os.fsync(stage.fileno())
            os.replace(following, TARGET)
            try:
                if TARGET.read_bytes() != new:
                    raise ValueError("Post-install verification failed.")
                os.fsync(parent)
            except BaseException:
                os.replace(prior, TARGET)
                os.fsync(parent)
                raise
    finally:
        os.close(parent)


def upgrade(old, new, apply):
    check_dirs(TARGET.parent)
    # Serialize even the timer stop/restore across concurrent installers. The
    # coordinator has a separate lock because it owns the actual reboot work.
    fd = os.open(TARGET.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return upgrade_enrolled(old, new, apply)
    finally:
        os.close(fd)


def upgrade_enrolled(old, new, apply):
    check_dirs(STATE)
    trusted(STATE, stat.S_ISDIR, 0o700)
    trusted(TARGET, stat.S_ISREG, 0o644)
    for name, unit in (("reboot-service.conf", SERVICE), ("reboot-timer.conf", TIMER)):
        if prop(unit, "DropInPaths") != str(DROPS[name]) or prop(unit, "NeedDaemonReload") != "no":
            raise ValueError(f"Unexpected or un-reloaded unit configuration: {unit}")
    idle()
    current = TARGET.read_bytes()
    if current == new:
        return "already current"
    if current != old:
        raise ValueError("Installed coordinator differs from both reviewed revisions.")
    if not apply:
        return "verified; rerun with --apply to install"
    timer = prop(TIMER, "ActiveState")
    if timer not in ("active", "inactive") or prop(TIMER, "Job") not in ("", "0"):
        raise ValueError("Reboot timer is in transition.")
    try:
        if timer == "active":
            systemctl("stop", TIMER)
        # The old coordinator records a deferral on lock contention. Stop only
        # its active timer during the swap, and never modify enablement.
        with locked():
            replace(old, new)
    except BaseException:
        if timer == "active":
            systemctl("start", TIMER)
        raise
    if timer == "active":
        try:
            systemctl("start", TIMER)
        except (OSError, subprocess.SubprocessError):
            # A failed timer restore is also a failed deployment. An unexpected
            # concurrent action is refused by the same lock and identity checks.
            if prop(TIMER, "ActiveState") == "active":
                systemctl("stop", TIMER)
            with locked():
                replace(new, old)
            systemctl("start", TIMER)
            raise
    return "installed"


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--previous", required=True, metavar="COMMIT")
    args.add_argument("--apply", action="store_true")
    options = args.parse_args()
    if os.geteuid() != 0:
        raise ValueError("Run from the operator's administrative terminal.")
    head, old, new = revisions(options.previous)
    print(f"{head}: {upgrade(old, new, options.apply)}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error
