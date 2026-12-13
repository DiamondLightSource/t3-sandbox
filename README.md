# t3-sandbox

An unofficial beta project for running [T3 Code](https://github.com/pingdotgg/t3code)
in a project's devcontainer. It is independent of T3 Code's authors.

So far this package provides the Linux browser window and link handling.
There is no launcher or container image yet. The window uses rootless Podman
to isolate Chrome, Chromium or Edge on a network with only a relay to the
local server. Each project and port gets a separate browser profile.
Without a container argument, the window cannot verify that the server on
the selected port belongs to your project. On shared hosts, check the port
before connecting.

Clicked web links can open in your usual browser, so check where they lead.

The window and tests come from [claude-sandbox](https://github.com/DiamondLightSource/claude-sandbox)
under Apache-2.0. You don't need that package on the host.
