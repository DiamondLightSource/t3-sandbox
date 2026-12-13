# pyright: reportPrivateUsage=false

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from t3_sandbox import container, engine, tools
from t3_sandbox.approval import approve
from t3_sandbox.config import Config, Plan, RefusalError, prepare, project_key


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


CID = "a" * 64


@pytest.fixture
def plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Plan:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    project = tmp_path / "project"
    project.mkdir()
    file = project / ".devcontainer.json"
    file.write_text('{"image":"example"}')
    return prepare(project, file, json.loads(file.read_text()))


def test_build_approval(plan: Plan) -> None:
    output = StringIO()
    approve(plan, building=True, output=output)
    assert output.getvalue().startswith("NEW")
    with pytest.raises(RefusalError, match="terminal"):
        approve(plan, building=True, terminal=StringIO())
    output = StringIO()
    with pytest.raises(RefusalError, match="declined"):
        approve(plan, building=True, terminal=Terminal("no"), output=output)
    assert output.getvalue().startswith("UNCHANGED")
    with pytest.raises(RefusalError, match="Previously declined"):
        approve(plan, building=True, terminal=Terminal("yes"))


def test_gate(plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine.adapter(tmp_path, plan)
    (tmp_path / "devcontainer.json").write_text(json.dumps(plan.override))
    calls: list[tuple[str, ...]] = []

    def create(*args: str, timeout: int) -> str:
        calls.append(args)
        return CID

    def inspect(cid: str, project: Path) -> Config:
        assert cid == CID and project == plan.project
        return {"Config": {"User": "dev"}, "HostConfig": {}}

    monkeypatch.setattr(engine, "podman", create)
    monkeypatch.setattr(engine, "inspect", inspect)
    run = [*engine.RUN, "--entrypoint", "/bin/sh", "image", "-c", "project code"]
    with pytest.raises(RefusalError, match="root"):
        engine.guarded(tmp_path, run)
    assert calls == [("create", "--cidfile", str(tmp_path / "created"), *run[6:])]
    assert not (tmp_path / "checked").exists()

    def allow(approved: Plan, data: list[Config]) -> None:
        assert approved.mounts == plan.mounts
        assert data == [inspect(CID, plan.project)]

    monkeypatch.setattr(engine, "check_inspection", allow)
    assert engine.guarded(tmp_path, run) == [
        "start",
        "--attach",
        "--sig-proxy=false",
        CID,
    ]
    assert (tmp_path / "checked").read_text() == CID
    for args in (
        run,
        ["start", "other"],
        ["exec", "-i", "other", CID],
        ["exec", "-i", "-t", "-u", "root", "other", CID],
        ["rm", CID],
        ["build", "."],
    ):
        with pytest.raises(RefusalError):
            engine.guarded(tmp_path, args)
    for args in (
        ["start", CID],
        ["exec", "-i", "-u", "root", CID, "/bin/sh"],
        ["exec", "-i", "-t", "-u", "root", "-w", "/", CID, "/bin/sh"],
    ):
        assert engine.guarded(tmp_path, args) == args


@pytest.mark.parametrize("success", [True, False])
def test_up_child_lifetimes(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, success: bool
) -> None:
    # Each child holds a lock until it dies. Only the approved helper should
    # outlive a successful CLI. Neither may survive a rejected CLI result.
    tools = tmp_path / "bin"
    tools.mkdir()
    podman = tools / "podman"
    podman.write_text("""#!/usr/bin/env python3
import fcntl, pathlib, sys, time
root = pathlib.Path(__file__).parent.parent
with (root / sys.argv[1]).open("w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    (root / (sys.argv[1] + ".ready")).touch()
    for _ in range(500):
        if (root / "release").exists():
            break
        time.sleep(0.02)
""")
    podman.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    script = f"""
import json, pathlib, subprocess, sys, time
adapter = sys.argv[sys.argv.index("--docker-path") + 1]
root = pathlib.Path(adapter).parent
(root / "checked").write_text({CID!r})
subprocess.Popen(["podman", "helper"])
subprocess.Popen([adapter, "events"])
while not all((root / (name + ".ready")).exists() for name in ("helper", "events")):
    time.sleep(0.01)
print(json.dumps(dict(outcome="success", containerId={CID!r}, remoteUser="root",
                      remoteWorkspaceFolder={"/project" if success else ""!r})))
"""
    cli = [sys.executable, "-c", script]
    try:
        if success:
            assert container._up(cli, plan, tmp_path, 5).id == CID
        else:
            with pytest.raises(RefusalError, match="Unexpected devcontainer result"):
                container._up(cli, plan, tmp_path, 5)
        for name in ("events", "helper"):
            with (tmp_path / name).open() as lock:
                if success and name == "helper":
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    _wait_unlocked(lock.fileno())
    finally:
        (tmp_path / "release").touch()
        if (tmp_path / "helper.ready").exists():
            with (tmp_path / "helper").open() as helper:
                _wait_unlocked(helper.fileno())


def _wait_unlocked(fd: int) -> None:
    for _ in range(100):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(0.01)
    pytest.fail("Child process survived cleanup")


def test_timeout(plan: Plan, tmp_path: Path) -> None:
    with pytest.raises(RefusalError, match="timed out"):
        container._up(
            [sys.executable, "-c", "import time; time.sleep(30)"], plan, tmp_path, 0.1
        )


@pytest.mark.parametrize(
    "existing", ["foreign", "running", "stopped", "new", "cleanup"]
)
def test_failed_launch(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    folder = tmp_path / "private"
    folder.mkdir()
    changes: list[tuple[str, ...]] = []

    def podman(*args: str) -> str:
        if args[0] == "ps":
            return "" if existing in ("new", "cleanup") else CID
        changes.append(args)
        if existing == "cleanup":
            raise RefusalError("Podman rm timed out")
        return ""

    def inspect(cid: str, project: Path) -> Config:
        return {"State": {"Running": existing == "running"}}

    def fail(*args: object) -> None:
        if existing in ("new", "cleanup"):
            (folder / "created").write_text(CID)
        else:
            assert (folder / "checked").read_text() == CID
        raise RefusalError("failed")

    if existing != "foreign":
        (tmp_path / (project_key(plan.project) + ".container")).write_text(
            f"{CID}\n{container._reuse_key(plan)}"
        )
    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)

    def checked(*args: object) -> None:
        pass

    monkeypatch.setattr(container, "check_inspection", checked)
    monkeypatch.setattr(container, "_up", fail)
    with pytest.raises(
        RefusalError,
        match=f"Unrecognised.*podman container inspect {CID}"
        if existing == "foreign"
        else "failed",
    ) as failure:
        container._launch(plan, [], folder, existing == "foreign", 10)
    if existing == "cleanup":
        assert str(failure.value) == "failed"
        assert "Podman rm timed out" in failure.value.__notes__[0]
    assert changes == {
        "cleanup": [("rm", "-f", "-t", "5", CID)],
        "new": [("rm", "-f", "-t", "5", CID)],
        "stopped": [("stop", "-t", "5", CID)],
    }.get(existing, [])


def test_install_rechecks_preserved_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[tuple[str, ...]] = []

    def podman(*args: str, **kwargs: object) -> str | None:
        commands.append(args)
        if "t3-dist" in args[-1] or "command -v uvx" in args[-1]:
            return None
        return ""

    monkeypatch.setattr(container, "podman", podman)

    def which(name: str) -> str:
        return f"/opt/{name}"

    monkeypatch.setattr(shutil, "which", which)
    with pytest.raises(RefusalError, match="incomplete"):
        container._install(CID)
    assert commands[3:6] == [
        ("cp", "/opt/uv", f"{CID}:/usr/local/bin/uv"),
        ("cp", "/opt/uvx", f"{CID}:/usr/local/bin/uvx"),
        (
            "exec",
            "-e",
            "WITH_T3=1",
            "-e",
            "T3_VERSION=0.1.16",
            CID,
            "uvx",
            "claude-sandbox@5.4.0b4",
            "install",
        ),
    ]


def test_bad_cache(plan: Plan, tmp_path: Path) -> None:
    cache = Path.home() / ".cache/t3-sandbox"
    cache.mkdir(parents=True)
    (cache / f"cli-{tools.CLI}.tgz").write_bytes(b"untrusted")
    with pytest.raises(RefusalError, match="checksum"):
        tools.devcontainer(tmp_path)


def test_reuse_and_build_approval(
    plan: Plan,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = plan.project / ".devcontainer"
    folder.mkdir()
    dockerfile = folder / "Dockerfile"
    dockerfile.write_text("FROM example")
    config: Config = {"build": {"dockerfile": ".devcontainer/Dockerfile"}}
    plan.file.write_text(json.dumps(config))
    record = tmp_path / (project_key(plan.project) + ".container")
    builds: list[bool] = []

    def podman(*args: str) -> str:
        assert args[0] in ("ps", "rm")
        return CID if record.exists() else ""

    def inspect(*args: object) -> Config:
        return {"State": {"Running": True}}

    def skip(*args: object) -> None:
        pass

    def up(
        cli: list[str], current: Plan, private: Path, timeout: float
    ) -> container.Container:
        allowed = (private / "build-approved").exists()
        builds.append(allowed)
        if not allowed:
            assert (private / "checked").read_text() == CID
            with pytest.raises(RefusalError, match="Unexpected build"):
                engine.guarded(private, ["build", "."])
        (folder / ".env").write_text("generated")
        if len(builds) == 4:
            # Never record a change made by a hook as the approved build.
            dockerfile.write_text("FROM changed")
        return container.Container(CID, "/workspaces/project")

    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)
    monkeypatch.setattr(container, "check_inspection", skip)
    monkeypatch.setattr(container, "_up", up)
    monkeypatch.setattr(container, "_install", skip)
    monkeypatch.setattr(container, "_identity", skip)

    def launch(display: str, *, recreate: bool = False, tty: bool = True) -> None:
        current = prepare(
            plan.project, plan.file, dict(config, remoteEnv={"DISPLAY": display})
        )
        monkeypatch.setattr(sys, "stdin", Terminal("yes") if tty else StringIO())
        with TemporaryDirectory(dir=tmp_path) as private:
            container._launch(current, [], Path(private), recreate, 5)

    launch(":1")
    # Generated files and session changes still invalidate approval.
    with pytest.raises(RefusalError, match="terminal"):
        launch(":1", tty=False)
    launch(":1")
    with pytest.raises(RefusalError, match="terminal"):
        launch(":2", tty=False)
    launch(":2")
    launch(":2", tty=False)
    with pytest.raises(RefusalError, match="terminal"):
        launch(":2", recreate=True, tty=False)
    with pytest.raises(RefusalError, match="Recreate"):
        launch(":2")
    launch(":2", recreate=True)
    config["containerEnv"] = {"MODE": "new"}
    plan.file.write_text(json.dumps(config))
    with pytest.raises(RefusalError, match="Recreate"):
        launch(":2")
    assert builds == [True, False, False, False, True]


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGTERM])
def test_interrupt(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
) -> None:
    calls: list[tuple[str, ...]] = []

    def podman(*args: str) -> str:
        calls.append(args)
        return ""

    def inspect(cid: str, project: Path) -> Config:
        assert cid == CID and project == plan.project
        return {}

    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)
    # Both CLI and hook keep the lock until their process group is gone.
    script = f"""
import fcntl, os, pathlib, subprocess, time
folder = pathlib.Path({str(tmp_path)!r})
(folder / "created").write_text({CID!r})
with (folder / "lock").open("w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    subprocess.Popen(["sleep", "15"], pass_fds=[lock.fileno()])
    os.kill(os.getppid(), {int(sig)})
    time.sleep(15)
"""
    before = signal.getsignal(sig)
    with pytest.raises(RefusalError, match=sig.name):
        container._launch(plan, [sys.executable, "-c", script], tmp_path, False, 5)
    assert signal.getsignal(sig) == before
    assert calls[1:] == [("rm", "-f", "-t", "5", CID)]
    with (tmp_path / "lock").open() as lock:
        _wait_unlocked(lock.fileno())


