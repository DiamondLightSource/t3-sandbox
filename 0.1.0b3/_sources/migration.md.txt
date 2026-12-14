# Migrate a T3 project from claude-sandbox

**Wait until you have a working launcher and can verify its target volume
and workspace paths before startup.** If your version cannot show the plan,
stop here. This procedure has only been tested with simulated volumes.
Real Podman ownership and T3 thread recovery still need a host rehearsal.

Migration is optional. Start fresh if you don't need the old state. Otherwise,
keep the old launcher and volume for recovery and rehearse the whole procedure
on a disposable project on your host first. **Do not launch the target before
copying.** Startup can create the volume and block migration.

## Identify both ends

Use the original host account and engine. Record the exact host checkout,
container project folder, T3 version and actual server port from the old
launch (both launchers default to 3773 and accept `--port`). Find the old container
with `podman ps -a --filter volume=NAME` using the old volume name.
Set `old_container` to its ID and check the mounts privately.

```sh
podman inspect --format '{{range .Mounts}}{{println .Type .Name .Source .Destination}}{{end}}' "$old_container"
```

Match the workspace bind and the named volume at `/root/.t3` against these
mappings. If the container is gone or you cannot verify the mapping,
keep the volume and stop. This includes volumes left after
`claude-sandbox clean`.

- **claude-sandbox t3 beta** uses `claude-sandbox-<slug>-<cksum>-t3`.
  Check volume label `io.diamondlightsource.claude-sandbox.t3-project`
  with `podman volume inspect`. The project is mounted at the same path
  inside, which can retain a symlink spelling from the original `$PWD`.
- **Prototype** uses `t3-sandbox-<slug>-<first 12 hex digits of SHA-256>`
  from the resolved host path (lowercase sanitised basename up to 30
  characters). Check **container** label
  `io.diamondlightsource.t3-sandbox.project` with `podman inspect` and the
  folder reported by the devcontainer. The prototype's approval directory
  does not contain the threads.
- **Current project devcontainer plan** uses `t3-sandbox-<full SHA-256>`
  of the resolved host path bytes. New containers use the label
  `io.diamondlightsource.t3-sandbox.launcher-project`. The default bind is at
  `/workspaces/<basename>`. Check the approved `workspaceMount` and
  `workspaceFolder`, including any project subfolder.
- **Launcher image** uses `t3-sandbox-image-<full SHA-256>` with the same
  hash and launcher label. The project bind uses the resolved host path.

Earlier packaged versions used the prototype label with the full-hash
volumes. Never mix launcher versions for a project. See
[container ownership after an upgrade](container-ownership)
before replacing an older packaged container.

Threads, settings and T3 worktree files live in the volume. Browser pairing
uses a separate profile keyed by resolved project and port. Under
`$XDG_STATE_HOME` (default `~/.local/state`), the old windows use
`claude-sandbox` and the new one uses `t3-sandbox`. Use the new server's
actual port and pair again if prompted. Never copy profiles, shared logins or
the host's `~/.t3`. Keep pairing codes, inspection output and backups private.

## Check paths before copying

In the old environment record `git worktree list --porcelain` and, in each
linked worktree, `git rev-parse --absolute-git-dir --git-common-dir` and
`git status --short`. Save staged and unstaged changes and untracked files
separately. A linked worktree's `.git` file points into the repository's
common Git directory, which holds the worktree's index and a pointer back
to its files. Copying the volume alone cannot recreate this registration.

The beta's host path usually differs from the new `/workspaces/<basename>`
default. To keep linked worktrees usable, review and approve a
`workspaceMount` that binds the same checkout at its exact old container
path and set `workspaceFolder` to the old project folder. The prototype's
devcontainer may already match. Verify both paths in the resolved plan.

Stop if the target cannot see the same checkout, registrations and absolute
paths, including any external common directory for a linked project. Don't
mount a whole parent to compensate. Recover changes in the old environment
and apply them in a fresh checkout instead. Avoid pruning or Git garbage
collection while the host cannot see the worktrees.

