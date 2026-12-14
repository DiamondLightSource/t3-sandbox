"""Launcher decisions and the real container helper with a fake jail entry."""

import argparse
import os
import pty
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from t3_sandbox import cli, session, window
from t3_sandbox.config import STATE, RefusalError, project_key
from t3_sandbox.container import Container, interrupts


def test_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["t3-sandbox", "--version"])
    monkeypatch.setattr(cli, "launch", Mock(side_effect=AssertionError))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert capsys.readouterr() == (f"t3-sandbox {version('t3-sandbox')}\n", "")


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


@pytest.fixture
def helper(tmp_path: Path) -> Path:
    """Use a disposable fake jail entry. Never echo captured pairing output."""
    if not Path(f"/proc/{os.getpid()}").is_dir() or not os.path.samefile(
        "/proc/self", f"/proc/{os.getpid()}"
    ):
        pytest.skip("requires own process table")
    script = Path(session.__file__).with_name("t3-background").read_text()
    helper = tmp_path / "t3-background"
    real = tmp_path / "fake"
    (tmp_path / "state").mkdir()
    (tmp_path / "login").mkdir()
    (tmp_path / "preferences.py").write_text(
        Path(session.__file__)
        .with_name("preferences.py")
        .read_text()
        .replace("/root/.t3", str(tmp_path / "state"))
        .replace("/user-terminal-config", str(tmp_path / "login"))
    )
    helper.write_text(
        script.replace(session.RUN, str(tmp_path))
        .replace("/usr/local/bin/t3", str(real))
        .replace("/usr/libexec/claude-sandbox/venv/bin/python", sys.executable)
    )
    helper.chmod(0o700)
    real.write_text("""#!/bin/bash
[[ $CLAUDE_SANDBOX_T3_AGENTS == 'codex pi' ]] || exit 1
if [[ -n $EXPECTED_PATH ]]; then
    [[ $PATH == "$EXPECTED_PATH" ]] || exit 1
    [[ $1 != --version ]] || exit 0
fi
umask > inherited
echo 'Token: dummy'
echo 'server is ready'
cat >/dev/null
""")
    real.chmod(0o700)
    return helper


@pytest.mark.parametrize("hangup", [False, True])
def test_background(tmp_path: Path, helper: Path, hangup: bool) -> None:
    shadow = tmp_path / "bin"
    shadow.mkdir()
    for name in ("grep", "flock", "setsid", "sed", "timeout", "rm", "bash", "tail"):
        tool = shadow / name
        tool.write_text("#!/bin/sh\ntouch shadowed\nexit 1\n")
        tool.chmod(0o700)
    env = dict(
        os.environ, HOME=str(tmp_path), IS_SANDBOX="0", PATH=f"{shadow}:/usr/bin:/bin"
    )
    env["EXPECTED_PATH"] = env["PATH"]
    subprocess.run([str(helper), "--version"], env=env, check=True, cwd=tmp_path)
    (tmp_path / "json.py").write_text("raise RuntimeError('shadowed')")
    env["PYTHONPATH"] = str(tmp_path)
    save = [str(helper), "preferences", "save"]
    subprocess.run([*save, "dark", "iris"], env=env, check=True, cwd=tmp_path)
    saved = tmp_path / "login/.t3/preferences.json"
    assert '"theme":"iris"' in saved.read_text()
    assert subprocess.run([*save, "invalid"], env=env, cwd=tmp_path).returncode
    if hangup:
        saved.write_text("{")
    port = str(cli.choose_port(None, None, False))

    def open_shell() -> subprocess.Popen[bytes]:
        token = uuid4().hex
        folder = tmp_path / token
        folder.mkdir()
        (folder / "attach").write_text(
            '[[ $PATH == "$HOME/bin:"* ]] && touch attached; sleep 90'
        )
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
        send(
            first,
            b'[[ $PATH == "$HOME/bin:"* ]] && touch shell-path; umask 002; t3 2>warn',
        )
        request = wait("*/window")
        settings = tmp_path / "state/userdata/settings.json"
        if hangup:
            assert "Starting T3 anyway" in (tmp_path / "warn").read_text()
            assert not settings.exists()
        else:
            assert '"defaultTheme":"iris"' in settings.read_text()
        assert (tmp_path / "attached").exists()
        assert (tmp_path / "inherited").read_text().strip() == "0002"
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
        assert not (tmp_path / "t3.log").exists()
        assert (tmp_path / "shell-path").exists()
        assert not (tmp_path / "shadowed").exists()


def test_time_wait_port() -> None:
    # The listening end actively closes, leaving a TCP TIME_WAIT entry.
    with socket.create_server(("127.0.0.1", 0)) as server:
        address = server.getsockname()
        with socket.create_connection(address) as client:
            server.accept()[0].close()
            assert client.recv(1) == b""
    with socket.socket() as plain, pytest.raises(OSError):
        plain.bind(address)
    assert cli.choose_port(None, address[1], False) == address[1]
    assert cli.choose_port(address[1], None, False) == address[1]


