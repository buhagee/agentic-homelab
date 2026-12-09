#!/usr/bin/env bash
# Write the reviewed vendor bootstrap. Its embedded signing key verifies release manifests.
set -euo pipefail
dest=${1:?provide a destination for the verified installer}
stage=$(mktemp -- "${dest}.XXXXXXXX")
trap 'rm -f -- "$stage"' EXIT
curl -fsS --proto '=https' --max-time 60 \
  https://raw.githubusercontent.com/kirodotdev/KiroCrew/1001019f64cf47fe08b8f0e26d20223196ecabe6/cli.sh -o "$stage"
printf '%s  %s\n' 9aa3ea653550ec083d2d8fa8593305e65bb77aa46aa4e736657a3cd4619e2750 "$stage" | sha256sum --check --status
chmod 0644 "$stage"
mv -T -- "$stage" "$dest"
