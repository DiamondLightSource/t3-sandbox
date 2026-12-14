#!/bin/bash
# Run on a rootless Podman host. Never mount a checkout or real login.
set -euo pipefail
test "$(podman info --format '{{.Host.Security.Rootless}}')" = true
# Inspect the image before startup can seed the disposable login.
# shellcheck disable=SC2016
podman run --rm --network=none --entrypoint /bin/bash "${IMAGE:?}" -euc '
    jq -es ". == [{}]" "$HOME/.claude.json" >/dev/null 2>&1 &&
        test ! -e "$HOME/.claude/.credentials.json" &&
        test ! -e "$HOME/.claude/backups" &&
        ! compgen -G "$HOME/.claude.json.backup*" >/dev/null ||
        { echo "Unexpected Claude identity or backup in image" >&2; exit 1; }
'

state=$(mktemp -d)
trap 'rm -rf "$state"' EXIT
mkdir -p "$state"/{project,login,cache,t3}
# As the launcher sets it: per path in the container.
venv=/cache/venv-for$state/project

options=(
    --network=host --device /dev/net/tun
    --security-opt label=disable --security-opt 'unmask=/proc/*'
    -v "$state/login:/user-terminal-config" -v "$state/t3:/root/.t3"
    -v "$state/cache:/cache" -v "$state/project:$state/project"
    -e VIRTUAL_ENV="$venv" -e UV_PROJECT_ENVIRONMENT="$venv"
    -e EXPECTED_DIR="$state/project" -w "$state/project"
)

run_image() {
    # shellcheck disable=SC2016  # Check the current container on every start.
    podman run --rm -t "${options[@]}" "$IMAGE" bash -euc '
            ready=/run/t3-sandbox-ready
            test "$(wc -l < "$ready")" -eq 1
            started=$(cut -d " " -f 22 /proc/1/stat)
            test "$(cat "$ready")" = "$(readlink /proc/self/ns/pid) $started"
        '"$1"
}

# shellcheck disable=SC2016  # Expanded inside the container.
run_image '
    fail() { echo "Image smoke failed: $*" >&2; exit 1; }
    test "$PWD" = "$EXPECTED_DIR"
    test "$(cat /proc/1/comm)" = tini || fail "expected tini as PID 1"
    test "$(cat /usr/libexec/claude-sandbox/version)" = 5.4.0-beta.4 || fail "expected claude-sandbox 5.4.0-beta.4"
    test "$(cat /usr/libexec/claude-sandbox/t3-dist/.sandbox-version)" = 0.1.16 || fail "expected T3 0.1.16"
    test "$HOME/.claude.json" -ef /user-terminal-config/.claude.json
    jq -e "type == \"object\"" "$HOME/.claude.json" >/dev/null
    for dir in .claude .codex .pi; do
        test "$HOME/$dir" -ef "/user-terminal-config/$dir"
    done
    node --version
    npm --version
    python -c "import os, sys; assert os.path.realpath(sys.prefix) == os.environ[\"VIRTUAL_ENV\"]"
    test /opt/venv -ef "$VIRTUAL_ENV"
    touch "$VIRTUAL_ENV/marker"
    git config --global user.name "Image test"
    git config --global user.email image@example.invalid
    for agent in claude codex pi t3; do
        echo "Checking $agent"
        test "$(command -v "$agent")" = "/usr/local/bin/$agent" || fail "$agent shim missing or shadowed"
        if [[ $agent != t3 ]]; then
            timeout --foreground 60 "$agent" --version > /tmp/version 2>&1 ||
                fail "$agent --version exited $? (124 means timeout)"
            grep -Eq "[0-9]+[.][0-9]+" /tmp/version || fail "$agent returned no version"
        fi
        status=0
        timeout --foreground 120 claude-sandbox verify --agent "$agent" > /tmp/check 2>&1 || status=$?
        if (( status )) || ! grep -q "Summary: 27 PASS / 0 FAIL" /tmp/check ||
            grep -Eq "not tried|jail not active" /tmp/check; then
            # Only print check identifiers. Details may contain private data.
            grep -E "not tried|jail not active|\[FAIL\]" /tmp/check |
                grep -Eo "^ +\[(FAIL|PASS)\] [0-9]{2}" >&2 || true
            fail "$agent verification exited $status (124 means timeout), expected 27 passes with active network checks"
        fi
        echo "$agent passed all 27 checks"
    done

    # Keep stdin open. Pairing output must never reach the CI log.
    if curl -s --max-time 1 http://127.0.0.1:3775/ >/dev/null; then fail "port 3775 already in use"; fi
    sleep 90 | t3 --port 3775 >/tmp/server 2>&1 &
    server=$!
    for _ in {1..60}; do
        kill -0 "$server" || fail "T3 stopped before serving its page"
        if curl -fs --max-time 2 http://127.0.0.1:3775/ | grep -qi "<html"; then
            exit 0
        fi
        sleep 1
    done
    echo "T3 did not serve its page" >&2
    exit 1
