#!/usr/bin/env bash
# GitHub-hosted fixture. No host units, account, or private configuration needed.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
fixture=$(mktemp -d "${RUNNER_TEMP:?requires a disposable CI runner}/kiro-release.XXXXXXXX")
trap 'rm -rf -- "$fixture"' EXIT
mkdir -m 0700 "$fixture/home" "$fixture/tmp"
version=$(sed -n 's/^KIRO_CREW_VERSION=//p' "$root/versions.env")
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
bash "$root/infrastructure/kiro-crew/fetch-installer.sh" "$fixture/cli.sh"
env -i HOME="$fixture/home" PATH=/usr/bin:/bin TMPDIR="$fixture/tmp" \
  DO_NOT_TRACK=1 KIROCREW_TELEMETRY=0 /bin/sh "$fixture/cli.sh" --system-python --version "$version"
cli="$fixture/home/.local/bin/kirocrew"
interpreter=$(sed -n '1s/^#!//p' "$cli")
env -i HOME="$fixture/home" PATH=/usr/bin:/bin "$interpreter" -I - "$version" <<'PY'
from importlib.metadata import version
from inspect import signature
import sys
from kiro_crew.cli_restart_idle import _ask_gate
from kiro_crew.sandbox_probe import _probe_unshare_via_spawn
from kiro_crew.acp.kas_bundle import installed_bundle
assert version("kirocrew") == sys.argv[1]
signature(_ask_gate).bind(5476, service_only=True, commit=True)
signature(_ask_gate).bind(5476, release=True)
assert installed_bundle(), "release has no installed KAS engine"
PY
