"""Run explicitly on a host with uv and rootless Podman."""

import os
import pty
import subprocess
import sys
import time
from contextlib import suppress
from io import StringIO
from pathlib import Path

import pytest

from t3_sandbox import cli, container, engine, session, window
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


def check_private_state(cid: str) -> None:
    # As in the pinned package's t3_e2e.sh, substitute a probe for the battery
    # only in this disposable CI container. Test existence, never read secrets.
    probe = f"""
set -eu
test -s {session.RUN}/t3.log
test -s {session.RUN}/*/attach
battery=/usr/libexec/claude-sandbox/verify-sandbox-battery.sh
cp -p "$battery" "$battery.saved"
trap 'mv "$battery.saved" "$battery"' EXIT
cat > "$battery" <<'PROBE'
test "$(id -u)" = 0 && test ! -e {session.RUN} && echo private-state-hidden
PROBE
/usr/local/bin/claude --sandbox-verify | tr -d '\\r' | grep -qx private-state-hidden
"""
    engine.podman(
        "exec",
        "-w",
        "/workspaces/project",
        cid,
        "bash",
        "-ec",
        probe,
        timeout=90,
        action="Checking launcher storage in the UID 0 jail",
    )


def exercise_shell(project: Path, cid: str) -> None:
    """Run the public CLI on a terminal. Never collect its pairing output."""
    port = cli.choose_port(None, None, False)
    master, slave = pty.openpty()
    command = [
        sys.executable,
        "-I",
        "-c",
        "from t3_sandbox.cli import main; raise SystemExit(main())",
        "--no-browser",
        "--port",
        str(port),
    ]
    child = subprocess.Popen(
        command,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=project,
        env=dict(os.environ, SHELL="/bin/bash"),
    )
    os.close(slave)
    try:
        for _ in range(90):
            assert child.poll() is None
            if (project / "attached").exists():
                break
            time.sleep(1)
        else:
            pytest.fail("postAttachCommand did not start")
        os.write(
            master,
            b'test "$PROJECT" = project && t3 preferences save dark ocean '
            b"&& t3 && touch ready\n",
        )
        for _ in range(90):
            assert child.poll() is None
            if (project / "ready").exists() and session.ready(cid, port):
                break
            time.sleep(1)
        else:
            pytest.fail("jailed T3 server did not answer")
        check_private_state(cid)
        engine.podman(
            "exec",
            cid,
            "/usr/libexec/claude-sandbox/venv/bin/python",
            "-ISc",
            "import json; s=json.load(open('/root/.t3/userdata/settings.json')); "
            "assert s['defaultTheme']=='ocean' and s['defaultAppearance']=='dark'",
        )
        os.write(master, b"exit\ny\n")
        assert child.wait(timeout=35) == 0
        assert not window.listener(port)
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=40)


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
     "postAttachCommand":"touch attached && sleep 240"}"""
    volume = f"t3-sandbox-{project_key(project)}"
    prototype_volume = f"t3-sandbox-project-{project_key(project)[:12]}"
    prototype_label = f"io.diamondlightsource.t3-sandbox.project={project}"

    def old_container(name: str) -> str:
        return engine.container_id(
            engine.podman(
                "create",
                "--label",
                prototype_label,
                "--volume",
                f"{name}:/root/.t3",
                "docker.io/library/debian:trixie-slim",
                "sleep",
                "infinity",
            )
        )

    prototype = None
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
        prototype = old_container(prototype_volume)
        lookup = ("ps", "-aq", "--no-trunc", "--filter", f"label={prototype_label}")
        started = ("inspect", "--format", "{{.State.StartedAt}}", prototype)
        before = engine.podman(*started)
        config.write_text(original)
        # An unrecorded packaged container has the same old label but uses
        # the full-hash volume. Only that container should block creation.
        cid = old_container(volume)
        with pytest.raises(RefusalError, match="Another container uses"):
            container.provision(project)
        engine.podman("rm", cid)
        cid = None
        first = container.provision(project)
        cid = first.id
        assert not (project / "attached").exists()
        exercise_shell(project, cid)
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
        assert engine.podman(*lookup) == prototype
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
        record = (
            Path.home()
            / ".local/state/t3-sandbox/approvals"
            / (project_key(project) + ".container")
        )
        assert cli.clean(project, record, False) == 0
        cid = None
        assert engine.podman(*started) == before
        assert engine.podman(*lookup) == prototype
    finally:
        for container_id in (prototype, cid):
            if container_id:
                with suppress(RefusalError):
                    engine.podman("rm", "-f", container_id, timeout=30)
        for name in (prototype_volume, volume):
            with suppress(RefusalError):
                engine.podman("volume", "rm", name, timeout=30)
