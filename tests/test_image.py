# pyright: reportPrivateUsage=false
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import ANY, Mock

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
    git("config", "--local", "gc.pruneExpire", "never")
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
    git("config", "extensions.worktreeConfig", "true")
    git("-C", str(plans[0].project), "config", "--worktree", "gc.pruneExpire", "now")
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    with pytest.raises(RefusalError, match="gc.pruneExpire"):
        image.image_plan(plans[0].project, tmp_path, IMAGE)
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
    child = f"t3-sandbox-git-{key}-{'a' * 64}"
    podman.return_value = child + "\n" + child + "-foreign"
    monkeypatch.setattr(sys, "stdin", Terminal("delete"))
    assert cli.launch(project, args) == 0
    podman.assert_any_call("volume", "rm", "t3-sandbox-" + key)
    podman.assert_any_call("volume", "rm", child)
    assert not any(child + "-foreign" in c.args for c in podman.call_args_list)
    podman.assert_called_with(
        "volume", "rm", "t3-sandbox-git-" + key, optional=True, action=ANY
    )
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
    before_config = (project / ".git/config").read_bytes()
    with pytest.raises(RefusalError, match="git config --local gc.pruneExpire never"):
        image.image_plan(project, tmp_path, IMAGE)
    assert (project / ".git/config").read_bytes() == before_config
    assert not registry.exists()
    git("config", "--local", "gc.pruneExpire", "never")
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
    git("config", "gc.pruneExpire", "now")
    with pytest.raises(RefusalError, match="gc.pruneExpire"):
        worktrees.check_registry(plan, [bind])
    git("config", "gc.pruneExpire", "never")

    # Exercise both views with real Git, switching directories here in lieu
    # of the nested mounts used by the rootless host test.
    def stage(path: Path, value: str) -> str:
        git("worktree", "add", "--detach", "-q", str(path))
        git(
            "-C",
            str(path),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            value,
        )
        (path / "staged").write_text(value)
        git("-C", str(path), "add", "staged")
        head = git("-C", str(path), "rev-parse", "HEAD")
        for oid in (head, git("-C", str(path), "rev-parse", ":staged")):
            os.utime(project / ".git/objects" / oid[:2] / oid[2:], (1, 1))
        return head

    peer = tmp_path / "peer"
    peer_head = stage(peer, "peer")
    host = tmp_path / "host"
    private = tmp_path / "private"
    registry.rename(host)
    peer.rename(tmp_path / "hidden-peer")
    git("worktree", "prune")
    git("gc")
    tree = tmp_path / "tree"
    tree_head = stage(tree, "T3")
    (tree / "staged").write_text("edited")
    registry.rename(private)
    host.rename(registry)
    (tmp_path / "hidden-peer").rename(peer)
    tree.rename(tmp_path / "hidden-tree")
    assert git("-C", str(peer), "show", ":staged") == "peer"
    assert git("-C", str(peer), "cat-file", "-t", peer_head) == "commit"
    git("worktree", "prune")
    git("gc")
    registry.rename(host)
    private.rename(registry)
    (tmp_path / "hidden-tree").rename(tree)
    assert git("-C", str(tree), "show", ":staged") == "T3"
    assert git("-C", str(tree), "cat-file", "-t", tree_head) == "commit"
    assert (tree / "staged").read_text() == "edited"


def test_git_mount_symlinks(project: Path, tmp_path: Path) -> None:
    dot = project / ".git"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(
        ["git", "-C", str(project), "config", "gc.pruneExpire", "never"], check=True
    )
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


