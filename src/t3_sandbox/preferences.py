"""Standalone T3 0.1.16 preferences helper. Run outside the jail with python -IS."""

import fcntl
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from typing import Any

LOGIN = "/user-terminal-config"
HOME = "/root/.t3"
SNAPSHOT = "preferences.json"
BASELINE = "t3-sandbox-inherited.json"
LIMIT = 512 * 1024
MODES = ("light", "dark", "system")
BUILTINS = ("t3-code", "t3-chat", "grove", "ocean", "ember", "iris")
# Only non-destructive UI actions. T3 writes these even in untouched workspaces.
STOCK = {
    "sidebar.toggle": ("mod+b", None),
    "terminal.toggle": ("mod+j", None),
    "rightPanel.toggle": ("mod+alt+b", None),
    "rightPanel.toggleMaximized": ("mod+alt+e", None),
    "threadPanel.toggle": ("mod+shift+b", "!terminalFocus"),
    "diff.toggle": ("mod+d", "!terminalFocus"),
    "theme.select": ("mod+alt+a", "!terminalFocus"),
}
# Other 0.1.16 bindings T3 backfills on startup. Reserve the chords our
# grammar can express, treating complex focus conditions conservatively.
RESERVED = {
    "terminalFocus": "mod+d",
    "!terminalFocus": (
        "mod+t mod+k mod+p mod+shift+f mod+u mod+alt+shift+a mod+s mod+shift+o "
        "mod+shift+n mod+alt+n mod+shift+m mod+shift+h mod+shift+e mod+shift+a "
        "mod+shift+x mod+shift+g mod+shift+l mod+shift+k mod+shift+c mod+shift+s "
        "mod+shift+p mod+z"
    ),
    "": (
        "f6 mod+shift+t mod+shift+j mod+alt+shift+t mod+o mod+shift+d mod+n mod+w "
        "mod+r mod+l mod+0 mod+f mod+1 mod+2 mod+3 mod+4 mod+5 mod+6 mod+7 mod+8 "
        "mod+9 mod+shift+1 mod+shift+2 mod+shift+3 mod+shift+4"
    ),
}
ROLES = set(
    """
canvas chrome toolbar toolbarForeground toolbarBorder toolbarControl
toolbarControlForeground toolbarControlHover surface surfaceRaised surfaceOverlay
text textMuted border input focus accent accentForeground secondary secondaryForeground
muted mutedForeground placeholder secondaryLabel iconMuted error errorForeground
errorSurface warning warningForeground warningSurface update updateForeground
updateSurface accentSurface accentSurfaceForeground messageSurface messageForeground
messageAction messageActionForeground messageActionHover codeBackground codeForeground
searchMatchBackground searchMatchForeground searchMatchActiveBackground
searchMatchActiveForeground sidebar sidebarForeground sidebarMutedForeground
sidebarControlSurface sidebarRowHover sidebarRowActive sidebarRowSelected sidebarBorder
terminalBackground terminalForeground terminalCursor terminalSelection
terminalScrollbar terminalScrollbarHover
""".split()
)
Data = dict[str, Any]


def is_object(value: object) -> bool:
    return isinstance(value, dict)


def is_array(value: object) -> bool:
    return isinstance(value, list)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@contextmanager
def directory(
    name: str, parent: int | None = None, create: bool = False
) -> Generator[int, None, None]:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def pairs(items: list[tuple[str, Any]]) -> Data:
    result = dict(items)
    require(len(items) == len(result), "duplicate JSON field")
    return result


