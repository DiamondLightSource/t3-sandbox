"""Explicit rootless Podman check on a disposable host with a local #7 build."""

import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from t3_sandbox import container, engine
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
echo {path.name} > pending
git add pending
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
git rev-parse --verify HEAD
test "$(git show :pending)" = {path.name}
test "$(tail -1 pending)" = edited
test "$(git status --porcelain)" = 'AM pending'
test "$(cat "$(git rev-parse --absolute-git-dir)/gitdir")" = "$PWD/.git"
""",
        )

    try:
        create(main)
        git("worktree", "prune")
        for path in (first, second):
            git("worktree", "add", "-q", str(path))
            create(path)
        # A new host checkout must be safe even while all three containers run.
        git("worktree", "add", "-q", str(future))
        (future / "staged").write_text("future")
        git("-C", str(future), "add", "staged")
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
        for path, cid in running.items():
            key = project_key(path, True)
            engine.podman("rm", "-f", cid)
            engine.podman(
                "volume",
                "rm",
                f"t3-sandbox-{key}",
                f"t3-sandbox-cache-{key}",
                f"t3-sandbox-git-{key}",
            )
            (
                Path.home() / ".local/state/t3-sandbox/approvals" / f"{key}.container"
            ).unlink()
