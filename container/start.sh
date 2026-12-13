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
    version=$(head -c 129 .python-version)
    if [[ ${#version} -le 128 && $version =~ ^[[:space:]]*([0-9]+(\.[0-9]+){0,2})[[:space:]]*$ ]]; then
        pin=${BASH_REMATCH[1]}
    else
        echo "t3-sandbox: ignoring .python-version, expected one numeric version" >&2
    fi
fi

# A checkout can change the contents of /cache between starts.
if [[ $VIRTUAL_ENV != /cache/venv || -L /cache || -L "$VIRTUAL_ENV" ]]; then
    echo "t3-sandbox: unsafe project environment path" >&2
    exit 1
fi

# uv refuses to clear a non-venv. Preserve unexpected cache contents.
if [[ -e "$VIRTUAL_ENV" && ( ! -f "$VIRTUAL_ENV/pyvenv.cfg" ||
    -L "$VIRTUAL_ENV/pyvenv.cfg" || -L "$VIRTUAL_ENV/bin" ) ]]; then
    backup=$(mktemp -d /cache/venv-recovery.XXXXXXXX)
    mv -T -- "$VIRTUAL_ENV" "$backup/venv"
    echo "t3-sandbox: moved damaged environment to $backup/venv" >&2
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

# The jail clears T3_SANDBOX_MULTI. Keep the mode beside the read-only uv tool.
if [[ ${T3_SANDBOX_MULTI:-} == 1 ]]; then
    install -m 0444 /dev/null /usr/local/libexec/t3-multi
fi

# The launcher can reject a previous start's marker even before this script runs.
namespace=$(readlink /proc/self/ns/pid)
# PID 1 is tini, so its comm field contains no spaces.
started=$(awk '{print $22}' /proc/1/stat)
[[ $started =~ ^[0-9]+$ ]]
printf '%s %s\n' "$namespace" "$started" > "$ready"
exec "$@"
