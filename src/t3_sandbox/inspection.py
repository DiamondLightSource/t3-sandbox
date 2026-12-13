"""Check decoded Podman container inspect output before allowing project code."""

from pathlib import Path

from .config import Config, Plan, RefusalError, check_socket


def check_inspection(plan: Plan, data: list[Config]) -> None:
    """Require exactly one inspected container and the approved mount set."""
    try:
        container: Config
        if len(data) != 1:
            raise RefusalError("Expected one inspected container")
        container = data[0]
        host: Config = container["HostConfig"]
        if container["Config"]["User"] not in ("", "0", "root"):
            raise RefusalError("Container must run as root")
        if host["Privileged"] is not False or host["CapAdd"]:
            raise RefusalError("Container has extra privileges")
        for key in ("EffectiveCaps", "BoundingCaps"):
            for cap in container.get(key) or ():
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
            if opt not in ("label=disable", "unmask=/proc/*"):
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
    except (KeyError, TypeError, OSError):
        raise RefusalError("Invalid inspection or unexpected mount") from None
