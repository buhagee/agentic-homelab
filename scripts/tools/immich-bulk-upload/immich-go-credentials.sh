#!/usr/bin/env bash

# Export API keys only when the installed immich-go explicitly advertises a
# supported environment variable. Unsupported versions fail closed instead of
# falling back to secret-bearing --api-key process arguments.
prepare_immich_go_credentials() {
    local help_output
    if ! help_output=$(immich-go upload from-folder --help 2>&1); then
        echo "Unable to inspect immich-go credential options" >&2
        return 1
    fi

    if grep -qE '(^|[^[:alnum:]_])IMMICH_API_KEY([^[:alnum:]_]|$)' <<< "$help_output"; then
        export IMMICH_API_KEY
    elif grep -qE '(^|[^[:alnum:]_])IMMICH_GO_API_KEY([^[:alnum:]_]|$)' <<< "$help_output"; then
        export IMMICH_GO_API_KEY="$IMMICH_API_KEY"
    else
        echo "immich-go does not advertise an API-key environment variable" >&2
        return 1
    fi

    if [[ "${PAUSE_IMMICH_JOBS:-false}" == "true" && -n "${IMMICH_ADMIN_API_KEY:-}" ]]; then
        if grep -qE '(^|[^[:alnum:]_])IMMICH_ADMIN_API_KEY([^[:alnum:]_]|$)' <<< "$help_output"; then
            export IMMICH_ADMIN_API_KEY
        elif grep -qE '(^|[^[:alnum:]_])IMMICH_GO_ADMIN_API_KEY([^[:alnum:]_]|$)' <<< "$help_output"; then
            export IMMICH_GO_ADMIN_API_KEY="$IMMICH_ADMIN_API_KEY"
        else
            echo "immich-go does not advertise an admin API-key environment variable" >&2
            return 1
        fi
    fi
}
