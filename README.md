# t3-sandbox

An unofficial beta project for running [T3 Code](https://github.com/pingdotgg/t3code)
in a project's devcontainer. It is independent of T3 Code's authors.

The Python modules provision a project's devcontainer and provide the Linux
browser window. There is no launcher command or default image yet.
The window uses rootless Podman to isolate Chrome, Chromium or Edge on a
network with only a relay to the local server. The current directory and
port determine the browser profile.

Run from the **project's own directory** so projects using the same port
keep separate browser data. Supply the path to this checkout and the running
T3 Code server's container name and port.

```sh
uv run --project /path/to/t3-sandbox python -I -m t3_sandbox.window \
    --container podman my-project --port 3773
```

Keep `--container` on shared hosts. Without it, the window skips the check
that the server belongs to your container. Set `T3_SANDBOX_BROWSER` to
choose a browser executable.
Clicked web links can open in your usual browser, so check where they lead.

The window and tests come from [claude-sandbox](https://github.com/DiamondLightSource/claude-sandbox)
under Apache-2.0. You don't need that package on the host.
