# Adapted for t3-sandbox from DiamondLightSource/claude-sandbox (Apache-2.0).
"""T3 Code's window, outside the jail.

The T3 server is jailed, but the page it serves is drawn by a browser on the
user's desktop, which can reach the internal network. A compromised agent
controls that page: an image link is enough to send a request to a lab
device. So the browser gets a network namespace of its own, holding nothing
but a relay to the server's port.

Browser settings cannot do this. A dead proxy stops TCP, but WebRTC still
sends UDP to any address the page names, whatever its policy flags say
(measured with Edge 159).

    this process   Unix socket -> 127.0.0.1:PORT of the host
    namespace      127.0.0.1:PORT -> Unix socket, and the browser

The namespace stops network traffic only, so more things are closed:

- a page may save a file without asking, and Chromium would put it in the
  user's home. The window's profile refuses downloads;
- a page may follow a ``mailto:`` link by itself, and Chromium would start the
  desktop's program for it, with what the page wrote. The profile refuses
  every address that is neither a web page nor one the page makes for itself;
- the system's resolver may answer name lookups over a Unix socket, which
  would carry names the page chose out to the network. Chromium is told that
  no name exists.

The browser keeps the user's own uid (Chromium refuses to run as root) and
the desktop's display, which is a Unix socket. :func:`check` tries the
namespace before each launch, and no window opens unless it holds.

When given a container, check that it holds the listening socket
(:func:`held_by`). In all cases the relay stops if the listener changes.

:func:`alongside` starts this file with ``--wait`` beside the server,
and ends it with the server.

Links to other sites do not open in this window. ``links.py`` opens those
that the user clicks in their normal browser.

Linux only, and no root needed: the namespace is made inside rootless podman's
user namespace, since Ubuntu 24.04 and later refuse one to most other programs.
On Windows, run it inside WSL. Standard library only.
"""

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import cast

PORT = 3773
BROWSER_ENV = "T3_SANDBOX_BROWSER"
OSRELEASE = Path("/proc/sys/kernel/osrelease")
# Chromium-based only: the options below are Chromium's.
BROWSERS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
)

CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1

Connect = Callable[[], socket.socket]


class BrowserError(RuntimeError):
    """The window cannot be opened confined; the message says why."""


# --- the relay ---------------------------------------------------------------


