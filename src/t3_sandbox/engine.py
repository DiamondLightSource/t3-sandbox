"""Podman adapter for devcontainer up. Only an inspected ID can start or exec."""

import ctypes
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path

from .config import Config, Plan, RefusalError
from .inspection import check_inspection

# The prototype still searches for t3-sandbox.project by absolute path.
LABEL = "io.diamondlightsource.t3-sandbox.launcher-project"
RUN = ["run", "--sig-proxy=false", "-a", "STDOUT", "-a", "STDERR"]


def podman(
    *args: str,
    timeout: int = 60,
    optional: bool = False,
    action: str | None = None,
    show: bool = False,
) -> str | None:
    """Return stdout. With show, both streams go live to the terminal's stderr."""
    action = action or f"Podman {args[0]}"
    try:
        result = subprocess.run(
            ["podman", *args],
            stdout=2 if show else subprocess.PIPE,
            stderr=None if show else subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            return (result.stdout or "").strip()
        if optional and result.returncode == 1:
            return None
    except subprocess.TimeoutExpired:
        raise RefusalError(f"{action} timed out after {timeout}s") from None
    except (OSError, UnicodeError):
        raise RefusalError(f"{action} could not run") from None
    raise RefusalError(f"{action} failed (exit {result.returncode})")


def container_id(value: str | None) -> str:
    if not value or not re.fullmatch("[0-9a-f]{64}", value):
        raise RefusalError("Expected one full Podman container ID")
    return value


def inspect(cid: str, project: Path) -> Config:
    raw = podman("container", "inspect", container_id(cid))
    try:
        (data,) = json.loads(raw or "")
        if data["Id"] == cid and data["Config"]["Labels"][LABEL] == str(project):
            return data
    except (KeyError, ValueError, TypeError):
        pass
    raise RefusalError("Unexpected Podman container identity")


def adapter(folder: Path, plan: Plan) -> str:
    # Use the same installed Python package, even when called from a project
    # with its own Python modules, shell environment or virtualenv.
    cmd = shlex.join([sys.executable, "-I", "-m", __name__, str(folder)])
    if plan.image:
        (folder / "image").touch()
    path = folder / "podman"
    path.write_text(f'#!/bin/sh\nexec {cmd} "$@"\n')
    path.chmod(0o700)
    (folder / "plan").write_text(
        json.dumps([str(plan.project), plan.mounts, plan.image])
    )
    return str(path)


def _inspect_before_start(folder: Path, cid: str) -> None:
    project, mounts, image = json.loads((folder / "plan").read_text())
    file = folder / "devcontainer.json"
    plan = Plan(
        Path(project), file, b"", json.loads(file.read_text()), tuple(mounts), image
    )
    check_inspection(plan, [inspect(cid, plan.identity)])


def wait_ready(cid: str, timeout: int = 300) -> None:
    # One bounded exec. Podman ends it if startup fails and PID 1 exits.
    try:
        podman(
            "exec",
            cid,
            "/bin/sh",
            "-ec",
            r"""
ns=$(readlink /proc/self/ns/pid)
test -n "$ns"
ticks=$(awk '{print $22}' /proc/1/stat)
case "$ticks" in ""|*[!0-9]*) exit 1;; esac
remaining=$1
until [ "$(cat /proc/1/comm)" = tini ] &&
    printf '%s %s\n' "$ns" "$ticks" | cmp -s - /run/t3-sandbox-ready; do
    test "$remaining" -gt 0
    remaining=$((remaining - 1))
    sleep 0.2
done
""",
            "ready",
            str(timeout * 5),
            timeout=timeout,
        )
    except RefusalError as error:
        raise RefusalError(
            f"Image startup failed or timed out waiting for readiness ({timeout}s). "
            "Check the local image version and namespace setup."
        ) from error


def guarded(folder: Path, args: list[str]) -> list[str]:
    command = args[0]
    image = (folder / "image").exists()
    if image and command == "pull":
        raise RefusalError("Cannot pull a local development image")
    checked = folder / "checked"
    if args[: len(RUN)] == RUN and not checked.exists():
        # Keep the CLI's mounts, labels, shell trampoline and image command.
        # The CLI listens for a start event and expects this process to attach.
        (folder / "create").touch()
        cid = container_id(
            podman(
                "create",
                "--cidfile",
                str(folder / "created"),
                *args[len(RUN) :],
                timeout=600,
            )
        )
        _inspect_before_start(folder, cid)
        checked.write_text(cid)
        (folder / "start").touch()
        return ["start", "--attach", "--sig-proxy=false", cid]
    if command in ("exec", "start"):
        cid = container_id(checked.read_text())
        if args == ["start", cid]:
            # initializeCommand may have changed bind sources since preflight.
            _inspect_before_start(folder, cid)
            (folder / "start").touch()
            return args
        if args[:2] == ["exec", "-i"]:
            i = 3 if args[2:3] == ["-t"] else 2
            while i < len(args) and args[i] in ("-u", "-e", "-w"):
                i += 2
            if i < len(args) and args[i] == cid:
                if image and not (folder / "exec").exists():
                    wait_ready(cid)
                (folder / "exec").touch()
                return args
    if command == "build" and not (folder / "build-approved").exists():
        raise RefusalError("Unexpected build without approval")
    if command in ("build", "pull"):
        (folder / command).touch()
        return args
    if command in ("-v", "version", "ps", "inspect", "events", "info"):
        return args
    if args == ["buildx", "version"]:
        return args
    raise RefusalError("Unexpected devcontainer CLI invocation")


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    try:
        arguments = guarded(folder, sys.argv[2:])
        if arguments[0] == "events" or arguments[:2] == ["start", "--attach"]:
            # Linux delivers SIGKILL only to this client when the CLI exits.
            # It cannot be proxied into the container. Check after arming to
            # catch a CLI that already exited, without ever signalling a saved PID.
            pr_set_pdeathsig = 1
            if ctypes.CDLL(None).prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0):
                raise RefusalError("Cannot bind Podman client lifetime to the CLI")
            if str(os.getppid()) != os.environ.get("T3_SANDBOX_UP_PID"):
                raise RefusalError("Podman client lost its devcontainer CLI parent")
    except RefusalError as error:
        (folder / "refusal").write_text(str(error))
        sys.exit(1)
    os.execvp("podman", ["podman", *arguments])
