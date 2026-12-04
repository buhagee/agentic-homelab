#!/usr/bin/env bash
# Shared admission checks for automated platform deployment and health monitoring.

QACEY_DEPLOY_CONTROL_DIR=/etc/qacey-deploy
QACEY_DEPLOY_HOLD_FILE="${QACEY_DEPLOY_CONTROL_DIR}/hold"
QACEY_DEPLOY_DESIRED_SERVICES_FILE="${QACEY_DEPLOY_CONTROL_DIR}/desired-services"

qacey_deploy_control_path_is_secure() {
  local path="$1" kind="$2" uid mode

  if [[ "$kind" == directory ]]; then
    [[ -d "$path" && ! -L "$path" ]] || {
      echo "ERROR: deployment control directory is missing or unsafe: $path" >&2
      return 1
    }
  else
    [[ -f "$path" && ! -L "$path" ]] || {
      echo "ERROR: deployment control file is missing or unsafe: $path" >&2
      return 1
    }
  fi

  uid="$(stat -Lc '%u' -- "$path")" || return 1
  mode="$(stat -Lc '%a' -- "$path")" || return 1
  if [[ "$uid" != 0 ]] || (( (8#$mode & 0022) != 0 )); then
    echo "ERROR: deployment control path must be root-owned and not group/world-writable: $path" >&2
    return 1
  fi
}

qacey_validate_deploy_control() {
  qacey_deploy_control_path_is_secure "$QACEY_DEPLOY_CONTROL_DIR" directory || return 1
  qacey_deploy_control_path_is_secure "$QACEY_DEPLOY_DESIRED_SERVICES_FILE" file || return 1
  if [[ -e "$QACEY_DEPLOY_HOLD_FILE" || -L "$QACEY_DEPLOY_HOLD_FILE" ]]; then
    qacey_deploy_control_path_is_secure "$QACEY_DEPLOY_HOLD_FILE" file || return 1
  fi
}

qacey_deployment_is_held() {
  [[ -f "$QACEY_DEPLOY_HOLD_FILE" && ! -L "$QACEY_DEPLOY_HOLD_FILE" ]]
}

qacey_load_desired_services() {
  local output_name="$1" line line_number=0
  local -n output="$output_name"
  local -A seen=()

  qacey_validate_deploy_control || return 1
  output=()
  while IFS= read -r line || [[ -n "$line" ]]; do
    ((line_number += 1))
    [[ -z "$line" || "$line" == \#* ]] && continue
    if [[ ! "$line" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
      echo "ERROR: invalid service on line $line_number of $QACEY_DEPLOY_DESIRED_SERVICES_FILE" >&2
      return 1
    fi
    if [[ -z "${seen[$line]+x}" ]]; then
      output+=("$line")
      seen["$line"]=1
    fi
  done < "$QACEY_DEPLOY_DESIRED_SERVICES_FILE"
}
