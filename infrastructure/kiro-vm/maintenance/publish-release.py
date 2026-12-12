#!/usr/bin/python3 -I
"""Pass the release specified by the deployed protected main to the running VM."""
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import urllib.request

REPO = "buhagee/agentic-homelab"
HOLD = Path("/etc/qacey-deploy/hold")
UUID = "db723851-602a-4c21-8d50-93b8844be5f6"
SSH_CONFIG = "/mnt/ssd/kiro-vm/admin/ssh_config"


def deployed_sha():
    operator = subprocess.check_output(["/usr/bin/systemctl", "show", "--property=User", "--value",
                                        "qacey-deploy-reconcile.service"], text=True, timeout=10).strip()
    account = pwd.getpwnam(operator)
    marker = Path(account.pw_dir) / ".local/state/qacey-deploy/last-good"
    with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != account.pw_uid:
            raise ValueError("Unexpected deployment marker type or owner")
        sha = src.read(42).strip()
        if not re.fullmatch(b"[a-f0-9]{40}", sha):
            raise ValueError("Invalid deployment marker")
        return sha.decode("ascii")


def publish():
    if HOLD.exists():
        return
    state = subprocess.check_output(["/usr/bin/virsh", "-c", "qemu:///system", "domstate", UUID],
                                    env={**os.environ, "LC_ALL": "C"}, text=True).strip()
    if state != "running":
        return
    sha = deployed_sha()
    git = ["/usr/bin/git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", "refs/heads/main"]
    tip = subprocess.check_output(git, timeout=30, text=True,
                                  env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent",
                                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}).split()
    if tip != [sha, "refs/heads/main"]:
        print("Waiting for protected main to finish deploying.")
        return
    url = f"https://raw.githubusercontent.com/{REPO}/{sha}/infrastructure/kiro-vm/release.json"
    with urllib.request.urlopen(url, timeout=30) as source:
        pin = source.read(1025)
    if not 0 < len(pin) <= 1024:
        raise ValueError("Unexpected release data size")
    if HOLD.exists() or sha != deployed_sha():
        return
    subprocess.run(["/usr/bin/ssh", "-F", SSH_CONFIG, "-T", "-oBatchMode=yes", "-oConnectTimeout=8",
                    "kiro-dev", "sudo -n -- /usr/local/sbin/qacey-kiro-receive-release"],
                   input=pin, timeout=30, check=True)


if __name__ == "__main__":
    publish()
