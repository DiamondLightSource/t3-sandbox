# Adapted for t3-sandbox from DiamondLightSource/claude-sandbox (Apache-2.0).
"""Links out of T3 Code's window: which open, and where."""

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from t3_sandbox import links
from t3_sandbox.links import Links, Message

PORT = 3773
DOCS = "https://docs.python.org/3/?q=a&b#c"


class Browser:
    """The browser's end: what it was told, and the events it sends."""

    def __init__(self) -> None:
        self.sent: list[Message] = []
        self.shown: list[str] = []
        self.links = Links(PORT, self.sent.append, self.shown.append)

    def event(self, method: str, session: str = "", **params: Any) -> None:
        self.links.handle({"method": method, "sessionId": session, "params": params})

    def attach(self, name: str, opener: str = "") -> None:
        self.event(
            "Target.attachedToTarget",
            sessionId=f"s-{name}",
            targetInfo={"targetId": name, "url": "", "openerId": opener},
        )

    def request(self, name: str, url: str, frame: str = "") -> None:
        self.event(
            "Fetch.requestPaused",
            f"s-{name}",
            requestId="r",
            request={"url": url.partition("#")[0]}
            | ({"urlFragment": "#" + url.partition("#")[2]} if "#" in url else {}),
            frameId=frame or name,
        )

    def empty(self, *names: str) -> None:
        """Answer whether each window that was looked at is empty."""
        for m in self.told("Runtime.evaluate"):
            if "about:blank" in m["params"]["expression"]:
                value = m["sessionId"].removeprefix("s-") in names
                result = {"result": {"value": value}}
                self.links.handle({"id": m["id"], "result": result})

    def closed(self) -> list[str]:
        return [m["params"]["targetId"] for m in self.told("Target.closeTarget")]

    def told(self, method: str) -> list[Message]:
        return [m for m in self.sent if m["method"] == method]

    def reply(self, method: str, **result: Any) -> None:
        self.links.handle({"id": self.told(method)[-1]["id"], "result": result})

    def t3(self) -> "Browser":
        """With T3 Code's page open."""
        self.links.start()
        self.attach("main")
        self.request("main", f"http://127.0.0.1:{PORT}/")
        return self

    def click(self, name: str = "main") -> None:
        self.event("Runtime.bindingCalled", f"s-{name}", name="clicked", payload="")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [100.0]
    monkeypatch.setattr(links.time, "monotonic", lambda: now[0])
    return now


def test_the_servers_pages_open_in_the_window() -> None:
    b = Browser().t3()
    attach = b.told("Target.setAutoAttach")[0]
    assert attach["params"]["waitForDebuggerOnStart"] is True
    # Told to stop documents, and to report clicks, before it runs.
    order = [m["method"] for m in b.sent if m.get("sessionId") == "s-main"]
    last = order.index("Runtime.runIfWaitingForDebugger")
    assert order.index("Fetch.enable") < last
    script = order.index("Page.addScriptToEvaluateOnNewDocument")
    assert order.index("Runtime.enable") < last
    assert order.index("Runtime.addBinding") < script < last
    b.click()
    b.request("main", f"http://127.0.0.1:{PORT}/settings")
    assert len(b.told("Fetch.continueRequest")) == 2 and b.shown == []


def test_the_page_cannot_see_the_clicks_report() -> None:
    """Both are kept to a world of their own."""
    b = Browser().t3()
    (binding,) = b.told("Runtime.addBinding")
    (script,) = b.told("Page.addScriptToEvaluateOnNewDocument")
    world = script["params"]["worldName"]
    assert world and binding["params"]["executionContextName"] == world


def test_a_click_opens_one_address(clock: list[float]) -> None:
    b = Browser().t3()
    b.request("main", "https://example.com/")  # by itself
    assert b.shown == []
    b.click()
    b.request("main", DOCS)
    b.request("main", "https://example.com/")
    assert b.shown == [DOCS]
    stopped = b.told("Fetch.fulfillRequest")
    assert [m["params"]["responseCode"] for m in stopped] == [204] * 3  # it stays
    b.click()
    clock[0] += 4
    b.request("main", DOCS)
    assert b.shown == [DOCS] * 2
    b.click()
    clock[0] += 6
    b.request("main", DOCS)
    assert b.shown == [DOCS] * 2


