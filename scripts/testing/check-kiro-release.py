#!/usr/bin/python3 -I
"""Verify the immutable verifier and signed candidate wheel on an isolated CI home."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

ASSETS = Path(__file__).resolve().parents[2] / "infrastructure/kiro-vm"


def check():
    if os.geteuid() == 0:
        raise SystemExit("Use an unprivileged runner")
    where = "/var/tmp"
    with tempfile.TemporaryDirectory(dir=where, prefix="qacey-kiro-smoke.") as work:
        home = Path(work)
        venv = home / "venv"
        pin = ASSETS / "release.json"
        stage = ASSETS / "guest-root/usr/local/libexec/qacey-kiro-stage"
        env = {"HOME": work, "PATH": "/usr/bin:/bin", "TMPDIR": where, "LANG": "C.UTF-8"}
        subprocess.run([stage, pin, venv], env=env, check=True)
        cli = venv / "bin/kirocrew"
        config = home / ".kiro/crew/config.json"
        config.parent.mkdir(mode=0o700, parents=True)
        config.write_text(json.dumps({"agent": {"approval_mode": "interactive", "acp_backend": "kas",
                                                  "kas_bundle": True, "sandbox": "strict"}}))
        subprocess.run([cli, "kas", "install"], cwd=work, env=env, check=True)
        subprocess.run([cli, "kas", "status"], cwd=work, env=env, check=True)
        check_engine = runpy.run_path(str(ASSETS / "guest-root/usr/local/sbin/qacey-kiro-update"))["ENGINE_CHECK"]
        subprocess.run([venv / "bin/python", "-I", "-c", check_engine], cwd=work, env=env, check=True)
        admission = runpy.run_path(str(ASSETS / "guest-root/usr/local/libexec/qacey-kiro-admission.py"))
        resolver_check = (
            "import hashlib, sys; from importlib.resources import files; "
            "src=files('kiro_crew.security').joinpath('_child_realpath.py').read_bytes(); "
            "sys.exit(0 if hashlib.sha256(src).hexdigest() == sys.argv[1] else "
            "'Review the new Kiro resolver before updating the idle worker fingerprint')"
        )
        subprocess.run([venv / "bin/python", "-I", "-c", resolver_check, admission["FILESYSTEM_WORKER"]],
                       cwd=work, env=env, check=True)
        # Authentication is deliberately absent in this disposable build.
        # Detect loss of the admission contract before promoting a new pin.
        subprocess.run([venv / "bin/python", "-I", "-c",
                        "from inspect import signature; from kiro_crew.cli_restart_idle import _ask_gate; "
                        "signature(_ask_gate).bind(5476, service_only=True, commit=True, release=False)"],
                       cwd=work, env=env, check=True)
        print("Verified stable wheel, KAS and update gate for", json.loads(pin.read_text())["version"])


if __name__ == "__main__":
    check()