@pytest.mark.parametrize(
    "marker,phase", [("build", "image build"), ("exec", "lifecycle hooks")]
)
def test_stage_error(plan: Plan, tmp_path: Path, marker: str, phase: str) -> None:
    (tmp_path / marker).touch()
    message = "postStartCommand"  # Also appears in metadata before setup runs.
    script = f"import sys; print('sensitive {message}'); sys.exit('sensitive')"
    with pytest.raises(RefusalError, match=phase) as failure:
        container._up([sys.executable, "-c", script], plan, tmp_path, 5)
    assert "sensitive" not in str(failure.value)
    hint = "postStartCommand" if marker == "exec" else "Dockerfile"
    assert hint in str(failure.value)


def test_installer_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "install" in args:
            raise subprocess.TimeoutExpired(args, 900, stderr=b"sensitive")
        return subprocess.CompletedProcess(
            args, int("t3-dist" in args[-1]), stdout="", stderr="sensitive"
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(
        RefusalError, match="Installing claude-sandbox.*timed out after 900s"
    ) as failure:
        container._install(CID)
    assert "sensitive" not in str(failure.value)
    assert "PyPI" in str(failure.value)


def test_label_path(tmp_path: Path) -> None:
    project = tmp_path / "a=b"
    project.mkdir()
    with pytest.raises(RefusalError, match="cannot contain '='"):
        container.provision(project)


def test_recreate_rechecks_after_removal(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = plan.project / ".devcontainer/init.sh"
    script.parent.mkdir()
    script.write_text("echo reviewed")
    config = {"image": "example", "initializeCommand": "sh .devcontainer/init.sh"}
    plan.file.write_text(json.dumps(config))
    plan = prepare(plan.project, plan.file, config)
    (tmp_path / (project_key(plan.project) + ".container")).write_text(
        f"{CID}\n{container._reuse_key(plan)}"
    )

    def podman(*args: str) -> str:
        if args[0] == "rm":
            script.write_text("echo changed")
        return CID

    def inspect(*args: object) -> Config:
        return {}

    def unexpected(*args: object) -> None:
        pytest.fail("up ran with a changed host script")

    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)
    monkeypatch.setattr(container, "_up", unexpected)
    with pytest.raises(RefusalError, match="changed before startup"):
        container._launch(plan, [], tmp_path / "private", True, 5)


def test_create_failure_hint(plan: Plan, tmp_path: Path) -> None:
    (tmp_path / "create").touch()
    (tmp_path / "refusal").write_text("Podman create failed (exit 125)")
    with pytest.raises(RefusalError, match="Podman create failed.*bind sources"):
        container._up([sys.executable, "-c", "exit(1)"], plan, tmp_path, 5)


def test_skip_attach_and_frozen_lock(plan: Plan, tmp_path: Path) -> None:
    plan.file.with_name(".devcontainer-lock.json").write_text("{}")
    script = """
import sys
assert "--skip-post-attach" in sys.argv and "--skip-post-create" not in sys.argv
assert "--frozen-lockfile" in sys.argv
print('{"outcome":"error","message":"Lockfile does not match. sensitive"}')
sys.exit(1)
"""
    with pytest.raises(RefusalError, match="regenerate.*lockfile") as failure:
        container._up([sys.executable, "-c", script], plan, tmp_path, 5)
    assert "sensitive" not in str(failure.value)


def test_inspect_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: str) -> str:
        raise RefusalError("Podman container timed out")

    monkeypatch.setattr(engine, "podman", fail)
    with pytest.raises(RefusalError, match="Podman container timed out"):
        engine.inspect(CID, tmp_path)


def test_download_failure(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("sensitive proxy details")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(RefusalError, match="Cannot download") as failure:
        tools.devcontainer(tmp_path)
    assert "sensitive" not in str(failure.value)
