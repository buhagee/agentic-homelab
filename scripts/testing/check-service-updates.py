#!/usr/bin/env python3
"""Check every tracked Compose deployment and systemd service against its update owner."""
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = re.compile(r"(?:docker-)?compose(?:[.-].*)?\.ya?ml$", re.I)
IMAGE = re.compile(r"([^$]+):\$\{([A-Z0-9_]+)(?::\?[^}]*)?\}")


def check_images(services, pins):
    for name, service in services.items():
        image = service.get("image", "")
        if "build" in service and (not image or re.fullmatch(r"qacey/[\w-]+:local", image)):
            continue
        match = IMAGE.fullmatch(image)
        if not match:
            raise ValueError(f"{name}: reference an annotated image pin in versions.env")
        package, pin = match.groups()
        # These two images ship with the Immich stack. The DB image has an operator-reviewed
        # extension ABI digest; the ML component releases in lockstep with the server.
        if (package, pin) == ("ghcr.io/immich-app/postgres", "IMMICH_POSTGRES_VERSION"):
            continue
        if (package, pin) == ("ghcr.io/immich-app/immich-machine-learning", "IMMICH_VERSION"):
            package = "ghcr.io/immich-app/immich-server"
        if pins.get(pin) != ("docker", package):
            raise ValueError(f"{name}: {pin} must track {package}")


def main():
    tracked = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0"))
    assets = {p for p in tracked if COMPOSE.fullmatch(Path(p).name)
              or p.endswith((".service", ".service.in"))}
    owners = json.loads((ROOT / "infrastructure/service-updates.json").read_text())
    if assets != set(owners):
        raise ValueError(f"update owner missing or obsolete: {sorted(assets ^ set(owners))}")
    versions = (ROOT / "versions.env").read_text()
    pins = {key: (source, package) for source, package, key in re.findall(
        r"^# renovate: datasource=(\S+) depName=\S+ packageName=(\S+)[^\n]*\n([A-Z0-9_]+)=",
        versions, re.MULTILINE)}
    for path, owner in owners.items():
        if owner["deploy"] not in tracked:
            raise ValueError(f"{path}: unknown deployment path {owner['deploy']}")
        if COMPOSE.fullmatch(Path(path).name):
            data = subprocess.check_output(
                ["docker", "compose", "--profile", "*", "-f", path, "config", "--no-interpolate",
                 "--no-env-resolution", "--format", "json"], cwd=ROOT)
            check_images(json.loads(data)["services"], pins)
        elif "release" in owner:
            pin = owner["release"]
            if pin not in pins or pin not in (ROOT / owner["deploy"]).read_text():
                raise ValueError(f"{path}: missing managed release pin {pin}")
        elif not owner.get("reason"):
            raise ValueError(f"{path}: declare its release or explain how its executable is supplied")


if __name__ == "__main__":
    main()
