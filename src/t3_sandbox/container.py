"""Provision one project's devcontainer. No shell or T3 server is started."""

import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from types import FrameType

from .approval import approve, check_launcher, fingerprint
from .config import (
    LOGIN,
    Config,
    LaunchInterruptedError,
    Plan,
    RefusalError,
    project_key,
    read_config,
)
from .engine import LABEL, adapter, container_id, inspect, podman, wait_ready
from .image import image_plan
from .inspection import check_inspection
from .tools import devcontainer

SANDBOX = "5.4.0b4"
T3 = "0.1.16"
READY = f"""
cd /usr/libexec/claude-sandbox &&
test "$(cat version)" = 5.4.0-beta.4 &&
test "$(cat t3-dist/.sandbox-version)" = {T3} &&
test -x t3-dist/t3 && test -x t3-run && test -r /etc/t3code/policy.json &&
command -v t3 && command -v claude-sandbox
"""


@dataclass(frozen=True)
class Container:
    id: str
    workspace: str
    override: Config = field(default_factory=Config, repr=False, compare=False)
    attach: list[object] = field(
        default_factory=list[object], repr=False, compare=False
    )
    image: bool = False


def _reuse_key(plan: Plan) -> str:
    """Only commit inputs seen before hooks run. Approval covers more files."""
    config = plan.override.copy()
    config.pop("remoteEnv", None)  # Applied by the CLI for each session.
    digest = hashlib.sha256(
        json.dumps(
            [None if plan.image else str(plan.file), config], sort_keys=True
        ).encode()
    )
    if name := config.get("build", {}).get("dockerfile") or config.get("dockerFile"):
        with (plan.file.parent / name).open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


