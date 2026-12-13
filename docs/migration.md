# Migrate a T3 project from claude-sandbox

Migration is optional. The window alone cannot import threads. This revision
can plan a devcontainer but cannot launch it yet. **Wait for a verified target
plan and a way to test it on the host before copying.** Start fresh if you
don't need the old state. Keep the old launcher and volume for recovery.

## Identify both ends

Use the original host account and engine. Record the exact host checkout,
container project folder, T3 version and actual server port from the old
launch (both launchers default to 3773 and accept `--port`). Set `old_container`
to the old container name and check the mounts privately.

```sh
podman inspect --format '{{range .Mounts}}{{println .Type .Name .Source .Destination}}{{end}}' "$old_container"
```

Match the workspace bind and the named volume at `/root/.t3` against these
mappings. If the container is gone or you cannot verify the mapping,
keep the volume and stop.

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
  of the resolved host path bytes. The default bind is at
  `/workspaces/<basename>`. Check the approved `workspaceMount` and
  `workspaceFolder`, including any project subfolder. Don't infer an image
  mode volume from this rule.

Threads, settings and T3 worktree files live in the volume. Browser pairing
uses a separate profile keyed by resolved project and port. Under
`$XDG_STATE_HOME` (default `~/.local/state`), the old windows use
`claude-sandbox` and the new one uses `t3-sandbox`. Use the new server's
actual port
and pair again if prompted. Never copy profiles, shared terminal logins or
the host's `~/.t3`. Keep pairing codes, inspection output and backups private.

## Check paths before copying

In the old environment record `git worktree list --porcelain` and, in each
linked worktree, `git rev-parse --absolute-git-dir --git-common-dir` and
`git status --short`. Save staged and unstaged changes and untracked files
separately. A linked worktree's `.git` file points to administrative data in the
repository's common Git directory. The registration includes the linked
index and a pointer back to the worktree. Copying the volume alone
cannot recreate it.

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
3. From the verified host project directory, set `source_volume` to the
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
  src=$(podman volume inspect --format '{{.Mountpoint}}' "$source_volume")
  test -n "$src"
  backup=$(mktemp -d "$backup_dir/t3.XXXXXXXX")
  printf 'Private backup in %s\n' "$backup"
  podman unshare tar -C "$src" --numeric-owner -cf - . > "$backup/state.tar"
  podman unshare tar -C "$src" --numeric-owner -df - < "$backup/state.tar"

  # No --ignore: creation must fail if the name is taken.
  podman volume create "$target"
  dst=$(podman volume inspect --format '{{.Mountpoint}}' "$target")
  test -n "$dst"
  test "$dst" != "$src"
  first=$(podman unshare find "$dst" -mindepth 1 -print -quit)
  test -z "$first"
  podman unshare tar -C "$dst" --numeric-owner --same-owner -xpkf - < "$backup/state.tar"
  podman unshare tar -C "$dst" --numeric-owner -df - < "$backup/state.tar"
)
```

On any error leave both volumes alone, including a partial target. Check
ownership and modes again before startup. The archive may contain credentials.
Keep it private and never extract an untrusted archive.

## Verify or roll back

First rehearse on a disposable project with a known thread, a linked worktree,
an uncommitted edit and an untracked file. Verify the target container's actual
mounts and server identity before pairing. Open the thread, compare the files
and repeat the Git checks above. Recreate only the target container with the
same volume and repeat. Thread compatibility and reopening after recreation
require this host test.

If anything fails, stop the new writers, save any new edits separately and
return to the old launcher, original paths and untouched source volume.
Check the shared repository against its backup before resuming. Recover any
damaged registrations from that backup with writers stopped. Never run both
copies together or copy upgraded state back over the original.
