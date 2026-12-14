#!/bin/bash
set -euo pipefail

# This runs as root outside the jail, while agents can write the project
# and the venv under /cache. Never search either for commands here. The
# image PATH, which ends in /opt/venv/bin, returns for the final command.
image_path=$PATH
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

ready=/run/t3-sandbox-ready
rm -f "$ready"

installer=(/usr/libexec/claude-sandbox/venv/bin/python -I -m claude_sandbox.installer
    --source /opt/sandbox/claude_sandbox/tree)
"${installer[@]}" --probe-userns
"${installer[@]}" --container-start

# A project venv, as claude-sandbox makes one, always with the bundled
# Python 3.14. Ignore project files, uv settings and uv's cache, which agents
# can change. Best effort: after this, Python and Git are the developer's to
# manage. /opt/venv/bin is on the image PATH.
venv() {
    # Never let uv --clear follow a link out of the cache.
    if [[ $(realpath -m -- "$VIRTUAL_ENV") != "$VIRTUAL_ENV" ]]; then
        echo "t3-sandbox: $VIRTUAL_ENV is a link; not creating a venv" >&2
        return 1
    fi
    local options=(--no-config --no-project --no-cache --no-python-downloads)
    local python
    python=$(cd / && uv python find "${options[@]}" --managed-python --system 3.14)
    (cd / && uv venv "${options[@]}" --quiet --clear --python "$python" "$VIRTUAL_ENV")
}
if [[ ! -x $VIRTUAL_ENV/bin/python ]] && ! venv; then
    echo "t3-sandbox: could not create a venv at $VIRTUAL_ENV; continuing" >&2
fi
ln -sfn "$VIRTUAL_ENV" /opt/venv

# The launcher can reject a previous start's marker even before this script runs.
namespace=$(readlink /proc/self/ns/pid)
# PID 1 is tini, so its comm field contains no spaces.
started=$(awk '{print $22}' /proc/1/stat)
[[ $started =~ ^[0-9]+$ ]]
printf '%s %s\n' "$namespace" "$started" > "$ready"
export PATH=$image_path
exec "$@"
