# Default image

Copier’s `docker: false` is intentional. Template 5.6.0 generates a different
application entrypoint and a competing tag publisher.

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

When launching from a non-Git parent of clones, the image’s uv wrapper
selects a cached environment by Git common directory. Run `uv sync` and
`uv run` from inside each clone. Worktrees of the same clone share it by
default. Explicit project or active environments take precedence. Startup
records this mode beside the uv binary because the jail clears the launch
flag. For a single project the environment remains `/cache/venv`.

The cache volume survives recreation, but downloaded interpreters live in
the container. Startup may
need to download them again. A change of interpreter, including fallback,
replaces the cached venv and its packages. Run `uv sync` again afterwards.

If `/cache/venv` is a file or a directory without `pyvenv.cfg`, startup moves
it to `/cache/venv-recovery.XXXXXXXX/venv` and creates a new environment.
Inspect the reported backup before removing it. Startup refuses a symlink
at `/cache/venv`. With the container stopped, inspect the checkout's cache
volume and move the link aside without following it, then restart.

## Release

1. The repository owner enables Pages from the root of `gh-pages` and
   protects the `image-release` environment with required reviewers and
   **tag-only** deployment rules matching `image-*`. Protect release tags.
2. Tag the reviewed commit `image-0.1.0b1`. Wait for CI and the published
   GitHub prerelease with `docs.zip`. This tag never publishes to PyPI.
   Run `gh workflow run image.yml --ref image-0.1.0b1` and approve the
   deployment after both native builds and tests pass.
3. Make the GHCR package public and verify anonymous access, both platforms
   and the index digest before pinning it in the launcher.

```sh
image=ghcr.io/diamondlightsource/t3-sandbox:image-0.1.0b1
skopeo inspect --no-creds --raw "docker://$image" > index.json &&
  jq -e '[.manifests[].platform.architecture] | sort == ["amd64","arm64"]' index.json &&
  skopeo manifest-digest index.json
podman pull "$image"
```

Only manual dispatch on a published image tag can push. The workflow checks
approval, environment protections and the release commit, then publishes
the tested archives under that same tag. An existing tag or inconclusive
registry lookup blocks publication. Keep other writers off this package
because the check and push are separate.

After the digest pin is reviewed and merged, the owner sets up the `release`
environment with reviewers and numeric tag rules, and a pending PyPI trusted
publisher for `t3-sandbox` (owner `DiamondLightSource`, repository `t3-sandbox`,
workflow `ci.yml`, environment `release`). Tag that commit `0.1.0b1`, approve
the Python deployment and verify the wheel and sdist on PyPI and the GitHub
prerelease. Check the installed command with
`uvx --from t3-sandbox==0.1.0b1 t3-sandbox --help`.
