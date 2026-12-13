"""Synthetic T3 0.1.16 homes. Never access real settings or browser profiles."""

import fcntl
import json
import os
from pathlib import Path
from typing import Any

import pytest

from t3_sandbox import preferences as prefs

THEME = {
    "version": 1,
    "name": "Forest",
    "appearance": "dark",
    "colors": {"canvas": "oklch(0.266817 0.02897 344.461)", "accent": "#abcdef"},
    "variants": {"light": {"canvas": "#fff"}},
}
RULE = {"key": "mod+shift+s", "command": "sidebar.toggle", "when": "!terminalFocus"}
PRIVATE = {"key": "mod+e", "command": "script.private"}


@pytest.fixture
def shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    login = tmp_path / "login"
    login.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(prefs, "LOGIN", str(login))
    monkeypatch.setattr(prefs, "HOME", str(home))
    return login / ".t3" / prefs.SNAPSHOT


def put(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data))


def test_inherit(shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefs.run(["apply"])
    assert not shared.parent.exists()
    source = Path(prefs.HOME) / "userdata"
    (source / "themes").mkdir(parents=True)
    put(
        source / "settings.json",
        {
            "defaultTheme": "forest",
            "defaultAppearance": "light",
            "providers": {"private": True},
            "workflowsEnabled": True,
            "defaultThemeSetAt": "private",
            "defaultProjectScripts": ["private"],
        },
    )
    put(source / "themes/forest.json", THEME)
    put(source / "keybindings.json", [RULE, PRIVATE, RULE | {"args": ["private"]}])
    prefs.run(["save"])
    assert json.loads(shared.read_text()) == {
        "theme": "forest",
        "appearance": "light",
        "themes": {"forest": THEME},
        "keys": [RULE],
    }
    assert shared.stat().st_mode & 0o777 == 0o600
    target = tmp_path / "second" / "userdata"
    target.mkdir(parents=True)
    monkeypatch.setattr(prefs, "HOME", str(target.parent))
    settings = target / "settings.json"
    keys = target / "keybindings.json"
    theme = target / "themes/forest.json"
    put(settings, {"environmentName": "project"})
    put(keys, [PRIVATE, {"command": "sidebar.toggle", "key": "mod+b"}])
    prefs.run(["apply"])
    result = json.loads(settings.read_text())
    assert result["defaultTheme"] == "forest"
    assert result["defaultAppearance"] == "light"
    assert result["defaultAppearanceSetAt"] == result["defaultThemeSetAt"]
    assert result["environmentName"] == "project"
    assert json.loads(keys.read_text()) == [PRIVATE, RULE]
    assert json.loads(theme.read_text()) == THEME
    inode = settings.stat().st_ino
    prefs.run(["apply"])
    assert settings.stat().st_ino == inode
    put(theme, THEME | {"name": "Local"})
    put(settings, result | {"defaultTheme": "iris"})
    put(keys, [PRIVATE, RULE | {"key": "mod+q"}])
    put(
        shared,
        {
            "appearance": "system",
            "theme": "ocean",
            "themes": {"forest": THEME | {"name": "New"}},
            "keys": [RULE | {"key": "mod+g"}],
        },
    )
    saved = shared.read_bytes()
    prefs.run(["apply"])
    assert json.loads(settings.read_text())["defaultAppearance"] == "system"
    assert json.loads(settings.read_text())["defaultTheme"] == "iris"
    assert json.loads(theme.read_text())["name"] == "Local"
    assert json.loads(keys.read_text())[1]["key"] == "mod+q"
    assert shared.read_bytes() == saved


def test_browser_selection(shared: Path) -> None:
    prefs.run(["save", "dark", "ocean"])
    user = Path(prefs.HOME) / "userdata"
    assert not (user / "settings.json").exists()
    prefs.run(["apply"])
    settings = json.loads((user / "settings.json").read_text())
    assert settings["defaultAppearance"] == "dark"
    assert settings["defaultTheme"] == "ocean"
    assert settings["defaultAppearanceSetAt"] == settings["defaultThemeSetAt"]
    with pytest.raises(ValueError):
        prefs.run(["save", "dark", "../private"])
    assert json.loads(shared.read_text())["theme"] == "ocean"


@pytest.mark.parametrize(
    "bad",
    [
        {"theme": "../../private"},
        {"appearance": ["dark"]},
        {"permissions": {}},
        {"keys": [PRIVATE]},
        {"keys": [RULE | {"when": "run()"}]},
        {"keys": [RULE | {"args": {"path": "/project"}}]},
        {"themes": {"../bad": THEME}},
        {"themes": {"bad": THEME | {"css": "url(x)"}}},
        {"themes": {"bad": THEME | {"colors": {"accent": "url(x)"}}}},
        {"themes": {"bad": THEME | {"variants": {"dark": {"secret": "#000"}}}}},
        {"themes": {"bad": THEME | {"version": True}}},
    ],
)
def test_untrusted(shared: Path, bad: dict[str, Any]) -> None:
    shared.parent.mkdir()
    put(shared, {"appearance": "dark", "theme": "", "themes": {}, "keys": []} | bad)
    with pytest.raises(ValueError):
        prefs.run(["apply"])
    assert not (Path(prefs.HOME) / "userdata").exists()


@pytest.mark.parametrize("content", [b"{", b'{"a":0,"a":1}', b" " * (prefs.LIMIT + 1)])
def test_malformed(shared: Path, content: bytes) -> None:
    shared.parent.mkdir()
    shared.write_bytes(content)
    with pytest.raises(ValueError):
        prefs.run(["apply"])


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_links(shared: Path, tmp_path: Path, private: bool, kind: str) -> None:
    victim = tmp_path / "victim"
    victim.write_text("{}")
    if private:
        prefs.run(["save", "light"])
        path = Path(prefs.HOME) / "userdata/settings.json"
    else:
        shared.parent.mkdir()
        path = shared
    if kind == "directory":
        path.parent.rename(tmp_path / "moved")
        path.parent.symlink_to(tmp_path / "moved")
    elif kind == "symlink":
        path.symlink_to(victim)
    elif kind == "hardlink":
        path.hardlink_to(victim)
    else:
        os.mkfifo(path)
    for action in (["apply"], ["save", "dark"]):
        with pytest.raises((ValueError, OSError)):
            prefs.run(action)
    assert victim.read_text() == "{}"


def test_concurrent_save(shared: Path) -> None:
    prefs.run(["save", "dark"])
    with prefs.directory(str(shared.parent)) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            prefs.run(["save", "light"])
    assert json.loads(shared.read_text())["appearance"] == "dark"


def test_stock_theme_and_private_appearance(shared: Path) -> None:
    prefs.run(["save", "light", "t3-code"])
    settings = Path(prefs.HOME) / "userdata/settings.json"
    put(settings, {"defaultAppearance": "dark", "defaultAppearanceSetAt": "2025"})
    prefs.run(["apply"])
    result = json.loads(settings.read_text())
    assert result["defaultAppearance"] == "dark"
    assert result["defaultTheme"] == ""
    assert result["defaultThemeSetAt"] == "2025"


def test_updated_defaults_and_collision(shared: Path) -> None:
    prefs.run(["save", "light", "grove"])
    user = Path(prefs.HOME) / "userdata"
    keys = user / "keybindings.json"
    put(keys, [PRIVATE])
    data = json.loads(shared.read_text())
    put(shared, data | {"keys": [RULE | {"key": PRIVATE["key"]}]})
    prefs.run(["apply"])
    assert json.loads(keys.read_text()) == [PRIVATE]
    put(shared, data | {"keys": [RULE], "theme": "iris"})
    prefs.run(["apply"])
    assert json.loads(keys.read_text()) == [PRIVATE, RULE]
    assert json.loads((user / "settings.json").read_text())["defaultTheme"] == "iris"
    put(shared, data | {"keys": [RULE | {"key": "mod+w"}]})
    prefs.run(["apply"])
    assert json.loads(keys.read_text())[1]["key"] == "mod+w"
