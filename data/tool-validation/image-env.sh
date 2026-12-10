#!/usr/bin/env bash

# Resolve an image reference without executing the dotenv file as shell code.
# Precedence: exported environment variable > dotenv file > local default.
resolve_workload_image() {
    local key=$1
    local default_image=$2
    local env_file=$3
    local value=
    local line
    local found=0

    value=$(printenv "$key" 2>/dev/null || true)
    if [ -n "$value" ]; then
        printf '%s\n' "$value"
        return 0
    fi

    if [ -f "$env_file" ] && [ ! -r "$env_file" ]; then
        echo "Workload image environment file is not readable: $env_file" >&2
        return 66
    fi

    if [ -f "$env_file" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            line=${line%$'\r'}
            case "$line" in
                ''|'#'*) continue ;;
                "$key="*)
                    if [ "$found" -eq 1 ]; then
                        echo "Duplicate $key in $env_file" >&2
                        return 64
                    fi
                    value=${line#*=}
                    found=1
                    ;;
            esac
        done < "$env_file"
    fi

    if [ "$found" -eq 0 ]; then
        printf '%s\n' "$default_image"
        return 0
    fi

    case "$value" in
        ''|*[!A-Za-z0-9._/@:+-]*)
            echo "Invalid $key in $env_file: use an unquoted Docker image reference" >&2
            return 64
            ;;
    esac

    printf '%s\n' "$value"
}
