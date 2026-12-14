"""Host-side approval for a validated devcontainer plan."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, TextIO, cast

from .config import Config, Plan, RefusalError, project_key


class DeclinedError(RefusalError):
    """User opted out of this project configuration."""


def ask(question: str, output: TextIO) -> None:
    """Set a question apart from the output above it."""
    print("\n\n" + question, end="", flush=True, file=output)


def fingerprint(plan: Plan) -> str:
    config = plan.override
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
    if plan.image:
        return digest.hexdigest()
    files = {plan.file}
    if plan.lockfile.is_symlink() or plan.lockfile.exists():
        files.add(plan.lockfile)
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
        if path == plan.file and checksum != plan.source_hash.hex():
            raise RefusalError("Devcontainer changed during review. Read it again")
        digest.update(json.dumps([str(path), path.stat().st_mode, checksum]).encode())
    return digest.hexdigest()


def _unreadable(error: OSError) -> None:
    raise RefusalError("Cannot read devcontainer directory") from error


def _commands(command: Any, output: TextIO) -> None:
    """Describe the form without printing substituted values or shell arguments."""
    if isinstance(command, dict):
        for child in cast(Config, command).values():
            _commands(child, output)
        return
    if isinstance(command, str):
        # Only a single simple invocation. Never infer a shell program's effects.
        if not re.fullmatch(r"[a-zA-Z0-9_./:+ -]+", command):
            print(
                "  Complex shell command hidden. Review the source above.", file=output
            )
            return
        words = command.split()
        kind = "shell"
    elif isinstance(command, list):
        words = cast(list[str], command)
        kind = "argv"
    else:
        raise RefusalError("Invalid initializeCommand")
    known = "sh bash env mkdir python python3 git curl wget make cp chmod node npm uv"
    if words and words[0] in known.split():
        print(f"  {kind} {words[0]} …", file=output)
    else:
        print(f"  Unknown {kind} command hidden. Review the source above.", file=output)


def _name(reference: str) -> str:
    """Show registry names without tags, digests, URL credentials or queries."""
    match = re.fullmatch(
        r"([a-z0-9][a-z0-9._/-]*)(?::[\w.-]+)?(?:@sha256:[a-f0-9]{64})?", reference
    )
    return match[1] if match else "<redacted>"


def _show_inputs(plan: Plan, output: TextIO) -> None:
    config = plan.override
    if image := config.get("image"):
        print("Image", _name(image), file=output)
    hooks = [
        key
        for key in (
            "onCreateCommand",
            "updateContentCommand",
            "postCreateCommand",
            "postStartCommand",
            "postAttachCommand",
        )
        if key in config
    ]
    if hooks:
        print("Lifecycle hooks", *hooks, file=output)
    print(
        "Project, image and Feature hooks can run automatically as root outside "
        "the jail, including scripts outside the approval fingerprint.",
        file=output,
    )
    if config.get("features") or plan.lockfile.exists():
        print(
            "Feature lockfile",
            "frozen" if plan.lockfile.exists() else "absent",
            "— transitive Features may also run.",
            file=output,
        )
    for feature in config.get("features", {}):
        name = ascii(feature) if feature.startswith("./") else _name(feature)
        print("Feature", name, file=output)
    build: Config = config.get("build", {})
    if name := build.get("dockerfile") or config.get("dockerFile"):
        dockerfile = (plan.file.parent / name).resolve()
        context = (
            config.get("context") if "dockerFile" in config else build.get("context")
        )
        folder = (
            (plan.file.parent / context).resolve() if context else dockerfile.parent
        )
        print("Dockerfile", ascii(str(dockerfile)), file=output)
        print("Build context", ascii(str(folder)), file=output)
    for label, values in (
        ("Build args", build.get("args")),
        ("containerEnv", config.get("containerEnv")),
        ("remoteEnv", config.get("remoteEnv")),
    ):
        if values:
            print(label, *map(ascii, sorted(values)), file=output)


def check_launcher(source: Path) -> None:
    """Protect both editable source and the interpreter environment."""
    # A venv can use a base interpreter installed in another writable tree.
    # A system prefix like /usr need not exclude every bind below it.
    base = Path(sys.base_prefix)
    for path in (
        Path(__file__).parent,
        Path(sys.prefix),
        Path(os.__file__).parent,
        Path(sys.executable).resolve().parent,
        base,
    ):
        for location in (path.absolute(), path.resolve()):
            if location.is_relative_to(source) or (
                path != base and source.is_relative_to(location)
            ):
                raise RefusalError(
                    "Install t3-sandbox and its Python environment outside "
                    "the project and all writable binds"
                )


def approve(
    plan: Plan,
    *,
    state: Path | None = None,
    building: bool = False,
    terminal: TextIO | None = None,
    output: TextIO | None = None,
) -> None:
    """Fail closed on decline or missing terminal. Store only approval digests."""
    check_launcher(plan.project)
    for mount in plan.mounts:
        if mount["type"] == "bind":
            check_launcher(Path(mount["source"]))
    state = (state or Path.home() / ".local/state/t3-sandbox/approvals").resolve()
    if state.is_relative_to(plan.project) or any(
        m["type"] == "bind"
        and (
            state.is_relative_to(m["source"]) or Path(m["source"]).is_relative_to(state)
        )
        for m in plan.mounts
    ):
        raise RefusalError("Approval directory must be outside the project and binds")
    if plan.image:
        return
    record = state / project_key(plan.project)
    if record.is_symlink():
        raise RefusalError("Invalid approval record")
    digest = fingerprint(plan)
    host_command = "initializeCommand" in plan.override
    previous = record.read_text() if record.is_file() else ""
    if previous and not host_command:
        if hashlib.sha256(plan.file.read_bytes()).digest() != plan.source_hash:
            raise RefusalError("Devcontainer changed during review. Read it again")
        if previous == digest and not building:
            return
        if previous == "declined " + digest:
            raise DeclinedError(f"Previously declined. Remove {record} to ask again")
    terminal = terminal or sys.stdin
    if terminal is None or not terminal.isatty():
        raise RefusalError("Approval requires a terminal")
    output = output or sys.stderr
    if output is None:
        raise RefusalError("Cannot display approval prompt")
    status = "NEW" if not previous else "UNCHANGED" if previous == digest else "CHANGED"
    print(f"{status} configuration — review {ascii(str(plan.file))}", file=output)
    if host_command:
        print(
            "Runs initializeCommand ON THE HOST every launch. "
            "Review it in the file above (resolved values hidden). "
            "External scripts are not checked. Read them before approving.",
            file=output,
        )
        _commands(plan.override["initializeCommand"], output)
    if building:
        print(
            "Allow Podman to build on the host before inspection, including "
            "Dockerfile commands, Features and access to the build context.",
            file=output,
        )
    _show_inputs(plan, output)
    for mount in plan.mounts:
        mode = " (read-only)" if mount.get("readonly") else ""
        print(
            f"{mount['type']} {ascii(mount['source'])} -> {ascii(mount['target'])}"
            + mode,
            file=output,
        )
    if (plan.project / ".devcontainer/claude-sandbox.conf").is_file():
        print(
            "Project claude-sandbox.conf replaces the sandbox's jail policy, "
            "including write grants and allowed IPs.",
            file=output,
        )
    print("Podman", *plan.override["runArgs"], file=output)
    ask("Use this devcontainer? [y/N] ", output)
    response = terminal.readline()
    if not response:
        raise RefusalError("Approval cancelled")
    answer = response.strip().lower()
    if fingerprint(plan) != digest:
        raise RefusalError("Devcontainer changed during approval")
    accepted = answer in ("y", "yes")
    # Declining a rebuild leaves an existing approval for reuse intact.
    if accepted or (not host_command and previous != digest and answer in ("n", "no")):
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=state, delete=False, mode="w") as temp:
            temp.write(digest if accepted else "declined " + digest)
        Path(temp.name).replace(record)
    if not accepted:
        if answer in ("", "n", "no"):
            raise DeclinedError("Devcontainer declined")
        raise RefusalError("Devcontainer declined")
