"""Explicit rootless Podman check on a disposable host with a local image build."""

import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from t3_sandbox import cli, container, engine
from t3_sandbox.config import RefusalError, project_key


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


def test_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep Podman's image store, but give the launcher disposable logins/state.
    monkeypatch.setattr(Path, "home", Mock(return_value=tmp_path / "home"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    pin = os.environ["T3_TEST_IMAGE_ID"]
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "-qm", "initial", "--allow-empty")
    # Image mode never runs project hooks.
    (repo / ".devcontainer.json").write_text(
        '{"initializeCommand":"touch ran","postCreateCommand":"touch ran"}'
    )

    def start(**options: bool) -> str:
        instance = container.provision(repo, image=True, local_image=pin, **options)
        venv = "/cache/venv-for" + instance.workspace
        engine.podman(
            "exec",
            instance.id,
            "sh",
            "-ec",
            f'test "$PWD" = {instance.workspace} && test "$VIRTUAL_ENV" = {venv} '
            f"&& test -x {venv}/bin/python && test /opt/venv -ef {venv}",
        )
        return instance.workspace

    key = project_key(repo, True)
    try:
        assert start() == str(repo)
        cid = container.provision(repo, image=True, local_image=pin).id
        jailed(
            cid,
            """
git worktree add --detach /root/.t3/worktrees/test/one HEAD
echo one > /root/.t3/worktrees/test/one/pending
""",
        )
        assert not (repo / "ran").exists()
        assert start(recreate=True) == str(repo)
        with pytest.raises(RefusalError, match="Launch without --workspaces"):
            start(workspaces=True)
        assert start(workspaces=True, recreate=True) == "/workspaces"
        cid = container.provision(repo, image=True, local_image=pin, workspaces=True).id
        jailed(cid, 'test "$(cat /root/.t3/worktrees/test/one/pending)" = one')
        assert not (repo / "ran").exists()
    finally:
        record = Path.home() / ".local/state/t3-sandbox/approvals" / f"{key}.container"
        monkeypatch.setattr(sys, "stdin", Terminal("delete"))
        assert cli.clean(repo, record, threads=True, image=True) == 0
        assert (
            engine.podman("volume", "exists", f"t3-sandbox-{key}", optional=True)
            is None
        )
        engine.podman("volume", "rm", f"t3-sandbox-cache-{key}")