def _pump(src: socket.socket, dst: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := src.recv(65536):
            dst.sendall(data)
    # Pass the end of the stream on; the other direction may still be open.
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


def _join(client: socket.socket, connect: Connect) -> None:
    with client:
        try:
            server = connect()
        except OSError:
            return  # closing the client is its "connection refused"
        with server:
            back = threading.Thread(target=_pump, args=(server, client), daemon=True)
            back.start()
            _pump(client, server)
            back.join()


def relay(listener: socket.socket, connect: Connect) -> None:
    """Join each connection on ``listener`` to one from ``connect``."""
    with contextlib.suppress(OSError):  # closed
        while True:
            client, _ = listener.accept()
            threading.Thread(target=_join, args=(client, connect), daemon=True).start()


def to_port(port: int) -> Connect:
    return lambda: socket.create_connection(("127.0.0.1", port))


def to_socket(path: str) -> Connect:
    def connect() -> socket.socket:
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect(path)
        except OSError:
            s.close()
            raise
        return s

    return connect


# --- inside the namespace ----------------------------------------------------

# On RHEL 8 the window took no typing until it was started with these. The likely
# cause is the desktop's input method: an abstract Unix socket, if it listens on
# one, belongs to the host's network namespace. So the browser handles keys
# itself. The cost is that an input method, for Chinese say, does not work in it.
OWN_KEYS = {"GTK_IM_MODULE": "gtk-im-context-simple", "XMODIFIERS": "@im=none"}


def enter_namespace(uid: int, gid: int) -> None:
    """Move this process, which must have one thread, to a network namespace
    with loopback only. It starts as root in podman's user namespace, which is
    what allows that, and leaves as ``uid`` and ``gid``, the user's own, in one
    that maps nobody else and has no rights over the network."""
    from fcntl import ioctl

    libc = ctypes.CDLL(None, use_errno=True)

    def unshare(flag: int) -> None:
        if libc.unshare(flag) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    unshare(CLONE_NEWNET)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        request = struct.pack("16sh22x", b"lo", 0)
        flags = struct.unpack("16sh22x", ioctl(s, SIOCGIFFLAGS, request))[1]
        ioctl(s, SIOCSIFFLAGS, struct.pack("16sh22x", b"lo", flags | IFF_UP))
    unshare(CLONE_NEWUSER)
    Path("/proc/self/setgroups").write_text("deny")
    Path("/proc/self/uid_map").write_text(f"{uid} 0 1")
    Path("/proc/self/gid_map").write_text(f"{gid} 0 1")


def inner(
    path: str, port: int, uid: int, gid: int, piped: bool, command: Sequence[str]
) -> int:
    """Enter the namespace, start the relay, and run ``command`` there."""
    if piped:
        # Chromium has its control pipe on descriptors 3 and 4. It comes as
        # stdin and stdout, which podman is sure to pass on.
        move((0, 1), 3)
        os.dup2(2, 1)
    try:
        enter_namespace(uid, gid)
    except OSError as e:
        print(f"t3-sandbox: no network namespace: {e.strerror}", file=sys.stderr)
        return NO_NAMESPACE
    listener = socket.create_server(("127.0.0.1", port))
    threading.Thread(
        target=relay, args=(listener, to_socket(path)), daemon=True
    ).start()
    keep = (3, 4) if piped else ()
    env = {**os.environ, **OWN_KEYS}
    return subprocess.call(command, stdin=subprocess.DEVNULL, pass_fds=keep, env=env)


def move(fds: Sequence[int], to: int) -> None:
    """Give ``fds`` the numbers from ``to`` on, whatever held those."""
    from fcntl import F_DUPFD, fcntl

    for n, fd in enumerate([fcntl(fd, F_DUPFD, 16) for fd in fds], to):
        os.dup2(fd, n)  # inheritable, as a copy
        os.close(fd)


PODMAN = "podman"
NO_NAMESPACE = 96
PODMAN_FAILED = range(125, 128)  # podman's own statuses, not the command's
ESCAPED = 97

# Run inside the namespace by check(): argv is the relayed port, then HOST:PORT
# listeners that must be out of reach.
PROBE = f"""
import socket, sys
port, *outside = sys.argv[1:]
with socket.create_connection(("127.0.0.1", int(port)), 5) as s:
    assert s.recv(2) == b"ok"
for target in outside:
    host, _, p = target.rpartition(":")
    try:
        socket.create_connection((host, int(p)), 2).close()
    except OSError:
        pass
    else:
        sys.exit({ESCAPED})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.sendto(b"out", (host, int(p)))
        except OSError:
            pass
"""


# --- outside -----------------------------------------------------------------


class Confined:
    """Runs commands in the namespace, relaying one port to them."""

    def __init__(self, port: int, connect: Connect | None = None) -> None:
        # Private to the user: whoever opens the socket reaches the server.
        self._dir = tempfile.TemporaryDirectory(prefix="t3-browser-")
        self.port = port
        self.path = f"{self._dir.name}/relay"
        self._listener = socket.socket(socket.AF_UNIX)
        self._listener.bind(self.path)
        self._listener.listen(64)
        threading.Thread(
            target=relay,
            args=(self._listener, connect or to_port(port)),
            daemon=True,
        ).start()

    def __enter__(self) -> "Confined":
        return self

    def __exit__(self, *_: object) -> None:
        # Closing alone would leave the relay's thread waiting in accept().
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._dir.cleanup()

    def run(
        self,
        command: Sequence[str],
        quiet: bool = False,
        until: Callable[[], bool] | None = None,
        control: Callable[[int, int], None] | None = None,
    ) -> int:
        """The command's status. Where ``until`` comes true first, or this
        process is stopped, the command is ended: 0. ``control`` is run beside
        it, with the descriptors to read from it and write to it."""
        # A fresh interpreter: unshare(CLONE_NEWUSER) needs a single thread.
        # -I, and this file by path, so nothing in the current directory (the
        # project, which the agent can write) is imported.
        argv = [PODMAN, "unshare", sys.executable, "-I", str(Path(__file__).resolve())]
        argv += [INNER, self.path, str(self.port), str(os.getuid()), str(os.getgid())]
        output = subprocess.DEVNULL if quiet else None
        ours: list[int] = []
        theirs: list[int] = []
        if control:
            (a, write), (read, b) = os.pipe(), os.pipe()
            ours, theirs = [read, write], [a, b]
        child = subprocess.Popen(
            [*argv, "piped" if control else "", *command],
            stdin=theirs[0] if control else subprocess.DEVNULL,
            stdout=theirs[1] if control else output,
            stderr=output,
            start_new_session=True,  # so that one signal ends all of it
        )
        for fd in theirs:
            os.close(fd)
        if control:
            threading.Thread(target=control, args=ours, daemon=True).start()
        try:
            while True:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return child.wait(1)
                if until is not None and until():
                    return 0
        finally:
            end_group(child)


def end_group(child: "subprocess.Popen[bytes]", patience: float = 10) -> None:
    """End ``child`` and all it started, and wait for them: a browser takes
    some seconds to quit, and holds its profile until then."""
    if child.poll() is not None:
        return
    for signum in (signal.SIGTERM, signal.SIGKILL):
        end = time.monotonic() + patience
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signum)
            while time.monotonic() < end:
                child.poll()  # reaped, or it would count as running
                os.killpg(child.pid, 0)
                time.sleep(0.05)
    child.wait()


