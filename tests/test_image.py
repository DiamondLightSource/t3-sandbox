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

from t3_sandbox import cli, container, engine, image, session, worktrees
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

    def read(*args: object) -> Plan:
        assert mode not in ("forced", "missing")
        return prepare(
            project,
            file,
            {
                "image": "rejected",
                "privileged": mode == "refused",
                "initializeCommand": "touch rejected",
                "postAttachCommand": "rejected",
                "mounts": ["type=volume,src=rejected,dst=/rejected"],
                "remoteEnv": {"X": "rejected"},
                "workspaceFolder": "/workspaces/original",
            },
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

    monkeypatch.setattr(container, "read_config", read)
    monkeypatch.setattr(container, "_up", up)
    args = argparse.Namespace(
        action="shell",
        image=mode == "forced",
        recreate=False,
        no_browser=True,
        local_image=IMAGE,
        port=None,
    )
    if mode in ("refused", "declined"):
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


@pytest.mark.parametrize("value", [None, "latest", "localhost/image:test", "abc"])
def test_no_project_pin(value: str | None) -> None:
    with pytest.raises(RefusalError, match="image ID"):
        image.local_image(value)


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


def test_worktrees(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(project), *args], text=True
        ).strip()

    git("init", "-q")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "initial",
        "--allow-empty",
    )
    common = project / ".git"
    plans: list[Plan] = []
    for name in ("first", "second"):
        checkout = tmp_path / name
        git("worktree", "add", "-q", str(checkout))
        (checkout / name).touch()
        git("-C", str(checkout), "add", name)
        assert worktrees.linked_admin(checkout) == common / "worktrees" / name
        monkeypatch.setattr(sys, "stdin", StringIO("yes"))
        with pytest.raises(RefusalError, match="terminal"):
            image.image_plan(checkout, tmp_path, IMAGE)
        monkeypatch.setattr(sys, "stdout", Terminal())
        monkeypatch.setattr(sys, "stdin", Terminal("no"))
        with pytest.raises(RefusalError, match="declined"):
            image.image_plan(checkout, tmp_path, IMAGE)
        monkeypatch.setattr(sys, "stdin", Terminal("yes"))
        plan = image.image_plan(checkout, tmp_path, IMAGE)
        assert plan.override["containerEnv"] == {
            "CLAUDE_SANDBOX_ALLOW_WRITE": str(common)
        }
        assert {m["source"] for m in plan.mounts if m["type"] == "bind"} == {
            str(checkout),
            str(common),
            str(common / "worktrees" / name),
            str(Path.home() / ".config/terminal-config"),
        }
        bind = next(a for a in plan.override["runArgs"] if a.startswith("--volume="))
        worktrees.check_registry(plan, [bind.removeprefix("--volume=")])
        plans.append(plan)
    assert plans[0].identity != plans[1].identity
    volumes = [
        {m["source"] for m in plan.mounts if m["type"] == "volume"} for plan in plans
    ]
    assert len(volumes[0] | volumes[1]) == 6
    for plan in plans:
        assert git("-C", str(plan.project), "ls-files") == plan.project.name
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", Mock(return_value=Mock(stdout=b"")))
        with pytest.raises(RefusalError, match="verify"):
            worktrees.linked_admin(plans[0].project)
    (plans[0].project / ".git").write_bytes((plans[1].project / ".git").read_bytes())
    with pytest.raises(RefusalError, match="verify"):
        worktrees.linked_admin(plans[0].project)


