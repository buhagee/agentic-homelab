#!/usr/bin/env bash
# Shared by bootstrap, the Oracle deployment and bouncer repair.

check_oracle_env() {
  local file="$1"
  if [[ -L "$file" || ! -f "$file" || ! -O "$file" || "$(stat -c '%a:%h' -- "$file")" != 600:1 ]]; then
    echo "Expected a root-owned regular .env.oracle with mode 0600 and one link. See docs/operations/deploy-runner.md." >&2
    return 1
  fi
}

# Publish generated values together. Passing variable names keeps secrets out
# of process arguments. Resolve the home secret overlay's intentional symlink.
save_env_settings() (
  local file="$1" name
  shift
  for name in "$@"; do export "$name"; done
  python3 - "$file" "$@" <<'PY'
import os
from pathlib import Path
import re
import sys
import tempfile

path = Path(sys.argv[1]).resolve()
values = {key: os.environ[key] for key in sys.argv[2:]}
if any(not re.fullmatch(r"[A-Za-z0-9+/=.]+", value) for value in values.values()):
    sys.exit("Invalid generated environment value")
try:
    with path.open() as current:
        original = os.fstat(current.fileno())
        lines = current.read().splitlines()
except FileNotFoundError:
    original = None
    lines = []
output = []
seen = set()
for line in lines:
    key, sep, _ = line.partition("=")
    if sep and key in values:
        if key not in seen:
            output.append(f"{key}={values[key]}")
        seen.add(key)
    else:
        output.append(line)
output += [f"{key}={value}" for key, value in values.items() if key not in seen]
with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
    tmp = Path(stream.name)
    try:
        stream.write("\n".join(output) + "\n")
        stream.flush()
        if original is not None:
            pending = os.fstat(stream.fileno())
            if (pending.st_uid, pending.st_gid) != (original.st_uid, original.st_gid):
                os.fchown(stream.fileno(), original.st_uid, original.st_gid)
        os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
PY
)

# cscli emits its generated key on stdout in raw mode. Consume it privately and
# publish the same credential to the env file used for Traefik rendering.
register_bouncer() {
  local container="$1" bouncer="$2" env_file="$3" setting="$4" generated
  generated="$(docker exec "$container" cscli bouncers add "$bouncer" -o raw)" || return 1
  if [[ "$generated" =~ ^[A-Za-z0-9+/]{43}$ ]]; then
    if (printf -v "$setting" '%s' "$generated"; save_env_settings "$env_file" "$setting"); then
      printf -v "$setting" '%s' "$generated"
      return 0
    fi
  fi
  echo "Could not persist the issued CrowdSec key; removing the incomplete registration" >&2
  docker exec "$container" cscli bouncers delete "$bouncer" >/dev/null ||
    echo "Could not remove the incomplete CrowdSec registration. Retry setup or run bouncer repair." >&2
  return 1
}

ensure_bouncer() {
  local container="$1" bouncer="$2" env_file="$3" setting="$4" lapi_ip="$5"
  local key="${!setting:-}" status
  if docker exec "$container" cscli bouncers inspect "$bouncer" >/dev/null 2>&1; then
    if valid_bouncer_key "$key"; then
      # Only a definite authentication rejection warrants rotating this key.
      status="$(curl --silent --show-error --noproxy '*' --max-time 5 --retry 2 --retry-connrefused \
        --header @- --output /dev/null --write-out '%{http_code}' \
        "http://${lapi_ip}:8080/v1/decisions?ip=127.0.0.1" <<<"X-Api-Key: ${key}")" || return 1
      case "$status" in
        200) return 0 ;;
        401|403) ;;
        *) echo "CrowdSec returned HTTP $status while checking the saved bouncer key" >&2; return 1 ;;
      esac
    fi
    docker exec "$container" cscli bouncers delete "$bouncer" >/dev/null || return 1
  fi
  register_bouncer "$container" "$bouncer" "$env_file" "$setting"
}
