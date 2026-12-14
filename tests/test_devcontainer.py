import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path

import pytest

from t3_sandbox import approval
from t3_sandbox.approval import approve, fingerprint
from t3_sandbox.config import (
    REQUIRED,
    Config,
    Plan,
    RefusalError,
    prepare,
    read_config,
)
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
            {
                "type": "volume",
                "source": "claude-sandbox-devcontainer-t3-${devcontainerId}",
                "target": "/root/.t3",
            },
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
label = sys.argv[sys.argv.index('--id-label')+1]
assert label.startswith("io.diamondlightsource.t3-sandbox.read=")
with open({str(tmp_path / "labels")!r},"a") as log:
    print(label,file=log)
print({json.dumps({"configuration": resolved})!r})
""")
    plan = read_config(project, [sys.executable, str(cli)])
    assert read_config(project, [sys.executable, str(cli)]).override == plan.override
    assert len(set((tmp_path / "labels").read_text().splitlines())) == 2
    assert "configFilePath" not in plan.override
    assert plan.override["workspaceFolder"] == "/workspaces/example"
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
        {"mounts": ["type=volume,src=cache-${devcontainerId},dst=/cache"]},
        {"mounts": ["type=volume,src=${devcontainerId},source=other,dst=/root/.t3"]},
        {"mounts": ["type=bind,src=/run/${devcontainerId}/docker.sock,dst=/root/.t3"]},
        {"containerUser": "1000"},
        {"privileged": True},
        {"hostRequirements": {"gpu": True}},
        {"hostRequirements": {"gpu": "optional"}},
        {"hostRequirements": {"gpu": {"cores": 2}}},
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
    plan = make_plan(project)
    with pytest.raises(RefusalError, match="outside"):
        approve(plan, state=project, terminal=Terminal("y"))
    for path in (project / "Dockerfile", plan.file, plan.file.parent / "extra"):
        with pytest.raises(RefusalError, match="terminal"):
            approve(plan, state=state, terminal=StringIO())
        approve(plan, state=state, terminal=Terminal("yes"))
        approve(plan, state=state, terminal=StringIO())
        path.write_text("changed")
        plan = make_plan(project)
    approve(plan, state=state, terminal=Terminal("yes"))
    with pytest.raises(RefusalError, match="terminal"):
        approve(
            make_plan(project, remoteEnv={"X": "value"}),
            state=state,
            terminal=StringIO(),
        )
    assert len(next(state.iterdir()).read_text()) == 64


def inspected(plan: Plan) -> Config:
    """Synthetic subset of Podman inspect for a created container."""
    return {
        "Config": {"User": "root", "Labels": {}, "Env": ["PATH=/usr/bin:/bin"]},
        "EffectiveCaps": ["CAP_CHOWN", "CAP_SETUID"],
        "BoundingCaps": ["CAP_CHOWN", "CAP_SETUID"],
        "HostConfig": {"NetworkMode": "host", "Privileged": False, "CapAdd": None},
        "Mounts": [
            {
                "Type": m["type"],
                "Destination": m["target"],
                ("Source" if m["type"] == "bind" else "Name"): m["source"],
                "RW": not m.get("readonly"),
            }
            for m in plan.mounts
        ],
    }


def test_inspect(project: Path) -> None:
    plan = make_plan(project)
    container = inspected(plan)
    check_inspection(plan, [container])
    container["HostConfig"]["SecurityOpt"] = ["label=disable,label=disable"]
    check_inspection(plan, [container])
    for key, value in (
        ("SecurityOpt", ["label=disable,label=other"]),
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
        [dict(container, BoundingCaps=None)],
        [{key: value for key, value in container.items() if key != "EffectiveCaps"}],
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


@pytest.mark.parametrize(
    "target", ["/run/user/t3-sandbox", "/var/run/user/t3-sandbox/log"]
)
def test_private_runtime_mount(project: Path, target: str) -> None:
    with pytest.raises(RefusalError, match="private launcher storage"):
        make_plan(project, workspaceMount=f"type=bind,src={project},dst={target}")


def test_socket_alias(project: Path) -> None:
    alias = project / "alias"
    alias.symlink_to("/var/run/docker.sock")
    with pytest.raises(RefusalError, match="Socket"):
        make_plan(project, mounts=[f"type=bind,src={alias},dst=/tmp/alias"])


@pytest.mark.parametrize(
    "raw",
    [
        '{"remoteUser":"dev"}',
        '[{"remoteUser":"0"},{"remoteUser":"user"}]',
        "null",
        "broken",
        "[1]",
        '{"remoteUser":42}',
        '{"remoteUser":null}',
    ],
)
def test_image_user(project: Path, raw: str) -> None:
    plan = make_plan(project)
    data = inspected(plan)
    data["Config"]["Labels"]["devcontainer.metadata"] = raw
    with pytest.raises(RefusalError):
        check_inspection(plan, [data])


@pytest.mark.parametrize(
    "config", [{"runArgs": ["--user=root"]}, {"containerUser": "root"}]
)
def test_root_override_for_cli_user_mapping(project: Path, config: Config) -> None:
    plan = make_plan(project, **config)
    assert plan.override["runArgs"] == [*REQUIRED, "--user=root"]


def test_user_precedence_and_default_workspace(project: Path) -> None:
    plan = make_plan(project, runArgs=["-u", "0"])
    assert plan.override["containerUser"] == "root"
    assert (
        plan.override["workspaceFolder"]
        == plan.mounts[0]["target"]
        == "/workspaces/example"
    )
    data = inspected(plan)
    labels = data["Config"]["Labels"]
    labels["devcontainer.metadata"] = '[{"remoteUser":"dev"},{"remoteUser":"root"}]'
    check_inspection(plan, [data])
    labels["devcontainer.metadata"] = '{"remoteUser":"dev"}'
    check_inspection(make_plan(project, remoteUser="0"), [data])
    labels["devcontainer.metadata"] = "bad"
    with pytest.raises(RefusalError):
        check_inspection(make_plan(project, remoteUser="root"), [data])


def test_cli_source_changes(project: Path) -> None:
    cli = [
        sys.executable,
        "-c",
        """import sys, pathlib
