"""Explicit rootless Podman check on a disposable host with a local #7 build."""

import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from t3_sandbox import cli, container, engine
from t3_sandbox.config import project_key


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


def jailed(cid: str, script: str) -> None:
    # As in the image smoke test, replace the battery only in this disposable
    # container to exercise the real jail with deterministic Git operations.
    engine.podman(
        "exec",
        cid,
        "sh",
        "-ec",
        f"""
test "$(cat /proc/1/comm)" = tini
cat > /usr/libexec/claude-sandbox/verify-sandbox-battery.sh <<'PROBE'
set -eu
test "$IS_SANDBOX_AGENT" = t3
{script}
PROBE
claude-sandbox verify --agent t3
""",
        timeout=120,
        action="Testing Git inside the T3 jail",
    )


def test_linked_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep Podman's image store, but give the launcher disposable logins/state.
    monkeypatch.setattr(Path, "home", Mock(return_value=tmp_path / "home"))
    pin = os.environ["T3_TEST_IMAGE_ID"]
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", str(main)], check=True)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(main), *args], text=True
        ).strip()

    git("config", "--local", "gc.pruneExpire", "never")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "-qm", "initial", "--allow-empty")
    monkeypatch.setattr(sys, "stdin", Terminal("yes\n" * 4))
    monkeypatch.setattr(sys, "stdout", Terminal())
    running: dict[Path, str] = {}

    def start(path: Path, recreate: bool = False) -> str:
        instance = container.provision(
            path, image=True, local_image=pin, recreate=recreate
        )
        running[path] = instance.id
        assert instance.workspace == str(path)
        return instance.id

    tree = "/root/.t3/worktrees/test/reopen"
    first = tmp_path / "one"
    second = tmp_path / "two"
    future = tmp_path / "future"

    def create(path: Path) -> None:
        (path / ".devcontainer.json").write_text(
            '{"initializeCommand":"touch ran","postCreateCommand":"touch ran"}'
        )
        jailed(
            start(path),
            f"""
git worktree prune
echo {path.name} > staged
git add staged
git worktree add --detach {tree} HEAD
cd {tree}
git commit --allow-empty -qm private-{path.name}
echo private-{path.name} > pending
git add pending
for oid in $(git rev-parse HEAD :pending); do
    objects=$(git rev-parse --git-common-dir)/objects
    object=$objects/$(echo "$oid" | cut -c1-2)/$(echo "$oid" | cut -c3-)
    test -f "$object"
    touch -d '60 days ago' "$object"
done
echo edited >> pending
echo {path.name} > /root/.t3/thread-check
""",
        )
        assert not (path / "ran").exists()

    def check(path: Path) -> None:
        jailed(
            running[path],
            f"""
git worktree prune
test "$(git show :staged)" = {path.name}
test "$(cat /root/.t3/thread-check)" = {path.name}
cd {tree}
test "$(git log -1 --format=%s)" = private-{path.name}
test "$(git show :pending)" = private-{path.name}
test "$(tail -1 pending)" = edited
test "$(git status --porcelain)" = 'AM pending'
test "$(cat "$(git rev-parse --absolute-git-dir)/gitdir")" = "$PWD/.git"
""",
        )

    try:
        create(main)
        git("worktree", "prune")
        git("gc")
        for path in (first, second):
            git("worktree", "add", "-q", str(path))
            create(path)
        # A new host checkout must be safe even while all three containers run.
        git("worktree", "add", "-q", str(future))
        (future / "staged").write_text("future")
        git("-C", str(future), "add", "staged")
        staged = git("-C", str(future), "rev-parse", ":staged")
        os.utime(main / ".git/objects" / staged[:2] / staged[2:], (1, 1))
        jailed(
            running[main], 'test "$(git config --get gc.pruneExpire)" = never && git gc'
        )
        for path in running:
            check(path)
        git("worktree", "prune")
        assert "/root/.t3/" not in git("worktree", "list", "--porcelain")
        for path in (first, main):
            start(path, recreate=True)
        for path in running:
            check(path)
        for path in (main, first, second, future):
            assert git("-C", str(path), "show", ":staged") == path.name
            assert git("-C", str(path), "rev-parse", "HEAD") == git("rev-parse", "HEAD")
    finally:
        for path in running:
            key = project_key(path, True)
            record = (
                Path.home() / ".local/state/t3-sandbox/approvals" / f"{key}.container"
            )
            monkeypatch.setattr(sys, "stdin", Terminal("delete"))
            assert cli.clean(path, record, threads=True, image=True) == 0
            for name in (f"t3-sandbox-{key}", f"t3-sandbox-git-{key}"):
                assert engine.podman("volume", "exists", name, optional=True) is None
            engine.podman("volume", "rm", f"t3-sandbox-cache-{key}")


