import json
import sys
from copy import deepcopy
from io import StringIO
from pathlib import Path

import pytest

from t3_sandbox.approval import approve
from t3_sandbox.config import REQUIRED, Config, Plan, RefusalError, prepare, read_config
from t3_sandbox.inspection import check_inspection


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".config/terminal-config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    folder = tmp_path / "projects/example/.devcontainer"
    folder.mkdir(parents=True)
    (folder / "devcontainer.json").write_text('// JSONC\n{"image":"example"}')
    (folder.parent / "Dockerfile").write_text("FROM example")
    return folder.parent


def make_plan(project: Path, **config: object) -> Plan:
    return prepare(
        project,
        project / ".devcontainer/devcontainer.json",
        {"build": {"dockerfile": "../Dockerfile"}, **config},
    )


def test_dls(project: Path, tmp_path: Path) -> None:
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    resolved = {
        "configFilePath": "unused",
        "build": {"dockerfile": "../Dockerfile", "target": "developer"},
        "workspaceMount": f"src={project}/..,target=/workspaces,type=bind",
        "workspaceFolder": "/workspaces/example",
        "remoteEnv": {"PATH": "/cache/bin:${containerEnv:PATH}", "TOKEN": "sensitive"},
        "initializeCommand": "mkdir -p /example",
        "runArgs": [
            "--net=host",
            "--security-opt=label=disable",
            "--device",
            "/dev/net/tun",
        ],
        "mounts": [
            {"type": "bind", "source": "/other", "target": "/user-terminal-config"},
            "type=volume,source=other,dst=/root/.t3",
            {
                "type": "volume",
                "source": "devcontainer-shared-cache",
                "target": "/cache",
            },
        ],
    }
    cli = tmp_path / "cli.py"
    cli.write_text(f"""import sys
assert sys.argv[1:4] == ['read-configuration','--docker-path','podman']
assert sys.argv[sys.argv.index('--workspace-folder')+1] == {str(project)!r}
print({json.dumps({"configuration": resolved})!r})
""")
    plan = read_config(project, [sys.executable, str(cli)])
    assert "configFilePath" not in plan.override
    assert plan.override["remoteEnv"] == resolved["remoteEnv"]
    assert plan.override["runArgs"] == list(REQUIRED)
    assert plan.mounts[0]["source"] == str(project.parent)
    assert plan.mounts[1]["source"] == "devcontainer-shared-cache"
    assert plan.mounts[2]["source"] == str(Path.home() / ".config/terminal-config")
    assert plan.mounts[3]["source"].startswith("t3-sandbox-")
    output = StringIO()
    for _ in range(2):
        approve(plan, terminal=Terminal("y\n"), output=output)
    assert output.getvalue().count("ON THE HOST") == 2
    assert str(project.parent) in output.getvalue()
    assert "--network=host" in output.getvalue()
    assert "sensitive" not in output.getvalue() + repr(plan)
    with pytest.raises(RefusalError, match="terminal"):
        approve(plan, terminal=StringIO("yes"))
    assert before == {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "config",
    [
        {"dockerComposeFile": "compose.yaml"},
        {"remoteUser": "dev"},
        {"containerUser": "1000"},
        {"privileged": True},
        {"capAdd": ["SYS_ADMIN"]},
        {"securityOpt": ["seccomp=unconfined"]},
        {"build": {"dockerfile": "Dockerfile", "options": ["--privileged"]}},
        {"containerEnv": {"DOCKER_HOST": "unix:///run/docker.sock"}},
        {"workspaceMount": "type=bind,src=/run,dst=/tmp"},
        {
            "mounts": [
                {"type": "bind", "source": "/run/user/123/podman", "target": "/a"}
            ]
        },
        {"mounts": ["type=bind,source=/tmp,destination=/root/.t3/sub"]},
        {"mounts": ["type=bind,src=/tmp,source=/run,target=/x"]},
        {"mounts": ["type=bind,src=/tmp,dst=/var/run/docker.sock"]},
        {"mounts": ["type=bind,src=/run/docker.sock,dst=/user-terminal-config"]},
        {"mounts": ["type=volume,source=v,target=/cache,volume-opt=device=/run"]},
        *[
            {"runArgs": args}
            for args in (
                ["--privileged=true"],
                ["--net", "bridge"],
                ["--network=none"],
                ["-u1000"],
                ["--user", "dev"],
                ["--cap-add=ALL"],
                ["--security-opt", "label=enable"],
                ["--device=/dev/sda"],
                ["--mount", "type=bind,src=/run,dst=/x"],
                ["-v/var/run/docker.sock:/tmp/x"],
                ["--volumes-from=other"],
                ["--pid=host"],
            )
        ],
    ],
)
def test_refuse(project: Path, config: Config) -> None:
    with pytest.raises(RefusalError):
        make_plan(project, **config)