print('{"configuration":{"image":"example"}}')
if 'edit' in sys.argv:
    pathlib.Path(sys.argv[sys.argv.index('--config')+1]).write_text('changed')
""",
    ]
    plan = read_config(project, cli)
    plan.file.write_text("after read")
    with pytest.raises(RefusalError, match="changed"):
        approve(plan, terminal=Terminal("yes"))
    plan = read_config(project, cli)
    approve(plan, terminal=Terminal("yes"))
    plan.file.write_text("after approval")
    with pytest.raises(RefusalError, match="changed"):
        approve(plan, terminal=StringIO())
    with pytest.raises(RefusalError, match="changed during CLI"):
        read_config(project, [*cli, "edit"])


@pytest.mark.parametrize("legacy", [True, False])
def test_host_summary(project: Path, legacy: bool) -> None:
    build: Config = (
        {"dockerFile": "../Dockerfile", "context": "../.."}
        if legacy
        else {
            "build": {"dockerfile": "../Dockerfile", "args": {"BUILD_KEY": "sensitive"}}
        }
    )
    plan = prepare(
        project,
        project / ".devcontainer/devcontainer.json",
        {
            **build,
            "containerEnv": {"API_KEY": "sensitive"},
            "remoteEnv": {"AUTH": "sensitive"},
            "initializeCommand": {
                "setup": "git clone sensitive && curl sensitive",
                "other": ["sh", "-c", "sensitive"],
            },
        },
    )
    output = StringIO()
    approve(plan, terminal=Terminal("y"), output=output)
    report = output.getvalue()
    assert "Complex shell command hidden" in report and "argv sh …" in report
    assert str(plan.file) in report and str(project / "Dockerfile") in report
    assert f"Build context {str(project.parent if legacy else project)!r}" in report
    assert "API_KEY" in report and "AUTH" in report and "sensitive" not in report
    if not legacy:
        assert "BUILD_KEY" in report


def test_created_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise native inspect before start, without an image or project code."""
    if not shutil.which("podman") or os.getuid() == 0:
        if os.environ.get("JAIL_NETNS_REQUIRE") == "1":
            pytest.fail("CI requires rootless Podman")
        pytest.skip("needs rootless podman")

    def podman(*args: str) -> str:
        return subprocess.check_output(["podman", *args], text=True, timeout=30).strip()

    assert podman("info", "--format", "{{.Host.Security.Rootless}}") == "true"
    project = tmp_path / "project"
    project.mkdir()
    file = project / ".devcontainer.json"
    file.write_text('{"image":"unused"}')
    with monkeypatch.context() as patch:
        patch.setenv("HOME", str(tmp_path))
        (tmp_path / ".config/terminal-config").mkdir(parents=True)
        plan = prepare(project, file, json.loads(file.read_text()))
    rootfs = tmp_path / "empty"
    rootfs.mkdir()
    # The Linux devcontainer CLI adds this before the project runArgs.
    args: list[str] = ["--security-opt", "label=disable", *REQUIRED]
    for mount in plan.mounts:
        args.extend(["--mount", ",".join(f"{k}={v}" for k, v in mount.items())])
    volume = plan.mounts[-1]["source"]
    podman("volume", "create", volume)
    try:
        cid = podman(
            "create",
            *args,
            "--label",
            'devcontainer.metadata={"remoteUser":"root"}',
            "--rootfs",
            str(rootfs),
            "/bin/false",
        )
        try:
            data = json.loads(podman("container", "inspect", cid))
            assert not data[0]["State"]["Running"]
            check_inspection(plan, data)
        finally:
            podman("rm", cid)
    finally:
        podman("volume", "rm", volume)