def test_image_gate(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = image.image_plan(project, tmp_path, IMAGE)
    engine.adapter(tmp_path, plan)
    with pytest.raises(RefusalError, match="Unexpected launcher image"):
        engine.check_inspection(plan, [{"Image": "c" * 64, "Config": {}}])
    with pytest.raises(RefusalError, match="jail write"):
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
    podman.assert_any_call("volume", "rm", "t3-sandbox-" + key)
    podman.assert_called_with("volume", "rm", "--ignore", "t3-sandbox-git-" + key)
    assert project_record.exists()


def test_hangup_does_not_select_image(
    project: Path, monkeypatch: pytest.MonkeyPatch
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

    def hangup(*args: object, **kwargs: object) -> None:
        signal.raise_signal(signal.SIGHUP)

    monkeypatch.setattr(subprocess, "run", hangup)
    assert cli.main() == 1
    fallback.assert_not_called()


def test_untrusted_image_inputs(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RefusalError, match="system directories"):
        image.image_plan(Path("/usr"), tmp_path, IMAGE)
    (project / ".git").symlink_to(tmp_path)
    with pytest.raises(RefusalError, match="verify"):
        image.image_plan(project, tmp_path, IMAGE)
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


def test_main_registry(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(project), *args], text=True
        ).strip()

    git("init", "-q")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "initial",
        "--allow-empty",
    )
    registry = project / ".git/worktrees"
    monkeypatch.setattr(sys, "stdin", Terminal("no"))
    monkeypatch.setattr(sys, "stdout", Terminal())
    with pytest.raises(RefusalError, match="declined"):
        image.image_plan(project, tmp_path, IMAGE)
    assert not registry.exists()
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    plan = image.image_plan(project, tmp_path, IMAGE)
    assert image.image_plan(project, tmp_path, IMAGE).mounts == plan.mounts
    mount = plan.mounts[-1]
    assert mount["target"] == str(registry)
    bind = f"{mount['source']}:{registry}:nocopy"
    assert f"--volume={bind}" in plan.override["runArgs"]
    before = git("worktree", "list", "--porcelain")
    ino = registry.stat().st_ino
    git("worktree", "prune", "--expire=now")
    assert registry.stat().st_ino == ino
    assert git("worktree", "list", "--porcelain") == before
    worktrees.check_registry(plan, [bind])
    with pytest.raises(RefusalError, match="private Git"):
        worktrees.check_registry(plan, [bind.removesuffix(":nocopy")])
    # Exercise both views with real Git, switching directories here in lieu
    # of the nested mounts used by the rootless host test.
    peer = tmp_path / "peer"
    git("worktree", "add", "-q", str(peer))
    (peer / "staged").write_text("peer")
    git("-C", str(peer), "add", "staged")
    host = tmp_path / "host"
    private = tmp_path / "private"
    registry.rename(host)
    tree = tmp_path / "tree"
    git("worktree", "add", "--detach", "-q", str(tree))
    (tree / "staged").write_text("T3")
    git("-C", str(tree), "add", "staged")
    (tree / "staged").write_text("edited")
    peer.rename(tmp_path / "hidden-peer")
    git("worktree", "prune")
    registry.rename(private)
    host.rename(registry)
    (tmp_path / "hidden-peer").rename(peer)
    tree.rename(tmp_path / "hidden-tree")
    git("worktree", "prune")
    assert git("-C", str(peer), "show", ":staged") == "peer"
    registry.rename(host)
    private.rename(registry)
    (tmp_path / "hidden-tree").rename(tree)
    assert git("-C", str(tree), "show", ":staged") == "T3"
    assert (tree / "staged").read_text() == "edited"


def test_git_mount_symlinks(project: Path, tmp_path: Path) -> None:
    dot = project / ".git"
    dot.mkdir()
    target = tmp_path / "other"
    target.mkdir()
    registry = dot / "worktrees"
    registry.symlink_to(target)
    with pytest.raises(RefusalError, match="mount point"):
        image.image_plan(project, tmp_path, IMAGE)
    registry.unlink()
    registry.mkdir()
    (registry / ".t3-sandbox").symlink_to(target)
    with pytest.raises(RefusalError, match="lock directory"):
        image.image_plan(project, tmp_path, IMAGE)
    assert not list(target.iterdir())
