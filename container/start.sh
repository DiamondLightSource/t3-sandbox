#!/bin/bash
set -euo pipefail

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
if [[ -L "$VIRTUAL_ENV" ]]; then
    echo "t3-sandbox: refusing to replace a symlink at $VIRTUAL_ENV" >&2
    exit 1
fi

# Keep installed packages on restart. Recreate only for a different interpreter.
options=(--no-config --managed-python --no-cache)
if ! python=$(uv python find "${options[@]}" --system ${pin:+"$pin"} 2>/dev/null) ||
    [[ ! "$python" -ef "$VIRTUAL_ENV/bin/python" ]]; then
    uv venv "${options[@]}" --clear ${pin:+"--python=$pin"} "$VIRTUAL_ENV"
fi

exec "$@"
