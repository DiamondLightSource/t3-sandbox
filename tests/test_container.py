# pyright: reportPrivateUsage=false

import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from dataclasses import replace
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock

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
    approve(plan, terminal=StringIO())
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
        return {"Config": {"User": "dev", "Env": []}, "HostConfig": {}}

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
    (tmp_path / "build-approved").touch()
    for args in (
        ["pull", "example"],
        ["buildx", "version"],
        ["build", "."],
        ["inspect", CID],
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


def test_timeout(plan: Plan, tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    # A hook waiting for input shows its question, despite the missing newline.
    script = "import sys, time; sys.stderr.write('Continue? [Y/n] ')"
    script += "; sys.stderr.flush(); time.sleep(30)"
    with pytest.raises(RefusalError, match="timed out"):
        container._up([sys.executable, "-c", script], plan, tmp_path, 3)
    assert capfd.readouterr().err == "Continue? [Y/n] \n"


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


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_previous_volume(
    plan: Plan,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image: bool,
    recorded: bool,
) -> None:
    plan = replace(plan, image=image)
    key = project_key(plan.project, image)
    if recorded:
        (tmp_path / f"{key}.container").write_text("b" * 64 + "\nstale")
    podman = Mock(side_effect=["", CID])
    monkeypatch.setattr(container, "podman", podman)
    with pytest.raises(
        RefusalError, match=f"podman ps -a --filter volume=t3-sandbox-{key}"
    ):
        container._launch(plan, [], tmp_path / "private", recorded, 10)
    assert podman.call_args_list[0].args[-1] == f"label={engine.LABEL}={plan.identity}"
    podman.assert_called_with(
        "ps", "-aq", "--no-trunc", "--filter", f"volume=t3-sandbox-{key}"
    )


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


def test_installer_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    podman = Mock(return_value="ready")
    monkeypatch.setattr(container, "podman", podman)
    container._install(CID)
    podman.assert_called_once()
    podman.return_value = None
    with pytest.raises(RefusalError, match="apt-get"):
        container._install(CID)
    podman.side_effect = [None, "apt-get", None]
    monkeypatch.setattr(shutil, "which", Mock(return_value=None))
    with pytest.raises(RefusalError, match="Missing host uv"):
        container._install(CID)


def test_project_conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    podman = Mock(return_value="")
    monkeypatch.setattr(container, "podman", podman)
    # A project with a root .devcontainer.json and no .devcontainer folder.
    container._project_conf(CID, tmp_path)
    folder = tmp_path / ".devcontainer"
    folder.mkdir()
    (tmp_path / "other.conf").write_text("allow-write = /x\n")
    (folder / "claude-sandbox.conf").symlink_to(tmp_path / "other.conf")
    container._project_conf(CID, tmp_path)
    podman.assert_not_called()
    (folder / "claude-sandbox.conf").unlink()
    (folder / "claude-sandbox.conf").write_text("workspace-root = /workspaces\n")
    container._project_conf(CID, tmp_path)
    assert [c.args for c in podman.call_args_list] == [
        ("cp", str(folder / "claude-sandbox.conf"), f"{CID}:/etc/claude-sandbox.conf"),
        ("exec", CID, "chmod", "0644", "/etc/claude-sandbox.conf"),
    ]


def test_bad_cache(plan: Plan, tmp_path: Path) -> None:
    cache = Path.home() / ".cache/t3-sandbox"
    cache.mkdir(parents=True)
    (cache / f"cli-{tools.CLI}.tgz").write_bytes(b"untrusted")
    with pytest.raises(RefusalError, match="checksum"):
        tools.devcontainer(tmp_path)


def test_reuse_and_build_approval(
    plan: Plan,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = plan.project / ".devcontainer"
    folder.mkdir()
    dockerfile = folder / "Dockerfile"
    dockerfile.write_text("FROM example")
    config: Config = {"build": {"dockerfile": ".devcontainer/Dockerfile"}}
    plan.file.write_text(json.dumps(config))
    builds: list[bool] = []
    removals: list[str] = []

    def podman(*args: str) -> str:
        if args[0] == "info":
            return "true"
        if args[0] == "rm":
            removals.append(args[-1])
        return CID if builds else ""

    def inspect(*args: object) -> Config:
        return {"State": {"Running": True}}

    def read(project: Path, cli: list[str]) -> Plan:
        resolved = dict(config, remoteEnv={"DISPLAY": os.environ["DISPLAY"]})
        return prepare(project, plan.file, resolved)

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

    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(container, "devcontainer", Mock(return_value=[]))
    monkeypatch.setattr(container, "read_config", read)
    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)
    monkeypatch.setattr(container, "_up", up)
    for name in ("check_inspection", "_identity"):
        monkeypatch.setattr(container, name, Mock())
    install = Mock()
    conf = Mock()
    monkeypatch.setattr(container, "_install", install)
    monkeypatch.setattr(container, "_project_conf", conf)

    def launch(display: str, *, recreate: bool = False, answer: str = "yes") -> None:
        monkeypatch.setenv("DISPLAY", display)
        monkeypatch.setattr(sys, "stdin", Terminal(answer) if answer else StringIO())
        assert container.provision(plan.project, recreate=recreate).id == CID

    launch(":1")
    # Generated files and session changes still invalidate approval.
    with pytest.raises(RefusalError, match="terminal"):
        launch(":1", answer="")
    launch(":1")
    with pytest.raises(RefusalError, match="terminal"):
        launch(":2", answer="")
    launch(":2")
    with pytest.raises(RefusalError, match="declined"):
        launch(":2", recreate=True, answer="no")
    assert "manual installs" in capsys.readouterr().err
    launch(":2", answer="")
    with pytest.raises(RefusalError, match="terminal"):
        launch(":2", recreate=True, answer="")
    with pytest.raises(RefusalError, match="Recreate"):
        launch(":2")
    launch(":2", recreate=True)
    config["containerEnv"] = {"MODE": "new"}
    plan.file.write_text(json.dumps(config))
    with pytest.raises(RefusalError, match="Recreate"):
        launch(":2")
    assert builds == [True, False, False, False, True]
    assert removals == [CID]
    # Every launch, including reuse of the running container, copies the conf.
    assert install.call_count == 5
    assert conf.call_args_list == [((CID, plan.project),)] * 5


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
    assert calls[2:] == [("rm", "-f", "-t", "5", CID)]
    with (tmp_path / "lock").open() as lock:
        _wait_unlocked(lock.fileno())


@pytest.mark.parametrize(
    "marker,phase,hint",
    [
        ("build", "image build", "Dockerfile"),
        ("exec", "lifecycle hooks", "postStartCommand"),
        ("start", "container start", "entrypoint"),
        ("pull", "image pull", "registry access"),
    ],
)
def test_stage_error(
    plan: Plan, tmp_path: Path, marker: str, phase: str, hint: str
) -> None:
    (tmp_path / marker).touch()
    message = "postStartCommand"  # Also appears in metadata before setup runs.
    script = f"import sys; print('sensitive {message}'); sys.exit('sensitive')"
    with pytest.raises(RefusalError, match=phase) as failure:
        container._up([sys.executable, "-c", script], plan, tmp_path, 5)
    assert "sensitive" not in str(failure.value)
    assert hint in str(failure.value)


def test_installer_output_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    stub = tmp_path / "podman"
    stub.write_text("#!/bin/sh\necho downloading T3\necho no space left >&2\nexit 1\n")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(RefusalError, match="^Install failed .exit 1.$"):
        engine.podman("exec", CID, "install", action="Install", show=True)
    shown = capfd.readouterr()
    assert shown.out == ""
    assert "downloading T3" in shown.err and "no space left" in shown.err


def test_cli_progress_shown(
    plan: Plan, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    script = f"""
import json, sys
sys.stderr.write('''Start: Run: podman run -e TOKEN=sensitive example
STEP 2/2: LABEL devcontainer.metadata="[sensitive]"
[4/4] STEP 12/12: ENV CE="sensitive"
Error: resolving step {{Value:env Original:ENV CE="sensitive
Options       :
    SECRET="first
sensitive"
===
Options       :
    SECRET="sensitive"
[2026-12-14T10:56:53.879Z] ===
Options:
[2026-12-14T10:56:53.880Z] still shown
Running the postCreateCommand
Error: Command failed: /bin/sh -c echo
[ -n sensitive ]
sensitive
    at p (devcontainer.js:262:157)
Error: Command failed: podman run -e CE=
sensitive -l devcontainer.metadata=[sensitive]
[2026-12-14T10:57:54.307Z] next
''')
sys.stderr.write("no newline")
(open(sys.argv[sys.argv.index("--docker-path") + 1].replace("podman", "checked"), "w")
    .write({CID!r}))
print(json.dumps(dict(outcome="success", containerId={CID!r}, remoteUser="root",
                      remoteWorkspaceFolder="/project")))
"""
    assert container._up([sys.executable, "-c", script], plan, tmp_path, 5).id == CID
    shown = capfd.readouterr()
    assert shown.out == ""
    assert shown.err == (
        "Start: Run: podman run ...\n"
        "STEP 2/2: LABEL devcontainer.metadata=...\n"
        "[4/4] STEP 12/12: ENV ...\n"
        "Error: resolving step {Value:env Original:...\n"
        "Options       : (hidden)\n"
        "===\n"
        "Options       : (hidden)\n"
        "[2026-12-14T10:56:53.879Z] ===\n"
        "Options: (hidden)\n"
        "[2026-12-14T10:56:53.880Z] still shown\n"
        "Running the postCreateCommand\n"
        "Error: Command failed: /bin/sh -c ...\n"
        "    at p (devcontainer.js:262:157)\n"
        "Error: Command failed: podman run ...\n"
        "[2026-12-14T10:57:54.307Z] next\n"
        "no newline\n"
    )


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


def test_create_failure_hint(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise the real adapter, including its private refusal channel.
    stub = tmp_path / "bin/podman"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\necho sensitive >&2\nexit 125\n")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(stub.parent))
    script = f"""
import subprocess, sys
adapter = sys.argv[sys.argv.index("--docker-path") + 1]
sys.exit(subprocess.call([adapter, *{engine.RUN!r}, "example"]))
"""
    with pytest.raises(
        RefusalError, match="Podman create failed.*bind sources"
    ) as error:
        container._up([sys.executable, "-c", script], plan, tmp_path, 5)
    assert "sensitive" not in str(error.value)


def test_skip_attach_and_frozen_lock(plan: Plan, tmp_path: Path) -> None:
    plan.file.with_name(".devcontainer-lock.json").write_text("{}")
    script = """
import sys
assert "--skip-post-attach" in sys.argv and "--skip-post-create" not in sys.argv
assert "--frozen-lockfile" in sys.argv
assert sys.argv[sys.argv.index("--id-label")+1] == (
    "io.diamondlightsource.t3-sandbox.launcher-project="
    + sys.argv[sys.argv.index("--workspace-folder")+1]
)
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


def test_cli_cache_and_extraction(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A small offline npm archive exercises download, verification and real Node.
    script = b'console.log(JSON.stringify({configuration:{image:"example"}}))'
    data = BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo("package/dist/spec-node/devContainersSpecCLI.js")
        entry.size = len(script)
        archive.addfile(entry, BytesIO(script))
    downloads: list[str] = []

    def download(url: str, **kwargs: object) -> BytesIO:
        downloads.append(url)
        return BytesIO(data.getvalue())

    monkeypatch.setattr(urllib.request, "urlopen", download)
    monkeypatch.setattr(tools, "SHA256", hashlib.sha256(data.getvalue()).hexdigest())
    for name in ("cold", "warm"):
        private = tmp_path / name
        private.mkdir()
        cli = tools.devcontainer(private)
        assert container.read_config(plan.project, cli) == plan
    assert downloads == [
        f"https://registry.npmjs.org/@devcontainers/cli/-/cli-{tools.CLI}.tgz"
    ]


def test_identity_only_fills_gaps(plan: Plan, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "init", "-q", str(plan.project)], check=True)
    subprocess.run(
        ["git", "-C", str(plan.project), "config", "user.email", "dev@example.invalid"],
        check=True,
    )
    podman = Mock(side_effect=["Configured", None, ""])
    monkeypatch.setattr(container, "podman", podman)
    container._identity(CID, plan.project)
    assert podman.call_count == 3
    podman.assert_called_with(
        "exec", CID, "git", "config", "--global", "user.email", "dev@example.invalid"
    )


def test_inspect_requires_identity(plan: Plan, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"Id": CID, "Config": {"Labels": {engine.LABEL: str(plan.project)}}}
    podman = Mock(return_value=json.dumps([data]))
    monkeypatch.setattr(engine, "podman", podman)
    assert engine.inspect(CID, plan.project) == data
    podman.return_value = json.dumps([data]).replace(
        engine.LABEL, "io.diamondlightsource.t3-sandbox.project"
    )
    with pytest.raises(RefusalError, match="identity"):
        engine.inspect(CID, plan.project)
    podman.return_value = json.dumps([data])
    with pytest.raises(RefusalError, match="identity"):
        engine.inspect(CID, plan.project.parent)
    with pytest.raises(RefusalError, match="full Podman"):
        engine.inspect(CID[:12], plan.project)
    for report in ("invalid", "[]", json.dumps([data, data])):
        podman.return_value = report
        with pytest.raises(RefusalError, match="identity"):
            engine.inspect(CID, plan.project)


def test_project_lock(plan: Plan, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1000)

    info = Mock(return_value="false")
    monkeypatch.setattr(container, "podman", info)
    with pytest.raises(RefusalError, match="rootless"):
        container.provision(plan.project)
    info.return_value = "true"
    state = Path.home() / ".local/state/t3-sandbox/approvals"
    state.mkdir(parents=True)
    with (state / (project_key(plan.project) + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(RefusalError, match="already being provisioned"):
            container.provision(plan.project)
