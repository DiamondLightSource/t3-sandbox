"""Launcher decisions and the real container helper with a fake jail entry."""

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from t3_sandbox import cli, session, window
from t3_sandbox.config import STATE, RefusalError, project_key
from t3_sandbox.container import Container


def test_ports() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        busy = server.getsockname()[1]
        free = cli.choose_port(None, busy, False)
        assert free != busy
        assert cli.choose_port(None, free, False) == free
        assert cli.choose_port(None, busy, True) == busy
        with pytest.raises(RefusalError):
            cli.choose_port(busy, None, False)
        with pytest.raises(RefusalError):
            cli.choose_port(free, busy, True)


def test_hooks(tmp_path: Path) -> None:
    script = session.hooks(
        [
            "touch first",
            {"one": ["touch", "$(exit 42)"], "two": "test -f first && touch second"},
            "test -f second",
        ]
    )
    subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True)
    assert (tmp_path / "$(exit 42)").exists()
    with pytest.raises(RefusalError):
        session.hooks([["touch", 42]])


def test_shell_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "devcontainer", Mock(return_value=["cli"]))
    container = Container("a" * 64, "/workspace", {"remoteEnv": {"X": "hidden"}})
    command = session.shell_command(tmp_path, container, tmp_path, "token", 5001, False)
    assert command[command.index("--container-id") + 1] == container.id
    assert "hidden" not in repr(command) + repr(container)
    assert "hidden" in (tmp_path / "devcontainer.json").read_text()
    assert command[-1] == "0"


def test_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.shutil, "which", Mock(return_value="/bin/podman"))
    monkeypatch.setattr(cli.os, "getuid", lambda: 1000)
    monkeypatch.setattr(cli, "podman", Mock(return_value="true"))
    monkeypatch.setattr(window, "local_display", Mock(return_value=False))
    cli.preflight(False)
    with pytest.raises(RefusalError, match="display"):
        cli.preflight(True)
    monkeypatch.setattr(window, "local_display", Mock(return_value=True))
    monkeypatch.setattr(window, "find_browser", Mock(return_value="chrome"))

    def refuse() -> None:
        raise window.BrowserError("namespace")

    monkeypatch.setattr(window, "check", refuse)
    with pytest.raises(window.BrowserError):
        cli.preflight(True)


def test_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = tmp_path / "record"
    cid = "b" * 64
    record.write_text(cid + "\nkey")
    mount = {"Destination": STATE, "Type": "volume", "Name": "foreign"}
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(cli, "inspect", Mock(return_value={"Mounts": [mount]}))

    def podman(*args: str) -> None:
        calls.append(args)

    monkeypatch.setattr(cli, "podman", podman)
    with pytest.raises(RefusalError):
        cli.clean(tmp_path, record, False)
    assert not calls
    mount["Name"] = f"t3-sandbox-{project_key(tmp_path)}"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(RefusalError):
        cli.clean(tmp_path, record, True)
    cli.clean(tmp_path, record, False)
    assert calls == [("rm", "-f", "-t", "5", cid)]


def test_active_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "preflight", Mock(return_value=None))
    project = tmp_path / "project"
    state = tmp_path / ".local/state/t3-sandbox/approvals"
    state.mkdir(parents=True)
    with (state / (project_key(project) + ".shells")).open("a") as lease:
        assert cli.exclusive(lease)
        with pytest.raises(RefusalError, match="Close"):
            cli.launch(project, argparse.Namespace(action="clean", recreate=False))


def test_owned_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(window, "listener", Mock(return_value="1"))
    monkeypatch.setattr(window, "held_by", Mock(return_value=False))
    monkeypatch.setattr(
        window, "answering", Mock(side_effect=AssertionError("foreign"))
    )
    assert not session.ready("cid", 1234)


@pytest.mark.parametrize("hangup", [False, True])
def test_background(tmp_path: Path, hangup: bool) -> None:
    """Two shells, one server. Never echo captured output containing a token."""
    if not Path(f"/proc/{os.getpid()}").is_dir() or not os.path.samefile(
        "/proc/self", f"/proc/{os.getpid()}"
    ):
        pytest.skip("requires own process table")
    script = Path(session.__file__).with_name("t3-background").read_text()
    helper = tmp_path / "t3-background"
    real = tmp_path / "fake"
    helper.write_text(
        script.replace(session.RUN, str(tmp_path)).replace(
            "/usr/local/bin/t3", str(real)
        )
    )
    helper.chmod(0o700)
    real.write_text("""#!/bin/bash
[[ $CLAUDE_SANDBOX_T3_AGENTS == 'codex pi' ]] || exit 1
echo 'Token: dummy'
echo 'server is ready'
cat >/dev/null
""")
    real.chmod(0o700)
    env = dict(os.environ, HOME=str(tmp_path), IS_SANDBOX="0")
    port = str(cli.choose_port(None, None, False))

    def open_shell() -> subprocess.Popen[bytes]:
        token = uuid4().hex
        folder = tmp_path / token
        folder.mkdir()
        (folder / "attach").write_text("touch attached; sleep 90")
        return subprocess.Popen(
            [str(helper), "_session", token, port, "bash", "1"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=tmp_path,
            start_new_session=True,
        )

    def send(child: subprocess.Popen[bytes], command: bytes) -> None:
        assert child.stdin
        child.stdin.write(command + b"\n")
        child.stdin.flush()

    def wait(pattern: str) -> Path:
        for _ in range(150):
            if found := list(tmp_path.glob(pattern)):
                return found[0]
            time.sleep(0.1)
        pytest.fail("helper did not reach expected state")

    with open_shell() as first, open_shell() as second:
        send(first, b"t3")
        request = wait("*/window")
        assert (tmp_path / "attached").exists()
        assert (tmp_path / "t3.log").stat().st_mode & 0o077 == 0
        token = request.parent.name
        if hangup:
            request.write_text("ignored request contents")
            with subprocess.Popen(
                [str(helper), "_watch", token], env=env, stdout=subprocess.PIPE
            ) as watcher:
                for _ in range(50):
                    if not request.exists():
                        break
                    time.sleep(0.1)
                subprocess.run(
                    [str(helper), "_end", token], env=env, timeout=10, check=True
                )
                assert watcher.communicate(timeout=5)[0] == b"+."
        else:
            request.unlink()
            send(first, b"exit")
        output = first.communicate(timeout=12)[0]
        assert b"dummy" not in output
        assert (tmp_path / "server").exists()
        send(second, b"t3")
        wait("*/window")
        send(second, b"exit\nn\ntouch continued")
        wait("continued")
        send(second, b"exit\ny")
        second.communicate(timeout=12)
        assert not (tmp_path / "server").exists()