def test_parent_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", Mock(return_value=tmp_path / "home"))
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    parent = tmp_path / "collection"
    key = project_key(parent, True)
    children = ("one", "two")
    volumes = [f"t3-sandbox-{key}"]

    def git(repo: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    for name in children:
        repo = parent / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.invalid")
        (repo / "pyproject.toml").write_text(f'[project]\nname="{name}"\nversion="0"\n')
        git(repo, "add", "pyproject.toml")
        git(repo, "commit", "-qm", "initial")
        (repo / ".devcontainer.json").write_text("invalid")
        peer = tmp_path / name
        git(repo, "worktree", "add", "--detach", str(peer))
        (peer / "pending").write_text(name)
        git(peer, "add", "pending")
        oid = git(peer, "rev-parse", ":pending")
        os.utime(repo / ".git/objects" / oid[:2] / oid[2:], (1, 1))
        volumes.append(f"t3-sandbox-git-{key}-{project_key(repo)}")

    def launch(recreate: bool = False) -> str:
        return container.provision(
            parent,
            image=True,
            recreate=recreate,
            local_image=os.environ["T3_TEST_IMAGE_ID"],
        ).id

    cid = launch()
    try:
        jailed(cid, Path(__file__).with_name("uv-parent.sh").read_text())
        jailed(
            cid,
            """
for name in one two; do
    cd "$name"
    git worktree prune
    git gc
    prefix=$(uv run --offline python -c 'import sys; print(sys.prefix)')
    case "$prefix" in /cache/venv-*) ;; *) exit 1 ;; esac
    echo "$name" > "$prefix/owner"
    tree=/root/.t3/worktrees/$name/private
    git worktree add --detach "$tree" HEAD
    echo private-$name > "$tree/pending"
    git -C "$tree" add pending
    oid=$(git -C "$tree" rev-parse :pending)
    object=.git/objects/$(echo "$oid" | cut -c1-2)/$(echo "$oid" | cut -c3-)
    touch -d '60 days ago' "$object"
    cd ..
done
""",
        )
        for name in children:
            git(parent / name, "worktree", "prune", "--expire=now")
            git(parent / name, "gc")
            assert git(tmp_path / name, "show", ":pending") == name
            assert (parent / name / ".venv/pyvenv.cfg").is_file()
        for recreate in (False, True):
            if recreate:
                monkeypatch.setattr(sys, "stdin", Terminal("yes"))
            current = launch(recreate)
            assert (current != cid) == recreate
            jailed(
                current,
                """
for name in one two; do
    cd /root/.t3/worktrees/$name/private
    test "$(git show :pending)" = private-$name
    prefix=$(uv run --offline python -c 'import sys; print(sys.prefix)')
    test "$(cat "$prefix/owner")" = "$name"
    uv pip show --offline "only_$name"
done
""",
            )
    finally:
        record = Path.home() / ".local/state/t3-sandbox/approvals" / f"{key}.container"
        monkeypatch.setattr(sys, "stdin", Terminal("delete"))
        cli.clean(parent, record, threads=True, image=True)
        for volume in volumes:
            assert engine.podman("volume", "exists", volume, optional=True) is None
        engine.podman("volume", "rm", f"t3-sandbox-cache-{key}")
