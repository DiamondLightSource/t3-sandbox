```{include} ../README.md
```

Read the [threat model](threat-model.md) before approving a project.

## Launcher image

A released launcher uses `ghcr.io/diamondlightsource/t3-sandbox` at the tag
matching its own version. It pulls the image once and runs it by local ID.
It accepts no project-supplied image settings for this mode.

A launcher installed between releases has no published image. Build one from
a trusted launcher checkout and pass its local ID on each launch. The examples
below omit this option.

```sh
podman build --ignorefile Dockerfile.dockerignore --target runtime -t localhost/t3-sandbox:test .
image=$(podman image inspect --format '{{.Id}}' localhost/t3-sandbox:test)
t3-sandbox --local-image "$image"
```

Add `--image` to skip discovery. Answering no or a missing configuration
selects the image. An unsupported project option stops the launch with the
reason and a suggestion to use `--image`. Invalid environment
settings, engine endpoints and reserved jail variables (`CLAUDE_SANDBOX_*`,
`IS_SANDBOX`, `IS_SANDBOX_AGENT`) stop discovery. The same applies to
`runArgs` mentioning a reserved variable or `--env-file`. Discovery cannot
check policies inside Dockerfiles, Compose services or images it skips.
Image mode ignores project restrictions, including `CLAUDE_SANDBOX_NO_FORGE`.

To keep the jail from mounting the usual GitHub and GitLab credential
directories, put `no-forge` on its own line in the trusted container
image's `/etc/claude-sandbox.conf`. Verify the setting in the image before
removing the project variable. Check other shared login files separately.
Do not switch to an image without equivalent restrictions.

### What image mode sets up

The container mounts the folder read-write at its own path, which is also
the workdir. Choose a folder outside system directories. It also gets the
shared login at `/user-terminal-config`, and two named volumes of the
folder's own: `/root/.t3` for T3's threads, settings and worktrees, and
`/cache` for uv's cache and the venv. `VIRTUAL_ENV` and
`UV_PROJECT_ENVIRONMENT` are `/cache/venv-for<path>`. Startup creates that
venv with `uv venv` when it has no `python`, best effort, and links
`/opt/venv` to it. Startup always builds this venv with the bundled Python
3.14 and ignores project settings, including `requires-python` and
`.python-version`. Beyond that, manage Git and Python yourself. `uv sync` and
`uv run` then follow the project, and replace the venv if it needs another
Python. Interpreters live in
`/opt/uv-python`, which is read-only in the jail, so run `uv python install`,
or a `uv sync` that needs an interpreter not yet installed, from the
container's root shell. Those interpreters are lost on `--recreate`, and a
venv built on one is then recreated empty at the next start. Set your host
Git name and email before launching.

A parent folder of clones, such as `~/code`, is an ordinary folder. Start `t3`
from it so the jail can write to every clone. All clones then share one
venv, so set `UV_PROJECT_ENVIRONMENT` per project if that matters.
**Trust everything under the folder**: every agent can edit all of it,
including Git hooks and configuration.

Git in the container needs the repository's `.git` inside the mount. A linked
worktree launched on its own points outside it, so Git fails there. Launch
from a parent folder that also holds the main clone, or use a standalone
clone.

`--workspaces` mounts the folder at `/workspaces` instead, and makes that the
workdir. It implies `--image`. DLS devcontainers mount `~/work` at
`/workspaces`, so launching from `~/work` with `--workspaces` gives worktree
paths that also resolve in those devcontainers. The container's settings
include the mount point, so switching to or from `--workspaces` stops with a
message. Launch as before to keep the container, or move it with
`--image --recreate`, adding `--workspaces` if you want it. Earlier threads
and T3 worktrees still point at the old path after a move. `window` and
`clean` find the same container with either option.

Startup waits up to five minutes for a marker matching the current PID
namespace and Tini start time. Use `--image --recreate` to replace an image
container, including after updating the launcher. Automatic fallback stops on
`--recreate`. Only `clean --image --threads` deletes the T3 volume. The cache
volume is kept.

### T3 worktrees and Git

Worktrees that T3 Code makes are in `~/.t3`, on its volume, so Git on the
host cannot see their files and lists them as prunable. Do not run
`git worktree prune` there while you want them. `git gc` also drops the entry
of a worktree left unused for three months; in the project,
`git config gc.worktreePruneExpire never` stops that. Commits are safe in the
project's own `.git`. Uncommitted work in a T3 worktree is lost with
`clean --threads`.

The reverse holds too. Inside the container, host worktrees at paths it
cannot see look prunable. With `--workspaces` that is every worktree
registered at a host path. `git worktree prune` in the container drops their
registrations, and so can `git gc` there. `gc.worktreePruneExpire never`
stops `git gc`, but not an explicit prune.