def test_empty_remote_user(project: Path) -> None:
    plan = make_plan(project, remoteUser="")
    assert "remoteUser" not in plan.override
    data = inspected(plan)
    check_inspection(plan, [data])
    data["Config"]["Labels"]["devcontainer.metadata"] = '{"remoteUser":"dev"}'
    with pytest.raises(RefusalError, match="Remote user"):
        check_inspection(plan, [data])


def test_host_command_history(project: Path) -> None:
    for command, status in (
        ("mkdir sensitive", "NEW"),
        ("mkdir sensitive", "UNCHANGED"),
        ("mkdir sensitive\ncurl sensitive", "CHANGED"),
        ("mkdir # sensitive\ncurl sensitive", "CHANGED"),
        ("mkdir `curl sensitive`", "CHANGED"),
        ("mkdir $(curl sensitive)", "CHANGED"),
    ):
        plan = make_plan(project, initializeCommand=command)
        output = StringIO()
        approve(plan, terminal=Terminal("yes"), output=output)
        report = output.getvalue()
        assert report.startswith(status + " configuration")
        assert "External scripts are not checked" in report
        assert "sensitive" not in report
        if status == "CHANGED":
            assert "Review the source" in report and "mkdir" not in report


def test_image_features(project: Path) -> None:
    for invalid in (None, [1]):
        with pytest.raises(RefusalError, match="features"):
            make_plan(project, features=invalid)
    plan = prepare(
        project,
        project / ".devcontainer/devcontainer.json",
        {
            "image": "ghcr.io/org/image:sensitive",
            "features": {
                "./local-tool": {},
                "ghcr.io/org/tool:1": {"option": "sensitive"},
                "https://sensitive@example.org/tool": {},
            },
        },
    )
    output = StringIO()
    approve(plan, terminal=Terminal("y"), output=output)
    report = output.getvalue()
    assert "Feature './local-tool'" in report
    assert "Image ghcr.io/org/image" in report and "Feature ghcr.io/org/tool" in report
    assert "sensitive" not in report


