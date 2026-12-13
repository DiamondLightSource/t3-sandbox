"""Build a launcher-owned devcontainer without consulting project configuration."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .config import Config, Plan, RefusalError, prepare, project_key
from .engine import podman


def local_image(value: str | None) -> str:
    if not value:
        raise RefusalError(
            "No released image digest yet. Build the trusted #7 runtime image "
            "and pass --local-image with its full Podman image ID."
        )
    image = value.removeprefix("sha256:")
    if not re.fullmatch("[0-9a-f]{64}", image):
        raise RefusalError("Use a full local Podman image ID, not a tag")
    if podman("image", "exists", image, optional=True) is None:
        raise RefusalError("Trusted image missing. Build it locally first")
    return image


def common_git(project: Path) -> Path | None:
    """Accept only Git's standard absolute linked-checkout layout, both ways."""
    dot = project / ".git"
    error = RefusalError(
        "Cannot verify linked Git checkout. Use a standalone clone or repair "
        "its absolute worktree registration on the host."
    )
    if dot.is_symlink() or (dot / "commondir").exists():
        raise error
    if not dot.exists() or dot.is_dir():
        return None
    try:
        if not dot.is_file():
            raise error
        entry = dot.read_text().removesuffix("\n")
        admin = Path(entry.removeprefix("gitdir: "))
        common = admin.parent.parent
        if (
            entry != f"gitdir: {admin}"
            or not admin.is_absolute()
            or admin.parent.name != "worktrees"
            or common.name != ".git"
            or admin.resolve(strict=True) != admin
            or common.is_relative_to(project)
            or project.is_relative_to(common)
            or common.stat().st_uid != os.getuid()
            or not (admin / "HEAD").is_file()
            or (admin / "HEAD").is_symlink()
            or (common / "commondir").exists()
        ):
            raise error
        for name, expected in (("commondir", "../.."), ("gitdir", str(dot))):
            file = admin / name
            if (
                file.is_symlink()
                or not file.is_file()
                or file.read_text().removesuffix("\n") != expected
            ):
                raise error
        # Ignore inherited GIT_DIR, Git config overrides and the caller's cwd.
        listing = subprocess.run(
            ["git", "--git-dir", str(common), "worktree", "list", "--porcelain", "-z"],
            cwd="/",
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        if b"worktree " + bytes(project) not in listing.split(b"\0"):
            raise error
    except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError):
        raise error from None
    return common


def image_plan(project: Path, folder: Path, value: str | None) -> Plan:
    image = local_image(value)
    common = common_git(project)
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
            "They can change hooks, refs, config and indexes for ALL checkouts, "
            "including hooks later run on the host."
        )
        if input("Share Git metadata? [y/N] ").strip().lower() not in ("y", "yes"):
            raise RefusalError("Shared Git access declined. Use a standalone clone")
        if common_git(project) != common:
            raise RefusalError("Git registration changed during approval")
    return plan
