# t3-sandbox

An unofficial beta for running [T3 Code](https://github.com/pingdotgg/t3code)
in a project's devcontainer or a dedicated image. It is independent of T3 Code's authors.

Use Linux (amd64 or arm64) with Git, uv, rootless Podman, user namespaces
and `/dev/net/tun`. Set your Git name and email. First use needs network
access to download the devcontainer CLI. Project devcontainers must run as
root on Debian or Ubuntu. For the window you also need a local display
and Chrome, Chromium or Edge. Set `T3_SANDBOX_BROWSER` to choose the executable.

**Use only trusted projects, images and agents.** Even in a standalone clone,
agents can edit `.git` hooks and configuration that host Git or an IDE may
later execute. All projects and agents share writable login and startup
state in `~/.config/terminal-config`. Changes can affect other sessions and
host tools that use it. See the threat model in `docs/threat-model.md`.

Install once from a trusted checkout. Keep the launcher and its Python
environment outside every writable bind, including the **parent** directory
mounted by many DLS projects. Then launch from the project directory.

```sh
uv tool install --link-mode=copy /trusted/t3-sandbox
t3-sandbox --version  # Check the installed launcher version
cd /path/to/project
t3-sandbox
```

After reviewing an update, repeat the install command with `--reinstall`.
This installs from the package metadata without enforcing the development lockfile.

Review the devcontainer, especially host commands, mounts and builds, before
approving. A missing, unsupported or declined configuration selects the
launcher image. Use `--image` to skip project configuration altogether.
This checkout has **no pinned image**. For fallback, pass a trusted local
image's full ID with `--local-image ID`. In a trusted Git checkout, image
mode requires `git config --local gc.pruneExpire never`. This retains objects
needed by hidden worktrees and can increase disk usage. Read “Launcher
image” in `docs/index.md` for garbage collection precautions and local builds.

You can also launch from a non-Git directory of trusted clones, such as
`~/code`. One image server covers the entire writable directory. Review the
batch Git setup prompt. Start `t3` from the parent so the jail can write to
all clones. **Python is shared.** `uv sync` can remove another clone's packages
and `uv venv` can write to a host `.venv`. See “Multiple repositories” in
`docs/index.md` for isolation with `UV_PROJECT_ENVIRONMENT` and discovery limits.

Once the image beta is published, try it in a project without a devcontainer.

```sh
ref=ghcr.io/diamondlightsource/t3-sandbox:image-0.1.0b1
podman pull "$ref" &&
  image=$(podman image inspect --format '{{.Id}}' "$ref") &&
  t3-sandbox --local-image "$image"
```

**The root shell and automatic lifecycle hooks are outside the jail.**
Anything you run there, including code an agent changed, has the container's
rights. The installed `claude`, `codex`, `pi` and `t3` commands run jailed.
In the shell, run `t3` to start T3 Code in the background. Pair in the confined window using the terminal code.
Keep the code and the container's `/run/user/t3-sandbox/t3.log` private.
Claude, Codex and Pi share the T3 jail and can access each other's settings
and logins. You may need to enable Pi in T3 Code's settings too.

Closing the window leaves T3 Code running. Run `t3` again to reopen it or
`t3 stop` to stop the shared server. A second launch opens another shell.
The last shell asks before stopping T3 Code on exit. Ctrl-C or Ctrl-D at
that prompt returns to the shell. Closing its terminal stops the server.
The container stays available for reuse.

Use these options with the same host command in the same project directory.

| Option or command | Effect |
| --- | --- |
| `--image` | Select image mode for a shell, `window` or `clean` |
| `--no-browser` | Skip display checks and automatic windows |
| `window` | Open the running project's confined window from the host |
| `--port 3773` | Set the project port. Otherwise reuse the saved port or choose a free one |
| `--recreate` | Replace the container, keeping threads and worktrees |
| `clean` | Remove the container, keeping threads and worktrees |
| `clean --threads` | Also delete the T3 volume, including uncommitted worktrees, after confirmation. After plain `clean`, launch again first |

Image and project containers have separate threads, worktrees and saved ports.
Image recreation requires `--image --recreate`. Use unique Git branches across
checkouts because image containers cannot see other worktree registrations.
Use `window --image` and `clean --image` after an image fallback. Without
`--image`, these commands always target project mode.

Close all project shells before recreating or cleaning. Both operations lose
manual installs. The window checks that the project container owns the port.
**Any genuine click**, even on an unrelated control, can let the page open
an address of its choice in your usual browser with your network access
and logins.

The window, its link handling and their tests are adapted from
[claude-sandbox](https://github.com/DiamondLightSource/claude-sandbox)
under Apache-2.0. You don't need that package on the host.

## Share T3 preferences

In the T3 window, check the appearance and theme you use. T3 Code 0.1.16
keeps window choices in the browser. Enter them once in that project's
**outer container shell**, for example for Dark and Ocean.

```sh
t3 preferences save dark ocean
```

Use `light`, `dark` or `system` and one of `t3-code` (stock), `t3-chat`,
`grove`, `ocean`, `ember`, `iris` or a published theme ID from `t3 theme show`.
Omit the theme to use the server's selection. If the server already has
both defaults, just run `t3 preferences save`.

The confined window blocks downloads. To use a theme exported elsewhere,
put the trusted file in the project as `forest.json`, run
`t3 theme set ./forest.json` in the outer shell, then `t3 preferences save dark`.
The filename supplies the ID. Up to 32 published palettes transfer (hex
or OKLCH colours). CSS themes are unsupported. Images, syntax highlighting
and collection metadata stay behind.

In another project or image shell, run `t3`. If its server is running,
run `t3 stop` first. Each changed default applies once per browser profile.
Later window changes stay local until the corresponding default changes.
Local edits take precedence until you save them. Once published, matching
server defaults, palettes and shortcuts follow later saves from any workspace.
Each save replaces the shared selection. Omitted defaults with no server
selection are dropped from the snapshot.

Only an explicit save replaces `~/.config/terminal-config/.t3/preferences.json`
(`/user-terminal-config/.t3/preferences.json` inside the container).
Other agents can change it. Invalid or busy preferences produce a warning
and T3 still starts. Move the file aside to stop updates. Private copies remain.

Sharing includes simple shortcuts for toggling the sidebar, terminal, panels
and diff, and choosing themes. Use F1–F12 or lowercase `mod`, `ctrl`, `alt`,
`shift` or `meta` modifiers plus a letter or digit, e.g. `mod+alt+q`.
Only unconditional, `terminalFocus`, `!terminalFocus` and `false` rules
transfer. Conflicts with local or stock shortcuts are skipped with a warning.

Browser-only palettes, separate light/dark themes, fonts, contrast, chat
width, diff colours, custom commands, logins and workspace state stay local.
