"""Attach a terminal to a provisioned container and handle window requests."""

import json
import os
import select
import shlex
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import uuid4

from . import window
from .config import RUN, RefusalError
from .container import Container
from .engine import podman
from .tools import devcontainer

HELPER = f"{RUN}/t3-background"


def hooks(commands: list[object]) -> str:
    """Each merged hook runs in order. Named commands within one run in parallel."""

    def command(value: object) -> str:
        if isinstance(value, str):
            return shlex.join(["/bin/sh", "-c", value])
        if (
            isinstance(value, list)
            and value
            and all(isinstance(arg, str) for arg in cast(list[object], value))
        ):
            return shlex.join(["env", "--", *cast(list[str], value)])
        raise RefusalError("Invalid postAttachCommand")

    lines = ["set -e"]
    for item in commands:
        if isinstance(item, dict):
            lines.append("jobs=()")
            for child in cast(dict[str, object], item).values():
                lines.append(command(child) + ' & jobs+=("$!")')
            lines.append('for pid in "${jobs[@]}"; do wait "$pid"; done')
        else:
            lines.append(command(item))
    return "\n".join(lines)


def prepare(container: Container, folder: Path, token: str) -> None:
    # The pinned jail masks /run/user with tmpfs when it exists. The rest
    # of /run can be read by jailed UID 0, regardless of file permissions.
    cid = container.id
    target = f"{RUN}/{token}"
    script = Path(__file__).with_name("t3-background")
    attach = folder / "attach"
    attach.touch(mode=0o600)
    attach.write_text(hooks(container.attach))
    podman(
        "exec",
        cid,
        "sh",
        "-ec",
        f'test "$(realpath -m {RUN})" = {RUN}; install -d -m 700 {RUN} {target}',
    )
    podman("cp", str(script), f"{cid}:{target}/helper")
    podman("cp", str(script.with_name("preferences.py")), f"{cid}:{target}/prefs")
    podman("cp", str(attach), f"{cid}:{target}/attach")
    podman(
        "exec",
        cid,
        "sh",
        "-ec",
        f"mv -T {target}/prefs {RUN}/preferences.py; "
        f"chmod 700 {target}/helper; mv -T {target}/helper {HELPER}",
    )


def shell_command(
    project: Path,
    container: Container,
    folder: Path,
    token: str,
    port: int,
    browser: bool,
) -> list[str]:
    override = folder / "devcontainer.json"
    override.write_text(json.dumps(container.override))
    shell = Path(os.environ.get("SHELL") or "bash").name
    if shell not in ("zsh", "fish"):
        shell = "bash"
    return [
        *devcontainer(folder),
        "exec",
        "--docker-path",
        "podman",
        "--workspace-folder",
        str(folder if container.image else project),
        *(["--config", str(override)] if container.image else []),
        "--container-id",
        container.id,
        "--override-config",
        str(override),
        HELPER,
        "_session",
        token,
        str(port),
        shell,
        str(int(browser)),
    ]


def ready(cid: str, port: int) -> bool:
    server = window.listener(port)
    return bool(
        server
        and window.held_by(("podman", cid), server)
        and window.answering(port)
        and window.listener(port) == server
    )


def watch(
    shell: subprocess.Popen[bytes], cid: str, token: str, port: int, automatic: bool
) -> int:
    """Consume a fixed file by name. Neither file contents nor URLs cross over."""
    # One Podman process per terminal. Bound initial attachment even if the
    # devcontainer CLI hangs before handing over the terminal.
    profile = window.profile_dir(os.environ, port)
    events = subprocess.Popen(
        ["podman", "exec", cid, HELPER, "_watch", token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
    )
    browser = None
    deadline = 0.0
    try:
        stream = events.stdout
        assert stream
        attach_by = time.monotonic() + 90
        while time.monotonic() < attach_by:
            readable = select.select([stream], [], [], 0.25)[0]
            if (status := shell.poll()) is not None:
                raise RefusalError(
                    f"Devcontainer shell exited before attach (exit {status})"
                )
            if readable:
                if stream.read(1) != b"+":
                    raise RefusalError("Devcontainer shell did not attach")
                break
        else:
            raise RefusalError("Devcontainer shell attachment timed out")
        if not automatic:
            return shell.wait()
        while shell.poll() is None:
            try:
                return shell.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            if browser and browser.poll() is not None:
                if browser.returncode and not window.window_open(profile):
                    print(
                        "\r\nt3-sandbox: window failed. Try t3-sandbox window.\r",
                        file=sys.stderr,
                    )
                browser = None
            if select.select([stream], [], [], 0)[0]:
                if not os.read(stream.fileno(), 4096):
                    return shell.wait()
                if not browser and not deadline and not window.window_open(profile):
                    deadline = time.monotonic() + 60
            if not deadline:
                continue
            if time.monotonic() >= deadline:
                deadline = 0
                print(
                    "\r\nt3-sandbox: no ready server owned by this container.\r",
                    file=sys.stderr,
                )
            elif ready(cid, port):
                deadline = 0
                browser = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        str(Path(window.__file__).resolve()),
                        "--port",
                        str(port),
                        "--container",
                        "podman",
                        cid,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        return shell.wait()
    finally:
        window.end_group(events, patience=1)
        if events.stdout:
            events.stdout.close()
        if browser:
            window.end_group(browser, patience=12)


def attach(project: Path, container: Container, port: int, browser: bool) -> int:
    token = uuid4().hex
    terminal = termios.tcgetattr(sys.stdin)
    shell = None
    state = Path.home() / ".local/state/t3-sandbox/approvals"
    with TemporaryDirectory(dir=state) as directory:
        folder = Path(directory)
        command = shell_command(project, container, folder, token, port, browser)
        prepare(container, folder, token)
        try:
            shell = subprocess.Popen(
                command,
                cwd=folder if container.image else None,
                stderr=subprocess.DEVNULL,
            )
            status = watch(shell, container.id, token, port, browser)
            if status:
                raise RefusalError(f"Devcontainer shell failed (exit {status})")
            return status
        finally:
            # Podman can leave the exec process alive after a terminal hangup.
            for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, signal.SIG_IGN)
            if shell and shell.poll() is None:
                shell.terminate()
                try:
                    shell.wait(5)
                except subprocess.TimeoutExpired:
                    shell.kill()
                    shell.wait()
            try:
                podman("exec", container.id, HELPER, "_end", token, timeout=25)
            finally:
                if sys.stdin.isatty():
                    termios.tcsetattr(sys.stdin, termios.TCSADRAIN, terminal)
