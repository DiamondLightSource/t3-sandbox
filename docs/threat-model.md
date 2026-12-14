# Threat model

Use one host account per group of mutually trusted projects and agents.
The jail limits direct agent access. A writable checkout can still carry
code back to the host. Use a disposable VM with separate credentials for
untrusted inputs.

## Before launch

- Keep the host launcher, Python environment, tools and caches out of
  writable mounts. The launcher checks its package, virtual environment,
  interpreter directory and standard library after importing code. It cannot
  protect every tool or command wrapper on the host. For development,
  run a trusted copy against a disposable project elsewhere. To work on
  the launcher itself, use a separate installed copy outside the entire
  DLS parent mount. Never run an agent-edited environment on the host.
- Inspect the project, Git metadata, devcontainer, scripts and mounts
  before invoking the launcher. Discovery reads project configuration
  before approval. After approval, `initializeCommand` runs as you on the
  host. Builds can read the context and run Dockerfile and Feature code,
  including transitive dependencies, before container inspection.
- The approval fingerprint covers the resolved override, configuration,
  `.devcontainer` files, adjacent Feature lockfile and referenced Dockerfile.
  Other scripts, build inputs and remote content can change unnoticed.
  Hooks from the project, image or Features can run automatically as
  container root on creation, startup or attachment, including on reuse.
  Review changes before reopening. Avoid concurrent edits during launch.
- The launcher pulls its image by version tag, without checking a digest.
  Anyone who can write to the GitHub package could replace that tag before
  your first pull. An image already in local storage is not pulled again.
- Keep secrets out of build arguments and environment settings. Substitution
  can put host values into temporary override files, container metadata,
  logs or image layers. Prompt redaction cannot keep them from project code.

## What runs outside the jail

Rootless Podman maps container root to your host account. The pre-start
gate checks the container ID, mounts, users, privileges and environment
before allowing startup. It cannot inspect volume contents, establish image
integrity or constrain code already running. Project environment settings
and image metadata cannot set `IS_SANDBOX` or `IS_SANDBOX_AGENT`.
The launcher reserves `CLAUDE_SANDBOX_*` controls. In image mode it
allows the CLI to repeat the exact approved Git write grant in metadata.
Shell startup files and hooks can still change the environment or replace tools.

The root shell, entrypoint and hooks have writable mounts and host networking,
including access to host loopback services and the tunnel device.
Disabled SELinux labels remove container label separation. Unmasking
`/proc` exposes kernel interfaces normally hidden by Podman.

Review `/etc/claude-sandbox.conf` inside the container. Image authors and
hooks can set write grants, environment forwarding and network policy there.
The environment checks do not validate that file.

The installed agent commands enter the jail. **Review any existing
`/etc/t3code/policy.json` privately.** Installation can retain an old policy.
The readiness check only verifies that the file is readable.

The confined window reaches the project server through a relay. Any genuine
click can let the page choose an address for your normal browser, including
internal services accessible with your logins. Use `--no-browser` to skip
automatic windows.

## What survives

- Treat writable files as agent output, including hidden files. Even in a
  standalone clone, Git hooks and configuration can execute on the host
  through Git or an IDE. Linked worktrees can affect the main checkout too.
  Review changes independently before opening the checkout or running tools.
- All agents and projects share writable `~/.config/terminal-config` logins
  and settings. Changes can reach host tools using the same files. Shared
  caches, volumes and parent binds also connect projects. Keep credentials
  narrowly scoped and revoke them after suspected exposure.
- Other agents can edit `~/.config/terminal-config/.t3/preferences.json`.
  Before starting T3, an isolated Python helper running as container root
  outside the jail validates this untrusted file and copies allowed defaults
  into the private T3 volume. Agents can still change the look and shortcuts.
  Only `t3 preferences save` writes back through the helper.
- A normal server stop removes the private pairing log. Crashes can leave
  it behind. Closing the window leaves the server running. `clean` removes
  the container but keeps threads, worktrees, caches, approvals, saved ports,
  browser profiles and shared logins. Back up work before `clean --threads`.
  Neither operation undoes host edits, Git settings or external actions.

This review covers launcher source and simulated startup paths. It does not
audit upstream tools, the kernel, browser or agent jail. Verify real Podman
builds, Feature resolution and the desktop workflow on a disposable host.