@pytest.mark.parametrize("status", [1, 2, 125])
def test_clean_missing_registry_only(
    project: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    key = project_key(project, True)
    record = project.parent / "record"
    record.write_text(CID)
    monkeypatch.setattr(cli, "existing", Mock(return_value=CID))
    monkeypatch.setattr(sys, "stdin", Terminal("delete"))
    registry = "t3-sandbox-git-" + key

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[-1] == registry:
            assert command == ["podman", "volume", "rm", registry]
            return subprocess.CompletedProcess(command, status, stdout="")
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    if status == 1:
        assert cli.clean(project, record, threads=True, image=True) == 0
    else:
        with pytest.raises(RefusalError, match=f"{registry} failed .*exit {status}"):
            cli.clean(project, record, threads=True, image=True)


def test_parent_image(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clones = [project / name for name in ("first", "another clone")]
    for clone in clones:
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        (clone / ".devcontainer.json").write_text("invalid")
    configs = [c / ".git/config" for c in clones]
    before = [c.read_bytes() for c in configs]
    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(sys, "stdin", Terminal("no"))
    plan = image.image_plan(project, tmp_path, IMAGE)
    with pytest.raises(RefusalError, match="declined"):
        worktrees.setup_children(plan)
    assert [c.read_bytes() for c in configs] == before
    assert not any((c / ".git/worktrees").exists() for c in clones)
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    worktrees.setup_children(plan)
    # Preconfigured clones still require approval for a new parent container.
    monkeypatch.setattr(sys, "stdin", Terminal("no"))
    with pytest.raises(RefusalError, match="declined"):
        worktrees.setup_children(plan)
    assert plan.override["containerEnv"] == {"T3_SANDBOX_MULTI": "1"}
    assert sum(m["target"] == "/root/.t3" for m in plan.mounts) == 1
    binds = [
        a.removeprefix("--volume=")
        for a in plan.override["runArgs"]
        if a.startswith("--volume=")
    ]
    assert len(binds) == 2
    worktrees.check_registry(plan, binds)
    with pytest.raises(RefusalError, match="private Git"):
        worktrees.check_registry(plan, binds[:1])
    assert image.image_plan(project, tmp_path, IMAGE).override == plan.override
    standalone = image.image_plan(clones[0], tmp_path, IMAGE)
    assert standalone.mounts[-1]["source"] not in {m["source"] for m in plan.mounts}
    subprocess.run(["git", "init", "-q", str(project / "new")], check=True)
    with pytest.raises(RefusalError, match="Recreate"):
        worktrees.check_registry(plan, binds)
    monkeypatch.setattr(sys, "stdin", Terminal("yes"))
    changed = image.image_plan(project, tmp_path, IMAGE)
    assert container._reuse_key(changed) != container._reuse_key(plan)
    subprocess.run(
        ["git", "-C", str(clones[1]), "config", "gc.pruneExpire", "now"], check=True
    )
    with pytest.raises(RefusalError, match="gc.pruneExpire"):
        worktrees.setup_children(changed)


@pytest.mark.parametrize("name", [".git", ".git/config", ".git/worktrees"])
def test_parent_rejects_links(project: Path, tmp_path: Path, name: str) -> None:
    clone = project / "child"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    path = clone / name
    target = tmp_path / "outside"
    if path.exists():
        path.rename(target)
    path.symlink_to(target)
    with pytest.raises(RefusalError, match="ordinary Git clone"):
        image.image_plan(project, tmp_path, IMAGE)


def test_child_change_during_approval(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = project / "child"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)

    def change(prompt: str) -> str:
        subprocess.run(
            ["git", "-C", str(clone), "config", "gc.pruneExpire", "now"], check=True
        )
        return "yes"

    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", change)
    with pytest.raises(RefusalError, match="changed during approval"):
        worktrees.setup_children(image.image_plan(project, tmp_path, IMAGE))
    assert "never" not in (clone / ".git/config").read_text()
    assert not (clone / ".git/worktrees").exists()


def test_parent_rejects_linked_sibling(project: Path, tmp_path: Path) -> None:
    linked = project / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: /unavailable")
    with pytest.raises(RefusalError, match="Launch a linked checkout separately"):
        image.image_plan(project, tmp_path, IMAGE)


def test_multi_ready_requires_pinned_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "t3-multi").touch()
    (tmp_path / "t3-uv").touch(mode=0o755)
    for status, expected in (("false", 1), ("true", 0)):
        monkeypatch.setattr(container, "READY", f"{status} && true\n")
        script = container._image_ready(True).replace(
            "/usr/local/libexec", str(tmp_path)
        )
        assert subprocess.run(["sh", "-ec", script]).returncode == expected


def test_parent_uv(tmp_path: Path) -> None:
    # Run the image wrapper against real uv with a disposable tools/cache root.
    real = shutil.which("uv")
    assert real
    (tmp_path / "t3-uv").symlink_to(real)
    marker = tmp_path / "t3-multi"
    marker.touch()
    wrapper = tmp_path / "uv"
    source = Path(__file__).parents[1] / "container/uv"
    wrapper.write_text(
        source.read_text()
        .replace("/usr/local/libexec", str(tmp_path))
        .replace("/cache/", f"{tmp_path}/cache/")
    )
    wrapper.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "UV_CACHE_DIR": str(tmp_path / "cache/uv"),
        "UV_OFFLINE": "1",
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "cache/venv"),
        "VIRTUAL_ENV": str(tmp_path / "cache/venv"),
    }
    for name in ("one", "two"):
        repo = tmp_path / name
        subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
        (repo / "pyproject.toml").write_text(f'[project]\nname="{name}"\nversion="0"\n')
    probe = Path(__file__).with_name("uv-parent.sh")
    subprocess.run(["sh", str(probe)], cwd=tmp_path, env=env, check=True)
    for args in (["--directory", "two", "sync"], ["run", "--project=two", "python"]):
        result = subprocess.run(
            ["uv", *args], cwd=tmp_path, env=env, capture_output=True
        )
        assert result.returncode and b"cd into" in result.stderr
    repo = tmp_path / "two"
    # A nested sync must leave an inline script's cached dependencies alone.
    overlay = tmp_path / "cache/uv/environments-v2/script"
    subprocess.run(["uv", "venv", str(overlay)], cwd=repo, env=env, check=True)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(overlay / "bin/python"),
            "only_two-1-py3-none-any.whl",
        ],
        cwd=repo,
        env=env,
        check=True,
    )
    subprocess.run(
        ["uv", "sync"], cwd=repo, env=dict(env, VIRTUAL_ENV=str(overlay)), check=True
    )
    subprocess.run([overlay / "bin/python", "-I", "-c", "import only_two"], check=True)
    for variable in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV"):
        custom = tmp_path / variable
        selected = dict(env, **{variable: str(custom)})
        if variable == "VIRTUAL_ENV":
            subprocess.run(["uv", "venv", str(custom)], cwd=repo, env=env, check=True)
        subprocess.run(["uv", "sync"], cwd=repo, env=selected, check=True)
        assert (custom / "pyvenv.cfg").exists()
        subprocess.run(
            ["uv", "pip", "install", "only_two-1-py3-none-any.whl"],
            cwd=repo,
            env=selected,
            check=True,
        )
        subprocess.run(
            [custom / "bin/python", "-I", "-c", "import only_two"], check=True
        )

    # A clone with no pyproject.toml can still use pip without a host .venv.
    plain = tmp_path / "plain"
    subprocess.run(["git", "init", "-q", str(plain)], env=env, check=True)
    subprocess.run(["uv", "venv"], cwd=plain, env=env, check=True)
    subprocess.run(
        ["uv", "pip", "install", str(repo / "only_two-1-py3-none-any.whl")],
        cwd=plain,
        env=env,
        check=True,
    )
    assert not (plain / ".venv").exists()