def test_approval(project: Path, tmp_path: Path) -> None:
    plan = make_plan(project)
    state = tmp_path / "state"
    with pytest.raises(RefusalError, match="declined"):
        approve(plan, state=state, terminal=Terminal("n"))
    with pytest.raises(RefusalError, match="Previously declined"):
        approve(plan, state=state, terminal=Terminal("yes"))
    plan.file.write_text("changed after decline")
    with pytest.raises(RefusalError, match="outside"):
        approve(plan, state=project, terminal=Terminal("y"))
    for path in (project / "Dockerfile", plan.file, plan.file.parent / "extra"):
        with pytest.raises(RefusalError, match="terminal"):
            approve(plan, state=state, terminal=StringIO())
        approve(plan, state=state, terminal=Terminal("yes"))
        approve(plan, state=state, terminal=StringIO())
        path.write_text("changed")
    approve(plan, state=state, terminal=Terminal("yes"))
    with pytest.raises(RefusalError, match="terminal"):
        approve(
            make_plan(project, remoteEnv={"X": "value"}),
            state=state,
            terminal=StringIO(),
        )
    assert len(next(state.iterdir()).read_text()) == 64


def test_inspect(project: Path) -> None:
    plan = make_plan(project)
    container: Config = {
        "Config": {"User": "root"},
        "HostConfig": {"NetworkMode": "host", "Privileged": False, "CapAdd": None},
        "Mounts": [
            {
                "Type": m["type"],
                "Destination": m["target"],
                ("Source" if m["type"] == "bind" else "Name"): m["source"],
            }
            for m in plan.mounts
        ],
    }
    check_inspection(plan, [container])
    for key, value in (
        ("Privileged", True),
        ("CapAdd", ["CAP_SYS_ADMIN"]),
        ("NetworkMode", "private"),
        ("SecurityOpt", ["seccomp=unconfined"]),
    ):
        changed = deepcopy(container)
        changed["HostConfig"][key] = value
        with pytest.raises(RefusalError):
            check_inspection(plan, [changed])
    invalid: tuple[list[Config], ...] = (
        [],
        [{}],
        [container, container],
        [dict(container, Config={"User": "dev"})],
        [dict(container, EffectiveCaps=["CAP_SYS_ADMIN"])],
        [dict(container, Mounts=container["Mounts"][:-1])],
        [dict(container, Mounts=[*container["Mounts"], {"Destination": "/extra"}])],
    )
    for data in invalid:
        with pytest.raises(RefusalError):
            check_inspection(plan, data)
    for index, key, source in (
        (0, "Source", "/tmp"),
        (1, "Source", "/run"),
        (2, "Name", "other"),
    ):
        changed = deepcopy(container)
        changed["Mounts"][index][key] = source
        with pytest.raises(RefusalError):
            check_inspection(plan, [changed])


def test_prompt_change_and_host_secret(project: Path, tmp_path: Path) -> None:
    plan = make_plan(project, initializeCommand=["sh", "-c", "sensitive"])

    class ChangingTerminal(Terminal):
        def readline(self, size: int = -1) -> str:
            plan.file.write_text("edited")
            return "yes"

    output = StringIO()
    with pytest.raises(RefusalError, match="changed during"):
        approve(
            plan, terminal=ChangingTerminal(), output=output, state=tmp_path / "state"
        )
    assert "sensitive" not in output.getvalue()


def test_cli_failure_hides_diagnostics(project: Path) -> None:
    with pytest.raises(RefusalError, match="^Cannot read devcontainer configuration$"):
        read_config(project, [sys.executable, "-c", "raise SystemExit('sensitive')"])


def test_socket_alias(project: Path) -> None:
    alias = project / "alias"
    alias.symlink_to("/var/run/docker.sock")
    with pytest.raises(RefusalError, match="Socket"):
        make_plan(project, mounts=[f"type=bind,src={alias},dst=/tmp/alias"])