@contextmanager
def interrupts(action: str) -> Generator[None, None, None]:
    """Unwind through the process group and container cleanup on terminal loss."""
    interrupted = False

    def stop(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise LaunchInterruptedError(
                f"{action} interrupted by {signal.Signals(signum).name}"
            )

    signals = (signal.SIGHUP, signal.SIGTERM)
    previous = {sig: signal.getsignal(sig) for sig in signals}
    try:
        for sig in signals:
            signal.signal(sig, stop)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _install(cid: str) -> None:
    def available(script: str) -> bool:
        return podman("exec", cid, "sh", "-c", script, optional=True) is not None

    if available(f"({READY}) || exit 1"):
        return
    if not available("command -v apt-get || exit 1"):
        raise RefusalError("Expected a Debian or Ubuntu devcontainer with apt-get")
    if not available("command -v uvx || exit 1"):
        for tool in ("uv", "uvx"):
            source = shutil.which(tool)
            if not source:
                raise RefusalError(f"Missing host {tool}")
            podman("cp", str(Path(source).resolve()), f"{cid}:/usr/local/bin/{tool}")
    try:
        podman(
            "exec",
            "-e",
            "WITH_T3=1",
            "-e",
            f"T3_VERSION={T3}",
            cid,
            "uvx",
            f"claude-sandbox@{SANDBOX}",
            "install",
            timeout=900,
            show=True,
            action=f"Installing claude-sandbox {SANDBOX} and T3 Code {T3}",
        )
    except RefusalError as error:
        raise RefusalError(
            f"{error}. Check container access to apt repositories, PyPI and "
            "GitHub releases, and available disk space."
        ) from None
    # The installer may preserve an older binary after a failed download.
    if not available(f"({READY}) || exit 1"):
        raise RefusalError(
            "Pinned sandbox or T3 Code installation incomplete. Check GitHub "
            "release access and the installed T3 binary and managed policy."
        )


def _project_conf(cid: str, project: Path) -> None:
    # The installer writes the conf bundled in its wheel over any project
    # conf a lifecycle hook installed. Copy it on every launch so approved
    # edits apply on reuse. The approval fingerprint covers this file.
    conf = project / ".devcontainer/claude-sandbox.conf"
    if conf.is_symlink() or not conf.is_file():
        return
    podman("cp", str(conf), f"{cid}:/etc/claude-sandbox.conf")
    podman("exec", cid, "chmod", "0644", "/etc/claude-sandbox.conf")


def _identity(cid: str, project: Path) -> None:
    if not shutil.which("git"):
        return
    for key in ("user.name", "user.email"):
        args = ("exec", cid, "git", "config", "--global", key)
        if podman(*args, optional=True) is None:
            try:
                value = subprocess.run(
                    ["git", "-C", str(project), "config", "--get", key],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except (subprocess.SubprocessError, OSError, UnicodeError):
                raise RefusalError("Cannot read Git identity") from None
            if value.returncode == 0 and value.stdout.strip():
                podman(*args, value.stdout.strip())


def _phase(folder: Path) -> str:
    # Only display fixed stage names, never CLI diagnostics or hook output.
    for marker, phase in (
        ("exec", "container setup or lifecycle hooks"),
        ("start", "container start"),
        ("create", "container creation or inspection"),
        ("build", "image build"),
        ("pull", "image pull"),
    ):
        if (folder / marker).exists():
            return phase
    return "CLI initialization or initializeCommand"


def _hint(folder: Path, report: bytes) -> str:
    # Match known CLI messages, never interpolate the report or its arguments.
    if b"Lockfile does not" in report:
        return "Review the Feature versions and regenerate the project lockfile."
    # Earlier failures may quote metadata containing every configured hook.
    if (folder / "exec").exists():
        for hook in (
            "onCreateCommand",
            "updateContentCommand",
            "postCreateCommand",
            "postStartCommand",
        ):
            if hook.encode() in report:
                return (
                    f"Check {hook} and its scripts for errors or interactive prompts."
                )
        return "Check setup scripts for missing tools and interactive prompts."
    if (folder / "start").exists():
        return "Check the image entrypoint and whether the container stays running."
    if (folder / "create").exists():
        return "Check bind sources, device access and rootless Podman configuration."
    if (folder / "build").exists():
        return "Check the Dockerfile, build context, build arguments and Features."
    if (folder / "pull").exists():
        return "Check the image name and registry access."
    return "Check initializeCommand, Feature resolution and rootless Podman setup."


# Best effort: resolved values, such as container environment settings, may
# contain secrets. Keep the program and subcommand of each logged command,
# cut ENV steps and Podman's parse errors, and drop the configuration a build
# echoes as a label.
_COMMAND = re.compile(
    rb"((?:Run|Run in container|Command failed): (?:\S+ ?){0,2}"
    rb"|STEP \d+/\d+: ENV |Original:|LABEL devcontainer\.metadata=).*"
)


class _Relay:
    """Copy CLI progress to the terminal line by line, without resolved values."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.partial = b""
        self.ended = False
        self.hiding: bytes | None = None

    def read(self, wait: float) -> None:
        if self.ended:
            time.sleep(wait)
            return
        if not select.select([self.fd], [], [], wait)[0]:
            return
        chunk = os.read(self.fd, 65536)
        self.ended = not chunk
        *lines, self.partial = (self.partial + chunk).split(b"\n")
        for line in lines:
            self.show(line + b"\n")

    def show(self, line: bytes) -> None:
        # A failed command's message continues over lines until its stack
        # trace or the next CLI log line. Feature options end at a rule or log line.
        if self.hiding == b"failed" and not (
            line.startswith(b"    at ") or re.match(rb"\[\d{4}-\d\d-\d\dT", line)
        ):
            return
        if self.hiding == b"options" and not re.match(
            rb"(?:\[\S+\] )?===|\[\d{4}-\d\d-\d\dT", line
        ):
            return
        self.hiding = None
        if b"Command failed: " in line:
            self.hiding = b"failed"
        elif re.match(rb"(?:\[\S+\] )?Options\s*:\s*$", line):
            self.hiding = b"options"
            line = line.rstrip() + b" (hidden)\n"
        with suppress(OSError):
            os.write(2, _COMMAND.sub(rb"\1...", line, count=1))

    def flush(self) -> None:
        if self.partial:
            self.show(self.partial + b"\n")
            self.partial = b""


@contextmanager
def _cli_session(
    args: list[str], out: int, folder: Path, timeout: float
) -> Generator[int, None, None]:
    # exec keeps the shell's PID. The adapter checks its parent even when a
    # pseudo-terminal puts it in a separate session.
    try:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", 'export T3_SANDBOX_UP_PID=$$; exec "$@"', "up", *args],
            stdin=subprocess.DEVNULL,
            cwd=folder if (folder / "image").exists() else None,
            stdout=out,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        raise RefusalError("Cannot start devcontainer CLI") from None
    assert proc.stderr
    relay = _Relay(proc.stderr.fileno())
    try:
        # Keep the session leader unreaped through result validation. Its PID
        # cannot be reused for an unrelated process group during cleanup.
        deadline = time.monotonic() + timeout
        while True:
            status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            if status is not None:
                break
            if time.monotonic() >= deadline:
                raise RefusalError(
                    f"Devcontainer timed out after {timeout}s during {_phase(folder)}. "
                    f"{_hint(folder, b'')}"
                )
            relay.read(0.05)
        # Approved helpers may keep the pipe open. Stop at the CLI's exit.
        relay.read(0)
        relay.flush()
        yield status.si_status
    except ChildProcessError:
        raise RefusalError("Lost the devcontainer CLI child process") from None
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    finally:
        relay.flush()
        proc.stderr.close()
        proc.wait(timeout=5)


def _up(cli: list[str], plan: Plan, folder: Path, timeout: float) -> Container:
    override = folder / "devcontainer.json"
    override.write_text(json.dumps(plan.override))
    args = [
        *cli,
        "up",
        "--docker-path",
        adapter(folder, plan),
        "--workspace-folder",
        str(folder if plan.image else plan.project),
        "--config",
        str(plan.file),
        "--override-config",
        str(override),
        "--id-label",
        f"{LABEL}={plan.identity}",
        "--skip-post-attach",
        "--include-merged-configuration",
        "--buildkit",
        "never",
        "--update-remote-user-uid-default",
        "never",
        "--frozen-lockfile"
        if not plan.image and plan.lockfile.exists()
        else "--no-lockfile",
    ]
    # Approved helpers may retain stdout. Read the result without waiting for EOF.
    with (
        TemporaryFile() as out,
        _cli_session(args, out.fileno(), folder, timeout) as status,
    ):
        if (folder / "refusal").exists():
            reason = (folder / "refusal").read_text()
            if reason.startswith("Podman create "):
                reason += f". {_hint(folder, b'')}"
            raise RefusalError(reason)
        out.seek(0)
        report = out.read()
        if status:
            raise RefusalError(
                f"Devcontainer failed during {_phase(folder)} (exit {status}). "
                f"{_hint(folder, report)}"
            )
        try:
            result = json.loads(report.splitlines()[-1])
            if result["outcome"] != "success":
                raise RefusalError(
                    f"Devcontainer failed during {_phase(folder)}. "
                    f"{_hint(folder, report)}"
                )
            cid = container_id(result["containerId"])
            workspace = result["remoteWorkspaceFolder"]
            if (
                result["remoteUser"] not in ("root", "0")
                or not isinstance(workspace, str)
                or not workspace.startswith("/")
                or (plan.image and workspace != plan.override["workspaceFolder"])
                or cid != (folder / "checked").read_text()
            ):
                raise RefusalError("Unexpected devcontainer result")
            return Container(
                cid,
                workspace,
                plan.override,
                result.get("mergedConfiguration", {}).get("postAttachCommands", []),
                plan.image,
            )
        except (KeyError, TypeError, IndexError, json.JSONDecodeError, OSError):
            raise RefusalError("Invalid devcontainer startup result") from None


@interrupts("Provisioning")
def _launch(
    plan: Plan, cli: list[str], folder: Path, recreate: bool, timeout: float
) -> Container:
    project = plan.project
    digest = fingerprint(plan)
    existing = podman(
        "ps", "-aq", "--no-trunc", "--filter", f"label={LABEL}={plan.identity}"
    )
    cid = container_id(existing) if existing else None
    key = project_key(project, plan.image)
    record = folder.parent / (key + ".container")
    volume = f"t3-sandbox-{key}"
    if not cid and podman("ps", "-aq", "--no-trunc", "--filter", f"volume={volume}"):
        raise RefusalError(
            "Another container uses this T3 volume. "
            f"Check podman ps -a --filter volume={volume} before retrying."
        )
    building = (not cid or recreate) and any(
        plan.override.get(k) for k in ("dockerFile", "build", "features")
    )
    if cid and recreate:
        print(
            "Recreation removes the existing container and its manual installs "
            "before building. The T3 volume is kept.",
            file=sys.stderr,
        )
    approve(plan, building=building)
    if not plan.image:
        print("Using the project devcontainer (approved).", flush=True)
    if building:
        (folder / "build-approved").touch()
    reuse_key = _reuse_key(plan)
    if fingerprint(plan) != digest:
        raise RefusalError("Devcontainer changed during launch")
    login = next(m["source"] for m in plan.mounts if m["target"] == LOGIN)
    Path(login).mkdir(mode=0o700, parents=True, exist_ok=True)
    stopped = False
    if cid:
        data = inspect(cid, plan.identity)
        if not record.is_file() or record.read_text().splitlines()[:1] != [cid]:
            raise RefusalError(
                f"Unrecognised container {cid}. Check its labels and mounts with "
                f"podman container inspect {cid}. Only remove it manually after "
                "confirming ownership, then retry."
            )
        if not recreate:
            if record.read_text() != f"{cid}\n{reuse_key}":
                if plan.image:
                    # Suggest the other mount point only if it alone differs.
                    moved = plan.override["workspaceFolder"] != "/workspaces"
                    (folder / "other").mkdir()
                    other = image_plan(
                        project, folder / "other", plan.override["image"], moved
                    )
                    if record.read_text() == f"{cid}\n{_reuse_key(other)}":
                        flag = "with" if moved else "without"
                        raise RefusalError(
                            "The image container mounts the folder at "
                            f"{other.override['workspaceFolder']}. Launch {flag} "
                            "--workspaces to use it, or move it with "
                            "--image --recreate."
                        )
                    raise RefusalError(
                        "The image container was made with another image or "
                        "launcher version. Replace it with --image --recreate."
                    )
                raise RefusalError("Devcontainer changed. Recreate it to apply changes")
            check_inspection(plan, [data])
            stopped = not data["State"]["Running"]
            (folder / "checked").write_text(cid)
    if cid and recreate:
        podman("rm", "-f", "-t", "5", cid)
    # Inspection or removing the old container can take several seconds.
    if fingerprint(plan) != digest:
        raise RefusalError("Devcontainer changed before startup. Review it again")
    try:
        container = _up(cli, plan, folder, timeout)
        check_inspection(plan, [inspect(container.id, plan.identity)])
        if plan.image:
            wait_ready(container.id)
            podman(
                "exec",
                container.id,
                "sh",
                "-ec",
                READY,
                action="Checking pinned image tools",
            )
        else:
            _install(container.id)
            _project_conf(container.id, project)
        _identity(container.id, project)
        (folder / "record").write_text(f"{container.id}\n{reuse_key}")
        (folder / "record").replace(record)
        return container
    except BaseException as error:
        try:
            created = folder / "created"
            if created.exists():
                new = container_id(created.read_text().strip())
                inspect(new, plan.identity)
                podman("rm", "-f", "-t", "5", new)
            elif cid and stopped:
                podman("stop", "-t", "5", cid)
        except Exception as cleanup:
            reason = str(cleanup) if isinstance(cleanup, RefusalError) else "I/O error"
            error.add_note(
                f"Container cleanup failed ({reason}). Check podman ps -a "
                "and verify project labels before removing anything."
            )
        raise


def provision(
    project: Path,
    *,
    recreate: bool = False,
    timeout: float = 1200,
    image: bool = False,
    local_image: str | None = None,
    workspaces: bool = False,
) -> Container:
    """Run the approved lifecycle and return the ready container and workspace."""
    project = project.resolve(strict=True)
    check_launcher(project)
    if "=" in str(project):
        raise RefusalError("Project path cannot contain '=' in devcontainer CLI labels")
    if (
        os.getuid() == 0
        or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true"
    ):
        raise RefusalError("Run as an ordinary user with rootless Podman")
    state = (Path.home() / ".local/state/t3-sandbox/approvals").resolve()
    if state.is_relative_to(project):
        raise RefusalError("Approval directory must be outside the project")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / (project_key(project, image) + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefusalError("Project is already being provisioned") from None
        with TemporaryDirectory(dir=state) as directory:
            folder = Path(directory)
            if image:
                plan = image_plan(project, folder, local_image, workspaces)
                cli = devcontainer(folder)
            else:
                cli = devcontainer(folder)
                plan = read_config(project, cli)
            return _launch(plan, cli, folder, recreate, timeout)