### Upgrading from 0.1.0b4 and earlier

Image containers from those versions kept the Git state of T3 worktrees in
private `t3-sandbox-git-*` volumes, which this version no longer mounts.
Commit or push work in those worktrees first, then recreate each container with
`--image --recreate`. Afterwards you can remove
`.git/worktrees/.t3-sandbox/locked` and, if you set it only for t3-sandbox,
`git config --unset gc.pruneExpire` in each checkout. Remove the old volumes
by hand:

```sh
podman volume ls -q --filter name=t3-sandbox-git- | xargs -r podman volume rm
```

On a disposable rootless Podman host run
`T3_TEST_IMAGE_ID="$image" uv run --locked pytest tests/image_host.py` from
the launcher checkout. The amd64 image job runs this after the smoke test.

## Shell attachment

The launcher uses the inspected container ID and the approved override with
`devcontainer exec` to apply the remote workspace, environment and shell probe.
It follows your host `SHELL` for Bash, Zsh and Fish when installed, falling back
to Bash. The `t3` function leaves the jail entry point on PATH. Arguments other
than `stop` go to the jailed command.

Each shell starts the merged `postAttachCommand` hooks in the background.
They have no terminal input, their output is discarded and they have five
minutes in total. Check these commands independently if setup is incomplete.
T3 startup waits up to a minute for the readiness message. Stopping a
timed-out server also deletes its private log, including diagnostics and
any pairing code. If the port was taken after launch, close the shells and
relaunch with a different port.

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

Any trusted click can pass at most one page-selected HTTP or HTTPS address
to the desktop browser, even if the control looks unrelated to navigation.
That browser has your usual network access and logins. If no
opener is available, copy the address and check it before opening it.

```{toctree}
:hidden:

threat-model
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
named volumes with type, source and target, optionally marked `readonly`
or `ro` in the string form. The launcher checks that those stay read-only.
On older kernels such as RHEL 8 a read-only bind isn't recursive, so
submounts under it can stay writable.
The override uses host networking, tun, disabled SELinux labels, an unmasked `/proc`, the shared terminal login
and a per-project T3 volume.

Review host binds carefully, especially a workspace that includes sibling
projects. If the parent directory is mounted, keep the project in a subfolder
such as `~/code/project` to avoid mounting your whole home directory.
Symlinks in `.devcontainer` are unsupported.
On each launch, the launcher copies a project's
`.devcontainer/claude-sandbox.conf` to the container's `/etc/claude-sandbox.conf`.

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
resolved configuration, devcontainer files, Feature lockfile or Dockerfile
change. Remove the project's approval record to choose again. Declining a
rebuild leaves any matching approval for ordinary reuse intact.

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

The launcher fingerprints and freezes an existing Feature lockfile beside
the configuration, either `.devcontainer/devcontainer-lock.json` or
`.devcontainer-lock.json`. Adding, editing or removing it invalidates approval.
Without a lockfile, Feature resolution can change between builds. Review
transitive Features too. Regenerate stale locks with the project's devcontainer
CLI workflow and recreate to apply changes. Provisioning never writes the lock.

Startup times out after 20 minutes by default. Installation has a separate
15-minute limit. The devcontainer CLI's progress, including image builds and
lifecycle hooks, and the installer's output appear on stderr as they run.
Resolved values may contain secrets, so the launcher cuts the CLI's own log
as a best effort: commands it runs keep only their program and subcommand,
the rest of a failed command's message is dropped, `ENV` build steps, Podman
Dockerfile errors and the image metadata label lose their values, and Feature
option values are hidden. This cannot catch every form. As the
[threat model](threat-model.md) advises, keep secrets out of build arguments
and environment settings. Anything printed by project hooks, Dockerfile
commands or Feature scripts themselves is shown as is. Errors identify the
stage and end with a hint.
Hangup and termination interrupt startup and trigger cleanup.

(container-ownership)=
## Container ownership after an upgrade

Use one launcher version per project. Older releases can miss newer
containers and start a second one on the same T3 volume. Close prototype
sessions too. The current launcher leaves prototype containers alone.

An **unrecognised container** has no matching host record. An older packaged
container can also block startup by holding the T3 volume, even when stopped.
`clean` and `window` reject the old label with an identity error. Use
`--image` for image-mode actions.

Find the container with the reported ID or `podman ps -a --filter volume=NAME`.
Check `podman container inspect ID` privately. Verify the project bind and
the [mode-specific volume](migration.md) at `/root/.t3`. If ownership is
uncertain, leave it in place. For a confirmed packaged container you want
to replace, close its sessions, save manual installs, run `podman stop ID`
if running, then `podman rm ID` and relaunch. Keep the volume.
