"""Build a launcher-owned devcontainer without consulting project configuration."""

import json
import re
import subprocess
from importlib.metadata import version
from pathlib import Path

from .config import Config, Plan, RefusalError, prepare, project_key
from .engine import podman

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


def image_plan(
    project: Path, folder: Path, value: str | None, workspaces: bool = False
) -> Plan:
    """A plain config: the folder, a cache volume, T3's volume and the login."""
    image = local_image(value)
    target = Path("/workspaces") if workspaces else project
    # Same-path binds must not replace the image startup tools, readiness
    # marker or the jail's private paths.
    system = "bin sbin lib lib64 dev etc proc sys usr opt run root".split()
    if not workspaces and (
        len(project.parts) < 2
        or project.parts[1] in system
        or project.is_relative_to("/var/run")
    ):
        raise RefusalError("Use a folder outside container system directories")
    venv = f"/cache/venv-for{target}"
    config: Config = {
        "image": image,
        "overrideCommand": False,
        "workspaceFolder": str(target),
        "workspaceMount": {
            "type": "bind",
            "source": str(project),
            "target": str(target),
        },
        "mounts": [
            {
                "type": "volume",
                "source": f"t3-sandbox-cache-{project_key(project, True)}",
                "target": "/cache",
            }
        ],
        "containerEnv": {"VIRTUAL_ENV": venv, "UV_PROJECT_ENVIRONMENT": venv},
    }
    file = folder / ".devcontainer.json"
    file.write_text(json.dumps(config))
    return prepare(project, file, config, image=True)