def test_another_binding_is_no_click() -> None:
    b = Browser().t3()
    b.event("Runtime.bindingCalled", "s-main", name="other", payload="")
    b.request("main", DOCS)
    assert b.shown == []


@pytest.mark.parametrize("event", [True, False])
def test_a_link_that_chromium_started_on_by_itself(event: bool) -> None:
    b = Browser().t3()
    b.click()

    def arrives(name: str, **frame: str) -> None:
        b.attach(name)
        if event:
            b.event("Page.frameNavigated", f"s-{name}", frame=frame)
        else:
            b.reply("Page.getFrameTree", frameTree={"frame": frame})

    arrives("fine", id="fine", url=f"http://127.0.0.1:{PORT}/")
    arrives("down", id="down", unreachableUrl=f"http://127.0.0.1:{PORT}/")
    arrives("inner", id="x", parentId="inner", unreachableUrl=DOCS)
    assert b.shown == []
    arrives("tab", id="tab", unreachableUrl=DOCS)
    b.empty("tab")
    assert b.closed() == ["tab"]
    b.request("tab", DOCS)  # Chromium may report it twice
    assert b.shown == [DOCS]


def test_so_is_that_links_own_address() -> None:
    b = Browser().t3()
    b.click()
    b.attach("tab")
    at = {"frameId": "tab", "url": "http://a.example/"}
    b.event("Page.frameStartedNavigating", "s-tab", **at)
    frame = {"id": "tab", "unreachableUrl": "https://a.example/"}
    b.event("Page.frameNavigated", "s-tab", frame=frame)
    assert b.shown == ["http://a.example/"]


def test_t3_codes_own_window_is_never_closed() -> None:
    b = Browser().t3()
    b.event("Page.frameNavigated", "s-main", frame={"unreachableUrl": DOCS})
    b.empty("main")
    assert b.closed() == []
    assert b.told("Page.navigate")[0]["params"]["url"] == f"http://127.0.0.1:{PORT}/"


@pytest.mark.parametrize(
    ("wanted", "stopped", "opened"),
    [
        ("http://a.example/x", "https://a.example/x", "http://a.example/x"),
        ("http://a.example/x", "https://b.example/", "https://b.example/"),
        ("https://a.example/", "https://a.example/", "https://a.example/"),
    ],
)
def test_the_address_is_the_links_own(wanted: str, stopped: str, opened: str) -> None:
    """Chromium tries https first for an http link."""
    b = Browser().t3()
    b.event("Page.frameStartedNavigating", "s-main", frameId="x", url="http://f/")
    b.event("Page.frameStartedNavigating", "s-main", frameId="main", url=wanted)
    b.click()
    b.request("main", stopped)
    assert b.shown == [opened]


def test_a_frame_of_its_own_only_reports_clicks() -> None:
    b = Browser().t3()
    info = {"targetId": "inside", "type": "iframe", "url": ""}
    b.event("Target.attachedToTarget", "s-main", sessionId="s-i", targetInfo=info)
    told = [m["method"] for m in b.sent if m.get("sessionId") == "s-i"]
    assert "Runtime.addBinding" in told and "Fetch.enable" not in told
    assert told[-1] == "Runtime.runIfWaitingForDebugger"
    b.click("i")
    b.request("main", DOCS)
    assert b.shown == [DOCS]


