"""Keep Git worktree registrations local to each image container."""

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from .config import Plan, RefusalError, mount_fields, project_key


def _git(directory: Path, *args: str) -> bytes:
    # Ignore inherited GIT_DIR, Git config overrides and the caller's cwd.
    return subprocess.run(
        ["git", "--git-dir", str(directory), *args],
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


def _require_retention(common: Path, admin: Path | None) -> None:
    # An include or per-worktree setting alone cannot protect invisible peers.
    config = common / "config"
    key = "gc.pruneExpire"
    try:
        if (
            not config.is_symlink()
            and config.is_file()
            and _git(common, "config", "--local", "--no-includes", "--get-all", key)
            == b"never\n"
            and all(
                _git(directory, "config", "--includes", "--get", key) == b"never\n"
                for directory in {common, admin or common}
            )
        ):
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise RefusalError(
        f"{ascii(str(common.parent))} "
        "Private worktrees need Git to retain unreachable objects. In a trusted "
        "checkout run 'git config --local gc.pruneExpire never' and remove "
        "conflicting overrides. This can increase disk usage."
    )


def linked_admin(project: Path) -> Path | None:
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
        listing = _git(common, "worktree", "list", "--porcelain", "-z")
        if b"worktree " + bytes(project) not in listing.split(b"\0"):
            raise error
    except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError):
        raise error from None
    return admin


def _anchored(registry: Path) -> bool:
    anchor = registry / ".t3-sandbox"
    lock = anchor / "locked"
    return (
        lock.is_file()
        and lock.resolve() == lock
        and not (anchor / "gitdir").exists()
        and not (anchor / "HEAD").exists()
    )


def _anchor(registry: Path, *, approved: bool = False) -> None:
    # Host prune removes an empty worktrees directory, which can detach a
    # nested mount in another namespace. Git leaves locked directories alone.
    # No HEAD or gitdir: this isn't listed as a checkout.
    anchor = registry / ".t3-sandbox"
    if _anchored(registry):
        return
    if anchor.is_symlink() or anchor.exists():
        raise RefusalError(
            f"Unexpected Git worktrees lock directory {ascii(str(anchor))}"
        )
    if not approved:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RefusalError(
                "Protecting the Git worktrees directory requires a terminal"
            )
        print("Host Git prune can remove the mount point for private T3 registrations.")
        if input(
            "Create .git/worktrees/.t3-sandbox/locked to keep it? [y/N] "
        ).strip().lower() not in ("y", "yes"):
            raise RefusalError("Git worktrees lock declined")
    # Never follow project-provided symlinks or modify an existing registration.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(registry.parent, flags)
    try:
        for part in ("worktrees", ".t3-sandbox"):
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                if part != "worktrees":
                    raise RefusalError(
                        "Git worktrees lock changed during approval"
                    ) from None
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.close(
            os.open("locked", os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600, dir_fd=fd)
        )
    finally:
        os.close(fd)


def _children(project: Path) -> dict[Path, str]:
    """Only a non-Git parent can opt into child registries."""
    if (project / ".git").exists():
        return {}
    children: dict[Path, str] = {}
    for child in sorted(project.iterdir()):
        if child.is_symlink() or not child.is_dir() or not os.access(child, os.X_OK):
            continue
        common = child / ".git"
        if not common.is_symlink() and not common.exists():
            continue
        if not common.is_symlink() and common.is_file():
            raise RefusalError(
                f"Git file at {ascii(str(common))}. Launch a linked checkout "
                "separately or use a parent containing only ordinary clones."
            )
        registry = common / "worktrees"
        config = common / "config"
        if (
            not common.is_dir()
            or common.resolve() != common
            or common.stat().st_uid != os.getuid()
            or (common / "commondir").exists()
            or config.is_symlink()
            or not config.is_file()
            or registry.is_symlink()
            or ":" in str(registry)
        ):
            raise RefusalError(f"Expected ordinary Git clone at {ascii(str(child))}")
        children[common] = (
            f"t3-sandbox-git-{project_key(project, True)}-{project_key(child)}"
        )
    return children


