# Default image

Releases follow the Copier template, with one tag for the image and the Python
package. `docker: false` is still intentional. The template's own container
workflow builds amd64 only and tests an application entrypoint.
`.github/workflows/_container.yml` replaces it.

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

- Keep the launcher on the host. It uses the image tagged with its own version.
  Set `overrideCommand: false` and keep the image entrypoint and sleep command.
  Tini reaps children and forwards stop signals to the process group.
  Wait with a timeout for `/run/t3-sandbox-ready`. Its single line contains
  `readlink /proc/self/ns/pid`, a space and PID 1's start time in ticks
  (field 22 of `/proc/1/stat`). Compare both inside the running container
  before opening a shell or launching tools. Stop waiting if it exits.
  Startup clears the marker and writes it after namespace, login and Python
  setup. Checking both fields rejects stale markers after a restart.
- Bind the folder read-write at its host path, or at `/workspaces` with
  `--workspaces`. Set both Podman's workdir and `workspaceFolder` to that
  path. Use the project's usual host network, TUN device, label disable and
  `unmask=/proc/*` options.
- Mount the shared login directory at `/user-terminal-config` and separate
  named volumes per folder at `/root/.t3` and `/cache`. Never bind host
  T3 state. Supply a Git identity for sandbox verification.
- Set `VIRTUAL_ENV` and `UV_PROJECT_ENVIRONMENT` to `/cache/venv-for<path>`,
  where `<path>` is the folder's path in the container.

## Python

As in claude-sandbox, startup makes a venv at `$VIRTUAL_ENV` with `uv venv`
when it has no `python`, and links `/opt/venv` to it (`/opt/venv/bin` is last
on PATH). This is best effort: a failure is reported and the container still
starts. Startup runs as root outside the jail, while agents can write the
project and the venv. So it uses a fixed PATH without `/opt/venv/bin`, runs
uv from `/` with `--no-config --no-project --no-cache --no-python-downloads`,
always builds the venv with the bundled Python 3.14 by absolute path, and
refuses a `$VIRTUAL_ENV` reached through a link. After that, Python and Git
are yours to manage with `uv sync` and `uv run`, which follow the project.

Interpreters live in `/opt/uv-python` in the container layer, read-only in
the jail. Install one with `uv python install`, or a `uv sync` that needs it,
from the root shell. The venv is on the cache volume and survives
`--recreate`, unless it was built on such an interpreter: that is lost with
the container, and startup then recreates the venv empty.

## Release

Tag the reviewed `main` commit with a version such as `0.1.0b3` and push the
tag. CI runs every check, builds and tests the image on both architectures,
then pushes it to `ghcr.io/diamondlightsource/t3-sandbox:0.1.0b3`. Only then
does it publish the same version to PyPI and create the GitHub release.
If a step fails, rerun the failed jobs. The workflow refuses to overwrite a
published image tag, so fix a bad release with a new version.

Before the first tag, the owner adds a pending PyPI trusted publisher for
`t3-sandbox` (owner `DiamondLightSource`, repository `t3-sandbox`, workflow
`ci.yml`, environment `release`). After the first push, make the GHCR package
public if needed. Enable Pages from the root of `gh-pages` to serve the docs.
Anyone who can push a version tag can release. Consider a
tag ruleset. Check that a release can be pulled without logging in.

```sh
skopeo inspect --no-creds --raw docker://ghcr.io/diamondlightsource/t3-sandbox:0.1.0b3 |
  jq -e '[.manifests[].platform.architecture] | sort == ["amd64","arm64"]'
uvx t3-sandbox@0.1.0b3 --version
```
