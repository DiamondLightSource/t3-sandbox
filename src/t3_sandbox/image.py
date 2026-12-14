"""Build a launcher-owned devcontainer without consulting project configuration."""

import json
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from .config import Config, Plan, RefusalError, prepare, project_key
from .engine import podman
from .worktrees import linked_admin, private_registry

REPOSITORY = "ghcr.io/diamondlightsource/t3-sandbox"


def release_image() -> str:
    """Return the ID of the image released with this launcher, pulled if missing."""
    release = version("t3-sandbox")
    if not re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", release):
        raise RefusalError(
            f"No image is published for development version {release}. Build one "
            "and pass --local-image with its full Podman image ID."
        )
    ref = f"{REPOSITORY}:{release}"
    if podman("image", "exists", ref, optional=True) is None:
        print(f"Pulling {ref}", flush=True)
        # Show Podman's progress. Large layers can take several minutes.
        if subprocess.run(["podman", "pull", ref], stdin=subprocess.DEVNULL).returncode:
            raise RefusalError(f"Cannot pull {ref}. Check the error above and retry")
    return podman("image", "inspect", "--format", "{{.Id}}", ref) or ""


def local_image(value: str | None) -> str:
    value = value or release_image()
    image = value.removeprefix("sha256:")
    if not re.fullmatch("[0-9a-f]{64}", image):
        raise RefusalError("Use a full local Podman image ID, not a tag")
    if podman("image", "exists", image, optional=True) is None:
        raise RefusalError("Trusted image missing. Pull or build it first")
    return image


def image_plan(project: Path, folder: Path, value: str | None) -> Plan:
    image = local_image(value)
    admin = linked_admin(project)
    common = admin.parent.parent if admin else None
    # Same-path binds must not replace the image startup tools, readiness
    # marker or the jail's private paths.
    system = "bin sbin lib lib64 dev etc proc sys usr opt run root".split()
    for path in (project, common):
        if path and (
            len(path.parts) < 2
            or path.parts[1] in system
            or path.is_relative_to("/var/run")
        ):
            raise RefusalError("Use a checkout outside container system directories")
    mounts: list[Config] = [
        {
            "type": "volume",
            "source": f"t3-sandbox-cache-{project_key(project, True)}",
            "target": "/cache",
        }
    ]
    config: Config = {
        "image": image,
        "overrideCommand": False,
        "workspaceFolder": str(project),
        "workspaceMount": {
            "type": "bind",
            "source": str(project),
            "target": str(project),
        },
        "mounts": mounts,
    }
    if common:
        mounts.append({"type": "bind", "source": str(common), "target": str(common)})
        config["containerEnv"] = {"CLAUDE_SANDBOX_ALLOW_WRITE": str(common)}
    file = folder / ".devcontainer.json"
    file.write_text(json.dumps(config))
    plan = prepare(project, file, config, image=True)
    if common:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RefusalError("Shared Git access requires a terminal")
        print(
            f"Share {ascii(str(common))} with the container and jailed agents? "
            "They can change shared hooks, refs, config and the main index, "
            "including hooks later run on the host."
        )
        if input("Share Git metadata? [y/N] ").strip().lower() not in ("y", "yes"):
            raise RefusalError("Shared Git access declined. Use a standalone clone")
        if linked_admin(project) != admin:
            raise RefusalError("Git registration changed during approval")
    return private_registry(plan, admin)
