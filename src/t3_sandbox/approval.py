"""Host-side approval for a validated devcontainer plan."""

import hashlib
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TextIO

from .config import Plan, RefusalError, project_key


def fingerprint(plan: Plan) -> str:
    config = plan.override
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
    files = {plan.file}
    folder = plan.project / ".devcontainer"
    if folder.exists():
        if folder.is_symlink():
            raise RefusalError("Symlinked devcontainer folder")
        for root, dirs, names in os.walk(folder, onerror=_unreadable):
            if any((Path(root) / d).is_symlink() for d in dirs):
                raise RefusalError("Symlinked devcontainer folder")
            files.update(Path(root) / name for name in names)
    if name := config.get("build", {}).get("dockerfile") or config.get("dockerFile"):
        files.add(plan.file.parent / name)
    for path in sorted(files):
        if path.is_symlink() or not path.is_file():
            raise RefusalError("Expected a regular devcontainer file or Dockerfile")
        with path.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        digest.update(json.dumps([str(path), path.stat().st_mode, checksum]).encode())
    return digest.hexdigest()


def _unreadable(error: OSError) -> None:
    raise RefusalError("Cannot read devcontainer directory") from error


def approve(
    plan: Plan,
    *,
    state: Path | None = None,
    terminal: TextIO | None = None,
    output: TextIO | None = None,
) -> None:
    """Fail closed on decline or missing terminal. Store only approval digests."""
    state = (state or Path.home() / ".local/state/t3-sandbox/approvals").resolve()
    if state.is_relative_to(plan.project) or any(
        m["type"] == "bind"
        and (
            state.is_relative_to(m["source"]) or Path(m["source"]).is_relative_to(state)
        )
        for m in plan.mounts
    ):
        raise RefusalError("Approval directory must be outside the project and binds")
    record = state / project_key(plan.project)
    if record.is_symlink():
        raise RefusalError("Invalid approval record")
    digest = fingerprint(plan)
    host_command = "initializeCommand" in plan.override
    if not host_command and record.is_file():
        previous = record.read_text()
        if previous == digest:
            return
        if previous == "declined " + digest:
            raise RefusalError(f"Previously declined. Remove {record} to ask again")
    terminal = terminal or sys.stdin
    if terminal is None or not terminal.isatty():
        raise RefusalError("Approval requires a terminal")
    output = output or sys.stderr
    print(f"Review {ascii(str(plan.file))}", file=output)
    if host_command:
        # Show the common DLS setup without echoing arbitrary shell text or secrets.
        command = plan.override["initializeCommand"]
        login_dir = Path.home() / ".config/terminal-config"
        if command == f"mkdir -p {login_dir}":
            print(ascii(command), file=output)
        print(
            "Runs initializeCommand ON THE HOST every launch. "
            "Review it in the file above (resolved values hidden).",
            file=output,
        )
    for mount in plan.mounts:
        print(
            f"{mount['type']} {ascii(mount['source'])} -> {ascii(mount['target'])}",
            file=output,
        )
    print("Podman", *plan.override["runArgs"], file=output)
    print("Use this devcontainer? [y/N] ", end="", flush=True, file=output)
    answer = terminal.readline().strip().lower()
    if fingerprint(plan) != digest:
        raise RefusalError("Devcontainer changed during approval")
    accepted = answer in ("y", "yes")
    if not host_command and (accepted or answer in ("n", "no")):
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=state, delete=False, mode="w") as temp:
            temp.write(digest if accepted else "declined " + digest)
        Path(temp.name).replace(record)
    if not accepted:
        raise RefusalError("Devcontainer declined")