def test_dedicated_workers_are_only_resumed() -> None:
    b = Browser().t3()
    frame = {"targetId": "inside", "type": "iframe"}
    b.event("Target.attachedToTarget", "s-main", sessionId="s-i", targetInfo=frame)
    root, page, iframe = b.told("Target.setAutoAttach")
    assert root["params"]["filter"] == [{"type": "page"}]
    for parent in (page, iframe):
        assert parent["params"]["waitForDebuggerOnStart"] is True
        assert parent["params"]["filter"] == [{"type": "iframe"}, {"type": "worker"}]
        session = parent["sessionId"] + "-worker"
        worker = {"targetId": session, "type": "worker"}
        b.event(
            "Target.attachedToTarget",
            parent["sessionId"],
            sessionId=session,
            targetInfo=worker,
        )
        (resume,) = [m for m in b.sent if m.get("sessionId") == session]
        assert resume["method"] == "Runtime.runIfWaitingForDebugger"


def test_a_window_opened_for_a_link_is_closed() -> None:
    b = Browser().t3()
    b.attach("popup")
    b.request("popup", DOCS)
    b.empty("popup")
    assert b.closed() == ["popup"]


def test_frames_and_odd_addresses_are_refused() -> None:
    b = Browser().t3()
    b.click()
    b.request("main", DOCS, frame="inside")
    for url in (f"http://127.0.0.1:{PORT}0/ x", "ftp://example.com/", 'http://a/"b'):
        b.request("main", url)
    b.request("main", DOCS + "x" * 8192)  # more than a program can be given
    assert len(b.told("Fetch.failRequest")) == 1
    assert len(b.told("Fetch.fulfillRequest")) == 4
    assert b.shown == []
    other = f"http://127.0.0.1:{PORT}@example.com/"  # not the server
    b.request("main", other)
    assert b.shown == [other]


def test_empty_windows_are_closed(clock: list[float]) -> None:
    b = Browser().t3()
    b.attach("popup", opener="main")
    b.links.tidy()
    assert not b.told("Runtime.evaluate")
    clock[0] += 6
    b.links.tidy()
    b.empty("popup")
    assert b.closed() == ["popup"]
    b.links.tidy()
    assert len(b.told("Runtime.evaluate")) == 1  # once, and never T3 Code's own


def test_opener() -> None:
    def which(*there: str) -> Callable[..., str | None]:
        def find(name: str, path: str | None) -> str | None:
            return f"/{name}" if name in there else None

        return find

    both = which("xdg-open", "rundll32.exe")
    windows = ["/rundll32.exe", "url.dll,FileProtocolHandler"]
    assert links.opener({}, True, both) == windows
    assert links.opener({}, True, which("xdg-open")) == ["/xdg-open"]
    assert links.opener({}, False, both) == ["/xdg-open"]
    assert links.opener({}, False, which()) is None


def test_serve_speaks_the_pipes_framing(tmp_path: Path) -> None:
    (theirs, write), (read, ours) = os.pipe(), os.pipe()
    shown: list[str] = []
    done = threading.Thread(target=links.serve, args=(PORT, read, write, shown.append))
    done.start()
    assert json.loads(os.read(theirs, 4096).rstrip(b"\0"))["id"] == 1
    info = {"sessionId": "s", "targetInfo": {"targetId": "t", "url": ""}}
    event = json.dumps({"method": "Target.attachedToTarget", "params": info}).encode()
    os.write(ours, event[:9])  # in two pieces, then two at once
    os.write(ours, event[9:] + b'\0{"method": "Other"}\0')
    told = b""
    while b"runIfWaitingForDebugger" not in told:
        told += os.read(theirs, 4096)
    os.close(ours)
    done.join(5)
    assert not done.is_alive()
    for fd in (theirs, read, write):
        os.close(fd)


def test_open_outside_passes_one_argument(tmp_path: Path) -> None:
    out = tmp_path / "out"
    program = tmp_path / "open"
    script = f'printf "%s|" "$PWD" "$#" "$@" > {out}.new; mv {out}.new {out}'
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    links.open_outside([str(program), "first"], "https://a/$(id)&b;c")
    for _ in range(100):
        if out.exists():
            break
        threading.Event().wait(0.05)
    assert out.read_text() == "/|2|first|https://a/$(id)&b;c|"
    links.open_outside([str(tmp_path / "absent")], "https://a/")  # no error
