# Adapted for t3-sandbox from DiamondLightSource/claude-sandbox (Apache-2.0).
"""Links from T3 Code's window to other sites: a click opens them in the user's
normal browser.

The window can reach only the T3 server, so such a link would fail there. But
the agent controls the page, and the normal browser can reach the internal
network with the user's logins. So a page may not open one by itself: each
click by the user opens one address at most, as it does in a terminal. Where
the click leads is for the user to judge, as it is there.

Chromium's ``--remote-debugging-pipe`` gives the launcher two file descriptors
to control the browser with. There is no port, and the page cannot reach them.
:class:`Links` stops each page's request for another site's document, and
passes it on only just after a click that Chromium itself says was the user's.

Standard library only.
"""

import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, cast
from urllib.parse import urlsplit

Message = dict[str, Any]
Reply = Callable[[Message], None]

# Tells the launcher of each click. It runs in a world of its own in each page,
# before the page's scripts: they can neither see ``clicked`` nor remove the
# listeners, and a click they make up is not trusted. Chromium's own are, and one
# press can make many: a label clicks what it names, which can be in the next
# label, and a key held on a button clicks it again and again. So each press of a
# button or key counts once. The link menu tells the page only that it opened.
WORLD = "t3-sandbox"
CLICKS = """let pressed = false;
for (const type of ["pointerdown", "keydown"])
  addEventListener(type, (e) => {
    if (e.isTrusted && !e.repeat) pressed = true;
  }, true);
for (const type of ["click", "auxclick", "contextmenu"])
  addEventListener(type, (e) => {
    if (e.isTrusted && pressed) { pressed = false; clicked(""); }
  }, true);"""
# A button may need the server's answer before it knows the address. Chromium
# allows a page's own window.open() as long.
CLICK_LASTS = 5.0


def web_address(url: str) -> bool:
    """Whether to open ``url`` at all: http or https, and only characters that
    Chromium leaves in an address, so that no program it is handed to can take
    it for two arguments or for an option. Nor more of them than a program can
    be given."""
    return (
        len(url) <= 8192
        and re.fullmatch(r"https?://[!#-;=?-~]+", url) is not None
        and bool(urlsplit(url).hostname)
    )


def opener(
    env: Mapping[str, str],
    wsl: bool,
    which: Callable[..., str | None] = shutil.which,
) -> list[str] | None:
    """The command that opens an address in the user's normal browser, which is
    the Windows one under WSL. Each is given the address as one argument."""
    if wsl and (rundll := which("rundll32.exe", path=env.get("PATH"))):
        return [rundll, "url.dll,FileProtocolHandler"]
    xdg = which("xdg-open", path=env.get("PATH"))
    return [xdg] if xdg else None