def test_zsh_startup(tmp_path: Path) -> None:
    if not shutil.which("zsh"):
        pytest.skip("needs zsh")
    token = uuid4().hex
    folder = tmp_path / token
    folder.mkdir()
    (folder / "attach").touch()
    helper = tmp_path / "t3-background"
    script = Path(session.__file__).with_name(helper.name).read_text()
    helper.write_text(script.replace(session.RUN, str(tmp_path)))
    original = tmp_path / "original"
    original.mkdir()
    (original / ".zshenv").write_text("export ZDOTDIR=$HOME/next\nexport STARTED=yes\n")
    (tmp_path / "next").mkdir()
    (tmp_path / "next/.zshrc").write_text(
        '[[ $STARTED = yes && $ZDOTDIR = $HOME/next ]] && touch "$HOME/loaded"\n'
    )
    subprocess.run(
        ["bash", str(helper), "_session", token, "1234", "zsh", "0"],
        env={
            "HOME": str(tmp_path),
            "ZDOTDIR": str(original),
            "PATH": os.environ["PATH"],
        },
        input=b"(( $+functions[t3] )) && touch installed\nexit\n",
        cwd=tmp_path,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert (tmp_path / "loaded").exists()
    assert (tmp_path / "installed").exists()


@pytest.mark.parametrize("case", ["reopen", "peer", "timeout"])
def test_watch(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reader, writer = os.pipe()
    events = Mock(stdout=os.fdopen(reader, "rb", buffering=0))
    first = Mock(returncode=0)
    first.poll.side_effect = [None, 0]
    second = Mock()
    launch = Mock(side_effect=[events, first, second])
    end = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(window, "end_group", end)
    monkeypatch.setattr(window, "window_open", Mock(return_value=case == "peer"))
    ready = Mock(return_value=case != "timeout")
    monkeypatch.setattr(session, "ready", ready)
    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(session, "time", clock)
    shell = Mock()
    step = 0

    def tick(timeout: int) -> int:
        nonlocal step
        step += 1
        if step == 4:
            return 0
        clock.monotonic.return_value = step * 31
        if step == 1 or case == "reopen":
            os.write(writer, b".")
        raise subprocess.TimeoutExpired("shell", timeout)

    shell.wait.side_effect = tick
    shell.poll.return_value = None
    with os.fdopen(writer, "wb", buffering=0) as pipe:
        pipe.write(b"+")
        assert session.watch(shell, "cid", "session", 3773, True) == 0
    errors = capsys.readouterr().err
    assert ("no ready server" in errors) == (case == "timeout")
    assert "window failed" not in errors
    if case == "reopen":
        assert launch.call_count == 3
        for call in launch.call_args_list[1:]:
            assert call.args[0][-5:] == [
                "--port",
                "3773",
                "--container",
                "podman",
                "cid",
            ]
        end.assert_called_with(second, patience=12)
    else:
        assert launch.call_count == 1
        assert ready.call_count == (2 if case == "timeout" else 0)


def test_early_attach_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    shell = Mock()
    shell.poll.side_effect = [None, 42]
    events = Mock()
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=events))
    monkeypatch.setattr(window, "end_group", Mock())
    poll = Mock(return_value=([], [], []))
    monkeypatch.setattr(select, "select", poll)
    with pytest.raises(RefusalError, match="exit 42"):
        session.watch(shell, "cid", "session", 3773, False)
    assert poll.call_count == 2
    assert 0 < poll.call_args.args[-1] <= 1


def test_host_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    base = tmp_path / ".local/state/t3-sandbox/approvals" / project_key(project)
    base.parent.mkdir(parents=True)
    cid = "c" * 64
    base.with_suffix(".container").write_text(cid + "\nkey")
    base.with_suffix(".port").write_text("5123")
    mount = {
        "Destination": STATE,
        "Type": "volume",
        "Name": f"t3-sandbox-{project_key(project)}",
    }
    monkeypatch.setattr(cli, "preflight", Mock())
    monkeypatch.setattr(cli, "inspect", Mock(return_value={"Mounts": [mount]}))
    ready = Mock(return_value=True)
    show = Mock(return_value=0)
    monkeypatch.setattr(session, "ready", ready)
    monkeypatch.setattr(window, "run", show)
    args = argparse.Namespace(action="window", no_browser=False, recreate=False)
    assert cli.launch(project, args) == 0
    ready.assert_called_once_with(cid, 5123)
    show.assert_called_once_with(
        argparse.Namespace(port=5123), container=("podman", cid)
    )


