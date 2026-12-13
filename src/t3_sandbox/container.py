"""Provision one project's devcontainer. No shell or T3 server is started."""

import fcntl
import json
import os
import shutil
import signal
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from .approval import approve, fingerprint
from .config import LOGIN, Plan, RefusalError, project_key, read_config
from .engine import LABEL, adapter, container_id, inspect, podman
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
    )
    # The installer may preserve an older binary after a failed download.
    if not available(f"({READY}) || exit 1"):
        raise RefusalError("Pinned sandbox or T3 Code installation incomplete")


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


def _up(cli: list[str], plan: Plan, folder: Path, timeout: float) -> Container:
    override = folder / "devcontainer.json"
    override.write_text(json.dumps(plan.override))
    lockfile = plan.file.with_name(
        plan.file.name.replace("devcontainer.", "devcontainer-lock.")
    )
    args = [
        *cli,
        "up",
        "--docker-path",
        adapter(folder, plan),
        "--workspace-folder",
        str(plan.project),
        "--config",
        str(plan.file),
        "--override-config",
        str(override),
        "--id-label",
        f"{LABEL}={plan.project}",
        "--buildkit",
        "never",
        "--update-remote-user-uid-default",
        "never",
        "--frozen-lockfile" if lockfile.exists() else "--no-lockfile",
    ]
    # An attached start or events watcher can inherit the output descriptors.
    # Don't wait for EOF from them or let them survive an interrupted up.
    with TemporaryFile() as out:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            status = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RefusalError("Devcontainer startup timed out") from None
        finally:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        if (folder / "refusal").exists():
            raise RefusalError((folder / "refusal").read_text())
        out.seek(0)
        try:
            result = json.loads(out.read().splitlines()[-1])
            if status or result["outcome"] != "success":
                raise RefusalError("Devcontainer build, inspection or startup failed")
            cid = container_id(result["containerId"])
            workspace = result["remoteWorkspaceFolder"]
            if (
                result["remoteUser"] not in ("root", "0")
                or not isinstance(workspace, str)
                or not workspace.startswith("/")
                or cid != (folder / "checked").read_text()
            ):
                raise RefusalError("Unexpected devcontainer result")
            return Container(cid, workspace)
        except (KeyError, TypeError, IndexError, json.JSONDecodeError, OSError):
            raise RefusalError("Invalid devcontainer startup result") from None


def _launch(
    plan: Plan, cli: list[str], folder: Path, recreate: bool, timeout: float
) -> Container:
    project = plan.project
    digest = fingerprint(plan)
    existing = podman("ps", "-aq", "--no-trunc", "--filter", f"label={LABEL}={project}")
    cid = container_id(existing) if existing else None
    building = any(plan.override.get(k) for k in ("dockerFile", "build", "features"))
    approve(plan, building=building)
    if building:
        (folder / "build-approved").touch()
    if fingerprint(plan) != digest:
        raise RefusalError("Devcontainer changed during launch")
    login = next(m["source"] for m in plan.mounts if m["target"] == LOGIN)
    Path(login).mkdir(mode=0o700, parents=True, exist_ok=True)
    record = folder.parent / (project_key(project) + ".container")
    stopped = False
    if cid:
        data = inspect(cid, project)
        if not record.is_file() or record.read_text().splitlines()[:1] != [cid]:
            raise RefusalError("Unrecognised container. Check project labels")
        if recreate:
            podman("rm", "-f", "-t", "5", cid)
        else:
            if record.read_text() != f"{cid}\n{digest}":
                raise RefusalError("Devcontainer changed. Recreate it to apply changes")
            check_inspection(plan, [data])
            stopped = not data["State"]["Running"]
            (folder / "checked").write_text(cid)
    try:
        container = _up(cli, plan, folder, timeout)
        check_inspection(plan, [inspect(container.id, project)])
        _install(container.id)
        _identity(container.id, project)
        (folder / "record").write_text(f"{container.id}\n{digest}")
        (folder / "record").replace(record)
        return container
    except BaseException:
        created = folder / "created"
        if created.exists():
            new = container_id(created.read_text().strip())
            inspect(new, project)
            podman("rm", "-f", "-t", "5", new)
        elif cid and stopped:
            podman("stop", "-t", "5", cid)
        raise


def provision(
    project: Path, *, recreate: bool = False, timeout: float = 1200
) -> Container:
    """Run the approved lifecycle and return the ready container and workspace."""
    if (
        os.getuid() == 0
        or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true"
    ):
        raise RefusalError("Run as an ordinary user with rootless Podman")
    project = project.resolve(strict=True)
    state = (Path.home() / ".local/state/t3-sandbox/approvals").resolve()
    if state.is_relative_to(project):
        raise RefusalError("Approval directory must be outside the project")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / (project_key(project) + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefusalError("Project is already being provisioned") from None
        with TemporaryDirectory(dir=state) as directory:
            folder = Path(directory)
            cli = devcontainer(folder)
            return _launch(read_config(project, cli), cli, folder, recreate, timeout)
