"""Launch the current project's devcontainer, reopen its window or remove it."""

import argparse
import fcntl
import os
import re
import shutil
import socket
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import TextIO

from . import session, window
from .approval import DeclinedError
from .config import (
    STATE,
    RefusalError,
    UnsupportedError,
    config_file,
    identity,
    project_key,
)
from .container import interrupts, provision
from .engine import container_id, inspect, podman


def preflight(browser: bool) -> None:
    if not shutil.which("podman"):
        raise RefusalError("Install rootless Podman")
    if (
        os.getuid() == 0
        or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true"
    ):
        raise RefusalError("Run as an ordinary user with rootless Podman")
    if browser:
        if not window.local_display(os.environ):
            raise RefusalError("No local display. Launch with --no-browser")
        if not window.find_browser(os.environ):
            raise RefusalError("Install Chrome, Chromium or Edge, or use --no-browser")
        window.check()


def choose_port(requested: int | None, saved: int | None, active: bool) -> int:
    if active:
        if not saved or requested not in (None, saved):
            raise RefusalError("Use the port of the open project shells")
        return saved
    with socket.socket() as sock:
        # Match the jail's relay probe. TIME_WAIT is safe to reuse, a live
        # listener (even one using SO_REUSEADDR) still prevents this bind.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", requested or saved or 0))
        except OSError:
            if requested:
                raise RefusalError(f"Port {requested} is unavailable") from None
            sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def exclusive(file: TextIO) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def existing(project: Path, record: Path, image: bool = False) -> str:
    if not record.is_file():
        raise RefusalError("No recorded project container")
    cid = container_id(record.read_text().partition("\n")[0])
    data = inspect(cid, identity(project, image))
    if not any(
        m.get("Destination") == STATE
        and m.get("Type") == "volume"
        and m.get("Name") == f"t3-sandbox-{project_key(project, image)}"
        for m in data.get("Mounts", [])
    ):
        raise RefusalError("Unexpected project volume")
    return cid


def clean(project: Path, record: Path, threads: bool, image: bool = False) -> int:
    cid = existing(project, record, image)
    if threads and (
        not sys.stdin.isatty()
        or input("Delete T3 threads, worktrees and uncommitted work? Type delete: ")
        != "delete"
    ):
        raise RefusalError("Deletion cancelled")
    podman("rm", "-f", "-t", "5", cid)
    record.unlink()
    if threads:
        key = project_key(project, image)
        podman("volume", "rm", f"t3-sandbox-{key}")
        if image:
            # Exit 1 means the registry was absent (e.g. a non-Git folder).
            registry = f"t3-sandbox-git-{key}"
            # Include removed or renamed children, even after recreation.
            pattern = f"^{registry}-[0-9a-f]{{64}}$"
            names = podman("volume", "ls", "-q", "--filter", f"name={pattern}")
            for name in (names or "").splitlines():
                if re.fullmatch(pattern, name):
                    podman("volume", "rm", name)
            podman(
                "volume",
                "rm",
                registry,
                optional=True,
                action=f"T3 data deleted. Running podman volume rm {registry}",
            )
    else:
        print("Removed the project container. Kept T3 threads and worktrees.")
    return 0


def launch(project: Path, args: argparse.Namespace) -> int:
    browser = args.action != "clean" and not args.no_browser
    if args.action == "shell":
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise RefusalError("Opening a shell requires a terminal")
        for tool in ("uv", "uvx"):
            if not shutil.which(tool):
                raise RefusalError(f"Missing host {tool}")
    preflight(browser)
    state = (Path.home() / ".local/state/t3-sandbox/approvals").resolve()
    if state.is_relative_to(project):
        raise RefusalError("Launcher state must be outside the project")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    image = getattr(args, "image", False)
    if args.action != "shell":
        return _mode(project, args, state, browser, image)
    if image:
        reason = "requested with --image"
    elif config_file(project) is None:
        reason = "no project devcontainer"
    else:
        try:
            return _mode(project, args, state, browser, False)
        except (DeclinedError, UnsupportedError) as error:
            reason = str(error)
    if args.recreate and not image:
        raise RefusalError(
            f"{reason}. To replace the image container, use --image --recreate "
            "with --local-image ID."
        )
    print(f"Using the launcher image ({reason}).", flush=True)
    return _mode(project, args, state, browser, True)


