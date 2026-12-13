```{include} ../README.md
```

## Launcher image

Build from a trusted checkout containing the runtime Dockerfile from #7.
Use its immutable local ID. The launcher accepts no tags or project-supplied
image settings for this mode.

```sh
podman build --ignorefile Dockerfile.dockerignore --target runtime -t localhost/t3-sandbox:test .
image=$(podman image inspect --format '{{.Id}}' localhost/t3-sandbox:test)
cd /path/to/project
uv run --project /path/to/t3-sandbox t3-sandbox --image --local-image "$image"
```

Omit `--image` to try the project first. Answering no, a missing configuration
or a pre-approval configuration refusal selects the image. Approval requires
a terminal. Build, inspection and startup failures stop the launch.
The launcher generates a private configuration outside the checkout. Both
the workspace and workdir use the canonical host path. Choose a folder
outside system directories. The image entrypoint prepares logins and Python.
Startup waits up to five minutes for a marker matching the current PID
namespace and Tini start time.
Set your host Git name and email before launching.

Each checkout has its own image container, T3 volume and Python cache.
Use `uv sync` and `uv run python` in the shell. Recreation keeps both
volumes but Python changes can replace the virtual environment.
Use `--image --recreate --local-image "$image"` after changing the image ID.
Even `clean --image --threads` retains the Python cache.

Linked checkouts use image mode. Standard absolute Git worktree registrations
require a separate confirmation every launch. The launcher checks both Git
pointers and the host worktree list. It shares only the common `.git`
directory alongside the checkout, at the same paths in the container.
**All agents can change shared hooks, refs, indexes and Git configuration.**
Host Git commands can later execute those hooks. Use a standalone clone
if you cannot grant that access or the mapping is unsupported.

On a disposable rootless Podman host with an empty login directory, run
`T3_TEST_IMAGE_ID="$image" uv run pytest tests/image_host.py` from the launcher
checkout to exercise two linked checkouts and reopen an edited Git worktree
under the T3 volume after recreation. Check actual T3 thread reopening and
uncommitted edits separately in the window.

## Shell attachment

The launcher uses the inspected container ID and the approved override with
`devcontainer exec` to apply the remote workspace, environment and shell probe.
It follows your host `SHELL` for Bash, Zsh and Fish when installed, falling back
to Bash. The `t3` function leaves the jail entry point on PATH. Arguments other
than `stop` go to the jailed command.

Each shell starts the merged `postAttachCommand` hooks in the background.
They have no terminal input, their output is discarded and they have five
minutes in total. Check these commands independently if setup is incomplete.
T3 startup waits up to a minute for the readiness message. If the port was
taken after launch, close the shells and relaunch with a different port.

If the launcher was killed with `SIGKILL`, its server may still own the old
port. Relaunch without `--port` and run `t3 stop` in the new shell.
If an orphan shell prevents last-shell shutdown, save your work, close all
shells and use `--recreate`. This removes manual container installs.
This stops the shared project server, so check with other shell users first.

The pinned jail masks `/run/user` with a private filesystem. Keep that path
out of workspace and jail write grants so agents cannot read pairing logs
or attachment scripts under `/run/user/t3-sandbox`.

Each shell can request a window by creating a marker in its private container
directory. The host ignores its contents. A window opened automatically ends
with the requesting terminal. Another shell can reopen it. Host `window` uses
the same project and port profile and stays in the foreground until closed.
Cleaning keeps the approval, saved port, browser profile and shared login.
Volume deletion requires the recorded container to still exist.

## What the window protects

The browser has its own network namespace. It can reach the local T3 Code
server through a relay. If the listening socket changes, the relay stops.
The window refuses downloads and external protocol handlers.

Each user click can pass at most one HTTP or HTTPS address to the desktop
browser. That browser has your usual network access and logins. If no
opener is available, copy the address and check it before opening it.

```{toctree}
:hidden:

migration
image
contributing
```

## Provision a project devcontainer

On Linux with uv and rootless Podman, call
`t3_sandbox.container.provision(project)` with a `pathlib.Path`. It returns the
container ID and remote workspace as `.id` and `.workspace`. The package brings
Node 24.19.0 and downloads the checksum-pinned devcontainer CLI 0.92.0 from npm
on first use. The override is temporary. Project configuration stays unchanged.

Use a root Debian or Ubuntu container with a single image or Dockerfile.
The default workspace mount includes only the selected project folder.
For a subdirectory of a Git repository, the parent repository's `.git`
is outside that mount. Feature builds have only been tested with simulated
Podman. Verify them on a disposable project before relying on them.

Discovery checks `.devcontainer/devcontainer.json` and `.devcontainer.json`.
Project paths containing `=`, named subdirectories, GPU requests, nested
mount targets and extra mount options are unsupported. Use simple binds or
named volumes with type, source and target. The override uses host networking,
tun, disabled SELinux labels, an unmasked `/proc`, the shared terminal login
and a per-project T3 volume.

Review host binds carefully, especially a workspace that includes sibling
projects. If the parent directory is mounted, keep the project in a subfolder
such as `~/code/project` to avoid mounting your whole home directory.
Symlinks in `.devcontainer` are unsupported.

Read `initializeCommand` and the scripts it runs before approving. Scripts
outside `.devcontainer` can change without a configuration change. Avoid
editing the project during startup. The final approval check runs just before
the CLI starts and cannot catch later edits.

Resolved arguments may contain secrets. The prompt hides complex commands and
shows simple command names, build paths and environment key names. Changes
during review require a fresh read. Host commands require terminal
approval on every launch. Dockerfile and Feature builds require approval when
creating or recreating a container. Reuse blocks builds.
The launcher records approvals under `~/.local/state/t3-sandbox/approvals`.
Unless there is a host command, it remembers explicit declines until the
resolved configuration, devcontainer files or Dockerfile change. Remove the
project's approval record to choose again. Declining a rebuild leaves any
matching approval for ordinary reuse intact.

Host initialization and builds can run before inspection. Only approve trusted
commands, build contexts and Features. The CLI passes through a Podman adapter
that creates and inspects the container before starting its entrypoint or
running create and start hooks. Provisioning skips `postAttachCommand`.
That hook belongs to shell attachment. Unexpected mounts, including extra
volumes declared by an image, fail inspection. Inspection cannot verify the
contents of named volumes. Both the container user and effective remote user must be root. A
nonempty project `remoteUser` overrides the last value in image metadata.

Provisioning installs claude-sandbox 5.4.0b4 and T3 Code 0.1.16 inside the
container, copying uv and uvx if missing. It fills missing global Git identity
from the host project. Changes to `remoteEnv` or generated files such as
`.devcontainer/.env` can trigger another approval without forcing a rebuild.

Use `provision(project, recreate=True)` for Dockerfile changes or any
resolved configuration change except `remoteEnv`, including editor settings. Also recreate after editing local Features or files copied
into the image. The reuse check does not track those inputs.

**Recreation removes the old container and manual installs before building**,
even if the replacement fails. The T3 volume survives. A failed reuse leaves
an already running container alone.

An existing Feature lockfile is frozen. If it no longer matches the requested
Features, review those changes and regenerate the lockfile using the project's
devcontainer CLI workflow before retrying. Provisioning never updates it.

Startup times out after 20 minutes by default. Installation has a separate
15-minute limit. Errors identify the stage and hide potentially sensitive
command output. Hangup and termination interrupt startup and trigger cleanup.
If an unrecognised container blocks startup, inspect the reported ID locally
with `podman container inspect ID`. Verify its project label and mounts before
removing it manually. Keep the inspection output private.