def read(folder: int, name: str, default: Any = None) -> Any:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return default
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"unsafe {name}")
        raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT, f"{name} exceeds 512 KiB")
    try:
        data = json.loads(raw.decode(), object_pairs_hook=pairs)
        json.dumps(data, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError(f"invalid JSON in {name}") from None
    require(data is not None, f"unexpected null in {name}")
    return data


def encode(name: str, value: Any) -> bytes:
    raw = (json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n").encode()
    require(len(raw) <= LIMIT, f"{name} exceeds 512 KiB")
    return raw


def write(folder: int, name: str, raw: bytes) -> None:
    tmp = "." + secrets.token_hex(16)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(tmp, dir_fd=folder)
        raise


def theme_id(name: str) -> bool:
    return bool(re.fullmatch("[a-z0-9][a-z0-9-]{0,47}", name)) and name not in (
        *MODES,
        *BUILTINS,
        "t3-chat-dark",
        "t3-grove",
        "t3-ocean",
        "t3-ember",
        "t3-iris",
    )


def color(value: Any) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch("#(?:[0-9a-fA-F]{3}){1,2}", value)
    )


def literal(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 64:
        return False
    unit = r"(?:0(?:\.\d{1,8})?|1(?:\.0{1,8})?)"
    return color(value) or bool(
        re.fullmatch(
            rf"#[0-9a-fA-F]{{8}}|oklch\({unit} {unit} [0-9]{{1,3}}"
            rf"(?:\.\d{{1,6}})?(?: / {unit})?\)",
            value,
            re.ASCII,
        )
    )


def palette(values: Data) -> bool:
    return (
        is_object(values)
        and values.keys() <= ROLES
        and all(literal(v) for v in values.values())
    )


def theme(value: Data) -> bool:
    if not is_object(value) or value.keys() - {
        "version",
        "name",
        "appearance",
        "canvas",
        "accent",
        "colors",
        "variants",
    }:
        return False
    variants = value.get("variants", {})
    return (
        type(value.get("version", 1)) is int
        and value.get("version", 1) == 1
        and isinstance(value.get("name"), str)
        and bool(re.fullmatch(r"[\w .()-]{1,48}", value["name"]))
        and value["name"].strip() != ""
        and value.get("appearance") in ("light", "dark")
        and all(color(value[k]) for k in ("canvas", "accent") if k in value)
        and palette(value.get("colors", {}))
        and (bool(value.get("colors")) or {"canvas", "accent"} <= value.keys())
        and is_object(variants)
        and not variants.keys() - {"light", "dark"}
        and all(palette(v) for v in variants.values())
    )


def shortcut(rule: Data) -> bool:
    return (
        is_object(rule)
        and not rule.keys() - {"command", "key", "when"}
        and isinstance(rule.get("command"), str)
        and rule["command"] in STOCK
        and isinstance(rule.get("key"), str)
        and bool(
            re.fullmatch(
                r"(?:(?:mod|ctrl|alt|shift|meta)\+){1,4}[a-z0-9]|f(?:[1-9]|1[0-2])",
                rule["key"],
            )
        )
        and len(set(rule["key"].split("+"))) == rule["key"].count("+") + 1
        and (
            "when" not in rule
            or rule["when"] in ("terminalFocus", "!terminalFocus", "false")
        )
    )


def validate(data: Data) -> None:
    require(
        is_object(data) and data.keys() == {"appearance", "theme", "themes", "keys"},
        "invalid snapshot",
    )
    themes = data["themes"]
    require(
        is_object(themes)
        and len(themes) <= 32
        and all(
            theme_id(k) and k != "constructor" and theme(v) for k, v in themes.items()
        ),
        "invalid theme data",
    )
    require(data["appearance"] in ("", *MODES), "choose light, dark or system")
    require(
        isinstance(data["theme"], str) and data["theme"] in ("", *BUILTINS, *themes),
        "unknown theme, check t3 theme show",
    )
    keys = data["keys"]
    require(
        is_array(keys) and len(keys) <= 256 and all(shortcut(k) for k in keys),
        "invalid shortcuts",
    )


def theme_names(folder: int) -> set[str]:
    names: set[str] = set()
    with os.scandir(folder) as entries:
        for index, entry in enumerate(entries):
            require(index < 256, "too many files in themes")
            if entry.name.endswith(".json") and theme_id(entry.name[:-5]):
                names.add(entry.name[:-5])
    return names


def pop_metadata(item: Data) -> Data:
    return {
        k: item.pop(k) for k in ("id", "collection", "managed", "syntax") if k in item
    }


def baseline(user: int) -> Data:
    previous = read(user, BASELINE, {})
    groups = ("keys", "settings", "themes")
    require(
        is_object(previous) and all(is_object(previous.get(k, {})) for k in groups),
        "invalid private baseline",
    )
    return {k: previous.get(k, {}) for k in groups}


def setting_pair(settings: Data, field: str) -> Data:
    pair = {k: settings.get(k, "") for k in (field, field + "SetAt")}
    require(
        all(isinstance(v, str) and len(v) <= 64 for v in pair.values()),
        f"invalid {field} in settings.json",
    )
    return pair


def save(user: int, folder: int, args: list[str], inherited: Data) -> Data:
    settings = read(user, "settings.json", {})
    require(is_object(settings), "invalid settings.json")
    mode = args[0] if args else settings.get("defaultAppearance", "")
    local_theme = settings.get("defaultTheme", "")
    if local_theme == "" and settings.get("defaultThemeSetAt"):
        local_theme = "t3-code"
    selected = args[1] if len(args) == 2 else local_theme
    themes: Data = {}
    for name in sorted(theme_names(folder), key=lambda n: (n != selected, n)):
        try:
            require(name != "constructor", "reserved name")
            item = read(folder, name + ".json")
            require(is_object(item), "invalid theme")
            # T3's window export contains metadata outside the server palette.
            pop_metadata(item)
            require(theme(item), "use literal colours without CSS")
            require(len(themes) < 32, "theme limit reached")
        except (ValueError, OSError) as error:
            if name == selected:
                raise ValueError(f"unsupported theme {name}: {error}") from None
            print(f"Skipping theme {name}: {error}", file=sys.stderr)
            continue
        themes[name] = item
    keys = read(user, "keybindings.json", [])
    require(is_array(keys) and len(keys) <= 256, "invalid keybindings.json")
    data: Data = {
        "appearance": mode,
        "theme": selected,
        "themes": themes,
        "keys": [k for k in keys if shortcut(k)],
    }
    validate(data)
    require(
        bool(mode or selected or themes or data["keys"]),
        "nothing to save, try t3 preferences save dark ocean",
    )
    # Publishing opts the corresponding local values back into future updates.
    # Explicit window choices need not match this server's private defaults.
    if mode and mode == settings.get("defaultAppearance"):
        inherited["settings"]["defaultAppearance"] = setting_pair(
            settings, "defaultAppearance"
        )
    if selected and selected == local_theme:
        inherited["settings"]["defaultTheme"] = setting_pair(settings, "defaultTheme")
    inherited["themes"].update(themes)
    for command in STOCK:
        rules = [r for r in data["keys"] if r["command"] == command]
        if rules:
            inherited["keys"][command] = rules
    return data


def chord(rule: Data) -> frozenset[str]:
    # Mod resolves to Ctrl on Linux. Ignore modifier order and spelling.
    aliases = {"mod": "ctrl", "control": "ctrl", "cmd": "meta", "option": "alt"}
    parts: list[str] = rule["key"].lower().split("+")
    return frozenset(aliases.get(k.strip(), k.strip()) for k in parts)


def conflicts(a: Data, b: Data) -> bool:
    contexts = (a.get("when"), b.get("when"))
    return (
        "false" not in contexts
        and not ("terminalFocus" in contexts and "!terminalFocus" in contexts)
        and chord(a) == chord(b)
    )


def merge_keys(keys: list[Data], shared: list[Data], inherited: Data) -> list[Data]:
    candidates: dict[str, list[Data]] = {}
    current = keys.copy()
    for command, (key, when) in STOCK.items():
        local = [r for r in keys if r["command"] == command]
        stock = {"key": key, "command": command}
        if when:
            stock["when"] = when
        if not local:
            current.append(stock)
        rules = [r for r in shared if r["command"] == command]
        if local != inherited.get(command) and (
            command in inherited or local not in ([], [stock])
        ):
            continue
        if rules and local != rules:
            candidates[command] = rules

    current.extend(
        {"key": key, "when": when, "command": ""}
        for when, chords in RESERVED.items()
        for key in chords.split()
    )
    # Remove all replacements together so swaps work. A rejected replacement
    # restores its old binding, which can in turn block another replacement.
    while candidates:
        occupied = [r for r in current if r["command"] not in candidates]
        proposed = [r for group in candidates.values() for r in group]
        blocked = {
            a["command"]
            for a in proposed
            for b in occupied + proposed
            if a["command"] != b["command"] and conflicts(a, b)
        }
        if not blocked:
            break
        for command in sorted(blocked):
            print(f"Skipping conflicting shortcut for {command}", file=sys.stderr)
            del candidates[command]
    inherited.update(candidates)
    return [r for r in keys if r["command"] not in candidates] + [
        r for rules in candidates.values() for r in rules
    ]


def apply(user: int, folder: int, data: Data) -> None:
    previous = baseline(user)
    settings = read(user, "settings.json", {})
    keys = read(user, "keybindings.json", [])
    require(is_object(settings), "invalid settings.json")
    require(
        is_array(keys)
        and len(keys) <= 256
        and all(
            is_object(k)
            and isinstance(k.get("command"), str)
            and isinstance(k.get("key"), str)
            and len(k["key"]) <= 128
            for k in keys
        ),
        "invalid keybindings.json",
    )
    inherited: Data = {k: v.copy() for k, v in previous.items()}
    updates: list[tuple[int, str, Any]] = []
    existing = theme_names(folder)
    selected = data["theme"]
    for name in sorted(data["themes"], key=lambda n: (n != selected, n)):
        item = data["themes"][name]
        if name not in existing and len(existing) >= 32:
            print(
                f"Skipping theme {name}: 32 themes already installed", file=sys.stderr
            )
            continue
        filename = name + ".json"
        local = read(folder, filename)
        metadata: Data = pop_metadata(local) if is_object(local) else {}
        old = previous["themes"].get(name)
        if local == old:
            inherited["themes"][name] = item
            if item != local:
                updates.append((folder, filename, item | metadata))
                existing.add(name)

    # Preserve a private selection, including a deliberate clear with a timestamp.
    changes: Data = {}
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for field, value in (
        ("defaultAppearance", data["appearance"]),
        (
            "defaultTheme",
            selected if selected in BUILTINS or selected in existing else "",
        ),
    ):
        if not value:
            continue
        pair = setting_pair(settings, field)
        old_pair = previous["settings"].get(field)
        if pair == old_pair or (
            old_pair is None and all(v == "" for v in pair.values())
        ):
            if value == "t3-code":
                value = ""
            if pair[field] != value or old_pair is None:
                # The client lets a newer theme switch the appearance too.
                generation = stamp
                if (
                    field == "defaultTheme"
                    and settings.get("defaultAppearance")
                    and not changes
                ):
                    generation = settings.get("defaultAppearanceSetAt", "")
                pair = {field: value, field + "SetAt": generation}
                changes.update(pair)
            inherited["settings"][field] = pair

    merged = merge_keys(keys, data["keys"], inherited["keys"])
    require(len(merged) <= 256, "too many keybindings")
    if keys != merged:
        updates.append((user, "keybindings.json", merged))
    if changes:
        updates.append((user, "settings.json", settings | changes))
    if previous != inherited:
        updates.append((user, BASELINE, inherited))
    # Check all output sizes before replacing any private file.
    files = [(parent, name, encode(name, value)) for parent, name, value in updates]
    for parent, filename, raw in files:
        write(parent, filename, raw)


def run(args: list[str]) -> None:
    saving = args[:1] == ["save"]
    require(
        args == ["apply"] or (saving and len(args) <= 3),
        "usage: t3 preferences save [light|dark|system [theme-id]]",
    )
    with ExitStack() as stack:
        login = stack.enter_context(directory(LOGIN))
        try:
            shared = stack.enter_context(directory(".t3", login, create=saving))
        except FileNotFoundError:
            if saving:
                raise
            return
        lock = fcntl.LOCK_EX if saving else fcntl.LOCK_SH
        fcntl.flock(shared, lock | fcntl.LOCK_NB)
        data = read(shared, SNAPSHOT)
        if not saving:
            if data is None:
                return
            validate(data)
        home = stack.enter_context(directory(HOME))
        user = stack.enter_context(directory("userdata", home, create=True))
        folder = stack.enter_context(directory("themes", user, create=True))
        if saving:
            inherited = baseline(user)
            snapshot = save(user, folder, args[1:], inherited)
            records = encode(BASELINE, inherited)
            write(shared, SNAPSHOT, encode(SNAPSHOT, snapshot))
            try:
                write(user, BASELINE, records)
            except OSError as error:
                raise ValueError(
                    "defaults saved but local baseline update failed"
                ) from error
            if not snapshot["appearance"]:
                print(
                    "No appearance default. To include the browser choice, "
                    "specify it, e.g. t3 preferences save dark ocean."
                )
            if not snapshot["theme"]:
                print(
                    "No theme default. To include one, specify it, "
                    "e.g. t3 preferences save dark ocean."
                )
            print("Saved T3 defaults. Other workspaces inherit them at server start.")
        elif data is not None:
            apply(user, folder, data)


if __name__ == "__main__":
    try:
        run(sys.argv[1:])
    except BlockingIOError:
        sys.exit("T3 preferences busy, retry shortly.")
    except (OSError, ValueError, RecursionError) as error:
        sys.exit(
            f"T3 preferences: {error}. Check userdata or move aside "
            f"{LOGIN}/.t3/{SNAPSHOT}."
        )