def open_outside(command: list[str], url: str) -> None:
    """Run ``command`` on ``url`` in a session of its own, so that closing T3
    Code's window does not end the user's browser. Not in the project: an older
    xdg-open, a shell script, can take ``*`` in an address for file names."""
    with contextlib.suppress(OSError):
        child = subprocess.Popen(
            [*command, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd="/",
        )
        threading.Thread(target=child.wait, daemon=True).start()


def value_of(result: Message) -> object:
    """What an expression came to, from ``Runtime.evaluate``; None if it failed."""
    remote: Message = result.get("result") or {}
    return remote.get("value")


class Links:
    """One browser's links. ``send`` writes to its control pipe, and
    :meth:`handle` takes each message from it."""

    def __init__(
        self, port: int, send: Callable[[Message], None], show: Callable[[str], None]
    ) -> None:
        self.site = f"http://127.0.0.1:{port}"
        self._send, self._show = send, show
        self._next = 0
        self._replies: dict[int, Reply] = {}
        self._targets: dict[str, str] = {}  # session: its target
        self._main = ""  # the first session: T3 Code's own window
        self._wanted: dict[str, str] = {}  # session: where its page set off for
        self._empty: dict[str, float] = {}  # windows a page opened: when to look
        self._clicked = float("-inf")  # when, unless an address has used it

    def call(
        self, method: str, session: str = "", then: Reply | None = None, **params: Any
    ) -> None:
        self._next += 1
        if then:
            self._replies[self._next] = then
        message: Message = {"id": self._next, "method": method, "params": params}
        self._send(message | ({"sessionId": session} if session else {}))

    def start(self) -> None:
        """Attach to each window, now and before any new one runs."""
        self.call(
            "Target.setAutoAttach",
            autoAttach=True,
            waitForDebuggerOnStart=True,
            flatten=True,
            filter=[{"type": "page"}],
        )

    def handle(self, message: Message) -> None:
        if reply := self._replies.pop(message.get("id", 0), None):
            result: Message = message.get("result") or {}
            reply(result)
            return
        session = str(message.get("sessionId", ""))
        params: Message = message.get("params") or {}
        match message.get("method"):
            case "Target.attachedToTarget":
                self._attached(params["sessionId"], params["targetInfo"])
            case "Target.detachedFromTarget":
                self._detached(params["sessionId"])
            case "Fetch.requestPaused":
                self._requested(session, params)
            case "Page.frameStartedNavigating":
                if params["frameId"] == self._targets.get(session):
                    self._wanted[session] = params["url"]
            case "Page.frameNavigated":
                self._navigated(session, params["frame"])
            case "Runtime.bindingCalled":
                if params["name"] == "clicked":
                    self._clicked = time.monotonic()
            case _:
                pass

    def _attached(self, session: str, target: Message) -> None:
        # Waiting for frames can leave dedicated workers paused too. Attach
        # to release them, without installing document or click handlers.
        if target.get("type") == "worker":
            self.call("Runtime.runIfWaitingForDebugger", session)
            return
        # Frames with a process of their own, such as sandboxed ones, are
        # targets too: only their clicks are of interest.
        self.call(
            "Target.setAutoAttach",
            session,
            autoAttach=True,
            waitForDebuggerOnStart=True,
            flatten=True,
            filter=[{"type": "iframe"}, {"type": "worker"}],
        )
        self._report_clicks(session)
        if target.get("type") == "iframe":
            self.call("Runtime.runIfWaitingForDebugger", session)
            return
        self._targets[session] = target["targetId"]
        self._main = self._main or session
        pages = {"urlPattern": "*", "resourceType": "Document"}
        self.call("Fetch.enable", session, patterns=[pages])
        self.call("Page.enable", session)

        def tree(result: Message) -> None:
            root: Message = result.get("frameTree") or {}
            self._navigated(session, root.get("frame") or {})

        self.call("Page.getFrameTree", session, tree)  # it may be there already
        if target.get("openerId"):
            self._empty[session] = time.monotonic() + CLICK_LASTS
        self.call("Runtime.runIfWaitingForDebugger", session)

    def _report_clicks(self, session: str) -> None:
        self.call("Runtime.enable", session)  # or no binding is reported
        self.call(
            "Runtime.addBinding", session, name="clicked", executionContextName=WORLD
        )
        self.call(
            "Page.addScriptToEvaluateOnNewDocument",
            session,
            source=CLICKS,
            worldName=WORLD,
            runImmediately=True,
        )

    def _detached(self, session: str) -> None:
        self._targets.pop(session, None)
        self._empty.pop(session, None)
        self._wanted.pop(session, None)

    def _requested(self, session: str, params: Message) -> None:
        request = params["requestId"]
        url = params["request"]["url"] + params["request"].get("urlFragment", "")
        if url.startswith(f"{self.site}/"):
            self.call("Fetch.continueRequest", session, requestId=request)
            return
        # A frame in the page is not a link. The page's own frame has the
        # target's number.
        if params.get("frameId") != self._targets.get(session):
            self.call(
                "Fetch.failRequest", session, requestId=request, errorReason="Aborted"
            )
            return
        # "No content" leaves the page as it is. After a failure, Chromium would
        # try http where it had made https of it, and then show an error page.
        self.call("Fetch.fulfillRequest", session, requestId=request, responseCode=204)
        self._link_from(session, url)

    def _navigated(self, session: str, frame: Message) -> None:
        """A link opened with Ctrl, Shift or the middle button: Chromium starts
        on it before it can be stopped, and gets no further than its own error
        page, as the namespace has no such address."""
        url = str(frame.get("unreachableUrl") or "")
        if frame.get("parentId") or not url or url.startswith(f"{self.site}/"):
            return
        self._link_from(session, url)

    def _link_from(self, session: str, url: str) -> None:
        wanted = self._wanted.pop(session, "")
        if url == "https" + wanted.removeprefix("http"):
            url = wanted  # an internal site may have no https
        # Opened for the link alone, though T3 Code may have put the link in it.
        self._close_if_empty(session, "!document.body?.innerText.trim()")
        self._open(url)

    def _close(self, session: str) -> None:
        if session == self._main:  # on an error page, after all
            self.call("Page.navigate", session, url=f"{self.site}/")
        elif target := self._targets.get(session):
            self.call("Target.closeTarget", targetId=target)

    def _open(self, url: str) -> None:
        """One address for each click: Chromium may report a link twice, and a
        page could otherwise open any number."""
        if time.monotonic() - self._clicked < CLICK_LASTS and web_address(url):
            self._clicked = float("-inf")
            self._show(url)

    def _close_if_empty(
        self, session: str, empty: str = "!document.body?.hasChildNodes()"
    ) -> None:
        def looked(result: Message) -> None:
            if value_of(result) is True:
                self._close(session)

        self._empty.pop(session, None)
        self.call(
            "Runtime.evaluate",
            session,
            looked,
            # Chromium's own page, where the profile's block list refused it.
            expression='location.protocol === "chrome-error:" ||'
            f' location.href === "about:blank" && {empty}',
            returnByValue=True,
        )

    def tidy(self) -> None:
        """Close the empty windows that links for other programs leave."""
        now = time.monotonic()
        for session in [s for s, when in self._empty.items() if when < now]:
            self._close_if_empty(session)


def serve(port: int, read: int, write: int, show: Callable[[str], None]) -> None:
    """Handle a browser's links until it closes its end of the pipe. Messages
    are JSON, each ended by a zero byte."""
    from select import select

    def send(message: Message) -> None:
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(write, data) :]

    links = Links(port, send, show)
    buffer = b""
    with contextlib.suppress(OSError):  # the browser went
        links.start()
        while True:
            if select([read], [], [], 0.5)[0]:
                if not (data := os.read(read, 65536)):
                    return
                *messages, buffer = (buffer + data).split(b"\0")
                for message in messages:
                    links.handle(cast(Message, json.loads(message)))
            links.tidy()
