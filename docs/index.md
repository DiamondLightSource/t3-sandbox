```{include} ../README.md
```

## What the window protects

The browser has its own network namespace. It can reach the local T3 Code
server through a relay. If the listening socket changes, the relay stops.
The window refuses downloads and external protocol handlers.

Each user click can pass at most one HTTP or HTTPS address to the desktop
browser. That browser has your usual network access and logins. If no
opener is available, copy the address and check it before opening it.

```{toctree}
:hidden:

contributing
```
