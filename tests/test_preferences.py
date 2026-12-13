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
RULE = {"key": "mod+alt+q", "command": "sidebar.toggle", "when": "!terminalFocus"}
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
    put(shared, data | {"keys": [RULE | {"key": "mod+y"}]})
    prefs.run(["apply"])
    assert json.loads(keys.read_text())[1]["key"] == "mod+y"


def test_exported_theme(shared: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = Path(prefs.HOME) / "userdata/themes"
    folder.mkdir(parents=True)
    put(
        folder / "forest.json",
        THEME
        | {
            "id": "forest",
            "collection": {"id": "trees", "label": "Trees"},
            "managed": True,
            "syntax": {
                "dark": {
                    "keyword": {
                        "color": "#abcdef",
                        "font_style": "italic",
                        "font_weight": 700,
                    }
                }
            },
        },
    )
    put(folder / "unsafe.json", THEME | {"css": "url(x)"})
    prefs.run(["save", "dark", "forest"])
    assert "Skipping theme unsafe" in capsys.readouterr().err
    assert json.loads(shared.read_text())["themes"] == {"forest": THEME}
    with pytest.raises(ValueError, match="unsupported theme unsafe"):
        prefs.run(["save", "dark", "unsafe"])
    assert json.loads(shared.read_text())["theme"] == "forest"


def test_full_theme_directory(shared: Path) -> None:
    shared.parent.mkdir()
    put(
        shared, {"theme": "aaa", "appearance": "", "keys": [], "themes": {"aaa": THEME}}
    )
    folder = Path(prefs.HOME) / "userdata/themes"
    folder.mkdir(parents=True)
    for i in range(32):
        put(folder / f"mine-{i}.json", THEME)
    prefs.run(["apply"])
    assert len(list(folder.iterdir())) == 32
    assert not (folder / "aaa.json").exists()
    assert not (folder.parent / "settings.json").exists()


@pytest.mark.parametrize("fresh", [True, False])
def test_stock_conflicts_and_swaps(
    shared: Path, fresh: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    sidebar = {"command": "sidebar.toggle", "key": "mod+b"}
    terminal = {"command": "terminal.toggle", "key": "mod+j"}
    split = {"command": "terminal.split", "key": "mod+d", "when": "terminalFocus"}
    settle = {
        "command": "thread.settle",
        "key": "mod+shift+s",
        "when": "!terminalFocus",
    }
    diff = {"command": "diff.toggle", "key": "mod+d", "when": "!terminalFocus"}
    shared.parent.mkdir()
    keys = Path(prefs.HOME) / "userdata/keybindings.json"
    keys.parent.mkdir()
    if not fresh:
        put(keys, [sidebar, terminal, split, settle, diff])
    swapped = [sidebar | {"key": "mod+j"}, terminal | {"key": "mod+b"}]
    data: dict[str, Any] = {
        "appearance": "",
        "theme": "",
        "themes": {},
        "keys": swapped + [diff],
    }
    put(shared, data)
    prefs.run(["apply"])
    result = json.loads(keys.read_text())
    assert all(r in result for r in [*swapped, diff])
    if not fresh:
        assert split in result and settle in result
    assert not capsys.readouterr().err
    put(shared, data | {"keys": [RULE | {"key": "mod+shift+s"}, terminal]})
    prefs.run(["apply"])
    # Sidebar keeps mod+j on rejection, so terminal cannot reclaim it.
    assert json.loads(keys.read_text()) == result
    warning = capsys.readouterr().err
    assert "sidebar.toggle" in warning and "terminal.toggle" in warning


def test_publishers_follow_each_other(
    shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = Path(prefs.HOME) / "userdata"
    b = tmp_path / "other/userdata"
    (a / "themes").mkdir(parents=True)
    b.parent.mkdir()
    put(
        a / "settings.json",
        {
            "defaultTheme": "forest",
            "defaultThemeSetAt": "2025",
            "defaultAppearance": "dark",
            "environmentName": "private",
        },
    )
    put(a / "themes/forest.json", THEME | {"id": "private"})
    put(a / "keybindings.json", [RULE, PRIVATE])
    prefs.run(["save", "dark"])
    assert "private" not in (a / prefs.BASELINE).read_text()
    monkeypatch.setattr(prefs, "HOME", str(b.parent))
    prefs.run(["apply"])
    assert json.loads((b / "settings.json").read_text())["defaultTheme"] == "forest"
    updated = THEME | {"name": "Updated"}
    updated_rule = RULE | {"key": "mod+alt+r"}
    put(b / "themes/forest.json", updated)
    put(b / "keybindings.json", [updated_rule])
    prefs.run(["save", "light", "iris"])
    monkeypatch.setattr(prefs, "HOME", str(a.parent))
    prefs.run(["apply"])
    result = json.loads((a / "settings.json").read_text())
    assert result["defaultTheme"] == "iris"
    assert result["defaultAppearance"] == "light"
    assert result["environmentName"] == "private"
    assert json.loads((a / "themes/forest.json").read_text()) == updated | {
        "id": "private"
    }
    assert json.loads((a / "keybindings.json").read_text()) == [PRIVATE, updated_rule]
    # B explicitly published its edits and should follow A's next save.
    put(a / "themes/forest.json", THEME)
    put(a / "keybindings.json", [RULE])
    prefs.run(["save"])
    monkeypatch.setattr(prefs, "HOME", str(b.parent))
    prefs.run(["apply"])
    assert json.loads((b / "themes/forest.json").read_text()) == THEME
    assert json.loads((b / "keybindings.json").read_text()) == [RULE]


def test_unpublished_overrides(
    shared: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prefs.run(["save", "dark", "iris"])
    user = Path(prefs.HOME) / "userdata"
    put(user / "settings.json", {"defaultAppearance": "system"})
    prefs.run(["save", "light"])
    assert "No theme default" in capsys.readouterr().out
    assert json.loads(shared.read_text())["theme"] == ""
    prefs.run(["apply"])
    assert json.loads((user / "settings.json").read_text()) == {
        "defaultAppearance": "system"
    }