def setup_children(plan: Plan) -> None:
    """Approve the whole writable parent before each creation or recreation."""
    project = plan.project
    if (project / ".git").exists():
        return
    children = _children(project)
    if set(children.values()) != _registry_names(plan):
        raise RefusalError("Git repositories changed before approval")
    if not children:
        return
    missing: set[Path] = set()

    def snapshot() -> list[tuple[int, int]]:
        return [
            (s.st_ino, s.st_ctime_ns) for s in ((c / "config").stat() for c in children)
        ]

    configs = snapshot()
    for common in children:
        try:
            _git(
                common,
                "config",
                "--local",
                "--no-includes",
                "--get-all",
                "gc.pruneExpire",
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise RefusalError(
                    f"Cannot read Git configuration in {ascii(str(common.parent))}"
                ) from None
            missing.add(common)
        else:
            _require_retention(common, None)
    locks = [c for c in children if not _anchored(c / "worktrees")]
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RefusalError("Protecting child Git repositories requires a terminal")
    print(
        f"Share all of {ascii(str(project))} with every agent in one T3 server? "
        "Agents can edit files, Git config and hooks later run on the host."
    )
    print(
        "Create missing .git/worktrees/.t3-sandbox/locked files and set missing "
        "local gc.pruneExpire to never to retain private work (uses more disk)."
    )
    print(
        "All clones share /cache/venv. uv sync can remove other projects' packages "
        "and uv venv can write a host .venv. Set a separate UV_PROJECT_ENVIRONMENT "
        "per project for uv sync and uv run."
    )
    for common in children:
        print(
            ascii(common.parent.name),
            "(set gc.pruneExpire)" if common in missing else "",
        )
    if input("Trust this parent and apply any changes? [y/N] ").strip().lower() not in (
        "y",
        "yes",
    ):
        raise RefusalError("Child Git setup declined")
    if _children(project) != children or snapshot() != configs:
        raise RefusalError("Git repositories changed during approval")
    for common in missing:
        _git(common, "config", "--local", "--add", "gc.pruneExpire", "never")
        _require_retention(common, None)
    for common in locks:
        _anchor(common / "worktrees", approved=True)


def private_registry(plan: Plan, admin: Path | None) -> Plan:
    """Only these generated mounts may nest beneath approved workspace binds."""
    common = admin.parent.parent if admin else plan.project / ".git"
    if not common.is_dir():
        for dot, name in _children(plan.project).items():
            plan = _mount_registry(plan, dot, name, None)
        return plan
    _require_retention(common, admin)
    name = "t3-sandbox-git-" + project_key(plan.project, True)
    plan = _mount_registry(plan, common, name, admin)
    if not admin:
        _anchor(common / "worktrees")
    return plan


def _mount_registry(plan: Plan, common: Path, name: str, admin: Path | None) -> Plan:
    registry = common / "worktrees"
    if registry.is_symlink() or ":" in str(registry):
        raise RefusalError("Unsafe Git worktrees mount point")
    volume = mount_fields({"type": "volume", "source": name, "target": str(registry)})
    extra = [volume]
    if admin:
        own = mount_fields({"type": "bind", "source": str(admin), "target": str(admin)})
        plan.override["mounts"].append(own)
        extra.append(own)
    # The CLI mount schema cannot express nocopy. Never initialise this
    # volume with host siblings or their staged indexes.
    plan.override["runArgs"].append(f"--volume={name}:{registry}:nocopy")
    return replace(plan, mounts=(*plan.mounts, *extra))


def _registry_names(plan: Plan) -> set[str]:
    prefix = "t3-sandbox-git-" + project_key(plan.project, True)
    return {m["source"] for m in plan.mounts if m["source"].startswith(prefix)}


def check_registry(plan: Plan, binds: list[str]) -> None:
    admin = linked_admin(plan.project)
    common = admin.parent.parent if admin else plan.project / ".git"
    name = "t3-sandbox-git-" + project_key(plan.project, True)
    registries = {common: name} if common.is_dir() else _children(plan.project)
    targets = {m["target"]: m["source"] for m in plan.mounts}
    if _registry_names(plan) != set(registries.values()):
        raise RefusalError("Git repositories changed. Recreate the image container")
    for dot, volume in registries.items():
        _check_mount(dot / "worktrees", volume, targets, binds, admin)


def _check_mount(
    registry: Path,
    name: str,
    targets: dict[str, str],
    binds: list[str],
    admin: Path | None,
) -> None:
    prefix = f"{name}:{registry}:"
    if (
        not registry.is_dir()
        or registry.resolve() != registry
        or targets.get(str(registry)) != name
        or not any(
            b.startswith(prefix) and "nocopy" in b[len(prefix) :].split(",")
            for b in binds
        )
        or (admin and targets.get(str(admin)) != str(admin))
        or (not admin and not _anchored(registry))
    ):
        raise RefusalError("Cannot verify private Git worktree mounts")
    _require_retention(registry.parent, admin)