def lan_address() -> str:
    """This machine's address on its network, or loopback when it has none.
    Connecting a UDP socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return str(s.getsockname()[0])
        except OSError:
            return "127.0.0.1"


def check() -> None:
    """Raise unless the namespace reaches the relayed port and nothing else:
    neither another loopback port nor this machine's own network address."""
    if shutil.which(PODMAN) is None:
        raise BrowserError("the window needs podman, which keeps it off the network.")
    with (
        socket.create_server(("127.0.0.1", 0)) as allowed,
        socket.create_server(("", 0)) as tcp,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
    ):
        port, other = allowed.getsockname()[1], tcp.getsockname()[1]
        udp.bind(("", other))
        udp.settimeout(0.5)

        def greet() -> None:
            with contextlib.suppress(OSError):
                conn, _ = allowed.accept()
                with conn:
                    conn.sendall(b"ok")

        threading.Thread(target=greet, daemon=True).start()
        outside = [f"{host}:{other}" for host in ("127.0.0.1", lan_address())]
        with Confined(port) as ns:
            code = ns.run([sys.executable, "-I", "-c", PROBE, str(port), *outside])
        try:
            udp.recvfrom(16)
            code = ESCAPED
        except OSError:  # nothing arrived
            pass
    if code == NO_NAMESPACE or code in PODMAN_FAILED:
        raise BrowserError(
            "podman could not give the window a network namespace.\n  It must be"
            " podman on this machine, run as an ordinary user. To see why, try:"
            "\n  podman unshare true"
        )
    if code == ESCAPED:
        raise BrowserError("the network namespace did not hold the test traffic.")
    if code:
        raise BrowserError("the relay into the network namespace does not work.")


def find_browser(
    env: Mapping[str, str], which: Callable[[str], str | None] = shutil.which
) -> str | None:
    """``T3_SANDBOX_BROWSER``, else the first Chromium-based browser."""
    if chosen := env.get(BROWSER_ENV):
        return which(chosen)
    return next((path for name in BROWSERS if (path := which(name))), None)


def profile_dir(env: Mapping[str, str], port: int, project: Path | None = None) -> Path:
    """One browser profile per project and port, never the user's own. What a
    page stores (a service worker, say) acts on later pages of its address,
    and projects used in turn have the same one, so a shared profile would
    let one project's agent into the next. And a browser already running on a
    profile takes over the new window, in the namespace it already has."""
    folder = str((project or Path.cwd()).resolve())
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", Path(folder).name)[:40]
    digest = hashlib.sha256(os.fsencode(folder)).hexdigest()[:12]
    state = env.get("XDG_STATE_HOME") or f"{env.get('HOME', '')}/.local/state"
    return Path(state, "t3-sandbox", f"t3-browser-{name}-{digest}-{port}")


