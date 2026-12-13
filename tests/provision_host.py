"""Run explicitly on a host with uv and rootless Podman."""

import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest

from t3_sandbox import container, engine
from t3_sandbox.config import RefusalError, project_key


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


def test_subproject_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = tmp_path / "sub"
    project.mkdir()
    (project / ".devcontainer.json").write_text(
        '{"image":"debian","containerEnv":{"W":"${containerWorkspaceFolder}"}}'
    )
    plan = container.read_config(project, container.devcontainer(tmp_path))
    assert (
        plan.override["containerEnv"]["W"]
        == plan.override["workspaceFolder"]
        == "/workspaces/sub"
    )


def test_rootless_provision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CI exercises the real CLI, engine and pinned installer in a disposable HOME."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    Path.home().mkdir()
    monkeypatch.setattr(sys, "stdin", Terminal("yes\nyes\nyes\nyes\n"))
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    for key, value in (("user.name", "CI"), ("user.email", "ci@example.invalid")):
        subprocess.run(["git", "-C", str(project), "config", key, value], check=True)
    config = project / ".devcontainer.json"
    original = """// CLI must parse JSONC, substitute variables and run the hooks.
    {"image":"docker.io/library/debian:trixie-slim",
     "postCreateCommand":"touch /created && echo created >> /root/.t3/creates",
     "postStartCommand":"test -f /created && test $PROJECT = project && touch /started",
     "remoteEnv":{"PROJECT":"${localWorkspaceFolderBasename}"},
     "postAttachCommand":"exit 55"}"""
    volume = f"t3-sandbox-{project_key(project)}"
    cid = None
    try:
        # A non-root image must be refused before either entrypoint or hook.
        project.chmod(0o777)
        (project / "Dockerfile").write_text(
            "FROM docker.io/library/debian:trixie-slim\nUSER 1000\n"
            'ENTRYPOINT ["sh","-c","touch /workspaces/project/ran; sleep 60"]\n'
        )
        config.write_text(
            '{"build":{"dockerfile":"Dockerfile"},"overrideCommand":false,'
            '"postCreateCommand":"touch /workspaces/project/ran"}'
        )
        with pytest.raises(RefusalError, match="must run as root"):
            container.provision(project)
        assert not (project / "ran").exists()
        config.write_text(original)
        first = container.provision(project)
        cid = first.id
        assert first.workspace == "/workspaces/project"
        assert (
            engine.podman("exec", cid, "git", "config", "--global", "user.name") == "CI"
        )
        engine.podman("exec", cid, "test", "-f", "/started")
        engine.podman(
            "exec",
            "-w",
            first.workspace,
            cid,
            "claude-sandbox",
            "verify",
            "--agent",
            "t3",
            timeout=180,
        )
        engine.podman(
            "exec", "-w", first.workspace, cid, "t3", "policy", "show", timeout=90
        )
        assert container.provision(project) == first
        engine.podman("exec", cid, "rm", "/started")
        engine.podman("stop", "-t", "2", cid)
        assert container.provision(project) == first
        engine.podman("exec", cid, "test", "-f", "/started")
        cid = container.provision(project, recreate=True).id
        assert cid != first.id
        assert (
            engine.podman("exec", cid, "cat", "/root/.t3/creates") == "created\ncreated"
        )
        assert config.read_text() == original
    finally:
        if cid:
            subprocess.run(["podman", "rm", "-f", cid], timeout=30, capture_output=True)
        subprocess.run(
            ["podman", "volume", "rm", volume], timeout=30, capture_output=True
        )