def _mode(
    project: Path, args: argparse.Namespace, state: Path, browser: bool, image: bool
) -> int:
    base = state / project_key(project, image)
    record = base.with_suffix(".container")
    ports = base.with_suffix(".port")
    # Serialize selection until provision returns. Keep a shared lease for the
    # entire shell lifetime so neither clean nor recreate can remove a peer.
    with base.with_suffix(".shells").open("a") as lease:
        with base.with_suffix(".launch").open("a") as gate:
            if not exclusive(gate):
                raise RefusalError("Another project launch is in progress")
            active = not exclusive(lease)
            if active and (args.recreate or args.action == "clean"):
                raise RefusalError("Close the project's shells first")
            if args.action == "clean":
                with base.with_suffix(".lock").open("a") as lock:
                    if not exclusive(lock):
                        raise RefusalError("Project is being provisioned")
                    return clean(project, record, args.threads, image)
            saved = int(ports.read_text()) if ports.exists() else None
            if saved is not None and not 1 <= saved <= 65535:
                raise RefusalError("Invalid saved port")
            if args.action == "window":
                cid = existing(project, record, image)
                if not saved or not session.ready(cid, saved):
                    raise RefusalError("Start t3 in the project's shell first")
                gate.close()
                lease.close()
                return window.run(
                    argparse.Namespace(port=saved), container=("podman", cid)
                )
            port = choose_port(args.port, saved, active)
            if saved and saved != port:
                print(
                    f"Port changed from {saved} to {port}. You may need to pair again."
                )
            container = provision(
                project,
                recreate=args.recreate,
                image=image,
                local_image=args.local_image,
            )
            ports.write_text(str(port))
            fcntl.flock(lease, fcntl.LOCK_SH)
        return session.attach(project, container, port, browser)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"t3-sandbox {version('t3-sandbox')}"
    )
    parser.add_argument(
        "action", nargs="?", default="shell", choices=["shell", "window", "clean"]
    )
    parser.add_argument(
        "--recreate", action="store_true", help="rebuild, keeping threads"
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="disable automatic windows"
    )
    parser.add_argument(
        "--port", type=int, help="project T3 port (default: remember a free one)"
    )
    parser.add_argument(
        "--threads",
        action="store_true",
        help="also delete threads and worktrees with clean",
    )
    parser.add_argument(
        "--image",
        action="store_true",
        help="use the launcher image and its separate state",
    )
    parser.add_argument(
        "--local-image",
        metavar="ID",
        help="trusted local runtime image ID for image mode",
    )
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be 1-65535")
    if args.action != "shell" and (
        args.recreate or args.no_browser or args.port or args.local_image
    ):
        parser.error("shell options require a shell launch")
    if args.threads and args.action != "clean":
        parser.error("--threads requires clean")
    try:
        with interrupts("Launcher"):
            return launch(Path.cwd().resolve(), args)
    except KeyboardInterrupt:
        print("t3-sandbox: interrupted", file=sys.stderr)
        return 130
    except (RefusalError, window.BrowserError) as error:
        print(f"t3-sandbox: {error}", file=sys.stderr)
        for note in getattr(error, "__notes__", []):
            print(note, file=sys.stderr)
    except (
        OSError,
        ValueError,
        EOFError,
        subprocess.SubprocessError,
    ):
        print(
            "t3-sandbox: command failed. Check Podman and launcher state.",
            file=sys.stderr,
        )
    return 1
