"""Read a project through the devcontainer CLI and prepare a private override."""

import json
import os
import re
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

Config = dict[str, Any]
WRITE_GRANT = "CLAUDE_SANDBOX_ALLOW_WRITE"
LOGIN = "/user-terminal-config"
STATE = "/root/.t3"
RUN = "/run/user/t3-sandbox"
REQUIRED = (
    "--network=host",
    "--device=/dev/net/tun",
    "--security-opt=label=disable",
    "--security-opt=unmask=/proc/*",
)


class RefusalError(ValueError):
    """A devcontainer that the launcher cannot safely use."""


class LaunchInterruptedError(RefusalError):
    """A signal must stop selection even during configuration discovery."""


@dataclass(frozen=True)
class Plan:
    project: Path
    file: Path
    source_hash: bytes = field(repr=False)
    override: Config = field(repr=False)
    mounts: tuple[Config, ...] = field(repr=False)
    image: bool = False

    @property
    def lockfile(self) -> Path:
        return self.file.with_name(
            self.file.name.replace("devcontainer.", "devcontainer-lock.")
        )

    @property
    def identity(self) -> Path:
        return identity(self.project, self.image)


def identity(project: Path, image: bool) -> Path:
    # Image labels can never equal an absolute project path.
    return Path(project_key(project, True)) if image else project


def project_key(project: Path, image: bool = False) -> str:
    return ("image-" if image else "") + sha256(bytes(project)).hexdigest()


def config_file(project: Path) -> Path | None:
    """Only missing files select image mode. Propagate discovery errors."""
    for name in (".devcontainer/devcontainer.json", ".devcontainer.json"):
        file = project / name
        try:
            mode = file.stat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise RefusalError("Expected a regular devcontainer file")
        return file
    return None


