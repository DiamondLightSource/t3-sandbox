```{include} ../README.md
```

Read the [threat model](threat-model.md) before approving a project.

## Launcher image

A released launcher uses `ghcr.io/diamondlightsource/t3-sandbox` at the tag
matching its own version. It pulls the image once and runs it by local ID.
It accepts no project-supplied image settings for this mode. Read the
[Git precautions](#git-in-image-mode) before opting in.

```sh
cd /path/to/trusted/standalone/clone
git config --local gc.pruneExpire never
t3-sandbox
```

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

Approval requires a terminal. A configuration read error or timeout stops the launch, as do
build, inspection and startup failures. Use `--image` to skip discovery.
The launcher generates a private configuration outside the checkout. Both
the workspace and workdir use the canonical host path. Choose a folder
outside system directories. The image entrypoint prepares logins and Python.
Startup waits up to five minutes for a marker matching the current PID
namespace and Tini start time.
Set your host Git name and email before launching.

Each image checkout keeps T3, Python cache and Git worktree registrations
in separate volumes. Use `uv sync` and `uv run python` in the shell. Recreation
keeps the volumes but Python changes can replace the virtual environment.
Specify `--image --recreate` to replace an image container, including after
updating the launcher. Automatic fallback stops on `--recreate`. Only
`clean --image --threads` deletes T3 and its registrations. It retains the
Python cache.

### Multiple repositories

Run `t3-sandbox` in a non-Git parent such as `~/code`
with no devcontainer of its own. **Start `t3` from that parent before changing
directories** so the jail's writable root covers all the clones.
The parent gets one T3 server, profile and thread volume. Child devcontainers
are ignored. **Trust everything under the
parent.** Every agent can edit all siblings, including Git hooks, configuration
and indexes. A separate launch inside a clone has its own T3 state.

Only immediate ordinary clones with a real `.git` directory are supported.
Launch linked checkouts separately. Child Git files block a parent launch.
The launcher skips symlinks, folders your user cannot search (such as
`pgdata`) and deeper repositories. **Never create T3 worktrees in
undiscovered repositories.** Host Git pruning can delete
their registrations and staged indexes.

Each discovered clone gets a private worktree registry. On creation or
recreation, one prompt lists the clones and asks to share the whole parent,
create missing locks and add missing local `gc.pruneExpire never` settings.
Conflicting values block launch. Review the precautions below. Setup can
partially succeed and cleanup leaves those host changes in place.

**All clones share `/cache/venv`.** `uv sync` can remove other projects'
packages. For isolation, choose a different absolute path per project,
for example `export UV_PROJECT_ENVIRONMENT=/cache/venv-myproject` before
`uv sync` and `uv run`. Change it when switching projects. Plain `uv venv`
can write to the host checkout's `.venv`.

Close the shells and run `clean --image` before adding clones. Launch again
to discover them, or use `--image --recreate` after
changes. Never use worktrees in a new clone before recreation. Registry
names depend on clone paths. Back up private work before moving,
removing or replacing a clone and avoid reusing its path.
`clean --image --threads` also removes registries of former children.

### Git in image mode

Project devcontainers still take precedence, including in linked checkouts.
Their workspace mappings and Git behaviour are unchanged.

Before using image mode in a trusted Git checkout, opt in to retaining
unreachable objects for the entire repository. The launcher checks this
setting and never writes it for a standalone launch. Non-Git folders
without child clones need no Git configuration.

```sh
git config --local gc.pruneExpire never
```

The host and containers share Git objects but cannot see each other's
private indexes or detached commits. Even automatic garbage collection
could discard those objects. Retaining them uses more disk space. Keep
the setting in effect across all worktrees, including while containers are
stopped. **Do not run manual garbage collection, prune objects, override
the expiry or undo the setting until all private work is backed up.**
Commit important changes to uniquely named branches and back them up.
Git cannot warn about a branch in use in a hidden checkout.

In image mode the launcher hides host siblings under a private `.git/worktrees` volume
so that `git worktree prune` on either side cannot remove unseen registrations.
In a main checkout, approve creation of `.git/worktrees/.t3-sandbox/locked`
once. This keeps host prune from removing an empty mount point. The marker
has no HEAD or gitdir. Leave it in place while using the container.

For a linked checkout, the launcher verifies absolute Git pointers in both
directions and checks the host worktree list. Each launch asks before sharing
the common `.git` directory and binding back just this checkout's registration.
**Agents can change shared hooks, refs, Git configuration and the main index.**
A standalone clone limits the impact to its own Git metadata. In either
case host Git and IDEs can execute commands configured by agents.

Do not move or replace checkouts or Git metadata while containers use
them. If you initialise Git in a running non-Git folder, set the retention
policy and recreate the container before using worktrees.

On a disposable rootless Podman host run
`T3_TEST_IMAGE_ID="$image" uv run --locked pytest tests/image_host.py` from
the launcher checkout. The amd64 image job runs this after the smoke test.
It checks pruning, garbage collection, staged edits across recreation and
confirmed deletion of the T3 and registration volumes.
Check actual T3 thread reopening separately in the window.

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
15-minute limit. Errors identify the stage and hide potentially sensitive
command output. Hangup and termination interrupt startup and trigger cleanup.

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