def restrict(profile: Path) -> None:
    """Set, in the profile and before each launch, Chromium's "block all
    downloads", and its URL block list to all but web pages, so that no link
    starts another program. What else the profile holds is kept,
    unless it is unreadable."""
    path = profile / "Default" / "Preferences"
    try:
        found = json.loads(path.read_bytes())
    except (OSError, ValueError):
        found = None
    preferences = cast(dict[str, object], found) if isinstance(found, dict) else {}
    preferences["download_restrictions"] = 3
    was = preferences.get("policy")
    policy = cast(dict[str, object], was) if isinstance(was, dict) else {}
    # What a page makes for itself (blob:, data:, about:) stays inside it. Other
    # sites are stopped by links.py, which sees them, and by the namespace: here
    # they would be refused before it sees them.
    allowed = ["http://*", "https://*", "blob:*", "data:*", "about:*"]
    preferences["policy"] = {
        **policy,
        "url_blocklist": ["*"],
        "url_allowlist": allowed,
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = path.with_name("Preferences.new")
    new.write_text(json.dumps(preferences))
    new.replace(path)


def window_open(profile: Path) -> bool:
    """Whether a browser is already running on ``profile``. A second one would
    hand over to it and quit at once, saying nothing. Chromium's lock is a
    link to ``HOST-PID``, which a crash leaves behind."""
    try:
        host, _, pid = os.readlink(profile / "SingletonLock").rpartition("-")
        command = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    # After a crash or a restart the number may be another program's.
    return host == socket.gethostname() and os.fsencode(profile) in command


def is_wsl(osrelease: Path = OSRELEASE) -> bool:
    try:
        return "microsoft" in osrelease.read_text().lower()
    except OSError:
        return False


def wslg_wayland(env: Mapping[str, str], osrelease: Path = OSRELEASE) -> bool:
    """Whether this is WSL with its Wayland display available. Chrome picks X11
    there, and WSLg's X11 windows ignore drags on their edges and on the
    page's own pane dividers."""
    display = env.get("WAYLAND_DISPLAY")
    # An absolute WAYLAND_DISPLAY replaces the directory, as Wayland has it.
    return (
        is_wsl(osrelease)
        and bool(display)
        and Path(env.get("XDG_RUNTIME_DIR", ""), display).exists()
    )


def browser_command(
    browser: str, profile: Path, port: int, wayland: bool = False
) -> list[str]:
    return [
        browser,
        *(["--ozone-platform=wayland"] if wayland else []),
        f"--user-data-dir={profile}",
        # A proxy from the environment is out of reach in the namespace.
        "--no-proxy-server",
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        f"--app=http://127.0.0.1:{port}/",
    ]


def listening(port: int) -> bool:
    try:
        to_port(port)().close()
    except OSError:
        return False
    return True


def listener(port: int, table: Path = Path("/proc/net/tcp")) -> str | None:
    """Which socket listens on 127.0.0.1:``port``: another server's has
    another number. Read from the kernel, which connects to nothing."""
    with contextlib.suppress(OSError):
        for line in table.read_text().splitlines()[1:]:
            fields = line.split()
            ours = fields[1] in (f"0100007F:{port:04X}", f"00000000:{port:04X}")
            if ours and fields[3] == "0A":  # LISTEN
                return fields[9]
    return None


def held_by(container: Sequence[str], server: str | None) -> bool:
    """Whether a process in the container (ENGINE, NAME) holds the socket
    numbered ``server``. It shares the host's network, not its processes."""
    # The whole link must match. An agent chooses its files' names, and could
    # put this text in one; but a file's link starts with a slash.
    script = 'find /proc/[0-9]*/fd -lname "socket:\\[$1\\]" 2>/dev/null | grep -q .'
    engine, name = container
    command = [engine, "exec", name, "/bin/sh", "-c", script, "_", str(server)]
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):  # no responsive engine
        return False
    return server is not None and done.returncode == 0


def local_display(env: Mapping[str, str]) -> bool:
    """Whether there is a display the namespace can reach, by Unix socket. An
    X11 display forwarded over SSH (``localhost:10.0``) is a TCP connection."""
    return bool(env.get("WAYLAND_DISPLAY")) or env.get("DISPLAY", "").startswith(":")