def read_config(project: Path, cli: Sequence[str] = ("devcontainer",)) -> Plan:
    """Use the CLI for JSONC and local substitution. Never echo its diagnostics."""
    project = project.resolve(strict=True)
    file = config_file(project)
    if file is None:
        raise RefusalError("Missing devcontainer.json")
    before = sha256(file.read_bytes()).digest()
    try:
        result = subprocess.run(
            [
                *cli,
                "read-configuration",
                "--docker-path",
                "podman",
                "--mount-workspace-git-root",
                "false",
                "--workspace-folder",
                str(project),
                "--config",
                str(file),
                "--id-label",
                # A match would substitute that container's environment and ID.
                f"io.diamondlightsource.t3-sandbox.read={uuid4().hex}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=60,
        )
        config = json.loads(result.stdout)["configuration"]
        if not isinstance(config, dict):
            raise RefusalError("Invalid configuration")
    except LaunchInterruptedError:
        raise
    except subprocess.TimeoutExpired:
        raise RefusalError(
            "Reading devcontainer configuration timed out after 60s"
        ) from None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise RefusalError("Cannot read devcontainer configuration") from None
    config = cast(Config, config)
    config.pop("configFilePath", None)
    # The unsupported error below suggests --image, which would drop project
    # restrictions such as NO_FORGE. Refuse those first, without that hint.
    check_environment(config)
    # This only withholds the hint. The runArgs allowlist governs execution.
    args = config.get("runArgs", [])
    if isinstance(args, list) and any(
        isinstance(arg, str)
        and ("CLAUDE_SANDBOX_" in arg or "IS_SANDBOX" in arg or "--env-file" in arg)
        for arg in cast(list[object], args)
    ):
        raise RefusalError(
            "Jail setting or environment file in runArgs. "
            "Check the project's restrictions before choosing an image"
        )
    try:
        plan = prepare(project, file, config)
    except LaunchInterruptedError:
        raise
    except RefusalError as error:
        raise RefusalError(
            f"Unsupported project devcontainer: {error}. "
            "Run t3-sandbox --image to use the launcher image instead"
        ) from None
    if before != plan.source_hash:
        raise RefusalError("Devcontainer changed during CLI read")
    return plan


def check_socket(path: Path, *, host: bool = True) -> None:
    """Include aliases and directories that expose common engine endpoints."""
    if (host and path.is_socket()) or any(p.endswith(".sock") for p in path.parts):
        raise RefusalError("Socket mounts are unsupported")
    if host:
        if path == Path.home():
            raise RefusalError(
                "Cannot mount your home directory. For a parent mount, "
                "move the project into a subfolder."
            )
        # Rootless Podman can use XDG_RUNTIME_DIR or a temporary runtime dir.
        tmp = Path(os.environ.get("TMPDIR") or "/tmp")
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        for folder in (
            runtime,
            tmp / f"storage-run-{os.getuid()}",
            tmp / f"podman-run-{os.getuid()}",
        ):
            if (folder.resolve() / "podman/podman.sock").is_relative_to(path):
                raise RefusalError("Mount exposes container engine sockets")
    for endpoint in (
        "/run/docker.sock",
        "/run/podman/podman.sock",
        "/run/containerd/containerd.sock",
        "/run/user",
        "/var/run/docker.sock",
        "/var/run/podman/podman.sock",
        "/var/run/containerd/containerd.sock",
        "/var/run/user",
        str(Path.home() / ".docker/run/docker.sock"),
    ):
        if Path(endpoint).is_relative_to(path):
            raise RefusalError("Mount exposes container engine sockets")
    if re.match(r"^/(var/)?run/user/\d+(/podman)?$", str(path)):
        raise RefusalError("Mount exposes container engine sockets")


def mount_fields(value: Any) -> Config:
    """Accept only unambiguous bind and named-volume mounts, optionally read-only."""
    fields: Config = {}
    if isinstance(value, str):
        items = [part.partition("=")[::2] for part in value.split(",")]
    elif isinstance(value, dict):
        obj = cast(Config, value)
        items = list(obj.items())
    else:
        raise RefusalError("Invalid mount")
    aliases = {"src": "source", "dst": "target", "destination": "target"}
    aliases["ro"] = "readonly"
    named = next((v for k, v in items if aliases.get(k, k) == "target"), None)
    where = f" for mount target {ascii(named)}" if isinstance(named, str) else ""
    for key, val in items:
        key = aliases.get(key, key)
        if key == "readonly" and val in ("", "true") and key not in fields:
            fields["readonly"] = True
            continue
        if key in fields or key not in ("source", "target", "type"):
            # Echo only option-like words. A substituted value can be a key.
            name = ascii(key) if re.fullmatch(r"[a-z][a-z-]*", key) else "option"
            raise RefusalError(f"Unsupported or duplicate mount {name}{where}")
        if not isinstance(val, str) or not val or any(c in val for c in ',"\n\r\0'):
            raise RefusalError(f"Invalid or unresolved mount{where}")
        fields[key] = val
    if "$" in fields.get("target", ""):
        raise RefusalError("Unresolved mount target")
    target = Path(fields.get("target", ""))
    if not target.is_absolute() or ".." in target.parts or str(target).startswith("//"):
        raise RefusalError("Invalid mount target")
    fields["target"] = str(target)
    check_socket(target, host=False)
    if target.is_relative_to(RUN) or target.is_relative_to("/var" + RUN):
        raise RefusalError("Mount overlaps private launcher storage")
    source = fields.get("source", "")
    if fields.get("type") == "volume" and str(target) in (LOGIN, STATE):
        # This name is discarded after validation, never forwarded to Podman.
        source = source.replace("${devcontainerId}", "id")
    if "$" in source:
        raise RefusalError("Unresolved mount source")
    if fields.get("type") == "bind" and Path(source).is_absolute():
        check_socket(Path(source))
        path = Path(source).resolve()
        if any(c in str(path) for c in ',"\n\r$'):
            raise RefusalError("Ambiguous resolved mount source")
        check_socket(path)
        fields["source"] = str(path)
    elif fields.get("type") != "volume" or not re.fullmatch(r"[\w][\w.-]*", source):
        raise RefusalError(f"Unsupported mount source or type{where}")
    return fields


def mount_string(mount: Config) -> str:
    return ",".join(k if v is True else f"{k}={v}" for k, v in mount.items())


def _run_args(args: list[Any]) -> bool:
    # A denylist would have to understand short flags, combined flags, aliases,
    # option terminators and every way Podman can import more options.
    root = False
    it = iter(args)
    for arg in it:
        if arg in ("--net", "--network", "--device", "--security-opt", "--user", "-u"):
            arg = f"{arg}={next(it, None)}"
        if arg in ("--user=root", "--user=0", "-u=root", "-u=0", "-u0", "-uroot"):
            root = True
        elif arg not in (*REQUIRED, "--net=host"):
            raise RefusalError("Unsupported runArgs option")
    return root


def reserved_setting(name: str) -> bool:
    return name.startswith("CLAUDE_SANDBOX_") or name in (
        "IS_SANDBOX",
        "IS_SANDBOX_AGENT",
    )


def image_grant(config: Config, image: bool) -> str | None:
    env = config.get("containerEnv", {})
    if image and isinstance(env, dict):
        return cast(Config, env).get(WRITE_GRANT)
    return None


def check_environment(config: Config, grant: str | None = None) -> None:
    for key in ("remoteEnv", "containerEnv"):
        if not isinstance(config.get(key, {}), dict):
            raise RefusalError(f"Invalid {key}")
        env: Config = config.get(key, {})
        for name in env:
            if "=" in name or "$" in name or "\0" in name:
                raise RefusalError("Invalid environment name")
            if reserved_setting(name) and not (
                grant
                and key == "containerEnv"
                and name == WRITE_GRANT
                and env[name] == grant
            ):
                if name == "CLAUDE_SANDBOX_NO_FORGE":
                    raise RefusalError(
                        "Reserved jail environment setting CLAUDE_SANDBOX_NO_FORGE. "
                        "Set no-forge in the container's /etc/claude-sandbox.conf "
                        "before removing the project restriction"
                    )
                raise RefusalError(f"Reserved jail environment setting {ascii(name)}")
        if any(
            name in env
            for name in ("DOCKER_HOST", "CONTAINER_HOST", "CONTAINERD_ADDRESS")
        ):
            raise RefusalError("Container engine endpoints are unsupported")


def prepare(project: Path, file: Path, config: Config, *, image: bool = False) -> Plan:
    """Validate resolved input before offering approval. Leave the input intact."""
    project = project.resolve()
    if "dockerComposeFile" in config or "service" in config:
        raise RefusalError("Docker Compose is unsupported")
    if config.get("remoteUser") == "":
        config = config.copy()
        del config["remoteUser"]
    for key in ("containerUser", "remoteUser"):
        if config.get(key, "root") not in ("root", "0"):
            raise RefusalError("The devcontainer must run as root")
    if config.get("privileged", False) is not False or config.get("capAdd"):
        raise RefusalError("Extra privileges are unsupported")
    if not isinstance(config.get("features", {}), dict):
        raise RefusalError("Invalid features")
    requirements = config.get("hostRequirements", {})
    if (
        not isinstance(requirements, dict)
        or cast(Config, requirements).get("gpu", False) is not False
    ):
        raise RefusalError("GPU requests are unsupported")
    build = config.get("build", {})
    if not isinstance(build, dict) or config.get("securityOpt"):
        raise RefusalError("Unsupported build or security options")
    build = cast(Config, build)
    if build.get("options") or ("dockerFile" in config and "build" in config):
        raise RefusalError("Unsupported build options")
    dockerfile = build.get("dockerfile", config.get("dockerFile"))
    if dockerfile is not None and (not isinstance(dockerfile, str) or not dockerfile):
        raise RefusalError("Invalid Dockerfile")
    context = config.get("context") if "dockerFile" in config else build.get("context")
    if (context is not None and not isinstance(context, str)) or not isinstance(
        build.get("args", {}), dict
    ):
        raise RefusalError("Invalid build context or arguments")
    reference = config.get("image")
    if reference is not None and (
        not isinstance(reference, str) or reference.startswith("-")
    ):
        raise RefusalError("Invalid image")
    if not (reference or dockerfile):
        raise RefusalError("Missing image or Dockerfile")
    for key in ("runArgs", "mounts"):
        if not isinstance(config.get(key, []), list):
            raise RefusalError(f"Invalid {key}")
    check_environment(config, image_grant(config, image))
    root = _run_args(config.get("runArgs", []))
    workspace = mount_fields(
        config.get(
            "workspaceMount",
            {
                "type": "bind",
                "source": str(project),
                "target": f"/workspaces/{project.name}",
            },
        )
    )
    if workspace["type"] != "bind" or "readonly" in workspace:
        raise RefusalError("Expected a writable workspace bind")
    mounts = [mount_fields(m) for m in config.get("mounts", [])]
    mounts = [m for m in mounts if m["target"] not in (LOGIN, STATE)]
    if not image and any(
        m["type"] == "volume"
        and m["source"].startswith(
            ("t3-sandbox-image-", "t3-sandbox-cache-image-", "t3-sandbox-git-image-")
        )
        for m in mounts
    ):
        raise RefusalError("Launcher image volumes are private")
    mounts.extend(
        [
            mount_fields(
                {
                    "type": "bind",
                    "source": str(Path.home() / ".config/terminal-config"),
                    "target": LOGIN,
                }
            ),
            {
                "type": "volume",
                "source": f"t3-sandbox-{project_key(project, image)}",
                "target": STATE,
            },
        ]
    )
    targets: list[Path] = []
    for mount in [workspace, *mounts]:
        path = Path(mount["target"])
        if any(path.is_relative_to(t) or t.is_relative_to(path) for t in targets):
            raise RefusalError("Overlapping mount targets")
        targets.append(path)
    override = dict(
        config,
        runArgs=list(REQUIRED),
        # The CLI's object form cannot express read-only. Its string form is
        # passed to Podman unchanged.
        mounts=[mount_string(m) if "readonly" in m else m for m in mounts],
        workspaceMount=mount_string(workspace),
    )
    if image:
        override["runArgs"].extend(["--pull=never", f"--workdir={project}"])
    if root:
        override["containerUser"] = "root"
    if "containerUser" in override:
        # The CLI consults runArgs, not containerUser, when choosing keep-id.
        override["runArgs"].append("--user=root")
    if "workspaceMount" not in config:
        override.setdefault("workspaceFolder", workspace["target"])
    return Plan(
        project,
        file,
        sha256(file.read_bytes()).digest(),
        override,
        (workspace, *mounts),
        image,
    )
