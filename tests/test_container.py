# pyright: reportPrivateUsage=false

import json
import shutil
import sys
from io import StringIO
from pathlib import Path

import pytest

from t3_sandbox import container, engine, tools
from t3_sandbox.approval import approve, fingerprint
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
        ["rm", CID],
        ["build", "."],
    ):
        with pytest.raises(RefusalError):
            engine.guarded(tmp_path, args)
    for args in (["start", CID], ["exec", "-i", "-u", "root", CID, "/bin/sh"]):
        assert engine.guarded(tmp_path, args) == args


def test_timeout(plan: Plan, tmp_path: Path) -> None:
    with pytest.raises(RefusalError, match="timed out"):
        container._up(
            [sys.executable, "-c", "import time; time.sleep(30)"], plan, tmp_path, 0.1
        )


@pytest.mark.parametrize("existing", ["foreign", "running", "stopped", "new"])
def test_failed_launch(
    plan: Plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    folder = tmp_path / "private"
    folder.mkdir()
    changes: list[tuple[str, ...]] = []

    def podman(*args: str) -> str:
        if args[0] == "ps":
            return "" if existing == "new" else CID
        changes.append(args)
        return ""

    def inspect(cid: str, project: Path) -> Config:
        return {"State": {"Running": existing == "running"}}

    def fail(*args: object) -> None:
        if existing == "new":
            (folder / "created").write_text(CID)
        else:
            assert (folder / "checked").read_text() == CID
        raise RefusalError("failed")

    if existing != "foreign":
        (tmp_path / (project_key(plan.project) + ".container")).write_text(
            f"{CID}\n{fingerprint(plan)}"
        )
    monkeypatch.setattr(container, "podman", podman)
    monkeypatch.setattr(container, "inspect", inspect)

    def checked(*args: object) -> None:
        pass

    monkeypatch.setattr(container, "check_inspection", checked)
    monkeypatch.setattr(container, "_up", fail)
    with pytest.raises(
        RefusalError, match="Unrecognised" if existing == "foreign" else "failed"
    ):
        container._launch(plan, [], folder, existing == "foreign", 10)
    assert changes == {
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
