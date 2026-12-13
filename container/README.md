# Default image

Build and test from the repository root on a disposable Linux host with
rootless Podman, user namespaces and /dev/net/tun. The smoke test uses host
networking and loopback port 3775. All mounts are temporary.

```sh
podman build --ignorefile Dockerfile.dockerignore --target runtime -t localhost/t3-sandbox:test .
IMAGE=localhost/t3-sandbox:test bash container/smoke.sh
```

The DLS resolute base index, T3 0.1.16 checksums and Claude, Codex and Pi
release assets cover Linux amd64 and arm64. The agents follow the upstream
installer's release selection and may change between builds. Only a passing
native job confirms a working image for that architecture. Both jobs require
agent launches, all 27 sandbox checks per profile and a responding T3 server.
Neither architecture has been run locally in the development jail.

The public sandbox install command probes namespaces during build. We use
the 5.4.0b4 wheel's internal image bootstrap and runtime installer instead.
Review both paths, the wheel hash, binary locations and battery count on
upgrades. There is no separate upstream compatibility guarantee.

## Launcher contract (#8)

- Keep the launcher on the host. Pin the released image by manifest digest.
  Set `overrideCommand: false` and keep the image entrypoint and sleep command.
  Wait for startup to complete before running tools.
- Bind the checkout read-write at its canonical host path. Set both Podman's
  workdir and `workspaceFolder` to that path. Use the project's usual host
  network, TUN device, label disable and `unmask=/proc/*` options.
- Mount the shared login directory at `/user-terminal-config` and separate
  named volumes per checkout at `/root/.t3` and `/cache`. Never bind host
  T3 state. Supply a Git identity for sandbox verification.
- Startup checks namespaces, links logins and prepares `/cache/venv`.
  A numeric `.python-version` takes precedence over `requires-python`.
  Python 3.14 is bundled. Other versions may require a download at startup.
  A changed interpreter replaces the venv. Run `uv sync` to install dependencies
  and `uv run python` to use them without changing the checkout's `.venv`.
  Worktrees inside one T3 server share its environment.

## Release

Configure required reviewers and restrict the `image-release` environment to
release tags before first use. Dispatch **Default image** on a published
version tag, for example with `gh workflow run image.yml --ref 0.1.0`.
After both native checks and environment approval, the publish job verifies
the release and tag commit and combines the tested archives at
`ghcr.io/diamondlightsource/t3-sandbox:<tag>`. PR, main and ordinary tag
pushes cannot publish. There is no floating tag.