def test_runtime_socket_dirs(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    for name in ("runtime", f"storage-run-{os.getuid()}", f"podman-run-{os.getuid()}"):
        with pytest.raises(RefusalError, match="engine sockets"):
            make_plan(
                project, mounts=[f"type=bind,src={tmp_path / name}/podman,dst=/other"]
            )


@pytest.mark.parametrize("location", ["project", "parent", "extra", "login"])
@pytest.mark.parametrize("editable", [True, False])
def test_protect_launcher(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    editable: bool,
) -> None:
    extra = tmp_path / "extra"
    alias = tmp_path / "alias"
    alias.symlink_to(extra)
    plan = make_plan(
        project,
        workspaceMount=f"source={project.parent},target=/workspaces,type=bind",
        mounts=[f"source={alias},target=/extra,type=bind"],
    )
    approve(plan, terminal=Terminal("yes"))
    exposed = {
        "project": project,
        "parent": project.parent / "launcher",
        "extra": extra,
        "login": Path.home() / ".config/terminal-config",
    }[location]
    if editable:
        monkeypatch.setattr(approval, "__file__", str(exposed / "src/pkg/approval.py"))
    else:
        monkeypatch.setattr(sys, "prefix", str(exposed / ".venv"))
    with pytest.raises(RefusalError, match="Install t3-sandbox"):
        approve(plan, terminal=StringIO())


@pytest.mark.parametrize("key", ["containerEnv", "remoteEnv"])
@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE_SANDBOX_ALLOW_WRITE",
        "CLAUDE_SANDBOX_T3_AGENTS",
        "CLAUDE_SANDBOX_WORKSPACE_ROOT",
        "CLAUDE_SANDBOX_UNKNOWN",
        "IS_SANDBOX",
        "IS_SANDBOX_AGENT",
    ],
)
def test_reserved_settings(project: Path, key: str, name: str) -> None:
    settings = {key: {name: "sensitive"}}
    with pytest.raises(RefusalError, match="Reserved"):
        make_plan(project, **settings)
    plan = make_plan(project)
    data = inspected(plan)
    data["Config"]["Labels"]["devcontainer.metadata"] = json.dumps([settings, {}])
    with pytest.raises(RefusalError, match="Reserved"):
        check_inspection(plan, [data])
    data = inspected(plan)
    data["Config"]["Env"].append(f"{name}=sensitive")
    with pytest.raises(RefusalError, match="jail") as error:
        check_inspection(plan, [data])
    assert "sensitive" not in str(error.value)


def test_feature_approval(project: Path) -> None:
    file = project / ".devcontainer.json"
    file.write_text("{}")
    hooks = (
        "onCreateCommand",
        "updateContentCommand",
        "postCreateCommand",
        "postStartCommand",
        "postAttachCommand",
    )
    plan = prepare(
        project,
        file,
        {
            "image": "base",
            "features": {"example/feature:1": {}},
            **dict.fromkeys(hooks, "sensitive"),
        },
    )
    lock = project / ".devcontainer-lock.json"
    original = fingerprint(plan)
    for content, status in [(None, "absent"), ("{}", "frozen"), ("changed", "frozen")]:
        if content:
            lock.write_text(content)
        output = StringIO()
        approve(plan, terminal=Terminal("y"), output=output)
        report = output.getvalue()
        assert all(hook in report for hook in hooks)
        assert "sensitive" not in report and "outside the jail" in report
        assert "transitive Features" in report and status in report
    lock.unlink()
    assert fingerprint(plan) == original
    with pytest.raises(RefusalError, match="terminal"):
        approve(plan, terminal=StringIO())
    lock.symlink_to(project / "missing")
    with pytest.raises(RefusalError, match="regular"):
        fingerprint(plan)


