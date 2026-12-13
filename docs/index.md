```{include} ../README.md
```

## What the window protects

The browser has its own network namespace. It can reach the local T3 Code
server through a relay. If the listening socket changes, the relay stops.
The window refuses downloads and external protocol handlers.

Each user click can pass at most one HTTP or HTTPS address to the desktop
browser. That browser has your usual network access and logins. If no
opener is available, copy the address and check it before opening it.

```{toctree}
:hidden:

contributing
```

## Devcontainer checks under development

The Python launcher modules can read a project with the devcontainer CLI,
prepare an override in memory and ask for approval. They leave project files
alone. Only root containers with a single image or Dockerfile are supported.
Discovery checks `.devcontainer/devcontainer.json` and `.devcontainer.json`.
Named subdirectories, GPU requests, nested mount targets and extra mount
options are unsupported. Use simple binds or named volumes with type, source
and target. The override uses host networking, tun, disabled SELinux labels, an unmasked
`/proc`, the shared terminal login and a per-project T3 volume.

Review host binds carefully, especially a workspace that includes sibling
projects. Read `initializeCommand` in the project before approving. Its resolved
arguments may contain secrets. The prompt summarises command structure,
build paths and environment key names. Changes to the source during review
require a fresh read. Host commands always require a terminal prompt. Other
explicit answers are remembered under `~/.local/state/t3-sandbox/approvals`
until the resolved configuration, devcontainer files or Dockerfile change.
Remove the project's record to choose again.

These checks do not launch a container. The lifecycle must keep project code
and entrypoints stopped until it has checked the created container with
`check_inspection` against the approved plan. Inspection cannot undo a host
command or build, or verify what a named volume contains. Both the container
user and the effective remote user must be root. An explicit project
`remoteUser` overrides the last value in image metadata.
