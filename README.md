# t3-sandbox

An unofficial beta project for running [T3 Code](https://github.com/pingdotgg/t3code)
in a project's devcontainer. It is independent of T3 Code's authors.

So far this package provides the Linux browser window and link handling.
There is no launcher or container image yet. The window uses rootless Podman
to isolate Chrome, Chromium or Edge on a network with only a relay to the
local server. Each project and port gets a separate browser profile.

From this checkout, open a running T3 Code server with its container name
and port in place of `my-project` and `3773` below.

```sh
uv run python -I -m t3_sandbox.window --container podman my-project --port 3773
```

Keep `--container` on shared hosts. Without it, the window skips the check
that the server belongs to your container. Set `T3_SANDBOX_BROWSER` to
choose a browser executable.
Clicked web links can open in your usual browser, so check where they lead.

The window and tests come from [claude-sandbox](https://github.com/DiamondLightSource/claude-sandbox)
under Apache-2.0. You don't need that package on the host.