'

cd "$state/project"
cat >pyproject.toml <<'TOML'
[project]
name = "image-check"
version = "0"
TOML
# shellcheck disable=SC2016  # Expanded inside the container.
run_image '
    # A new container keeps an existing venv.
    test -f "$VIRTUAL_ENV/marker"

    # In this disposable container only, use the verifier entry point to
    # run an offline project sync under the real T3 profile.
    cat > /usr/libexec/claude-sandbox/verify-sandbox-battery.sh <<"PROBE"
set -eu
test "$IS_SANDBOX_AGENT" = t3
test ! -w /opt/uv-python
uv sync --offline
uv run --offline python -c "import os, sys; assert os.path.realpath(sys.prefix) == os.environ[\"VIRTUAL_ENV\"]"
touch sync-ok
PROBE
    timeout --foreground 60 claude-sandbox verify --agent t3 >/tmp/sync-log 2>&1 ||
        { echo "Jailed uv sync probe failed (exit $?)" >&2; exit 1; }
    test -f sync-ok
    test ! -e .venv
'

# Startup runs as root outside the jail, so it must ignore project uv
# settings, including a .python-version naming an agent's script.
cat >run-me <<'SCRIPT'
#!/bin/sh
touch "$(dirname "$0")/ran"
SCRIPT
chmod +x run-me
echo "$state/project/run-me" >.python-version
rm -rf "$state/cache/venv-for$state/project"
# shellcheck disable=SC2016  # Expanded inside the container.
run_image '
    test ! -e ran
    python -c "import sys; assert sys.version_info[:2] == (3, 14)"
'
test ! -e ran

# Nor may it run commands an agent plants in the venv, even when the
# project asks for a Python the bundled 3.14 does not satisfy. Restart the
# same container, as the launcher does.
cat >pyproject.toml <<'TOML'
[project]
name = "image-check"
version = "0"
requires-python = "==3.12.*"
TOML
rm .python-version
cid=$(podman run -d "${options[@]}" "$IMAGE")
trap 'podman rm -f -t 0 "$cid" >/dev/null; rm -rf "$state"' EXIT
wait_ready() {
    for _ in {1..120}; do
        # shellcheck disable=SC2016  # Expanded inside the container.
        if podman exec "$cid" bash -c 'test "$(cat /run/t3-sandbox-ready)" = "$(
            readlink /proc/self/ns/pid) $(cut -d " " -f 22 /proc/1/stat)"' 2>/dev/null; then
            return
        fi
        sleep 1
    done
    echo "Image smoke failed: container not ready" >&2
    exit 1
}
wait_ready
# shellcheck disable=SC2016  # Expanded inside the container.
podman exec "$cid" bash -euc '
    rm "$VIRTUAL_ENV/bin/python"
    for name in python3 python3.12; do
        rm -f "$VIRTUAL_ENV/bin/$name"
        printf "#!/bin/sh\ntouch %s/planted\n" "$EXPECTED_DIR" >"$VIRTUAL_ENV/bin/$name"
        chmod +x "$VIRTUAL_ENV/bin/$name"
    done
'
podman restart -t 0 "$cid" >/dev/null
wait_ready
# shellcheck disable=SC2016  # Expanded inside the container.
podman exec "$cid" bash -euc '
    test ! -e planted
    "$VIRTUAL_ENV/bin/python" -c "import sys; assert sys.version_info[:2] == (3, 14)"
'
test ! -e planted