def answering(port: int) -> bool:
    """Whether a web server replies. Listening is not enough: the jail's relay
    takes the port before the server behind it is up, and then hangs up."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            return bool(s.recv(1))
    except OSError:
        return False


def wait_for(port: int) -> bool:
    """Wait for the server; False if the launcher that started us goes first."""
    parent = os.getppid()
    while not answering(port):
        if os.getppid() != parent:
            return False
        time.sleep(0.25)
    return True


@contextlib.contextmanager
def alongside(
    port: int, env: Mapping[str, str] = os.environ, container: Sequence[str] = ()
) -> Generator[None]:
    """Open the window once a server started in the body listens on ``port``,
    and close it when the body ends. Closing the window leaves the server
    running. Where no window can open, say so and go on without."""
    if listening(port):  # another server's: this one will refuse to start
        yield
        return
    if not local_display(env):
        missing = "there is no local display"
    elif find_browser(env) is None:
        missing = "no Chrome, Chromium or Edge was found"
    else:
        missing = ""
    if missing:
        print(f"t3-sandbox: not opening a window: {missing}.", file=sys.stderr)
        yield
        return
    # A process, not a thread: the launcher may fork. A session of its own, so
    # that one signal ends the browser with it. -I and by path, as in Confined.
    argv = [sys.executable, "-I", str(Path(__file__).resolve())]
    window = subprocess.Popen(
        [
            *argv,
            *("--wait", "--port", str(port)),
            *(("--container", *container) if container else ()),
        ],
        env=dict(env),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        yield
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(window.pid, signal.SIGTERM)
        window.wait()


def arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--port", type=int, default=PORT, help=f"the server's port (default {PORT})"
    )


def run(
    ns: argparse.Namespace,
    env: Mapping[str, str] = os.environ,
    container: Sequence[str] = (),
) -> int:
    """Check the namespace, then run the browser in it until it closes."""
    try:
        return _run(int(ns.port), env, container)
    except BrowserError as e:
        print(f"t3-sandbox: {e}", file=sys.stderr)
        return 1


def _leave(signum: int, frame: object) -> None:
    sys.exit(0)


def run_waiting(
    port: int, env: Mapping[str, str] = os.environ, container: Sequence[str] = ()
) -> int:
    """:func:`run` beside a server that owns the terminal: wait for it, and
    say nothing but why no window opened."""
    # Leave by exception, so that the relay's directory is removed.
    signal.signal(signal.SIGTERM, _leave)
    if not wait_for(port):
        return 0
    try:
        status = _run(port, env, container, quiet=True)
        why = f"the browser ended with status {status} on port {port}."
    except BrowserError as e:
        status, why = 1, f"not opening a window: {e}"
    if status:
        # The terminal is in raw mode: a newline alone does not return.
        text = f"t3-sandbox: {why}\n"
        sys.stderr.write("\r\n" + text.replace("\n", "\r\n"))
    return status


def _run(
    port: int, env: Mapping[str, str], container: Sequence[str], quiet: bool = False
) -> int:
    from t3_sandbox import links  # main() makes it importable

    if not sys.platform.startswith("linux"):
        raise BrowserError("The window needs Linux. On Windows, run it in WSL.")
    if not 1 <= port <= 65535:
        raise BrowserError("--port must be 1-65535.")
    browser = find_browser(env)
    if browser is None:
        raise BrowserError(
            "no Chromium-based browser found (Chrome, Chromium or Edge)."
            f" Set {BROWSER_ENV} to one."
        )
    server = listener(port)
    if server is None or not listening(port):
        raise BrowserError(
            f"nothing is listening on 127.0.0.1:{port}. Start the server first."
        )
    if container and not held_by(container, server):
        raise BrowserError(
            f"could not confirm that container {container[1]} owns port {port}."
        )
    if not container:
        print(
            "Warning: server ownership unchecked without --container.", file=sys.stderr
        )
    profile = profile_dir(env, port)
    if window_open(profile):
        raise BrowserError(f"T3 Code's window for port {port} is already open.")
    check()
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    restrict(profile)
    show = links.opener(env, is_wsl())
    if not quiet:
        print(
            f"Opening T3 Code on 127.0.0.1:{port}. Pair with the code the server"
            " printed.\nThis window reaches only that port. "
            + (
                "Links you click to other\nsites open in your normal browser."
                if show
                else "Copy links to other sites to your\nnormal browser: there is"
                " no xdg-open to pass them on."
            ),
            flush=True,
        )

    def changed() -> bool:
        return listener(port) != server

    def connect() -> socket.socket:
        # The next server on the port may be another project's: this window
        # must not reach it, not even for the moment before it is closed.
        if changed():
            raise ConnectionRefusedError
        return to_port(port)()

    with (
        Confined(port, connect) as confined,
        ending_on(signal.SIGTERM, signal.SIGHUP),
    ):
        command = browser_command(browser, profile, port, wslg_wayland(env))
        if not show:
            return confined.run(command, quiet, changed)

        def control(read: int, write: int) -> None:
            links.serve(port, read, write, partial(links.open_outside, show))

        command.insert(1, "--remote-debugging-pipe")
        return confined.run(command, quiet, changed, control)


@contextlib.contextmanager
def ending_on(*signals: signal.Signals) -> Generator[None]:
    """Leave by exception on these, so that the browser is ended too."""
    before = {s: signal.signal(s, _leave) for s in signals}
    try:
        yield
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


INNER = "_inner"


def main(argv: Sequence[str]) -> int:
    if argv[:1] == [INNER]:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        path, port, uid, gid, piped, *command = argv[1:]
        return inner(path, int(port), int(uid), int(gid), bool(piped), command)
    # Run by path: have the package this file is part of, not another copy.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(prog="python -I -m t3_sandbox.window")
    arguments(parser)
    parser.add_argument("--wait", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--container",
        nargs=2,
        metavar=("ENGINE", "NAME"),
        default=(),
        help="verify that this container owns the server port (unchecked if omitted)",
    )
    ns = parser.parse_args(argv)
    if ns.wait:
        return run_waiting(ns.port, container=ns.container)
    return run(ns, container=ns.container)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
