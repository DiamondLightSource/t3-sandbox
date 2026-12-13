"""Podman adapter for devcontainer up. Only an inspected ID can start or exec."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from .config import Config, Plan, RefusalError
from .inspection import check_inspection

LABEL = "io.diamondlightsource.t3-sandbox.project"
RUN = ["run", "--sig-proxy=false", "-a", "STDOUT", "-a", "STDERR"]


def podman(*args: str, timeout: int = 60, optional: bool = False) -> str | None:
    try:
        result = subprocess.run(
            ["podman", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        if optional and result.returncode == 1:
            return None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    raise RefusalError(f"Podman {args[0]} failed or timed out")


def container_id(value: str | None) -> str:
    if not value or not re.fullmatch("[0-9a-f]{64}", value):
        raise RefusalError("Expected one full Podman container ID")
    return value


def inspect(cid: str, project: Path) -> Config:
    try:
        (data,) = json.loads(podman("container", "inspect", container_id(cid)) or "")
        if data["Id"] == cid and data["Config"]["Labels"][LABEL] == str(project):
            return data
    except (KeyError, ValueError, TypeError):
        pass
    raise RefusalError("Unexpected Podman container identity")


def adapter(folder: Path, plan: Plan) -> str:
    # Use the same installed Python package, even when called from a project
    # with its own Python modules, shell environment or virtualenv.
    cmd = shlex.join([sys.executable, "-I", "-m", __name__, str(folder)])
    path = folder / "podman"
    path.write_text(f'#!/bin/sh\nexec {cmd} "$@"\n')
    path.chmod(0o700)
    (folder / "plan").write_text(json.dumps([str(plan.project), plan.mounts]))
    return str(path)


def _inspect_before_start(folder: Path, cid: str) -> None:
    project, mounts = json.loads((folder / "plan").read_text())
    file = folder / "devcontainer.json"
    plan = Plan(Path(project), file, b"", json.loads(file.read_text()), tuple(mounts))
    try:
        check_inspection(plan, [inspect(cid, plan.project)])
    except RefusalError as error:
        (folder / "refusal").write_text(str(error))
        raise


def guarded(folder: Path, args: list[str]) -> list[str]:
    command = args[0]
    checked = folder / "checked"
    if args[: len(RUN)] == RUN and not checked.exists():
        # Keep the CLI's mounts, labels, shell trampoline and image command.
        # The CLI listens for a start event and expects this process to attach.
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
        return ["start", "--attach", "--sig-proxy=false", cid]
    if command in ("exec", "start"):
        cid = container_id(checked.read_text())
        if args == ["start", cid]:
            # initializeCommand may have changed bind sources since preflight.
            _inspect_before_start(folder, cid)
            return args
        if args[:2] == ["exec", "-i"]:
            i = 2
            while i < len(args) and args[i] in ("-u", "-e", "-w"):
                i += 2
            if i < len(args) and args[i] == cid:
                return args
    if command == "build" and (folder / "build-approved").exists():
        return args
    if command in ("-v", "version", "ps", "inspect", "events", "pull", "info"):
        return args
    if args == ["buildx", "version"]:
        return args
    raise RefusalError("Unexpected devcontainer CLI invocation")


if __name__ == "__main__":
    arguments = guarded(Path(sys.argv[1]), sys.argv[2:])
    os.execvp("podman", ["podman", *arguments])
