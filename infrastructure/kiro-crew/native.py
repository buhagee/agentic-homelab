"""Unprivileged Crew service lifecycle. Only systemd starts the gateway."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HOME = Path("/var/lib/kiro-crew")
PYTHON = HOME / ".kiro/crew-venv/bin/python"
CLI = HOME / ".local/bin/kirocrew"
LIB = Path("/usr/local/lib/qacey-kiro")
DESIRED = Path("/etc/qacey-kiro-version")
STATE = HOME / ".qacey-release.json"
HOLD = Path("/etc/qacey-deploy/hold")
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
ENGINE_CHECK = ("from kiro_crew.acp.kas_bundle import installed_bundle; "
                "raise SystemExit(0 if installed_bundle() else 1)")


def version(value):
    if not re.fullmatch(VERSION, value):
        raise ValueError("invalid Crew release")
    return value


def installed():
    return version(subprocess.check_output(
        [PYTHON, "-I", "-c", "from importlib.metadata import version; print(version('kirocrew'))"],
        text=True).strip())


def desired():
    if os.path.lexists(HOLD) or not DESIRED.exists():
        return None
    return version(DESIRED.read_text().strip())


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(record):
    stage = STATE.with_suffix(".tmp")
    stage.write_text(json.dumps(record))
    stage.replace(STATE)


INSTALL_PATH = f"{HOME}/.kiro/crew-python/cpython-3.12.13-linux-x86_64-gnu/bin:/usr/bin:/bin"


def can_install():
    # The vendor bootstrap selects pipx whenever present, which would target a different venv.
    return shutil.which("pipx", path=INSTALL_PATH) is None


def install(target):
    env = {**os.environ, "PATH": INSTALL_PATH}
    if not can_install():
        raise RuntimeError("this deployment requires the reviewed venv installer path")
    subprocess.run(["/bin/sh", LIB / "cli.sh", "--system-python", "--version", version(target)],
                   check=True, env=env)
    if installed() != target:
        raise RuntimeError("installed Crew version differs from its pin")
    subprocess.run([PYTHON, "-I", "-c", ENGINE_CHECK], check=True)


def prepare():
    record = state()
    previous = record.get("good")
    if record.get("trial"):
        # A previous trial never passed readiness. Retry recovery across power loss.
        install(version(previous))
        save({"good": previous, "failed": record["trial"]})
        return
    target = desired()
    if previous and target and target != record.get("failed") and installed() != target and can_install():
        save({"good": previous, "trial": target})
        install(target)


def ready():
    record = state()
    actual = installed()
    if record.get("trial", actual) != actual:
        raise RuntimeError("unexpected native runtime at startup")
    subprocess.run([PYTHON, "-I", "-c", ENGINE_CHECK], check=True)
    for _ in range(60):
        try:
            with urllib.request.urlopen("http://127.0.0.1:5476/api/ready", timeout=2) as response:
                if response.status == 200:
                    record.pop("trial", None)
                    record["good"] = actual
                    save(record)
                    return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("Crew failed its loopback readiness check")


def watch(parent, gateway):
    # Run alongside our own gateway in its private service namespace. The SDK verifies
    # the local peer before the admission request. A refused or unknown result defers.
    while os.getppid() == parent:
        time.sleep(60)
        try:
            target = desired()
            record = state()
            if not target or not record.get("good") or target in (record["good"], record.get("failed")):
                continue
            if not can_install():
                print("Crew update deferred: installer would select pipx", flush=True)
                continue
            gate = [PYTHON, "-I", LIB / "idle.py"]
            if subprocess.run(gate, timeout=40).returncode:
                continue
            if os.getppid() != parent or desired() != target:
                subprocess.run([*gate, "release"], timeout=20)
                continue
            signal.pidfd_send_signal(gateway, signal.SIGTERM)
            return
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"Crew update deferred ({type(exc).__name__})", flush=True)


def launch():
    parent = os.getpid()
    gateway = os.pidfd_open(parent)
    if os.fork() == 0:
        try:
            watch(parent, gateway)
        finally:
            os._exit(0)
    os.close(gateway)
    os.execv(PYTHON, [str(PYTHON), "-I", str(CLI), "gateway", "--no-open", "--no-crons",
                      "--no-tunnel", "--approval", "interactive", "--port", "5476"])


if __name__ == "__main__":
    {"prepare": prepare, "ready": ready, "launch": launch}[sys.argv[1]]()