def test_project_defaults(project: Path) -> None:
    file = Path(__file__).parents[1] / ".devcontainer/devcontainer.json"
    lines = file.read_text().splitlines()
    config = json.loads(
        "\n".join(s for s in lines if not s.lstrip().startswith("//")).replace(
            "${localWorkspaceFolder}", str(project)
        )
    )
    plan = prepare(project, project / ".devcontainer/devcontainer.json", config)
    assert plan.override["remoteEnv"]["PATH"].startswith("${containerEnv:PATH}:/cache/")
    check_inspection(plan, [inspected(plan)])


def test_image_environment(project: Path) -> None:
    image = "b" * 64
    common = project.parent / "main/.git"
    key = "CLAUDE_SANDBOX_ALLOW_WRITE"
    plan = prepare(
        project,
        project / ".devcontainer/devcontainer.json",
        {"image": image, "containerEnv": {key: str(common)}},
        image=True,
    )
    data = inspected(plan)
    data["Image"] = image
    data["Config"]["WorkingDir"] = str(project)
    grant = f"{key}={common}"
    defaults = [
        "PATH=/usr/local/bin:/usr/bin:/bin:/cache/venv/bin",
        "UV_CACHE_DIR=/cache/uv",
        "VIRTUAL_ENV=/cache/venv",
    ]
    data["Config"]["Env"] = defaults + [grant]
    labels = data["Config"]["Labels"]
    labels["devcontainer.metadata"] = json.dumps(
        [
            {"remoteUser": "root"},
            {"containerEnv": {key: str(common)}, "overrideCommand": False},
        ]
    )
    check_inspection(plan, [data])
    for setting in (
        {"containerEnv": {key: str(common) + "/other"}},
        {"remoteEnv": {key: str(common)}},
        {"containerEnv": {"IS_SANDBOX": "1"}},
    ):
        bad = deepcopy(data)
        bad["Config"]["Labels"]["devcontainer.metadata"] = json.dumps([setting])
        with pytest.raises(RefusalError, match="Reserved"):
            check_inspection(plan, [bad])
    for extra in (
        [],
        [grant, grant],
        [grant, "CLAUDE_SANDBOX_T3_AGENTS=pi"],
        [grant + "/other"],
        [None],
    ):
        data["Config"]["Env"] = defaults + extra
        with pytest.raises(RefusalError):
            check_inspection(plan, [data])
    data["Config"]["Env"] = defaults
    standalone = replace(plan, override={"image": image})
    with pytest.raises(RefusalError, match="Reserved"):
        check_inspection(standalone, [data])
    labels.clear()
    check_inspection(standalone, [data])


