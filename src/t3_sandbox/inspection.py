"""Check decoded Podman container inspect output before allowing project code."""

import json
from pathlib import Path
from typing import cast

from .config import (
    WRITE_GRANT,
    Config,
    Plan,
    RefusalError,
    check_environment,
    check_socket,
    image_grant,
    reserved_setting,
)
from .worktrees import check_registry


def _check_metadata(plan: Plan, config: Config, grant: str | None) -> None:
    if config["User"] not in ("", "0", "root"):
        raise RefusalError("Container must run as root")
    labels = config["Labels"]
    if labels is None:
        labels = {}
    if not isinstance(labels, dict):
        raise RefusalError("Invalid container labels")
    raw = cast(Config, labels).get("devcontainer.metadata", "[]")
    if not isinstance(raw, str):
        raise RefusalError("Invalid devcontainer metadata")
    try:
        metadata = json.loads(raw)
    except ValueError:
        raise RefusalError("Invalid devcontainer metadata") from None
    # Last image entry wins, then the project's explicit remoteUser.
    remote = "root"
    entries = cast(list[object], metadata) if isinstance(metadata, list) else [metadata]
    for entry in entries:
        if not isinstance(entry, dict):
            raise RefusalError("Invalid devcontainer metadata")
        check_environment(cast(Config, entry), grant)
        remote = cast(Config, entry).get("remoteUser", remote)
        if not isinstance(remote, str) or not remote:
            raise RefusalError("Invalid remoteUser metadata")
    if plan.override.get("remoteUser", remote) not in ("root", "0"):
        raise RefusalError("Remote user must be root")


def check_inspection(plan: Plan, data: list[Config]) -> None:
    """Require exactly one inspected container and the approved mount set."""
    try:
        container: Config
        if len(data) != 1:
            raise RefusalError("Expected one inspected container")
        container = data[0]
        config = container["Config"]
        if plan.image:
            if container["Image"] not in (
                plan.override["image"],
                "sha256:" + plan.override["image"],
            ) or config["WorkingDir"] != str(plan.project):
                raise RefusalError("Unexpected launcher image or workdir")
        env = config["Env"]
        if not isinstance(env, list) or not all(
            isinstance(e, str) for e in cast(list[object], env)
        ):
            raise RefusalError("Invalid container environment")
        grant = image_grant(plan.override, plan.image)
        settings = [
            e for e in cast(list[str], env) if reserved_setting(e.partition("=")[0])
        ]
        if settings != ([f"{WRITE_GRANT}={grant}"] if grant else []):
            raise RefusalError("Unexpected jail write grant or other jail setting")
        host: Config = container["HostConfig"]
        _check_metadata(plan, config, grant)
        if host["Privileged"] is not False or host["CapAdd"]:
            raise RefusalError("Container has extra privileges")
        for key in ("EffectiveCaps", "BoundingCaps"):
            if not isinstance(container[key], list):
                raise RefusalError("Missing container capabilities")
            for cap in container[key]:
                if not isinstance(cap, str):
                    raise RefusalError("Invalid container capability")
                if cap in (
                    "CAP_SYS_ADMIN",
                    "CAP_SYS_PTRACE",
                    "CAP_NET_ADMIN",
                    "CAP_SYS_MODULE",
                    "CAP_SYS_RAWIO",
                ):
                    raise RefusalError("Unexpected container capability")
        if host.get("PidMode") == "host" or host.get("IpcMode") == "host":
            raise RefusalError("Unexpected host namespace")
        if host["NetworkMode"] != "host":
            raise RefusalError("Expected host networking")
        for opt in host.get("SecurityOpt") or ():
            # Podman joins the CLI's label option with the override's copy.
            if opt not in (
                "label=disable",
                "label=disable,label=disable",
                "unmask=/proc/*",
            ):
                raise RefusalError("Unexpected security option")
        for device in host.get("Devices") or ():
            if (
                device["PathOnHost"] != "/dev/net/tun"
                or device["PathInContainer"] != "/dev/net/tun"
            ):
                raise RefusalError("Unexpected device")
        expected = {m["target"]: m for m in plan.mounts}
        mounts: list[Config] = container["Mounts"]
        for mount in mounts:
            approved = expected.pop(mount["Destination"])
            kind = mount["Type"]
            if kind != approved["type"]:
                raise RefusalError("Mount type changed")
            if approved.get("readonly") and mount["RW"] is not False:
                raise RefusalError("Expected a read-only mount")
            if kind == "bind":
                source = Path(mount["Source"])
                if not source.is_absolute():
                    raise RefusalError("Expected absolute host bind")
                source = source.resolve(strict=True)
                check_socket(source)
                if str(source) != approved["source"]:
                    raise RefusalError("Unapproved host bind")
            elif mount["Name"] != approved["source"]:
                raise RefusalError("Unapproved named volume")
        if expected:
            raise RefusalError("Missing approved mounts")
        if plan.image:
            check_registry(plan, host.get("Binds") or [])
    except (KeyError, TypeError, OSError):
        raise RefusalError("Invalid inspection or unexpected mount") from None
