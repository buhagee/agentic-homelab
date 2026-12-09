#!/usr/bin/python3
"""Publish only validated release data from protected main to an enrolled host."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

DIRECTORY = Path("/etc/kirocrew/ingress")
REGISTRY = DIRECTORY / "versions.env"
CREW_PIN = Path("/etc/qacey-kiro-version")
HOLD = Path("/etc/qacey-deploy/hold")
SOURCE = "https://raw.githubusercontent.com/buhagee/agentic-homelab/refs/heads/main/versions.env"
REPOSITORY = "envoyproxy/envoy"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+@sha256:[a-f0-9]{64}"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"


def pin(data, key, pattern):
    values = re.findall(rf"^{key}=(.*)$", data, re.MULTILINE)
    if len(values) != 1 or not re.fullmatch(pattern, values[0]):
        raise ValueError(f"invalid or duplicate {key}")
    return values[0]


def publish(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        stage = Path(stream.name)
        try:
            stream.write(text + "\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def compose(tag, *args):
    return run("/usr/bin/docker", "compose", "--env-file", ".env", "-f", "compose.yaml",
               *args, cwd=DIRECTORY, env={**os.environ, "KIRO_ENVOY_VERSION": tag})


def current(tag):
    return compose(tag, "ps", "--status", "running", "-q", "verifier")


def inspect(container, template):
    return run("/usr/bin/docker", "inspect", "--format", template, container)


def check_ingress(tag):
    container = current(tag)
    if not container or inspect(container, "{{.Config.Image}}") != f"{REPOSITORY}:{tag}":
        raise RuntimeError("expected verifier is not running")
    address = inspect(container, '{{(index .NetworkSettings.Networks "qacey-proxy").IPAddress}}')
    rule = inspect(container, '{{index .Config.Labels "traefik.http.routers.kiro-crew.rule"}}')
    host = re.fullmatch(r"Host\(`([A-Za-z0-9.-]+)`\)", rule)
    if not host:
        raise RuntimeError("invalid Kiro hostname rule")
    request = urllib.request.Request(f"http://{address}:8080/api/sessions", headers={"Host": host[1]})
    for _ in range(15):
        try:
            with urllib.request.urlopen(request, timeout=2):
                raise RuntimeError("verifier accepted an unsigned request")
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return
            raise RuntimeError(f"unexpected verifier status {exc.code}") from exc
        except urllib.error.URLError:
            time.sleep(1)
    raise RuntimeError("verifier did not become ready")


def update_ingress(tag):
    container = current(tag)
    if not container:
        return  # The operator owns stopped intent.
    previous = inspect(container, "{{.Config.Image}}").removeprefix(f"{REPOSITORY}:")
    if not re.fullmatch(TAG, previous):
        raise RuntimeError("cannot recover the running verifier by digest")
    if previous == tag:
        check_ingress(tag)
        return
    compose(tag, "pull", "verifier")
    if current(tag) != container or os.path.lexists(HOLD):
        return
    try:
        compose(tag, "up", "-d", "--no-deps", "--pull", "never", "verifier")
        check_ingress(tag)
    except Exception:
        compose(previous, "up", "-d", "--no-deps", "--pull", "never", "verifier")
        check_ingress(previous)
        raise


def main():
    if os.path.lexists(HOLD):
        return
    # Never source an env file from a checkout or execute instructions fetched from GitHub.
    data = run("/usr/bin/curl", "--fail", "--silent", "--show-error", "--proto", "=https",
               "--max-time", "30", "--max-filesize", "65536", SOURCE)
    crew = pin(data, "KIRO_CREW_VERSION", VERSION)
    envoy = pin(data, "KIRO_ENVOY_VERSION", TAG)
    if os.path.lexists(HOLD):
        return
    publish(CREW_PIN, crew)
    update_ingress(envoy)
    if not os.path.lexists(HOLD):
        publish(REGISTRY, f"KIRO_ENVOY_VERSION={envoy}")


if __name__ == "__main__":
    main()