## Copy once, offline

Use only trusted local volumes on the same rootless Podman store, with
identical user mappings and GNU tar. Check the source driver, mountpoint and
numeric ownership with `podman volume inspect` and
`podman unshare stat -c '%u:%g %a' MOUNTPOINT`. Stop on unexpected ownership,
custom mounts or uncertain identity. Never fix this with recursive chown.

1. Shut down both servers, agents, containers and all other writers to
   the volumes and repository. Closing the window is insufficient. Check
   `podman ps --filter volume=NAME` for each volume and prevent restarts.
2. Back up the checkout and common Git directory privately, including
   registrations and local files. Reserve space for two volume copies.
3. In Bash, from the verified host project directory, set `source_volume` to the
   confirmed old name, `planned_volume` to the independently approved target
   name and `backup_dir` to an absolute private directory outside all project
   mounts. Run this subshell only if you want the copy. A pre-existing target,
   even an empty one, must stop the procedure.

```bash
(
  set -eu
  umask 077
  : "${source_volume:?}" "${planned_volume:?}" "${backup_dir:?}"
  key=$(python3 -I -c 'import hashlib, os; print(hashlib.sha256(os.getcwdb()).hexdigest())')
  target="t3-sandbox-$key"
  test "$target" = "$planned_volume"
  test "$source_volume" != "$target"
  mount='{{range .Mounts}}{{if eq .Destination "/root/.t3"}}{{.Name}}{{end}}{{end}}'
  old=$(podman container inspect --format "$mount" "${old_container:?}")
  test "$old" = "$source_volume"
  running=$(podman ps -q --filter "volume=$source_volume")
  test -z "$running"
  src=$(podman volume inspect --format '{{.Mountpoint}}' "$source_volume")
  test -n "$src"
  backup=$(mktemp -d "$backup_dir/t3.XXXXXXXX")
  printf 'Private backup in %s\n' "$backup"
  podman unshare tar -C "$src" --numeric-owner -cf - . > "$backup/state.tar"
  podman unshare tar -C "$src" --numeric-owner -df - < "$backup/state.tar"

  podman volume create "$target"
  dst=$(podman volume inspect --format '{{.Mountpoint}}' "$target")
  test -n "$dst"
  test "$dst" != "$src"
  first=$(podman unshare find "$dst" -mindepth 1 -print -quit)
  test -z "$first"
  mode=$(podman unshare stat -c %a "$src")
  podman unshare chmod "$mode" "$dst"
  podman unshare tar -C "$dst" --numeric-owner --same-owner -xpkf - < "$backup/state.tar"
  podman unshare tar -C "$dst" --numeric-owner -df - < "$backup/state.tar"
  echo "Copy verified"
)
```

Check ownership and modes again before startup. The archive may contain
credentials. Keep it private and never extract an untrusted archive.

**Do not launch the target unless the block finishes with `Copy verified`.** To retry, first confirm that
this attempt successfully created the failed volume. Match its name,
creation time and mountpoint with `podman volume inspect`. Verify that no
process uses it and `podman ps -a --filter volume=NAME` lists no containers.
Only then remove that newly created copy with `podman volume rm NAME`
without force and restart the procedure. Never remove the source or a
pre-existing volume. If uncertain, leave both alone.

## Verify or roll back

Use a known thread, a linked worktree, an uncommitted edit and an untracked
file for the rehearsal. Verify the target container's actual mounts and
server identity before pairing. Open the thread, compare the files
and repeat the Git checks above. Recreate only the target container with the
same volume and repeat. Thread compatibility and reopening after recreation
require this host test.

To roll back, stop all writers. Save target commits in a separate repository
and back up new edits, including staged and untracked files. Both environments
share Git metadata. Restore each affected worktree's branch tip, HEAD,
index and registration from the pre-copy backup before resuming with the
old files. Verify the original paths and Git status in the old environment.
Never run both copies together or write upgraded state back to the source.
