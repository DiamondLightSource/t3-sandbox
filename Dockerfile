FROM ghcr.io/diamondlightsource/ubuntu-devcontainer:resolute AS runtime
USER root

# Keep project interpreters separate from the sandbox's private Python.
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN uv python install --no-config --no-cache --no-bin 3.14

# The public install command probes the build host. Use the wheel's image
# bootstrap instead and check namespaces at every container start.
# PyPI uses PEP 440. The launcher checks the upstream release stamp.
ARG SANDBOX_WHEEL_VERSION=5.4.0b4
ARG CLAUDE_SANDBOX_VERSION=5.4.0-beta.4
ARG T3_VERSION=0.1.16
RUN echo "claude-sandbox==${SANDBOX_WHEEL_VERSION} --hash=sha256:87056f53a327b1ff9d1700b5a90ec909ad8df69986de285b1c68a23b951f212a" \
    | uv pip install --python 3.14 --no-cache --no-deps --require-hashes --target /opt/sandbox -r - \
    && WITH_T3=1 bash /opt/sandbox/claude_sandbox/tree/.devcontainer/claude-sandbox/install.sh --image-build \
    && printf '{}\n' > "$HOME/.claude.json" \
    && rm -rf "$HOME"/.claude.json.backup* "$HOME/.claude/backups" \
    && cd /usr/libexec/claude-sandbox \
    && test -x claude && test -x codex-dist/bin/codex && test -x pi-dist/pi \
    && test -x t3-dist/t3 && test "$(cat t3-dist/.sandbox-version)" = "$T3_VERSION" \
    && apt-get install -y --no-install-recommends tini && test -x /usr/bin/tini \
    && apt-get dist-clean

# Preserve the sandbox shims' precedence over writable project commands.
ENV UV_CACHE_DIR=/cache/uv \
    UV_PROJECT_ENVIRONMENT=/cache/venv \
    VIRTUAL_ENV=/cache/venv \
    PATH="${PATH}:/cache/venv/bin"

COPY container/uv /usr/local/libexec/t3-uv-wrapper
RUN uv_path="$(command -v uv)" \
    && install "$uv_path" /usr/local/libexec/t3-uv \
    && install /usr/local/libexec/t3-uv-wrapper "$uv_path"

COPY container/start.sh /usr/local/bin/t3-sandbox-start
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/bin/bash", "/usr/local/bin/t3-sandbox-start"]
CMD ["sleep", "infinity"]

ARG IMAGE_VERSION=dev
ARG IMAGE_REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/DiamondLightSource/t3-sandbox" \
      org.opencontainers.image.url="https://github.com/DiamondLightSource/t3-sandbox" \
      org.opencontainers.image.title="t3-sandbox" \
      org.opencontainers.image.description="Default project devcontainer for t3-sandbox" \
      org.opencontainers.image.version="$IMAGE_VERSION" \
      org.opencontainers.image.revision="$IMAGE_REVISION"
