#!/bin/bash
set -euo pipefail

ready=/run/t3-sandbox-ready
rm -f "$ready"

installer=(/usr/libexec/claude-sandbox/venv/bin/python -I -m claude_sandbox.installer
    --source /opt/sandbox/claude_sandbox/tree)
"${installer[@]}" --probe-userns
"${installer[@]}" --container-start

# A project venv, as claude-sandbox makes one. Best effort: Python and Git
# are the developer's to manage. /opt/venv/bin is on PATH.
if [[ ! -x $VIRTUAL_ENV/bin/python ]]; then
    uv venv --clear --quiet "$VIRTUAL_ENV" ||
        echo "t3-sandbox: could not create a venv at $VIRTUAL_ENV; continuing" >&2
fi
ln -sfn "$VIRTUAL_ENV" /opt/venv

# The launcher can reject a previous start's marker even before this script runs.
namespace=$(readlink /proc/self/ns/pid)
# PID 1 is tini, so its comm field contains no spaces.
started=$(awk '{print $22}' /proc/1/stat)
[[ $started =~ ^[0-9]+$ ]]
printf '%s %s\n' "$namespace" "$started" > "$ready"
exec "$@"
