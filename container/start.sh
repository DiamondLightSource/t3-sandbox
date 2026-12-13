#!/bin/bash
set -euo pipefail

ready=/run/t3-sandbox-ready
rm -f "$ready"

installer=(/usr/libexec/claude-sandbox/venv/bin/python -I -m claude_sandbox.installer
    --source /opt/sandbox/claude_sandbox/tree)
"${installer[@]}" --probe-userns
"${installer[@]}" --container-start

# Ignore project download settings during startup. uv still reads
# requires-python with --no-config, but needs an explicit version pin.
pin=
if [[ -f .python-version && ! -L .python-version ]]; then
    version=$(head -c 128 .python-version)
    if [[ $version =~ ^[[:space:]]*([0-9]+(\.[0-9]+){0,2})[[:space:]]*$ ]]; then
        pin=${BASH_REMATCH[1]}
    else
        echo "t3-sandbox: ignoring non-numeric .python-version at startup" >&2
    fi
fi

# A checkout can change the contents of /cache between starts.
if [[ $VIRTUAL_ENV != /cache/venv || -L /cache || -L "$VIRTUAL_ENV" ]]; then
    echo "t3-sandbox: unsafe project environment path" >&2
    exit 1
fi

# Try a download only when the project interpreter is missing. Resolve it
# away from the cache so a failed download cannot clear a usable venv.
options=(--no-config --managed-python --no-cache)
find_python() {
    uv python find "${options[@]}" --system ${pin:+"$pin"} 2>/dev/null
}
if ! python=$(find_python); then
    tmp=$(mktemp -d)
    if ! uv venv "${options[@]}" ${pin:+"--python=$pin"} "$tmp/venv" 2>/dev/null ||
        ! python=$(find_python); then
        echo "t3-sandbox: project Python unavailable, using bundled Python 3.14" >&2
        python=$(uv python find "${options[@]}" --no-project --system 3.14)
    fi
    rm -rf "$tmp"
fi
if [[ ! "$python" -ef "$VIRTUAL_ENV/bin/python" ]]; then
    uv venv "${options[@]}" --no-project --no-python-downloads --clear --python "$python" "$VIRTUAL_ENV"
fi

# The launcher can reject a previous start's marker even before this script runs.
namespace=$(readlink /proc/self/ns/pid)
printf '%s\n' "$namespace" > "$ready"
exec "$@"
