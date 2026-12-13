# Default image

Build and test from the repository root on a disposable Linux host with
rootless Podman, user namespaces and /dev/net/tun. The smoke test uses host
networking and loopback port 3775. All mounts are temporary.

```sh
podman build --ignorefile Dockerfile.dockerignore --target runtime -t localhost/t3-sandbox:test .
IMAGE=localhost/t3-sandbox:test bash container/smoke.sh
```

The DLS resolute base index, T3 0.1.16 checksums and Claude, Codex and Pi
release assets cover Linux amd64 and arm64. The base tag floats. Rebuilding can
change its tools and the agent versions selected by the upstream installer.
Only a passing native job confirms a working image. Both jobs require
agent launches, all 27 sandbox checks per profile and a responding T3 server.

The public sandbox install command probes namespaces during build. We use
the `5.4.0b4` wheel's internal image bootstrap and runtime installer instead.
The installer stamps the upstream release name `5.4.0-beta.4` for the launcher.
Review both paths, the wheel hash, binary locations and battery count on
upgrades. There is no separate upstream compatibility guarantee.

## Launcher contract (#8)

- Keep the launcher on the host. Pin the released image by manifest digest.
  Set `overrideCommand: false` and keep the image entrypoint and sleep command.
  Tini reaps children and forwards stop signals to the process group.
  Wait with a timeout for `/run/t3-sandbox-ready`. Its single line contains
  `readlink /proc/self/ns/pid`, a space and PID 1's start time in ticks
  (field 22 of `/proc/1/stat`). Compare both inside the running container
  before opening a shell or launching tools. Stop waiting if it exits.
  Startup clears the marker and writes it after namespace, login and Python
  setup. Checking both fields rejects stale markers after a restart.
- Bind the checkout read-write at its canonical host path. Set both Podman's
  workdir and `workspaceFolder` to that path. Use the project's usual host
  network, TUN device, label disable and `unmask=/proc/*` options.
- Mount the shared login directory at `/user-terminal-config` and separate
  named volumes per checkout at `/root/.t3` and `/cache`. Never bind host
  T3 state. Supply a Git identity for sandbox verification.

## Python

Startup accepts a single numeric version in `.python-version`. It warns and
ignores multiple versions on separate lines or non-numeric pins, letting
uv select from `requires-python`.
If the requested interpreter is unavailable, startup warns and uses bundled
Python 3.14 so the shell opens. Project commands can still require the
requested version. Interpreters under `/opt/uv-python` are read-only in the jail.
To add one, run `uv python install --no-config --no-bin 3.13` in the outer
container shell, substituting the required version, then restart.

Run `uv sync` and `uv run python` for the project. Bare `python3` can resolve
to Ubuntu's interpreter because system commands precede the writable
`/cache/venv/bin` on PATH. The host checkout's `.venv` stays untouched.

Worktrees in one T3 server share its environment. The cache volume survives
recreation, but downloaded interpreters live in the container. Startup may
need to download them again. A change of interpreter, including fallback,
replaces the cached venv and its packages. Run `uv sync` again afterwards.

If `/cache/venv` is a file or a directory without `pyvenv.cfg`, startup moves
it to `/cache/venv-recovery.XXXXXXXX/venv` and creates a new environment.
Inspect the reported backup before removing it. Startup refuses a symlink
at `/cache/venv`. With the container stopped, inspect the checkout's cache
volume and move the link aside without following it, then restart.

## Release

Before first use, configure `image-release` with required reviewers and select
deployment rules for version **tags only**, for example `*.*.*`. Dispatch
**Default image** on a published release with
`gh workflow run image.yml --ref 0.1.0`, substituting the release tag.

After both native jobs pass, the workflow checks the protection rules, run
approval and release commit. It serializes publication per tag and pushes
the tested archives to `ghcr.io/diamondlightsource/t3-sandbox:<tag>` only
when authenticated GHCR reports a missing manifest or repository. An existing
tag or inconclusive lookup blocks publication. Keep other writers off this package.
The registry check and push are separate operations. PR, main and ordinary
tag pushes cannot publish. There is no floating image tag.

Before pinning the release in the launcher, verify public access with
`skopeo inspect --no-creds docker://ghcr.io/diamondlightsource/t3-sandbox:0.1.0`
using the actual tag. A successful authenticated push does not confirm an
anonymous pull. If the package is private, its owner must make it public
and repeat the check.
