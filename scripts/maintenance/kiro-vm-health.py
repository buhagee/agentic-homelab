"""Send fixed, host-authored Kiro observations to Qacey's existing incident queue."""
from pathlib import Path
import subprocess
import sys
import time

SSH_CONFIG = "/mnt/ssd/kiro-vm/admin/ssh_config"
ENABLED = Path("/etc/libvirt/qacey-kiro-vm/monitor-enabled")
FIRST_DEFERRED = Path("/var/lib/qacey-kiro-maintenance/first-deferred")
INCIDENT = Path(__file__).resolve().parents[1] / "lib/incident.py"
STATES = ("healthy", "unknown", "failed")
DETAILS = {
    "probe": ("Kiro guest maintenance probe responded.",
              "Kiro guest is stopped or awaiting maintenance.",
              "Kiro guest maintenance probe unavailable. Check its VM, pinned host key and SSH access."),
    "apt": ("Ubuntu package-list refresh and security patching are current.",
            "Awaiting a confirmed guest Ubuntu update run.",
            "Kiro guest Ubuntu updates are failed, stale or disabled. Inspect apt-daily and apt-daily-upgrade."),
    "runtime": ("Kiro runtime maintenance reported a current version.",
                "Kiro runtime maintenance is pending or the gateway was intentionally stopped.",
                "Kiro release publication or update failed, rolled back, or is overdue. Inspect the host publisher and guest updater."),
    "reboot": ("Kiro reboot maintenance has no overdue deferral.",
               "Kiro reboot maintenance is deferred.",
               "Kiro reboot maintenance has been deferred for 24 hours or its host marker is invalid."),
}


def reboot_status(now):
    try:
        since = int(FIRST_DEFERRED.read_text().strip())
    except FileNotFoundError:
        return "healthy"
    except (OSError, ValueError):
        return "failed"
    return "unknown" if since > 0 and 0 <= now - since < 86400 else "failed"


def guest_status():
    state = subprocess.run(["/usr/bin/systemctl", "is-active", "qacey-kiro-vm.service"],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=5).stdout.strip()
    if state in ("inactive", "deactivating", "activating"):
        return ("unknown", "unknown", "unknown")
    if state != "active":
        return ("failed", "unknown", "unknown")
    # The guest is an untrusted source. Neither its output nor errors reach the
    # host journal, mail, shell or parser. Only nine exit codes carry observations.
    result = subprocess.run(
        ["/usr/bin/ssh", "-nT", "-F", SSH_CONFIG, "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
         "kiro-dev", "sudo", "-n", "--", "/usr/local/libexec/qacey-kiro-patch-status"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}, timeout=20)
    if result.returncode not in range(40, 49):
        return ("failed", "unknown", "unknown")
    apt, runtime = divmod(result.returncode - 40, 3)
    return ("healthy", STATES[apt], STATES[runtime])


def publisher_ready():
    try:
        timer = subprocess.check_output(["/usr/bin/systemctl", "show", "-p", "ActiveState", "--value",
                                         "qacey-kiro-publish.timer"], timeout=5, text=True)
        result = subprocess.check_output(["/usr/bin/systemctl", "show", "-p", "Result", "--value",
                                          "qacey-kiro-publish.service"], timeout=5, text=True)
        return timer.strip() == "active" and result.strip() == "success"
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    if not ENABLED.is_file():
        return
    try:
        probe, apt, runtime = guest_status()
    except (OSError, subprocess.TimeoutExpired):
        probe, apt, runtime = ("failed", "unknown", "unknown")
    if probe == "healthy" and not publisher_ready():
        runtime = "failed"
    observations = {"probe": probe, "apt": apt, "runtime": runtime, "reboot": reboot_status(time.time())}
    args = []
    for name, status in observations.items():
        args.extend(("home.kiro." + name, status, DETAILS[name][STATES.index(status)]))
    subprocess.run([sys.executable, "-I", "-B", str(INCIDENT), "--queue-only", "--batch", *args],
                   check=True)


if __name__ == "__main__":
    main()
