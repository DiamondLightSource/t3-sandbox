#!/bin/bash
# Run on a rootless Podman host. Never mount a checkout or real login.
set -euo pipefail
test "$(podman info --format '{{.Host.Security.Rootless}}')" = true
state=$(mktemp -d)
trap 'rm -rf "$state"' EXIT
mkdir -p "$state"/{project,login,cache,t3}

run_image() {
    podman run --rm -t --network=host --device /dev/net/tun \
        --security-opt label=disable --security-opt 'unmask=/proc/*' \
        -v "$state/login:/user-terminal-config" -v "$state/t3:/root/.t3" \
        -v "$state/cache:/cache" -v "$state/project:$state/project" \
        -e EXPECTED_DIR="$state/project" -w "$state/project" "${IMAGE:?}" bash -euc "$1"
}

# shellcheck disable=SC2016  # Expanded inside the container.
run_image '
    test "$PWD" = "$EXPECTED_DIR"
    test "$(cat /usr/libexec/claude-sandbox/version)" = 5.4.0b4
    test "$(cat /usr/libexec/claude-sandbox/t3-dist/.sandbox-version)" = 0.1.16
    test "$HOME/.claude.json" -ef /user-terminal-config/.claude.json
    jq -e "type == \"object\"" "$HOME/.claude.json" >/dev/null
    for dir in .claude .codex .pi; do
        test "$HOME/$dir" -ef "/user-terminal-config/$dir"
    done
    node --version
    npm --version
    python -c "import sys; assert sys.prefix == \"/cache/venv\" and sys.version_info[:2] == (3, 14)"
    touch /cache/venv/marker
    git config --global user.name "Image test"
    git config --global user.email image@example.invalid
    for agent in claude codex pi t3; do
        echo "Checking $agent"
        test "$(command -v "$agent")" = "/usr/local/bin/$agent"
        if [[ $agent != t3 ]]; then
            timeout 60 "$agent" --version > /tmp/version 2>&1
            grep -Eq "[0-9]+[.][0-9]+" /tmp/version
        fi
        timeout 120 claude-sandbox verify --agent "$agent" > /tmp/check 2>&1
        grep -q "Summary: 27 PASS / 0 FAIL" /tmp/check
        if grep -Eq "not tried|jail not active" /tmp/check; then exit 1; fi
        echo "$agent passed all 27 checks"
    done

    # Keep stdin open. Pairing output must never reach the CI log.
    if curl -s --max-time 1 http://127.0.0.1:3775/ >/dev/null; then exit 1; fi
    sleep 90 | t3 --port 3775 >/tmp/server 2>&1 &
    server=$!
    for _ in {1..60}; do
        kill -0 "$server"
        if curl -fs --max-time 2 http://127.0.0.1:3775/ | grep -qi "<html"; then
            exit 0
        fi
        sleep 1
    done
    echo "T3 did not serve its page" >&2
    exit 1
'

cd "$state/project"
mkdir .venv
touch .venv/untouched
run_image 'test -f /cache/venv/marker && test -f .venv/untouched'
echo 3.12 >.python-version
run_image 'python -c "import sys; assert sys.version_info[:2] == (3, 12)"'
cat >pyproject.toml <<'TOML'
[project]
name = "image-check"
version = "0"
requires-python = "==3.13.*"
TOML
rm .python-version
run_image '
    python -c "import sys; assert sys.version_info[:2] == (3, 13)"
    uv run --no-sync python -c "import sys; assert sys.prefix == \"/cache/venv\" and sys.version_info[:2] == (3, 13)"
    test ! -e /cache/venv/marker
    test -f .venv/untouched
'
