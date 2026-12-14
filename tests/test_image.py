# pyright: reportPrivateUsage=false
import argparse
import json
import os
import signal
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from t3_sandbox import cli, container, engine, image, session
from t3_sandbox.approval import fingerprint
from t3_sandbox.config import Plan, RefusalError, prepare, project_key

IMAGE = "b" * 64
CID = "a" * 64


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(image, "podman", Mock(return_value=""))
    folder = tmp_path / "checkout"
    folder.mkdir()
    return folder


@pytest.mark.parametrize(
    "mode",
    ["missing", "forced", "refused", "declined", "approved", "gitfile", "symlink"],
)
def test_selection(project: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    approved = mode in ("approved", "gitfile", "symlink")
    if mode == "gitfile":
        (project / ".git").write_text("gitdir: /not-visible")
    if mode == "symlink":
        (project / ".git").symlink_to("unavailable")
    file = project / ".devcontainer.json"
    if mode != "missing":
        file.write_text('{"image":"rejected"}')
        (project / ".devcontainer-lock.json").touch()
    monkeypatch.setattr(cli, "preflight", Mock())
    monkeypatch.setattr(cli, "choose_port", Mock(return_value=4567))
    monkeypatch.setattr(cli.shutil, "which", Mock(return_value="/bin/tool"))
    monkeypatch.setattr(sys, "stdin", Terminal("yes" if approved else "no"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(container.os, "getuid", lambda: 1000)
    monkeypatch.setattr(container, "devcontainer", Mock(return_value=[]))

    def podman(*args: str, **kwargs: object) -> str:
        return "true" if args[0] == "info" else ""

    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", Mock())
    monkeypatch.setattr(container, "check_inspection", Mock())
    monkeypatch.setattr(container, "_identity", Mock())
    monkeypatch.setattr(container, "_install", Mock())
    monkeypatch.setattr(container, "wait_ready", Mock())
    monkeypatch.setattr(session, "attach", Mock(return_value=0))

    def read(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert mode not in ("forced", "missing")
        config = {
            "image": "rejected",
            "privileged": mode == "refused",
            "initializeCommand": "touch rejected",
            "postAttachCommand": "rejected",
            "mounts": ["type=volume,src=rejected,dst=/rejected"],
            "remoteEnv": {"X": "rejected"},
            "workspaceFolder": "/workspaces/original",
        }
        return subprocess.CompletedProcess(
            ["cli"], 0, stdout=json.dumps({"configuration": config}).encode()
        )

    def up(
        command: list[str], plan: Plan, folder: Path, timeout: float
    ) -> container.Container:
        assert plan.image == (not approved)
        if plan.image:
            assert plan.file.parent == folder and not folder.is_relative_to(project)
            assert "rejected" not in json.dumps(plan.override)
            assert plan.override["image"] == IMAGE
            assert plan.override["overrideCommand"] is False
            assert f"--workdir={project}" in plan.override["runArgs"]
            assert plan.mounts[0] == {
                "type": "bind",
                "source": str(project),
                "target": str(project),
            }
        else:
            assert plan.override["workspaceFolder"] == "/workspaces/original"
        return container.Container(
            CID, plan.override["workspaceFolder"], image=plan.image
        )

    monkeypatch.setattr(subprocess, "run", read)
    monkeypatch.setattr(container, "_up", up)
    args = argparse.Namespace(
        action="shell",
        image=mode == "forced",
        recreate=False,
        no_browser=True,
        local_image=IMAGE,
        port=None,
    )
    if mode == "refused":
        with pytest.raises(RefusalError, match="Extra privileges.*--image"):
            cli.launch(project, args)
        assert not list((Path.home() / ".local/state").rglob("*.port"))
        return
    if mode == "declined":
        args.recreate = True
        with pytest.raises(RefusalError, match="--image --recreate"):
            cli.launch(project, args)
        args.recreate = False
        monkeypatch.setattr(sys, "stdin", Terminal("no"))
    assert cli.launch(project, args) == 0
    state = Path.home() / ".local/state/t3-sandbox/approvals"
    key = project_key(project, not approved)
    assert (state / (key + ".port")).read_text() == "4567"
    assert (state / (key + ".container")).read_text().startswith(CID)
    assert not (state / (project_key(project, approved) + ".container")).exists()


def test_private_config(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / ".devcontainer").symlink_to(tmp_path)
    (project / ".devcontainer-lock.json").touch()
    first = image.image_plan(project, tmp_path, IMAGE)
    other = tmp_path / "private"
    other.mkdir()
    second = image.image_plan(project, other, IMAGE)
    assert fingerprint(first) == fingerprint(second)
    assert container._reuse_key(first) == container._reuse_key(second)
    script = f"""
import json, pathlib, sys
root = pathlib.Path({str(other)!r})
for flag in ('--workspace-folder','--config','--override-config'):
    assert pathlib.Path(sys.argv[sys.argv.index(flag)+1]).is_relative_to(root)
assert '--no-lockfile' in sys.argv
(root/'checked').write_text({CID!r})
print(json.dumps(dict(outcome="success", containerId={CID!r}, remoteUser="root",
                      remoteWorkspaceFolder={str(project)!r})))
"""
    opened = container._up([sys.executable, "-c", script], second, other, 5)
    monkeypatch.setattr(session, "devcontainer", Mock(return_value=[]))
    command = session.shell_command(project, opened, other, "token", 1234, False)
    assert str(project) not in command
    assert Path(command[command.index("--config") + 1]).parent == other


@pytest.mark.parametrize("value", ["latest", "localhost/image:test", "abc"])
def test_no_project_pin(value: str) -> None:
    with pytest.raises(RefusalError, match="image ID"):
        image.local_image(value)


@pytest.mark.parametrize("present", [True, False])
def test_release_image(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    ref = "ghcr.io/diamondlightsource/t3-sandbox:0.1.0b3"
    pull = Mock(return_value=Mock(returncode=0))

    def podman(*args: str, optional: bool = False) -> str | None:
        if args[:2] == ("image", "inspect"):
            assert args[-1] == ref
            return IMAGE
        assert args in (("image", "exists", ref), ("image", "exists", IMAGE))
        return "" if present or args[-1] == IMAGE else None

    monkeypatch.setattr(image, "version", Mock(return_value="0.1.0b3"))
    monkeypatch.setattr(image, "podman", podman)
    monkeypatch.setattr(image.subprocess, "run", pull)
    assert image.local_image(None) == IMAGE
    if present:
        pull.assert_not_called()
        return
    pull.assert_called_once_with(["podman", "pull", ref], stdin=subprocess.DEVNULL)
    pull.return_value.returncode = 125
    with pytest.raises(RefusalError, match="Cannot pull"):
        image.local_image(None)


@pytest.mark.parametrize("release", ["0.1.1.dev5+g1234567", "0.1.0b3+d20261214"])
def test_development_version_has_no_image(
    monkeypatch: pytest.MonkeyPatch, release: str
) -> None:
    monkeypatch.setattr(image, "version", Mock(return_value=release))
    with pytest.raises(RefusalError, match="--local-image"):
        image.local_image(None)


def test_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "ready"
    stat = tmp_path / "stat"
    stat.write_text("1 (tini) S " + "0 " * 18 + "1234 0 0\n")
    (tmp_path / "comm").write_text("tini\n")

    def execute(*args: str, timeout: int) -> None:
        assert timeout == 1
        script = args[4].replace("/run/t3-sandbox-ready", str(marker))
        script = script.replace("/proc/1/", str(tmp_path) + "/")
        try:
            subprocess.run([*args[2:4], script, *args[5:]], check=True, timeout=timeout)
        except subprocess.SubprocessError as error:
            raise RefusalError("exited") from error

    monkeypatch.setattr(engine, "podman", execute)
    ns = os.readlink("/proc/self/ns/pid")
    for stale in ("pid:[stale] 1234", ns, f"{ns} 1233"):
        marker.write_text(stale + "\n")
        with pytest.raises(RefusalError, match="timed out"):
            engine.wait_ready(CID, 1)
    marker.write_text(f"{ns} 1234\n")
    engine.wait_ready(CID, 1)


def test_image_gate(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = image.image_plan(project, tmp_path, IMAGE)
    engine.adapter(tmp_path, plan)
    with pytest.raises(RefusalError, match="Unexpected launcher image"):
        engine.check_inspection(plan, [{"Image": "c" * 64, "Config": {}}])
    with pytest.raises(RefusalError, match="jail setting"):
        engine.check_inspection(
            plan,
            [
                {
                    "Image": IMAGE,
                    "Config": {
                        "WorkingDir": str(project),
                        "Env": ["CLAUDE_SANDBOX_ALLOW_WRITE=/unexpected"],
                    },
                }
            ],
        )
    (tmp_path / "checked").write_text(CID)
    wait = Mock(side_effect=RefusalError("not ready"))
    monkeypatch.setattr(engine, "wait_ready", wait)
    with pytest.raises(RefusalError, match="pull"):
        engine.guarded(tmp_path, ["pull", IMAGE])
    with pytest.raises(RefusalError, match="not ready"):
        engine.guarded(tmp_path, ["exec", "-i", CID, "sh"])
    wait.assert_called_once_with(CID)
    assert not (tmp_path / "exec").exists()


def test_image_actions(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = Path.home() / ".local/state/t3-sandbox/approvals"
    state.mkdir(parents=True)
    key = project_key(project, True)
    record = state / f"{key}.container"
    record.write_text(CID)
    (state / f"{key}.port").write_text("4567")
    project_record = state / (project_key(project) + ".container")
    project_record.write_text("c" * 64)
    mount = {
        "Destination": "/root/.t3",
        "Type": "volume",
        "Name": "t3-sandbox-" + project_key(project),
    }
    inspect = Mock(return_value={"Mounts": [mount]})
    monkeypatch.setattr(cli, "preflight", Mock())
    monkeypatch.setattr(cli, "inspect", inspect)
    podman = Mock()
    monkeypatch.setattr(cli, "podman", podman)
    args = argparse.Namespace(
        action="clean", image=True, recreate=False, threads=False, no_browser=False
    )
    with pytest.raises(RefusalError, match="volume"):
        cli.launch(project, args)
    podman.assert_not_called()
    inspect.assert_called_once_with(CID, Path(key))
    mount["Name"] = "t3-sandbox-" + key
    ready = Mock(return_value=True)
    monkeypatch.setattr(session, "ready", ready)
    monkeypatch.setattr(cli.window, "run", Mock(return_value=0))
    args.action = "window"
    assert cli.launch(project, args) == 0
    ready.assert_called_once_with(CID, 4567)
    args.action = "clean"
    assert cli.launch(project, args) == 0
    podman.assert_called_once_with("rm", "-f", "-t", "5", CID)
    assert project_record.exists() and not record.exists()
    with pytest.raises(RefusalError, match="No recorded"):
        cli.launch(project, args)
    record.write_text(CID)
    args.threads = True
    monkeypatch.setattr(sys, "stdin", Terminal("delete"))
    assert cli.launch(project, args) == 0
    podman.assert_called_with("volume", "rm", "t3-sandbox-" + key)
    assert project_record.exists()


@pytest.mark.parametrize("failure", ["hangup", "timeout", "read", "exit"])
def test_read_failure_does_not_select_image(
    project: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    (project / ".devcontainer.json").write_text('{"image":"example"}')
    monkeypatch.chdir(project)
    monkeypatch.setattr(
        sys, "argv", ["t3-sandbox", "--no-browser", "--local-image", IMAGE]
    )
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(cli, "preflight", Mock())
    monkeypatch.setattr(cli, "choose_port", Mock(return_value=4567))
    monkeypatch.setattr(cli.shutil, "which", Mock(return_value="/bin/tool"))
    monkeypatch.setattr(container.os, "getuid", lambda: 1000)
    monkeypatch.setattr(container, "devcontainer", Mock(return_value=[]))
    monkeypatch.setattr(container, "podman", Mock(return_value="true"))
    fallback = Mock()
    monkeypatch.setattr(container, "image_plan", fallback)

    def fail(*args: object, **kwargs: object) -> None:
        if failure == "timeout":
            raise subprocess.TimeoutExpired("cli", 60)
        if failure == "read":
            raise OSError("temporary read error")
        if failure == "exit":
            raise subprocess.CalledProcessError(1, "cli")
        signal.raise_signal(signal.SIGHUP)

    monkeypatch.setattr(subprocess, "run", fail)
    assert cli.main() == 1
    fallback.assert_not_called()


def test_untrusted_image_inputs(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RefusalError, match="system directories"):
        image.image_plan(Path("/usr"), tmp_path, IMAGE)
    monkeypatch.setattr(image, "podman", Mock(return_value=None))
    with pytest.raises(RefusalError, match="image missing"):
        image.local_image("sha256:" + IMAGE)


def test_project_cannot_use_image_volumes(project: Path, tmp_path: Path) -> None:
    plan = image.image_plan(project, tmp_path, IMAGE)
    for mount in plan.mounts:
        if mount["type"] == "volume":
            with pytest.raises(RefusalError, match="private"):
                prepare(
                    project,
                    plan.file,
                    {"image": "other", "mounts": [dict(mount, target="/other")]},
                )


def test_plain_config(project: Path, tmp_path: Path) -> None:
    plan = image.image_plan(project, tmp_path, IMAGE)
    venv = f"/cache/venv-for{project}"
    assert plan.override["containerEnv"] == {
        "VIRTUAL_ENV": venv,
        "UV_PROJECT_ENVIRONMENT": venv,
    }
    assert [m["target"] for m in plan.mounts] == [
        str(project),
        "/cache",
        "/user-terminal-config",
        "/root/.t3",
    ]
    moved = image.image_plan(project, tmp_path, IMAGE, workspaces=True)
    assert moved.mounts[0] == {
        "type": "bind",
        "source": str(project),
        "target": "/workspaces",
    }
    assert moved.override["workspaceFolder"] == "/workspaces"
    assert "--workdir=/workspaces" in moved.override["runArgs"]
    assert moved.override["containerEnv"]["VIRTUAL_ENV"] == "/cache/venv-for/workspaces"
    assert moved.identity == plan.identity
    assert container._reuse_key(moved) != container._reuse_key(plan)
    with pytest.raises(RefusalError, match="workdir"):
        engine.check_inspection(
            moved, [{"Image": IMAGE, "Config": {"WorkingDir": str(project)}}]
        )


def test_mount_point_change_needs_recreate(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    def podman(*args: str, **kwargs: object) -> str:
        if args[0] == "info":
            return "true"
        if args[:2] == ("ps", "-aq") and "label=" in args[-1]:
            return CID if started else ""
        return ""

    def up(
        cli: list[str], plan: Plan, folder: Path, timeout: float
    ) -> container.Container:
        started.append(plan.override["workspaceFolder"])
        return container.Container(CID, started[-1], image=True)

    monkeypatch.setattr(container.os, "getuid", lambda: 1000)
    monkeypatch.setattr(container, "devcontainer", Mock(return_value=[]))
    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "_up", up)

    def inspect(*args: object) -> dict[str, object]:
        return {"State": {}, "Config": {"WorkingDir": started[-1]}}

    monkeypatch.setattr(container, "inspect", inspect)
    for name in ("check_inspection", "wait_ready", "_identity"):
        monkeypatch.setattr(container, name, Mock())

    def launch(**options: bool) -> str:
        return container.provision(
            project, image=True, local_image=IMAGE, **options
        ).workspace

    assert launch() == str(project)
    with pytest.raises(RefusalError, match="Launch without --workspaces"):
        launch(workspaces=True)
    assert launch(workspaces=True, recreate=True) == "/workspaces"
    with pytest.raises(RefusalError, match="Launch with --workspaces"):
        launch()
    for workspaces in (True, False):
        # Only suggest the other mount point when it is the sole difference.
        with pytest.raises(RefusalError, match="another image"):
            container.provision(
                project, image=True, local_image="c" * 64, workspaces=workspaces
            )