def test_stop_prompt(tmp_path: Path, helper: Path) -> None:
    """Drive the actual foreground process group on a disposable terminal."""
    token = uuid4().hex
    folder = tmp_path / token
    folder.mkdir()
    (folder / "attach").touch()
    (tmp_path / ".bashrc").write_text("PS1='shell-ready> '\n")
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "TERM": "dumb"}
    master, slave = pty.openpty()
    child = subprocess.Popen(
        [
            "setsid",
            "--ctty",
            str(helper),
            "_session",
            token,
            str(cli.choose_port(None, None, False)),
            "bash",
            "0",
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        cwd=tmp_path,
    )
    os.close(slave)

    def expect(marker: bytes) -> None:
        until = time.monotonic() + 10
        output = b""
        while marker not in output:
            left = until - time.monotonic()
            if left <= 0 or not select.select([master], [], [], left)[0]:
                pytest.fail("terminal did not reach the expected prompt")
            output += os.read(master, 4096)

    try:
        expect(b"shell-ready> ")
        os.write(master, b"t3\n")
        expect(b"shell-ready> ")
        server = (tmp_path / "server").read_bytes()
        for cancel in (b"\x03", b"\x04"):
            os.write(master, b"exit\n")
            expect(b"Stop T3 Code and leave?")
            os.write(master, cancel)
            expect(b"shell-ready> ")
            assert (tmp_path / "server").read_bytes() == server
        os.write(master, b"exit\n")
        expect(b"Stop T3 Code and leave?")
    finally:
        os.close(master)
        try:
            child.wait(timeout=5)
        finally:
            # Mirror the host's cleanup after terminal loss.
            subprocess.run(
                [str(helper), "_end", token], env=env, check=True, timeout=12
            )
    assert not (tmp_path / "server").exists()


def test_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["t3-sandbox"])
    monkeypatch.setattr(cli, "launch", Mock(side_effect=KeyboardInterrupt))
    assert cli.main() == 130
    assert capsys.readouterr().err == "t3-sandbox: interrupted\n"


def test_repeated_hangup_during_cleanup() -> None:
    original = signal.getsignal(signal.SIGHUP)
    cleaned = False
    with pytest.raises(RefusalError, match="Launcher interrupted by SIGHUP"):
        with interrupts("Launcher"):
            try:
                signal.raise_signal(signal.SIGHUP)
            finally:
                signal.raise_signal(signal.SIGHUP)
                cleaned = True
    assert cleaned
    assert signal.getsignal(signal.SIGHUP) == original


@pytest.mark.parametrize("image", [False, True])
def test_launch_port_change(
    image: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    if not image:
        (project / ".devcontainer.json").write_text('{"image":"example"}')
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["t3-sandbox", "--no-browser"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli.shutil, "which", Mock(return_value="/bin/tool"))
    monkeypatch.setattr(cli, "preflight", Mock())
    state = tmp_path / ".local/state/t3-sandbox/approvals"
    state.mkdir(parents=True)
    ports = state / (project_key(project, image) + ".port")
    container = Container("a" * 64, "/workspace", {})
    provision = Mock(return_value=container)
    monkeypatch.setattr(cli, "provision", provision)
    attach = Mock(return_value=0)
    monkeypatch.setattr(session, "attach", attach)
    with socket.create_server(("127.0.0.1", 0)) as server:
        busy = server.getsockname()[1]
        ports.write_text(str(busy))
        assert cli.main() == 0
        port = int(ports.read_text())
        assert port != busy
        assert "pair again" in capsys.readouterr().out
        attach.assert_called_once_with(project, container, port, False)
    ports.write_text("65536")
    assert cli.main() == 1
    assert "Invalid saved port" in capsys.readouterr().err
    provision.assert_called_once_with(
        project,
        recreate=False,
        image=image,
        local_image=None,
        workspaces=False,
    )


def test_attach_hangup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / ".local/state/t3-sandbox/approvals"
    state.mkdir(parents=True)
    container = Container("a" * 64, "/workspace", {})
    engine = Mock()
    monkeypatch.setattr(session, "podman", engine)
    monkeypatch.setattr(session, "devcontainer", Mock(return_value=["cli"]))
    monkeypatch.setattr(session.termios, "tcgetattr", Mock(return_value=[]))
    restore = Mock()
    monkeypatch.setattr(session.termios, "tcsetattr", restore)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(session.signal, "signal", Mock())
    shell = Mock()
    shell.poll.return_value = None
    shell.wait.side_effect = [subprocess.TimeoutExpired("shell", 5), -9]
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=shell))
    monkeypatch.setattr(session, "watch", Mock(side_effect=RefusalError("hangup")))
    with pytest.raises(RefusalError, match="hangup"):
        session.attach(tmp_path, container, 5001, False)
    shell.terminate.assert_called_once()
    shell.kill.assert_called_once()
    assert engine.call_args.args[:4] == ("exec", container.id, session.HELPER, "_end")
    restore.assert_called_once()
    assert not list(state.iterdir())
