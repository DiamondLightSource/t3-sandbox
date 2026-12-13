# Contributing

Use Python 3.11 or later and uv 0.13.5 or later. From the checkout, run

```sh
uv sync --locked
uv run tox -e pre-commit,type-checking,tests,docs
uv build
```

Open `build/html/index.html` to read the docs. The devcontainer sets up
the Python environment. The full suite needs a Linux host with rootless
Podman and Chrome. CI sets `JAIL_NETNS_REQUIRE=1` and rejects any skips.

To update the [Diamond Light Source Python template](https://github.com/DiamondLightSource/python-copier-template),
run `uvx copier update` from a clean checkout. Review the changes, especially
the devcontainer, the installed wheel check and the browser tests.
