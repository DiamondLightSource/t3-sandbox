# Adapted for t3-sandbox from DiamondLightSource/claude-sandbox (Apache-2.0).
"""The T3 window's network namespace (window.py)."""

import argparse
import contextlib
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from t3_sandbox import links
from t3_sandbox import window as t3


def namespaces() -> bool:
    """Whether podman can make a network namespace for this user."""
    try:
        t3.check()
    except t3.BrowserError as e:
        refused = "podman" in str(e)
        # Set in CI, where skipping these tests would go unnoticed.
        if refused and os.environ.get("JAIL_NETNS_REQUIRE") != "1":
            return False
        raise
    return True


needs_namespace = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not namespaces(),
    reason="needs rootless podman",
)


def echo_server() -> socket.socket:
    """Answers each connection with what it got, upper-cased, at its end."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
                conn.sendall(data.upper())

    threading.Thread(target=serve, daemon=True).start()
    return server


def test_the_relay_carries_both_directions_and_the_end() -> None:
    with echo_server() as server, socket.create_server(("127.0.0.1", 0)) as front:
        connect = t3.to_port(server.getsockname()[1])
        threading.Thread(target=t3.relay, args=(front, connect), daemon=True).start()
        sent = b"abc" * 100_000
        with socket.create_connection(front.getsockname(), 5) as s:
            threading.Thread(
                target=lambda: (s.sendall(sent), s.shutdown(socket.SHUT_WR))
            ).start()
            got = b""
            while chunk := s.recv(65536):
                got += chunk
        assert got == sent.upper()


def test_the_relay_closes_when_the_server_is_gone() -> None:
    with socket.create_server(("127.0.0.1", 0)) as gone:
        port = gone.getsockname()[1]
    with socket.create_server(("127.0.0.1", 0)) as front:
        threading.Thread(
            target=t3.relay, args=(front, t3.to_port(port)), daemon=True
        ).start()
        with socket.create_connection(front.getsockname(), 5) as s:
            assert s.recv(1) == b""


@needs_namespace
def test_the_namespace_holds_one_port_and_the_users_uid(tmp_path: Path) -> None:
    script = (
        "import os, socket, sys\n"
        "assert os.environ['GTK_IM_MODULE'] == 'gtk-im-context-simple'\n"
        "assert os.environ['XMODIFIERS'] == '@im=none'\n"
        "names = [n for _, n in socket.if_nameindex()]\n"
        "s = socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5)\n"
        "s.sendall(b'hi'); s.shutdown(socket.SHUT_WR)\n"
        "open(sys.argv[2], 'w').write(f'{names} {os.getuid()} {s.recv(9)}')\n"
    )
    out = tmp_path / "out"
    with echo_server() as server:
        port = server.getsockname()[1]
        with t3.Confined(port) as ns:
            command = [sys.executable, "-I", "-c", script, str(port), str(out)]
            assert ns.run(command) == 0
    assert out.read_text() == f"['lo'] {os.getuid()} b'HI'"


@needs_namespace
def test_the_browser_gets_its_control_pipe_on_3_and_4() -> None:
    script = "import os; os.write(4, os.read(3, 9).upper())"
    got: list[bytes] = []

    def control(read: int, write: int) -> None:
        os.write(write, b"hi")
        got.append(os.read(read, 9))

    with t3.Confined(free_port()) as ns:
        command = [sys.executable, "-I", "-c", script]
        assert ns.run(command, control=control) == 0
    for _ in range(100):
        if got:
            break
        time.sleep(0.05)
    assert got == [b"HI"]


@needs_namespace
def test_check_notices_a_namespace_that_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_namespace(self: t3.Confined, command: list[str], *_: object) -> int:
        import subprocess

        return subprocess.call(command)

    monkeypatch.setattr(t3.Confined, "run", no_namespace)
    with pytest.raises(t3.BrowserError, match="did not hold"):
        t3.check()


def test_the_window_needs_podman(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t3, "PODMAN", "no-such-podman")
    with pytest.raises(t3.BrowserError, match="needs podman"):
        t3.check()


def test_find_browser(tmp_path: Path) -> None:
    have = {"chromium": "/usr/bin/chromium", "my": "/opt/my"}
    assert t3.find_browser({}, have.get) == "/usr/bin/chromium"
    assert t3.find_browser({t3.BROWSER_ENV: "my"}, have.get) == "/opt/my"
    assert t3.find_browser({t3.BROWSER_ENV: "no"}, have.get) is None


def test_wayland_under_wsl_only(tmp_path: Path) -> None:
    wsl, linux = tmp_path / "wsl", tmp_path / "linux"
    wsl.write_text("6.6.87.2-microsoft-standard-WSL2\n")
    linux.write_text("4.18.0-553.el8_10.x86_64\n")
    env = {"XDG_RUNTIME_DIR": str(tmp_path), "WAYLAND_DISPLAY": "wayland-0"}
    assert not t3.wslg_wayland(env, wsl)  # no such socket
    (tmp_path / "wayland-0").touch()
    assert t3.wslg_wayland(env, wsl)
    assert not t3.wslg_wayland(env, linux)
    assert not t3.wslg_wayland(env, tmp_path / "absent")
    assert not t3.wslg_wayland({}, wsl)
    flag = "--ozone-platform=wayland"
    assert flag in t3.browser_command("b", tmp_path, 1, True)
    assert flag not in t3.browser_command("b", tmp_path, 1)


def test_each_project_and_port_has_its_own_profile(tmp_path: Path) -> None:
    env = {"HOME": "/h"}
    one, two = tmp_path / "x/p", tmp_path / "y/p"
    assert t3.profile_dir(env, 3773, one) != t3.profile_dir(env, 3773, two)
    assert t3.profile_dir(env, 3773, Path.cwd()) == t3.profile_dir(env, 3773)
    a, b = t3.profile_dir(env, 3773), t3.profile_dir(env, 3774)
    assert a != b and a.parent == Path("/h/.local/state/t3-sandbox")
    command = t3.browser_command("/b", a, 3773)
    assert f"--user-data-dir={a}" in command
    assert command[-1] == "--app=http://127.0.0.1:3773/"
    # The namespace does not cover the system resolver's Unix socket.
    assert "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1" in command


@pytest.mark.parametrize(
    "before",
    [None, '{"a": 1, "download_restrictions": 0, "policy": {"b": 2}}', "x"],
)
def test_the_profile_refuses_downloads_and_other_programs(
    tmp_path: Path, before: str | None
) -> None:
    path = tmp_path / "Default/Preferences"
    if before is not None:
        path.parent.mkdir()
        path.write_text(before)
    t3.restrict(tmp_path)
    kept = bool(before and "a" in before)
    new = json.loads(path.read_text())
    assert new.pop("download_restrictions") == 3
    policy = new.pop("policy")
    assert new == ({"a": 1} if kept else {})
    assert policy.pop("url_blocklist") == ["*"]
    allowed = policy.pop("url_allowlist")
    assert allowed == ["http://*", "https://*", "blob:*", "data:*", "about:*"]
    assert policy == ({"b": 2} if kept else {})


def fake_engine(tmp_path: Path) -> str:
    """An engine whose containers are this host, except the one named other."""
    script = tmp_path / "engine"
    script.write_text('#!/bin/sh\n[ "$2" != other ] || exit 1\nshift 2\nexec "$@"\n')
    script.chmod(0o755)
    return str(script)


def test_a_file_name_cannot_stand_for_a_socket(tmp_path: Path) -> None:
    name = "x -> socket:[4194304999]"  # no socket has this number
    with (tmp_path / name).open("w"), (tmp_path / "socket:[4194304999]").open("w"):
        assert not t3.held_by((fake_engine(tmp_path), "mine"), "4194304999")


def test_ending_the_window_waits_for_the_browser() -> None:
    # The child goes at once; what it started takes its time, or never goes.
    for trap, patience, least in (("sleep 1; exit", 10, 0.9), ("", 1, 0.9)):
        script = f"(trap '{trap}' TERM; while :; do sleep 0.1; done) & echo up; wait"
        child = subprocess.Popen(
            ["/bin/sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True
        )
        assert child.stdout and child.stdout.readline()
        time.sleep(0.2)
        start = time.monotonic()
        t3.end_group(child, patience)
        assert least < time.monotonic() - start < 5
        child.stdout.close()
        ps = subprocess.run(["ps", "-eo", "pgid,stat"], capture_output=True, text=True)
        left = [
            s for s in map(str.split, ps.stdout.splitlines()) if s[0] == str(child.pid)
        ]
        assert all(s[1].startswith("Z") for s in left)


def test_the_server_must_be_the_projects_own(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = fake_engine(tmp_path)
    env = {"HOME": str(tmp_path), t3.BROWSER_ENV: sys.executable}
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert t3.held_by((engine, "mine"), t3.listener(port))
        assert not t3.held_by((engine, "other"), t3.listener(port))
        assert not t3.held_by((engine, "mine"), "1")
        assert not t3.held_by((engine, "mine"), None)
        assert not t3.held_by((str(tmp_path / "absent"), "mine"), t3.listener(port))
        ns = argparse.Namespace(port=port)
        assert t3.run(ns, env, (engine, "other")) == 1
    assert (
        f"could not confirm that container other owns port {port}"
        in capsys.readouterr().err
    )
    assert not (tmp_path / ".local").exists()  # no profile touched


@needs_namespace
def test_a_browser_that_fails_beside_the_server_is_reported(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = fake_browser(tmp_path)
    Path(env[t3.BROWSER_ENV]).write_text("#!/bin/sh\nexit 9\n")
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    conn, _ = server.accept()
                    with conn, contextlib.suppress(OSError):
                        conn.sendall(b"page")

        threading.Thread(target=serve, daemon=True).start()
        argv = [sys.executable, str(t3.__file__), "--wait", "--port", str(port)]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 9
    assert f"ended with status 9 on port {port}" in done.stderr
    profile = t3.profile_dir(env, port)
    assert "download_restrictions" in (profile / "Default/Preferences").read_text()


@pytest.mark.parametrize(
    ("platform", "port", "browser", "message"),
    [
        ("win32", 3773, "x", "run it in WSL"),
        ("linux", 0, "x", "must be 1-65535"),
        ("linux", 3773, "no-such-browser", "no Chromium-based browser"),
        ("linux", 1, sys.executable, "nothing is listening"),
    ],
)
def test_refusals(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    port: int,
    browser: str,
    message: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    env = {"HOME": "/h", t3.BROWSER_ENV: browser}
    assert t3.run(argparse.Namespace(port=port), env) == 1
    assert message in capsys.readouterr().err


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as s:
        return int(s.getsockname()[1])


def fake_browser(tmp_path: Path) -> dict[str, str]:
    """A "browser" that records its start, fetches the page, and stays open."""
    script = tmp_path / "browser"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, socket, sys, time\n"
        "assert '--remote-debugging-pipe' in sys.argv\n"
        "assert os.read(3, 1) == b'{'  # links speaks first\n"
        "port = int(sys.argv[-1].rstrip('/').rpartition(':')[2])\n"
        "s = socket.create_connection(('127.0.0.1', port), 5)\n"
        f"pathlib.Path({str(tmp_path / 'got')!r}).write_bytes(s.recv(16))\n"
        "time.sleep(60)\n"
    )
    script.chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/xdg-open").symlink_to("/bin/true")
    return {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin",
        "DISPLAY": ":0",
        t3.BROWSER_ENV: str(script),
    }


@needs_namespace
def test_the_window_opens_with_the_server_and_closes_with_it(tmp_path: Path) -> None:
    env, port, got = fake_browser(tmp_path), free_port(), tmp_path / "got"
    with t3.alongside(port, env, (fake_engine(tmp_path), "mine")):
        time.sleep(0.6)
        assert not got.exists()  # no server yet
        with socket.create_server(("127.0.0.1", port)) as server:
            server.settimeout(20)
            while not got.exists() or not got.read_bytes():
                conn, _ = server.accept()  # wait_for()'s look, then the page
                with conn, contextlib.suppress(OSError):
                    conn.sendall(b"page")
                time.sleep(0.2)
    assert got.read_bytes() == b"page"
    assert not list(tmp_path.glob("t3-browser-*"))  # the relay's directory
    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True)
    assert str(tmp_path / "browser") not in ps.stdout


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"DISPLAY": ""}, "no local display"),
        ({"DISPLAY": "localhost:10.0"}, "no local display"),
        ({t3.BROWSER_ENV: "no-such-browser"}, "no Chrome"),
    ],
)
def test_without_a_window_the_server_still_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, str],
    said: str,
) -> None:
    ran = False
    env = {"DISPLAY": ":0", t3.BROWSER_ENV: sys.executable, **change}
    with t3.alongside(free_port(), env):
        ran = True
    assert ran and said in capsys.readouterr().err


def test_no_window_on_another_servers_port(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(subprocess, "Popen", None)  # starting one would fail
    with socket.create_server(("127.0.0.1", 0)) as s:
        with t3.alongside(s.getsockname()[1], {"DISPLAY": ":0"}):
            pass
    assert capsys.readouterr().err == ""


def test_waiting_ends_with_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    parents = iter([10, 10, 1])
    monkeypatch.setattr(os, "getppid", lambda: next(parents))
    assert not t3.wait_for(free_port())


def test_a_relay_with_no_server_behind_it_is_not_answering() -> None:
    with socket.create_server(("127.0.0.1", 0)) as s:
        port, replies = s.getsockname()[1], [b"", b"HTTP/1.0 200 OK"]

        def serve() -> None:
            for reply in replies:
                conn, _ = s.accept()
                with conn:
                    if reply:
                        conn.recv(99)
                        conn.sendall(reply)

        threading.Thread(target=serve, daemon=True).start()
        assert not t3.answering(port)
        assert t3.answering(port)
    assert not t3.answering(port)


@needs_namespace
def test_a_window_already_open_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"HOME": str(tmp_path), t3.BROWSER_ENV: sys.executable}
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        profile = t3.profile_dir(env, port)
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        assert not t3.window_open(profile)
        lock.symlink_to(f"{socket.gethostname()}-{2**22 + 1}")  # after a crash
        assert not t3.window_open(profile)
        lock.unlink()
        lock.symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        assert not t3.window_open(profile)  # the number is another program's
        lock.unlink()
        argv = [sys.executable, "-c", "input()", f"--user-data-dir={profile}"]
        with subprocess.Popen(argv, stdin=subprocess.PIPE) as browser:
            lock.symlink_to(f"{socket.gethostname()}-{browser.pid}")
            assert t3.run(argparse.Namespace(port=port), env) == 1
            browser.kill()
    assert "already open" in capsys.readouterr().err


@needs_namespace
def test_a_reopened_window_ends_with_its_own_server(tmp_path: Path) -> None:
    """The next server on the port may be another project's."""
    env, port, got = fake_browser(tmp_path), free_port(), tmp_path / "got"
    with subprocess.Popen(
        [sys.executable, "-c", SERVER, str(port)], stdout=subprocess.PIPE
    ) as first:
        assert first.stdout and first.stdout.readline()
        argv = [sys.executable, str(t3.__file__), "--port", str(port)]
        window = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while not got.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert got.exists() and window.poll() is None
        first.kill()
    with socket.create_server(("127.0.0.1", port)):  # at once
        assert window.wait(20) == 0
    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True)
    assert str(tmp_path / "browser") not in ps.stdout