def test_base_interpreter(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "base_prefix", str(project / "python"))
    with pytest.raises(RefusalError, match="Install t3-sandbox"):
        approve(make_plan(project), terminal=Terminal("y"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setattr(sys, "prefix", "/usr")
    approval.check_launcher(Path("/usr/share/doc"))
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    with pytest.raises(RefusalError, match="Install t3-sandbox"):
        approval.check_launcher(Path("/usr/bin"))
    with pytest.raises(RefusalError, match="Install t3-sandbox"):
        approval.check_launcher(Path("/usr"))

    with pytest.raises(RefusalError, match="Install t3-sandbox"):
        approval.check_launcher(Path(os.__file__).resolve().parent / "site-packages")


@pytest.mark.parametrize("privileged", [False, True])
def test_no_fallback_dropping_jail_policy(project: Path, privileged: bool) -> None:
    config = {
        "image": "example",
        "privileged": privileged,
        "remoteEnv": {"CLAUDE_SANDBOX_NO_FORGE": "sensitive"},
    }
    output = json.dumps({"configuration": config})
    with pytest.raises(RefusalError, match="NO_FORGE") as error:
        read_config(project, [sys.executable, "-c", f"print({output!r})"])
    assert "no-forge" in str(error.value)
    assert "--image" not in str(error.value)
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    "args",
    [
        ["-e", "CLAUDE_SANDBOX_NO_FORGE=1"],
        ["--env=CLAUDE_SANDBOX_NO_FORGE=1"],
        ["-eIS_SANDBOX_AGENT=sensitive"],
        ["--env-file=sensitive"],
    ],
)
def test_no_fallback_for_run_args_policy(project: Path, args: list[str]) -> None:
    config = {"image": "example", "runArgs": ["--privileged", *args]}
    output = json.dumps({"configuration": config})
    with pytest.raises(RefusalError, match="runArgs") as error:
        read_config(project, [sys.executable, "-c", f"print({output!r})"])
    assert "--image" not in str(error.value)
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize("flag", ["readonly", "ro", "readonly=true", "ro=true"])
def test_read_only_mount(project: Path, tmp_path: Path, flag: str) -> None:
    source = tmp_path / "dls_sw"
    source.mkdir()
    mount = f"type=bind,source={source},target=/dls_sw,{flag}"
    plan = make_plan(project, mounts=[mount])
    assert plan.override["mounts"] == [
        f"type=bind,source={source},target=/dls_sw,readonly",
        *plan.mounts[2:],
    ]
    output = StringIO()
    approve(plan, state=tmp_path / "state", terminal=Terminal("y"), output=output)
    assert f"bind {str(source)!r} -> '/dls_sw' (read-only)" in output.getvalue()
    container = inspected(plan)
    check_inspection(plan, [container])
    for rw in (True, None):
        changed = deepcopy(container)
        mount = next(m for m in changed["Mounts"] if m["Destination"] == "/dls_sw")
        mount["RW"] = rw
        with pytest.raises(RefusalError, match="read-only"):
            check_inspection(plan, [changed])


@pytest.mark.parametrize(
    "config",
    [
        {"mounts": ["type=bind,source=/tmp,target=/a,readonly=false"]},
        {"mounts": ["type=bind,source=/tmp,target=/a,ro,readonly"]},
        {"mounts": [{"type": "bind", "source": "/tmp", "target": "/a", "ro": True}]},
    ],
)
def test_refuse_read_only_variants(project: Path, config: Config) -> None:
    with pytest.raises(RefusalError):
        make_plan(project, **config)
    with pytest.raises(RefusalError, match="writable workspace"):
        make_plan(project, workspaceMount="type=bind,src=/srv,dst=/w,readonly")


def test_unsupported_names_option_and_target(project: Path) -> None:
    mounts = ["type=bind,source=/tmp,target=/dls_sw,bind-propagation=rslave"]
    with pytest.raises(RefusalError, match="'bind-propagation' for mount target"):
        make_plan(project, mounts=mounts)
    # A substituted value can end up as an option name. Never echo it.
    with pytest.raises(RefusalError, match="option for mount target '/a'") as error:
        make_plan(project, mounts=["type=bind,source=/tmp,target=/a,Sensitive"])
    assert "Sensitive" not in str(error.value)
    for mount in ("type=bind,source=,target=/a", "type=tmpfs,target=/a"):
        with pytest.raises(RefusalError, match="for mount target '/a'"):
            make_plan(project, mounts=[mount])


def test_unsupported_stops_with_image_hint(project: Path) -> None:
    config = {"image": "example", "mounts": ["type=bind,src=/tmp,dst=/a,z"]}
    output = json.dumps({"configuration": config})
    with pytest.raises(RefusalError, match="'z' for mount target '/a'") as error:
        read_config(project, [sys.executable, "-c", f"print({output!r})"])
    assert "Unsupported project devcontainer" in str(error.value)
    assert "--image" in str(error.value)


def test_project_conf_in_prompt(project: Path, tmp_path: Path) -> None:
    output = StringIO()
    approve(
        make_plan(project), state=tmp_path / "a", terminal=Terminal("y"), output=output
    )
    assert "claude-sandbox.conf" not in output.getvalue()
    (project / ".devcontainer/claude-sandbox.conf").write_text("allow-write = /x\n")
    output = StringIO()
    approve(
        make_plan(project), state=tmp_path / "b", terminal=Terminal("y"), output=output
    )
    assert "claude-sandbox.conf replaces the sandbox's jail policy" in output.getvalue()
