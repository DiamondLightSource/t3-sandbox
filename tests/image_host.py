"""Explicit rootless Podman check on a disposable host with a local #7 build."""

import os
import subprocess
import sys
from io import StringIO
from pathlib import Path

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
    monkeypatch.setattr(sys, "stdin", Terminal("yes\nyes\nyes\n"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    running: dict[Path, str] = {}

    def start(path: Path, recreate: bool = False) -> str:
        instance = container.provision(
            path, image=True, local_image=pin, recreate=recreate
        )
        running[path] = instance.id
        assert instance.workspace == str(path)
        return instance.id

    try:
        for name in ("one", "two"):
            path = tmp_path / name
            git("worktree", "add", "-q", str(path))
            (path / ".devcontainer.json").write_text(
                '{"initializeCommand":"touch ran","postCreateCommand":"touch ran"}'
            )
            jailed(start(path), f"touch {name} && git add {name}")
            assert not (path / "ran").exists()
        for path in running:
            assert git("-C", str(path), "ls-files") == path.name
        first = tmp_path / "one"
        tree = "/root/.t3/worktrees/test/reopen"
        jailed(
            running[first],
            f"""
git worktree add --detach {tree} HEAD
echo edited > {tree}/pending
echo saved > /root/.t3/thread-check
""",
        )
        jailed(
            start(first, recreate=True),
            f"""
test "$(cat /root/.t3/thread-check)" = saved
cd {tree}
test "$(cat pending)" = edited
test "$(git status --porcelain)" = '?? pending'
""",
        )
    finally:
        for path, cid in running.items():
            key = project_key(path, True)
            engine.podman("rm", "-f", cid)
            engine.podman(
                "volume", "rm", f"t3-sandbox-{key}", f"t3-sandbox-cache-{key}"
            )
            (
                Path.home() / ".local/state/t3-sandbox/approvals" / f"{key}.container"
            ).unlink()
