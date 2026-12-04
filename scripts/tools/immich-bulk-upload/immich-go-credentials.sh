#!/usr/bin/env bash
# Keep credentials out of argv even on builds without API-key environment flags.
run_immich_upload() (
    umask 077
    local config
    config=$(mktemp --suffix=.json) || return 1
    trap 'rm -f -- "$config"' EXIT
    IMMICH_API_KEY="$IMMICH_API_KEY" IMMICH_ADMIN_API_KEY="${IMMICH_ADMIN_API_KEY:-}" \
        python3 - "$config" <<'PYTHON' || return 1
import json
import os
import sys

credentials = {"api-key": os.environ["IMMICH_API_KEY"]}
if os.environ["IMMICH_ADMIN_API_KEY"]:
    credentials["admin-api-key"] = os.environ["IMMICH_ADMIN_API_KEY"]
with open(sys.argv[1], "w") as stream:
    json.dump({"upload": credentials}, stream)
PYTHON
    immich-go upload from-folder --config="$config" "$@"
)