SERVER = """
import socket, sys
with socket.create_server(("127.0.0.1", int(sys.argv[1]))) as s:
    print("up", flush=True)
    while True:
        conn, _ = s.accept()
        with conn:
            try:
                conn.sendall(b"page")
            except OSError:
                pass
"""


def test_listener(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        if sys.platform.startswith("linux"):
            assert t3.listener(port) == str(os.fstat(s.fileno()).st_ino)
    assert t3.listener(port) is None
    assert t3.listener(port, tmp_path / "absent") is None


# What a page does by itself, then one link or button in each 40 pixels.
LINKS = b"""<!doctype html><body style="margin: 0">
<style>a, button { position: absolute; left: 0; width: 300px; height: 30px }</style>
<a style="top: 0" href="https://blank.example/" target="_blank">blank</a>
<a style="top: 40px" href="https://same.example/">same</a>
<button style="top: 80px" onclick="setTimeout(() =>
  window.open('https://late.example/'), 1000)">late</button>
<button style="top: 120px" onclick="window.open('https://one.example/');
  location = 'https://two.example/'">two at once</button>
<label style="position: absolute; top: 160px" for="o1">one press, many clicks
</label><label for="o2"><output id="o1"></output></label><label for="o3">
<output id="o2"></output></label><input type="checkbox" id="o3">
<button style="top: 200px" id="held">held</button>
<button style="top: 240px" oncontextmenu="open_('menu')">menu</button>
<iframe style="position: absolute; left: 0; top: 280px; border: 0"
  sandbox="allow-scripts allow-popups" srcdoc="<body style='margin: 0'>
  <a href='https://framed.example/' target=_blank>framed</a>"></iframe>
<button style="top: 480px" onclick="const w = window.open();
  const a = w.document.createElement('a'); a.href = 'https://blank2.example/';
  w.document.body.append(a); a.click()">through a blank window</button>
<script>
let n = 0;
const open_ = (name) => { location = `https://${name}${n++}.example/` };
const slowly = (name) => {
  open_(name);
  for (const end = Date.now() + 300; Date.now() < end; );
};
for (const label of document.querySelectorAll("label"))
  label.addEventListener("click", () => slowly("label"));
held.onfocus = () => fetch("/focused");
held.onclick = () => slowly("held");
onload = () => {
  window.open("https://popup.example/");
  for (const link of document.links) link.click();
  const made = { ctrlKey: true, bubbles: true, cancelable: true };
  document.links[1].dispatchEvent(new MouseEvent("click", made));
  setTimeout(() => { location = "https://itself.example/" }, 300);
  setTimeout(() => fetch("/" + typeof clicked), 800);
};
</script>"""


def chromium() -> str:
    browser = t3.find_browser(os.environ)
    if browser is None:
        if os.environ.get("JAIL_NETNS_REQUIRE") == "1":
            pytest.fail("no Chromium-based browser")
        pytest.skip("no Chromium-based browser")
    return browser


@needs_namespace
@pytest.mark.parametrize("mode", ["baseline", "frames-only", "links"])
def test_dedicated_worker_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Start a module worker after Links has configured the page, as on paste."""
    piped = mode != "baseline"
    browser = chromium()
    ready = threading.Event()
    attached = threading.Event()
    asked: list[str] = []
    loaded: list[float] = []  # when Chromium asked for the page
    shown: list[str] = []

    class Links(links.Links):
        def __init__(
            self,
            port: int,
            send: Callable[[links.Message], None],
            show: Callable[[str], None],
        ) -> None:
            def forward(message: links.Message) -> None:
                # Reproduce the previous filter without changing page setup.
                if (
                    mode == "frames-only"
                    and message.get("sessionId")
                    and message["method"] == "Target.setAutoAttach"
                ):
                    message["params"]["filter"] = [{"type": "iframe"}]
                send(message)

            super().__init__(port, forward, show)

        def handle(self, message: links.Message) -> None:
            super().handle(message)
            if message.get("method") == "Target.attachedToTarget":
                params = message["params"]
                if params["targetInfo"]["type"] == "worker":
                    attached.set()
                if params["targetInfo"]["type"] == "page":
                    # Wait for a round trip after the page's setAutoAttach.
                    self.call(
                        "Page.getFrameTree", params["sessionId"], lambda _: ready.set()
                    )

    monkeypatch.setattr(links, "Links", Links)
    if not piped:
        ready.set()

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            if self.path == "/":
                loaded.append(time.monotonic())
                body = b"""<script type="module">
                    if (!(await fetch("/ready")).ok) throw Error("Links not ready");
                    const worker = new Worker("/worker.js", {type: "module"});
                    const timer = setTimeout(() => fetch("/timeout"), 6000);
                    worker.onerror = () => fetch("/error");
                    worker.onmessage = e => {
                        clearTimeout(timer);
                        fetch("/reply/" + e.data);
                    };
                    worker.postMessage("ping");
                </script>"""
                mime = "text/html"
            elif self.path == "/worker.js":
                body = b"self.onmessage = e => self.postMessage(e.data + '-pong');"
                mime = "text/javascript"
            else:
                if self.path == "/ready" and not ready.wait(15):
                    self.send_error(504)
                    return
                body = b""
                mime = "text/plain"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_port

        def control(read: int, write: int) -> None:
            links.serve(port, read, write, shown.append)

        profile = tmp_path / "profile"
        t3.restrict(profile)
        command = t3.browser_command(browser, profile, port)
        command.insert(1, "--headless")
        if piped:
            command.insert(1, "--remote-debugging-pipe")
        launched = time.monotonic()

        def done() -> bool:
            if any(
                path in asked for path in ("/reply/ping-pong", "/timeout", "/error")
            ):
                return True
            # The page reports within 21 s of loading: /ready, then its timer.
            # In CI the first case, the job's first Chromium, has taken from
            # 2 s to over 25 s in all, so starting has a limit of its own,
            # which only a browser that never loads the page should reach.
            if loaded:
                return time.monotonic() >= loaded[0] + 25
            return time.monotonic() >= launched + 120

        with t3.Confined(port) as confined:
            confined.run(command, True, done, control if piped else None)
        server.shutdown()
    assert loaded, "Chromium did not load the page"
    assert ready.is_set()
    assert "/worker.js" in asked
    assert not shown
    assert "/error" not in asked
    assert attached.is_set() == (mode == "links")
    replied = "/reply/ping-pong" in asked
    if mode == "frames-only":
        # Chrome versions can differ. The old behaviour is evidence, not
        # a requirement that browsers keep reproducing the bug.
        assert replied or "/timeout" in asked
        with capsys.disabled():
            print("Iframe-only worker control:", "replied" if replied else "timed out")
    else:
        assert replied


@needs_namespace
def test_only_the_users_clicks_open_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a real browser, which the launcher's own code confines and controls."""
    browser = chromium()
    asked: list[str] = []
    sessions: list[str] = []
    windows: set[str] = set()
    shown: list[str] = []
    done = threading.Event()

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(LINKS)

        def log_message(self, format: str, *args: object) -> None:
            pass

    class Links(links.Links):
        def handle(self, message: links.Message) -> None:
            if message.get("method") == "Target.attachedToTarget":
                if message["params"]["targetInfo"]["type"] == "page":
                    windows.add(message["params"]["sessionId"])
                sessions.append(message["params"]["sessionId"])
            if message.get("method") == "Target.detachedFromTarget":
                windows.discard(message["params"]["sessionId"])
            super().handle(message)

    monkeypatch.setattr(links, "Links", Links)

    def until(true: Callable[[], bool]) -> None:
        end = time.monotonic() + 20
        while not true() and time.monotonic() < end:
            time.sleep(0.05)

    def user(write: int) -> None:
        def send(method: str, **params: object) -> None:
            message = {"id": 1_000_000, "method": method, "params": params}
            message["sessionId"] = sessions[0]
            os.write(write, json.dumps(message).encode() + b"\0")

        def click(y: int, button: str = "left", modifiers: int = 0) -> None:
            before = len(shown)
            for kind in ("mousePressed", "mouseReleased"):
                at = {"type": kind, "x": 20, "y": y, "modifiers": modifiers}
                send("Input.dispatchMouseEvent", **at, button=button, clickCount=1)
            until(lambda: len(shown) > before)

        until(lambda: "/undefined" in asked)  # the page cannot see the binding
        shown.append("-- clicks")
        click(10)
        click(50)
        click(50, modifiers=2)  # Ctrl
        click(50, button="middle")
        click(90)
        click(130)
        click(170)
        time.sleep(1.5)
        send("Runtime.evaluate", expression="held.focus()")
        until(lambda: "/focused" in asked)  # a key could overtake it
        for repeat in [False, True, True, True]:
            enter = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}
            send(
                "Input.dispatchKeyEvent",
                **{"type": "keyDown", "text": "\r", "autoRepeat": repeat, **enter},
            )
        time.sleep(2)
        click(250, button="right")
        click(290)
        click(490)
        until(lambda: len(windows) == 1)
        time.sleep(1)
        done.set()

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_port

        def control(read: int, write: int) -> None:
            threading.Thread(target=user, args=(write,), daemon=True).start()
            links.serve(port, read, write, shown.append)

        command = t3.browser_command(browser, tmp_path / "profile", port)
        options = ["--headless", "--remote-debugging-pipe"]
        with t3.Confined(port) as confined:
            confined.run([browser, *options, *command[1:]], True, done.is_set, control)
        server.shutdown()
    same = "https://same.example/"
    assert [re.sub(r"\d", "", url) for url in shown] == [
        "-- clicks",
        "https://blank.example/",
        *(same, same, same),
        "https://late.example/",
        "https://one.example/",
        "https://label.example/",
        "https://held.example/",
        "https://menu.example/",
        "https://framed.example/",
        "https://blank.example/",
    ]
    assert len(windows) == 1  # no empty ones are left
