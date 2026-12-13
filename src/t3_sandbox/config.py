"""Read a project through the devcontainer CLI and prepare a private override."""

import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

Config = dict[str, Any]
LOGIN = "/user-terminal-config"
STATE = "/root/.t3"
REQUIRED = (
    "--network=host",
    "--device=/dev/net/tun",
    "--security-opt=label=disable",
    "--security-opt=unmask=/proc/*",
)


class RefusalError(ValueError):
    """A devcontainer that the launcher cannot safely use."""


@dataclass(frozen=True)
class Plan:
    project: Path
    file: Path
    override: Config = field(repr=False)
    mounts: tuple[Config, ...] = field(repr=False)


def project_key(project: Path) -> str:
    return sha256(bytes(project)).hexdigest()


def read_config(project: Path, cli: Sequence[str] = ("devcontainer",)) -> Plan:
    """Use the CLI for JSONC and local substitution. Never echo its diagnostics."""
    project = project.resolve(strict=True)
    file = project / ".devcontainer/devcontainer.json"
    if not file.is_file():
        file = project / ".devcontainer.json"
    if not file.is_file():
        raise RefusalError("Missing devcontainer.json")
    try:
        result = subprocess.run(
            [
                *cli,
                "read-configuration",
                "--docker-path",
                "podman",
                "--workspace-folder",
                str(project),
                "--config",
                str(file),
                "--id-label",
                f"io.diamondlightsource.t3-sandbox.project={project}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=60,
        )
        config = json.loads(result.stdout)["configuration"]
        if not isinstance(config, dict):
            raise RefusalError("Invalid configuration")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise RefusalError("Cannot read devcontainer configuration") from None
    config = cast(Config, config)
    config.pop("configFilePath", None)
    return prepare(project, file, config)


def check_socket(path: Path, *, host: bool = True) -> None:
    """Include aliases and directories that expose common engine endpoints."""
    if (host and path.is_socket()) or any(p.endswith(".sock") for p in path.parts):
        raise RefusalError("Socket mounts are unsupported")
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
    """Accept only unambiguous bind and named-volume mounts."""
    fields: Config = {}
    if isinstance(value, str):
        items = [part.partition("=")[::2] for part in value.split(",")]
    elif isinstance(value, dict):
        obj = cast(Config, value)
        items = list(obj.items())
    else:
        raise RefusalError("Invalid mount")
    for key, val in items:
        key = {"src": "source", "dst": "target", "destination": "target"}.get(key, key)
        if key in fields or key not in ("source", "target", "type"):
            raise RefusalError("Unsupported or duplicate mount option")
        if not isinstance(val, str) or not val or any(c in val for c in ',"\n\r\0$'):
            raise RefusalError("Invalid or unresolved mount")
        fields[key] = val
    target = Path(fields.get("target", ""))
    if not target.is_absolute() or ".." in target.parts or str(target).startswith("//"):
        raise RefusalError("Invalid mount target")
    fields["target"] = str(target)
    check_socket(target, host=False)
    source = fields.get("source", "")
    if fields.get("type") == "bind" and Path(source).is_absolute():
        check_socket(Path(source))
        path = Path(source).resolve()
        if any(c in str(path) for c in ',"\n\r$'):
            raise RefusalError("Ambiguous resolved mount source")
        check_socket(path)
        fields["source"] = str(path)
    elif fields.get("type") != "volume" or not re.fullmatch(r"[\w][\w.-]*", source):
        raise RefusalError("Unsupported mount source or type")
    return fields


def _run_args(args: list[Any]) -> None:
    # A denylist would have to understand short flags, combined flags, aliases,
    # option terminators and every way Podman can import more options.
    it = iter(args)
    for arg in it:
        if arg in ("--net", "--network", "--device", "--security-opt", "--user", "-u"):
            arg = f"{arg}={next(it, None)}"
        if arg not in (
            *REQUIRED,
            "--net=host",
            "--user=root",
            "--user=0",
            "-u=root",
            "-u=0",
        ):
            raise RefusalError("Unsupported runArgs option")


def prepare(project: Path, file: Path, config: Config) -> Plan:
    """Validate resolved input before offering approval. Leave the input intact."""
    project = project.resolve()
    if "dockerComposeFile" in config or "service" in config:
        raise RefusalError("Docker Compose is unsupported")
    for key in ("containerUser", "remoteUser"):
        if config.get(key, "root") not in ("root", "0"):
            raise RefusalError("The devcontainer must run as root")
    if config.get("privileged", False) is not False or config.get("capAdd"):
        raise RefusalError("Extra privileges are unsupported")
    build = config.get("build", {})
    if not isinstance(build, dict) or config.get("securityOpt"):
        raise RefusalError("Unsupported build or security options")
    build = cast(Config, build)
    if build.get("options") or ("dockerFile" in config and "build" in config):
        raise RefusalError("Unsupported build options")
    dockerfile = build.get("dockerfile", config.get("dockerFile"))
    if dockerfile is not None and (not isinstance(dockerfile, str) or not dockerfile):
        raise RefusalError("Invalid Dockerfile")
    image = config.get("image")
    if image is not None and (not isinstance(image, str) or image.startswith("-")):
        raise RefusalError("Invalid image")
    if not (image or dockerfile):
        raise RefusalError("Missing image or Dockerfile")
    for key in ("runArgs", "mounts"):
        if not isinstance(config.get(key, []), list):
            raise RefusalError(f"Invalid {key}")
    for key in ("remoteEnv", "containerEnv"):
        if not isinstance(config.get(key, {}), dict):
            raise RefusalError(f"Invalid {key}")
        env: Config = config.get(key, {})
        if any(
            name in env
            for name in ("DOCKER_HOST", "CONTAINER_HOST", "CONTAINERD_ADDRESS")
        ):
            raise RefusalError("Container engine endpoints are unsupported")
    _run_args(config.get("runArgs", []))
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
    if workspace["type"] != "bind":
        raise RefusalError("Expected a workspace bind")
    mounts = [mount_fields(m) for m in config.get("mounts", [])]
    mounts = [m for m in mounts if m["target"] not in (LOGIN, STATE)]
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
                "source": f"t3-sandbox-{project_key(project)}",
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
        mounts=mounts,
        workspaceMount=",".join(f"{k}={v}" for k, v in workspace.items()),
    )
    return Plan(project, file, override, (workspace, *mounts))
